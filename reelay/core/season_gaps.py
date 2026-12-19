"""Read-only Aliyun season inventory. Never infer a file ID from episode order."""
from __future__ import annotations

import re

from .media import episode_of, is_video, variety_episode


def staged_pack(ctx):
    p = ctx.parsed
    ns = ctx.meta.get("storage") or {}
    return bool(p and p.media_type in ("tv", "anime") and p.title
                and type(p.season) is int and 1 <= p.season <= 100
                and len(p.episodes) > 1 and ns.get("phase") == "stored"
                and (ns.get("provider") or ctx.source_rule.get("storage")) == "aliyun"
                and (ctx.result or {}).get("storage_verified") and ns.get("landed")
                and not (ctx.meta.get("task") or {}).get("repair")
                and not (ctx.meta.get("organize") or {}).get("pending_conflict"))


def needs_subset(ctx):
    if not staged_pack(ctx):
        return False
    wanted = set(ctx.parsed.episodes)
    files = (ctx.ns("storage").get("manifest") or {}).get("files") or []
    return len(ctx.ns("storage")["landed"]) > len(wanted) or any(
        f.get("episode") not in wanted or f.get("season") != ctx.parsed.season for f in files)


def card(ctx):
    if not staged_pack(ctx):
        return None
    library = ctx.meta.get("library") or {}
    target = library.get("manual_destination") or {}
    scan = library.get("season_scan")
    result = (ctx.meta.get("organize") or {}).get("gap_result")
    data = {"count": len(ctx.ns("storage")["landed"])}
    if target.get("mode") == "exact" and target.get("provider") == "aliyun":
        data.update(folder_id=target["id"], drive_id=target["drive_id"], path=target["path"])
    if scan:
        data.update(inaccessible=scan.get("inaccessible"), recoverable=sorted(recoverable(scan)))
    if result:
        data.update(rename_failed=result.get("rename_failed"), completed=result["episodes"], skipped=result["skipped"],
                    unavailable=result["unavailable"])
    elif scan and scan.get("live_checked") and scan.get("season") == ctx.parsed.season and target.get("mode") in ("exact", "series"):
        data.update(stage_offline=scan.get("stage_offline"), elsewhere=scan.get("elsewhere"),
                    path=target["path"], staged=scan["staged"], unavailable=scan["unavailable"])
    return data


def enabled(ctx):
    p = ctx.parsed
    target = ctx.ns("library").get("manual_destination") or {}
    task = ctx.ns("task")
    return bool(p and p.media_type in ("tv", "anime") and p.title
                and type(p.season) is int and 1 <= p.season <= 100
                and target.get("provider") == "aliyun"
                and target.get("mode") in ("exact", "series")
                and (staged_pack(ctx) or not any(task.get(k) for k in (
                    "repair", "force_single_copy", "force_missing_range", "force_copy_all"))))


def inventory(ctx, storage):
    target = ctx.ns("library")["manual_destination"]
    season = ctx.parsed.season
    cid = target["id"]
    if (str(storage.client.drive_id) != target["drive_id"]
            or storage.dir_path(cid) != target["path"]):
        raise ValueError("保存目录或资源库已变化，请重新选择")
    fs = storage.library()
    attr = fs.get_attr(cid)
    if attr.get("trashed") or not attr.get("is_dir") or str(attr.get("id")) != cid:
        raise ValueError("无法确认保存目录")
    rows = list(fs.iterdir(cid))
    if target["mode"] == "series":
        matches = [r for r in rows if r.get("is_dir") and
                   re.fullmatch(rf"Season[ ._-]*0*{season}", r["name"], re.I)]
        if not matches:
            return set()
        if len(matches) != 1 or matches[0]["name"] != f"Season {season:02d}":
            raise ValueError("季目录命名不唯一或非标准，请直接选择最终季目录")
        rows = list(fs.iterdir(matches[0]["id"]))
    else:
        label = target["path"].rstrip("/").split("/")[-1]
        match = re.fullmatch(r"Season[ ._-]*(\d+)", label, re.I)
        if match and int(match[1]) != season:
            raise ValueError("所选 Season 目录与任务季号不同")
        if any(r.get("is_dir") and re.fullmatch(r"Season[ ._-]*\d+", r["name"], re.I)
               for r in rows):
            raise ValueError("请选择最终 Season 目录，或改用在已有作品内按季归档")
    present = set()
    for row in rows:
        name = row.get("name") or ""
        if row.get("trashed") or row.get("is_dir") or not is_video(name):
            continue
        s, ep = episode_of(name)
        if not ep or s not in (None, season) or variety_episode(name):
            raise ValueError(f"目标目录中无法安全判断同季集号：{name}")
        present.add(ep)
    return present


