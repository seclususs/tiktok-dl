import re
import time
from pathlib import Path
from typing import Any, Final

import requests

from ttdl.config import AppConfig
from ttdl.downloader import DownloadResult, MediaDownloader
from ttdl.errors import DownloadError, InputError, ScraperError, TtdlError
from ttdl.events import Reporter
from ttdl.models import PostItem
from ttdl.scraper import IMAGE_POST_MARKER, MediaScraper
from ttdl.termux import scan_termux_media
from ttdl.utils import (
    DEFAULT_UA,
    SNOWFLAKE_TIMESTAMP_SHIFT,
    extract_hydration_nodes,
)

TIKTOK_ITEM_REGEX: Final[re.Pattern[str]] = re.compile(r"/(?:video|photo|story)/(\d+)")
TIKTOK_USER_REGEX: Final[re.Pattern[str]] = re.compile(r"/@([^/]+)")
RESOLVER_MAX_RETRIES: Final[int] = 3
RESOLVER_TIMEOUT: Final[int] = 30
RETRY_BACKOFF_SECONDS: Final[float] = 2.0


def _extract_url_identifiers(final_url: str) -> tuple[str, str]:
    item_match = TIKTOK_ITEM_REGEX.search(final_url)
    if not item_match:
        raise InputError("Invalid TikTok URL format")

    video_id = item_match.group(1)
    user_match = TIKTOK_USER_REGEX.search(final_url)
    username = user_match.group(1) if user_match else "unknown_user"
    return video_id, username


def _plural_photos(count: int) -> str:
    return "1 photo" if count == 1 else f"{count} photos"


class UrlResolver:
    def __init__(self, url: str) -> None:
        self.url = url

    def resolve(self) -> dict[str, Any]:
        final_url = ""
        resp_text = ""
        last_err: Exception | None = None

        with requests.Session() as session:
            session.headers.update({"User-Agent": DEFAULT_UA})

            for attempt in range(1, RESOLVER_MAX_RETRIES + 1):
                try:
                    resp = session.get(
                        self.url, allow_redirects=True, timeout=RESOLVER_TIMEOUT
                    )
                    resp.raise_for_status()
                    final_url = resp.url
                    resp_text = resp.text
                    break
                except requests.RequestException as e:
                    last_err = e
                    if attempt < RESOLVER_MAX_RETRIES:
                        time.sleep(RETRY_BACKOFF_SECONDS)

        if not final_url:
            raise DownloadError(
                f"Failed to resolve URL after {RESOLVER_MAX_RETRIES} attempts ({last_err})"
            )

        video_id, username = _extract_url_identifiers(final_url)
        collection: dict[str, dict[str, Any]] = {}
        extract_hydration_nodes(resp_text, collection)

        create_time = 0
        post_type = "video"
        if video_id in collection:
            create_time = collection[video_id].get("createTime", 0)
            post_type = collection[video_id].get("post_type", "video")

        if post_type == "video" and "/photo/" in final_url:
            post_type = "photo"

        if not create_time and video_id.isdigit():
            create_time = int(video_id) >> SNOWFLAKE_TIMESTAMP_SHIFT

        return {
            "video_id": video_id,
            "username": username,
            "createTime": create_time,
            "post_type": post_type,
            "final_url": final_url,
        }


