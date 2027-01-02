# spot

A terminal Spotify controller for **WSL Ubuntu** and **macOS** that drives the real Spotify Web Player in **Brave** over Chrome DevTools Protocol (CDP).

It works with a normal **Spotify Free** account: no Spotify Web API, no API keys, no ads/limit bypasses. If Free-tier playback disallows an action (for example seeking an on-demand track), spot says so in its status line.

## Requirements

- **macOS**: Python 3.10+ and **Brave Browser** installed in `/Applications`.
- **WSL2 Ubuntu**: Python 3.10+ (internet access once for `pip install`; installs Textual and Pillow), plus Windows **Brave** and **Python 3 for Windows** (from python.org, with "Add python.exe to PATH").
- A Spotify account (Free is fine).

## Install

```bash
./install.sh
```

The installer creates `.venv`, bootstraps pip with `get-pip.py` if `python3-venv` is missing, installs Textual, and adds `~/.local/bin/spot`.

## Run

```bash
spot
```

or `./.venv/bin/spot` if `~/.local/bin` is not on your `PATH` (open a new terminal or run `source ~/.bashrc` after installing). `spot --help` and `spot --version` print information without starting the TUI; running plain `spot` starts it.

On first run, spot opens a dedicated Brave window using its own profile (`~/Library/Application Support/spot/brave-profile` on macOS, `%LOCALAPPDATA%\spot\brave-profile` on Windows/WSL; remote debugging bound to `127.0.0.1` only). Log in to Spotify there manually, then return to the terminal. spot never reads or stores your password or cookies. If Brave is already running with that profile, spot simply reconnects to it.

On macOS, if `~/.local/bin` isn't on your `PATH`, add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`.

## Configuration

spot reads an optional TOML config file:

- **Linux / WSL**: `~/.config/spot/config.toml` (or `$XDG_CONFIG_HOME/spot/config.toml`)
- **macOS**: `~/Library/Application Support/spot/config.toml`

Set `SPOT_CONFIG=/path/to/config.toml` to point at a different file. A missing file means the defaults below. Invalid entries never crash startup: the bad value falls back to its default and the status line (and log) shows a warning naming the key. `SPOT_*` environment variables documented in this README take precedence over the config file.

```toml
[theme]
background = "#0a0f14"
panel = "#10161d"
border = "#22303c"
text = "#e6edf3"
muted = "#8b98a5"
green = "#1db954"
green_bright = "#1ed760"

[keys]
# Textual key names, e.g. "space", "slash", "question_mark", "colon",
# "ctrl+p", "shift+tab"; comma-separate alternatives ("plus,equals_sign").
play_pause = "space"
next_track = "n"
previous_track = "b"
focus_search = "slash"
toggle_queue = "u"
cover = "c"
lyrics = "y"
like = "l"
shuffle = "s"
repeat = "r"
volume_up = "plus,equals_sign"
volume_down = "minus"
mute = "m"
quit_app = "q"
help = "question_mark"
command_palette = "colon"

[behavior]
poll_interval = 1.0          # seconds, 0.05–60
cover_protocol = "outline"   # outline (default) | halfblock | sixel
queue_visible = false        # open the queue panel on startup
sidebar_visible = true       # show Your Library sidebar
animations = true            # false disables cover/eq/bar animations
cover_cache = true           # cache cover images on disk
terminal_title = true        # update terminal title with the current track
title_progress = false       # include position / duration in the title
notifications = false        # opt-in desktop notifications on track change
```

Short aliases are accepted for key actions (`play`, `next`, `prev`, `search`, `queue`, `quit`, ...). Python 3.11+ parses TOML with the standard-library `tomllib`; Python 3.10 uses a small built-in fallback parser for `[section]` headers and scalar values, so there are no extra runtime dependencies.

Environment overrides: `SPOT_COVER_PROTOCOL` overrides `behavior.cover_protocol`, `SPOT_ANIMATIONS=0` disables animations, `SPOT_COVER_CACHE=0` disables the cover cache, `SPOT_TERMINAL_TITLE=0` disables the terminal title, `SPOT_TITLE_PROGRESS=1` adds progress to the title, `SPOT_NOTIFICATIONS=1` enables desktop notifications, `SPOT_SESSION_FILE` relocates the session file, and `SPOT_KEEPALIVE=0` disables the CDP keepalive ping. Existing bridge variables (`SPOT_WIN_PYTHON`, `SPOT_BRAVE_EXE`, `SPOT_CDP_PORT`, `SPOT_PROFILE_DIR`, `SPOT_URL`, `SPOT_DIRECT_BRIDGE`) still work as before.

