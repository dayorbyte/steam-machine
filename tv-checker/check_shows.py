#!/usr/bin/env python3
"""Check TMDB for concrete TV season premiere dates and sync a Notion Shows DB.

Zero third-party dependencies (Python 3.9+ standard library only) so it runs
cleanly in user space on SteamOS.

Behavior for rows with Status in ("Not Out", "Awaiting"):
1. If "Next Check Date" is unset, treat it as due today (backfill & moving forward).
2. For any due row (unset Next Check Date, Next Check Date <= today, or
   Premiere Date <= today), query TMDB for the target season's concrete premiere
   date:
   - Concrete date <= today: set Premiere Date, clear Status (pops into queue),
     and clear Next Check Date.
   - Concrete date > today: set Premiere Date and set Next Check Date to the
     Premiere Date (keeps hidden until premiere day, when it will re-verify and
     pop into the queue).
   - No concrete date yet: keep Status unchanged and move Next Check Date
     forward by RECHECK_DAYS (default 7).
   - Unmatched on TMDB: do not guess a TMDB ID; set Next Check Date = today (if
     unset) so it surfaces for manual ID entry / `--resolve` (or advance by
     RECHECK_DAYS if `--advance-unmatched` is passed).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

DEFAULT_NOTION_DATABASE_ID = "d06e70c3-a03b-4dee-82ef-57e74c6f719c"
DEFAULT_NOTION_DATA_SOURCE_ID = "4ab33028-9830-4b46-b559-1f07f8fd7709"
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_RECHECK_DAYS = 7
DEFAULT_ENV_PATH = Path.home() / ".config" / "tv-checker" / "env"

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2025-09-03"
TMDB_API_BASE = "https://api.themoviedb.org/3"

TRACKED_STATUSES = ("Not Out", "Awaiting")
HTTP_TIMEOUT_SECONDS = 20
MAX_RETRIES = 4

# Maps Notion "Service" select values to normalized TMDB network / US watch
# provider names used for show disambiguation.
SERVICE_ALIASES: dict[str, set[str]] = {
    "apple tv+": {"apple tv+", "apple tv", "apple tv plus"},
    "disney+": {"disney+", "disney plus"},
    "hbo max": {"hbo max", "max", "hbo"},
    "hulu": {"hulu"},
    "netflix": {"netflix", "netflix standard with ads"},
    "peacock": {"peacock", "peacock premium", "peacock premium plus"},
    "prime video": {"prime video", "amazon", "amazon prime video", "amazon video"},
    "amc": {"amc", "amc+"},
    "showtime": {"showtime", "paramount+ with showtime", "paramount+ showtime"},
    "starz": {"starz"},
    "paramount+": {"paramount+", "paramount plus", "paramount+ with showtime"},
}

SEASON_IN_PARENS_RE = re.compile(
    r"\b(?:s|season|part)\s*(\d+)\b",
    re.IGNORECASE,
)

RELEASE_WINDOW_HINT_RE = re.compile(
    r"\b(?:"
    r"s\d+|season\s*\d+|part\s*\d+|"
    r"tbd|tba|not\s+renewed|canceled|cancelled|renewed|"
    r"winter|spring|summer|fall|autumn|early|mid|late|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"(?:19|20)\d{2}\+?"
    r")\b",
    re.IGNORECASE,
)

LANGUAGE_HINT_RE = re.compile(
    r"^(?:spanish|french|german|korean|japanese|british|australian|italian)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedTitle:
    raw_name: str
    clean_title: str
    target_season: int | None
    is_explicit_season: bool


@dataclass(frozen=True)
class ShowRow:
    page_id: str
    url: str
    name: str
    status: str | None
    service: str | None
    notes: str
    premiere_date: dt.date | None
    next_check_date: dt.date | None
    tmdb_id: int | None
    created_time: dt.datetime | None = None


@dataclass(frozen=True)
class TmdbCandidate:
    tmdb_id: int
    name: str
    first_air_date: str | None
    status: str | None
    networks: tuple[str, ...]
    us_providers: tuple[str, ...]
    season_numbers: tuple[int, ...]
    popularity: float
    vote_count: int
    score: float
    reasons: tuple[str, ...]
    details: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class RowPlan:
    row: ShowRow
    parsed: ParsedTitle
    action: str  # skip, released, scheduled, tbd, unmatched, backfill_only
    reason: str
    properties_patch: dict[str, Any]
    matched_tmdb_id: int | None = None
    matched_tmdb_name: str | None = None
    found_premiere_date: dt.date | None = None
    candidates: tuple[TmdbCandidate, ...] = ()
    hints: tuple[str, ...] = ()


class ApiError(RuntimeError):
    """Raised when an upstream Notion or TMDB API call fails."""


def load_env_file(path: Path) -> None:
    """Load simple KEY=VALUE lines from an env file into os.environ (setdefault)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def normalize_quotes(text: str) -> str:
    return (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .strip()
    )


