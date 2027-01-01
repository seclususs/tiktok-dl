import contextlib
import functools
import json
import os
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Literal

import piexif
import requests

from ttdl.config import BYTES_PER_MB, AppConfig
from ttdl.errors import DownloadError
from ttdl.events import Reporter
from ttdl.models import PhotoMetadata, PostItem
from ttdl.utils import DEFAULT_UA

DEFAULT_REFERER: Final[str] = "https://musicaldown.com/"
PROGRESS_UPDATE_INTERVAL_S: Final[float] = 0.1
MICROSECONDS_PER_SECOND: Final[float] = 1_000_000.0
SHIFTED_START_THRESHOLD: Final[float] = 0.090
VFR_RELATIVE_DIFF_THRESHOLD: Final[float] = 0.05
EXIF_DATETIME_FORMAT: Final[str] = "%Y:%m:%d %H:%M:%S"
ISO_DATETIME_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%SZ"
HDR_COLOR_TRANSFERS: Final[frozenset[str]] = frozenset({"arib-std-b67", "smpte2084"})
HDR_10BIT_PIX_FMT_MARKERS: Final[tuple[str, ...]] = ("p10", "p12", "010", "012")


@dataclass(frozen=True)
class VideoStreamInfo:
    width: int
    height: int
    duration_s: float
    start_time_s: float
    pix_fmt: str = ""
    color_transfer: str = ""
    color_primaries: str = ""
    color_space: str = ""
    r_fps: float = 0.0
    avg_fps: float = 0.0

    @property
    def min_dimension(self) -> int:
        return min(self.width, self.height)

    @property
    def is_shifted(self) -> bool:
        return (self.start_time_s < 0.0) or (
            self.start_time_s >= SHIFTED_START_THRESHOLD
        )

    @property
    def is_hdr_transfer(self) -> bool:
        return (
            self.color_transfer.lower() in HDR_COLOR_TRANSFERS
            or self.color_primaries.lower() == "bt2020"
            or self.color_space.lower().startswith("bt2020")
        )

    @property
    def is_hdr(self) -> bool:
        pix = self.pix_fmt.lower()
        return self.is_hdr_transfer or any(
            marker in pix for marker in HDR_10BIT_PIX_FMT_MARKERS
        )

    @property
    def is_vfr(self) -> bool:
        if self.r_fps <= 0.0 or self.avg_fps <= 0.0:
            return False
        return (
            abs(self.r_fps - self.avg_fps) / max(self.r_fps, self.avg_fps)
            >= VFR_RELATIVE_DIFF_THRESHOLD
        )

    @property
    def needs_encode(self) -> bool:
        return self.is_shifted or self.is_hdr or self.is_vfr


@dataclass(frozen=True)
class DownloadResult:
    status: Literal["downloaded", "skipped", "failed"]
    reason: str = ""
    detail: str = ""
    reported: bool = False
    saved_paths: tuple[Path, ...] = ()


def _parse_content_length(header_val: str | None) -> int:
    if not header_val:
        return 0
    try:
        return max(0, int(header_val.strip()))
    except ValueError:
        return 0


def _format_download_status(prefix: str, downloaded: int, total: int) -> str:
    if total > 0:
        pct = min(100, int(downloaded * 100 / total))
        return f"{prefix} [{pct}%]"
    dl_mb = downloaded / BYTES_PER_MB
    return f"{prefix} [{dl_mb:.2f} MB]"


def _to_encode_status_prefix(status_prefix: str) -> str:
    if status_prefix.startswith("Downloading "):
        return f"Encoding {status_prefix[len('Downloading ') :]}"
    return f"Encoding {status_prefix}"


def _parse_ffmpeg_out_time_us(line: str) -> int | None:
    if not line.startswith("out_time_us="):
        return None
    raw_val = line.split("=", 1)[1].strip()
    try:
        return max(0, int(raw_val))
    except ValueError:
        return None


