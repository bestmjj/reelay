"""TMDB 补全：搜索打分、没有 key 时降级。"""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from reelay.core import runtime, secret_store, tmdb
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage
from reelay.plugins.tmdb_enrich import TmdbEnrich, search_kinds

from tests.fakes import message


REAL_DETAILS = tmdb.details  # 各用例默认把它替换成空结果（不联网）


class TestTmdbMatching(unittest.IsolatedAsyncioTestCase):
    RESULTS = [
        {"id": 1, "title": "完全不同的电影", "release_date": "2026-01-01"},
        {"id": 2, "title": "流浪地球2", "original_title": "流浪地球2", "release_date": "2023-01-22",
         "genre_ids": [878]},
    ]

    def setUp(self):
        tmdb._CACHE.clear()
        no_details = patch.object(tmdb, "details", return_value={})  # 测试不能联网
        no_details.start()
        self.addCleanup(no_details.stop)

    def test_details_reads_languages_cast_and_rating(self):
        data = {"original_language": "zh", "vote_average": 6.27,
                "spoken_languages": [{"iso_639_1": "cn"}, {"iso_639_1": "zh"}, {"iso_639_1": "xx"}],
                "credits": {"cast": [{"name": f"演员{i}", "order": 6 - i} for i in range(7)]}}
        with patch.object(tmdb, "_request", return_value=data) as request:  # 用真实的 details，只替换网络请求
            details = REAL_DETAILS("movie", 9, language="zh-CN", timeout=1)
        self.assertEqual(details, {"languages": ["国语", "粤语", "xx"], "cast": ["演员6", "演员5", "演员4", "演员3", "演员2"],
                                   "rating": 6.3})
        self.assertEqual(request.call_args.args[0], "/movie/9")

    def test_best_match_prefers_title_similarity_over_rank(self):
        with patch.object(tmdb, "_request", return_value={"results": self.RESULTS}):
            hit, candidates = tmdb.best_match("movie", "流浪地球2", 2023, language="zh-CN", timeout=1)
        self.assertEqual(hit["id"], 2)
        self.assertEqual(candidates[0]["id"], 2)

    def test_year_conflict_and_low_similarity_are_rejected(self):
        with patch.object(tmdb, "_request", return_value={"results": self.RESULTS}):
            self.assertIsNone(tmdb.best_match("movie", "流浪地球2", 2030, language="zh-CN", timeout=1)[0])
            self.assertIsNone(tmdb.best_match("movie", "毫不相干", None, language="zh-CN", timeout=1)[0])

    def test_results_are_cached(self):
        with patch.object(tmdb, "_request", return_value={"results": self.RESULTS}) as request:
            tmdb.search("movie", "流浪地球2", 2023, language="zh-CN", timeout=1)
            tmdb.search("movie", "流浪地球 2", 2023, language="zh-CN", timeout=1)
        self.assertEqual(request.call_count, 1)

    def test_base_url_from_system_config_is_used(self):
        # 系统配置 tmdb.base_url 在请求时读取，管理台改了立即生效
        seen = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"results": []}'

        with secret_store.override(tmdb_api_key="k"), runtime.scope({"tmdb": {"base_url": "https://tmdb.example/3"}}), \
                patch("urllib.request.urlopen", side_effect=lambda req, timeout: seen.append(req.full_url) or Resp()):
            tmdb.search("movie", "流浪地球2", 2023, language="zh-CN", timeout=1)
        self.assertTrue(seen[0].startswith("https://tmdb.example/3/search/movie?"))

    def test_anime_searches_tv_then_movie(self):
        self.assertEqual(search_kinds("anime", True), ["tv", "movie"])
        self.assertEqual(search_kinds("anime", False), ["movie", "tv"])
        self.assertEqual(search_kinds("movie", False), ["movie", "tv"])
        self.assertEqual(search_kinds(None, False), ["tv", "movie"])

    async def test_year_bonus_is_not_mislabeled_as_title_similarity(self):
        hit = {"id": 2, "title": "流浪地球2", "release_date": "2023-01-22",
               "_kind": "movie", "_score": 1.1}
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="流浪地球2",
                                    year=2023, media_type="movie", share_code="abc123")
        with secret_store.override(tmdb_api_key="k"), \
                patch.object(tmdb, "best_match", return_value=(hit, [hit])):
            await TmdbEnrich().run(ctx)
        trail = "\n".join(ctx.trail)
        self.assertIn("片名相似度 100%", trail)
        self.assertIn("综合匹配分 1.10", trail)
        self.assertIn("含同年加分", trail)

    async def test_unknown_type_searches_tv_and_movie_and_takes_the_closer_match(self):
        from reelay.providers.parser import _regex_parse
        share = "https://115.com/s/abc123?password=abcd"
        # 降级到规则解析时看不出是剧集：不猜电影
        ctx = message(text=f"🎬 嫁金钗 (2026) DV 60FPS\n{share}")
        ctx.parsed = _regex_parse(ctx)
        self.assertEqual((ctx.parsed.title, ctx.parsed.media_type), ("嫁金钗", None))
        for text in ("某剧 S01E05 4K", "某剧 全36集", "某剧 第 3 季"):
            self.assertEqual(_regex_parse(message(text=f"{text}\n{share}")).media_type, "tv", text)
        tv_hit = {"id": 7, "name": "嫁金钗", "first_air_date": "2026-09-01", "_kind": "tv", "_score": 1.1}
        movie_hit = {"id": 8, "title": "嫁金钗", "release_date": "2026-01-01", "_kind": "movie", "_score": 0.9}
        hits = {"tv": (tv_hit, [tv_hit]), "movie": (movie_hit, [movie_hit])}
        with secret_store.override(tmdb_api_key="k"), \
                patch.object(tmdb, "best_match", side_effect=lambda kind, *a, **k: hits[kind]) as match:
            await TmdbEnrich().run(ctx)
        self.assertEqual(sorted(call.args[0] for call in match.call_args_list), ["movie", "tv"])
        self.assertEqual((ctx.parsed.media_type, ctx.meta["tmdb"]["tmdbid"]), ("tv", 7))
        # AI 判为电影、电影搜不到而剧集能匹配上：改为剧集
        ctx = message(text=f"🎬 嫁金钗 (2026)\n{share}")
        ctx.parsed = ParsedResource(is_media=True, title="嫁金钗", year=2026, media_type="movie", share_code="abc123")
        hits["movie"] = (None, [])
        with secret_store.override(tmdb_api_key="k"), patch.object(tmdb, "best_match", side_effect=lambda kind, *a, **k: hits[kind]):
            await TmdbEnrich().run(ctx)
        self.assertEqual((ctx.parsed.media_type, ctx.meta["tmdb"]["kind"]), ("tv", "tv"))
        hits["movie"] = (movie_hit, [movie_hit])
        # 只有电影能匹配上
        ctx = message(text=f"某片 (2020)\n{share}")
        ctx.parsed = _regex_parse(ctx)
        hits["tv"] = (None, [])
        with secret_store.override(tmdb_api_key="k"), patch.object(tmdb, "best_match", side_effect=lambda kind, *a, **k: hits[kind]):
            await TmdbEnrich().run(ctx)
        self.assertEqual(ctx.parsed.media_type, "movie")

    async def test_year_batch_alias_uses_original_tmdb_first_air_year(self):
        original = {"id": 223911, "name": "仙逆", "first_air_date": "2023-09-25",
                    "_kind": "tv", "_score": 1.0}
        ctx = message()
        ctx.parsed = ParsedResource(
            is_media=True, title="仙逆 年番3", year=2026, season=3,
            media_type="anime", episodes=[21], share_code="abc123",
        )
        def match(kind, title, year, **kwargs):
            if title == "仙逆 年番3":
                return (None, [])
            if (kind, title, year) == ("tv", "仙逆", None):
                return (original, [original])
            return (None, [])
        with secret_store.override(tmdb_api_key="k"), \
                patch.object(tmdb, "best_match", side_effect=match) as called:
            await TmdbEnrich().run(ctx)
        self.assertEqual((ctx.parsed.title, ctx.parsed.year, ctx.parsed.season),
                         ("仙逆", 2023, 3))
        self.assertEqual(ctx.parsed.episodes, [21])
        self.assertEqual(ctx.parsed.raw_fields["tmdbid"], 223911)
        self.assertEqual(ctx.ns("tmdb")["seasonal_alias"]["to"], "仙逆")
        # Normal anime matching first tries tv + movie; fallback retries
        # the canonical TV name with no year restriction.
        self.assertEqual(called.call_count, 3)

    async def test_arc_subtitle_does_not_silently_change_series_identity(self):
        ctx = message()
        ctx.parsed = ParsedResource(
            is_media=True, title="凡人修仙传：慕兰之战", year=2026,
            media_type="anime", season=3, episodes=[1],
        )
        with secret_store.override(tmdb_api_key="k"), \
                patch.object(tmdb, "best_match", return_value=(None, [])) as lookup:
            await TmdbEnrich().run(ctx)
        self.assertEqual(ctx.parsed.title, "凡人修仙传：慕兰之战")
        self.assertEqual(lookup.call_count, 2)
        self.assertNotIn("seasonal_alias", ctx.ns("tmdb"))

    async def test_movie_match_keeps_ai_origin_country(self):
        with secret_store.override(tmdb_api_key="k"), \
                patch.object(tmdb, "_request", return_value={"results": self.RESULTS}):
            hook = TmdbEnrich()
            ctx = message()
            ctx.parsed = ParsedResource(is_media=True, title="流浪地球2", year=2023, media_type="movie",
                                        origin_country=["CN"])
            await hook.run(ctx)
        self.assertEqual((ctx.parsed.genre_ids, ctx.parsed.origin_country), ([878], ["CN"]))
        self.assertTrue(ctx.ns("tmdb")["matched"])

    # ---- 老剧出新一季：资源年份对不上首播年，但该剧确有某一季在这一年开播 ---- #
    TV_RESULTS = [{"id": 87007, "name": "武动乾坤", "first_air_date": "2019-01-27"},
                  {"id": 73078, "name": "武动乾坤", "first_air_date": "2018-08-07"}]
    TV_SEASONS = [{"season": 1, "air_date": "2019-01-27"}, {"season": 6, "air_date": "2025-11-20"},
                  {"season": 7, "air_date": "2026-11-29"}]

    def test_tv_candidate_with_season_in_resource_year_is_accepted(self):
        def tv_details(tv_id, **kwargs):
            # 同名真人剧（73078）没有 2026 年播出的季，不能被一起放行
            if tv_id == 87007:
                return {"seasons": self.TV_SEASONS}
            return {"seasons": [{"season": 1, "air_date": "2018-08-07"}]}

        with patch.object(tmdb, "_request", return_value={"results": self.TV_RESULTS}), \
                patch.object(tmdb, "tv_details", side_effect=tv_details):
            hit, _ = tmdb.best_match("tv", "武动乾坤", 2026, language="zh-CN", timeout=1)
        self.assertEqual(hit["id"], 87007)
        self.assertEqual(hit["_season_match"], {"season": 7, "year": 2026})
        self.assertAlmostEqual(hit["_score"], 1.1)

    def test_tv_candidate_without_matching_season_is_still_rejected(self):
        seasons = [{"season": 1, "air_date": "2019-01-27"}, {"season": 2, "air_date": "2020-07-12"}]
        with patch.object(tmdb, "_request", return_value={"results": self.TV_RESULTS}), \
                patch.object(tmdb, "tv_details", return_value={"seasons": seasons}) as detail:
            self.assertIsNone(tmdb.best_match("tv", "武动乾坤", 2026, language="zh-CN", timeout=1)[0])
        self.assertTrue(detail.called)

    def test_movie_never_uses_season_air_years(self):
        with patch.object(tmdb, "_request", return_value={"results": self.TV_RESULTS}), \
                patch.object(tmdb, "tv_details", return_value={"seasons": self.TV_SEASONS}) as detail:
            self.assertIsNone(tmdb.best_match("movie", "武动乾坤", 2026, language="zh-CN", timeout=1)[0])
        self.assertFalse(detail.called)

    async def test_season_year_match_is_logged_and_fills_canonical_year(self):
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="武动乾坤", year=2026, season=7,
                                    media_type="anime", episodes=[8], share_code="abc123")
        with secret_store.override(tmdb_api_key="k"), \
                patch.object(tmdb, "_request", return_value={"results": self.TV_RESULTS}), \
                patch.object(tmdb, "tv_details", return_value={"seasons": self.TV_SEASONS}):
            await TmdbEnrich().run(ctx)
        self.assertTrue(ctx.ns("tmdb")["matched"])
        self.assertEqual((ctx.meta["tmdb"]["tmdbid"], ctx.parsed.year, ctx.parsed.season),
                         (87007, 2019, 7))
        trail = "\n".join(ctx.trail)
        self.assertIn("TMDB 匹配：武动乾坤 (2019) tmdbid=87007", trail)
        self.assertIn("年份按第 7 季 2026 年开播匹配", trail)


class TestTmdbDegrade(unittest.TestCase):
    def test_no_key_pass_through(self):
        from reelay.plugins.tmdb_enrich import TmdbEnrich
        h = TmdbEnrich()
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="1", text="x"))
        ctx.parsed = ParsedResource(is_media=True, title="某片")
        self.assertTrue(asyncio.run(h.run(ctx)))            # 不阻断
        self.assertFalse(ctx.ns("tmdb")["matched"])  # 未匹配，沿用原标题
        self.assertEqual(ctx.parsed.title, "某片")


if __name__ == "__main__":
    unittest.main()