def normalize_title_for_match(text: str) -> str:
    """Normalize a show title for fuzzy comparison."""
    cleaned = normalize_quotes(text).lower()
    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"['’`]", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def strip_leading_article(normalized: str) -> str:
    return re.sub(r"^(?:the|a|an)\s+", "", normalized).strip()


def parse_show_title(raw_name: str, status: str | None) -> ParsedTitle:
    """Extract clean show title and target season number from a Notion row title.

    Handles formats such as:
      - "Crime Scene Kitchen (S4, Winter 2027)" -> ("Crime Scene Kitchen", 4)
      - "Man on the Inside (S3,TBD)"            -> ("Man on the Inside", 3)
      - "Lupin (Part 4, Fall 2026)"             -> ("Lupin", 4)
      - "Below" with Status="Not Out"           -> ("Below", 1)
      - "The Rainmaker (Fall 2026+)" (Awaiting) -> ("The Rainmaker", None)
      - "Down cemetery Road" (Awaiting)         -> ("Down cemetery Road", None)
    """
    normalized_raw = normalize_quotes(raw_name)
    # Strip any accidental HTML tags if present
    normalized_raw = re.sub(r"<[^>]+>", "", normalized_raw).strip()

    explicit_season: int | None = None
    working = normalized_raw

    # Peel trailing parentheticals like "(S4, Winter 2027)" or "(Fall 2026+)"
    while True:
        match = re.search(r"\s*\(([^()]*)\)\s*$", working)
        if not match:
            break
        inside = match.group(1).strip()
        season_match = SEASON_IN_PARENS_RE.search(inside)
        if season_match:
            if explicit_season is None:
                explicit_season = int(season_match.group(1))
            working = working[: match.start()].strip()
            continue
        if RELEASE_WINDOW_HINT_RE.search(inside) or LANGUAGE_HINT_RE.match(inside):
            working = working[: match.start()].strip()
            continue
        # Keep genuine title parentheticals such as "(US)" or "(UK)"
        break

    clean_title = re.sub(r"\s+", " ", working).strip()
    if explicit_season is not None:
        return ParsedTitle(
            raw_name=raw_name,
            clean_title=clean_title,
            target_season=explicit_season,
            is_explicit_season=True,
        )

    if status == "Not Out":
        return ParsedTitle(
            raw_name=raw_name,
            clean_title=clean_title,
            target_season=1,
            is_explicit_season=False,
        )

    return ParsedTitle(
        raw_name=raw_name,
        clean_title=clean_title,
        target_season=None,
        is_explicit_season=False,
    )


def parse_iso_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    text = value.strip()
    if len(text) < 10:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def parse_iso_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")

    last_err: Exception | None = None
    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES - 1:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    sleep_s = max(1.0, float(retry_after)) if retry_after else float(2**attempt)
                except ValueError:
                    sleep_s = float(2**attempt)
                time.sleep(min(sleep_s, 30.0))
                last_err = exc
                continue
            raise ApiError(f"{method} {url} -> HTTP {exc.code}: {err_body[:400]}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < MAX_RETRIES - 1:
                time.sleep(float(2**attempt))
                last_err = exc
                continue
            raise ApiError(f"{method} {url} failed: {exc}") from exc

    raise ApiError(f"{method} {url} failed after {MAX_RETRIES} retries: {last_err}")


class NotionClient:
    def __init__(self, token: str, api_version: str = NOTION_API_VERSION) -> None:
        self.token = token
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": api_version,
            "Accept": "application/json",
        }

    def discover_data_source_id(self, database_id: str) -> str:
        url = f"{NOTION_API_BASE}/databases/{database_id}"
        payload = _http_json("GET", url, self.headers)
        sources = payload.get("data_sources") or []
        if not sources:
            raise ApiError(f"Database {database_id} returned no data_sources")
        return str(sources[0]["id"])

    def query_tracked_shows(self, data_source_id: str) -> list[ShowRow]:
        url = f"{NOTION_API_BASE}/data_sources/{data_source_id}/query"
        body: dict[str, Any] = {
            "filter": {
                "or": [
                    {"property": "Status", "select": {"equals": status}}
                    for status in TRACKED_STATUSES
                ]
            },
            "page_size": 100,
        }
        rows: list[ShowRow] = []
        cursor: str | None = None
        while True:
            if cursor:
                body["start_cursor"] = cursor
            elif "start_cursor" in body:
                del body["start_cursor"]
            resp = _http_json("POST", url, self.headers, body)
            for page in resp.get("results", []):
                rows.append(parse_notion_page(page))
            if not resp.get("has_more"):
                break
            cursor = resp.get("next_cursor")
            if not cursor:
                break
        return rows

    def update_page_properties(self, page_id: str, properties: dict[str, Any]) -> dict[str, Any]:
        url = f"{NOTION_API_BASE}/pages/{page_id}"
        return _http_json("PATCH", url, self.headers, {"properties": properties})


