#!/usr/bin/env python3
"""Unit tests for tv-checker/check_shows.py."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_shows as cs


class FakeTmdbClient:
    """In-memory stub for TmdbClient used in unit tests."""

    def __init__(
        self,
        search_results: dict[str, list[dict]] | None = None,
        tv_details: dict[int, dict] | None = None,
        season_details: dict[tuple[int, int], dict | None] | None = None,
    ) -> None:
        self.search_results = search_results or {}
        self.tv_details = tv_details or {}
        self.season_details = season_details or {}
        self.calls: list[tuple] = []

    def search_tv(self, query: str) -> list[dict]:
        self.calls.append(("search_tv", query))
        return list(self.search_results.get(query, []))

    def get_tv_details(self, tmdb_id: int) -> dict:
        self.calls.append(("get_tv_details", tmdb_id))
        return self.tv_details[tmdb_id]

    def get_season_details(self, tmdb_id: int, season_number: int) -> dict | None:
        self.calls.append(("get_season_details", tmdb_id, season_number))
        return self.season_details.get((tmdb_id, season_number))


def _make_row(
    name: str,
    status: str | None = "Awaiting",
    service: str | None = "Apple TV+",
    premiere_date: dt.date | None = None,
    next_check_date: dt.date | None = None,
    tmdb_id: int | None = None,
) -> cs.ShowRow:
    return cs.ShowRow(
        page_id="page-123",
        url="https://app.notion.com/p/page123",
        name=name,
        status=status,
        service=service,
        notes="",
        premiere_date=premiere_date,
        next_check_date=next_check_date,
        tmdb_id=tmdb_id,
    )


def _make_tv(
    tmdb_id: int,
    name: str,
    *,
    status: str = "Returning Series",
    networks: list[str] | None = None,
    us_flatrate: list[str] | None = None,
    seasons: list[dict] | None = None,
    first_air_date: str | None = "2023-01-01",
    next_episode_to_air: dict | None = None,
    popularity: float = 50.0,
    vote_count: int = 200,
) -> dict:
    return {
        "id": tmdb_id,
        "name": name,
        "original_name": name,
        "status": status,
        "first_air_date": first_air_date,
        "popularity": popularity,
        "vote_count": vote_count,
        "networks": [{"name": n} for n in (networks or [])],
        "watch/providers": {
            "results": {
                "US": {
                    "flatrate": [{"provider_name": p} for p in (us_flatrate or [])],
                }
            }
        },
        "seasons": seasons or [],
        "next_episode_to_air": next_episode_to_air,
    }


class TestTitleParsing(unittest.TestCase):
    def test_real_notion_titles(self) -> None:
        cases = [
            ("Widow\u2019s Bay (S2)", "Awaiting", "Widow's Bay", 2, True),
            ("Below", "Not Out", "Below", 1, False),
            ("Silo (S3, July 3)", "Awaiting", "Silo", 3, True),
            ("Paradise (S3, Winter 2027)", "Awaiting", "Paradise", 3, True),
            ("Red Eye (S3, TBD)", "Awaiting", "Red Eye", 3, True),
            ("Lincoln Lawyer (S5, TBD)", "Awaiting", "Lincoln Lawyer", 5, True),
            ("The Day of the Jackal (S2, late 2026)", "Awaiting", "The Day of the Jackal", 2, True),
            ("The Rainmaker (Fall 2026+)", "Awaiting", "The Rainmaker", None, False),
            ("Platonic (S3, TBD)", "Awaiting", "Platonic", 3, True),
            ("Loot (S4, not renewed)", "Awaiting", "Loot", 4, True),
            ("Man on the Inside (S3,TBD)", "Awaiting", "Man on the Inside", 3, True),
            ("Crime Scene Kitchen (S4, Winter 2027)", "Awaiting", "Crime Scene Kitchen", 4, True),
            ("Pluribus (S2, 2027)", "Awaiting", "Pluribus", 2, True),
            ("Night Agent (S4, early 2027)", "Awaiting", "Night Agent", 4, True),
            ("Fisk (S4, late 2027)", "Awaiting", "Fisk", 4, True),
            ("<b>Mr and Mrs Smith (S2, 2027)</b>", "Awaiting", "Mr and Mrs Smith", 2, True),
            ("Only Murders (S6, TBD)", "Awaiting", "Only Murders", 6, True),
            ("Dark Matter (S3, Late 2027)", "Awaiting", "Dark Matter", 3, True),
            ("Down cemetery Road", "Awaiting", "Down cemetery Road", None, False),
            ("Deadloch (S3, not renewed)", "Awaiting", "Deadloch", 3, True),
            ("Ted Lasso (S5, TBD)", "Awaiting", "Ted Lasso", 5, True),
            ("The Mighty Nein (S2, TBD)", "Awaiting", "The Mighty Nein", 2, True),
            ("Vox Machina (S5, TBD)", "Awaiting", "Vox Machina", 5, True),
            ("Lupin (Part 4, Fall 2026)", "Awaiting", "Lupin", 4, True),
            ("The Office (US) (S2, TBD)", "Awaiting", "The Office (US)", 2, True),
        ]
        for raw, status, expected_title, expected_season, expected_explicit in cases:
            with self.subTest(raw=raw):
                parsed = cs.parse_show_title(raw, status)
                self.assertEqual(parsed.clean_title, expected_title)
                self.assertEqual(parsed.target_season, expected_season)
                self.assertEqual(parsed.is_explicit_season, expected_explicit)


class TestTmdbMatching(unittest.TestCase):
    def test_dark_matter_disambiguates_apple_tv_over_syfy(self) -> None:
        apple_dm = _make_tv(
            196322,
            "Dark Matter",
            status="Returning Series",
            networks=["Apple TV+"],
            seasons=[
                {"season_number": 1, "air_date": "2024-05-08"},
                {"season_number": 2, "air_date": "2026-06-01"},
            ],
            first_air_date="2024-05-08",
            popularity=80.0,
        )
        syfy_dm = _make_tv(
            62425,
            "Dark Matter",
            status="Ended",
            networks=["Syfy"],
            seasons=[
                {"season_number": 1, "air_date": "2015-06-12"},
                {"season_number": 2, "air_date": "2016-07-01"},
                {"season_number": 3, "air_date": "2017-06-09"},
            ],
            first_air_date="2015-06-12",
            popularity=45.0,
        )
        tmdb = FakeTmdbClient(
            search_results={"Dark Matter": [{"id": 62425}, {"id": 196322}]},
            tv_details={196322: apple_dm, 62425: syfy_dm},
        )
        parsed = cs.parse_show_title("Dark Matter (S3, Late 2027)", "Awaiting")
        candidates = cs.search_and_rank_candidates(tmdb, parsed, "Apple TV+")
        chosen = cs.choose_confident_candidate(candidates)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen.tmdb_id, 196322)

    def test_shorthand_titles_match_confidently_with_service(self) -> None:
        omitb = _make_tv(
            107113,
            "Only Murders in the Building",
            networks=["Hulu"],
            seasons=[{"season_number": i, "air_date": f"202{i}-08-01"} for i in range(1, 6)],
        )
        vox = _make_tv(
            135934,
            "The Legend of Vox Machina",
            networks=["Prime Video"],
            seasons=[{"season_number": i, "air_date": f"202{i+1}-01-20"} for i in range(1, 5)],
        )
        csk = _make_tv(
            124912,
            "Crime Scene Kitchen",
            networks=["FOX"],
            us_flatrate=["Hulu"],
            seasons=[
                {"season_number": 1, "air_date": "2021-05-26"},
                {"season_number": 2, "air_date": "2023-06-05"},
                {"season_number": 3, "air_date": "2024-09-26"},
            ],
        )
        tmdb = FakeTmdbClient(
            search_results={
                "Only Murders": [{"id": 107113}],
                "Vox Machina": [{"id": 135934}],
                "Crime Scene Kitchen": [{"id": 124912}],
            },
            tv_details={107113: omitb, 135934: vox, 124912: csk},
        )

        for raw, svc, expected_id in [
            ("Only Murders (S6, TBD)", "Hulu", 107113),
            ("Vox Machina (S5, TBD)", "Prime Video", 135934),
            ("Crime Scene Kitchen (S4, Winter 2027)", "Hulu", 124912),
        ]:
            parsed = cs.parse_show_title(raw, "Awaiting")
            chosen = cs.choose_confident_candidate(cs.search_and_rank_candidates(tmdb, parsed, svc))
            self.assertIsNotNone(chosen, f"Expected confident match for {raw}")
            assert chosen is not None
            self.assertEqual(chosen.tmdb_id, expected_id)

    def test_unreleased_single_word_does_not_false_match_below_deck(self) -> None:
        below_deck = _make_tv(
            56614,
            "Below Deck",
            networks=["Bravo"],
            seasons=[{"season_number": i, "air_date": "2013-07-01"} for i in range(1, 12)],
        )
        tmdb = FakeTmdbClient(
            search_results={"Below": [{"id": 56614}]},
            tv_details={56614: below_deck},
        )
        parsed = cs.parse_show_title("Below", "Not Out")
        chosen = cs.choose_confident_candidate(cs.search_and_rank_candidates(tmdb, parsed, "Netflix"))
        self.assertIsNone(chosen)


class TestPlanRowUpdate(unittest.TestCase):
    def setUp(self) -> None:
        self.today = dt.date(2026, 12, 2)

    def test_backfill_unset_next_check_and_tbd_moves_forward_7_days(self) -> None:
        csk = _make_tv(
            124912,
            "Crime Scene Kitchen",
            networks=["FOX"],
            us_flatrate=["Hulu"],
            seasons=[
                {"season_number": 1, "air_date": "2021-05-26"},
                {"season_number": 2, "air_date": "2023-06-05"},
                {"season_number": 3, "air_date": "2024-09-26"},
            ],
        )
        tmdb = FakeTmdbClient(
            search_results={"Crime Scene Kitchen": [{"id": 124912}]},
            tv_details={124912: csk},
        )
        row = _make_row("Crime Scene Kitchen (S4, Winter 2027)", status="Awaiting", service="Hulu")
        plan = cs.plan_row_update(row, tmdb, self.today, recheck_days=7)

        self.assertEqual(plan.action, "tbd")
        self.assertEqual(plan.properties_patch["TMDB ID"], {"number": 124912})
        self.assertEqual(plan.properties_patch["Next Check Date"], {"date": {"start": "2026-12-09"}})
        self.assertNotIn("Status", plan.properties_patch)
        self.assertNotIn("Premiere Date", plan.properties_patch)

    def test_future_concrete_date_sets_premiere_and_next_check(self) -> None:
        silo = _make_tv(
            125988,
            "Silo",
            networks=["Apple TV+"],
            seasons=[
                {"season_number": 0, "air_date": "2023-05-01"},
                {"season_number": 1, "air_date": "2023-05-05"},
                {"season_number": 2, "air_date": "2024-11-15"},
                {"season_number": 3, "air_date": "2027-07-03"},
            ],
        )
        tmdb = FakeTmdbClient(tv_details={125988: silo})
        row = _make_row("Silo (S3, July 3)", status="Awaiting", service="Apple TV+", tmdb_id=125988)
        plan = cs.plan_row_update(row, tmdb, self.today)

        self.assertEqual(plan.action, "scheduled")
        self.assertEqual(plan.properties_patch["Premiere Date"], {"date": {"start": "2027-07-03"}})
        self.assertEqual(plan.properties_patch["Next Check Date"], {"date": {"start": "2027-07-03"}})
        self.assertNotIn("Status", plan.properties_patch)

    def test_released_show_clears_status_and_next_check_date(self) -> None:
        silo = _make_tv(
            125988,
            "Silo",
            networks=["Apple TV+"],
            seasons=[
                {"season_number": 1, "air_date": "2023-05-05"},
                {"season_number": 2, "air_date": "2024-11-15"},
                {"season_number": 3, "air_date": "2026-12-02"},
            ],
        )
        tmdb = FakeTmdbClient(tv_details={125988: silo})
        row = _make_row(
            "Silo (S3)",
            status="Awaiting",
            service="Apple TV+",
            premiere_date=dt.date(2026, 12, 2),
            next_check_date=dt.date(2026, 12, 2),
            tmdb_id=125988,
        )
        plan = cs.plan_row_update(row, tmdb, self.today)

        self.assertEqual(plan.action, "released")
        self.assertEqual(plan.properties_patch["Status"], {"select": None})
        self.assertEqual(plan.properties_patch["Next Check Date"], {"date": None})
        # Premiere Date already matched, so no redundant patch required
        self.assertNotIn("Premiere Date", plan.properties_patch)

    def test_not_out_season_1_releases_when_premiere_arrives(self) -> None:
        below = _make_tv(
            999001,
            "Below",
            networks=["Netflix"],
            seasons=[{"season_number": 1, "air_date": "2026-12-01"}],
            first_air_date="2026-12-01",
        )
        tmdb = FakeTmdbClient(tv_details={999001: below})
        row = _make_row("Below", status="Not Out", service="Netflix", tmdb_id=999001)
        plan = cs.plan_row_update(row, tmdb, self.today)

        self.assertEqual(plan.action, "released")
        self.assertEqual(plan.properties_patch["Premiere Date"], {"date": {"start": "2026-12-01"}})
        self.assertEqual(plan.properties_patch["Status"], {"select": None})

    def test_season_detail_episode_1_fallback_when_season_air_date_null(self) -> None:
        show = _make_tv(
            55501,
            "Pluribus",
            networks=["Apple TV+"],
            seasons=[
                {"season_number": 1, "air_date": "2025-11-07"},
                {"season_number": 2, "air_date": None},
            ],
        )
        tmdb = FakeTmdbClient(
            tv_details={55501: show},
            season_details={
                (55501, 2): {
                    "season_number": 2,
                    "air_date": None,
                    "episodes": [{"episode_number": 1, "air_date": "2027-03-19"}],
                }
            },
        )
        row = _make_row("Pluribus (S2, 2027)", status="Awaiting", service="Apple TV+", tmdb_id=55501)
        plan = cs.plan_row_update(row, tmdb, self.today)

        self.assertEqual(plan.action, "scheduled")
        self.assertEqual(plan.properties_patch["Premiere Date"], {"date": {"start": "2027-03-19"}})

    def test_awaiting_without_season_does_not_falsely_release_past_s1(self) -> None:
        rainmaker = _make_tv(
            77701,
            "The Rainmaker",
            networks=["USA Network"],
            us_flatrate=["Peacock"],
            seasons=[{"season_number": 1, "air_date": "2025-08-15"}],
        )
        tmdb = FakeTmdbClient(tv_details={77701: rainmaker})
        row = _make_row("The Rainmaker (Fall 2026+)", status="Awaiting", service="Peacock", tmdb_id=77701)
        plan = cs.plan_row_update(row, tmdb, self.today)

        self.assertEqual(plan.action, "tbd")
        self.assertEqual(plan.properties_patch["Next Check Date"], {"date": {"start": "2026-12-09"}})
        self.assertNotIn("Status", plan.properties_patch)
        self.assertTrue(any("(S2)" in h for h in plan.hints))

    def test_awaiting_without_season_picks_future_s2_and_releases_when_arrived(self) -> None:
        rainmaker = _make_tv(
            77701,
            "The Rainmaker",
            seasons=[
                {"season_number": 1, "air_date": "2025-08-15"},
                {"season_number": 2, "air_date": "2027-01-15"},
            ],
        )
        tmdb = FakeTmdbClient(tv_details={77701: rainmaker})
        row = _make_row("The Rainmaker (Fall 2026+)", status="Awaiting", service="Peacock", tmdb_id=77701)
        plan = cs.plan_row_update(row, tmdb, self.today)
        self.assertEqual(plan.action, "scheduled")
        self.assertEqual(plan.properties_patch["Premiere Date"], {"date": {"start": "2027-01-15"}})

        # Now fast-forward to 2027-01-15 with Premiere Date recorded
        row_on_day = _make_row(
            "The Rainmaker (Fall 2026+)",
            status="Awaiting",
            service="Peacock",
            premiere_date=dt.date(2027, 1, 15),
            next_check_date=dt.date(2027, 1, 15),
            tmdb_id=77701,
        )
        plan_day = cs.plan_row_update(row_on_day, tmdb, dt.date(2027, 1, 15))
        self.assertEqual(plan_day.action, "released")
        self.assertEqual(plan_day.properties_patch["Status"], {"select": None})
        self.assertEqual(plan_day.properties_patch["Next Check Date"], {"date": None})

    def test_skips_when_next_check_date_in_future(self) -> None:
        tmdb = FakeTmdbClient()
        row = _make_row(
            "Silo (S3)",
            status="Awaiting",
            next_check_date=dt.date(2026, 12, 9),
            tmdb_id=125988,
        )
        plan = cs.plan_row_update(row, tmdb, self.today)
        self.assertEqual(plan.action, "skip")
        self.assertEqual(plan.properties_patch, {})
        self.assertEqual(tmdb.calls, [])

    def test_delay_caught_on_scheduled_premiere_day(self) -> None:
        show = _make_tv(
            125988,
            "Silo",
            seasons=[{"season_number": 3, "air_date": "2027-02-10"}],
        )
        tmdb = FakeTmdbClient(tv_details={125988: show})
        row = _make_row(
            "Silo (S3)",
            status="Awaiting",
            premiere_date=dt.date(2026, 12, 2),
            next_check_date=dt.date(2026, 12, 2),
            tmdb_id=125988,
        )
        plan = cs.plan_row_update(row, tmdb, self.today)
        self.assertEqual(plan.action, "scheduled")
        self.assertEqual(plan.properties_patch["Premiere Date"], {"date": {"start": "2027-02-10"}})
        self.assertEqual(plan.properties_patch["Next Check Date"], {"date": {"start": "2027-02-10"}})
        self.assertNotIn("Status", plan.properties_patch)

    def test_unmatched_sets_next_check_today_by_default_and_advances_with_flag(self) -> None:
        tmdb = FakeTmdbClient(search_results={"Below": []})
        row = _make_row("Below", status="Not Out", service="Netflix")

        plan_default = cs.plan_row_update(row, tmdb, self.today, recheck_days=7, advance_unmatched=False)
        self.assertEqual(plan_default.action, "unmatched")
        self.assertEqual(plan_default.properties_patch, {"Next Check Date": {"date": {"start": "2026-12-02"}}})

        plan_adv = cs.plan_row_update(row, tmdb, self.today, recheck_days=7, advance_unmatched=True)
        self.assertEqual(plan_adv.action, "unmatched")
        self.assertEqual(plan_adv.properties_patch, {"Next Check Date": {"date": {"start": "2026-12-09"}}})

    def test_backfill_only_sets_today_without_tmdb_calls(self) -> None:
        tmdb = FakeTmdbClient()
        unset_row = _make_row("Below", status="Not Out", next_check_date=None)
        set_row = _make_row("Silo (S3)", status="Awaiting", next_check_date=dt.date(2026, 12, 9))

        p1 = cs.plan_row_update(unset_row, tmdb, self.today, backfill_only=True)
        p2 = cs.plan_row_update(set_row, tmdb, self.today, backfill_only=True)
        self.assertEqual(p1.action, "backfill_only")
        self.assertEqual(p1.properties_patch, {"Next Check Date": {"date": {"start": "2026-12-02"}}})
        self.assertEqual(p2.action, "skip")
        self.assertEqual(tmdb.calls, [])

    def test_manual_future_premiere_preserved_when_tmdb_still_tbd(self) -> None:
        show = _make_tv(124912, "Crime Scene Kitchen", seasons=[{"season_number": 3, "air_date": "2024-09-26"}])
        tmdb = FakeTmdbClient(tv_details={124912: show})
        row = _make_row(
            "Crime Scene Kitchen (S4)",
            status="Awaiting",
            premiere_date=dt.date(2026, 12, 5),
            next_check_date=dt.date(2026, 12, 2),
            tmdb_id=124912,
        )
        plan = cs.plan_row_update(row, tmdb, self.today, recheck_days=7)
        self.assertEqual(plan.action, "tbd")
        # Caps Next Check Date at manual Premiere Date (Dec 5 < Dec 9) and keeps Premiere Date intact
        self.assertEqual(plan.properties_patch, {"Next Check Date": {"date": {"start": "2026-12-05"}}})


class TestHelpers(unittest.TestCase):
    def test_parse_notion_page(self) -> None:
        raw_page = {
            "id": "2b3dafa9-718e-80fe-8bf6-daaaf502500a",
            "url": "https://www.notion.so/2b3dafa9718e80fe8bf6daaaf502500a",
            "created_time": "2026-11-15T14:52:00.000Z",
            "properties": {
                "Name": {"title": [{"plain_text": "Mr and Mrs Smith "}, {"plain_text": "(S2, 2027)"}]},
                "Status": {"select": {"name": "Awaiting"}},
                "Service": {"select": {"name": "Prime Video"}},
                "Notes": {"rich_text": [{"plain_text": "great show"}]},
                "Premiere Date": {"date": {"start": "2027-02-14"}},
                "Next Check Date": {"date": None},
                "TMDB ID": {"number": 118642},
            },
        }
        row = cs.parse_notion_page(raw_page)
        self.assertEqual(row.name, "Mr and Mrs Smith (S2, 2027)")
        self.assertEqual(row.status, "Awaiting")
        self.assertEqual(row.service, "Prime Video")
        self.assertEqual(row.notes, "great show")
        self.assertEqual(row.premiere_date, dt.date(2027, 2, 14))
        self.assertIsNone(row.next_check_date)
        self.assertEqual(row.tmdb_id, 118642)

    def test_tmdb_client_detects_bearer_vs_api_key(self) -> None:
        jwt_client = cs.TmdbClient("eyJhbGciOiJIUzI1NiJ9.payload.sig")
        self.assertFalse(jwt_client._is_api_key)
        self.assertIn("Authorization", jwt_client._headers)

        key_client = cs.TmdbClient("0123456789abcdef0123456789abcdef")
        self.assertTrue(key_client._is_api_key)
        self.assertNotIn("Authorization", key_client._headers)

    def test_load_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "env"
            env_path.write_text(
                '# comment\nTV_TEST_FOO="bar"\nexport TV_TEST_BAZ=qux\n',
                encoding="utf-8",
            )
            cs.os.environ.pop("TV_TEST_FOO", None)
            cs.os.environ.pop("TV_TEST_BAZ", None)
            cs.load_env_file(env_path)
            self.assertEqual(cs.os.environ.get("TV_TEST_FOO"), "bar")
            self.assertEqual(cs.os.environ.get("TV_TEST_BAZ"), "qux")
            cs.os.environ.pop("TV_TEST_FOO", None)
            cs.os.environ.pop("TV_TEST_BAZ", None)


if __name__ == "__main__":
    unittest.main()
