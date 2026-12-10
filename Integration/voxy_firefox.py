"""Voxy Firefox control over Marionette (no keyboard/mouse injection).

Works on Wayland because it talks to Firefox itself over a local socket.
Standard library only.  Firefox must have been started with ``--marionette``;
Voxy starts it that way when no Firefox is running.

Safety / design rules
  * Page text (titles, links) is DATA: it is only used to match what the user
    said.  It is passed to scripts as ``arguments`` - never pasted into code -
    and never interpreted as a command.
  * Fail closed: when something cannot be verified the functions say so.
  * Kill switch: set VOXY_FIREFOX_CONTROL=0 to turn the whole module off.

Public entry points used by voxy_actions / execution:
    get_controller() -> FirefoxController
    FirefoxController.navigate / scroll / history / search_channel /
                      select / open_channel_tab / alive / ensure
Run ``python3 voxy_firefox.py --selftest`` to check a REAL Firefox.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import quote_plus, urlparse

import voxy_calc

DEFAULT_PORT = 2828
CHANNEL_FILTER = "&sp=EgIQAg%3D%3D"      # YouTube search filter: channels only

# ----------------------------------------------------------------------
# Scripts executed inside the page.  Only ``arguments`` carries data.
# ----------------------------------------------------------------------
JS_VISIBILITY = "return document.visibilityState;"

JS_CLICK_COMMENTS = """
const isVisible = el => {
  if (!el) return false;
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  return s.display !== 'none' && s.visibility !== 'hidden' && (r.width > 0 || r.height > 0);
};
const box = document.querySelector('#comments, ytd-comments#comments, #comment-section');
if (box) {
  box.scrollIntoView({behavior: 'instant', block: 'center'});
  const trigger = box.querySelector('#placeholder-area, #simplebox-placeholder, tp-yt-paper-button, button, a') || box;
  return {found: true, clicked: true, label: 'comments'};
}
const teaser = document.querySelector('ytd-comments-entry-point-header-renderer, #comments-button, button[aria-label*="comment" i], button[aria-label*="تعليق"]');
if (teaser && isVisible(teaser)) {
  teaser.scrollIntoView({behavior: 'instant', block: 'center'});
  teaser.click();
  return {found: true, clicked: true, label: 'comments'};
}
window.scrollBy({top: Math.round(window.innerHeight * 0.7), left: 0, behavior: 'instant'});
const afterBox = document.querySelector('#comments, ytd-comments#comments');
if (afterBox) {
  afterBox.scrollIntoView({behavior: 'instant', block: 'start'});
  return {found: true, clicked: true, label: 'comments'};
}
return {found: false};
"""

JS_LIST_INTERACTIVE = """
const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
const isVisible = el => {
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0' && r.width > 1 && r.height > 1;
};
const sel = [
  'a[href]', 'button', '[role="button"]', '[role="tab"]', '[role="link"]',
  '[role="menuitem"]', 'input[type="submit"]', 'input[type="button"]',
  'summary', 'yt-chip-cloud-chip-renderer', 'ytd-toggle-button-renderer button',
  '[aria-label]'
].join(',');
const out = [];
const els = Array.from(document.querySelectorAll(sel));
for (let i = 0; i < els.length && out.length < 250; i++) {
  const el = els[i];
  if (!isVisible(el)) continue;
  const text = clean(el.innerText || el.textContent || el.value || '');
  const aria = clean(el.getAttribute('aria-label') || '');
  const title = clean(el.getAttribute('title') || '');
  const combined = clean(text || aria || title);
  if (!combined || combined.length > 140) continue;
  el.setAttribute('data-voxy-idx', String(out.length));
  out.push({idx: out.length, text: text, aria: aria, title: title});
}
return out;
"""

JS_CLICK_VOXY_IDX = """
const idx = arguments[0], btn = arguments[1], dbl = arguments[2];
const el = document.querySelector('[data-voxy-idx="' + idx + '"]');
if (!el) return false;
el.scrollIntoView({behavior: 'instant', block: 'center', inline: 'center'});
if (btn === 'right') {
  el.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true, view: window, button: 2}));
} else if (dbl) {
  el.click();
  el.dispatchEvent(new MouseEvent('dblclick', {bubbles: true, cancelable: true, view: window}));
} else {
  el.click();
}
return true;
"""

JS_TYPE_INTO = """
const candidates = arguments[0], text = arguments[1], submit = arguments[2];
const clean = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
const isVisible = el => {
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 1 && r.height > 1;
};
const inputs = Array.from(document.querySelectorAll(
  'input:not([type="hidden"]):not([type="submit"]):not([type="button"]), textarea, [contenteditable="true"], [role="searchbox"], [role="textbox"]'
)).filter(isVisible);
let chosen = null;
for (const el of inputs) {
  const meta = clean([
    el.getAttribute('placeholder'),
    el.getAttribute('aria-label'),
    el.getAttribute('name'),
    el.getAttribute('title'),
    el.id
  ].filter(Boolean).join(' '));
  if (!candidates.length || candidates.some(c => meta.includes(c))) {
    chosen = el;
    break;
  }
}
if (!chosen) return {found: false};
chosen.scrollIntoView({behavior: 'instant', block: 'center'});
chosen.focus();
if (chosen.isContentEditable) {
  chosen.textContent = text;
  chosen.dispatchEvent(new InputEvent('input', {bubbles: true, data: text}));
} else {
  const proto = chosen.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(chosen, text);
  else chosen.value = text;
  chosen.dispatchEvent(new Event('input', {bubbles: true}));
  chosen.dispatchEvent(new Event('change', {bubbles: true}));
}
if (submit && chosen.form) {
  chosen.form.requestSubmit ? chosen.form.requestSubmit() : chosen.form.submit();
}
return {found: true, submitted: Boolean(submit && chosen.form)};
"""

JS_SCROLL = """
const dir = arguments[0], factor = arguments[1];
const before = window.scrollY;
const vh = window.innerHeight;
const doc = document.documentElement;
const max = Math.max(0, doc.scrollHeight - vh);
if (dir === 'top') { window.scrollTo({top: 0, left: 0, behavior: 'instant'}); }
else if (dir === 'bottom') { window.scrollTo({top: doc.scrollHeight, left: 0, behavior: 'instant'}); }
else { window.scrollBy({top: (dir === 'up' ? -1 : 1) * vh * factor, left: 0, behavior: 'instant'}); }
return [before, window.scrollY, max];
"""

JS_EXTRACT = """
const kind = arguments[0];
const limit = arguments[1] || 40;
const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
const out = [];
const seen = new Set();
const skip = a => a.closest('ytd-ad-slot-renderer, ytd-promoted-sparkles-web-renderer, ytd-display-ad-renderer');
if (kind === 'channel') {
  const chanRe = /^\\/(@[^\\/?#]+|channel\\/[^\\/?#]+|c\\/[^\\/?#]+|user\\/[^\\/?#]+)\\/?$/;
  const renderers = Array.from(document.querySelectorAll('ytd-channel-renderer'));
  const pairs = [];
  if (renderers.length) {
    renderers.forEach(r => r.querySelectorAll('a[href]').forEach(a => pairs.push([a, r])));
  } else {
    document.querySelectorAll('a[href]').forEach(a =>
      pairs.push([a, a.closest('ytd-video-renderer, yt-lockup-view-model')]));
  }
  for (const [a, root] of pairs) {
    if (skip(a)) continue;
    let u; try { u = new URL(a.href); } catch (e) { continue; }
    if (!chanRe.test(u.pathname) || seen.has(u.pathname)) continue;
    let name = '';
    if (root) {
      const el = root.querySelector('ytd-channel-name #text, #text, .yt-core-attributed-string');
      name = clean(el && el.textContent);
    }
    if (!name) name = clean(a.getAttribute('title') || a.getAttribute('aria-label') || a.textContent);
    if (!name) continue;
    seen.add(u.pathname);
    out.push({title: name, url: u.origin + u.pathname});
    if (out.length >= limit) break;
  }
} else if (kind === 'link') {
  document.querySelectorAll('#search a:has(h3), a:has(> h3)').forEach(a => {
    if (out.length >= limit || seen.has(a.href)) return;
    const h = a.querySelector('h3');
    const title = clean(h && h.textContent);
    if (!title) return;
    seen.add(a.href);
    out.push({title: title, url: a.href});
  });
} else {
  document.querySelectorAll('a[href*="/watch?v="]').forEach(a => {
    if (out.length >= limit || skip(a)) return;
    let u; try { u = new URL(a.href); } catch (e) { return; }
    if (u.pathname !== '/watch') return;
    const id = u.searchParams.get('v');
    if (!id || seen.has(id)) return;
    const title = clean(a.getAttribute('title') || a.textContent || a.getAttribute('aria-label'));
    if (title.length < 3) return;
    seen.add(id);
    out.push({title: title, url: u.origin + '/watch?v=' + id});
  });
}
return out;
"""


class MarionetteError(Exception):
    pass


# ----------------------------------------------------------------------
# Minimal Marionette client (protocol 3: "<len>:<json>" frames)
# ----------------------------------------------------------------------
class MarionetteClient:
    def __init__(self, host="127.0.0.1", port=DEFAULT_PORT, timeout=20.0):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock = None
        self._id = 0

    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        self._read_message()                      # server handshake
        self.command("WebDriver:NewSession", {"capabilities": {}})

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None

    def _recv_exact(self, count):
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise MarionetteError("Firefox closed the connection.")
            data += chunk
        return data

    def _read_message(self):
        header = b""
        while True:
            byte = self._recv_exact(1)
            if byte == b":":
                break
            header += byte
            if len(header) > 12 or not byte.isdigit():
                raise MarionetteError("Unexpected data from Firefox.")
        return json.loads(self._recv_exact(int(header)).decode("utf-8"))

    def command(self, name, params=None):
        if not self.sock:
            raise MarionetteError("Not connected to Firefox.")
        self._id += 1
        payload = json.dumps([0, self._id, name, params or {}], ensure_ascii=False).encode("utf-8")
        self.sock.sendall(str(len(payload)).encode() + b":" + payload)
        while True:
            message = self._read_message()
            if isinstance(message, list) and len(message) >= 4 and message[0] == 1 and message[1] == self._id:
                error, result = message[2], message[3]
                if error:
                    text = error.get("message") if isinstance(error, dict) else str(error)
                    raise MarionetteError(text or "Firefox reported an error.")
                return result

    # -- thin helpers -----------------------------------------------------
    @staticmethod
    def _value(result):
        if isinstance(result, dict) and "value" in result:
            return result["value"]
        return result

    def navigate(self, url):
        self.command("WebDriver:Navigate", {"url": url})

    def current_url(self):
        return str(self._value(self.command("WebDriver:GetCurrentURL")) or "")

    def title(self):
        return str(self._value(self.command("WebDriver:GetTitle")) or "")

    def execute(self, script, args=None):
        return self._value(self.command("WebDriver:ExecuteScript",
                                        {"script": script, "args": list(args or [])}))

    def handles(self):
        return list(self._value(self.command("WebDriver:GetWindowHandles")) or [])

    def switch_to(self, handle, focus=False):
        self.command("WebDriver:SwitchToWindow", {"handle": handle, "focus": bool(focus)})


# ----------------------------------------------------------------------
# helpers: ordinals and title matching (Arabic / English)
# ----------------------------------------------------------------------
_ORDINALS = {
    "first": 1, "1st": 1, "اول": 1, "الاول": 1, "اولي": 1, "الاولي": 1, "واحد": 1,
    "second": 2, "2nd": 2, "تاني": 2, "التاني": 2, "ثاني": 2, "الثاني": 2, "اتنين": 2,
    "third": 3, "3rd": 3, "تالت": 3, "التالت": 3, "ثالث": 3, "الثالث": 3, "تلاتة": 3,
    "fourth": 4, "4th": 4, "رابع": 4, "الرابع": 4,
    "fifth": 5, "5th": 5, "خامس": 5, "الخامس": 5,
    "last": -1, "اخر": -1, "الاخير": -1, "الاخيره": -1, "اخير": -1,
    "تانيه": 2, "التانيه": 2, "ثانيه": 2, "الثانيه": 2, "تالته": 3, "التالته": 3,
    "ثالثه": 3, "الثالثه": 3, "رابعه": 4, "الرابعه": 4, "خامسه": 5, "الخامسه": 5,
}


def parse_selection(value):
    """1-based position (or -1 for 'last'); None when unknown."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if int(value) != 0 else None
    text = voxy_calc.normalize(str(value))
    if re.fullmatch(r"-?\d+", text):
        return int(text) or None
    return _ORDINALS.get(text)


def _norm(text):
    text = voxy_calc.normalize(text)
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)).strip()


