import contextlib
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from ttdl.errors import DependencyError, InputError
from ttdl.termux import is_termux

BYTES_PER_KB: Final[int] = 1024
BYTES_PER_MB: Final[int] = 1024 * 1024
BYTES_PER_GB: Final[int] = 1024 * 1024 * 1024

DEFAULT_TOML_CONTENT: Final[str] = """[scraper]
min_video_height = 1080
max_video_duration = 0

[download]
download_dir = ""
max_file_size = "30MB"
timeout = 60
max_retries = 3

[browser]
executable = ""

[aliases]
# custom_name = ["username1", "username2"]
"""

TOML_BARE_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]+$")
ALIAS_USERNAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_.]+$")
ALIAS_SECTION_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*\[aliases\]\s*(?:#.*)?$"
)
ANY_SECTION_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*\[[^\]]+\]\s*(?:#.*)?$"
)

CONFIG_SCHEMA: Final[dict[str, tuple[str, type]]] = {
    "min_video_height": ("scraper", int),
    "max_video_duration": ("scraper", int),
    "download_dir": ("download", str),
    "max_file_size": ("download", str),
    "timeout": ("download", int),
    "max_retries": ("download", int),
    "executable": ("browser", str),
}

CONFIG_ATTR_MAP: Final[dict[str, str]] = {
    "timeout": "download_timeout",
    "max_retries": "download_max_retries",
    "executable": "browser_executable",
    "download_dir": "downloads_dir",
}

TMP_CLEAN_PATTERNS: Final[tuple[str, ...]] = (
    "temp_raw_*.mp4",
    "temp_proc_*.mp4",
    "*.download",
    "*.tmp",
    "*.mp4",
)

LOG_CLEAN_PATTERNS: Final[tuple[str, ...]] = ("*.log*", "*.html")
CONFIG_CLEAN_FILES: Final[tuple[str, ...]] = ("config.toml", "cookies.txt")
FALLBACK_OUTPUT_FOLDER: Final[str] = "unknown_user"


def _format_toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _format_toml_key(key: str) -> str:
    if TOML_BARE_KEY_RE.match(key):
        return key
    return _format_toml_str(key)


def _normalize_alias_username(raw: str) -> str:
    return raw.strip().strip("'\"").lstrip("@").lower()


def _sanitize_output_folder_name(username: str) -> str:
    clean = username.strip().lstrip("@")
    if not clean or not clean.strip("."):
        return FALLBACK_OUTPUT_FOLDER
    if clean.startswith("."):
        return f"@{clean}"
    return clean


def _parse_alias_users_input(raw_value: str) -> list[str] | None:
    stripped = raw_value.strip()
    if not stripped or stripped == "[]":
        return []

    inner = stripped
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1]

    users: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[,\s]+", inner):
        if not token:
            continue

        user = _normalize_alias_username(token)
        if not user or not user.strip(".") or not ALIAS_USERNAME_RE.match(user):
            return None

        if user not in seen:
            seen.add(user)
            users.append(user)

    return users


def _scan_bracket_delta(line: str) -> int:
    delta = 0
    in_quote: str | None = None
    escaped = False

    for ch in line:
        if escaped:
            escaped = False
            continue

        if in_quote == '"' and ch == "\\":
            escaped = True
            continue

        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue

        if ch in ('"', "'"):
            in_quote = ch

        elif ch == "#":
            break

        elif ch == "[":
            delta += 1

        elif ch == "]":
            delta -= 1
    return delta


def _parse_assignment_key(assignment_text: str) -> str | None:
    try:
        parsed = tomllib.loads(assignment_text)
    except tomllib.TOMLDecodeError:
        return None
    if len(parsed) != 1:
        return None
    return next(iter(parsed.keys()))


def _find_aliases_section_bounds(lines: list[str]) -> tuple[int, int] | None:
    start_idx: int | None = None

    for idx, line in enumerate(lines):
        if start_idx is None:
            if ALIAS_SECTION_HEADER_RE.match(line):
                start_idx = idx
        elif ANY_SECTION_HEADER_RE.match(line):
            return start_idx, idx

    if start_idx is not None:
        return start_idx, len(lines)
    return None


