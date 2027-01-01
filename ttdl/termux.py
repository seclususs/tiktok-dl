import contextlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Sequence
from importlib.metadata import (
    PackageNotFoundError,
)
from importlib.metadata import (
    requires as get_package_requires,
)
from importlib.metadata import (
    version as get_package_version,
)
from pathlib import Path
from typing import Any, Final

from ttdl.events import Reporter

PYPI_PLAYWRIGHT_URL: Final[str] = "https://pypi.org/pypi/playwright/json"
TERMUX_INTERNAL_PREFIX: Final[str] = "/data/data/com.termux"
MEDIA_SCAN_TIMEOUT_SECONDS: Final[int] = 30


def is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "")


def _is_termux_private_path(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    posix = resolved.as_posix()
    return posix == TERMUX_INTERNAL_PREFIX or posix.startswith(
        f"{TERMUX_INTERNAL_PREFIX}/"
    )


def build_media_scan_commands(saved_files: Sequence[Path]) -> list[list[str]]:
    seen_files: set[Path] = set()
    by_folder: dict[Path, list[Path]] = {}

    for path in saved_files:
        if not path.is_file():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path

        if resolved in seen_files or _is_termux_private_path(resolved):
            continue

        seen_files.add(resolved)
        by_folder.setdefault(resolved.parent, []).append(resolved)

    single_files: list[Path] = []
    recursive_dirs: list[Path] = []
    for folder, files in by_folder.items():
        if len(files) == 1:
            single_files.append(files[0])
        else:
            recursive_dirs.append(folder)

    commands: list[list[str]] = []
    if single_files:
        commands.append(["termux-media-scan", *(str(p) for p in single_files)])
    if recursive_dirs:
        commands.append(["termux-media-scan", "-r", *(str(d) for d in recursive_dirs)])
    return commands


def scan_termux_media(
    saved_files: Sequence[Path], reporter: Reporter | None = None
) -> bool:
    if not is_termux() or not saved_files:
        return False

    commands = build_media_scan_commands(saved_files)
    if not commands:
        return False

    scan_bin = shutil.which("termux-media-scan")
    if not scan_bin:
        return False

    all_ok = True
    if reporter is not None:
        reporter.set_status("Scanning media")
    try:
        for cmd in commands:
            res = subprocess.run(
                [scan_bin, *cmd[1:]],
                capture_output=True,
                text=True,
                timeout=MEDIA_SCAN_TIMEOUT_SECONDS,
                check=False,
            )
            if res.returncode != 0:
                all_ok = False
    except subprocess.TimeoutExpired:
        _report(
            reporter,
            "warning",
            "Media scan timed out (ensure Termux:API app is installed)",
        )
        all_ok = False
    except (subprocess.SubprocessError, OSError) as e:
        _report(reporter, "warning", "Media scan failed: %s", e)
        all_ok = False
    finally:
        if reporter is not None:
            reporter.clear_status()

    return all_ok


def _version_to_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _parse_playwright_requirement(deps: Sequence[Any] | None) -> str | None:
    if not deps:
        return None

    for dep in deps:
        dep_str = str(dep).strip()
        if not dep_str.startswith("playwright"):
            continue

        part = dep_str.split(";")[0].strip()
        for op in (">=", "=="):
            if op in part:
                return str(part.split(op)[1].strip())

    return None


def _extract_target_playwright_version(pyproject_path: Path) -> str | None:
    with contextlib.suppress(PackageNotFoundError, OSError):
        ver = _parse_playwright_requirement(get_package_requires("ttdl"))
        if ver:
            return ver

    candidates = (
        pyproject_path,
        Path.cwd() / "pyproject.toml",
        Path.home() / "tiktok-dl" / "pyproject.toml",
    )

    for p in candidates:
        if not p.is_file():
            continue

        with contextlib.suppress(tomllib.TOMLDecodeError, OSError):
            with open(p, "rb") as f:
                pdata = tomllib.load(f)

            ver = _parse_playwright_requirement(
                pdata.get("project", {}).get("dependencies", [])
            )
            if ver:
                return ver

    return None


def _find_compatible_wheel(release_files: list[dict[str, Any]]) -> str | None:
    for f in release_files:
        filename = str(f.get("filename", ""))
        if "manylinux1_x86_64" in filename and filename.endswith(".whl"):
            return str(f["url"])

    return None


def _download_and_install_wheel(
    wheel_url: str, version_str: str, reporter: Reporter | None
) -> None:
    whl_name = f"playwright-{version_str}-py3-none-any.whl"
    _report(reporter, "info", "Downloading Playwright v%s", version_str)
    if reporter is not None:
        reporter.set_status("Downloading Playwright wheel")

    try:
        urllib.request.urlretrieve(wheel_url, whl_name)
    finally:
        if reporter is not None:
            reporter.clear_status()

    _report(reporter, "info", "Installing Playwright")
    res = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", "--no-deps", whl_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if os.path.exists(whl_name):
        with contextlib.suppress(OSError):
            os.remove(whl_name)

    if res.returncode != 0:
        err_msg = (
            res.stderr.strip().splitlines()[-1]
            if res.stderr.strip()
            else "install failed"
        )
        _report(
            reporter,
            "error",
            "Pip install failed: %s",
            err_msg,
        )
        sys.exit(1)

    _report(reporter, "success", "Playwright installed successfully")


def _report(reporter: Reporter | None, level: str, msg: str, *args: Any) -> None:
    if reporter is not None:
        fn = getattr(reporter, level, None)
        if callable(fn):
            fn(msg, *args)


def _resolve_playwright_update(
    installed: str, target_version: str | None, reporter: Reporter | None
) -> tuple[bool, str | None]:
    resolved_target = target_version

    if not resolved_target:
        with contextlib.suppress(
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            ValueError,
        ):
            req = urllib.request.Request(PYPI_PLAYWRIGHT_URL)
            with urllib.request.urlopen(req, timeout=10) as response:
                pypi_data = json.loads(response.read().decode())

            pypi_ver = str(pypi_data.get("info", {}).get("version", ""))
            if pypi_ver:
                resolved_target = pypi_ver

    if resolved_target and _version_to_tuple(installed) < _version_to_tuple(
        resolved_target
    ):
        _report(
            reporter,
            "info",
            "PLAYWRIGHT_UPDATE mismatch (%s -> %s)",
            installed,
            resolved_target,
        )
        return True, resolved_target

    return False, target_version


def _ensure_playwright_installed(
    reporter: Reporter | None, target_version: str | None
) -> None:
    needs_install = False
    if importlib.util.find_spec("playwright") is None:
        needs_install = True
    else:
        try:
            installed = get_package_version("playwright")
        except PackageNotFoundError:
            installed = ""

        if installed:
            needs_install, target_version = _resolve_playwright_update(
                installed, target_version, reporter
            )

    if not needs_install:
        return

    _report(reporter, "info", "Fetching Playwright wheel")
    try:
        req = urllib.request.Request(PYPI_PLAYWRIGHT_URL)
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())

        version_to_fetch = target_version or data["info"]["version"]
        releases = data.get("releases", {})
        if version_to_fetch not in releases:
            _report(
                reporter,
                "error",
                "Playwright version %s not found on PyPI.",
                version_to_fetch,
            )
            sys.exit(1)

        target_url = _find_compatible_wheel(releases[version_to_fetch])
        if not target_url:
            _report(reporter, "error", "Playwright wheel not found on PyPI.")
            sys.exit(1)

        _download_and_install_wheel(target_url, version_to_fetch, reporter)
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        ValueError,
        KeyError,
    ) as e:
        _report(reporter, "error", "Failed to install Playwright: %s", e)
        sys.exit(1)


def _check_adb_status(reporter: Reporter | None) -> None:
    adb_check = subprocess.run(
        ["adb", "devices"], capture_output=True, text=True, check=False
    )

    stdout = adb_check.stdout
    if "device\n" not in stdout and "\tdevice" not in stdout:
        _report(reporter, "error", "Wireless Debugging is not connected")
        _report(reporter, "info", "1. Enable Wireless Debugging in Developer Options")
        _report(reporter, "info", "2. Run: adb pair <ip>:<port>")
        _report(reporter, "info", "3. Run: adb connect <ip>:<port>")
        sys.exit(1)


def setup_termux(reporter: Reporter | None = None) -> None:
    if not is_termux():
        return

    for tool in ("adb", "node"):
        if not shutil.which(tool):
            _report(
                reporter,
                "error",
                "%s not found. Please install %s.",
                tool,
                "android-tools" if tool == "adb" else "nodejs",
            )
            sys.exit(1)

    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    target_version = _extract_target_playwright_version(pyproject_path)
    _ensure_playwright_installed(reporter, target_version)

    node_path = shutil.which("node")
    if node_path:
        os.environ["PLAYWRIGHT_NODEJS_PATH"] = node_path
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = "0"

    _check_adb_status(reporter)
