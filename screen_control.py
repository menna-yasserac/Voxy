"""
Voxy screen control:
- Capture screen using GNOME screenshot portal or fallback backends.
- Detect Arabic and English text using OCR.
- Find target text and calculate its screen coordinates.
- Move the mouse and click using pyautogui.
"""

import difflib
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
import uuid

try:
    import pyautogui
    pyautogui.FAILSAFE = False
    PYAUTOGUI_AVAILABLE = True
except Exception:
    pyautogui = None
    PYAUTOGUI_AVAILABLE = False


# =============================================================
# TEXT HELPERS
# =============================================================

_ARABIC_MARKS = re.compile(
    r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]"
)

_ARABIC_MAP = str.maketrans({
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ٱ": "ا",
    "ى": "ي",
    "ئ": "ي",
    "ؤ": "و",
    "ة": "ه",
})

UI_WORDS = {
    "button", "icon", "link", "tab", "option", "the", "a", "an",
    "زر", "الزر", "لينك", "الرابط", "رابط", "ايقونه", "الايقونه",
}

HERE_WORDS = {
    "here", "this", "that", "هنا", "ده", "دي", "هذا", "هذه"
}


def normalize_label(text):
    """Normalize Arabic and English text."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = _ARABIC_MARKS.sub("", text)
    text = text.translate(_ARABIC_MAP)
    text = text.casefold()
    text = text.replace("_", " ")
    text = re.sub(r"[^\w\s]", " ", text)

    return re.sub(r"\s+", " ", text).strip()


def strip_ui_words(label):
    """Remove unnecessary UI words from a label."""
    tokens = normalize_label(label).split()
    kept = [t for t in tokens if t not in UI_WORDS]

    return " ".join(kept) if kept else " ".join(tokens)


def is_here(label):
    return normalize_label(label) in {
        normalize_label(w) for w in HERE_WORDS
    }


_SYNONYMS_RAW = {
    "تسجيل الدخول": ["log in", "login", "sign in"],
    "تسجيل دخول": ["log in", "login", "sign in"],
    "دخول": ["log in", "sign in"],
    "الدخول": ["log in", "sign in"],
    "الاشتراك": ["sign up", "subscribe"],
    "اشتراك": ["sign up", "subscribe"],
    "انشاء حساب": ["sign up", "create account", "register"],
    "حساب جديد": ["sign up", "create account"],
    "تسجيل الخروج": ["log out", "sign out"],
    "بحث": ["search"],
    "ابحث": ["search"],
    "حفظ": ["save"],
    "الغاء": ["cancel"],
    "موافق": ["ok", "agree", "accept"],
    "قبول": ["accept"],
    "رفض": ["decline", "reject"],
    "تاكيد": ["confirm"],
    "التالي": ["next", "continue"],
    "السابق": ["back", "previous"],
    "رجوع": ["back"],
    "متابعه": ["continue"],
    "استمرار": ["continue"],
    "ارسال": ["send", "submit"],
    "حذف": ["delete", "remove"],
    "فتح": ["open"],
    "اغلاق": ["close"],
    "اعدادات": ["settings"],
    "الاعدادات": ["settings"],
    "الرئيسيه": ["home"],
    "تحميل": ["download"],
    "نعم": ["yes"],
    "لا": ["no"],
}


def _build_synonyms():
    forward = {}
    reverse = {}

    for arabic, english_list in _SYNONYMS_RAW.items():
        key = normalize_label(arabic)

        forward[key] = [
            normalize_label(e) for e in english_list
        ]

        for english in forward[key]:
            reverse.setdefault(english, []).append(key)

    return forward, reverse


_SYN_FORWARD, _SYN_REVERSE = _build_synonyms()

_OR_SPLIT = re.compile(r"\s+(?:او|or)\s+")


def _translate_part(part):
    return (
        _SYN_FORWARD.get(part)
        or _SYN_REVERSE.get(part)
        or []
    )


def weighted_candidates(label):
    """Return possible text matches with their penalties."""
    base = normalize_label(label)

    if not base:
        return []

    result = [(base, 0.0)]

    def add(text, penalty):
        text = normalize_label(text)

        if text and text not in [t for t, _ in result]:
            result.append((text, penalty))

    parts = _OR_SPLIT.split(base)

    if len(parts) > 1:
        translated = [_translate_part(p) for p in parts]

        if all(translated):
            for i in range(max(len(t) for t in translated)):
                add(
                    " or ".join(
                        t[min(i, len(t) - 1)]
                        for t in translated
                    ),
                    0.005
                )

        for part in parts:
            for translation in _translate_part(part):
                add(translation, 0.03)

        for part in parts:
            add(part, 0.03)

    for translation in _translate_part(base):
        add(translation, 0.005)

    return result


def candidate_labels(label):
    return [
        text for text, _ in weighted_candidates(label)
    ]


# =============================================================
# DANGEROUS ACTION DETECTION
# =============================================================

_DANGEROUS_WORDS = {
    "delete", "remove", "erase", "format", "uninstall", "wipe",
    "send", "pay", "purchase", "buy", "checkout", "submit", "reset",
    "حذف", "مسح", "امسح", "ازاله", "إزالة", "ارسال", "إرسال",
    "دفع", "شراء", "اشتري", "تهيئة", "افراغ", "إفراغ",
}

_DANGEROUS_PHRASES = {
    "sign out", "log out", "logout", "place order", "empty trash",
    "تسجيل الخروج", "تاكيد الدفع", "تأكيد الدفع",
}

_DANGEROUS_WORDS_N = {
    normalize_label(w) for w in _DANGEROUS_WORDS
}

_DANGEROUS_PHRASES_N = {
    normalize_label(p) for p in _DANGEROUS_PHRASES
}


def is_dangerous(label):
    normalized = normalize_label(label)
    tokens = set(normalized.split())

    if tokens & _DANGEROUS_WORDS_N:
        return True

    return any(
        phrase in normalized
        for phrase in _DANGEROUS_PHRASES_N
    )


# =============================================================
# SESSION / SUBPROCESS HELPERS
# =============================================================

def session_type():
    """Return wayland, x11 or unknown."""
    kind = (
        os.environ.get("XDG_SESSION_TYPE") or ""
    ).lower()

    if kind in ("wayland", "x11"):
        return kind

    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"

    if os.environ.get("DISPLAY"):
        return "x11"

    return "unknown"


def _run(args, timeout=10):
    """Run a subprocess safely."""
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout
        )

    except (OSError, subprocess.TimeoutExpired):
        return None


class ScreenError(Exception):
    """Raised with a message safe to show to the user."""


# =============================================================
# INPUT CONTROL - WAYLAND (ydotool / wtype) & X11 (xdotool / pyautogui)
# =============================================================

try:
    from wayland_portal_input import get_portal_input
except Exception:
    get_portal_input = None

_YDOTOOL_PROC = None

# Linux input-event-codes.h keycodes for ydotool key
_KEYCODE_MAP = {
    "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "-": 12, "minus": 12, "=": 13, "equal": 13, "backspace": 14, "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "[": 26, "]": 27, "enter": 28, "return": 28,
    "ctrl": 29, "control": 29, "leftctrl": 29, "lctrl": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    ";": 39, "'": 40, "`": 41,
    "shift": 42, "leftshift": 42, "lshift": 42, "\\": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    ",": 51, ".": 52, "/": 53, "rightshift": 54,
    "alt": 56, "leftalt": 56, "lalt": 56, "space": 57, " ": 57, "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "rightctrl": 97, "rightalt": 100,
    "home": 102, "up": 103, "pageup": 104, "page_up": 104, "prior": 104,
    "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "page_down": 109, "next": 109,
    "insert": 110, "delete": 111, "del": 111,
    "super": 125, "meta": 125, "win": 125, "leftmeta": 125,
}

_XDOTOOL_KEY_MAP = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "space": "space", "tab": "Tab", "backspace": "BackSpace", "delete": "Delete",
    "del": "Delete", "home": "Home", "end": "End",
    "pageup": "Page_Up", "page_up": "Page_Up", "pagedown": "Page_Down", "page_down": "Page_Down",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift",
    "super": "super", "meta": "super", "win": "super",
}


def _ydotool_socket_path():
    """Return an existing ydotoold socket path, or None."""
    candidates = []
    env_sock = os.environ.get("YDOTOOL_SOCKET")
    if env_sock:
        candidates.append(env_sock)
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_rt:
        candidates.append(os.path.join(xdg_rt, ".ydotool_socket"))
    candidates.append("/tmp/.ydotool_socket")
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _ensure_ydotoold():
    """Ensure ydotoold is running and return (ok, socket_path_or_error)."""
    global _YDOTOOL_PROC
    if not shutil.which("ydotool"):
        return False, "ydotool is not installed."
    sock = _ydotool_socket_path()
    if sock:
        os.environ["YDOTOOL_SOCKET"] = sock
        return True, sock
    if not shutil.which("ydotoold"):
        return False, "ydotoold is not installed and no socket was found."
    if not os.access("/dev/uinput", os.W_OK):
        return False, (
            "ydotoold is not running and /dev/uinput is not writable. "
            "Start ydotoold or grant uinput access."
        )
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR")
    target_sock = os.path.join(xdg_rt, ".ydotool_socket") if xdg_rt else "/tmp/.ydotool_socket"
    try:
        _YDOTOOL_PROC = subprocess.Popen(
            ["ydotoold", "-p", target_sock, "-P", "0660"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if os.path.exists(target_sock):
                os.environ["YDOTOOL_SOCKET"] = target_sock
                return True, target_sock
            time.sleep(0.08)
    except OSError as error:
        return False, f"Could not start ydotoold: {error}"
    return False, "ydotoold did not create its socket in time."


def _run_ydotool(args, input_text=None, timeout=10):
    """Run a ydotool subcommand with ydotoold ensured."""
    ok, sock_or_err = _ensure_ydotoold()
    if not ok:
        return False, sock_or_err
    env = os.environ.copy()
    env["YDOTOOL_SOCKET"] = sock_or_err
    try:
        res = subprocess.run(
            ["ydotool"] + list(args),
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return False, err or f"ydotool {args[0]} failed (exit {res.returncode})."
        return True, "ok"
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"ydotool error: {error}"


def _prefer_wayland_input():
    return session_type() == "wayland" or not os.environ.get("DISPLAY")


def _normalize_btn(button):
    btn = str(button or "left").lower()
    if btn in ("left", "right", "middle"):
        return btn
    return None


def move_mouse(x, y):
    """Move the mouse to absolute screen coordinates (Wayland ydotool / X11 xdotool / pyautogui)."""
    try:
        px = int(round(float(x)))
        py = int(round(float(y)))
    except (TypeError, ValueError):
        return False, "Invalid mouse coordinates."

    if px < 0 or py < 0:
        return False, "Mouse coordinates cannot be negative."

    errors = []
    if _prefer_wayland_input() and get_portal_input is not None:
        portal = get_portal_input()
        if portal.available():
            ok_p, msg_p = portal.move_absolute(px, py)
            if ok_p:
                return True, msg_p
            errors.append(msg_p)

    if _prefer_wayland_input() or shutil.which("ydotool"):
        ok, msg = _run_ydotool(["mousemove", "--absolute", "-x", str(px), "-y", str(py)])
        if ok:
            return True, f"Mouse moved to ({px}, {py}) via ydotool."
        errors.append(msg)

    if session_type() != "wayland" and shutil.which("xdotool"):
        res = _run(["xdotool", "mousemove", "--sync", str(px), str(py)], timeout=5)
        if res and res.returncode == 0:
            return True, f"Mouse moved to ({px}, {py}) via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pyautogui.moveTo(px, py, duration=0.15)
            return True, f"Mouse moved to ({px}, {py}) via pyautogui."
        except Exception as error:
            errors.append(f"pyautogui move failed: {error}")

    return False, errors[0] if errors else "No mouse backend is available."


def move_mouse_relative(dx, dy):
    """Move the mouse by relative pixel offsets (dx, dy)."""
    try:
        rx = int(round(float(dx)))
        ry = int(round(float(dy)))
    except (TypeError, ValueError):
        return False, "Invalid relative mouse offsets."

    errors = []
    if _prefer_wayland_input() and get_portal_input is not None:
        portal = get_portal_input()
        if portal.available():
            ok_p, msg_p = portal.move_relative(rx, ry)
            if ok_p:
                return True, msg_p
            errors.append(msg_p)

    if _prefer_wayland_input() or shutil.which("ydotool"):
        ok, msg = _run_ydotool(["mousemove", "-x", str(rx), "-y", str(ry)])
        if ok:
            return True, f"Mouse moved by ({rx}, {ry}) via ydotool."
        errors.append(msg)

    if session_type() != "wayland" and shutil.which("xdotool"):
        res = _run(["xdotool", "mousemove_relative", "--", str(rx), str(ry)], timeout=5)
        if res and res.returncode == 0:
            return True, f"Mouse moved by ({rx}, {ry}) via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pyautogui.moveRel(rx, ry, duration=0.15)
            return True, f"Mouse moved by ({rx}, {ry}) via pyautogui."
        except Exception as error:
            errors.append(f"pyautogui moveRel failed: {error}")

    return False, errors[0] if errors else "No mouse backend is available."


def click_xy(x, y, button="left", double=False):
    """Move the mouse to coordinates (x, y) and click."""
    btn = _normalize_btn(button)
    if not btn:
        return False, f"Unsupported mouse button: {button}"

    try:
        px = int(round(float(x)))
        py = int(round(float(y)))
    except (TypeError, ValueError):
        return False, "Invalid mouse coordinates."

    if px < 0 or py < 0:
        return False, "Mouse coordinates cannot be negative."

    errors = []
    if _prefer_wayland_input() and get_portal_input is not None:
        portal = get_portal_input()
        if portal.available():
            ok_mv, msg_mv = portal.move_absolute(px, py)
            if ok_mv:
                time.sleep(0.05)
                ok_ck, msg_ck = portal.click(button=btn, double=double)
                if ok_ck:
                    return True, f"Clicked at ({px}, {py}) via Wayland portal."
                errors.append(msg_ck)
            else:
                errors.append(msg_mv)

    if _prefer_wayland_input() or shutil.which("ydotool"):
        ok_mv, msg_mv = _run_ydotool(["mousemove", "--absolute", "-x", str(px), "-y", str(py)])
        if ok_mv:
            time.sleep(0.05)
            code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}[btn]
            args = ["click"]
            if double:
                args.extend(["-r", "2"])
            args.append(code)
            ok_ck, msg_ck = _run_ydotool(args)
            if ok_ck:
                return True, f"Clicked at ({px}, {py}) via ydotool."
            errors.append(msg_ck)
        else:
            errors.append(msg_mv)

    if session_type() != "wayland" and shutil.which("xdotool"):
        xbtn = {"left": "1", "middle": "2", "right": "3"}[btn]
        cmd = ["xdotool", "mousemove", "--sync", str(px), str(py), "click"]
        if double:
            cmd.extend(["--repeat", "2", "--delay", "80"])
        cmd.append(xbtn)
        res = _run(cmd, timeout=5)
        if res and res.returncode == 0:
            return True, f"Clicked at ({px}, {py}) via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pyautogui.moveTo(px, py, duration=0.15)
            time.sleep(0.05)
            clicks = 2 if double else 1
            pyautogui.click(x=px, y=py, clicks=clicks, interval=0.08, button=btn)
            return True, f"Clicked at ({px}, {py}) via pyautogui."
        except Exception as error:
            errors.append(f"pyautogui click failed: {error}")

    return False, errors[0] if errors else "No click backend is available."


def click_here(button="left", double=False):
    """Click at the current mouse position."""
    btn = _normalize_btn(button)
    if not btn:
        return False, f"Unsupported mouse button: {button}"

    errors = []
    if _prefer_wayland_input() and get_portal_input is not None:
        portal = get_portal_input()
        if portal.available():
            ok_p, msg_p = portal.click(button=btn, double=double)
            if ok_p:
                return True, msg_p
            errors.append(msg_p)

    if _prefer_wayland_input() or shutil.which("ydotool"):
        code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}[btn]
        args = ["click"]
        if double:
            args.extend(["-r", "2"])
        args.append(code)
        ok, msg = _run_ydotool(args)
        if ok:
            return True, "Clicked at current cursor position via ydotool."
        errors.append(msg)

    if session_type() != "wayland" and shutil.which("xdotool"):
        xbtn = {"left": "1", "middle": "2", "right": "3"}[btn]
        cmd = ["xdotool", "click"]
        if double:
            cmd.extend(["--repeat", "2", "--delay", "80"])
        cmd.append(xbtn)
        res = _run(cmd, timeout=5)
        if res and res.returncode == 0:
            return True, "Clicked at current cursor position via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pos = pyautogui.position()
            clicks = 2 if double else 1
            pyautogui.click(x=pos.x, y=pos.y, clicks=clicks, interval=0.08, button=btn)
            return True, f"Clicked at ({pos.x}, {pos.y}) via pyautogui."
        except Exception as error:
            errors.append(f"pyautogui click_here failed: {error}")

    return False, errors[0] if errors else "No click backend is available."


def press_key(key):
    """Press a single key (e.g. 'enter', 'escape', 'home', 'end')."""
    return hotkey(key)


def hotkey(*keys):
    """Press a key combination (e.g. hotkey('ctrl', 'c') or hotkey('alt', 'left'))."""
    cleaned = [str(k).strip().lower() for k in keys if str(k or "").strip()]
    if not cleaned:
        return False, "No key specified."

    errors = []
    if _prefer_wayland_input() and get_portal_input is not None:
        portal = get_portal_input()
        if portal.available():
            codes = [_KEYCODE_MAP.get(k) for k in cleaned]
            if all(c is not None for c in codes):
                ok_p, msg_p = portal.keycodes(codes)
                if ok_p:
                    return True, msg_p
                errors.append(msg_p)

    if _prefer_wayland_input() or shutil.which("ydotool"):
        codes = [_KEYCODE_MAP.get(k) for k in cleaned]
        if all(c is not None for c in codes):
            seq = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
            ok, msg = _run_ydotool(["key"] + seq)
            if ok:
                return True, f"Sent key combination {'+'.join(cleaned)} via ydotool."
            errors.append(msg)
        else:
            missing = [k for k, c in zip(cleaned, codes) if c is None]
            errors.append(f"Unmapped ydotool key(s): {', '.join(missing)}")

    if session_type() != "wayland" and shutil.which("xdotool"):
        mapped = [_XDOTOOL_KEY_MAP.get(k, k) for k in cleaned]
        res = _run(["xdotool", "key", "+".join(mapped)], timeout=5)
        if res and res.returncode == 0:
            return True, f"Sent key combination {'+'.join(cleaned)} via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            if len(cleaned) == 1:
                pyautogui.press(cleaned[0])
            else:
                pyautogui.hotkey(*cleaned)
            return True, f"Sent key combination {'+'.join(cleaned)} via pyautogui."
        except Exception as error:
            errors.append(f"pyautogui key failed: {error}")

    return False, errors[0] if errors else "No keyboard backend is available."


def scroll_screen(direction="down", amount=4):
    """Scroll up, down, top, or bottom using Wayland/X11 backends."""
    try:
        amt = max(1, min(30, int(amount if amount is not None else 4)))
    except (TypeError, ValueError):
        amt = 4

    d = str(direction or "down").lower()
    if d in ("top", "أول", "اول"):
        ok, msg = press_key("home")
        return (True, "Scrolled to the top.") if ok else (False, msg)
    if d in ("bottom", "آخر", "اخر"):
        ok, msg = press_key("end")
        return (True, "Scrolled to the bottom.") if ok else (False, msg)

    is_up = d in ("up", "upward", "أعلى", "فوق", "لفوق")
    delta = amt if is_up else -amt

    errors = []
    if _prefer_wayland_input() and get_portal_input is not None:
        portal = get_portal_input()
        if portal.available():
            ok_p, msg_p = portal.scroll(direction="up" if is_up else "down", amount=amt)
            if ok_p:
                return True, msg_p
            errors.append(msg_p)

    if _prefer_wayland_input() or shutil.which("ydotool"):
        ok, msg = _run_ydotool(["mousemove", "--wheel", "-x", "0", "-y", str(delta)])
        if ok:
            return True, "Scrolled up." if is_up else "Scrolled down."
        errors.append(msg)

    if session_type() != "wayland" and shutil.which("xdotool"):
        btn = "4" if is_up else "5"
        res = _run(["xdotool", "click", "--repeat", str(amt * 2), btn], timeout=5)
        if res and res.returncode == 0:
            return True, "Scrolled up." if is_up else "Scrolled down."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pyautogui.scroll(amt * 3 if is_up else -(amt * 3))
            return True, "Scrolled up." if is_up else "Scrolled down."
        except Exception as error:
            errors.append(f"pyautogui scroll failed: {error}")

    return False, errors[0] if errors else "No scroll backend is available."


def drag_xy(x1, y1, x2, y2, button="left"):
    """Drag from (x1, y1) to (x2, y2)."""
    btn = _normalize_btn(button)
    if not btn:
        return False, f"Unsupported mouse button: {button}"
    try:
        sx, sy = int(round(float(x1))), int(round(float(y1)))
        ex, ey = int(round(float(x2))), int(round(float(y2)))
    except (TypeError, ValueError):
        return False, "Invalid drag coordinates."

    if _prefer_wayland_input() or shutil.which("ydotool"):
        down_code = {"left": "0x40", "right": "0x41", "middle": "0x42"}[btn]
        up_code = {"left": "0x80", "right": "0x81", "middle": "0x82"}[btn]
        ok1, msg1 = _run_ydotool(["mousemove", "--absolute", "-x", str(sx), "-y", str(sy)])
        if ok1:
            _run_ydotool(["click", down_code])
            time.sleep(0.08)
            _run_ydotool(["mousemove", "--absolute", "-x", str(ex), "-y", str(ey)])
            time.sleep(0.08)
            ok2, msg2 = _run_ydotool(["click", up_code])
            if ok2:
                return True, f"Dragged from ({sx}, {sy}) to ({ex}, {ey}) via ydotool."
            return False, msg2

    if session_type() != "wayland" and shutil.which("xdotool"):
        xbtn = {"left": "1", "middle": "2", "right": "3"}[btn]
        res = _run([
            "xdotool", "mousemove", "--sync", str(sx), str(sy),
            "mousedown", xbtn, "mousemove", "--sync", str(ex), str(ey), "mouseup", xbtn
        ], timeout=5)
        if res and res.returncode == 0:
            return True, f"Dragged from ({sx}, {sy}) to ({ex}, {ey}) via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pyautogui.moveTo(sx, sy, duration=0.15)
            pyautogui.dragTo(ex, ey, duration=0.35, button=btn)
            return True, f"Dragged from ({sx}, {sy}) to ({ex}, {ey}) via pyautogui."
        except Exception as error:
            return False, f"pyautogui drag failed: {error}"

    return False, "No drag backend is available."


def _set_clipboard(text):
    """Copy text to clipboard via wl-copy (Wayland) or xclip."""
    if session_type() == "wayland" and shutil.which("wl-copy"):
        try:
            proc = subprocess.run(["wl-copy"], input=text, text=True, capture_output=True, timeout=5)
            if proc.returncode == 0:
                return True
        except Exception:
            pass
    if shutil.which("xclip"):
        try:
            proc = subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text, text=True, capture_output=True, timeout=5
            )
            if proc.returncode == 0:
                return True
        except Exception:
            pass
    return False


def type_text_desktop(text):
    """Type ASCII or Unicode/Arabic text into the currently focused window."""
    text_str = str(text or "")
    if not text_str:
        return False, "No text provided."

    has_non_ascii = any(ord(ch) > 127 for ch in text_str)
    if has_non_ascii:
        if _set_clipboard(text_str):
            ok, msg = hotkey("ctrl", "v")
            if ok:
                return True, "Text pasted via clipboard."
        if shutil.which("wtype") and session_type() == "wayland":
            res = _run(["wtype", "--", text_str], timeout=15)
            if res and res.returncode == 0:
                return True, "Text typed via wtype."
        return False, "Typing non-ASCII text requires wl-copy/xclip or wtype."

    errors = []
    if _prefer_wayland_input() or shutil.which("ydotool"):
        ok, msg = _run_ydotool(["type", "-f", "-"], input_text=text_str, timeout=15)
        if ok:
            return True, "Text typed via ydotool."
        errors.append(msg)

    if shutil.which("wtype") and session_type() == "wayland":
        res = _run(["wtype", "--", text_str], timeout=15)
        if res and res.returncode == 0:
            return True, "Text typed via wtype."

    if session_type() != "wayland" and shutil.which("xdotool"):
        res = _run(["xdotool", "type", "--delay", "15", "--", text_str], timeout=15)
        if res and res.returncode == 0:
            return True, "Text typed via xdotool."

    if PYAUTOGUI_AVAILABLE and session_type() != "wayland":
        try:
            pyautogui.write(text_str, interval=0.02)
            return True, "Text typed via pyautogui."
        except Exception as error:
            errors.append(f"pyautogui write failed: {error}")

    return False, errors[0] if errors else "No typing backend is available."


# =============================================================
# SCREENSHOT - GNOME PORTAL ON WAYLAND
# =============================================================

def _capture_wayland_portal(Image):
    """Capture the screen using GNOME's screenshot portal."""

    try:
        from gi.repository import Gio, GLib

    except ImportError:
        raise ScreenError(
            "Gio is unavailable. Voxy needs PyGObject "
            "to use the GNOME screenshot portal."
        )

    bus_name = "org.freedesktop.portal.Desktop"
    portal_path = "/org/freedesktop/portal/desktop"

    token = "voxy_" + uuid.uuid4().hex

    try:
        bus = Gio.bus_get_sync(
            Gio.BusType.SESSION,
            None
        )

    except Exception as error:
        raise ScreenError(
            f"Could not connect to the session bus: {error}"
        )

    sender = bus.get_unique_name()
    sender = sender.replace(":", "").replace(".", "_")

    request_path = (
        f"{portal_path}/request/{sender}/{token}"
    )

    loop = GLib.MainLoop()
    response_data = {}

    def on_response(
        connection,
        sender_name,
        object_path,
        interface_name,
        signal_name,
        parameters,
        data
    ):
        response, results = parameters.unpack()

        response_data["response"] = response
        response_data["results"] = results

        loop.quit()

    subscription = bus.signal_subscribe(
        bus_name,
        "org.freedesktop.portal.Request",
        "Response",
        request_path,
        None,
        Gio.DBusSignalFlags.NONE,
        on_response,
        None
    )

    timeout_state = {"expired": False}
    timeout_id = None

    def on_timeout():
        timeout_state["expired"] = True
        loop.quit()

        return False

    try:
        options = {
            "handle_token": GLib.Variant("s", token)
        }

        bus.call_sync(
            bus_name,
            portal_path,
            "org.freedesktop.portal.Screenshot",
            "Screenshot",
            GLib.Variant(
                "(sa{sv})",
                ("", options)
            ),
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE,
            10000,
            None
        )

        timeout_id = GLib.timeout_add_seconds(
            60,
            on_timeout
        )

        loop.run()

        if timeout_state["expired"]:
            raise ScreenError(
                "Screenshot request timed out. "
                "Please respond to the permission dialog."
            )

        response = response_data.get("response")
        results = response_data.get("results", {})

        if response != 0:
            raise ScreenError(
                f"Screenshot was not completed "
                f"(response: {response})."
            )

        uri = results.get("uri")

        if not uri:
            raise ScreenError(
                "Screenshot portal returned no image URI."
            )

        screenshot_file = Gio.File.new_for_uri(uri)
        path = screenshot_file.get_path()

        if not path or not os.path.isfile(path):
            raise ScreenError(
                "Screenshot file could not be accessed."
            )

        image = Image.open(path).convert("RGB")
        image.load()

        return image, "GNOME Portal"

    except ScreenError:
        raise

    except Exception as error:
        raise ScreenError(
            f"GNOME Portal screenshot failed: {error}"
        )

    finally:
        if timeout_id is not None and not timeout_state["expired"]:
            try:
                GLib.source_remove(timeout_id)

            except Exception:
                pass

        bus.signal_unsubscribe(subscription)


