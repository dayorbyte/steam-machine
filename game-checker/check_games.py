#!/usr/bin/env python3
"""Enrich a Notion Games database with IGDB platforms and HowLongToBeat lengths.

Zero third-party dependencies (Python 3.9+ standard library only) so it runs
cleanly in user space on SteamOS.

What it does:
1. Queries rows in your Notion Games database (by default active rows whose
   Status is not "Done" or "Abandoned"; pass --include-finished for all rows).
2. Platforms (via official IGDB API v4):
   - Uses IGDB ID directly if already set on the Notion row; otherwise searches
     IGDB and auto-saves IGDB ID only on a high-confidence match (use --resolve
     for ambiguous titles/remakes).
   - Maps IGDB platforms to your Notion multi-select options
     (Web, iOS, Mac, PS5, Switch, PC), including PS4 -> PS5 and Switch -> Switch
     backward compatibility unless --strict-platforms is passed.
   - Always unions discovered platforms with any platforms already selected in
     Notion (never removes platforms you added manually).
3. Length (via our own polite stdlib HowLongToBeat client — no IGDB fallback):
   - Only queries HLTB for rows whose Length is empty (unless --refresh-length)
     and Own != "Not Out" (unless --check-unreleased-length).
   - Extracts "Main + Extras" (comp_plus) in hours rounded to the nearest 0.5.
4. Error logging:
   - Any IGDB, HLTB, or Notion failure (including HLTB 403/blocks, changed
     endpoints, unmatched titles, or missing Main + Extras times) is appended as
     a JSON line to ~/.local/state/game-checker/errors.jsonl so an agent or
     human can review issues periodically.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import datetime as dt
import http.cookiejar
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

DEFAULT_NOTION_DATABASE_ID = "42688ff3-d67f-423c-91ce-53999ffb4da1"
DEFAULT_NOTION_DATA_SOURCE_ID = "481f1d6f-a5b4-4192-b170-0534d812a8bd"
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_ENV_PATH = Path.home() / ".config" / "game-checker" / "env"
DEFAULT_ERROR_LOG_PATH = Path.home() / ".local" / "state" / "game-checker" / "errors.jsonl"

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2025-09-03"
TWITCH_OAUTH_URL = "https://id.twitch.tv/oauth2/token"
IGDB_API_BASE = "https://api.igdb.com/v4"
HLTB_BASE_URL = "https://howlongtobeat.com"

HTTP_TIMEOUT_SECONDS = 20
MAX_RETRIES = 4
DEFAULT_HLTB_DELAY_SECONDS = 2.0
IGDB_MIN_INTERVAL_SECONDS = 0.28  # <= 4 req/s
DEFAULT_AGY_TIMEOUT_SECONDS = 120

AGY_RESOLUTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "resolutions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "page_id": {"type": "string"},
                    "igdb_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                    },
                    "confidence": {"type": "string", "enum": ["high", "low"]},
                    "reason": {"type": "string"},
                },
                "required": ["page_id", "igdb_ids", "confidence", "reason"],
            },
        }
    },
    "required": ["resolutions"],
}

FINISHED_STATUSES = ("Done", "Abandoned")
NOTION_PLATFORM_ORDER = ("Web", "iOS", "Mac", "PS5", "Switch", "PC")
ERROR_PLATFORM = "Error"
STOPWORDS_FOR_FALLBACK = {"the", "a", "an", "of", "in", "on", "at", "to", "for", "and"}

# IGDB platform ID -> Notion Platform option name
IGDB_PLATFORM_MAP_STRICT: dict[int, str] = {
    6: "PC",     # PC (Microsoft Windows)
    3: "PC",     # Linux / SteamOS
    14: "Mac",   # Mac
    39: "iOS",   # iOS
    82: "Web",   # Web browser
    167: "PS5",  # PlayStation 5
    508: "Switch",  # Nintendo Switch 2
}

IGDB_PLATFORM_MAP_BACKCOMPAT: dict[int, str] = {
    **IGDB_PLATFORM_MAP_STRICT,
    48: "PS5",      # PlayStation 4 (playable on PS5)
    130: "Switch",  # Nintendo Switch (playable on Switch 2)
}

# IGDB game category / game_type values:
# 0=main_game, 8=remake, 9=remaster, 10=expanded_game, 11=port
PREFERRED_IGDB_CATEGORIES = {0, 8, 9, 10, 11}
NON_MAIN_IGDB_CATEGORIES = {1, 2, 3, 5, 6, 7, 13, 14}  # DLC, expansion, bundle, mod, episode, season, pack, update

RELEASE_HINT_PARENS_RE = re.compile(
    r"\b(?:"
    r"tbd|tba|not\s+out|"
    r"winter|spring|summer|fall|autumn|early|mid|late|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"(?:19|20)\d{2}\+?"
    r")\b",
    re.IGNORECASE,
)

HLTB_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class GameRow:
    page_id: str
    url: str
    name: str
    status: str | None
    own: str | None
    platforms: tuple[str, ...]
    length: float | None
    igdb_ids: tuple[int, ...]
    igdb_manual: bool = False
    notes: str = ""


@dataclass(frozen=True)
class IgdbCandidate:
    igdb_id: int
    name: str
    release_year: int | None
    category: int | None
    raw_platform_ids: tuple[int, ...]
    mapped_platforms: tuple[str, ...]
    rating_count: int
    slug: str
    score: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class HltbResult:
    game_id: int
    game_name: str
    comp_main_sec: int
    comp_plus_sec: int
    comp_100_sec: int
    release_year: int | None
    similarity: float


@dataclass(frozen=True)
class ErrorRecord:
    timestamp: str
    source: str       # "igdb", "hltb", "notion"
    error_type: str   # e.g. "http_403", "endpoint_discovery_failed", "no_match", "ambiguous_match", "missing_main_plus_extras", "api_error"
    game_name: str
    page_id: str
    notion_url: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GamePlan:
    row: GameRow
    clean_title: str
    properties_patch: dict[str, Any]
    summary_parts: tuple[str, ...]
    errors: tuple[ErrorRecord, ...]
    igdb_candidates: tuple[IgdbCandidate, ...] = ()


class ApiError(RuntimeError):
    """Raised when Notion or IGDB returns an error."""


class HltbError(RuntimeError):
    """Raised when HowLongToBeat cannot be queried (e.g. 403/block or changed route)."""

    def __init__(self, error_type: str, message: str, *, fatal_for_run: bool = False) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.fatal_for_run = fatal_for_run


def load_env_file(path: Path) -> None:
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


def clean_game_title(raw_name: str) -> str:
    """Strip release-date parentheticals and stray formatting from a Notion game title."""
    text = normalize_quotes(raw_name)
    text = re.sub(r"<[^>]+>", "", text).strip()
    # Peel trailing release-date annotations like "(June 18)" or "(Aug 4)"
    while True:
        match = re.search(r"\s*\(([^()]*)\)\s*$", text)
        if not match:
            break
        inside = match.group(1).strip()
        if RELEASE_HINT_PARENS_RE.search(inside):
            text = text[: match.start()].strip()
            continue
        break
    return re.sub(r"\s+", " ", text).strip()


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def normalize_title_for_match(text: str) -> str:
    cleaned = strip_accents(normalize_quotes(text)).lower()
    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"['`]", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9+]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _multiset_word_overlap(a: str, b: str) -> float:
    """Multiset word overlap so repeated words like 'map map' don't match 'map'."""
    a_words = Counter(a.split())
    b_words = Counter(b.split())
    if not a_words or not b_words:
        return 0.0
    inter = sum((a_words & b_words).values())
    denom = max(sum(a_words.values()), sum(b_words.values()))
    return inter / denom