def parse_notion_page(page: dict[str, Any]) -> ShowRow:
    props = page.get("properties", {})

    title_items = props.get("Name", {}).get("title", [])
    name = "".join(item.get("plain_text", "") for item in title_items).strip()

    status_obj = props.get("Status", {}).get("select")
    status = status_obj.get("name") if isinstance(status_obj, dict) else None

    service_obj = props.get("Service", {}).get("select")
    service = service_obj.get("name") if isinstance(service_obj, dict) else None

    notes_items = props.get("Notes", {}).get("rich_text", [])
    notes = "".join(item.get("plain_text", "") for item in notes_items).strip()

    prem_obj = props.get("Premiere Date", {}).get("date")
    premiere_date = parse_iso_date(prem_obj.get("start")) if isinstance(prem_obj, dict) else None

    next_obj = props.get("Next Check Date", {}).get("date")
    next_check_date = parse_iso_date(next_obj.get("start")) if isinstance(next_obj, dict) else None

    raw_tmdb_id = props.get("TMDB ID", {}).get("number")
    tmdb_id = int(raw_tmdb_id) if isinstance(raw_tmdb_id, (int, float)) else None

    return ShowRow(
        page_id=str(page["id"]),
        url=str(page.get("url", "")),
        name=name,
        status=status,
        service=service,
        notes=notes,
        premiere_date=premiere_date,
        next_check_date=next_check_date,
        tmdb_id=tmdb_id,
        created_time=parse_iso_datetime(page.get("created_time")),
    )


class TmdbClient:
    """Thin TMDB v3 client supporting both Bearer Read Access Tokens and v3 API keys."""

    def __init__(self, token: str) -> None:
        token = token.strip()
        # Classic TMDB v3 API keys are 32-char hex strings; Read Access Tokens are JWTs.
        self._is_api_key = bool(re.fullmatch(r"[0-9a-fA-F]{32}", token))
        self._token = token
        self._headers = {"Accept": "application/json"}
        if not self._is_api_key:
            self._headers["Authorization"] = f"Bearer {token}"
        self._tv_cache: dict[int, dict[str, Any]] = {}
        self._season_cache: dict[tuple[int, int], dict[str, Any]] = {}

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        query_params = dict(params or {})
        if self._is_api_key:
            query_params["api_key"] = self._token
        query = urllib.parse.urlencode(query_params)
        url = f"{TMDB_API_BASE}{path}"
        if query:
            url = f"{url}?{query}"
        return _http_json("GET", url, self._headers)

    def search_tv(self, query: str) -> list[dict[str, Any]]:
        payload = self._get(
            "/search/tv",
            {"query": query, "include_adult": "false", "language": "en-US", "page": "1"},
        )
        return list(payload.get("results") or [])

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        if tmdb_id not in self._tv_cache:
            self._tv_cache[tmdb_id] = self._get(
                f"/tv/{tmdb_id}",
                {"language": "en-US", "append_to_response": "watch/providers"},
            )
        return self._tv_cache[tmdb_id]

    def get_season_details(self, tmdb_id: int, season_number: int) -> dict[str, Any] | None:
        key = (tmdb_id, season_number)
        if key not in self._season_cache:
            try:
                self._season_cache[key] = self._get(
                    f"/tv/{tmdb_id}/season/{season_number}",
                    {"language": "en-US"},
                )
            except ApiError as exc:
                if "HTTP 404" in str(exc):
                    return None
                raise
        return self._season_cache[key]


def _extract_us_providers(details: dict[str, Any]) -> tuple[str, ...]:
    providers = details.get("watch/providers", {})
    us_block = providers.get("results", {}).get("US", {}) if isinstance(providers, dict) else {}
    names: list[str] = []
    for bucket in ("flatrate", "free", "ads"):
        for item in us_block.get(bucket, []) or []:
            provider_name = item.get("provider_name")
            if provider_name and provider_name not in names:
                names.append(str(provider_name))
    return tuple(names)


def _service_matches(notion_service: str | None, networks: tuple[str, ...], providers: tuple[str, ...]) -> bool:
    if not notion_service:
        return False
    svc_key = notion_service.strip().lower()
    if svc_key in ("unknown", "rent"):
        return False
    aliases = SERVICE_ALIASES.get(svc_key, {svc_key})
    all_names = {n.strip().lower() for n in networks + providers if n}
    return bool(aliases & all_names)