def _capture_backends(session):
    """Screenshot backends used outside the Wayland portal path."""

    return [
        ("scrot", lambda p: ["scrot", "-o", p]),
        ("maim", lambda p: ["maim", p]),
        ("import", lambda p: ["import", "-window", "root", p]),
        ("gnome-screenshot", lambda p: ["gnome-screenshot", "-f", p]),
    ]


def capture_screen():
    """Return (PIL image, backend name)."""

    try:
        from PIL import Image

    except ImportError:
        raise ScreenError(
            "Pillow is not installed. Run: pip install pillow"
        )

    session = session_type()

    if session == "wayland":
        return _capture_wayland_portal(Image)

    tried = []

    for name, build in _capture_backends(session):

        if not shutil.which(name):
            continue

        fd, path = tempfile.mkstemp(
            suffix=".png",
            prefix="voxy_screen_"
        )

        os.close(fd)

        try:
            result = _run(
                build(path),
                timeout=15
            )

            if (
                result
                and result.returncode == 0
                and os.path.getsize(path) > 0
            ):
                image = Image.open(path).convert("RGB")
                image.load()

                return image, name

            tried.append(name)

        except Exception:
            tried.append(name)

        finally:
            try:
                os.remove(path)

            except OSError:
                pass

    try:
        from PIL import ImageGrab

        image = ImageGrab.grab().convert("RGB")

        return image, "PIL.ImageGrab"

    except Exception:
        pass

    failed = (
        f" (failed: {', '.join(tried)})"
        if tried else ""
    )

    raise ScreenError(
        f"Could not take a screenshot{failed}. "
        "Check your screenshot backend."
    )


