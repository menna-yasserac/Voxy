import os
import re
import sys
import json
import time
import shutil
import difflib
import subprocess
import urllib.request
import urllib.error
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from pathlib import Path
from urllib.parse import quote_plus, unquote, urlparse, parse_qs

from audio_service_AI import (
    speak_clarification,
    speak_error,
    speak_success,
)
from name_resolver import (
    BilingualNameResolver,
    compact_text,
    normalize_text,
)
from pdf_annotator import normalize_pen_color, write_annotator_command
from security import SecurityManager

try:
    from business_mode import BusinessModeManager
except ImportError:
    BusinessModeManager = None

try:
    import pyautogui
    pyautogui.FAILSAFE = False
    PYAUTOGUI_AVAILABLE = True
except Exception:
    pyautogui = None
    PYAUTOGUI_AVAILABLE = False

try:
    from atspi_controller import ATSPIController
    ATSPI_AVAILABLE = True
except (ImportError, OSError):
    ATSPIController = None
    ATSPI_AVAILABLE = False

try:
    import voxy_actions
except ImportError:  # additive module; executor works without it
    voxy_actions = None

try:
    from screen_control import (
        ScreenController, is_dangerous, is_here, strip_ui_words, session_type,
        click_xy, click_here, move_mouse as sc_move_mouse,
        move_mouse_relative as sc_move_mouse_relative,
        scroll_screen as sc_scroll_screen,
        type_text_desktop as sc_type_text_desktop,
        press_key as sc_press_key,
        hotkey as sc_hotkey,
    )
    SCREEN_CONTROL_AVAILABLE = True
except ImportError:
    ScreenController = None
    SCREEN_CONTROL_AVAILABLE = False

    def is_dangerous(_label):
        return False

    def is_here(_label):
        return False

    def strip_ui_words(label):
        return str(label or "")

    def session_type():
        return (os.environ.get("XDG_SESSION_TYPE") or "x11").lower()

    def click_xy(x, y, button="left", double=False):
        if not PYAUTOGUI_AVAILABLE:
            return False, "No click backend is available."
        try:
            px, py = float(x), float(y)
            pyautogui.moveTo(px, py, duration=0.15)
            pyautogui.click(x=px, y=py, clicks=(2 if double else 1), button=button)
            return True, f"Clicked at ({int(px)}, {int(py)}) via pyautogui."
        except Exception as err:
            return False, str(err)

    def click_here(button="left", double=False):
        return False, "No click backend is available."

    sc_move_mouse = None
    sc_move_mouse_relative = None
    sc_scroll_screen = None
    sc_type_text_desktop = None
    sc_press_key = None
    sc_hotkey = None


def which(name):
    return shutil.which(name)


