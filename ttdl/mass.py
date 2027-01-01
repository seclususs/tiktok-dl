import contextlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ttdl.browser import launch_browser_context, resolve_browser_session
from ttdl.config import AppConfig
from ttdl.downloader import MediaDownloader
from ttdl.errors import BrowserError, TtdlError
from ttdl.events import Reporter
from ttdl.extractor import ProfileExtractor
from ttdl.models import DateFilter, PhotoMetadata, PostItem
from ttdl.scraper import IMAGE_POST_MARKER, MediaScraper
from ttdl.termux import scan_termux_media


def _resolve_author_string(author: Any, default_username: str) -> str:
    if isinstance(author, dict) and "uniqueId" in author:
        return str(author["uniqueId"])

    if isinstance(author, str) and author.strip():
        return author.strip()

    return default_username


class TikTokDownloader:
    def __init__(
        self,
        config: AppConfig,
        target_username: str,
        reporter: Reporter,
        mode: str = "all",
        date_filter: DateFilter | None = None,
        jsononly: bool = False,
        usejson: bool = False,
        force: bool = False,
    ) -> None:
        self.config = config
        self.reporter = reporter
        self.target_username = target_username.lstrip("@")
        self.mode = mode
        self.date_filter = date_filter
        self.jsononly = jsononly
        self.usejson = usejson
        self.force = force

        self.browser_name, self.browser_path, self.session_dir = (
            resolve_browser_session(self.config)
        )
        self.output_dir = self.config.resolve_output_dir(self.target_username)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _apply_date_filter(
        self, posts: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if not self.date_filter:
            return posts

        filtered: dict[str, dict[str, Any]] = {}
        for k, v in posts.items():
            ct = v.get("createTime", 0)
            if ct == 0:
                filtered[k] = v
                continue
            dt = datetime.fromtimestamp(ct, tz=UTC)
            if self.date_filter.matches(dt):
                filtered[k] = v

        self.reporter.info("Filtered %d of %d posts", len(filtered), len(posts))
        return filtered

    def _build_video_list(self, posts: dict[str, dict[str, Any]]) -> list[PostItem]:
        videos: list[PostItem] = []
        for vid_id, data in posts.items():
            author_str = _resolve_author_string(
                data.get("author"), self.target_username
            )
            create_time = data.get("createTime", 0)
            videos.append(
                PostItem.create(
                    video_id=vid_id,
                    username=author_str,
                    create_time=create_time,
                    output_dir=self.output_dir,
                    is_photo=False,
                )
            )
        return videos

    def _download_photo_collection(
        self,
        photos: list[PhotoMetadata],
        dl: MediaDownloader,
        status_prefix: str | None = None,
    ) -> tuple[int, bool, list[Path]]:
        photos_done = 0
        any_failed = False
        saved_paths: list[Path] = []

        for ph in photos:
            photo_result = dl.download_photo(ph, status_prefix=status_prefix)
            if photo_result.status == "downloaded":
                photos_done += 1
                saved_paths.extend(photo_result.saved_paths)
            elif photo_result.status == "failed":
                any_failed = True

        return photos_done, any_failed, saved_paths

    def _process_single_video(
        self,
        video: PostItem,
        do_photo: bool,
        scraper: MediaScraper,
        dl: MediaDownloader,
        status_prefix: str | None = None,
    ) -> tuple[int, int, int, list[PostItem], list[Path]]:
        try:
            dl_url = scraper.fetch_download_link(video.url)
            if dl_url == IMAGE_POST_MARKER:
                if not do_photo:
                    return 0, 0, 1, [], []

                photos = scraper.fetch_photos(
                    video.url, video.video_id, video.create_time
                )
                photos_done, any_failed, saved_paths = self._download_photo_collection(
                    photos, dl, status_prefix=status_prefix
                )
                failed = [video] if any_failed else []
                return 0, photos_done, 0, failed, saved_paths

            video_result = dl.download_and_process_video(
                video, dl_url, status_prefix=status_prefix
            )

            if video_result.status == "downloaded":
                return 1, 0, 0, [], list(video_result.saved_paths)

            if video_result.status == "skipped":
                if video_result.reason and not video_result.reason.startswith("res "):
                    self.reporter.warning(
                        "Skipped %s (%s)", video.video_id, video_result.reason
                    )
                return 0, 0, 1, [], []

            return 0, 0, 0, [video], []
        except (TtdlError, requests.RequestException, OSError) as e:
            msg = str(e).split("\n")[0]
            self.reporter.error("Failed %s: %s", video.video_id, msg)
            return 0, 0, 0, [video], []

    def _process_single_photo_post(
        self,
        photo_post: PostItem,
        scraper: MediaScraper,
        dl: MediaDownloader,
        status_prefix: str | None = None,
    ) -> tuple[int, int, list[PostItem], list[Path]]:
        try:
            photos = scraper.fetch_photos(
                photo_post.url, photo_post.video_id, photo_post.create_time
            )
            if not photos or all(ph.output_path.exists() for ph in photos):
                return 0, 1, [], []

            photos_done, any_failed, saved_paths = self._download_photo_collection(
                photos, dl, status_prefix=status_prefix
            )
            failed = [photo_post] if any_failed else []
            return photos_done, 0, failed, saved_paths
        except (TtdlError, requests.RequestException, OSError) as e:
            msg = str(e).split("\n")[0]
            self.reporter.error("Failed %s: %s", photo_post.video_id, msg)
            return 0, 0, [photo_post], []

    def _run_pass(
        self,
        items: list[PostItem],
        do_photo: bool,
        scraper: MediaScraper,
        dl: MediaDownloader,
    ) -> tuple[int, int, int, list[PostItem], list[Path]]:
        videos_done = 0
        photos_done = 0
        skipped = 0
        failed_items: list[PostItem] = []
        saved_paths: list[Path] = []

        total = len(items)
        try:
            for idx, item in enumerate(items, 1):
                if item.output_path.exists() and not item.is_photo:
                    skipped += 1
                    continue

                status_prefix = f"Downloading {idx}/{total} ({item.video_id})"
                self.reporter.set_status(status_prefix)
                if not item.is_photo:
                    vd, pd, sd, fl, sp = self._process_single_video(
                        item,
                        do_photo=do_photo,
                        scraper=scraper,
                        dl=dl,
                        status_prefix=status_prefix,
                    )
                    videos_done += vd
                    photos_done += pd
                    skipped += sd
                    failed_items.extend(fl)
                    saved_paths.extend(sp)
                else:
                    pd, sd, fl_p, sp_p = self._process_single_photo_post(
                        item, scraper, dl, status_prefix=status_prefix
                    )
                    photos_done += pd
                    skipped += sd
                    failed_items.extend(fl_p)
                    saved_paths.extend(sp_p)
        finally:
            self.reporter.clear_status()

        return videos_done, photos_done, skipped, failed_items, saved_paths

    def _fetch_profile_posts(
        self, extractor: ProfileExtractor
    ) -> dict[str, dict[str, Any]] | None:
        if self.usejson:
            return extractor.extract_profile_posts(None)

        with sync_playwright() as p:
            try:
                context, _ = launch_browser_context(p, self.config, stealth=True)
            except (BrowserError, PlaywrightError) as e:
                self.reporter.error("Browser launch failed: %s", str(e).split("\n")[0])
                self.reporter.warning("Ensure Chrome/Edge is installed")
                return None

            try:
                return extractor.extract_profile_posts(context)
            finally:
                with contextlib.suppress(PlaywrightError):
                    context.close()

    def _prepare_work_items(
        self,
        posts: dict[str, dict[str, Any]],
        do_video: bool,
        do_photo: bool,
    ) -> tuple[list[PostItem], int]:
        items: list[PostItem] = []
        processed_ids: set[str] = set()
        skipped = 0

        if do_video:
            video_posts = {
                k: v for k, v in posts.items() if v.get("post_type") != "photo"
            }
            for v in self._build_video_list(video_posts):
                dur = video_posts.get(v.video_id, {}).get("duration", 0)
                max_dur = self.config.max_video_duration
                if max_dur > 0 and dur > max_dur:
                    skipped += 1
                    processed_ids.add(v.video_id)
                    continue

                if video_posts.get(v.video_id, {}).get("post_type") == "photo":
                    skipped += 1
                    processed_ids.add(v.video_id)
                    continue

                processed_ids.add(v.video_id)
                items.append(v)

        if do_photo:
            photo_posts = {k: v for k, v in posts.items() if k not in processed_ids}
            for post_id, data in photo_posts.items():
                if data.get("post_type") == "video":
                    skipped += 1
                    continue

                author_str = _resolve_author_string(
                    data.get("author"), self.target_username
                )
                pi = PostItem.create(
                    video_id=post_id,
                    username=author_str,
                    create_time=data.get("createTime", 0),
                    output_dir=self.output_dir,
                    is_photo=True,
                )
                items.append(pi)

        return items, skipped

    def _run(self, do_video: bool, do_photo: bool) -> int:
        self.reporter.info("@%s (%s)", self.target_username, self.mode)
        if self.date_filter:
            self.reporter.info("Range: %s", self.date_filter.describe())

        dl = MediaDownloader(self.config, self.reporter)
        scraper = MediaScraper(self.config, self.output_dir, self.reporter)
        extractor = ProfileExtractor(
            self.target_username,
            self.config,
            self.reporter,
            usejson=self.usejson,
            force=self.force,
        )

        if do_video:
            dl.purge_low_res(self.output_dir)

        posts = self._fetch_profile_posts(extractor)
        if not posts:
            return 1

        if self.date_filter:
            posts = self._apply_date_filter(posts)

        if self.jsononly:
            self.reporter.success("Saved %d posts to cache", len(posts))
            return 0

        items_to_process, init_skipped = self._prepare_work_items(
            posts, do_video, do_photo
        )

        videos_done = 0
        photos_done = 0
        skipped = init_skipped
        failed_items: list[PostItem] = []
        saved_files: list[Path] = []

        while True:
            with self.reporter:
                vd, pd, sd, fl, sp = self._run_pass(
                    items_to_process, do_photo, scraper, dl
                )
                videos_done += vd
                photos_done += pd
                skipped += sd
                failed_items = fl
                saved_files.extend(sp)

            if not failed_items or not self.reporter.ask_retry():
                break

            items_to_process = failed_items

        if saved_files:
            scan_termux_media(saved_files, self.reporter)

        self.reporter.print_summary(
            "Download Summary",
            [
                ("Target", f"@{self.target_username}"),
                ("Videos", str(videos_done)),
                ("Photos", str(photos_done)),
                ("Skipped", str(skipped)),
                ("Failed", str(len(failed_items))),
                ("Output", str(self.output_dir)),
            ],
            style="green" if not failed_items else "yellow",
        )
        return 0

    def execute(self) -> int:
        if self.mode == "video":
            return self._run(do_video=True, do_photo=False)

        if self.mode == "photo":
            return self._run(do_video=False, do_photo=True)

        return self._run(do_video=True, do_photo=True)
