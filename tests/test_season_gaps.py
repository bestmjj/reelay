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
