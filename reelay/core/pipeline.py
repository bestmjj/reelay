"""管线编排 —— 内核最核心的部分。

把一条 ``PipelineContext`` 按「监听 → 识别 → 转存整理」推到底，沿途：

- 在每个挂载点跑 Hook（**失败隔离**：单个 Hook 抛异常只记日志，不拖垮主流程；
  返回 ``False`` 则中止后续、当前任务按 skip 处理）
- 在关键时刻发 Event（**旁路**：监听器异常被吞掉，绝不影响主链路）
- 每次状态变更都落库（可观测 / 可恢复 / 可干预）

真正的耗时执行（解析、转存）由 Provider 完成；这里只负责编排与状态机推进。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import math
import re
import time
from pathlib import Path
from typing import Any

from .contracts import (
    AlreadyStored,
    Decision,
    NeedsManual,
    PipelineContext,
    RawMessage,
    ShareUnavailable,
    StorageBusy,
    TaskState,
    TransferRejected,
    TransferUncertain,
)
from .registry import Registry
from .store import Store, _load_ctx
from .config import config_revision, load_config, merge_config, normalize_config
from .media import pairs_label, summarize_pairs
from .parse_rules import prefilter_reason
from .validation import validate_resource
from .contracts import ParsedResource
from . import confidence, existing_media, ignored, messages, repair, runtime, season_gaps, series_folders, subscriptions, works

log = logging.getLogger("reelay.pipeline")


class Pipeline:
    """持久化状态在 Store 中，进程内按目标目录串行整理。"""

    def __init__(self, registry: Registry, store: Store, config: dict[str, Any]):
        self.reg = registry
        self.store = store
        self.cfg = normalize_config(config)
        runtime.set_process_config(self.cfg)
        self.revision = config_revision(self.cfg)
        self.store.put_config_snapshot(self.revision, self.cfg)
        self.config_path: Path | None = None
        self.config_error: str | None = None
        self.save_dirs: dict[str, str] = self.cfg["save_dirs"]
        self._organize_locks: dict[str, asyncio.Lock] = {}
        self.services = runtime.Services(store, self.notify_targets, registry)
        # 启动补拉期间推迟日报（见 hold_daily）；消息源完成补拉后由主进程置为 True
        self.sources_ready = True
        self._daily_hold_until: float | None = None
        # Aggregate bursty notification failures, but keep per-message errors
        # in the durable Outbox for review/retry. Log each error class/event
        # at most once per minute to avoid hundreds of identical warnings.
        self._delivery_warning_at: dict[tuple[str, str, str], float] = {}

    def notify_targets(self) -> list[str]:
        return list(self.cfg.get("providers", {}).get("notify", ["console"]))

    def scope(self, ctx_or_cfg=None):
        """内核服务与配置的作用域：传任务时用任务接收时的配置，省略时用当前配置。"""
        cfg = self.task_config(ctx_or_cfg) if isinstance(ctx_or_cfg, PipelineContext) else (ctx_or_cfg or self.cfg)
        return runtime.scope(cfg, self.services)

    def query(self, capability: str, *args, **kwargs):
        """调用某个已启用扩展声明的能力（见 Registry.capability），不在任务作用域里时也可以用。"""
        with self.scope():
            return self.services.query(capability, *args, **kwargs)

    def apply_config(self, config: dict) -> None:
        cfg = normalize_config(config)
        self.reg.validate_config(cfg)
        self.cfg, self.save_dirs = cfg, cfg["save_dirs"]
        runtime.set_process_config(cfg)
        self.revision = config_revision(cfg)
        self.store.put_config_snapshot(self.revision, cfg)
        self.config_error = None

    def reload_config(self) -> bool:
        if self.config_path is None:
            return False
        try:
            # 删除运行配置不等于授权恢复到内置 CID=0。
            if not self.config_path.exists():
                raise ValueError("运行配置文件不存在")
            cfg = load_config(self.config_path)
            revision = config_revision(cfg)
            if revision == self.revision:
                self.config_error = None
                return False
            self.apply_config(cfg)
            return True
        except Exception as exc:  # noqa: BLE001 - 原因交给管理台显示，用户据此修改文件
            self.config_error = f"配置文件 {self.config_path} 无效，继续使用上一有效版本：{str(exc)[:300]}"
            return False

    def task_config(self, ctx: PipelineContext) -> dict:
        """任务接收时的配置（按快照里的配置版本号取）；没有记录时用当前配置。"""
        revision = ctx.meta.get("runtime", {}).get("revision")
        if revision is None or revision == self.revision:
            return self.cfg
        return self.store.config_snapshot(revision) or self.cfg

    def stamp_config(self, ctx: PipelineContext) -> None:
        """任务从此按当前配置执行（接收、重新识别、重新整理时）。"""
        ctx.ns("runtime")["revision"] = self.revision

    async def refresh_metadata(self) -> int:
        """补跑元数据补全（如配置 TMDB 之前识别的任务），不重新调用 LLM；返回更新的任务数。

        由声明 ``needs_refresh(ctx)`` 的 after_parse Hook 决定哪些任务需要补跑。待审批任务整体
        采用新结果并重算置信度；已入库任务的片名、路径与去重键都已落地，只在片名不变时补海报。
        """
        refreshed = 0
        for state in (TaskState.PENDING_APPROVAL, TaskState.DONE):
            for row in self.store.list_by_state(state, 100_000):
                if await self._refresh_task(row["task_id"], state, row["updated_at"]):
                    refreshed += 1
        return refreshed

    async def refresh_task(self, task_id: str) -> bool:
        """人工修正识别结果后为待审批任务补跑元数据补全：修正后的片名同样要经过 TMDB 等事实源核对。"""
        record = self.store.get_task_record(task_id)
        if not record or record["state"] != TaskState.PENDING_APPROVAL.value:
            return False
        return await self._refresh_task(task_id, TaskState.PENDING_APPROVAL, record["updated_at"])

    async def _refresh_task(self, task_id: str, state: TaskState, updated_at: float) -> bool:
        ctx = self.store.get_task(task_id)
        if not ctx or not ctx.parsed:
            return False
        with self.scope(ctx):
            hooks = [hook for hook in self.reg.hooks_for("after_parse", self.cfg)
                     if hasattr(hook, "needs_refresh") and hook.needs_refresh(ctx)]
        if not hooks:
            return False
        fresh = copy.deepcopy(ctx)
        fresh.log("补跑元数据补全（未重新调用 LLM）")
        for hook in hooks:
            try:
                with self.scope(fresh):
                    await hook.run(fresh)
            except Exception as exc:  # 与识别阶段一样失败隔离
                log.warning("补跑 %s 失败：%s", self.reg.extension_name(hook), exc)
        if state == TaskState.PENDING_APPROVAL:
            confidence.apply(fresh)
            fresh.ns("library")["preview"] = self.display_target(self.target_preview(fresh))
            ctx = fresh
        else:
            if fresh.parsed.title == ctx.parsed.title:
                for key in ("poster_path", "backdrop_path"):
                    if fresh.parsed.raw_fields.get(key):
                        ctx.parsed.raw_fields[key] = fresh.parsed.raw_fields[key]
            ctx.meta, ctx.trail = fresh.meta, fresh.trail
        return self.store.refresh_snapshot(ctx, updated_at=updated_at)

    def dir_paths(self) -> dict[str, str]:
        """各目录别名在网盘中的路径（Worker 读取后记录）；目录 CID 已改过的记录不用。"""
        saved = self.store.state_get("kernel", "save_dir_paths", {}) or {}
        return {alias: item["path"] for alias, item in saved.items()
                if str(self.cfg["save_dirs"].get(alias)) == item.get("cid")}

    def display_target(self, label: str) -> str:
        """把「别名/分类」换成网盘真实路径，如「剧集/国产剧集」→「/测试/剧集/国产剧集」；未知时原样返回。"""
        alias, _, rest = label.partition("/")
        root = self.dir_paths().get(alias)
        if not root:
            return label
        return f"{root.rstrip('/')}/{rest}" if rest else root

    def target_preview(self, ctx: PipelineContext) -> str:
        """不手动改目录时任务将存入的位置（含二级分类），供审批卡片与管理台展示。"""
        existing = ctx.meta.get("library", {}).get("direct_existing") or {}
        if existing.get("path"):
            path = existing["path"]
            return (path + "/（按片名和季整理）"
                    if existing.get("mode") == "organized" else path)
        with self.scope(ctx):
            for hook in self.reg.hooks_for("before_save", self.task_config(ctx)):
                if hasattr(hook, "preview"):
                    return hook.preview(ctx)
        return ctx.save_dir_alias or ctx.source_rule.get("save_to") or "默认"

    # ------------------------------------------------------------------ #
    # Hook / Event 基础设施
    # ------------------------------------------------------------------ #
    async def run_hooks(self, stage: str, ctx: PipelineContext) -> bool:
        """跑某挂载点的所有 Hook。返回 False 表示被拦截。"""
        for hook in self.reg.hooks_for(stage, self.task_config(ctx)):
            try:
                if stage == "after_save" and getattr(hook, "requires_storage", None):
                    storage = self.reg.get_provider("storage", ctx.ns("storage").get("provider", "p115"))
                    missing = self.reg.missing_storage(hook, storage)
                    if missing:
                        raise ValueError(f"任务的存储 Provider 不提供 {missing}，无法整理")
                if stage == "after_save" and hasattr(hook, "prepare"):
                    with self.scope(ctx):
                        await hook.prepare(ctx)
                    self.store.save_task(ctx)  # 整理计划必须先落库
                with self.scope(ctx):
                    ok = await hook.run(ctx)
                if ok is False:
                    ctx.log(f"hook 拦截 @{stage}: {hook.__class__.__name__}")
                    if stage == "after_save" and ctx.result is not None:
                        ctx.result["verified"] = False
                    return False
            except StorageBusy:
                raise  # 网盘暂时拒绝一切请求：不是扩展出错，交给 Worker 到点再执行
            except Exception as exc:  # 失败隔离
                log.warning("hook 异常 @%s %s: %s（已隔离）", stage, hook.__class__.__name__, exc)
                ctx.log(f"hook 异常 @{stage}: {exc}")
                if stage == "before_save":
                    raise RuntimeError(f"转存前置检查失败：{exc}") from exc
                if stage == "after_save":
                    ctx.ns("organize")["error"] = str(exc)
                    if ctx.result is not None:
                        ctx.result["verified"] = False
                    return False
        return True

    def _stage(self, kind: str, event: str, target: str, ctx: PipelineContext) -> None:
        # 投递键在同一轮内去重：审批提醒按提醒次数区分；on_failed 事件按失败次数区分，自动重试后的
        # 每次失败都送到监听方（如失败解释要在重试用尽时通知）。通知渠道的「失败」消息每轮只发一次。
        task = ctx.meta.get("task", {})
        sequence = (task.get("approval_reminders", 0) if event == "pending_approval"
                    else task.get("failures", 0) if kind == "event" and event == "on_failed" else 0)
        generation = task.get("generation", 0)
        key = f"{generation}:{kind}:{event}:{target}:{sequence}"
        ctx.ns("deliveries")[key] = {"kind": kind, "event": event, "target": target}

    async def emit(self, event: str, ctx: PipelineContext, *, persist: bool = True) -> None:
        if event == "on_failed":
            ctx.ns("task")["failures"] = ctx.ns("task").get("failures", 0) + 1
        if event in ("on_failed", "on_saved"):
            # 任务结果也写进运行日志：排查时不必去数据库里翻轨迹；原因是轨迹的最后一行（去掉时间）
            title = (ctx.parsed.title if ctx.parsed else None) or "未识别片名"
            reason = ctx.trail[-1][9:] if ctx.trail else ""
            if event == "on_saved":
                log.info("任务 %s《%s》已入库", ctx.task_id, title)
            else:
                log.warning("任务 %s《%s》%s：%s", ctx.task_id, title,
                            "待人工处理" if ctx.state == TaskState.NEED_MANUAL else "失败", reason[:200])
        for listener in self.reg.listeners_for(event, self.task_config(ctx)):
            self._stage("event", event, self.reg.extension_name(listener), ctx)
        if persist:
            self.store.save_task(ctx)

    async def dispatch_deliveries(self) -> int:
        rows = self.store.claim_deliveries()
        errors: dict[tuple[str, str, str], int] = {}

        async def deliver(row: dict) -> None:
            try:
                if row["kind"] == "notice":
                    # 系统通知（告警、审批汇总、日报）不绑定任务；渠道不支持则跳过。
                    obj = self.reg.get_provider("notify", row["target"])
                    if not hasattr(obj, "notice"):
                        self.store.finish_delivery(row["id"], skipped=True)
                        return
                    notice = json.loads(row["snapshot"])
                    accepts = inspect.signature(obj.notice).parameters
                    extra = {"buttons": notice["buttons"]} if notice.get("buttons") and "buttons" in accepts else {}
                    if not notice.get("html"):
                        callback = obj.notice(notice["text"], **extra)
                    elif "html" in accepts:
                        callback = obj.notice(notice["text"], html=True, **extra)
                    else:  # 渠道只收纯文字
                        callback = obj.notice(messages.plain(notice["text"]), **extra)
                    cfg = self.cfg
                else:
                    ctx = _load_ctx(json.loads(row["snapshot"]))
                    cfg = self.task_config(ctx)
                    # 已处理的审批不再推过时按钮；接收器看到的是独立事件快照。
                    if row["kind"] == "notify":
                        current = self.store.get_task(ctx.task_id)
                        stale_generation = (not current or current.meta.get("task", {}).get("generation", 0)
                                            != ctx.meta.get("task", {}).get("generation", 0))
                        stale_approval = row["event"] == "pending_approval" and current and current.state != TaskState.PENDING_APPROVAL
                        if stale_generation or stale_approval:
                            self.store.finish_delivery(row["id"], skipped=True)
                            return
                        obj = self.reg.get_provider("notify", row["target"])
                        callback = obj.notify(ctx, row["event"])
                    else:
                        obj = next(obj for obj in self.reg.listeners_for(row["event"])
                                   if self.reg.extension_name(obj) == row["target"])
                        callback = obj.handle(ctx)
                with self.scope(cfg):
                    await asyncio.wait_for(callback, timeout=30)
            except Exception as exc:
                category = type(exc).__name__
                # Bots cannot send Telegram messages to another bot. Retrying
                # the exact same target cannot help and can flood the worker.
                # Preserve the delivery as FAILED for manual replay after the
                # owner ID / forwarding destination is corrected.
                terminal = category == "UserIsBotError"
                seconds = getattr(exc, "seconds", None)
                delay = min(seconds, 86400) if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0 else None
                self.store.finish_delivery(row["id"], error=category,
                                           retry_after=delay, terminal=terminal)
                key = (row["target"], row["event"], category)
                errors[key] = errors.get(key, 0) + 1
            else:
                self.store.finish_delivery(row["id"])

        await asyncio.gather(*(deliver(row) for row in rows))
        now = time.monotonic()
        for (target, event, category), count in errors.items():
            key = (target, event, category)
            if now - self._delivery_warning_at.get(key, -1e6) < 60:
                continue
            self._delivery_warning_at[key] = now
            if category == "UserIsBotError":
                hint = ("检查 Telegram owner_id 是否填成 Bot ID"
                        if event != "identified" else "检查识别后转发 forward.target 是否指向另一个 Bot")
                log.error("Telegram 拒绝通知 %s/%s：%s，本批 %d 条标记为失败且停止自动重试；%s。"
                          "原通知保留，可修正目标后在管理台手动重发",
                          target, event, category, count, hint)
            else:
                log.warning("旁路投递失败 %s/%s：%s（本批 %d 条，按退避策略重试）",
                            target, event, category, count)
        return len(rows)

    # ------------------------------------------------------------------ #
    # 阶段 1：快速接收（监听回调只去重+落库，不等待 AI）
    # ------------------------------------------------------------------ #
    async def accept(self, ctx: PipelineContext) -> PipelineContext | None:
        """快速接收新消息并落为 RECEIVED；返回 None 表示消息级重复。"""
        ctx.source_rule = self.rule_for(ctx.raw.source)
        if ctx.raw.extra.get("manual_import") is True:
            # Direct pasted links can include multiple unrelated episodes,
            # quality variants, or a stale wrong-copy receipt. Keep a real
            # review step so the source file can be chosen BEFORE copying.
            review = bool(ctx.raw.extra.get("manual_review"))
            ctx.source_rule["approval_mode"] = "manual" if review else "auto"
            ctx.log("用户手动提交资源：" +
                    ("将先核对片名、集号及分享源文件，再人工确认" if review
                     else "已读取配置频道消息；仍执行安全过滤、清单核验与去重"))
        self.stamp_config(ctx)
        await self.emit("on_message", ctx, persist=False)
        ctx.state = TaskState.RECEIVED
        ctx.log("消息已接收并落库")
        if not self.store.accept_task(ctx):
            return None
        return ctx

    # ------------------------------------------------------------------ #
    # 阶段 2：识别（由 Worker 消费 RECEIVED）
    # ------------------------------------------------------------------ #
    async def process_new(self, ctx: PipelineContext) -> None:
        """接收后立即解析（不经 Worker 队列）；dry-run 与单元测试使用。"""
        accepted = await self.accept(ctx)
        if accepted:
            await self.process_received(accepted)

    async def process_received(self, ctx: PipelineContext) -> None:
        """从 RECEIVED 推进到 rejected / pending_approval / queued。"""
        if ctx.state != TaskState.RECEIVED:
            return
        if not await self.run_hooks("before_parse", ctx):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task")["skip"] = {"kind": "rule", "reason": "消息被解析前规则拦截"}
            ctx.log("规则拦截了消息，未进入转存队列")
            self.store.save_task(ctx)
            return

        parser_name = ctx.source_rule.get(
            "parser", self.cfg.get("defaults", {}).get("parser", "llm")
        )
        # A manually submitted link without a verified work title cannot be
        # classified by an LLM. Use deterministic share-link extraction and
        # hold the task for human metadata; never guess from the URL.
        manual_link_only = bool(ctx.raw.extra.get("manual_import")
                                and ctx.raw.extra.get("manual_unlabeled"))
        if manual_link_only:
            parser_name = "regex"
            ctx.log("手动提交的分享缺少可靠片名：仅提取分享链接，不调用 AI 猜片名")
        preview = ctx.ns("task").get("promoted_simulation") or {}
        parser = self.reg.get_provider("parser", parser_name) if not preview else None
        try:
            if preview:
                from .parse_rules import parse_share_url
                _, current_code, _ = parse_share_url(ctx.raw.text, ctx.raw.urls)
                validated = validate_resource(copy.deepcopy(preview["parsed"]))
                if (current_code != validated.get("share_code")
                        or not validated.get("is_media")
                        or validated.get("is_ad")
                        or validated.get("media_type") not in ("tv", "anime")
                        or not validated.get("episodes")
                        or len(validated["episodes"]) != 1):
                    raise ValueError("模拟的来源与解析结果已不一致")
                ctx.parsed = ParsedResource(**validated)
                ctx.log("直接采用已确认的订阅模拟识别结果，不重复调用 AI 解析")
            else:
                with self.scope(ctx):
                    ctx.parsed = await parser.parse(ctx)
        except Exception as exc:
            ctx.state = TaskState.FAILED
            ctx.ns("task")["retry_from"] = TaskState.RECEIVED.value
            ctx.log(f"解析失败：{exc}")
            await self.emit("on_failed", ctx, persist=False)
            await self.notify_all(ctx, "failed", persist=False)
            self.store.save_task(ctx, error=str(exc))
            return

        if manual_link_only and ctx.parsed.share_code:
            # The user deliberately requested a transfer, but the link does
            # not prove the title, kind or episode. Even if an old cached AI
            # answer labelled it non-media, this must become a *manual review*
            # rather than a permanent SKIP. No remote copy is attempted.
            p = ctx.parsed
            p.is_media, p.is_ad, p.confidence = True, False, 0.0
            p.title = p.media_type = p.year = p.season = None
            p.episodes, p.genres, p.genre_ids, p.origin_country = [], [], [], []
            p.resolution = p.size = None
            p.release = {}
            p.reason = "分享链接未包含可靠作品信息；请人工填写片名、类型、季集，并选择精确源视频"
            ctx.ns("parse").update(incomplete=True, manual_link_only=True,
                                    missing_fields=["title", "media_type"])
            ctx.ns("tmdb").clear()
            ctx.log("已保留网盘分享链接，不推测影视身份或集号；等待人工核对")
        ctx.state = TaskState.PARSED
        ctx.log(
            f"解析完成 is_media={ctx.parsed.is_media} is_ad={ctx.parsed.is_ad} "
            f"conf={ctx.parsed.confidence:.2f}"
        )
        self.store.save_task(ctx)

        if not await self.run_hooks("after_parse", ctx):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task")["skip"] = {"kind": "rule", "reason": "解析后的规则检查不允许继续处理"}
            ctx.log("解析后规则拦截了消息，未进入转存队列")
            self.store.save_task(ctx)
            return

        # 决策只看确定性信号算出的置信度；TMDB 等补全 Hook 已在上面跑完。
        confidence.apply(ctx)
        # “更新至 E106” is a release announcement, not a request to copy E01-E106.
        # Only a verified, active subscription can select the latest episode.
        progress_scope = subscriptions.scope_latest_progress(ctx, self.store.subscriptions())
        if preview:
            # A promoted automatic simulation is a request for precisely its
            # confirmed one episode. In particular, never let a source with
            # episodes_from='share' copy E01-E18 for an E18 simulation.
            snapshot = preview["parsed"]
            if (not ctx.parsed or ctx.parsed.share_code != snapshot["share_code"]
                    or ctx.parsed.media_type != snapshot["media_type"]
                    or ctx.parsed.title != snapshot["title"]
                    or ctx.parsed.season != snapshot["season"]
                    or ctx.parsed.episodes != snapshot["episodes"]):
                ctx.ns("task")["simulation_identity_changed"] = True
                ctx.log("模拟身份或集数在真实核对时变化：必须人工检查，禁止自动转存")
            else:
                ctx.source_rule["episodes_from"] = "message"
                ctx.ns("share_selection")["only_episodes"] = list(snapshot["episodes"])
                ctx.log(f"锁定本次模拟源文件范围：仅 S{snapshot['season']:02d}"
                        f"E{snapshot['episodes'][0]:03d}，不会自动补转整季")
        blocked = ignored.match(self.store.ignored_works(), ctx.parsed, ctx.meta.get("tmdb", {}))
        if blocked:
            ctx.decision = Decision.SKIP
            ctx.log(f"你已设置不再接收《{blocked['title']}》，直接忽略")
        elif manual_link_only and ctx.parsed.share_code:
            # Metadata-dependent allow/min-resolution filters cannot decide
            # without a title or kind. Preserve deterministic URL/keyword
            # prefilters, but let the user enter the missing facts explicitly.
            reason = prefilter_reason(ctx, ctx.parsed.share_code)
            if reason:
                ctx.decision = Decision.SKIP
                ctx.log(f"手动分享被来源预过滤阻止：{reason}")
            else:
                ctx.decision = Decision.ASK
                ctx.log("仅链接的手动分享：必须人工填写季集、精确选源和保存目录，不自动复制")
        else:
            decider = self.reg.get_provider("decision",
                                            ctx.source_rule.get("decision", self.cfg["defaults"]["decision"]))
            with self.scope(ctx):
                ctx.decision = await decider.decide(ctx)
        if ctx.decision == Decision.SAVE and ctx.meta.get("parse", {}).get("fallback"):
            ctx.decision = Decision.ASK
        if preview and ctx.ns("task").get("simulation_identity_changed") and ctx.decision != Decision.SKIP:
            ctx.decision = Decision.ASK
        if progress_scope == "below_floor" and ctx.decision == Decision.SAVE:
            ctx.decision = Decision.ASK
            ctx.log("这条更新早于订阅起始集号，不自动转存")
        if ctx.raw.extra.get("manual_import") and ctx.parsed and (
                ctx.raw.extra.get("manual_unlabeled") or not ctx.parsed.title):
            # No AI output can establish a title from only a link plus a
            # request to select a file. Ask for user-provided identity.
            ctx.parsed.title = None
            ctx.parsed.media_type = None
            ctx.ns("tmdb").clear()
            if ctx.decision != Decision.SKIP:
                ctx.decision = Decision.ASK
                ctx.log("手动分享只有链接或操作说明：需人工补齐真实片名、类型、季集后选择源文件")
        if ctx.raw.extra.get("manual_import") and ctx.parsed and (
                ctx.parsed.media_type in ("tv", "anime") or ctx.parsed.episodes):
            # One-click historical saves must never copy an entire hidden
            # season pack when the message identifies a single episode.
            declared = ctx.episode_pairs()
            if len(declared) == 1 and ctx.parsed.episodes:
                ctx.source_rule["episodes_from"] = "message"
                ctx.log("手动提交单集：分享清单只允许选择消息明确声明的这一集")
            else:
                ctx.decision = Decision.ASK
                ctx.log("手动提交的剧集分享未能确认恰好一个季集，需人工核对，禁止盲目转存整季")
        if ctx.raw.extra.get("manual_review") and ctx.decision != Decision.SKIP:
            ctx.decision = Decision.ASK
            ctx.log("人工提交的分享必须先确认来源文件；不会直接入队执行云盘复制")
        ctx.log(f"决策 = {ctx.decision.value}")

        if ctx.decision == Decision.SKIP:
            ctx.state = (
                TaskState.REJECTED
                if (ctx.parsed and ctx.parsed.is_ad)
                else TaskState.SKIPPED
            )
            if ctx.state == TaskState.SKIPPED:
                reason = (f"该作品在不接收列表中：{blocked['title']}" if blocked
                          else "来源决策规则判定无需转存（不是用户在审核时点击忽略）")
                ctx.ns("task")["skip"] = {"kind": "rule", "reason": reason}
            await self.emit("on_rejected", ctx, persist=False)
            self.store.save_task(ctx)
            return

        if ctx.decision == Decision.ASK:
            ctx.state = TaskState.PENDING_APPROVAL
            # 审批卡片展示实际去向（网盘真实路径）
            ctx.ns("library")["preview"] = self.display_target(self.target_preview(ctx))
            ctx.log("转人工确认（审批态已落库，可跨重启）")
        else:
            ctx.state = TaskState.QUEUED
        await self.emit("on_identified", ctx, persist=False)
        await self.notify_all(ctx, "identified", persist=False)
        # 补拉的历史消息不逐条推送确认卡片：长时间停机后会一次补进上百条，刷屏且多已过时；
        # 它们照常进入管理台「待审批」，超时后由审批汇总提醒覆盖。
        if ctx.decision == Decision.ASK and not ctx.raw.extra.get("backfill"):
            await self.notify_all(ctx, "pending_approval", persist=False)
        self.store.save_task(ctx)

    # ------------------------------------------------------------------ #
    # 审批回调（控制 bot / 收藏夹点击后调用）
    # ------------------------------------------------------------------ #
    async def approve(self, task_id: str) -> bool:
        ctx = self.store.get_task(task_id)
        if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
            return False
        return self.store.set_state(task_id, TaskState.QUEUED, expected=TaskState.PENDING_APPROVAL)

    async def reject(self, task_id: str) -> bool:
        ctx = self.store.get_task(task_id)
        if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
            return False
        ctx.ns("task")["skip"] = {"kind": "user", "reason": "用户明确点击了忽略"}
        ctx.state = TaskState.SKIPPED
        ctx.log("用户明确点击忽略，不会转存")
        try:
            self.store.update_task_context(ctx, expected=TaskState.PENDING_APPROVAL)
        except ValueError:
            return False
        return True

    # ------------------------------------------------------------------ #
    # 阶段 3：转存 + 整理（由 worker 从队列取出后调用）
    # ------------------------------------------------------------------ #
    def _resolve_directory(self, ctx: PipelineContext) -> None:
        alias = ctx.save_dir_alias or ctx.source_rule.get("save_to") \
            or self.cfg.get("defaults", {}).get("save_to", "默认")
        # Use the immutable configuration captured when this task was received.
        # A later alias edit must not silently redirect an already-queued transfer.
        cfg = self.task_config(ctx)
        save_dirs = cfg["save_dirs"]
        provider = (ctx.ns("storage").get("provider") or ctx.source_rule.get("storage")
                    or cfg["defaults"]["storage"])
        existing = ctx.meta.get("library", {}).get("direct_existing") or {}
        if not existing:
            # An explicitly picked task target is authoritative. Its cloud
            # provider, folder and drive are verified below, without relying
            # on an unrelated original category alias. Only automatic routing
            # should require a matching saved alias in the task's config.
            if alias not in save_dirs:
                raise ValueError(f"任务接收时的目标目录别名不存在：{alias}")
            configured = str(save_dirs[alias])
            if configured.startswith("aliyun:"):
                if provider != "aliyun":
                    raise ValueError(f"目录「{alias}」属于阿里云盘，当前任务使用 {provider}，请更换保存目录")
                cid = configured.removeprefix("aliyun:")
            else:
                if provider == "aliyun":
                    raise ValueError(f"目录「{alias}」属于 115；请重新选择以 aliyun: 开头的阿里云盘目录")
                cid = configured
            if provider == "p115" and not cid.isdecimal():
                raise ValueError(f"目录「{alias}」不是有效的 115 目录，请在设置中重新选择")
            if provider == "aliyun" and not (cid.isascii() and cid.replace("_", "").replace("-", "").isalnum()):
                raise ValueError(f"目录「{alias}」不是有效的阿里云盘目录 ID")
        else:
            cid = None  # replaced only by the verified chosen folder ID
        if existing:
            if provider != "aliyun" or existing.get("provider") != "aliyun":
                raise ValueError("已有剧集目录仅允许用于阿里云盘任务")
            mode = existing.get("mode", "existing")
            if mode not in ("existing", "exact", "organized", "series", "repair"):
                raise ValueError("保存方式发生变化，需要重新确认目标目录")
            current_pairs = [list(pair) for pair in ctx.episode_pairs()]
            bound_pairs = existing.get("pairs")
            if (bound_pairs is not None and not ctx.ns("task").get("force_copy_all")
                    and current_pairs != bound_pairs and existing.get("auto_reused")
                    and ctx.parsed
                    and existing.get("title") == ctx.parsed.title
                    and existing.get("media_type") in (None, ctx.parsed.media_type)
                    and existing.get("share_code") == ctx.parsed.share_code
                    and bound_pairs
                    and {tuple(pair) for pair in bound_pairs} < {tuple(pair) for pair in current_pairs}):
                # Share listing expanded the declared episodes. A system
                # auto-reused folder recorded only the pre-expansion pairs;
                # accept the strict superset under the same work and share.
                existing["pairs"] = current_pairs
                existing["season"] = ctx.parsed.season
                bound_pairs = current_pairs
            if (not ctx.parsed or ctx.parsed.title != existing.get("title")
                    or (existing.get("media_type") is not None
                        and ctx.parsed.media_type != existing["media_type"])
                    or (bound_pairs is not None
                        and not ctx.ns("task").get("force_copy_all")
                        and current_pairs != bound_pairs)
                    or (existing.get("share_code") is not None
                        and ctx.parsed.share_code != existing["share_code"])
                    or (mode == "existing" and
                        (len(ctx.episode_pairs()) != 1
                         or not ctx.ns("share_selection").get("file_id")))):
                raise ValueError("作品、类型、季集或分享身份发生变化，不能沿用原来选定的目录")
            storage = self.reg.get_provider("storage", "aliyun")
            try:
                if str(storage.client.drive_id) != existing.get("drive_id"):
                    raise ValueError("阿里云盘资源库已变化")
                attr = storage.library().get_attr(existing["id"])
                path = storage.dir_path(existing["id"])
                if (not attr.get("is_dir") or str(attr.get("id")) != existing["id"]
                        or path != existing["path"]):
                    raise ValueError("已有剧集目录被移动、更名或删除")
            except Exception:
                # A changed or unverifiable destination is not a transient
                # safe-to-retry cloud write. Stop until the operator rechecks
                # the real folder rather than retrying in the background.
                ctx.ns("task")["no_auto_retry"] = True
                raise ValueError("已有剧集目录无法再次核验，请检查资源库、路径后重新确认") from None
            cid = existing["id"]
            ctx.log(f"再次核验指定阿里云盘目标目录：{existing['path']}（{mode}）")
        ctx.save_dir_alias, ctx.save_dir_cid = alias, cid

    async def _inspect_series_root(self, ctx: PipelineContext, storage) -> list[str]:
        """Reuse a proven same-show folder, then organize INSIDE it by Season.

        This runs before any share-copy call. The selected root stays bound
        to a real cloud ID, drive and current path. Ambiguous title/season
        aliases require manual selection rather than another top-level folder.
        """
        p = ctx.parsed
        ns = ctx.ns("library")
        if (not p or not p.title or p.media_type not in ("tv", "anime")
                or not p.episodes or ns.get("direct_existing")):
            return []
        from reelay.plugins.organizer import build_plan
        from .tmdb import normalize as normalize_title

        category = (ns.get("relative_category") or "").strip("/")
        season = p.season or 1
        episode = p.episodes[0]
        if not isinstance(episode, int) or not 1 <= episode <= 9999:
            return []
        probe = [{"id": "__series_probe__", "name": f"S{season:02d}E{episode:03d}.mp4",
                  "size": 1}]
        with self.scope(ctx):
            preview = build_plan(p, probe, category)
        if len(preview) != 1:
            return []
        pieces = preview[0]["target_dir"].split("/")
        prefix = [x for x in category.split("/") if x]
        if pieces[:len(prefix)] != prefix or len(pieces) <= len(prefix):
            return []
        folder_name = pieces[len(prefix)]
        title, _ = series_folders.folder_title(folder_name)
        if normalize_title(title) != normalize_title(p.title):
            # Custom naming may not use the standard <title>/Season layout.
            # Do not infer a different root or move the user's files.
            return []
        with self.scope(ctx):
            result = await asyncio.to_thread(
                series_folders.inspect_series_parent,
                storage, str(ctx.save_dir_cid), category, folder_name,
            )
        if result["root"]:
            row = result["root"]
            with self.scope(ctx):
                fs = storage.library()
                attr = await asyncio.to_thread(fs.get_attr, row["id"])
                cloud_path = await asyncio.to_thread(storage.dir_path, row["id"])
                drive_id = str(storage.client.drive_id)
            if (not attr.get("is_dir") or str(attr.get("id")) != str(row["id"])
                    or attr.get("name") != row["name"] or not cloud_path
                    or not cloud_path.startswith("/")
                    or any(part.startswith(".reelay-") for part in cloud_path.split("/"))):
                raise ValueError("原作品目录已被移动或无法确认，停止转存")
            ns["direct_existing"] = {
                "id": str(row["id"]), "drive_id": drive_id, "path": cloud_path,
                "title": p.title, "media_type": p.media_type, "season": p.season,
                "pairs": [list(pair) for pair in ctx.episode_pairs()],
                "share_code": p.share_code, "provider": "aliyun",
                "mode": "series", "auto_reused": True,
            }
            ns.pop("relative_category", None)
            ns.pop("category_path", None)
            ctx.save_dir_cid = str(row["id"])
            ctx.log(f"已核验并复用原作品目录 {cloud_path}；新文件将在其中按 Season 分季，"
                    "不会建立第二个顶层作品目录")
        return result["suspicious"]

    def _skip_duplicate(self, ctx: PipelineContext, reason: str) -> None:
        """No cloud write occurred: preserve *why* an approved task was skipped.

        Do not present deduplication as a user rejection. Release preparatory
        content claims, otherwise future updates on the same show can stall.
        """
        self.store.release_resource(ctx.task_id)
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip"] = {"kind": "duplicate", "reason": reason[:500]}
        ctx.log("安全去重，未发送转存请求：" + reason[:500])
        self.store.save_task(ctx)

    async def execute_save(self, ctx: PipelineContext) -> None:
        """转存和整理分别有持久化边界；未知写结果仅核验，绝不重发。"""
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING):
            await self._organize(ctx)
            return
        if ctx.state != TaskState.QUEUED:
            return
        ns = ctx.ns("storage")
        if ctx.ns("task").get("action") == "organize_only":
            if (ns.get("provider") or ctx.source_rule.get("storage")) == "aliyun":
                # Moving is also a remote write. Never use an old drive ID
                # against the currently logged-in account, for any media type.
                storage = self.reg.get_provider("storage", "aliyun")
                try:
                    with self.scope(ctx):
                        await asyncio.to_thread(
                            storage._assert_manifest_drive, ns.get("manifest") or {})
                except Exception as exc:
                    await self._fail(ctx, f"阿里云盘资源库发生变化，停止文件整理：{exc}",
                                     retry_from=TaskState.QUEUED, auto_retry=False)
                    return
            self._resolve_directory(ctx)
            ctx.ns("task").pop("action")
            ctx.ns("task")["retry_from"] = TaskState.STORED.value
            ctx.state = TaskState.STORED
            self.store.save_task(ctx)
            await self._organize(ctx)
            return

        provider_name = ns.get("provider") or ctx.source_rule.get("storage", self.cfg["defaults"]["storage"])
        storage = self.reg.get_provider("storage", provider_name)
        ns["provider"] = provider_name
        repair_info = ctx.ns("task").get("repair") or {}
        forced = ctx.ns("task").get("force_single_copy") or {}
        forced_range = ctx.ns("task").get("force_missing_range") or {}
        forced_all = ctx.ns("task").get("force_copy_all") or {}
        if forced_all:
            selected = ctx.ns("share_selection")
            target = ctx.ns("library").get("direct_existing") or {}
            if (provider_name != "aliyun" or not ctx.parsed
                    or ctx.parsed.season != forced_all.get("season")
                    or ctx.parsed.share_code != forced_all.get("share_code")
                    or not selected.get("folder_id") or selected.get("file_id")
                    or selected.get("share_code") != ctx.parsed.share_code
                    or selected.get("provider") != "aliyun"
                    or selected.get("only_episodes")
                    or target.get("mode") != "exact"
                    or target.get("provider") != "aliyun"
                    or not forced_all.get("approved_files")):
                await self._fail(ctx, "全部转存必须确认完整的分享版本及最终 Season 文件夹；授权已失效",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if forced_range:
            selection = ctx.ns("share_selection")
            target = ctx.ns("library").get("direct_existing") or {}
            requested = forced_range.get("episodes") or []
            # A prepared manifest may contain fewer files than the original
            # request because E09 reappeared during the live cloud scan.
            # After _adopt_manifest both parsed and source selection reflect
            # the effective subset. Validate that subset on worker resume.
            effective = (forced_range.get("effective_episodes") if ns.get("manifest")
                         else requested)
            if (provider_name != "aliyun" or not ctx.parsed
                    or ctx.parsed.season != forced_range.get("season")
                    or ctx.parsed.share_code != forced_range.get("share_code")
                    or ctx.parsed.episodes != effective
                    or not requested or len(requested) > 100
                    or not effective or len(effective) > 100
                    or selection.get("only_episodes") != effective
                    or not selection.get("folder_id") or selection.get("file_id")
                    or selection.get("provider") != "aliyun"
                    or selection.get("share_code") != ctx.parsed.share_code
                    or target.get("mode") != "exact"
                    or target.get("provider") != "aliyun"):
                await self._fail(ctx, "批量补集授权或版本/目标文件夹不完整，未发送复制",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if forced:
            selected = ctx.ns("share_selection")
            destination = ctx.ns("library").get("direct_existing") or {}
            if (provider_name != "aliyun"
                    or not ctx.parsed or ctx.parsed.share_code != forced.get("share_code")
                    or ctx.episode_pairs() != [(forced.get("season"), forced.get("episode"))]
                    or selected.get("only_episodes") != [forced.get("episode")]
                    or not selected.get("file_id")
                    or selected.get("share_code") != ctx.parsed.share_code
                    or selected.get("provider") != "aliyun"
                    or type(selected.get("file_size")) is not int
                    or selected["file_size"] <= 0
                    or destination.get("provider") != "aliyun"
                    or destination.get("mode") != "exact"):
                await self._fail(ctx, "强制转存授权不完整：必须固定唯一集数、精确源文件及最终保存文件夹",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if repair_info and (provider_name != "aliyun"
                            or not repair_info.get("files")
                            or not repair_info.get("source_task_id")):
            await self._fail(ctx, "补转任务缺少可信的原始记录", retry_from=TaskState.QUEUED,
                             auto_retry=False)
            return
        if ns.get("manifest") and hasattr(storage, "_assert_manifest_drive"):
            # Explicitly reject an old backup-disk manifest before looking up
            # saved shares or episodes; otherwise a prior dedup record could
            # silently skip a resource-drive transfer during recovery.
            try:
                with self.scope(ctx):
                    await asyncio.to_thread(storage._assert_manifest_drive, ns["manifest"])
            except NeedsManual as exc:
                await self._fail(ctx, f"目标网盘不匹配，禁止自动恢复：{exc}",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if ns.get("abandon") and ns.get("phase") == "receiving":
            await self._abandon(ctx, storage)
            return
        if not ns.get("manifest"):
            # Old FAILED tasks keep the original parsed snapshot. Narrow again
            # before claiming episode keys, so retry also obeys latest-only
            # and cannot be blocked by 100 unrelated historical scan entries.
            if ctx.decision == Decision.SAVE and not repair_info:
                progress_scope = subscriptions.scope_latest_progress(ctx, self.store.subscriptions())
                if progress_scope == "scoped":
                    ctx.ns("subscription_progress")["latest"] = ctx.parsed.episodes[0]
                if progress_scope == "below_floor":
                    await self._fail(ctx, "当前更新早于订阅起始集号，禁止自动补收历史合集",
                                     retry_from=TaskState.QUEUED, auto_retry=False)
                    return
            if ctx.parsed.title:
                held = self.store.blocked_episode_pairs(
                    works.of(ctx.parsed, ctx.meta.get("tmdb")), provider_name)
                ns["blocked_episodes"] = held
                blocked = set(map(tuple, held)) & set(ctx.episode_pairs())
                if blocked:
                    episodes = "、".join(f"E{ep:03d}" for _, ep in sorted(blocked))
                    await self._fail(
                        ctx, f"{episodes} 的历史入库被人工标记为错片；请核验云盘原文件并解除隔离后再转存",
                        retry_from=TaskState.QUEUED, auto_retry=False)
                    return
            if repair_info:
                try:
                    await self._recheck_repair(ctx, storage)
                except NeedsManual as exc:
                    await self._fail(ctx, f"原文件状态已变化，停止补转：{exc}",
                                     retry_from=TaskState.QUEUED, auto_retry=False)
                    return
            if not await self.run_hooks("before_save", ctx):
                ctx.state = TaskState.SKIPPED
                ctx.ns("task")["skip"] = {"kind": "rule", "reason": "转存前规则拒绝，尚未进行网盘复制"}
                ctx.log("转存前规则拦截，未发送复制请求")
                self.store.save_task(ctx)
                return
            self._resolve_directory(ctx)
            if provider_name == "aliyun" and not (forced or forced_range or forced_all or repair_info):
                try:
                    related = await self._inspect_series_root(ctx, storage)
                except Exception as exc:
                    await self._fail(
                        ctx, f"无法核验已有作品目录，停止创建新目录：{exc}",
                        retry_from=TaskState.QUEUED, auto_retry=False)
                    return
                if related:
                    ctx.ns("library")["possible_series_folders"] = related
                    await self._fail(
                        ctx, "发现疑似同系列的已有目录：" +
                        "、".join(f"「{name}」" for name in related[:4]) +
                        "。尚未转存。请在「自选保存位置」选择现有作品文件夹，"
                        "使用「在已有作品目录内按季归档」；"
                        "不能仅凭年番/篇章名自动合并或创建另一个作品目录。",
                        retry_from=TaskState.QUEUED, auto_retry=False)
                    return
            if forced_range:
                try:
                    with self.scope(ctx):
                        inventory = await asyncio.to_thread(
                            repair.scan_exact_season_episodes, storage, ctx.save_dir_cid,
                            forced_range["season"], forced_range["episodes"])
                    target = ctx.ns("library")["direct_existing"]
                    if inventory["drive_id"] != target.get("drive_id"):
                        raise NeedsManual("原云盘资源库 ID 已改变")
                    missing = inventory["missing"]
                except Exception as exc:
                    await self._fail(ctx, f"无法实时确认待补集是否真正缺失：{exc}",
                                     retry_from=TaskState.QUEUED, auto_retry=False)
                    return
                if not missing:
                    self._skip_duplicate(ctx, "本次指定的所有集数均在原目标目录中存在；未复制任何文件")
                    return
                ctx.ns("share_selection")["only_episodes"] = missing
                forced_range["effective_episodes"] = missing
                ctx.log(f"读取目标 Season 目录：原申请 {len(forced_range['episodes'])} 集，"
                        f"现有 {len(inventory['present'])} 集，本次只转存 {len(missing)} 个缺集")
            # Namespace Aliyun dedup by the resolved resource-drive identity.
            # Both backup and resource drive have a root folder named '0'.
            try:
                if hasattr(storage, "dedup_cid"):
                    with self.scope(ctx):
                        ns["dedup_cid"] = await asyncio.to_thread(storage.dedup_cid, ctx.save_dir_cid)
                else:
                    ns["dedup_cid"] = ctx.save_dir_cid
            except Exception as exc:
                await self._fail(ctx, f"无法确认网盘目标，停止转存：{exc}", retry_from=TaskState.QUEUED)
                return
            dedup_cid = ns["dedup_cid"]
            ctx.state = TaskState.SAVING
            ns["phase"] = "preparing"
            key = f"{storage.name}:{dedup_cid}:{ctx.parsed.share_code}"
            # 先按消息提示的集数占位，尽早串行化同一集的不同分享；清单确定后再按实际集数占位。
            if not self.store.claim_resource(ctx, key, content_keys=self._content_keys(storage.name, ctx)):
                ctx.state = TaskState.QUEUED
                self.store.save_task(ctx)  # 移到轮询末尾，避免等待资源的任务阻塞新任务
                return
            # 剧集分享链接常在追更中原地增加新集：剧集按集去重，其他按分享去重。
            if not repair_info and not self._episodic(ctx) and self.store.saved_share(
                    ctx.parsed.share_code, dedup_cid, provider_name):
                self._skip_duplicate(ctx, "该分享链接此前已在目标目录核验保存；没有重复发送复制请求")
                return
            # work 是作品身份（TMDB ID、规范片名与年份）：同名的不同作品不会互相当成已入库
            ns["identity"] = {
                "provider": provider_name,
                "cid": dedup_cid, "share_code": ctx.parsed.share_code,
                "title": ctx.parsed.title, "season": ctx.parsed.season,
                "episodes": list(ctx.parsed.episodes), "work": works.of(ctx.parsed, ctx.meta.get("tmdb")),
            }
            if ctx.parsed.title:
                work = ns["identity"]["work"]
                already = {tuple(pair) for pair in self.store.stored_episode_pairs(
                    work, dedup_cid, provider_name)}
                # Verified copies in another folder on the SAME physical drive
                # also count: different links/hashes must not copy E106 again.
                drive = str(storage.client.drive_id) if provider_name == "aliyun" else None
                already.update(tuple(pair) for pair in self.store.stored_episode_pairs_in_drive(
                    work, provider_name, drive))
                if repair_info:
                    # The DONE ledger remains immutable. Only file IDs that
                    # were just confirmed missing may bypass its old episode keys.
                    allowed = {(int(f["season"]), int(f["episode"]))
                               for f in repair_info["files"] if type(f.get("episode")) is int}
                    already.difference_update(allowed)
                ns["stored_episodes"] = [list(pair) for pair in sorted(already)]
                ns["stored_variety_parts"] = self.store.stored_variety_parts_in_drive(
                    work, provider_name, drive)
                observed = existing_media.apply_associations(
                    existing_media.scan_observations(self.store),
                    self.store.state_get("media_associations", "confirmed", {}) or {})
                if ctx.episode_pairs() and observed and not (forced_range or forced_all):
                    try:
                        with self.scope(ctx):
                            guard = await asyncio.to_thread(
                                existing_media.check, storage, observed,
                                ctx.parsed, ctx.meta.get("tmdb", {}), provider=provider_name)
                    except Exception as exc:
                        self.store.release_resource(ctx.task_id)
                        await self._fail(ctx, f"已有文件去重预检失败（{type(exc).__name__}），请稍后重试或人工核对",
                                         retry_from=TaskState.QUEUED, auto_retry=False)
                        return
                    if guard["uncertain"]:
                        self.store.release_resource(ctx.task_id)
                        await self._fail(ctx, guard["uncertain"],
                                         retry_from=TaskState.QUEUED, auto_retry=False)
                        return
                    confirmed = {tuple(pair) for pair in guard["covered"]}
                    if confirmed:
                        already.update(confirmed)
                        ns["stored_episodes"] = [list(pair) for pair in sorted(already)]
                        ctx.log(f"已实时核验网盘原有文件，跳过 {len(confirmed)} 个重复季集，不记为 Reelay 已转存")
                if forced_all:
                    # Explicit manual whole-season copy is an independent mode.
                    # Historical database entries must not filter any file
                    # from the verified, user-selected source folder.
                    already.clear()
                    ns["stored_episodes"] = []
                    ctx.log("人工确认「全部转存」：旧入库集数不参与本次来源过滤；"
                            "文件同集冲突交由整理器以安全后缀保留")
                if forced_range:
                    # Only episodes *physically absent* from the explicit final
                    # folder may bypass historical DONE records.
                    for ep in forced_range["effective_episodes"]:
                        already.discard((forced_range["season"], ep))
                    ns["stored_episodes"] = [list(pair) for pair in sorted(already)]
                if forced:
                    # A deliberate, exact single-file copy can bypass the stale
                    # episode ledger, but NOT quarantine or concurrent claims.
                    only_pair = (forced["season"], forced["episode"])
                    already.discard(only_pair)
                    ns["stored_episodes"] = [list(pair) for pair in sorted(already)]
                    ctx.log(f"人工强制转存 S{only_pair[0]:02d}E{only_pair[1]:03d}："
                            "仅本次忽略旧季集去重，其他安全校验保持有效")
                declared = {tuple(pair) for pair in ctx.episode_pairs()}
                if declared and already.issuperset(declared):
                    # Even a previously verified E03 is NOT proof that 第3期下
                    # or 第3期加更 exists. The link may also have grown in place.
                    # Always inspect its current files to dedup each edition.
                    ctx.log("消息中集号已有记录；仍需读取分享，检查是否新增上下期、加更或其它集数")
            else:
                ns["stored_episodes"] = []
            try:
                # A selected version is scoped to one share/provider; if the
                # share URL was corrected it must be chosen again.
                selection = ctx.ns("share_selection")
                if selection.get("folder_id") or selection.get("file_id"):
                    if (selection.get("share_code") not in (None, ctx.parsed.share_code)
                            or selection.get("provider") not in (None, provider_name)):
                        raise NeedsManual("分享链接或网盘已变化，请重新选择源文件或版本文件夹")
                else:
                    key = f"{provider_name}:{ctx.parsed.share_code}"
                    preference = (self.store.state_get("share_folder_preferences", "items", {}) or {}).get(key)
                    if preference:
                        selection.update(folder_id=preference["folder_id"],
                                         path=preference.get("path"),
                                         share_code=ctx.parsed.share_code, provider=provider_name)
                        ctx.log(f"此分享沿用上次选择的版本「{preference.get('path') or '已选择文件夹'}」")
                if provider_name == "aliyun" and season_gaps.enabled(ctx):
                    try:
                        with self.scope(ctx):
                            present = await asyncio.to_thread(season_gaps.inventory, ctx, storage)
                    except Exception as exc:
                        raise NeedsManual(f"无法核验所选季目录：{exc}") from exc
                    known = {tuple(pair) for pair in ns["stored_episodes"]}
                    known.update((ctx.parsed.season, ep) for ep in present)
                    ns["stored_episodes"] = [list(pair) for pair in sorted(known)]
                    ctx.log(f"所选目录已存在 {len(present)} 集，按实际分享文件只补缺集")
                with self.scope(ctx):
                    manifest = await storage.prepare(ctx)
                if forced_all:
                    incoming = sorted(
                        [{"id": str(x.get("id")), "name": x.get("name"),
                          "size": x.get("size"), "season": x.get("season"),
                          "episode": x.get("episode"),
                          "share_path": x.get("share_path") or ""}
                         for x in manifest.get("files") or []],
                        key=lambda x: (x["season"], x["episode"]))
                    if incoming != forced_all["approved_files"]:
                        raise NeedsManual("完整来源文件夹发生变化（文件 ID、集号、名称或大小）；"
                                          "已停止全部转存，请重新人工确认")
                    ctx.log(f"严格匹配人工确认的完整分享版本，共 {len(incoming)} 个视频")
                if forced_range:
                    effective = forced_range.get("effective_episodes") or []
                    source_files = manifest.get("files") or []
                    actual_pairs = [(f.get("season"), f.get("episode")) for f in source_files]
                    required_pairs = [(forced_range["season"], ep) for ep in effective]
                    if (len(source_files) != len(required_pairs)
                            or sorted(actual_pairs) != required_pairs
                            or len({str(f.get("id")) for f in source_files}) != len(source_files)
                            or any(not f.get("id") or type(f.get("size")) is not int
                                   or f["size"] <= 0 for f in source_files)):
                        raise NeedsManual("分享版本的实际文件与需补集数不一致，禁止整季误转存")
                if forced:
                    chosen = ctx.ns("share_selection")
                    received = manifest.get("files") or []
                    if (len(received) != 1
                            or str(received[0].get("id")) != str(chosen["file_id"])
                            or received[0].get("name") != chosen.get("file_name")
                            or received[0].get("size") != chosen.get("file_size")
                            or (received[0].get("season"), received[0].get("episode"))
                            != (forced["season"], forced["episode"])):
                        raise NeedsManual("强制转存只能复制人工选择的唯一源文件，分享内容已变化请重新选择")
                if repair_info:
                    expected = sorted((str(f["source_id"]), f["source_name"], f["source_size"])
                                      for f in repair_info["files"])
                    actual = sorted((str(f.get("id")), f.get("name"), f.get("size"))
                                    for f in manifest.get("files") or [])
                    if actual != expected:
                        raise NeedsManual("原分享源文件 ID、名称或大小已变，不能自动选择另一版本补转")
            except AlreadyStored as exc:
                version = ctx.ns("share_selection").get("path")
                detail = (f"；本次选择的来源文件夹是「{version}」，但去重按已保存的作品/季集判断，"
                          "不代表已有文件与此版本的 HDR 格式完全相同；不会自动洗版"
                          if version else "")
                self._skip_duplicate(
                    ctx, f"{exc}；本次未复制任何文件{detail}。"
                    "如认为原有文件不正确，请先核实已入库记录，切勿直接重复转存")
                return
            except ShareUnavailable as exc:
                # 读不到分享就无法按清单去重；消息写明的集都已入库时，这条只是重复消息，不算失败
                declared = ctx.episode_pairs()
                stored = {tuple(pair) for pair in ns.get("stored_episodes") or []}
                if (self._episodic(ctx) and declared and stored.issuperset(declared)
                        and not ctx.ns("share_selection").get("folder_id")
                        and not re.search(r"第\s*\d{1,4}\s*期", ctx.raw.text or "")):
                    self._skip_duplicate(
                        ctx, f"分享当前不可用（{exc}），仅根据相同作品的已保存季集记录"
                             f"判断 {pairs_label(declared)} 均已入库；无法核验这条分享的具体版本，"
                             "未发送任何复制请求")
                    return
                await self._fail(ctx, f"分享不可用，无法转存：{exc}", retry_from=TaskState.QUEUED, auto_retry=False)
                return
            except NeedsManual as exc:
                # 确定性校验失败：重试不会改变结果，不自动重试，修正后由人工重试。
                await self._fail(ctx, f"转存前校验未通过，需人工处理：{exc}", retry_from=TaskState.QUEUED,
                                 auto_retry=False)
                return
            except StorageBusy:
                raise
            except Exception as exc:
                await self._fail(ctx, f"转存准备失败：{exc}", retry_from=TaskState.QUEUED)
                return
            finally:
                ns.pop("stored_episodes", None)
                ns.pop("stored_variety_parts", None)
                ns.pop("blocked_episodes", None)
            self._adopt_manifest(ctx, manifest)
            ns["manifest"] = manifest
            ns["phase"] = "ready"
            ns["content_keys"] = self._content_keys(storage.name, ctx)
            self.store.save_task(ctx)
            if not self.store.claim_resource(ctx, key, content_keys=ns["content_keys"]):
                # 释放全部占位再排队，避免两个任务各持一集、互相等待。
                self.store.release_resource(ctx.task_id)
                ctx.state = TaskState.QUEUED
                ctx.log("分享中的部分集正由其他任务转存，稍后重新核对")
                self.store.save_task(ctx)
                return
        else:
            ctx.state = TaskState.SAVING
            # 占位键按当前格式重新生成（集数已按清单确定），升级前开始的任务与新任务互相可见
            if ns.get("manifest"):
                ns["content_keys"] = self._content_keys(storage.name, ctx)
            if not self.store.claim_resource(ctx, ns["resource_key"],
                                             content_keys=ns.get("content_keys") or ns.get("claim_keys")):
                ctx.state = TaskState.QUEUED
                self.store.save_task(ctx)
                return
            # 尚未发送：等待期间其他任务可能已入库同一分享或部分集，发送前重新核对。
            if ns["phase"] == "ready" and not await self._recheck_manifest(ctx, storage, provider_name):
                return

        auto_recheck = ns.pop("auto_recheck_run", False)  # 这一轮是 Worker 的后台自动复查
        sending = ns["phase"] == "ready"
        if sending and provider_name == "aliyun" and season_gaps.enabled(ctx):
            try:
                with self.scope(ctx):
                    present = await asyncio.to_thread(season_gaps.inventory, ctx, storage)
                season_gaps.check_copy(ctx, present)
            except Exception as exc:
                await self._fail(ctx, f"复制前目录核验未通过，未发送复制请求：{exc}",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if sending and repair_info:
            try:
                await self._recheck_repair(ctx, storage)
            except NeedsManual as exc:
                # The cloud may have been restored after the manifest was
                # prepared. Do not send any copy request from a stale decision.
                await self._fail(ctx, f"复制前再次核验不通过：{exc}",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if sending and forced_all:
            try:
                target = ctx.ns("library").get("direct_existing") or {}
                if (str(storage.client.drive_id) != target.get("drive_id")
                        or str(ctx.save_dir_cid) != str(target.get("id"))):
                    raise NeedsManual("阿里云盘资源库或目标目录 ID 不匹配")
                with self.scope(ctx):
                    path = await asyncio.to_thread(storage.dir_path, ctx.save_dir_cid)
                    attr = await asyncio.to_thread(storage.library().get_attr, ctx.save_dir_cid)
                if (path != target.get("path") or not attr.get("is_dir")
                        or str(attr.get("id")) != str(ctx.save_dir_cid)):
                    raise NeedsManual("目标 Season 目录被移动、更名或删除")
                incoming = sorted(
                    [{"id": str(x.get("id")), "name": x.get("name"),
                      "size": x.get("size"), "season": x.get("season"),
                      "episode": x.get("episode"),
                      "share_path": x.get("share_path") or ""}
                     for x in (ns.get("manifest") or {}).get("files") or []],
                    key=lambda x: (x["season"], x["episode"]))
                if incoming != forced_all["approved_files"]:
                    raise NeedsManual("已准备文件清单与人工批准的全部来源不一致")
            except Exception as exc:
                await self._fail(ctx, f"全部转存前目标或源文件核验失败，尚未发起复制：{exc}",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        if sending and forced_range:
            try:
                in_manifest = [(f["season"], f["episode"])
                               for f in (ns.get("manifest") or {}).get("files") or []]
                expected = [(forced_range["season"], ep)
                            for ep in forced_range.get("effective_episodes") or []]
                if not expected or sorted(in_manifest) != expected:
                    raise NeedsManual("待复制的实际文件清单与本次补集申请不一致")
                with self.scope(ctx):
                    inventory = await asyncio.to_thread(
                        repair.scan_exact_season_episodes, storage, ctx.save_dir_cid,
                        forced_range["season"], forced_range["effective_episodes"])
                target = ctx.ns("library").get("direct_existing") or {}
                parent_id = ctx.ns("task").get("recover_staged_from")
                if parent_id:
                    parent = self.store.get_task(parent_id)
                    # A recovery draft may have replaced the original (dead)
                    # share with a new one; origin_share_code still binds it
                    # to the parent task it was verified against.
                    origin_code = (forced_range.get("origin_share_code")
                                   or forced_range.get("share_code"))
                    if (not parent or parent.state != TaskState.NEED_MANUAL
                            or ctx.task_id not in (parent.ns("task").get("bulk_missing_children") or [])
                            or parent.parsed.share_code != origin_code
                            or ctx.parsed.share_code != forced_range.get("share_code")
                            or parent.parsed.season != ctx.parsed.season):
                        raise NeedsManual("原暂存任务已变化，停止补集")
                    with self.scope(ctx):
                        await asyncio.to_thread(season_gaps.verify_recovery, parent, storage,
                                                forced_range["effective_episodes"], target)
                if inventory["drive_id"] != target.get("drive_id"):
                    raise NeedsManual("补集过程中资源库已变化")
                with self.scope(ctx):
                    path = await asyncio.to_thread(storage.dir_path, ctx.save_dir_cid)
                if path != target.get("path"):
                    raise NeedsManual("目标 Season 文件夹路径在排队期间发生变化")
                if inventory["present"]:
                    raise NeedsManual("有缺集在排队期间已经出现：" +
                                      ", ".join(f"E{ep:03d}" for ep in inventory["present"]))
            except Exception as exc:
                await self._fail(ctx, f"复制前复核发现变化，未发送任何新复制请求：{exc}",
                                 retry_from=TaskState.QUEUED, auto_retry=False)
                return
        try:
            if sending:
                ns["phase"] = "receiving"
                self.store.save_task(ctx)  # 必须在远端写请求之前提交
                try:
                    with self.scope(ctx):
                        receipt = await storage.save(ctx)
                except (TransferRejected, StorageBusy):
                    raise
                except Exception as error:
                    ctx.log(f"转存请求没有确认结果（{type(error).__name__}），改为只读核验，不重发")
                    if isinstance(error, TransferUncertain) and error.response:
                        ctx.log(f"网盘对这次转存请求的回应：{error.response}")
                    with self.scope(ctx):
                        receipt = await storage.reconcile(ctx)
            elif ns["phase"] == "receiving" and ns.get("accept_partial") and hasattr(storage, "reconcile_partial"):
                with self.scope(ctx):
                    receipt = await storage.reconcile_partial(ctx)
                self._accept_partial(ctx, receipt)
            elif ns["phase"] == "receiving":
                with self.scope(ctx):
                    receipt = await storage.reconcile(ctx)
            else:
                raise TransferUncertain("转存检查点状态异常，需人工核验")
            if receipt.get("storage_verified") is not True or not receipt.get("landed"):
                raise TransferUncertain("转存回执未确认全部文件落地")
        except StorageBusy:
            if sending:
                ns["phase"] = "ready"  # save() 抛 StorageBusy 表示转存请求没有发出，回到发送前
            raise
        except TransferRejected as rejected:
            await self._transfer_rejected(ctx, storage, rejected)
            return
        except Exception as exc:
            ctx.state = TaskState.NEED_MANUAL
            # 只到了一部分（到的都对得上）：记下进度，管理台可选「按已到的文件继续」
            partial = getattr(exc, "partial", None)
            if partial:
                ns["partial"] = partial
            else:
                ns.pop("partial", None)
            ctx.log(f"转存结果待核验，不自动重发：{exc}")
            if not self.auto_rechecks(ctx):
                await self.notify_uncertain(ctx)
            elif auto_recheck:
                log.info("任务 %s 自动复查仍未核验通过：%s", ctx.task_id, exc)
            else:
                # 115 落地慢时多数几分钟内就能复查通过，这期间不提醒；24 小时仍未通过时 Worker 再通知
                log.info("任务 %s《%s》转存待核验，后台自动复查，24 小时内仍未通过再通知：%s",
                         ctx.task_id, ctx.parsed.title or "未识别片名", exc)
            self.store.save_task(ctx, error=str(exc))
            return  # 保留资源占位，防止另一条消息绕过核验再次转存

        ctx.result = receipt
        ns["landed"] = receipt["landed"]
        ns["phase"] = "stored"
        ctx.state = TaskState.STORED
        ctx.ns("task")["retry_from"] = TaskState.STORED.value
        ctx.log("全部转存文件已核验，回执持久化后进入整理")
        self.store.finish_transfer(ctx)
        await self._organize(ctx)

    def _accept_partial(self, ctx: PipelineContext, receipt: dict) -> None:
        """按已到的文件继续：清单只留到了的文件，集数、去重身份随之缩小，没到的集不记为已入库。"""
        ns = ctx.ns("storage")
        missing = receipt.get("missing") or []
        ns.pop("accept_partial", None)
        ns.pop("partial", None)
        if not missing:
            return
        manifest = ns["manifest"]
        arrived = {x["name"] for x in receipt["landed"]}
        manifest["missing"] = missing
        manifest["files"] = [f for f in manifest["files"] if f["name"] in arrived]
        if manifest.get("episodes"):
            pairs = sorted({(f.get("season"), f["episode"]) for f in manifest["files"] if type(f.get("episode")) is int})
            seasons = {season for season, _ in pairs}
            manifest["episodes"] = sorted({ep for _, ep in pairs})
            manifest["season"] = seasons.pop() if len(seasons) == 1 else None
            if manifest.get("pairs") and manifest["season"] is None:
                manifest["pairs"] = [list(pair) for pair in pairs]  # 仍跨多季
            elif manifest.pop("pairs", None) is not None:
                ns.get("identity", {}).pop("pairs", None)  # 只剩一季：按季与集数记录
            self._adopt_manifest(ctx, manifest)
        ctx.log(f"按已到的 {len(arrived)} 个文件继续；没到的 {len(missing)} 个不转存、不记为已入库："
                f"{'、'.join(missing[:3])}{' 等' if len(missing) > 3 else ''}")

    def defer(self, ctx: PipelineContext, busy: StorageBusy) -> None:
        """网盘暂时拒绝一切请求（如 115 风控冷却），这次请求没有发出：回到所在阶段，到点后 Worker 再领取。

        不算失败、不消耗自动重试次数、不发提醒。转存还没发出时放开资源占位，让其他任务也能排队。
        """
        ns = ctx.ns("storage")
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING) or ns.get("phase") == "stored":
            ctx.state = TaskState.STORED
        elif ctx.state in (TaskState.RECEIVED, TaskState.PARSED):
            ctx.state = TaskState.RECEIVED
        else:
            ctx.state = TaskState.QUEUED
            if ns.get("phase") == "preparing":
                for key in ("phase", "identity"):
                    ns.pop(key, None)
                self.store.release_resource(ctx.task_id)
        resume = time.strftime("%H:%M", time.localtime(busy.until))
        ctx.log(f"{busy}，{resume} 后自动继续")
        self.store.defer_task(ctx, until=busy.until)

    async def _abandon(self, ctx: PipelineContext, storage) -> None:
        """放弃这次转存：删除暂存目录（进回收站）并读回确认，然后忽略任务、释放占位。"""
        ns = ctx.ns("storage")
        if not hasattr(storage, "abandon"):
            ctx.state = TaskState.NEED_MANUAL
            ns.pop("abandon", None)
            ctx.log(f"存储 {storage.name} 不支持放弃转存，请到网盘里手动删除暂存目录")
            self.store.save_task(ctx, error="存储不支持放弃转存")
            return
        try:
            with self.scope(ctx):
                await storage.abandon(ctx)
        except StorageBusy:
            raise  # 网盘暂时推迟了删除（风控冷却、上一个操作还没执行完）：Worker 到点再执行这次放弃
        except Exception as exc:  # noqa: BLE001 - 删除结果不明：保留决定，再点一次会先读回再删
            ctx.state = TaskState.NEED_MANUAL
            ctx.log(f"删除暂存目录没有完成：{exc}")
            self.store.save_task(ctx, error=f"删除暂存目录没有完成：{exc}")
            return
        for key in ("abandon", "partial", "accept_partial", "auto_recheck"):
            ns.pop(key, None)
        ns["phase"] = "abandoned"
        ctx.state = TaskState.SKIPPED
        ctx.log("已放弃这次转存：暂存目录连同已到的文件移进回收站，不再处理")
        self.store.save_task(ctx)
        self.store.release_resource(ctx.task_id)

    async def _organize(self, ctx: PipelineContext) -> None:
        cid = ctx.save_dir_cid
        async with self._organize_locks.setdefault(cid, asyncio.Lock()):
            if ctx.ns("storage").get("phase") == "stored":
                ctx.state = TaskState.STORED
                self.store.finish_transfer(ctx)
            ctx.state = TaskState.ORGANIZING
            ctx.result = dict(ctx.result or {})
            ctx.result["verified"] = True
            self.store.save_task(ctx)
            ok = await self.run_hooks("after_save", ctx)
            verified = ok and ctx.result.get("verified") is True
            ctx.state = TaskState.DONE if verified else TaskState.NEED_MANUAL
            partial = ctx.ns("organize").get("partial_completed") or {}
            if partial and not verified:
                ctx.log(f"本次仅完成 E{partial['episode']:03d} 的整理；"
                        f"其余 {partial['remaining']} 个文件仍保留暂存，后续可单独处理")
            else:
                ctx.log("整理完成且已读回核验" if verified else "转存已完成，整理需人工处理")
            await self.notify_all(ctx, "saved" if verified else "organize_failed", persist=False)
            await self.emit("on_saved" if verified else "on_failed", ctx, persist=False)
            self.store.save_task(ctx)

    @staticmethod
    def auto_rechecks(ctx: PipelineContext) -> bool:
        """转存结果待核验的任务是否由 Worker 后台自动复查（已发出转存、有清单、还没放弃复查）。"""
        ns = ctx.ns("storage")
        return (ns.get("phase") == "receiving" and bool(ns.get("manifest"))
                and not (ns.get("auto_recheck") or {}).get("gave_up"))

    async def notify_uncertain(self, ctx: PipelineContext) -> None:
        """提醒转存结果待人工核验（通知渠道与 on_failed 事件）；由调用方保存任务。"""
        await self.notify_all(ctx, "transfer_uncertain", persist=False)
        await self.emit("on_failed", ctx, persist=False)

    @staticmethod
    def _episodic(ctx: PipelineContext) -> bool:
        p = ctx.parsed
        return bool(p.title) and (p.media_type in ("tv", "anime") or bool(p.episodes))

    @staticmethod
    def _content_keys(storage_name: str, ctx: PipelineContext) -> list[str]:
        title = ctx.parsed.title
        cid = str(ctx.ns("storage").get("dedup_cid") or ctx.save_dir_cid)
        if storage_name == "aliyun":
            match = re.match(r"resource_([a-f0-9]{64})_", cid)
            scope = "resource_" + match.group(1) if match else cid
        else:
            scope = "account"  # all directories of the same 115 account
        work = works.of(ctx.parsed, ctx.meta.get("tmdb"))
        tmdb_id = work.get("tmdb")
        claims = []
        for season, ep in ctx.episode_pairs():
            if not title:
                continue
            claims.append(f"{storage_name}:{scope}:episode:{works.claim_key(title, season, ep)}")
            # Concurrent posts may use Chinese/English aliases with different
            # filenames and hashes. Lock both on authoritative TMDB+season+ep.
            if tmdb_id:
                claims.append(f"{storage_name}:{scope}:episode:{tmdb_id}|S{season or 1:02d}|E{ep:02d}")
        return claims

    @staticmethod
    def _adopt_manifest(ctx: PipelineContext, manifest: dict) -> None:
        """分享清单是集数的事实来源；记录与消息提示的差异，去重身份随之更新。

        跨多季时识别结果的季记为 None、集为各季集号的并集；按季区分的（季, 集）以清单的 pairs 为准。
        """
        if not manifest.get("episodes"):
            return
        p = ctx.parsed
        if manifest.get("season") is None and manifest.get("pairs"):
            ctx.log(f"分享跨多季（{pairs_label(manifest['pairs'])}），按季分别转存与整理")
        elif p.episodes and sorted(p.episodes) != manifest["episodes"]:
            ctx.log(f"集数以分享文件为准：消息提示 {p.episodes} → 本次转存 {manifest['episodes']}")
        p.episodes = list(manifest["episodes"])
        p.season = manifest["season"]
        if p.media_type is None:
            p.media_type = "tv"
        identity = ctx.ns("storage").get("identity")
        if identity is not None:
            identity.update(episodes=list(p.episodes), season=p.season)
            if manifest.get("pairs"):
                identity["pairs"] = [list(pair) for pair in manifest["pairs"]]
            if manifest.get("variety_parts"):
                identity["variety_parts"] = [dict(row) for row in manifest["variety_parts"]]
        # The chosen target folder was bound to the episodes declared before
        # the real share listing expanded this batch. Keep that binding in
        # step with the authoritative manifest; otherwise a later organize-only
        # retry rejects its own folder as a changed work/season identity.
        existing = ctx.ns("library").get("direct_existing")
        if (isinstance(existing, dict) and manifest.get("pairs")
                and existing.get("title") == p.title
                and existing.get("media_type") in (None, p.media_type)
                and existing.get("share_code") in (None, ctx.parsed.share_code)
                and existing.get("pairs") is not None):
            existing["pairs"] = [list(pair) for pair in manifest["pairs"]]
            existing["season"] = p.season

    async def _recheck_repair(self, ctx: PipelineContext, storage) -> None:
        """Fail closed if any old file came back before a repair cloud write."""
        info = ctx.ns("task").get("repair") or {}
        parent = self.store.get_task(info.get("source_task_id", ""))
        if not parent or parent.state != TaskState.DONE:
            raise NeedsManual("原成功任务已变化")
        completed = [self.store.get_task(cid) for cid in
                     parent.ns("task").get("repair_children", [])
                     if cid != ctx.task_id]
        try:
            report = await asyncio.to_thread(
                repair.check_saved_files, parent, storage,
                [child for child in completed if child is not None])
        except Exception as exc:
            raise NeedsManual(f"原文件实时核验失败：{exc}") from exc
        if report["drive_id"] != info.get("drive_id") or report["uncertain"]:
            raise NeedsManual("云盘资源库或文件状态无法确认")
        missing = {row["old_id"] for row in report["missing"]}
        expected = {row["old_id"] for row in info["files"]}
        if not expected or not expected.issubset(missing):
            raise NeedsManual("待补文件已经恢复或移动；禁止重复复制，请重新检查成功任务")

    async def _recheck_manifest(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        ns = ctx.ns("storage")
        manifest = ns["manifest"]
        # A manually confirmed repair only allows already-verified-missing
        # cloud file IDs. The normal immutable DONE ledger must not veto those
        # exact files; the separate live-ID check runs immediately before copy.
        if (ctx.ns("task").get("repair") or ctx.ns("task").get("force_single_copy")
                or ctx.ns("task").get("force_missing_range")
                or ctx.ns("task").get("force_copy_all")):
            # Forced single-file jobs already validate the exact immutable
            # source ID against the prepared manifest and preserve content claims.
            return True
        dedup_cid = ns.get("dedup_cid") or ctx.save_dir_cid
        reason = None
        if not manifest.get("episodes") and self.store.saved_share(
                ctx.parsed.share_code, dedup_cid, provider_name):
            reason = "分享已转存到该目录"
        elif manifest.get("variety_parts") and ctx.parsed.title:
            # Verified editions are tracked independently: E03 上 does not
            # suppress E03 下, 加更 or 纯享 while waiting for a transfer slot.
            work = ns.get("identity", {}).get("work") or works.of(ctx.parsed, ctx.meta.get("tmdb"))
            drive = str(storage.client.drive_id) if provider_name == "aliyun" else None
            stored_parts = {tuple(row) for row in self.store.stored_variety_parts_in_drive(
                work, provider_name, drive)}
            remaining = [file for file in manifest["files"]
                         if (file["season"], file["episode"], file["variant"]) not in stored_parts]
            if not remaining:
                reason = "这些综艺期数的上/下/加更/纯享均已有核验的文件"
            elif len(remaining) < len(manifest["files"]):
                manifest["files"] = remaining
                manifest["variety_parts"] = [
                    {"season": file["season"], "episode": file["episode"], "variant": file["variant"]}
                    for file in remaining]
                manifest["pairs"] = [list(pair) for pair in sorted(
                    {(file["season"], file["episode"]) for file in remaining})]
                manifest["season"], manifest["episodes"] = summarize_pairs(manifest["pairs"])
                self._adopt_manifest(ctx, manifest)
                ctx.log("同一期的已保存版本已逐文件跳过，保留新出现的综艺分段与加更")
                self.store.save_task(ctx)
        elif manifest.get("episodes") and ctx.parsed.title:
            work = ns.get("identity", {}).get("work") or works.of(ctx.parsed, ctx.meta.get("tmdb"))
            stored = {tuple(pair) for pair in self.store.stored_episode_pairs(work, dedup_cid, provider_name)}
            drive = str(storage.client.drive_id) if provider_name == "aliyun" else None
            stored.update(tuple(pair) for pair in self.store.stored_episode_pairs_in_drive(
                work, provider_name, drive))
            remaining = [f for f in manifest["files"] if (f.get("season"), f.get("episode")) not in stored]
            if not remaining:
                reason = "分享内的集数均已由其他任务入库"
            elif len(remaining) < len(manifest["files"]):
                manifest["files"] = remaining
                manifest["pairs"] = [[f["season"], f["episode"]] for f in remaining]
                manifest["season"], manifest["episodes"] = summarize_pairs(manifest["pairs"])
                self._adopt_manifest(ctx, manifest)
                ctx.log("部分集已由其他任务入库，本次只转存 "
                        + (str(manifest["episodes"]) if manifest["season"] is not None else pairs_label(manifest["pairs"])))
                self.store.save_task(ctx)
        if reason is None:
            return True
        ctx.state = TaskState.SKIPPED
        ctx.log(f"执行前去重命中：{reason}")
        if hasattr(storage, "discard"):
            try:
                with self.scope(ctx):
                    await storage.discard(ctx)
            except Exception as exc:  # noqa: BLE001 - 空暂存目录残留不影响去重结果
                log.warning("清理未使用的暂存目录失败：%s", exc)
        self.store.save_task(ctx)
        return False

    async def _transfer_rejected(self, ctx: PipelineContext, storage, exc: TransferRejected) -> None:
        """115 明确拒绝且暂存目录为空：没有发生转存。分享已不可用时清掉暂存目录、不再重试；
        其他原因（如请求过于频繁）回到发送前，退避后重新发送。"""
        ns = ctx.ns("storage")
        if not exc.permanent:
            ns["phase"] = "ready"
            cloud = "115" if storage.name == "p115" else getattr(storage, "ui_label", storage.name)
            await self._fail(ctx, f"{cloud} 拒绝转存：{exc}，稍后重试", retry_from=TaskState.QUEUED)
            return
        if hasattr(storage, "discard"):
            try:
                with self.scope(ctx):
                    await storage.discard(ctx)
            except Exception as error:  # noqa: BLE001 - 空暂存目录残留不影响结果
                log.warning("清理未使用的暂存目录失败：%s", error)
        for key in ("manifest", "phase", "identity", "content_keys"):
            ns.pop(key, None)
        await self._fail(ctx, f"分享不可用，无法转存：{exc}", retry_from=TaskState.QUEUED, auto_retry=False)

    async def _fail(self, ctx: PipelineContext, message: str, *, retry_from: TaskState,
                    auto_retry: bool = True) -> None:
        ctx.state = TaskState.FAILED
        task = ctx.ns("task")
        task["retry_from"] = retry_from.value
        if auto_retry:
            task.pop("no_auto_retry", None)
        else:
            task["no_auto_retry"] = True
        ctx.log(message)
        await self.emit("on_failed", ctx, persist=False)
        await self.notify_all(ctx, "failed", persist=False)
        self.store.save_task(ctx, error=message)

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    async def notify_all(self, ctx: PipelineContext, event: str, *, persist: bool = True) -> None:
        # 「Bot 通知」关闭时不推送审批卡片与入库通知（在管理台处理）；需要处理的提醒照常发送。
        if event in ("pending_approval", "saved") and not ctx.source_rule.get("bot_notify", True):
            return
        names = self.task_config(ctx).get("providers", {}).get("notify", ["console"])
        for name in names:
            self._stage("notify", event, name, ctx)
        if persist:
            self.store.save_task(ctx)

    def rule_for(self, source: str) -> dict[str, Any]:
        merged = copy.deepcopy(self.cfg.get("defaults", {}))
        merged["forward"] = copy.deepcopy(self.cfg.get("forward", {}))
        for rule in self.cfg.get("sources", []):
            if rule.get("bot", "").lower() == source.lower():
                return merge_config(merged, rule)
        return merged

    # ------------------------------------------------------------------ #
    # 审批超时清扫：待审批久未处理的兜底
    # ------------------------------------------------------------------ #
    async def sweep_approval_timeouts(self) -> int:
        """把超时未处理的 pending_approval 按策略处理，返回处理条数。

        approval.timeout_hours（默认 24）+ on_timeout：
        - skip：置 SKIPPED；
        - remind：reminder=digest（默认）合并成一条汇总通知，reminder=card 逐条重推确认卡片；
          每条最多提醒 max_reminders 次（0 表示不限），之后停止提醒但保留在待审批列表。
        """
        ap = self.cfg.get("approval", {}) or {}
        hours = float(ap.get("timeout_hours", 24))
        action = ap.get("on_timeout", "remind")
        style = ap.get("reminder", "digest")
        limit = int(ap.get("max_reminders", 3))
        now = time.time()
        deadline = now - hours * 3600
        handled, reminded, exhausted = 0, [], 0
        for r in self.store.list_by_state(TaskState.PENDING_APPROVAL, 500):
            if r["updated_at"] > deadline:
                continue
            ctx = self.store.get_task(r["task_id"])
            if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
                continue
            if action == "skip":
                if not self.store.set_state(ctx.task_id, TaskState.SKIPPED, expected=TaskState.PENDING_APPROVAL):
                    continue
                handled += 1
                continue
            count = ctx.ns("task").get("approval_reminders", 0)
            if limit and count >= limit:
                exhausted += 1
                continue
            ctx.log(f"审批超时（>{hours:g}h），第 {count + 1} 次提醒")
            ctx.ns("task")["approval_reminders"] = count + 1
            if style == "card":
                await self.notify_all(ctx, "pending_approval", persist=False)
            try:
                self.store.update_task_context(ctx, expected=TaskState.PENDING_APPROVAL)
            except ValueError:
                continue
            reminded.append((ctx, r["created_at"]))
            handled += 1
        if style == "digest" and reminded:
            self.store.stage_notice("approval_digest", self._approval_digest(reminded, exhausted, now),
                                    self.notify_targets(), event="digest", buttons=messages.PENDING_BUTTONS)
        return handled

    @staticmethod
    def _approval_digest(items: list, exhausted: int, now: float) -> str:
        # 追更会产生大量同名任务：按标题与来源合并，显示条数和最久等待天数。
        groups: dict[tuple[str, str], list[float]] = {}
        for ctx, created_at in items:
            title = (ctx.parsed.title if ctx.parsed else None) or ctx.raw.text[:20]
            groups.setdefault((title, ctx.raw.source), []).append(created_at)
        lines = [f"⏳ {len(items)} 条资源等待审批："]
        ordered = sorted(groups.items(), key=lambda item: min(item[1]))
        for (title, source), created in ordered[:15]:
            days = max(0, int((now - min(created)) // 86400))
            count = f" ×{len(created)}" if len(created) > 1 else ""
            lines.append(f"• {title}{count}（{source}，最久 {days} 天）")
        if len(ordered) > 15:
            lines.append(f"… 另有 {len(ordered) - 15} 部")
        if exhausted:
            lines.append(f"另有 {exhausted} 条已达提醒上限，不再提醒")
        lines.append("点下方按钮逐条查看，或一键全部批准、忽略。")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # 每日系统事件：日报、追更巡检等扩展订阅 on_daily
    # ------------------------------------------------------------------ #
    def hold_daily(self, seconds: float, now: float | None = None) -> None:
        """启动时调用：消息源补拉完、补拉的消息解析完之前不发日报，否则会少算停机期间的
        消息；最多推迟 seconds 秒，消息源迟迟连不上时照常发送。"""
        self.sources_ready = False
        self._daily_hold_until = (time.time() if now is None else now) + seconds

    def _daily_on_hold(self, now: float) -> bool:
        if self._daily_hold_until is None or now >= self._daily_hold_until:
            return False
        if self.sources_ready and not self.store.counts_by_state().get(TaskState.RECEIVED.value, 0):
            self._daily_hold_until = None  # 启动补拉已全部处理，之后不再检查
            return False
        return True

    async def emit_daily(self, now: float | None = None) -> bool:
        """到达 schedule.daily_hour 后每天发一次 on_daily；返回本次是否发出。"""
        now = time.time() if now is None else now
        local = time.localtime(now)
        today = time.strftime("%Y-%m-%d", local)
        hour = int(self.cfg.get("schedule", {}).get("daily_hour", 9))
        if local.tm_hour < hour or self.store.state_get("kernel", "daily_event") == today:
            return False
        if self._daily_on_hold(now):
            return False
        ctx = PipelineContext(raw=RawMessage(source="system", msg_id=f"daily-{today}", text=""),
                              task_id=f"daily-{today}")
        ctx.meta["system"] = {"event": "on_daily", "date": today,
                              "summary": self.store.summary_since(now - 86400)}
        self.stamp_config(ctx)
        await self.emit("on_daily", ctx, persist=False)
        self.store.stage_system_event(ctx)
        self.store.state_set("kernel", "daily_event", today)
        self.store.prune_llm_calls(now - 90 * 86400)  # AI 调用记录保留 90 天
        # 已投递的通知与事件保留 7 天（排查用），投递失败的保留 30 天
        self.store.prune_deliveries(done_before=now - 7 * 86400, failed_before=now - 30 * 86400)
        return True