# =============================================================
# OCR - ARABIC & ENGLISH
# =============================================================

_LANG_CACHE = {}

_DEBUG = bool(
    os.environ.get("VOXY_SCREEN_DEBUG")
)


def default_ocr_languages():
    """Prefer English and Arabic OCR together."""

    if "langs" in _LANG_CACHE:
        return _LANG_CACHE["langs"]

    langs = "eng+ara"
    available = set()

    try:
        import pytesseract
        available = set(pytesseract.get_languages(config=""))
    except Exception:
        if shutil.which("tesseract"):
            res = _run(["tesseract", "--list-langs"], timeout=5)
            if res and res.returncode == 0:
                available = {
                    line.strip()
                    for line in (res.stdout or "").splitlines()[1:]
                    if line.strip()
                }

    if available:
        if "ara" in available and "eng" in available:
            langs = "eng+ara"
        elif "ara" in available:
            langs = "ara"
        elif "eng" in available:
            langs = "eng"

    _LANG_CACHE["langs"] = langs
    return langs


def _ocr_tsv_cli(work_image, langs, psm):
    """Run tesseract CLI directly and return a pytesseract-compatible dict."""
    if not shutil.which("tesseract"):
        raise ScreenError(
            "Tesseract is not installed. "
            "Run: sudo apt install tesseract-ocr tesseract-ocr-ara"
        )
    fd, img_path = tempfile.mkstemp(suffix=".png", prefix="voxy_ocr_")
    os.close(fd)
    try:
        work_image.save(img_path, format="PNG")
        res = _run(
            ["tesseract", img_path, "stdout", "--psm", str(psm), "--oem", "1", "-l", langs, "tsv"],
            timeout=25,
        )
        if not res or res.returncode != 0:
            err = (res.stderr if res else "") or "tesseract CLI failed"
            raise ScreenError(f"OCR failed: {err.strip()}")
        lines = (res.stdout or "").splitlines()
        if not lines:
            return {"text": [], "conf": [], "left": [], "top": [], "width": [], "height": []}
        header = lines[0].split("\t")
        idx = {col: i for i, col in enumerate(header)}
        out = {"text": [], "conf": [], "left": [], "top": [], "width": [], "height": []}
        for row in lines[1:]:
            cols = row.split("\t")
            if len(cols) <= max(idx.get("text", 11), idx.get("conf", 10)):
                continue
            out["text"].append(cols[idx["text"]])
            out["conf"].append(cols[idx["conf"]])
            out["left"].append(int(cols[idx["left"]] or 0))
            out["top"].append(int(cols[idx["top"]] or 0))
            out["width"].append(int(cols[idx["width"]] or 0))
            out["height"].append(int(cols[idx["height"]] or 0))
        return out
    finally:
        try:
            os.remove(img_path)
        except OSError:
            pass


