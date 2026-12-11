# Machine Setup & Configuration Log

This file records setup steps, hardware workarounds, mods, and user-space configurations applied on this Steam Machine (`/home/deck`).

---

## Steam Library Paths
- **Primary Steam library:** `/home/deck/.local/share/Steam/steamapps/common`
- **Proton prefixes (`compatdata`):** `/home/deck/.local/share/Steam/steamapps/compatdata`

---

## SteamOS `/etc` Persistence (Atomic Updates)
- **Important:** When SteamOS applies an A/B atomic OS update, **all changes under `/etc` are wiped** (backed up to `/var/lib/steamos-atomupd/etc_backup`) except paths listed in `/usr/lib/rauc/atomic-update-keep.conf` and drop-ins under `/etc/atomic-update.conf.d/*.conf`.
- **Canonical copies in this repo (`etc/`):** All custom `/etc` files live under `etc/` in this repo, mirroring their target paths under `/etc/`:
  - `etc/atomic-update.conf.d/steam-machine.conf` -> `/etc/atomic-update.conf.d/steam-machine.conf`
  - `etc/ssh/sshd_config.d/99-hardened.conf` -> `/etc/ssh/sshd_config.d/99-hardened.conf`
  - `etc/udev/rules.d/60-input-sofle-no-joystick.rules` -> `/etc/udev/rules.d/60-input-sofle-no-joystick.rules`
  - `etc/avahi/avahi-daemon.conf` -> `/etc/avahi/avahi-daemon.conf`
- **Rule for this machine:** Whenever you add or modify any `/etc` file, keep its canonical copy under `etc/` in this repo **and** list its target path in `etc/atomic-update.conf.d/steam-machine.conf` so it survives future SteamOS updates. (`/etc/atomic-update.conf.d/*.conf` itself is preserved by default in `/usr/lib/rauc/atomic-update-keep.conf`.)
- **Install / restore all `/etc` files deterministically:**
  ```bash
  sudo cp -r ~/steam-machine/etc/. /etc/
  sudo sshd -t && sudo systemctl restart sshd
  sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=input --action=change && sudo udevadm settle
  sudo systemctl restart avahi-daemon
  ```
- **Revert:** `sudo rm -f /etc/atomic-update.conf.d/steam-machine.conf` (removing entries stops them from being preserved across future SteamOS updates).

---

## Hardware & Input Workarounds

### JosefAdamcik Sofle Keyboard (Phantom Joystick Input in Proton/SDL)
- **Device:** JosefAdamcik Sofle QMK split keyboard (`idVendor=fc32`, `idProduct=0287`)
- **Issue:** Exposes a `JosefAdamcik Sofle System Control` interface (`event18`, previously symlinked as `usb-JosefAdamcik_Sofle-if01-event-joystick`) tagged by `udev` with `ID_INPUT_JOYSTICK=1`. Proton/Wine/SDL games can misread this as a controller with stuck directional input (e.g., constant up/down menu scrolling).
- **Global fix (applied):** Copied `etc/udev/rules.d/60-input-sofle-no-joystick.rules` to `/etc/udev/rules.d/60-input-sofle-no-joystick.rules`:
  ```bash
  sudo install -o root -g root -m 644 ~/steam-machine/etc/udev/rules.d/60-input-sofle-no-joystick.rules /etc/udev/rules.d/60-input-sofle-no-joystick.rules
  ```
  - Named `60-input-sofle-no-joystick.rules` so it runs immediately after `/usr/lib/udev/rules.d/60-input-id.rules` and before `60-persistent-input.rules`, `70-joystick.rules`, and `70-uaccess.rules`, clearing `ID_INPUT_JOYSTICK` and removing the `-event-joystick` symlink without affecting keyboard (`event-kbd`) or mouse (`event-mouse`) interfaces.
  - Applied live via `sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=input --action=change && sudo udevadm settle`.
  - **Note on SteamOS updates:** Preserved across SteamOS A/B updates via `/etc/atomic-update.conf.d/steam-machine.conf` (without that entry, `/etc/udev/rules.d/` is wiped on OS updates).
  - **Revert:** `sudo rm /etc/udev/rules.d/60-input-sofle-no-joystick.rules && sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=input --action=change`.