## Using spot

- **Search**: press `/`, type a song, artist, playlist, album or show, press `Enter`. Results appear in the middle panel. While the search box is focused, `↑`/`↓` browse your recent searches (the in-progress text is restored when you press `↓` past the newest entry).
- **Play / open**: `Enter` on a song/episode plays it; on an artist, playlist, album or show it opens the track list. Playlists and Liked Songs from **Your Library** in the sidebar open the same way.
- **Queue**: press `u` to mirror Spotify's Queue side panel. spot opens Spotify's own queue while its panel is visible and closes it again when hidden (if spot opened it). With the queue focused, `Ctrl+↑`/`Ctrl+↓` (or `Shift+↑`/`Shift+↓`) reorders the highlighted row, and `d`/`Del` removes it. Reordering uses Spotify's own drag-and-drop on the queue panel and is validated; if the Web Player ignores the drag, spot says so in the status line instead of pretending it worked.
- **Search result tabs**: after a search, `1`–`6` switch between All / Songs / Albums / Artists / Playlists / Episodes, and `t` cycles through them without re-running the search. The active tab and match count are shown under the view title.
- **Quick filter**: press `f` with a list focused (search results, playlist/album tracks, Your Library or queue) to narrow it live by title/artist. The underlying list is untouched; `Esc` clears the filter and restores the previous highlight/scroll where possible.
- **Jump to now playing**: press `p` in results or the queue to highlight the current track's row, or get a status message when it is not in the open list.
- **Context actions**: press `a` on a highlighted row to open a small action menu. Song rows offer **Play next**, **Add to queue**, **Add to playlist…** (pick from playlists in Your Library), **Go to album**, **Go to artist**, **Copy Spotify link** and **Add to / remove from Liked Songs**; queue rows also offer move up/down and remove. Non-song rows only offer Open / Copy link, and library rows offer Open / Refresh. These actions use Spotify's own row context menus, so if a row or Spotify build does not offer an item, spot reports it in the status line. `Esc` or `q` cancels without side effects and returns focus to the list. Clipboard copy uses `pbcopy` on macOS and `clip.exe` / PowerShell / `wl-copy` / `xclip` / `xsel` on Linux & WSL, degrading to a status-line warning if no clipboard tool is installed.
- **Playlist browsing**: playlists, albums, artists and Liked Songs in **Your Library** open read-only in the middle panel; `F5` refreshes the sidebar from Spotify. Writes that require the Spotify Web API / Premium are intentionally not offered.
- **Vim-style navigation**: while a list is focused (and never while typing in the search box), `j`/`k` move down/up, `g`/`G` jump to the first/last row, `Ctrl+D`/`Ctrl+U` move half a page, and `PgUp`/`PgDn`/`Home`/`End` work as expected.
- **Command palette**: press `:` (when not typing in the search box) to open a fuzzy-searchable palette of actions. Type to filter, use `↑`/`↓` to choose, `Enter` to run and `Esc` to cancel; focus returns to the previously focused panel. Commands cover the existing shortcuts plus parameterized actions: `volume 40`, `volume up`/`down`, `seek 1:30`, `sleep 30m`, `sleep off` (empty `sleep` opens a 15m/30m/1h/end-of-track/end-of-queue menu), `play liked songs`, `shuffle smart`, `repeat one`/`all`/`off`, `open queue`/`cover`/`lyrics`, `search <query>`, `cover protocol outline|halfblock|sixel`, `clear history`, `filter`, `context actions`, refresh/help and `quit`. Each command shows a usage hint, and results or errors go through the status line.
- **Sleep timer**: `sleep 30m` (or `15m`, `1h`, `track`, `queue`) pauses playback when the timer ends; the player bar shows the remaining time and `sleep off` cancels it. A timer never quits spot, keeps running while modals are open, and won’t double-toggle if you already paused.
- **Session restore**: spot remembers the last search/view, search history, focused panel, queue visibility, cover-protocol preference and the lyrics auto-scroll preference (`a` in the lyrics view). Restore is best-effort and never auto-plays; delete the file below (or run `clear history` in the palette) to reset saved search/view state. The file contains only UI preferences — never passwords, cookies, tokens or login/playback state.
- **Help**: press `?` for the shortcut list. `q` quits (while the search box is focused, `q` types a letter instead).

