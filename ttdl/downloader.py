import contextlib
import json
import os
import shutil
import struct
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Literal

import piexif
import requests

from ttdl.config import AppConfig
from ttdl.errors import DownloadError
from ttdl.events import Reporter
from ttdl.models import PhotoMetadata, PostItem
from ttdl.utils import DEFAULT_UA

DEFAULT_REFERER: Final[str] = "https://musicaldown.com/"
SHIFTED_START_THRESHOLD: Final[float] = 0.110
EXIF_DATETIME_FORMAT: Final[str] = "%Y:%m:%d %H:%M:%S"
ISO_DATETIME_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class VideoStreamInfo:
    width: int
    height: int
    duration_s: float
    start_time_s: float

    @property
    def min_dimension(self) -> int:
        return min(self.width, self.height)

    @property
    def is_shifted(self) -> bool:
        return (self.start_time_s < 0.0) or (
            self.start_time_s >= SHIFTED_START_THRESHOLD
        )


@dataclass(frozen=True)
class DownloadResult:
    status: Literal["downloaded", "skipped", "failed"]
    reason: str = ""
    detail: str = ""
    reported: bool = False


def _parse_content_length(header_val: str | None) -> int:
    if not header_val:
        return 0
    try:
        return max(0, int(header_val.strip()))
    except ValueError:
        return 0


def _probe_video_file(path: Path) -> VideoStreamInfo:
    probe_out = subprocess.check_output(
        [
            "ffprobe",
            "-ignore_editlist",
            "1",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration,start_time",
            "-of",
            "json",
            str(path),
        ],
        stderr=subprocess.DEVNULL,
        text=True,
    )
    probe_data = json.loads(probe_out)
    streams = probe_data.get("streams")
    if not streams:
        raise DownloadError("No video stream found")

    stream_info = streams[0]
    width = int(stream_info.get("width", 0))
    height = int(stream_info.get("height", 0))

    try:
        duration_s = float(stream_info.get("duration", 0.0))
    except (ValueError, TypeError):
        duration_s = 0.0

    start_val = stream_info.get("start_time")
    if start_val is None or start_val == "N/A":
        start_time_s = -1.0
    else:
        try:
            start_time_s = float(start_val)
        except (ValueError, TypeError):
            start_time_s = -1.0

    return VideoStreamInfo(
        width=width,
        height=height,
        duration_s=duration_s,
        start_time_s=start_time_s,
    )


def _build_ffmpeg_copy_cmd(source: Path, target: Path, iso_time: str) -> list[str]:
    return [
        "ffmpeg",
        "-y",
        "-i",
        str(source),
        "-c",
        "copy",
        "-metadata",
        f"creation_time={iso_time}",
        str(target),
    ]


def _build_ffmpeg_encode_cmd(source: Path, target: Path, iso_time: str) -> list[str]:
    return [
        "ffmpeg",
        "-y",
        "-i",
        str(source),
        "-c:v",
        "libx265",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-tag:v",
        "hvc1",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        "-metadata",
        f"creation_time={iso_time}",
        str(target),
    ]


def _inject_exif_datetime(photo_path: Path, datetime_obj: datetime) -> None:
    with contextlib.suppress(OSError, ValueError, TypeError, struct.error):
        exif_dict = piexif.load(str(photo_path))
        local_dt = datetime_obj.astimezone()
        exif_time = local_dt.strftime(EXIF_DATETIME_FORMAT).encode("utf-8")

        exif_dict["Exif"][piexif.ExifIFD.DateTimeOriginal] = exif_time
        exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = exif_time
        exif_dict["0th"][piexif.ImageIFD.DateTime] = exif_time

        exif_bytes = piexif.dump(exif_dict)
        piexif.insert(exif_bytes, str(photo_path))


def _apply_file_timestamp(path: Path, timestamp: int) -> None:
    with contextlib.suppress(OSError):
        os.utime(path, (timestamp, timestamp))