def score_tmdb_candidate(
    parsed: ParsedTitle,
    service: str | None,
    details: dict[str, Any],
) -> TmdbCandidate:
    """Score a TMDB TV series candidate against the Notion row."""
    tmdb_id = int(details["id"])
    tmdb_name = str(details.get("name") or "")
    original_name = str(details.get("original_name") or "")
    networks = tuple(
        str(n["name"]) for n in (details.get("networks") or []) if isinstance(n, dict) and n.get("name")
    )
    us_providers = _extract_us_providers(details)
    regular_seasons = tuple(
        int(s["season_number"])
        for s in (details.get("seasons") or [])
        if isinstance(s, dict) and isinstance(s.get("season_number"), int) and s["season_number"] >= 1
    )
    status = details.get("status")
    popularity = float(details.get("popularity") or 0.0)
    vote_count = int(details.get("vote_count") or 0)
    first_air = details.get("first_air_date") or None

    query_norm = normalize_title_for_match(parsed.clean_title)
    query_no_art = strip_leading_article(query_norm)
    cand_norms = [normalize_title_for_match(n) for n in (tmdb_name, original_name) if n]
    cand_no_arts = [strip_leading_article(n) for n in cand_norms]

    score = 0.0
    reasons: list[str] = []

    if query_norm and query_norm in cand_norms:
        score += 60.0
        reasons.append("exact-title")
    elif query_no_art and query_no_art in cand_no_arts:
        score += 54.0
        reasons.append("exact-title-no-article")
    elif (
        query_no_art
        and len(query_no_art.split()) >= 2
        and any(
            c.startswith(query_no_art + " ")
            or c.endswith(" " + query_no_art)
            or (" " + query_no_art + " ") in c
            for c in cand_no_arts
        )
    ):
        score += 36.0
        reasons.append("phrase-title-match")
    else:
        q_words = set(query_no_art.split())
        best_overlap = 0.0
        for c in cand_no_arts:
            c_words = set(c.split())
            if q_words and c_words:
                overlap = len(q_words & c_words) / max(len(q_words), len(c_words))
                best_overlap = max(best_overlap, overlap)
        score += best_overlap * 25.0
        if best_overlap > 0:
            reasons.append(f"word-overlap={best_overlap:.2f}")

    if _service_matches(service, networks, us_providers):
        score += 25.0
        reasons.append(f"service-match({service})")

    if parsed.target_season is not None:
        max_season = max(regular_seasons, default=0)
        if parsed.target_season == 1 and not parsed.is_explicit_season:
            # "Not Out" S1 show: prefer unreleased / planned / in production / 0-1 seasons
            if max_season <= 1 and status in ("Planned", "In Production", "Pilot", "Returning Series", None):
                score += 10.0
                reasons.append("s1-plausible")
            elif max_season >= 2:
                score -= 10.0
                reasons.append("too-many-seasons-for-not-out")
        else:
            # Waiting for explicit season N: expect at least N-1 seasons listed
            if max_season in (parsed.target_season, parsed.target_season - 1):
                score += 12.0
                reasons.append(f"season-count-fits(max={max_season},want={parsed.target_season})")
            elif max_season > parsed.target_season:
                score += 4.0
                reasons.append(f"has-season(max={max_season})")
            elif max_season < parsed.target_season - 1:
                score -= 12.0
                reasons.append(f"season-gap(max={max_season},want={parsed.target_season})")

    if status in ("Returning Series", "In Production", "Planned"):
        score += 8.0
        reasons.append(f"active-status({status})")
    elif status in ("Ended", "Canceled"):
        score -= 8.0
        reasons.append(f"inactive-status({status})")

    # Small tie-breaker for mainstream popularity so remakes/major shows beat obscure entries
    if popularity > 0:
        pop_bonus = min(6.0, popularity / 15.0)
        score += pop_bonus
    if vote_count >= 50:
        score += 2.0

    return TmdbCandidate(
        tmdb_id=tmdb_id,
        name=tmdb_name,
        first_air_date=first_air,
        status=str(status) if status else None,
        networks=networks,
        us_providers=us_providers,
        season_numbers=regular_seasons,
        popularity=popularity,
        vote_count=vote_count,
        score=round(score, 2),
        reasons=tuple(reasons),
        details=details,
    )


def search_and_rank_candidates(
    tmdb: TmdbClient,
    parsed: ParsedTitle,
    service: str | None,
    limit: int = 5,
) -> list[TmdbCandidate]:
    raw_results = tmdb.search_tv(parsed.clean_title)
    candidates: list[TmdbCandidate] = []
    seen_ids: set[int] = set()
    for item in raw_results[: max(limit, 5)]:
        series_id = item.get("id")
        if not isinstance(series_id, int) or series_id in seen_ids:
            continue
        seen_ids.add(series_id)
        details = tmdb.get_tv_details(series_id)
        candidates.append(score_tmdb_candidate(parsed, service, details))
    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates[:limit]


def choose_confident_candidate(candidates: list[TmdbCandidate]) -> TmdbCandidate | None:
    """Return the top candidate only if it is a high-confidence, unambiguous match."""
    if not candidates:
        return None
    top = candidates[0]
    if top.score < 70.0:
        return None
    if len(candidates) > 1 and (top.score - candidates[1].score) < 12.0:
        return None
    return top


