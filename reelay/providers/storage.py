"""115 转存：独占暂存目录、持久化清单、完整读回核验。

prepare 只创建暂存目录并枚举分享；save 只发送一次转存请求；reconcile
只读核验。调用方必须先持久化清单和 receiving 状态，才能调用 save。

除转存外，存储 Provider 还给其他扩展提供：``library()`` 整理用的网盘接口（建目录、改名、移动、删除、
读属性）、``inspect_share()`` 只读查询分享、``browse()`` 浏览目录（管理台选目录）、``ready()`` 凭证是否就绪。
选集规则（``ShareStorage``）与 115 无关，模拟存储（``providers/dryrun.py``）共用它。

鉴权分工（混合鉴权）：
- 分享枚举（P115ShareFileSystem）与 share_receive 转存、列目录/读属性：cookie；
- 建目录、改名、移动、删除：走凭证中心（优先 OAuth open API，确定没有发出时回退 cookie webapi）。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.error import HTTPError

from ..core import ai, assist, runtime
from ..core.auth115 import AUTH_ERRNOS, OPEN_AUTH_CODES, get_store, is_auth_error
from ..core.contracts import (AlreadyStored, NeedsManual, PipelineContext, ShareUnavailable, StorageBusy,
                              TransferRejected, TransferUncertain)
from ..core.io import run_blocking
from ..core.registry import register
from ..core.media import (episode_of, is_extra, is_video, resolution_label,
                          resolution_rank, season_of, summarize_pairs, variety_episode)


# 电影分享中小于最大文件该比例的视频视为花絮/样片。
MOVIE_EXTRA_RATIO = 0.15
# 预告、样片、花絮不会有这么大：电影分享按文件名全像花絮时，至少这么大的仍当作正片候选。
MOVIE_MIN_SIZE = 1 << 30
# 115 接受转存后在后台陆续落地文件（实测 23 集的分享 5 秒后一个都没到），期间目录列表可能不全或不稳定：
# 核验不通过时退避重查，最多等这么久，仍不通过交给只读核验与人工。
LANDING_WAIT = 180.0
_sleep = time.sleep


def _response_text(response: Any, limit: int = 300) -> str:
    """115 接口回应的原文（JSON，过长时截断），写进任务轨迹。"""
    text = json.dumps(response, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + '…'


def _await_landing(verify):
    deadline = time.monotonic() + LANDING_WAIT
    delay = 2.0
    while True:
        try:
            return verify()
        except TransferUncertain:
            if time.monotonic() + delay > deadline:
                raise
            _sleep(delay)
            delay = min(delay * 1.5, 20.0)
# 分段电影（CD1/CD2、上下部）：只能整体转存，不能只选一段。
_MULTIPART_RE = re.compile(r'(?i)(?<![a-z])(?:cd|disc|disk|part|pt)[ ._\-]*\d|[上下]部|[上下]集')


def _movie_choice_problem(videos: list[dict], chosen: str, parsed) -> str | None:
    if any(_MULTIPART_RE.search(x.get('name', '')) for x in videos):
        return '电影分享疑似分段（CD1/CD2、上下部），不能只选一个文件'
    rank = resolution_rank(chosen)
    if rank < max(resolution_rank(x.get('name', '')) for x in videos) and rank != resolution_rank(parsed.resolution):
        return f'方案选择的「{chosen}」不是清晰度最高的版本，也不是消息所写的清晰度'
    return None


# A virtual choice for ONLY video files located directly in the share root.
# Selecting the root must never include unrelated nested movie folders.
SHARE_ROOT_DIRECT = "__share_root_direct__"


def _share_file_ancestors(item: dict) -> list[str]:
    """Immutable source folder ancestry, outermost to immediate parent."""
    ids = item.get("share_ancestor_ids")
    if isinstance(ids, list):
        return [str(value) for value in ids]
    parent = str(item.get("share_folder_id") or "root")
    return [] if parent == "root" else [parent]


def share_folder_choices(video_items: list[dict]) -> list[dict]:
    """Complete folder tree instead of grouping everything under top-level wrapper.

    Folder rows with count=0 are visible but not selectable. Every folder can
    include its descendants, while the virtual root-direct choice contains
    only files directly in the share root. The provider must fully paginate
    every traversed directory or raise, never return a partial successful list.
    """
    buckets: dict[str, dict] = {}

    def add(cid: str, path: str) -> dict:
        entry = buckets.setdefault(cid, {
            "folder_id": cid, "path": path or "分享根目录（仅当前层）",
            "count": 0, "direct_count": 0,
            "episodes": set(), "unrecognized": 0, "samples": [],
        })
        if path and entry["path"] != path:
            raise NeedsManual("分享文件夹 ID 的目录路径不一致，不能安全选择")
        return entry

    for item in video_items:
        if item.get("is_dir"):
            folder_id = str(item.get("id") or "")
            if folder_id:
                add(folder_id, str(item.get("share_path") or item.get("name") or ""))
            continue
        name = item.get("name", "")
        if not is_video(name) or is_extra(name):
            continue
        ancestors = _share_file_ancestors(item)
        segments = [p for p in str(item.get("share_path") or "").split("/") if p]
        if ancestors and len(ancestors) != len(segments):
            # Mock/legacy clients may only supply top folder ID and a full
            # display path. Use the full path to display that exact choice.
            segments = [str(item.get("share_path") or "")]
        ids = ancestors if ancestors else [SHARE_ROOT_DIRECT]
        season, ep = episode_of(name)
        if season is None:
            season = season_of(item.get("share_path") or "") or 1
        for i, cid in enumerate(ids):
            path = "/".join(segments[:i + 1]) if ancestors else ""
            entry = add(cid, path)
            entry["count"] += 1
            if len(entry["samples"]) < 6:
                entry["samples"].append({"name": name,
                                         "path": "/".join(filter(None, [item.get("share_path") or "", name])),
                                         "size": item.get("size")})
            if i == len(ids) - 1:
                entry["direct_count"] += 1
            if ep is None:
                entry["unrecognized"] += 1
            else:
                entry["episodes"].add((season, ep))
    result = []
    for entry in buckets.values():
        result.append({**entry,
                       "episodes": [list(pair) for pair in sorted(entry["episodes"])],
                       "selectable": entry["count"] > 0})
    return sorted(result, key=lambda entry: entry["path"].casefold())


def _overlapping_share_versions(video_items: list[dict], parsed) -> list[str]:
    """Identify same season/episode in distinct actual source folders."""
    candidates = [x for x in video_items if is_video(x.get("name", "")) and not is_extra(x.get("name", ""))]
    folders = share_folder_choices(candidates)
    if len(folders) <= 1:
        return []
    if parsed.media_type == "movie" and not parsed.episodes:
        return list(dict.fromkeys(x.get("share_path") or "分享根目录" for x in candidates))
    seen: dict[tuple[int, int], str] = {}
    overlap: set[str] = set()
    for item in candidates:
        season, ep = episode_of(item.get("name", ""))
        if ep is None:
            continue
        season = season if season is not None else season_of(item.get("share_path") or "") or parsed.season or 1
        # Only the immediate source folder can establish a version boundary.
        parent = str(item.get("share_folder_id") or "root")
        old = seen.get((season, ep))
        if old is not None and old != parent:
            overlap.update((old, parent))
        else:
            seen[(season, ep)] = parent
    return list(dict.fromkeys(
        item.get("share_path") or "分享根目录"
        for item in candidates if str(item.get("share_folder_id") or "root") in overlap
    ))


def share_video_choices(items: list[dict], parsed) -> list[dict]:
    """Read-only exact-file choices for a user-requested single episode.

    Include unnumbered neighboring videos for transparency but never make
    them selectable. Selecting an ID is only a request: the real transfer
    enumerates the share and validates its immutable identity again.
    """
    if parsed.media_type not in ("tv", "anime") or len(parsed.episodes) != 1:
        return []
    requested = parsed.episodes[0]
    season = parsed.season or 1
    choices = []
    for item in items:
        if not is_video(item.get("name", "")) or is_extra(item.get("name", "")):
            continue
        file_season, episode = episode_of(item["name"])
        folder_season = season_of(item.get("share_path") or "")
        if episode not in (None, requested):
            continue
        if file_season is not None and file_season != season:
            continue
        if folder_season is not None and folder_season != season:
            continue
        choices.append({
            "file_id": str(item["id"]), "name": item["name"],
            "path": str(item.get("share_path") or ""),
            "size": item.get("size"), "episode": episode,
            "selectable": episode == requested and type(item.get("size")) is int
                          and item["size"] > 0,
        })
        if len(choices) > 500:
            raise NeedsManual("此分享的单集候选超过 500 个，无法安全显示完整源文件，请选择更具体的分享")
    return sorted(choices, key=lambda c: (not c["selectable"], c["path"].casefold(), c["name"].casefold()))


def _select_video_items(video_items: list[dict], parsed, *, stored=(), scope: str = 'share',
                        hints: dict | None = None, stored_variety_parts=(),
                        share_folder_id: str | None = None, share_folder_path: str | None = None,
                        required_latest: int | None = None, blocked_episodes=(),
                        share_file_id: str | None = None, share_file_name: str | None = None,
                        share_file_path: str | None = None, share_file_size: int | None = None,
                        only_episodes=()) -> dict:
    """确定本次转存的文件。分享清单是集数的事实来源，消息/LLM 给出的集数只作提示。

    返回 ``{'files', 'episodes', 'season', 'pairs'}``：每个文件带自己的季与集，``pairs`` 为
    本次转存的 ``[季, 集]``。消息指定了季时只取该季；没指定而分享跨多季时按文件名中的季号逐季
    转存，此时 ``season`` 为 None、``episodes`` 为各季集号的并集。无法确定时抛 NeedsManual（转存前
    停止），内容全部已入库时抛 AlreadyStored。``stored`` 为已入库的 ``[季, 集]``。

    ``hints`` 是 AI 在转人工前给出的方案（见 ``core/assist.py``），按同一套规则校验：只能补上文件名
    识别不出的季集、在跨多季又不能逐季转存时按消息选一季、丢掉同一季同一集清晰度不更高的多余版本、
    在电影多个正片候选中选清晰度最高（或与消息一致）的一个；与文件名冲突或校验不过照样转人工。
    """
    hints = hints or {}
    episodic = parsed.media_type in ('tv', 'anime') or bool(parsed.episodes)
    if only_episodes:
        if parsed.media_type not in ("tv", "anime") or not parsed.title:
            raise NeedsManual("人工指定补集仅支持已确认作品身份的剧集或动漫")
        if any(type(ep) is not int or not 1 <= ep <= 2000 for ep in only_episodes):
            raise NeedsManual("人工补集集号必须是 1～2000 的整数")
        if len(set(only_episodes)) > 100:
            raise NeedsManual("一次最多人工指定 100 集")
        # The task's selection is intentionally narrower than the original
        # Telegram message, which may describe an outdated/latest-only ep.
        scope = "message"
    if share_file_id:
        requested_single = list(only_episodes) if only_episodes else parsed.episodes
        if not episodic or len(requested_single) != 1:
            raise NeedsManual("精确选择源文件仅适用于已确认的单集任务")
        selected = [item for item in video_items
                    if not item.get("is_dir") and str(item.get("id") or "") == str(share_file_id)]
        if len(selected) != 1:
            raise NeedsManual("已选分享源文件 ID 不存在或不唯一，请重新浏览分享后选择")
        item = selected[0]
        if (item.get("name") != share_file_name
                or (item.get("share_path") or "") != (share_file_path or "")
                or type(item.get("size")) is not int
                or item["size"] != share_file_size):
            raise NeedsManual("分享源文件名称、路径或大小已变化，必须重新确认，绝不自动替换")
        file_season, file_ep = episode_of(item["name"])
        folder_season = season_of(item.get("share_path") or "")
        if file_ep != requested_single[0] or (file_season and file_season != (parsed.season or 1))                 or (folder_season and folder_season != (parsed.season or 1)):
            raise NeedsManual("选择的文件名无法核验为消息指定的集数，不能冒认或更名")
        video_items = selected
        share_folder_id = None
    if share_folder_id is not None:
        candidates = share_folder_choices(video_items)
        chosen = next((choice for choice in candidates if choice["folder_id"] == str(share_folder_id)), None)
        if chosen is None:
            raise NeedsManual("选中的分享版本文件夹已不存在或没有视频，请重新选择；禁止自动切换到其他版本")
        if share_folder_path and chosen["path"] != share_folder_path:
            raise NeedsManual("选中的分享版本文件夹名称已改变，请重新确认，禁止自动使用另一种 HDR 版本")
        video_items = [x for x in video_items
                       if (str(share_folder_id) in _share_file_ancestors(x)
                           if str(share_folder_id) != SHARE_ROOT_DIRECT
                           else not _share_file_ancestors(x))]
    # Resolve known episode identities BEFORE deciding whether two source
    # folders conflict. Old DoVi/HDR duplicates are irrelevant if that episode
    # was already verified on the destination drive. Only missing episodes
    # require a source-version choice. Never use this shortcut for variety
    # editions (upper/lower/bonus are independent content), unnumbered files,
    # conflicting season labels, or episodes quarantined as incorrect.
    stored_pairs = {(int(season), int(ep)) for season, ep in stored}
    blocked_pairs = {(int(season), int(ep)) for season, ep in blocked_episodes}
    requested = set(only_episodes or parsed.episodes) if scope == "message" else set()
    source_names = {item.get("name", "") for item in video_items}
    seen_stored: set[tuple[int, int]] = set()
    has_variety = any(variety_episode(item.get("name", ""))
                      for item in video_items if is_video(item.get("name", "")))
    if only_episodes and has_variety:
        raise NeedsManual("综艺具有上/下/加更等独立版本，不支持普通剧集的指定补集模式")
    # Long-running anime can keep one continuous episode numbering across
    # seasons ("沧元图3" S03E109 is library S01E109 when Season 01 already
    # holds E70-E108). Only remap when the user-chosen target season already
    # contains episodes overlapping this source season group, the share has
    # no files marked with the target season itself, and the requested
    # episode exists in that single overlapping group. Ambiguous or empty
    # targets stay fail-closed.
    remap_to_target: set[int] = set()
    if episodic and not has_variety and parsed.season is not None:
        target_present = {ep for s, ep in stored_pairs if s == parsed.season}
        source_seasons: dict[int, set[int]] = {}
        has_target_season = False
        for item in video_items:
            name = item.get("name", "")
            if not is_video(name) or is_extra(name):
                continue
            file_season, ep = episode_of(name)
            if ep is None:
                continue
            folder_season = season_of(item.get("share_path") or "")
            if (file_season is not None and folder_season is not None
                    and file_season != folder_season):
                continue
            source_season = file_season if file_season is not None else folder_season
            if source_season is None:
                continue
            if source_season == parsed.season:
                has_target_season = True
            source_seasons.setdefault(source_season, set()).add(ep)
        requested_eps = set(only_episodes or parsed.episodes or [])
        if target_present and not has_target_season and requested_eps:
            overlapping = [s for s, eps in source_seasons.items() if eps & target_present]
            if (len(overlapping) == 1
                    and requested_eps & source_seasons[overlapping[0]]):
                remap_to_target.add(overlapping[0])
    if episodic and not has_variety and (stored_pairs or requested):
        remaining = []
        for item in video_items:
            name = item.get("name", "")
            if not is_video(name) or is_extra(name):
                remaining.append(item)
                continue
            file_season, ep = episode_of(name)
            folder_season = season_of(item.get("share_path") or "")
            if ep is None or (file_season is not None and folder_season is not None
                              and file_season != folder_season):
                remaining.append(item)  # cannot infer or silently suppress it
                continue
            season = file_season or folder_season or parsed.season or 1
            if season in remap_to_target:
                season = parsed.season
            pair = (season, ep)
            if requested and ep not in requested:
                continue  # unrelated known historical episode in a latest-only share
            if pair in blocked_pairs:
                raise NeedsManual(f"目标 S{season:02d}E{ep:03d} 曾被标记为错片，"
                                  "需人工解除隔离后才允许重新转存")
            if pair in stored_pairs:
                seen_stored.add(pair)
                continue
            remaining.append(item)
        video_items = remaining
        if not any(is_video(item.get("name", "")) and not is_extra(item.get("name", ""))
                   for item in video_items):
            if seen_stored:
                label = "、".join(f"S{season:02d}E{ep:03d}"
                                 for season, ep in sorted(seen_stored)[:8])
                if len({season for season, _ in seen_stored}) > 1:
                    detail = f"分享内 {len({season for season, _ in seen_stored})} 季共 {len(seen_stored)} 集均已入库"
                else:
                    season = next(iter(seen_stored))[0]
                    detail = f"分享内第 {season} 季的 {len(seen_stored)} 集均已入库"
                raise AlreadyStored(f"{detail}（{label}），无需选择 DoVi/HDR 版本")
            if requested:
                raise NeedsManual(f"分享内未找到消息声明的集数 {sorted(requested)}")

    # A message requesting E11+E12 should not fail when E11 is already
    # stored and E12 is the only gap. Do not re-require stored episodes.
    missing_request = requested - {ep for _, ep in seen_stored}

    # Version conflicts now concern only NOT-YET-STORED episode files.
    # Choosing a wrapper is still unsafe if any missing episode appears
    # in several child version folders.
    multiple = _overlapping_share_versions(video_items, parsed)
    if multiple:
        missing = set()
        for item in video_items:
            file_season, ep = episode_of(item.get("name", ""))
            if ep is not None:
                missing.add((file_season or season_of(item.get("share_path") or "")
                             or parsed.season or 1, ep))
        label = "、".join(f"S{season:02d}E{ep:03d}"
                         for season, ep in sorted(missing)[:10])
        if share_folder_id is not None:
            raise NeedsManual(f"所选目录仍包含缺失集 {label} 的多个版本，请选择更具体的版本子文件夹")
        raise NeedsManual("缺失集 " + label + " 存在多个分享版本文件夹（"
                          + "、".join(multiple[:4]) + "），请为缺失集选择一个分享版本")
    # A share containing a correctly labelled E247 at the root AND an
    # unrelated video named 4K.mp4 in another folder must never let AI
    # invent E247 for that unrelated file. Require an explicit source folder.
    if share_folder_id is None:
        candidates = [x for x in video_items if is_video(x.get("name", ""))
                      and not is_extra(x.get("name", ""))]
        identified = [x for x in candidates if episode_of(x.get("name", ""))[1] is not None]
        unknown = [x for x in candidates if episode_of(x.get("name", ""))[1] is None]
        if episodic and identified and unknown and any(
                str(a.get("share_folder_id") or "root")
                != str(b.get("share_folder_id") or "root")
                for a in identified for b in unknown):
            raise NeedsManual("分享不同目录混有明确集号与无集号视频，"
                              "请先选择目标文件夹，禁止 AI 猜测集号后误转存")
    videos = [x for x in video_items if is_video(x.get("name", ""))
              and not is_extra(x.get('name', ''))]
    if not videos and not episodic:
        # 原盘、合集的文件名常列出附带内容（如「花絮中字」）：分享里总有正片，按文件名全像花絮时改按大小判断
        videos = [x for x in video_items if type(x.get('size')) is int and x['size'] >= MOVIE_MIN_SIZE]
    if not videos:
        raise NeedsManual('分享内未找到正片视频文件')
    # Hints may still name an existing (filtered) episode: validate against
    # the original share choice, never let an LLM invent a non-existent file.
    names = source_names
    for name in [*hints.get('episodes', {}), *hints.get('drop', []), *filter(None, [hints.get('movie_file')])]:
        if name not in names:
            raise NeedsManual(f'方案引用了分享里没有的正片文件：{name}')
    if not episodic:
        sizes = [x.get('size') for x in videos]
        if all(type(size) is int and size > 0 for size in sizes):
            largest = max(sizes)
            videos = [x for x in videos if x['size'] >= largest * MOVIE_EXTRA_RATIO]
        if len(videos) > 1:
            chosen = hints.get('movie_file')
            if not chosen:
                names = '、'.join(x.get('name', '') for x in videos[:5])
                raise NeedsManual(f'电影分享包含 {len(videos)} 个正片候选，需人工选择：{names}')
            problem = _movie_choice_problem(videos, chosen, parsed)
            if problem:
                raise NeedsManual(problem)
            videos = [x for x in videos if x.get('name') == chosen]
            if not videos:
                raise NeedsManual(f'方案选择的「{chosen}」不是正片候选')
        return {'files': videos, 'episodes': [], 'season': None}

    detected = []
    for x in videos:
        name = x.get('name', '')
        file_season, ep = episode_of(name)
        folder_season = season_of(x.get("share_path") or "")
        if file_season is not None and folder_season is not None and file_season != folder_season:
            raise NeedsManual(f"视频标注的季号与所在分享文件夹冲突：{name}")
        if file_season is None:
            file_season = folder_season
        if name in hints.get('episodes', {}):
            if ep is None:
                raise NeedsManual(
                    f"文件「{name}」没有可核验的集号，"
                    "AI 不能根据消息集号将其冒认成目标视频，请选择正确的分享文件夹")
            hint_season, hint_ep = hints['episodes'][name]
            if ep is not None and ep != hint_ep:
                raise NeedsManual(f'方案的集号与文件名不一致：{name}')
            if None not in (file_season, hint_season) and file_season != hint_season:
                raise NeedsManual(f'方案的季号与文件名不一致：{name}')
            file_season = file_season if file_season is not None else hint_season
            ep = hint_ep
        if file_season in remap_to_target:
            file_season = parsed.season
        detected.append((x, file_season, ep))
    unknown = [x.get('name', '') for x, _, ep in detected if ep is None]
    if unknown:
        raise NeedsManual(f'无法从文件名识别集号：{"、".join(unknown[:5])}')
    marked = {s for _, s, _ in detected if s is not None}
    chosen = hints.get('season') if hints.get('season') in marked else None
    if parsed.season is not None or len(marked) <= 1 or chosen is not None:
        # 单季：消息指定的季、分享里唯一的季，或 AI 按消息选出的那一季；文件名不带季号的视为该季
        season = parsed.season if parsed.season is not None else (
            chosen if chosen is not None else (marked.pop() if marked else 1))
        picked = [(item, season, ep) for item, s, ep in detected if s in (None, season)]
    else:
        # 跨多季的合集：按文件名中的季号逐季转存；不带季号的文件无法判断属于哪一季
        bare = [item.get('name', '') for item, s, _ in detected if s is None]
        if bare:
            raise NeedsManual(f'分享包含多季 {sorted(marked)}，但有文件名不带季号：{"、".join(bare[:5])}')
        if scope == 'message' and requested:
            if only_episodes:
                raise NeedsManual(f'分享包含多季 {sorted(marked)}，人工补集需要先确认季号')
            raise NeedsManual(f'分享包含多季 {sorted(marked)}，消息只写了集数，需先指定季号')
        season, picked = None, detected
    withheld = {(int(s), int(ep)) for s, ep in blocked_episodes}
    affected = sorted(withheld & {(s, ep) for _, s, ep in picked})
    if affected:
        blocked_label = "、".join(f"S{s:02d}E{ep:03d}" for s, ep in affected[:5])
        raise NeedsManual(f"目标 {blocked_label} 曾被标记为错片，需人工解除隔离后才允许重新转存")
    if scope == 'message' and requested:
        # A subscription progress post can point at an entire historical
        # pack. Once the one requested episode has been positively located,
        # unrelated old episodes (including duplicate releases) must not
        # veto its selection. Still fail closed on unnumbered files above,
        # or ambiguous/multiple versions of the REQUESTED episode below.
        missing = missing_request - {ep for _, _, ep in picked}
        if missing:
            raise NeedsManual(f'分享内未找到本次需要补的集数 {sorted(missing)}')
        picked = [(item, s, ep) for item, s, ep in picked if ep in missing_request]
    if required_latest is not None and required_latest not in {ep for _, _, ep in picked}:
        raise NeedsManual(f"选中版本缺少消息明确更新的 E{required_latest:02d}，"
                          "不从其他版本补集，也不自动转存旧集")
    # Variety episodes have *editions*: upper/lower/bonus/pure are not
    # alternative resolutions of the same episode. They must be saved and
    # deduplicated independently, never collapsed to a single E03.
    variety_mode = any(variety_episode(x.get('name', '')) is not None for x in videos)
    if variety_mode:
        if any(variety_episode(x.get('name', '')) is None for x in videos):
            raise NeedsManual('分享混有综艺期数与无法识别的普通视频，需确认每个文件的期数和版本')
        editions: dict[tuple[int, int, str], dict] = {}
        for item, s, ep in picked:
            detail = variety_episode(item.get('name', ''))
            if detail is None or detail[0] != ep:
                raise NeedsManual(f"综艺期数与文件名不一致：{item.get('name', '')}")
            key = (s, ep, detail[1])
            if key in editions:
                raise NeedsManual(
                    f'第 {ep} 期的「{detail[1]}」包含多个文件或版本，'
                    '不得自动丢弃或覆盖，请人工确认')
            editions[key] = item
        stored_parts = {(int(s), int(ep), str(part)) for s, ep, part in stored_variety_parts}
        wanted = sorted(set(editions) - stored_parts)
        if not wanted:
            raise AlreadyStored('综艺分享中这些期数的上/下/加更/纯享版本均已单独核验入库')
        files = [{**editions[key], 'season': key[0], 'episode': key[1], 'variant': key[2]}
                 for key in wanted]
        pairs = sorted({(season, ep) for season, ep, _ in wanted})
        season, episodes = summarize_pairs(pairs)
        return {
            'files': files, 'episodes': episodes, 'season': season,
            'pairs': [list(row) for row in pairs],
            'variety_parts': [{'season': s, 'episode': ep, 'variant': part}
                              for s, ep, part in wanted],
        }
    groups: dict[tuple[int, int], list[dict]] = {}
    for item, s, ep in picked:
        groups.setdefault((s, ep), []).append(item)
    dropped = set(hints.get('drop', []))
    by_pair: dict[tuple[int, int], dict] = {}
    for (s, ep), items in groups.items():
        label = f'第 {ep} 集' if season is not None else f'第 {s} 季第 {ep} 集'
        kept = [x for x in items if x.get('name') not in dropped]
        if not kept:
            raise NeedsManual(f'方案丢弃了{label}的全部文件')
        if len(kept) > 1:
            raise NeedsManual(f'分享内{label}有多个文件，需人工选择')
        rank = resolution_rank(kept[0].get('name'))
        if any(resolution_rank(x.get('name')) > rank for x in items if x is not kept[0]):
            raise NeedsManual(f'方案保留的{label}版本清晰度低于被丢弃的版本')
        by_pair[(s, ep)] = kept[0]
    if not by_pair:
        raise NeedsManual(f'分享内没有第 {season} 季的视频')
    if scope == 'message' and requested:
        by_pair = {pair: item for pair, item in by_pair.items()
                   if pair[1] in missing_request}
    wanted = sorted(set(by_pair) - {(s, ep) for s, ep in stored})
    if not wanted:
        raise AlreadyStored(f'分享内第 {season} 季的 {len(by_pair)} 集均已入库' if season is not None
                            else f'分享内 {len({s for s, _ in by_pair})} 季共 {len(by_pair)} 集均已入库')
    files = [{**by_pair[pair], 'season': pair[0], 'episode': pair[1]} for pair in wanted]
    season, episodes = summarize_pairs(wanted)
    return {'files': files, 'episodes': episodes, 'season': season, 'pairs': [list(pair) for pair in wanted]}


# 只读描述分享时最多列出的目录数：逐集一个目录的大合集要几百次请求，容易触发 115 风控。
DESCRIBE_MAX_DIRS = 20
# 115 表示分享本身不可用（而非临时网络错误）的提示语。
_SHARE_GONE = ('访问码', '提取码', '取消', '不存在', '过期', '失效', '删除', '违规', '禁止')


def describe_share(share_fs, parsed, *, max_dirs: int = DESCRIBE_MAX_DIRS) -> dict[str, Any]:
    """只读描述分享内容，供待审批展示：视频数、总大小、季与集，以及转存时会转人工的原因。

    status：``ok`` 已确定季与集；``issue`` 能读取但转存时需人工（note 为原因）；``unavailable``
    分享失效或访问码错误；``incomplete`` 目录太多未读完。临时错误直接抛出，由调用方稍后重试。
    与转存使用同一套选集规则，但不改识别结果：转存时仍以那时的分享清单为准。
    """
    videos: list[dict] = []
    queue, listed = [(0, 0)], 0
    while queue:
        cid, depth = queue.pop(0)
        if listed >= max_dirs:
            return {'status': 'incomplete', 'videos': len(videos),
                    'note': f'分享内容较多，只读取了前 {max_dirs} 个目录'}
        try:
            entries = list(share_fs.iterdir(cid))
        except Exception as exc:
            detail = next((a.get('error') or a.get('message') for a in getattr(exc, 'args', ())
                           if isinstance(a, dict)), None) or str(exc)
            if listed == 0 and any(word in detail for word in _SHARE_GONE):
                return {'status': 'unavailable', 'note': f'分享无法访问：{detail[:60]}'}
            raise
        listed += 1
        for item in entries:
            if item.get('is_directory') or item.get('is_dir'):
                if depth >= 3:
                    return {'status': 'issue', 'videos': len(videos), 'note': '分享目录过深，不能完整核验视频清单'}
                queue.append((item['id'], depth + 1))
            elif is_video(item.get('name', '')):
                videos.append(_file_record(item))
    result: dict[str, Any] = {'status': 'ok', 'videos': len(videos),
                              'size': sum(x['size'] for x in videos if type(x.get('size')) is int)}
    try:
        selection = _select_video_items(videos, parsed, scope='share')
        result.update(season=selection['season'], episodes=selection['episodes'], pairs=selection['pairs'])
    except NeedsManual as exc:
        result.update(status='issue', note=str(exc))
    return result


def business_error(exc: Exception) -> str | None:
    """115 明确拒绝请求时（响应 state 为 false）返回错误信息；网络错误、超时等结果不明的返回 None。"""
    for arg in getattr(exc, 'args', ()):
        if isinstance(arg, dict) and arg.get('state') is False:
            return str(arg.get('error') or arg.get('msg') or f"errno {arg.get('errno')}")[:100]
    return None


def share_problem(client, share_code: str, receive_code: str | None) -> str | None:
    """分享不可用时返回 115 给出的原因（如「链接已过期」），可用返回 None。只读，一次请求。

    列出分享内容不能说明分享可用：过期的分享仍能列出文件，转存时才被拒绝。
    """
    return share_check(client, share_code, receive_code)[0]


def share_check(client, share_code: str, receive_code: str | None) -> tuple[str | None, list[str]]:
    """（不可用的原因或 None, 分享根目录的文件名）。同一次请求顺带列出根目录前 20 项，不多调 115。"""
    try:
        resp = client.share_snap({'share_code': share_code, 'receive_code': receive_code or '', 'cid': 0, 'limit': 20})
    except Exception as exc:
        reason = business_error(exc)
        if reason is None:
            raise
        return reason, []
    if not resp.get('state'):
        return str(resp.get('error') or resp.get('msg') or '分享无法访问')[:100], []
    data = resp.get('data') or {}
    info = data.get('shareinfo') or {}
    if info.get('forbid_reason'):
        return str(info['forbid_reason'])[:100], []
    expire = str(info.get('expire_time') or '')
    if expire.isdigit() and 0 < int(expire) < time.time():
        return '链接已过期', []
    names = [str(item.get('n') or item.get('name') or '') for item in data.get('list') or [] if isinstance(item, dict)]
    return None, [name for name in names if name]


def _file_record(item: dict) -> dict:
    return {'id': str(item['id']), 'name': item.get('name', ''),
            'size': item.get('size'), 'sha1': item.get('sha1') or None,
            'is_dir': bool(item.get('is_directory') or item.get('is_dir'))}


def _landing_progress(expected: list[dict], actual: list[dict]) -> dict | None:
    """暂存目录里的文件都能和清单对上（名称、大小、可用 SHA1），只是少了几个时，返回
    ``{"landed": 已到的文件（按清单顺序）, "missing": 缺少的文件名}``；有对不上的文件或目录时返回 None。"""
    by_name = {x['name']: x for x in expected}
    if not actual or len(by_name) != len(expected) or any(x['is_dir'] for x in actual) \
            or len({x['name'] for x in actual}) != len(actual):
        return None
    for landed in actual:
        source = by_name.get(landed['name'])
        if not source or source['size'] != landed['size'] or (
                source.get('sha1') and source['sha1'].upper() != (landed.get('sha1') or '').upper()):
            return None
    arrived = {x['name']: x for x in actual}
    return {'landed': [arrived[x['name']] for x in expected if x['name'] in arrived],
            'missing': [x['name'] for x in expected if x['name'] not in arrived]}


def _verified_files(expected: list[dict], actual: list[dict]) -> list[dict]:
    """独占目录中必须恰好出现清单全部文件，数量、名称、大小和可用 SHA1 一致。

    只到了一部分（到的都对得上）时，异常带上 ``partial``（已到几个、缺哪些），管理台据此提供
    「按已到的文件继续」。
    """
    progress = _landing_progress(expected, actual) if len(actual) < len(expected) else None
    if progress and progress['missing']:
        missing = progress['missing']
        error = TransferUncertain(f'暂存目录已到 {len(actual)}/{len(expected)} 个文件，还差 {len(missing)} 个：'
                                  f'{"、".join(missing[:2])}{" 等" if len(missing) > 2 else ""}，请核验')
        error.partial = {'landed': len(actual), 'expected': len(expected), 'missing': missing}
        raise error
    if not expected or len(expected) != len(actual) or any(x['is_dir'] for x in actual):
        dirs = sum(x['is_dir'] for x in actual)
        raise TransferUncertain(f'暂存目录有 {len(actual)} 项{f"（含 {dirs} 个目录）" if dirs else ""}，'
                                f'与转存清单的 {len(expected)} 个文件不一致，请核验')
    if len({x['name'] for x in expected}) != len(expected):
        raise TransferUncertain('转存清单存在重名文件，无法确定对应关系')
    by_name = {x['name']: x for x in actual}
    if len(by_name) != len(actual):
        raise TransferUncertain('暂存目录存在重名文件，请核验')
    for source in expected:
        landed = by_name.get(source['name'])
        if not landed or landed['size'] != source['size']:
            raise TransferUncertain('落地文件名称或大小与清单不一致，请核验')
        if source.get('sha1') and source['sha1'].upper() != (landed.get('sha1') or '').upper():
            raise TransferUncertain('落地文件 SHA1 与清单不一致，请核验')
    return [by_name[x['name']] for x in expected]


def _announced_latest(ctx: PipelineContext) -> int | None:
    """Only check a clear 'updated to E14' when a user selected a version."""
    if not ctx.ns("share_selection").get("folder_id"):
        return None
    if ctx.parsed.media_type not in ("tv", "anime"):
        return None
    hits = {int(v) for v in re.findall(
        r"(?:更新至|更新到|更至|更新)\s*(?:第\s*)?(\d{1,4})\s*集",
        ctx.raw.text or "")}
    if len(hits) != 1:
        return None
    episode = hits.pop()
    return episode if not ctx.parsed.episodes or episode in ctx.parsed.episodes else None


class ShareStorage(ai.UsesAI):  # 转人工前的 AI 兜底
    """按分享清单选定转存文件（与具体网盘无关）：规则无法确定时先让 AI 给方案，方案经同一套规则校验。"""

    @staticmethod
    def _select(ctx: PipelineContext, listing: list[dict], hints: dict | None = None) -> dict:
        only = ctx.ns('share_selection').get('only_episodes') or []
        full_copy = bool(ctx.ns('task').get('force_copy_all'))
        from ..core import season_gaps
        auto = (season_gaps.enabled(ctx) and not only and not ctx.ns('share_selection').get('file_id')
                and not ctx.raw.extra.get('manual_import') and not ctx.raw.extra.get('manual_review')
                and not ctx.meta.get('subscription_progress', {}).get('latest'))
        latest = None if only or full_copy else _announced_latest(ctx)
        if auto and [ctx.parsed.season, latest] in (ctx.ns('storage').get('stored_episodes') or []):
            latest = None
        return _select_video_items(listing, ctx.parsed,
                                   stored=[] if full_copy else ctx.ns('storage').get('stored_episodes') or [],
                                   scope='share' if full_copy or auto else (
                                       'message' if only else ctx.source_rule.get('episodes_from', 'share')),
                                   only_episodes=only, hints=hints,
                                   stored_variety_parts=ctx.ns('storage').get('stored_variety_parts') or [],
                                   share_folder_id=ctx.ns('share_selection').get('folder_id'),
                                   share_folder_path=ctx.ns('share_selection').get('path'),
                                   required_latest=latest,
                                   blocked_episodes=ctx.ns('storage').get('blocked_episodes') or [],
                                   share_file_id=ctx.ns('share_selection').get('file_id'),
                                   share_file_name=ctx.ns('share_selection').get('file_name'),
                                   share_file_path=ctx.ns('share_selection').get('file_path'),
                                   share_file_size=ctx.ns('share_selection').get('file_size'))

    async def select(self, ctx: PipelineContext, listing: list[dict]) -> dict:
        """按规则确定转存文件；规则无法确定时先让 AI 给出方案，方案经同一套规则校验，不过再转人工。"""
        try:
            return self._select(ctx, listing)
        except NeedsManual as exc:
            if ctx.ns("task").get("force_missing_range") or ctx.ns("task").get("force_copy_all"):
                raise  # Never let AI guess among versions or episodes for a forced bulk copy.
            if str(exc).startswith(("分享包含多个版本文件夹", "选中的分享版本文件夹",
                                    "选中版本缺少", "分享不同目录混有",
                                    "选中的文件夹内部还有", "缺失集 ",
                                    "所选目录仍包含缺失集")):
                raise  # Folder selection must be explicit; AI cannot bypass it.
            if self._client is None or not runtime.get('ai.assist', True):
                raise
            problem = str(exc)
        record = ctx.ns('assist')
        record.clear()
        record['problem'] = problem
        try:
            proposal = await assist.propose_selection(self._client, self._model, ctx, listing, problem)
        except ai.AIError as err:
            record['error'] = err.category
            ctx.log(f'AI 未能给出转存方案（{err.category}），转人工')
            raise NeedsManual(problem) from None
        record['proposal'] = assist.describe(proposal)
        try:
            selection = self._select(ctx, listing, proposal)
        except NeedsManual as again:
            record.update(accepted=False, rejected=str(again))
            ctx.log(f'AI 方案未通过规则校验：{again}')
            raise NeedsManual(f'{problem}（AI 方案未通过校验：{again}）') from None
        record['accepted'] = True
        ctx.log(f'规则无法确定转存文件（{problem}），AI 方案已通过校验：{proposal["reason"]}')
        return selection


    @staticmethod
    def _receipt(manifest: dict, landed: list[dict], **extra) -> dict[str, Any]:
        return {'to_cid': manifest['to_cid'], 'staging_cid': manifest['staging_cid'],
                'requested': len(manifest['files']), 'landed': landed,
                'saved_files': [x['name'] for x in landed], 'verified': True,
                'storage_verified': True, **extra}


def drive_entry(item: dict) -> dict[str, Any]:
    """网盘目录项 → 整理用的统一结构：id（int）、name、is_dir、size、sha1、parent_id。"""
    return {'id': int(item['id']), 'name': item.get('name', ''),
            'is_dir': bool(item.get('is_directory') or item.get('is_dir')), 'size': item.get('size'),
            'sha1': item.get('sha1') or None, 'parent_id': int(item.get('parent_id') or 0)}


class P115Drive:
    """整理用的 115 网盘接口：读走 cookie 客户端，写走凭证中心的混合鉴权。所有 ID 都是 int。"""

    def __init__(self, client, auth) -> None:
        from p115client import P115FileSystem
        self._fs = P115FileSystem(client)
        self._auth = auth

    def iterdir(self, cid: int) -> list[dict]:
        return [drive_entry(x) for x in self._fs.iterdir(int(cid))]

    def get_attr(self, fid: int) -> dict:
        return drive_entry(self._fs.get_attr(int(fid), refresh=True))

    def mkdir(self, parent: int, name: str) -> int:
        return int(self._auth.mkdir(int(parent), name)['id'])

    def rename(self, fid: int, name: str) -> None:
        self._auth.rename(int(fid), name)

    def move(self, fid: int, cid: int) -> None:
        self._auth.move(int(fid), int(cid))

    def delete(self, ids: list[int]) -> None:
        self._auth.delete([int(x) for x in ids])


class StorageBrowseError(RuntimeError):
    """浏览目录失败：code 给管理台区分原因，status 是 HTTP 状态码。不把错误伪装成空目录。"""

    def __init__(self, code: str, message: str, status: int = 503):
        super().__init__(message)
        self.code, self.status = code, status


@register(kind='provider', ptype='storage')
class P115Storage(ShareStorage):
    name = 'p115'

    def __init__(self) -> None:
        # 读写都经过凭证中心：分享枚举/转存只能走 cookie，建目录走混合鉴权。
        # 测试替换 ``_auth`` 为伪凭证中心，与生产走同一条代码路径。
        self._auth = get_store()

    def _cookie_client(self):
        return self._auth.cookie_client()

    def ready(self) -> bool:
        """转存与读取分享需要的 cookie 已配置。"""
        return self._auth.has_cookie

    def dir_path(self, cid: str) -> str | None:
        """目录在网盘中的完整路径（如 /测试/剧集），供管理台显示真实去向。"""
        from p115client import P115FileSystem
        return P115FileSystem(self._cookie_client()).get_path(int(cid))

    def library(self) -> P115Drive:
        """整理用的网盘接口；没有 cookie 时抛 RuntimeError（读核验需要 cookie，写操作可走 OAuth）。"""
        client = self._cookie_client()
        if client is None:
            raise RuntimeError('整理需要 115 cookie：读核验走 cookie，写操作可走 OAuth')
        return P115Drive(client, self._auth)

    def inspect_share(self, parsed, *, describe: bool) -> dict[str, Any]:
        """只读查询分享：是否过期、取消或违规；describe 时再列出分享，按文件名得到季、集与大小（见 describe_share）。"""
        from p115client import P115ShareFileSystem
        client = self._cookie_client()
        problem, names = share_check(client, parsed.share_code, parsed.receive_code)
        if problem:
            return {'status': 'unavailable', 'note': f'分享无法访问：{problem}'}
        # 消息没写分辨率时，卡片按分享根目录里视频的文件名补（同一次请求取到，不多调 115）
        resolution = next(filter(None, (resolution_label(n) for n in names if is_video(n))), None)
        extra = {'resolution': resolution} if resolution else {}
        if not describe:
            return {'status': 'available', **extra}
        return {**describe_share(P115ShareFileSystem(client, parsed.share_code, parsed.receive_code), parsed), **extra}

    def share_source_inventory(self, parsed) -> dict:
        """One read-only full share scan for both source folders and files."""
        from types import SimpleNamespace
        listing = self._list_share_sync(SimpleNamespace(parsed=parsed), include_dirs=True)
        return {"folders": share_folder_choices(listing),
                "files": share_video_choices(listing, parsed)}

    def share_folder_choices(self, parsed) -> list[dict]:
        return self.share_source_inventory(parsed)["folders"]

    def browse(self, cid: str, offset: int = 0, limit: int = 100, *, include_files: bool = False) -> dict[str, Any]:
        """目录选择器仅列目录；文件管理页也列出普通文件。"""
        return browse_dirs(self._auth, cid, offset, limit, include_files=include_files)

    def _require_client(self) -> None:
        if self._cookie_client() is None:
            raise RuntimeError('115 客户端不可用：分享枚举/转存需要配置 cookie（写操作可走 OAuth）')

    async def prepare(self, ctx: PipelineContext) -> dict[str, Any]:
        if ctx.parsed and ctx.parsed.raw_fields.get("share_provider") == "aliyun":
            raise NeedsManual("这是阿里云盘分享链接，请将监听来源的转存网盘设为阿里云盘")
        self._require_client()
        listing = await run_blocking(self._list_share_sync, ctx)
        selection = await self.select(ctx, listing)
        return await run_blocking(self._stage_sync, ctx, selection)

    async def discard(self, ctx: PipelineContext) -> None:
        """去重跳过时删除尚未使用的空暂存目录；非空绝不删除。"""
        stage = (ctx.ns('storage').get('manifest') or {}).get('staging_cid')
        if not isinstance(stage, int):
            return
        await run_blocking(self._discard_sync, stage)

    def _discard_sync(self, stage: int) -> None:
        from p115client import P115FileSystem
        if not list(P115FileSystem(self._cookie_client()).iterdir(stage)):
            self._auth.delete([stage])

    async def reconcile_partial(self, ctx: PipelineContext) -> dict[str, Any]:
        """人工选了「按已到的文件继续」：只读核验，暂存目录里的文件都与清单对得上就按这些文件出回执，
        回执的 missing 是没到的文件名。不发任何写请求，没到的文件不会补转存。"""
        manifest = ctx.ns('storage')['manifest']
        self._require_client()
        return await run_blocking(self._reconcile_partial_sync, manifest)

    def _reconcile_partial_sync(self, manifest: dict) -> dict[str, Any]:
        from p115client import P115FileSystem
        actual = [_file_record(x) for x in P115FileSystem(self._cookie_client()).iterdir(manifest['staging_cid'])]
        if len(actual) == len(manifest['files']):
            return {**self._receipt(manifest, _verified_files(manifest['files'], actual)), 'missing': []}
        progress = _landing_progress(manifest['files'], actual)
        if not progress:
            raise TransferUncertain('暂存目录里的文件与转存清单对不上，不能按已到的文件继续，请核验')
        return {**self._receipt(manifest, progress['landed']), 'missing': progress['missing']}

    async def abandon(self, ctx: PipelineContext) -> None:
        """人工选了「放弃这次转存」：把独占暂存目录（连同已到的文件）移进 115 回收站，并读回确认已不在。
        删除可以重复执行：结果不明时再点一次即可。"""
        manifest = ctx.ns('storage')['manifest']
        self._require_client()
        await run_blocking(self._abandon_sync, int(manifest['staging_cid']), int(manifest['to_cid']))

    def _abandon_sync(self, stage: int, parent: int) -> None:
        from p115client import P115FileSystem
        fs = P115FileSystem(self._cookie_client())
        if not any(int(x['id']) == stage for x in fs.iterdir(parent)):
            return  # 上次已删除
        self._auth.delete([stage])
        if any(int(x['id']) == stage for x in fs.iterdir(parent)):
            raise RuntimeError('删除暂存目录后读回仍在，请稍后再试')

    async def save(self, ctx: PipelineContext) -> dict[str, Any]:
        self._require_client()
        return await run_blocking(self._receive_sync, ctx)

    async def reconcile(self, ctx: PipelineContext) -> dict[str, Any]:
        self._require_client()
        return await run_blocking(self._verify_sync, ctx)

    def _verify_sync(self, ctx: PipelineContext) -> dict[str, Any]:
        """只读核验。暂存目录为空且分享已不可用时，转存确定没有发生、以后也不会发生，按失败处理。"""
        from p115client import P115FileSystem
        manifest, p = ctx.ns('storage')['manifest'], ctx.parsed
        client = self._cookie_client()
        if not list(P115FileSystem(client).iterdir(manifest['staging_cid'])):
            problem = share_problem(client, p.share_code, p.receive_code)
            if problem:
                raise TransferRejected(problem, permanent=True)
        return self._reconcile_sync(manifest)

    def _list_share_sync(self, ctx: PipelineContext, *, include_dirs: bool = False) -> list[dict]:
        from p115client import P115ShareFileSystem
        p = ctx.parsed
        client = self._cookie_client()
        problem = share_problem(client, p.share_code, p.receive_code)
        if problem:
            raise ShareUnavailable(problem)
        return self._collect_share_videos(
            P115ShareFileSystem(client, p.share_code, p.receive_code),
            include_dirs=include_dirs)

    def _stage_sync(self, ctx: PipelineContext, selection: dict) -> dict[str, Any]:
        from p115client import P115FileSystem
        files = selection['files']
        if len({x['name'] for x in files}) != len(files):
            raise NeedsManual('分享内视频文件重名，需人工选择后再转存')
        fs = P115FileSystem(self._cookie_client())
        parent = int(ctx.save_dir_cid)
        name = f'.reelay-{ctx.task_id}'
        matches = [x for x in fs.iterdir(parent) if x.get('name') == name]
        if matches:
            if len(matches) != 1 or not (matches[0].get('is_dir') or matches[0].get('is_directory')):
                raise RuntimeError('暂存目录名称冲突，需人工处理')
            stage = matches[0]
        else:
            stage = self._auth.mkdir(parent, name)
        return {'to_cid': parent, 'staging_cid': int(stage['id']), **selection}

    def _receive_sync(self, ctx: PipelineContext) -> dict[str, Any]:
        from p115client import P115FileSystem, P115ShareFileSystem
        client = self._cookie_client()
        manifest = ctx.ns('storage')['manifest']
        # 独占目录非空时只能核验，绝不追加一份转存。
        if list(P115FileSystem(client).iterdir(manifest['staging_cid'])):
            return self._reconcile_sync(manifest)
        p = ctx.parsed
        share_fs = P115ShareFileSystem(client, p.share_code, p.receive_code)
        # SDK check_response 检查业务状态；异常结果交给 reconcile，不能自动重发。
        try:
            recv = share_fs.receive([x['id'] for x in manifest['files']],
                                    to_pid=manifest['staging_cid'])
        except StorageBusy:
            raise  # 风控冷却：请求没有发出
        except Exception as exc:
            reason = business_error(exc)
            # 115 明确拒绝且暂存目录仍为空：确定没有转存。其余情况（超时、已有文件落地）交给 reconcile 只读核验。
            if reason is None or list(P115FileSystem(client).iterdir(manifest['staging_cid'])):
                raise
            problem = share_problem(client, p.share_code, p.receive_code)
            raise TransferRejected(problem or reason, permanent=bool(problem)) from None
        try:
            receipt = _await_landing(lambda: self._reconcile_sync(manifest))
        except StorageBusy as busy:
            # 转存请求已经发出，只是核验被风控冷却挡住了：结果不明，之后只读核验
            uncertain = TransferUncertain(f'转存请求已发出，核验时 {busy}')
            uncertain.response = _response_text(recv)
            raise uncertain from None
        except TransferUncertain as uncertain:
            # 115 接受了请求，文件却迟迟没到：记下 115 当时的回应，供排查
            uncertain.response = _response_text(recv)
            raise
        receipt['received'] = recv
        return receipt

    def _reconcile_sync(self, manifest: dict) -> dict[str, Any]:
        from p115client import P115FileSystem
        client = self._cookie_client()
        actual = [_file_record(x) for x in P115FileSystem(client).iterdir(manifest['staging_cid'])]
        landed = _verified_files(manifest['files'], actual)
        return self._receipt(manifest, landed)

    @staticmethod
    def _collect_share_videos(share_fs, root: int = 0, max_depth: int = 8,
                              *, include_dirs: bool = False) -> list[dict]:
        out: list[dict] = []
        visited: set[str] = set()
        count = 0

        def walk(cid, depth, path: tuple[str, ...], ancestors: tuple[str, ...]):
            nonlocal count
            if str(cid) in visited:
                raise NeedsManual('115 分享目录存在重复 ID，无法完整核验')
            visited.add(str(cid))
            for item in share_fs.iterdir(cid):
                count += 1
                if count > 10000:
                    raise NeedsManual('分享文件与目录超过 10000 项，无法完整核验')
                if item.get('is_directory') or item.get('is_dir'):
                    next_path = (*path, item['name'])
                    next_ids = (*ancestors, str(item['id']))
                    if include_dirs:
                        out.append({**_file_record(item), 'is_dir': True,
                                    'share_path': '/'.join(next_path),
                                    'share_folder_id': str(item['id']),
                                    'share_ancestor_ids': list(next_ids)})
                    if depth >= max_depth:
                        raise NeedsManual('分享目录过深，不能按不完整清单转存')
                    walk(item['id'], depth + 1, next_path, next_ids)
                elif is_video(item.get('name', '')):
                    out.append({**_file_record(item),
                                'share_folder_id': ancestors[-1] if ancestors else 'root',
                                'share_ancestor_ids': list(ancestors),
                                'share_path': '/'.join(path)})
        walk(root, 0, (), ())
        return out

def browse_dirs(credentials, cid: str, offset: int = 0, limit: int = 100, *, include_files: bool = False) -> dict:
    """只读按原分页列出目录；管理工具可要求同时显示普通文件。"""
    from p115client import check_response
    mode = 'oauth' if credentials.has_oauth else 'cookie'
    try:
        client = credentials.open_client() if mode == 'oauth' else credentials.cookie_client()
        if client is None:
            raise StorageBrowseError('credentials_missing', '尚未配置 115 凭证，请在「设置 → 115 网盘」扫码登录。', 409)
        method = client.fs_files_open if mode == 'oauth' else client.fs_files
        result = check_response(method({'cid': cid, 'offset': offset, 'limit': limit,
                                        'cur': 1, 'show_dir': 1, 'record_open_time': 0}, timeout=15))
        data = result.get('data')
        if not isinstance(data, list):
            raise StorageBrowseError('invalid_response', '115 返回的目录数据格式异常，请稍后重试。', 502)
        path = result.get('path') or []
        if path and str(path[-1].get('cid', path[-1].get('file_id', path[-1].get('id', cid)))) != cid:
            raise StorageBrowseError('directory_missing', '目标目录不存在或无权访问，未回退到根目录。', 404)
        breadcrumbs = []
        for node in path:
            node_id = node.get('cid', node.get('file_id', node.get('id')))
            if node_id is None or not str(node_id).isascii() or not str(node_id).isdecimal():
                continue
            node_name = node.get('name', node.get('file_name', node.get('n')))
            breadcrumbs.append({'id': str(node_id), 'name': str(node_name or ('根目录' if str(node_id) == '0' else ''))})
        if cid == '0' and not breadcrumbs:
            breadcrumbs = [{'id': '0', 'name': '根目录'}]
        items = []
        for item in data:
            # web 列表：目录没有 fid，cid 是目录 ID。开放接口列表：fid / fn / fc（fc=0 是目录）；
            # 另一种写法 file_id / file_name / file_category 也认。
            if 'fc' in item:
                is_dir = str(item['fc']) == '0'
                fid, name = item.get('fid'), item.get('fn')
                pid = item.get('pid', cid)
            elif 'file_category' in item:
                is_dir = str(item['file_category']) == '0'
                fid, name = item.get('file_id'), item.get('file_name')
                pid = item.get('parent_id', cid)
            else:
                is_dir = not item.get('fid')
                fid, name = (item.get('cid') if is_dir else item.get('fid')), item.get('n')
                pid = item.get('pid', cid) if is_dir else item.get('cid', cid)
            if is_dir or include_files:
                if not str(fid or '').isascii() or not str(fid or '').isdecimal():
                    raise StorageBrowseError('invalid_response', '115 返回了无效的文件或目录 ID。', 502)
                size = item.get('s', item.get('file_size', item.get('size')))
                size = int(size) if isinstance(size, (int, str)) and str(size).isdecimal() else None
                items.append({'id': str(fid), 'name': str(name or ''), 'pid': str(pid),
                              'is_dir': is_dir, 'size': None if is_dir else size})
        total = int(result.get('count', offset + len(data)))
        next_offset = offset + len(data) if offset + len(data) < total and data else None
        return {'items': sorted(items, key=lambda x: (not x['is_dir'], x['name'].casefold())), 'cid': cid, 'path': breadcrumbs,
                'next_offset': next_offset, 'total_entries': total, 'via': mode}
    except StorageBrowseError:
        raise
    except Exception as exc:
        msg = str(exc)
        status = getattr(exc, 'code', None) if isinstance(exc, HTTPError) else getattr(getattr(exc, 'response', None), 'status_code', None)
        if is_auth_error(msg, AUTH_ERRNOS | OPEN_AUTH_CODES):
            raise StorageBrowseError('credentials_expired', '115 登录已失效，请在「设置 → 115 网盘」重新扫码。', 409) from exc
        if status in (403, 405, 429):
            raise StorageBrowseError('upstream_restricted', f'115 拒绝了请求（HTTP {status}），不是空目录。请稍后重试，或在「设置 → 115 网盘」检查登录；不会自动重试绕过限制。') from exc
        if isinstance(exc, TimeoutError) or 'timed out' in msg.lower():
            raise StorageBrowseError('upstream_timeout', '115 目录查询超时，请稍后重试。', 504) from exc
        raise StorageBrowseError('upstream_unavailable', '115 目录服务暂不可用，请检查网络与登录后重试。', 502) from exc
