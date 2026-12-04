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

FINISHED_STATUSES = ("Done", "Abandoned")
NOTION_PLATFORM_ORDER = ("Web", "iOS", "Mac", "PS5", "Switch", "PC")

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
    igdb_id: int | None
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


def normalize_title_for_match(text: str) -> str:
    cleaned = normalize_quotes(text).lower()
    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"['`]", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9+]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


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


def merge_platforms(existing: tuple[str, ...], discovered: tuple[str, ...]) -> tuple[str, ...]:
    """Union existing and discovered platforms in stable Notion display order."""
    combined = set(existing) | set(discovered)
    ordered = [p for p in NOTION_PLATFORM_ORDER if p in combined]
    # Preserve any unexpected custom platform labels that might exist in Notion
    for p in existing:
        if p not in ordered:
            ordered.append(p)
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

    raw_igdb = props.get("IGDB ID", {}).get("number")
    igdb_id = int(raw_igdb) if isinstance(raw_igdb, (int, float)) else None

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
        igdb_id=igdb_id,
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

    def get_game(self, igdb_id: int) -> dict[str, Any] | None:
        if igdb_id not in self._game_cache:
            query = (
                "fields id,name,slug,category,game_type,platforms,first_release_date,"
                "total_rating_count,rating_count; "
                f"where id = {int(igdb_id)}; limit 1;"
            )
            results = self._query("games", query)
            if not results:
                return None
            self._game_cache[igdb_id] = results[0]
        return self._game_cache[igdb_id]

    def search_games(self, title: str, limit: int = 10) -> list[dict[str, Any]]:
        escaped = title.replace("\\", "\\\\").replace('"', '\\"')
        query = (
            f'search "{escaped}"; '
            "fields id,name,slug,category,game_type,platforms,first_release_date,"
            "total_rating_count,rating_count; "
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
        q_words = set(q_no_art.split())
        c_words = set(c_no_art.split())
        if q_words and c_words:
            overlap = len(q_words & c_words) / max(len(q_words), len(c_words))
            score += overlap * 42.0
            if overlap > 0:
                reasons.append(f"word-overlap={overlap:.2f}")

    if existing_platforms and mapped:
        overlap_plats = set(existing_platforms) & set(mapped)
        if overlap_plats:
            score += 20.0
            reasons.append(f"platform-overlap({','.join(sorted(overlap_plats))})")

    if category_int in PREFERRED_IGDB_CATEGORIES or category_int is None:
        score += 8.0
        if category_int == 0:
            reasons.append("main-game")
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


def search_and_rank_igdb(
    igdb: IgdbClient,
    clean_title: str,
    existing_platforms: tuple[str, ...],
    *,
    include_backcompat: bool = True,
    limit: int = 5,
) -> list[IgdbCandidate]:
    raw = igdb.search_games(clean_title, limit=max(limit * 2, 10))
    candidates = [
        score_igdb_candidate(
            clean_title,
            existing_platforms,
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

    def _discover_endpoint(self) -> tuple[str, dict[str, str]]:
        # Strategy 1: HLTB's /api/finder/init?t=<ms> token handshake
        try:
            init_url = f"{HLTB_BASE_URL}/api/finder/init?t={int(time.time() * 1000)}"
            _, init_text = _http_request("GET", init_url, self._base_headers(), retries=1)
            init_data = json.loads(init_text)
            token = init_data.get("token")
            if token:
                extra: dict[str, str] = {"x-auth-token": str(token)}
                hp_key = init_data.get("hpKey")
                hp_val = init_data.get("hpVal")
                if hp_key and hp_val:
                    extra["x-hp-key"] = str(hp_key)
                    extra["x-hp-val"] = str(hp_val)
                return f"{HLTB_BASE_URL}/api/finder", extra
        except ApiError as exc:
            if "HTTP 403" in str(exc):
                raise HltbError(
                    "http_403",
                    f"HowLongToBeat returned HTTP 403 during init ({exc})",
                    fatal_for_run=True,
                ) from exc
        except (ValueError, KeyError):
            pass

        # Strategy 2: Parse homepage HTML for _app-*.js bundle and extract /api/<route>/<hash>
        try:
            html_headers = {**self._base_headers(), "Accept": "text/html,application/xhtml+xml"}
            _, html = _http_request("GET", f"{HLTB_BASE_URL}/", html_headers, retries=1)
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
                _, js_text = _http_request(
                    "GET", f"{HLTB_BASE_URL}{script_path}", self._base_headers(), retries=1
                )
            except ApiError:
                continue
            route_match = re.search(
                r'fetch\(\s*["\'](/api/(?:search|finder|locate|s)[^"\']*)["\']\s*,\s*\{\s*method:\s*["\']POST["\']',
                js_text,
            )
            if route_match:
                return f"{HLTB_BASE_URL}{route_match.group(1)}", {}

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
            _, text = _http_request(
                "POST",
                self._search_url,
                headers,
                json.dumps(payload).encode("utf-8"),
                retries=2,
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
    q_words = set(q_no_art.split())
    c_words = set(c_no_art.split())
    if not q_words or not c_words:
        return 0.0
    return round(len(q_words & c_words) / max(len(q_words), len(c_words)), 4)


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

    # --- 1. IGDB platforms ---
    should_check_igdb = igdb is not None and (row.igdb_id is None or refresh_platforms)
    if should_check_igdb:
        assert igdb is not None
        try:
            game_obj: dict[str, Any] | None = None
            matched_id: int | None = row.igdb_id
            if row.igdb_id is not None:
                game_obj = igdb.get_game(row.igdb_id)
                if game_obj is None:
                    errors.append(
                        ErrorRecord(
                            timestamp=now_iso,
                            source="igdb",
                            error_type="not_found",
                            game_name=row.name,
                            page_id=row.page_id,
                            notion_url=row.url,
                            message=f"IGDB ID {row.igdb_id} returned no game",
                        )
                    )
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
                                f"(run with --resolve or set IGDB ID)"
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
                    matched_id = chosen.igdb_id
                    game_obj = {
                        "id": chosen.igdb_id,
                        "name": chosen.name,
                        "platforms": list(chosen.raw_platform_ids),
                    }
                    patch["IGDB ID"] = {"number": chosen.igdb_id}
                    summary_parts.append(f"IGDB ID={chosen.igdb_id} ({chosen.name})")

            if game_obj is not None:
                raw_pids = [int(p) for p in (game_obj.get("platforms") or []) if isinstance(p, int)]
                discovered = map_igdb_platforms(raw_pids, include_backcompat=include_backcompat)
                merged = merge_platforms(row.platforms, discovered)
                if set(merged) != set(row.platforms):
                    added = [p for p in merged if p not in row.platforms]
                    patch["Platform"] = {"multi_select": [{"name": p} for p in merged]}
                    summary_parts.append(f"Platform +[{', '.join(added)}]")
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


def run_interactive_resolve(
    notion: NotionClient,
    igdb: IgdbClient,
    rows: list[GameRow],
    *,
    include_backcompat: bool,
    dry_run: bool,
) -> int:
    missing = [r for r in rows if r.igdb_id is None]
    if not missing:
        print("All queried games already have an IGDB ID set.")
        return 0

    print(f"Found {len(missing)} game(s) missing an IGDB ID.\n")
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

            prompt = "  Choose 1-5, enter IGDB ID (e.g. id:12345), 'q:<new search>', or Enter to skip: "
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
                    selected_id = candidates[num - 1].igdb_id
                elif num > 5:
                    selected_id = num

            if selected_id is None:
                print("  Invalid choice; try again.")
                continue

            if dry_run:
                print(f"  [dry-run] Would set IGDB ID = {selected_id}\n")
            else:
                notion.update_page_properties(row.page_id, {"IGDB ID": {"number": selected_id}})
                print(f"  Saved IGDB ID = {selected_id}\n")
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
        help="Interactively search and save IGDB IDs for games missing one.",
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
    if not args.skip_igdb and (not igdb_client_id or not igdb_client_secret):
        print("Error: IGDB_CLIENT_ID and IGDB_CLIENT_SECRET must be set (or pass --skip-igdb).", file=sys.stderr)
        return 2

    now_iso = dt.datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")
    include_backcompat = not args.strict_platforms

    notion = NotionClient(notion_token)
    if not data_source_id:
        data_source_id = notion.discover_data_source_id(database_id)

    rows = notion.query_games(data_source_id, include_finished=args.include_finished)
    print(f"[{now_iso}] Loaded {len(rows)} game(s) from Notion.")

    igdb = IgdbClient(igdb_client_id, igdb_client_secret) if not args.skip_igdb else None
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

    updated = 0
    unchanged = 0
    all_errors: list[ErrorRecord] = []
    hltb_fatal_logged = False

    for row in rows:
        # Avoid repeating the same run-wide HLTB fatal error on every remaining row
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