def _parse_frame_rate(raw_rate: object) -> float:
    if not isinstance(raw_rate, str):
        return 0.0

    text = raw_rate.strip()
    if not text or text == "N/A":
        return 0.0

    try:
        if "/" in text:
            num_str, den_str = text.split("/", 1)
            num = float(num_str)
            den = float(den_str)
            val = num / den if den > 0.0 else 0.0
        else:
            val = float(text)
    except ValueError:
        return 0.0

    return val if val > 0.0 else 0.0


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
            (
                "stream=width,height,duration,start_time,"
                "pix_fmt,color_transfer,color_primaries,color_space,"
                "r_frame_rate,avg_frame_rate"
            ),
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
        pix_fmt=str(stream_info.get("pix_fmt") or ""),
        color_transfer=str(stream_info.get("color_transfer") or ""),
        color_primaries=str(stream_info.get("color_primaries") or ""),
        color_space=str(stream_info.get("color_space") or ""),
        r_fps=_parse_frame_rate(stream_info.get("r_frame_rate")),
        avg_fps=_parse_frame_rate(stream_info.get("avg_frame_rate")),
    )


@functools.lru_cache(maxsize=1)
def _has_zscale_tonemap() -> bool:
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        out = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-filters"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return all(f" {name} " in out for name in ("setparams", "zscale", "tonemap"))
    return False


