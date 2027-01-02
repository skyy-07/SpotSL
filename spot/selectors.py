"""Every Spotify Web Player selector and page-side snippet lives here.

Spotify changes its DOM class names frequently, so the app never hard-codes
selectors anywhere else.  Prefer stable ``data-testid`` / ARIA hooks and keep
the fallbacks in this module so a DOM change is a one-file fix.
"""
from __future__ import annotations

import json
from urllib.parse import quote

SPOTIFY_ORIGIN = "https://open.spotify.com"
SEARCH_PATH = "/search/"

# Player bar hooks -----------------------------------------------------------
NOW_PLAYING_BAR = 'aside[data-testid="now-playing-bar"]'
NOW_PLAYING_WIDGET = '[data-testid="now-playing-widget-v2"]'
TRACK_TITLE = '[data-testid="context-item-link"]'
TRACK_BYLINE = '[data-testid="now-playing-widget-v2-byline"]'
PLAYPAUSE_BUTTON = '[data-testid="control-button-playpause"]'
NEXT_BUTTON = '[data-testid="control-button-skip-forward"]'
PREV_BUTTON = '[data-testid="control-button-skip-back"]'
REPEAT_BUTTON = '[data-testid="control-button-repeat"]'
QUEUE_BUTTON = '[data-testid="control-button-queue"]'
MUTE_BUTTON = '[data-testid="volume-bar-toggle-mute-button"]'
PROGRESS_BAR = '[data-testid="playback-progressbar"]'
VOLUME_BAR = '[data-testid="volume-bar"]'
QUEUE_ASIDE = 'aside[aria-label="Queue"]'
CONTEXT_MENU = '[data-testid="context-menu"]'
LIBRARY_GRID = '[role="grid"][aria-label="Your Library"]'


def search_url(query: str) -> str:
    """URL for a Spotify Web Player search."""
    return f"{SPOTIFY_ORIGIN}{SEARCH_PATH}{quote(query, safe='')}"


def page_url(href: str) -> str:
    """Absolute Spotify URL for an in-app href."""
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if not href.startswith("/"):
        href = "/" + href
    return SPOTIFY_ORIGIN + href


# ---------------------------------------------------------------------------
# Player state
# ---------------------------------------------------------------------------