def ocr_words(
    image,
    langs,
    psm=11,
    mult=1.0,
    min_conf=30
):
    """Read Arabic and English words from the image."""
    from PIL import Image

    width = image.width

    base = (
        1.5 if width <= 1920
        else (1.25 if width <= 2560 else 1.0)
    )

    factor = base * mult

    work = image

    if factor != 1.0:
        work = image.resize(
            (
                int(image.width * factor),
                int(image.height * factor)
            ),
            Image.BILINEAR
        )

    data = None
    try:
        import pytesseract
        from pytesseract import Output
        try:
            data = pytesseract.image_to_data(
                work,
                lang=langs,
                config=f"--psm {psm} --oem 1",
                output_type=Output.DICT
            )
        except pytesseract.TesseractNotFoundError:
            raise ScreenError(
                "Tesseract is not installed. "
                "Run: sudo apt install tesseract-ocr tesseract-ocr-ara"
            )
        except pytesseract.TesseractError as error:
            raise ScreenError(f"OCR failed: {error}")
    except ImportError:
        data = _ocr_tsv_cli(work, langs, psm)

    words = []

    for i, text in enumerate(data["text"]):

        text = (text or "").strip()

        try:
            conf = float(data["conf"][i])

        except (TypeError, ValueError):
            conf = -1

        if not text or conf < min_conf:
            continue

        words.append({
            "text": text,
            "left": data["left"][i] / factor,
            "top": data["top"][i] / factor,
            "width": data["width"][i] / factor,
            "height": data["height"][i] / factor,
        })

    return words


