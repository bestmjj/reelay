"""连续集号年番：分享按第三季标注，但目标季目录按第一季连续编号时只补缺集。"""
from __future__ import annotations

import unittest

from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.providers.storage import ShareStorage


def _ctx(stored_episodes, episodes=(109,)):
    c = PipelineContext(RawMessage("@shareAliyun", "1", "名称：沧元图3(2026)4K 更新至109集"))
    c.parsed = ParsedResource(
        is_media=True, media_type="anime", title="沧元图", year=2026,
        season=1, episodes=list(episodes), resolution="2160p",
        share_code="NJPDgSDwYFF", raw_fields={"share_provider": "aliyun"},
    )
    c.source_rule = {"storage": "aliyun", "episodes_from": "message"}
    c.state = TaskState.FAILED
    c.ns("library")["manual_destination"] = {
        "id": "season", "drive_id": "drive", "path": "/沧元图 (2023) [tmdbid=229192]/Season 01",
        "mode": "exact", "provider": "aliyun",
    }
    c.ns("storage").update(provider="aliyun", stored_episodes=[list(p) for p in stored_episodes])
    return c


def _listing():
    rows = [{"id": f"s3-{ep}", "name": f"S03E{ep}.2160p.HQ.WEB-DL.H265.AAC.mp4",
             "size": 10_000 + ep, "share_path": "C沧元图/第三季"}
            for ep in range(70, 110)]
    rows += [{"id": f"s2-{ep}", "name": f"S02E{ep}.2160p.HQ.WEB-DL.H265.AAC.mp4",
              "size": 20_000 + ep, "share_path": "C沧元图/第二季"}
             for ep in range(31, 60)]
    rows.append({"id": "s2-67", "name": "S02E67.2160p.mp4", "size": 30_000,
                 "share_path": "C沧元图/东宁府的夏天（2026）"})
    return rows


class ContinuousSeasonRemapTest(unittest.TestCase):
    def test_remaps_only_requested_missing_episode(self):
        # Target Season 01 already has E70-E108 (continuous numbering).
        ctx = _ctx([(1, ep) for ep in range(70, 109)])
        selected = ShareStorage._select(ctx, _listing())
        self.assertEqual(selected["season"], 1)
        self.assertEqual(selected["episodes"], [109])
        self.assertEqual([(f["season"], f["episode"], f["id"]) for f in selected["files"]],
                         [(1, 109, "s3-109")])

    def test_no_remap_without_existing_target_overlap(self):
        ctx = _ctx([])
        with self.assertRaisesRegex(Exception, "分享内没有第 1 季的视频"):
            ShareStorage._select(ctx, _listing())

    def test_no_remap_when_two_source_seasons_overlap_target(self):
        ctx = _ctx([(1, ep) for ep in range(70, 109)])
        listing = _listing()
        listing.append({"id": "s2-80", "name": "S02E80.mp4", "size": 1,
                        "share_path": "C沧元图/第二季"})
        with self.assertRaisesRegex(Exception, "分享内没有第 1 季的视频"):
            ShareStorage._select(ctx, listing)


if __name__ == "__main__":
    unittest.main()