def _update_aliases_in_toml(content: str, target: str, users: list[str]) -> str:
    lines = content.splitlines(keepends=True)
    new_line = (
        f"{_format_toml_key(target)} = "
        f"[{', '.join(_format_toml_str(u) for u in users)}]\n"
        if users
        else ""
    )
    bounds = _find_aliases_section_bounds(lines)

    if bounds is None:
        if not users:
            tomllib.loads(content)
            return content
        sep = "" if (not content or content.endswith("\n")) else "\n"
        prefix = "" if not content else "\n"
        new_content = f"{content}{sep}{prefix}[aliases]\n{new_line}"
        tomllib.loads(new_content)
        return new_content

    sec_start, sec_end = bounds
    body = lines[sec_start + 1 : sec_end]
    match_span: tuple[int, int] | None = None
    idx = 0

    while idx < len(body):
        stripped = body[idx].lstrip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue

        block_start = idx
        depth = _scan_bracket_delta(body[idx])
        idx += 1

        while idx < len(body) and depth > 0:
            depth += _scan_bracket_delta(body[idx])
            idx += 1

        if _parse_assignment_key("".join(body[block_start:idx])) == target:
            match_span = (block_start, idx)
            break

    if match_span is not None:
        b_start, b_end = match_span
        replacement = [new_line] if new_line else []
        updated_body = body[:b_start] + replacement + body[b_end:]
    elif new_line:
        insert_at = len(body)

        while insert_at > 0 and not body[insert_at - 1].strip():
            insert_at -= 1

        if insert_at > 0 and not body[insert_at - 1].endswith("\n"):
            body[insert_at - 1] += "\n"

        updated_body = body[:insert_at] + [new_line] + body[insert_at:]
    else:
        updated_body = body

    new_content = "".join(lines[: sec_start + 1] + updated_body + lines[sec_end:])
    tomllib.loads(new_content)
    return new_content


def _parse_size(size_str: str) -> int:
    raw = size_str.upper().strip()

    try:
        if raw.endswith("GB"):
            return int(float(raw[:-2]) * BYTES_PER_GB)

        if raw.endswith("MB"):
            return int(float(raw[:-2]) * BYTES_PER_MB)

        if raw.endswith("KB"):
            return int(float(raw[:-2]) * BYTES_PER_KB)

        if raw.endswith("B"):
            return int(raw[:-1])

        return int(raw)
    except ValueError as err:
        raise InputError(f"Invalid size format: {size_str}") from err


def format_size(num_bytes: int) -> str:
    if num_bytes >= BYTES_PER_GB:
        return f"{num_bytes / BYTES_PER_GB:.2f} GB"

    if num_bytes >= BYTES_PER_MB:
        return f"{num_bytes / BYTES_PER_MB:.2f} MB"

    if num_bytes >= BYTES_PER_KB:
        return f"{num_bytes / BYTES_PER_KB:.2f} KB"

    return f"{num_bytes} B"


def get_config_dir() -> Path:
    if is_termux():
        base = Path(os.environ.get("HOME", "/data/data/com.termux/files/home"))
        return base / ".config" / "ttdl"

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "ttdl"
        return Path.home() / ".config" / "ttdl"

    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "ttdl"
    return Path.home() / ".config" / "ttdl"


def get_cache_dir() -> Path:
    if is_termux():
        base = Path(os.environ.get("HOME", "/data/data/com.termux/files/home"))
        return base / ".cache" / "ttdl"

    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return Path(local_appdata) / "ttdl"
        return Path.home() / ".cache" / "ttdl"

    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg) / "ttdl"
    return Path.home() / ".cache" / "ttdl"


def get_default_downloads_dir() -> Path:
    if is_termux():
        return Path("/storage/emulated/0/Download/ttdl")

    if sys.platform not in ("win32", "darwin"):
        xdg_dl = os.environ.get("XDG_DOWNLOAD_DIR")
        if xdg_dl and os.path.isdir(xdg_dl):
            return Path(xdg_dl) / "ttdl"

    return Path.home() / "Downloads" / "ttdl"