class DirectDownloader:
    def __init__(self, config: AppConfig, reporter: Reporter, urls: list[str]) -> None:
        self.config = config
        self.reporter = reporter
        self.urls = urls

    def _process_photo_item(
        self,
        data: dict[str, Any],
        dl: MediaDownloader,
        scraper: MediaScraper,
        status_prefix: str | None = None,
    ) -> DownloadResult:
        video_id = data["video_id"]
        photos = scraper.fetch_photos(data["final_url"], video_id, data["createTime"])
        if not photos:
            raise ScraperError(f"No photo links found for {video_id}")

        saved_photos = 0
        skipped_photos = 0
        failed_photos = 0
        saved_paths: list[Path] = []
        for ph in photos:
            photo_result = dl.download_photo(ph, status_prefix=status_prefix)
            if photo_result.status == "downloaded":
                saved_photos += 1
                saved_paths.extend(photo_result.saved_paths)
            elif photo_result.status == "skipped":
                skipped_photos += 1
            else:
                failed_photos += 1

        if failed_photos > 0:
            if saved_photos > 0:
                return DownloadResult(
                    status="failed",
                    reason=f"{saved_photos}/{len(photos)} photos saved, {failed_photos} failed",
                    saved_paths=tuple(saved_paths),
                )
            return DownloadResult(
                status="failed", reason=f"{failed_photos} photo(s) failed"
            )

        if saved_photos > 0:
            label = _plural_photos(saved_photos)
            detail = (
                f"{label} ({skipped_photos} existed)" if skipped_photos > 0 else label
            )
            return DownloadResult(
                status="downloaded",
                detail=detail,
                saved_paths=tuple(saved_paths),
            )

        return DownloadResult(
            status="skipped",
            reason="exists",
            detail=_plural_photos(skipped_photos),
        )

    def _process_video_item(
        self,
        data: dict[str, Any],
        output_dir: Path,
        dl: MediaDownloader,
        scraper: MediaScraper,
        status_prefix: str | None = None,
    ) -> DownloadResult:
        pi = PostItem.create(
            data["video_id"],
            data["username"],
            data["createTime"],
            output_dir,
            is_photo=False,
        )
        if pi.output_path.exists():
            return DownloadResult(
                status="skipped",
                reason="exists",
                detail=pi.output_path.name,
            )

        dl_url = scraper.fetch_download_link(data["final_url"])
        if dl_url == IMAGE_POST_MARKER:
            return self._process_photo_item(
                data, dl, scraper, status_prefix=status_prefix
            )

        video_result = dl.download_and_process_video(
            pi, dl_url, status_prefix=status_prefix
        )

        if video_result.status == "downloaded":
            detail = (
                f"{pi.output_path.name} ({video_result.detail})"
                if video_result.detail
                else pi.output_path.name
            )
            return DownloadResult(
                status="downloaded",
                detail=detail,
                saved_paths=video_result.saved_paths,
            )

        return video_result

    def _process_item_media(
        self,
        data: dict[str, Any],
        output_dir: Path,
        dl: MediaDownloader,
        scraper: MediaScraper,
        status_prefix: str | None = None,
    ) -> DownloadResult:
        post_type = data["post_type"]

        if post_type == "video":
            return self._process_video_item(
                data, output_dir, dl, scraper, status_prefix=status_prefix
            )

        if post_type == "photo":
            return self._process_photo_item(
                data, dl, scraper, status_prefix=status_prefix
            )

        return DownloadResult(status="skipped", reason="unsupported type")

    def _report_item_outcome(self, item_result: DownloadResult) -> None:
        if item_result.status == "downloaded":
            self.reporter.success("Saved: %s", item_result.detail)

        elif item_result.status == "skipped":
            if item_result.reason == "exists" and item_result.detail:
                self.reporter.skip("Exists: %s", item_result.detail)
            else:
                self.reporter.skip("Skipped: %s", item_result.reason)

    def _resolve_target(self, url: str) -> dict[str, Any] | None:
        self.reporter.set_status("Resolving URL")
        try:
            return UrlResolver(url).resolve()
        except (TtdlError, requests.RequestException) as e:
            self.reporter.clear_status()
            self.reporter.error("Resolve failed: %s", str(e))
            return None
        finally:
            self.reporter.clear_status()

    def _download_item_with_retry(
        self,
        data: dict[str, Any],
        output_dir: Path,
        dl: MediaDownloader,
        scraper: MediaScraper,
        saved_files: list[Path],
    ) -> DownloadResult | None:
        username = data["username"]
        video_id = data["video_id"]

        while True:
            error_msg: str | None = None
            item_result = DownloadResult(status="failed")

            with self.reporter:
                status_prefix = f"Downloading @{username} ({video_id})"
                self.reporter.set_status(status_prefix)
                try:
                    item_result = self._process_item_media(
                        data,
                        output_dir,
                        dl,
                        scraper,
                        status_prefix=status_prefix,
                    )
                except (TtdlError, requests.RequestException, OSError) as e:
                    error_msg = str(e)
                    item_result = DownloadResult(status="failed", reason=error_msg)
                finally:
                    self.reporter.clear_status()

            if item_result.saved_paths:
                saved_files.extend(item_result.saved_paths)

            if error_msg is not None:
                self.reporter.error("Download failed: %s", error_msg)
            elif item_result.status == "failed":
                if item_result.reason and not item_result.reported:
                    self.reporter.error("Failed: %s", item_result.reason)
            else:
                return item_result

            if not self.reporter.ask_retry():
                return None

    def _report_final_summary(
        self,
        saved_count: int,
        skipped_count: int,
        failed_count: int,
    ) -> int:
        if failed_count > 0:
            if saved_count > 0 or skipped_count > 0:
                self.reporter.error(
                    "Failed (%d saved, %d skipped, %d failed)",
                    saved_count,
                    skipped_count,
                    failed_count,
                )
            return 1

        if saved_count == 0 and skipped_count > 0:
            self.reporter.skip("Nothing saved (%d skipped)", skipped_count)
            return 0

        if saved_count > 0 and skipped_count > 0:
            self.reporter.success(
                "Done (%d saved, %d skipped)", saved_count, skipped_count
            )
            return 0

        if saved_count > 0:
            if len(self.urls) > 1:
                self.reporter.success("Done (%d saved)", saved_count)
            else:
                self.reporter.success("Done")
            return 0

        self.reporter.warning("Nothing saved")
        return 0

    def execute(self) -> int:
        saved_count = 0
        skipped_count = 0
        failed_count = 0
        saved_files: list[Path] = []

        for url in self.urls:
            data = self._resolve_target(url)
            if data is None:
                failed_count += 1
                continue

            username = data["username"]
            video_id = data["video_id"]
            self.reporter.info("@%s (%s) (%s)", username, data["post_type"], video_id)

            output_dir = self.config.resolve_output_dir(username)
            output_dir.mkdir(parents=True, exist_ok=True)

            dl = MediaDownloader(self.config, self.reporter)
            scraper = MediaScraper(self.config, output_dir, self.reporter)

            item_result = self._download_item_with_retry(
                data, output_dir, dl, scraper, saved_files
            )
            if item_result is None:
                failed_count += 1
                continue

            self._report_item_outcome(item_result)

            if item_result.status == "downloaded":
                saved_count += 1

            elif item_result.status == "skipped":
                skipped_count += 1

        if saved_files:
            scan_termux_media(saved_files, self.reporter)

        return self._report_final_summary(saved_count, skipped_count, failed_count)