def file_not_found(exc):
    return getattr(exc, "status", None) == 404 and getattr(exc, "code", None) == "NotFound.File"


def folder_not_found(exc):
    return file_not_found(exc) or (getattr(exc, "status", None) == 404
                                   and getattr(exc, "code", None) == "NotFound.ParentFileId")


def _live_episodes(ctx, storage, files, missing):
    ns = ctx.ns("storage")
    manifest = ns["manifest"]
    stage = manifest.get("staging_cid")
    if not stage or str(manifest.get("drive_id")) != str(storage.client.drive_id):
        raise ValueError("暂存清单或资源库未核验，不能自动整理")
    drive = storage.library()
    offline = False
    parent_missing = False
    inaccessible = set()
    absent = set()
    elsewhere = set()
    try:
        rows = list(drive.iterdir(str(stage))) if missing else []
    except Exception as exc:
        if not folder_not_found(exc):
            raise ValueError(f"读取原暂存目录失败：{exc}") from exc
        offline = True
        rows = []
        # File/get may still return metadata for descendants of a recycled folder.
        try:
            parent = drive.get_attr(str(stage))
        except Exception as parent_error:
            if not folder_not_found(parent_error):
                raise ValueError(f"原暂存目录状态无法核验：{parent_error}") from parent_error
            parent_missing = True
        else:
            if str(parent.get("id")) != str(stage) or not parent.get("is_dir"):
                raise ValueError("原暂存目录身份不匹配")
            parent_missing = bool(parent.get("trashed"))
    live = {}
    for row in rows:
        if (row.get("id") and not row.get("is_dir") and str(row.get("parent_id")) == str(stage)):
            fid = str(row["id"])
            if fid in live:
                raise ValueError("暂存目录返回重复文件 ID，请重新扫描")
            live[fid] = row
    org = ctx.ns("organize")
    # A stale point lookup alone is not evidence of a usable file after a failed rename.
    prior_failure = ("改名失败" in (org.get("error") or "") and "NotFound.File" in org["error"]
                     or bool((org.get("gap_result") or {}).get("rename_failed"))
                     or org.get("failed_stage") == str(stage))
    renamed = {str(item["src_id"]): item["target_name"]
               for item in ctx.ns("organize").get("plan") or []}
    available = set()
    for f in files:
        ep = f.get("episode")
        if f.get("season") != ctx.parsed.season or ep not in missing:
            continue
        copies = [x for x in ns["landed"] if x.get("name") == f["name"] and not x.get("is_dir")]
        if len(copies) != 1 or not copies[0].get("id"):
            raise ValueError(f"无法唯一核验已转存的第 {ep} 集")
        copy = copies[0]
        fid = str(copy["id"])
        row = live.get(fid)
        if row is None:
            # A parent listing failure is not proof that any individual file is gone.
            try:
                row = drive.get_attr(fid)
            except Exception as exc:
                if not file_not_found(exc):
                    raise ValueError(f"第 {ep} 集原文件查询失败：{exc}") from exc
                # Never offer a new copy over a same-name file with a different ID.
                if not any(r.get("name") in (f["name"], renamed.get(fid)) for r in rows):
                    absent.add(ep)
                continue
            if str(row.get("id")) != fid or row.get("is_dir") or not row.get("parent_id"):
                raise ValueError(f"无法确认第 {ep} 集原文件位置")
            if str(row["parent_id"]) != str(stage):
                elsewhere.add(ep)
                continue
        if row.get("trashed") or parent_missing or (offline and prior_failure):
            inaccessible.add(ep)
            continue
        digest = copy.get("sha1") or f.get("sha1")
        if (not f.get("size") or copy.get("size") != f["size"] or row.get("size") != f["size"]
                or not row.get("name") or row["name"] not in (f["name"], renamed.get(fid))
                or digest and (row.get("sha1") or "").upper() != digest.upper()):
            raise ValueError(f"第 {ep} 集暂存文件名称、大小或内容已变化，停止整理")
        available.add(ep)
    return (available, offline, sorted(absent - available - elsewhere - inaccessible),
            sorted(elsewhere), sorted(inaccessible - available - elsewhere))