| Key | Action |
| --- | --- |
| `space` | Play / pause |
| `n` / `b` | Next / previous track |
| `/` | Focus the search box |
| `:` | Open the command palette (not while typing in search) |
| `Enter` | Play highlighted track, or open playlist/artist/album |
| `↑` / `↓` | Move through the highlighted list |
| `j` / `k` | Vim-style down / up in the focused list |
| `g` / `G` | Jump to first / last row (`Home` / `End` also work) |
| `Ctrl+D` / `Ctrl+U` | Half-page down / up (`PgDn` / `PgUp` also work) |
| `f` | Quick-filter the focused list (`Esc` clears) |
| `1`–`6` / `t` | Search result type tabs: All/Songs/Albums/Artists/Playlists/Episodes |
| `p` | Jump to the now-playing row in the open list |
| `a` | Context actions for the highlighted row |
| `d` / `Del` | Remove the highlighted queue row (queue focused) |
| `Ctrl+↑`/`Ctrl+↓` or `Shift+↑`/`Shift+↓` | Reorder the highlighted queue row |
| `F5` | Refresh Your Library from Spotify |
| `←` / `→` | Seek back / forward 5 seconds |
| `l` | Like / unlike the current track |
| `s` | Toggle shuffle (off → on → smart) |
| `r` | Cycle repeat (off → all → one) |
| `u` | Show / hide the queue panel |
| `+` / `-` | Volume up / down |
| `m` | Mute / unmute |
| `Tab` | Cycle focus between search, results, library and queue |
| `Ctrl+R` | Refresh the Spotify Web Player (recover from DOM desync) |
| `Esc` | Leave the search box, clear a filter, close the queue, or close help |
| `?` | Shortcut help |
| `q` | Quit |

Player-bar buttons and the seek / volume bars are also clickable.

### Track awareness and session state

- **Terminal title**: while spot runs, the terminal tab shows `▶ <Title> — <Artist>` (or `⏸` when paused, plain `spot` when nothing plays). Updates are throttled to about once per second and do not affect the TUI; the previous title is saved/restored when spot exits. Set `title_progress = true` (or `SPOT_TITLE_PROGRESS=1`) to append `mm:ss / mm:ss`; disable the title entirely with `terminal_title = false` or `SPOT_TERMINAL_TITLE=0`.
- **Desktop notifications**: opt-in via `notifications = true` under `[behavior]` or `SPOT_NOTIFICATIONS=1`. spot notifies only on genuine track changes (title/artist/cover identity) — not startup/login, pause/resume, or polling errors — using `notify-send` or `wsl-notify-send.exe` on Linux/WSL and `terminal-notifier`/`osascript` on macOS. If no notifier is installed it is a silent no-op with a one-time status/log note; the UI never blocks or crashes.
- **Session file**: saved atomically (temp file + rename) at `~/.local/state/spot/session.json` on Linux/WSL (respects `XDG_STATE_HOME`) or `~/Library/Application Support/spot/session.json` on macOS; override with `SPOT_SESSION_FILE`. A missing/corrupt file is ignored, and no file is created when there is nothing to save. Use `clear history` in the command palette to clear search history/last view, or simply delete the file to reset everything.

### UI and animations

