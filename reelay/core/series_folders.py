"""Conservative TV/anime folder identity checks.

A later yearly batch may have a 2026 release year but belong to a TV show
whose TMDB first air year is 2020/2023. A candidate directory is NOT proof of
identity: only an exact normalized canonical title, known years where the new
batch year is *later* than the existing root year, and a unique candidate may
be reused automatically. Anything ambiguous (year unknown, older/equal-year
rematch, different TMDB ID, competing same-title roots) requires the user to
choose an existing final folder. Never delete or rewrite any cloud files.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from . import tmdb

# Only explicitly season-marked names are eligible for alternate TMDB lookup.
# A trailing bare digit (e.g. 沧元图3) or a subtitle (慕兰之战) is ambiguous
# and only triggers a duplicate-folder warning, not automatic identity changes.
_EXPLICIT_SEASON = re.compile(
    r"^(?P<base>.+?)\s*(?:[-_—·\s]+)?"
    r"(?:年番\s*[0-9一二三四五六七八九十]+|"
    r"第\s*[0-9一二三四五六七八九十]+\s*季|"
    r"Season[\s._-]*[0-9]{1,2}|S[0-9]{1,2})\s*$",
    re.IGNORECASE,
)
_YEAR = re.compile(r"\s*\((?:19|20)[0-9]{2}\)\s*$")
_TMDB = re.compile(r"\s*\[tmdbid=(\d+)\]\s*$", re.IGNORECASE)
_SUBTITLE = re.compile(r"^(.{3,})[：:]\s*[^：:]+$")
_TRAILING_PART = re.compile(r"^([\u4e00-\u9fff]{3,})[2-9]$")


def seasonal_base(title: str | None) -> str | None:
    """Strong base-title alias only when a *named* season suffix is explicit."""
    matched = _EXPLICIT_SEASON.fullmatch((title or "").strip())
    if not matched:
        return None
    base = matched.group("base").strip(" _-—·:")
    return base if len(tmdb.normalize(base)) >= 2 else None


def folder_title(folder: str) -> tuple[str, str | None]:
    """Title and optional numeric TMDB ID from a MoviePilot-style show folder."""
    text = (folder or "").strip()
    match = _TMDB.search(text)
    mid = match.group(1) if match else None
    if match:
        text = text[:match.start()].strip()
    text = _YEAR.sub("", text).strip()
    return text, mid


def possible_series_family(title: str | None) -> str | None:
    """Weak human-review hint; NEVER use this to assign a TMDB ID."""
    text = (title or "").strip()
    base = seasonal_base(text)
    if base:
        return base
    colon = _SUBTITLE.fullmatch(text)
    if colon:
        return colon.group(1).strip()
    numeric = _TRAILING_PART.fullmatch(text)
    if numeric:
        return numeric.group(1).strip()
    return None


def suspicious_siblings(intended: str, existing: Iterable[str]) -> list[str]:
    """List possible duplicate series roots; do not merge based on this list.

    If the expected exact directory exists there is nothing new to create.
    Different TMDB IDs remain ambiguous (never silently treated as equal).
    """
    names = [name for name in existing if isinstance(name, str)]
    if intended in names:
        return []
    target, _ = folder_title(intended)
    normalized = tmdb.normalize(target)
    family = tmdb.normalize(possible_series_family(target))
    if not normalized:
        return []
    out = []
    for name in names:
        candidate, _ = folder_title(name)
        other = tmdb.normalize(candidate)
        other_family = tmdb.normalize(possible_series_family(candidate))
        if not other or name == intended:
            continue
        if (other == normalized
                or family and other == family
                or other_family and other_family == normalized
                or family and other_family and family == other_family):
            out.append(name)
    return sorted(set(out), key=lambda x: (len(x), x))[:8]


def _folder_year(name: str) -> int | None:
    """Use the year in a recognized work-folder suffix, not a yearly batch."""
    title = _TMDB.sub("", (name or "").strip()).strip()
    match = _YEAR.search(title)
    return int(match.group(0).strip(" ()")) if match else None


def choose_existing_root(intended: str, entries: Iterable[dict]) -> dict:
    """Choose one existing series root only when identity is defensible.

    Prefer equal TMDB IDs. Without both IDs, allow an exact normalized
    canonical name AND either an equal known year or a *later* yearly batch
    year (e.g. 2026 batch for a 2020 ongoing show folder). An unknown year,
    a batch year not after the folder year, or a short name/subtitle/bare
    suffix never gets an automatic merge. Competing same-title roots require
    human review. Returned cloud IDs are read-only references.
    """
    rows = [row for row in entries if row.get("is_dir") and row.get("name")]
    names = [row["name"] for row in rows]
    if intended in names:
        return {"root": None, "suspicious": []}
    target, target_id = folder_title(intended)
    target_name, target_year = tmdb.normalize(target), _folder_year(intended)
    strong = []
    for row in rows:
        label = row["name"]
        text, rid = folder_title(label)
        normalized, yr = tmdb.normalize(text), _folder_year(label)
        same_id = bool(target_id and rid and target_id == rid)
        compatible_id = not (target_id and rid and target_id != rid)
        exact_year = bool(target_year and yr and target_year == yr)
        later_batch = bool(target_year and yr and target_year > yr)
        if same_id or (compatible_id and target_name and normalized == target_name
                       and (exact_year or later_batch)):
            strong.append(row)
    suspicious = suspicious_siblings(intended, names)
    if len(strong) == 1:
        # If multiple visually related roots exist, let the user choose;
        # do not silently select one and create further split directories.
        competing = [name for name in suspicious if name != strong[0]["name"]]
        if not competing:
            return {"root": strong[0], "suspicious": []}
    return {"root": None, "suspicious": sorted(set(
        [*suspicious, *[row["name"] for row in strong]]
    ))[:8]}


def inspect_series_parent(
    storage, base_cid: str, relative_category: str, intended_work_folder: str,
) -> dict:
    """Inspect the immediate show directories under a known save category."""
    fs = storage.library()
    parent = str(base_cid)
    category = [p for p in (relative_category or "").split("/") if p]
    if len(category) > 6 or any(p in (".", "..") for p in category):
        raise ValueError("分类路径异常，停止自动创建作品目录")
    for piece in category:
        rows = fs.iterdir(parent)
        matched = [entry for entry in rows if entry.get("is_dir") and entry.get("name") == piece]
        if not matched:
            return {"root": None, "suspicious": []}
        if len(matched) != 1:
            raise ValueError("分类路径存在重复同名文件夹，停止自动创建作品目录")
        parent = str(matched[0]["id"])
    return choose_existing_root(intended_work_folder, fs.iterdir(parent))


def check_existing_series_root(
    storage, base_cid: str, relative_category: str, intended_work_folder: str,
) -> list[str]:
    """Read-only scan of a *specific* media category's immediate show folders.

    Does not create directories. Never scans unrelated cloud roots recursively.
    A missing category means there can be no sibling conflict yet.
    Cloud read errors are propagated: callers must not treat them as "empty".
    """
    fs = storage.library()
    parent = str(base_cid)
    category = [p for p in (relative_category or "").split("/") if p]
    if len(category) > 6 or any(p in (".", "..") for p in category):
        raise ValueError("分类路径异常，停止自动创建作品目录")
    for piece in category:
        entries = fs.iterdir(parent)
        matches = [entry for entry in entries if entry.get("is_dir") and entry.get("name") == piece]
        if not matches:
            return []
        if len(matches) != 1:
            raise ValueError("分类路径存在重复文件夹，停止自动创建作品目录")
        parent = str(matches[0]["id"])
    sibling_rows = fs.iterdir(parent)
    names = [entry["name"] for entry in sibling_rows if entry.get("is_dir") and entry.get("name")]
    return suspicious_siblings(intended_work_folder, names)
