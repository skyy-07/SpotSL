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

## Using spot

- **Search**: press `/`, type a song, artist, playlist, album or show, press `Enter`. Results appear in the middle panel.
- **Play / open**: `Enter` on a song/episode plays it; on an artist, playlist, album or show it opens the track list. Playlists and Liked Songs from **Your Library** in the sidebar open the same way.
- **Queue**: press `u` to mirror Spotify's Queue side panel. spot opens Spotify's own queue while its panel is visible and closes it again when hidden (if spot opened it).
- **Help**: press `?` for the shortcut list. `q` quits (while the search box is focused, `q` types a letter instead).

| Key | Action |
| --- | --- |
| `space` | Play / pause |
| `n` / `b` | Next / previous track |
| `/` | Focus the search box |
| `Enter` | Play highlighted track, or open playlist/artist/album |
| `↑` / `↓` | Move through the highlighted list |
| `←` / `→` | Seek back / forward 5 seconds |
| `l` | Like / unlike the current track |
| `s` | Toggle shuffle (off → on → smart) |
| `r` | Cycle repeat (off → all → one) |
| `u` | Show / hide the queue panel |
| `+` / `-` | Volume up / down |
| `m` | Mute / unmute |
| `Tab` | Cycle focus between search, results, library and queue |
| `Ctrl+R` | Refresh the Spotify Web Player (recover from DOM desync) |
| `Esc` | Leave the search box, close the queue, or close help |
| `?` | Shortcut help |
| `q` | Quit |

Player-bar buttons and the seek / volume bars are also clickable.

### UI and animations

- **Album cover with an animated outline** in the player bar: the cover is fetched from Spotify's image CDN and drawn with truecolour half-blocks. A green glow comet orbits the rounded frame while a track is playing, slows to a dim breathe when paused, and sweeps around the cover on every track change.
- **Live equalizer** next to the now-playing title that bounces while playing and flattens when paused.
- **Smooth progress and volume bars** with a pulsing knob; position tweens between polls and after seeking.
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
- `spot/cover.py` — cover art download/decode (Pillow) and the animated outline widget.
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