def strip_leading_article(normalized: str) -> str:
    return re.sub(r"^(?:the|a|an)\s+", "", normalized).strip()


def seconds_to_half_hours(seconds: int) -> float | int | None:
    """Convert seconds to hours rounded to the nearest 0.5 (e.g. 14.5 or 12)."""
    if seconds <= 0:
        return None
    hours = round((seconds / 3600.0) * 2.0) / 2.0
    if hours <= 0:
        hours = 0.5
    return int(hours) if hours.is_integer() else hours


def map_igdb_platforms(platform_ids: list[int] | tuple[int, ...], *, include_backcompat: bool = True) -> tuple[str, ...]:
    table = IGDB_PLATFORM_MAP_BACKCOMPAT if include_backcompat else IGDB_PLATFORM_MAP_STRICT
    found = {table[pid] for pid in platform_ids if pid in table}
    return tuple(p for p in NOTION_PLATFORM_ORDER if p in found)


def is_manual_igdb_ids(raw: str | int | float | None) -> bool:
    """Return True if IGDB IDs is explicitly set to 0 (meaning manual / skip IGDB)."""
    if raw is None:
        return False
    if isinstance(raw, (int, float)):
        return int(raw) == 0
    tokens = re.findall(r"\d+", str(raw))
    return any(int(t) == 0 for t in tokens)


def parse_igdb_ids(raw: str | int | float | None) -> tuple[int, ...]:
    """Parse one or more comma/whitespace-separated IGDB IDs."""
    if raw is None:
        return ()
    if isinstance(raw, (int, float)):
        val = int(raw)
        return (val,) if val > 0 else ()
    ids: list[int] = []
    for token in re.findall(r"\d+", str(raw)):
        val = int(token)
        if val > 0 and val not in ids:
            ids.append(val)
    return tuple(ids)


def format_igdb_ids(ids: tuple[int, ...]) -> str:
    return ", ".join(str(i) for i in ids)


def _igdb_ids_prop(ids: tuple[int, ...]) -> dict[str, Any]:
    if not ids:
        return {"rich_text": []}
    return {"rich_text": [{"type": "text", "text": {"content": format_igdb_ids(ids)}}]}


def merge_platforms(
    existing: tuple[str, ...],
    discovered: tuple[str, ...],
    *,
    mark_error: bool = False,
    clear_error: bool = False,
) -> tuple[str, ...]:
    """Union existing and discovered platforms in stable Notion display order."""
    combined = set(existing) | set(discovered)
    if clear_error:
        combined.discard(ERROR_PLATFORM)
    if mark_error:
        combined.add(ERROR_PLATFORM)
    ordered = [p for p in NOTION_PLATFORM_ORDER if p in combined]
    for p in existing:
        if p not in ordered and p != ERROR_PLATFORM:
            ordered.append(p)
    if ERROR_PLATFORM in combined:
        ordered.append(ERROR_PLATFORM)
    return tuple(ordered)


def _http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body_bytes: bytes | None = None,
    timeout: int = HTTP_TIMEOUT_SECONDS,
    retries: int = MAX_RETRIES,
) -> tuple[int, str]:
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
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
            if attempt < retries - 1:
                time.sleep(float(2**attempt))
                last_err = exc
                continue
            raise ApiError(f"{method} {url} failed: {exc}") from exc

    raise ApiError(f"{method} {url} failed after {retries} retries: {last_err}")


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
) -> Any:
    req_headers = dict(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    _, text = _http_request(method, url, req_headers, data)
    return json.loads(text) if text else {}


class NotionClient:
    def __init__(self, token: str, api_version: str = NOTION_API_VERSION) -> None:
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": api_version,
            "Accept": "application/json",
        }

    def discover_data_source_id(self, database_id: str) -> str:
        payload = _http_json("GET", f"{NOTION_API_BASE}/databases/{database_id}", self.headers)
        sources = payload.get("data_sources") or []
        if not sources:
            raise ApiError(f"Database {database_id} returned no data_sources")
        return str(sources[0]["id"])

    def query_games(self, data_source_id: str, *, include_finished: bool = False) -> list[GameRow]:
        url = f"{NOTION_API_BASE}/data_sources/{data_source_id}/query"
        body: dict[str, Any] = {"page_size": 100}
        if not include_finished:
            body["filter"] = {
                "and": [
                    {"property": "Status", "select": {"does_not_equal": status}}
                    for status in FINISHED_STATUSES
                ]
            }
        rows: list[GameRow] = []
        cursor: str | None = None
        while True:
            if cursor:
                body["start_cursor"] = cursor
            elif "start_cursor" in body:
                del body["start_cursor"]
            resp = _http_json("POST", url, self.headers, body)
            for page in resp.get("results", []):
                rows.append(parse_notion_game_page(page))
            if not resp.get("has_more"):
                break
            cursor = resp.get("next_cursor")
            if not cursor:
                break
        return rows

    def update_page_properties(self, page_id: str, properties: dict[str, Any]) -> dict[str, Any]:
        return _http_json("PATCH", f"{NOTION_API_BASE}/pages/{page_id}", self.headers, {"properties": properties})


def parse_notion_game_page(page: dict[str, Any]) -> GameRow:
    props = page.get("properties", {})

    title_items = props.get("Name", {}).get("title", [])
    name = "".join(item.get("plain_text", "") for item in title_items).strip()

    status_obj = props.get("Status", {}).get("select")
    status = status_obj.get("name") if isinstance(status_obj, dict) else None

    own_obj = props.get("Own", {}).get("select")
    own = own_obj.get("name") if isinstance(own_obj, dict) else None

    platform_items = props.get("Platform", {}).get("multi_select", [])
    platforms = tuple(
        str(item["name"]) for item in platform_items if isinstance(item, dict) and item.get("name")
    )

    raw_length = props.get("Length", {}).get("number")
    length = float(raw_length) if isinstance(raw_length, (int, float)) else None

    igdb_ids_items = props.get("IGDB IDs", {}).get("rich_text", [])
    igdb_ids_text = "".join(item.get("plain_text", "") for item in igdb_ids_items).strip()
    igdb_manual = is_manual_igdb_ids(igdb_ids_text)
    igdb_ids = () if igdb_manual else parse_igdb_ids(igdb_ids_text)
    if not igdb_manual and not igdb_ids:
        raw_legacy_igdb = props.get("IGDB ID", {}).get("number")
        igdb_manual = is_manual_igdb_ids(raw_legacy_igdb)
        igdb_ids = () if igdb_manual else parse_igdb_ids(raw_legacy_igdb)

    notes_items = props.get("Notes", {}).get("rich_text", [])
    notes = "".join(item.get("plain_text", "") for item in notes_items).strip()

    return GameRow(
        page_id=str(page["id"]),
        url=str(page.get("url", "")),
        name=name,
        status=status,
        own=own,
        platforms=platforms,
        length=length,
        igdb_ids=igdb_ids,
        igdb_manual=igdb_manual,
        notes=notes,
    )