def find_target_premiere_date(
    tmdb: TmdbClient,
    details: dict[str, Any],
    parsed: ParsedTitle,
    today: dt.date,
    existing_premiere_date: dt.date | None,
) -> tuple[dt.date | None, int | None, tuple[str, ...]]:
    """Determine the concrete premiere date (if any) for the target season.

    Returns (premiere_date, resolved_season_number, hints).
    """
    hints: list[str] = []
    tmdb_id = int(details["id"])
    seasons = [
        s
        for s in (details.get("seasons") or [])
        if isinstance(s, dict) and isinstance(s.get("season_number"), int) and s["season_number"] >= 1
    ]
    seasons.sort(key=lambda s: int(s["season_number"]))
    by_number = {int(s["season_number"]): s for s in seasons}
    next_ep = details.get("next_episode_to_air")
    next_ep_season = (
        int(next_ep["season_number"])
        if isinstance(next_ep, dict) and isinstance(next_ep.get("season_number"), int)
        else None
    )
    next_ep_num = (
        int(next_ep["episode_number"])
        if isinstance(next_ep, dict) and isinstance(next_ep.get("episode_number"), int)
        else None
    )
    next_ep_date = parse_iso_date(next_ep.get("air_date")) if isinstance(next_ep, dict) else None

    def _season_air_date(season_num: int) -> dt.date | None:
        season_obj = by_number.get(season_num)
        if season_obj is not None:
            direct = parse_iso_date(season_obj.get("air_date"))
            if direct is not None:
                return direct
            # Sometimes TMDB season summary air_date lags behind episode 1's air_date
            if next_ep_season == season_num and next_ep_num == 1 and next_ep_date is not None:
                return next_ep_date
            season_detail = tmdb.get_season_details(tmdb_id, season_num)
            if season_detail:
                detail_direct = parse_iso_date(season_detail.get("air_date"))
                if detail_direct is not None:
                    return detail_direct
                episodes = season_detail.get("episodes") or []
                for ep in episodes:
                    if isinstance(ep, dict) and ep.get("episode_number") == 1:
                        ep_date = parse_iso_date(ep.get("air_date"))
                        if ep_date is not None:
                            return ep_date
                        break
            return None

        # Season object isn't listed yet; still check next_episode_to_air
        if next_ep_season == season_num and next_ep_num == 1 and next_ep_date is not None:
            return next_ep_date

        # For Season 1 of an unreleased show, fallback to top-level first_air_date
        if season_num == 1:
            return parse_iso_date(details.get("first_air_date"))
        return None

    if parsed.target_season is not None:
        return _season_air_date(parsed.target_season), parsed.target_season, tuple(hints)

    # Status == "Awaiting" with no explicit season number in the title.
    # Avoid falsely triggering on an older season that already aired!
    future_seasons: list[tuple[dt.date, int]] = []
    tbd_seasons: list[int] = []
    aired_seasons: list[tuple[dt.date, int]] = []

    for s in seasons:
        snum = int(s["season_number"])
        sdate = _season_air_date(snum)
        if sdate is None:
            tbd_seasons.append(snum)
        elif sdate > today:
            future_seasons.append((sdate, snum))
        else:
            aired_seasons.append((sdate, snum))

    if future_seasons:
        future_seasons.sort()
        sdate, snum = future_seasons[0]
        hints.append(
            f"No season number in '{parsed.raw_name}'; matched upcoming S{snum} ({sdate.isoformat()}). "
            f"Add '(S{snum})' to the title to pin it."
        )
        return sdate, snum, tuple(hints)

    if tbd_seasons:
        next_tbd = min(tbd_seasons)
        hints.append(
            f"No season number in '{parsed.raw_name}'; assuming awaiting S{next_tbd} (TBD). "
            f"Add '(S{next_tbd})' to the title to pin it."
        )
        return None, next_tbd, tuple(hints)

    # All listed seasons have aired <= today.
    # If we previously tracked a Premiere Date that has now arrived (<= today) and
    # matches an aired season, release it! Otherwise assume awaiting max_season + 1.
    if aired_seasons and existing_premiere_date is not None and existing_premiere_date <= today:
        matching = [
            (sdate, snum) for sdate, snum in aired_seasons if sdate >= existing_premiere_date
        ]
        if matching:
            matching.sort()
            sdate, snum = matching[-1]
            return sdate, snum, tuple(hints)

    next_expected = max((int(s["season_number"]) for s in seasons), default=0) + 1
    hints.append(
        f"No season number in '{parsed.raw_name}'; all listed seasons on TMDB already aired, "
        f"so assuming awaiting S{next_expected}. Add '(S{next_expected})' to the title to pin it."
    )
    return None, next_expected, tuple(hints)


def _date_prop(value: dt.date | None) -> dict[str, Any]:
    if value is None:
        return {"date": None}
    return {"date": {"start": value.isoformat()}}


