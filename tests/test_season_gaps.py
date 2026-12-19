"""Local Aliyun inventory, selection, service and organizer regression tests."""
import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, Mock

from reelay.core import runtime, season_gaps
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.core.service.tasks import ConflictError, TaskOpsMixin
from reelay.plugins.organizer import Organizer
from reelay.providers.storage import ShareStorage


class GapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = c = PipelineContext(RawMessage("@source", "gaps", "诛仙 更新至26集"))
        c.parsed = ParsedResource(is_media=True, media_type="anime", title="诛仙",
                                  year=2022, season=4, episodes=list(range(21, 27)),
                                  resolution="2160p", share_code="source")
        c.state = TaskState.NEED_MANUAL
        c.source_rule = {"storage": "aliyun", "episodes_from": "message"}
        self.files = [{"id": f"src-{i}", "name": f"{i:02} 4K.mp4", "season": 4,
                       "episode": i, "size": 10000000+i} for i in range(1, 27) if i != 17]
        landed = [dict(f, id=f"copy-{f['episode']}", parent_id="stage") for f in self.files]
        c.ns("storage").update(provider="aliyun", phase="stored", landed=landed,
                               manifest=dict(files=self.files, drive_id="d", staging_cid="stage"))
        c.result = {"storage_verified": True, "verified": True}
        rows = self.rows = {f["id"]: dict(f) for f in landed}
        rows["season"] = dict(id="season", is_dir=True, name="Season 04", parent_id="show")
        rows["stage"] = dict(id="stage", name=".reelay-test", is_dir=True, parent_id="root")
        rows["show"] = dict(id="show", is_dir=True, name="诛仙 (2022)", parent_id="root")
        for ep in range(1, 21):
            if ep != 17:
                rows[str(ep)] = dict(id=str(ep), name=f"诛仙 - S04E{ep:02} - 2160p.mp4",
                                     is_dir=False, parent_id="season")
        self.storage = storage = Mock()
        storage.client.drive_id = "d"
        storage.dir_path.side_effect = lambda cid: "/诛仙 (2022)" + ("/Season 04" if cid == "season" else "")
        self.drive = drive = storage.library.return_value
        drive.get_attr.side_effect = lambda fid: dict(rows[fid])
        drive.iterdir.side_effect = lambda cid: [dict(f) for f in rows.values() if f["parent_id"] == cid]
        drive.rename.side_effect = lambda fid, name: rows[fid].update(name=name)
        drive.move.side_effect = lambda fid, parent: rows[fid].update(parent_id=parent)
        self.ops = ops = TaskOpsMixin.__new__(TaskOpsMixin)
        ops.pipeline = MagicMock()
        ops.pipeline.scope.side_effect = lambda ctx: nullcontext()
        ops.pipeline.reg.get_provider.return_value = storage
        ops._require_context = Mock(return_value=c)
        ops._update = Mock()
        ops.get_task = Mock(return_value={})
        self.choose()

    def choose(self, folder="season", mode="exact"):
        self.ops.select_task_destination("task", folder_id=folder, drive_id="d", mode=mode)

    async def test_staged_pack_moves_six_and_never_recopies(self):
        c = self.ctx
        report = c.ns("library")["season_scan"]
        self.assertEqual(report["missing"], [17, 21, 22, 23, 24, 25, 26])
        self.assertEqual(report["unavailable"], [17])
        await self.ops.requeue_organize("task")
        self.assertEqual(c.ns("task")["action"], "organize_only")
        services = MagicMock()
        services.storage.return_value = self.storage
        services.state.return_value.get.return_value = None
        with runtime.scope({}, services):
            await Organizer().run(c)
        self.assertNotIn("error", c.ns("organize"))
        self.assertEqual(c.ns("organize")["gap_result"]["skipped"], 19)
        self.assertFalse(c.result["verified"])
        self.assertEqual(self.drive.move.call_count, 6)
        self.assertEqual(len(c.ns("storage")["landed"]), 25)
        for i in range(21, 27):
            self.assertEqual(self.rows[f"copy-{i}"]["parent_id"], "season")
            self.assertIn(f"S04E{i}", self.rows[f"copy-{i}"]["name"])
        c.state = TaskState.NEED_MANUAL
        with self.assertRaisesRegex(ConflictError, "没有可补"):
            self.ops.apply_task_destination("task")
        self.storage.prepare.assert_not_called()
        self.storage.save.assert_not_called()
        self.drive.delete.assert_not_called()

    def test_new_source_filters_before_copy_and_respects_explicit_subset(self):
        c = self.ctx
        c.meta["storage"] = {}
        present = season_gaps.inventory(c, self.storage)
        c.ns("storage")["stored_episodes"] = [[4, ep] for ep in present]
        listing = self.files + [dict(id="src17", name="17 4K.mp4", size=234234)]
        selection = ShareStorage._select(c, listing)
        self.assertEqual(selection["episodes"], [17, 21, 22, 23, 24, 25, 26])
        c.save_dir_cid = "season"
        c.ns("storage")["manifest"] = dict(selection, drive_id="d")
        season_gaps.check_copy(c, present)
        with self.assertRaises(ValueError):
            season_gaps.check_copy(c, present | {21})
        c.ns("share_selection")["only_episodes"] = [21, 22]
        self.assertEqual(ShareStorage._select(c, listing)["episodes"], [21, 22])

    def test_series_root_and_rescan(self):
        self.choose("show", "series")
        self.rows["new"] = dict(name="S04E21.mp4", parent_id="season")
        self.ops.apply_task_destination("task")
        self.assertEqual(self.ctx.ns("organize")["gap_batch"]["episodes"], [22, 23, 24, 25, 26])

    def test_reject_ambiguous_and_changed_targets(self):
        self.files.append(dict(self.files[-1]))
        with self.assertRaises(ConflictError):
            self.ops.apply_task_destination("task")
        self.rows["bad"] = dict(name="S03E01.mp4", parent_id="season")
        with self.assertRaises(ConflictError):
            self.choose()
        self.drive.move.assert_not_called()

    async def organize_gaps(self):
        self.ctx.state = TaskState.NEED_MANUAL
        await self.ops.requeue_organize("task")
        services = MagicMock()
        services.storage.return_value = self.storage
        services.state.return_value.get.return_value = None
        with runtime.scope({}, services):
            await Organizer().run(self.ctx)
        self.storage.save.assert_not_called()
        self.drive.delete.assert_not_called()
        return self.ctx.ns("organize")

    async def test_seven_gaps_with_point_lookup_404(self):
        from reelay.providers.aliyun import AliyunAPIError
        # The share skips E20, which is already filed. E17 is present in staging.
        self.ctx.parsed.episodes = [17, *range(21, 27)]
        source = next(f for f in self.files if f["episode"] == 20)
        source.update(episode=17, name="17 4K.mp4", id="src-17")
        copy = next(f for f in self.ctx.ns("storage")["landed"] if f["episode"] == 20)
        copy.update(source, id="0017")
        del self.rows["copy-20"]
        self.rows["0017"] = dict(copy)

        def lookup(fid):
            if fid == "0017":
                raise AliyunAPIError(404, "NotFound.File")
            return dict(self.rows[fid])

        self.drive.get_attr.side_effect = lookup
        self.ctx.ns("organize")["error"] = str(AliyunAPIError(404, "NotFound.File"))
        self.choose()
        self.assertNotIn("error", self.ctx.ns("organize"))
        org = await self.organize_gaps()
        self.assertEqual(org["gap_result"]["episodes"], [17, *range(21, 27)])
        self.assertEqual(self.drive.move.call_count, 7)
        self.assertEqual(self.rows["0017"]["parent_id"], "season")
        self.assertEqual(len(self.drive.iterdir("stage")), 18)

    async def test_disappeared_after_scan_never_substitute_same_name(self):
        from reelay.providers.aliyun import AliyunAPIError
        self.rows["other"] = dict(self.rows.pop("copy-21"), id="other")
        def lookup(fid):
            if fid == "copy-21":
                raise AliyunAPIError(404, "NotFound.File")
            return dict(self.rows[fid])
        self.drive.get_attr.side_effect = lookup
        org = await self.organize_gaps()
        self.assertEqual(org["gap_result"]["unavailable"], [17, 21])
        self.assertEqual(self.rows["other"]["parent_id"], "stage")
        self.assertEqual(self.ctx.ns("library")["season_scan"]["absent"], [])
        self.assertEqual(self.drive.move.call_count, 5)

    def test_stage_folder_not_found(self):
        from reelay.providers.aliyun import AliyunAPIError
        listing = self.drive.iterdir.side_effect

        def folders(cid):
            if cid == "stage":
                raise AliyunAPIError(404, "NotFound.File")
            return listing(cid)

        self.drive.iterdir.side_effect = folders
        self.choose()
        scan = self.ctx.ns("library")["season_scan"]
        self.assertTrue(scan["stage_offline"])
        self.assertEqual(scan["staged"], list(range(21, 27)))
        self.drive.move.assert_not_called()

    async def test_resume_after_partial_move_and_rename(self):
        from reelay.providers.aliyun import AliyunAPIError
        move = self.drive.move.side_effect

        def interrupted(fid, parent):
            if fid == "copy-22":
                raise AliyunAPIError(404, "NotFound.File")
            move(fid, parent)

        self.drive.move.side_effect = interrupted
        org = await self.organize_gaps()
        self.assertIn("第 22 集移动", org["error"])
        self.assertEqual(self.drive.move.call_count, 2)
        self.assertEqual(self.rows["copy-21"]["parent_id"], "season")
        self.assertEqual(self.rows["copy-22"]["parent_id"], "stage")
        self.ctx.state = TaskState.NEED_MANUAL
        self.drive.move.side_effect = move
        self.choose()
        org = await self.organize_gaps()
        self.assertEqual(org["gap_result"]["episodes"], list(range(22, 27)))
        self.assertEqual(self.drive.rename.call_count, 6)

    def test_target_parent_404_still_blocks(self):
        from reelay.providers.aliyun import AliyunAPIError
        self.drive.iterdir.side_effect = AliyunAPIError(404, "NotFound.ParentFileId")
        with self.assertRaisesRegex(ConflictError, "目标目录不存在"):
            self.choose()
        self.drive.move.assert_not_called()

    async def test_stage_parent_404_original_ids_remain(self):
        from reelay.providers.aliyun import AliyunAPIError
        listing = self.drive.iterdir.side_effect
        def folders(cid):
            if cid == "stage":
                raise AliyunAPIError(404, "NotFound.ParentFileId")
            return listing(cid)
        self.drive.iterdir.side_effect = folders
        self.rows["copy-22"]["parent_id"] = "elsewhere"
        self.choose()
        scan = self.ctx.ns("library")["season_scan"]
        self.assertEqual(scan["elsewhere"], [22])
        self.assertEqual(scan["absent"], [])
        org = await self.organize_gaps()
        self.assertEqual(org["gap_result"]["episodes"], [21, 23, 24, 25, 26])

    async def test_rename_404_does_not_block_other_episodes(self):
        from reelay.providers.aliyun import AliyunAPIError
        rename = self.drive.rename.side_effect
        def fail_one(fid, name):
            if fid == "copy-21":
                raise AliyunAPIError(404, "NotFound.File")
            rename(fid, name)
        self.drive.rename.side_effect = fail_one
        org = await self.organize_gaps()
        self.assertEqual(org["gap_result"]["rename_failed"], [21])
        self.assertEqual(org["gap_result"]["episodes"], [22, 23, 24, 25, 26])
        self.assertEqual(self.drive.move.call_count, 5)
        self.assertEqual(self.rows["copy-21"]["parent_id"], "stage")
        self.assertFalse(self.ctx.result["verified"])
        self.assertEqual(season_gaps.card(self.ctx)["completed"], list(range(22, 27)))

    async def test_rename_404_after_success_reconciles_once(self):
        from reelay.providers.aliyun import AliyunAPIError
        rename = self.drive.rename.side_effect
        def lost_response(fid, name):
            rename(fid, name)
            raise AliyunAPIError(404, "NotFound.File")
        self.drive.rename.side_effect = lost_response
        org = await self.organize_gaps()
        self.assertEqual(org["gap_result"]["episodes"], list(range(21, 27)))
        self.assertEqual(self.drive.rename.call_count, 6)
        self.assertEqual(self.drive.move.call_count, 6)

    def test_offline_parent_and_failed_rename_allow_only_manual_recovery(self):
        from reelay.providers.aliyun import AliyunAPIError
        listing = self.drive.iterdir.side_effect
        def folders(cid):
            if cid == "stage":
                raise AliyunAPIError(404, "NotFound.ParentFileId")
            return listing(cid)
        self.drive.iterdir.side_effect = folders
        self.ctx.ns("organize")["error"] = "第 21 集改名失败，阿里云盘返回 NotFound.File（HTTP 404）"
        self.choose()
        card = season_gaps.card(self.ctx)
        self.assertEqual(card["staged"], [])
        self.assertEqual(card["recoverable"], list(range(21, 27)))
        target = self.ctx.ns("library")["manual_destination"]
        season_gaps.verify_recovery(self.ctx, self.storage, [21, 22], target)
        self.drive.iterdir.side_effect = listing
        with self.assertRaises(ValueError):
            season_gaps.verify_recovery(self.ctx, self.storage, [21, 22], target)
        self.drive.rename.assert_not_called()
        self.storage.save.assert_not_called()

    def test_recycled_file_is_never_organized(self):
        self.rows["copy-21"]["trashed"] = True
        self.choose()
        card = season_gaps.card(self.ctx)
        self.assertEqual(card["inaccessible"], [21])
        self.assertNotIn(21, card["staged"])