STATE_JS = r"""
(() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const q = (sel, root) => (root || document).querySelector(sel);
  const out = {
    href: location.href,
    host: location.hostname,
    path: location.pathname,
    docTitle: document.title || '',
    hasBar: false,
    hasApp: false,
  };
  const bar = q('aside[data-testid="now-playing-bar"]');
  out.hasBar = !!bar;
  out.hasApp = !!q('main') || out.hasBar;
  if (location.hostname !== 'open.spotify.com') return out;

  const widget = q('[data-testid="now-playing-widget-v2"]');
  let title = '', artist = '', trackHref = '', cover = '';
  if (widget) {
    const link = q('[data-testid="context-item-link"]', widget);
    title = clean(link && link.innerText);
    trackHref = (link && link.getAttribute('href')) || '';
    const by = q('[data-testid="now-playing-widget-v2-byline"]', widget);
    artist = clean(by && by.innerText);
    if (!title) {
      const lines = (widget.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
      title = lines[0] || '';
      artist = artist || lines[1] || '';
    }
    const img = widget.querySelector('img');
    cover = (img && (img.currentSrc || img.src)) || '';
  }
  if (!title && / • /.test(out.docTitle || '')) {
    const parts = out.docTitle.split(' • ');
    title = clean(parts[0]);
    artist = clean(parts.slice(1).join(' • '));
  }

  const buttons = bar ? [...bar.querySelectorAll('button')] : [];
  const findBtn = re => buttons.find(b =>
    re.test(b.getAttribute('aria-label') || '') ||
    re.test(b.getAttribute('data-testid') || ''));
  const isDisabled = b => {
    if (!b) return true;
    if (b.disabled || b.getAttribute('aria-disabled') === 'true') return true;
    const op = parseFloat(getComputedStyle(b).opacity || '1');
    return op < 0.5;
  };

  const pp = bar ? (q('[data-testid="control-button-playpause"]', bar) || findBtn(/playpause|^play$|^pause$/i)) : null;
  const playing = !!pp && /pause/i.test(pp.getAttribute('aria-label') || '');
  const ppAvailable = !!pp && !isDisabled(pp);

  let positionMs = 0, durationMs = 0;
  const pb = q('[data-testid="playback-progressbar"]');
  const pbRange = pb && q('input[type="range"]', pb);
  if (pbRange) {
    positionMs = Number(pbRange.value) || 0;
    durationMs = Number(pbRange.max) || 0;
  }
  const posText = clean((q('[data-testid="playback-position"]') || {}).innerText);
  const durText = clean((q('[data-testid="playback-duration"]') || {}).innerText);
  const seekable = !!(pb && pbRange) && durationMs > 0;

  const volBar = q('[data-testid="volume-bar"]');
  const volRange = volBar && q('input[type="range"]', volBar);
  const volume = volRange ? Number(volRange.value) : null;
  const volumeAvailable = !!volBar && !!volRange;
  const muteBtn = q('[data-testid="volume-bar-toggle-mute-button"]');
  const muted = !!muteBtn && /unmute/i.test(muteBtn.getAttribute('aria-label') || '');

  const likeBtn = buttons.find(b => {
    const a = b.getAttribute('aria-label') || '';
    return /^(Add to Liked Songs|Remove from Liked Songs)$/.test(a) ||
      (a === 'Add to playlist' && b.getAttribute('aria-checked') !== null);
  });
  const likeLabel = likeBtn ? (likeBtn.getAttribute('aria-label') || '') : '';
  const liked = !!likeBtn && (/^Remove from Liked Songs/.test(likeLabel) ||
    (likeLabel === 'Add to playlist' && likeBtn.getAttribute('aria-checked') === 'true'));

  const shuf = findBtn(/shuffle/i);
  const shuffleLabel = shuf ? (shuf.getAttribute('aria-label') || '') : '';
  let shuffleMode = 'off';
  if (/^Disable Smart Shuffle/i.test(shuffleLabel)) shuffleMode = 'smart';
  else if (/^(Enable Smart Shuffle|Disable Shuffle)/i.test(shuffleLabel)) shuffleMode = 'on';
  else if (/^Enable Shuffle/i.test(shuffleLabel)) shuffleMode = 'off';
  else if (shuffleLabel) shuffleMode = /smart/i.test(shuffleLabel) ? 'smart' : 'on';
  const shuffleAvailable = !!shuf && !isDisabled(shuf);

  const rep = bar ? q('[data-testid="control-button-repeat"]', bar) : null;
  const repeatLabel = rep ? (rep.getAttribute('aria-label') || '') : '';
  const repeatChecked = rep ? rep.getAttribute('aria-checked') : null;
  let repeatMode = 'off';
  if (rep && (/repeat one/i.test(repeatLabel) || repeatChecked === 'true')) repeatMode = 'one';
  else if (rep && (/^Disable repeat/i.test(repeatLabel) || repeatChecked === 'mixed')) repeatMode = 'all';
  const repeatAvailable = !!rep && !isDisabled(rep);

  const qbtn = q('[data-testid="control-button-queue"]');
  const queuePressed = !!qbtn && qbtn.getAttribute('aria-pressed') === 'true';

  // Spotify shows transient playback errors ("Can't play this right now",
  // "Something went wrong", etc.) in alert/dialog/toast nodes.  Keep the
  // match narrow and scoped to visible nodes so normal page copy never trips
  // the recovery banner.
  let playbackError = '';
  const errorRe = /(can['’]t play[^.\n]{0,80}|couldn['’]t play[^.\n]{0,80}|unable to play[^.\n]{0,80}|something went wrong[^.\n]{0,80}|playback error[^.\n]{0,80})/i;
  const errorNodes = [...document.querySelectorAll(
    '[role="alert"], [role="dialog"], [aria-live], [data-testid*="error"], [data-testid*="snackbar"], [data-testid*="toast"]'
  )];
  for (const el of errorNodes) {
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const match = (el.innerText || '').match(errorRe);
    if (match) { playbackError = clean(match[1] || match[0]); break; }
  }

  // Read-only ad-break detection for Spotify Free desktop ads.  Signals are
  // intentionally layered because Spotify has changed ad markup over time:
  // the ad companion card, the tab title, and the page's PlayerAPI item type.
  // spot never blocks, skips or suppresses ads; it only labels the break and
  // avoids sending actions that Spotify would silently refuse.
  let adPlaying = false;
  const adCard = q('[data-testid="ad-companion-card"]');
  if (adCard) {
    const style = getComputedStyle(adCard);
    const r = adCard.getBoundingClientRect();
    if (style.display !== 'none' && style.visibility !== 'hidden' && r.width > 2 && r.height > 2) {
      adPlaying = true;
    }
  }
  if (!adPlaying && /^(advertisement|ad)\b/i.test(out.docTitle || '')) adPlaying = true;
  if (!adPlaying) {
    try {
      const api = window.PlayerAPI;
      const pstate = api && typeof api.getState === 'function' ? api.getState() : null;
      const item = pstate && (pstate.item || pstate.track);
      const context = pstate && pstate.context;
      if ((item && item.type === 'ad') || (context && context.type === 'ad')) {
        adPlaying = true;
      }
    } catch (err) {
      // PlayerAPI is not guaranteed to exist across Web Player builds.
    }
  }

  const path = out.path || '/';
  let pageKind = 'other';
  if (/^\/search(?:\/|$)/.test(path)) pageKind = 'search';
  else if (path.startsWith('/collection/tracks')) pageKind = 'collection';
  else if (/^\/(playlist|album|artist|show|episode)\//.test(path)) pageKind = 'playlist';
  else if (path === '/' || path === '') pageKind = 'home';

  return Object.assign(out, {
    title,
    artist,
    trackHref,
    cover,
    playing,
    playPauseLabel: pp ? (pp.getAttribute('aria-label') || '') : '',
    playPauseAvailable: ppAvailable,
    positionMs,
    durationMs,
    positionText: posText,
    durationText: durText,
    seekable,
    volume,
    volumeAvailable,
    muted,
    likeAvailable: !!likeBtn,
    liked,
    shuffleLabel,
    shuffleMode,
    shuffleAvailable,
    repeatLabel,
    repeatMode,
    repeatAvailable,
    queueOpen: queuePressed,
    adPlaying,
    playbackError,
    pageKind,
  });
})()
"""

