"""Voxy additive desktop actions (Linux / X11).

Kept separate from execution.py so the existing executor is touched only by
tiny hooks.  Everything here is best-effort and *fails closed*: when a
precondition cannot be verified the functions return a clear message (or
``None`` so the caller keeps using the original code path).

    calculate(executor, text, action=None) -> (ok, message)
    navigate_active_firefox_tab(executor, url) -> None | (True, msg)

Tools used (all optional, already used elsewhere in Voxy): wmctrl, xprop,
pyautogui.
"""

import re
import shutil
import time

import voxy_calc

_CALC_HINTS = ("calculator", "kcalc", "galculator", "gcalc")


# ----------------------------------------------------------------------
# small X11 helpers
# ----------------------------------------------------------------------

def _pyautogui():
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        return pyautogui
    except Exception:
        return None


def _active_window_id(executor):
    """Active window id as int, or None when it cannot be determined."""
    if not shutil.which("xprop"):
        return None
    res = executor.run_command(["xprop", "-root", "_NET_ACTIVE_WINDOW"], timeout=2)
    if not res or res.returncode != 0:
        return None
    match = re.search(r"0x[0-9a-fA-F]+", res.stdout or "")
    return int(match.group(0), 16) if match else None


def _find_windows(executor, hints):
    found = []
    for win in executor.get_live_open_state():
        hay = f"{win.get('wm_class', '')} {win.get('title', '')}".casefold()
        if any(h in hay for h in hints):
            found.append(win)
    return found


def _focus_window(executor, win, settle=0.35):
    """Raise ``win`` and confirm it really became the active window."""
    if not shutil.which("wmctrl"):
        return False
    res = executor.run_command(["wmctrl", "-ia", win["window_id"]], timeout=3)
    if not res or res.returncode != 0:
        return False
    deadline = time.time() + 2.0
    wanted = int(win["window_id"], 16)
    while time.time() < deadline:
        time.sleep(settle)
        if _active_window_id(executor) == wanted:
            return True
    return False


# ----------------------------------------------------------------------
# Calculator
# ----------------------------------------------------------------------

def _state(executor):
    if not hasattr(executor, "_voxy_calc_state"):
        executor._voxy_calc_state = {"last_result": None}
    return executor._voxy_calc_state


def _ensure_calculator_active(executor):
    """Reuse a running calculator, otherwise launch one. Verified active."""
    windows = _find_windows(executor, _CALC_HINTS)
    if not windows:
        ok, msg = executor.open_application("calculator")
        if not ok:
            return None, msg
        for _ in range(10):
            windows = _find_windows(executor, _CALC_HINTS)
            if windows:
                break
            time.sleep(0.4)
    if not windows:
        return None, "The calculator window did not appear."
    if not _focus_window(executor, windows[0]):
        return None, "Could not bring the calculator to the front."
    return windows[0], "ok"


def calculate(executor, text, action=None):
    pg = _pyautogui()
    if pg is None:
        return False, "Calculator control needs pyautogui, which is not available."

    state = _state(executor)
    action = str(action or "").lower()

    if action == "clear" or (not text and voxy_calc.is_clear_command(text or "")):
        win, msg = _ensure_calculator_active(executor)
        if win is None:
            return False, msg
        pg.press("escape")
        state["last_result"] = None
        return True, "Calculator cleared."

    if voxy_calc.is_clear_command(text):
        return calculate(executor, "", action="clear")

    plan = voxy_calc.parse_spoken_math(text)
    if plan is None:
        return False, "I could not understand that as a calculation."

    previous = state["last_result"]
    try:
        value = voxy_calc.evaluate(plan["expr"], previous=previous)
    except ZeroDivisionError:
        return False, "That calculation divides by zero."
    except ValueError as error:
        if plan["uses_previous"] and previous is None:
            return "clarification", "There is no previous result yet. What should I calculate?"
        return False, str(error)

    result_text = voxy_calc.format_number(value)

    # What we type is the full expression (never relies on calculator state).
    typed = plan["expr"]
    if plan["uses_previous"]:
        typed = typed.replace("ans", str(previous))

    win, msg = _ensure_calculator_active(executor)
    if win is None:
        return False, msg

    try:
        pg.press("escape")           # start from a clean display
        time.sleep(0.1)
        pg.write(typed, interval=0.03)
        pg.press("enter")
    except Exception as error:
        return False, f"Typing into the calculator failed: {error}"

    state["last_result"] = result_text
    return True, f"{typed} = {result_text}"


# ----------------------------------------------------------------------
# Firefox: navigate the ACTIVE tab instead of opening a new one
# ----------------------------------------------------------------------

def _firefox_windows(executor):
    return _find_windows(executor, ("firefox", "navigator"))