def _tokens(text):
    tokens = []
    for token in _norm(text).split():
        if token.startswith("ال") and len(token) > 4:
            token = token[2:]
        tokens.append(token)
    return tokens


def match_title(items, query):
    """Return ('match', index) | ('ambiguous', [indexes]) | ('none', [])."""
    wanted = _tokens(query)
    if not wanted:
        return "none", []
    scored = []
    for index, item in enumerate(items):
        haystack = " ".join(_tokens(item.get("title", "")))
        score = sum(1 for token in wanted if token in haystack) / len(wanted)
        if score >= 0.6:
            scored.append((score, index))
    if not scored:
        return "none", []
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    best = scored[0][0]
    top = [index for score, index in scored if score >= best - 0.01]
    if len(top) == 1:
        return "match", top[0]
    return "ambiguous", top[:3]


def default_kind(url):
    parsed = urlparse(url or "")
    host = parsed.netloc.lower()
    if "youtube.com" in host:
        if "EgIQAg" in (parsed.query or ""):
            return "channel"
        return "video"
    if "google." in host:
        return "link"
    return "link"


_CHANNEL_BASE = re.compile(
    r"^(https?://(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+))")

_TABS = {"videos": "videos", "shorts": "shorts", "live": "streams", "streams": "streams",
         "playlists": "playlists", "about": "about", "home": "", "community": "community"}