def group_lines(words):
    """Group words that appear on the same row."""

    rows = []

    for word in sorted(
        words,
        key=lambda w: w["top"] + w["height"] / 2
    ):
        cy = word["top"] + word["height"] / 2

        for row in rows:

            row_cy = sum(
                w["top"] + w["height"] / 2
                for w in row
            ) / len(row)

            row_h = sum(
                w["height"] for w in row
            ) / len(row)

            if abs(cy - row_cy) <= (
                0.5 * max(word["height"], row_h, 1)
            ):
                row.append(word)
                break

        else:
            rows.append([word])

    lines = []

    for row in rows:

        row.sort(
            key=lambda w: w["left"]
        )

        current = [row[0]]

        for word in row[1:]:

            prev = current[-1]

            gap = (
                word["left"]
                - (prev["left"] + prev["width"])
            )

            height = max(
                word["height"],
                prev["height"],
                1
            )

            if gap <= 1.8 * height:
                current.append(word)

            else:
                lines.append(current)
                current = [word]

        lines.append(current)

    return lines


def _box(words):
    left = min(w["left"] for w in words)
    top = min(w["top"] for w in words)

    right = max(
        w["left"] + w["width"]
        for w in words
    )

    bottom = max(
        w["top"] + w["height"]
        for w in words
    )

    return left, top, right, bottom