# Lightweight no-op evaluated periodically so a backgrounded Brave tab keeps
# producing CDP activity and does not stall auto-advance on Free accounts.
KEEPALIVE_JS = r"""
(() => ({
  visibility: document.visibilityState || 'visible',
  focused: typeof document.hasFocus === 'function' ? document.hasFocus() : true,
  title: (document.title || '').slice(0, 120),
}))()
"""

# ---------------------------------------------------------------------------
# Library sidebar
# ---------------------------------------------------------------------------

LIBRARY_JS = r"""
(() => {
  const lib = document.querySelector('[role="grid"][aria-label="Your Library"]');
  if (!lib) return [];
  const out = [];
  const seen = new Set();
  for (const row of lib.querySelectorAll('[role="row"]')) {
    const lines = (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    if (!lines.length) continue;
    const title = lines[0];
    const meta = lines[1] || '';
    const play = row.querySelector('button[data-testid="play-button"]');
    const rowBtn = row.querySelector('div[role="button"]');
    if (!play || !rowBtn) continue; // folders and virtualized spacer rows
    const r = row.getBoundingClientRect();
    if (r.width < 5 || r.height < 5) continue;
    const kind = (meta.split('•')[0] || '').trim();
    if (/^folder$/i.test(kind)) continue;
    const key = title + '|' + meta;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({
      title,
      meta,
      kind,
      subtitle: (meta.split('•')[1] || '').trim(),
      count: lines.slice(2).join(' ') || '',
    });
  }
  return out;
})()
"""


def library_click_js(title: str, meta: str) -> str:
    """Open a library row by clicking its accessible row button."""
    return r"""
(() => {
  const lib = document.querySelector('[role="grid"][aria-label="Your Library"]');
  if (!lib) return {ok: false, reason: 'Your Library was not found'};
  const title = %s, meta = %s;
  const rows = [...lib.querySelectorAll('[role="row"]')].filter(row => {
    const lines = (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    return lines.length && row.querySelector('div[role="button"]') && row.querySelector('button[data-testid="play-button"]');
  });
  const info = rows.map(row => {
    const lines = (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    return {row, title: lines[0], meta: lines[1] || ''};
  });
  let target = info.find(x => x.title === title && x.meta === meta);
  if (!target) target = info.find(x => x.title === title && x.meta.startsWith(meta));
  if (!target) target = info.find(x => x.title === title);
  if (!target) return {ok: false, reason: 'Playlist was not found in Your Library'};
  const btn = target.row.querySelector('div[role="button"]');
  if (!btn) return {ok: false, reason: 'Library row is not clickable'};
  btn.click();
  return {ok: true, title: target.title};
})()
""" % (json.dumps(title), json.dumps(meta))