def preview(ctx, storage):
    try:
        present = inventory(ctx, storage)
    except Exception as exc:
        if folder_not_found(exc):
            raise ValueError("目标目录不存在或无法访问（404），请重新选择季目录") from exc
        raise
    ns = ctx.ns("storage")
    files = (ns.get("manifest") or {}).get("files") or []
    available = {f["episode"] for f in files if f.get("season") == ctx.parsed.season
                 and type(f.get("episode")) is int}
    end = max([0, *ctx.parsed.episodes, *available, *present])
    if end > 9999:
        raise ValueError("集号超出范围")
    missing = set(range(1, end + 1)) - present
    only = ctx.ns("share_selection").get("only_episodes")
    if only:
        missing.intersection_update(only)
    checked = staged_pack(ctx)
    offline, absent, elsewhere, inaccessible = False, [], [], []
    if checked and missing:
        available, offline, absent, elsewhere, inaccessible = _live_episodes(ctx, storage, files, missing)
    return {"inaccessible": inaccessible, "stage_offline": offline, "absent": absent, "elsewhere": elsewhere,
            "live_checked": checked, "season": ctx.parsed.season, "present": len(present), "end": end,
            "missing": sorted(missing), "staged": sorted(missing & available),
            "unavailable": sorted(missing - available) if ns.get("landed") else []}


def bind_staged(ctx, storage):
    """Select only positively matched, staged files. Preserve the full receipt."""
    ns = ctx.ns("storage")
    org = ctx.ns("organize")
    org.pop("gap_batch", None)
    if (not enabled(ctx) or len(ctx.parsed.episodes) == 1 or org.get("single_episode")
            or ns.get("phase") != "stored" or not ns.get("landed")):
        return
    manifest = ns.get("manifest") or {}
    if (not (ctx.result or {}).get("storage_verified") or not manifest.get("staging_cid")
            or str(manifest.get("drive_id")) != str(storage.client.drive_id)):
        raise ValueError("暂存清单或资源库未核验，不能自动整理")
    report = preview(ctx, storage)
    allowed = set(report["staged"])
    previous = ctx.ns("library").get("season_scan")
    if previous and (previous["season"] != report["season"]
                     or allowed.difference(previous["staged"])):
        raise ValueError("缺集范围已扩大，请重新保存目标目录并确认最新清单")
    matches = {}
    for f in manifest["files"]:
        ep = f.get("episode")
        if f.get("season") != ctx.parsed.season or ep not in allowed:
            continue
        name = f["name"]
        s, detected = episode_of(name)
        rows = [x for x in ns["landed"] if x.get("name") == name and not x.get("is_dir")]
        if (type(ep) is not int or detected != ep or s not in (None, ctx.parsed.season)
                or variety_episode(name) or ep in matches or len(rows) != 1
                or not rows[0].get("id") or not f.get("size") or rows[0]["size"] != f["size"]):
            raise ValueError(f"无法唯一核验已转存的第 {ep} 集，未移动文件")
        matches[ep] = str(rows[0]["id"])
    if not matches:
        raise ValueError("暂存中没有可补的集，未移动或重复转存。目录缺集：" + str(report["missing"]))
    if len(set(matches.values())) != len(matches):
        raise ValueError("暂存文件 ID 重复，停止整理")
    org["gap_batch"] = {"ids": list(matches.values()), "episodes": sorted(matches),
                        "stage": str(manifest["staging_cid"]), "unavailable": report["unavailable"]}
    ctx.ns("library")["season_scan"] = report
    ctx.log(f"仅整理已转存的第 {sorted(matches)} 集，暂存未提供 {report['unavailable']}")


def check_copy(ctx, present):
    ns = ctx.ns("storage")
    manifest = ns["manifest"]
    target = ctx.ns("library")["manual_destination"]
    if str(ctx.save_dir_cid) != target["id"] or str(manifest.get("drive_id")) != target["drive_id"]:
        raise ValueError("保存位置已改变，请重新核对")
    only = ctx.ns("share_selection").get("only_episodes")
    seen = set()
    for row in manifest["files"]:
        ep = row.get("episode")
        if (type(ep) is not int or row.get("season") != ctx.parsed.season
                or ep in seen or ep in present or (only and ep not in only)):
            raise ValueError(f"清单集号 {ep} 重复、已存在或不属于当前范围")
        seen.add(ep)


def verify_recovery(ctx, storage, episodes, target):
    # Only an explicit recovery draft may use the share again.
    if (not staged_pack(ctx) or target.get("mode") != "exact"
            or any(target.get(k) != ctx.ns("library")["manual_destination"].get(k)
                   for k in ("id", "drive_id", "path", "mode"))):
        raise ValueError("原任务或目标季目录已变化，请重新扫描")
    report = preview(ctx, storage)
    if not episodes or not set(episodes).issubset(recoverable(report)):
        raise ValueError("仅允许补回目标目录缺失且原文件或暂存目录已不可用的集数，请重新扫描")


def recoverable(scan):
    return set(scan.get("absent") or []) | set(scan.get("inaccessible") or [])