def get_active_config_path(workspace_dir: Path | None = None) -> Path:
    if workspace_dir and (workspace_dir / "config.toml").is_file():
        return workspace_dir / "config.toml"

    cwd_cfg = Path.cwd() / "config.toml"
    if cwd_cfg.is_file():
        return cwd_cfg

    return get_config_dir() / "config.toml"


@dataclass
class AppConfig:
    workspace_dir: Path = field(default_factory=Path.cwd)
    config_dir: Path = field(init=False)
    cache_dir: Path = field(init=False)
    cfg_path: Path = field(init=False)
    downloads_dir: Path = field(init=False)
    tmp_dir: Path = field(init=False)
    logs_dir: Path = field(init=False)
    session_dir: Path = field(init=False)
    json_dir: Path = field(init=False)

    # General constraints
    min_video_height: int = 1080
    max_video_duration: int = 0

    # Playwright / Scraper
    scroll_wait_ms: int = 5000
    max_stale_scrolls: int = 10
    manual_wait_rounds: int = 60
    manual_wait_interval_ms: int = 5000
    scraper_max_retries: int = 3

    # Download constraints
    min_file_size: str = "100KB"
    max_file_size: str = "30MB"
    min_file_size_bytes: int = 100_000
    max_file_size_bytes: int = 30_000_000
    download_timeout: int = 60
    download_chunk_size: int = 65536
    download_max_retries: int = 3

    # Browser
    browser_executable: str | None = None

    # Output path aliases (target -> list of normalized usernames)
    output_aliases: dict[str, list[str]] = field(default_factory=dict)
    _alias_lookup: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.config_dir = get_config_dir()
        self.cache_dir = get_cache_dir()
        self.cfg_path = get_active_config_path(self.workspace_dir)
        self.downloads_dir = get_default_downloads_dir()

        self.tmp_dir = self.cache_dir / "tmp"
        self.logs_dir = self.cache_dir / "logs"
        self.session_dir = self.cache_dir / "sessions"
        self.json_dir = self.cache_dir / "json"

        self._load_toml()
        self._ensure_folders()

    def _ensure_folders(self) -> None:
        folders = (
            self.downloads_dir,
            self.tmp_dir,
            self.logs_dir,
            self.session_dir,
            self.json_dir,
            self.config_dir,
        )
        for folder in folders:
            with contextlib.suppress(OSError):
                folder.mkdir(parents=True, exist_ok=True)

    def _load_scraper_section(self, section: dict[str, Any]) -> None:
        self.min_video_height = section.get("min_video_height", self.min_video_height)
        self.max_video_duration = section.get(
            "max_video_duration", self.max_video_duration
        )
        self.scroll_wait_ms = section.get("scroll_wait_ms", self.scroll_wait_ms)
        self.max_stale_scrolls = section.get(
            "max_stale_scrolls", self.max_stale_scrolls
        )
        self.manual_wait_rounds = section.get(
            "manual_wait_rounds", self.manual_wait_rounds
        )
        self.manual_wait_interval_ms = section.get(
            "manual_wait_interval_ms", self.manual_wait_interval_ms
        )
        self.scraper_max_retries = section.get(
            "scraper_max_retries", self.scraper_max_retries
        )

    def _load_download_section(self, section: dict[str, Any]) -> None:
        if "min_file_size" in section:
            self.min_file_size = str(section["min_file_size"])
            self.min_file_size_bytes = _parse_size(self.min_file_size)

        if "max_file_size" in section:
            self.max_file_size = str(section["max_file_size"])
            self.max_file_size_bytes = _parse_size(self.max_file_size)

        if section.get("download_dir"):
            self.downloads_dir = Path(os.path.expanduser(str(section["download_dir"])))

        self.download_timeout = section.get("timeout", self.download_timeout)
        self.download_chunk_size = section.get("chunk_size", self.download_chunk_size)
        self.download_max_retries = section.get(
            "max_retries", self.download_max_retries
        )

    def _load_browser_section(self, section: dict[str, Any]) -> None:
        self.browser_executable = section.get("executable") or None

    def _load_aliases_section(self, section: dict[str, Any]) -> None:
        for target_raw, raw_users in section.items():
            target = str(target_raw).strip()
            if not target:
                continue

            items = (
                raw_users
                if isinstance(raw_users, list)
                else ([raw_users] if isinstance(raw_users, str) else [])
            )
            users: list[str] = []
            seen: set[str] = set()
            for raw_user in items:
                user = _normalize_alias_username(str(raw_user))
                if not user or not user.strip(".") or user in seen:
                    continue
                seen.add(user)
                users.append(user)
                self._alias_lookup[user] = target

            if users:
                self.output_aliases[target] = users

    def resolve_output_dir(self, username: str) -> Path:
        clean = username.strip().lstrip("@")
        mapped = self._alias_lookup.get(clean.lower())
        if not mapped:
            return self.downloads_dir / _sanitize_output_folder_name(clean)

        target_path = Path(os.path.expanduser(mapped))
        if target_path.is_absolute():
            return target_path
        return self.downloads_dir / target_path

    def _load_toml(self) -> None:
        self.downloads_dir = get_default_downloads_dir()
        self.output_aliases = {}
        self._alias_lookup = {}
        if not self.cfg_path.exists():
            self.reset_config()

        try:
            with open(self.cfg_path, "rb") as f:
                data = tomllib.load(f)
        except (tomllib.TOMLDecodeError, OSError):
            return

        if "scraper" in data:
            self._load_scraper_section(data["scraper"])

        if "download" in data:
            self._load_download_section(data["download"])

        if "browser" in data:
            self._load_browser_section(data["browser"])

        if "aliases" in data and isinstance(data["aliases"], dict):
            self._load_aliases_section(data["aliases"])

    def reset_config(self) -> None:
        with contextlib.suppress(OSError):
            self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
            self.cfg_path.write_text(DEFAULT_TOML_CONTENT, encoding="utf-8")

    def get_setting(self, key: str) -> Any:
        raw = key.strip()
        if raw == "aliases":
            return "\n".join(
                f"{k} = {', '.join(v)}" for k, v in self.output_aliases.items()
            )

        if raw.startswith("aliases."):
            target = raw[len("aliases.") :].strip()
            if target in self.output_aliases:
                return ",".join(self.output_aliases[target])
            return None

        normalized_key = raw.split(".")[-1].strip()
        if normalized_key not in CONFIG_SCHEMA:
            return None

        attr = CONFIG_ATTR_MAP.get(normalized_key, normalized_key)
        val = getattr(self, attr, None)

        if isinstance(val, Path):
            return str(val)

        if normalized_key == "executable" and val is None:
            return ""

        return val

    def set_setting(self, raw_key: str, raw_value: str) -> bool:
        raw = raw_key.strip()
        if raw.startswith("aliases."):
            target = raw[len("aliases.") :].strip()
            if not target:
                return False

            users = _parse_alias_users_input(raw_value)
            if users is None:
                return False

            if not self.cfg_path.exists():
                self.reset_config()

            content = self.cfg_path.read_text(encoding="utf-8")
            try:
                new_content = _update_aliases_in_toml(content, target, users)
            except tomllib.TOMLDecodeError:
                return False

            self.cfg_path.write_text(new_content, encoding="utf-8")
            self._load_toml()
            self._ensure_folders()
            return True

        normalized_key = raw.split(".")[-1].strip()
        if normalized_key not in CONFIG_SCHEMA:
            return False

        section, target_type = CONFIG_SCHEMA[normalized_key]
        try:
            if target_type is int:
                rendered = str(int(raw_value))
            else:
                rendered = f'"{str(raw_value).strip(chr(39) + chr(34))}"'
        except ValueError:
            return False

        if not self.cfg_path.exists():
            self.reset_config()

        content = self.cfg_path.read_text(encoding="utf-8")
        pattern = rf"(?m)^(\s*{re.escape(normalized_key)}\s*=\s*).*$"

        if re.search(pattern, content):
            new_content = re.sub(pattern, rf"\g<1>{rendered}", content)
        else:
            sec_pattern = rf"(?m)^(\[{re.escape(section)}\]\s*)$"
            if re.search(sec_pattern, content):
                new_content = re.sub(
                    sec_pattern, rf"\1{normalized_key} = {rendered}\n", content
                )
            else:
                new_content = (
                    content + f"\n[{section}]\n{normalized_key} = {rendered}\n"
                )

        self.cfg_path.write_text(new_content, encoding="utf-8")
        self._load_toml()
        self._ensure_folders()
        return True

    def validate_dependencies(self, require_ffmpeg: bool = False) -> None:
        for pattern in TMP_CLEAN_PATTERNS:
            for f in self.tmp_dir.glob(pattern):
                with contextlib.suppress(OSError):
                    f.unlink(missing_ok=True)

        if require_ffmpeg:
            for binary in ("ffmpeg", "ffprobe"):
                if not shutil.which(binary):
                    raise DependencyError(
                        f"Required binary '{binary}' not found in PATH"
                    )