def _threshold(target):
    size = len(target.replace(" ", ""))

    if size <= 3:
        return 1.0

    if size <= 5:
        return 0.9

    return 0.85


def match_label(words, label):
    """Find matching text and calculate its center coordinates."""

    target = normalize_label(label)

    if not target:
        return []

    n_tokens = len(target.split())
    limit = _threshold(target)

    has_arabic = bool(
        re.search(r"[\u0600-\u06FF]", target)
    )

    found = []

    for line in group_lines(words):

        normalized = [
            normalize_label(w["text"])
            for w in line
        ]

        usable = [
            i for i, text in enumerate(normalized)
            if text
        ]

        if not usable:
            continue

        line_words = [
            line[i] for i in usable
        ]

        line_text = [
            normalized[i] for i in usable
        ]

        count = len(line_words)

        for size in range(
            max(1, n_tokens - 1),
            n_tokens + 2
        ):

            for start in range(
                0,
                count - size + 1
            ):

                window_text = line_text[
                    start:start + size
                ]

                candidates = [
                    " ".join(window_text)
                ]

                if has_arabic:
                    candidates.append(
                        " ".join(reversed(window_text))
                    )

                ratio = 0.0

                for candidate in candidates:

                    ratio = max(
                        ratio,

                        difflib.SequenceMatcher(
                            None,
                            candidate,
                            target
                        ).ratio(),

                        difflib.SequenceMatcher(
                            None,
                            candidate.replace(" ", ""),
                            target.replace(" ", "")
                        ).ratio()
                    )

                if ratio < limit:
                    continue

                if (
                    size < count
                    and count > n_tokens + 4
                ):
                    continue

                score = ratio

                if size == count:
                    score += 0.02

                if size == n_tokens:
                    score += 0.005

                left, top, right, bottom = _box(
                    line_words[start:start + size]
                )

                found.append({
                    "whole_line": size == count,

                    "line_text": " ".join(
                        w["text"] for w in line_words
                    ),

                    "score": score,

                    "text": " ".join(
                        w["text"]
                        for w in line_words[start:start + size]
                    ),

                    "box": (
                        left,
                        top,
                        right,
                        bottom
                    ),

                    "x": (left + right) / 2,
                    "y": (top + bottom) / 2,
                })

    return dedupe_matches(found)