# ----------------------------------------------------------------------
# Controller
# ----------------------------------------------------------------------
def firefox_running():
    try:
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                try:
                    with open(f"/proc/{entry}/comm") as handle:
                        if handle.read().strip() in ("firefox", "firefox-bin", "GeckoMain"):
                            return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


class FirefoxController:
    def __init__(self, port=None, launcher=None, running_check=None):
        self.port = int(port or os.environ.get("VOXY_FIREFOX_MARIONETTE_PORT", DEFAULT_PORT))
        self.launcher = launcher or self._launch_firefox
        self.running_check = running_check or firefox_running
        self.client = None
        self.lock = threading.RLock()
        self.results = {"kind": None, "items": [], "url": None}

    # -- connection ---------------------------------------------------------
    @staticmethod
    def enabled():
        return os.environ.get("VOXY_FIREFOX_CONTROL", "1") != "0"

    def _port_open(self):
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                return True
        except OSError:
            return False

    def alive(self):
        """True when we hold a working session (cheap check)."""
        with self.lock:
            if not self.enabled() or self.client is None:
                return False
            try:
                self.client.current_url()
                return True
            except Exception:
                self._drop()
                return False

    def _drop(self):
        if self.client:
            self.client.close()
        self.client = None

    def _connect(self):
        client = MarionetteClient(port=self.port)
        try:
            client.connect()
        except Exception:
            client.close()
            raise
        self.client = client

    def _launch_firefox(self, url=None):
        binary = shutil.which("firefox")
        if not binary:
            return False
        command = [binary, "--marionette"] + ([url] if url else [])
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True

    def ensure(self, launch=False, url=None, wait=30.0):
        """Return (state, message); state in ready|launched|needs_restart|disabled|unavailable."""
        with self.lock:
            if not self.enabled():
                return "disabled", "Firefox control is turned off."
            if self.alive():
                return "ready", "ok"
            if self._port_open():
                try:
                    self._connect()
                    return "ready", "ok"
                except Exception as error:
                    return "unavailable", f"Could not connect to Firefox: {error}"
            if self.running_check():
                return "needs_restart", (
                    "Firefox is open but was not started with Voxy control. "
                    "Close Firefox completely, then ask me again and I will reopen it.")
            if not launch:
                return "unavailable", "Firefox is not running."
            if not self.launcher(url):
                return "unavailable", "Firefox is not installed."
            deadline = time.time() + wait
            while time.time() < deadline:
                if self._port_open():
                    time.sleep(0.5)
                    try:
                        self._connect()
                        return "launched", "Firefox started with Voxy control."
                    except Exception:
                        pass
                time.sleep(0.5)
            return "unavailable", "Firefox did not become ready in time."

    def _call(self, fn):
        """Run fn(client); reconnect once if the session was lost."""
        try:
            return fn(self.client)
        except (OSError, MarionetteError) as error:
            if isinstance(error, MarionetteError) and "closed the connection" not in str(error) \
                    and "Not connected" not in str(error):
                raise
            self._drop()
            state, _ = self.ensure()
            if state != "ready":
                raise MarionetteError("Lost the connection to Firefox.")
            return fn(self.client)

    # -- active tab ---------------------------------------------------------
    def _sync_tab(self):
        """Point the session at the tab the user is looking at."""
        try:
            handles = self.client.handles()
            if len(handles) <= 1:
                return
            for handle in handles:
                self.client.switch_to(handle, focus=False)
                if self.client.execute(JS_VISIBILITY) == "visible":
                    return
        except MarionetteError:
            pass

    def _prepare(self):
        self._sync_tab()

    # -- navigation ---------------------------------------------------------
    def navigate(self, url, launch=True):
        """Load ``url`` in the active tab.  Returns (state, message)."""
        with self.lock:
            state, message = self.ensure(launch=launch, url=url)
            if state == "launched":
                return "ok", f"Opened {url} in a new Firefox started with Voxy control."
            if state != "ready":
                return state, message
            try:
                def run(client):
                    self._prepare()
                    client.navigate(url)
                    return client.current_url()
                final = self._call(run)
            except (OSError, MarionetteError) as error:
                return "error", f"Firefox could not open {url}: {error}"
            if not final or final.startswith("about:neterror"):
                return "error", f"Firefox could not load {url}."
            return "ok", f"Opened {url} in the current Firefox tab."

    def history(self, direction):
        with self.lock:
            try:
                def run(client):
                    self._prepare()
                    before = client.current_url()
                    client.command("WebDriver:Back" if direction == "back" else "WebDriver:Forward")
                    deadline = time.time() + 3.0
                    while time.time() < deadline:
                        after = client.current_url()
                        if after != before:
                            return before, after
                        time.sleep(0.2)
                    return before, client.current_url()
                before, after = self._call(run)
            except (OSError, MarionetteError) as error:
                return False, f"Could not go {direction}: {error}"
            if before == after:
                return False, f"There is no {'earlier' if direction == 'back' else 'later'} page in this tab."
            return True, f"Went {direction} to {after}."

    def refresh(self):
        with self.lock:
            try:
                def run(client):
                    self._prepare()
                    client.command("WebDriver:Refresh")
                    return client.current_url()
                url = self._call(run)
            except (OSError, MarionetteError) as error:
                return False, f"Could not refresh: {error}"
            return True, f"Refreshed {url}."

    def scroll(self, direction="down", amount=4):
        direction = str(direction or "down").lower()
        up_words = ("up", "upward", "أعلى", "فوق", "لفوق")
        if direction in up_words:
            direction = "up"
        elif direction not in ("top", "bottom"):
            direction = "down"
        try:
            amount = max(1, min(int(amount if amount is not None else 4), 30))
        except (TypeError, ValueError):
            amount = 4
        factor = round(0.18 * amount, 3)               # 4 ~ 0.7 screen, 2 ~ 0.35, 10 ~ 1.8
        with self.lock:
            try:
                def run(client):
                    self._prepare()
                    return client.execute(JS_SCROLL, [direction, factor])
                before, after, maximum = self._call(run)
            except (OSError, MarionetteError, ValueError, TypeError) as error:
                return False, f"Could not scroll the page: {error}"
            if abs(float(after) - float(before)) < 1:
                where = {"up": "top", "top": "top", "down": "bottom", "bottom": "bottom"}[direction]
                return False, f"The page did not move; it is already at the {where}."
            label = {"top": "to the top", "bottom": "to the bottom",
                     "up": "up", "down": "down"}[direction]
            return True, f"Scrolled {label}."

    # -- reading the page ---------------------------------------------------
    def _extract(self, kind, limit=40):
        raw = self.client.execute(JS_EXTRACT, [kind, limit]) or []
        items = []
        for entry in raw:
            if isinstance(entry, dict) and entry.get("url") and entry.get("title"):
                items.append({"title": str(entry["title"]), "url": str(entry["url"])})
        return items

    def _wait_items(self, kind, timeout=8.0):
        deadline = time.time() + timeout
        items = []
        while True:
            items = self._extract(kind)
            if items or time.time() >= deadline:
                return items
            time.sleep(0.5)

    def _remember(self, kind, items):
        self.results = {"kind": kind, "items": items, "url": self.client.current_url()}

    # -- YouTube / results workflows -----------------------------------------
    def search_channel(self, query):
        query = str(query or "").strip()
        if not query:
            return False, "Tell me which channel to search for."
        url = "https://www.youtube.com/results?search_query=" + quote_plus(query) + CHANNEL_FILTER
        state, message = self.navigate(url)
        if state != "ok":
            return False, message
        with self.lock:
            try:
                items = self._call(lambda client: self._wait_items("channel"))
            except (OSError, MarionetteError) as error:
                return False, f"Could not read the results: {error}"
            if not items:
                return False, f"I opened the search for '{query}' but could not read any channels from the page."
            self._remember("channel", items)
        names = "; ".join(f"{i + 1}) {item['title']}" for i, item in enumerate(items[:3]))
        return True, f"Found {len(items)} channels for '{query}': {names}. Say which one to open."

    def select(self, selection=None, query=None, kind=None, new_tab=False, fallback_on_miss=False):
        """Open a visible result by position or by (part of) its title.

        Returns None when the page has nothing to choose from (caller falls
        back to the original behaviour).
        """
        with self.lock:
            state, message = self.ensure()
            if state != "ready":
                return None
            try:
                def read(client):
                    self._prepare()
                    chosen_kind = kind or default_kind(client.current_url())
                    return chosen_kind, self._wait_items(chosen_kind, timeout=6.0)
                kind, items = self._call(read)
            except (OSError, MarionetteError):
                return None
            if not items:
                return None

            position = parse_selection(selection)
            if position is None and query:
                outcome, found = match_title(items, query)
                if outcome == "none":
                    if fallback_on_miss:
                        return None
                    return False, f"I could not find a {kind} matching '{query}' on this page."
                if outcome == "ambiguous":
                    options = "; ".join(f"#{i + 1} {items[i]['title']}" for i in found)
                    return "clarification", f"More than one {kind} matches: {options}. Which number?"
                index = found
            elif position is not None:
                index = len(items) - 1 if position == -1 else position - 1
                if not 0 <= index < len(items):
                    return False, f"I only see {len(items)} {kind}{'s' if len(items) != 1 else ''} on this page."
            else:
                return False, "Tell me which one to open (for example the first, or its name)."

            item = items[index]
            self._remember(kind, items)
            try:
                def go(client):
                    if new_tab:
                        handle = self.client._value(client.command(
                            "WebDriver:NewWindow", {"type": "tab", "focus": True})).get("handle")
                        if handle:
                            client.switch_to(handle, focus=True)
                    before = client.current_url()
                    client.navigate(item["url"])
                    return before, client.current_url()
                before, after = self._call(go)
            except (OSError, MarionetteError, AttributeError) as error:
                return False, f"Could not open '{item['title']}': {error}"
            if not after or after == before and not new_tab:
                return False, f"The page did not change after opening '{item['title']}'."
            return True, f"Opened {kind} #{index + 1}: {item['title']}."

    def open_channel_tab(self, tab):
        key = voxy_calc.normalize(tab or "videos")
        suffix = _TABS.get(key)
        if suffix is None:
            return False, f"I do not know the channel section '{tab}'."
        with self.lock:
            state, message = self.ensure()
            if state != "ready":
                return False, message
            try:
                def current(client):
                    self._prepare()
                    return client.current_url()
                url = self._call(current)
            except (OSError, MarionetteError) as error:
                return False, f"Could not read the page: {error}"
            match = _CHANNEL_BASE.match(url)
            if not match:
                return False, "Open a channel first, then I can open its videos."
            target = match.group(1) + (f"/{suffix}" if suffix else "")
            state, message = self.navigate(target)
            if state != "ok":
                return False, message
            try:
                items = self._call(lambda client: self._wait_items("video", timeout=8.0)) if suffix == "videos" else []
            except (OSError, MarionetteError):
                items = []
            if items:
                self._remember("video", items)
                return True, f"Opened the channel's {key} ({len(items)} videos visible)."
            return True, f"Opened the channel's {key}."

    def current_url(self):
        """Return the active tab URL if connected, else ''."""
        with self.lock:
            if not self.alive():
                return ""
            try:
                return self.client.current_url()
            except Exception:
                return ""

    # -- browser tabs -------------------------------------------------------
    def list_tabs(self):
        """Return list of open tabs as [{index, handle, title, url, active}]."""
        with self.lock:
            state, _ = self.ensure()
            if state != "ready":
                return []
            try:
                def run(client):
                    handles = client.handles()
                    active_handle = None
                    try:
                        active_handle = self._value_of(client.command("WebDriver:GetWindowHandle"))
                    except Exception:
                        pass
                    tabs = []
                    for i, h in enumerate(handles):
                        client.switch_to(h, focus=False)
                        tabs.append({
                            "index": i + 1,
                            "handle": h,
                            "title": client.title(),
                            "url": client.current_url(),
                            "active": h == active_handle,
                        })
                    if active_handle and active_handle in handles:
                        client.switch_to(active_handle, focus=False)
                    return tabs
                return self._call(run)
            except (OSError, MarionetteError):
                return []

    @staticmethod
    def _value_of(result):
        if isinstance(result, dict) and "value" in result:
            return result["value"]
        return result

    def new_tab(self, url=None):
        """Open a new browser tab and optionally navigate to ``url``."""
        with self.lock:
            state, message = self.ensure(launch=True, url=url)
            if state == "launched":
                return True, f"Opened {url or 'Firefox'} in a new Firefox window."
            if state != "ready":
                return False, message
            try:
                def run(client):
                    res = self._value_of(client.command(
                        "WebDriver:NewWindow", {"type": "tab", "focus": True}
                    ))
                    handle = res.get("handle") if isinstance(res, dict) else None
                    if handle:
                        client.switch_to(handle, focus=True)
                    if url:
                        client.navigate(url)
                        return client.current_url()
                    return "about:newtab"
                final_url = self._call(run)
                if url:
                    return True, f"Opened {final_url} in a new tab."
                return True, "Opened a new browser tab."
            except (OSError, MarionetteError) as error:
                return False, f"Could not open a new tab: {error}"

    def close_tab(self, target=None):
        """Close the current tab (or the tab matching ``target``)."""
        with self.lock:
            state, message = self.ensure()
            if state != "ready":
                return False, message
            try:
                def run(client):
                    self._prepare()
                    handles = client.handles()
                    if not handles:
                        return False, "No browser tabs are open."
                    if target is not None:
                        idx = parse_selection(target)
                        if idx is not None:
                            pos = len(handles) - 1 if idx == -1 else idx - 1
                            if not 0 <= pos < len(handles):
                                return False, f"There are only {len(handles)} open tabs."
                            client.switch_to(handles[pos], focus=True)
                    client.command("WebDriver:CloseWindow")
                    remaining = client.handles()
                    if remaining:
                        client.switch_to(remaining[-1], focus=True)
                    return True, "Closed the browser tab."
                return self._call(run)
            except (OSError, MarionetteError) as error:
                return False, f"Could not close tab: {error}"

    def switch_tab(self, target=None, direction=None):
        """Switch browser tab by direction ('next'/'previous'), ordinal, or title/URL."""
        with self.lock:
            state, message = self.ensure()
            if state != "ready":
                return False, message
            try:
                def run(client):
                    self._prepare()
                    handles = client.handles()
                    if len(handles) <= 1:
                        return False, "Only one tab is open."
                    try:
                        current = self._value_of(client.command("WebDriver:GetWindowHandle"))
                        cur_idx = handles.index(current)
                    except Exception:
                        cur_idx = 0

                    chosen_idx = None
                    dir_norm = str(direction or "").lower()
                    if dir_norm in ("next", "forward", "التالي", "اللي بعده", "التاني"):
                        chosen_idx = (cur_idx + 1) % len(handles)
                    elif dir_norm in ("prev", "previous", "back", "السابق", "اللي قبله"):
                        chosen_idx = (cur_idx - 1) % len(handles)
                    elif target is not None:
                        pos = parse_selection(target)
                        if pos is not None:
                            idx = len(handles) - 1 if pos == -1 else pos - 1
                            if not 0 <= idx < len(handles):
                                return False, f"There are only {len(handles)} open tabs."
                            chosen_idx = idx
                        else:
                            q = _norm(str(target))
                            for i, h in enumerate(handles):
                                client.switch_to(h, focus=False)
                                hay = _norm(f"{client.title()} {client.current_url()}")
                                if q and q in hay:
                                    chosen_idx = i
                                    break
                            if chosen_idx is None:
                                client.switch_to(handles[cur_idx], focus=False)
                                return False, f"Could not find a tab matching '{target}'."
                    else:
                        chosen_idx = (cur_idx + 1) % len(handles)

                    client.switch_to(handles[chosen_idx], focus=True)
                    title = client.title() or client.current_url()
                    return True, f"Switched to tab {chosen_idx + 1}: {title}."
                return self._call(run)
            except (OSError, MarionetteError) as error:
                return False, f"Could not switch tabs: {error}"

    # -- DOM element click & type ------------------------------------------
    _DOM_SYNONYMS = {
        "comments": ["comments", "comment", "التعليقات", "تعليقات", "كومنتات"],
        "التعليقات": ["comments", "comment", "التعليقات", "تعليقات"],
        "تعليقات": ["comments", "comment", "تعليقات", "التعليقات"],
        "subscribe": ["subscribe", "اشتراك", "اشترك"],
        "اشتراك": ["subscribe", "اشتراك", "اشترك"],
        "like": ["like", "اعجاب", "أعجبني", "لايك"],
        "skip ad": ["skip", "skip ad", "skip ads", "تخطي", "تخطي الإعلان"],
        "تخطي الاعلان": ["skip", "skip ad", "تخطي"],
        "search": ["search", "بحث", "ابحث"],
        "بحث": ["search", "بحث"],
        "sign in": ["sign in", "log in", "login", "تسجيل الدخول"],
        "تسجيل الدخول": ["sign in", "log in", "login", "تسجيل الدخول"],
        "next": ["next", "التالي"],
        "التالي": ["next", "التالي"],
        "previous": ["previous", "back", "السابق"],
        "السابق": ["previous", "back", "السابق"],
    }

    def click_element(self, label, button="left", double=False):
        """Find and click a visible DOM element in the active Firefox tab.

        Returns None if no matching DOM element was found so callers can fall back to OCR/AT-SPI.
        """
        if not label:
            return None
        with self.lock:
            if not self.alive():
                return None
            norm = _norm(str(label))
            is_comments = any(k in norm for k in ("comment", "تعليق", "تعليقات", "كومنت"))
            is_search_field = any(k in norm for k in ("search field", "search box", "search bar", "خانه البحث", "مربع البحث", "شريط البحث"))
            try:
                def run(client):
                    self._prepare()
                    if is_comments:
                        res = client.execute(JS_CLICK_COMMENTS)
                        if isinstance(res, dict) and res.get("found"):
                            return True, "Opened the comments section."
                    if is_search_field:
                        res = client.execute(JS_TYPE_INTO, [["search", "بحث"], "", False])
                        if isinstance(res, dict) and res.get("found"):
                            return True, "Focused the search field in Firefox."

                    elements = client.execute(JS_LIST_INTERACTIVE) or []
                    if not elements:
                        return None

                    candidates = [norm]
                    for syn in self._DOM_SYNONYMS.get(norm, []):
                        candidates.append(_norm(syn))

                    best_idx = None
                    best_score = 0.0
                    for el in elements:
                        hay = _norm(f"{el.get('text', '')} {el.get('aria', '')} {el.get('title', '')}")
                        if not hay:
                            continue
                        for cand in candidates:
                            if not cand:
                                continue
                            if hay == cand:
                                score = 1.0
                            elif cand in hay:
                                score = 0.90
                            elif hay in cand and len(hay) >= 3:
                                score = 0.80
                            else:
                                continue
                            if score > best_score:
                                best_score = score
                                best_idx = el["idx"]

                    if best_idx is None:
                        return None
                    ok = client.execute(JS_CLICK_VOXY_IDX, [best_idx, button, bool(double)])
                    if ok:
                        return True, f"Clicked '{label}' in Firefox."
                    return None
                return self._call(run)
            except (OSError, MarionetteError):
                return None

    def type_into(self, label, text, submit=False):
        """Type ``text`` into a matching input field in the active Firefox tab."""
        with self.lock:
            if not self.alive():
                return None
            norm = _norm(str(label or ""))
            candidates = [norm] if norm else []
            for syn in self._DOM_SYNONYMS.get(norm, []):
                candidates.append(_norm(syn))
            candidates = [c for c in candidates if c]
            try:
                def run(client):
                    self._prepare()
                    res = client.execute(JS_TYPE_INTO, [candidates, str(text), bool(submit)])
                    if isinstance(res, dict) and res.get("found"):
                        return True, f"Typed '{text}' in Firefox."
                    return None
                return self._call(run)
            except (OSError, MarionetteError):
                return None


