"""Voxy AT-SPI2 accessibility controller (Ubuntu / Wayland & X11).

Uses PyGObject (gi.repository.Atspi) to inspect the active application's
accessibility tree, list interactive UI elements, click buttons/links/tabs,
and focus or type into text fields.
"""

import difflib
import os
import time

try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    ATSPI_BINDINGS_OK = True
except Exception:
    Atspi = None
    ATSPI_BINDINGS_OK = False

try:
    from screen_control import (
        click_xy,
        normalize_label,
        strip_ui_words,
        type_text_desktop,
        weighted_candidates,
    )
except Exception:
    def normalize_label(text):
        return str(text or "").strip().casefold()

    def strip_ui_words(text):
        return normalize_label(text)

    def weighted_candidates(label):
        return [(normalize_label(label), 0.0)]

    click_xy = None
    type_text_desktop = None


_INTERACTIVE_ROLES = {
    "push button", "toggle button", "check box", "radio button",
    "menu item", "check menu item", "radio menu item", "link",
    "page tab", "combo box", "text", "entry", "password text",
    "spin button", "slider", "list item", "tree item", "table cell",
    "menu", "tool bar button", "document web",
}

_EDITABLE_ROLES = {
    "text", "entry", "password text", "combo box", "spin button",
}


class ATSPIController:
    """Thin, safe wrapper around AT-SPI2 for Voxy."""

    def __init__(self, max_depth=9, max_nodes=600):
        if not ATSPI_BINDINGS_OK:
            raise OSError("gi.repository.Atspi is not available.")
        if not (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("AT_SPI_BUS_ADDRESS")):
            raise OSError("No D-Bus / AT-SPI session bus is active.")
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.desktop = Atspi.get_desktop(0)

    def _active_applications(self):
        """Return active/focused application accessibles first, then others."""
        apps = []
        if not self.desktop:
            return apps
        try:
            count = self.desktop.get_child_count()
        except Exception:
            return apps
        active = []
        others = []
        for i in range(count):
            try:
                app = self.desktop.get_child_at_index(i)
                if not app:
                    continue
                if self._has_active_window(app):
                    active.append(app)
                else:
                    others.append(app)
            except Exception:
                continue
        return active + others

    @staticmethod
    def _has_active_window(app):
        try:
            for i in range(app.get_child_count()):
                win = app.get_child_at_index(i)
                if not win:
                    continue
                state_set = win.get_state_set()
                if state_set and state_set.contains(Atspi.StateType.ACTIVE):
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _is_visible(node):
        try:
            state_set = node.get_state_set()
            if not state_set:
                return True
            if not state_set.contains(Atspi.StateType.VISIBLE):
                return False
            if not state_set.contains(Atspi.StateType.SHOWING):
                return False
            return True
        except Exception:
            return True

    @staticmethod
    def _node_label(node):
        parts = []
        try:
            name = node.get_name()
            if name:
                parts.append(str(name).strip())
        except Exception:
            pass
        try:
            desc = node.get_description()
            if desc and str(desc).strip() not in parts:
                parts.append(str(desc).strip())
        except Exception:
            pass
        return " ".join(parts).strip()

    @staticmethod
    def _node_role(node):
        try:
            return str(node.get_role_name() or "").lower()
        except Exception:
            return ""

    @staticmethod
    def _node_center(node):
        try:
            comp = node.get_component_iface()
            if not comp:
                return None
            ext = comp.get_extents(Atspi.CoordType.SCREEN)
            if ext and ext.width > 0 and ext.height > 0 and ext.x >= 0 and ext.y >= 0:
                return int(ext.x + ext.width / 2), int(ext.y + ext.height / 2)
        except Exception:
            pass
        return None

    def _walk(self, root, only_active=True):
        """Iterative DFS over AT-SPI nodes."""
        nodes = []
        stack = [(root, 0)]
        visited = 0
        while stack and visited < self.max_nodes:
            node, depth = stack.pop()
            visited += 1
            if node is None or depth > self.max_depth:
                continue
            role = self._node_role(node)
            label = self._node_label(node)
            if label and role in _INTERACTIVE_ROLES and self._is_visible(node):
                nodes.append((node, role, label))
            try:
                child_count = min(node.get_child_count(), 120)
                for idx in range(child_count - 1, -1, -1):
                    stack.append((node.get_child_at_index(idx), depth + 1))
            except Exception:
                continue
        return nodes

    def _collect_elements(self, editable_only=False):
        apps = self._active_applications()
        if not apps:
            return []
        collected = []
        for app in apps[:3]:
            for node, role, label in self._walk(app):
                if editable_only and role not in _EDITABLE_ROLES:
                    continue
                collected.append((node, role, label))
            if collected:
                break
        return collected

    def list_elements(self, limit=60):
        try:
            items = self._collect_elements()
            elements = []
            for node, role, label in items[:limit]:
                center = self._node_center(node)
                elements.append({
                    "name": label,
                    "role": role,
                    "x": center[0] if center else None,
                    "y": center[1] if center else None,
                })
            return {
                "success": True,
                "elements": elements,
                "message": f"Found {len(elements)} UI elements.",
            }
        except Exception as error:
            return {"success": False, "elements": [], "message": str(error)}

    def _match_node(self, target_name, editable_only=False):
        candidates = weighted_candidates(strip_ui_words(target_name))
        if not candidates:
            return None, None
        elements = self._collect_elements(editable_only=editable_only)
        best_score = 0.0
        best_item = None
        for node, role, label in elements:
            norm_label = normalize_label(label)
            if not norm_label:
                continue
            for cand, penalty in candidates:
                if not cand:
                    continue
                if norm_label == cand:
                    score = 1.0 - penalty
                elif cand in norm_label or norm_label in cand:
                    score = 0.88 - penalty
                else:
                    score = difflib.SequenceMatcher(None, cand, norm_label).ratio() - penalty
                if role in _EDITABLE_ROLES and editable_only:
                    score += 0.05
                if score > best_score:
                    best_score = score
                    best_item = (node, role, label)
        if best_score >= 0.72 and best_item is not None:
            return best_item, best_score
        return None, 0.0

    def click(self, target_name):
        if not target_name:
            return {"success": False, "message": "No target name provided."}
        matched, _ = self._match_node(target_name, editable_only=False)
        if not matched:
            return {"success": False, "message": f"'{target_name}' not found via AT-SPI."}
        node, role, label = matched

        try:
            action_iface = node.get_action_iface()
            if action_iface and action_iface.get_n_actions() > 0:
                if action_iface.do_action(0):
                    return {"success": True, "message": f"Clicked '{label}' via AT-SPI."}
        except Exception:
            pass

        center = self._node_center(node)
        if center and click_xy is not None:
            ok, msg = click_xy(center[0], center[1], button="left", double=False)
            if ok:
                return {"success": True, "message": f"Clicked '{label}' ({msg})."}
            return {"success": False, "message": msg}

        return {"success": False, "message": f"Found '{label}' via AT-SPI, but could not click it."}

    def type_text(self, target_name, text):
        if text is None:
            return {"success": False, "message": "No text provided."}
        matched, _ = self._match_node(target_name, editable_only=True)
        if not matched:
            matched, _ = self._match_node(target_name, editable_only=False)
        if not matched:
            return {"success": False, "message": f"Input '{target_name}' not found via AT-SPI."}
        node, role, label = matched

        try:
            comp = node.get_component_iface()
            if comp:
                comp.grab_focus()
                time.sleep(0.08)
        except Exception:
            pass

        try:
            editable = node.get_editable_text_iface()
            if editable:
                editable.set_text_contents(str(text))
                return {"success": True, "message": f"Typed into '{label}' via AT-SPI."}
        except Exception:
            pass

        center = self._node_center(node)
        if center and click_xy is not None:
            click_xy(center[0], center[1], button="left", double=False)
            time.sleep(0.1)
        if type_text_desktop is not None:
            ok, msg = type_text_desktop(str(text))
            if ok:
                return {"success": True, "message": f"Typed into '{label}' ({msg})."}
            return {"success": False, "message": msg}

        return {"success": False, "message": f"Could not type into '{label}' via AT-SPI."}