def dedupe_matches(found):
    """Remove overlapping duplicate matches."""

    found = sorted(
        found,
        key=lambda m: -m["score"]
    )

    unique = []

    for match in found:

        too_close = any(
            abs(match["x"] - kept["x"]) <
            0.6 * (
                kept["box"][2] - kept["box"][0]
            )

            and abs(match["y"] - kept["y"]) <
            0.8 * (
                kept["box"][3] - kept["box"][1]
            )

            for kept in unique
        )

        if not too_close:
            unique.append(match)

    return unique


def pick_match(matches):
    """Return the best match or an error reason."""

    if not matches:
        return None, "not_found"

    ordered = sorted(
        matches,
        key=lambda m: -m["score"]
    )

    best = ordered[0]

    for other in ordered[1:]:

        if other["score"] < best["score"] - 0.015:
            break

        distance = (
            abs(other["x"] - best["x"])
            + abs(other["y"] - best["y"])
        )

        if distance > 25:
            return None, "ambiguous"

    return best, None


# =============================================================
# CONTROLLER
# =============================================================

class ScreenController:

    def __init__(self, langs=None, scale=None):

        self.langs = (
            langs
            or os.environ.get("VOXY_OCR_LANGS")
            or "eng+ara"
        )

        try:
            self.scale = float(
                scale
                or os.environ.get("VOXY_SCREEN_SCALE")
                or 1
            )

        except ValueError:
            self.scale = 1.0

    def _langs(self):
        return self.langs or default_ocr_languages()

    _PASSES = [
        (False, 11, 1.0),
        (False, 12, 1.25),
        (True, 11, 1.0),
    ]

    def _print_debug(
        self,
        words,
        candidates,
        invert,
        psm,
        mult
    ):

        lines = [
            " ".join(w["text"] for w in line)
            for line in group_lines(words)
        ]

        print(
            f"[Screen] pass invert={invert} "
            f"psm={psm} x{mult}: "
            f"{len(words)} words, "
            f"searching for {candidates}"
        )

        for text in lines[:40]:
            print(f"[Screen]   | {text}")

    def find_text(self, label, image=None):
        """Read the screen and find the requested text."""

        label = strip_ui_words(label)

        weighted = weighted_candidates(label)

        candidates = [
            t for t, _ in weighted
        ]

        if image is None:
            image, _ = capture_screen()

        langs = self._langs()

        inverted = None
        collected = []

        for invert, psm, mult in self._PASSES:

            source = image

            if invert:

                if inverted is None:
                    from PIL import ImageOps

                    inverted = ImageOps.invert(
                        image.convert("L")
                    ).convert("RGB")

                source = inverted

            words = ocr_words(
                source,
                langs,
                psm=psm,
                mult=mult
            )

            if _DEBUG:
                self._print_debug(
                    words,
                    candidates,
                    invert,
                    psm,
                    mult
                )

            for candidate, penalty in weighted:

                found = match_label(
                    words,
                    candidate
                )

                for item in found:
                    item["score"] -= penalty

                collected = dedupe_matches(
                    collected + found
                )

            if any(
                m["score"] >= 0.88
                for m in collected
            ):
                break

        return collected, image

    # ---------------------------------------------------------
    # CLICK TEXT USING OCR COORDINATES + PYAUTOGUI
    # ---------------------------------------------------------

    def click_text(
        self,
        label,
        button="left",
        double=False,
        image=None,
        confirm_callback=None
    ):
        """
        1. Capture screenshot.
        2. Find target using OCR.
        3. Calculate target center coordinates.
        4. Move mouse and click using pyautogui.
        """

        label = str(label or "").strip()

        if not label:
            return False, "No element name was given."

        try:
            matches, screenshot = self.find_text(
                label,
                image=image
            )

        except ScreenError as error:
            return False, str(error)

        match, reason = pick_match(matches)

        if reason == "not_found":

            message = (
                f"I couldn't find '{label}' on the screen."
            )

            if (
                re.search(r"[\u0600-\u06FF]", label)
                and "ara" not in self._langs()
            ):
                message += (
                    " Arabic text reading is not installed "
                    "(sudo apt install tesseract-ocr-ara)."
                )

            return False, message

        if reason == "ambiguous":
            return False, (
                f"I found '{label}' in more than one place. "
                "Please say a longer or more specific name."
            )

        x = match["x"] / self.scale
        y = match["y"] / self.scale

        print(f"[Screen] Target: {match['text']}")
        print(f"[Screen] Coordinates: x={x:.1f}, y={y:.1f}")

        ok, message = click_xy(
            x,
            y,
            button=button,
            double=double
        )

        if not ok:
            return False, f"Screenshot succeeded, but clicking failed: {message}"

        return True, (
            f"Clicked '{match['text']}' "
            f"at ({int(x)}, {int(y)})."
        )

    # ---------------------------------------------------------
    # CLICK CURRENT MOUSE POSITION
    # ---------------------------------------------------------

    def click_here(self, button="left", double=False):
        return click_here(button, double)

    # ---------------------------------------------------------
    # CLICK SEARCH RESULT USING OCR COORDINATES + PYAUTOGUI
    # ---------------------------------------------------------

    def click_search_result(self, index: int, image=None):
        """
        Detect search result headlines using OCR
        and click the selected result using pyautogui.
        """

        if image is None:
            image, _ = capture_screen()

        w, h = image.size

        words = ocr_words(
            image,
            self._langs(),
            psm=11,
            mult=1.0,
            min_conf=35
        )

        lines = group_lines(words)

        link_candidates = []

        for line in lines:

            left, top, right, bottom = _box(line)

            line_text = " ".join(
                item["text"] for item in line
            ).strip()

            if top < int(h * 0.28):
                continue

            if top > int(h * 0.92):
                continue

            if left > int(w * 0.62):
                continue

            if len(line_text) < 8:
                continue

            lower_text = line_text.lower()

            if lower_text.startswith((
                "http://",
                "https://",
                "www.",
                "›",
                "...",
                "ad ·",
                "اعلان",
                "إعلان"
            )):
                continue

            if (
                "›" in line_text
                or " > " in line_text
                or "://" in line_text
            ):
                continue

            link_candidates.append({
                "text": line_text,
                "x": (left + right) / 2.0,
                "y": (top + bottom) / 2.0,
                "top": top,
                "height": bottom - top,
            })

        link_candidates.sort(
            key=lambda item: item["top"]
        )

        grouped_links = []

        min_result_gap = max(
            int(h * 0.065),
            55
        )

        for cand in link_candidates:

            if (
                grouped_links
                and abs(
                    cand["top"] - grouped_links[-1]["top"]
                ) < min_result_gap
            ):
                continue

            grouped_links.append(cand)

        print(
            f"[Screen OCR] Detected "
            f"{len(grouped_links)} result headlines:"
        )

        for i, item in enumerate(
            grouped_links[:6],
            1
        ):
            print(
                f"   #{i}: '{item['text']}'"
            )

        if not (0 <= index < len(grouped_links)):
            return False, None

        chosen = grouped_links[index]

        x = chosen["x"] / self.scale
        y = chosen["y"] / self.scale

        print(
            f"[Screen] Clicking result #{index + 1} "
            f"at ({x:.1f}, {y:.1f})"
        )

        ok, message = click_xy(
            x,
            y,
            button="left",
            double=False
        )

        if not ok:
            return False, message

        return True, (
            f"Opened result #{index + 1}: "
            f"'{chosen['text']}'"
        )

    # ---------------------------------------------------------
    # ENVIRONMENT CHECK
    # ---------------------------------------------------------

    def check_environment(self):
        """Return a list of environment checks."""

        report = []

        session = session_type()

        report.append((
            "Session type",
            session != "unknown",
            session
        ))

        report.append((
            "ydotool",
            bool(shutil.which("ydotool")),
            "available" if shutil.which("ydotool") else "sudo apt install ydotool"
        ))

        report.append((
            "pyautogui",
            PYAUTOGUI_AVAILABLE,
            "available" if PYAUTOGUI_AVAILABLE else "pip install pyautogui"
        ))

        try:
            import PIL

            report.append((
                "Pillow",
                True,
                PIL.__version__
            ))

        except ImportError:
            report.append((
                "Pillow",
                False,
                "pip install pillow"
            ))

        if shutil.which("tesseract"):
            langs = default_ocr_languages()
            report.append((
                "Tesseract",
                True,
                f"available, languages used: {langs}"
            ))
        else:
            report.append((
                "Tesseract",
                False,
                "sudo apt install tesseract-ocr tesseract-ocr-ara"
            ))

        return report


