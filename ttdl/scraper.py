from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import requests

from ttdl.config import AppConfig
from ttdl.errors import ScraperError
from ttdl.events import Reporter
from ttdl.models import PhotoMetadata
from ttdl.providers import (
    IMAGE_POST_MARKER,
    MusicalDownProvider,
    TikDownloaderProvider,
)

__all__ = ["IMAGE_POST_MARKER", "MediaScraper"]


class _ScraperProvider(Protocol):
    def submit(self, post_url: str) -> str: ...
    def is_photo_post(self, html_content: str) -> bool: ...
    def extract_video_url(self, html_content: str) -> str | None: ...
    def extract_photo_urls(self, html_content: str) -> list[str]: ...


def _build_photo_metadata(
    photo_links: list[str],
    post_url: str,
    post_id: str,
    create_time: int,
    output_dir: Path,
) -> list[PhotoMetadata]:
    base_dt = datetime.fromtimestamp(create_time, tz=UTC)
    photos: list[PhotoMetadata] = []

    for idx, dl_url in enumerate(photo_links):
        slide_dt = base_dt + timedelta(seconds=idx)
        slide_ts = int(slide_dt.timestamp())
        photos.append(
            PhotoMetadata.create(
                post_id=post_id,
                slide_index=idx + 1,
                post_url=post_url,
                download_url=dl_url,
                create_time=slide_ts,
                output_dir=output_dir,
            )
        )

    return photos


class MediaScraper:
    def __init__(self, config: AppConfig, output_dir: Path, reporter: Reporter) -> None:
        self.reporter = reporter
        self.config = config
        self.output_dir = output_dir
        self._primary: _ScraperProvider = MusicalDownProvider(
            config.scraper_max_retries, config.logs_dir, reporter
        )
        self._fallback: _ScraperProvider = TikDownloaderProvider(
            config.scraper_max_retries, config.logs_dir, reporter
        )
        self._cached_provider: _ScraperProvider | None = None
        self._cached_url = ""
        self._cached_html = ""

    def _clear_cache(self) -> None:
        self._cached_provider = None
        self._cached_url = ""
        self._cached_html = ""

    def _set_cache(
        self, provider: _ScraperProvider, post_url: str, html_content: str
    ) -> None:
        self._cached_provider = provider
        self._cached_url = post_url
        self._cached_html = html_content

    def _try_submit(self, provider: _ScraperProvider, post_url: str) -> str | None:
        try:
            return provider.submit(post_url)
        except (ScraperError, requests.RequestException):
            return None

    def _finalize_photos(
        self,
        photo_links: list[str],
        post_url: str,
        post_id: str,
        create_time: int,
    ) -> list[PhotoMetadata]:
        if not photo_links:
            self.reporter.warning("No photo links found for %s", post_id)
            return []

        return _build_photo_metadata(
            photo_links, post_url, post_id, create_time, self.output_dir
        )

    def fetch_download_link(self, video_url: str) -> str:
        self._clear_cache()

        md_html = self._try_submit(self._primary, video_url)
        if md_html:
            if self._primary.is_photo_post(md_html):
                self._set_cache(self._primary, video_url, md_html)
                return IMAGE_POST_MARKER

            video_link = self._primary.extract_video_url(md_html)
            if video_link:
                return video_link

        self.reporter.warning("Scraper failed, trying fallback")
        td_html = self._fallback.submit(video_url)
        td_link = self._fallback.extract_video_url(td_html)
        if td_link:
            return td_link

        if self._fallback.is_photo_post(td_html):
            self._set_cache(self._fallback, video_url, td_html)
            return IMAGE_POST_MARKER

        raise ScraperError("No download link found on page")

    def fetch_photos(
        self,
        post_url: str,
        post_id: str,
        create_time: int,
    ) -> list[PhotoMetadata]:
        if (
            self._cached_provider is not None
            and post_url == self._cached_url
            and self._cached_html
        ):
            provider = self._cached_provider
            cached_html = self._cached_html
            self._clear_cache()
            return self._finalize_photos(
                provider.extract_photo_urls(cached_html),
                post_url,
                post_id,
                create_time,
            )

        md_html = self._try_submit(self._primary, post_url)
        if md_html and self._primary.is_photo_post(md_html):
            photo_links = self._primary.extract_photo_urls(md_html)
            if photo_links:
                return self._finalize_photos(
                    photo_links, post_url, post_id, create_time
                )

        self.reporter.warning("Scraper failed, trying fallback")
        td_html = self._fallback.submit(post_url)
        return self._finalize_photos(
            self._fallback.extract_photo_urls(td_html),
            post_url,
            post_id,
            create_time,
        )
