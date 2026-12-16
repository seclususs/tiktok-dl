import time
from pathlib import Path
from typing import Final
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

from ttdl.errors import ScraperError, ScraperRejectionError
from ttdl.events import Reporter
from ttdl.providers.common import (
    REQUEST_TIMEOUT,
    RETRY_SLEEP_SECONDS,
    clean_link_text,
    collect_href_links,
    collect_image_srcs,
    decode_base64_utf8,
    save_error_dump,
)
from ttdl.utils import DEFAULT_UA

TD_BASE_URL: Final[str] = "https://tikdownloader.io"
TD_HOMEPAGE_URL: Final[str] = f"{TD_BASE_URL}/en"
TD_SEARCH_URL: Final[str] = f"{TD_BASE_URL}/api/ajaxSearch"


def _td_link_priority(text: str) -> int:
    upper = text.upper()

    if any(tag in upper for tag in ("4K", "2160", "UHD")):
        return 0

    if any(tag in upper for tag in ("FULL HD", "FHD", "1080")):
        return 1

    if "MP4" in upper and "HD" in upper:
        return 2

    if "HD" in upper:
        return 3

    if "MP4" in upper:
        return 4

    return 5


def _extract_td_mp4_links(html_content: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html_content, "html.parser")
    candidates: list[tuple[int, int, str, str]] = []
    seen_urls: set[str] = set()

    for idx, link in enumerate(
        soup.select(".dl-action a[href], a.tik-button-dl[href]")
    ):
        if str(link.get("id") or "") == "ConvertToVideo":
            continue

        href = str(link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue

        text = clean_link_text(link).upper()
        if "MP3" in text or "IMAGE" in text:
            continue
        if "MP4" not in text and "VIDEO" not in text and "DOWNLOAD" not in text:
            continue

        resolved = urljoin(TD_BASE_URL, href)
        if resolved in seen_urls:
            continue

        seen_urls.add(resolved)
        candidates.append((_td_link_priority(text), idx, resolved, text))

    candidates.sort(key=lambda item: (item[0], item[1]))
    return [(resolved, text) for _, _, resolved, text in candidates]


def _extract_imagedata_urls(soup: BeautifulSoup) -> list[str]:
    conv = soup.select_one("#ConvertToVideo[data-imagedata]")
    if not isinstance(conv, Tag):
        return []

    decoded = decode_base64_utf8(str(conv.get("data-imagedata") or ""))
    if not decoded:
        return []

    urls: list[str] = []
    for item in decoded.split(";"):
        cleaned = item.strip()
        if cleaned and cleaned not in urls:
            urls.append(cleaned)
    return urls


def _parse_td_payload(resp: requests.Response) -> str:
    if resp.status_code == 429:
        raise ScraperError("Scraper rate limited")
    resp.raise_for_status()

    try:
        payload = resp.json()
    except ValueError as e:
        raise ScraperError("Invalid scraper response") from e

    if not isinstance(payload, dict):
        raise ScraperError("Invalid scraper response")

    err_msg = str(payload.get("msg") or "").strip()
    if err_msg:
        raise ScraperRejectionError(f"Scraper rejected: {err_msg}")

    if payload.get("status") != "ok":
        raise ScraperError("Scraper returned invalid status")

    td_html = str(payload.get("data") or "")
    if not td_html.strip():
        raise ScraperError("Empty response from scraper")

    return td_html


class TikDownloaderProvider:
    def __init__(self, max_retries: int, logs_dir: Path, reporter: Reporter) -> None:
        self.max_retries = max(1, max_retries)
        self.logs_dir = logs_dir
        self.reporter = reporter

    def submit(self, post_url: str) -> str:
        with requests.Session() as session:
            session.headers.update({"User-Agent": DEFAULT_UA})

            for attempt in range(1, self.max_retries + 1):
                raw_text = ""

                try:
                    resp = session.post(
                        TD_SEARCH_URL,
                        data={"q": post_url, "lang": "en"},
                        headers={
                            "Referer": TD_HOMEPAGE_URL,
                            "Origin": TD_BASE_URL,
                            "X-Requested-With": "XMLHttpRequest",
                        },
                        timeout=REQUEST_TIMEOUT,
                    )
                    raw_text = resp.text
                    return _parse_td_payload(resp)
                except ScraperRejectionError:
                    raise
                except (ScraperError, requests.RequestException) as e:
                    msg = str(e).split("\n")[0]
                    if attempt == self.max_retries:
                        if raw_text:
                            save_error_dump(
                                self.logs_dir, f"error_td_{attempt}.html", raw_text
                            )
                        raise ScraperError(f"Scraper request failed: {msg}") from e

                    time.sleep(RETRY_SLEEP_SECONDS)
        raise ScraperError("Scraper service unreachable")

    def is_photo_post(self, html_content: str) -> bool:
        soup = BeautifulSoup(html_content, "html.parser")
        return (
            soup.select_one(
                ".photo-list a[href], .download-items__btn a[href], "
                "#ConvertToVideo[data-imagedata]"
            )
            is not None
        )

    def extract_video_url(self, html_content: str) -> str | None:
        links = _extract_td_mp4_links(html_content)
        return links[0][0] if links else None

    def extract_photo_urls(self, html_content: str) -> list[str]:
        soup = BeautifulSoup(html_content, "html.parser")
        return (
            collect_href_links(
                soup,
                ".photo-list .download-items__btn a[href], .photo-list a[href]",
                TD_BASE_URL,
            )
            or _extract_imagedata_urls(soup)
            or collect_image_srcs(
                soup,
                ".photo-list img[src], .download-items__thumb img[src]",
                TD_BASE_URL,
            )
        )