# ---------------------------------------------------------------------------
# Search results and tracklists
# ---------------------------------------------------------------------------

_ROW_HELPERS = r"""
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const KNOWN_KINDS = /\/(track|artist|playlist|album|show|episode)\//;
  const kindFrom = (m, isTracklist) => {
    if (isTracklist) return m === 'episode' ? 'episode' : 'song';
    return m === 'track' ? 'song' : m;
  };
  const rowInfo = row => {
    const tl = row.matches('[data-testid="tracklist-row"]') ? row : row.querySelector('[data-testid="tracklist-row"]');
    let title = '', artist = '', href = '', kind = '';
    if (tl) {
      const a = tl.querySelector('a[href^="/track/"], a[href^="/episode/"], a[href^="/local/"]') || tl.querySelector('[data-testid="internal-track-link"]');
      title = clean(a && a.innerText);
      href = (a && a.getAttribute('href')) || '';
      if (!title) {
        const t = tl.querySelector('[id^="listrow-title-"]');
        title = clean(t && t.innerText);
      }
      const arts = [...new Set([...tl.querySelectorAll('a[href^="/artist/"]')].map(x => clean(x.innerText)).filter(Boolean))];
      artist = arts.join(', ');
      if (!artist) {
        const sub = tl.querySelector('[id^="listrow-subtitle-"]');
        artist = clean(sub && sub.innerText);
      }
      const mm = href.match(KNOWN_KINDS);
      kind = kindFrom(mm ? mm[1] : '', true);
    } else {
      const t = row.querySelector('[data-testid="title"]');
      const s = row.querySelector('[data-testid="subtitle"]');
      if (!t) return null;
      title = clean(t.innerText);
      const a = row.querySelector('a[href^="/track/"], a[href^="/artist/"], a[href^="/playlist/"], a[href^="/album/"], a[href^="/show/"], a[href^="/episode/"]') || row.querySelector('a[href]');
      href = (a && a.getAttribute('href')) || '';
      const mm = href.match(KNOWN_KINDS);
      kind = mm ? kindFrom(mm[1], false) : '';
      const arts = [...new Set([...row.querySelectorAll('a[href^="/artist/"]')].map(x => clean(x.innerText)).filter(Boolean))];
      artist = arts.join(', ');
      if (!artist && s) {
        const txt = clean(s.innerText);
        artist = txt.replace(/^(Song|Artist|Playlist|Album|Single|EP|Podcast|Episode|Show|Audiobook|Profile)\s*[•·]\s*/i, '');
      }
    }
    if (!title) return null;
    return {row, tl, title, artist, href, kind};
  };
  const collectRows = () => {
    const main = document.querySelector('main');
    if (!main) return [];
    const seen = new Set();
    const out = [];
    for (const row of main.querySelectorAll('[data-testid="tracklist-row"], div[role="row"]')) {
      const info = rowInfo(row);
      if (!info) continue;
      if (!info.href && !info.tl) continue; // header or non-navigable row
      const key = info.href + '|' + info.title;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(info);
    }
    return out;
  };
  const findPlayButton = row => {
    if (!row) return null;
    return row.querySelector('button[data-testid="play-button"]') ||
      row.querySelector('button[aria-label^="Play "]') ||
      [...row.querySelectorAll('button')].find(b => /^Play\b/i.test(b.getAttribute('aria-label') || '')) ||
      null;
  };
"""

ROWS_JS = "(() => {" + _ROW_HELPERS + r"""
  return collectRows().map((r, i) => ({index: i, title: r.title, artist: r.artist, href: r.href, kind: r.kind}));
})()
"""


def play_row_js(title: str, href: str = "", index: int | None = None) -> str:
    """Click the play button on the row matching href+title (or index)."""
    return "(() => {" + _ROW_HELPERS + r"""
  const wantTitle = %s, wantHref = %s, wantIndex = %s;
  const rows = collectRows();
  let target = null;
  if (wantHref) target = rows.find(r => r.href === wantHref && r.title === wantTitle) || rows.find(r => r.href === wantHref);
  if (!target) target = rows.find(r => r.title === wantTitle);
  if (!target && wantIndex !== null && wantIndex >= 0 && wantIndex < rows.length) target = rows[wantIndex];
  if (!target) return {ok: false, reason: 'That row is no longer on the page'};
  const btn = findPlayButton(target.row) || findPlayButton(target.tl);
  if (!btn) return {ok: false, reason: 'This item cannot be played from here'};
  if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return {ok: false, reason: 'Spotify says this item is not playable'};
  btn.click();
  return {ok: true, title: target.title, kind: target.kind};
})()
""" % (json.dumps(title), json.dumps(href), "null" if index is None else str(int(index)))


