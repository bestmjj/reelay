"""Regression for E18-only organization after a full E01-E18 share was copied.

No real cloud account and no new copy request: the subset is selected
from the immutable, already verified Aliyun transfer receipt.
"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from reelay.core.contracts import Decision, ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.plugins.organizer import Organizer
from tests.fakes import WebCase


class FakeExistingSeason:
    def __init__(self, landed):
        self.items = {str(f["id"]): dict(f) for f in landed}
        self.writes = []
        self.deleted = []
        self.items["existing-e18"] = {
            "id": "existing-e18", "name": "李熊猫 - S01E17 - 2160p.mp4",
            "size": 999, "parent_id": "season-dir", "is_dir": False,
        }
        self.items["show-dir"] = {
            "id": "show-dir", "name": "李熊猫 (2026)", "is_dir": True,
            "size": 0, "parent_id": "root",
        }
        self.items["season-dir"] = {
            "id": "season-dir", "name": "Season 01", "is_dir": True,
            "size": 0, "parent_id": "show-dir",
        }
        self.items["wrong-season-dir"] = {
            "id": "wrong-season-dir", "name": "Season 01", "is_dir": True,
            "size": 0, "parent_id": "other-dir",
        }

    def get_attr(self, file_id):
        return dict(self.items[str(file_id)])

    def iterdir(self, folder_id):
        return [dict(f) for f in self.items.values() if f["parent_id"] == folder_id]

    def rename(self, file_id, name):
        self.writes.append(("rename", str(file_id), name))
        self.items[str(file_id)]["name"] = name

    def move(self, file_id, target):
        self.writes.append(("move", str(file_id), str(target)))
        self.items[str(file_id)]["parent_id"] = str(target)

    def mkdir(self, parent, name):
        raise AssertionError("Existing Season directory must be reused")

    def delete(self, files):
        self.deleted += list(files)
        raise AssertionError("No cloud file may be deleted")


class DictState:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, val):
        self.data[key] = val

    def delete(self, key):
        self.data.pop(key, None)


class OnlyE18FromCopiedSeason(WebCase):
    CONFIG = {
        "save_dirs": {"动漫": "aliyun:season-dir"},
        "defaults": {"save_to": "动漫", "storage": "aliyun",
                     "parser": "regex", "approval_mode": "manual"},
        "sources": [],
    }

    def setUp(self):
        super().setUp()
        self.ctx = PipelineContext(RawMessage(
            "@shareAliyun", "e18-all-copied", "李熊猫（2026）4K 全18集",
        ))
        self.ctx.parsed = ParsedResource(
            is_media=True, media_type="tv", title="李熊猫", year=2026,
            season=1, episodes=[18], resolution="2160p",
            share_code="gsQB8YFoLZQ",
            raw_fields={"share_provider": "aliyun"},
        )
        self.ctx.source_rule = {"storage": "aliyun", "save_to": "动漫",
                                "approval_mode": "manual", "episodes_from": "message"}
        self.ctx.save_dir_alias, self.ctx.save_dir_cid = "动漫", "season-dir"
        self.ctx.state, self.ctx.decision = TaskState.NEED_MANUAL, Decision.SAVE
        files = [
            {"id": f"share-{ep}", "name": f"S01E{ep:02d}.4K.mp4",
             "size": 1_000_000 + ep, "season": 1, "episode": ep}
            for ep in range(1, 19)
        ]
        landed = [
            {"id": f"landed-{ep}", "name": item["name"], "size": item["size"],
             "sha1": None, "parent_id": "stage-dir", "is_dir": False}
            for ep, item in enumerate(files, 1)
        ]
        self.ctx.result = {"storage_verified": True, "landed": list(landed),
                           "verified": False}
        self.ctx.ns("storage").update({
            "provider": "aliyun", "phase": "stored", "landed": landed,
            "manifest": {"drive_id": "drive-resource", "staging_cid": "stage-dir",
                         "files": files, "season": 1, "episodes": list(range(1, 19))},
        })
        self.ctx.ns("organize")["error"] = (
            "文件集号 E01 不在已识别集数中：S01E01.4K.mp4"
        )
        self.ctx.ns("library")["direct_existing"] = {
            "id": "season-dir", "provider": "aliyun", "drive_id": "drive-resource",
            "path": "/李熊猫 (2026)/Season 01",
            "title": "李熊猫", "media_type": "tv",
            "pairs": [[1, 18]], "share_code": "gsQB8YFoLZQ", "mode": "exact",
        }
        self.app.state.store.save_task(self.ctx)
        self.url = f"/api/tasks/{self.ctx.task_id}"
        self.drive = FakeExistingSeason(landed)
        provider = self.app.state.pipeline.reg.get_provider("storage", "aliyun")
        for mocker in (
            patch.object(provider, "_assert_manifest_drive", return_value=None),
            patch.object(provider, "client", SimpleNamespace(drive_id="drive-resource")),
            patch.object(provider, "library", return_value=self.drive),
            patch.object(provider, "dir_path", side_effect=lambda cid: {
                "stage-dir": "/.reelay-test", "show-dir": "/李熊猫 (2026)",
                "season-dir": "/李熊猫 (2026)/Season 01",
                "wrong-season-dir": "/其他剧 (2026)/Season 01",
            }.get(str(cid))),
        ):
            mocker.start()
            self.addCleanup(mocker.stop)

    def test_missing_stage_keeps_receipt_and_allows_only_verified_missing_draft(self):
        from reelay.providers.aliyun import AliyunAPIError
        self.ctx.parsed.episodes = [17, 18]
        self.app.state.store.save_task(self.ctx)
        listing, lookup = self.drive.iterdir, self.drive.get_attr

        def folders(cid):
            if cid == "stage-dir":
                raise AliyunAPIError(404, "NotFound.ParentFileId")
            return listing(cid)

        def attr(fid):
            if fid == "stage-dir":
                return dict(id=fid, is_dir=True, parent_id="root")
            if fid == "landed-18":
                raise AliyunAPIError(404, "NotFound.File")
            return lookup(fid)

        self.drive.iterdir, self.drive.get_attr = folders, attr
        response = self.select_target()
        self.assertEqual(response.status_code, 200, response.text[:250])
        scan = self.app.state.store.get_task(self.ctx.task_id).ns("library")["season_scan"]
        self.assertEqual(scan["absent"], [18])
        url = self.url + "/force-missing-range"
        self.assertEqual(self.client.post(url, json={"episodes": [17]}).status_code, 409)
        self.drive.get_attr = lookup
        self.assertEqual(self.client.post(url, json={"episodes": [18]}).status_code, 409)
        self.drive.get_attr = attr
        result = self.client.post(url, json={"episodes": [18]})
        self.assertEqual(result.status_code, 200, result.text[:250])
        child = self.app.state.store.get_task(result.json()["task_id"])
        self.assertEqual(child.state, TaskState.PENDING_APPROVAL)
        self.assertEqual(child.ns("task")["recover_staged_from"], self.ctx.task_id)
        self.assertEqual(child.parsed.episodes, [18])
        self.assertEqual(self.client.post(url, json={"episodes": [18]}).status_code, 409)
        parent = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(parent.ns("storage"), self.ctx.ns("storage"))
        self.assertEqual(parent.state, TaskState.NEED_MANUAL)
        self.assertFalse(self.drive.writes)

    def test_recover_seven_after_rename_404(self):
        from reelay.providers.aliyun import AliyunAPIError
        store, pipeline = self.app.state.store, self.app.state.pipeline
        c = self.ctx
        c.parsed.title, c.parsed.year, c.parsed.season = "诛仙", 2022, 4
        expected = [17, 21, 22, 23, 24, 25, 26]
        c.parsed.episodes = expected
        source = [dict(id=f"src-{i}", name=f"{i:02} 4K.mp4", size=100000+i,
                       share_folder_id="version", share_path="Z诛仙 最终季（2026）", share_ancestor_ids=["version"],
                       is_dir=False, season=4, episode=i) for i in range(1, 27) if i != 20]
        landed = [dict(f, id="old-"+f["id"], parent_id="stage-dir") for f in source]
        c.ns("storage")["manifest"].update(files=source, season=4, episodes=[f["episode"] for f in source])
        c.ns("storage")["landed"] = c.result["landed"] = landed
        c.ns("organize")["error"] = "第 17 集改名失败，阿里云盘返回 NotFound.File（HTTP 404）"
        c.meta.pop("library")
        store.save_task(c)
        self.drive.items = {x["id"]: dict(x) for x in landed}
        for i in range(1, 21):
            if i != 17:
                self.drive.items[str(i)] = dict(id=str(i), name=f"S04E{i:02}.mp4", size=1234,
                                                parent_id="season-dir", is_dir=False)
        self.drive.items["stage-dir"] = dict(id="stage-dir", is_dir=True, name=".reelay-old", parent_id="root")
        self.drive.items["season-dir"] = dict(id="season-dir", is_dir=True, name="Season 04", parent_id="show")
        listing = self.drive.iterdir

        def folders(cid):
            if cid == "stage-dir":
                raise AliyunAPIError(404, "NotFound.ParentFileId")
            return listing(cid)

        self.drive.iterdir = folders
        provider = pipeline.reg.get_provider("storage", "aliyun")
        provider.dir_path.side_effect = lambda cid: "/诛仙 (2022)/Season 04"
        self.assertEqual(self.select_target().status_code, 200)
        res = self.client.post(self.url + "/force-missing-range", json={"episodes": expected})
        self.assertEqual(res.status_code, 200, res.text[:250])
        draft = store.get_task(res.json()["task_id"])
        draft.ns("share_selection").update(folder_id="version", provider="aliyun",
                                           share_code=draft.parsed.share_code)
        store.save_task(draft)
        result = self.client.post(f"/api/tasks/{draft.task_id}/approve", json={})
        self.assertEqual(result.status_code, 200, result.text[:250])
        queued = store.get_task(draft.task_id)
        received = []

        async def save(task):
            entries = task.ns("storage")["manifest"]["files"]
            received.extend(f["episode"] for f in entries)
            rows = [dict(f, id="new-"+f["id"], parent_id="new-stage") for f in entries]
            self.drive.items.update({f["id"]: f for f in rows})
            return dict(landed=rows, storage_verified=True, verified=True)

        with patch.object(provider, "ready", return_value=True), patch.object(
                provider, "_share_files", return_value=source), patch.object(
                provider, "_stage", side_effect=lambda task, selection: dict(
                    selection, staging_cid="new-stage", drive_id="drive-resource")), patch.object(
                provider, "save", new_callable=AsyncMock, side_effect=save):
            asyncio.run(pipeline.execute_save(queued))
        self.assertEqual(received, expected, queued.trail)
        self.assertEqual(queued.state, TaskState.DONE, queued.trail)
        self.assertEqual(len(self.drive.iterdir("season-dir")), 26)
        self.assertTrue(all(self.drive.items[f"new-src-{i}"]["parent_id"] == "season-dir" for i in expected))

    def test_recover_seven_after_share_link_replaced(self):
        from reelay.providers.aliyun import AliyunAPIError
        from reelay.core import works
        from reelay.core.store.base import DEDUP_EPISODE
        import hashlib
        store, pipeline = self.app.state.store, self.app.state.pipeline
        c = self.ctx
        c.parsed.title, c.parsed.year, c.parsed.season = "诛仙", 2022, 4
        expected = [17, 21, 22, 23, 24, 25, 26]
        c.parsed.episodes = expected
        source = [dict(id=f"src-{i}", name=f"{i:02} 4K.mp4", size=100000+i,
                       share_folder_id="version", share_path="Z诛仙 最终季（2026）", share_ancestor_ids=["version"],
                       is_dir=False, season=4, episode=i) for i in range(1, 27) if i != 20]
        landed = [dict(f, id="old-"+f["id"], parent_id="stage-dir") for f in source]
        c.ns("storage")["manifest"].update(files=source, season=4, episodes=[f["episode"] for f in source])
        c.ns("storage")["landed"] = c.result["landed"] = landed
        c.ns("organize")["error"] = "第 17 集改名失败，阿里云盘返回 NotFound.File（HTTP 404）"
        c.meta.pop("library")
        store.save_task(c)
        self.drive.items = {x["id"]: dict(x) for x in landed}
        for i in range(1, 21):
            if i != 17:
                self.drive.items[str(i)] = dict(id=str(i), name=f"S04E{i:02}.mp4", size=1234,
                                                parent_id="season-dir", is_dir=False)
        self.drive.items["stage-dir"] = dict(id="stage-dir", is_dir=True, name=".reelay-old", parent_id="root")
        self.drive.items["season-dir"] = dict(id="season-dir", is_dir=True, name="Season 04", parent_id="show")
        listing = self.drive.iterdir

        def folders(cid):
            if cid == "stage-dir":
                raise AliyunAPIError(404, "NotFound.ParentFileId")
            return listing(cid)

        self.drive.iterdir = folders
        provider = pipeline.reg.get_provider("storage", "aliyun")
        provider.dir_path.side_effect = lambda cid: "/诛仙 (2022)/Season 04"
        self.assertEqual(self.select_target().status_code, 200)
        res = self.client.post(self.url + "/force-missing-range", json={"episodes": expected})
        self.assertEqual(res.status_code, 200, res.text[:250])
        draft = store.get_task(res.json()["task_id"])
        draft_url = f"/api/tasks/{draft.task_id}"
        # The original share died; the recovery draft switches to a new one.
        with patch.object(provider, "ready", return_value=True), patch.object(
                provider, "_share_files", return_value=source):
            changed = self.client.post(draft_url + "/replace-share-url",
                                       json={"url": "https://www.alipan.com/s/NEWSHARE1"})
            self.assertEqual(changed.status_code, 200, changed.text[:250])
            chosen = self.client.post(draft_url + "/share-folder",
                                      json={"folder_id": "version", "remember": False})
            self.assertEqual(chosen.status_code, 200, chosen.text[:250])
        draft = store.get_task(draft.task_id)
        self.assertEqual(draft.parsed.share_code, "NEWSHARE1")
        self.assertEqual(draft.ns("task")["force_missing_range"], {
            "season": 4, "episodes": expected, "share_code": "NEWSHARE1",
            "origin_share_code": "gsQB8YFoLZQ",
        })
        self.assertEqual(draft.ns("share_selection")["only_episodes"], expected)
        # Historical ledger falsely claims all 26 episodes were stored.
        drive_scope = hashlib.sha256(b"drive-resource").hexdigest()
        dedup_cid = "resource_" + drive_scope + "_season-dir"
        work = works.of(draft.parsed, draft.meta.get("tmdb"))
        for episode in range(1, 27):
            key = f"aliyun:{dedup_cid}:{store.episode_key(work, 4, episode)}"
            store.mark(DEDUP_EPISODE, key, "old-done")
        approved = self.client.post(draft_url + "/approve", json={})
        self.assertEqual(approved.status_code, 200, approved.text[:250])
        queued = store.get_task(draft.task_id)
        received = []

        async def save(task):
            entries = task.ns("storage")["manifest"]["files"]
            received.extend(f["episode"] for f in entries)
            rows = [dict(f, id="new-"+f["id"], parent_id="new-stage") for f in entries]
            self.drive.items.update({f["id"]: f for f in rows})
            return dict(landed=rows, storage_verified=True, verified=True)

        with patch.object(provider, "ready", return_value=True), patch.object(
                provider, "_share_files", return_value=source), patch.object(
                provider, "_stage", side_effect=lambda task, selection: dict(
                    selection, staging_cid="new-stage", drive_id="drive-resource")), patch.object(
                provider, "save", new_callable=AsyncMock, side_effect=save):
            asyncio.run(pipeline.execute_save(queued))
        self.assertEqual(received, expected, queued.trail)
        self.assertEqual(queued.state, TaskState.DONE, queued.trail)
        self.assertEqual(len(self.drive.iterdir("season-dir")), 26)
        self.assertTrue(all(self.drive.items[f"new-src-{i}"]["parent_id"] == "season-dir" for i in expected))

    def queue_e18(self):
        response = self.client.post(self.url + "/organize-single-episode", json={
            "existing_folder_id": "season-dir", "existing_drive_id": "drive-resource",
            "destination_mode": "exact",
        })
        self.assertEqual(response.status_code, 200, response.text)
        queued = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(queued.state, TaskState.QUEUED)
        return queued

    def select_target(self, mode="exact", folder="season-dir"):
        return self.client.post(self.url + "/destination", json={
            "folder_id": folder, "drive_id": "drive-resource", "mode": mode,
        })

    def test_destination_picker_can_save_without_work_identity_or_transfer(self):
        # The user should not have to correct AI type/title before browsing.
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.parsed = None
        ctx.state = TaskState.FAILED
        ctx.meta.pop("storage", None)
        ctx.result = None
        self.app.state.store.save_task(ctx)
        response = self.select_target()
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.app.state.store.get_task(ctx.task_id)
        self.assertEqual(saved.ns("library")["manual_destination"]["path"],
                         "/李熊猫 (2026)/Season 01")
        self.assertEqual(saved.state, TaskState.FAILED)
        self.assertEqual(self.drive.writes, [])
        self.assertEqual(self.drive.deleted, [])

    def test_unrecognized_pending_work_may_choose_folder_but_cannot_copy(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.state = TaskState.PENDING_APPROVAL
        ctx.parsed = ParsedResource(is_media=True, title=None,
                                    media_type=None, share_code="gsQB8YFoLZQ")
        ctx.ns("storage").clear()
        ctx.result = None
        self.app.state.store.save_task(ctx)
        saved = self.select_target()
        self.assertEqual(saved.status_code, 200, saved.text)
        refused = self.client.post(self.url + "/approve", json={})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.app.state.store.get_task(ctx.task_id).state,
                         TaskState.PENDING_APPROVAL)
        self.assertEqual(self.drive.writes, [])

    def test_pending_approval_target_is_persisted_and_used_without_reselecting(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.meta.pop("storage", None)
        ctx.result = None
        self.app.state.store.save_task(ctx)
        response = self.select_target()
        self.assertEqual(response.status_code, 200, response.text)
        # The UI may have been closed and reopened: approve() must find the
        # saved selection, never silently fall back to auto categorization.
        approve = self.client.post(self.url + "/approve", json={})
        self.assertEqual(approve.status_code, 200, approve.text)
        selected = self.app.state.store.get_task(ctx.task_id)
        self.assertEqual(selected.state, TaskState.QUEUED)
        self.assertEqual(selected.ns("library")["direct_existing"]["id"], "season-dir")
        self.assertEqual(self.drive.writes, [])

    def test_destination_save_visible_for_all_nonrunning_states(self):
        for state in (TaskState.NEED_MANUAL, TaskState.DONE, TaskState.SKIPPED):
            with self.subTest(state=state):
                ctx = self.app.state.store.get_task(self.ctx.task_id)
                ctx.state = state
                self.app.state.store.save_task(ctx)
                response = self.select_target()
                self.assertEqual(response.status_code, 200, response.text)
                stored = self.app.state.store.get_task(ctx.task_id)
                self.assertEqual(stored.state, state)
                self.assertEqual(stored.ns("library")["manual_destination"]["mode"], "exact")
                self.assertEqual(self.drive.writes, [])
                self.assertEqual(self.drive.deleted, [])

    def test_saving_or_queued_may_browse_but_cannot_change_inflight_target(self):
        for state in (TaskState.QUEUED, TaskState.SAVING, TaskState.STORED,
                      TaskState.ORGANIZING):
            with self.subTest(state=state):
                ctx = self.app.state.store.get_task(self.ctx.task_id)
                ctx.state = state
                self.app.state.store.save_task(ctx)
                self.assertIn("select_destination", self.client.get(self.url).json()["actions"])
                self.assertEqual(self.select_target().status_code, 409)
        self.assertEqual(self.drive.writes, [])

    def test_unknown_transfer_may_record_intent_without_redirecting_copy(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.ns("storage")["phase"] = "receiving"
        ctx.ns("storage").pop("landed", None)
        ctx.result = {"storage_verified": False}
        ctx.save_dir_cid = "old-current-target"
        self.app.state.store.save_task(ctx)
        self.assertEqual(self.select_target().status_code, 200)
        saved = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(saved.save_dir_cid, "old-current-target")
        self.assertEqual(saved.ns("library")["direct_existing"]["id"], "season-dir")
        self.assertNotIn("apply_destination", self.client.get(self.url).json()["actions"])
        self.assertEqual(self.client.post(self.url + "/apply-destination").status_code, 409)

    def test_selecting_series_root_uses_existing_season_for_e18_only(self):
        self.assertEqual(self.select_target("series", "show-dir").status_code, 200)
        response = self.client.post(self.url + "/apply-destination")
        self.assertEqual(response.status_code, 200, response.text)
        queued = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(queued.state, TaskState.QUEUED)
        self.assertEqual(queued.save_dir_cid, "season-dir")
        self.assertEqual(queued.ns("organize")["single_episode"]["source_id"], "landed-18")
        self.assertEqual(self.drive.writes, [])
        self.assertEqual(self.drive.deleted, [])

    def test_e18_universal_apply_uses_only_single_verified_episode(self):
        self.assertEqual(self.select_target().status_code, 200)
        applied = self.client.post(self.url + "/apply-destination")
        self.assertEqual(applied.status_code, 200, applied.text)
        queued = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(queued.state, TaskState.QUEUED)
        self.assertEqual(queued.ns("organize")["single_episode"]["source_id"],
                         "landed-18")
        self.assertEqual(self.drive.writes, [])

    def test_done_task_relocation_requires_complete_ids_and_never_recopies(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.state = TaskState.DONE
        ctx.parsed.episodes = list(range(1, 19))
        ctx.ns("organize")["applied"] = True
        ctx.ns("organize")["plan"] = [
            {"src_id": file["id"], "size": file["size"], "target_dir": "Old",
             "target_name": file["name"]}
            for file in ctx.ns("storage")["landed"]
        ]
        self.app.state.store.save_task(ctx)
        self.assertEqual(self.select_target().status_code, 200)
        response = self.client.post(self.url + "/apply-destination")
        self.assertEqual(response.status_code, 200, response.text)
        queued = self.app.state.store.get_task(ctx.task_id)
        self.assertEqual(queued.state, TaskState.QUEUED)
        self.assertEqual(queued.ns("task")["action"], "organize_only")
        self.assertEqual(queued.ns("organize")["resolve"], "suffix")
        self.assertNotIn("plan", queued.ns("organize"))
        self.assertEqual(self.drive.writes, [])
        self.assertEqual(self.drive.deleted, [])
        self.assertEqual(len(self.drive.iterdir("stage-dir")), 18)

    def test_done_task_without_verified_full_plan_cannot_move(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.state = TaskState.DONE
        ctx.ns("organize")["applied"] = True
        ctx.ns("organize")["plan"] = [
            {"src_id": "landed-18", "size": 1018,
             "target_dir": "", "target_name": "S01E18.mp4"},
        ]
        self.app.state.store.save_task(ctx)
        self.assertEqual(self.select_target().status_code, 200)
        self.assertEqual(self.client.post(self.url + "/apply-destination").status_code, 409)
        self.assertEqual(self.app.state.store.get_task(ctx.task_id).state, TaskState.DONE)
        self.assertEqual(self.drive.deleted, [])

    def test_only_e18_is_allowed_and_is_queued_without_copy(self):
        detail = self.client.get(self.url).json()
        self.assertIn("organize_single_episode", detail["actions"])
        self.assertEqual(self.queue_e18().ns("organize")["single_episode"]["source_id"],
                         "landed-18")
        self.assertEqual(len(self.drive.iterdir("stage-dir")), 18)
        self.assertEqual(self.drive.writes, [])
        self.assertEqual(self.client.post(self.url + "/organize-single-episode", json={
            "existing_folder_id": "season-dir", "existing_drive_id": "drive-resource",
        }).status_code, 409)

    def test_only_existing_e18_is_planned_and_other_17_untouched(self):
        queued = self.queue_e18()
        organizer = Organizer()
        asyncio.run(organizer.prepare(queued))
        plan = queued.ns("organize")["plan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["src_id"], "landed-18")
        self.assertEqual(plan[0]["target_dir"], "")
        self.drive.items["existing-e18"]["name"] = plan[0]["target_name"]
        state = DictState()
        services = SimpleNamespace(
            state=lambda _: state,
            storage=lambda _: SimpleNamespace(library=lambda: self.drive),
        )
        with patch("reelay.plugins.organizer.runtime.services", return_value=services):
            self.assertTrue(asyncio.run(organizer.run(queued)))
        self.assertFalse(queued.result["verified"], "whole season must not be marked done")
        self.assertTrue(queued.result["storage_verified"])
        completed = queued.ns("organize")["partial_completed"]
        self.assertEqual((completed["season"], completed["episode"]), (1, 18))
        self.assertEqual(completed["remaining"], 17)
        self.assertEqual(completed["target_path"], "/李熊猫 (2026)/Season 01")
        self.assertEqual(completed["target_id"], "season-dir")
        self.assertEqual(len(self.drive.iterdir("stage-dir")), 17)
        self.assertFalse(any(action[1] != "landed-18" for action in self.drive.writes))
        self.assertNotEqual(self.drive.get_attr("landed-18")["name"], plan[0]["target_name"])
        self.assertTrue(self.drive.get_attr("landed-18")["name"].endswith(" (2).mp4"))
        self.assertEqual(self.drive.get_attr("existing-e18")["name"], plan[0]["target_name"])
        self.assertEqual(self.drive.deleted, [])

    def test_e18_missing_or_ambiguous_prevents_reorganization(self):
        for problem in ("missing", "ambiguous", "bad-season"):
            with self.subTest(problem=problem):
                original = self.app.state.store.get_task(self.ctx.task_id)
                items = original.ns("storage")["manifest"]["files"]
                if problem == "missing":
                    items.pop()
                elif problem == "ambiguous":
                    items.append(dict(items[-1], id="alternate-e18"))
                else:
                    items[-1]["season"] = 2
                self.app.state.store.save_task(original)
                detail = self.client.get(self.url).json()
                self.assertNotIn("organize_single_episode", detail["actions"])
                response = self.client.post(self.url + "/organize-single-episode", json={
                    "existing_folder_id": "season-dir", "existing_drive_id": "drive-resource",
                })
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.app.state.store.get_task(self.ctx.task_id).state,
                                 TaskState.NEED_MANUAL)
                self.app.state.store.save_task(self.ctx)

    def test_previous_success_moved_e18_to_wrong_folder_is_located_and_requeued(self):
        # Existing tasks could say "E18 organized" without recording which
        # Season folder was actually used. Verify the live file ID, not status.
        original = self.app.state.store.get_task(self.ctx.task_id)
        original.ns("organize")["partial_completed"] = {
            "source_id": "landed-18", "season": 1, "episode": 18,
            "remaining": 17,
        }
        self.app.state.store.save_task(original)
        self.drive.items["landed-18"]["parent_id"] = "wrong-season-dir"
        self.drive.items["landed-18"]["name"] = "李熊猫 - S01E18 - 第 18 集 - 2160p.mp4"
        located = self.client.get(self.url + "/single-episode-location")
        self.assertEqual(located.status_code, 200, located.text)
        self.assertEqual(located.json()["parent_path"], "/其他剧 (2026)/Season 01")
        self.assertIn("李熊猫 - S01E18", located.json()["file_path"])
        self.assertIn("organize_single_episode", self.client.get(self.url).json()["actions"])
        self.assertEqual(self.client.post(self.url + "/organize-single-episode", json={
            "existing_folder_id": "wrong-season-dir",
            "existing_drive_id": "drive-resource",
        }).status_code, 409)
        queued = self.queue_e18()
        self.assertEqual(queued.ns("library")["direct_existing"]["path"],
                         "/李熊猫 (2026)/Season 01")
        self.assertEqual(queued.ns("organize")["single_episode"]["source_id"], "landed-18")
        organizer = Organizer()
        state = DictState()
        services = SimpleNamespace(
            state=lambda _: state,
            storage=lambda _: SimpleNamespace(library=lambda: self.drive),
        )
        with patch("reelay.plugins.organizer.runtime.services", return_value=services):
            self.assertTrue(asyncio.run(organizer.run(queued)))
        self.assertEqual(self.drive.get_attr("landed-18")["parent_id"], "season-dir")
        self.assertEqual(len(self.drive.iterdir("stage-dir")), 17)
        self.assertEqual(queued.ns("organize")["partial_completed"]["target_path"],
                         "/李熊猫 (2026)/Season 01")
        self.assertEqual(self.drive.deleted, [])

    def test_explicit_target_and_live_id_required_before_reorganizing(self):
        self.assertEqual(self.client.post(self.url + "/organize-single-episode",
                         json={}).status_code, 422)
        self.assertEqual(self.client.post(self.url + "/organize-single-episode", json={
            "existing_folder_id": "season-dir", "existing_drive_id": "other-drive",
        }).status_code, 409)
        self.drive.items["landed-18"]["size"] = 0
        result = self.client.get(self.url + "/single-episode-location")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.client.post(self.url + "/organize-single-episode", json={
            "existing_folder_id": "season-dir",
            "existing_drive_id": "drive-resource",
        }).status_code, 409)
        self.assertEqual(self.app.state.store.get_task(self.ctx.task_id).state,
                         TaskState.NEED_MANUAL)
        self.assertEqual(self.drive.writes, [])

    def test_ignore_stuck_transferred_pack_preserves_all_cloud_files(self):
        # This is exactly the previously unescapable state: E01-E18 are
        # copied and verified, but only E18 was identified for organization.
        self.assertIn("dismiss", self.client.get(self.url).json()["actions"])
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.ns("storage")["identity"] = {
            "share_code": "gsQB8YFoLZQ", "provider": "aliyun",
            "cid": "resource-target", "title": "李熊猫", "season": 1,
            "episodes": list(range(1, 19)),
        }
        self.app.state.store.finish_transfer(ctx)
        store = self.app.state.store
        # Another valid task's same-episode entry is NEVER ours to erase.
        other_key = "other-target:other-show|S01|E01"
        from reelay.core.store.base import DEDUP_EPISODE, DEDUP_MESSAGE, DEDUP_SHARE
        store.mark(DEDUP_EPISODE, other_key, "another-task")
        store.mark(DEDUP_MESSAGE, "@shareAliyun:e18-all-copied", ctx.task_id)
        with store._lock:
            current = store._conn.execute(
                "SELECT COUNT(*) FROM dedup WHERE task_id=? AND kind IN (?,?)",
                (ctx.task_id, DEDUP_SHARE, DEDUP_EPISODE)).fetchone()[0]
        self.assertEqual(current, 19)
        answer = self.client.post(self.url + "/reject")
        self.assertEqual(answer.status_code, 200, answer.text)
        closed = store.get_task(ctx.task_id)
        self.assertEqual(closed.state, TaskState.SKIPPED)
        self.assertEqual(closed.ns("task")["skip"]["kind"], "preserved_transfer")
        self.assertNotIn("organize_single_episode", self.client.get(self.url).json()["actions"])
        # Read-only location stays available after dismissal; no new writes.
        location = self.client.get(self.url + "/single-episode-location")
        self.assertEqual(location.status_code, 200, location.text)
        self.assertEqual(location.json()["file_id"], "landed-18")
        self.assertTrue(closed.result["storage_verified"])
        self.assertEqual(len(self.drive.iterdir("stage-dir")), 18)
        self.assertEqual(self.drive.writes, [])
        self.assertEqual(self.drive.deleted, [])
        with store._lock:
            remaining = store._conn.execute(
                "SELECT kind,key FROM dedup WHERE task_id=?",
                (ctx.task_id,)).fetchall()
            unrelated = store._conn.execute(
                "SELECT COUNT(*) FROM dedup WHERE kind=? AND key=?",
                (DEDUP_EPISODE, other_key)).fetchone()[0]
        self.assertEqual({row["kind"] for row in remaining}, {DEDUP_MESSAGE})
        self.assertEqual(unrelated, 1)
        self.assertEqual(self.client.post(self.url + "/reject").status_code, 409)

    def test_cannot_ignore_unknown_or_unverified_cloud_transfer(self):
        original = self.app.state.store.get_task(self.ctx.task_id)
        for phase, verified in (("receiving", True), ("stored", False)):
            with self.subTest(phase=phase, verified=verified):
                ctx = self.app.state.store.get_task(self.ctx.task_id)
                ctx.ns("storage")["phase"] = phase
                ctx.result["storage_verified"] = verified
                self.app.state.store.save_task(ctx)
                self.assertNotIn("dismiss", self.client.get(self.url).json()["actions"])
                self.assertEqual(self.client.post(self.url + "/reject").status_code, 409)
                self.assertEqual(self.app.state.store.get_task(ctx.task_id).state,
                                 TaskState.NEED_MANUAL)
        self.app.state.store.save_task(original)

    def test_approval_pipeline_filters_before_aliyun_copy(self):
        store = self.app.state.store
        ctx = store.get_task(self.ctx.task_id)
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.parsed.episodes = [17, 18]
        ctx.meta.pop("storage")
        ctx.meta.pop("organize")
        ctx.result = None
        store.save_task(ctx)
        self.assertEqual(self.select_target().status_code, 200)
        self.assertEqual(self.client.post(self.url + "/approve", json={}).status_code, 200)
        queued = store.get_task(ctx.task_id)
        pipeline = self.app.state.pipeline
        provider = pipeline.reg.get_provider("storage", "aliyun")
        files = [dict(id=str(i), name=f"S01E{i:02}.mp4", size=1234, is_dir=False)
                 for i in (15, 16, 17, 18)]
        received = []
        async def copy(task):
            entries = task.ns("storage")["manifest"]["files"]
            received.extend(f["episode"] for f in entries)
            rows = [dict(f, id="new-" + f["id"], parent_id="stage-dir") for f in entries]
            self.drive.items.update({f["id"]: f for f in rows})
            return dict(landed=rows, storage_verified=True, verified=True)
        with patch.object(provider, "ready", return_value=True), patch.object(
                provider, "_share_files", return_value=files), patch.object(
                provider, "_stage", side_effect=lambda task, selection: dict(
                    selection, staging_cid="stage-dir", drive_id="drive-resource")), patch.object(
                provider, "save", new_callable=AsyncMock, side_effect=copy):
            asyncio.run(pipeline.execute_save(queued))
        self.assertEqual(received, [15, 16, 18], queued.trail)
        self.assertEqual(queued.state, TaskState.DONE, queued.trail)
        self.assertEqual(self.drive.deleted, [])

    def test_inbox_legacy_pack_requires_scan_then_organizes_without_copy(self):
        store = self.app.state.store
        ctx = store.get_task(self.ctx.task_id)
        ctx.parsed.episodes = [16, 17, 18]
        ctx.meta.pop("library", None)
        ctx.ns("task")["force_copy_all"] = {"season": 1}
        ctx.ns("storage")["identity"] = dict(
            provider="aliyun", cid="season-dir", share_code=ctx.parsed.share_code,
            title=ctx.parsed.title, season=1, episodes=list(range(1, 19)))
        store.save_task(ctx)
        for ep in range(1, 16):
            self.drive.items[str(ep)] = dict(id=str(ep), name=f"S01E{ep:02}.mp4",
                                             parent_id="season-dir", size=123, is_dir=False)

        def card():
            return self.client.get("/api/inbox?state=need_manual").json()["items"][0]

        self.assertEqual(card()["season_gap"], {"count": 18})
        retry = self.client.post(self.url + "/reorganize", json={})
        self.assertEqual(retry.status_code, 409)
        self.assertIn("扫描缺集", retry.text)
        self.assertEqual(self.drive.writes, [])
        self.assertEqual(self.select_target().status_code, 200)
        self.assertEqual(card()["season_gap"]["staged"], [16, 18])
        self.assertEqual(self.client.post(self.url + "/reorganize", json={}).status_code, 200)
        pipeline = self.app.state.pipeline
        provider = pipeline.reg.get_provider("storage", "aliyun")
        with patch.object(provider, "save", new_callable=AsyncMock) as copy:
            asyncio.run(pipeline.execute_save(store.get_task(ctx.task_id)))
            copy.assert_not_called()
        self.assertEqual(card()["season_gap"]["completed"], [16, 18])
        self.assertIsNone(card()["explanation"])
        self.assertEqual({row[1] for row in self.drive.writes}, {"landed-16", "landed-18"})
        self.assertEqual(self.drive.deleted, [])

    def test_batch_destination_api_uses_only_missing_staged_ids(self):
        store = self.app.state.store
        ctx = store.get_task(self.ctx.task_id)
        ctx.parsed.episodes = [16, 17, 18]
        ctx.ns("storage")["identity"] = dict(
            provider="aliyun", cid="season-dir", share_code=ctx.parsed.share_code,
            title=ctx.parsed.title, season=1, episodes=list(range(1, 19)))
        store.save_task(ctx)
        for ep in range(1, 16):
            self.drive.items[f"old-{ep}"] = dict(
                id=f"old-{ep}", name=f"李熊猫.S01E{ep:02}.mp4",
                parent_id="season-dir", size=123, is_dir=False)
        saved = self.select_target()
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["context"]["meta"]["library"]["season_scan"]["staged"], [16, 18])
        applied = self.client.post(self.url + "/apply-destination")
        self.assertEqual(applied.status_code, 200, applied.text)
        queued = store.get_task(ctx.task_id)
        pipeline = self.app.state.pipeline
        provider = pipeline.reg.get_provider("storage", "aliyun")
        with patch.object(provider, "save", new_callable=AsyncMock) as copy:
            asyncio.run(pipeline.execute_save(queued))
            copy.assert_not_called()
        result = store.get_task(ctx.task_id)
        self.assertEqual(result.state, TaskState.NEED_MANUAL)
        self.assertEqual(result.ns("organize")["gap_result"]["episodes"], [16, 18])
        self.assertEqual({row[1] for row in self.drive.writes}, {"landed-16", "landed-18"})
        self.assertEqual(len(self.drive.iterdir("stage-dir")), 16)
        self.assertEqual(self.drive.deleted, [])
        self.assertEqual(self.client.post(self.url + "/apply-destination").status_code, 409)

    def test_post_organize_flow_does_not_call_storage_save(self):
        queued = self.queue_e18()
        provider = self.app.state.pipeline.reg.get_provider("storage", "aliyun")
        async def record(ctx):
            self.assertEqual(ctx.ns("organize")["single_episode"]["source_id"], "landed-18")
            ctx.result["verified"] = False
        with patch.object(provider, "_assert_manifest_drive", return_value=None), patch.object(
                self.app.state.pipeline, "_resolve_directory", return_value=None), patch.object(
                self.app.state.pipeline, "_organize", new=AsyncMock(side_effect=record)
        ) as org, patch.object(provider, "save", new_callable=AsyncMock) as copy:
            asyncio.run(self.app.state.pipeline.execute_save(queued))
        self.assertEqual(copy.call_count, 0)
        self.assertEqual(org.call_count, 1)


if __name__ == "__main__":
    unittest.main()