def _cleanup_paths(*paths: Path) -> None:
    for p in paths:
        if p.exists():
            with contextlib.suppress(OSError):
                p.unlink()


class MediaDownloader:
    def __init__(self, config: AppConfig, reporter: Reporter) -> None:
        self.reporter = reporter
        self.config = config
        self.tmp_dir = config.tmp_dir

    def _stream_response_to_file(
        self,
        resp: requests.Response,
        temp_dest: Path,
        max_size: int | None,
    ) -> bool:
        downloaded = 0

        with open(temp_dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=self.config.download_chunk_size):
                if not chunk:
                    continue

                f.write(chunk)
                downloaded += len(chunk)
                if max_size and downloaded > max_size:
                    return False

        return True

    def _attempt_file_transfer(
        self,
        url: str,
        dest: Path,
        temp_dest: Path,
        headers: dict[str, str],
        max_size: int | None,
    ) -> Literal["ok", "too_large"]:
        with requests.get(
            url,
            stream=True,
            headers=headers,
            timeout=self.config.download_timeout,
        ) as resp:
            resp.raise_for_status()

            total = _parse_content_length(resp.headers.get("content-length"))
            if max_size and total > max_size:
                return "too_large"

            if not self._stream_response_to_file(resp, temp_dest, max_size):
                _cleanup_paths(temp_dest)
                return "too_large"

            temp_dest.replace(dest)
            return "ok"

    def _download_file(
        self,
        url: str,
        dest: Path,
        label: str,
        max_size: int | None = None,
    ) -> Literal["ok", "too_large", "failed"]:
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": DEFAULT_REFERER,
        }
        temp_dest = dest.with_suffix(dest.suffix + ".download")

        try:
            for attempt in range(1, self.config.download_max_retries + 1):
                try:
                    return self._attempt_file_transfer(
                        url, dest, temp_dest, headers, max_size
                    )
                except (
                    requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.ChunkedEncodingError,
                ):
                    self.reporter.warning(
                        "Retry %d/%d: %s",
                        attempt,
                        self.config.download_max_retries,
                        label,
                    )
                    _cleanup_paths(temp_dest, dest)

                    if attempt == self.config.download_max_retries:
                        self.reporter.error("Failed %s (max retries reached)", label)
                        return "failed"
        finally:
            _cleanup_paths(temp_dest)

        return "failed"

    def _execute_ffmpeg_process(self, cmd: list[str]) -> None:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )

    def _validate_and_probe_video(
        self, temp_raw: Path, video_id: str
    ) -> VideoStreamInfo | DownloadResult:
        if temp_raw.stat().st_size < self.config.min_file_size_bytes:
            return DownloadResult(
                status="skipped",
                reason=f"too small (<{self.config.min_file_size})",
            )

        try:
            info = _probe_video_file(temp_raw)
        except subprocess.CalledProcessError:
            self.reporter.error("Corrupt video file: %s", video_id)
            return DownloadResult(
                status="failed", reason="corrupt video", reported=True
            )
        except (DownloadError, IndexError, ValueError, TypeError):
            return DownloadResult(status="skipped", reason="invalid stream")

        if info.min_dimension < self.config.min_video_height:
            return DownloadResult(
                status="skipped",
                reason=f"res {info.min_dimension}p < {self.config.min_video_height}p",
            )

        return info

    def _process_video_file(
        self,
        temp_raw: Path,
        temp_proc: Path,
        metadata: PostItem,
        info: VideoStreamInfo,
    ) -> None:
        iso_time = metadata.datetime_obj.strftime(ISO_DATETIME_FORMAT)
        if not info.is_shifted:
            cmd = _build_ffmpeg_copy_cmd(temp_raw, temp_proc, iso_time)
        else:
            cmd = _build_ffmpeg_encode_cmd(temp_raw, temp_proc, iso_time)

        self._execute_ffmpeg_process(cmd)
        shutil.move(temp_proc, metadata.output_path)
        _apply_file_timestamp(metadata.output_path, metadata.create_time)

    def download_and_process_video(
        self,
        metadata: PostItem,
        download_url: str,
    ) -> DownloadResult:
        temp_raw = self.tmp_dir / f"temp_raw_{metadata.video_id}.mp4"
        temp_proc = self.tmp_dir / f"temp_proc_{metadata.video_id}.mp4"

        try:
            transfer_status = self._download_file(
                download_url,
                temp_raw,
                metadata.video_id,
                max_size=self.config.max_file_size_bytes,
            )
            if transfer_status == "too_large":
                return DownloadResult(
                    status="skipped",
                    reason=f"size > {self.config.max_file_size}",
                )
            if transfer_status == "failed":
                return DownloadResult(
                    status="failed", reason="download failed", reported=True
                )

            probe_or_result = self._validate_and_probe_video(
                temp_raw, metadata.video_id
            )
            if isinstance(probe_or_result, DownloadResult):
                return probe_or_result

            self._process_video_file(temp_raw, temp_proc, metadata, probe_or_result)
            return DownloadResult(
                status="downloaded", detail=f"{probe_or_result.min_dimension}p"
            )
        except subprocess.CalledProcessError:
            self.reporter.error("FFmpeg error: %s", metadata.video_id)
            return DownloadResult(status="failed", reason="ffmpeg error", reported=True)
        except (
            DownloadError,
            requests.RequestException,
            subprocess.SubprocessError,
            OSError,
        ) as e:
            self.reporter.error(
                "Download error %s: %s",
                metadata.video_id,
                str(e).split("\n")[0],
            )
            return DownloadResult(
                status="failed", reason="download error", reported=True
            )
        finally:
            _cleanup_paths(temp_raw, temp_proc)

    def download_photo(self, photo: PhotoMetadata) -> DownloadResult:
        if photo.output_path.exists():
            return DownloadResult(status="skipped", reason="exists")

        try:
            transfer_status = self._download_file(
                photo.download_url,
                photo.output_path,
                f"{photo.post_id}_s{photo.slide_index}",
            )
            if transfer_status == "ok" and photo.output_path.exists():
                _inject_exif_datetime(photo.output_path, photo.datetime_obj)
                _apply_file_timestamp(photo.output_path, photo.create_time)
                return DownloadResult(status="downloaded")

            return DownloadResult(
                status="failed", reason="download failed", reported=True
            )
        except (DownloadError, requests.RequestException, OSError) as e:
            self.reporter.error(
                "Photo error %s_s%d: %s",
                photo.post_id,
                photo.slide_index,
                str(e).split("\n")[0],
            )
            return DownloadResult(
                status="failed", reason="download error", reported=True
            )

    def purge_low_res(self, output_dir: Path) -> None:
        candidates: list[tuple[Path, int, int]] = []

        for mp4 in output_dir.glob("*.mp4"):
            with contextlib.suppress(
                DownloadError,
                subprocess.SubprocessError,
                ValueError,
                TypeError,
                OSError,
            ):
                info = _probe_video_file(mp4)
                if info.min_dimension < self.config.min_video_height:
                    candidates.append((mp4, info.width, info.height))

        if not candidates:
            return

        prompt = (
            f"Found {len(candidates)} sub-{self.config.min_video_height}p "
            "video(s) in output directory. Purge them?"
        )
        if not self.reporter.ask_confirm(prompt, default=False):
            self.reporter.warning("Purge skipped")
            return

        removed = 0
        for mp4, width, height in candidates:
            try:
                self.reporter.info("Purged %s (%dx%d)", mp4.name, width, height)
                mp4.unlink()
                removed += 1
            except OSError as e:
                self.reporter.error("Failed to purge %s: %s", mp4.name, e)

        self.reporter.success("Purged %d files", removed)