def plan_row_update(
    row: ShowRow,
    tmdb: TmdbClient,
    today: dt.date,
    recheck_days: int = DEFAULT_RECHECK_DAYS,
    check_all: bool = False,
    backfill_only: bool = False,
    advance_unmatched: bool = False,
) -> RowPlan:
    """Compute the Notion property updates for a single Not Out / Awaiting row."""
    parsed = parse_show_title(row.name, row.status)
    needs_backfill = row.next_check_date is None

    if backfill_only:
        if needs_backfill:
            return RowPlan(
                row=row,
                parsed=parsed,
                action="backfill_only",
                reason=f"Backfill unset Next Check Date -> {today.isoformat()}",
                properties_patch={"Next Check Date": _date_prop(today)},
            )
        return RowPlan(
            row=row,
            parsed=parsed,
            action="skip",
            reason=f"Next Check Date already set ({row.next_check_date.isoformat()})",
            properties_patch={},
        )

    is_due = (
        check_all
        or needs_backfill
        or (row.next_check_date is not None and row.next_check_date <= today)
        or (row.premiere_date is not None and row.premiere_date <= today)
    )
    if not is_due:
        assert row.next_check_date is not None
        return RowPlan(
            row=row,
            parsed=parsed,
            action="skip",
            reason=f"Not due until {row.next_check_date.isoformat()}",
            properties_patch={},
        )

    patch: dict[str, Any] = {}
    details: dict[str, Any] | None = None
    matched_id: int | None = row.tmdb_id
    matched_name: str | None = None
    candidates: tuple[TmdbCandidate, ...] = ()

    if row.tmdb_id is not None:
        details = tmdb.get_tv_details(row.tmdb_id)
        matched_name = str(details.get("name") or "")
    else:
        ranked = search_and_rank_candidates(tmdb, parsed, row.service, limit=5)
        candidates = tuple(ranked)
        chosen = choose_confident_candidate(ranked)
        if chosen is not None:
            details = chosen.details
            matched_id = chosen.tmdb_id
            matched_name = chosen.name
            patch["TMDB ID"] = {"number": chosen.tmdb_id}

    if details is None:
        # Even without a TMDB match, honor an already-entered Premiere Date <= today
        if row.premiere_date is not None and row.premiere_date <= today:
            patch["Status"] = {"select": None}
            if row.next_check_date is not None:
                patch["Next Check Date"] = _date_prop(None)
            return RowPlan(
                row=row,
                parsed=parsed,
                action="released",
                reason=(
                    f"Existing Premiere Date ({row.premiere_date.isoformat()}) <= today "
                    f"(unmatched on TMDB); clearing Status to pop into queue"
                ),
                properties_patch=patch,
                found_premiere_date=row.premiere_date,
                candidates=candidates,
            )

        target_check = today + dt.timedelta(days=recheck_days) if advance_unmatched else today
        if row.next_check_date != target_check:
            patch["Next Check Date"] = _date_prop(target_check)
        return RowPlan(
            row=row,
            parsed=parsed,
            action="unmatched",
            reason=(
                f"No confident TMDB match for '{parsed.clean_title}'; "
                f"Next Check Date -> {target_check.isoformat()} (run with --resolve or set TMDB ID)"
            ),
            properties_patch=patch,
            candidates=candidates,
        )

    premiere_date, resolved_season, hints = find_target_premiere_date(
        tmdb=tmdb,
        details=details,
        parsed=parsed,
        today=today,
        existing_premiere_date=row.premiere_date,
    )
    season_label = f"S{resolved_season}" if resolved_season is not None else "next season"

    if premiere_date is not None and premiere_date <= today:
        if row.premiere_date != premiere_date:
            patch["Premiere Date"] = _date_prop(premiere_date)
        patch["Status"] = {"select": None}
        if row.next_check_date is not None:
            patch["Next Check Date"] = _date_prop(None)
        return RowPlan(
            row=row,
            parsed=parsed,
            action="released",
            reason=(
                f"{matched_name} {season_label} premiered {premiere_date.isoformat()} <= today; "
                f"clearing Status '{row.status}' so it pops into the queue"
            ),
            properties_patch=patch,
            matched_tmdb_id=matched_id,
            matched_tmdb_name=matched_name,
            found_premiere_date=premiere_date,
            hints=hints,
        )

    if premiere_date is not None and premiere_date > today:
        if row.premiere_date != premiere_date:
            patch["Premiere Date"] = _date_prop(premiere_date)
        if row.next_check_date != premiere_date:
            patch["Next Check Date"] = _date_prop(premiere_date)
        return RowPlan(
            row=row,
            parsed=parsed,
            action="scheduled",
            reason=(
                f"{matched_name} {season_label} premieres {premiere_date.isoformat()}; "
                f"Next Check Date -> {premiere_date.isoformat()}"
            ),
            properties_patch=patch,
            matched_tmdb_id=matched_id,
            matched_tmdb_name=matched_name,
            found_premiere_date=premiere_date,
            hints=hints,
        )

    # No concrete premiere date on TMDB yet.
    # Preserve any manually-set future Premiere Date on Notion; if a manually-set
    # Premiere Date has already arrived, pop it into the queue.
    if row.premiere_date is not None and row.premiere_date <= today:
        patch["Status"] = {"select": None}
        if row.next_check_date is not None:
            patch["Next Check Date"] = _date_prop(None)
        return RowPlan(
            row=row,
            parsed=parsed,
            action="released",
            reason=(
                f"Existing Premiere Date ({row.premiere_date.isoformat()}) <= today "
                f"(TMDB still TBD for {season_label}); clearing Status to pop into queue"
            ),
            properties_patch=patch,
            matched_tmdb_id=matched_id,
            matched_tmdb_name=matched_name,
            found_premiere_date=row.premiere_date,
            hints=hints,
        )

    next_check = today + dt.timedelta(days=recheck_days)
    if row.premiere_date is not None and row.premiere_date < next_check:
        next_check = row.premiere_date

    if row.next_check_date != next_check:
        patch["Next Check Date"] = _date_prop(next_check)

    return RowPlan(
        row=row,
        parsed=parsed,
        action="tbd",
        reason=(
            f"{matched_name} {season_label} has no concrete premiere date on TMDB yet; "
            f"Next Check Date -> {next_check.isoformat()}"
        ),
        properties_patch=patch,
        matched_tmdb_id=matched_id,
        matched_tmdb_name=matched_name,
        found_premiere_date=None,
        hints=hints,
    )