# Page readiness / loading ---------------------------------------------------

PAGE_READY_JS = r"""
(() => {
  const main = document.querySelector('main');
  return {
    href: location.href,
    host: location.hostname,
    path: location.pathname,
    docTitle: document.title || '',
    hasMain: !!main,
    mainText: main ? (main.innerText || '').slice(0, 4000) : '',
  };
})()
"""

PAGE_HEADING_JS = r"""
(() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const h = document.querySelector('main h1');
  return h ? clean(h.innerText) : '';
})()
"""

SCROLL_STATE_JS = r"""
(() => {
  const main = document.querySelector('main');
  if (!main) return {top: 0, sh: 0, ch: 1, found: false, expected: null};
  let sc = main;
  while (sc && !(sc.scrollHeight > sc.clientHeight + 20 && /(auto|scroll)/.test(getComputedStyle(sc).overflowY))) {
    sc = sc.parentElement;
  }
  if (!sc) return {top: 0, sh: 0, ch: 1, found: false, expected: null};
  // Encore grids report aria-rowcount including a header row.
  let expected = null;
  const grids = [...main.querySelectorAll('[role="grid"][aria-rowcount]')];
  for (const g of grids) {
    const n = parseInt(g.getAttribute('aria-rowcount') || '', 10);
    if (n > 0) expected = Math.max(0, n - 1);
  }
  return {top: sc.scrollTop, sh: sc.scrollHeight, ch: sc.clientHeight, found: true, expected};
})()
"""


def scroll_to_js(top: int) -> str:
    return r"""
(() => {
  const main = document.querySelector('main');
  if (!main) return false;
  let sc = main;
  while (sc && !(sc.scrollHeight > sc.clientHeight + 20 && /(auto|scroll)/.test(getComputedStyle(sc).overflowY))) {
    sc = sc.parentElement;
  }
  if (!sc) return false;
  sc.scrollTop = %d;
  return true;
})()
""" % int(top)


# ---------------------------------------------------------------------------
# Player actions
# ---------------------------------------------------------------------------


def click_testid_js(testid: str) -> str:
    return r"""
(() => {
  const btn = document.querySelector('[data-testid=%s]');
  if (!btn) return {ok: false, reason: 'Control not found on the page'};
  if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return {ok: false, reason: 'Control is disabled'};
  btn.click();
  return {ok: true};
})()
""" % json.dumps(testid)


SHUFFLE_BUTTON_CLICK_JS = r"""
(() => {
  const bar = document.querySelector('aside[data-testid="now-playing-bar"]');
  if (!bar) return {ok: false, reason: 'Player bar not found'};
  const btn = [...bar.querySelectorAll('button')].find(b =>
    /shuffle/i.test((b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('data-testid') || '')));
  if (!btn) return {ok: false, reason: 'Shuffle button not found'};
  btn.click();
  return {ok: true};
})()
"""

# Bar clicks for seek/volume ------------------------------------------------
# The seek and volume bars are custom divs painted by Spotify.  A trusted CDP
# mouse move over the player bar can stall for seconds while Spotify's hover
# UI repaints, so we synthesize the pointer/mouse sequence at the computed
# point instead.  This was verified on both bars with the mouse down/up/click
# events landing on the element under the point (and works while paused/muted).


def _bar_click_js(root_selector: str, ratio: float, missing_reason: str) -> str:
    value = max(0.0, min(1.0, float(ratio)))
    return r"""
(() => {
  const root = document.querySelector(%s);
  if (!root) return {ok: false, reason: %s};
  const bar = root.querySelector('[data-testid="progress-bar"]') || root;
  const r = bar.getBoundingClientRect();
  if (r.width < 10 || r.height < 2) return {ok: false, reason: %s};
  const ratio = %s;
  const x = r.left + ratio * r.width;
  const y = r.top + r.height / 2;
  const target = document.elementFromPoint(x, y) || bar;
  const opts = {bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0, buttons: 1, view: window};
  target.dispatchEvent(new PointerEvent('pointerdown', opts));
  target.dispatchEvent(new MouseEvent('mousedown', opts));
  target.dispatchEvent(new PointerEvent('pointerup', Object.assign({}, opts, {buttons: 0})));
  target.dispatchEvent(new MouseEvent('mouseup', Object.assign({}, opts, {buttons: 0})));
  target.dispatchEvent(new MouseEvent('click', Object.assign({}, opts, {buttons: 0})));
  return {ok: true, x: x, y: y};
})()
""" % (json.dumps(root_selector), json.dumps(missing_reason), json.dumps(missing_reason), repr(value))