- **Per-game fallback (redundant while the udev rule is active, harmless to keep):**
  ```bash
  SDL_GAMECONTROLLER_IGNORE_DEVICES=0xfc32/0x0287
  ```

---

## Game Setups

### FINAL FANTASY XIII (Steam App ID `292120`)
- **Install directory:** `/home/deck/.local/share/Steam/steamapps/common/FINAL FANTASY XIII`
- **Proton prefix:** `/home/deck/.local/share/Steam/steamapps/compatdata/292120` (Proton 11.0)

#### 1. Steam Launch Options
Base launch options (4GB Large Address Aware + NovaFix DLL override + Sofle keyboard fix):
```bash
PROTON_FORCE_LARGE_ADDRESS_AWARE=1 WINEDLLOVERRIDES="d3d9=n,b" SDL_GAMECONTROLLER_IGNORE_DEVICES=0xfc32/0x0287 %command%
```

Optional variant to skip `FFXiiiLauncher.exe` and launch `ffxiiiimg.exe` directly:
```bash
PROTON_FORCE_LARGE_ADDRESS_AWARE=1 WINEDLLOVERRIDES="d3d9=n,b" SDL_GAMECONTROLLER_IGNORE_DEVICES=0xfc32/0x0287 bash -c 'exec "${@//FFXiiiLauncher.exe/white_data\/prog\/win\/bin\/ffxiiiimg.exe}"' -- %command%
```
*(Note: `FFXiiiLauncher.exe` reads `setup.xml` for launcher settings like voice language; remove the `bash -c` wrapper temporarily or pass `-VoiceJPMode` if needed.)*

#### 2. FF13NovaFix v1.0.2
- **Source:** `https://github.com/Kartin8/FF13NovaFix/releases/tag/v1.0.2` (`NovaFix.v1.0.2.zip` archived in `/home/deck/Downloads/`)
- **Installed to:** `/home/deck/.local/share/Steam/steamapps/common/FINAL FANTASY XIII/white_data/prog/win/bin/` (`d3d9.dll`, `README.txt`, `CHANGELOG.txt`, `LICENSE/`)
- **Usage notes:**
  - Open in-game menu with **`F10`** (keyboard) or **hold both stick clicks** / **`Start + Back`** (controller).
  - Leave renderer on **Automatic** under Proton (DXVK handles D3D9).
  - Do **not** combine with legacy `FF13Fix`.