- **Album cover with an animated outline** in the player bar: the default `outline` protocol renders Spotify's cover as local Braille art (with a procedural fallback before the image loads), `halfblock` renders truecolour half-block thumbnails, and `sixel` is opt-in pixel graphics in terminals that support it. Set `cover_protocol` in config or `SPOT_COVER_PROTOCOL=outline|halfblock|sixel` to choose. A green glow comet orbits the rounded frame while a track is playing, slows to a dim breathe when paused, and sweeps around the cover on every track change.
- **Cover cache**: fetched cover images are cached locally (bounded LRU, ~200 files / 40 MB) under `~/.cache/spot/covers` on Linux/WSL or `~/Library/Caches/spot/covers` on macOS, so replays and restarts don't re-download them. Disable with `cover_cache = false` or `SPOT_COVER_CACHE=0`; override the directory with `SPOT_COVER_CACHE_DIR`.
- **Live equalizer** next to the now-playing title that bounces while playing and flattens when paused.
- **Smooth progress and volume bars** with a pulsing knob; position tweens between polls and after seeking.
- **Disable animations**: set `animations = false` under `[behavior]` or `SPOT_ANIMATIONS=0` to stop the animation timer, equalizer, outline orbit and bar tweening for a low-distraction/low-CPU view (the status line, progress text and cover art still update on polls).
- **Now-playing markers**: the current track gets a green `▶` row in search results, playlists and the queue, updated in place without losing your scroll position or highlight.
- **Polish**: the focused panel gets a green border, loading states show a braille spinner, the status line flashes results, and the layout adapts as the terminal shrinks: the cover hides below 96 columns, the queue auto-hides below ~104 columns (you can still toggle it with `u`), the sidebar narrows below ~90 columns, and secondary controls compact below 78 columns.

Every action result, including unavailable controls and errors, is shown in the status line just above the player bar.

### Reliability and recovery

- **Startup progress**: a banner walks through Brave startup, Web Player loading and login so a slow launch never looks frozen.
- **Background keepalive**: spot periodically pings the Spotify tab over CDP and asks Chromium to keep emulating focus, so auto-advance does not stall when the Brave window is in the background. Disable with `SPOT_KEEPALIVE=0`.
- **Playback-error recovery**: if Spotify shows "Can't play this right now" (or a similar alert), spot displays a warning banner and tries the next track once or twice before asking you to refresh.
- **Refresh Web Player**: `Ctrl+R` reloads the Spotify tab and refreshes state and Your Library, handy when Spotify's SPA gets out of sync.
- **Ad-break awareness (Free tier)**: spot detects Spotify's ad companion card, an "Advertisement" tab title, or `PlayerAPI` reporting an ad item, shows an `Ad playing` indicator, and disables skip/seek/like until the break ends. It never blocks, skips or suppresses ads.

## Project layout

- `spot/app.py`, `spot/app.tcss` — Textual UI, styling, animations and background polling/action workers.
- `spot/config.py` — pure TOML config loading/validation, platform paths and defaults.
- `spot/awareness.py`, `spot/session.py` — pure terminal-title/notification helpers and credential-free session state.
- `spot/palette.py` — pure command-palette fuzzy matching and command/duration/seek parsing.
- `spot/cover.py`, `spot/cover_cache.py` — cover art download/decode (Pillow), outline widget and on-disk cover cache.
- `spot/service.py` — blocking Spotify page actions; all calls run off the UI thread.
- `spot/selectors.py` — **every Spotify DOM selector and page snippet lives here**, so a Spotify redesign is a one-file fix.
- `spot/parse.py`, `spot/models.py` — pure parsing/formatting and data models.
- `spot/bridge.py`, `windows/spot_bridge.py` — stdlib-only JSON-lines pipe from WSL to the Windows helper that talks CDP to Brave.
- `scripts/proof.py` — end-to-end check: searches "Daft Punk", plays "Veridis Quo", prints the state read back from the page.

## Troubleshooting

- **Brave or Windows Python not found**: spot looks in the standard install locations. Override with environment variables in WSL, e.g. `SPOT_WIN_PYTHON` (path to `python.exe`) or `SPOT_BRAVE_EXE` (path to `brave.exe`). `SPOT_CDP_PORT` and `SPOT_PROFILE_DIR` are also supported by the Windows helper.
- **"Waiting for Spotify login"**: finish logging in inside the Brave window spot opened; the terminal updates automatically once the player loads.
- **"Offline - retrying"**: the Windows helper/Brave connection dropped. Check that Brave is running and retry; spot keeps retrying in the background.
- **Spotify changed its page**: press `Ctrl+R` to reload the Web Player; if the DOM really changed, update the selector in `spot/selectors.py`; nothing else should hard-code DOM details.
- **Auto-advance stops when Brave is in the background**: reported by some Spotify Free users. spot keeps the tab active via CDP by default; set `SPOT_KEEPALIVE=0` only if you want to opt out.

## Verify

```bash
.venv/bin/python -m pytest        # parse + headless UI tests with a fake service
.venv/bin/python scripts/proof.py # live check against Brave/Spotify
```
