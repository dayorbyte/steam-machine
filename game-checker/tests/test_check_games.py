#!/usr/bin/env python3
"""Unit tests for game-checker/check_games.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_games as cg


class FakeIgdbClient:
    def __init__(
        self,
        search_results: dict[str, list[dict]] | None = None,
        games: dict[int, dict] | None = None,
    ) -> None:
        self.search_results = search_results or {}
        self.games = games or {}
        self.calls: list[tuple] = []

    def search_games(self, title: str, limit: int = 10) -> list[dict]:
        self.calls.append(("search_games", title))
        return list(self.search_results.get(title, []))[:limit]

    def get_games_by_ids(self, igdb_ids: list[int] | tuple[int, ...]) -> dict[int, dict]:
        self.calls.append(("get_games_by_ids", tuple(igdb_ids)))
        return {int(i): self.games[int(i)] for i in igdb_ids if int(i) in self.games}

    def get_game(self, igdb_id: int) -> dict | None:
        self.calls.append(("get_game", igdb_id))
        return self.games.get(igdb_id)


class FakeHltbClient:
    def __init__(
        self,
        results: dict[str, list[cg.HltbResult]] | None = None,
        error: cg.HltbError | None = None,
    ) -> None:
        self.results = results or {}
        self.error = error
        self.calls: list[str] = []

    def search_game(self, title: str) -> list[cg.HltbResult]:
        self.calls.append(title)
        if self.error is not None:
            raise self.error
        return list(self.results.get(title, []))


def _make_row(
    name: str,
    *,
    status: str | None = "New",
    own: str | None = "No",
    platforms: tuple[str, ...] = ("Switch",),
    length: float | None = None,
    igdb_ids: tuple[int, ...] = (),
    igdb_manual: bool = False,
) -> cg.GameRow:
    return cg.GameRow(
        page_id="page-abc",
        url="https://app.notion.com/p/pageabc",
        name=name,
        status=status,
        own=own,
        platforms=platforms,
        length=length,
        igdb_ids=igdb_ids,
        igdb_manual=igdb_manual,
    )


class TestTitleAndPlatformHelpers(unittest.TestCase):
    def test_clean_game_title(self) -> None:
        cases = [
            ("Adventures of Elliot (June 18)", "Adventures of Elliot"),
            ("Beast of Reincarnation (Aug 4)", "Beast of Reincarnation"),
            ("Assassin\u2019s Creed Mirage", "Assassin's Creed Mirage"),
            ("<b>Atelier Ryza: Ever Darkness & the Secret Hideout</b>", "Atelier Ryza: Ever Darkness & the Secret Hideout"),
            ("Advance Wars 1+2: Re-boot Camp", "Advance Wars 1+2: Re-boot Camp"),
            ("Baldur's Gate 3", "Baldur's Gate 3"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(cg.clean_game_title(raw), expected)

    def test_map_igdb_platforms_backcompat_and_strict(self) -> None:
        # PS4 (48), Switch 1 (130), PC (6), Mac (14), iOS (39), Web (82)
        raw = [48, 130, 6, 14, 39, 82]
        self.assertEqual(
            cg.map_igdb_platforms(raw, include_backcompat=True),
            ("Web", "iOS", "Mac", "PS5", "Switch", "PC"),
        )
        self.assertEqual(
            cg.map_igdb_platforms(raw, include_backcompat=False),
            ("Web", "iOS", "Mac", "PC"),
        )
        # Native PS5 (167) and Switch 2 (508) always map even in strict mode
        self.assertEqual(
            cg.map_igdb_platforms([167, 508], include_backcompat=False),
            ("PS5", "Switch"),
        )

    def test_merge_platforms_preserves_manual_and_orders_cleanly(self) -> None:
        self.assertEqual(
            cg.merge_platforms(("Mac",), ("PC", "PS5", "Mac")),
            ("Mac", "PS5", "PC"),
        )
        self.assertEqual(
            cg.merge_platforms(("Mac",), (), mark_error=True),
            ("Mac", "Error"),
        )
        self.assertEqual(
            cg.merge_platforms(("Mac", "Error"), ("PC",), clear_error=True),
            ("Mac", "PC"),
        )

    def test_parse_igdb_ids_and_fallback_queries(self) -> None:
        self.assertEqual(cg.parse_igdb_ids("89828, 206320, 89828"), (89828, 206320))
        self.assertEqual(cg.parse_igdb_ids(""), ())
        self.assertEqual(cg.parse_igdb_ids(119171), (119171,))
        self.assertIn("Blake Manor", cg.build_fallback_search_queries("The S\u00e9ance of Blake Manor"))
        self.assertIn("Kena", cg.build_fallback_search_queries("Kena (first in series)"))

    def test_seconds_to_half_hours(self) -> None:
        self.assertIsNone(cg.seconds_to_half_hours(0))
        self.assertEqual(cg.seconds_to_half_hours(52200), 14.5)  # 14.5h
        self.assertEqual(cg.seconds_to_half_hours(43200), 12)    # 12.0h -> int 12
        self.assertEqual(cg.seconds_to_half_hours(600), 0.5)     # clamp tiny positive to 0.5


class TestIgdbAndHltbMatching(unittest.TestCase):
    def test_igdb_prefers_main_game_with_platform_overlap_over_dlc(self) -> None:
        main_game = {
            "id": 119171,
            "name": "Baldur's Gate 3",
            "slug": "baldurs-gate-3",
            "category": 0,
            "platforms": [6, 14, 167],  # PC, Mac, PS5
            "first_release_date": 1691020800,
            "total_rating_count": 1500,
        }
        dlc = {
            "id": 250000,
            "name": "Baldur's Gate 3: Digital Deluxe Edition DLC",
            "slug": "bg3-dlc",
            "category": 1,
            "platforms": [6, 14, 167],
            "total_rating_count": 10,
        }
        igdb = FakeIgdbClient(search_results={"Baldur's Gate 3": [dlc, main_game]})
        ranked = cg.search_and_rank_igdb(igdb, "Baldur's Gate 3", ("Mac",))
        chosen = cg.choose_confident_igdb_candidate(ranked)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen.igdb_id, 119171)
        self.assertEqual(chosen.mapped_platforms, ("Mac", "PS5", "PC"))

    def test_repeated_word_title_does_not_false_match_single_word(self) -> None:
        single_map = {
            "id": 254820,
            "name": "Map",
            "slug": "map",
            "category": 0,
            "platforms": [6],
            "total_rating_count": 5,
        }
        igdb = FakeIgdbClient(search_results={"Map Map": [single_map]})
        ranked = cg.search_and_rank_igdb(igdb, "Map Map", ("PC",))
        self.assertIsNone(cg.choose_confident_igdb_candidate(ranked))

    def test_accent_normalized_title_matches_and_falls_back_to_ascii_query(self) -> None:
        roki = {
            "id": 120001,
            "name": "R\u00f6ki",
            "slug": "roki",
            "category": 0,
            "platforms": [6, 130],
            "total_rating_count": 120,
        }
        seance = {
            "id": 290001,
            "name": "The Seance of Blake Manor",
            "slug": "the-seance-of-blake-manor",
            "category": 0,
            "platforms": [6],
            "total_rating_count": 50,
        }
        igdb = FakeIgdbClient(
            search_results={
                "Roki": [roki],
                "The Seance of Blake Manor": [seance],
            }
        )
        chosen_roki = cg.choose_confident_igdb_candidate(
            cg.search_and_rank_igdb(igdb, "Roki", ("Switch",))
        )
        self.assertIsNotNone(chosen_roki)
        assert chosen_roki is not None
        self.assertEqual(chosen_roki.igdb_id, 120001)

        chosen_seance = cg.choose_confident_igdb_candidate(
            cg.search_and_rank_igdb(igdb, "The S\u00e9ance of Blake Manor", ("PC",))
        )
        self.assertIsNotNone(chosen_seance)
        assert chosen_seance is not None
        self.assertEqual(chosen_seance.igdb_id, 290001)

    def test_parse_hltb_search_response(self) -> None:
        payload = {
            "data": [
                {
                    "game_id": 83145,
                    "game_name": "Chained Echoes",
                    "comp_main": 122400,
                    "comp_plus": 162000,  # 45h
                    "comp_100": 205200,
                    "release_world": 2022,
                },
                {
                    "game_id": 99999,
                    "game_name": "Chained Echoes: Ashes of Elrant",
                    "comp_main": 18000,
                    "comp_plus": 25200,
                    "comp_100": 36000,
                    "release_world": 2025,
                },
            ]
        }
        results = cg.parse_hltb_search_response("Chained Echoes", payload)
        best = cg.choose_best_hltb_match(results)
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.game_id, 83145)
        self.assertEqual(cg.seconds_to_half_hours(best.comp_plus_sec), 45)


class TestPlanGameUpdate(unittest.TestCase):
    def setUp(self) -> None:
        self.now = "2026-12-03T08:15:00-05:00"

    def test_enriches_platforms_and_hltb_length_in_one_pass(self) -> None:
        igdb = FakeIgdbClient(
            search_results={
                "Baldur's Gate 3": [
                    {
                        "id": 119171,
                        "name": "Baldur's Gate 3",
                        "slug": "baldurs-gate-3",
                        "category": 0,
                        "platforms": [6, 14, 167],
                        "total_rating_count": 1500,
                    }
                ]
            }
        )
        hltb = FakeHltbClient(
            results={
                "Baldur's Gate 3": [
                    cg.HltbResult(
                        game_id=68033,
                        game_name="Baldur's Gate 3",
                        comp_main_sec=252000,
                        comp_plus_sec=396000,  # 110h
                        comp_100_sec=612000,
                        release_year=2023,
                        similarity=1.0,
                    )
                ]
            }
        )
        row = _make_row("Baldur's Gate 3", platforms=("Mac",), length=None, igdb_ids=())
        plan = cg.plan_game_update(row, igdb=igdb, hltb=hltb, now_iso=self.now)

        self.assertEqual(plan.errors, ())
        self.assertEqual(
            plan.properties_patch["IGDB IDs"],
            {"rich_text": [{"type": "text", "text": {"content": "119171"}}]},
        )
        self.assertEqual(
            plan.properties_patch["Platform"],
            {"multi_select": [{"name": "Mac"}, {"name": "PS5"}, {"name": "PC"}]},
        )
        self.assertEqual(plan.properties_patch["Length"], {"number": 110})

    def test_multiple_igdb_ids_union_platforms_and_clear_error_tag(self) -> None:
        igdb = FakeIgdbClient(
            games={
                89828: {"id": 89828, "name": "Chrono Trigger", "platforms": [39]},  # iOS
                206320: {"id": 206320, "name": "Chrono Trigger", "platforms": [6]},  # PC
            }
        )
        row = _make_row(
            "Chrono Trigger",
            platforms=("iOS", "Error"),
            length=27,
            igdb_ids=(89828, 206320),
        )
        plan = cg.plan_game_update(
            row, igdb=igdb, hltb=None, now_iso=self.now, refresh_platforms=True
        )
        self.assertEqual(plan.errors, ())
        self.assertEqual(
            plan.properties_patch["Platform"],
            {"multi_select": [{"name": "iOS"}, {"name": "PC"}]},
        )

    def test_unmatched_game_adds_error_platform_tag(self) -> None:
        igdb = FakeIgdbClient(search_results={"Lion Killer": []})
        row = _make_row("Lion Killer", platforms=("Web",), length=5, igdb_ids=())
        plan = cg.plan_game_update(row, igdb=igdb, hltb=None, now_iso=self.now)
        self.assertEqual(len(plan.errors), 1)
        self.assertEqual(
            plan.properties_patch["Platform"],
            {"multi_select": [{"name": "Web"}, {"name": "Error"}]},
        )

    def test_manual_igdb_id_zero_skips_igdb_and_clears_error_tag(self) -> None:
        igdb = FakeIgdbClient()
        row = _make_row(
            "Lion Killer",
            platforms=("Web", "Error"),
            length=5,
            igdb_ids=(),
            igdb_manual=True,
        )
        plan = cg.plan_game_update(row, igdb=igdb, hltb=None, now_iso=self.now)
        self.assertEqual(igdb.calls, [])
        self.assertEqual(plan.errors, ())
        self.assertEqual(
            plan.properties_patch["Platform"],
            {"multi_select": [{"name": "Web"}]},
        )

    def test_parse_and_validate_agy_output_enforces_allowlist_and_confidence(self) -> None:
        records = [
            {
                "page_id": "p1",
                "candidates": [
                    {
                        "igdb_id": 89828,
                        "related_editions": [{"igdb_id": 206320}],
                    }
                ],
            },
            {
                "page_id": "p2",
                "candidates": [{"igdb_id": 100, "related_editions": []}],
            },
        ]
        agy_stdout = json.dumps(
            {
                "status": "SUCCESS",
                "structured_output": {
                    "resolutions": [
                        {
                            "page_id": "p1",
                            "igdb_ids": [89828, 206320, 999999],  # 999999 hallucinated -> stripped
                            "confidence": "high",
                            "reason": "iOS + PC ports",
                        },
                        {
                            "page_id": "p2",
                            "igdb_ids": [100],
                            "confidence": "low",  # low confidence -> ignored
                            "reason": "uncertain",
                        },
                    ]
                },
            }
        )
        resolved = cg.parse_and_validate_agy_output(agy_stdout, records)
        self.assertEqual(resolved, {"p1": ((89828, 206320), "iOS + PC ports")})

    def test_skips_hltb_when_length_already_present_or_not_out(self) -> None:
        igdb = FakeIgdbClient(games={100: {"id": 100, "name": "Test", "platforms": [130]}})
        hltb = FakeHltbClient()

        row_with_len = _make_row("Celeste", platforms=("Switch",), length=14.5, igdb_ids=(100,))
        cg.plan_game_update(row_with_len, igdb=igdb, hltb=hltb, now_iso=self.now)
        self.assertEqual(hltb.calls, [])

        row_not_out = _make_row("Beast of Reincarnation (Aug 4)", own="Not Out", platforms=("PS5",), length=None, igdb_ids=(100,))
        cg.plan_game_update(row_not_out, igdb=igdb, hltb=hltb, now_iso=self.now)
        self.assertEqual(hltb.calls, [])

    def test_hltb_block_logs_error_and_does_not_fallback_to_igdb(self) -> None:
        igdb = FakeIgdbClient(
            games={119171: {"id": 119171, "name": "Baldur's Gate 3", "platforms": [6, 14, 167]}}
        )
        hltb = FakeHltbClient(
            error=cg.HltbError("http_403", "HowLongToBeat returned HTTP 403", fatal_for_run=True)
        )
        row = _make_row("Baldur's Gate 3", platforms=("Mac",), length=None, igdb_ids=(119171,))
        plan = cg.plan_game_update(
            row, igdb=igdb, hltb=hltb, now_iso=self.now, refresh_platforms=True
        )

        # Platform still updates from IGDB, Length is NOT set, error is recorded
        self.assertIn("Platform", plan.properties_patch)
        self.assertNotIn("Length", plan.properties_patch)
        self.assertEqual(len(plan.errors), 1)
        self.assertEqual(plan.errors[0].source, "hltb")
        self.assertEqual(plan.errors[0].error_type, "http_403")
        self.assertTrue(plan.errors[0].details.get("fatal_for_run"))

    def test_hltb_missing_main_plus_extras_logs_error(self) -> None:
        hltb = FakeHltbClient(
            results={
                "Constance": [
                    cg.HltbResult(
                        game_id=12345,
                        game_name="Constance",
                        comp_main_sec=36000,
                        comp_plus_sec=0,
                        comp_100_sec=0,
                        release_year=2025,
                        similarity=1.0,
                    )
                ]
            }
        )
        row = _make_row("Constance", platforms=("Switch",), length=None, igdb_ids=(999,))
        plan = cg.plan_game_update(row, igdb=None, hltb=hltb, now_iso=self.now)
        self.assertNotIn("Length", plan.properties_patch)
        self.assertEqual(len(plan.errors), 1)
        self.assertEqual(plan.errors[0].error_type, "missing_main_plus_extras")


class TestErrorLoggerAndNotionParser(unittest.TestCase):
    def test_error_logger_writes_valid_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "state" / "errors.jsonl"
            logger = cg.ErrorLogger(log_path)
            logger.write(
                [
                    cg.ErrorRecord(
                        timestamp="2026-12-03T08:15:00-05:00",
                        source="hltb",
                        error_type="http_403",
                        game_name="Cairn",
                        page_id="p1",
                        notion_url="https://app.notion.com/p/p1",
                        message="blocked",
                        details={"fatal_for_run": True},
                    )
                ]
            )
            lines = log_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            parsed = json.loads(lines[0])
            self.assertEqual(parsed["source"], "hltb")
            self.assertEqual(parsed["error_type"], "http_403")
            self.assertEqual(parsed["game_name"], "Cairn")

    def test_parse_notion_game_page(self) -> None:
        raw = {
            "id": "6c8253ec-adb9-4276-a8bd-749020680290",
            "url": "https://app.notion.com/p/6c8253ecadb94276a8bd749020680290",
            "properties": {
                "Name": {"title": [{"plain_text": "Baldur's Gate 3"}]},
                "Status": {"select": {"name": "New"}},
                "Own": {"select": {"name": "No"}},
                "Platform": {"multi_select": [{"name": "Mac"}]},
                "Length": {"number": 110},
                "IGDB IDs": {"rich_text": [{"plain_text": "89828, 206320"}]},
                "Notes": {"rich_text": []},
            },
        }
        row = cg.parse_notion_game_page(raw)
        self.assertEqual(row.name, "Baldur's Gate 3")
        self.assertEqual(row.status, "New")
        self.assertEqual(row.own, "No")
        self.assertEqual(row.platforms, ("Mac",))
        self.assertEqual(row.length, 110.0)
        self.assertEqual(row.igdb_ids, (89828, 206320))
        self.assertFalse(row.igdb_manual)

        raw_manual = {
            **raw,
            "properties": {
                **raw["properties"],
                "IGDB IDs": {"rich_text": [{"plain_text": "0"}]},
            },
        }
        manual_row = cg.parse_notion_game_page(raw_manual)
        self.assertTrue(manual_row.igdb_manual)
        self.assertEqual(manual_row.igdb_ids, ())


if __name__ == "__main__":
    unittest.main()