def navigate_active_firefox_tab(executor, url, timeout=8.0):
    """Load ``url`` in the current tab of a running Firefox.

    Returns None when this path does not apply (no running Firefox, missing
    tools, focus could not be verified) so the caller falls back to the
    original behaviour.  Returns (True, message) when the window title
    changed (page navigation evidenced) or, if it did not, a message that
    says honestly that loading could not be confirmed.
    """
    remote = _marionette_navigate(url)
    if remote is not None:
        return remote

    pg = _pyautogui()
    if pg is None or not shutil.which("wmctrl") or not shutil.which("xprop"):
        return None

    windows = _firefox_windows(executor)
    if not windows:
        return None

    active = _active_window_id(executor)
    target = next((w for w in windows if int(w["window_id"], 16) == active), windows[0])

    if int(target["window_id"], 16) != active and not _focus_window(executor, target):
        return None

    before_title = target.get("title", "")
    try:
        pg.hotkey("ctrl", "l")
        time.sleep(0.2)
        pg.write(str(url), interval=0.005)
        pg.press("enter")
    except Exception:
        return None

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.4)
        for win in _firefox_windows(executor):
            if win["window_id"] == target["window_id"]:
                title = win.get("title", "")
                if title and title != before_title:
                    return True, f"Opened {url} in the current Firefox tab (page: {title})."
    return True, (
        f"Sent {url} to the current Firefox tab, but could not confirm that the "
        f"page finished loading."
    )


# ----------------------------------------------------------------------
# Firefox control over Marionette (Wayland-safe).  Everything below only
# takes over when a controlled Firefox session exists; otherwise the
# original handlers run unchanged.
# ----------------------------------------------------------------------

def _firefox_module():
    try:
        import voxy_firefox
        return voxy_firefox if voxy_firefox.FirefoxController.enabled() else None
    except Exception:
        return None


def _marionette_navigate(url):
    """Navigate the active tab (launching Firefox with control if needed).

    None -> not applicable, caller keeps the original behaviour.
    """
    module = _firefox_module()
    if module is None:
        return None
    try:
        state, message = module.get_controller().navigate(url, launch=True)
    except Exception:
        return None
    if state == "ok":
        return True, message
    if state == "needs_restart":
        print("[Voxy] " + message)
    return None


_BROWSER_INTENTS = ("scroll", "go_back", "go_forward", "select_search_result",
                    "play_video", "web_page", "browser_tab")


def browser_handler(executor, intent, data, original):
    """Return a handler that drives Firefox directly, or None to keep ``original``."""
    if intent not in _BROWSER_INTENTS:
        return None
    module = _firefox_module()
    if module is None:
        return None
    controller = module.get_controller()

    if intent == "web_page":
        return lambda: _web_page(controller, data)

    if intent == "browser_tab":
        action = str(data.get("action") or "new").lower()
        target = data.get("target") or data.get("query")
        url = data.get("url")
        if action in ("new", "open", "create"):
            return lambda: controller.new_tab(url=url)
        if not controller.alive():
            return None
        if action in ("close",):
            return lambda: controller.close_tab(target=target)
        if action in ("switch", "next", "prev", "previous"):
            direction = action if action in ("next", "prev", "previous") else data.get("mode")
            return lambda: controller.switch_tab(target=target, direction=direction)
        return None

    if not controller.alive():
        return None

    action = str(data.get("action") or "").lower()
    new_tab = str(data.get("mode") or "").lower() == "new_tab"

    def or_original(result):
        return original() if (result is None and original) else result

    if intent == "scroll":
        amount = data.get("amount")
        return lambda: controller.scroll(action or "down", 4 if amount is None else amount)
    if intent == "go_back":
        return lambda: controller.history("back")
    if intent == "go_forward":
        return lambda: controller.history("forward")

    if intent == "select_search_result":
        if getattr(executor, "last_search_candidates", None):
            return None                      # a file-selection list is pending: not ours
        if data.get("selection") is None:
            return None
        return lambda: or_original(controller.select(
            selection=data.get("selection"), kind=_kind(data), new_tab=new_tab))

    if intent == "play_video":
        selection, query = data.get("selection"), data.get("query") or data.get("target")
        if selection is None and not query:
            return None
        return lambda: or_original(controller.select(
            selection=selection, query=None if selection is not None else query,
            kind="video", new_tab=new_tab, fallback_on_miss=True))
    return None


def _kind(data):
    value = str(data.get("target") or "").lower()
    if value in ("channel", "channels", "قناة", "القناة", "قناه"):
        return "channel"
    if value in ("video", "videos", "فيديو", "الفيديو"):
        return "video"
    return None


def _web_page(controller, data):
    action = str(data.get("action") or "").lower()
    if action == "search_channel":
        state, message = controller.ensure(launch=True, url="https://www.youtube.com")
        if state not in ("ready", "launched"):
            return False, message
        return controller.search_channel(data.get("query") or data.get("target"))
    if action == "tab":
        return controller.open_channel_tab(data.get("target") or data.get("query") or "videos")
    if action == "refresh":
        state, message = controller.ensure()
        return controller.refresh() if state == "ready" else (False, message)
    return False, "I did not understand that page action."
