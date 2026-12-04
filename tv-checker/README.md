# TV Premiere Checker (`tv-checker`)

Deterministic, zero-dependency Python script + `systemd --user` timer that checks [TMDB](https://www.themoviedb.org/) for concrete TV season premiere dates and updates your Notion **📺 Shows** database.

Because it talks directly to structured REST APIs (Notion + TMDB) with no LLM reading untrusted web pages, there is zero prompt-injection surface, and it runs reliably in both SteamOS Gaming Mode and Desktop Mode.

## How it works

On every run, the script queries rows in **📺 Shows** whose `Status` is **`Not Out`** or **`Awaiting`**:

1. **Backfill & moving forward:** Any row whose `Next Check Date` is empty is treated as due **today**.
2. **Skip not-due rows:** Rows whose `Next Check Date > today` (and `Premiere Date` is unset or `> today`) are skipped without calling TMDB.
3. **TMDB lookup for due rows:**
   - If `TMDB ID` is already set on the Notion row, fetches `/3/tv/{tmdb_id}` directly.
   - Otherwise searches TMDB and disambiguates using title similarity, `Service` (networks + US watch providers), season count, and show status. High-confidence matches automatically save `TMDB ID` back to Notion; ambiguous or missing titles are left unmatched (no bad guesses).
4. **Update Notion based on concrete premiere date:**
   - **Already out (`premiere_date <= today`):** Sets `Premiere Date`, clears `Status` (removes `Not Out`/`Awaiting` so it pops into your `With Jenny`/`Solo` queue), and clears `Next Check Date`.
   - **Known future date (`premiere_date > today`):** Sets `Premiere Date` and sets `Next Check Date` to that `Premiere Date` (stays hidden until premiere day, then pops into the queue that morning).
   - **Still TBD (no concrete date on TMDB):** Keeps `Status` unchanged and advances `Next Check Date` by `RECHECK_DAYS` (default **7 days**) so it stays hidden until next week's check.
   - **Unmatched on TMDB:** Sets `Next Check Date = today` (if unset) and logs top candidates so you can fill in `TMDB ID` or run `--resolve`. (Pass `--advance-unmatched` if you prefer unmatched rows to also advance by 7 days.)

## One-time setup (on the Steam Machine)

### 1. Create scoped API credentials

1. **Notion Internal Integration (scoped to `Shows` only):**
   - Go to [Notion Integrations](https://www.notion.so/profile/integrations) → **New integration**.
   - Name it (e.g. `TV Release Checker`), grant **Read content** and **Update content** capabilities, and copy the secret (`ntn_...`).
   - Open your **📺 Shows** database in Notion → click **`•••` → Connections → Add connection** → select `TV Release Checker`. *(Do not share any other pages or databases with it.)*
2. **TMDB API Read Access Token:**
   - Sign in at [TMDB API Settings](https://www.themoviedb.org/settings/api), request a free personal API key, and copy either the **API Read Access Token** or the **v3 API Key**.

### 2. Configure `~/.config/tv-checker/env`

```bash
mkdir -p ~/.config/tv-checker
cp ~/steam-machine/tv-checker/config.env.example ~/.config/tv-checker/env
chmod 600 ~/.config/tv-checker/env
nano ~/.config/tv-checker/env   # paste NOTION_TOKEN and TMDB_TOKEN
```

### 3. Dry-run & resolve any ambiguous show IDs

```bash
# Preview what the first run will match and update (writes nothing)
python3 ~/steam-machine/tv-checker/check_shows.py --dry-run

# Interactively pick & save TMDB IDs for any shows that didn't auto-match
python3 ~/steam-machine/tv-checker/check_shows.py --resolve

# Run for real (backfills unset Next Check Dates and checks all due shows)
python3 ~/steam-machine/tv-checker/check_shows.py
```

### 4. Enable the daily `systemd --user` timer

```bash
bash ~/steam-machine/tv-checker/install.sh
```

Check timer status and logs anytime:

```bash
systemctl --user list-timers tv-checker.timer
journalctl --user -u tv-checker.service -n 50 --no-pager
```

*(Because `loginctl enable-linger deck` is already enabled on this Steam Machine, the timer runs even in Gaming Mode.)*

## Useful flags

- `--dry-run` / `-n` — show planned updates without writing to Notion
- `--resolve` — interactively search and save `TMDB ID` for rows missing one
- `--check-all` — check all `Not Out` / `Awaiting` shows regardless of `Next Check Date`
- `--backfill-only` — only set unset `Next Check Date` to today (no TMDB calls)
- `--recheck-days N` — override the 7-day re-check interval
- `--advance-unmatched` — also move unmatched shows' `Next Check Date` forward by `RECHECK_DAYS`
- `--today YYYY-MM-DD` — override today's date for testing

## Tips for Notion titles

- Put the awaited season in parentheses like `Show Name (S4, Winter 2027)` or `Show Name (S2)` so the script knows the exact season number.
- For brand-new shows with `Status = Not Out` and no season in the title (e.g. `Below`), Season 1 is assumed automatically.
- For `Status = Awaiting` rows without a season number (e.g. `The Rainmaker (Fall 2026+)`, `Down cemetery Road`), the script picks the next upcoming/unreleased season and prints a hint reminding you to pin `(S#)` if desired—it will never falsely re-queue an older already-aired season.

## Revert / Uninstall

```bash
systemctl --user disable --now tv-checker.timer
rm -f ~/.config/systemd/user/tv-checker.service ~/.config/systemd/user/tv-checker.timer
systemctl --user daemon-reload
rm -rf ~/.config/tv-checker
```