def progress_click_js(ratio: float) -> str:
    return _bar_click_js(PROGRESS_BAR, ratio, "Seeking is not available right now")


def volume_click_js(ratio: float) -> str:
    return _bar_click_js(VOLUME_BAR, ratio, "Volume control is not available right now")


# ---------------------------------------------------------------------------
# Queue and Like
# ---------------------------------------------------------------------------

QUEUE_STATE_JS = r"""
(() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const qbtn = document.querySelector('[data-testid="control-button-queue"]');
  const pressed = !!qbtn && qbtn.getAttribute('aria-pressed') === 'true';
  const qa = document.querySelector('aside[aria-label="Queue"]');
  if (!qa) return {pressed, rows: []};
  const rows = [];
  const all = [...qa.querySelectorAll('li[role="row"]')];
  for (const row of all) {
    let title = clean((row.querySelector('[id^="listrow-title-"]') || {}).innerText);
    let artist = clean((row.querySelector('[id^="listrow-subtitle-"]') || {}).innerText);
    if (!title) {
      const lines = (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
      title = lines[0] || '';
      artist = artist || lines[1] || '';
    }
    if (!title) continue;
    if (/^(Now playing|Next up|Next in queue)$/i.test(title)) continue;
    rows.push({title, artist});
  }
  return {pressed, rows};
})()
"""


def queue_first_more_js() -> str:
    return r"""
(() => {
  const qa = document.querySelector('aside[aria-label="Queue"]');
  if (!qa) return {ok: false, reason: 'Queue panel is not showing in Spotify'};
  const row = qa.querySelector('li[role="row"]');
  if (!row) return {ok: false, reason: 'Spotify queue is empty'};
  const btn = row.querySelector('button[data-testid="more-button"]') ||
    [...row.querySelectorAll('button')].find(b => /more options/i.test(b.getAttribute('aria-label') || ''));
  if (!btn) return {ok: false, reason: 'Could not find the track options button'};
  const title = ((row.querySelector('[id^="listrow-title-"]') || {}).innerText || '').trim();
  btn.click();
  return {ok: true, title};
})()
"""


def menu_liked_js() -> str:
    return r"""
(() => {
  const menus = [...document.querySelectorAll('[data-testid="context-menu"]')];
  const menu = menus.reverse().find(m => {
    const r = m.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && /Liked Songs/i.test(m.innerText || '');
  });
  if (!menu) return {ok: false, pending: true, reason: 'Waiting for the track menu'};
  const items = [...menu.querySelectorAll('[role^="menuitem"]')];
  const item = items.find(i => /^(Add to|Remove from) Liked Songs/i.test((i.innerText || '').trim()));
  if (!item) return {ok: false, pending: false, reason: 'Spotify did not offer a Liked Songs action'};
  const label = (item.innerText || '').trim();
  item.click();
  return {ok: true, action: /^Remove from/i.test(label) ? 'removed' : 'added', label};
})()
"""


CLOSE_MENU_JS = r"""
(() => {
  if (!document.querySelector('[data-testid="context-menu"]')) return false;
  document.body.click();
  return true;
})()
"""


CLICK_QUEUE_BUTTON_JS = r"""
(() => {
  const btn = document.querySelector('[data-testid="control-button-queue"]');
  if (!btn) return {ok: false, reason: 'Queue button not found'};
  btn.click();
  return {ok: true};
})()
"""


# Page metadata --------------------------------------------------------------

PAGE_META_JS = r"""
(() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const main = document.querySelector('main');
  return {
    href: location.href,
    path: location.pathname,
    docTitle: document.title || '',
    heading: clean((document.querySelector('main h1') || {}).innerText),
    bodyText: main ? (main.innerText || '').slice(0, 2000) : '',
  };
})()
"""

# Location probe used for login detection / navigation waits -----------------
LOCATION_JS = r"""
(() => ({
  href: location.href,
  host: location.hostname,
  path: location.pathname,
  docTitle: document.title || '',
  readyState: document.readyState,
}))()
"""