def open_config_editor(cfg_path: Path) -> None:
    if not cfg_path.exists():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(DEFAULT_TOML_CONTENT, encoding="utf-8")

    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if editor:
        subprocess.run([editor, str(cfg_path)], check=False)
        return

    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile(str(cfg_path))
                return
            except OSError:
                pass
        subprocess.run(["notepad.exe", str(cfg_path)], check=False)
        return

    if sys.platform == "darwin":
        subprocess.run(["open", str(cfg_path)], check=False)
        return

    for ed in ("xdg-open", "nano", "vi"):
        if shutil.which(ed):
            subprocess.run([ed, str(cfg_path)], check=False)
            return


def _purge_file(p: Path) -> tuple[int, int]:
    with contextlib.suppress(OSError):
        if p.is_file():
            size = p.stat().st_size
            p.unlink(missing_ok=True)
            return 1, size

    return 0, 0


def _purge_directory_contents(d: Path) -> tuple[int, int]:
    if not d.exists():
        return 0, 0

    removed = 0
    freed = 0

    for root, dirs, files in os.walk(d, topdown=False):
        for name in files:
            r, b = _purge_file(Path(root) / name)
            removed += r
            freed += b

        for name in dirs:
            with contextlib.suppress(OSError):
                (Path(root) / name).rmdir()

    return removed, freed