class IgdbClient:
    """Twitch OAuth2 + IGDB v4 Apicalypse client (stdlib only)."""

    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self._access_token: str | None = None
        self._last_call_ts: float = 0.0
        self._game_cache: dict[int, dict[str, Any]] = {}

    def _authenticate(self) -> str:
        if self._access_token:
            return self._access_token
        form = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            }
        ).encode("utf-8")
        _, text = _http_request(
            "POST",
            TWITCH_OAUTH_URL,
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            form,
        )
        payload = json.loads(text)
        token = payload.get("access_token")
        if not token:
            raise ApiError("Twitch OAuth response did not include access_token")
        self._access_token = str(token)
        return self._access_token

    def _query(self, endpoint: str, apicalypse: str) -> list[dict[str, Any]]:
        now = time.monotonic()
        wait = IGDB_MIN_INTERVAL_SECONDS - (now - self._last_call_ts)
        if wait > 0:
            time.sleep(wait)
        token = self._authenticate()
        headers = {
            "Client-ID": self.client_id,
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "text/plain",
        }
        _, text = _http_request(
            "POST",
            f"{IGDB_API_BASE}/{endpoint}",
            headers,
            apicalypse.encode("utf-8"),
        )
        self._last_call_ts = time.monotonic()
        data = json.loads(text) if text else []
        return list(data) if isinstance(data, list) else []

    def get_games_by_ids(self, igdb_ids: list[int] | tuple[int, ...]) -> dict[int, dict[str, Any]]:
        missing = [int(i) for i in igdb_ids if int(i) not in self._game_cache]
        if missing:
            id_list = ",".join(str(i) for i in sorted(set(missing)))
            query = (
                "fields id,name,slug,category,game_type,platforms,first_release_date,"
                "total_rating_count,rating_count,ports,remakes,remasters,expanded_games; "
                f"where id = ({id_list}); limit {len(missing)};"
            )
            for item in self._query("games", query):
                if isinstance(item.get("id"), int):
                    self._game_cache[item["id"]] = item
        return {int(i): self._game_cache[int(i)] for i in igdb_ids if int(i) in self._game_cache}

    def get_game(self, igdb_id: int) -> dict[str, Any] | None:
        return self.get_games_by_ids([igdb_id]).get(int(igdb_id))

    def search_games(self, title: str, limit: int = 10) -> list[dict[str, Any]]:
        escaped = title.replace("\\", "\\\\").replace('"', '\\"')
        query = (
            f'search "{escaped}"; '
            "fields id,name,slug,category,game_type,platforms,first_release_date,"
            "total_rating_count,rating_count,ports,remakes,remasters,expanded_games; "
            f"limit {int(limit)};"
        )
        results = self._query("games", query)
        for item in results:
            if isinstance(item.get("id"), int):
                self._game_cache[item["id"]] = item
        return results


def _igdb_release_year(game: dict[str, Any]) -> int | None:
    ts = game.get("first_release_date")
    if isinstance(ts, (int, float)):
        try:
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).year
        except (OSError, OverflowError, ValueError):
            return None
    return None


def score_igdb_candidate(
    clean_title: str,
    existing_platforms: tuple[str, ...],
    game: dict[str, Any],
    *,
    include_backcompat: bool = True,
) -> IgdbCandidate:
    igdb_id = int(game["id"])
    name = str(game.get("name") or "")
    slug = str(game.get("slug") or "")
    raw_platforms = tuple(
        int(p) for p in (game.get("platforms") or []) if isinstance(p, int)
    )
    mapped = map_igdb_platforms(raw_platforms, include_backcompat=include_backcompat)
    category = game.get("category")
    if category is None:
        category = game.get("game_type")
    category_int = int(category) if isinstance(category, int) else None
    rating_count = int(game.get("total_rating_count") or game.get("rating_count") or 0)
    release_year = _igdb_release_year(game)

    q_norm = normalize_title_for_match(clean_title)
    q_no_art = strip_leading_article(q_norm)
    c_norm = normalize_title_for_match(name)
    c_no_art = strip_leading_article(c_norm)

    score = 0.0
    reasons: list[str] = []

    if q_norm and q_norm == c_norm:
        score += 62.0
        reasons.append("exact-title")
    elif q_no_art and q_no_art == c_no_art:
        score += 56.0
        reasons.append("exact-title-no-article")
    else:
        overlap = _multiset_word_overlap(q_no_art, c_no_art)
        score += overlap * 42.0
        if overlap > 0:
            reasons.append(f"word-overlap={overlap:.2f}")

    if existing_platforms and mapped:
        overlap_plats = set(existing_platforms) & set(mapped)
        if overlap_plats:
            score += 20.0
            reasons.append(f"platform-overlap({','.join(sorted(overlap_plats))})")

    if category_int == 0:
        score += 14.0
        reasons.append("main-game")
    elif category_int in PREFERRED_IGDB_CATEGORIES or category_int is None:
        score += 6.0
    elif category_int in NON_MAIN_IGDB_CATEGORIES:
        score -= 18.0
        reasons.append(f"non-main-category({category_int})")

    if rating_count > 0:
        score += min(8.0, rating_count / 25.0)

    return IgdbCandidate(
        igdb_id=igdb_id,
        name=name,
        release_year=release_year,
        category=category_int,
        raw_platform_ids=raw_platforms,
        mapped_platforms=mapped,
        rating_count=rating_count,
        slug=slug,
        score=round(score, 2),
        reasons=tuple(reasons),
    )


def build_fallback_search_queries(clean_title: str) -> list[str]:
    """Generate fallback IGDB queries when the literal title returns 0 results.

    Handles IGDB's search tokenizer quirks (e.g. accented words like 'Séance'
    returning 0 results even when ASCII-folded) and generic trailing parentheticals
    like 'Kena (first in series)'.
    """
    queries: list[str] = [clean_title]

    # Strip any remaining parentheticals such as "(first in series)"
    no_parens = re.sub(r"\s*\([^()]*\)\s*", " ", clean_title).strip()
    no_parens = re.sub(r"\s+", " ", no_parens)
    if no_parens and no_parens not in queries:
        queries.append(no_parens)

    # Drop words containing diacritics (IGDB's search often fails on words like "Séance")
    words = no_parens.split()
    if any(strip_accents(w) != w for w in words):
        kept = [
            w
            for w in words
            if strip_accents(w) == w and w.lower() not in STOPWORDS_FOR_FALLBACK
        ]
        if kept:
            dropped = " ".join(kept)
            if dropped not in queries:
                queries.append(dropped)
        ascii_full = strip_accents(no_parens)
        if ascii_full and ascii_full not in queries:
            queries.append(ascii_full)

    return queries


def search_and_rank_igdb(
    igdb: IgdbClient,
    clean_title: str,
    existing_platforms: tuple[str, ...],
    *,
    include_backcompat: bool = True,
    limit: int = 5,
) -> list[IgdbCandidate]:
    raw: list[dict[str, Any]] = []
    for query in build_fallback_search_queries(clean_title):
        raw = igdb.search_games(query, limit=max(limit * 2, 10))
        if raw:
            break
    real_platforms = tuple(p for p in existing_platforms if p != ERROR_PLATFORM)
    candidates = [
        score_igdb_candidate(
            clean_title,
            real_platforms,
            game,
            include_backcompat=include_backcompat,
        )
        for game in raw
        if isinstance(game.get("id"), int)
    ]
    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates[:limit]


def choose_confident_igdb_candidate(candidates: list[IgdbCandidate]) -> IgdbCandidate | None:
    if not candidates:
        return None
    top = candidates[0]
    if top.score < 70.0:
        return None
    if len(candidates) > 1 and (top.score - candidates[1].score) < 12.0:
        return None
    return top