# =============================================================
# COMMAND LINE SELF TEST
# =============================================================

def _main():

    import argparse

    parser = argparse.ArgumentParser(
        description="Voxy OCR and pyautogui self test"
    )

    parser.add_argument(
        "--check",
        action="store_true",
        help="Check the environment"
    )

    parser.add_argument(
        "--find",
        metavar="TEXT",
        help="Find TEXT on screen"
    )

    parser.add_argument(
        "--click",
        metavar="TEXT",
        help="Find TEXT using OCR and click its coordinates"
    )

    parser.add_argument(
        "--here",
        action="store_true",
        help="Click at the current mouse position"
    )

    args = parser.parse_args()

    controller = ScreenController()

    if args.check:

        for item, ok, detail in controller.check_environment():

            print(
                f"[{'OK' if ok else '!!'}] "
                f"{item}: {detail}"
            )

        return

    if args.find:

        matches, _ = controller.find_text(args.find)

        for match in sorted(
            matches,
            key=lambda m: -m["score"]
        ):

            print(
                f"score={match['score']:.2f} "
                f"text='{match['text']}' "
                f"x={match['x']:.1f} "
                f"y={match['y']:.1f}"
            )

        return

    if args.click:

        print(
            controller.click_text(args.click)
        )

        return

    if args.here:

        print(
            controller.click_here()
        )

        return

    parser.print_help()


if __name__ == "__main__":
    _main()