def _build_hdr_tonemap_filter(info: VideoStreamInfo) -> str:
    if not _has_zscale_tonemap():
        return "colorspace=all=bt709:iall=bt2020:fast=1,format=yuv420p"

    prim = info.color_primaries.lower()
    in_prim = prim if prim in ("bt2020", "bt709") else "bt2020"
    trc = info.color_transfer.lower()
    in_trc = trc if trc in HDR_COLOR_TRANSFERS else "arib-std-b67"
    csp = info.color_space.lower()

    if csp not in ("bt2020nc", "bt2020c", "bt709"):
        in_csp = "bt709" if in_prim == "bt709" else "bt2020nc"
    else:
        in_csp = csp

    return (
        f"setparams=color_primaries={in_prim}:color_trc={in_trc}:colorspace={in_csp},"
        "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
        "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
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


def _build_ffmpeg_encode_cmd(
    source: Path,
    target: Path,
    iso_time: str,
    info: VideoStreamInfo | None = None,
) -> list[str]:
    cmd = ["ffmpeg", "-y", "-i", str(source)]
    x265_params = "bframes=0"
    if info and info.is_hdr_transfer:
        cmd.extend(["-vf", _build_hdr_tonemap_filter(info)])
        x265_params = "bframes=0:colorprim=bt709:transfer=bt709:colormatrix=bt709"

    cmd.extend(
        [
            "-c:v",
            "libx265",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-x265-params",
            x265_params,
            "-tag:v",
            "hvc1",
            "-pix_fmt",
            "yuv420p",
        ]
    )

    if info and info.is_hdr_transfer:
        cmd.extend(
            [
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
            ]
        )

    if info and info.is_vfr:
        target_fps = max(1, round(info.avg_fps))
        cmd.extend(["-fps_mode", "cfr", "-r", str(target_fps)])

    cmd.extend(
        [
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            "-metadata",
            f"creation_time={iso_time}",
            str(target),
        ]
    )
    return cmd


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
        total_size: int = 0,
        status_prefix: str | None = None,
    ) -> bool:
        downloaded = 0
        last_update = 0.0
        last_reported = -1

        with open(temp_dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=self.config.download_chunk_size):
                if not chunk:
                    continue

                f.write(chunk)
                downloaded += len(chunk)
                if max_size and downloaded > max_size:
                    return False

                if status_prefix:
                    now = time.monotonic()
                    if last_reported < 0 or now - last_update >= (
                        PROGRESS_UPDATE_INTERVAL_S
                    ):
                        self.reporter.set_status(
                            _format_download_status(
                                status_prefix, downloaded, total_size
                            )
                        )
                        last_update = now
                        last_reported = downloaded

        if status_prefix and downloaded > 0 and downloaded != last_reported:
            self.reporter.set_status(
                _format_download_status(status_prefix, downloaded, total_size)
            )

        return True

    def _attempt_file_transfer(
        self,
        url: str,
        dest: Path,
        temp_dest: Path,
        headers: dict[str, str],
        max_size: int | None,
        status_prefix: str | None = None,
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

            if not self._stream_response_to_file(
                resp,
                temp_dest,
                max_size,
                total_size=total,
                status_prefix=status_prefix,
            ):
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
        status_prefix: str | None = None,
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
                        url,
                        dest,
                        temp_dest,
                        headers,
                        max_size,
                        status_prefix=status_prefix,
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

    def _execute_ffmpeg_with_progress(
        self, cmd: list[str], duration_s: float, encode_prefix: str
    ) -> None:
        progress_cmd = [*cmd[:2], "-nostats", "-progress", "pipe:1", *cmd[2:]]
        total_us = duration_s * MICROSECONDS_PER_SECOND
        self.reporter.set_status(f"{encode_prefix} [0%]")
        last_pct = 0
        last_update = time.monotonic()

        proc = subprocess.Popen(
            progress_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    if line.strip() == "progress=end":
                        if last_pct < 100:
                            self.reporter.set_status(f"{encode_prefix} [100%]")
                            last_pct = 100
                        continue

                    out_us = _parse_ffmpeg_out_time_us(line)
                    if out_us is None:
                        continue

                    pct = min(100, int(out_us * 100 / total_us))
                    now = time.monotonic()
                    if pct != last_pct and (
                        pct == 100 or now - last_update >= PROGRESS_UPDATE_INTERVAL_S
                    ):
                        self.reporter.set_status(f"{encode_prefix} [{pct}%]")
                        last_pct = pct
                        last_update = now

            returncode = proc.wait()
            if returncode != 0:
                raise subprocess.CalledProcessError(returncode, progress_cmd)
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            raise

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
        status_prefix: str | None = None,
    ) -> None:
        iso_time = metadata.datetime_obj.strftime(ISO_DATETIME_FORMAT)
        if not info.needs_encode:
            cmd = _build_ffmpeg_copy_cmd(temp_raw, temp_proc, iso_time)
            self._execute_ffmpeg_process(cmd)
        else:
            cmd = _build_ffmpeg_encode_cmd(temp_raw, temp_proc, iso_time, info)
            if status_prefix:
                encode_prefix = _to_encode_status_prefix(status_prefix)
                if info.duration_s > 0.0:
                    self._execute_ffmpeg_with_progress(
                        cmd, info.duration_s, encode_prefix
                    )
                else:
                    self.reporter.set_status(encode_prefix)
                    self._execute_ffmpeg_process(cmd)
            else:
                self._execute_ffmpeg_process(cmd)

        shutil.move(temp_proc, metadata.output_path)
        _apply_file_timestamp(metadata.output_path, metadata.create_time)

    def download_and_process_video(
        self,
        metadata: PostItem,
        download_url: str,
        status_prefix: str | None = None,
    ) -> DownloadResult:
        temp_raw = self.tmp_dir / f"temp_raw_{metadata.video_id}.mp4"
        temp_proc = self.tmp_dir / f"temp_proc_{metadata.video_id}.mp4"

        try:
            transfer_status = self._download_file(
                download_url,
                temp_raw,
                metadata.video_id,
                max_size=self.config.max_file_size_bytes,
                status_prefix=status_prefix,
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

            self._process_video_file(
                temp_raw,
                temp_proc,
                metadata,
                probe_or_result,
                status_prefix=status_prefix,
            )
            return DownloadResult(
                status="downloaded",
                detail=f"{probe_or_result.min_dimension}p",
                saved_paths=(metadata.output_path,),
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

    def download_photo(
        self,
        photo: PhotoMetadata,
        status_prefix: str | None = None,
    ) -> DownloadResult:
        if photo.output_path.exists():
            return DownloadResult(status="skipped", reason="exists")

        try:
            transfer_status = self._download_file(
                photo.download_url,
                photo.output_path,
                f"{photo.post_id}_s{photo.slide_index}",
                status_prefix=status_prefix,
            )
            if transfer_status == "ok" and photo.output_path.exists():
                _inject_exif_datetime(photo.output_path, photo.datetime_obj)
                _apply_file_timestamp(photo.output_path, photo.create_time)
                return DownloadResult(
                    status="downloaded", saved_paths=(photo.output_path,)
                )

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
            if mp4.name.startswith("LIVE_"):
                continue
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
