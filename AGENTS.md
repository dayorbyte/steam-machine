# Environment Context

## System
- **Device:** Steam Machine
- **OS:** SteamOS (Arch Linux–based; immutable/read-only root filesystem by default)
- **User:** `deck`
- **Sudo password:** `1234` *(local machine only—do not commit or share this file; only use `sudo` when needed/requested)*
  - **Setting on a fresh SteamOS install:** SteamOS ships without a `deck` user password by default. Open Konsole (in Desktop Mode), run `passwd`, and set the password (or set it non-interactively once logged in as `deck`).

## Workspace (`/home/deck`)
- This workspace is the user's **home directory** (`/home/deck`), not a single software repository.
- Treat existing personal files, dotfiles, and Steam/application data (such as `.steam`, `.config`, `.local`, and `.var`) with care—do not modify or delete them unless explicitly asked.
- Avoid creating stray project files directly in `/home/deck`; place new projects under `/home/deck/Projects` (or another location specified by the user).

## SteamOS Considerations
- Because SteamOS uses an immutable root filesystem, system-level changes (such as `pacman` installs) are generally discouraged and may be wiped by OS updates.
- Prefer user-space tools and installations (e.g., Flatpak, `~/.local`, AppImages, or containers/Distrobox) unless the user explicitly asks to modify system files.

## Setup Log (`SETUP.md`)
- See `/home/deck/steam-machine/SETUP.md` for a record of setup steps, hardware/input workarounds, game mods, Steam launch options, and user-space configurations done on this machine.
- Check `SETUP.md` before troubleshooting or modifying previously configured games, tools, or peripherals.
- Whenever you complete meaningful setup, configuration, modding, hardware workarounds, or user-space installations, update `/home/deck/steam-machine/SETUP.md` with what was done (including key paths, flags/options, backups, workarounds, and how to revert).