def _clean_glob_patterns(directory: Path, patterns: tuple[str, ...]) -> tuple[int, int]:
    if not directory.exists():
        return 0, 0

    removed = 0
    freed = 0
    for pat in patterns:
        for matched_file in directory.glob(pat):
            r, b = _purge_file(matched_file)
            removed += r
            freed += b

    return removed, freed


def clean_cache(
    config: AppConfig, clean_all: bool = False, clean_json: bool = False
) -> tuple[int, int]:
    files_removed = 0
    bytes_freed = 0

    def _track(count: int, bytes_count: int) -> None:
        nonlocal files_removed, bytes_freed
        files_removed += count
        bytes_freed += bytes_count

    if clean_all or clean_json:
        _track(*_clean_glob_patterns(config.json_dir, ("*.json",)))

    if clean_json and not clean_all:
        return files_removed, bytes_freed

    _track(*_clean_glob_patterns(config.tmp_dir, TMP_CLEAN_PATTERNS))
    _track(*_clean_glob_patterns(config.logs_dir, LOG_CLEAN_PATTERNS))

    if config.session_dir.exists():
        _track(*_purge_directory_contents(config.session_dir))

    if clean_all and config.config_dir.exists():
        for cfg_name in CONFIG_CLEAN_FILES:
            _track(*_purge_file(config.config_dir / cfg_name))

    return files_removed, bytes_freed