def run_interactive_resolve(
    notion: NotionClient,
    tmdb: TmdbClient,
    rows: list[ShowRow],
    dry_run: bool,
) -> int:
    """Interactively resolve and save TMDB IDs for rows that don't have one yet."""
    missing = [r for r in rows if r.tmdb_id is None]
    if not missing:
        print("All Not Out / Awaiting shows already have a TMDB ID set.")
        return 0

    print(f"Found {len(missing)} show(s) missing a TMDB ID.\n")
    updated = 0
    for idx, row in enumerate(missing, start=1):
        parsed = parse_show_title(row.name, row.status)
        query = parsed.clean_title
        print(f"[{idx}/{len(missing)}] {row.name}  (Status={row.status}, Service={row.service or '-'})")

        while True:
            candidates = search_and_rank_candidates(
                tmdb,
                ParsedTitle(
                    raw_name=row.name,
                    clean_title=query,
                    target_season=parsed.target_season,
                    is_explicit_season=parsed.is_explicit_season,
                ),
                row.service,
                limit=5,
            )
            if not candidates:
                print(f"  No TMDB TV results for '{query}'.")
            else:
                for i, cand in enumerate(candidates, start=1):
                    year = cand.first_air_date[:4] if cand.first_air_date else "----"
                    nets = ", ".join(cand.networks or cand.us_providers) or "unknown network"
                    seasons_str = (
                        f"S1-S{max(cand.season_numbers)}" if cand.season_numbers else "no seasons"
                    )
                    print(
                        f"  {i}) [{cand.tmdb_id}] {cand.name} ({year}) | {nets} | "
                        f"{seasons_str} | {cand.status or '?'} | score={cand.score:.0f}"
                    )
                    print(f"     https://www.themoviedb.org/tv/{cand.tmdb_id}")

            prompt = "  Choose 1-5, enter TMDB ID (e.g. id:12345), 'q:<new search>', or Enter to skip: "
            try:
                choice = input(prompt).strip()
            except EOFError:
                print("\nEOF received; stopping interactive resolve.")
                return 0

            if not choice:
                print("  Skipped.\n")
                break
            if choice.lower().startswith("q:"):
                query = choice[2:].strip()
                continue

            selected_id: int | None = None
            if choice.lower().startswith("id:"):
                raw_id = choice[3:].strip()
                if raw_id.isdigit():
                    selected_id = int(raw_id)
            elif choice.isdigit():
                num = int(choice)
                if 1 <= num <= len(candidates):
                    selected_id = candidates[num - 1].tmdb_id
                elif num > 5:
                    selected_id = num

            if selected_id is None:
                print("  Invalid choice; try again.")
                continue

            if dry_run:
                print(f"  [dry-run] Would set TMDB ID = {selected_id}\n")
            else:
                notion.update_page_properties(row.page_id, {"TMDB ID": {"number": selected_id}})
                print(f"  Saved TMDB ID = {selected_id}\n")
            updated += 1
            break

    print(f"Done. {'Would update' if dry_run else 'Updated'} {updated} show(s).")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync concrete TV season premiere dates from TMDB into Notion.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_PATH,
        help=f"Optional KEY=VALUE env file (default: {DEFAULT_ENV_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Print planned Notion updates without writing anything.",
    )
    parser.add_argument(
        "--check-all",
        action="store_true",
        help="Check all Not Out / Awaiting rows regardless of Next Check Date.",
    )
    parser.add_argument(
        "--backfill-only",
        action="store_true",
        help="Only set unset Next Check Date to today without calling TMDB.",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="Interactively search and save TMDB IDs for rows missing one.",
    )
    parser.add_argument(
        "--recheck-days",
        type=int,
        default=None,
        help=f"Days to push Next Check Date forward when TBD (default: env RECHECK_DAYS or {DEFAULT_RECHECK_DAYS}).",
    )
    parser.add_argument(
        "--advance-unmatched",
        action="store_true",
        help="Also advance Next Check Date by recheck-days when a show fails to match on TMDB.",
    )
    parser.add_argument(
        "--today",
        type=str,
        default=None,
        help="Override today's date as YYYY-MM-DD (useful for testing).",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Print skipped rows and extra diagnostic info.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.env_file:
        load_env_file(args.env_file)

    notion_token = os.environ.get("NOTION_TOKEN", "").strip()
    tmdb_token = os.environ.get("TMDB_TOKEN", "").strip()
    data_source_id = os.environ.get("NOTION_DATA_SOURCE_ID", DEFAULT_NOTION_DATA_SOURCE_ID).strip()
    database_id = os.environ.get("NOTION_DATABASE_ID", DEFAULT_NOTION_DATABASE_ID).strip()
    tz_name = os.environ.get("TZ", DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE

    recheck_days = (
        args.recheck_days
        if args.recheck_days is not None
        else int(os.environ.get("RECHECK_DAYS", str(DEFAULT_RECHECK_DAYS)))
    )
    if recheck_days < 1:
        print("Error: --recheck-days must be >= 1", file=sys.stderr)
        return 2

    if not notion_token:
        print("Error: NOTION_TOKEN is not set.", file=sys.stderr)
        return 2
    if not tmdb_token and not args.backfill_only:
        print("Error: TMDB_TOKEN is not set.", file=sys.stderr)
        return 2

    if args.today:
        today = parse_iso_date(args.today)
        if today is None:
            print(f"Error: invalid --today date '{args.today}' (expected YYYY-MM-DD)", file=sys.stderr)
            return 2
    else:
        today = dt.datetime.now(ZoneInfo(tz_name)).date()

    notion = NotionClient(notion_token)
    if not data_source_id:
        data_source_id = notion.discover_data_source_id(database_id)

    rows = notion.query_tracked_shows(data_source_id)
    print(f"[{today.isoformat()} {tz_name}] Loaded {len(rows)} Not Out / Awaiting show(s) from Notion.")

    tmdb = TmdbClient(tmdb_token) if tmdb_token else None

    if args.resolve:
        assert tmdb is not None
        return run_interactive_resolve(notion, tmdb, rows, dry_run=args.dry_run)

    counts = {
        "released": 0,
        "scheduled": 0,
        "tbd": 0,
        "unmatched": 0,
        "backfill_only": 0,
        "skip": 0,
        "errors": 0,
    }

    for row in rows:
        try:
            plan = plan_row_update(
                row=row,
                tmdb=tmdb,  # type: ignore[arg-type]
                today=today,
                recheck_days=recheck_days,
                check_all=args.check_all,
                backfill_only=args.backfill_only,
                advance_unmatched=args.advance_unmatched,
            )
        except ApiError as exc:
            counts["errors"] += 1
            print(f"  [ERROR] {row.name}: {exc}", file=sys.stderr)
            continue

        counts[plan.action] += 1
        if plan.action == "skip" and not args.verbose:
            continue

        prefix = "[dry-run] " if args.dry_run else ""
        tag = plan.action.upper()
        print(f"  {prefix}[{tag}] {row.name} -> {plan.reason}")

        for hint in plan.hints:
            print(f"    hint: {hint}")

        if plan.action == "unmatched" and plan.candidates:
            for cand in plan.candidates[:3]:
                year = cand.first_air_date[:4] if cand.first_air_date else "----"
                print(
                    f"    candidate: [{cand.tmdb_id}] {cand.name} ({year}) "
                    f"score={cand.score:.0f} ({', '.join(cand.reasons)})"
                )

        if plan.properties_patch and not args.dry_run:
            try:
                notion.update_page_properties(row.page_id, plan.properties_patch)
            except ApiError as exc:
                counts["errors"] += 1
                print(f"  [ERROR] Failed to update Notion page for {row.name}: {exc}", file=sys.stderr)

    print(
        "Summary: "
        f"released={counts['released']}, "
        f"scheduled={counts['scheduled']}, "
        f"tbd={counts['tbd']}, "
        f"unmatched={counts['unmatched']}, "
        f"backfilled_only={counts['backfill_only']}, "
        f"skipped={counts['skip']}, "
        f"errors={counts['errors']}"
    )
    return 1 if counts["errors"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
