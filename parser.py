"""Parsing utilities for EhViewer .ehviewer (SpiderInfo) metadata and filenames."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

WINDOWS_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
GID_PREFIX_RE = re.compile(r"^(\d+)-")


@dataclass
class MangaItem:
    """Represents one downloaded manga folder on the Android device."""

    folder_name: str
    remote_path: str
    gid: str = ""
    title: str = ""
    start_page: int = -1       # 0-based index from .ehviewer; -1 if unavailable
    pages: int = 0             # total pages from .ehviewer
    size_kb: int = 0           # approximate size from `du -sk`
    file_count: int = 0        # file count in directory
    info_format: str = "missing"  # "VERSION2", "VERSION1", "other", "missing"
    status: str = ""           # UI status text
    migrated: bool = False
    error: str = ""
    token: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def read_page(self) -> int:
        """1-based current page number shown in EhViewer UI."""
        if self.start_page < 0:
            return 0
        return self.start_page + 1

    @property
    def progress(self) -> float:
        """Reading progress in [0.0, 1.0]."""
        if self.info_format not in ("VERSION2", "VERSION1") or self.pages <= 0 or self.start_page < 0:
            return 0.0
        return min(1.0, (self.start_page + 1) / self.pages)

    @property
    def progress_percent(self) -> float:
        return self.progress * 100.0

    @property
    def is_unread(self) -> bool:
        return self.info_format in ("VERSION2", "VERSION1") and self.start_page <= 0

    @property
    def has_valid_progress(self) -> bool:
        return self.info_format in ("VERSION2", "VERSION1") and self.pages > 0 and self.start_page >= 0

    def matches_threshold(self, threshold_percent: float, exclude_unread: bool = True) -> bool:
        if self.migrated or not self.has_valid_progress:
            return False
        if exclude_unread and self.is_unread:
            return False
        return self.progress_percent + 1e-9 >= threshold_percent

    @property
    def size_bytes_approx(self) -> int:
        return self.size_kb * 1024


def split_folder_name(folder_name: str) -> tuple[str, str]:
    """Extract (gid, title) from typical EhViewer folder name '<gid>-<title>'."""
    m = GID_PREFIX_RE.match(folder_name)
    if m:
        gid = m.group(1)
        title = folder_name[m.end():].strip() or folder_name
        return gid, title
    if folder_name.isdigit():
        return folder_name, folder_name
    return "", folder_name


def parse_ehviewer_header(lines: list[str]) -> dict:
    """Parse SpiderInfo V2 or V1 header lines from `.ehviewer`.

    V2 format (SpiderInfo.java):
        0: VERSION2
        1: startPage (hex, 0-based)
        2: gid
        3: token
        4: "1"
        5: previewPages
        6: previewPerPage
        7: pages (decimal)

    V1 format:
        0: startPage (hex, 0-based)
        1: gid
        2: token
        3: "1"
        4: previewPages
        5: pages (decimal)
    """
    cleaned = [line.strip() for line in lines if line is not None]
    if not cleaned:
        return {"format": "missing"}

    first = cleaned[0]
    if first == "VERSION2":
        if len(cleaned) < 8:
            return {"format": "other"}
        try:
            start_page = max(0, int(cleaned[1], 16))
            gid = cleaned[2]
            token = cleaned[3]
            pages = int(cleaned[7])
            if pages <= 0:
                return {"format": "other"}
            return {
                "format": "VERSION2",
                "start_page": start_page,
                "gid": gid,
                "token": token,
                "pages": pages,
            }
        except ValueError:
            return {"format": "other"}

    # Try V1 fallback (first line is lowercase hex startPage)
    if re.fullmatch(r"[0-9a-fA-F]+", first) and len(cleaned) >= 6:
        try:
            start_page = max(0, int(first, 16))
            gid = cleaned[1]
            token = cleaned[2]
            pages = int(cleaned[5])
            if gid.isdigit() and pages > 0:
                return {
                    "format": "VERSION1",
                    "start_page": start_page,
                    "gid": gid,
                    "token": token,
                    "pages": pages,
                }
        except ValueError:
            pass

    return {"format": "other"}


def sanitize_windows_name(name: str, max_len: int = 180) -> str:
    """Convert a remote Android folder name into a safe Windows directory name."""
    cleaned = WINDOWS_ILLEGAL_CHARS.sub("_", name)
    cleaned = cleaned.rstrip(" .")
    if not cleaned:
        cleaned = "untitled"
    if cleaned.upper() in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_len:
        # Preserve GID prefix if present
        m = GID_PREFIX_RE.match(cleaned)
        if m:
            prefix = m.group(0)
            cleaned = (prefix + cleaned[len(prefix):][: max_len - len(prefix)]).rstrip(" .")
        else:
            cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or "untitled"


def format_size(num_bytes: int | float) -> str:
    """Human-readable file size."""
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def compute_local_dir_stats(directory: Path) -> tuple[int, int]:
    """Return (file_count, total_bytes) for all regular files under `directory`."""
    count = 0
    total = 0
    if not directory.is_dir():
        return 0, 0
    for p in directory.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
                count += 1
        except OSError:
            continue
    return count, total