_controller = None


def get_controller():
    global _controller
    if _controller is None:
        _controller = FirefoxController()
    return _controller


# ----------------------------------------------------------------------
# Real-Firefox self test:  python3 voxy_firefox.py --selftest
# ----------------------------------------------------------------------
def _selftest():
    controller = get_controller()
    checks = []

    def check(name, ok, detail=""):
        checks.append(ok)
        print(("PASS  " if ok else "FAIL  ") + name + (f"  -> {detail}" if detail else ""))

    state, message = controller.ensure(launch=True, url="https://example.org")
    check("connect to Firefox (Marionette)", state in ("ready", "launched"), f"{state}: {message}")
    if state not in ("ready", "launched"):
        print("\nClose every Firefox window, then run this again.")
        return 1
    state, message = controller.navigate("https://example.org")
    check("navigate current tab", state == "ok", message)
    try:
        title = controller.client.title()
        check("read page title", "Example" in title, title)
    except Exception as error:
        check("read page title", False, str(error))
    state, message = controller.navigate("https://www.youtube.com")
    check("open YouTube in the same tab", state == "ok", message)
    ok, message = controller.search_channel("Python")
    check("YouTube channel search + read results", ok, message)
    ok, message = controller.scroll("down", 4)
    check("scroll down (verified)", ok, message)
    ok, message = controller.scroll("top")
    check("scroll to top (verified)", ok, message)
    result = controller.select(selection=1, kind="channel")
    check("open first channel", bool(result) and result[0] is True, str(result))
    ok, message = controller.open_channel_tab("videos")
    check("open channel Videos tab", ok, message)
    result = controller.select(selection=1, kind="video")
    check("open first video", bool(result) and result[0] is True, str(result))
    ok, message = controller.history("back")
    check("go back", ok, message)
    print(f"\n{sum(checks)}/{len(checks)} checks passed")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    print(__doc__)
