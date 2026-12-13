import base64
import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

from ttdl.config import AppConfig
from ttdl.events import Reporter
from ttdl.models import PhotoMetadata

BASE_URL: Final[str] = "https://musicaldown.com"
HOMEPAGE_URL: Final[str] = f"{BASE_URL}/en"
VERIFY_URL: Final[str] = f"{BASE_URL}/verify"
DEFAULT_UA: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/127.0.0.0 Safari/537.36 Edg/127.0.0.0"
)
REQUEST_TIMEOUT: Final[int] = 15
RETRY_SLEEP_SECONDS: Final[float] = 2.0
IMAGE_POST_MARKER: Final[str] = "__IMAGE_POST__"
CONVERT_KEYWORD: Final[str] = "CONVERT VIDEO NOW"
TOAST_REGEX: Final[re.Pattern[str]] = re.compile(r"M\.toast\(\{\s*html:\s*'([^']+)'")
MD_ERROR_REGEX: Final[re.Pattern[str]] = re.compile(r"#md-error=(\d+)")
PHOTO_HTML_SELECTOR: Final[str] = (
    "section.photo-file, [data-slides], ol.photo-grid, "
    'a[data-event="photo_download_click"], button#ZipButton, button#SlideButton'
)


def _parse_musicaldown_form(
    soup: BeautifulSoup, post_url: str
) -> tuple[str, dict[str, str]]:
    form = soup.find("form", id="submit-form") or soup.find("form")
    if not isinstance(form, Tag):
        raise TypeError("Scraper form not found")

    action_raw = form.get("action")
    action_str = str(action_raw).strip() if action_raw else ""
    action_url = urljoin(HOMEPAGE_URL, action_str)

    data: dict[str, str] = {}
    for inp in form.find_all("input"):
        name = str(inp.get("name") or "").strip()
        if not name:
            continue

        inp_type = str(inp.get("type") or "").strip().lower()
        if name == "url" or inp_type in ("text", "url"):
            data[name] = post_url
        else:
            data[name] = str(inp.get("value") or "")

    return action_url, data


def _extract_verify_error(payload: dict[str, Any]) -> str | None:
    err_obj = payload.get("error")

    if isinstance(err_obj, dict):
        msg = str(err_obj.get("message") or err_obj.get("type") or "").strip()
        return msg or None

    if isinstance(err_obj, str) and err_obj.strip():
        return err_obj.strip()

    return None


def _request_verify(
    session: requests.Session, payload: dict[str, str]
) -> tuple[requests.Response, dict[str, Any]]:
    resp = session.post(
        VERIFY_URL,
        data=payload,
        headers={
            "Referer": HOMEPAGE_URL,
            "Origin": BASE_URL,
            "X-Requested-With": "XMLHttpRequest",
        },
        timeout=REQUEST_TIMEOUT,
    )
    try:
        raw = resp.json()
    except ValueError:
        raw = {}

    data: dict[str, Any] = raw if isinstance(raw, dict) else {}
    return resp, data


def _raise_for_verify_failure(resp: requests.Response, data: dict[str, Any]) -> None:
    err_msg = _extract_verify_error(data)
    if err_msg:
        raise ValueError(f"Scraper rejected: {err_msg}")

    resp.raise_for_status()


def _fetch_verify_token(
    session: requests.Session,
    lang: str,
    *,
    retry: bool = False,
    error_code: str | None = None,
) -> tuple[str, str | None]:
    payload: dict[str, str] = {"action": "token", "lang": lang}
    if retry:
        payload["retry"] = "1"

    if error_code:
        payload["error"] = error_code

    resp, data = _request_verify(session, payload)
    if resp.status_code >= 400:
        _raise_for_verify_failure(resp, data)

    token = str(data.get("token") or "").strip()
    err_msg = _extract_verify_error(data)
    if error_code is None and not token:
        if err_msg:
            raise ValueError(f"Scraper rejected: {err_msg}")
        raise ValueError("Scraper verification missing token")

    return token, err_msg


