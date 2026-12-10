"""GNOME / Wayland input injection via org.freedesktop.portal.RemoteDesktop.

On GNOME Wayland (including inside VMware), Mutter drives the visible cursor
and keyboard directly through the XDG RemoteDesktop portal without requiring
root privileges or /dev/uinput udev workarounds.

If the portal is unavailable or the user declines the one-time GNOME dialog,
callers fall back to ydotool / xdotool / pyautogui.
"""

import os
import threading
import time
import uuid
from pathlib import Path

try:
    from gi.repository import Gio, GLib
    GIO_AVAILABLE = True
except Exception:
    Gio = None
    GLib = None
    GIO_AVAILABLE = False

_PORTAL_BUS = "org.freedesktop.portal.Desktop"
_PORTAL_PATH = "/org/freedesktop/portal/desktop"
_RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
_REQ_IFACE = "org.freedesktop.portal.Request"

# Linux input-event-codes.h button codes for NotifyPointerButton
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112


class WaylandPortalInput:
    """Thread-safe lazy session wrapper for XDG RemoteDesktop portal."""

    def __init__(self):
        self._lock = threading.RLock()
        self._bus = None
        self._proxy = None
        self._session_handle = None
        self._stream_node_id = None
        self._token_file = Path.home() / ".local" / "share" / "voxy" / "portal_restore_token"
        self._failed_until = 0.0

    def available(self):
        if not GIO_AVAILABLE:
            return False
        if (os.environ.get("XDG_SESSION_TYPE") or "").lower() != "wayland" and not os.environ.get("WAYLAND_DISPLAY"):
            return False
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            return False
        return True

    def _load_token(self):
        try:
            if self._token_file.is_file():
                return self._token_file.read_text(encoding="utf-8").strip() or None
        except OSError:
            pass
        return None

    def _save_token(self, token):
        if not token:
            return
        try:
            self._token_file.parent.mkdir(parents=True, exist_ok=True)
            self._token_file.write_text(str(token), encoding="utf-8")
        except OSError:
            pass

    def _call_request(self, method_name, params_variant, timeout_ms=25000):
        """Call a portal method that returns a Request object path and wait for Response."""
        loop = GLib.MainLoop()
        result_box = {"code": -1, "results": {}}

        token = f"voxy_{uuid.uuid4().hex[:10]}"
        sender = self._bus.get_unique_name().lstrip(":").replace(".", "_")
        expected_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

        def on_signal(_conn, _sender, _path, _iface, _sig, params):
            code, res = params.unpack()
            result_box["code"] = int(code)
            result_box["results"] = res or {}
            if loop.is_running():
                loop.quit()

        sub = self._bus.signal_subscribe(
            _PORTAL_BUS, _REQ_IFACE, "Response", expected_path, None,
            Gio.DBusSignalFlags.NO_MATCH_RULE, on_signal
        )
        timer_id = GLib.timeout_add(timeout_ms, lambda: (loop.quit(), False)[1])
        try:
            self._proxy.call_sync(
                method_name, params_variant, Gio.DBusCallFlags.NONE, 5000, None
            )
            loop.run()
        finally:
            GLib.source_remove(timer_id)
            self._bus.signal_unsubscribe(sub)
        return result_box["code"], result_box["results"], token

    def ensure_session(self):
        """Ensure an active RemoteDesktop portal session exists."""
        with self._lock:
            if self._session_handle:
                return True, "ok"
            if time.time() < self._failed_until:
                return False, "RemoteDesktop portal recently unavailable."
            if not self.available():
                return False, "Wayland RemoteDesktop portal is not available."

            try:
                self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                self._proxy = Gio.DBusProxy.new_sync(
                    self._bus, Gio.DBusProxyFlags.NONE, None,
                    _PORTAL_BUS, _PORTAL_PATH, _RD_IFACE, None
                )
                # 1. CreateSession
                sess_tok = f"voxy_sess_{uuid.uuid4().hex[:8]}"
                req_tok = f"voxy_{uuid.uuid4().hex[:10]}"
                sender = self._bus.get_unique_name().lstrip(":").replace(".", "_")
                expected = f"/org/freedesktop/portal/desktop/request/{sender}/{req_tok}"

                loop = GLib.MainLoop()
                box = {"code": -1, "res": {}}

                def on_resp(_c, _s, _p, _i, _sig, params):
                    box["code"], box["res"] = params.unpack()
                    if loop.is_running():
                        loop.quit()

                sub = self._bus.signal_subscribe(
                    _PORTAL_BUS, _REQ_IFACE, "Response", expected, None,
                    Gio.DBusSignalFlags.NO_MATCH_RULE, on_resp
                )
                tid = GLib.timeout_add(8000, lambda: (loop.quit(), False)[1])
                try:
                    self._proxy.call_sync(
                        "CreateSession",
                        GLib.Variant("(a{sv})", ({
                            "handle_token": GLib.Variant("s", req_tok),
                            "session_handle_token": GLib.Variant("s", sess_tok),
                        },)),
                        Gio.DBusCallFlags.NONE, 5000, None
                    )
                    loop.run()
                finally:
                    GLib.source_remove(tid)
                    self._bus.signal_unsubscribe(sub)

                if box["code"] != 0 or "session_handle" not in box["res"]:
                    self._failed_until = time.time() + 15.0
                    return False, "Could not create RemoteDesktop session."

                session_handle = str(box["res"]["session_handle"])

                # 2. SelectDevices (KEYBOARD=1 | POINTER=2 -> 3) with persist_mode=2
                sel_opts = {
                    "types": GLib.Variant("u", 3),
                    "persist_mode": GLib.Variant("u", 2),
                }
                restore = self._load_token()
                if restore:
                    sel_opts["restore_token"] = GLib.Variant("s", restore)

                req_tok2 = f"voxy_{uuid.uuid4().hex[:10]}"
                sel_opts["handle_token"] = GLib.Variant("s", req_tok2)
                expected2 = f"/org/freedesktop/portal/desktop/request/{sender}/{req_tok2}"
                loop2 = GLib.MainLoop()
                box2 = {"code": -1, "res": {}}

                def on_resp2(_c, _s, _p, _i, _sig, params):
                    box2["code"], box2["res"] = params.unpack()
                    if loop2.is_running():
                        loop2.quit()

                sub2 = self._bus.signal_subscribe(
                    _PORTAL_BUS, _REQ_IFACE, "Response", expected2, None,
                    Gio.DBusSignalFlags.NO_MATCH_RULE, on_resp2
                )
                tid2 = GLib.timeout_add(8000, lambda: (loop2.quit(), False)[1])
                try:
                    self._proxy.call_sync(
                        "SelectDevices",
                        GLib.Variant("(oa{sv})", (session_handle, sel_opts)),
                        Gio.DBusCallFlags.NONE, 5000, None
                    )
                    loop2.run()
                finally:
                    GLib.source_remove(tid2)
                    self._bus.signal_unsubscribe(sub2)

                if box2["code"] != 0:
                    self._failed_until = time.time() + 15.0
                    return False, "RemoteDesktop SelectDevices failed."

                # 3. Start (may show one-time GNOME confirmation dialog)
                req_tok3 = f"voxy_{uuid.uuid4().hex[:10]}"
                expected3 = f"/org/freedesktop/portal/desktop/request/{sender}/{req_tok3}"
                loop3 = GLib.MainLoop()
                box3 = {"code": -1, "res": {}}

                def on_resp3(_c, _s, _p, _i, _sig, params):
                    box3["code"], box3["res"] = params.unpack()
                    if loop3.is_running():
                        loop3.quit()

                sub3 = self._bus.signal_subscribe(
                    _PORTAL_BUS, _REQ_IFACE, "Response", expected3, None,
                    Gio.DBusSignalFlags.NO_MATCH_RULE, on_resp3
                )
                tid3 = GLib.timeout_add(25000, lambda: (loop3.quit(), False)[1])
                try:
                    self._proxy.call_sync(
                        "Start",
                        GLib.Variant("(osa{sv})", (
                            session_handle, "", {"handle_token": GLib.Variant("s", req_tok3)}
                        )),
                        Gio.DBusCallFlags.NONE, 5000, None
                    )
                    loop3.run()
                finally:
                    GLib.source_remove(tid3)
                    self._bus.signal_unsubscribe(sub3)

                if box3["code"] != 0:
                    self._failed_until = time.time() + 30.0
                    return False, "RemoteDesktop permission was not granted."

                if "restore_token" in box3["res"]:
                    self._save_token(box3["res"]["restore_token"])
                streams = box3["res"].get("streams") or []
                if streams:
                    self._stream_node_id = int(streams[0][0])
                else:
                    self._stream_node_id = 0

                self._session_handle = session_handle
                return True, "ok"
            except Exception as error:
                self._failed_until = time.time() + 15.0
                self._session_handle = None
                return False, f"RemoteDesktop portal error: {error}"

    def move_relative(self, dx, dy):
        ok, msg = self.ensure_session()
        if not ok:
            return False, msg
        try:
            self._proxy.call_sync(
                "NotifyPointerMotion",
                GLib.Variant("(oa{sv}dd)", (self._session_handle, {}, float(dx), float(dy))),
                Gio.DBusCallFlags.NONE, 2000, None
            )
            return True, f"Mouse moved by ({int(dx)}, {int(dy)}) via Wayland portal."
        except Exception as error:
            self._session_handle = None
            return False, f"Portal move failed: {error}"

    def move_absolute(self, x, y):
        ok, msg = self.ensure_session()
        if not ok:
            return False, msg
        try:
            self._proxy.call_sync(
                "NotifyPointerMotionAbsolute",
                GLib.Variant("(oa{sv}udd)", (
                    self._session_handle, {}, int(self._stream_node_id or 0), float(x), float(y)
                )),
                Gio.DBusCallFlags.NONE, 2000, None
            )
            return True, f"Mouse moved to ({int(x)}, {int(y)}) via Wayland portal."
        except Exception as error:
            self._session_handle = None
            return False, f"Portal absolute move failed: {error}"

    def click(self, button="left", double=False):
        ok, msg = self.ensure_session()
        if not ok:
            return False, msg
        btn_code = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}.get(
            str(button or "left").lower(), BTN_LEFT
        )
        try:
            repeats = 2 if double else 1
            for i in range(repeats):
                self._proxy.call_sync(
                    "NotifyPointerButton",
                    GLib.Variant("(oa{sv}iu)", (self._session_handle, {}, btn_code, 1)),
                    Gio.DBusCallFlags.NONE, 2000, None
                )
                time.sleep(0.03)
                self._proxy.call_sync(
                    "NotifyPointerButton",
                    GLib.Variant("(oa{sv}iu)", (self._session_handle, {}, btn_code, 0)),
                    Gio.DBusCallFlags.NONE, 2000, None
                )
                if i + 1 < repeats:
                    time.sleep(0.07)
            return True, f"Clicked ({button}) via Wayland portal."
        except Exception as error:
            self._session_handle = None
            return False, f"Portal click failed: {error}"

    def scroll(self, direction="down", amount=4):
        ok, msg = self.ensure_session()
        if not ok:
            return False, msg
        is_up = str(direction or "down").lower() in ("up", "upward", "أعلى", "فوق", "لفوق")
        steps = max(1, min(30, int(amount or 4)))
        dy = -float(steps) if is_up else float(steps)
        try:
            self._proxy.call_sync(
                "NotifyPointerAxis",
                GLib.Variant("(oa{sv}dd)", (self._session_handle, {}, 0.0, dy)),
                Gio.DBusCallFlags.NONE, 2000, None
            )
            return True, "Scrolled up via Wayland portal." if is_up else "Scrolled down via Wayland portal."
        except Exception as error:
            self._session_handle = None
            return False, f"Portal scroll failed: {error}"

    def keycodes(self, codes):
        """Send pressed+released Linux evdev keycodes through the portal."""
        ok, msg = self.ensure_session()
        if not ok:
            return False, msg
        try:
            for code in codes:
                self._proxy.call_sync(
                    "NotifyKeyboardKeycode",
                    GLib.Variant("(oa{sv}iu)", (self._session_handle, {}, int(code), 1)),
                    Gio.DBusCallFlags.NONE, 2000, None
                )
                time.sleep(0.02)
            for code in reversed(codes):
                self._proxy.call_sync(
                    "NotifyKeyboardKeycode",
                    GLib.Variant("(oa{sv}iu)", (self._session_handle, {}, int(code), 0)),
                    Gio.DBusCallFlags.NONE, 2000, None
                )
                time.sleep(0.02)
            return True, "Key combination sent via Wayland portal."
        except Exception as error:
            self._session_handle = None
            return False, f"Portal key failed: {error}"


_portal_singleton = None


def get_portal_input():
    global _portal_singleton
    if _portal_singleton is None:
        _portal_singleton = WaylandPortalInput()
    return _portal_singleton
