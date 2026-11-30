"""
Voxy screen control:
- Capture screen using GNOME screenshot portal on Wayland.
- Detect Arabic and English text using OCR.
- Find target text and calculate its screen coordinates.
- Move the mouse to the target coordinates.
- Perform a real mouse click using GNOME RemoteDesktop portal on Wayland.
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

os.environ.setdefault(
    "YDOTOOL_SOCKET",
    f"/run/user/{os.getuid()}/.ydotool_socket"
)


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
# MOUSE CONTROL - GNOME REMOTEDESKTOP PORTAL ON WAYLAND
# =============================================================

def _wayland_remote_desktop_action(
    x=None,
    y=None,
    button="left",
    double=False,
    click=True
):
    """Move mouse and/or click on Wayland using GNOME RemoteDesktop portal."""
    if session_type() != "wayland":
        return False, "Mouse control requires a Wayland session."

    try:
        from gi.repository import Gio, GLib
    except ImportError:
        return False, "Gio is unavailable. Install PyGObject for Wayland RemoteDesktop portal."

    btn_code = {"left": 0x110, "right": 0x111, "middle": 0x112}.get(str(button).lower())
    if click and not btn_code:
        return False, f"Unsupported mouse button: {button}"

    if x is not None and y is not None:
        try:
            x = int(round(float(x)))
            y = int(round(float(y)))
        except (TypeError, ValueError):
            return False, "Invalid mouse coordinates."
        if x < 0 or y < 0:
            return False, "Mouse coordinates cannot be negative."

    bus_name = "org.freedesktop.portal.Desktop"
    portal_path = "/org/freedesktop/portal/desktop"

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as error:
        return False, f"Could not connect to the session bus: {error}"

    sender = bus.get_unique_name().replace(":", "").replace(".", "_")
    loop = GLib.MainLoop()

    def run_request(prefix, call_fn, timeout_sec=30):
        token = f"voxy_{prefix}_{uuid.uuid4().hex[:8]}"
        request_path = f"{portal_path}/request/{sender}/{token}"
        state = {"response": None, "results": {}, "expired": False}

        def on_response(conn, s_name, obj_path, iface, sig, params, user_data):
            resp, res = params.unpack()
            state["response"] = resp
            state["results"] = res
            loop.quit()

        def on_timeout():
            state["expired"] = True
            loop.quit()
            return False

        sub = bus.signal_subscribe(
            bus_name,
            "org.freedesktop.portal.Request",
            "Response",
            request_path,
            None,
            Gio.DBusSignalFlags.NONE,
            on_response,
            None,
        )

        timer_id = GLib.timeout_add_seconds(timeout_sec, on_timeout)
        try:
            call_fn(token)
            loop.run()
        finally:
            if not state["expired"]:
                try:
                    GLib.source_remove(timer_id)
                except Exception:
                    pass
            bus.signal_unsubscribe(sub)

        if state["expired"]:
            raise ScreenError("RemoteDesktop portal request timed out.")
        if state["response"] != 0:
            raise ScreenError(f"RemoteDesktop portal rejected request (code: {state['response']}).")
        return state["results"]

    try:
        session_res = run_request(
            "sess",
            lambda t: bus.call_sync(
                bus_name,
                portal_path,
                "org.freedesktop.portal.RemoteDesktop",
                "CreateSession",
                GLib.Variant("(a{sv})", ({"session_handle_token": GLib.Variant("s", t)},)),
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NONE,
                10000,
                None,
            ),
        )
        session_handle = session_res.get("session_handle")
        if not session_handle:
            return False, "RemoteDesktop CreateSession returned no handle."

        run_request(
            "dev",
            lambda t: bus.call_sync(
                bus_name,
                portal_path,
                "org.freedesktop.portal.RemoteDesktop",
                "SelectDevices",
                GLib.Variant(
                    "(oa{sv})",
                    (
                        session_handle,
                        {
                            "types": GLib.Variant("u", 1),
                            "handle_token": GLib.Variant("s", t),
                        },
                    ),
                ),
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NONE,
                10000,
                None,
            ),
        )

        run_request(
            "start",
            lambda t: bus.call_sync(
                bus_name,
                portal_path,
                "org.freedesktop.portal.RemoteDesktop",
                "Start",
                GLib.Variant(
                    "(osa{sv})",
                    (session_handle, "", {"handle_token": GLib.Variant("s", t)}),
                ),
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NONE,
                30000,
                None,
            ),
            timeout_sec=30,
        )

        if x is not None and y is not None:
            bus.call_sync(
                bus_name,
                portal_path,
                "org.freedesktop.portal.RemoteDesktop",
                "NotifyPointerMotionAbsolute",
                GLib.Variant("(oua{sv}dd)", (session_handle, 0, {}, float(x), float(y))),
                GLib.VariantType.new("()"),
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            time.sleep(0.12)

        if click:
            clicks = 2 if double else 1
            for _ in range(clicks):
                for pressed in (1, 0):
                    bus.call_sync(
                        bus_name,
                        portal_path,
                        "org.freedesktop.portal.RemoteDesktop",
                        "NotifyPointerButton",
                        GLib.Variant("(oua{sv}iu)", (session_handle, 0, {}, btn_code, pressed)),
                        GLib.VariantType.new("()"),
                        Gio.DBusCallFlags.NONE,
                        5000,
                        None,
                    )
                    time.sleep(0.05)

        if x is not None and y is not None and click:
            return True, f"Clicked at ({x}, {y})."
        if x is not None and y is not None:
            return True, f"Mouse moved to ({x}, {y})."
        return True, "Clicked at the current mouse position."

    except ScreenError as error:
        return False, str(error)
    except Exception as error:
        return False, f"RemoteDesktop action failed: {error}"


def move_mouse(x, y):
    """
    Move the mouse to absolute screen coordinates on Wayland.
    """
    return _wayland_remote_desktop_action(x=x, y=y, click=False)


def click_xy(x, y, button="left", double=False):
    """
    Move the mouse to the specified coordinates
    and perform a real mouse click on Wayland.
    """
    return _wayland_remote_desktop_action(x=x, y=y, button=button, double=double, click=True)


def click_here(button="left", double=False):
    """Click at the current mouse position on Wayland."""
    return _wayland_remote_desktop_action(x=None, y=None, button=button, double=double, click=True)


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

    try:
        import pytesseract

        available = set(
            pytesseract.get_languages(config="")
        )

        if "ara" in available and "eng" in available:
            langs = "eng+ara"

        elif "ara" in available:
            langs = "ara"

        elif "eng" in available:
            langs = "eng"

    except Exception:
        pass

    _LANG_CACHE["langs"] = langs

    return langs


def ocr_words(
    image,
    langs,
    psm=11,
    mult=1.0,
    min_conf=30
):
    """Read Arabic and English words from the image."""

    try:
        import pytesseract
        from pytesseract import Output
        from PIL import Image

    except ImportError:
        raise ScreenError(
            "OCR is not installed. Run: "
            "sudo apt install tesseract-ocr tesseract-ocr-ara "
            "&& pip install pytesseract pillow"
        )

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
        raise ScreenError(
            f"OCR failed: {error}"
        )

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
    # CLICK TEXT USING OCR COORDINATES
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
4. Move mouse to those coordinates.
5. Perform a real mouse click.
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

        if (
            not match["whole_line"]
            and len(match["text"].split()) == 1
        ):

            question = (
                f"Click '{match['text']}' "
                f"(part of '{match['line_text']}')?"
            )

            if confirm_callback is None:
                return False, (
                    f"I only found '{label}' inside "
                    f"'{match['line_text']}'. "
                    "Please say the full name."
                )

            try:
                approved = confirm_callback(question)

            except Exception:
                approved = False

            if not approved:
                return False, "Click cancelled."

        # OCR coordinates are relative to the screenshot.
        x = match["x"]
        y = match["y"]

        # Convert screenshot coordinates if a scale was configured.
        x = x / self.scale
        y = y / self.scale

        print(
            f"[Screen] Target: {match['text']}"
        )

        print(
            f"[Screen] Coordinates: x={x:.1f}, y={y:.1f}"
        )

        ok, message = click_xy(
            x,
            y,
            button=button,
            double=double
        )

        if not ok:
            return False, message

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
    # CLICK SEARCH RESULT USING OCR COORDINATES
    # ---------------------------------------------------------

    def click_search_result(self, index: int, image=None):
        """
        Detect search result headlines using OCR
        and click the selected result using its coordinates.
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

        try:
            import pytesseract

            version = pytesseract.get_tesseract_version()
            langs = default_ocr_languages()

            report.append((
                "Tesseract",
                True,
                f"{version}, languages used: {langs}"
            ))

        except Exception:
            report.append((
                "Tesseract / pytesseract",
                False,
                "sudo apt install tesseract-ocr tesseract-ocr-ara"
            ))

        if session == "wayland":

            report.append((
                "ydotool",
                bool(shutil.which("ydotool")),
                (
                    "found"
                    if shutil.which("ydotool")
                    else "sudo apt install ydotool"
                )
            ))

        else:

            report.append((
                "Mouse control",
                False,
                "This implementation requires Wayland."
            ))

        report.append((
            "wmctrl",
            bool(shutil.which("wmctrl")),
            (
                "found"
                if shutil.which("wmctrl")
                else "not required for coordinate-based clicking"
            )
        ))

        return report


# =============================================================
# COMMAND LINE SELF TEST
# =============================================================

def _main():

    import argparse

    parser = argparse.ArgumentParser(
        description="Voxy OCR and mouse control self test"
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