class LinuxExecutor:

    SKIP_DIRS = {
        "proc", "sys", "dev", "run", "snap",
        "node_modules", "__pycache__", ".cache",
        "Trash", ".Trash-1000", ".git", ".venv", "venv"
    }

    # الأسماء الشائعة للتطبيقات المثبتة على أوبونتو لضمان إيجادها قبل البحث في المتصفح
    APP_ALIASES = {
        "terminal": [
            "gnome-terminal", "ptyxis", "konsole", "xfce4-terminal",
            "mate-terminal", "tilix", "alacritty", "kitty", "x-terminal-emulator"
        ],
        "الترمنال": [
            "gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"
        ],
        "الترمينال": [
            "gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"
        ],
        "ترمينال": [
            "gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"
        ],
        "vs code": ["code"],
        "vscode": ["code"],
        "visual studio code": ["code"],
        "في اس كود": ["code"],
        "files": ["nautilus", "thunar", "dolphin", "nemo"],
        "file manager": ["nautilus", "thunar", "dolphin", "nemo"],
        "settings": ["gnome-control-center"],
        "calculator": ["gnome-calculator", "kcalc", "galculator"],
        "text editor": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
        "notepad": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
    }

    def __init__(self, understanding_engine=None, security_manager=None):
        self.understanding_engine = understanding_engine
        self.security = security_manager or SecurityManager()
        self.name_resolver = BilingualNameResolver()
        self.active_pdf_path = None
        self.pdf_annotator_proc = None
        self._business_mode = None
        self.open_report_in_browser = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

        self.last_video_query = None
        self.last_video_ids = []
        self.last_video_titles = []
        self.last_web_search_query = None

        # حالة الاختيار المتعدد المعلقة (Disambiguation Loop) لجميع العمليات
        self.last_search_candidates = []
        self.pending_operation = None   # "open" | "list" | "delete" | "move" | "rename"
        self.pending_extra = {}         # مثل destination_path أو new_name

        # حالة التأكيد الصوتي العامة المعلقة (Universal Voice Confirmation)
        self.pending_confirmation_payload = None
        self.pending_confirmation_question = None
        self.delete_batch = None   # {"paths": [], "notes": [], "queue": []} for multi-delete requests

        # Adaptive Self-Learning Cache for websites (بدون عدّاد مرات دخول)
        self.memory_file = Path.home() / ".local" / "share" / "voxy" / "learned_sites.json"
        self.learned_sites = self._load_learned_sites()

        # ملف auto_save للجلسة الحالية (يُمسح محتواه مع بداية ونهاية كل سيشن)
        self.auto_save_file = Path.home() / ".local" / "share" / "voxy" / "auto_save.txt"
        self.clear_auto_save()

        self.atspi = None
        if ATSPI_AVAILABLE:
            try:
                self.atspi = ATSPIController()
                print("[AT-SPI] Controller initialized.")
            except Exception as error:
                print(f"[AT-SPI] Initialization failed: {error}")

        self.screen = None
        if SCREEN_CONTROL_AVAILABLE and ScreenController is not None:
            try:
                self.screen = ScreenController()
                print("[Screen] OCR Screen controller initialized (Arabic & English).")
            except Exception as error:
                print(f"[Screen] Initialization failed: {error}")

    # =========================================
    # AUTO_SAVE SESSION MANAGEMENT
    # =========================================

    def clear_auto_save(self):
        """يمسح كل محتوى auto_save.txt عند بدء أو إغلاق السيشن."""
        try:
            self.auto_save_file.parent.mkdir(parents=True, exist_ok=True)
            self.auto_save_file.write_text("", encoding="utf-8")
        except OSError as error:
            print(f"[auto_save] Clear error: {error}")

    def _append_and_open_auto_save(self, folder_path: Path, items: list):
        """يكتب اسم الفولدر والملفات بداخله بمسافات وتنسيق واضح في auto_save.txt ويفتحه."""
        try:
            self.auto_save_file.parent.mkdir(parents=True, exist_ok=True)
            existing = ""
            if self.auto_save_file.exists():
                existing = self.auto_save_file.read_text(encoding="utf-8")

            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            block_lines = []
            if existing.strip():
                block_lines.append("")
                block_lines.append("=" * 65)
                block_lines.append("")

            block_lines.append(f"Folder Name : {folder_path.name}")
            block_lines.append(f"Full Path   : {folder_path}")
            block_lines.append(f"Listed At   : {timestamp}")
            block_lines.append("-" * 65)

            if not items:
                block_lines.append("    (Folder is empty)")
            else:
                for item in items:
                    kind = "[Folder]" if item.is_dir() else "[File]  "
                    block_lines.append(f"    {kind}    {item.name}")

            block_lines.append("")
            new_content = existing + "\n".join(block_lines) + "\n"
            self.auto_save_file.write_text(new_content, encoding="utf-8")

            editor = (
                which("gnome-text-editor")
                or which("gedit")
                or which("xed")
                or which("mousepad")
                or which("kate")
                or which("xdg-open")
            )
            if editor:
                subprocess.Popen(
                    [editor, str(self.auto_save_file)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True
                )
        except OSError as error:
            print(f"[auto_save] Write/Open error: {error}")

    # =========================================
    # PENDING SELECTION & CONFIRMATION SYNC
    # =========================================

    def _sync_pending_candidates(self, candidates, operation=None, extra=None):
        """Updates CommandUnderstanding context automatically so the LLM sees all full paths & operation."""
        self.last_search_candidates = list(candidates) if candidates else []
        self.pending_operation = operation if self.last_search_candidates else None
        self.pending_extra = dict(extra) if (self.last_search_candidates and extra) else {}

        if self.understanding_engine and hasattr(self.understanding_engine, "set_pending_file_selection"):
            safe_extra = {k: v for k, v in self.pending_extra.items() if k != "confirm_callback"}
            self.understanding_engine.set_pending_file_selection(
                bool(self.last_search_candidates),
                self.last_search_candidates,
                operation=self.pending_operation,
                extra=safe_extra
            )

    def _request_voice_confirmation(self, question, payload):
        """Stores a pending dangerous/uncertain action and asks the user for voice confirmation."""
        self.pending_confirmation_question = str(question)
        self.pending_confirmation_payload = payload
        if self.understanding_engine and hasattr(self.understanding_engine, "set_pending_confirmation"):
            self.understanding_engine.set_pending_confirmation(True, self.pending_confirmation_question)
        return "confirmation", self.pending_confirmation_question

    def clear_pending_confirmation(self):
        self.pending_confirmation_question = None
        self.pending_confirmation_payload = None
        if self.understanding_engine and hasattr(self.understanding_engine, "set_pending_confirmation"):
            self.understanding_engine.set_pending_confirmation(False)

    # =========================================
    # GENERAL HELPERS
    # =========================================

    def run_command(self, args, timeout=15):
        try:
            return subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def normalize_name(self, name):
        name = str(name or "").strip().lower()
        return re.sub(r"\s+", " ", name)

    def _ordered_candidates(self, primary, fallback_english=None):
        ordered = []
        for item in (primary, fallback_english):
            if item and str(item).strip():
                val = str(item).strip()
                if val not in ordered:
                    ordered.append(val)
        return ordered

    def _find_installed_desktop_app(self, query_names):
        clean_queries = [
            self.normalize_name(q) for q in query_names
            if q and str(q).strip()
        ]
        if not clean_queries:
            return None

        for q in clean_queries:
            if q in self.APP_ALIASES:
                for bin_candidate in self.APP_ALIASES[q]:
                    exe = which(bin_candidate)
                    if exe:
                        return [exe]

        desktop_dirs = [
            Path("/usr/share/applications"),
            Path("/usr/local/share/applications"),
            Path("/var/lib/snapd/desktop/applications"),
            Path("/var/lib/flatpak/exports/share/applications"),
            Path.home() / ".local/share/applications",
            Path.home() / ".local/share/flatpak/exports/share/applications",
        ]

        for q in clean_queries:
            for cand in (q, q.replace(" ", "-"), q.replace(" ", "")):
                exe = which(cand)
                if exe:
                    return [exe]

            best_cmd = None
            best_score = 0

            for d in desktop_dirs:
                if not d.exists():
                    continue
                for desktop_file in d.glob("*.desktop"):
                    stem = desktop_file.stem.lower()
                    app_name = ""
                    generic_name = ""
                    keywords = ""
                    exec_cmd = ""
                    no_display = False

                    try:
                        for line in desktop_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if line.startswith("NoDisplay=true"):
                                no_display = True
                            elif line.startswith("Name=") and not app_name:
                                app_name = line.split("=", 1)[1].strip().lower()
                            elif line.startswith("GenericName=") and not generic_name:
                                generic_name = line.split("=", 1)[1].strip().lower()
                            elif line.startswith("Keywords=") and not keywords:
                                keywords = line.split("=", 1)[1].strip().lower()
                            elif line.startswith("Exec=") and not exec_cmd:
                                raw_exec = line.split("=", 1)[1].strip()
                                exec_cmd = re.sub(r"\s+%[a-zA-Z]", "", raw_exec).strip()
                    except OSError:
                        continue

                    if no_display or not exec_cmd:
                        continue

                    parts = exec_cmd.split()
                    if not parts or not which(parts[0]):
                        continue

                    score = 0
                    if q in (app_name, stem, generic_name):
                        score = 100
                    elif len(q) >= 3 and (q in app_name or q in stem):
                        score = 80
                    elif len(q) >= 3 and (q in generic_name or q in keywords):
                        score = 65

                    if score > best_score:
                        best_score = score
                        best_cmd = parts

            if best_cmd:
                return best_cmd

        return None

    # =========================================
    # LIVE SYSTEM DISCOVERY
    # =========================================

    def _get_process_info_map(self):
        my_pid = str(os.getpid())
        proc_map = {}
        res = self.run_command(["ps", "-eo", "pid=,comm=,args="], timeout=5)
        if res and res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 2:
                    continue
                pid, comm = parts[0], parts[1]
                args = parts[2] if len(parts) > 2 else comm
                if pid.isdigit() and pid != my_pid:
                    proc_map[pid] = {
                        "pid": pid,
                        "comm": comm.lower(),
                        "args": args.lower()
                    }
        return proc_map

    def get_live_open_state(self):
        proc_map = self._get_process_info_map()
        open_items = []
        seen_win_ids = set()

        if which("wmctrl"):
            res = self.run_command(["wmctrl", "-lpx"], timeout=5)
            if res and res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split(None, 5)
                    if len(parts) < 5:
                        continue
                    win_id, desktop, pid, wm_class = parts[0], parts[1], parts[2], parts[3]
                    if desktop == "-1":
                        continue
                    title = parts[5].strip() if len(parts) > 5 else ""
                    p_info = proc_map.get(pid, {})
                    open_items.append({
                        "window_id": win_id,
                        "pid": pid,
                        "wm_class": wm_class.lower(),
                        "title": title,
                        "comm": p_info.get("comm", ""),
                        "args": p_info.get("args", "")
                    })
                    seen_win_ids.add(win_id)

        return open_items

    def _match_live_targets(self, query_names):
        clean_queries = []
        for q in query_names:
            if not q or not str(q).strip():
                continue
            norm = self.normalize_name(q)
            clean_queries.append(norm)
            clean_queries.append(norm.replace(" ", ""))

            installed_cmd = self._find_installed_desktop_app([norm])
            if installed_cmd:
                clean_queries.append(os.path.basename(installed_cmd[0]).lower())

        clean_queries = list(dict.fromkeys(q for q in clean_queries if q))
        if not clean_queries:
            return [], []

        live_windows = self.get_live_open_state()
        matched_windows = []
        matched_pids = set()

        for win in live_windows:
            title_cf = win["title"].casefold()
            wm_class_cf = win["wm_class"].casefold()
            comm_cf = win["comm"].casefold()
            args_cf = win["args"].casefold()

            haystack = f"{title_cf} {wm_class_cf} {comm_cf} {args_cf}"

            for q in clean_queries:
                q_cf = q.casefold()
                if (
                    q_cf == title_cf
                    or q_cf in wm_class_cf
                    or q_cf in comm_cf
                    or (len(q_cf) >= 3 and q_cf in haystack)
                ):
                    matched_windows.append(win)
                    if win["pid"]:
                        matched_pids.add(win["pid"])
                    break

        if not matched_windows and not matched_pids:
            proc_map = self._get_process_info_map()
            for pid, info in proc_map.items():
                for q in clean_queries:
                    q_cf = q.casefold()
                    if (
                        q_cf == info["comm"]
                        or info["comm"].startswith(q_cf)
                        or (len(q_cf) >= 4 and f"/{q_cf}" in info["args"])
                    ):
                        matched_pids.add(pid)
                        break

        return matched_windows, list(matched_pids)

    def _wait_until_new_window_or_app_opens(self, query_names, before_win_ids, timeout=8.0):
        start = time.time()
        while time.time() - start < timeout:
            live_now = self.get_live_open_state()
            new_wins = [w for w in live_now if w["window_id"] not in before_win_ids]
            if new_wins:
                return True

            matched_wins, matched_pids = self._match_live_targets(query_names)
            if matched_wins:
                return True
            if matched_pids and (time.time() - start) >= 1.2:
                return True

            time.sleep(0.25)

        _, matched_pids = self._match_live_targets(query_names)
        return bool(matched_pids)

    # =========================================
    # PYAUTOGUI & OCR CLICK & TYPE HELPERS
    # =========================================

    def _click_with_pyautogui(self, x, y, button="left", double=False):
        """Click at (x, y) using the unified Wayland/X11 backend (ydotool/xdotool/pyautogui)."""
        btn = str(button or "left").lower()
        if SCREEN_CONTROL_AVAILABLE:
            return click_xy(x, y, button=btn, double=double)

        if PYAUTOGUI_AVAILABLE:
            try:
                px, py = float(x), float(y)
                pyautogui.moveTo(px, py, duration=0.15)
                time.sleep(0.05)
                pyautogui.click(x=px, y=py, clicks=(2 if double else 1), interval=0.08, button=btn)
                return True, f"Clicked at ({int(px)}, {int(py)}) via pyautogui."
            except Exception as err:
                print(f"[pyautogui] Click error: {err}")

        return False, "No click backend is available."

    def _normalize_atspi_result(self, result, operation):
        if isinstance(result, dict):
            success = bool(result.get("success", False))
            message = (
                result.get("message")
                or result.get("error")
                or f"AT-SPI {operation} completed."
            )
            return success, str(message)

        if isinstance(result, tuple) and len(result) >= 2:
            return bool(result[0]), str(result[1])

        if isinstance(result, bool):
            return result, (
                f"AT-SPI {operation} completed."
                if result else f"AT-SPI {operation} failed."
            )

        return False, f"Unexpected AT-SPI {operation} response."

    def list_ui_elements(self):
        if not self.atspi:
            return False, "AT-SPI is not available.", []

        try:
            result = self.atspi.list_elements()
            if isinstance(result, dict):
                success = bool(result.get("success", False))
                message = result.get("message", "")
                elements = result.get("elements", [])
                if not success:
                    return False, message or "Could not read UI elements.", []
                return True, "UI elements retrieved.", elements
            return False, "Unexpected AT-SPI response.", []
        except Exception as error:
            return False, str(error), []

    def list_ui_elements_result(self):
        success, message, elements = self.list_ui_elements()
        if not success:
            return False, message
        return True, json.dumps(elements, ensure_ascii=False)

    def _extract_ordinal_index(self, text):
        if isinstance(text, int):
            return text if text >= 1 else None

        norm = self.normalize_name(text)
        if not norm:
            return None

        if norm.isdigit():
            val = int(norm)
            return val if val >= 1 else None

        if not re.search(
            r"\b(link|links|result|results|item|one|لينك|اللينك|رابط|الرابط|نتيجة|نتيجه|النتيجة|النتيجه|واحد)\b",
            norm
        ):
            return None

        num_match = re.search(r"\b(\d+)(?:st|nd|rd|th)?\b", norm)
        if num_match:
            val = int(num_match.group(1))
            if val >= 1:
                return val

        ordinals = [
            (1, r"\b(first|اول|أول|الأول|الاول|اولاني|الأولاني)\b"),
            (2, r"\b(second|تاني|ثاني|الثاني|التاني|تانية|ثانية)\b"),
            (3, r"\b(third|تالت|ثالث|الثالث|التالت|تالتة|ثالثة)\b"),
            (4, r"\b(fourth|رابع|الرابع|رابعة|الرابعة)\b"),
            (5, r"\b(fifth|خامس|الخامس|خامسة|الخامسة)\b"),
            (6, r"\b(sixth|سادس|السادس|سادسة|السادسة)\b"),
            (7, r"\b(seventh|سابع|السابع|سابعة|السابعة)\b"),
            (8, r"\b(eighth|تامن|ثامن|الثامن|التامن|تامنة|ثامنة)\b"),
            (9, r"\b(ninth|تاسع|التاسع|تاسعة|التاسعة)\b"),
            (10, r"\b(tenth|عاشر|العاشر|عاشرة|العاشرة)\b"),
        ]
        for idx, pat in ordinals:
            if re.search(pat, norm):
                return idx
        return None

    def click_element(self, data, bypass_confirm=False):
        """
        ينفذ النقر مباشرة بدون طلب permission أو تأكيد إضافي، بالاعتماد على pyautogui.
        """
        if not isinstance(data, dict):
            return False, "Invalid click data."

        element_name = (
            data.get("element_name")
            or data.get("element")
            or data.get("target")
            or data.get("selection")
        )

        click_kind = str(data.get("action") or "").lower()
        button = "right" if "right" in click_kind else "left"
        double = "double" in click_kind

        # 1) النقر في المكان الحالي أو بإحداثيات صريحة
        x = data.get("x")
        y = data.get("y")
        if not element_name or is_here(element_name):
            if x is None or y is None:
                if SCREEN_CONTROL_AVAILABLE:
                    return click_here(button=button, double=double)
                if PYAUTOGUI_AVAILABLE:
                    try:
                        pos = pyautogui.position()
                        return self._click_with_pyautogui(pos.x, pos.y, button=button, double=double)
                    except Exception as error:
                        return False, str(error)
                if self.screen:
                    return self.screen.click_here(button, double)
                return False, "No click backend is available."

        if x is not None and y is not None:
            try:
                px, py = float(x), float(y)
            except (TypeError, ValueError):
                return False, "Invalid coordinates."
            return self._click_with_pyautogui(px, py, button=button, double=double)

        # 1.5) محاولة النقر داخل Firefox DOM مباشرةً (أسرع وأدق في المتصفح)
        if element_name and voxy_actions:
            try:
                ff_mod = voxy_actions._firefox_module()
                if ff_mod:
                    ff_ctrl = ff_mod.get_controller()
                    if ff_ctrl.alive():
                        ff_res = ff_ctrl.click_element(str(element_name), button=button, double=double)
                        if ff_res is not None:
                            return ff_res
            except Exception as error:
                print(f"[Firefox DOM] Click error: {error}")

        # 2) AT-SPI للعناصر المتاحة في شجرة الواجهة
        if element_name and self.atspi and button == "left" and not double:
            try:
                result = self.atspi.click(str(element_name))
                success, message = self._normalize_atspi_result(result, "click")
                if success:
                    return True, message
            except Exception as error:
                print(f"[AT-SPI] Click error: {error}")

        # 3) البحث بالـ OCR ثم النقر مباشرة عبر pyautogui بدون سؤال تأكيد
        if element_name and self.screen:
            cleaned = strip_ui_words(element_name)
            try:
                matches, _ = self.screen.find_text(cleaned)
                from screen_control import pick_match
                match, reason = pick_match(matches)

                if reason == "not_found":
                    ord_idx = self._extract_ordinal_index(element_name)
                    if ord_idx is not None:
                        return self.select_search_result(selection=ord_idx)
                    return False, f"I couldn't find '{element_name}' on the screen."

                if reason == "ambiguous":
                    return False, (
                        f"I found '{element_name}' in more than one place. "
                        "Please say a longer or more specific name."
                    )

                target_x = match["x"] / self.screen.scale
                target_y = match["y"] / self.screen.scale
                ok, message = self._click_with_pyautogui(
                    target_x,
                    target_y,
                    button=button,
                    double=double
                )
                if not ok:
                    return False, message
                return True, f"Clicked '{match['text']}' ({message})."
            except Exception as error:
                return False, str(error)

        return False, f"Could not click '{element_name}'."

    def _type_raw_text(self, text):
        """Type text into the active window using Wayland/X11 unified backend."""
        text_str = str(text)
        if sc_type_text_desktop is not None:
            ok, msg = sc_type_text_desktop(text_str)
            if ok:
                return True, msg

        if PYAUTOGUI_AVAILABLE:
            try:
                if re.search(r"[\u0600-\u06FF]", text_str):
                    if which("xclip"):
                        proc = subprocess.run(
                            ["xclip", "-selection", "clipboard"],
                            input=text_str,
                            text=True,
                            capture_output=True,
                            timeout=5
                        )
                        if proc.returncode == 0:
                            pyautogui.hotkey("ctrl", "v")
                            return True, "Text pasted via pyautogui + clipboard."
                pyautogui.write(text_str, interval=0.02)
                return True, "Text typed via pyautogui."
            except Exception as err:
                print(f"[pyautogui] Type error: {err}")

        if which("wtype") and session_type() == "wayland":
            res = self.run_command(["wtype", "--", text_str], timeout=20)
            if res and res.returncode == 0:
                return True, "Text typed into the focused element."

        return False, "Typing failed."

    def type_text(self, text, element_name=None):
        if text is None:
            return False, "No text provided."

        if element_name:
            if voxy_actions:
                try:
                    ff_mod = voxy_actions._firefox_module()
                    if ff_mod:
                        ff_ctrl = ff_mod.get_controller()
                        if ff_ctrl.alive():
                            ff_res = ff_ctrl.type_into(str(element_name), str(text))
                            if ff_res is not None:
                                return ff_res
                except Exception:
                    pass

            if self.atspi:
                try:
                    result = self.atspi.type_text(str(element_name), str(text))
                    success, message = self._normalize_atspi_result(result, "typing")
                    if success:
                        return True, message
                except Exception:
                    pass

            clicked, click_msg = self.click_element({"target": str(element_name)}, bypass_confirm=True)
            if not clicked:
                return False, f"Could not find input box '{element_name}': {click_msg}"

            time.sleep(0.15)
            ok, type_msg = self._type_raw_text(text)
            if ok:
                return True, f"Typed '{text}' into '{element_name}'."
            return False, type_msg

        return self._type_raw_text(text)

    # =========================================
    # ADAPTIVE SELF-LEARNING WEBSITE RESOLUTION
    # =========================================

    def _load_learned_sites(self):
        try:
            if self.memory_file.exists():
                data = json.loads(self.memory_file.read_text(encoding="utf-8"))
                cleaned = {}
                for k, v in data.items():
                    if isinstance(v, dict) and v.get("url"):
                        cleaned[k] = {"url": v["url"]}
                    elif isinstance(v, str):
                        cleaned[k] = {"url": v}
                return cleaned
        except Exception:
            pass
        return {}

    def _save_learned_sites(self):
        try:
            self.memory_file.parent.mkdir(parents=True, exist_ok=True)
            self.memory_file.write_text(
                json.dumps(self.learned_sites, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
        except Exception:
            pass

    def _read_active_firefox_url_for_domain(self, domain_hint):
        try:
            import lz4.block
        except ImportError:
            lz4 = None

        ff_dir = Path.home() / ".mozilla" / "firefox"
        if not ff_dir.exists() or lz4 is None:
            return None

        clean_hint = re.sub(r"[^a-z0-9]", "", str(domain_hint or "").lower())
        if len(clean_hint) < 3:
            return None

        for recovery_file in ff_dir.glob("*.default*/sessionstore-backups/recovery.jsonlz4"):
            try:
                raw = recovery_file.read_bytes()
                if raw[:8] != b"mozLz40\0":
                    continue
                decompressed = lz4.block.decompress(raw[8:])
                session_data = json.loads(decompressed.decode("utf-8", errors="ignore"))
                for win in session_data.get("windows", []):
                    for tab in win.get("tabs", []):
                        entries = tab.get("entries", [])
                        idx = tab.get("index", len(entries)) - 1
                        if 0 <= idx < len(entries):
                            url = entries[idx].get("url", "")
                            if clean_hint in url.lower() and url.startswith(("http://", "https://")):
                                return url
            except Exception:
                continue
        return None

    def _read_current_firefox_search_query(self):
        try:
            import lz4.block
        except ImportError:
            return None

        ff_dir = Path.home() / ".mozilla" / "firefox"
        if not ff_dir.exists():
            return None

        for recovery_file in ff_dir.glob("*.default*/sessionstore-backups/recovery.jsonlz4"):
            try:
                raw = recovery_file.read_bytes()
                if raw[:8] != b"mozLz40\0":
                    continue
                decompressed = lz4.block.decompress(raw[8:])
                session_data = json.loads(decompressed.decode("utf-8", errors="ignore"))
                for win in session_data.get("windows", []):
                    tabs = win.get("tabs", [])
                    selected_tab_idx = win.get("selected", 1) - 1
                    ordered_tabs = (
                        [tabs[selected_tab_idx]] + tabs
                        if 0 <= selected_tab_idx < len(tabs) else tabs
                    )
                    for tab in ordered_tabs:
                        entries = tab.get("entries", [])
                        idx = tab.get("index", len(entries)) - 1
                        if 0 <= idx < len(entries):
                            url = entries[idx].get("url", "")
                            parsed = urlparse(url)
                            qs = parse_qs(parsed.query)
                            if "q" in qs and qs["q"]:
                                return qs["q"][0]
                            if "search_query" in qs and qs["search_query"]:
                                return qs["search_query"][0]
            except Exception:
                continue
        return None

    def _verify_website(self, url, timeout=4):
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) "
                        "AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
                    )
                },
                method="GET"
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.geturl()
        except urllib.error.HTTPError as error:
            if error.code in (403, 405, 429):
                return url
            return None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None

    def _fetch_top_search_url(self, query):
        urls = self._fetch_search_result_urls(query, limit=1)
        return urls[0] if urls else None

    def _fetch_search_result_urls(self, query, limit=10):
        urls = []
        try:
            ddg_url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
            req = urllib.request.Request(
                ddg_url,
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"}
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
                for raw_u in re.findall(r'uddg=(https?%3A%2F%2F[^&"]+)', html):
                    url = unquote(raw_u)
                    if "duckduckgo.com" not in url and url not in urls:
                        urls.append(url)
                        if len(urls) >= limit:
                            break
        except Exception:
            pass
        return urls

    def _resolve_website(self, website, english_phonetic=None):
        raw_key = self.normalize_name(website)
        phonetic_key = self.normalize_name(english_phonetic) if english_phonetic else ""
        lookup_keys = [k for k in (raw_key, phonetic_key) if k]

        if not lookup_keys:
            return None, "Website name is missing."

        for k in lookup_keys:
            live_ff_url = self._read_active_firefox_url_for_domain(k)
            if live_ff_url and "google.com/search" not in live_ff_url:
                for save_k in lookup_keys:
                    self.learned_sites[save_k] = {"url": live_ff_url}
                self._save_learned_sites()
                return live_ff_url, "learned_login_url"

        if raw_key.startswith(("https://", "http://")):
            self.learned_sites[raw_key] = {"url": raw_key}
            self._save_learned_sites()
            return raw_key, "explicit_url"

        for k in lookup_keys:
            entry = self.learned_sites.get(k)
            if entry and entry.get("url"):
                for save_k in lookup_keys:
                    self.learned_sites[save_k] = {"url": entry["url"]}
                self._save_learned_sites()
                return entry["url"], "learned_direct_url"

        candidate_slug = phonetic_key or raw_key
        resolved_url = None

        if re.match(r"^[a-zA-Z0-9-]+\.[a-zA-Z]{2,}(/.*)?$", candidate_slug):
            verified = self._verify_website("https://" + candidate_slug)
            if verified:
                resolved_url = verified

        if not resolved_url and re.fullmatch(r"[a-zA-Z0-9-]+", candidate_slug):
            slug = candidate_slug.lower()
            for cand in (f"https://www.{slug}.com", f"https://{slug}.com"):
                verified = self._verify_website(cand)
                if verified:
                    resolved_url = verified
                    break

        if not resolved_url:
            resolved_url = self._fetch_top_search_url(english_phonetic or website)

        if resolved_url:
            for save_k in lookup_keys:
                self.learned_sites[save_k] = {"url": resolved_url}
            self._save_learned_sites()
            return resolved_url, "learned_and_opened"

        return "https://www.google.com/search?q=" + quote_plus(website), "google_search"

    def open_multiple_websites_same_window(self, website_actions):
        firefox = which("firefox") or which("firefox-esr")
        if not firefox:
            return False, "Firefox is not installed."

        urls = []
        notes = []
        for act in website_actions:
            site = act.get("target") or act.get("platform")
            phonetic = act.get("english_phonetic")
            url, res = self._resolve_website(site, english_phonetic=phonetic)
            if url:
                urls.append(url)
                notes.append(f"{site} [{res}]")

        if not urls:
            return False, "Could not resolve any of the requested websites."

        try:
            before_ids = {w["window_id"] for w in self.get_live_open_state()}
            cmd = [firefox]
            for u in urls:
                cmd.extend(["--new-tab", u])

            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True
            )
            self._wait_until_new_window_or_app_opens(["firefox"], before_ids, timeout=8.0)
            return True, f"Opened {', '.join(notes)} in the same Firefox window."
        except OSError as error:
            return False, f"Could not open Firefox tabs: {error}"

    # =========================================
    # MAIN EXECUTION
    # =========================================

    def execute_actions(self, command_data, confirm_callback=None, speak_feedback=False):
        if not isinstance(command_data, dict):
            return {"success": False, "message": "Invalid command data.", "results": []}

        allowed, sec_message = self.security.validate_actions(command_data)
        if not allowed:
            output = {
                "success": False,
                "message": sec_message,
                "results": [{"success": False, "message": sec_message}]
            }
            if speak_feedback:
                self._speak_outcome(output, command_data)
            return output

        actions = command_data.get("actions")
        if not isinstance(actions, list) or not actions:
            actions = [command_data]

        valid_actions = [a for a in actions if isinstance(a, dict)]
        if not valid_actions:
            return {"success": False, "message": "No valid actions.", "results": []}

        has_dependency = len(valid_actions) > 1 and any(
            a.get("intent") in (
                "create_structure", "move_item", "copy_item", "delete_item",
                "trash_item", "restore_item", "rename_item", "edit_text_file",
                "annotate_pdf", "click", "click_element", "type_text",
                "type_into_element", "scroll", "mouse_move", "browser_tab",
                "press_key", "confirm_action"
            )
            for a in valid_actions
        )

        website_actions = [a for a in valid_actions if a.get("intent") == "open_website"]
        other_actions = [a for a in valid_actions if a.get("intent") != "open_website"]

        results = []

        if len(website_actions) >= 2:
            ok, msg = self.open_multiple_websites_same_window(website_actions)
            results.append({"success": ok, "intent": "open_website", "message": msg})
            actions_to_run = other_actions
        else:
            actions_to_run = valid_actions

        if not actions_to_run:
            success = all(r.get("success", False) for r in results)
            output = {
                "success": success,
                "message": "All actions completed." if success else "One or more actions failed.",
                "results": results
            }
            if speak_feedback:
                self._speak_outcome(output, command_data)
            return output

        delete_actions = [a for a in actions_to_run if a.get("intent") == "delete_item"]
        if len(delete_actions) >= 2:
            other_run = [a for a in actions_to_run if a.get("intent") != "delete_item"]
            for action_data in other_run:
                res = self.execute_one(action_data, confirm_callback)
                results.append(res)
                if res.get("needs_confirmation") or res.get("needs_clarification"):
                    break
            else:
                results.append(self._run_delete_batch(delete_actions, confirm_callback))
            actions_to_run = []
        elif has_dependency or len(actions_to_run) == 1:
            for action_data in actions_to_run:
                res = self.execute_one(action_data, confirm_callback)
                results.append(res)
                if res.get("needs_confirmation") or res.get("needs_clarification"):
                    break
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(actions_to_run))) as pool:
                futures = [
                    pool.submit(self.execute_one, action_data, confirm_callback)
                    for action_data in actions_to_run
                ]
                for future in futures:
                    results.append(future.result())

        for r in results:
            if r.get("needs_confirmation"):
                output = {
                    "success": False,
                    "needs_confirmation": True,
                    "needs_clarification": True,
                    "message": r.get("message", "Please confirm this action."),
                    "results": results
                }
                if speak_feedback:
                    self._speak_outcome(output, command_data)
                return output

            if r.get("needs_clarification"):
                output = {
                    "success": False,
                    "needs_clarification": True,
                    "message": r.get("message", "Please clarify your choice."),
                    "spoken_feedback": r.get("spoken_feedback"),
                    "pending_candidates": [str(p) for p in self.last_search_candidates],
                    "results": results
                }
                if speak_feedback:
                    self._speak_outcome(output, command_data)
                return output

        success = all(r.get("success", False) for r in results)
        output = {
            "success": success,
            "message": "All actions completed." if success else "One or more actions failed.",
            "results": results
        }
        if len(results) == 1 and isinstance(results[0], dict):
            if results[0].get("spoken_feedback"):
                output["spoken_feedback"] = results[0]["spoken_feedback"]
            if results[0].get("report_path"):
                output["report_path"] = results[0]["report_path"]
        if speak_feedback:
            self._speak_outcome(output, command_data)
        return output

    def _speak_outcome(self, outcome, command_data):
        context = str(
            command_data.get("target")
            or command_data.get("query")
            or command_data.get("response_text")
            or ""
        )
        if outcome.get("needs_confirmation") or outcome.get("needs_clarification"):
            speak_clarification(outcome.get("message"), context=context)
        elif outcome.get("success"):
            speak_success(context=context)
        else:
            speak_error(context=context)

    def execute_one(self, data, confirm_callback=None):
        intent = str(data.get("intent", "unknown")).lower()
        target = data.get("target") or data.get("application") or ""
        query = data.get("query") or target
        action = str(data.get("action") or "").lower()
        phonetic = data.get("english_phonetic")
        symbol_variant = data.get("symbol_variant")

        handlers = {
            "open_application":
                lambda: self.open_application(
                    target,
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "close_application":
                lambda: self.close_application(target, english_phonetic=phonetic),

            "open_website":
                lambda: self.open_website(
                    target or data.get("platform"),
                    english_phonetic=phonetic
                ),

            "search_web":
                lambda: self.search_web(query, data.get("platform")),

            "search_video":
                lambda: self.search_video(query),

            "play_video":
                lambda: self.play_video(
                    query,
                    data.get("platform") or "youtube",
                    data.get("selection")
                ),

            "open_local_file":
                lambda: self.open_local_file(
                    target or query,
                    parent_folder=data.get("parent_folder"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "select_search_result":
                lambda: self.select_search_result(
                    selection=data.get("selection"),
                    parent_hint=data.get("parent_folder") or target,
                    selected_path=data.get("selected_path"),
                    action=action,
                    needs_clarification=data.get("needs_clarification", False),
                    response_text=data.get("response_text"),
                    confirm_callback=confirm_callback,
                    query_hint=data.get("query")
                ),

            "list_directory":
                lambda: self.list_directory(
                    target,
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "click":
                lambda: self.click_element(data),

            "click_element":
                lambda: self.click_element(data),

            "mouse_move":
                lambda: self.move_mouse(data),

            "browser_tab":
                lambda: self.browser_tab(
                    action or "new",
                    target=target or query,
                    url=data.get("url"),
                    mode=data.get("mode")
                ),

            "press_key":
                lambda: self.press_key(
                    data.get("key") or target or action
                ),


            "type_text":
                lambda: self.type_text(
                    data.get("text") or target,
                    data.get("element_name") or data.get("element")
                ),

            "type_into_element":
                lambda: self.type_text(
                    data.get("text"),
                    data.get("element_name") or data.get("element") or target
                ),

            "list_ui_elements":
                lambda: self.list_ui_elements_result(),

            "calculate":
                lambda: (
                    voxy_actions.calculate(self, data.get("text") or target, action)
                    if voxy_actions else (False, "Calculator support is not installed.")
                ),

            "scroll":
                lambda: self.scroll(action, data.get("amount", 4)),

            "go_back":
                lambda: self.browser_key("Alt+Left"),

            "go_forward":
                lambda: self.browser_key("Alt+Right"),

            "go_home":
                lambda: self.browser_key("Alt+Home"),

            "increase_volume":
                lambda: self.change_volume("up", data.get("amount", 5)),

            "decrease_volume":
                lambda: self.change_volume("down", data.get("amount", 5)),

            "set_volume":
                lambda: self.set_volume(data.get("value", 50)),

            "mute":
                lambda: self.mute(True),

            "unmute":
                lambda: self.mute(False),

            "create_structure":
                lambda: self.create_structure(
                    data.get("folder_name"),
                    data.get("file_name"),
                    data.get("content", ""),
                    target,
                    english_phonetic=phonetic
                ),

            "delete_item":
                lambda: self.delete_item(
                    data.get("file_name") or data.get("folder_name") or target,
                    confirm_callback,
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    permanent=bool(data.get("permanent", False))
                ),

            "trash_item":
                lambda: self.delete_item(
                    data.get("file_name") or data.get("folder_name") or target,
                    confirm_callback,
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    permanent=False
                ),

            "restore_item":
                lambda: self.restore_item(
                    data.get("file_name") or data.get("folder_name") or target,
                    destination_path=data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "list_trash":
                lambda: self.list_trash(),

            "move_item":
                lambda: self.move_item(
                    data.get("source_path") or target,
                    data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    parent_folder=data.get("parent_folder")
                ),

            "copy_item":
                lambda: self.copy_item(
                    data.get("source_path") or target,
                    data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    parent_folder=data.get("parent_folder")
                ),

            "rename_item":
                lambda: self.rename_item(
                    data.get("source_path") or target,
                    data.get("new_name") or data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "get_metadata":
                lambda: self.get_metadata(
                    data.get("file_name") or data.get("folder_name") or target,
                    parent_folder=data.get("parent_folder"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "edit_text_file":
                lambda: self.edit_text_file(
                    data.get("file_name") or data.get("source_path") or target,
                    content=data.get("content") if data.get("content") is not None else data.get("text"),
                    action=action or "append",
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "annotate_pdf":
                lambda: self.annotate_pdf(
                    target=data.get("file_name") or target,
                    action=action or "open",
                    color=data.get("color"),
                    mode=data.get("mode"),
                    destination_path=data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "confirm_action":
                lambda: self.confirm_pending_action(action),

            "conversational_response":
                lambda: (True, data.get("response_text", "Okay.")),

            "sales_start_session":
                lambda: self._execute_business_action("start", data),

            "sales_record_purchase":
                lambda: self._execute_business_action("record", data),

            "sales_end_session":
                lambda: self._execute_business_action("end", data),

            "sales_analyze_file":
                lambda: self._execute_business_action("analyze", data),

            "sales_close_report":
                lambda: self._execute_business_action("close_report", data),

            "sales_open_report":
                lambda: self._execute_business_action("open_report", data),

            "sales_open_resource":
                lambda: self._execute_business_action("open_resource", data),

            "sales_continue_session":
                lambda: self._execute_business_action("continue", data),

            "sales_query":
                lambda: self._execute_business_action("query", data),

            "sales_generate_report":
                lambda: self._execute_business_action("generate_report", data),

            "sales_compare_reports":
                lambda: self._execute_business_action("compare_reports", data),
        }

        handler = handlers.get(intent)
        if voxy_actions:
            try:
                handler = voxy_actions.browser_handler(self, intent, data, handler) or handler
            except Exception as error:
                print(f"[Voxy] browser handler skipped: {error}")
        if not handler:
            return {"success": False, "intent": intent, "message": f"Unsupported intent: {intent}"}

        try:
            outcome = handler()
            if isinstance(outcome, dict):
                outcome.setdefault("intent", intent)
                return outcome
            if isinstance(outcome, tuple) and len(outcome) >= 2:
                status_flag, message = outcome[0], outcome[1]
                if status_flag == "confirmation":
                    return {
                        "success": False,
                        "needs_confirmation": True,
                        "needs_clarification": True,
                        "intent": intent,
                        "message": message
                    }
                if status_flag == "clarification":
                    return {
                        "success": False,
                        "needs_clarification": True,
                        "intent": intent,
                        "message": message
                    }
                return {"success": bool(status_flag), "intent": intent, "message": message}
            return {"success": bool(outcome), "intent": intent, "message": ""}
        except Exception as error:
            return {"success": False, "intent": intent, "message": str(error)}

    # =========================================
    # UNIVERSAL VOICE CONFIRMATION HANDLER
    # =========================================

    @property
    def business_mode(self):
        if self._business_mode is None and BusinessModeManager is not None:
            self._business_mode = BusinessModeManager()
        return self._business_mode

    @business_mode.setter
    def business_mode(self, value):
        self._business_mode = value

    def _execute_business_action(self, op, data):
        if self.business_mode is None:
            return {"success": False, "message": "Business & Sales Mode is not available."}

        lang = data.get("detected_language") or "en"
        if op == "start":
            res = self.business_mode.start_sales_session(lang=lang)
        elif op == "record":
            raw_text = data.get("text") or data.get("target") or ""
            res = self.business_mode.record_purchase(raw_text)
        elif op == "end":
            res = self.business_mode.end_sales_session(lang=lang)
        elif op == "analyze":
            res = self.business_mode.analyze_existing_file(
                file_name=data.get("file_name") or data.get("target"),
                selection=data.get("selection"),
                lang=lang,
            )
        elif op == "close_report":
            res = self.business_mode.close_report(lang=lang)
        elif op == "open_report":
            res = self.business_mode.open_report(lang=lang)
        elif op == "open_resource":
            res = self.business_mode.open_resource(
                target=data.get("target") or "",
                file_name=data.get("file_name"),
                lang=lang,
                security_manager=getattr(self, "security_manager", None),
            )
        elif op == "continue":
            res = self.business_mode.continue_sales_session(lang=lang)
        elif op == "query":
            res = self.business_mode.query_sales(
                query=data.get("query") or data.get("text") or "",
                lang=lang,
            )
        elif op == "generate_report":
            res = self.business_mode.generate_sales_report(
                query=data.get("query") or data.get("text") or "",
                lang=lang,
            )
        elif op == "compare_reports":
            res = self.business_mode.generate_comparison_report(
                query=data.get("query") or data.get("text") or "",
                lang=lang,
            )
        else:
            res = {"success": False, "message": f"Unknown business operation: {op}"}

        if self.understanding_engine is not None:
            if hasattr(self.understanding_engine, "set_sales_mode_active"):
                self.understanding_engine.set_sales_mode_active(self.business_mode.active)
            if hasattr(self.understanding_engine, "set_sales_pending_file_selection"):
                self.understanding_engine.set_sales_pending_file_selection(
                    bool(self.business_mode.pending_file_candidates)
                )

        if res.get("report_path") or res.get("accessible_report_path"):
            report_path_obj = Path(res.get("accessible_report_path") or res["report_path"])
            has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
            if self.open_report_in_browser or has_display:
                try:
                    opened, open_msg = self._open_path_with_xdg(report_path_obj)
                except Exception as err:
                    opened, open_msg = False, str(err)
                res["browser_opened"] = bool(opened)
                if not opened:
                    res["browser_open_error"] = open_msg
                    print(f"[BusinessMode] Could not open report in browser: {open_msg}")
                    if lang == "ar":
                        err_note = (
                            f"\nتعذر فتح التقرير تلقائياً في المتصفح ({open_msg}). "
                            f"تم حفظ التقرير في: {report_path_obj}. يمكنك قول 'افتح التقرير' لإعادة المحاولة."
                        )
                    else:
                        err_note = (
                            f"\nCould not open report in browser ({open_msg}). "
                            f"Saved to: {report_path_obj}. Say 'open the report' to try again."
                        )
                    res["message"] = (res.get("message") or "") + err_note
                    if res.get("spoken_feedback"):
                        res["spoken_feedback"] = (
                            res["spoken_feedback"]
                            + (
                                " تعذر فتح المتصفح تلقائياً، لكن التقرير محفوظ ويمكنك طلب فتحه."
                                if lang == "ar"
                                else " Browser could not be opened automatically, but the report is saved."
                            )
                        )
            else:
                res["browser_opened"] = False
                res["browser_open_error"] = "No graphical display (DISPLAY/WAYLAND_DISPLAY) detected."

        return res

    def confirm_pending_action(self, decision):
        payload = self.pending_confirmation_payload
        self.clear_pending_confirmation()

        if payload is None:
            if self.last_search_candidates and str(decision or "").lower() != "confirm":
                self.delete_batch = None
                self._sync_pending_candidates([])
                return True, "تم إلغاء الاختيار."
            return False, "لا يوجد طلب معلق بانتظار التأكيد حالياً."

        if str(decision or "").lower() != "confirm":
            return True, "تم إلغاء العملية."

        kind = payload.get("kind")

        if kind == "delete":
            return self._perform_actual_delete(Path(payload["path"]), permanent=bool(payload.get("permanent", False)))

        if kind == "permanent_delete":
            return self._perform_actual_delete(Path(payload["path"]), permanent=True)

        if kind == "overwrite_create":
            return self._write_file_confirmed(
                Path(payload["path"]),
                payload.get("content", ""),
                overwrite=True
            )

        if kind == "overwrite_copy":
            return self._perform_copy(
                Path(payload["src"]),
                Path(payload["dst"]),
                overwrite=True
            )

        if kind == "overwrite_edit":
            return self._perform_text_edit(
                Path(payload["path"]),
                payload.get("content", ""),
                mode="replace"
            )

        if kind == "overwrite_restore":
            return self._perform_restore_entry(
                payload["entry"],
                Path(payload["dst"]),
                overwrite=True
            )

        if kind == "overwrite_pdf_save":
            return self._send_pdf_command("save", output_path=payload["dst"])

        if kind == "close_app":
            return self.close_application(
                payload["name"],
                english_phonetic=payload.get("english_phonetic"),
                bypass_confirm=True
            )

        if kind == "delete_many":
            done, failed = [], []
            for raw in payload.get("paths", []):
                ok, msg = self._perform_actual_delete(Path(raw), permanent=bool(payload.get("permanent", False)))
                (done if ok else failed).append(msg)
            if failed:
                return False, "\n".join(done + failed)
            return True, f"تم مسح {len(done)} عناصر."

        if kind == "click":
            return self.click_element(payload["data"], bypass_confirm=True)

        if kind == "click_xy":
            return self._click_with_pyautogui(
                payload["x"],
                payload["y"],
                button=payload.get("button", "left"),
                double=payload.get("double", False)
            )

        return False, "Unknown pending confirmation payload."

    # =========================================
    # OPEN & CLOSE APPLICATION / FOLDER
    # =========================================

    def open_application(self, name, english_phonetic=None, symbol_variant=None):
        if not name:
            return False, "Application or website name is missing."

        candidates = self._ordered_candidates(name, english_phonetic)
        launch_cmd = self._find_installed_desktop_app(candidates)

        if launch_cmd:
            bin_name = os.path.basename(launch_cmd[0])
            if bin_name == "ptyxis" and "--new-window" not in launch_cmd:
                launch_cmd.append("--new-window")
            if bin_name in ("firefox", "firefox-esr") and "--marionette" not in launch_cmd:
                try:
                    import voxy_firefox
                    if voxy_firefox.FirefoxController.enabled():
                        launch_cmd.append("--marionette")
                except Exception:
                    pass

            before_ids = {w["window_id"] for w in self.get_live_open_state()}

            try:
                proc = subprocess.Popen(
                    launch_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True
                )
                opened = self._wait_until_new_window_or_app_opens(
                    candidates + [bin_name],
                    before_ids,
                    timeout=8.0
                )
                if opened or proc.poll() == 0:
                    return True, f"Opened {name}."
                return False, f"Launched {name}, but its window did not appear in time."
            except OSError as error:
                return False, f"Could not launch {name}: {error}"

        matched_paths = self._search_with_literal_and_symbol_logic(
            target=name,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5
        )
        if len(matched_paths) == 1:
            return self._open_path_with_xdg(matched_paths[0])
        elif len(matched_paths) > 1:
            self._sync_pending_candidates(matched_paths[:30], operation="open")
            return self._format_disambiguation_prompt(name, self.last_search_candidates, "أفتح")

        return self.open_website(name, english_phonetic=english_phonetic)

    @staticmethod
    def _has_unsaved_draft(win) -> bool:
        cls = (win.get("wm_class") or "").casefold()
        comm = (win.get("comm") or "").casefold()
        args = (win.get("args") or "").casefold()
        if (
            "texteditor" not in cls
            and "text-edit" not in comm
            and "gnome-text-editor" not in args
            and "org.gnome.texteditor" not in args
        ):
            return False
        home = Path.home()
        for folder in (
            home / ".local/share/org.gnome.TextEditor/drafts",
            home / ".var/app/org.gnome.TextEditor/data/org.gnome.TextEditor/drafts",
        ):
            try:
                if folder.is_dir() and any(f.is_file() for f in folder.iterdir()):
                    return True
            except OSError:
                pass
        return False

    @staticmethod
    def _title_looks_unsaved(title: str) -> bool:
        t = (title or "").strip()
        if not t:
            return False
        if re.match(r"^[\*\u25cf\u25e6]", t):
            return True
        if re.search(r"[\*\u25cf\u25e6]\s*(?:[-\u2013\u2014]|$)", t):
            return True
        return bool(re.search(r"\((?:modified)\)|\[(?:modified)\]|unsaved", t, re.I))

    def close_application(self, name, english_phonetic=None, bypass_confirm=False):
        """
        يقفل Voxy أو التطبيقات العادية مباشرة بدون سؤال،
        ويسأل فقط إذا كان هناك تعديل أو مسودة غير محفوظة في ملف/محرر.
        """
        if not name:
            return False, "Application or folder name is missing."

        candidates = self._ordered_candidates(name, english_phonetic)
        matched_windows, matched_pids = self._match_live_targets(candidates)

        if not matched_windows and not matched_pids:
            return False, f"Could not find any open window, folder, or application matching '{name}'."

        is_voxy = any("voxy" in self.normalize_name(c) for c in candidates)

        if not bypass_confirm and not is_voxy:
            has_unsaved = any(
                self._title_looks_unsaved(win.get("title") or "") or self._has_unsaved_draft(win)
                for win in matched_windows
            )
            if not has_unsaved and matched_pids:
                proc_map = self._get_process_info_map()
                for pid in matched_pids:
                    info = proc_map.get(pid, {})
                    pseudo = {"wm_class": "", "comm": info.get("comm", ""), "args": info.get("args", "")}
                    if self._has_unsaved_draft(pseudo):
                        has_unsaved = True
                        break
            if has_unsaved:
                question = f"في شغل مش محفوظ في {name}، متأكدة إنك عايزة تقفلي؟"
                return self._request_voice_confirmation(
                    question,
                    {"kind": "close_app", "name": name, "english_phonetic": english_phonetic}
                )

        if matched_windows:
            for win in matched_windows:
                win_id = win["window_id"]
                if which("wmctrl"):
                    self.run_command(["wmctrl", "-ic", win_id])

            time.sleep(0.8)
            still_open_wins, _ = self._match_live_targets(candidates)
            if not still_open_wins:
                return True, f"Closed {name}."

        _, remaining_pids = self._match_live_targets(candidates)
        if remaining_pids:
            for pid in remaining_pids:
                self.run_command(["kill", "-TERM", pid])
            time.sleep(0.6)

        return True, f"Closed {name}."

    # =========================================
    # FIREFOX & VIDEO PLAYBACK
    # =========================================

    def _focus_browser_window(self, app_hint="firefox"):
        try:
            if which("wmctrl"):
                res = self.run_command(["wmctrl", "-a", app_hint], timeout=2)
                if res and res.returncode == 0:
                    return True
        except Exception:
            pass
        return False

    def open_website(self, website, english_phonetic=None):
        if not website:
            return False, "No website or search term was specified."

        norm_site = self.normalize_name(website)
        if not norm_site.startswith(("http://", "https://")):
            local_app = self._find_installed_desktop_app(
                self._ordered_candidates(website, english_phonetic)
            )
            if local_app:
                return self.open_application(website, english_phonetic=english_phonetic)

        url, resolution = self._resolve_website(website, english_phonetic=english_phonetic)
        if not url:
            return False, "Could not resolve the requested website."

        firefox = which("firefox") or which("firefox-esr")
        if not firefox:
            return False, "Firefox is not installed."

        # Reuse the active Firefox tab when Firefox is already running; any
        # failure falls through to the original launch below (unchanged).
        if voxy_actions:
            try:
                reused = voxy_actions.navigate_active_firefox_tab(self, url)
            except Exception:
                reused = None
            if reused:
                return reused[0], f"{reused[1]} ({resolution})"

        try:
            before_ids = {w["window_id"] for w in self.get_live_open_state()}
            subprocess.Popen(
                [firefox, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True
            )
            self._wait_until_new_window_or_app_opens(["firefox"], before_ids, timeout=6.0)
            time.sleep(0.3)
            self._focus_browser_window("firefox")
            return True, f"Opened {url} in Firefox ({resolution})."
        except OSError as error:
            return False, f"Could not launch Firefox: {error}"

    def browser_navigate(self, url):
        return self.open_website(url)

    def search_web(self, query, platform=None):
        if not query:
            return False, "Search query is missing."

        if not platform:
            local_app = self._find_installed_desktop_app([query])
            if local_app:
                return self.open_application(query)
            if voxy_actions:
                try:
                    ff_mod = voxy_actions._firefox_module()
                    if ff_mod:
                        cur_url = ff_mod.get_controller().current_url()
                        if "youtube.com" in cur_url.lower():
                            platform = "youtube"
                except Exception:
                    pass

        self.last_web_search_query = query
        platform = str(platform or "").lower()
        if platform in ("youtube", "يوتيوب"):
            url = "https://www.youtube.com/results?search_query=" + quote_plus(query)
        elif platform in ("google_images", "images", "صور", "google images"):
            url = "https://www.google.com/search?tbm=isch&q=" + quote_plus(query)
        else:
            url = "https://www.google.com/search?q=" + quote_plus(query)

        return self.browser_navigate(url)

    def search_video(self, query):
        if not query:
            return False, "Video name is missing."

        self.last_video_query = query
        command = ["yt-dlp"] if which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]

        result = self.run_command(
            command + ["--flat-playlist", "--dump-single-json", f"ytsearch10:{query}"],
            timeout=30
        )

        self.last_video_ids = []
        self.last_video_titles = []

        if result and result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
                for entry in payload.get("entries") or []:
                    video_id = entry.get("id")
                    if video_id:
                        self.last_video_ids.append(video_id)
                        self.last_video_titles.append(entry.get("title", ""))
            except (json.JSONDecodeError, AttributeError):
                pass

        url = "https://www.youtube.com/results?search_query=" + quote_plus(query)
        success, message = self.browser_navigate(url)
        return (True, f"Showing YouTube results for {query}.") if success else (False, message)

    def play_video(self, query=None, platform="youtube", selection=None):
        """
        يشغّل الفيديو مباشرة عبر yt-dlp وفتح رابط المشاهدة في Firefox،
        أو بالنقر عبر pyautogui عند تحديد عنوان/ترتيب على الشاشة.
        """
        platform = str(platform or "youtube").lower()
        if platform not in ("youtube", "يوتيوب", ""):
            return False, "Only YouTube playback is supported."

        sel_idx = None
        if selection is not None:
            try:
                val = int(selection)
                if val >= 1:
                    sel_idx = val - 1
            except (ValueError, TypeError):
                sel_idx = None

        if sel_idx is not None and self.last_video_ids and 0 <= sel_idx < len(self.last_video_ids):
            vid_id = self.last_video_ids[sel_idx]
            title = self.last_video_titles[sel_idx] if sel_idx < len(self.last_video_titles) else vid_id
            watch_url = f"https://www.youtube.com/watch?v={vid_id}"
            ok, msg = self.browser_navigate(watch_url)
            return (True, f"Playing '{title}' on YouTube.") if ok else (False, msg)

        search_term = str(query or self.last_video_query or "").strip()
        if not search_term:
            return False, "No video title or selection was provided."

        command = ["yt-dlp"] if which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]
        limit = max(5, (sel_idx + 1) if sel_idx is not None else 1)

        result = self.run_command(
            command + ["--flat-playlist", "--dump-single-json", f"ytsearch{limit}:{search_term}"],
            timeout=25
        )

        if result and result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
                entries = [e for e in (payload.get("entries") or []) if e.get("id")]
                if entries:
                    self.last_video_query = search_term
                    self.last_video_ids = [e["id"] for e in entries]
                    self.last_video_titles = [e.get("title", "") for e in entries]

                    pick = sel_idx if (sel_idx is not None and sel_idx < len(entries)) else 0
                    chosen = entries[pick]
                    watch_url = f"https://www.youtube.com/watch?v={chosen['id']}"
                    ok, msg = self.browser_navigate(watch_url)
                    if ok:
                        return True, f"Playing '{chosen.get('title', search_term)}' on YouTube."
                    return False, msg
            except (json.JSONDecodeError, AttributeError):
                pass

        fallback_url = "https://www.youtube.com/results?search_query=" + quote_plus(search_term)
        return self.browser_navigate(fallback_url)

    # =========================================
    # VOLUME
    # =========================================

    def volume_backend(self):
        if which("wpctl"):
            return "wpctl"
        if which("pactl"):
            return "pactl"
        return None

    def change_volume(self, direction, amount=5):
        backend = self.volume_backend()
        if not backend:
            return False, "No supported volume controller found."

        try:
            amount = max(1, min(100, int(amount)))
        except (ValueError, TypeError):
            amount = 5

        val = f"{amount}%+" if direction == "up" else f"{amount}%-"
        pval = f"+{amount}%" if direction == "up" else f"-{amount}%"

        if backend == "wpctl":
            result = self.run_command(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", val])
        else:
            result = self.run_command(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", pval])

        if result and result.returncode == 0:
            return True, f"Volume {'increased' if direction == 'up' else 'decreased'} by {amount}%."
        return False, "Volume change failed."

    def set_volume(self, value):
        backend = self.volume_backend()
        if not backend:
            return False, "No supported volume controller found."

        try:
            value = max(0, min(100, int(value)))
        except (ValueError, TypeError):
            return False, "Invalid volume percentage."

        if backend == "wpctl":
            result = self.run_command(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{value}%"])
        else:
            result = self.run_command(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{value}%"])

        if result and result.returncode == 0:
            return True, f"Volume set to {value}%."
        return False, "Could not set volume."

    def mute(self, enabled=True):
        backend = self.volume_backend()
        if not backend:
            return False, "No supported volume controller found."

        value = "1" if enabled else "0"
        if backend == "wpctl":
            result = self.run_command(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", value])
        else:
            result = self.run_command(["pactl", "set-sink-mute", "@DEFAULT_AUDIO_SINK@", value])

        if result and result.returncode == 0:
            return True, "Volume muted." if enabled else "Volume unmuted."
        return False, "Could not change mute state."

    # =========================================
    # HOME SCOPE, TRASH & BILINGUAL FILE SEARCH
    # =========================================

    def _home_root(self) -> Path:
        return self.security.home

    def _trash_paths(self):
        home = self._home_root()
        trash_root = home / ".local" / "share" / "Trash"
        files_dir = trash_root / "files"
        info_dir = trash_root / "info"
        index_file = home / ".local" / "share" / "voxy" / "trash_index.json"
        return files_dir, info_dir, index_file

    def _pdf_cmd_file(self) -> Path:
        return self._home_root() / ".local" / "share" / "voxy" / "pdf_annotator_cmd.json"

    def _resolve_folder_path(self, folder_name, english_phonetic=None):
        home = self._home_root()
        candidates = self.name_resolver.english_candidates(folder_name, english_phonetic=english_phonetic)
        if not candidates:
            return home

        for cand in candidates:
            if cand.casefold() in ("home", "هوم", "الهوم"):
                return home

            ok, resolved = self.security._inside_home(cand, must_exist=False)
            if ok and resolved is not None:
                if resolved.exists() and not self.security._is_hidden(resolved):
                    return resolved

            try:
                norm_cand = normalize_text(cand)
                for entry in home.iterdir():
                    if entry.is_dir() and not entry.name.startswith("."):
                        resolved_entry = entry.resolve()
                        try:
                            resolved_entry.relative_to(home)
                        except ValueError:
                            continue
                        if normalize_text(entry.name) == norm_cand:
                            return resolved_entry
            except OSError:
                pass

        # Arabic fallback check on existing top-level folders in Home
        for ar_cand in self.name_resolver.arabic_fallback_candidates(folder_name, english_phonetic=english_phonetic):
            norm_ar = normalize_text(ar_cand)
            try:
                for entry in home.iterdir():
                    if entry.is_dir() and not entry.name.startswith("."):
                        resolved_entry = entry.resolve()
                        try:
                            resolved_entry.relative_to(home)
                        except ValueError:
                            continue
                        if normalize_text(entry.name) == norm_ar:
                            return resolved_entry
            except OSError:
                pass

        preferred = english_phonetic or folder_name
        ok, resolved = self.security._inside_home(str(preferred).strip(), must_exist=False)
        if not ok or resolved is None or self.security._is_hidden(resolved):
            return None
        return resolved

    def _resolve_explicit_home_queries(self, clean_queries, search_root, only_dirs=False, only_files=False):
        """Handle explicit paths (e.g. 'Downloads/a.txt', '../etc', '/etc/passwd') safely inside Home."""
        home = self._home_root()
        base = (search_root or home).resolve()
        explicit_hits = []
        blocked_explicit = False

        for q in clean_queries:
            if not (self.security._looks_like_path(q) or os.sep in q or "/" in q or "\\" in q):
                continue
            cand_path = Path(q).expanduser()
            if not cand_path.is_absolute():
                cand_path = base / cand_path
            ok, resolved, _ = self.security.validate_path_inside_home(cand_path, must_exist=True, allow_hidden=False)
            if not ok:
                blocked_explicit = True
                continue
            if only_dirs and not resolved.is_dir():
                continue
            if only_files and resolved.is_dir():
                continue
            if resolved not in explicit_hits:
                explicit_hits.append(resolved)

        return explicit_hits, blocked_explicit

    def _fast_search_candidates(
        self,
        query_names,
        search_root=None,
        max_depth=5,
        only_dirs=False,
        only_files=False
    ):
        home = self._home_root()
        root = (search_root or home).resolve()
        try:
            root.relative_to(home)
        except ValueError:
            return [], []

        clean_queries = [
            str(q).strip().rstrip("/") for q in query_names
            if q and str(q).strip()
        ]

        if not clean_queries or not root.exists():
            return [], []

        for q in clean_queries:
            if q.casefold() in ("home", "هوم", "الهوم"):
                return [home], []

        explicit_hits, blocked_explicit = self._resolve_explicit_home_queries(
            clean_queries, root, only_dirs=only_dirs, only_files=only_files
        )
        if explicit_hits:
            return explicit_hits, []
        if blocked_explicit and all(self.security._looks_like_path(q) for q in clean_queries):
            return [], []

        exact_matches = []
        fuzzy_matches = []
        seen_paths = set()

        norm_targets = {normalize_text(Path(q).name) for q in clean_queries}
        compact_targets = {compact_text(Path(q).name) for q in clean_queries}

        for current, dirs, files in os.walk(root, followlinks=False):
            rel_parts = Path(current).relative_to(root).parts
            if len(rel_parts) >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = [
                    d for d in dirs
                    if not d.startswith(".") and d not in self.SKIP_DIRS
                ]

            items_to_check = []
            if not only_files:
                items_to_check.extend(dirs)
            if not only_dirs:
                items_to_check.extend(files)

            for item in items_to_check:
                if item.startswith("."):
                    continue
                try:
                    full_path = (Path(current) / item).resolve()
                    full_path.relative_to(home)
                except (OSError, RuntimeError, ValueError):
                    continue
                if self.security._is_hidden(full_path):
                    continue

                p_str = str(full_path)
                if p_str in seen_paths:
                    continue

                item_norm = normalize_text(item)
                item_compact = compact_text(item)
                stem_norm = normalize_text(Path(item).stem)

                if (
                    item_norm in norm_targets
                    or (not only_dirs and stem_norm in norm_targets)
                    or item_compact in compact_targets
                ):
                    exact_matches.append(full_path)
                    seen_paths.add(p_str)
                    continue

                is_similar = False
                for nt in norm_targets:
                    if len(nt) >= 3 and (nt in item_norm or item_norm in nt):
                        is_similar = True
                        break
                    ratio = difflib.SequenceMatcher(None, nt, item_norm).ratio()
                    if ratio >= 0.72:
                        is_similar = True
                        break

                if is_similar:
                    fuzzy_matches.append(full_path)
                    seen_paths.add(p_str)

        exact_matches.sort(key=lambda p: (len(p.parts), str(p)))
        fuzzy_matches.sort(key=lambda p: (len(p.parts), str(p)))
        return exact_matches, fuzzy_matches

    def _search_with_literal_and_symbol_logic(
        self,
        target,
        english_phonetic=None,
        symbol_variant=None,
        search_root=None,
        max_depth=5,
        only_dirs=False,
        only_files=False
    ):
        # Stage 1: English / normalized / phonetic / symbol matching inside Home
        english_queries = self.name_resolver.english_candidates(
            target, english_phonetic=english_phonetic
        )

        literal_matches = []
        for cand in english_queries:
            exact, _ = self._fast_search_candidates(
                [cand],
                search_root=search_root,
                max_depth=max_depth,
                only_dirs=only_dirs,
                only_files=only_files
            )
            if exact:
                literal_matches = exact
                break

        symbol_matches = []
        if symbol_variant and str(symbol_variant).strip():
            sym_clean = str(symbol_variant).strip()
            if sym_clean.casefold() not in {c.casefold() for c in english_queries}:
                sym_exact, _ = self._fast_search_candidates(
                    [sym_clean],
                    search_root=search_root,
                    max_depth=max_depth,
                    only_dirs=only_dirs,
                    only_files=only_files
                )
                symbol_matches = sym_exact

        if literal_matches and symbol_matches:
            merged = []
            seen = set()
            for p in literal_matches + symbol_matches:
                p_str = str(p.resolve())
                if p_str not in seen:
                    seen.add(p_str)
                    merged.append(p)
            return merged

        if literal_matches:
            return literal_matches

        if symbol_matches:
            return symbol_matches

        all_stage1 = list(english_queries)
        if symbol_variant and str(symbol_variant).strip():
            all_stage1.append(str(symbol_variant).strip())
        _, fuzzy_stage1 = self._fast_search_candidates(
            all_stage1,
            search_root=search_root,
            max_depth=max_depth,
            only_dirs=only_dirs,
            only_files=only_files
        )
        if fuzzy_stage1:
            return fuzzy_stage1

        # Stage 2: Arabic-script transliteration fallback inside Home
        # Skip transliteration fallback when user gave an explicit path escaping Home.
        if self.security._looks_like_path(str(target or "")):
            ok_path, _ = self.security._inside_home(str(target), must_exist=False)
            if not ok_path:
                return []

        arabic_queries = self.name_resolver.arabic_fallback_candidates(
            target, english_phonetic=english_phonetic
        )
        if arabic_queries:
            ar_exact, ar_fuzzy = self._fast_search_candidates(
                arabic_queries,
                search_root=search_root,
                max_depth=max_depth,
                only_dirs=only_dirs,
                only_files=only_files
            )
            if ar_exact:
                return ar_exact
            if ar_fuzzy:
                return ar_fuzzy

        return []

    def _open_path_with_xdg(self, path_obj):
        allowed, resolved, msg = self.security.validate_path_inside_home(path_obj, must_exist=True, allow_hidden=False)
        if not allowed:
            return False, msg

        opener = which("xdg-open")
        if not opener:
            return False, "xdg-open is not installed."
        try:
            before_ids = {w["window_id"] for w in self.get_live_open_state()}
            proc = subprocess.Popen(
                [opener, str(resolved)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True
            )
            time.sleep(0.25)
            ret = proc.poll()
            if ret is not None and ret != 0:
                err_out = ""
                try:
                    err_out = (proc.stderr.read() or b"").decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                return False, f"xdg-open exited with code {ret}" + (f": {err_out}" if err_out else "")
            if resolved.is_dir():
                self._wait_until_new_window_or_app_opens([resolved.name, "nautilus", "thunar", "dolphin"], before_ids, timeout=4.0)
            return True, f"Opened {resolved}"
        except OSError as error:
            return False, str(error)

    def _format_disambiguation_prompt(self, target, candidates, action_verb="أفتح"):
        lines = []
        for i, p in enumerate(candidates, 1):
            full_path = str(p.resolve())
            kind = "Folder" if p.is_dir() else "File"
            lines.append(f"{i}. {full_path}  [{kind}]")

        msg = (
            f"لقيت {len(candidates)} مسارات لـ '{target}'، تحبي {action_verb} أنهي واحد؟\n"
            + "\n".join(lines)
            + "\n(تقدري تختاري بالرقم، باسم الفولدر، بنوع الملف، أو الكابيتال/سمول)"
        )
        return "clarification", msg

    # =========================================
    # FILE OPERATIONS
    # =========================================

    def open_local_file(self, target, parent_folder=None, english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "File or folder name is missing."

        self._sync_pending_candidates([])

        if parent_folder:
            parent_matches = self._search_with_literal_and_symbol_logic(
                target=parent_folder,
                max_depth=3,
                only_dirs=True
            )
            if len(parent_matches) == 1 and parent_matches[0].is_dir():
                parent_path = parent_matches[0]
                matches = self._search_with_literal_and_symbol_logic(
                    target=target,
                    english_phonetic=english_phonetic,
                    symbol_variant=symbol_variant,
                    search_root=parent_path,
                    max_depth=2
                )
                if len(matches) == 1:
                    return self._open_path_with_xdg(matches[0])
                elif len(matches) > 1:
                    self._sync_pending_candidates(matches[:30], operation="open")
                    return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح")
                else:
                    return False, f"الملف أو الفولدر '{target}' غير موجود داخل '{parent_path}'."

        matches = self._search_with_literal_and_symbol_logic(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5
        )

        if not matches:
            return False, f"الملف أو الفولدر '{target}' غير موجود على الجهاز."

        if len(matches) == 1:
            return self._open_path_with_xdg(matches[0])

        self._sync_pending_candidates(matches[:30], operation="open")
        return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح")

    def list_directory(self, target, english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Folder path is missing."

        self._sync_pending_candidates([])

        matches = self._search_with_literal_and_symbol_logic(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5,
            only_dirs=True
        )

        if not matches:
            return False, f"الفولدر '{target}' غير موجود على الجهاز."

        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="list")
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أعرض محتويات")

        return self._execute_list_on_path(matches[0])

    def _execute_list_on_path(self, folder: Path):
        home = self._home_root()
        try:
            folder = folder.resolve(strict=True)
            if home != folder and home not in folder.parents:
                return False, "Access outside your Home folder is not allowed."

            if not folder.is_dir():
                return False, "The requested path is not a folder."

            items = sorted(folder.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
            self._append_and_open_auto_save(folder, items)

            if not items:
                return True, f"الفولدر '{folder}' فاضي (تم تسجيله في auto_save.txt)."

            lines = [
                f"{'[Folder]' if item.is_dir() else '[File]'} {item.name}"
                for item in items
            ]
            return True, f"تم حفظ وعرض محتويات {folder} في auto_save.txt:\n" + "\n".join(lines)

        except FileNotFoundError:
            return False, "Folder not found."
        except OSError as error:
            return False, str(error)

    def delete_item(self, target, confirm_callback=None, english_phonetic=None, symbol_variant=None, permanent=False):
        if not target:
            return False, "Target is missing."

        self.delete_batch = None
        self._sync_pending_candidates([])

        matches = self._search_with_literal_and_symbol_logic(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5
        )

        if not matches:
            return False, f"الملف أو الفولدر '{target}' غير موجود على الجهاز."

        if len(matches) > 1:
            self._sync_pending_candidates(
                matches[:30],
                operation="delete",
                extra={"confirm_callback": confirm_callback, "permanent": bool(permanent)}
            )
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أمسح")

        return self._execute_delete_on_path(matches[0], confirm_callback, permanent=bool(permanent))

    def _run_delete_batch(self, delete_actions, confirm_callback=None):
        self.delete_batch = {"paths": [], "notes": [], "queue": list(delete_actions)}
        status, message = self._advance_delete_batch(confirm_callback)
        if status == "confirmation":
            return {"success": False, "needs_confirmation": True, "needs_clarification": True,
                    "intent": "delete_item", "message": message}
        if status == "clarification":
            return {"success": False, "needs_clarification": True,
                    "intent": "delete_item", "message": message}
        return {"success": bool(status), "intent": "delete_item", "message": message}

    def _advance_delete_batch(self, confirm_callback=None):
        batch = self.delete_batch
        while batch and batch["queue"]:
            data = batch["queue"].pop(0)
            target = data.get("file_name") or data.get("folder_name") or data.get("target")
            matches = self._search_with_literal_and_symbol_logic(
                target=target,
                english_phonetic=data.get("english_phonetic"),
                symbol_variant=data.get("symbol_variant"),
                max_depth=5
            )
            if not matches:
                batch["notes"].append(f"'{target}' غير موجود على الجهاز.")
                continue
            if len(matches) > 1:
                self._sync_pending_candidates(
                    matches[:30], operation="delete",
                    extra={"confirm_callback": confirm_callback}
                )
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أمسح")
            self._batch_add_path(matches[0])
        return self._finish_delete_batch()

    def _batch_add_path(self, path):
        batch = self.delete_batch
        allowed, resolved_path, sec_msg = self.security.validate_delete_target(path)
        if not allowed:
            batch["notes"].append(f"{Path(str(path)).name}: {sec_msg}")
            return
        home = self._home_root()
        protected = {home} | {
            home / name for name in (
                "Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos"
            )
        }
        parent = resolved_path.parent.resolve()
        if (parent != home and home not in parent.parents) or resolved_path in protected:
            batch["notes"].append(f"{resolved_path.name}: This item cannot be deleted.")
            return
        if resolved_path not in batch["paths"]:
            batch["paths"].append(resolved_path)

    def _finish_delete_batch(self):
        batch, self.delete_batch = self.delete_batch, None
        paths = list(batch["paths"])
        paths = [p for p in paths if not any(o != p and o in p.parents for o in paths)]
        notes = "\n".join(batch["notes"])
        if not paths:
            return False, notes or "مفيش حاجة تتمسح."
        listing = "\n".join(f"{i}. {p}" for i, p in enumerate(paths, 1))
        question = f"متأكدة إنك عايزة تمسحي {len(paths)} عناصر:\n{listing}\n"
        if notes:
            question += f"(اتخطيت:\n{notes})\n"
        question += "(قولي موافقة / تمام للتأكيد، أو إلغاء للتراجع)"
        return self._request_voice_confirmation(
            question, {"kind": "delete_many", "paths": [str(p) for p in paths], "permanent": False}
        )

    def _execute_delete_on_path(self, path: Path, confirm_callback=None, permanent=False):
        allowed, resolved_path, sec_msg = self.security.validate_delete_target(path)
        if not allowed:
            return False, sec_msg

        home = self._home_root()
        parent = resolved_path.parent.resolve()

        protected = {home} | {
            home / name for name in (
                "Desktop", "Documents", "Downloads",
                "Pictures", "Music", "Videos"
            )
        }

        if (parent != home and home not in parent.parents) or resolved_path in protected:
            return False, "This item cannot be deleted."

        if permanent:
            return self._request_voice_confirmation(
                f"تحذير: الحذف النهائي لا يمكن التراجع عنه.\nمتأكدة إنك عايزة تمسحي نهائياً:\n{resolved_path}\n(قولي موافقة / تمام للتأكيد، أو إلغاء للتراجع)",
                {"kind": "permanent_delete", "path": str(resolved_path)}
            )

        return self._request_voice_confirmation(
            f"متأكدة إنك عايزة تنقلي إلى سلة المهملات (Trash):\n{resolved_path}\n(قولي موافقة / تمام للتأكيد، أو إلغاء للتراجع)",
            {"kind": "delete", "path": str(resolved_path), "permanent": False}
        )

    def _load_trash_index(self):
        _, _, index_file = self._trash_paths()
        try:
            if index_file.exists():
                data = json.loads(index_file.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        return []

    def _save_trash_index(self, entries):
        _, _, index_file = self._trash_paths()
        index_file.parent.mkdir(parents=True, exist_ok=True)
        index_file.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")

    def _move_to_managed_trash(self, resolved_path: Path):
        files_dir, info_dir, _ = self._trash_paths()
        files_dir.mkdir(parents=True, exist_ok=True)
        info_dir.mkdir(parents=True, exist_ok=True)

        base_name = resolved_path.name
        trash_name = base_name
        counter = 1
        while (files_dir / trash_name).exists() or (info_dir / f"{trash_name}.trashinfo").exists():
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            trash_name = f"{stem}_{int(time.time())}_{counter}{suffix}"
            counter += 1

        dest_in_trash = files_dir / trash_name
        deleted_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        info_path = info_dir / f"{trash_name}.trashinfo"
        encoded_orig = quote_plus(str(resolved_path), safe="/")
        info_content = f"[Trash Info]\nPath={encoded_orig}\nDeletionDate={deleted_at}\n"

        shutil.move(str(resolved_path), str(dest_in_trash))
        info_path.write_text(info_content, encoding="utf-8")

        entries = self._load_trash_index()
        entries.append({
            "trash_name": trash_name,
            "original_name": resolved_path.name,
            "original_path": str(resolved_path),
            "trash_file": str(dest_in_trash),
            "info_file": str(info_path),
            "deleted_at": deleted_at,
            "is_dir": dest_in_trash.is_dir(),
        })
        self._save_trash_index(entries)
        return True, f"Moved {resolved_path} to Trash."

    def _perform_actual_delete(self, path: Path, permanent=False):
        allowed, resolved_path, sec_msg = self.security.validate_delete_target(path)
        if not allowed:
            return False, sec_msg

        try:
            if not permanent:
                return self._move_to_managed_trash(resolved_path)

            if resolved_path.is_symlink() or resolved_path.is_file():
                resolved_path.unlink()
            else:
                shutil.rmtree(resolved_path)

            return True, f"Permanently deleted {resolved_path}."

        except OSError as error:
            return False, str(error)

    def _collect_trash_entries(self):
        files_dir, info_dir, _ = self._trash_paths()
        entries = self._load_trash_index()
        by_name = {e.get("trash_name"): e for e in entries if e.get("trash_name")}

        if files_dir.exists():
            for item in files_dir.iterdir():
                if item.name in by_name:
                    continue
                orig_path = ""
                deleted_at = ""
                info_p = info_dir / f"{item.name}.trashinfo"
                if info_p.exists():
                    for line in info_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if line.startswith("Path="):
                            orig_path = unquote(line.split("=", 1)[1].strip())
                        elif line.startswith("DeletionDate="):
                            deleted_at = line.split("=", 1)[1].strip()
                if orig_path:
                    ok_orig, _ = self.security._inside_home(orig_path, must_exist=False)
                    if ok_orig:
                        by_name[item.name] = {
                            "trash_name": item.name,
                            "original_name": Path(orig_path).name or item.name,
                            "original_path": orig_path,
                            "trash_file": str(item),
                            "info_file": str(info_p) if info_p.exists() else "",
                            "deleted_at": deleted_at,
                            "is_dir": item.is_dir(),
                        }

        valid = [e for e in by_name.values() if Path(e["trash_file"]).exists()]
        return valid

    def list_trash(self):
        entries = self._collect_trash_entries()
        if not entries:
            return True, "سلة المهملات (Trash) فارغة."
        lines = []
        for i, e in enumerate(entries, 1):
            kind = "Folder" if e.get("is_dir") else "File"
            lines.append(f"{i}. {e['original_name']} [{kind}] -> {e['original_path']} (deleted {e.get('deleted_at', '')})")
        return True, "محتويات سلة المهملات (Trash):\n" + "\n".join(lines)

    def restore_item(self, target, destination_path=None, english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Restore target is missing."

        self._sync_pending_candidates([])
        entries = self._collect_trash_entries()
        if not entries:
            return False, "سلة المهملات فارغة، لا توجد عناصر للاسترجاع."

        # Stage 1: English / normalized matching, Stage 2: Arabic fallback matching
        stage1 = self.name_resolver.english_candidates(
            target, english_phonetic=english_phonetic
        )
        if symbol_variant:
            stage1.append(str(symbol_variant).strip())

        def match_entries(queries):
            q_norms = {normalize_text(Path(q).name) for q in queries if q}
            q_compacts = {compact_text(Path(q).name) for q in queries if q}
            exact, fuzzy = [], []
            for e in entries:
                name = e.get("original_name") or Path(e["trash_file"]).name
                n_norm = normalize_text(name)
                n_comp = compact_text(name)
                s_norm = normalize_text(Path(name).stem)
                if n_norm in q_norms or s_norm in q_norms or n_comp in q_compacts:
                    exact.append(e)
                elif any((len(qn) >= 3 and (qn in n_norm or n_norm in qn)) or difflib.SequenceMatcher(None, qn, n_norm).ratio() >= 0.72 for qn in q_norms):
                    fuzzy.append(e)
            return exact or fuzzy

        matched = match_entries(stage1)
        if not matched:
            ar_cands = self.name_resolver.arabic_fallback_candidates(target, english_phonetic=english_phonetic)
            if ar_cands:
                matched = match_entries(ar_cands)

        if not matched:
            return False, f"العنصر '{target}' غير موجود في سلة المهملات."

        if len(matched) > 1:
            trash_map = {str(Path(e["trash_file"]).resolve()): e for e in matched[:30]}
            self._sync_pending_candidates(
                [Path(e["trash_file"]).resolve() for e in matched[:30]],
                operation="restore",
                extra={"trash_map": trash_map, "destination_path": destination_path}
            )
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أسترجع")

        return self._execute_restore_entry(matched[0], destination_path=destination_path)

    def _execute_restore_entry(self, entry: dict, destination_path=None):
        if destination_path:
            dst_folder = self._resolve_folder_path(destination_path)
            if dst_folder is None:
                return False, "Restore destination must be inside your Home folder."
            if dst_folder.exists() and dst_folder.is_dir():
                dst = dst_folder / entry["original_name"]
            else:
                dst = dst_folder
        else:
            dst = Path(entry["original_path"])

        ok, resolved_dst, msg = self.security.validate_path_inside_home(dst, must_exist=False, allow_hidden=False)
        if not ok:
            return False, msg

        if resolved_dst.exists() or resolved_dst.is_symlink():
            return self._request_voice_confirmation(
                f"العنصر '{resolved_dst}' موجود بالفعل. هل تريدين استبداله بالنسخة المسترجعة؟",
                {"kind": "overwrite_restore", "entry": entry, "dst": str(resolved_dst)}
            )

        return self._perform_restore_entry(entry, resolved_dst, overwrite=False)

    def _perform_restore_entry(self, entry: dict, resolved_dst: Path, overwrite=False):
        ok, final_dst, msg = self.security.validate_path_inside_home(resolved_dst, must_exist=False, allow_hidden=False)
        if not ok:
            return False, msg

        trash_file = Path(entry["trash_file"])
        if not trash_file.exists():
            return False, "Trashed item no longer exists."

        try:
            if final_dst.exists() or final_dst.is_symlink():
                if not overwrite:
                    return False, f"'{final_dst}' already exists."
                if final_dst.is_dir() and not final_dst.is_symlink():
                    shutil.rmtree(final_dst)
                else:
                    final_dst.unlink()

            final_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(trash_file), str(final_dst))

            info_p = Path(entry.get("info_file") or "")
            if info_p.is_file():
                info_p.unlink(missing_ok=True)

            entries = [e for e in self._load_trash_index() if e.get("trash_name") != entry.get("trash_name")]
            self._save_trash_index(entries)
            return True, f"Restored {entry['original_name']} to {final_dst}."
        except OSError as error:
            return False, str(error)

    def move_item(self, source_path, destination_path, english_phonetic=None, symbol_variant=None, parent_folder=None):
        if not source_path or not destination_path:
            return False, "Source or destination path is missing."

        self._sync_pending_candidates([])

        search_root = None
        if parent_folder:
            p_matches = self._search_with_literal_and_symbol_logic(
                target=parent_folder, max_depth=4, only_dirs=True
            )
            if len(p_matches) == 1:
                search_root = p_matches[0]

        src_matches = self._search_with_literal_and_symbol_logic(
            target=source_path,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            search_root=search_root,
            max_depth=5
        )

        if not src_matches:
            return False, f"العنصر '{source_path}' غير موجود على الجهاز."

        if len(src_matches) > 1:
            self._sync_pending_candidates(
                src_matches[:30],
                operation="move",
                extra={"destination_path": destination_path}
            )
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أنقل")

        return self._execute_move_on_path(src_matches[0], destination_path)

    def _execute_move_on_path(self, source_resolved: Path, destination_path: str):
        dst_matches = self._search_with_literal_and_symbol_logic(
            target=destination_path,
            max_depth=5,
            only_dirs=True
        )
        if not dst_matches:
            return False, f"الفولدر الوجهة '{destination_path}' غير موجود على الجهاز."

        destination_resolved = dst_matches[0].resolve()
        ok, src, dst, sec_msg = self.security.validate_move_target(source_resolved, destination_resolved)
        if not ok:
            return False, sec_msg

        try:
            new_path = dst / src.name
            if new_path.exists() or new_path.is_symlink():
                return False, "An item with the same name already exists."

            shutil.move(str(src), str(new_path))
            return True, f"Moved {src} to {new_path}."

        except FileNotFoundError:
            return False, "Source or destination was not found."
        except OSError as error:
            return False, str(error)

    def copy_item(self, source_path, destination_path, english_phonetic=None, symbol_variant=None, parent_folder=None):
        if not source_path or not destination_path:
            return False, "Source or destination path is missing."

        self._sync_pending_candidates([])

        search_root = None
        if parent_folder:
            p_matches = self._search_with_literal_and_symbol_logic(
                target=parent_folder, max_depth=4, only_dirs=True
            )
            if len(p_matches) == 1:
                search_root = p_matches[0]

        src_matches = self._search_with_literal_and_symbol_logic(
            target=source_path,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            search_root=search_root,
            max_depth=5
        )

        if not src_matches:
            return False, f"العنصر '{source_path}' غير موجود على الجهاز."

        if len(src_matches) > 1:
            self._sync_pending_candidates(
                src_matches[:30],
                operation="copy",
                extra={"destination_path": destination_path}
            )
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أنسخ")

        return self._execute_copy_on_path(src_matches[0], destination_path)

    def _execute_copy_on_path(self, source_resolved: Path, destination_path: str):
        # First try matching an existing destination folder anywhere inside Home
        dst_matches = self._search_with_literal_and_symbol_logic(
            target=destination_path,
            max_depth=5,
            only_dirs=True
        )
        if dst_matches:
            dest_candidate = dst_matches[0]
        else:
            # Support explicit file destination path like "Documents/copy_name.txt"
            dest_candidate = self._resolve_folder_path(destination_path)
            if dest_candidate is None:
                return False, "Destination must be inside your Home folder."
            if not dest_candidate.parent.exists() or not dest_candidate.parent.is_dir():
                return False, f"الفولدر الوجهة '{destination_path}' غير موجود على الجهاز."

        ok, src, dst_final, sec_msg = self.security.validate_copy_target(
            source_resolved, dest_candidate, overwrite=False
        )
        if not ok:
            if dst_final is not None and (dst_final.exists() or dst_final.is_symlink()):
                return self._request_voice_confirmation(
                    f"العنصر '{dst_final}' موجود بالفعل. هل تريدين استبداله بالنسخة المنسوخة؟",
                    {"kind": "overwrite_copy", "src": str(src), "dst": str(dst_final)}
                )
            return False, sec_msg

        return self._perform_copy(src, dst_final, overwrite=False)

    def _perform_copy(self, source_path: Path, dest_path: Path, overwrite=False):
        ok, src, dst_final, sec_msg = self.security.validate_copy_target(
            source_path, dest_path, overwrite=overwrite, target_is_final=True
        )
        if not ok:
            return False, sec_msg

        try:
            dst_final.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                if dst_final.exists() and overwrite:
                    shutil.rmtree(dst_final)
                shutil.copytree(str(src), str(dst_final), symlinks=False)
            else:
                if dst_final.is_symlink() and overwrite:
                    dst_final.unlink()
                shutil.copy2(str(src), str(dst_final))
            return True, f"Copied {src} to {dst_final}."
        except OSError as error:
            return False, str(error)

    def rename_item(self, source_path, new_name, english_phonetic=None, symbol_variant=None):
        if not source_path or not new_name:
            return False, "Current name or new name is missing."

        self._sync_pending_candidates([])

        matches = self._search_with_literal_and_symbol_logic(
            target=source_path,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5
        )

        if not matches:
            return False, f"العنصر '{source_path}' غير موجود على الجهاز."

        if len(matches) > 1:
            self._sync_pending_candidates(
                matches[:30],
                operation="rename",
                extra={"new_name": new_name}
            )
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أغير اسم")

        return self._execute_rename_on_path(matches[0], new_name)

    def _execute_rename_on_path(self, source_resolved: Path, new_name: str):
        ok, src, sec_msg = self.security.validate_path_inside_home(
            source_resolved, must_exist=True, allow_hidden=False
        )
        if not ok:
            return False, sec_msg
        if self.security._is_protected(src):
            return False, "This folder is protected and cannot be renamed."

        clean_new_name = Path(str(new_name).strip()).name
        if not clean_new_name or clean_new_name.startswith("."):
            return False, "Invalid new name."
        ext_err = self.security._check_extension(clean_new_name, "new name")
        if ext_err:
            return False, ext_err

        try:
            target_path = src.parent / clean_new_name
            if target_path.exists() or target_path.is_symlink():
                return False, f"يوجد بالفعل عنصر باسم '{clean_new_name}' في نفس المسار."

            src.rename(target_path)
            return True, f"Renamed '{src}' to '{target_path}'."
        except OSError as error:
            return False, str(error)

    def get_metadata(self, target, parent_folder=None, english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Target is missing."

        self._sync_pending_candidates([])
        search_root = None
        if parent_folder:
            p_matches = self._search_with_literal_and_symbol_logic(
                target=parent_folder, max_depth=4, only_dirs=True
            )
            if len(p_matches) == 1:
                search_root = p_matches[0]

        matches = self._search_with_literal_and_symbol_logic(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            search_root=search_root,
            max_depth=5
        )
        if not matches:
            return False, f"الملف أو الفولدر '{target}' غير موجود على الجهاز."

        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="metadata")
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أعرض معلومات")

        return self._execute_metadata_on_path(matches[0])

    def _execute_metadata_on_path(self, path: Path):
        ok, resolved, sec_msg = self.security.validate_path_inside_home(
            path, must_exist=True, allow_hidden=False
        )
        if not ok:
            return False, sec_msg

        try:
            st = resolved.stat()
            kind = "Folder" if resolved.is_dir() else "File"
            modified = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            perms = oct(st.st_mode & 0o777)
            size_bytes = st.st_size
            if resolved.is_dir():
                children = list(resolved.iterdir())
                extra_line = f"Items       : {len(children)}"
            else:
                extra_line = f"Extension   : {resolved.suffix or '(none)'}"

            details = "\n".join([
                f"Name        : {resolved.name}",
                f"Path        : {resolved}",
                f"Type        : {kind}",
                f"Size        : {size_bytes} bytes",
                f"Permissions : {perms}",
                f"Modified    : {modified}",
                extra_line,
            ])
            return True, details
        except OSError as error:
            return False, str(error)

    def edit_text_file(self, target, content=None, action="append", english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Text file name is missing."

        raw_suffix = Path(str(target).strip()).suffix.lower()
        if raw_suffix and raw_suffix not in self.security.TEXT_EDIT_EXTENSIONS:
            return False, "Text editing is restricted to simple .txt files only."

        self._sync_pending_candidates([])
        matches = self._search_with_literal_and_symbol_logic(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5,
            only_files=True
        )
        txt_matches = [m for m in matches if m.suffix.lower() == ".txt"]
        if not txt_matches:
            if matches:
                return False, "Text editing is restricted to simple .txt files only."
            return False, f"الملف النصي '{target}' غير موجود داخل Home."

        if len(txt_matches) > 1:
            self._sync_pending_candidates(
                txt_matches[:30],
                operation="edit_txt",
                extra={"content": content or "", "action": action or "append"}
            )
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أعدل")

        return self._execute_edit_text_on_path(txt_matches[0], content=content, mode=action)

    def _execute_edit_text_on_path(self, path: Path, content=None, mode="append"):
        ok, resolved, sec_msg = self.security.validate_text_edit_target(path)
        if not ok:
            return False, sec_msg

        text = str(content or "")
        edit_mode = str(mode or "append").lower()
        if edit_mode in ("replace", "write"):
            return self._request_voice_confirmation(
                f"هل تريدين استبدال محتوى الملف:\n{resolved}\n(قولي موافقة / تمام للتأكيد، أو إلغاء للتراجع)",
                {"kind": "overwrite_edit", "path": str(resolved), "content": text}
            )
        return self._perform_text_edit(resolved, text, mode=edit_mode)

    def _perform_text_edit(self, path: Path, text: str, mode="append"):
        ok, resolved, sec_msg = self.security.validate_text_edit_target(path)
        if not ok:
            return False, sec_msg

        try:
            existing = resolved.read_text(encoding="utf-8")
            if mode in ("replace", "write"):
                updated = text
            elif mode == "prepend":
                sep = "\n" if (text and existing and not text.endswith("\n")) else ""
                updated = text + sep + existing
            else:
                sep = "\n" if (existing and not existing.endswith("\n") and text) else ""
                updated = existing + sep + text

            resolved.write_text(updated, encoding="utf-8")
            return True, f"Updated {resolved}."
        except OSError as error:
            return False, str(error)

    def _send_pdf_command(self, action, color=None, mode=None, output_path=None):
        payload = {"action": action}
        if color:
            payload["color"] = normalize_pen_color(color)
        if mode:
            payload["mode"] = mode
        if output_path:
            payload["output_path"] = str(output_path)
        write_annotator_command(self._pdf_cmd_file(), payload)
        details = []
        if mode:
            details.append(f"tool={mode}")
        if color:
            details.append(f"color={payload['color']}")
        if action:
            details.append(f"action={action}")
        return True, "PDF annotator updated (" + ", ".join(details) + ")."

    def annotate_pdf(
        self,
        target=None,
        action="open",
        color=None,
        mode=None,
        destination_path=None,
        english_phonetic=None,
        symbol_variant=None
    ):
        act = str(action or "open").lower()
        norm_color = normalize_pen_color(color) if color else None

        if target:
            matches = self._search_with_literal_and_symbol_logic(
                target=target,
                english_phonetic=english_phonetic,
                symbol_variant=symbol_variant,
                max_depth=5,
                only_files=True
            )
            pdf_matches = [m for m in matches if m.suffix.lower() == ".pdf"]
            if not pdf_matches:
                return False, f"ملف PDF '{target}' غير موجود داخل Home."
            if len(pdf_matches) > 1:
                self._sync_pending_candidates(
                    pdf_matches[:30],
                    operation="annotate_pdf",
                    extra={"action": act, "color": norm_color or "red", "mode": mode or "pen"}
                )
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح للكتابة بالقلم")
            return self._execute_annotate_pdf_on_path(
                pdf_matches[0], action=act, color=norm_color, mode=mode, destination_path=destination_path
            )

        if act == "save" and destination_path:
            dst_resolved = self._resolve_folder_path(destination_path)
            if dst_resolved is None:
                return False, "Save destination must be inside your Home folder."
            ok_w, final_dst, w_msg = self.security.validate_write_target(dst_resolved, overwrite=False)
            if not ok_w:
                ok_ov, final_ov, ov_msg = self.security.validate_write_target(dst_resolved, overwrite=True)
                if ok_ov and (final_ov.exists() or final_ov.is_symlink()):
                    return self._request_voice_confirmation(
                        f"الملف '{final_ov}' موجود بالفعل. هل تريدين استبداله؟",
                        {"kind": "overwrite_pdf_save", "dst": str(final_ov)}
                    )
                return False, ov_msg if not ok_ov else w_msg
            return self._send_pdf_command("save", output_path=final_dst)

        if act in ("set_color", "set_tool", "undo", "clear", "save", "close"):
            return self._send_pdf_command(act, color=norm_color, mode=mode)

        return False, "Please specify which PDF file to annotate."

    def _execute_annotate_pdf_on_path(self, pdf_path: Path, action="open", color=None, mode=None, destination_path=None):
        ok, resolved, msg = self.security.validate_pdf_target(pdf_path)
        if not ok:
            return False, msg

        self.active_pdf_path = resolved
        use_color = normalize_pen_color(color, default="red")
        use_mode = mode if mode in ("pen", "highlighter") else "pen"

        if action in ("set_color", "set_tool", "undo", "clear", "save", "close") and (
            self.pdf_annotator_proc is not None and self.pdf_annotator_proc.poll() is None
        ):
            return self._send_pdf_command(action, color=use_color if color else None, mode=mode)

        annotator_script = Path(__file__).resolve().parent / "pdf_annotator.py"
        if not annotator_script.is_file():
            return False, "PDF annotator module is missing."

        cmd_file = self._pdf_cmd_file()
        try:
            self.pdf_annotator_proc = subprocess.Popen(
                [sys.executable, str(annotator_script), str(resolved), use_color, use_mode, str(cmd_file)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, f"Opened PDF annotator for {resolved.name} ({use_mode}, {use_color})."
        except OSError as error:
            return False, f"Could not launch PDF annotator: {error}"

    def _write_file_confirmed(self, file_path: Path, content: str, overwrite=False):
        ok, resolved, msg = self.security.validate_write_target(file_path, overwrite=overwrite)
        if not ok:
            return False, msg
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(str(content or ""), encoding="utf-8")
        return True, f"Created file: {resolved}"

    def create_structure(
        self,
        folder_name=None,
        file_name=None,
        content="",
        target=None,
        english_phonetic=None
    ):
        home = self._home_root()

        try:
            base_folder = self._resolve_folder_path(target, english_phonetic=english_phonetic)
            if base_folder is None:
                return False, "Target folder must be inside your Home directory."
            base_folder = base_folder.resolve()

            if home not in (base_folder, *base_folder.parents):
                return False, "Target folder must be inside home directory."

            folder = (base_folder / folder_name if folder_name else base_folder).resolve()

            if base_folder not in (folder, *folder.parents):
                return False, "Invalid folder path."
            if self.security._is_hidden(folder):
                return False, "Creating folders in hidden/system locations is not allowed."

            if file_name:
                file_path = (folder / file_name).resolve()
                if folder not in file_path.parents:
                    return False, "Invalid file path."
                ok, resolved, sec_msg = self.security.validate_write_target(file_path, overwrite=False)
                if not ok:
                    if file_path.exists() or file_path.is_symlink():
                        ok_ov, resolved_ov, ov_msg = self.security.validate_write_target(file_path, overwrite=True)
                        if not ok_ov:
                            return False, ov_msg
                        folder.mkdir(parents=True, exist_ok=True)
                        return self._request_voice_confirmation(
                            f"الملف '{resolved_ov}' موجود بالفعل. هل تريدين استبدال محتواه؟\n(قولي موافقة / تمام للتأكيد، أو إلغاء للتراجع)",
                            {"kind": "overwrite_create", "path": str(resolved_ov), "content": str(content or "")}
                        )
                    return False, sec_msg
                folder.mkdir(parents=True, exist_ok=True)
                resolved.parent.mkdir(parents=True, exist_ok=True)
                resolved.write_text(str(content or ""), encoding="utf-8")
                return True, f"Created file: {resolved}"

            folder.mkdir(parents=True, exist_ok=True)
            return True, f"Created folder: {folder}"

        except OSError as error:
            return False, str(error)

    # =========================================
    # DISAMBIGUATION & SEARCH RESULT SELECTION HANDLER
    # =========================================

    def _parse_selection_number(self, selection):
        if selection is None:
            return None
        if isinstance(selection, int):
            return selection if selection >= 1 else None
        raw = str(selection).strip()
        if raw.isdigit():
            val = int(raw)
            return val if val >= 1 else None
        return self._extract_ordinal_index(raw)

    def _click_search_result_via_ocr(self, selection_idx: int):
        if not self.screen:
            return False, "Screen OCR is not available."

        try:
            if hasattr(self.screen, "click_search_result"):
                return self.screen.click_search_result(selection_idx)
        except Exception as err:
            print(f"[OCR Search Result] Error: {err}")

        return False, None

    def _run_pending_operation_on_chosen(self, chosen_path: Path, confirm_callback=None):
        op = self.pending_operation or "open"
        extra = dict(self.pending_extra)
        self._sync_pending_candidates([])

        if op == "list":
            return self._execute_list_on_path(chosen_path)
        elif op == "delete":
            cb = extra.get("confirm_callback") or confirm_callback
            perm = bool(extra.get("permanent", False))
            if self.delete_batch is not None:
                self._batch_add_path(chosen_path)
                return self._advance_delete_batch(cb)
            return self._execute_delete_on_path(chosen_path, cb, permanent=perm)
        elif op == "move":
            return self._execute_move_on_path(chosen_path, extra.get("destination_path", ""))
        elif op == "copy":
            return self._execute_copy_on_path(chosen_path, extra.get("destination_path", ""))
        elif op == "rename":
            return self._execute_rename_on_path(chosen_path, extra.get("new_name", ""))
        elif op == "metadata":
            return self._execute_metadata_on_path(chosen_path)
        elif op == "edit_txt":
            return self._execute_edit_text_on_path(
                chosen_path, content=extra.get("content", ""), mode=extra.get("action", "append")
            )
        elif op == "restore":
            trash_map = extra.get("trash_map") or {}
            entry = trash_map.get(str(chosen_path.resolve()))
            if not entry:
                return False, "Selected item is no longer in Trash."
            return self._execute_restore_entry(entry, destination_path=extra.get("destination_path"))
        elif op == "annotate_pdf":
            return self._execute_annotate_pdf_on_path(
                chosen_path,
                action=extra.get("action", "open"),
                color=extra.get("color", "red"),
                mode=extra.get("mode", "pen")
            )
        else:
            return self._open_path_with_xdg(chosen_path)

    def select_search_result(
        self,
        selection=None,
        parent_hint=None,
        selected_path=None,
        action=None,
        needs_clarification=False,
        response_text=None,
        confirm_callback=None,
        query_hint=None
    ):
        sel_num = self._parse_selection_number(selection)
        if sel_num is None and parent_hint:
            sel_num = self._extract_ordinal_index(parent_hint)

        if not self.last_search_candidates:
            if sel_num is not None:
                idx = sel_num - 1

                ocr_ok, ocr_msg = self._click_search_result_via_ocr(idx)
                if ocr_ok:
                    return True, ocr_msg

                web_query = (
                    query_hint
                    or self.last_web_search_query
                    or self._read_current_firefox_search_query()
                )
                if web_query:
                    urls = self._fetch_search_result_urls(web_query, limit=max(10, idx + 1))
                    if 0 <= idx < len(urls):
                        return self.browser_navigate(urls[idx])
                    return False, f"Could not find result #{sel_num} for '{web_query}'."

                if self.last_video_ids:
                    return self.play_video(selection=sel_num)

                return False, f"Could not find result #{sel_num} on the screen."

            if selection is not None and self.last_video_ids:
                return self.play_video(selection=selection)

            return False, "There is no active search list to choose from."

        if str(action or "").lower() == "cancel":
            self.delete_batch = None
            self._sync_pending_candidates([])
            return True, "تم إلغاء اختيار الملف."

        if needs_clarification:
            return "clarification", response_text or (
                f"مش واضح تقصدي أنهي واحد من الـ {len(self.last_search_candidates)} مسارات، وضحي أكتر."
            )

        if selected_path:
            target_str = str(selected_path).strip()
            for cand in self.last_search_candidates:
                if str(cand) == target_str or str(cand.resolve()) == target_str:
                    return self._run_pending_operation_on_chosen(cand, confirm_callback)

        if parent_hint:
            hint_resolved = self._resolve_folder_path(parent_hint)
            hint_cf = str(parent_hint).strip().casefold()
            parent_matches = [
                cand for cand in self.last_search_candidates
                if (
                    cand.parent == hint_resolved
                    or hint_cf in cand.parent.name.casefold()
                    or hint_cf in str(cand.parent).casefold()
                )
            ]
            if len(parent_matches) == 1:
                return self._run_pending_operation_on_chosen(parent_matches[0], confirm_callback)
            elif len(parent_matches) > 1:
                op = self.pending_operation
                extra = self.pending_extra
                self._sync_pending_candidates(parent_matches, operation=op, extra=extra)
                return self._format_disambiguation_prompt(parent_matches[0].name, parent_matches)

        if sel_num is not None:
            idx = sel_num - 1
            if 0 <= idx < len(self.last_search_candidates):
                chosen = self.last_search_candidates[idx]
                return self._run_pending_operation_on_chosen(chosen, confirm_callback)

        return "clarification", (
            f"اختاري رقم من 1 لـ {len(self.last_search_candidates)} "
            "أو اوصفي المسار/الاسم اللي عايزاه."
        )

    # =========================================
    # SCROLL & BROWSER NAVIGATION (VIA PYAUTOGUI)
    # =========================================


    def move_mouse(self, data):
        """Move the mouse using the unified Wayland/X11 backend."""
        x = data.get("x")
        y = data.get("y")

        if x is not None and y is not None:
            if sc_move_mouse is not None:
                return sc_move_mouse(x, y)
            return False, "Mouse backend is not available."

        direction = str(data.get("action") or "").lower()
        try:
            amount = int(data.get("amount") or 100)
        except (TypeError, ValueError):
            amount = 100
        amount = max(1, min(amount, 5000))

        movements = {
            "right": (amount, 0),
            "left": (-amount, 0),
            "up": (0, -amount),
            "down": (0, amount),
            "يمين": (amount, 0),
            "شمال": (-amount, 0),
            "يسار": (-amount, 0),
            "فوق": (0, -amount),
            "تحت": (0, amount),
        }

        if direction not in movements:
            return False, "Unknown mouse direction."

        dx, dy = movements[direction]
        if sc_move_mouse_relative is not None:
            return sc_move_mouse_relative(dx, dy)
        return False, "Mouse backend is not available."

    def scroll(self, direction, amount=4):
        try:
            amount = max(1, min(30, int(amount if amount is not None else 4)))
        except (ValueError, TypeError):
            amount = 4

        direction = str(direction or "down").lower()
        if sc_scroll_screen is not None:
            ok, msg = sc_scroll_screen(direction, amount)
            if ok:
                return True, msg

        is_up = direction in ("up", "upward", "أعلى", "فوق", "لفوق")
        if direction in ("top", "bottom") and PYAUTOGUI_AVAILABLE:
            try:
                pyautogui.press("home" if direction == "top" else "end")
                return True, "Scrolled to the top." if direction == "top" else "Scrolled to the bottom."
            except Exception as err:
                print(f"[pyautogui] Scroll error: {err}")

        if PYAUTOGUI_AVAILABLE:
            try:
                clicks = amount * 3 if is_up else -(amount * 3)
                pyautogui.scroll(clicks)
                return True, "Scrolled up." if is_up else "Scrolled down."
            except Exception as err:
                print(f"[pyautogui] Scroll error: {err}")

        return False, "Scroll failed: no scroll backend is available."

    def browser_key(self, key):
        key_str = str(key or "").strip()
        if not key_str:
            return False, "No key specified."
        parts = [p.strip().lower() for p in key_str.split("+") if p.strip()]
        if sc_hotkey is not None:
            ok, msg = sc_hotkey(*parts)
            if ok:
                return True, msg

        if not PYAUTOGUI_AVAILABLE:
            return False, "No keyboard backend is available."

        try:
            if len(parts) > 1:
                pyautogui.hotkey(*parts)
            else:
                pyautogui.press(parts[0])
            return True, "Navigation command sent via pyautogui."
        except Exception as err:
            return False, f"Navigation failed: {err}"

    def browser_tab(self, action="new", target=None, url=None, mode=None):
        """Fallback browser tab control via keyboard shortcuts when Marionette is not active."""
        act = str(action or "new").lower()
        if act in ("new", "open", "create"):
            ok, msg = self.browser_key("Ctrl+t")
            if ok and url:
                time.sleep(0.2)
                self._type_raw_text(str(url))
                self.browser_key("enter")
            return ok, ("Opened a new browser tab." if ok else msg)
        if act == "close":
            ok, msg = self.browser_key("Ctrl+w")
            return ok, ("Closed the browser tab." if ok else msg)
        if act in ("next",):
            ok, msg = self.browser_key("Ctrl+tab")
            return ok, ("Switched to the next tab." if ok else msg)
        if act in ("prev", "previous"):
            ok, msg = self.browser_key("Ctrl+shift+tab")
            return ok, ("Switched to the previous tab." if ok else msg)
        if act == "switch":
            if str(mode or "").lower() in ("prev", "previous"):
                ok, msg = self.browser_key("Ctrl+shift+tab")
                return ok, ("Switched to the previous tab." if ok else msg)
            if target is not None:
                idx = self._extract_ordinal_index(str(target) + " tab") or self._parse_selection_number(target)
                if idx and 1 <= idx <= 8:
                    ok, msg = self.browser_key(f"Ctrl+{idx}")
                    return ok, (f"Switched to tab {idx}." if ok else msg)
            ok, msg = self.browser_key("Ctrl+tab")
            return ok, ("Switched to the next tab." if ok else msg)
        return False, f"Unknown tab action: {action}"

    def press_key(self, key_spec):
        """Press a keyboard key or shortcut (Arabic/English aliases supported)."""
        raw = str(key_spec or "").strip().lower()
        if not raw:
            return False, "No key or shortcut provided."

        aliases = {
            "copy": "ctrl+c", "نسخ": "ctrl+c", "انسخ": "ctrl+c",
            "paste": "ctrl+v", "لصق": "ctrl+v", "الصق": "ctrl+v",
            "cut": "ctrl+x", "قص": "ctrl+x",
            "undo": "ctrl+z", "تراجع": "ctrl+z",
            "redo": "ctrl+y", "اعادة": "ctrl+y",
            "select all": "ctrl+a", "تحديد الكل": "ctrl+a", "حدد الكل": "ctrl+a",
            "save": "ctrl+s", "حفظ": "ctrl+s", "احفظ": "ctrl+s",
            "find": "ctrl+f", "بحث": "ctrl+f",
            "new tab": "ctrl+t", "close tab": "ctrl+w",
            "switch window": "alt+tab", "alt tab": "alt+tab", "بدل النافذة": "alt+tab",
            "enter": "enter", "انتر": "enter", "ادخال": "enter",
            "escape": "escape", "esc": "escape", "هروب": "escape",
            "space": "space", "مسافة": "space", "مسافه": "space",
            "tab": "tab", "تاب": "tab",
            "backspace": "backspace", "مسح": "backspace",
            "delete": "delete", "حذف": "delete",
            "home": "home", "end": "end",
            "page up": "pageup", "page down": "pagedown",
        }
        normalized = aliases.get(raw, raw)
        parts = [p.strip() for p in re.split(r"[+\s]+", normalized) if p.strip()]
        if not parts:
            return False, "No key specified."
        if sc_hotkey is not None:
            return sc_hotkey(*parts)
        return self.browser_key("+".join(parts))