"""任务操作：批准、忽略、重试、重新识别、重新整理、核验转存、修正识别结果。

人工裁决（批准、忽略、修正）在这里记成带标签的样本（``feedback`` 表），供解析示例、偏好决策、通过率统计与本地评测使用。
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
from dataclasses import asdict, replace
from typing import Any


from .. import messages, repair, season_gaps, source_audit, subscriptions
from ..media import is_video
from ..parse_rules import _ALI_SHARE_RE, _PWD_RE, parse_aliyun_share_link, share_provider
from ..contracts import Decision, ParsedResource, PipelineContext, TaskState
from ..validation import MEDIA_SCHEMA, validate_resource
from .base import ConflictError, NotFoundError, ServiceBase

log = logging.getLogger("reelay.service")

# 排队中、执行中或已完成的任务：不能重新识别或修改
_BUSY = (TaskState.RECEIVED, TaskState.PARSED, TaskState.QUEUED, TaskState.SAVING, TaskState.STORED,
         TaskState.ORGANIZING, TaskState.DONE)


class TaskOpsMixin(ServiceBase):
    """任务的人工操作；只改任务状态，115 操作由 Worker 执行。"""

    def _verify_existing_episode_folder(
        self, ctx: PipelineContext, folder_id: str, drive_id: str,
        mode: str = "existing",
    ) -> dict[str, Any]:
        """Verify a user-picked Aliyun destination without writing cloud data.

        "existing" preserves strict legacy E247 checks. "exact" saves files
        directly into any existing folder; "organized" uses that folder as
        the root for ordinary <title>/Season XX organization. The latter two
        are available to corrected Telegram tasks, including whole seasons.
        """
        if mode not in ("existing", "exact", "organized", "series"):
            raise ValueError("保存方式无效，请重新选择")
        if mode == "existing":
            if not ctx.raw.extra.get("manual_import") or len(ctx.episode_pairs()) != 1:
                raise ConflictError("原有剧集目录模式仅支持人工确认的单集任务")
            if not ctx.ns("share_selection").get("file_id"):
                raise ConflictError("请先锁定单个源视频，再选择已有剧集目录")
        # Location selection must not depend on an AI classification. The
        # transfer/organizer validates title and episodes before any write.
        # Legacy "existing" E247 mode still needs a known work/one file.
        if mode == "existing":
            if not ctx.parsed or not ctx.parsed.title or ctx.parsed.media_type not in ("anime", "tv", "movie"):
                raise ConflictError("已有剧集目录模式须先确认正确的影视作品身份")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", folder_id) or folder_id in ("0", "root"):
            raise ValueError("请选择阿里云盘已有的非根目录文件夹")
        provider = (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")
                    or self.pipeline.cfg["defaults"].get("storage", "p115"))
        if provider != "aliyun":
            raise ConflictError("指定阿里云盘目录只支持阿里云盘任务，不能跨网盘转存")
        storage = self.pipeline.reg.get_provider("storage", "aliyun")
        try:
            actual_drive = str(storage.client.drive_id)
            if not drive_id or actual_drive != drive_id:
                raise ConflictError("阿里云盘资源库已变化，请重新选择目录")
            library = storage.library()
            attr = library.get_attr(folder_id)
            path = storage.dir_path(folder_id)
            if mode == "existing":
                children = library.iterdir(folder_id)
        except ConflictError:
            raise
        except Exception:
            raise ConflictError("无法核验所选目录是否仍存在于阿里云盘资源库，请刷新后重选") from None
        if (not attr.get("is_dir") or str(attr.get("id")) != folder_id
                or not path or not path.startswith("/")
                or any(part.casefold().startswith(".reelay-") for part in path.split("/"))):
            raise ConflictError("所选位置不是可用的阿里云盘资源库目录")
        title = (ctx.parsed.title or "").strip() if ctx.parsed else ""
        if mode == "existing":
            if not any(not item.get("is_dir") and is_video(item.get("name", ""))
                       for item in children):
                raise ConflictError("这个文件夹没有已有视频，请进入实际存放旧集的最终目录后再选择")
            if title.casefold() not in path.casefold():
                raise ConflictError(f"所选目录路径没有包含「{title}」，请选该作品原有的剧集文件夹")
        return {
            "id": folder_id, "drive_id": actual_drive, "path": path,
            "title": title or None,
            "media_type": ctx.parsed.media_type if ctx.parsed else None,
            "season": ctx.parsed.season if ctx.parsed else None,
            "pairs": [list(pair) for pair in ctx.episode_pairs()] if ctx.parsed else [],
            "share_code": ctx.parsed.share_code if ctx.parsed else None,
            "provider": "aliyun", "mode": mode,
        }

    async def approve(self, task_id: str, *, save_dir_alias: str | None = None,
                      existing_folder_id: str | None = None,
                      existing_drive_id: str | None = None,
                      destination_mode: str = "existing") -> None:
        """save_dir_alias 是手动指定的目录：与自动分类不一致时直接存入，不套用分类子目录。"""
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.PENDING_APPROVAL:
            raise ConflictError("任务不是待审批状态")
        # A saved per-task location must remain authoritative even if this
        # approval happens after reopening the panel or correcting metadata.
        manual = ctx.ns("library").get("manual_destination") or {}
        if manual and not existing_folder_id and not save_dir_alias:
            existing_folder_id = manual["id"]
            existing_drive_id = manual["drive_id"]
            destination_mode = manual["mode"]
        changed = ctx.ns("task").get("source_url_override") or {}
        if changed:
            selected = ctx.ns("share_selection")
            folder_hint = changed.get("folder_id")
            if (not (selected.get("folder_id") or selected.get("file_id"))
                    or selected.get("share_code") != ctx.parsed.share_code
                    or selected.get("provider") != "aliyun"
                    or folder_hint and selected.get("folder_id") != folder_hint):
                raise ConflictError(
                    "更换分享地址后，请重新读取分享并确认来源文件夹或单集文件；"
                    "链接带 /folder/ 时必须确认相同的文件夹 ID")
        if (ctx.raw.extra.get("manual_review")
                or (ctx.raw.extra.get("manual_import") and ctx.raw.extra.get("manual_unlabeled"))):
            p = ctx.parsed
            if not p or not p.title or p.media_type not in ("anime", "tv", "movie"):
                raise ConflictError("人工提交的分享请先填写真实片名、类型，保存后再确认转存")
            if p.media_type in ("anime", "tv"):
                is_bulk_recovery = bool(ctx.ns("task").get("force_missing_range"))
                is_full_copy = bool(ctx.ns("task").get("force_copy_all"))
                if len(ctx.episode_pairs()) != 1 and not (is_bulk_recovery or is_full_copy):
                    raise ConflictError("人工单集转存必须明确唯一季集号，禁止盲目整季复制")
                # Full-copy mode binds the entire checked source version, not
                # the single episode originally announced in the Telegram post.
                if not (is_bulk_recovery or is_full_copy) and ctx.source_rule.get("episodes_from") != "message":
                    raise ConflictError("已修正的单集范围未绑定，请先保存识别结果")
                if not (ctx.ns("share_selection").get("file_id")
                        or ctx.ns("share_selection").get("folder_id")):
                    raise ConflictError("请先读取分享列表，选择正确的源文件或源文件夹，再确认转存")
            if ctx.raw.extra.get("manual_unlabeled") and not (
                    save_dir_alias or existing_folder_id or ctx.ns("library").get("pinned")):
                raise ConflictError("只有分享链接的手动任务必须明确选择目标保存目录，避免误存到默认路径")
        forced_range = ctx.ns("task").get("force_missing_range") or {}
        if forced_range:
            selected = ctx.ns("share_selection")
            if (ctx.source_rule.get("storage") != "aliyun"
                    or ctx.parsed.season != forced_range.get("season")
                    or ctx.parsed.share_code != forced_range.get("share_code")
                    or ctx.parsed.episodes != forced_range.get("episodes")
                    or selected.get("only_episodes") != forced_range.get("episodes")
                    or not selected.get("folder_id")
                    or selected.get("share_code") != ctx.parsed.share_code
                    or selected.get("provider") != "aliyun"
                    or selected.get("file_id")):
                raise ConflictError("批量补集需先选择同一季明确集号，并确认唯一的分享版本文件夹")
            if not existing_folder_id or destination_mode != "exact":
                raise ConflictError("批量补集必须选择阿里云盘最终 Season 文件夹，保存方式为直接存入")
            # Persist the reviewed subset as the source scope. A no-op parsed
            # save must never turn this authorized 1-15 batch into whole-share.
            ctx.source_rule["episodes_from"] = "message"
        full_copy = ctx.ns("task").get("force_copy_all") or {}
        if full_copy:
            selected = ctx.ns("share_selection")
            if (ctx.source_rule.get("storage") != "aliyun"
                    or not ctx.parsed or ctx.parsed.share_code != full_copy.get("share_code")
                    or ctx.parsed.season != full_copy.get("season")
                    or not selected.get("folder_id") or selected.get("file_id")
                    or selected.get("share_code") != ctx.parsed.share_code
                    or selected.get("provider") != "aliyun"
                    or selected.get("only_episodes")):
                raise ConflictError("全部转存必须确认正确的作品季号和一个完整的分享来源文件夹")
            if not existing_folder_id or destination_mode != "exact":
                raise ConflictError("全部转存需明确选择阿里云盘最终 Season 文件夹，并使用直接存入")
            ctx.source_rule["episodes_from"] = "share"
            try:
                fresh = await asyncio.to_thread(self._checked_full_share_snapshot, ctx)
                if fresh != full_copy.get("source_files"):
                    raise ValueError("选定版本文件夹的文件清单已经改变，先重新选择来源版本")
                full_copy["approved_files"] = fresh
                ctx.log(f"严格核对来源版本「{selected.get('path')}」共 {len(fresh)} 个视频："
                        "本次全部复制，旧入库集数不跳过；已有文件不覆盖")
            except Exception as exc:
                raise ConflictError(f"无法核验全部源文件，未排队：{exc}") from exc
        forced = ctx.ns("task").get("force_single_copy") or {}
        if forced:
            selected = ctx.ns("share_selection")
            if (ctx.source_rule.get("storage") != "aliyun"
                    or not selected.get("file_id")
                    or selected.get("share_code") != ctx.parsed.share_code
                    or selected.get("provider") != "aliyun"
                    or [list(pair) for pair in ctx.episode_pairs()]
                    != [[forced.get("season"), forced.get("episode")]]):
                raise ConflictError("强制转存仅支持已核对的单集；请先选择精确源文件")
            if not existing_folder_id or destination_mode != "exact":
                raise ConflictError("强制转存必须明确选择阿里云盘最终剧集文件夹，保存方式为直接存入")
        if existing_folder_id and save_dir_alias:
            raise ConflictError("按已有剧集目录保存与选择分类目录只能二选一")
        if bool(existing_folder_id) != bool(existing_drive_id):
            raise ValueError("已有目录的文件夹 ID 和资源库 ID 必须同时提供")
        if existing_folder_id:
            # The directory picker works before identification, but an
            # actual COPY must never treat that freedom as permission to
            # transfer an unrecognized work or an unbounded season pack.
            if (not ctx.parsed or not ctx.parsed.title
                    or ctx.parsed.media_type not in ("anime", "tv", "movie")):
                raise ConflictError("目标目录已保存，但转存前仍需确认片名与影视类型")
            if (ctx.parsed.media_type in ("tv", "anime") and not ctx.episode_pairs()
                    and not (forced_range or full_copy)):
                raise ConflictError("目标目录已保存，但剧集尚缺明确季集信息，禁止盲目整季复制")
            existing = await asyncio.to_thread(self._verify_existing_episode_folder,
                                               ctx, existing_folder_id, existing_drive_id,
                                               destination_mode)
            if forced_range:
                storage_provider = self.pipeline.reg.get_provider("storage", "aliyun")
                try:
                    report = await asyncio.to_thread(
                        repair.scan_exact_season_episodes, storage_provider,
                        existing_folder_id, forced_range["season"], forced_range["episodes"])
                except Exception as exc:
                    raise ConflictError(f"读取实际云盘目录失败，未排队补集：{exc}") from exc
                if report["drive_id"] != existing_drive_id:
                    raise ConflictError("资源库身份发生变化，禁止将补集复制到另一个网盘")
                if not report["missing"]:
                    raise ConflictError("您选择的集数已全部存在于此文件夹，无需批量转存")
                ctx.log("批量补集提交前只读扫描：" +
                        f"已有 {len(report['present'])} 集，实际缺 {len(report['missing'])} 集")
            ctx.ns("library")["direct_existing"] = existing
            ctx.ns("library")["manual_destination"] = {
                key: existing[key] for key in ("id", "drive_id", "path", "mode", "provider")
            }
            ctx.ns("library").pop("pinned", None)
            mode_text = ("按作品和季整理" if destination_mode == "organized"
                         else "直接存入，不套用自动分类")
            ctx.log(f"人工指定阿里云盘最终保存位置：{existing['path']}（{mode_text}）")
        else:
            ctx.ns("library").pop("direct_existing", None)
        advice = self.advice_action(ctx)
        if save_dir_alias:
            provider = (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")
                        or self.pipeline.cfg["defaults"].get("storage", "p115"))
            self._validate_alias(save_dir_alias, provider=provider)
            ctx.save_dir_alias = save_dir_alias
            ctx.ns("library")["pinned"] = save_dir_alias
        elif ctx.ns("library").pop("pinned", None):
            ctx.save_dir_alias = None  # 撤销此前手动指定的目录，重新按分类
        # Preview and approval audit must reflect the manually pinned target.
        target = self.pipeline.target_preview(ctx)
        ctx.state = TaskState.QUEUED
        ctx.ns("task")["user_approved"] = True
        ctx.ns("task").pop("skip", None)
        ctx.log("管理端批准并加入队列；只有网盘复制完成并核验后才算已入库，去重可能跳过")
        self._update(ctx, expected=TaskState.PENDING_APPROVAL)
        self._record(ctx, "approve", {"save_dir_alias": save_dir_alias or None, "target": target,
                                      "existing_folder": bool(existing_folder_id),
                                      "destination_mode": destination_mode if existing_folder_id else None}, advice)
        try:
            self._suggest_subscription(ctx)
        except Exception as exc:  # noqa: BLE001 - 订阅建议不影响批准
            log.warning("订阅建议生成失败：%s", exc)

    def repair_check(self, task_id: str) -> dict[str, Any]:
        """Read-only inspection of originally organized cloud file IDs."""
        ctx = self._require_context(task_id)
        if "repair_missing" not in self.task_actions(ctx):
            raise ConflictError("只有阿里云盘已完成且未隔离的任务支持核验补转")
        original = ctx.ns("storage").get("manifest") or {}
        if not original.get("drive_id"):
            raise ConflictError("旧任务没有资源库 ID，不能安全核验丢失文件")
        storage = self.pipeline.reg.get_provider("storage", "aliyun")
        children = [self.store.get_task(child_id)
                    for child_id in ctx.ns("task").get("repair_children", [])]
        try:
            return repair.check_saved_files(
                ctx, storage, [child for child in children if child is not None])
        except (ValueError, RuntimeError) as exc:
            raise ConflictError(str(exc)) from exc
        except Exception as exc:  # Aliyun API/network errors are not evidence of absence
            log.warning("任务 %s 云盘实时补存核验失败（%s），未修改任务",
                        ctx.task_id, type(exc).__name__)
            raise ConflictError("无法完成云盘实时核验（网络或接口错误）；未执行转存，请稍后重试") from exc

    def repair_missing(self, task_id: str, missing_ids: list[str]) -> dict[str, Any]:
        """Queue *only verified missing* files as a new task, never replay DONE.

        This is not a version upgrade or forced overwrite. Every file is
        rechecked here and again by the Worker before sending a copy request.
        """
        if not missing_ids or len(missing_ids) > 100 or len(set(missing_ids)) != len(missing_ids):
            raise ValueError("请选择核验为丢失的 1～100 个文件")
        ctx = self._require_context(task_id)
        report = self.repair_check(task_id)
        if report["uncertain"]:
            raise ConflictError("部分文件位置不确定，请先人工核对，禁止批量重新转存")
        missing = {row["old_id"]: row for row in report["missing"]}
        if any(file_id not in missing for file_id in missing_ids):
            raise ConflictError("文件状态已变化或并未丢失，请重新核验后再补转")
        selected = [missing[file_id] for file_id in missing_ids]
        seasons = {row["season"] for row in selected if row["episode"] is not None}
        if len(seasons) > 1:
            raise ConflictError("跨多季合集请每次选择同一季的丢失文件补转")
        new_ctx = PipelineContext(copy.deepcopy(ctx.raw))
        new_ctx.raw.msg_id = f"{ctx.raw.msg_id}:repair:{new_ctx.task_id}"
        new_ctx.raw.extra["repair_of"] = ctx.task_id
        new_ctx.parsed = copy.deepcopy(ctx.parsed)
        if seasons:
            new_ctx.parsed.season = next(iter(seasons))
            new_ctx.parsed.episodes = sorted({row["episode"] for row in selected})
        new_ctx.state, new_ctx.decision = TaskState.QUEUED, Decision.SAVE
        new_ctx.source_rule = copy.deepcopy(ctx.source_rule)
        new_ctx.source_rule["storage"] = "aliyun"
        new_ctx.source_rule["episodes_from"] = "message"
        new_ctx.save_dir_alias = ctx.save_dir_alias
        new_ctx.meta["runtime"] = copy.deepcopy(ctx.meta.get("runtime") or {})
        new_ctx.meta["tmdb"] = copy.deepcopy(ctx.meta.get("tmdb") or {})
        original_library = ctx.meta.get("library") or {}
        original_mode = (original_library.get("direct_existing") or {}).get("mode")
        # Exact old destination keeps a flat layout. Otherwise preserve the
        # original normalized category + title + Season path under the old root.
        mode = "exact" if original_mode in ("exact", "existing") else "repair"
        new_ctx.meta["library"] = {
            "relative_category": "" if mode == "exact"
                                 else original_library.get("relative_category", ""),
            "direct_existing": {
                "id": report["base_cid"], "drive_id": report["drive_id"],
                "path": report["base_path"], "provider": "aliyun",
                "title": new_ctx.parsed.title, "media_type": new_ctx.parsed.media_type,
                "share_code": new_ctx.parsed.share_code, "mode": mode,
                "pairs": [list((row["season"], row["episode"])) for row in selected
                          if row["episode"] is not None],
            },
        }
        selection = ctx.meta.get("share_selection") or {}
        new_selection = {}
        if seasons:
            new_selection["only_episodes"] = list(new_ctx.parsed.episodes)
        if len(selected) == 1 and selected[0]["episode"] is not None:
            row = selected[0]
            original_info = next((item for item in
                                  (ctx.ns("storage")["manifest"].get("files") or [])
                                  if str(item.get("id")) == row["source_id"]), {})
            new_selection.update(
                file_id=row["source_id"], file_name=row["source_name"],
                file_path=original_info.get("share_path") or "",
                file_size=row["source_size"],
                share_code=new_ctx.parsed.share_code, provider="aliyun")
        elif selection.get("folder_id"):
            for name in ("folder_id", "path", "share_code", "provider"):
                if name in selection:
                    new_selection[name] = selection[name]
        new_ctx.meta["share_selection"] = new_selection
        new_ctx.ns("task")["repair"] = {
            "source_task_id": ctx.task_id, "drive_id": report["drive_id"],
            "files": [dict(row) for row in selected],
        }
        new_ctx.log(f"人工确认原任务 {ctx.task_id} 缺失 {len(selected)} 个云盘文件；"
                    "新任务仅补缺失文件，保留旧入库历史和去重表")
        try:
            self.store.queue_repair_task(ctx, new_ctx)
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc
        return {"ok": True, "task_id": new_ctx.task_id, "state": new_ctx.state.value,
                "file_count": len(selected)}

    def reopen_duplicate(self, task_id: str) -> dict[str, Any]:
        """Let an operator inspect a fully skipped bundle for newly missing
        episodes. This changes only the local task state, not any cloud file.
        The first automatic duplicate decision still remains in task history.
        """
        ctx = self._require_context(task_id)
        previous = ctx.state
        storage = ctx.ns("storage")
        skip = ctx.ns("task").get("skip") or {}
        if (previous != TaskState.SKIPPED or skip.get("kind") != "duplicate"
                or not ctx.parsed or ctx.parsed.media_type not in ("tv", "anime")
                or not ctx.parsed.title or not ctx.parsed.share_code
                or storage.get("manifest") or storage.get("landed")
                or storage.get("phase") in ("receiving", "stored")):
            raise ConflictError("只有未发生转存的剧集「重复跳过」任务可以重新检查缺集")
        ctx.state = TaskState.PENDING_APPROVAL
        ctx.decision = Decision.ASK
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task")["user_reopened_duplicate"] = True
        ctx.ns("task").pop("skip", None)
        ctx.source_rule["approval_mode"] = "manual"
        ctx.log("人工重新检查此前自动跳过的分享：可指定需要补的集数；不会关闭已有集去重")
        self._update(ctx, expected=previous)
        return self.get_task(task_id)

    def force_reopen_duplicate(self, task_id: str) -> dict[str, Any]:
        """Explicit manual override of a stale SxxExx ledger, NOT a global dedup switch.

        Requires an exact source file and an existing destination before approval.
        It does not remove historical DONE receipts or delete cloud files.
        """
        ctx = self._require_context(task_id)
        if "force_reopen_duplicate" not in self.task_actions(ctx):
            raise ConflictError("只能对未发生转存的阿里云盘单集重复任务人工强制转存")
        season, episode = ctx.episode_pairs()[0]
        ctx.ns("task")["force_single_copy"] = {
            "season": season, "episode": episode,
            "share_code": ctx.parsed.share_code,
        }
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task")["user_reopened_duplicate"] = True
        ctx.ns("task").pop("skip", None)
        ctx.ns("share_selection").clear()
        ctx.ns("share_selection")["only_episodes"] = [episode]
        ctx.ns("library").pop("direct_existing", None)
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.source_rule["approval_mode"] = "manual"
        ctx.source_rule["episodes_from"] = "message"
        ctx.log(f"人工选择强制重新转存 S{season:02d}E{episode:03d}："
                "旧入库记录保留；必须选择精确分享源文件及最终目标文件夹，禁止自动覆盖或删除")
        self._update(ctx, expected=TaskState.SKIPPED)
        return self.get_task(task_id)

    def force_missing_range(self, task_id: str, episodes: list[int]) -> dict[str, Any]:
        """Human-authorized batch retransfer of physically absent episodes.

        A historical duplicate task is reopened once. After user selects ONE
        share version and the original season folder, the Worker independently
        checks the actual files before any copy. Old DONE records are retained.
        """
        ctx = self._require_context(task_id)
        if "force_missing_range" not in self.task_actions(ctx):
            raise ConflictError("仅支持阿里云盘人工补集或已核验的成功任务")
        recovering = ctx.state == TaskState.NEED_MANUAL
        original = ctx if recovering or ctx.state == TaskState.DONE else None
        previous_state = ctx.state
        if (not episodes or len(episodes) > 100
                or any(type(ep) is not int or not 1 <= ep <= 2000 for ep in episodes)
                or len(set(episodes)) != len(episodes)):
            raise ValueError("请输入同一季的 1～100 个不重复集号，范围 1～2000")
        season = ctx.parsed.season
        if type(season) is not int or not 1 <= season <= 100:
            raise ConflictError("请先确认作品季号，再批量补集")
        requested = sorted(episodes)
        if recovering:
            target = ctx.ns("library")["manual_destination"]
            if not set(requested).issubset(season_gaps.recoverable(ctx.ns("library")["season_scan"])):
                raise ConflictError("只能申请扫描确认原文件或暂存目录不可用的集数")
            try:
                with self.pipeline.scope(ctx):
                    season_gaps.verify_recovery(ctx, self.pipeline.reg.get_provider("storage", "aliyun"),
                                                requested, target)
            except Exception as exc:
                raise ConflictError(str(exc)) from exc
        if original:
            # A completed task must remain DONE with its original receipt.
            # Clone only the proven share/work metadata into a new pending
            # draft. No cloud write and no old episode-ledger mutation.
            ctx = PipelineContext(copy.deepcopy(original.raw))
            ctx.raw.msg_id = f"{original.raw.msg_id}:bulk:{ctx.task_id}"
            ctx.raw.extra["bulk_from"] = original.task_id
            ctx.parsed = copy.deepcopy(original.parsed)
            ctx.source_rule = copy.deepcopy(original.source_rule)
            ctx.source_rule["storage"] = "aliyun"
            ctx.save_dir_alias = original.save_dir_alias
            ctx.meta["runtime"] = copy.deepcopy(original.meta.get("runtime") or {})
            ctx.meta["tmdb"] = copy.deepcopy(original.meta.get("tmdb") or {})
        if recovering:
            ctx.ns("task")["recover_staged_from"] = original.task_id
            ctx.ns("library")["manual_destination"] = copy.deepcopy(target)
        ctx.ns("task")["force_missing_range"] = {
            "season": season, "episodes": requested, "share_code": ctx.parsed.share_code,
            **({"origin_share_code": ctx.parsed.share_code} if recovering else {}),
        }
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task")["user_reopened_duplicate"] = True
        ctx.ns("task").pop("skip", None)
        ctx.ns("share_selection").clear()
        ctx.ns("share_selection")["only_episodes"] = requested
        ctx.ns("library").pop("direct_existing", None)
        ctx.parsed.episodes = requested
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.source_rule["approval_mode"] = "manual"
        ctx.source_rule["episodes_from"] = "message"
        ctx.log(f"人工申请批量补回 S{season:02d} 的 {len(requested)} 集："
                "旧入库记录不会删除；需明确选分享版本与最终保存文件夹，"
                "实际缺集以云盘实时只读扫描为准")
        if original:
            try:
                self.store.queue_bulk_missing_draft(original, ctx)
            except ValueError as exc:
                raise ConflictError(str(exc)) from exc
        else:
            self._update(ctx, expected=previous_state, reset_retries=previous_state == TaskState.FAILED)
        return self.get_task(ctx.task_id)

    def _checked_full_share_snapshot(self, ctx: PipelineContext) -> list[dict[str, Any]]:
        """Read-only authoritative source list for human-authorized full copy.

        The same file IDs/names/sizes must survive source-folder confirmation,
        approval, and Worker preparation; never use a different version if the
        share changes. This method performs no cloud mutations.
        """
        from ...providers.storage import ShareStorage, share_folder_choices

        selected = ctx.ns("share_selection")
        full = ctx.ns("task").get("force_copy_all") or {}
        if not selected.get("folder_id") or not full:
            raise ValueError("请先确认要全部转存的来源版本文件夹")
        provider = self.pipeline.reg.get_provider("storage", "aliyun")
        with self.pipeline.scope(ctx):
            listing = provider._share_files(ctx)
            choice = ShareStorage._select(ctx, listing)
        folders = share_folder_choices(listing)
        folder = next((x for x in folders if x["folder_id"] == selected["folder_id"]), None)
        files = choice.get("files") or []
        if (not folder or not 1 <= len(files) <= 100
                or len(files) != folder["count"]
                or any(x.get("season") != full["season"]
                       or type(x.get("episode")) is not int
                       or not x.get("id") or not x.get("name")
                       or type(x.get("size")) is not int or x["size"] <= 0
                       for x in files)
                or len({x["episode"] for x in files}) != len(files)
                or len({str(x["id"]) for x in files}) != len(files)):
            raise ValueError("分享版本中存在其他季、重复、未识别或超过 100 个视频，不能全部转存")
        return sorted(
            [{"id": str(x["id"]), "name": x["name"], "size": x["size"],
              "season": x["season"], "episode": x["episode"],
              "share_path": x.get("share_path") or ""} for x in files],
            key=lambda x: (x["season"], x["episode"]))

    def force_copy_all(self, task_id: str) -> dict[str, Any]:
        """Explicitly copy every verified episode in ONE selected source folder.

        Different from normal dedup and missing-only repair: user authorizes
        copying even if an earlier receipt or same-episode file exists. Never
        delete original cloud content. DONE tasks get independent drafts.
        """
        ctx = self._require_context(task_id)
        if "force_copy_all" not in self.task_actions(ctx):
            raise ConflictError("仅支持阿里云盘可人工处理的剧集/动漫任务；执行中不能改为全部转存")
        original = ctx if ctx.state == TaskState.DONE else None
        previous_state = ctx.state
        if original:
            ctx = PipelineContext(copy.deepcopy(original.raw))
            ctx.raw.msg_id = f"{original.raw.msg_id}:all:{ctx.task_id}"
            ctx.raw.extra["bulk_from"] = original.task_id
            ctx.parsed = copy.deepcopy(original.parsed)
            ctx.source_rule = copy.deepcopy(original.source_rule)
            ctx.source_rule["storage"] = "aliyun"
            ctx.save_dir_alias = original.save_dir_alias
            ctx.meta["runtime"] = copy.deepcopy(original.meta.get("runtime") or {})
            ctx.meta["tmdb"] = copy.deepcopy(original.meta.get("tmdb") or {})
        ctx.ns("task")["force_copy_all"] = {
            "season": ctx.parsed.season, "share_code": ctx.parsed.share_code,
        }
        ctx.ns("task").pop("force_missing_range", None)
        ctx.ns("task").pop("force_single_copy", None)
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task")["user_reopened_duplicate"] = True
        ctx.ns("task").pop("skip", None)
        ctx.ns("share_selection").clear()
        ctx.ns("library").pop("direct_existing", None)
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.source_rule["approval_mode"] = "manual"
        ctx.source_rule["episodes_from"] = "share"
        ctx.log(f"人工选择第 {ctx.parsed.season} 季「全部转存」："
                "须先选择分享版本文件夹和现有 Season 目标文件夹；"
                "忽略旧入库集数但不删除、覆盖现有文件")
        if original:
            try:
                self.store.queue_bulk_missing_draft(original, ctx)
            except ValueError as exc:
                raise ConflictError(str(exc)) from exc
        else:
            self._update(ctx, expected=previous_state,
                         reset_retries=previous_state == TaskState.FAILED)
        return self.get_task(ctx.task_id)

    def set_episode_selection(self, task_id: str, episodes: list[int]) -> dict[str, Any]:
        """Per-task subset of episodes, with mandatory existing-content dedup.

        Empty list restores automatic share/message selection. Never let this
        edit override a verified transfer, quarantine, or a busy Worker task.
        """
        ctx = self._require_context(task_id)
        storage = ctx.ns("storage")
        if (ctx.ns("task").get("force_single_copy") or ctx.ns("task").get("force_missing_range")
                or ctx.ns("task").get("force_copy_all")):
            raise ConflictError("强制转存已固定来源范围；如需更改请选择新的人工任务")
        if ctx.state not in (TaskState.PENDING_APPROVAL, TaskState.FAILED):
            raise ConflictError("只能在待确认或尚未转存的失败任务中指定补集")
        if storage.get("manifest") or storage.get("landed") or storage.get("phase") == "receiving":
            raise ConflictError("该任务存在转存检查点，禁止修改要复制的集数")
        if not ctx.parsed or not ctx.parsed.title or ctx.parsed.media_type not in ("tv", "anime"):
            raise ConflictError("请先保存真实片名和剧集/动漫类型")
        if ctx.parsed.season is None or not 1 <= ctx.parsed.season <= 100:
            raise ConflictError("请先确认季号，再选择要补的集数（不能跨季）")
        if len(episodes) > 100 or any(type(ep) is not int or not 1 <= ep <= 2000 for ep in episodes):
            raise ValueError("本次最多选择 100 集，集号必须是 1～2000 的整数")
        if len(episodes) != len(set(episodes)):
            raise ValueError("集号有重复，请去重后提交")
        selected = sorted(episodes)
        selection = ctx.ns("share_selection")
        # File ID and folder version are tied to the previous requested set:
        # force a fresh read instead of reusing a wrong file or HDR folder.
        old = selection.get("only_episodes") or []
        if selected != old:
            # A source subset invalidates source IDs, not a user-picked
            # destination. _resolve_directory still checks identity and path.
            library = ctx.ns("library")
            library.pop("season_scan", None)
            manual = library.get("manual_destination") or {}
            direct = library.get("direct_existing") or {}
            if (manual.get("mode") not in ("exact", "series", "organized")
                    or any(manual.get(k) != direct.get(k)
                           for k in ("id", "drive_id", "path", "provider", "mode"))):
                library.pop("direct_existing", None)
            for key in ("file_id", "file_name", "file_path", "file_size",
                        "folder_id", "path"):
                selection.pop(key, None)
            selection.pop("only_episodes", None)
            if selected:
                selection["only_episodes"] = selected
            ctx.log("人工指定只补 " + (", ".join(f"E{ep:03d}" for ep in selected)
                                       if selected else "恢复自动判断")
                    + "；已有核验集仍自动跳过，不允许借此洗版")
            self._update(ctx, expected=ctx.state)
        return self.get_task(task_id)

    def select_task_destination(
        self, task_id: str, *, folder_id: str, drive_id: str, mode: str = "exact",
    ) -> dict[str, Any]:
        """Choose a real cloud folder for ANY non-running Aliyun task.

        Choosing is distinct from copying or moving. The choice is durable
        across reparse, correction, retries and pane reopening. No cloud write.
        In-flight jobs cannot be rerouted because a copy could already be
        running; the picker remains visible but application is locked.
        """
        ctx = self._require_context(task_id)
        provider = (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")
                    or self.pipeline.cfg["defaults"].get("storage", "p115"))
        if provider != "aliyun":
            raise ConflictError("当前仅支持阿里云盘任务的自选目标文件夹")
        if ctx.state in _BUSY and ctx.state != TaskState.DONE:
            raise ConflictError("任务正在排队、转存或整理，必须先确认当前操作结束，禁止途中改变文件目标")
        if mode not in ("exact", "organized", "series"):
            raise ValueError("保存方式应为直接存入、按作品建子目录或在现有作品内按季归档")
        destination = self._verify_existing_episode_folder(ctx, folder_id, drive_id, mode)
        previous = ctx.state
        library = ctx.ns("library")
        library["manual_destination"] = {
            key: destination[key] for key in ("id", "drive_id", "path", "mode", "provider")
        }
        storage = ctx.ns("storage")
        library.pop("season_scan", None)
        ctx.ns("organize").pop("gap_result", None)
        if season_gaps.enabled(ctx) and ctx.state != TaskState.DONE:
            provider_obj = self.pipeline.reg.get_provider("storage", "aliyun")
            try:
                with self.pipeline.scope(ctx):
                    org = ctx.ns("organize")
                    if ("改名失败" in (org.get("error") or "") and "NotFound.File" in org["error"]):
                        org["failed_stage"] = str((storage.get("manifest") or {}).get("staging_cid"))
                    library["season_scan"] = season_gaps.preview(ctx, provider_obj)
                    if not library["season_scan"].get("stage_offline"):
                        org.pop("failed_stage", None)
                    if (library["season_scan"].get("live_checked")
                            and "NotFound." in (ctx.ns("organize").get("error") or "")):
                        ctx.ns("organize").pop("error", None)
            except Exception as exc:
                raise ConflictError(f"缺集扫描失败，未保存：{exc}") from exc
        if ctx.state == TaskState.NEED_MANUAL and (
                storage.get("manifest") and storage.get("phase") != "stored"):
            # Unknown remote copy outcome: a choice is recorded but it must
            # not alter the original target or the immutable copy checkpoint.
            ctx.log(f"已选择未来整理目标：{destination['path']}，当前复制结果尚待核验；"
                    "不会移动、更名或重复转存任何文件")
        elif ctx.state == TaskState.DONE:
            ctx.log(f"已选择已入库文件的新目标：{destination['path']}；"
                    "已完成的文件不会自动移动，须另行点击确认移动")
        elif storage.get("landed") and storage.get("phase") == "stored":
            # This task is already copied. Reorganization uses the immutable
            # landed IDs; do not issue another share-copy request.
            library["direct_existing"] = destination
            library.pop("relative_category", None)
            library.pop("category_path", None)
            ctx.save_dir_cid = folder_id
            ctx.log(f"已选择转存后整理目标：{destination['path']}；"
                    "须确认重新整理，仅按已转存文件 ID 移动，不重新复制")
        else:
            # A manual target should survive corrected metadata and reruns.
            # It is rebound to current title/share when before_save executes.
            library["direct_existing"] = destination
            library.pop("relative_category", None)
            library.pop("category_path", None)
            ctx.log(f"已手动设置本任务保存位置：{destination['path']}（{mode}）；"
                    "在实际复制前将重新验证文件夹 ID、资源库和路径")
        self._update(ctx, expected=previous)
        return self.get_task(task_id)

    def apply_task_destination(self, task_id: str) -> dict[str, Any]:
        """Explicit organize-only move of verified files into the chosen folder.

        Never uses share-copy. DONE jobs are reopened only when an immutable
        one-to-one file list is available, and collisions always keep both
        files (safe numbered suffixes instead of replacement/deletion).
        """
        ctx = self._require_context(task_id)
        chosen = ctx.ns("library").get("manual_destination") or {}
        if not chosen:
            raise ConflictError("请先选择并保存阿里云盘目标文件夹")
        previous = ctx.state
        storage_ns = ctx.ns("storage")
        if (previous not in (TaskState.DONE, TaskState.NEED_MANUAL)
                or storage_ns.get("phase") != "stored"
                or not (ctx.result or {}).get("storage_verified")
                or not isinstance(storage_ns.get("manifest"), dict)
                or not storage_ns.get("landed")):
            raise ConflictError("仅当已完成转存且文件 ID 可核验时才能移动；"
                                "复制结果不明时请先核验，未转存时请先转存")
        provider = self.pipeline.reg.get_provider("storage", "aliyun")
        try:
            with self.pipeline.scope(ctx):
                provider._assert_manifest_drive(storage_ns["manifest"])
            updated = self._verify_existing_episode_folder(
                ctx, chosen["id"], chosen["drive_id"], chosen["mode"])
            if updated["path"] != chosen["path"]:
                raise ConflictError("之前选定的文件夹路径已改变，请重新选择")
        except ConflictError:
            raise
        except Exception as exc:
            raise ConflictError(f"当前阿里云盘资源库或保存位置无法验证：{exc}") from exc
        if previous == TaskState.NEED_MANUAL:
            if season_gaps.needs_subset(ctx) and not season_gaps.enabled(ctx):
                raise ConflictError("请直接选择已有 Season 目录并扫描缺集，不能将整包按部分集号整理")
            try:
                with self.pipeline.scope(ctx):
                    season_gaps.bind_staged(ctx, provider)
            except ValueError as exc:
                raise ConflictError(str(exc)) from exc
            # A copied season pack which was incorrectly recognized as E18
            # must NEVER be reinterpreted as E18 for every file.
            if self._landed_single_episode(ctx, allow_completed=True):
                # A copied season with only E18 recognized must not move all
                # files as E18. If the user chose a SHOW root, find its
                # already existing Season folder for the narrow E18 flow.
                season_id = updated["id"]
                if updated["mode"] == "series":
                    season = ctx.parsed.season or 1
                    wanted = f"Season {season:02d}"
                    with self.pipeline.scope(ctx):
                        folders = provider.library().iterdir(updated["id"])
                    match = [x for x in folders
                             if x.get("is_dir") and x.get("name") == wanted]
                    if len(match) != 1:
                        raise ConflictError(
                            f"旧任务只确认 E18；请先核对 {wanted} 是否存在于所选作品目录，"
                            "不得将其余整季文件误认作 E18")
                    season_id = str(match[0]["id"])
                self.requeue_organize_single_episode(
                    task_id, folder_id=season_id, drive_id=updated["drive_id"])
                return self.get_task(task_id)
        else:
            planned = ctx.ns("organize").get("plan") or []
            landed_ids = {str(f.get("id")) for f in storage_ns["landed"] if f.get("id")}
            plan_ids = [str(f.get("src_id")) for f in planned]
            if (not ctx.ns("organize").get("applied")
                    or not planned or len(plan_ids) != len(landed_ids)
                    or len(set(plan_ids)) != len(plan_ids)
                    or set(plan_ids) != landed_ids
                    or any(type(f.get("size")) is not int or f["size"] <= 0
                           for f in storage_ns["landed"])):
                raise ConflictError("已完成任务缺少可靠的完整文件 ID 清单，不能直接移动，"
                                    "请核对文件或创建新的整理任务")
        ctx.ns("library")["direct_existing"] = updated
        ctx.ns("library").pop("relative_category", None)
        ctx.ns("library").pop("category_path", None)
        ctx.save_dir_cid = updated["id"]
        organize = ctx.ns("organize")
        for key in ("plan", "base_cid", "pending_conflict", "error", "single_episode"):
            organize.pop(key, None)
        organize["resolve"] = "suffix"  # never delete/replace existing target
        ctx.state = TaskState.QUEUED
        ctx.ns("task")["action"] = "organize_only"
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        self.pipeline.stamp_config(ctx)
        ctx.ns("task")["retry_from"] = TaskState.QUEUED.value
        ctx.log(f"人工确认仅移动已核验文件到 {updated['path']}；"
                "不重新转存分享、不删除或覆盖任何已有文件")
        self._update(ctx, expected=previous, reset_retries=True)
        return self.get_task(task_id)

    def replace_share_url(self, task_id: str, url: str) -> dict[str, Any]:
        """Replace only an unsent Aliyun source URL; never touch cloud data.

        A new /folder/<id> is only a hint until the exact ID is returned by
        a new read-only inventory and explicitly confirmed by the user.
        """
        ctx = self._require_context(task_id)
        if "replace_share_url" not in self.task_actions(ctx):
            raise ConflictError("只有尚未发起转存的阿里云盘任务可以更换分享地址")
        link, code, password, folder_id = parse_aliyun_share_link(url)
        old_code = ctx.parsed.share_code
        previous_state = ctx.state
        existing_url = next((u for u in ctx.raw.urls if share_provider(u) == "aliyun"), None)
        if not existing_url:
            old = _ALI_SHARE_RE.search(ctx.raw.text or "")
            existing_url = old.group(0) if old else None
        # Stale extraction codes in old Telegram text must not override
        # a new share's password during a later reparse.
        cleaned_text = _PWD_RE.sub("", ctx.raw.text or "")
        rewritten, replaced = _ALI_SHARE_RE.subn(lambda _: link, cleaned_text)
        ctx.raw.text = rewritten if replaced else (cleaned_text.rstrip() + "\n" + link)
        if password:
            ctx.raw.text += f"\n提取码：{password}"
        # Entity URLs take precedence over text in the parser: old entries
        # must not silently override the new link on later re-recognition.
        ctx.raw.urls = [link, *[u for u in ctx.raw.urls if share_provider(u) != "aliyun"]]
        ctx.parsed.share_code = code
        ctx.parsed.receive_code = password
        ctx.parsed.raw_fields["share_provider"] = "aliyun"
        selection = ctx.ns("share_selection")
        selection.clear()
        if folder_id:
            selection["url_folder_id"] = folder_id
        task = ctx.ns("task")
        previous_range = task.get("force_missing_range") or {}
        recovering = task.get("recover_staged_from")
        # A missing-only draft (including a staged-file recovery draft) may
        # need its dead share replaced. Dropping the forced episode range here
        # would turn it into an ordinary whole-share task: the normal dedup
        # path would compare the new folder against the stale episode ledger,
        # see every file as already stored, and silently skip the very gaps
        # the user asked to recover. Keep the verified episode subset bound to
        # the replacement share; the user still has to pick the source folder.
        rearm = None
        if ctx.parsed and ctx.source_rule.get("storage") == "aliyun":
            forced = previous_range or (
                {"season": ctx.parsed.season, "episodes": list(ctx.parsed.episodes or [])}
                if recovering else {})
            episodes = list(forced.get("episodes") or [])
            if (ctx.parsed.media_type in ("tv", "anime")
                    and type(ctx.parsed.season) is int and 1 <= ctx.parsed.season <= 100
                    and ctx.parsed.season == forced.get("season")
                    and episodes and len(episodes) <= 100
                    and list(ctx.parsed.episodes or []) == episodes):
                origin = forced.get("origin_share_code") or forced.get("share_code")
                if recovering:
                    parent = self.store.get_task(str(recovering))
                    if parent and parent.parsed and parent.parsed.share_code:
                        origin = parent.parsed.share_code
                rearm = {"season": ctx.parsed.season, "episodes": episodes,
                         "share_code": code}
                if origin:
                    rearm["origin_share_code"] = origin
        for key in ("skip", "force_single_copy", "force_copy_all", "force_missing_range",
                    "user_approved", "user_reopened_duplicate", "retry_from",
                    "promoted_simulation", "simulation_identity_changed"):
            task.pop(key, None)
        if rearm:
            task["force_missing_range"] = rearm
            selection["only_episodes"] = list(rearm["episodes"])
        task["source_url_override"] = {
            "url": link, "folder_id": folder_id, "previous_share_code": old_code,
        }
        task["generation"] = task.get("generation", 0) + 1
        # The previous simulation was tied to the old share code. A later
        # reparse must use the new raw URL, not that obsolete preview.
        ctx.raw.extra.pop("simulation_import", None)
        ctx.raw.extra.pop("simulation_subscription_id", None)
        ctx.meta.pop("organize", None)
        ctx.meta.pop("storage", None)  # no manifest/landed/receipt is permitted
        for key in ("direct_existing", "pinned", "preview"):
            ctx.ns("library").pop(key, None)
        if ctx.parsed.media_type in ("tv", "anime") and ctx.parsed.episodes:
            # The original post may announce E18 while the new source
            # contains E01-E18. Keep the recognized episode range rather
            # than silently expanding to all of the new share.
            ctx.source_rule["episodes_from"] = "message"
        ctx.source_rule["approval_mode"] = "manual"
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.log(f"人工更换阿里云盘分享地址：{old_code or '未知'} → {code}；"
                f"旧来源 {existing_url or '未记录'} 已失效。"
                + (f" 链接指定文件夹 {folder_id}，须读取并确认。" if folder_id
                   else " 须重新选择分享来源。")
                + " 不发起网盘复制，不沿用旧源文件、去重选择或目标目录授权"
                + (f"；本次只补缺集 {', '.join(f'E{ep:03d}' for ep in rearm['episodes'])}"
                   "，仍需重新选择来源文件夹确认" if rearm else ""))
        self._update(ctx, expected=previous_state, reset_retries=previous_state == TaskState.FAILED)
        return self.get_task(task_id)

    def task_actions(self, ctx: PipelineContext) -> list[str]:
        """这条任务现在允许的人工操作（管理台按它显示按钮）；判断与各操作自己的检查一致。"""
        state, storage = ctx.state, ctx.meta.get("storage") or {}
        unknown_transfer = storage.get("phase") == "receiving" and bool(storage.get("manifest"))
        out: list[str] = []
        if (state == TaskState.SKIPPED and ctx.ns("task").get("skip", {}).get("kind") == "duplicate"
                and ctx.parsed and ctx.parsed.media_type in ("tv", "anime")
                and ctx.parsed.share_code and not storage.get("manifest") and not storage.get("landed")):
            out.append("reopen_duplicate")
            if ((ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")) == "aliyun"
                    and (ctx.parsed.raw_fields or {}).get("share_provider") == "aliyun"
                    and type(ctx.parsed.season) is int and 1 <= ctx.parsed.season <= 100):
                out.append("force_missing_range")
            if (len(ctx.episode_pairs()) == 1
                    and (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")) == "aliyun"
                    and (ctx.parsed.raw_fields or {}).get("share_provider") == "aliyun"):
                out.append("force_reopen_duplicate")
        if (state == TaskState.DONE and (ctx.result or {}).get("storage_verified")
                and (storage.get("provider") or ctx.source_rule.get("storage")) == "aliyun"
                and ctx.parsed and ctx.parsed.title
                and ctx.parsed.media_type in ("anime", "tv")
                and ctx.parsed.share_code
                and (ctx.parsed.raw_fields or {}).get("share_provider") == "aliyun"
                and type(ctx.parsed.season) is int and 1 <= ctx.parsed.season <= 100
                and not (self.store.disputed_transfer(ctx.task_id) or {}).get("active")):
            out.append("force_missing_range")
        if (state == TaskState.NEED_MANUAL and season_gaps.staged_pack(ctx)
                and ctx.parsed.share_code and (ctx.parsed.raw_fields or {}).get("share_provider") == "aliyun"
                and (ctx.ns("library").get("manual_destination") or {}).get("mode") == "exact"
                and season_gaps.recoverable(ctx.ns("library").get("season_scan") or {})
                and not (self.store.disputed_transfer(ctx.task_id) or {}).get("active")):
            out.append("force_missing_range")
        eligible_all = (
            ctx.parsed and ctx.parsed.title
            and ctx.parsed.media_type in ("anime", "tv")
            and ctx.parsed.share_code
            and type(ctx.parsed.season) is int and 1 <= ctx.parsed.season <= 100
            and (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")) == "aliyun"
            and (ctx.parsed.raw_fields or {}).get("share_provider") == "aliyun"
            and not ctx.ns("task").get("force_copy_all")
            and (state == TaskState.DONE and (ctx.result or {}).get("storage_verified")
                 and not (self.store.disputed_transfer(ctx.task_id) or {}).get("active")
                 or state in (TaskState.PENDING_APPROVAL, TaskState.FAILED)
                 and not storage.get("manifest") and not storage.get("landed")
                 or state == TaskState.SKIPPED
                 and (ctx.ns("task").get("skip") or {}).get("kind") == "duplicate"
                 and not storage.get("manifest") and not storage.get("landed"))
        )
        if eligible_all:
            out.append("force_copy_all")
        if (state in (TaskState.PENDING_APPROVAL, TaskState.FAILED, TaskState.NEED_MANUAL)
                or (state == TaskState.SKIPPED and
                    ctx.ns("task").get("skip", {}).get("kind") == "duplicate")):
            if (ctx.parsed and ctx.parsed.is_media
                    and (ctx.source_rule.get("storage") or storage.get("provider")) == "aliyun"
                    and (ctx.parsed.raw_fields or {}).get("share_provider") in (None, "aliyun")
                    and not storage.get("manifest") and not storage.get("landed")
                    and storage.get("phase") not in ("receiving", "stored", "organizing")
                    and not (ctx.result or {}).get("storage_verified")):
                out.append("replace_share_url")
        if ((storage.get("provider") or ctx.source_rule.get("storage")) == "aliyun"):
            out.append("select_destination")  # visible even for failed/active/done tasks
            if (state in (TaskState.NEED_MANUAL, TaskState.DONE)
                    and storage.get("phase") == "stored"
                    and (ctx.result or {}).get("storage_verified")
                    and storage.get("landed")
                    and ctx.ns("library").get("manual_destination")):
                out.append("apply_destination")
        if state == TaskState.PENDING_APPROVAL:
            out += ["approve", "reject"]
            if subscriptions.subscribable(ctx) and not subscriptions.subscribed(self.store.subscriptions(), ctx):
                out.append("subscribe")
        if (state == TaskState.DONE and storage.get("provider") == "aliyun"
                and (ctx.result or {}).get("storage_verified")
                and (ctx.meta.get("organize") or {}).get("plan")
                and not (self.store.disputed_transfer(ctx.task_id) or {}).get("active")):
            out.append("repair_missing")
        if state == TaskState.FAILED:
            out.append("retry")
        if (state in (TaskState.PENDING_APPROVAL, TaskState.FAILED)
                and not ctx.ns("task").get("force_single_copy")
                and not ctx.ns("task").get("force_missing_range")
                and not ctx.ns("task").get("force_copy_all")
                and not storage.get("manifest") and not storage.get("landed")
                and ctx.parsed and ctx.parsed.title and ctx.parsed.media_type in ("tv", "anime")):
            out.append("select_episodes")
        if state == TaskState.NEED_MANUAL and self._landed_single_episode(
                ctx, allow_completed=True):
            out.append("organize_single_episode")
        if state == TaskState.NEED_MANUAL:
            if unknown_transfer:
                out += ["reconcile", *(["accept_partial"] if storage.get("partial") else []), "abandon"]
            elif storage.get("landed"):
                out.append("reorganize")
                if (ctx.meta.get("organize") or {}).get("pending_conflict"):
                    out.append("resolve_conflict")
        if (state in (TaskState.FAILED, TaskState.NEED_MANUAL)
                and not unknown_transfer and not storage.get("landed")):
            out.append("dismiss")
        elif (state == TaskState.NEED_MANUAL and storage.get("phase") == "stored"
              and (ctx.result or {}).get("storage_verified") is True
              and storage.get("landed")):
            # Exit for a stranded post-transfer organizer. Do not delete
            # already-transferred files and do not leave false dedup claims.
            out.append("dismiss")
        if (state in (TaskState.PENDING_APPROVAL, TaskState.FAILED, TaskState.NEED_MANUAL)
                and ctx.parsed and ctx.parsed.share_code
                and not storage.get("manifest") and not storage.get("landed")):
            out.append("choose_share_folder")
        if (state == TaskState.DONE and isinstance(storage.get("manifest"), dict)
                and len(storage["manifest"].get("files") or []) == 1
                and len(ctx.episode_pairs()) == 1):
            dispute = self.store.disputed_transfer(ctx.task_id)
            if dispute and dispute.get("active"):
                out.append("resolve_quarantine")
            elif not dispute and (ctx.result or {}).get("storage_verified"):
                out.append("quarantine_wrong_source")
        if state not in _BUSY and not storage.get("manifest") and not storage.get("landed"):
            out.append("reparse")
        if messages.correctable(ctx):
            out.append("correct")
        return out

    def transfer_source_audit(self, task_id: str) -> dict[str, Any]:
        ctx = self._require_context(task_id)
        return {**source_audit.source_audit(ctx),
                "quarantine": self.store.disputed_transfer(task_id)}

    def quarantine_wrong_source(self, task_id: str, reason: str) -> dict[str, Any]:
        ctx = self._require_context(task_id)
        if "quarantine_wrong_source" not in self.task_actions(ctx):
            raise ConflictError("只有已核验完成的单集任务可以标记错片")
        try:
            return self.store.quarantine_transfer(ctx, reason=reason)
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc

    def resolve_quarantine(self, task_id: str, confirmation: str) -> dict[str, Any]:
        ctx = self._require_context(task_id)
        if "resolve_quarantine" not in self.task_actions(ctx):
            raise ConflictError("这条任务没有待处理的错片隔离记录")
        try:
            return self.store.resolve_disputed_transfer(task_id, confirmation=confirmation)
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc

    def _selectable_share_task(self, task_id: str) -> tuple[PipelineContext, str]:
        ctx = self._require_context(task_id)
        if "choose_share_folder" not in self.task_actions(ctx):
            raise ConflictError("只有尚未发起转存的待审或失败任务可以选择分享版本")
        provider = ctx.source_rule.get("storage") or self.pipeline.cfg["defaults"].get("storage", "p115")
        if provider not in ("p115", "aliyun"):
            raise ValueError("该转存网盘不支持分享版本选择")
        expected = (ctx.parsed.raw_fields or {}).get("share_provider")
        if expected == "aliyun" and provider != "aliyun":
            raise ValueError("分享属于阿里云盘，但转存 Provider 配置不符")
        if expected == "p115" and provider != "p115":
            raise ValueError("分享属于 115 网盘，但转存 Provider 配置不符")
        return ctx, provider

    def share_folders(self, task_id: str) -> dict[str, Any]:
        """Read-only per-share folder preview; no side-effect or AI selection."""
        ctx, provider = self._selectable_share_task(task_id)
        storage = self.pipeline.reg.get_provider("storage", provider)
        if not storage.ready():
            raise ConflictError("网盘没有登录，无法读取分享文件列表")
        only = ctx.ns("share_selection").get("only_episodes") or []
        preview_parsed = replace(ctx.parsed, episodes=list(only)) if only else ctx.parsed
        try:
            with self.pipeline.scope(ctx):
                inventory = storage.share_source_inventory(preview_parsed)
        except Exception as exc:
            from ...providers.aliyun import AliyunAPIError
            from ..contracts import ShareUnavailable
            if isinstance(exc, AliyunAPIError) and exc.code == "ShareLink.Forbidden":
                raise ConflictError("阿里云盘拒绝读取此分享（ShareLink.Forbidden）。请检查分享是否可访问，必要时更换有效分享链接；尚未发起本次转存。") from exc
            if isinstance(exc, AliyunAPIError) and (
                    exc.status == 429 or "Block" in exc.code or "TooMany" in exc.code):
                raise ConflictError("阿里云盘暂时限制读取该分享（BlockException，HTTP 429），请稍等片刻再试；尚未发起本次转存。") from exc
            if isinstance(exc, ShareUnavailable):
                raise ConflictError(f"分享无法读取：{exc}。请检查或更换分享链接。") from exc
            raise
        folders = inventory["folders"]
        files = inventory["files"]
        if not folders and not files:
            raise ValueError("分享中找不到可以确认的源视频或文件夹")
        key = f"{provider}:{ctx.parsed.share_code}"
        preference = (self.store.state_get("share_folder_preferences", "items", {}) or {}).get(key)
        selection = ctx.ns("share_selection")
        hint = selection.get("url_folder_id")
        if hint and not any(f["folder_id"] == hint and f["count"] > 0 for f in folders):
            raise ConflictError("新链接中的 /folder/ 文件夹在分享中不存在或没有视频，"
                                "请核实分享地址，再更换")
        selected = (None if selection.get("file_id") else
                    selection.get("folder_id") or hint or (preference or {}).get("folder_id"))
        return {"folders": folders, "files": files,
                "selected_file_id": ctx.ns("share_selection").get("file_id"),
                "selected_folder_id": selected,
                "saved_preference": bool(preference), "provider": provider}

    def choose_share_folder(self, task_id: str, folder_id: str, *, remember: bool = True) -> dict[str, Any]:
        """Explicit user selection of a verified share branch, never a drive CID.

        Folder names are informational. The actual transfer filter is an
        immutable folder ID from a freshly enumerated share listing.
        """
        ctx, provider = self._selectable_share_task(task_id)
        if ctx.ns("task").get("force_single_copy"):
            raise ConflictError("强制转存必须选择精确的单集源文件，不能只选择版本文件夹")
        if not folder_id or len(folder_id) > 128:
            raise ValueError("文件夹 ID 无效")
        hinted = ctx.ns("share_selection").get("url_folder_id")
        if hinted and folder_id != hinted:
            raise ConflictError("分享链接指定了 /folder/ 文件夹，请确认链接中的相同文件夹，"
                                "或重新修改分享地址")
        preview = self.share_folders(task_id)
        folder = next((entry for entry in preview["folders"] if entry["folder_id"] == folder_id), None)
        if folder is None:
            raise ConflictError("分享目录已改变或不存在，请重新读取后选择")
        if folder["count"] <= 0:
            raise ValueError("这个版本文件夹中没有可转存视频")
        previous = ctx.state
        selection = ctx.ns("share_selection")
        for key in ("file_id", "file_name", "file_path", "file_size"):
            selection.pop(key, None)
        selection.update(folder_id=folder_id, path=folder["path"],
                         provider=provider, share_code=ctx.parsed.share_code)
        if ctx.ns("task").get("force_copy_all"):
            try:
                source_files = self._checked_full_share_snapshot(ctx)
            except Exception as exc:
                raise ConflictError(f"此来源版本不适合全部转存：{exc}") from exc
            ctx.ns("task")["force_copy_all"]["source_files"] = source_files
            ctx.log(f"人工选定完整来源版本「{folder['path']}」，"
                    f"核实 {len(source_files)} 个视频（最多 100 集）；"
                    "正式审批与复制前还会核验相同的文件清单")
        else:
            ctx.log(f"人工选择分享版本「{folder['path']}」，只从所选文件夹取文件；其他版本不参与转存")
        self._update(ctx, expected=previous)
        saved = bool(preview.get("saved_preference"))
        if remember and not ctx.ns("task").get("force_copy_all"):
            # A one-time full copy must not persist its release-version choice
            # as a default for future automatic subscription episodes.
            key = f"{provider}:{ctx.parsed.share_code}"
            choices = self.store.state_get("share_folder_preferences", "items", {}) or {}
            choices[key] = {"folder_id": folder_id, "path": folder["path"]}
            self.store.state_set("share_folder_preferences", "items", choices)
            saved = True
        # The selection is already durable and the share listing above is the
        # verified snapshot the user chose from. Re-listing the whole share
        # here doubles upstream requests (and fails with BlockException/429 on
        # large shares) after the choice was actually saved.
        return {"folders": preview["folders"], "files": preview["files"],
                "selected_file_id": None, "selected_folder_id": folder_id,
                "saved_preference": saved, "provider": provider}

    def choose_share_file(self, task_id: str, file_id: str) -> dict[str, Any]:
        """Pin a single source file ID; NEVER initiate a remote transfer.

        A fresh share scan is required at selection time and again during
        prepare; plain filenames/paths are only audit evidence.
        """
        ctx, provider = self._selectable_share_task(task_id)
        if ctx.ns("task").get("force_missing_range") or ctx.ns("task").get("force_copy_all"):
            raise ConflictError("批量/全部转存必须选择一个完整分享版本文件夹，而不是单集视频")
        if ctx.ns("share_selection").get("url_folder_id"):
            raise ConflictError("分享链接已指定 /folder/ 文件夹，请先在分享目录中确认该文件夹")
        if not file_id or len(file_id) > 128:
            raise ValueError("源文件 ID 无效")
        only = ctx.ns("share_selection").get("only_episodes") or []
        count = len(only) if only else len(ctx.episode_pairs())
        if ctx.parsed.media_type not in ("tv", "anime") or count != 1:
            raise ConflictError("精确选择源视频之前请先指定唯一目标集数")
        preview = self.share_folders(task_id)
        matches = [item for item in preview["files"] if item["file_id"] == file_id]
        if len(matches) != 1 or not matches[0]["selectable"]:
            raise ConflictError("源文件不属于已确认单集、缺少大小信息或已失效，请重新选择")
        selected = matches[0]
        existing = ctx.ns("share_selection")
        only = existing.get("only_episodes")
        existing.clear()
        if only:
            existing["only_episodes"] = list(only)
        existing.update(file_id=file_id, file_name=selected["name"],
                        file_path=selected["path"], file_size=selected["size"],
                        share_code=ctx.parsed.share_code, provider=provider)
        ctx.log(f"人工选择精确分享源文件：{selected['path']}/{selected['name']}，"
                f"大小 {selected['size']} 字节；正式转存前会重新核验文件 ID")
        self._update(ctx, expected=ctx.state)
        return {**preview, "selected_file_id": file_id, "selected_folder_id": None}

    async def bulk(self, action: str, task_ids: list[str], *, save_dir_alias: str | None = None) -> list[dict[str, Any]]:
        """逐条批准 / 忽略 / 重试 / 重新识别，一条失败不影响其余（管理台、控制 Bot 与 MCP 共用）。

        每条返回 ``{task_id, ok, state}``，失败时 ``{task_id, ok: False, error, stale}``：stale 表示任务不在可操作的
        状态（多半是期间已被处理）或已不存在。
        """
        operations = {"approve": lambda task_id: self.approve(task_id, save_dir_alias=save_dir_alias),
                      "reject": self.reject, "retry": self.retry, "reparse": self.reparse}
        if action not in operations:
            raise ValueError(f"批量操作只能是 {'、'.join(operations)}")
        results = []
        for task_id in dict.fromkeys(task_ids):
            try:
                await operations[action](task_id)
            except (ConflictError, NotFoundError) as exc:
                results.append({"task_id": task_id, "ok": False, "error": str(exc), "stale": True})
                continue
            except Exception as exc:  # noqa: BLE001 - 逐条报告，不中断其余任务
                if not isinstance(exc, ValueError):
                    log.exception("批量操作 %s %s 出错", action, task_id)
                results.append({"task_id": task_id, "ok": False, "error": str(exc) or type(exc).__name__,
                                "stale": False})
                continue
            ctx = self.store.get_task(task_id)
            results.append({"task_id": task_id, "ok": True, "state": ctx.state.value if ctx else None})
        return results

    async def reject(self, task_id: str) -> None:
        """忽略：待审批的资源不转存；失败或待人工的任务不再处理（见 dismiss）。"""
        ctx = self.store.get_task(task_id)
        if not ctx:
            raise NotFoundError("任务不存在")
        if ctx.state in (TaskState.FAILED, TaskState.NEED_MANUAL):
            self.dismiss(ctx)
            return
        advice = self.advice_action(ctx) if ctx and ctx.state == TaskState.PENDING_APPROVAL else None
        if not await self.pipeline.reject(task_id):
            raise ConflictError("任务不是待审批状态")
        # 分享已失效时忽略不说明你不想要这部资源，不记为样本，以免影响偏好参考、通过率与来源质量建议
        if (ctx.meta.get("share") or {}).get("status") != "unavailable":
            self._record(ctx, "reject", {}, advice)

    def dismiss(self, ctx: PipelineContext) -> None:
        """失败或待人工的任务不再处理，转为已忽略（如分享已失效）。

        只限网盘里没有留下这次转存的任务：结果不明（receiving）的要先核验，文件已转存的要整理或删除
        转存文件。115 明确拒绝时阶段已退回 ready、暂存目录已清理，可以忽略。
        不记为反馈样本：这不代表你不想要这部资源。
        """
        storage = ctx.ns("storage")
        if storage.get("phase") == "receiving":
            raise ConflictError("转存结果还没核验，不能直接忽略；请先核验转存")
        if storage.get("landed"):
            try:
                self.store.close_stored_manual_task(ctx.task_id)
            except ValueError as exc:
                raise ConflictError(str(exc)) from exc
            return
        previous = ctx.state
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip"] = {"kind": "user", "reason": "用户在管理端主动忽略失败或待人工任务"}
        ctx.log("管理端忽略了这条任务，不再处理")
        self._update(ctx, expected=previous)

    async def retry(self, task_id: str) -> None:
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.FAILED:
            raise ConflictError("只有失败任务可以重试")
        retry_from = ctx.ns("task").get("retry_from", TaskState.QUEUED.value)
        try:
            next_state = TaskState(retry_from)
        except ValueError:
            next_state = TaskState.QUEUED
        if next_state not in (TaskState.RECEIVED, TaskState.QUEUED, TaskState.STORED):
            raise ConflictError("任务重试阶段无效，请核验检查点")
        # Older versions cleared direct_existing on episode edits. Never
        # silently fall back to automatic routing for a saved manual target.
        library = ctx.ns("library")
        if (next_state == TaskState.QUEUED and library.get("manual_destination")
                and not library.get("direct_existing")
                and not ctx.ns("storage").get("manifest")
                and not ctx.ns("storage").get("landed")):
            manual = library["manual_destination"]
            target = self._verify_existing_episode_folder(
                ctx, manual["id"], manual["drive_id"], manual["mode"])
            if target["path"] != manual["path"]:
                raise ConflictError("原保存位置已经变化，请重新选择并保存目标目录后再重试")
            library["direct_existing"] = target
            library.pop("relative_category", None)
            library.pop("category_path", None)
        ctx.state = next_state
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task").pop("no_auto_retry", None)  # 人工已介入，之后的失败可再自动重试
        ctx.log("管理端请求重试")
        self._update(ctx, expected=TaskState.FAILED, reset_retries=True)

    async def reparse(self, task_id: str) -> None:
        ctx = self._require_context(task_id)
        self._require_editable(ctx)
        if ctx.ns("storage").get("manifest") or ctx.ns("storage").get("landed"):
            raise ConflictError("已有转存检查点，不能重新解析；请核验转存或重新整理")
        previous = ctx.state
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.parsed = None
        ctx.decision = None
        ctx.result = None
        ctx.source_rule = self.pipeline.rule_for(ctx.raw.source)
        self.pipeline.stamp_config(ctx)
        ctx.meta.pop("parse", None)
        ctx.meta.pop("preference", None)
        ctx.meta.pop("share_selection", None)  # previous override/file ID cannot survive a new identity
        ctx.meta.get("library", {}).pop("preferred", None)
        ctx.meta.get("library", {}).pop("direct_existing", None)
        # Keep the user's manually chosen location across re-recognition.
        ctx.meta.get("library", {}).pop("pinned", None)
        ctx.meta.pop("storage", None)  # 无远端写检查点，显式重新解析可重新选择 Provider。
        ctx.meta["parse_request"] = {"bypass_cache": True}  # 人工要求重新解析，不复用缓存结果
        ctx.state = TaskState.RECEIVED
        ctx.ns("task")["retry_from"] = TaskState.RECEIVED.value
        ctx.log("由管理端请求重新解析")
        self._update(ctx, expected=previous, reset_retries=True)

    async def requeue_organize(self, task_id: str, *, save_dir_alias: str | None = None,
                               conflict: str | None = None) -> None:
        """conflict 是库里已有同一集 / 同一部时人工的选择：skip 删除本次转存的文件，replace 覆盖保存。"""
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.NEED_MANUAL:
            raise ConflictError("只有待人工整理任务可以重新整理")
        organize = ctx.ns("organize")
        if conflict is not None:
            if conflict not in ("skip", "replace", "suffix"):
                raise ValueError("conflict 只能是 skip、replace 或 suffix")
            organizer = self.get_config().get("plugins", {}).get("organizer", {})
            if organizer.get("no_delete", True) and conflict in ("skip", "replace"):
                raise ConflictError("安全模式禁止删除或覆盖文件；可选择保留两份并给新文件加后缀")
            if not organize.get("pending_conflict"):
                raise ConflictError("任务没有待处理的文件冲突")
            if save_dir_alias and save_dir_alias != ctx.save_dir_alias:
                raise ConflictError("处理冲突时不能同时更换保存目录")
        if not conflict and season_gaps.needs_subset(ctx) and (
                not season_gaps.enabled(ctx) or (save_dir_alias and save_dir_alias != ctx.save_dir_alias)):
            raise ConflictError("已转存的文件包含范围外集数，请点「选择季目录并扫描缺集」，再只整理缺集")
        if save_dir_alias and save_dir_alias != ctx.save_dir_alias:
            provider = (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")
                        or self.pipeline.cfg["defaults"].get("storage", "p115"))
            self._validate_alias(save_dir_alias, provider=provider)
            ctx.save_dir_alias = save_dir_alias
            ctx.save_dir_cid = self.pipeline.cfg["save_dirs"][save_dir_alias]
            ctx.meta.pop("library", None)  # 改到其他目录后不再套用分类子目录
        if not ctx.ns("storage").get("landed"):
            raise ConflictError("任务没有已落地文件记录，不能只重新整理")
        if season_gaps.enabled(ctx) and not conflict and len(ctx.parsed.episodes) != 1:
            await asyncio.to_thread(self.apply_task_destination, task_id)
            return
        # 按当前的命名模板重新生成整理计划；整理按文件 ID 读取实际位置续跑，已移动、改名的文件会挪到新位置
        organize.pop("plan", None)
        organize.pop("base_cid", None)
        pending = organize.pop("pending_conflict", None)
        if conflict:
            organize["resolve"] = conflict
            existing = (pending.get("existing") or {}).get("name")
            ctx.log(f"管理端选择删除本次转存的文件，保留库里的「{existing}」" if conflict == "skip"
                    else f"管理端选择覆盖保存，替换库里的「{existing}」" if conflict == "replace"
                    else f"管理端选择保留两份，新文件自动添加序号，不覆盖「{existing}」")
        else:
            organize.pop("resolve", None)
        ctx.state = TaskState.QUEUED
        ctx.ns("task")["action"] = "organize_only"
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        self.pipeline.stamp_config(ctx)
        ctx.ns("task")["retry_from"] = TaskState.QUEUED.value
        ctx.log("由管理端请求按当前命名重新整理，不重复转存")
        self._update(ctx, expected=TaskState.NEED_MANUAL, reset_retries=True)

    @staticmethod
    def _landed_single_episode(ctx: PipelineContext, *, allow_completed: bool = False) -> dict[str, Any] | None:
        """Find one immutable already-landed file for the approved single ep.

        A historic season-pack transfer may have copied E01-E18 while the
        message/recognition says only E18. Do not re-copy, re-map unrelated
        episodes, or ever treat the entire pack as E18. The rest stays staged.
        """
        storage = ctx.ns("storage")
        parsed = ctx.parsed
        archived = bool(
            allow_completed and ctx.state == TaskState.SKIPPED
            and ctx.ns("task").get("skip", {}).get("kind") == "preserved_transfer"
        )
        if (not (ctx.state == TaskState.NEED_MANUAL or archived) or not parsed
                or parsed.media_type not in ("tv", "anime")
                or not parsed.title or type(parsed.season) is not int
                or not 1 <= parsed.season <= 100
                or len(parsed.episodes) != 1
                or type(parsed.episodes[0]) is not int
                or (storage.get("provider") or ctx.source_rule.get("storage")) != "aliyun"
                or storage.get("phase") != "stored"
                or not (ctx.result or {}).get("storage_verified")
                or not isinstance(storage.get("manifest"), dict)
                or not storage["manifest"].get("drive_id")
                or len(storage["manifest"].get("files") or []) <= 1
                or not storage.get("landed")):
            return None
        from ..media import episode_of

        expected_season, expected_episode = parsed.season, parsed.episodes[0]
        matched = []
        for item in storage["manifest"]["files"]:
            if (type(item.get("season")) is not int
                    or type(item.get("episode")) is not int
                    or (item["season"], item["episode"]) != (expected_season, expected_episode)
                    or not item.get("name") or type(item.get("size")) is not int
                    or item["size"] <= 0):
                continue
            name_season, name_episode = episode_of(item["name"])
            if name_episode != expected_episode or name_season not in (None, expected_season):
                continue
            actual = [file for file in storage["landed"]
                      if str(file.get("id") or "") and file.get("name") == item["name"]
                      and file.get("size") == item["size"] and not file.get("is_dir")]
            if len(actual) == 1:
                matched.append({"season": expected_season, "episode": expected_episode,
                                "source_id": str(actual[0]["id"]), "source_name": item["name"],
                                "size": item["size"]})
        if len(matched) != 1:
            return None
        previous = ctx.ns("organize").get("partial_completed") or {}
        if previous.get("source_id") == matched[0]["source_id"] and not allow_completed:
            return None
        return matched[0]

    def locate_single_episode(self, task_id: str) -> dict[str, Any]:
        """Read the live cloud file ID and its actual directory, no mutations."""
        ctx = self._require_context(task_id)
        selected = self._landed_single_episode(ctx, allow_completed=True)
        if not selected:
            raise ConflictError("无法唯一确认已转存的目标集文件，禁止猜测保存位置")
        storage = self.pipeline.reg.get_provider("storage", "aliyun")
        try:
            with self.pipeline.scope(ctx):
                storage._assert_manifest_drive(ctx.ns("storage")["manifest"])
                file = storage.library().get_attr(selected["source_id"])
                if (str(file.get("id")) != selected["source_id"]
                        or file.get("is_dir") or file.get("size") != selected["size"]
                        or not file.get("parent_id") or not file.get("name")):
                    raise ValueError("云盘中原始文件 ID 或大小发生变化")
                parent_path = storage.dir_path(str(file["parent_id"]))
                if not parent_path or not parent_path.startswith("/"):
                    raise ValueError("无法读取该文件的实际保存路径")
        except Exception as exc:
            raise ConflictError(f"只读定位 E{selected['episode']:03d} 失败：{exc}") from exc
        return {
            "season": selected["season"], "episode": selected["episode"],
            "file_id": selected["source_id"], "name": str(file["name"]),
            "size": selected["size"], "parent_id": str(file["parent_id"]),
            "parent_path": parent_path,
            "file_path": f"{parent_path.rstrip('/')}/{file['name']}",
        }

    def requeue_organize_single_episode(self, task_id: str, *, folder_id: str, drive_id: str) -> None:
        """Queue *organize only* for the already copied E18, never a share copy.

        A successful partial move does not mark the entire season pack DONE:
        the other landed files remain untouched in .reelay- staging.
        """
        ctx = self._require_context(task_id)
        selection = self._landed_single_episode(ctx, allow_completed=True)
        if not selection or "organize_single_episode" not in self.task_actions(ctx):
            raise ConflictError("这条任务没有可核验的已转存单集；不能将整季误当成一集重新整理")
        # Require explicit existing Season XX folder. Previously we reused
        # the automatic category root, which could put a correctly moved E18
        # in a completely different directory than the user's E01-E17.
        destination = self._verify_existing_episode_folder(ctx, folder_id, drive_id, "exact")
        from ..media import season_of, episode_of
        from pathlib import PurePosixPath

        target_path = PurePosixPath(destination["path"])
        expected_season = selection["season"]
        if (season_of(target_path.name) != expected_season
                or ctx.parsed.title.casefold() not in target_path.parent.as_posix().casefold()):
            raise ConflictError(
                f"必须选中《{ctx.parsed.title}》原有的 Season {expected_season:02d} 最终目录，"
                "不能只选择动漫分类目录")
        storage = self.pipeline.reg.get_provider("storage", "aliyun")
        current = self.locate_single_episode(task_id)
        with self.pipeline.scope(ctx):
            contents = storage.library().iterdir(folder_id)
        if not any(not row.get("is_dir")
                   and episode_of(str(row.get("name") or ""))[1] in range(1, 1000)
                   and episode_of(str(row.get("name") or ""))[1] != selection["episode"]
                   for row in contents):
            raise ConflictError("所选 Season 文件夹没有可以核对的其他剧集；请选 E01-E17 原本所在的目录")
        organize = ctx.ns("organize")
        ctx.ns("library")["direct_existing"] = destination
        ctx.ns("library").pop("relative_category", None)
        ctx.ns("library").pop("category_path", None)
        ctx.save_dir_cid = folder_id
        ctx.log(f"人工核对 E{selection['episode']:03d} 实际位置：{current['file_path']}；"
                f"目标为 {destination['path']}；不重新转存也不删除其他剧集")
        for key in ("plan", "base_cid", "pending_conflict", "resolve", "applied", "error"):
            organize.pop(key, None)
        organize["single_episode"] = selection
        ctx.state = TaskState.QUEUED
        ctx.ns("task")["action"] = "organize_only"
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        self.pipeline.stamp_config(ctx)
        ctx.ns("task")["retry_from"] = TaskState.QUEUED.value
        remaining = len(ctx.ns("storage").get("landed") or []) - 1
        ctx.log(f"已指定《{ctx.parsed.title}》的真实 Season 文件夹 {destination['path']}；"
                f"只移动 E{selection['episode']:03d}，不重复转存")
        ctx.log(f"人工确认只整理已转存的 S{selection['season']:02d}E{selection['episode']:03d}；"
                f"其余 {remaining} 个文件继续保留在暂存目录；不请求分享复制，不删除或覆盖")
        self._update(ctx, expected=TaskState.NEED_MANUAL, reset_retries=True)

    def _require_unknown_transfer(self, task_id: str) -> PipelineContext:
        ctx = self._require_context(task_id)
        storage = ctx.ns("storage")
        if ctx.state != TaskState.NEED_MANUAL or storage.get("phase") != "receiving" \
                or not storage.get("manifest"):
            raise ConflictError("只有转存结果未知且有清单的任务可以核验")
        return ctx

    async def accept_partial_transfer(self, task_id: str) -> None:
        """转存只到了一部分：按已到的文件继续整理入库，没到的不补转存、不记为已入库（以后可再转存）。"""
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        if not storage.get("partial"):
            raise ConflictError("核验时暂存目录里没有能对上清单的部分文件，不能按已到的文件继续")
        storage.pop("abandon", None)
        storage["accept_partial"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端选择按已到的文件继续，只读核验后整理，不补转存没到的文件")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def abandon_transfer(self, task_id: str) -> None:
        """放弃这次转存：删除暂存目录（进 115 回收站）后忽略任务。由 Worker 执行并读回确认。"""
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        storage.pop("accept_partial", None)
        storage["abandon"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端选择放弃这次转存，删除暂存目录后忽略")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def reconcile_transfer(self, task_id: str) -> None:
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        storage.pop("accept_partial", None)
        storage.pop("abandon", None)
        ctx.state = TaskState.QUEUED
        ctx.log("管理端请求只读核验转存，不重发转存请求")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    def patch_parsed(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        ctx = self._require_context(task_id)
        self._require_editable(ctx)
        storage = ctx.ns("storage")
        if storage.get("manifest") and storage.get("phase") != "stored":
            raise ConflictError("转存结果未核验，不能修改解析结果")
        validate_resource(patch)
        if storage.get("landed") and set(patch) & {"share_code", "receive_code"}:
            raise ConflictError("已转存任务不能修改分享标识")
        before = asdict(ctx.parsed or ParsedResource())
        values = dict(before)
        values.update(patch)
        ctx.parsed = ParsedResource(**validate_resource(values))
        forced = ctx.ns("task").get("force_single_copy") or {}
        if forced and (ctx.parsed.share_code != forced["share_code"]
                       or list(ctx.episode_pairs()) != [(forced["season"], forced["episode"])]
                       or any(before.get(key) != getattr(ctx.parsed, key)
                              for key in ("title", "media_type", "year", "season", "episodes"))):
            ctx.ns("task").pop("force_single_copy", None)
            ctx.log("修改作品身份或季集后已取消此前的强制转存授权")
        if ctx.ns("task").get("force_copy_all"):
            forced = ctx.ns("task")["force_copy_all"]
            if (ctx.parsed.share_code != forced["share_code"]
                    or ctx.parsed.season != forced["season"]
                    or any(before.get(key) != getattr(ctx.parsed, key)
                           for key in ("title", "year", "media_type", "season"))):
                ctx.ns("task").pop("force_copy_all", None)
                ctx.log("作品身份或季号已变化，取消原「全部转存」授权，请重新选择")
        if ctx.ns("task").get("force_missing_range"):
            forced = ctx.ns("task")["force_missing_range"]
            if (ctx.parsed.share_code != forced["share_code"]
                    or ctx.parsed.season != forced["season"]
                    or ctx.parsed.episodes != forced["episodes"]
                    or any(before.get(key) != getattr(ctx.parsed, key)
                           for key in ("title", "year", "media_type", "season", "episodes"))):
                ctx.ns("task").pop("force_missing_range", None)
                ctx.log("修改作品身份或集数后已撤销原批量补集授权")
        if (ctx.ns("share_selection").get("only_episodes")
                and any(before.get(key) != getattr(ctx.parsed, key)
                        for key in ("title", "year", "media_type", "season", "episodes"))):
            ctx.ns("share_selection").pop("only_episodes", None)
            ctx.log("修改作品季集后已清除原指定补集，请重新确认")
        if (ctx.ns("library").get("direct_existing")
                and any(before.get(key) != getattr(ctx.parsed, key)
                        for key in ("title", "year", "media_type", "season", "episodes"))):
            ctx.ns("library").pop("direct_existing", None)
            ctx.ns("library").pop("season_scan", None)
            ctx.log("修改作品或季集后，原来选择的已有剧集目标目录已失效")
        if (ctx.ns("share_selection").get("file_id")
                and any(before.get(key) != getattr(ctx.parsed, key)
                        for key in ("title", "year", "media_type", "season", "episodes"))):
            ctx.ns("share_selection").clear()
            ctx.log("修改了作品身份或季集：之前选中的源文件已失效，需重新确认")
        # The initial URL may have been parsed with unknown type/episodes.
        # A subsequent human correction to E247 MUST rebind the file
        # selector to that one episode, not the original whole-share scope.
        # This is a per-task source rule, never a persistent bot setting.
        if ctx.raw.extra.get("manual_import"):
            if ctx.ns("task").get("force_copy_all"):
                ctx.source_rule["episodes_from"] = "share"
                ctx.log("人工全部转存模式仍按选定的分享版本读取完整季，不按消息最新集限制")
            elif ctx.ns("task").get("force_missing_range"):
                # A bulk recovery approved by a human is always restricted
                # to its already-bound episode subset. Saving title/reason
                # again must not silently revert the source scope to "share".
                ctx.source_rule["episodes_from"] = "message"
                ctx.log("人工批量补集仍锁定原已确认集数；不扩大为整个分享")
            elif ctx.parsed.media_type in ("tv", "anime") and len(ctx.episode_pairs()) == 1:
                ctx.source_rule["episodes_from"] = "message"
                ctx.log(f"人工确认单集 E{ctx.parsed.episodes[0]:03d}：仅选择该集的源文件")
            else:
                ctx.source_rule["episodes_from"] = "share"
                ctx.log("手动分享不是唯一单集；转存前必须再核对分享清单")
        if any(before.get(key) != getattr(ctx.parsed, key) for key in ("title", "year", "media_type")):
            # 片名或类型改了，原来的 TMDB 匹配（含 tmdbid、海报）不再可信；待审批任务随后按新片名重新匹配
            ctx.meta.pop("tmdb", None)
            for key in ("tmdbid", "poster_path", "backdrop_path", "rating", "languages", "cast", "original_title",
                        "overview"):
                ctx.parsed.raw_fields.pop(key, None)
        ctx.ns("organize").pop("plan", None)
        ctx.log("管理端修正了解析结果")
        self._update(ctx, expected=ctx.state)
        after = asdict(ctx.parsed)
        changes = {key: [before[key], after[key]] for key in MEDIA_SCHEMA["properties"]
                   if key in after and before.get(key) != after[key]}
        if changes:
            # result 是修正后的完整识别结果，作为同来源后续解析的示例与本地评测的标准答案。
            self._record(ctx, "correct", {"changes": changes, "result": {
                key: after[key] for key in MEDIA_SCHEMA["properties"] if key in after}})
        return self.get_task(task_id)

    async def correct_parsed(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """修正识别结果，待审批任务随后按修正后的片名重新核对 TMDB 并重算置信度（不调用 LLM）。"""
        self.patch_parsed(task_id, patch)
        await self.pipeline.refresh_task(task_id)
        return self.get_task(task_id)