def _verify_submission(
    session: requests.Session, form_data: dict[str, str], post_url: str
) -> None:
    lang = form_data.get("lang") or "en"
    token, _ = _fetch_verify_token(session, lang)

    submit_payload: dict[str, str] = {
        "action": "submit",
        "url": post_url,
        "lang": lang,
        "token": token,
    }
    resp, data = _request_verify(session, submit_payload)
    if resp.status_code == 403:
        token, _ = _fetch_verify_token(session, lang, retry=True)
        submit_payload["token"] = token
        resp, data = _request_verify(session, submit_payload)

    if resp.status_code >= 400:
        _raise_for_verify_failure(resp, data)

    err_msg = _extract_verify_error(data)
    if err_msg:
        raise ValueError(f"Scraper rejected: {err_msg}")

    ticket = str(data.get("ticket") or "").strip()
    if not ticket:
        raise ValueError("Scraper verification missing ticket")

    form_data["token"] = token
    form_data["ticket"] = ticket


def _check_redirect_error(
    session: requests.Session, resp: requests.Response, lang: str
) -> None:
    locations = [
        resp.url,
        *(str(h.headers.get("Location") or "") for h in resp.history),
    ]

    for target in locations:
        match = MD_ERROR_REGEX.search(target)
        if not match:
            continue

        err_code = match.group(1)
        err_msg: str | None = None
        try:
            _, err_msg = _fetch_verify_token(session, lang, error_code=err_code)
        except Exception:
            pass

        if err_msg:
            raise ValueError(f"Scraper rejected: {err_msg}")
        raise ValueError(f"Scraper rejected (error {err_code})")


def _check_toast_error(html_content: str) -> None:
    error_match = TOAST_REGEX.search(html_content)
    if error_match:
        raise ValueError(f"Scraper rejected: {error_match.group(1)}")


def _clean_link_text(link: Tag) -> str:
    parts: list[str] = []

    for node in link.find_all(string=True):
        if not isinstance(node, NavigableString):
            continue

        if node.find_parent("i", class_="material-icons") is not None:
            continue

        stripped = str(node).strip()
        if stripped:
            parts.append(stripped)

    return " ".join(parts)


def _is_photo_post(soup: BeautifulSoup, html_content: str) -> bool:
    return (
        CONVERT_KEYWORD in html_content.upper()
        or soup.select_one(PHOTO_HTML_SELECTOR) is not None
    )


