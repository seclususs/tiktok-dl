import base64
from pathlib import Path
from typing import Final
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

IMAGE_POST_MARKER: Final[str] = "__IMAGE_POST__"
REQUEST_TIMEOUT: Final[int] = 15
RETRY_SLEEP_SECONDS: Final[float] = 2.0


def decode_base64_utf8(raw_b64: str) -> str | None:
    cleaned = raw_b64.strip()
    if not cleaned:
        return None

    try:
        padded = cleaned + "=" * (-len(cleaned) % 4)
        return base64.b64decode(padded).decode("utf-8")
    except (ValueError, TypeError):
        return None


def clean_link_text(link: Tag) -> str:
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


def collect_href_links(soup: BeautifulSoup, selector: str, base_url: str) -> list[str]:
    links: list[str] = []

    for link in soup.select(selector):
        href = str(link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue

        resolved = urljoin(base_url, href)
        if resolved not in links:
            links.append(resolved)

    return links


def collect_image_srcs(soup: BeautifulSoup, selector: str, base_url: str) -> list[str]:
    srcs: list[str] = []

    for img in soup.select(selector):
        src = str(img.get("src") or "").strip()
        if not src:
            continue

        resolved = urljoin(base_url, src)
        if resolved not in srcs:
            srcs.append(resolved)

    return srcs


def save_error_dump(logs_dir: Path, filename: str, content: str) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / filename).write_text(content, encoding="utf-8")
