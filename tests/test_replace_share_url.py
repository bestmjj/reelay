"""Replace a pending Aliyun task's source URL without stale share/file selections.

All tests run on local fakes; they never access a real cloud account.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from reelay.core.contracts import Decision, ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.core.parse_rules import parse_aliyun_share_link, parse_share_url
from tests.fakes import WebCase


LINK = "https://www.alipan.com/s/XGgtt1TJ8gd/folder/6870a0b150519338ad3a4a52a1f661cbfdca33ae"
CODE = "XGgtt1TJ8gd"
FOLDER = "6870a0b150519338ad3a4a52a1f661cbfdca33ae"
OTHER = "11111111111111111111111111111111"


def share_items():
    files = []
    for cid, name in ((FOLDER, "Season 01"), (OTHER, "HDR.Vivid")):
        files.append({
            "id": cid, "name": name, "share_path": name,
            "share_folder_id": cid, "share_ancestor_ids": [cid],
            "is_dir": True, "size": 0,
        })
        files.append({
            "id": f"file-{cid}", "name": "李熊猫.S01E18.2160p.mp4",
            "share_folder_id": cid, "share_path": name,
            "share_ancestor_ids": [cid],
            "is_dir": False, "size": 800_000_000,
        })
    return files


class ParseShareLinkTests(unittest.TestCase):
    def test_folder_link_is_preserved_as_full_url(self):
        self.assertEqual(parse_aliyun_share_link(LINK), (LINK, CODE, None, FOLDER))
        self.assertEqual(parse_share_url("频道消息 " + LINK, []), (LINK, CODE, None))
        pwd = LINK + "?pwd=aB12"
        self.assertEqual(parse_aliyun_share_link(pwd), (pwd, CODE, "aB12", FOLDER))

    def test_dangerous_hosts_or_paths_are_rejected(self):
        bad = (
            "http://www.alipan.com/s/XGgtt1TJ8gd",
            "https://www.alipan.com.evil.com/s/XGgtt1TJ8gd",
            "https://user:pass@www.alipan.com/s/XGgtt1TJ8gd",
            "https://www.alipan.com:443/s/XGgtt1TJ8gd",
            "https://www.alipan.com/s/XGgtt1TJ8gd/folder/short",
            "https://www.alipan.com/s/XGgtt1TJ8gd/folder/",
            "https://www.alipan.com/s/XGgtt1TJ8gd/../../root",
            LINK + "#hidden",
            LINK + " extra",
        )
        for url in bad:
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_aliyun_share_link(url)


class ReplaceAliyunTaskTests(WebCase):
    CONFIG = {
        "save_dirs": {"动漫": "aliyun:destination"},
        "defaults": {"save_to": "动漫", "storage": "aliyun",
                     "parser": "regex", "approval_mode": "manual"},
        "sources": [{"bot": "@shareAliyun", "save_to": "动漫", "storage": "aliyun"}],
    }

    def setUp(self):
        super().setUp()
        old = "https://www.alipan.com/s/OLD01234/folder/OLDoldFolder123456"
        ctx = PipelineContext(RawMessage(
            "@shareAliyun", "share-change-1",
            "李熊猫 (2026) 4K 更新 E18 " + old,
            urls=[old, "https://example.org/reference"],
        ))
        ctx.parsed = ParsedResource(
            is_media=True, title="李熊猫", year=2026,
            media_type="anime", season=1, episodes=[18], share_code="OLD01234",
            raw_fields={"share_provider": "aliyun"},
        )
        ctx.source_rule = {
            "storage": "aliyun", "save_to": "动漫",
            "approval_mode": "manual", "episodes_from": "share",
        }
        ctx.state, ctx.decision = TaskState.PENDING_APPROVAL, Decision.ASK
        ctx.ns("share_selection").update({
            "share_code": "OLD01234", "provider": "aliyun",
            "file_id": "old-file", "folder_id": "old-dir",
            "file_name": "wrong-old.mp4", "only_episodes": [18],
        })
        ctx.ns("library")["direct_existing"] = {
            "id": "old-destination", "share_code": "OLD01234",
        }
        ctx.ns("task")["force_single_copy"] = {
            "season": 1, "episode": 18, "share_code": "OLD01234",
        }
        ctx.ns("storage")["stored_episodes"] = [[1, 18]]
        self.app.state.store.save_task(ctx)
        self.ctx = ctx
        self.api = f"/api/tasks/{ctx.task_id}"
        storage = self.app.state.pipeline.reg.get_provider("storage", "aliyun")
        for mocker in (
            patch.object(storage, "ready", return_value=True),
            patch.object(storage, "_share_files", side_effect=lambda *args, **kwargs: list(share_items())),
        ):
            mocker.start()
            self.addCleanup(mocker.stop)

    def replace(self, url=LINK):
        return self.client.post(self.api + "/replace-share-url", json={"url": url})

    def test_replace_link_changes_raw_and_parsed_without_copy(self):
        self.assertIn("replace_share_url", self.client.get(self.api).json()["actions"])
        changed = self.replace()
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["state"], "pending_approval")
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(ctx.parsed.share_code, CODE)
        self.assertEqual(ctx.parsed.receive_code, None)
        self.assertEqual(ctx.raw.urls[0], LINK)
        self.assertIn("https://example.org/reference", ctx.raw.urls)
        self.assertNotIn("OLD01234", ctx.raw.text)
        self.assertEqual(parse_share_url(ctx.raw.text, ctx.raw.urls)[1], CODE)
        self.assertEqual(ctx.ns("share_selection"), {"url_folder_id": FOLDER})
        self.assertFalse(ctx.ns("task").get("force_single_copy"))
        self.assertFalse(ctx.ns("library").get("direct_existing"))
        self.assertEqual(ctx.ns("storage"), {})
        self.assertEqual(ctx.source_rule["episodes_from"], "message")
        self.assertEqual(ctx.source_rule["approval_mode"], "manual")
        self.assertFalse(ctx.result)
        self.assertNotIn("user_approved", ctx.ns("task"))
        self.assertEqual(ctx.state, TaskState.PENDING_APPROVAL)

    def test_folder_hint_must_be_verified_and_confirmed_first(self):
        self.assertEqual(self.replace().status_code, 200)
        # A pasted folder URL cannot silently cause a whole-share transfer.
        self.assertEqual(self.client.post(self.api + "/approve", json={}).status_code, 409)
        preview = self.client.get(self.api + "/share-folders")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["selected_folder_id"], FOLDER)
        wrong = self.client.post(self.api + "/share-folder", json={
            "folder_id": OTHER, "remember": False,
        })
        self.assertEqual(wrong.status_code, 409)
        approved_source = self.client.post(self.api + "/share-folder", json={
            "folder_id": FOLDER, "remember": False,
        })
        self.assertEqual(approved_source.status_code, 200, approved_source.text)
        self.assertEqual(self.app.state.store.get_task(self.ctx.task_id)
                         .ns("share_selection")["folder_id"], FOLDER)
        self.assertEqual(self.client.post(self.api + "/approve", json={}).status_code, 200)
        queued = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(queued.state, TaskState.QUEUED)
        self.assertFalse(queued.ns("storage").get("manifest"))
        self.assertFalse(queued.ns("storage").get("landed"))

    def test_old_extraction_code_cannot_leak_into_new_share(self):
        original = self.app.state.store.get_task(self.ctx.task_id)
        original.raw.text += " 提取码：zZ99"
        self.app.state.store.save_task(original)
        response = self.replace(LINK + "?pwd=Ab12")
        self.assertEqual(response.status_code, 200, response.text)
        changed = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(changed.parsed.receive_code, "Ab12")
        self.assertIn("提取码：Ab12", changed.raw.text)
        self.assertNotIn("zZ99", changed.raw.text)
        self.assertEqual(parse_share_url(changed.raw.text, changed.raw.urls)[2], "Ab12")
        response = self.replace(LINK)
        self.assertEqual(response.status_code, 200, response.text)
        changed = self.app.state.store.get_task(self.ctx.task_id)
        self.assertIsNone(changed.parsed.receive_code)
        self.assertNotIn("Ab12", changed.raw.text)
        self.assertIsNone(parse_share_url(changed.raw.text, changed.raw.urls)[2])

    def test_invalid_or_nonmatching_link_is_not_saved(self):
        bad = self.replace("https://alipan.com.evil/s/ABC12345")
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.app.state.store.get_task(self.ctx.task_id)
                         .parsed.share_code, "OLD01234")
        url_without_folder = "https://www.alipan.com/s/NEW12345"
        valid = self.replace(url_without_folder)
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertEqual(self.app.state.store.get_task(self.ctx.task_id)
                         .ns("share_selection"), {})
        self.assertEqual(self.client.post(self.api + "/approve", json={}).status_code, 409)

    def test_missing_range_draft_keeps_subset_after_share_replaced(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.ns("task").pop("force_single_copy", None)
        ctx.ns("task")["force_missing_range"] = {
            "season": 1, "episodes": [18], "share_code": "OLD01234",
        }
        ctx.ns("share_selection").clear()
        ctx.ns("share_selection").update({
            "folder_id": "old-dir", "share_code": "OLD01234", "provider": "aliyun",
            "only_episodes": [18],
        })
        self.app.state.store.save_task(ctx)
        changed = self.replace()
        self.assertEqual(changed.status_code, 200, changed.text)
        draft = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(draft.ns("task")["force_missing_range"], {
            "season": 1, "episodes": [18], "share_code": CODE,
            "origin_share_code": "OLD01234",
        })
        self.assertEqual(draft.ns("share_selection"), {
            "url_folder_id": FOLDER, "only_episodes": [18],
        })
        self.assertEqual(draft.parsed.episodes, [18])
        chosen = self.client.post(self.api + "/share-folder", json={
            "folder_id": FOLDER, "remember": False,
        })
        self.assertEqual(chosen.status_code, 200, chosen.text)
        selected = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(selected.ns("share_selection")["only_episodes"], [18])
        self.assertEqual(selected.ns("task")["force_missing_range"]["share_code"], CODE)

    def test_prior_simulation_cannot_rebind_replacement_to_old_code(self):
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.raw.extra.update({"simulation_import": True, "simulation_subscription_id": 12})
        ctx.ns("task")["promoted_simulation"] = {
            "parsed": {"share_code": "OLD01234"},
        }
        self.app.state.store.save_task(ctx)
        self.assertEqual(self.replace().status_code, 200)
        changed = self.app.state.store.get_task(self.ctx.task_id)
        self.assertNotIn("promoted_simulation", changed.ns("task"))
        self.assertNotIn("simulation_import", changed.raw.extra)

    def test_same_share_new_folder_resets_old_file_binding(self):
        link = "https://www.alipan.com/s/OLD01234/folder/" + FOLDER
        self.assertEqual(self.replace(link).status_code, 200)
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        self.assertEqual(ctx.parsed.share_code, "OLD01234")
        self.assertEqual(ctx.ns("share_selection"), {"url_folder_id": FOLDER})
        self.assertFalse(ctx.ns("library").get("direct_existing"))

    def test_skipped_duplicate_and_failed_tasks_can_replace_and_reopen(self):
        for state in (TaskState.FAILED, TaskState.SKIPPED):
            with self.subTest(state=state):
                ctx = self.app.state.store.get_task(self.ctx.task_id)
                ctx.state = state
                if state == TaskState.SKIPPED:
                    ctx.ns("task")["skip"] = {"kind": "duplicate", "reason": "legacy"}
                self.app.state.store.save_task(ctx)
                response = self.replace()
                self.assertEqual(response.status_code, 200, response.text)
                reopened = self.app.state.store.get_task(self.ctx.task_id)
                self.assertEqual(reopened.state, TaskState.PENDING_APPROVAL)
                self.assertEqual(reopened.parsed.share_code, CODE)

    def test_copied_completed_or_active_transfer_cannot_change_source(self):
        for state in (TaskState.DONE, TaskState.QUEUED, TaskState.SAVING):
            with self.subTest(state=state):
                ctx = self.app.state.store.get_task(self.ctx.task_id)
                ctx.state = state
                self.app.state.store.save_task(ctx)
                self.assertNotIn("replace_share_url", self.client.get(self.api).json()["actions"])
                self.assertEqual(self.replace().status_code, 409)
        ctx = self.app.state.store.get_task(self.ctx.task_id)
        ctx.state = TaskState.NEED_MANUAL
        ctx.ns("storage")["phase"] = "stored"
        ctx.ns("storage")["landed"] = [{"id": "landed-18", "name": "S01E18.mp4"}]
        ctx.ns("storage")["manifest"] = {"files": [{"id": "a"}]}
        self.app.state.store.save_task(ctx)
        self.assertNotIn("replace_share_url", self.client.get(self.api).json()["actions"])
        self.assertEqual(self.replace().status_code, 409)


if __name__ == "__main__":
    unittest.main()
