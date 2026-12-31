"""Safe show-folder reuse and Season-only organizing, without cloud writes."""
from __future__ import annotations

import unittest

from reelay.core import runtime
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage
from reelay.core.series_folders import (
    choose_existing_root, inspect_series_parent, seasonal_base, suspicious_siblings,
)
from reelay.plugins.organizer import Organizer
from tests.fakes import PipelineCase


class SeriesFamilyTests(unittest.TestCase):
    def test_only_explicit_season_aliases_are_strong(self):
        self.assertEqual(seasonal_base("仙逆 年番3"), "仙逆")
        self.assertEqual(seasonal_base("大主宰 年番2"), "大主宰")
        self.assertEqual(seasonal_base("仙逆 第三季"), "仙逆")
        self.assertEqual(seasonal_base("仙逆 Season 03"), "仙逆")
        self.assertIsNone(seasonal_base("凡人修仙传：慕兰之战"))
        self.assertIsNone(seasonal_base("沧元图3"))

    def test_exact_title_and_year_reuse_existing_id_without_making_new_folder(self):
        intended = "仙逆 (2023) [tmdbid=223911]"
        rows = [{"id": "show-1", "name": "仙逆 (2023)", "is_dir": True},
                {"id": "unrelated", "name": "凡人修仙传 (2020)", "is_dir": True}]
        found = choose_existing_root(intended, rows)
        self.assertEqual(found["root"]["id"], "show-1")
        self.assertEqual(found["suspicious"], [])
        self.assertIsNone(choose_existing_root(intended, [
            {"id": "show-1", "name": intended, "is_dir": True},
        ])["root"])

    def test_matching_tmdb_id_reuses_renamed_title(self):
        intended = "仙逆 (2023) [tmdbid=223911]"
        found = choose_existing_root(intended, [
            {"id": "same", "name": "旧标题 (2022) [tmdbid=223911]", "is_dir": True},
        ])
        self.assertEqual(found["root"]["id"], "same")

    def test_conflicting_ids_and_uncertain_arc_must_not_automerge(self):
        intended = "仙逆 (2023) [tmdbid=223911]"
        found = choose_existing_root(intended, [
            {"id": "different", "name": "仙逆 (2023) [tmdbid=999999]", "is_dir": True},
        ])
        self.assertIsNone(found["root"])
        self.assertIn("仙逆 (2023) [tmdbid=999999]", found["suspicious"])
        suspect = suspicious_siblings("凡人修仙传 (2020) [tmdbid=106449]", [
            "凡人修仙传：慕兰之战 (2026)", "光阴之外 (2025)",
        ])
        self.assertEqual(suspect, ["凡人修仙传：慕兰之战 (2026)"])
        self.assertIsNone(choose_existing_root("凡人修仙传 (2020) [tmdbid=106449]", [
            {"id": "arc", "name": suspect[0], "is_dir": True},
        ])["root"])

    def test_unknown_year_is_review_only_not_auto_reused(self):
        expected = "武动乾坤 (2026)"
        found = choose_existing_root(expected, [
            {"id": "legacy", "name": "武动乾坤", "is_dir": True},
        ])
        self.assertIsNone(found["root"])
        self.assertEqual(found["suspicious"], ["武动乾坤"])
        self.assertIsNone(choose_existing_root("吞噬星空", [
            {"id": "show", "name": "吞噬星空 (2020) [tmdbid=101172]", "is_dir": True},
        ])["root"])
        self.assertIsNone(choose_existing_root("吞噬星空 (2019)", [
            {"id": "show", "name": "吞噬星空 (2020) [tmdbid=101172]", "is_dir": True},
        ])["root"])

    def test_later_yearly_batch_reuses_unique_same_title_root(self):
        found = choose_existing_root("吞噬星空 (2026)", [
            {"id": "show", "name": "吞噬星空 (2020) [tmdbid=101172]", "is_dir": True},
            {"id": "compilation", "name": "吞噬星空 合集篇 (2023)", "is_dir": True},
            {"id": "other", "name": "凡人修仙传 (2020)", "is_dir": True},
        ])
        self.assertEqual(found["root"]["id"], "show")
        self.assertEqual(found["suspicious"], [])
        # Conflicting TMDB IDs and competing same-title roots stay manual.
        conflict = choose_existing_root("吞噬星空 (2026) [tmdbid=999999]", [
            {"id": "show", "name": "吞噬星空 (2020) [tmdbid=101172]", "is_dir": True},
        ])
        self.assertIsNone(conflict["root"])
        ambiguous = choose_existing_root("吞噬星空 (2026)", [
            {"id": "a", "name": "吞噬星空 (2020) [tmdbid=101172]", "is_dir": True},
            {"id": "b", "name": "吞噬星空 (2021) [tmdbid=101172]", "is_dir": True},
        ])
        self.assertIsNone(ambiguous["root"])
        self.assertEqual(len(ambiguous["suspicious"]), 2)

    def test_only_scans_immediate_named_media_category(self):
        class FS:
            def iterdir(self, parent):
                return {
                    "media": [{"id": "anime", "name": "国产动漫", "is_dir": True}],
                    "anime": [{"id": "series", "name": "仙逆 (2023)", "is_dir": True}],
                }.get(parent, [])
        class Storage:
            def library(self):
                return FS()
        found = inspect_series_parent(
            Storage(), "media", "国产动漫", "仙逆 (2023) [tmdbid=223911]")
        self.assertEqual(found["root"]["id"], "series")
        absent = inspect_series_parent(
            Storage(), "media", "欧美动漫", "仙逆 (2023) [tmdbid=223911]")
        self.assertIsNone(absent["root"])
        self.assertEqual(absent["suspicious"], [])


class SeriesOnlyPlanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        runtime.set_process_config({})

    async def test_existing_show_root_builds_only_season_subfolder(self):
        ctx = PipelineContext(RawMessage("@source", "season-only", "仙逆 年番3"))
        ctx.parsed = ParsedResource(
            is_media=True, title="仙逆", year=2023, media_type="anime",
            season=3, episodes=[21], raw_fields={"tmdbid": 223911},
        )
        ctx.save_dir_cid = "show-123"
        ctx.ns("storage")["landed"] = [{
            "id": "copy21", "name": "仙逆.S03E21.mp4", "size": 900000,
        }]
        ctx.ns("library")["direct_existing"] = {
            "id": "show-123", "path": "/动漫/国产动漫/仙逆 (2023) [tmdbid=223911]",
            "mode": "series", "provider": "aliyun",
        }
        await Organizer().prepare(ctx)
        plan = ctx.ns("organize")["plan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["target_dir"], "Season 03")
        self.assertIn("S03E21", plan[0]["target_name"])
        self.assertNotIn("仙逆 (2023)/仙逆", plan[0]["target_dir"])

    async def test_manual_later_batch_keeps_destination_after_subset_and_retry(self):
        from unittest.mock import Mock
        from reelay.core.contracts import TaskState
        from reelay.core.service.tasks import TaskOpsMixin

        ctx = PipelineContext(RawMessage("@source", "subset", "诛仙"))
        ctx.state = TaskState.FAILED
        eps = list(range(21, 27))
        ctx.parsed = ParsedResource(is_media=True, title="诛仙", year=2026,
                                    media_type="anime", season=4, episodes=eps)
        ctx.save_dir_cid = "show"
        manual = dict(id="show", drive_id="d", provider="aliyun", mode="series",
                      path="/动漫/诛仙 (2022) [tmdbid=206484]")
        ctx.ns("library").update(manual_destination=manual, direct_existing=dict(manual))
        ctx.ns("share_selection").update(file_id="old", folder_id="old")
        service = Mock()
        service._require_context.return_value = ctx
        TaskOpsMixin.set_episode_selection(service, "subset", eps)
        self.assertEqual(ctx.ns("share_selection"), {"only_episodes": eps})
        await TaskOpsMixin.retry(service, "subset")
        self.assertEqual(ctx.state, TaskState.QUEUED)
        self.assertEqual(ctx.ns("library")["direct_existing"], manual)
        ctx.ns("storage")["landed"] = [
            {"id": str(ep), "name": f"诛仙.S04E{ep}.mp4", "size": 900000} for ep in eps]
        await Organizer().prepare(ctx)
        plan = ctx.ns("organize")["plan"]
        self.assertEqual([p["target_dir"] for p in plan], ["Season 04"] * 6)

    async def test_auto_reused_later_yearly_batch_lands_in_existing_show_season(self):
        ctx = PipelineContext(RawMessage("@source", "yearly-255", "吞噬星空 第255集"))
        ctx.parsed = ParsedResource(
            is_media=True, title="吞噬星空", year=2026, media_type="anime",
            season=1, episodes=[255],
        )
        ctx.save_dir_cid = "show-2020"
        ctx.ns("storage")["landed"] = [{
            "id": "copy255", "name": "吞噬星空.S01E255.mp4", "size": 1607097481,
        }]
        ctx.ns("library")["direct_existing"] = {
            "id": "show-2020", "path": "/影视/动漫/Dad/国产动漫/吞噬星空 (2020) [tmdbid=101172]",
            "mode": "series", "provider": "aliyun", "auto_reused": True,
            "title": "吞噬星空", "media_type": "anime", "season": 1,
            "pairs": [[1, 255]], "share_code": "tqR2B6EToEr",
        }
        await Organizer().prepare(ctx)
        plan = ctx.ns("organize")["plan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["target_dir"], "Season 01")
        self.assertIn("S01E255", plan[0]["target_name"])
        self.assertNotIn("吞噬星空 (2026)", plan[0]["target_dir"])

    async def test_auto_reused_older_batch_year_is_still_rejected(self):
        ctx = PipelineContext(RawMessage("@source", "yearly-old", "吞噬星空 第255集"))
        ctx.parsed = ParsedResource(
            is_media=True, title="吞噬星空", year=2019, media_type="anime",
            season=1, episodes=[255],
        )
        ctx.save_dir_cid = "show-2020"
        ctx.ns("storage")["landed"] = [{
            "id": "copy255", "name": "吞噬星空.S01E255.mp4", "size": 1607097481,
        }]
        ctx.ns("library")["direct_existing"] = {
            "id": "show-2020", "path": "/影视/动漫/Dad/国产动漫/吞噬星空 (2020) [tmdbid=101172]",
            "mode": "series", "provider": "aliyun", "auto_reused": True,
            "title": "吞噬星空", "media_type": "anime", "season": 1,
            "pairs": [[1, 255]], "share_code": "tqR2B6EToEr",
        }
        with self.assertRaisesRegex(ValueError, "年份不一致"):
            await Organizer().prepare(ctx)

    async def test_wrong_show_folder_is_rejected_before_move(self):
        ctx = PipelineContext(RawMessage("@source", "wrong-root", "仙逆"))
        ctx.parsed = ParsedResource(
            is_media=True, title="仙逆", year=2023, media_type="tv",
            season=3, episodes=[21], raw_fields={"tmdbid": 223911},
        )
        ctx.save_dir_cid = "wrong-root"
        ctx.ns("storage")["landed"] = [
            {"id": "copy21", "name": "S03E21.mp4", "size": 900000},
        ]
        ctx.ns("library")["direct_existing"] = {
            "id": "wrong-root", "path": "/动漫/其他动画 (2023) [tmdbid=999]",
            "mode": "series", "provider": "aliyun",
        }
        with self.assertRaisesRegex(ValueError, "TMDB ID"):
            await Organizer().prepare(ctx)


class ExpandedShareBindingTests(PipelineCase):
    """Share-listing expansion must not invalidate the folder chosen for the batch."""

    PATH = "/影视/动漫/Dad/国产动漫/逆天邪神 (2023) [tmdbid=235643]/Season 01"

    def _ctx(self, *, auto_reused=True, pairs=None):
        from reelay.core.contracts import PipelineContext, ParsedResource, RawMessage
        ctx = PipelineContext(RawMessage("@source", "xintian-196", "逆天邪神 更新至40集"))
        ctx.parsed = ParsedResource(
            is_media=True, title="逆天邪神", year=2026, media_type="anime",
            season=1, episodes=[32, 33, 34, 37, 40], share_code="kr9SdUEBTHc",
            raw_fields={"share_provider": "aliyun"},
        )
        ctx.source_rule = {"storage": "aliyun", "save_to": "默认", "episodes_from": "share"}
        existing = {
            "id": "show-root", "drive_id": "d", "path": self.PATH, "title": "逆天邪神",
            "media_type": "anime", "season": 1,
            "pairs": pairs if pairs is not None else [[1, 40]],
            "share_code": "kr9SdUEBTHc", "provider": "aliyun", "mode": "series",
        }
        if auto_reused:
            existing["auto_reused"] = True
        ctx.ns("library")["direct_existing"] = existing
        return ctx

    def _resolve(self, ctx):
        from types import SimpleNamespace
        from unittest.mock import patch
        pipeline = self.pipeline({"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"}})
        storage = SimpleNamespace(
            client=SimpleNamespace(drive_id="d"),
            library=lambda: SimpleNamespace(get_attr=lambda fid: {"id": fid, "is_dir": True}),
            dir_path=lambda fid: self.PATH,
        )
        with patch.object(pipeline.reg, "get_provider", return_value=storage):
            pipeline._resolve_directory(ctx)
        return pipeline

    def test_auto_reused_folder_follows_share_expanded_pairs(self):
        ctx = self._ctx(auto_reused=True, pairs=[[1, 40]])
        self._resolve(ctx)
        self.assertEqual(ctx.save_dir_cid, "show-root")
        self.assertEqual(ctx.ns("library")["direct_existing"]["pairs"],
                         [[1, 32], [1, 33], [1, 34], [1, 37], [1, 40]])

    def test_manual_folder_stale_pairs_are_still_rejected(self):
        ctx = self._ctx(auto_reused=False, pairs=[[1, 40]])
        with self.assertRaisesRegex(ValueError, "身份发生变化"):
            self._resolve(ctx)

    def test_auto_reused_folder_with_unrelated_pairs_is_rejected(self):
        ctx = self._ctx(auto_reused=True, pairs=[[1, 39]])
        with self.assertRaisesRegex(ValueError, "身份发生变化"):
            self._resolve(ctx)

    def test_adopt_manifest_syncs_bound_folder_pairs(self):
        from reelay.core.contracts import PipelineContext, ParsedResource, RawMessage
        from reelay.core.pipeline import Pipeline
        ctx = PipelineContext(RawMessage("@source", "adopt", "逆天邪神 更新至40集"))
        ctx.parsed = ParsedResource(
            is_media=True, title="逆天邪神", media_type="anime", season=1,
            episodes=[40], share_code="kr9SdUEBTHc",
        )
        ctx.ns("library")["direct_existing"] = {
            "id": "show-root", "title": "逆天邪神", "media_type": "anime",
            "season": 1, "pairs": [[1, 40]], "share_code": "kr9SdUEBTHc",
            "auto_reused": True, "mode": "series",
        }
        Pipeline._adopt_manifest(ctx, {
            "season": 1, "episodes": [32, 33, 34, 37, 40],
            "pairs": [[1, 32], [1, 33], [1, 34], [1, 37], [1, 40]],
        })
        self.assertEqual(ctx.parsed.episodes, [32, 33, 34, 37, 40])
        self.assertEqual(ctx.ns("library")["direct_existing"]["pairs"],
                         [[1, 32], [1, 33], [1, 34], [1, 37], [1, 40]])


if __name__ == "__main__":
    unittest.main()