class HltbClient:
    """Polite, zero-dependency HowLongToBeat client using Python stdlib.

    Discovers HLTB's active search endpoint and auth token once per run.
    Never attempts to bypass Cloudflare/anti-bot challenges: if HLTB blocks
    or changes its frontend route format, raises HltbError so the caller logs
    the failure and stops hitting HLTB for the rest of the run.
    """

    def __init__(self, delay_seconds: float = DEFAULT_HLTB_DELAY_SECONDS) -> None:
        self.delay_seconds = max(0.0, delay_seconds)
        self._search_url: str | None = None
        self._extra_headers: dict[str, str] = {}
        self._initialized = False
        self._fatal_error: HltbError | None = None
        self._last_call_ts: float = 0.0
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar)
        )

    def _open_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body_bytes: bytes | None = None,
    ) -> tuple[int, str]:
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise ApiError(f"{method} {url} -> HTTP {exc.code}: {err_body[:400]}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ApiError(f"{method} {url} failed: {exc}") from exc

    def _base_headers(self) -> dict[str, str]:
        return {
            "User-Agent": HLTB_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Origin": HLTB_BASE_URL,
            "Referer": f"{HLTB_BASE_URL}/",
        }

    def _polite_sleep(self) -> None:
        if self._last_call_ts <= 0 or self.delay_seconds <= 0:
            return
        wait = self.delay_seconds - (time.monotonic() - self._last_call_ts)
        if wait > 0:
            time.sleep(wait)

    def _try_init_handshake(self, init_path: str) -> dict[str, str] | None:
        init_url = f"{HLTB_BASE_URL}{init_path}?t={int(time.time() * 1000)}"
        try:
            _, init_text = self._open_request("GET", init_url, self._base_headers())
            init_data = json.loads(init_text)
        except (ApiError, ValueError):
            return None
        if not isinstance(init_data, dict):
            return None
        token = init_data.get("token")
        if not token:
            return None
        extra: dict[str, str] = {"x-auth-token": str(token)}
        hp_key = init_data.get("hpKey")
        hp_val = init_data.get("hpVal")
        if hp_key and hp_val:
            extra["x-hp-key"] = str(hp_key)
            extra["x-hp-val"] = str(hp_val)
        return extra

    def _discover_endpoint(self) -> tuple[str, dict[str, str]]:
        # Strategy 1: Try known HLTB /init token handshakes (populates cookies + x-auth-token)
        for init_path, search_path in (
            ("/api/search/init", "/api/search/site"),
            ("/api/finder/init", "/api/finder"),
        ):
            extra = self._try_init_handshake(init_path)
            if extra is not None:
                return f"{HLTB_BASE_URL}{search_path}", extra

        # Strategy 2: Parse homepage HTML for _app-*.js bundle and extract /api/<route>
        try:
            html_headers = {**self._base_headers(), "Accept": "text/html,application/xhtml+xml"}
            _, html = self._open_request("GET", f"{HLTB_BASE_URL}/", html_headers)
        except ApiError as exc:
            err_type = "http_403" if "HTTP 403" in str(exc) else "endpoint_discovery_failed"
            raise HltbError(
                err_type,
                f"Failed to load HowLongToBeat homepage: {exc}",
                fatal_for_run=True,
            ) from exc

        script_paths = re.findall(r'src="(/_next/static/chunks/pages/_app-[^"]+\.js)"', html)
        if not script_paths:
            script_paths = re.findall(r'src="(/_next/static/chunks/[^"]+\.js)"', html)[:6]

        for script_path in script_paths:
            try:
                _, js_text = self._open_request(
                    "GET", f"{HLTB_BASE_URL}{script_path}", self._base_headers()
                )
            except ApiError:
                continue
            route_match = re.search(
                r'fetch\(\s*["\'](/api/(?:search|finder|locate|s)[^"\']*)["\']\s*,\s*\{\s*method:\s*["\']POST["\']',
                js_text,
            )
            if route_match:
                route = route_match.group(1)
                prefix = "/".join(route.split("/")[:3])
                extra = self._try_init_handshake(f"{prefix}/init") or {}
                return f"{HLTB_BASE_URL}{route}", extra

        raise HltbError(
            "endpoint_discovery_failed",
            "Could not discover HowLongToBeat search endpoint (frontend structure may have changed)",
            fatal_for_run=True,
        )

    def _ensure_initialized(self) -> None:
        if self._fatal_error is not None:
            raise self._fatal_error
        if self._initialized:
            return
        try:
            self._search_url, self._extra_headers = self._discover_endpoint()
            self._initialized = True
        except HltbError as exc:
            if exc.fatal_for_run:
                self._fatal_error = exc
            raise

    def search_game(self, title: str) -> list[HltbResult]:
        self._ensure_initialized()
        assert self._search_url is not None

        self._polite_sleep()
        terms = [t for t in re.split(r"\s+", title.strip()) if t]
        payload = {
            "searchType": "games",
            "searchTerms": terms,
            "searchPage": 1,
            "size": 10,
            "searchOptions": {
                "games": {
                    "userId": 0,
                    "platform": "",
                    "sortCategory": "popular",
                    "rangeCategory": "main",
                    "rangeTime": {"min": None, "max": None},
                    "gameplay": {"perspective": "", "flow": "", "genre": "", "difficulty": ""},
                    "rangeYear": {"min": "", "max": ""},
                    "modifier": "",
                },
                "users": {"sortCategory": "postcount"},
                "lists": {"sortCategory": "popular"},
                "filter": "",
                "sort": 0,
                "randomizer": 0,
            },
            "useCache": True,
        }
        headers = {
            **self._base_headers(),
            **self._extra_headers,
            "Content-Type": "application/json",
        }
        try:
            _, text = self._open_request(
                "POST",
                self._search_url,
                headers,
                json.dumps(payload).encode("utf-8"),
            )
            self._last_call_ts = time.monotonic()
        except ApiError as exc:
            self._last_call_ts = time.monotonic()
            msg = str(exc)
            if "HTTP 403" in msg or "HTTP 404" in msg:
                err_type = "http_403" if "HTTP 403" in msg else "endpoint_changed"
                err = HltbError(
                    err_type,
                    f"HowLongToBeat search failed ({msg})",
                    fatal_for_run=True,
                )
                self._fatal_error = err
                raise err from exc
            raise HltbError("request_failed", f"HowLongToBeat search error for '{title}': {msg}") from exc

        try:
            body = json.loads(text)
        except ValueError as exc:
            raise HltbError("invalid_json", f"HowLongToBeat returned non-JSON for '{title}'") from exc

        return parse_hltb_search_response(title, body)


def _title_similarity(query: str, candidate: str) -> float:
    q_norm = normalize_title_for_match(query)
    c_norm = normalize_title_for_match(candidate)
    if not q_norm or not c_norm:
        return 0.0
    if q_norm == c_norm:
        return 1.0
    q_no_art = strip_leading_article(q_norm)
    c_no_art = strip_leading_article(c_norm)
    if q_no_art == c_no_art:
        return 0.96
    return round(_multiset_word_overlap(q_no_art, c_no_art), 4)


def parse_hltb_search_response(query: str, payload: dict[str, Any]) -> list[HltbResult]:
    results: list[HltbResult] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        game_name = str(item.get("game_name") or "").strip()
        if not game_name:
            continue
        game_id = int(item.get("game_id") or item.get("id") or 0)
        comp_main = int(item.get("comp_main") or 0)
        comp_plus = int(item.get("comp_plus") or 0)
        comp_100 = int(item.get("comp_100") or 0)
        raw_year = item.get("release_world")
        year = int(raw_year) if isinstance(raw_year, int) and raw_year > 1970 else None
        sim = _title_similarity(query, game_name)
        results.append(
            HltbResult(
                game_id=game_id,
                game_name=game_name,
                comp_main_sec=comp_main,
                comp_plus_sec=comp_plus,
                comp_100_sec=comp_100,
                release_year=year,
                similarity=sim,
            )
        )
    results.sort(key=lambda r: (r.similarity, r.comp_plus_sec > 0), reverse=True)
    return results


def choose_best_hltb_match(results: list[HltbResult]) -> HltbResult | None:
    if not results:
        return None
    top = results[0]
    if top.similarity >= 0.85:
        return top
    return None


class ErrorLogger:
    """Appends structured JSONL error records to disk for periodic agent/human review."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, records: list[ErrorRecord] | tuple[ErrorRecord, ...]) -> None:
        if not records:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            for rec in records:
                fh.write(
                    json.dumps(
                        {
                            "timestamp": rec.timestamp,
                            "source": rec.source,
                            "error_type": rec.error_type,
                            "game_name": rec.game_name,
                            "page_id": rec.page_id,
                            "notion_url": rec.notion_url,
                            "message": rec.message,
                            "details": rec.details,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )


def plan_game_update(
    row: GameRow,
    *,
    igdb: IgdbClient | None,
    hltb: HltbClient | None,
    now_iso: str,
    include_backcompat: bool = True,
    refresh_platforms: bool = False,
    refresh_length: bool = False,
    check_unreleased_length: bool = False,
) -> GamePlan:
    """Plan Notion updates and error records for a single game row."""
    clean_title = clean_game_title(row.name)
    patch: dict[str, Any] = {}
    summary_parts: list[str] = []
    errors: list[ErrorRecord] = []
    igdb_candidates: tuple[IgdbCandidate, ...] = ()

    # --- 1. IGDB platforms (supports 1 or more comma-separated IGDB IDs; 0 = manual) ---
    if row.igdb_manual:
        if ERROR_PLATFORM in row.platforms:
            cleaned_plats = merge_platforms(row.platforms, (), clear_error=True)
            patch["Platform"] = {"multi_select": [{"name": p} for p in cleaned_plats]}
            summary_parts.append(f"Platform -[{ERROR_PLATFORM}] (manual IGDB ID=0)")
    elif igdb is not None and (not row.igdb_ids or refresh_platforms):
        assert igdb is not None
        try:
            matched_games: list[dict[str, Any]] = []
            igdb_lookup_failed = False

            if row.igdb_ids:
                fetched = igdb.get_games_by_ids(row.igdb_ids)
                missing_ids = [i for i in row.igdb_ids if i not in fetched]
                if missing_ids:
                    igdb_lookup_failed = True
                    errors.append(
                        ErrorRecord(
                            timestamp=now_iso,
                            source="igdb",
                            error_type="not_found",
                            game_name=row.name,
                            page_id=row.page_id,
                            notion_url=row.url,
                            message=f"IGDB ID(s) {missing_ids} returned no game",
                        )
                    )
                matched_games = [fetched[i] for i in row.igdb_ids if i in fetched]
            else:
                ranked = search_and_rank_igdb(
                    igdb,
                    clean_title,
                    row.platforms,
                    include_backcompat=include_backcompat,
                    limit=5,
                )
                igdb_candidates = tuple(ranked)
                chosen = choose_confident_igdb_candidate(ranked)
                if chosen is None:
                    igdb_lookup_failed = True
                    err_type = "ambiguous_match" if ranked else "no_match"
                    errors.append(
                        ErrorRecord(
                            timestamp=now_iso,
                            source="igdb",
                            error_type=err_type,
                            game_name=row.name,
                            page_id=row.page_id,
                            notion_url=row.url,
                            message=(
                                f"No confident IGDB match for '{clean_title}' "
                                f"(run --dump-candidates / --resolve or set IGDB IDs)"
                            ),
                            details={
                                "candidates": [
                                    {
                                        "igdb_id": c.igdb_id,
                                        "name": c.name,
                                        "year": c.release_year,
                                        "platforms": list(c.mapped_platforms),
                                        "score": c.score,
                                    }
                                    for c in ranked[:3]
                                ]
                            },
                        )
                    )
                else:
                    matched_games = [
                        {
                            "id": chosen.igdb_id,
                            "name": chosen.name,
                            "platforms": list(chosen.raw_platform_ids),
                        }
                    ]
                    patch["IGDB IDs"] = _igdb_ids_prop((chosen.igdb_id,))
                    summary_parts.append(f"IGDB IDs={chosen.igdb_id} ({chosen.name})")

            if igdb_lookup_failed and not matched_games:
                merged = merge_platforms(row.platforms, (), mark_error=True)
                if set(merged) != set(row.platforms):
                    patch["Platform"] = {"multi_select": [{"name": p} for p in merged]}
                    summary_parts.append(f"Platform +[{ERROR_PLATFORM}]")
            elif matched_games:
                raw_pids: list[int] = []
                for g in matched_games:
                    for p in g.get("platforms") or []:
                        if isinstance(p, int) and p not in raw_pids:
                            raw_pids.append(p)
                discovered = map_igdb_platforms(raw_pids, include_backcompat=include_backcompat)
                merged = merge_platforms(
                    row.platforms,
                    discovered,
                    mark_error=igdb_lookup_failed,
                    clear_error=not igdb_lookup_failed,
                )
                if set(merged) != set(row.platforms):
                    added = [p for p in merged if p not in row.platforms]
                    removed = [p for p in row.platforms if p not in merged]
                    patch["Platform"] = {"multi_select": [{"name": p} for p in merged]}
                    if added:
                        summary_parts.append(f"Platform +[{', '.join(added)}]")
                    if removed:
                        summary_parts.append(f"Platform -[{', '.join(removed)}]")
        except ApiError as exc:
            errors.append(
                ErrorRecord(
                    timestamp=now_iso,
                    source="igdb",
                    error_type="api_error",
                    game_name=row.name,
                    page_id=row.page_id,
                    notion_url=row.url,
                    message=str(exc),
                )
            )

    # --- 2. HowLongToBeat Main + Extras length (no IGDB fallback) ---
    is_unreleased = row.own == "Not Out"
    should_check_hltb = (
        hltb is not None
        and (row.length is None or refresh_length)
        and (not is_unreleased or check_unreleased_length)
    )
    if should_check_hltb:
        assert hltb is not None
        try:
            hltb_results = hltb.search_game(clean_title)
            best = choose_best_hltb_match(hltb_results)
            if best is None:
                errors.append(
                    ErrorRecord(
                        timestamp=now_iso,
                        source="hltb",
                        error_type="no_match",
                        game_name=row.name,
                        page_id=row.page_id,
                        notion_url=row.url,
                        message=f"No confident HowLongToBeat match for '{clean_title}'",
                        details={
                            "top_candidates": [
                                {"id": r.game_id, "name": r.game_name, "similarity": r.similarity}
                                for r in hltb_results[:3]
                            ]
                        },
                    )
                )
            else:
                hours = seconds_to_half_hours(best.comp_plus_sec)
                if hours is None:
                    errors.append(
                        ErrorRecord(
                            timestamp=now_iso,
                            source="hltb",
                            error_type="missing_main_plus_extras",
                            game_name=row.name,
                            page_id=row.page_id,
                            notion_url=row.url,
                            message=(
                                f"HowLongToBeat matched '{best.game_name}' (id={best.game_id}) "
                                f"but Main + Extras time is empty"
                            ),
                            details={"hltb_id": best.game_id, "hltb_name": best.game_name},
                        )
                    )
                elif row.length != float(hours):
                    patch["Length"] = {"number": hours}
                    summary_parts.append(f"Length={hours}h (HLTB '{best.game_name}')")
        except HltbError as exc:
            errors.append(
                ErrorRecord(
                    timestamp=now_iso,
                    source="hltb",
                    error_type=exc.error_type,
                    game_name=row.name,
                    page_id=row.page_id,
                    notion_url=row.url,
                    message=str(exc),
                    details={"fatal_for_run": exc.fatal_for_run},
                )
            )

    return GamePlan(
        row=row,
        clean_title=clean_title,
        properties_patch=patch,
        summary_parts=tuple(summary_parts),
        errors=tuple(errors),
        igdb_candidates=igdb_candidates,
    )


def _build_candidate_record(
    igdb: IgdbClient,
    row: GameRow,
    cands: list[IgdbCandidate] | tuple[IgdbCandidate, ...],
    *,
    include_backcompat: bool,
) -> dict[str, Any]:
    related_ids: list[int] = []
    for c in cands[:3]:
        raw = igdb._game_cache.get(c.igdb_id, {})
        for rel_key in ("ports", "remakes", "remasters", "expanded_games"):
            for rid in raw.get(rel_key) or []:
                if isinstance(rid, int) and rid not in related_ids:
                    related_ids.append(rid)
    related_map = igdb.get_games_by_ids(related_ids) if related_ids else {}

    cand_list = []
    for c in cands:
        raw = igdb._game_cache.get(c.igdb_id, {})
        rel_summaries = []
        for rel_key in ("ports", "remakes", "remasters", "expanded_games"):
            for rid in raw.get(rel_key) or []:
                if rid in related_map:
                    rg = related_map[rid]
                    rp = map_igdb_platforms(
                        [int(p) for p in (rg.get("platforms") or []) if isinstance(p, int)],
                        include_backcompat=include_backcompat,
                    )
                    if rp:
                        rel_summaries.append(
                            {
                                "relation": rel_key,
                                "igdb_id": rid,
                                "name": rg.get("name"),
                                "year": _igdb_release_year(rg),
                                "platforms": list(rp),
                            }
                        )
        cand_list.append(
            {
                "igdb_id": c.igdb_id,
                "name": c.name,
                "year": c.release_year,
                "category": c.category,
                "platforms": list(c.mapped_platforms),
                "rating_count": c.rating_count,
                "score": c.score,
                "reasons": list(c.reasons),
                "related_editions": rel_summaries,
            }
        )
    return {
        "page_id": row.page_id,
        "name": row.name,
        "clean_title": clean_game_title(row.name),
        "status": row.status,
        "own": row.own,
        "notes": row.notes,
        "current_platforms": list(row.platforms),
        "current_igdb_ids": list(row.igdb_ids),
        "candidates": cand_list,
    }


def _find_agy_binary() -> str | None:
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        return env_bin if Path(env_bin).is_file() else shutil.which(env_bin)
    found = shutil.which("agy")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "agy"
    if local_bin.is_file():
        return str(local_bin)
    return None


def parse_and_validate_agy_output(
    stdout_text: str,
    candidate_records: list[dict[str, Any]],
) -> dict[str, tuple[tuple[int, ...], str]]:
    """Parse agy --output-format json output and validate IDs against each row's allowlist.

    Returns {page_id: (valid_igdb_ids_tuple, reason)} for high-confidence matches only.
    """
    envelope = json.loads(stdout_text)
    structured = envelope.get("structured_output")
    if structured is None:
        resp_text = envelope.get("response") or ""
        structured = json.loads(resp_text)
    if not isinstance(structured, dict):
        raise ValueError("agy output did not contain a JSON object")

    allowlists: dict[str, set[int]] = {}
    for rec in candidate_records:
        allowed: set[int] = set()
        for c in rec.get("candidates") or []:
            if isinstance(c.get("igdb_id"), int):
                allowed.add(c["igdb_id"])
            for rel in c.get("related_editions") or []:
                if isinstance(rel.get("igdb_id"), int):
                    allowed.add(rel["igdb_id"])
        allowlists[str(rec["page_id"])] = allowed

    resolved: dict[str, tuple[tuple[int, ...], str]] = {}
    for item in structured.get("resolutions") or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("page_id") or "")
        if pid not in allowlists:
            continue
        if item.get("confidence") != "high":
            continue
        raw_ids = item.get("igdb_ids") or []
        valid_ids: list[int] = []
        for x in raw_ids:
            if isinstance(x, int) and x in allowlists[pid] and x not in valid_ids:
                valid_ids.append(x)
        if valid_ids:
            resolved[pid] = (tuple(valid_ids), str(item.get("reason") or ""))
    return resolved


def resolve_ambiguous_with_agy(
    candidate_records: list[dict[str, Any]],
    *,
    agy_model: str | None = None,
    timeout_seconds: int = DEFAULT_AGY_TIMEOUT_SECONDS,
) -> dict[str, tuple[tuple[int, ...], str]]:
    """Invoke headless `agy -p` in /tmp with --json-schema to resolve ambiguous IGDB IDs."""
    agy_bin = _find_agy_binary()
    if not agy_bin:
        raise ApiError("agy binary not found (set AGY_BIN or pass --no-agy)")

    prompt = (
        "You are matching a user's Notion video game watchlist entries to IGDB game IDs.\n"
        "For each entry in the JSON array below, pick the exact IGDB ID(s) from its "
        "`candidates` or `related_editions` that represent the game the user wants to play "
        "on their modern platforms (Web, iOS, Mac, PS5, Switch/Switch 2, PC).\n"
        "Rules:\n"
        "- Only return IDs that explicitly appear in that entry's `candidates` or `related_editions`.\n"
        "- Include multiple IDs when a game's modern ports/remasters/Director's Cut are split across "
        "separate IGDB entries (e.g., an iOS port + a PC port, or base game + Director's Cut on PC).\n"
        "- Prefer modern ports/remasters that actually run on the user's platforms over retro-only "
        "originals with empty platforms, and avoid Deluxe/Collector's editions unless the user asked for one.\n"
        "- If none of the candidates clearly match the game, set confidence='low' and igdb_ids=[].\n"
        "- Do not use any tools; decide solely from the JSON below.\n\n"
        f"{json.dumps(candidate_records, ensure_ascii=False)}"
    )

    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--disable-slash-commands",
        "--sandbox",
        "--print-timeout",
        f"{int(timeout_seconds)}s",
        "--json-schema",
        json.dumps(AGY_RESOLUTION_SCHEMA, separators=(",", ":")),
    ]
    if agy_model:
        cmd.extend(["--model", agy_model])

    try:
        proc = subprocess.run(
            cmd,
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            timeout=timeout_seconds + 30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApiError(f"Failed to run agy: {exc}") from exc

    if proc.returncode != 0:
        err_snippet = (proc.stderr or proc.stdout or "").strip()[:400]
        raise ApiError(f"agy exited with code {proc.returncode}: {err_snippet}")

    try:
        return parse_and_validate_agy_output(proc.stdout, candidate_records)
    except (ValueError, KeyError) as exc:
        raise ApiError(f"Could not parse agy JSON output: {exc}") from exc


def run_dump_candidates(
    igdb: IgdbClient,
    rows: list[GameRow],
    output_path: Path,
    *,
    include_backcompat: bool,
    only_missing: bool = True,
) -> int:
    """Dump IGDB candidates (including linked ports/remakes/remasters) to JSON for AGY review."""
    targets = [
        r for r in rows if not r.igdb_manual and (not r.igdb_ids if only_missing else True)
    ]
    entries: list[dict[str, Any]] = []
    for row in targets:
        clean = clean_game_title(row.name)
        cands = search_and_rank_igdb(
            igdb,
            clean,
            row.platforms,
            include_backcompat=include_backcompat,
            limit=5,
        )
        entries.append(
            _build_candidate_record(igdb, row, cands, include_backcompat=include_backcompat)
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {len(entries)} game candidate record(s) to {output_path}")
    return 0


def run_apply_ids(
    notion: NotionClient,
    mapping_path: Path,
    *,
    dry_run: bool,
) -> int:
    """Apply a JSON mapping of {page_id: [igdb_id, ...]} into Notion IGDB IDs."""
    raw = json.loads(mapping_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        print("Error: --apply-ids JSON must be an object mapping page_id -> [igdb_ids]", file=sys.stderr)
        return 2
    updated = 0
    for page_id, id_val in raw.items():
        if isinstance(id_val, list):
            ids = tuple(int(x) for x in id_val if int(x) > 0)
        else:
            ids = parse_igdb_ids(id_val)
        if not ids:
            continue
        if dry_run:
            print(f"  [dry-run] Would set {page_id} IGDB IDs = {format_igdb_ids(ids)}")
        else:
            notion.update_page_properties(str(page_id), {"IGDB IDs": _igdb_ids_prop(ids)})
            print(f"  Saved {page_id} IGDB IDs = {format_igdb_ids(ids)}")
        updated += 1
    print(f"Done. {'Would update' if dry_run else 'Updated'} {updated} page(s).")
    return 0


def run_interactive_resolve(
    notion: NotionClient,
    igdb: IgdbClient,
    rows: list[GameRow],
    *,
    include_backcompat: bool,
    dry_run: bool,
) -> int:
    missing = [r for r in rows if not r.igdb_ids and not r.igdb_manual]
    if not missing:
        print("All queried games already have IGDB IDs set.")
        return 0

    print(f"Found {len(missing)} game(s) missing IGDB IDs.\n")
    updated = 0
    for idx, row in enumerate(missing, start=1):
        query = clean_game_title(row.name)
        plats = ", ".join(row.platforms) or "-"
        print(f"[{idx}/{len(missing)}] {row.name}  (Status={row.status or '-'}, Platform={plats})")

        while True:
            candidates = search_and_rank_igdb(
                igdb,
                query,
                row.platforms,
                include_backcompat=include_backcompat,
                limit=5,
            )
            if not candidates:
                print(f"  No IGDB results for '{query}'.")
            else:
                for i, cand in enumerate(candidates, start=1):
                    year = str(cand.release_year) if cand.release_year else "----"
                    mapped = ", ".join(cand.mapped_platforms) or "none of yours"
                    print(
                        f"  {i}) [{cand.igdb_id}] {cand.name} ({year}) | "
                        f"platforms: {mapped} | score={cand.score:.0f}"
                    )
                    if cand.slug:
                        print(f"     https://www.igdb.com/games/{cand.slug}")

            prompt = (
                "  Choose 1-5 (comma-separated for multiple, e.g. '1,4'), "
                "IDs ('id:89828,206320'), 'q:<new search>', or Enter to skip: "
            )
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

            selected_ids: list[int] = []
            if choice.lower().startswith("id:"):
                selected_ids = list(parse_igdb_ids(choice[3:]))
            else:
                parts = [p.strip() for p in choice.split(",") if p.strip()]
                valid = True
                for part in parts:
                    if not part.isdigit():
                        valid = False
                        break
                    num = int(part)
                    if 1 <= num <= len(candidates):
                        cid = candidates[num - 1].igdb_id
                        if cid not in selected_ids:
                            selected_ids.append(cid)
                    elif num > 5:
                        if num not in selected_ids:
                            selected_ids.append(num)
                    else:
                        valid = False
                        break
                if not valid:
                    selected_ids = []

            if not selected_ids:
                print("  Invalid choice; try again.")
                continue

            ids_tuple = tuple(selected_ids)
            if dry_run:
                print(f"  [dry-run] Would set IGDB IDs = {format_igdb_ids(ids_tuple)}\n")
            else:
                notion.update_page_properties(row.page_id, {"IGDB IDs": _igdb_ids_prop(ids_tuple)})
                print(f"  Saved IGDB IDs = {format_igdb_ids(ids_tuple)}\n")
            updated += 1
            break

    print(f"Done. {'Would update' if dry_run else 'Updated'} {updated} game(s).")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync IGDB platforms and HowLongToBeat Main + Extras lengths into Notion.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_PATH,
        help=f"Optional KEY=VALUE env file (default: {DEFAULT_ENV_PATH})",
    )
    parser.add_argument(
        "--error-log",
        type=Path,
        default=None,
        help=f"JSONL error log file path (default: env ERROR_LOG_PATH or {DEFAULT_ERROR_LOG_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Print planned updates without writing to Notion or the error log.",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="Interactively search and save IGDB IDs for games missing them.",
    )
    parser.add_argument(
        "--dump-candidates",
        type=Path,
        default=None,
        help="Write IGDB candidates + related ports/remasters for rows missing IGDB IDs to JSON.",
    )
    parser.add_argument(
        "--apply-ids",
        type=Path,
        default=None,
        help="Apply a JSON mapping {page_id: [igdb_id, ...]} into Notion IGDB IDs.",
    )
    parser.add_argument(
        "--include-finished",
        action="store_true",
        help="Also process Done and Abandoned rows (skipped by default).",
    )
    parser.add_argument(
        "--refresh-platforms",
        action="store_true",
        help="Re-check IGDB platforms even for rows that already have an IGDB ID.",
    )
    parser.add_argument(
        "--refresh-length",
        action="store_true",
        help="Re-fetch HowLongToBeat Main + Extras even when Length is already set.",
    )
    parser.add_argument(
        "--check-unreleased-length",
        action="store_true",
        help="Also query HowLongToBeat for rows with Own = Not Out.",
    )
    parser.add_argument(
        "--strict-platforms",
        action="store_true",
        help="Disable PS4 -> PS5 and Switch 1 -> Switch backward-compatibility mapping.",
    )
    parser.add_argument(
        "--skip-igdb",
        action="store_true",
        help="Skip IGDB platform lookups.",
    )
    parser.add_argument(
        "--skip-hltb",
        action="store_true",
        help="Skip HowLongToBeat length lookups.",
    )
    parser.add_argument(
        "--hltb-delay",
        type=float,
        default=None,
        help=f"Polite delay in seconds between HLTB requests (default: {DEFAULT_HLTB_DELAY_SECONDS}).",
    )
    parser.add_argument(
        "--no-agy",
        action="store_true",
        help="Disable automatic headless `agy` resolution for ambiguous IGDB matches.",
    )
    parser.add_argument(
        "--agy-model",
        type=str,
        default=None,
        help="Optional model name passed to `agy --model` when resolving ambiguous IGDB matches.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Print unchanged/skipped rows as well.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.env_file:
        load_env_file(args.env_file)

    notion_token = os.environ.get("NOTION_TOKEN", "").strip()
    igdb_client_id = os.environ.get("IGDB_CLIENT_ID", "").strip()
    igdb_client_secret = os.environ.get("IGDB_CLIENT_SECRET", "").strip()
    data_source_id = os.environ.get("NOTION_GAMES_DATA_SOURCE_ID", DEFAULT_NOTION_DATA_SOURCE_ID).strip()
    database_id = os.environ.get("NOTION_GAMES_DATABASE_ID", DEFAULT_NOTION_DATABASE_ID).strip()
    tz_name = os.environ.get("TZ", DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE

    error_log_path = (
        args.error_log
        if args.error_log is not None
        else Path(os.environ.get("ERROR_LOG_PATH", str(DEFAULT_ERROR_LOG_PATH))).expanduser()
    )
    hltb_delay = (
        args.hltb_delay
        if args.hltb_delay is not None
        else float(os.environ.get("HLTB_DELAY_SECONDS", str(DEFAULT_HLTB_DELAY_SECONDS)))
    )

    if not notion_token:
        print("Error: NOTION_TOKEN is not set.", file=sys.stderr)
        return 2
    if not args.skip_igdb and not args.apply_ids and (not igdb_client_id or not igdb_client_secret):
        print("Error: IGDB_CLIENT_ID and IGDB_CLIENT_SECRET must be set (or pass --skip-igdb).", file=sys.stderr)
        return 2

    now_iso = dt.datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")
    include_backcompat = not args.strict_platforms

    notion = NotionClient(notion_token)
    if args.apply_ids is not None:
        return run_apply_ids(notion, args.apply_ids, dry_run=args.dry_run)

    if not data_source_id:
        data_source_id = notion.discover_data_source_id(database_id)

    rows = notion.query_games(data_source_id, include_finished=args.include_finished)
    print(f"[{now_iso}] Loaded {len(rows)} game(s) from Notion.")

    igdb = IgdbClient(igdb_client_id, igdb_client_secret) if not args.skip_igdb else None
    if args.dump_candidates is not None:
        if igdb is None:
            print("Error: --dump-candidates requires IGDB credentials.", file=sys.stderr)
            return 2
        return run_dump_candidates(
            igdb,
            rows,
            args.dump_candidates,
            include_backcompat=include_backcompat,
        )

    if args.resolve:
        if igdb is None:
            print("Error: --resolve requires IGDB credentials.", file=sys.stderr)
            return 2
        return run_interactive_resolve(
            notion,
            igdb,
            rows,
            include_backcompat=include_backcompat,
            dry_run=args.dry_run,
        )

    hltb = HltbClient(delay_seconds=hltb_delay) if not args.skip_hltb else None
    error_logger = ErrorLogger(error_log_path)
    use_agy = (
        not args.no_agy
        and os.environ.get("USE_AGY_RESOLVE", "1").strip().lower() not in ("0", "false", "no")
    )
    agy_model = args.agy_model or os.environ.get("AGY_MODEL", "").strip() or None

    # Pass 1: plan updates for every row
    plans: list[GamePlan] = []
    hltb_fatal_logged = False

    for row in rows:
        active_hltb = None if hltb_fatal_logged else hltb
        plan = plan_game_update(
            row,
            igdb=igdb,
            hltb=active_hltb,
            now_iso=now_iso,
            include_backcompat=include_backcompat,
            refresh_platforms=args.refresh_platforms,
            refresh_length=args.refresh_length,
            check_unreleased_length=args.check_unreleased_length,
        )
        for err in plan.errors:
            if err.source == "hltb" and err.details.get("fatal_for_run"):
                hltb_fatal_logged = True
        plans.append(plan)

    # Pass 2: if any rows had ambiguous IGDB candidates, batch-resolve them with headless `agy`
    all_errors: list[ErrorRecord] = []
    ambiguous_indices = [
        idx
        for idx, p in enumerate(plans)
        if igdb is not None
        and not p.row.igdb_ids
        and not p.row.igdb_manual
        and p.igdb_candidates
        and any(e.source == "igdb" and e.error_type == "ambiguous_match" for e in p.errors)
    ]
    if use_agy and igdb is not None and ambiguous_indices:
        candidate_records = [
            _build_candidate_record(
                igdb,
                plans[idx].row,
                plans[idx].igdb_candidates,
                include_backcompat=include_backcompat,
            )
            for idx in ambiguous_indices
        ]
        print(f"Invoking headless agy to resolve {len(candidate_records)} ambiguous IGDB match(es)...")
        try:
            agy_resolved = resolve_ambiguous_with_agy(candidate_records, agy_model=agy_model)
        except ApiError as exc:
            agy_err = ErrorRecord(
                timestamp=now_iso,
                source="agy",
                error_type="agy_failed",
                game_name=f"batch({len(candidate_records)})",
                page_id="",
                notion_url="",
                message=str(exc),
            )
            all_errors.append(agy_err)
            print(f"  [ERROR:agy/agy_failed] {exc}", file=sys.stderr)
            agy_resolved = {}

        for idx in ambiguous_indices:
            orig_plan = plans[idx]
            pid = orig_plan.row.page_id
            if pid not in agy_resolved:
                continue
            resolved_ids, agy_reason = agy_resolved[pid]
            fetched = igdb.get_games_by_ids(resolved_ids)
            raw_pids: list[int] = []
            for gid in resolved_ids:
                g = fetched.get(gid)
                if g:
                    for p_id in g.get("platforms") or []:
                        if isinstance(p_id, int) and p_id not in raw_pids:
                            raw_pids.append(p_id)
            discovered = map_igdb_platforms(raw_pids, include_backcompat=include_backcompat)
            merged = merge_platforms(orig_plan.row.platforms, discovered, clear_error=True)

            new_patch = dict(orig_plan.properties_patch)
            new_patch["IGDB IDs"] = _igdb_ids_prop(resolved_ids)
            new_parts = [
                part for part in orig_plan.summary_parts if not part.startswith("Platform +[Error]")
            ]
            new_parts.insert(0, f"IGDB IDs={format_igdb_ids(resolved_ids)} (agy: {agy_reason})")
            if set(merged) != set(orig_plan.row.platforms):
                added = [p for p in merged if p not in orig_plan.row.platforms]
                removed = [p for p in orig_plan.row.platforms if p not in merged]
                new_patch["Platform"] = {"multi_select": [{"name": p} for p in merged]}
                if added:
                    new_parts.append(f"Platform +[{', '.join(added)}]")
                if removed:
                    new_parts.append(f"Platform -[{', '.join(removed)}]")
            else:
                new_patch.pop("Platform", None)

            remaining_errors = tuple(
                e for e in orig_plan.errors if not (e.source == "igdb" and e.error_type == "ambiguous_match")
            )
            plans[idx] = GamePlan(
                row=orig_plan.row,
                clean_title=orig_plan.clean_title,
                properties_patch=new_patch,
                summary_parts=tuple(new_parts),
                errors=remaining_errors,
            )

    # Pass 3: apply patches and log errors
    updated = 0
    unchanged = 0
    for plan in plans:
        row = plan.row
        for err in plan.errors:
            all_errors.append(err)
            print(f"  [ERROR:{err.source}/{err.error_type}] {row.name}: {err.message}", file=sys.stderr)

        if plan.properties_patch:
            prefix = "[dry-run] " if args.dry_run else ""
            print(f"  {prefix}[UPDATE] {row.name} -> {'; '.join(plan.summary_parts)}")
            if not args.dry_run:
                try:
                    notion.update_page_properties(row.page_id, plan.properties_patch)
                    updated += 1
                except ApiError as exc:
                    notion_err = ErrorRecord(
                        timestamp=now_iso,
                        source="notion",
                        error_type="update_failed",
                        game_name=row.name,
                        page_id=row.page_id,
                        notion_url=row.url,
                        message=str(exc),
                    )
                    all_errors.append(notion_err)
                    print(f"  [ERROR:notion/update_failed] {row.name}: {exc}", file=sys.stderr)
            else:
                updated += 1
        else:
            unchanged += 1
            if args.verbose:
                print(f"  [OK] {row.name} (no changes)")

    if all_errors and not args.dry_run:
        error_logger.write(all_errors)
        print(f"Logged {len(all_errors)} error(s) to {error_log_path}")

    print(
        f"Summary: updated={updated}, unchanged={unchanged}, errors={len(all_errors)}"
    )
    return 1 if all_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