#### 3. The FF XIII HD Project v4.0.0 & HD Models+ v4.1.7 (No HD FMVs)
- **Downloaded archives (`/home/deck/Downloads/`):**
  - `FF XIII HD-17-4-0-0-1642345306.zip` — The FF XIII HD Project v4.0.0 (Nexus Mods #17)
  - `FF XIII HD Models Plus-11-4-1-7-1649368856.zip` — HD Models+ v4.1.7 (Nexus Mods #11)
  - `Nova Chrysalia v1.0.1.zip` — downloaded, not needed for these two mods (both use their own `.bat` + `ff13tool.exe` installers)
- **Mod staging directory:** `/home/deck/Applications/FFXIII-Mods`
- **Backup of vanilla `white_data/sys/` files:** `/home/deck/Applications/FFXIII-Mods/Backup-sys` (`filelist_scru.win32.bin`, `white_scru.win32.bin`, `filelist_scrc.win32.bin`, `white_scrc.win32.bin`)
- **Installed selections:**
  - **The FF XIII HD Project v4.0.0:** Installed all 7 texture categories (Eidolons, Enemies, Environments, NPCs, Other, PCs, Weapons) for English (`white_scru.win32.bin` / `filelist_scru.win32.bin`).
  - **HD Models+ v4.1.7:** Installed **Ultimate** models + **HQ Hair** for all 6 main characters (`c001`, `c003`–`c006`, `c201`–`c206`) into both English (`white_scru.win32.bin`) and Japanese (`white_scrc.win32.bin`) archives.
  - **HD FMVs:** Intentionally skipped (~90 GB).
- **Wine/Proton installer workarounds applied in `/home/deck/Applications/FFXIII-Mods`:**
  - Created `FFXIII_Dir.txt` containing `Z:\home\deck\.local\share\Steam\steamapps\common\FINAL FANTASY XIII\` to skip Windows drive scanning.
  - Patched `copy ... *.*` / `\*.*` destinations in `_FFXIII HD Project.bat`, `SupportFiles/FFXIII HD Setup.bat`, `SupportFiles/FFXIII HD Installer.bat`, and `SupportFiles/FFXIIItrbSetup.bat` to `.` / `\` (Wine `cmd.exe` rejects `*.*` as a `copy` target).
  - Added `robocopy.bat` and replaced `robocopy` calls with `call robocopy.bat` (Wine's built-in `robocopy` is a no-op stub).
  - Created and ran `prepare_orig.py` to unpack `white_imgu`, 23 zone archives, and `white_scru` (89 PC dirs + NPC/weapon/summon/mon/fa) via Proton's `wine SupportFiles/ff13tool.exe` (ignoring its non-zero exit code `1` on success) and copy files with Python (working around Wine `xcopy` failing on leading-wildcard globs like `*u_img.win32.bin`).
- **Revert / Cleanup:**
  - To revert `white_data/sys/` mods without re-downloading: copy `/home/deck/Applications/FFXIII-Mods/Backup-sys/*` back to `/home/deck/.local/share/Steam/steamapps/common/FINAL FANTASY XIII/white_data/sys/`.
  - Running Steam's *Verify integrity of game files* will also revert all patched game archives to vanilla.
  - `/home/deck/Applications/FFXIII-Mods` can be removed later to reclaim ~20+ GB (keep `Backup-sys` if you want a local revert).

---

## Streaming & Remote Access

### Sunshine (Moonlight Game Streaming Host)
- **Install method:** System Flatpak (`dev.lizardbyte.app.Sunshine`, version `2026.914.233613`)
- **Launch command:** `flatpak run dev.lizardbyte.app.Sunshine`
- **Desktop Mode autostart:** `/home/deck/.config/autostart/dev.lizardbyte.app.Sunshine.desktop` (`OnlyShowIn=KDE;`, runs `/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=sunshine.sh dev.lizardbyte.app.Sunshine` automatically when entering Desktop Mode; survives SteamOS updates in `/home/deck`). Revert: `rm -f /home/deck/.config/autostart/dev.lizardbyte.app.Sunshine.desktop`.
- **Web UI:** `https://localhost:47990`
- **Config & log directory:** `/home/deck/.var/app/dev.lizardbyte.app.Sunshine/config/sunshine/` (`sunshine.conf`, `apps.json`, `sunshine.log`)
- **Capture & encoding (verified in Desktop Mode):** Wayland/PipeWire DMA-BUF capture with Vulkan hardware encoding (`h264_vulkan`, `hevc_vulkan`, `av1_vulkan` on `RADV NAVI33`).
  - *Note:* Flatpak ships with `devices=all`, `wayland`, `pulseaudio`, `xdg-run/pipewire-0`, and `org.freedesktop.Flatpak=talk` enabled by default. To launch host apps like Steam Big Picture from Sunshine's Applications list, use `flatpak-spawn --host steam steam://open/bigpicture`.
- **Avahi / mDNS Auto-Discovery Fix (`/etc/avahi/avahi-daemon.conf`):**
  - **Issue:** SteamOS ships `/etc/avahi/avahi-daemon.conf` with publishing disabled, causing Sunshine to log `Error: avahi::entry_group_new() failed: Not permitted` and preventing Moonlight from auto-discovering the host over Wi-Fi.
  - **Change applied:** Copied `etc/avahi/avahi-daemon.conf` (which enables `[publish]` with `disable-publishing=no`, `disable-user-service-publishing=no`, `publish-addresses=yes`) to `/etc/avahi/avahi-daemon.conf`:
    ```bash
    sudo install -o root -g root -m 644 ~/steam-machine/etc/avahi/avahi-daemon.conf /etc/avahi/avahi-daemon.conf
    ```
  - Applied live via `sudo systemctl restart avahi-daemon` (followed by restarting Sunshine).
  - **Note on SteamOS updates:** Preserved across SteamOS A/B updates via `/etc/atomic-update.conf.d/steam-machine.conf` (without that entry, `/etc/avahi/avahi-daemon.conf` reverts to defaults on OS updates).
  - **Revert:** Change those three lines back to `disable-publishing=yes`, `disable-user-service-publishing=yes`, and `publish-addresses=no` in `/etc/avahi/avahi-daemon.conf`, then run `sudo systemctl restart avahi-daemon`.

### Hardened Key-Only SSH (Mac -> Steam Machine File Copy)
- **Purpose:** Copy files from Mac to the Steam Machine over home Wi-Fi (`rsync` / `scp` / `sftp`) without opening any listening ports on the Mac and without exposing `deck`'s local password over the network.
- **Setup steps:**
  1. **On the Mac** — generate a dedicated SSH key pair for this machine:
     ```bash
     ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_steam_machine -C "mac-to-steam-machine"
     cat ~/.ssh/id_ed25519_steam_machine.pub
     ```
  2. **On the Steam Machine** — install the public key into `/home/deck/.ssh/authorized_keys`:
     ```bash
     mkdir -p ~/.ssh && chmod 700 ~/.ssh
     nano ~/.ssh/authorized_keys   # paste the single .pub line from step 1
     chmod 600 ~/.ssh/authorized_keys
     ```
     - *(Optional — file-copy only, no shell)*: Prefix the key line in `~/.ssh/authorized_keys` with `restrict,command="internal-sftp" ` so the key can only transfer files via `sftp` and cannot open a shell.
  3. **On the Steam Machine** — disable password authentication **before** starting `sshd`, by copying `etc/ssh/sshd_config.d/99-hardened.conf` to `/etc/ssh/sshd_config.d/99-hardened.conf`:
     ```bash
     sudo install -D -o root -g root -m 644 ~/steam-machine/etc/ssh/sshd_config.d/99-hardened.conf /etc/ssh/sshd_config.d/99-hardened.conf
     ```
     - Verify the effective config before starting:
       ```bash
       sudo sshd -t
       sudo sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication|permitrootlogin|allowusers) '
       ```
       *(Confirm `passwordauthentication no`, `kbdinteractiveauthentication no`, `permitrootlogin no`, and `pubkeyauthentication yes`.)*
  4. **On the Steam Machine** — enable and start `sshd` (or use `start` without `enable` if you only want it running on demand):
     ```bash
     sudo systemctl enable --now sshd
     ```
     - If `firewalld` blocks port 22, allow SSH in the active zone:
       ```bash
       sudo firewall-cmd --permanent --add-service=ssh && sudo firewall-cmd --reload
       ```
  5. **On the Mac** — copy files over LAN (`rsync` or `scp`, or `sftp` if using `internal-sftp`):
     ```bash
     rsync -avz -e "ssh -i ~/.ssh/id_ed25519_steam_machine" ./local-file deck@192.168.4.50:~/Downloads/
     ```
- **Note on SteamOS updates:** SteamOS preserves `sshd.service` (enabled) and `/etc/ssh/*_key*` by default, **not** `/etc/ssh/sshd_config.d/*`. `/etc/ssh/sshd_config.d/99-hardened.conf` is explicitly listed in `/etc/atomic-update.conf.d/steam-machine.conf` so it survives A/B updates instead of falling back to password auth. (`~/.ssh/authorized_keys` lives in `/home/deck` and always persists.)
- **Revert:**
  ```bash
  sudo systemctl disable --now sshd
  sudo rm -f /etc/ssh/sshd_config.d/99-hardened.conf
  rm -f ~/.ssh/authorized_keys
  ```

---

## Smart Home Services

### Home Assistant Container + Python Matter Server (Rootless Podman Quadlets)
- **Install method:** Rootless Podman (`podman 6.0.2`) managed as `systemd --user` Quadlet services (100% user-space; survives SteamOS immutable root updates).
- **Images (initial):**
  - `ghcr.io/home-assistant/home-assistant:stable` (Home Assistant `2026.11.3`)
  - `ghcr.io/home-assistant-libs/python-matter-server:stable`
- **Quadlet & user unit files:**
  - `/home/deck/.config/containers/systemd/homeassistant.container` (`Network=host`, `UserNS=keep-id`, `TZ=America/New_York`, `/run/dbus:/run/dbus:ro`, `AutoUpdate=registry`)
  - `/home/deck/.config/containers/systemd/matter-server.container` (`Network=host`, `TZ=America/New_York`, `--storage-path /data --paa-root-cert-dir /data/credentials --primary-interface wlan0`, `AutoUpdate=registry`)
  - `/home/deck/.config/systemd/user/homeassistant-inhibit-sleep.service` (holds a `systemd-inhibit --what=sleep:idle --mode=block` lock while `homeassistant.service` is running, preventing auto-sleep in both Gaming Mode and Desktop Mode while still allowing display blanking)
- **Persistent data directories:**
  - Home Assistant config: `/home/deck/.local/share/homeassistant/config`
  - Matter Server data & PAA credentials: `/home/deck/.local/share/homeassistant/matter-data`
- **Web UI & endpoints:**
  - Home Assistant: `http://localhost:8123` (LAN: `http://192.168.4.50:8123`, or `http://steamdeck.local:8123`)
  - Matter Server WebSocket (for HA's Matter integration): `ws://localhost:5580/ws`
  - Antigravity MCP integration: Configured in `/home/deck/.gemini/config/mcp_config.json` (`chmod 600`) pointing at `http://localhost:8123/api/mcp` (Home Assistant's built-in `mcp_server` integration via Streamable HTTP + Long-Lived Access Token)
- **Host prerequisites applied:**
  - **Systemd user lingering:** Enabled via `loginctl enable-linger deck` so both containers auto-start at boot and stay running across Gaming Mode / Desktop Mode switches and when logged out.
  - **Bluetooth passthrough (rootless D-Bus fix):** Mounted `/run/dbus:/run/dbus:ro` with `UserNS=keep-id` in `homeassistant.container` so container UID matches host UID `1000` (`deck`) for BlueZ `EXTERNAL` D-Bus authentication. *(Note: the startup log warning about missing `NET_ADMIN`/`NET_RAW` for automatic adapter recovery is expected in rootless Podman and does not block BLE scanning via BlueZ.)*
  - **IPv6 for Matter / Thread Border Router routing:** The `kites` Wi-Fi connection originally had `ipv6.method: disabled` in NetworkManager. Enabled via `nmcli con modify kites ipv6.method auto && nmcli device reapply wlan0` so `wlan0` receives link-local IPv6 and RFC 4191 Thread ULA routes (`fdc5:ed8f:47f:1::/64`) advertised by the eero Thread Border Routers.
    - **eero ECMP asymmetric-routing fix:** With two eero Thread Border Routers (`eero-64vk` at `fe80::8670:d7ff:fef2:bdb2` and `eero-efhj` at `fe80::f2b6:61ff:feb8:2bf2`) advertising equal-metric `/64` routes, Linux ECMP hashed outbound Matter UDP onto `eero-efhj` while replies returned via `eero-64vk`, breaking Matter PASE handshakes. Pinned the Thread route to the primary gateway via `nmcli con modify kites ipv6.routes "fdc5:ed8f:47f:1::/64 fe80::8670:d7ff:fef2:bdb2 100"`. *(Revert: `nmcli con modify kites -ipv6.routes "fdc5:ed8f:47f:1::/64 fe80::8670:d7ff:fef2:bdb2 100" && nmcli device reapply wlan0`.)*
  - **Auto-sleep prevention:** Desktop Mode (`/etc/xdg/powerdevilrc`) already disables AC auto-suspend (`AutoSuspendAction=0`). `homeassistant-inhibit-sleep.service` (enabled in `default.target` and bound to `homeassistant.service`) blocks idle/sleep requests across both Gaming Mode and Desktop Mode whenever Home Assistant is running.
  - **Firewall (`firewalld`):** No changes needed—`/etc/firewalld/zones/public.xml` already allows TCP/UDP `1024–65535`.
- **Day-to-day commands:**
  - Status/restart: `systemctl --user status homeassistant.service matter-server.service homeassistant-inhibit-sleep.service` / `systemctl --user restart homeassistant.service`
  - Logs: `podman logs -f homeassistant` / `podman logs -f matter-server`
  - Manual update: `podman auto-update` (pulls newer `:stable` images and restarts updated Quadlets)
- **Revert / Uninstall:**
  1. Stop services and remove unit/Quadlet files:
     ```bash
     systemctl --user disable --now homeassistant-inhibit-sleep.service
     systemctl --user stop homeassistant.service matter-server.service
     rm -f /home/deck/.config/systemd/user/homeassistant-inhibit-sleep.service /home/deck/.config/containers/systemd/homeassistant.container /home/deck/.config/containers/systemd/matter-server.container
     systemctl --user daemon-reload
     ```
  2. *(Optional)* Disable user lingering: `loginctl disable-linger deck`
  3. *(Optional)* Revert Wi-Fi IPv6: `nmcli con modify kites ipv6.method disabled && nmcli device reapply wlan0`
  4. *(Optional)* Remove persistent data and images: `rm -rf /home/deck/.local/share/homeassistant` and `podman rmi ghcr.io/home-assistant/home-assistant:stable ghcr.io/home-assistant-libs/python-matter-server:stable`

### Home Assistant -> GitHub Gist Push (TRMNL Room Climate Display)
- **Purpose:** Pushes Living Room, Dining Room, and Bedroom temperature and humidity readings from IKEA TIMMERFLOTTE Matter sensors to a private GitHub Gist (`rooms.json`) every 5 minutes for TRMNL polling.
- **Target Gist:** `https://gist.github.com/dayorbyte/ebf0a6599dc1d8783182e460ea2c4244` (API endpoint stored as `trmnl_gist_url`; raw latest URL: `https://gist.githubusercontent.com/dayorbyte/ebf0a6599dc1d8783182e460ea2c4244/raw/rooms.json`)
- **Mapped entities:**
  - **Living Room:** `sensor.timmerflotte_temp_hmd_sensor_temperature`, `sensor.timmerflotte_temp_hmd_sensor_humidity`
  - **Dining Room:** `sensor.timmerflotte_temp_hmd_sensor_temperature_2`, `sensor.timmerflotte_temp_hmd_sensor_humidity_2`
  - **Bedroom:** `sensor.timmerflotte_temp_hmd_sensor_temperature_3`, `sensor.timmerflotte_temp_hmd_sensor_humidity_3`
- **Modified files in `/home/deck/.local/share/homeassistant/config/`:**
  - `secrets.yaml` (`chmod 600`): Added `trmnl_gist_url` and `trmnl_gist_auth` (GitHub PAT with `gist` scope; not stored here)
  - `configuration.yaml`: Added `rest_command.push_rooms_to_gist` (`PATCH` to `!secret trmnl_gist_url` updating `rooms.json` with `updated_at` and `rooms[]`)
  - `automations.yaml`: Added `trmnl_push_rooms_to_gist` (`time_pattern` every `"/5"` minutes, `mode: single`, calling `rest_command.push_rooms_to_gist`)
- **Revert:** Remove `trmnl_gist_url`/`trmnl_gist_auth` from `secrets.yaml`, remove the `rest_command:` block from `configuration.yaml`, remove `trmnl_push_rooms_to_gist` from `automations.yaml`, and restart Home Assistant (`systemctl --user restart homeassistant.service`).

---

## Scheduled Scripts & Automations

### TV Premiere Checker (`tv-checker` — TMDB -> Notion `Shows`)
- **Purpose:** Deterministic, zero-dependency Python script (no LLM / no prompt-injection surface) that checks TMDB for concrete TV season premiere dates and updates the Notion **📺 Shows** database (`d06e70c3-a03b-4dee-82ef-57e74c6f719c`, data source `4ab33028-9830-4b46-b559-1f07f8fd7709`).
- **Behavior:**
  - Queries rows with `Status` in `Not Out` or `Awaiting`.
  - Treats any unset `Next Check Date` as due today (for initial backfill and newly added shows).
  - Resolves and saves `TMDB ID` (added as a `number` property on the Notion database) for high-confidence matches; use `--resolve` to interactively link shorthand/ambiguous titles.
  - When a target season has a concrete premiere date `<= today`, sets `Premiere Date`, clears `Status` (`Not Out`/`Awaiting` -> empty so it pops into the `With Jenny`/`Solo` queue), and clears `Next Check Date`.
  - When a concrete premiere date is in the future, sets both `Premiere Date` and `Next Check Date` to that date.
  - When no concrete date exists yet on TMDB, moves `Next Check Date` forward by `RECHECK_DAYS` (default `7` days) so unreleased shows stay hidden until the next check.
- **Repo files:**
  - `/home/deck/steam-machine/tv-checker/check_shows.py`
  - `/home/deck/steam-machine/tv-checker/systemd/tv-checker.service`
  - `/home/deck/steam-machine/tv-checker/systemd/tv-checker.timer` (daily at `08:00` local time, `Persistent=true`, `RandomizedDelaySec=10m`; runs in both Gaming Mode and Desktop Mode via existing `loginctl enable-linger deck`)
  - `/home/deck/steam-machine/tv-checker/install.sh` and `config.env.example`
- **Local secrets (Steam Machine only, outside git):**
  - `/home/deck/.config/tv-checker/env` (`chmod 600`) containing `NOTION_TOKEN` (Notion Internal Integration connected **only** to the `Shows` database) and `TMDB_TOKEN` (TMDB API Read Access Token or v3 API key).
- **Install / day-to-day commands (on Steam Machine after `git pull`):**
  - Dry run: `python3 ~/steam-machine/tv-checker/check_shows.py --dry-run`
  - Resolve ambiguous IDs: `python3 ~/steam-machine/tv-checker/check_shows.py --resolve`
  - Enable timer: `bash ~/steam-machine/tv-checker/install.sh`
  - Check status/logs: `systemctl --user list-timers tv-checker.timer` / `journalctl --user -u tv-checker.service -n 50 --no-pager`
- **Revert / Uninstall:**
  ```bash
  systemctl --user disable --now tv-checker.timer
  rm -f ~/.config/systemd/user/tv-checker.service ~/.config/systemd/user/tv-checker.timer
  systemctl --user daemon-reload
  rm -rf ~/.config/tv-checker
  ```

### Game Platform & Length Checker (`game-checker` — IGDB + HLTB -> Notion `Games`)
- **Purpose:** Zero-dependency Python script that enriches the Notion **🎮 Games** database (`42688ff3-d67f-423c-91ce-53999ffb4da1`, data source `481f1d6f-a5b4-4192-b170-0534d812a8bd`) with all playable platforms (via IGDB API v4) and **Main + Extras** completion hours (via our own stdlib HowLongToBeat client, with no IGDB length fallback).
- **Behavior:**
  - Processes active rows (`Status` not `Done` or `Abandoned`; pass `--include-finished` to include all rows).
  - **Platforms (IGDB):** Maps IGDB platform IDs to `Web`, `iOS`, `Mac`, `PS5` (PS5 + PS4), `Switch` (Switch 2 + Switch 1), and `PC` (Windows + Linux), unioning across one or more comma-separated `IGDB IDs` (text property) and existing Notion platforms. Set `IGDB IDs` to `0` to mark a game as manual (skips IGDB and clears `Error`). Ambiguous matches are batch-resolved automatically via sandboxed headless `agy -p --json-schema` (running in `/tmp`, validated against the IGDB candidate allowlist; disable with `--no-agy`). Still-unmatched games get tagged with `Error` in `Platform`.
  - **Length (HLTB):** Queries HLTB politely (`2s` delay) only when `Length` is empty and `Own != Not Out`, rounding `Main + Extras` (`comp_plus`) to the nearest `0.5` hour.
  - **Error log:** Appends structured JSONL records for any IGDB, HLTB (e.g., `http_403`, `endpoint_discovery_failed`, `no_match`, `missing_main_plus_extras`), or Notion failures to `/home/deck/.local/state/game-checker/errors.jsonl` for periodic agent review.
- **Repo files:**
  - `/home/deck/steam-machine/game-checker/check_games.py`
  - `/home/deck/steam-machine/game-checker/systemd/game-checker.service`
  - `/home/deck/steam-machine/game-checker/systemd/game-checker.timer` (daily at `08:15` local time, `Persistent=true`, `RandomizedDelaySec=10m`)
  - `/home/deck/steam-machine/game-checker/install.sh` and `config.env.example`
- **Local secrets & state (Steam Machine only, outside git):**
  - `/home/deck/.config/game-checker/env` (`chmod 600`) containing `NOTION_TOKEN`, `IGDB_CLIENT_ID`, and `IGDB_CLIENT_SECRET`.
  - `/home/deck/.local/state/game-checker/errors.jsonl` (structured error log).
- **Install / day-to-day commands (on Steam Machine after `git pull`):**
  - Dry run: `python3 ~/steam-machine/game-checker/check_games.py --dry-run`
  - Resolve ambiguous IDs: `python3 ~/steam-machine/game-checker/check_games.py --resolve`
  - Enable timer: `bash ~/steam-machine/game-checker/install.sh`
  - Check status/logs: `systemctl --user list-timers game-checker.timer` / `tail -n 20 ~/.local/state/game-checker/errors.jsonl`
- **Revert / Uninstall:**
  ```bash
  systemctl --user disable --now game-checker.timer
  rm -f ~/.config/systemd/user/game-checker.service ~/.config/systemd/user/game-checker.timer
  systemctl --user daemon-reload
  rm -rf ~/.config/game-checker ~/.local/state/game-checker
  ```

### TRMNL Display Updater (`trmnl-display`)
- **Purpose:** Runs `/home/deck/trmnl-display/scripts/run.sh` every 15 minutes (`:00`, `:15`, `:30`, `:45`, plus 2 minutes after boot) as a user-space `systemd --user` timer so it continues running in both **Gaming Mode** and **Desktop Mode** (via `loginctl enable-linger deck` and `homeassistant-inhibit-sleep.service`).
- **Target script:** `/home/deck/trmnl-display/scripts/run.sh` (executed with `WorkingDirectory=/home/deck/trmnl-display` and `PATH` including `/home/deck/.local/bin`).
- **Repo files:**
  - `/home/deck/steam-machine/trmnl-display/systemd/trmnl-display.service`
  - `/home/deck/steam-machine/trmnl-display/systemd/trmnl-display.timer` (`OnCalendar=*:0/15`, `OnBootSec=2min`, `Persistent=true`)
  - `/home/deck/steam-machine/trmnl-display/install.sh`
- **Install / day-to-day commands (on Steam Machine after `git pull`):**
  - Install & enable timer: `bash ~/steam-machine/trmnl-display/install.sh`
  - Trigger manual run: `systemctl --user start trmnl-display.service`
  - Check status/logs: `systemctl --user list-timers trmnl-display.timer` / `journalctl --user -u trmnl-display.service -n 50 --no-pager`
- **Revert / Uninstall:**
  ```bash
  systemctl --user disable --now trmnl-display.timer
  rm -f ~/.config/systemd/user/trmnl-display.service ~/.config/systemd/user/trmnl-display.timer
  systemctl --user daemon-reload
  ```





