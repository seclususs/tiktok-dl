import contextlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Final, cast

from playwright.sync_api import BrowserContext, Page, Playwright
from playwright.sync_api import Error as PlaywrightError

from ttdl.config import AppConfig
from ttdl.errors import BrowserError
from ttdl.termux import is_termux

EDGE_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/127.0.0.0 Safari/537.36 Edg/127.0.0.0"
)
CHROME_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/127.0.0.0 Safari/537.36"
)
CDP_ENDPOINT: Final[str] = "http://localhost:9222"
JS_WEBDRIVER_BYPASS: Final[str] = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
)
JS_MOBILE_BYPASS: Final[str] = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'maxTouchPoints', {get: () => 0});
delete window.ontouchstart;
"""

BLOCK_INDICATORS: Final[tuple[str, ...]] = (
    "access denied",
    "http error 403",
    "you don't have the user rights",
    "please verify",
    "verify to continue",
)

JS_CHECK_BLOCKED: Final[str] = (
    "() => document.body ? document.body.innerText.substring(0, 500) : ''"
)

JS_COUNT_LINKS: Final[str] = """() => {
    const userPage = document.querySelector('[data-e2e="user-page"]') ||
                     document.querySelector('[data-e2e="user-post-item-list"]') ||
                     document;
    return userPage.querySelectorAll(
        'a[href*="/video/"], a[href*="/photo/"], a[href*="/story/"]'
    ).length;
}"""

JS_COLLECT_LINKS: Final[str] = """(target) => {
    const seen = new Set();
    const out = [];
    const userPage = document.querySelector('[data-e2e="user-page"]') ||
                     document.querySelector('[data-e2e="user-post-item-list"]') ||
                     document;
    const selector = 'a[href*="/video/"], a[href*="/photo/"], a[href*="/story/"]';

    userPage.querySelectorAll(selector).forEach(a => {
        const m = (a.getAttribute('href') || '')
            .match(/@([^/]+)\\/(?:video|photo|story)\\/(\\d+)/);
        if (m && !seen.has(m[2])) {
            const author = m[1];
            if (target && author.toLowerCase() !== target) {
                return;
            }
            seen.add(m[2]);
            out.push({
                author: author,
                videoId: m[2],
            });
        }
    });
    return out;
}"""

WINDOWS_BROWSER_CANDIDATES: Final[tuple[tuple[str, str], ...]] = (
    ("edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    ("edge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ("chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ("chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)

MACOS_BROWSER_CANDIDATES: Final[tuple[tuple[str, str], ...]] = (
    ("edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    ("chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
)

LINUX_BROWSER_CANDIDATES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("edge", ("msedge", "microsoft-edge", "microsoft-edge-stable")),
    ("chrome", ("chrome", "google-chrome", "google-chrome-stable")),
)


def is_page_blocked(page: Any) -> bool:
    try:
        body: str = page.evaluate(JS_CHECK_BLOCKED)
    except PlaywrightError:
        return False
    else:
        lower = body.lower()
        return any(indicator in lower for indicator in BLOCK_INDICATORS)


def count_video_links(page: Any) -> int:
    try:
        return cast(int, page.evaluate(JS_COUNT_LINKS))
    except PlaywrightError:
        return 0


def collect_video_links(
    page: Any, target_username: str | None = None
) -> list[dict[str, str]]:
    try:
        target_clean = target_username.lstrip("@").lower() if target_username else ""
        return cast(list[dict[str, str]], page.evaluate(JS_COLLECT_LINKS, target_clean))
    except PlaywrightError:
        return []


def _find_windows_browser() -> tuple[str, str] | None:
    for name, path in WINDOWS_BROWSER_CANDIDATES:
        if os.path.exists(path):
            return name, path

    return None


def _find_macos_browser() -> tuple[str, str] | None:
    for name, path in MACOS_BROWSER_CANDIDATES:
        if os.path.exists(path):
            return name, path

    return None


def _find_path_browser() -> tuple[str, str] | None:
    for name, binaries in LINUX_BROWSER_CANDIDATES:
        for b in binaries:
            exe_path = shutil.which(b)
            if exe_path:
                return name, exe_path

    return None


def detect_browser() -> tuple[str, str]:
    if sys.platform == "win32":
        detected = _find_windows_browser()
        if detected:
            return detected

    if sys.platform == "darwin":
        detected = _find_macos_browser()
        if detected:
            return detected

    detected = _find_path_browser()
    if detected:
        return detected

    raise BrowserError("No compatible browser found (install Chrome or Edge)")


def browser_user_agent(browser_name: str) -> str:
    return EDGE_USER_AGENT if browser_name == "edge" else CHROME_USER_AGENT


def resolve_browser_session(config: AppConfig) -> tuple[str, str, Path]:
    if is_termux():
        browser_name = "termux_cdp"
        browser_path = ""
    else:
        browser_name, default_path = detect_browser()
        browser_path = config.browser_executable or default_path

    session_dir = config.session_dir / browser_name
    session_dir.mkdir(parents=True, exist_ok=True)
    return browser_name, browser_path, session_dir


def _launch_termux_context(
    p: Playwright, browser_name: str, *, stealth: bool
) -> tuple[BrowserContext, Page]:
    subprocess.run(
        [
            "adb",
            "forward",
            "tcp:9222",
            "localabstract:chrome_devtools_remote",
        ],
        capture_output=True,
        check=False,
    )
    subprocess.run(
        [
            "adb",
            "shell",
            "am",
            "start",
            "-n",
            "com.android.chrome/com.google.android.apps.chrome.Main",
            "-d",
            "about:blank",
        ],
        capture_output=True,
        check=False,
    )

    time.sleep(3)
    try:
        browser = p.chromium.connect_over_cdp(CDP_ENDPOINT)
        context = browser.contexts[0]
    except (PlaywrightError, OSError, IndexError) as e:
        raise BrowserError("Failed to connect to Android Chrome") from e

    if context.pages:
        page = context.pages[0]
        if stealth:
            for tab in context.pages[1:]:
                with contextlib.suppress(PlaywrightError):
                    tab.close()
    else:
        page = context.new_page()

    if stealth:
        client = context.new_cdp_session(page)
        client.send(
            "Network.setUserAgentOverride",
            {
                "userAgent": browser_user_agent(browser_name),
                "platform": "Win32",
                "userAgentMetadata": {
                    "architecture": "x86",
                    "bitness": "64",
                    "mobile": False,
                    "model": "",
                    "platform": "Windows",
                    "platformVersion": "10.0.0",
                },
            },
        )
        page.add_init_script(JS_MOBILE_BYPASS)

    return context, page


def _launch_desktop_context(
    p: Playwright,
    browser_path: str,
    session_dir: Path,
    browser_name: str,
    *,
    stealth: bool,
) -> tuple[BrowserContext, Page]:
    args = [
        "--disable-blink-features=AutomationControlled",
        "--start-maximized",
        "--no-first-run",
    ]
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(session_dir),
        "executable_path": browser_path,
        "headless": False,
        "ignore_default_args": ["--enable-automation"],
        "no_viewport": True,
    }

    if stealth:
        args.extend(
            [
                "--window-position=100,100",
                "--window-size=1280,900",
                "--force-device-scale-factor=1",
            ]
        )
        launch_kwargs["user_agent"] = browser_user_agent(browser_name)

    launch_kwargs["args"] = args
    try:
        context = p.chromium.launch_persistent_context(**launch_kwargs)
    except PlaywrightError as e:
        msg = str(e).splitlines()[0] if str(e) else "unknown browser error"
        raise BrowserError(f"Failed to launch browser: {msg}") from e

    if stealth:
        context.add_init_script(JS_WEBDRIVER_BYPASS)

    page = context.pages[0] if context.pages else context.new_page()
    return context, page


def launch_browser_context(
    p: Playwright, config: AppConfig, *, stealth: bool = False
) -> tuple[BrowserContext, Page]:
    browser_name, browser_path, session_dir = resolve_browser_session(config)
    if is_termux():
        return _launch_termux_context(p, browser_name, stealth=stealth)

    return _launch_desktop_context(
        p, browser_path, session_dir, browser_name, stealth=stealth
    )