def _extract_mp4_links(html_content: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html_content, "html.parser")
    valid_links: list[tuple[str, str]] = []

    for link in soup.select('a[data-event="hd_download_click"][href]'):
        href = str(link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue

        text = _clean_link_text(link).upper()
        valid_links.append((urljoin(BASE_URL, href), text))

    return valid_links


def _extract_photo_urls(html_content: str) -> list[str]:
    soup = BeautifulSoup(html_content, "html.parser")
    photo_links: list[str] = []

    slide_anchors = soup.select(
        'a[data-event="photo_download_click"][href], ol.photo-grid a[href]'
    )
    for link in slide_anchors:
        href = str(link.get("href") or "").strip()
        if href and not href.startswith(("#", "javascript:")):
            resolved = urljoin(BASE_URL, href)
            if resolved not in photo_links:
                photo_links.append(resolved)

    if photo_links:
        return photo_links

    slides_el = soup.select_one("[data-slides]")
    if isinstance(slides_el, Tag):
        raw_b64 = str(slides_el.get("data-slides") or "").strip()
        if raw_b64:
            try:
                padded = raw_b64 + "=" * (-len(raw_b64) % 4)
                slides_json = json.loads(base64.b64decode(padded).decode("utf-8"))
                if isinstance(slides_json, dict):
                    for item in slides_json.get("images") or ():
                        if isinstance(item, str) and item.strip():
                            photo_links.append(item.strip())
            except (ValueError, TypeError, json.JSONDecodeError):
                pass

    if photo_links:
        return photo_links

    for link in soup.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        text = _clean_link_text(link).upper()

        if text == "DOWNLOAD":
            if href.startswith("/"):
                photo_links.append(urljoin(BASE_URL, href))

            elif "musicaldown" not in href.lower():
                photo_links.append(href)

    if not photo_links:
        for img in soup.select(".photo-preview img[src]"):
            src = str(img.get("src") or "").strip()
            if src:
                photo_links.append(urljoin(BASE_URL, src))

    if not photo_links:
        for img in soup.find_all("img"):
            if img.find_parent(class_="video-avatar"):
                continue
            src = str(img.get("src") or "").strip()
            if src and ("tiktokcdn" in src or "p16" in src):
                photo_links.append(src)

    return photo_links


class MusicalDownScraper:
    def __init__(self, config: AppConfig, output_dir: Path, reporter: Reporter) -> None:
        self.reporter = reporter
        self.config = config
        self.logs_dir = config.logs_dir
        self.output_dir = output_dir
        self._last_url = ""
        self._last_html = ""

    def _musicaldown_submit(self, post_url: str) -> str | None:
        if post_url == self._last_url and self._last_html:
            return self._last_html

        max_retries = self.config.musicaldown_max_retries

        with requests.Session() as session:
            session.headers.update({"User-Agent": DEFAULT_UA})

            for attempt in range(1, max_retries + 1):
                html_content = ""

                try:
                    resp_home = session.get(HOMEPAGE_URL, timeout=REQUEST_TIMEOUT)
                    resp_home.raise_for_status()

                    soup = BeautifulSoup(resp_home.text, "html.parser")
                    action_url, form_data = _parse_musicaldown_form(soup, post_url)
                    if "token" in form_data or "ticket" in form_data:
                        _verify_submission(session, form_data, post_url)

                    r_post = session.post(
                        action_url,
                        data=form_data,
                        headers={"Referer": HOMEPAGE_URL, "Origin": BASE_URL},
                        timeout=REQUEST_TIMEOUT,
                    )
                    r_post.raise_for_status()

                    html_content = r_post.text
                    _check_redirect_error(
                        session, r_post, form_data.get("lang") or "en"
                    )
                    _check_toast_error(html_content)

                    self._last_url = post_url
                    self._last_html = html_content
                    return str(html_content)
                except Exception as e:
                    msg = str(e).split("\n")[0]
                    self.reporter.warning("Scrape retry %d: %s", attempt, msg)

                    if attempt == max_retries:
                        dump = self.logs_dir / f"error_md_{attempt}.html"
                        dump.write_text(html_content, encoding="utf-8")
                        raise ValueError("Scraper max retries reached") from e

                    time.sleep(RETRY_SLEEP_SECONDS)

        raise ValueError("Scraper service unreachable")

    def fetch_musicaldown_link(self, video_url: str) -> str:
        html_content = self._musicaldown_submit(video_url)
        if not html_content:
            raise ValueError("Empty response from scraper")

        soup = BeautifulSoup(html_content, "html.parser")
        if _is_photo_post(soup, html_content):
            return IMAGE_POST_MARKER

        valid_links = _extract_mp4_links(html_content)
        if not valid_links:
            raise ValueError("No download link found on page")

        return valid_links[0][0]

    def fetch_musicaldown_photos(
        self,
        post_url: str,
        post_id: str,
        create_time: int,
    ) -> list[PhotoMetadata]:
        html_content = self._musicaldown_submit(post_url)
        if not html_content:
            raise ValueError("Empty response from scraper")

        soup = BeautifulSoup(html_content, "html.parser")
        if not _is_photo_post(soup, html_content):
            return []

        photo_links = _extract_photo_urls(html_content)
        if not photo_links:
            self.reporter.warning("No photo links found for %s", post_id)
            return []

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
                    output_dir=self.output_dir,
                )
            )

        return photos
