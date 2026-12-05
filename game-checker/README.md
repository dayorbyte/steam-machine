# Game Platform & Length Checker (`game-checker`)

Zero-dependency Python script + `systemd --user` timer that enriches your Notion **🎮 Games** database (`Media / Games`) with:
1. **All matching platforms** (`Web`, `iOS`, `Mac`, `PS5`, `Switch`, `PC`) via the official **IGDB API v4**
2. **Main + Extras length** (in hours, rounded to the nearest `0.5`) via our own polite stdlib **HowLongToBeat** client
3. **Structured JSONL error log** (`~/.local/state/game-checker/errors.jsonl`) for any IGDB, HLTB, or Notion errors so an agent can inspect it periodically and alert you (no IGDB fallback for `Length`).

## Platform mapping

By default, backward-compatible platforms are included:
- `Web` ← Web browser (IGDB `82`)
- `iOS` ← iOS (IGDB `39`)
- `Mac` ← Mac (IGDB `14`)
- `PS5` ← PlayStation 5 (`167`) + PlayStation 4 (`48`)
- `Switch` ← Nintendo Switch 2 (`508`) + Nintendo Switch (`130`)
- `PC` ← PC Windows (`6`) + Linux/SteamOS (`3`)

Pass `--strict-platforms` to disable PS4 → `PS5` and Switch 1 → `Switch`. Existing platforms already selected in Notion are always preserved (union only).

## One-time setup (on the Steam Machine)

### 1. Create API credentials
1. **Notion Integration:** Share your **🎮 Games** database (`••• → Connections → Add connection`) with your Notion Internal Integration.
2. **IGDB (Twitch Developer App, free):**
   - Go to https://dev.twitch.tv/console/apps → **Register Your Application**.
   - Set **OAuth Redirect URLs** to `http://localhost` and **Category** to `Application Integration`.
   - Copy the **Client ID** and generate a **Client Secret**.

### 2. Configure `~/.config/game-checker/env`

```bash
mkdir -p ~/.config/game-checker ~/.local/state/game-checker
cp ~/steam-machine/game-checker/config.env.example ~/.config/game-checker/env
chmod 600 ~/.config/game-checker/env
nano ~/.config/game-checker/env
```

### 3. Dry-run, resolve ambiguous games, and enable timer

```bash
python3 ~/steam-machine/game-checker/check_games.py --dry-run
python3 ~/steam-machine/game-checker/check_games.py --resolve
python3 ~/steam-machine/game-checker/check_games.py
bash ~/steam-machine/game-checker/install.sh
```

## Error log format

Each line in `~/.local/state/game-checker/errors.jsonl` is a JSON object:

```json
{"timestamp": "2026-12-03T08:15:12-05:00", "source": "hltb", "error_type": "http_403", "game_name": "Baldur's Gate 3", "page_id": "...", "notion_url": "...", "message": "...", "details": {}}
```

If HLTB returns a run-wide failure (`http_403` or `endpoint_discovery_failed`), the script logs it once and stops sending further HLTB requests for that run while still completing IGDB platform updates.

## Useful flags

- `--dry-run` / `-n` — preview without writing to Notion or the error log
- `--dump-candidates FILE` — write IGDB candidates + linked ports/remasters for rows missing `IGDB IDs` to JSON (for AGY or manual review)
- `--apply-ids FILE` — apply a `{page_id: [igdb_id, ...]}` JSON mapping into Notion's `IGDB IDs` text column
- `--resolve` — interactively pick and save one or more comma-separated `IGDB IDs`
- `--include-finished` — also process `Done` and `Abandoned` rows (skipped by default)
- `--refresh-platforms` — re-check IGDB platforms even for rows that already have `IGDB IDs`
- `--refresh-length` — re-fetch HLTB `Length` even when already populated
- `--strict-platforms` — disable PS4 → `PS5` and Switch 1 → `Switch`
- `--skip-igdb` / `--skip-hltb` — run only one of the two data sources
- `--no-agy` / `--agy-model MODEL` — disable or override the model for automatic headless `agy` resolution of ambiguous IGDB matches

When IGDB returns ambiguous candidates for a game without `IGDB IDs`, `check_games.py` batches them into a single sandboxed `agy -p --json-schema` call (running in `/tmp` with no workspace rules loaded and validating returned IDs against the IGDB candidate allowlist). If IGDB still has no match, `Error` is added to `Platform` (automatically removed once resolved). Set **`IGDB IDs` to `0`** to mark a game as manual (skips IGDB and clears `Error`).

## Revert / Uninstall

```bash
systemctl --user disable --now game-checker.timer
rm -f ~/.config/systemd/user/game-checker.service ~/.config/systemd/user/game-checker.timer
systemctl --user daemon-reload
rm -rf ~/.config/game-checker ~/.local/state/game-checker
```
