import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any, Final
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

MD_BASE_URL: Final[str] = "https://musicaldown.com"
MD_HOMEPAGE_URL: Final[str] = f"{MD_BASE_URL}/en"
MD_VERIFY_URL: Final[str] = f"{MD_BASE_URL}/verify"
CONVERT_KEYWORD: Final[str] = "CONVERT VIDEO NOW"
TOAST_REGEX: Final[re.Pattern[str]] = re.compile(r"M\.toast\(\{\s*html:\s*'([^']+)'")
MD_ERROR_REGEX: Final[re.Pattern[str]] = re.compile(r"#md-error=(\d+)")
PHOTO_HTML_SELECTOR: Final[str] = (
    "section.photo-file, [data-slides], ol.photo-grid, "
    'a[data-event="photo_download_click"], button#ZipButton, button#SlideButton'
)


def _parse_md_form(soup: BeautifulSoup, post_url: str) -> tuple[str, dict[str, str]]:
    form = soup.find("form", id="submit-form") or soup.find("form")
    if not isinstance(form, Tag):
        raise ScraperError("Scraper form not found")

    action_raw = form.get("action")
    action_str = str(action_raw).strip() if action_raw else ""
    action_url = urljoin(MD_HOMEPAGE_URL, action_str)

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
        MD_VERIFY_URL,
        data=payload,
        headers={
            "Referer": MD_HOMEPAGE_URL,
            "Origin": MD_BASE_URL,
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
        raise ScraperRejectionError(f"Scraper rejected: {err_msg}")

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
            raise ScraperRejectionError(f"Scraper rejected: {err_msg}")
        raise ScraperError("Scraper verification missing token")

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
        raise ScraperRejectionError(f"Scraper rejected: {err_msg}")

    ticket = str(data.get("ticket") or "").strip()
    if not ticket:
        raise ScraperError("Scraper verification missing ticket")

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
        with contextlib.suppress(ScraperError, requests.RequestException):
            _, err_msg = _fetch_verify_token(session, lang, error_code=err_code)

        if err_msg:
            raise ScraperRejectionError(f"Scraper rejected: {err_msg}")
        raise ScraperRejectionError(f"Scraper rejected (error {err_code})")


def _check_toast_error(html_content: str) -> None:
    error_match = TOAST_REGEX.search(html_content)
    if error_match:
        raise ScraperRejectionError(f"Scraper rejected: {error_match.group(1)}")


def _extract_slides_attr_urls(soup: BeautifulSoup) -> list[str]:
    slides_el = soup.select_one("[data-slides]")
    if not isinstance(slides_el, Tag):
        return []

    decoded = decode_base64_utf8(str(slides_el.get("data-slides") or ""))
    if not decoded:
        return []

    try:
        slides_json = json.loads(decoded)
    except (ValueError, TypeError):
        return []

    if not isinstance(slides_json, dict):
        return []

    return [
        item.strip()
        for item in (slides_json.get("images") or ())
        if isinstance(item, str) and item.strip()
    ]


def _extract_fallback_download_urls(soup: BeautifulSoup) -> list[str]:
    links: list[str] = []

    for link in soup.find_all("a", href=True):
        href = str(link.get("href") or "").strip()

        if clean_link_text(link).upper() != "DOWNLOAD":
            continue

        if href.startswith("/"):
            links.append(urljoin(MD_BASE_URL, href))

        elif "musicaldown" not in href.lower():
            links.append(href)

    return links


def _extract_cdn_img_urls(soup: BeautifulSoup) -> list[str]:
    links: list[str] = []

    for img in soup.find_all("img"):
        if img.find_parent(class_="video-avatar"):
            continue

        src = str(img.get("src") or "").strip()
        if src and ("tiktokcdn" in src or "p16" in src):
            links.append(src)

    return links


class MusicalDownProvider:
    def __init__(self, max_retries: int, logs_dir: Path, reporter: Reporter) -> None:
        self.max_retries = max(1, max_retries)
        self.logs_dir = logs_dir
        self.reporter = reporter

    def submit(self, post_url: str) -> str:
        with requests.Session() as session:
            session.headers.update({"User-Agent": DEFAULT_UA})

            for attempt in range(1, self.max_retries + 1):
                md_html = ""

                try:
                    resp_home = session.get(MD_HOMEPAGE_URL, timeout=REQUEST_TIMEOUT)
                    resp_home.raise_for_status()

                    soup = BeautifulSoup(resp_home.text, "html.parser")
                    action_url, form_data = _parse_md_form(soup, post_url)
                    if "token" in form_data or "ticket" in form_data:
                        _verify_submission(session, form_data, post_url)

                    resp_post = session.post(
                        action_url,
                        data=form_data,
                        headers={"Referer": MD_HOMEPAGE_URL, "Origin": MD_BASE_URL},
                        timeout=REQUEST_TIMEOUT,
                    )
                    resp_post.raise_for_status()

                    md_html = resp_post.text
                    _check_redirect_error(
                        session, resp_post, form_data.get("lang") or "en"
                    )
                    _check_toast_error(md_html)
                    return str(md_html)
                except ScraperRejectionError:
                    raise
                except (ScraperError, requests.RequestException) as e:
                    msg = str(e).split("\n")[0]
                    self.reporter.warning("Scrape retry %d: %s", attempt, msg)

                    if attempt == self.max_retries:
                        if md_html:
                            save_error_dump(
                                self.logs_dir, f"error_md_{attempt}.html", md_html
                            )
                        raise ScraperError("Scraper max retries reached") from e

                    time.sleep(RETRY_SLEEP_SECONDS)
        raise ScraperError("Scraper service unreachable")

    def is_photo_post(self, html_content: str) -> bool:
        soup = BeautifulSoup(html_content, "html.parser")
        return (
            CONVERT_KEYWORD in html_content.upper()
            or soup.select_one(PHOTO_HTML_SELECTOR) is not None
        )

    def extract_video_url(self, html_content: str) -> str | None:
        soup = BeautifulSoup(html_content, "html.parser")
        links = collect_href_links(
            soup, 'a[data-event="hd_download_click"][href]', MD_BASE_URL
        )
        return links[0] if links else None

    def extract_photo_urls(self, html_content: str) -> list[str]:
        soup = BeautifulSoup(html_content, "html.parser")
        return (
            collect_href_links(
                soup,
                'a[data-event="photo_download_click"][href], ol.photo-grid a[href]',
                MD_BASE_URL,
            )
            or _extract_slides_attr_urls(soup)
            or _extract_fallback_download_urls(soup)
            or collect_image_srcs(soup, ".photo-preview img[src]", MD_BASE_URL)
            or _extract_cdn_img_urls(soup)
        )
