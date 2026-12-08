import os
import re
import sys
import json
import time
import shlex
import shutil
import difflib
import threading
import subprocess
import urllib.request
import urllib.error
import zipfile
import hashlib
import glob
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

from pathlib import Path
from urllib.parse import quote_plus, unquote, urlparse, parse_qs

from audio_service_AI import (
    speak_clarification,
    speak_error,
    speak_success,
    stop_speaking,
)
from name_resolver import (
    BilingualNameResolver,
    canonical_phonetic_keys,
    compact_text,
    contains_arabic,
    extract_math_expression,
    normalize_text,
    normalize_spoken_math,
)
from pdf_annotator import normalize_pen_color, write_annotator_command
from security import SecurityManager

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
    from screen_control import (
        ScreenController, is_dangerous, is_here, strip_ui_words, session_type, click_xy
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
            return False, "pyautogui is not installed."
        try:
            px, py = float(x), float(y)
            pyautogui.moveTo(px, py, duration=0.15)
            pyautogui.click(x=px, y=py, clicks=(2 if double else 1), button=button)
            return True, f"Clicked at ({int(px)}, {int(py)}) via pyautogui."
        except Exception as err:
            return False, str(err)


def which(name):
    return shutil.which(name)


class LinuxExecutor:

    SKIP_DIRS = {
        "proc", "sys", "dev", "run", "snap",
        "node_modules", "__pycache__", ".cache",
        "Trash", ".Trash-1000", ".git", ".venv", "venv"
    }
    MAX_SCAN_ENTRIES = 8000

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
        "ترمنال": [
            "gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"
        ],
        "vs code": ["code"],
        "vscode": ["code"],
        "visual studio code": ["code"],
        "في اس كود": ["code"],
        "files": ["nautilus", "thunar", "dolphin", "nemo"],
        "file manager": ["nautilus", "thunar", "dolphin", "nemo"],
        "الملفات": ["nautilus", "thunar", "dolphin", "nemo"],
        "settings": ["gnome-control-center"],
        "الاعدادات": ["gnome-control-center"],
        "الإعدادات": ["gnome-control-center"],
        "calculator": ["gnome-calculator", "kcalc", "galculator"],
        "calc": ["gnome-calculator", "kcalc", "galculator"],
        "gnome-calculator": ["gnome-calculator", "kcalc", "galculator"],
        "الحاسبة": ["gnome-calculator", "kcalc", "galculator"],
        "الحاسبه": ["gnome-calculator", "kcalc", "galculator"],
        "حاسبة": ["gnome-calculator", "kcalc", "galculator"],
        "حاسبه": ["gnome-calculator", "kcalc", "galculator"],
        "الة حاسبة": ["gnome-calculator", "kcalc", "galculator"],
        "اله حاسبه": ["gnome-calculator", "kcalc", "galculator"],
        "آلة حاسبة": ["gnome-calculator", "kcalc", "galculator"],
        "كالكوليتر": ["gnome-calculator", "kcalc", "galculator"],
        "firefox": ["firefox", "firefox-esr"],
        "فايرفوكس": ["firefox", "firefox-esr"],
        "chrome": ["google-chrome", "chromium", "chromium-browser"],
        "google chrome": ["google-chrome", "chromium", "chromium-browser"],
        "كروم": ["google-chrome", "chromium", "chromium-browser"],
        "جوجل كروم": ["google-chrome", "chromium", "chromium-browser"],
        "text editor": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
        "notepad": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
        "نوتباد": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
        "محرر النصوص": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
        "vlc": ["vlc"],
        "libreoffice": ["libreoffice", "soffice"],
    }

    _KNOWN_WEB_TARGETS = {
        "youtube", "google", "gmail", "github", "chatgpt", "facebook",
        "twitter", "x", "instagram", "linkedin", "reddit", "wikipedia",
        "whatsapp", "telegram", "يوتيوب", "جوجل", "فيسبوك", "جيميل",
        "جيت هاب", "واتساب", "تليجرام",
    }

    def __init__(self, understanding_engine=None, security_manager=None):
        self.understanding_engine = understanding_engine
        self.security = security_manager or SecurityManager()
        self.name_resolver = BilingualNameResolver()
        self.active_pdf_path = None
        self.pdf_annotator_proc = None

        self.last_video_query = None
        self.last_video_ids = []
        self.last_video_titles = []
        self.last_web_search_query = None

        # Track currently open / active directory strictly inside Home
        self.current_directory = self.security.home
        self.dir_history = []
        self.last_context_kind = None
        # Focus history stack to restore focus smoothly
        self.focus_history = []
        # Undo stack for reversing file actions
        self.undo_stack = []
        # Session action log & multi-step / correction tracking
        self.session_actions_log = []
        self.last_operated_path = None
        self.last_action_record = None
        self.cancel_event = threading.Event()
        # Optional callback registered by VoxyApp for genuine shutdown
        self.on_exit_voxy = None
        # Active Notepad dictation state
        self.notepad_proc = None
        self.notepad_file_path = None
        self.notepad_win_id = None

        # Cached desktop apps & pinned folders (avoids repeated disk reads)
        self._desktop_apps_cache = None
        self._desktop_apps_lock = threading.RLock()
        self.pinned_folders_file = Path.home() / ".local" / "share" / "voxy" / "pinned_folders.json"
        self._pinned_cache = None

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

        # Register installed app / site / pinned vocab in CommandCache for fast auto-correction
        if self.understanding_engine and getattr(self.understanding_engine, "cache", None):
            try:
                vocab_items = list(self.APP_ALIASES.keys()) + list(self.learned_sites.keys()) + list(self._load_pinned_folders().keys())
                self.understanding_engine.cache.register_vocab(vocab_items)
            except Exception:
                pass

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
    # COMPATIBILITY PLACEHOLDER (Session .txt auto-save removed)
    # =========================================

    def clear_auto_save(self):
        """Removed temporary session .txt auto-save list behavior."""
        pass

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

    def _get_desktop_apps_index(self):
        """Index Ubuntu .desktop files once in memory so app lookups avoid repeated disk I/O."""
        with self._desktop_apps_lock:
            if isinstance(self._desktop_apps_cache, list):
                return self._desktop_apps_cache

            desktop_dirs = [
                Path("/usr/share/applications"),
                Path("/usr/local/share/applications"),
                Path("/var/lib/snapd/desktop/applications"),
                Path("/var/lib/flatpak/exports/share/applications"),
                Path.home() / ".local/share/applications",
                Path.home() / ".local/share/flatpak/exports/share/applications",
            ]
            entries = []
            for d in desktop_dirs:
                if not d.exists():
                    continue
                try:
                    files = list(d.glob("*.desktop"))
                except OSError:
                    continue
                for desktop_file in files:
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
                    try:
                        parts = shlex.split(exec_cmd)
                    except ValueError:
                        parts = exec_cmd.split()
                    if not isinstance(parts, list) or not parts:
                        continue
                    # Handle `env KEY=VAL binary ...`
                    if os.path.basename(parts[0]) == "env":
                        cmd_idx = 1
                        while cmd_idx < len(parts) and "=" in parts[cmd_idx]:
                            cmd_idx += 1
                        parts = parts[cmd_idx:]
                    if not parts or not which(parts[0]):
                        continue

                    entries.append({
                        "stem": stem,
                        "name": app_name,
                        "generic_name": generic_name,
                        "keywords": keywords,
                        "parts": list(parts),
                    })

            self._desktop_apps_cache = entries
            if self.understanding_engine and getattr(self.understanding_engine, "cache", None):
                try:
                    self.understanding_engine.cache.register_vocab(
                        [e["name"] for e in entries if e.get("name")]
                    )
                except Exception:
                    pass
            return self._desktop_apps_cache

    def _find_installed_desktop_app(self, query_names):
        if isinstance(query_names, str):
            raw_list = [query_names]
        elif isinstance(query_names, (list, tuple, set)):
            raw_list = list(query_names)
        else:
            return None

        clean_queries = []
        for q in raw_list:
            if not q or not isinstance(q, str) or not q.strip():
                continue
            norm = self.normalize_name(q)
            norm_uni = normalize_text(q)
            for val in (norm, norm_uni):
                if val and val not in clean_queries:
                    clean_queries.append(val)
        if not clean_queries:
            return None

        aliases = self.APP_ALIASES if isinstance(self.APP_ALIASES, dict) else {}
        for q in clean_queries:
            if q in aliases:
                bin_list = aliases[q]
                if isinstance(bin_list, str):
                    bin_list = [bin_list]
                if isinstance(bin_list, (list, tuple)):
                    for bin_candidate in bin_list:
                        if isinstance(bin_candidate, str):
                            exe = which(bin_candidate)
                            if exe:
                                return [exe]

        for q in clean_queries:
            if not contains_arabic(q):
                for cand in (q, q.replace(" ", "-"), q.replace(" ", "")):
                    exe = which(cand)
                    if exe:
                        return [exe]

        entries = self._get_desktop_apps_index()
        if not isinstance(entries, list):
            return None

        for q in clean_queries:
            best_cmd = None
            best_score = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                app_name = str(entry.get("name") or "")
                stem = str(entry.get("stem") or "")
                generic_name = str(entry.get("generic_name") or "")
                keywords = str(entry.get("keywords") or "")
                parts = entry.get("parts")
                if not isinstance(parts, list) or not parts:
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
                    best_cmd = list(parts)

            if best_cmd:
                return best_cmd

        return None

    # =========================================
    # LIVE SYSTEM DISCOVERY
    # =========================================

    def _get_process_info_map(self, include_self=False):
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
                if pid.isdigit() and (include_self or pid != my_pid):
                    proc_map[pid] = {
                        "pid": pid,
                        "comm": comm.lower(),
                        "args": args.lower()
                    }
        return proc_map

    def _get_active_window_id(self):
        """Return the currently focused window ID in 0x00000000 hex format if available."""
        if which("xdotool"):
            res = self.run_command(["xdotool", "getactivewindow"], timeout=2)
            if res and res.returncode == 0 and res.stdout.strip().isdigit():
                return f"0x{int(res.stdout.strip()):08x}"
        if which("xprop"):
            res = self.run_command(["xprop", "-root", "_NET_ACTIVE_WINDOW"], timeout=2)
            if res and res.returncode == 0:
                m = re.search(r"0x[0-9a-fA-F]+", res.stdout)
                if m and int(m.group(0), 16) != 0:
                    return f"0x{int(m.group(0), 16):08x}"
        return None

    def _record_focus(self, win_id=None):
        """Record a window ID in focus_history (skipping invalid/zero IDs)."""
        wid = win_id or self._get_active_window_id()
        if not wid:
            return
        try:
            norm = f"0x{int(wid, 16):08x}"
        except ValueError:
            norm = str(wid)
        if norm in self.focus_history:
            self.focus_history.remove(norm)
        self.focus_history.append(norm)
        if len(self.focus_history) > 25:
            self.focus_history = self.focus_history[-25:]

    def _focus_window_id(self, win_id):
        """Bring a specific window ID to focus via wmctrl or xdotool."""
        if not win_id:
            return False
        if which("wmctrl"):
            res = self.run_command(["wmctrl", "-ia", str(win_id)], timeout=2)
            if res and res.returncode == 0:
                self._record_focus(win_id)
                return True
        if which("xdotool"):
            try:
                dec = str(int(str(win_id), 16))
            except ValueError:
                dec = str(win_id)
            res = self.run_command(["xdotool", "windowactivate", "--sync", dec], timeout=2)
            if res and res.returncode == 0:
                self._record_focus(win_id)
                return True
        return False

    def _focus_window_by_name(self, query_names):
        """Fallback window focusing by title/class across X11/Wayland when no window_id is available."""
        if isinstance(query_names, str):
            query_names = [query_names]
        elif not isinstance(query_names, (list, tuple, set)):
            return False
        for q in query_names:
            if not isinstance(q, str) or not q.strip():
                continue
            if which("wmctrl"):
                res = self.run_command(["wmctrl", "-a", q.strip()], timeout=2)
                if res and res.returncode == 0:
                    return True
            if which("xdotool"):
                res = self.run_command(["xdotool", "search", "--name", q.strip(), "windowactivate"], timeout=2)
                if res and res.returncode == 0:
                    return True
        return False

    def _restore_previous_focus(self, exclude_win_ids=None):
        """Restore focus to the most recent still-open window in focus_history."""
        exclude = set()
        for w in (exclude_win_ids or []):
            try:
                exclude.add(f"0x{int(w, 16):08x}")
            except (ValueError, TypeError):
                exclude.add(str(w))

        live = self.get_live_open_state()
        live_ids = {}
        for item in live:
            if not isinstance(item, dict) or not item.get("window_id"):
                continue
            try:
                norm = f"0x{int(item['window_id'], 16):08x}"
            except (ValueError, TypeError):
                norm = str(item["window_id"])
            live_ids[norm] = item["window_id"]

        for wid in reversed(self.focus_history):
            if wid in exclude:
                continue
            if wid in live_ids:
                if self._focus_window_id(live_ids[wid]):
                    return True
        return False

    def _sync_current_dir_context(self):
        if self.understanding_engine and hasattr(self.understanding_engine, "conversation_context"):
            self.understanding_engine.conversation_context["current_directory"] = str(self.current_directory)

    def _set_current_directory(self, folder: Path, push_history=True):
        ok, resolved, _ = self.security.validate_path_inside_home(folder, must_exist=True, allow_hidden=False)
        if not ok or not resolved.is_dir():
            return
        if push_history and self.current_directory and self.current_directory != resolved:
            if not self.dir_history or self.dir_history[-1] != self.current_directory:
                self.dir_history.append(self.current_directory)
                if len(self.dir_history) > 30:
                    self.dir_history = self.dir_history[-30:]
        self.current_directory = resolved
        self.last_context_kind = "folder"
        self._sync_current_dir_context()

    def _push_undo(self, entry: dict):
        self.undo_stack.append(entry)
        if len(self.undo_stack) > 25:
            self.undo_stack = self.undo_stack[-25:]

    def get_live_open_state(self):
        proc_map = self._get_process_info_map()
        if not isinstance(proc_map, dict):
            proc_map = {}
        open_items = []

        if which("wmctrl"):
            res = self.run_command(["wmctrl", "-lpx"], timeout=3)
            if res and res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split(None, 5)
                    if len(parts) < 5:
                        continue
                    win_id, desktop, pid, wm_class = parts[0], parts[1], parts[2], parts[3]
                    if desktop == "-1":
                        continue
                    title = parts[5].strip() if len(parts) > 5 else ""
                    p_info = proc_map.get(pid)
                    if not isinstance(p_info, dict):
                        p_info = {}
                    open_items.append({
                        "window_id": win_id,
                        "pid": pid,
                        "wm_class": wm_class.lower(),
                        "title": title,
                        "comm": str(p_info.get("comm") or ""),
                        "args": str(p_info.get("args") or ""),
                    })

        return open_items

    def _match_live_targets(self, query_names):
        if isinstance(query_names, str):
            raw_queries = [query_names]
        elif isinstance(query_names, (list, tuple, set)):
            raw_queries = list(query_names)
        else:
            return [], []

        clean_queries = []
        aliases = self.APP_ALIASES if isinstance(self.APP_ALIASES, dict) else {}
        for q in raw_queries:
            if not q or not isinstance(q, str) or not q.strip():
                continue
            norm = self.normalize_name(q)
            norm_uni = normalize_text(q)
            clean_queries.append(norm)
            clean_queries.append(norm.replace(" ", ""))
            if norm_uni and norm_uni not in clean_queries:
                clean_queries.append(norm_uni)
            if norm_uni in aliases:
                alias_bins = aliases[norm_uni]
                if isinstance(alias_bins, (list, tuple)):
                    clean_queries.extend([str(b).lower() for b in alias_bins if b])

            installed_cmd = self._find_installed_desktop_app([norm])
            if isinstance(installed_cmd, (list, tuple)) and installed_cmd:
                clean_queries.append(os.path.basename(str(installed_cmd[0])).lower())

        clean_queries = list(dict.fromkeys(q for q in clean_queries if q))
        if not clean_queries:
            return [], []

        live_windows = self.get_live_open_state()
        if not isinstance(live_windows, list):
            live_windows = []
        matched_windows = []
        matched_pids = set()

        for win in live_windows:
            if not isinstance(win, dict):
                continue
            title_cf = str(win.get("title") or "").casefold()
            wm_class_cf = str(win.get("wm_class") or "").casefold()
            comm_cf = str(win.get("comm") or "").casefold()
            args_cf = str(win.get("args") or "").casefold()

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
                    if win.get("pid"):
                        matched_pids.add(win["pid"])
                    break

        if not matched_windows and not matched_pids:
            proc_map = self._get_process_info_map()
            if isinstance(proc_map, dict):
                for pid, info in proc_map.items():
                    if not isinstance(info, dict):
                        continue
                    comm_val = str(info.get("comm") or "")
                    args_val = str(info.get("args") or "")
                    for q in clean_queries:
                        q_cf = q.casefold()
                        if (
                            q_cf == comm_val
                            or comm_val.startswith(q_cf)
                            or (len(q_cf) >= 4 and f"/{q_cf}" in args_val)
                        ):
                            matched_pids.add(pid)
                            break

        return matched_windows, list(matched_pids)

    def _wait_until_new_window_or_app_opens(self, query_names, before_win_ids, timeout=3.5):
        start = time.time()
        while time.time() - start < timeout:
            if self.cancel_event.is_set():
                return False
            live_now = self.get_live_open_state()
            new_wins = [
                w for w in live_now
                if isinstance(w, dict) and w.get("window_id") not in before_win_ids
            ]
            if new_wins:
                self._focus_window_id(new_wins[-1].get("window_id"))
                return True

            matched_wins, matched_pids = self._match_live_targets(query_names)
            if matched_wins:
                self._focus_window_id(matched_wins[-1].get("window_id"))
                return True
            if matched_pids and (time.time() - start) >= 0.35:
                return True

            time.sleep(0.08)

        _, matched_pids = self._match_live_targets(query_names)
        return bool(matched_pids)

    # =========================================
    # PYAUTOGUI & OCR CLICK & TYPE HELPERS
    # =========================================

    def _click_with_pyautogui(self, x, y, button="left", double=False):
        """نقر مباشر باستخدام pyautogui أولاً ثم الرجوع إلى click_xy."""
        btn = str(button or "left").lower()
        if PYAUTOGUI_AVAILABLE:
            try:
                px, py = float(x), float(y)
                pyautogui.moveTo(px, py, duration=0.15)
                time.sleep(0.05)
                pyautogui.click(x=px, y=py, clicks=(2 if double else 1), interval=0.08, button=btn)
                return True, f"Clicked at ({int(px)}, {int(py)}) via pyautogui."
            except Exception as err:
                print(f"[pyautogui] Click error: {err}")

        if SCREEN_CONTROL_AVAILABLE:
            return click_xy(x, y, button=btn, double=double)

        return False, "pyautogui is not available."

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
                if PYAUTOGUI_AVAILABLE:
                    try:
                        pos = pyautogui.position()
                        return self._click_with_pyautogui(pos.x, pos.y, button=button, double=double)
                    except Exception as error:
                        return False, str(error)
                if self.screen:
                    return self.screen.click_here(button, double)
                return False, "pyautogui is not available."

        if x is not None and y is not None:
            try:
                px, py = float(x), float(y)
            except (TypeError, ValueError):
                return False, "Invalid coordinates."
            return self._click_with_pyautogui(px, py, button=button, double=double)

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

    def _copy_to_clipboard(self, text_str: str) -> bool:
        """Copy Unicode text to the system clipboard using wl-copy, xclip, xsel, or tkinter."""
        for cmd in (
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ):
            if which(cmd[0]):
                try:
                    proc = subprocess.run(
                        cmd,
                        input=text_str,
                        text=True,
                        capture_output=True,
                        timeout=3
                    )
                    if proc.returncode == 0:
                        return True
                except Exception:
                    pass
        try:
            import tkinter as tk
            root = tk._default_root
            if root is not None:
                root.clipboard_clear()
                root.clipboard_append(text_str)
                root.update_idletasks()
                return True
        except Exception:
            pass
        return False

    def _type_raw_text(self, text):
        """يكتب النص في العنصر النشط حالياً باستخدام pyautogui أو الحافظة."""
        text_str = str(text)
        if PYAUTOGUI_AVAILABLE:
            try:
                needs_unicode_paste = bool(re.search(r"[^\x20-\x7E\n\t]", text_str))
                if needs_unicode_paste or len(text_str) > 24:
                    if self._copy_to_clipboard(text_str):
                        time.sleep(0.04)
                        pyautogui.hotkey("ctrl", "v")
                        return True, "Text pasted via clipboard."
                pyautogui.write(text_str, interval=0.015)
                return True, "Text typed via pyautogui."
            except Exception as err:
                print(f"[pyautogui] Type error: {err}")

        if which("wtype") and session_type() == "wayland":
            res = self.run_command(["wtype", "--", text_str], timeout=20)
            if res and res.returncode == 0:
                return True, "Text typed into the focused element."

        return False, "Typing failed."

    def _ensure_calculator_focused(self):
        """Ensure Calculator window is open (reusing existing window if present) and focused."""
        calc_queries = ["gnome-calculator", "calculator", "kcalc", "galculator"]
        matched_wins, _ = self._match_live_targets(calc_queries)
        if matched_wins:
            chosen = self._pick_target_window(matched_wins)
            if chosen and chosen.get("window_id"):
                self._focus_window_id(chosen["window_id"])
                return True
        if self._focus_window_by_name(["Calculator", "gnome-calculator", "الحاسبة"]):
            return True

        ok, _ = self.open_application("calculator")
        if not ok:
            return False
        matched_wins, _ = self._match_live_targets(calc_queries)
        if matched_wins:
            chosen = self._pick_target_window(matched_wins)
            if chosen and chosen.get("window_id"):
                self._focus_window_id(chosen["window_id"])
        return True

    def _is_calculator_target_or_active(self, element_name=None):
        if element_name:
            norm_el = normalize_text(element_name)
            if any(k in norm_el for k in ("calculator", "calc", "حاسبه", "الحاسبه", "كالكوليتر")):
                return True
        active_id = self._get_active_window_id()
        if active_id:
            for w in self.get_live_open_state():
                if not isinstance(w, dict):
                    continue
                try:
                    norm_w = f"0x{int(w.get('window_id', ''), 16):08x}"
                except ValueError:
                    norm_w = str(w.get("window_id") or "")
                if norm_w == active_id:
                    hay = f"{w.get('wm_class', '')} {w.get('comm', '')} {w.get('title', '')}".casefold()
                    if any(k in hay for k in ("calculator", "gnome-calculator", "kcalc", "galculator")):
                        return True
                    break
        return False

    def calculate_expression(self, expr_text):
        """Parse spoken/written numbers & math operators, focus Calculator, type expression, and evaluate."""
        if not expr_text or not str(expr_text).strip():
            return False, "No calculation expression provided."

        parsed = extract_math_expression(str(expr_text))
        clean_expr = (parsed or normalize_spoken_math(str(expr_text))).strip()
        clean_expr = clean_expr.rstrip("=").strip()
        if not clean_expr:
            return False, "Could not parse calculation expression."

        if not self._ensure_calculator_focused():
            return False, "Could not open or focus Calculator."

        time.sleep(0.06)
        # Clear any prior expression unless continuing with a leading binary operator
        if clean_expr[0] not in ("+", "*", "/", "^"):
            if PYAUTOGUI_AVAILABLE:
                try:
                    pyautogui.press("esc")
                    time.sleep(0.03)
                except Exception:
                    pass
            elif which("xdotool"):
                self.run_command(["xdotool", "key", "Escape"], timeout=2)

        typed = False
        if PYAUTOGUI_AVAILABLE:
            try:
                if re.search(r"[^\x20-\x7E]", clean_expr):
                    if self._copy_to_clipboard(clean_expr):
                        time.sleep(0.03)
                        pyautogui.hotkey("ctrl", "v")
                        typed = True
                if not typed:
                    pyautogui.write(clean_expr, interval=0.01)
                    typed = True
                time.sleep(0.03)
                pyautogui.press("return")
                return True, f"Calculated {clean_expr} in Calculator."
            except Exception as err:
                print(f"[Calculator] pyautogui error: {err}")

        if which("xdotool"):
            res1 = self.run_command(["xdotool", "type", "--clearmodifiers", "--delay", "12", clean_expr], timeout=4)
            res2 = self.run_command(["xdotool", "key", "Return"], timeout=2)
            if res1 and res1.returncode == 0 and res2 and res2.returncode == 0:
                return True, f"Calculated {clean_expr} in Calculator."

        if which("wtype") and session_type() == "wayland":
            res1 = self.run_command(["wtype", "--", clean_expr], timeout=4)
            res2 = self.run_command(["wtype", "-k", "Return"], timeout=2)
            if res1 and res1.returncode == 0 and res2 and res2.returncode == 0:
                return True, f"Calculated {clean_expr} in Calculator."

        return False, "Could not send expression to Calculator."

    def type_text(self, text, element_name=None):
        if text is None:
            return False, "No text provided."

        # Route Calculator expressions through focus + spoken-number conversion + auto-evaluation
        if self._is_calculator_target_or_active(element_name):
            return self.calculate_expression(str(text))

        if element_name:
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

            time.sleep(0.08)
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
                if not isinstance(data, dict):
                    return {}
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
                if not isinstance(session_data, dict):
                    continue
                windows = session_data.get("windows", [])
                if not isinstance(windows, list):
                    continue
                for win in windows:
                    if not isinstance(win, dict):
                        continue
                    tabs = win.get("tabs", [])
                    if not isinstance(tabs, list):
                        continue
                    for tab in tabs:
                        if not isinstance(tab, dict):
                            continue
                        entries = tab.get("entries", [])
                        if not isinstance(entries, list) or not entries:
                            continue
                        idx = int(tab.get("index", len(entries))) - 1
                        if 0 <= idx < len(entries) and isinstance(entries[idx], dict):
                            url = str(entries[idx].get("url", ""))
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
                if not isinstance(session_data, dict):
                    continue
                windows = session_data.get("windows", [])
                if not isinstance(windows, list):
                    continue
                for win in windows:
                    if not isinstance(win, dict):
                        continue
                    tabs = win.get("tabs", [])
                    if not isinstance(tabs, list) or not tabs:
                        continue
                    selected_tab_idx = int(win.get("selected", 1)) - 1
                    ordered_tabs = (
                        [tabs[selected_tab_idx]] + tabs
                        if 0 <= selected_tab_idx < len(tabs) else tabs
                    )
                    for tab in ordered_tabs:
                        if not isinstance(tab, dict):
                            continue
                        entries = tab.get("entries", [])
                        if not isinstance(entries, list) or not entries:
                            continue
                        idx = int(tab.get("index", len(entries))) - 1
                        if 0 <= idx < len(entries) and isinstance(entries[idx], dict):
                            url = str(entries[idx].get("url", ""))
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

        if raw_key.startswith(("https://", "http://")):
            if raw_key not in self.learned_sites:
                self.learned_sites[raw_key] = {"url": raw_key}
                self._save_learned_sites()
            return raw_key, "explicit_url"

        if not isinstance(self.learned_sites, dict):
            self.learned_sites = {}

        # Fast O(1) in-memory lookup first (zero disk I/O on hit)
        for k in lookup_keys:
            entry = self.learned_sites.get(k)
            if isinstance(entry, dict) and entry.get("url"):
                dirty = False
                for save_k in lookup_keys:
                    if save_k not in self.learned_sites:
                        self.learned_sites[save_k] = {"url": entry["url"]}
                        dirty = True
                if dirty:
                    self._save_learned_sites()
                return entry["url"], "learned_direct_url"

        for k in lookup_keys:
            live_ff_url = self._read_active_firefox_url_for_domain(k)
            if live_ff_url and "google.com/search" not in live_ff_url:
                for save_k in lookup_keys:
                    self.learned_sites[save_k] = {"url": live_ff_url}
                self._save_learned_sites()
                return live_ff_url, "learned_login_url"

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

    def _record_session_action(self, intent: str, success: bool, message: str):
        if intent in ("session_recap", "confirm_action", "ignored_noise"):
            return
        self.session_actions_log.append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "intent": intent,
            "success": bool(success),
            "summary": str(message or "")[:140],
        })
        if len(self.session_actions_log) > 50:
            self.session_actions_log = self.session_actions_log[-50:]

    def stop_action(self):
        """Immediately stop TTS playback, ongoing file scans/waits, and clear pending prompts."""
        self.cancel_event.set()
        try:
            stop_speaking()
        except Exception:
            pass
        self.delete_batch = None
        self.clear_pending_confirmation()
        self._sync_pending_candidates([])
        return True, "Stopped."

    def session_recap(self, lang="en"):
        """Return a concise recap of recent actions in this session."""
        if not self.session_actions_log:
            return True, (
                "لم ننفذ أي أوامر بعد في هذه الجلسة."
                if lang == "ar"
                else "No actions have been executed in this session yet."
            )
        recent = self.session_actions_log[-8:]
        lines = []
        for idx, item in enumerate(recent, 1):
            mark = "✓" if item["success"] else "✗"
            lines.append(f"{idx}. [{item['time']}] {mark} {item['intent']}: {item['summary']}")
        header = "ملخص آخر العمليات:" if lang == "ar" else f"Session recap (last {len(recent)} action(s)):"
        return True, header + "\n" + "\n".join(lines)

    def _resolve_chain_references(self, action_data: dict) -> dict:
        """Resolve 'it'/'that'/'ده' inside a multi-action chain using self.last_operated_path."""
        if not self.last_operated_path:
            return action_data
        deictic = {"it", "this", "that", "them", "ده", "دي", "دول", "ه"}
        out = dict(action_data)
        for field in ("target", "source_path", "file_name", "folder_name"):
            val = out.get(field)
            if isinstance(val, str) and normalize_text(val) in deictic:
                out[field] = str(self.last_operated_path)
        return out

    def execute_actions(self, command_data, confirm_callback=None, speak_feedback=False):
        if not isinstance(command_data, dict):
            return {"success": False, "message": "Invalid command data.", "results": []}

        # Clear stale pending confirmation/candidates when user issues an unrelated command
        if command_data.get("_discard_pending_clarification"):
            self.delete_batch = None
            self.clear_pending_confirmation()
            self._sync_pending_candidates([])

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

        if any(a.get("intent") == "stop_action" for a in valid_actions):
            res = self.execute_one({"intent": "stop_action"}, confirm_callback)
            return {"success": True, "message": res.get("message", "Stopped."), "results": [res]}

        self.cancel_event.clear()

        top_lang = command_data.get("detected_language")
        for a in valid_actions:
            if top_lang and "_detected_language" not in a:
                a["_detected_language"] = top_lang

        has_dependency = len(valid_actions) > 1 and any(
            a.get("intent") in (
                "open_application", "switch_application", "open_local_file",
                "create_structure", "scaffold_folder", "move_item", "copy_item",
                "delete_item", "trash_item", "restore_item", "rename_item",
                "edit_text_file", "compare_files", "merge_files", "annotate_pdf",
                "zip_items", "unzip_archive", "organize_folder", "pin_folder",
                "calculate", "click", "click_element", "type_text", "type_into_element",
                "press_key", "scroll", "confirm_action", "undo_last_action"
            )
            for a in valid_actions
        )

        website_actions = [a for a in valid_actions if a.get("intent") == "open_website"]
        other_actions = [a for a in valid_actions if a.get("intent") != "open_website"]

        results = []

        if len(website_actions) >= 2:
            ok, msg = self.open_multiple_websites_same_window(website_actions)
            res = {"success": ok, "intent": "open_website", "message": msg}
            results.append(res)
            self._record_session_action("open_website", ok, msg)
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
                res = self.execute_one(self._resolve_chain_references(action_data), confirm_callback)
                results.append(res)
                if res.get("needs_confirmation") or res.get("needs_clarification"):
                    break
            else:
                results.append(self._run_delete_batch(delete_actions, confirm_callback))
            actions_to_run = []
        elif has_dependency or len(actions_to_run) == 1:
            for action_data in actions_to_run:
                res = self.execute_one(self._resolve_chain_references(action_data), confirm_callback)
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
            if not r.get("needs_confirmation") and not r.get("needs_clarification"):
                self._record_session_action(
                    r.get("intent", "unknown"),
                    bool(r.get("success")),
                    r.get("message", "")
                )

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
        elif not outcome.get("success"):
            speak_error(text=outcome.get("message"), context=context)
        else:
            # Keep voice feedback concise: speak on direct queries, silent on routine actions
            results = outcome.get("results") or []
            query_intents = {
                "conversational_response", "get_time", "get_date",
                "get_temperature", "get_running_status", "get_metadata",
                "find_duplicates", "search_files", "compare_files",
                "session_recap",
            }
            if any(r.get("intent") in query_intents for r in results):
                msg = next((r.get("message") for r in results if r.get("message")), None)
                speak_success(text=msg, context=context)

    def execute_one(self, data, confirm_callback=None):
        intent = str(data.get("intent", "unknown")).lower()
        target = data.get("target") or data.get("application") or ""
        query = data.get("query") or target
        action = str(data.get("action") or "").lower()
        phonetic = data.get("english_phonetic")
        symbol_variant = data.get("symbol_variant")
        lang = data.get("_detected_language") or "en"

        handlers = {
            "open_application":
                lambda: self.open_application(
                    target,
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "close_application":
                lambda: self.close_application(target, english_phonetic=phonetic),

            "switch_application":
                lambda: self.switch_application(target, english_phonetic=phonetic),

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

            "press_key":
                lambda: self.press_key(data.get("key") or action or target),

            "list_ui_elements":
                lambda: self.list_ui_elements_result(),

            "scroll":
                lambda: self.scroll(action, data.get("amount", 4)),

            "go_back":
                lambda: self.go_back(),

            "go_forward":
                lambda: self.browser_key("Alt+Right"),

            "go_home":
                lambda: self.go_home_folder() if self.last_context_kind == "folder" else self.browser_key("Alt+Home"),

            "increase_volume":
                lambda: self.change_volume("up", data.get("amount", 10)),

            "decrease_volume":
                lambda: self.change_volume("down", data.get("amount", 10)),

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

            "empty_trash":
                lambda: self.empty_trash(),

            "move_item":
                lambda: self.move_item(
                    data.get("source_path") or target,
                    data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    parent_folder=data.get("parent_folder"),
                    extension=data.get("extension"),
                    query=data.get("query"),
                    recency=data.get("recency"),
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

            "compare_files":
                lambda: self.compare_txt_files(
                    data.get("source_path") or data.get("file_name") or target,
                    data.get("secondary_target") or data.get("destination_path"),
                    parent_folder=data.get("parent_folder"),
                    english_phonetic=phonetic,
                ),

            "merge_files":
                lambda: self.merge_txt_files(
                    data.get("source_path") or data.get("file_name") or target,
                    data.get("secondary_target") or data.get("destination_path"),
                    output_name=data.get("new_name"),
                    parent_folder=data.get("parent_folder"),
                    english_phonetic=phonetic,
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

            "calculate":
                lambda: self.calculate_expression(
                    data.get("text") or data.get("query") or target
                ),

            "session_recap":
                lambda: self.session_recap(lang=lang),

            "stop_action":
                lambda: self.stop_action(),

            "undo_last_action":
                lambda: self.undo_last_action(),

            "get_running_status":
                lambda: self.get_running_status(lang=lang),

            "get_time":
                lambda: self.get_time(lang=lang),

            "get_date":
                lambda: self.get_date(lang=lang),

            "get_temperature":
                lambda: self.get_temperature(query=target or query, lang=lang),

            "search_files":
                lambda: self.search_files(
                    query=data.get("query") or target,
                    extension=data.get("extension"),
                    recency=data.get("recency"),
                    parent_folder=data.get("parent_folder"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant
                ),

            "zip_items":
                lambda: self.zip_items(
                    source_path=data.get("source_path") or target,
                    destination_path=data.get("destination_path") or data.get("new_name"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    parent_folder=data.get("parent_folder")
                ),

            "unzip_archive":
                lambda: self.unzip_archive(
                    source_path=data.get("source_path") or data.get("file_name") or target,
                    destination_path=data.get("destination_path"),
                    english_phonetic=phonetic,
                    symbol_variant=symbol_variant,
                    parent_folder=data.get("parent_folder")
                ),

            "scaffold_folder":
                lambda: self.scaffold_folder(
                    folder_name=data.get("folder_name") or target,
                    subfolders=data.get("subfolders"),
                    parent_target=target if data.get("folder_name") else data.get("parent_folder"),
                    preset=data.get("preset"),
                    english_phonetic=phonetic
                ),

            "organize_folder":
                lambda: self.organize_folder(
                    target=target or data.get("parent_folder"),
                    extension=data.get("extension"),
                    english_phonetic=phonetic
                ),

            "pin_folder":
                lambda: self.pin_folder(
                    action=action or "pin",
                    target=target,
                    bookmark_name=data.get("bookmark_name") or data.get("new_name"),
                    english_phonetic=phonetic
                ),

            "find_duplicates":
                lambda: self.find_duplicates(
                    target=target or data.get("parent_folder"),
                    english_phonetic=phonetic
                ),

            "confirm_action":
                lambda: self.confirm_pending_action(action),

            "conversational_response":
                lambda: (True, data.get("response_text") or "How can I help?")
        }

        handler = handlers.get(intent)
        if not handler:
            return {"success": False, "intent": intent, "message": f"Unsupported intent: {intent}"}

        try:
            outcome = handler()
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

        if not isinstance(payload, dict):
            return False, "Invalid confirmation payload."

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

        if kind == "overwrite_move":
            return self._perform_move(
                Path(payload["src"]),
                Path(payload["dst"]),
                overwrite=True
            )

        if kind == "bulk_move":
            return self._perform_bulk_move(
                payload.get("sources", []),
                Path(payload["dst"])
            )

        if kind == "organize_folder":
            return self._perform_organize_folder(
                Path(payload["folder"]),
                extension=payload.get("extension")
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

        if kind == "overwrite_zip":
            return self._perform_zip(
                Path(payload["src"]),
                Path(payload["dst"]),
                overwrite=True
            )

        if kind == "empty_trash":
            return self._perform_empty_trash()

        if kind == "trash_duplicates":
            return self._perform_trash_duplicates(payload.get("paths", []))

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

    def open_application(self, name, english_phonetic=None, symbol_variant=None, new_window=False):
        if not name or not isinstance(name, str):
            return False, "Application or website name is missing."

        raw_name = name.strip()
        wants_new = bool(new_window) or bool(
            re.search(r"\b(new\s+window|another\s+window|نافذة\s+جديدة|نافذه\s+جديده)\b", raw_name, re.IGNORECASE)
        )
        clean_target = re.sub(
            r"\b(new\s+window|another\s+window|نافذة\s+جديدة|نافذه\s+جديده)\b",
            "",
            raw_name,
            flags=re.IGNORECASE,
        ).strip() or raw_name

        candidates = self._ordered_candidates(clean_target, english_phonetic)
        if not isinstance(candidates, list):
            candidates = [clean_target]

        launch_cmd = self._find_installed_desktop_app(candidates)

        if isinstance(launch_cmd, (list, tuple)) and launch_cmd:
            launch_cmd = list(launch_cmd)
            bin_name = os.path.basename(str(launch_cmd[0]))

            # Reuse already-open application window unless user explicitly requested a new window
            if not wants_new:
                matched_wins, matched_pids = self._match_live_targets(candidates + [bin_name])
                if isinstance(matched_wins, list) and matched_wins:
                    chosen = self._pick_target_window(matched_wins)
                    if isinstance(chosen, dict) and chosen.get("window_id"):
                        self._record_focus()
                        if self._focus_window_id(chosen["window_id"]):
                            self.last_context_kind = "app"
                            return True, f"Focused {clean_target}."
                if matched_pids and self._focus_window_by_name(candidates + [bin_name]):
                    self.last_context_kind = "app"
                    return True, f"Focused {clean_target}."

            self._record_focus()
            if bin_name == "ptyxis" and "--new-window" not in launch_cmd:
                launch_cmd.append("--new-window")

            live_before = self.get_live_open_state()
            before_ids = {
                w["window_id"] for w in live_before
                if isinstance(w, dict) and w.get("window_id")
            }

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
                    timeout=3.5
                )
                if opened or proc.poll() == 0:
                    self.last_context_kind = "app"
                    return True, f"Opened {clean_target}."
                return False, f"Launched {clean_target}, but its window did not appear in time."
            except OSError as error:
                return False, f"Could not launch {clean_target}: {error}"

        # Fast-skip Home directory walk if the target is clearly a website or URL
        norm_cands = {normalize_text(c) for c in candidates if c}
        known_sites = self._KNOWN_WEB_TARGETS if isinstance(self._KNOWN_WEB_TARGETS, set) else set()
        learned_keys = set(self.learned_sites.keys()) if isinstance(self.learned_sites, dict) else set()
        is_web_target = (
            raw_name.lower().startswith(("http://", "https://"))
            or bool(norm_cands & known_sites)
            or bool(norm_cands & learned_keys)
        )
        if is_web_target:
            return self.open_website(clean_target, english_phonetic=english_phonetic)

        # Also check pinned folders if spoken name is a bookmark
        pinned = self._resolve_pinned_folder(clean_target)
        if pinned is not None:
            return self._open_path_with_xdg(pinned)

        matched_paths = self._scoped_search(
            target=clean_target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=4
        )
        if not isinstance(matched_paths, list):
            matched_paths = []
        if len(matched_paths) == 1:
            return self._open_path_with_xdg(matched_paths[0])
        if len(matched_paths) > 1:
            self._sync_pending_candidates(matched_paths[:30], operation="open")
            return self._format_disambiguation_prompt(clean_target, self.last_search_candidates, "أفتح")

        return self.open_website(clean_target, english_phonetic=english_phonetic)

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

    def _pick_target_window(self, matched_windows):
        """Select ONLY the active/focused window or most recently focused matching window."""
        if not matched_windows:
            return None
        active_id = self._get_active_window_id()
        if active_id:
            for w in matched_windows:
                try:
                    if f"0x{int(w['window_id'], 16):08x}" == active_id:
                        return w
                except (ValueError, TypeError):
                    if w["window_id"] == active_id:
                        return w
        for wid in reversed(self.focus_history):
            for w in matched_windows:
                try:
                    if f"0x{int(w['window_id'], 16):08x}" == wid:
                        return w
                except (ValueError, TypeError):
                    if w["window_id"] == wid:
                        return w
        return matched_windows[-1]

    def close_application(self, name, english_phonetic=None, bypass_confirm=False):
        """
        Close Voxy genuinely, or close ONLY the active/focused window or browser tab
        matching target and restore previous window focus via focus_history.
        """
        if not name:
            return False, "Application or folder name is missing."

        candidates = self._ordered_candidates(name, english_phonetic)
        is_voxy = any(k in self.normalize_name(c) for c in candidates for k in ("voxy", "فوكسي", "فوكس"))

        if is_voxy:
            if callable(self.on_exit_voxy):
                try:
                    self.on_exit_voxy()
                except Exception:
                    pass
            else:
                import threading
                threading.Timer(0.25, lambda: os._exit(0)).start()
            return True, "Closing Voxy. Goodbye!"

        matched_windows, matched_pids = self._match_live_targets(candidates)
        if not matched_windows and not matched_pids:
            return False, f"Could not find any open window, folder, or application matching '{name}'."

        target_win = self._pick_target_window(matched_windows)

        if not bypass_confirm:
            check_wins = [target_win] if target_win else []
            has_unsaved = any(
                self._title_looks_unsaved(win.get("title") or "") or self._has_unsaved_draft(win)
                for win in check_wins
            )
            if not has_unsaved and not check_wins and matched_pids:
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

        if target_win:
            win_id = target_win["window_id"]
            wm_class = (target_win.get("wm_class") or "").lower()
            comm = (target_win.get("comm") or "").lower()
            is_browser = any(b in wm_class or b in comm for b in ("firefox", "chrome", "chromium", "brave"))
            is_browser_app_name = any(
                b in self.normalize_name(c)
                for c in candidates
                for b in ("firefox", "chrome", "chromium", "brave", "browser", "المتصفح", "فايرفوكس", "كروم")
            )

            # Closing a website/tab inside a browser: close ONLY that tab/window, never kill all Firefox
            if is_browser and not is_browser_app_name and PYAUTOGUI_AVAILABLE:
                self._focus_window_id(win_id)
                time.sleep(0.12)
                pyautogui.hotkey("ctrl", "w")
                time.sleep(0.25)
                self._restore_previous_focus(exclude_win_ids={win_id})
                return True, f"Closed {name}."

            if which("wmctrl"):
                self.run_command(["wmctrl", "-ic", win_id], timeout=3)
            elif which("xdotool"):
                try:
                    self.run_command(["xdotool", "windowclose", str(int(win_id, 16))], timeout=3)
                except ValueError:
                    pass

            try:
                norm_wid = f"0x{int(win_id, 16):08x}"
                self.focus_history = [w for w in self.focus_history if w != norm_wid]
            except ValueError:
                pass

            time.sleep(0.35)
            self._restore_previous_focus(exclude_win_ids={win_id})
            return True, f"Closed {name}."

        # Only terminate PID if there were no GUI windows at all (headless process)
        if matched_pids:
            self.run_command(["kill", "-TERM", matched_pids[0]])
            time.sleep(0.3)

        return True, f"Closed {name}."

    def switch_application(self, target, english_phonetic=None):
        """Focus any open application/window or return to the previous window in focus_history."""
        norm = self.normalize_name(target)
        if not norm or norm in ("previous", "back", "last", "السابق", "اللي قبله", "اللي قبلها"):
            current = self._get_active_window_id()
            if self._restore_previous_focus(exclude_win_ids={current} if current else None):
                return True, "Switched back to previous window."
            return False, "No previous window in focus history."

        candidates = self._ordered_candidates(target, english_phonetic)
        matched_windows, _ = self._match_live_targets(candidates)
        if not matched_windows:
            return False, f"Could not find an open window matching '{target}'."

        self._record_focus()
        chosen = matched_windows[-1]
        if self._focus_window_id(chosen["window_id"]):
            return True, f"Switched to {chosen.get('title') or target}."
        return False, f"Could not focus '{target}'."

    def press_key(self, key_spec):
        """Send a safe keyboard key or shortcut to the currently focused application."""
        if not PYAUTOGUI_AVAILABLE:
            return False, "pyautogui is not available."
        raw = str(key_spec or "").strip().lower()
        if not raw:
            return False, "Key is missing."

        blocked = {"ctrl+alt+del", "ctrl+alt+delete", "super", "win"}
        if raw in blocked:
            return False, "That system shortcut is not allowed."

        aliases = {
            "enter": "return",
            "return": "return",
            "انتر": "return",
            "tab": "tab",
            "escape": "esc",
            "esc": "esc",
            "backspace": "backspace",
            "delete": "delete",
            "space": "space",
            "up": "up",
            "down": "down",
            "left": "left",
            "right": "right",
            "equals": "=",
            "equal": "=",
            "يساوي": "=",
        }
        mapped = aliases.get(raw, raw)
        try:
            if "+" in mapped:
                parts = [p.strip() for p in mapped.split("+") if p.strip()]
                pyautogui.hotkey(*parts)
            else:
                pyautogui.press(mapped)
            return True, f"Pressed {key_spec}."
        except Exception as err:
            return False, f"Key press failed: {err}"

    def get_running_status(self, lang="en"):
        """Return currently active/open windows and notable running user apps."""
        live = self.get_live_open_state()
        active_id = self._get_active_window_id()
        is_ar = (lang == "ar")

        if live:
            items = []
            active_label = None
            for win in live:
                app_name = win.get("comm") or win.get("wm_class", "").split(".")[-1] or "app"
                title = (win.get("title") or "").strip()
                label = f"{app_name}: {title}" if title else app_name
                try:
                    norm_w = f"0x{int(win['window_id'], 16):08x}"
                except ValueError:
                    norm_w = win["window_id"]
                if active_id and norm_w == active_id:
                    active_label = label
                if label not in items:
                    items.append(label)

            if is_ar:
                head = f"النافذة النشطة دلوقتي: {active_label}. " if active_label else ""
                return True, f"{head}البرامج المفتوحة حالياً ({len(items)}): " + "، ".join(items[:8])
            head = f"Currently active: {active_label}. " if active_label else ""
            return True, f"{head}Open windows ({len(items)}): " + ", ".join(items[:8])

        # Fallback to notable running processes if window manager list is empty
        proc_map = self._get_process_info_map()
        common_apps = []
        interesting = ("firefox", "chrome", "code", "nautilus", "gnome-text-editor", "gedit", "gnome-calculator", "vlc", "ptyxis", "gnome-terminal")
        for info in proc_map.values():
            comm = info.get("comm", "")
            if any(k in comm for k in interesting) and comm not in common_apps:
                common_apps.append(comm)
        if common_apps:
            if is_ar:
                return True, "التطبيقات الشغالة حالياً: " + "، ".join(common_apps[:8])
            return True, "Currently running apps: " + ", ".join(common_apps[:8])
        return True, ("مفيش تطبيقات ظاهرة مفتوحة دلوقتي غير فوكسي." if is_ar else "No other user applications appear open right now.")

    def get_time(self, lang="en"):
        now = datetime.now()
        if lang == "ar":
            hour_12 = now.strftime("%I").lstrip("0") or "12"
            minute = now.strftime("%M")
            period = "صباحاً" if now.hour < 12 else "مساءً"
            return True, f"الساعة دلوقتي {hour_12}:{minute} {period}."
        return True, f"It's {now.strftime('%I:%M %p').lstrip('0')}."

    def get_date(self, lang="en"):
        now = datetime.now()
        if lang == "ar":
            days_ar = {
                0: "الإثنين", 1: "الثلاثاء", 2: "الأربعاء",
                3: "الخميس", 4: "الجمعة", 5: "السبت", 6: "الأحد",
            }
            months_ar = {
                1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل",
                5: "مايو", 6: "يونيو", 7: "يوليو", 8: "أغسطس",
                9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر",
            }
            return True, f"النهارده {days_ar[now.weekday()]}، {now.day} {months_ar[now.month]} {now.year}."
        return True, f"Today is {now.strftime('%A, %B')} {now.day}, {now.year}."

    def get_temperature(self, query="", lang="en"):
        """Read local thermal sensors if asked about device/CPU, or state naturally if local weather temperature is unavailable."""
        q_cf = str(query or "").casefold()
        asks_device = any(k in q_cf for k in ("cpu", "device", "system", "laptop", "pc", "المعالج", "الجهاز", "اللابتوب", "البروسيسور"))

        temps = []
        for p in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
            try:
                raw = Path(p).read_text(encoding="utf-8").strip()
                val = int(raw) / 1000.0
                if -20.0 <= val <= 130.0:
                    temps.append(val)
            except Exception:
                continue

        if asks_device and temps:
            avg_t = sum(temps) / len(temps)
            if lang == "ar":
                return True, f"درجة حرارة الجهاز الحالية حوالي {avg_t:.1f} درجة مئوية."
            return True, f"Your system temperature is currently around {avg_t:.1f}°C."

        if lang == "ar":
            if temps:
                return True, f"درجة حرارة الطقس المحلية مش متاحة من غير إنترنت، لكن حرارة الجهاز الحالية {temps[0]:.1f} درجة مئوية."
            return True, "مفيش مصدر محلي متاح لدرجة حرارة الطقس دلوقتي."
        if temps:
            return True, f"Local weather temperature isn't available from local system sources, though your device sensor reads {temps[0]:.1f}°C."
        return True, "Local temperature data is not available from system sources right now."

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

        try:
            self._record_focus()
            live_before = self.get_live_open_state()
            ff_already_open = any(
                isinstance(w, dict) and ("firefox" in str(w.get("wm_class") or "").lower() or "firefox" in str(w.get("comm") or "").lower())
                for w in live_before
            )
            before_ids = {
                w["window_id"] for w in live_before
                if isinstance(w, dict) and w.get("window_id")
            }
            subprocess.Popen(
                [firefox, "--new-tab", url] if ff_already_open else [firefox, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True
            )
            if not ff_already_open:
                self._wait_until_new_window_or_app_opens(["firefox"], before_ids, timeout=3.5)
            self._focus_browser_window("firefox")
            self._record_focus()
            self.last_context_kind = "browser"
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

    def _get_current_volume_state(self, backend):
        """Return (percent_int_or_None, is_muted_bool)."""
        if backend == "wpctl":
            res = self.run_command(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=2)
            if res and res.returncode == 0:
                m = re.search(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)", res.stdout)
                muted = "[MUTED]" in res.stdout.upper()
                if m:
                    return max(0, min(100, int(round(float(m.group(1)) * 100)))), muted
        elif backend == "pactl":
            res = self.run_command(["pactl", "get-sink-volume", "@DEFAULT_AUDIO_SINK@"], timeout=2)
            muted_res = self.run_command(["pactl", "get-sink-mute", "@DEFAULT_AUDIO_SINK@"], timeout=2)
            muted = bool(muted_res and "yes" in (muted_res.stdout or "").lower())
            if res and res.returncode == 0:
                m = re.search(r"(\d+)%", res.stdout)
                if m:
                    return max(0, min(100, int(m.group(1)))), muted
        return None, False

    def change_volume(self, direction, amount=10):
        backend = self.volume_backend()
        if not backend:
            return False, "No supported volume controller found."

        try:
            step = max(1, min(100, int(amount)))
        except (ValueError, TypeError):
            step = 10

        current, is_muted = self._get_current_volume_state(backend)

        # When raising from zero/low/muted, ensure unmuted and at least 10-step pacing when small default
        if direction == "up":
            if is_muted:
                self.mute(False)
            if current is not None and current <= 10 and step < 10:
                step = 10

        if current is not None:
            target_vol = max(0, min(100, current + step if direction == "up" else current - step))
            if backend == "wpctl":
                result = self.run_command(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{target_vol}%"])
            else:
                result = self.run_command(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{target_vol}%"])
            if result and result.returncode == 0:
                return True, f"Volume set to {target_vol}%."
            return False, "Volume change failed."

        val = f"{step}%+" if direction == "up" else f"{step}%-"
        pval = f"+{step}%" if direction == "up" else f"-{step}%"

        if backend == "wpctl":
            result = self.run_command(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", val])
        else:
            result = self.run_command(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", pval])

        if result and result.returncode == 0:
            return True, f"Volume {'increased' if direction == 'up' else 'decreased'} by {step}%."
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
            q_clean = q
            # Map "Home/..." or "home/..." to home root when ~/Home doesn't literally exist
            m_home = re.match(r"^(?:home|هوم|الهوم)[\\/](.+)$", q_clean, re.IGNORECASE)
            if m_home and not (home / "Home").exists() and not (home / "home").exists():
                cand_path = home / m_home.group(1)
            else:
                cand_path = Path(q_clean).expanduser()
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
        only_files=False,
        canon_keys=None,
        expected_ext=None,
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
        canon_set = set(canon_keys or ())
        scanned = 0

        for current, dirs, files in os.walk(root, followlinks=False):
            if self.cancel_event.is_set() or scanned >= self.MAX_SCAN_ENTRIES:
                break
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
                scanned += 1
                if scanned > self.MAX_SCAN_ENTRIES:
                    break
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

                if canon_set:
                    if expected_ext and not full_path.is_dir() and full_path.suffix.casefold() != expected_ext:
                        pass
                    else:
                        item_canon = canonical_phonetic_keys(item, strip_ext=False)
                        if not only_dirs:
                            item_canon |= canonical_phonetic_keys(item, strip_ext=True)
                        if item_canon & canon_set:
                            exact_matches.append(full_path)
                            seen_paths.add(p_str)
                            continue

                is_similar = False
                for nt in norm_targets:
                    if len(nt) >= 3 and (nt in item_norm or item_norm in nt):
                        is_similar = True
                        break
                    if abs(len(nt) - len(item_norm)) <= max(3, int(len(nt) * 0.35)):
                        ratio = difflib.SequenceMatcher(None, nt, item_norm).ratio()
                        if ratio >= 0.74:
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
        """Single-pass cross-language + literal + symbol + phonetic search inside Home."""
        if self.security._looks_like_path(str(target or "")):
            # Allow "Home/..." when ~/Home doesn't exist
            t_str = str(target).strip()
            m_home = re.match(r"^(?:home|هوم|الهوم)[\\/](.+)$", t_str, re.IGNORECASE)
            if not (m_home and not (self._home_root() / "Home").exists()):
                ok_path, _ = self.security._inside_home(t_str, must_exist=False)
                if not ok_path:
                    return []

        english_queries = self.name_resolver.english_candidates(
            target, english_phonetic=english_phonetic
        )
        arabic_queries = self.name_resolver.arabic_fallback_candidates(
            target, english_phonetic=english_phonetic
        )

        all_queries = list(english_queries)
        if symbol_variant and str(symbol_variant).strip():
            sym_clean = str(symbol_variant).strip()
            if sym_clean.casefold() not in {c.casefold() for c in all_queries}:
                all_queries.append(sym_clean)
        for aq in arabic_queries:
            if aq not in all_queries:
                all_queries.append(aq)

        # Build shared canonical phonetic keys so Arabic & English equivalents (e.g. "ستار" & "Star")
        # are ALWAYS collected together as multi-match candidates across ALL commands.
        canon_keys = set()
        expected_ext = None
        raw_t = str(target or "").strip()
        if "." in raw_t and not raw_t.startswith(".") and " " not in raw_t.rsplit(".", 1)[1]:
            maybe_ext = raw_t.rsplit(".", 1)[1]
            if 1 <= len(maybe_ext) <= 6 and maybe_ext.isalnum():
                expected_ext = "." + maybe_ext.casefold()

        for src in (target, english_phonetic):
            if src and str(src).strip():
                canon_keys |= canonical_phonetic_keys(str(src), strip_ext=False)
                if not expected_ext:
                    canon_keys |= canonical_phonetic_keys(str(src), strip_ext=True)

        exact_hits, fuzzy_hits = self._fast_search_candidates(
            all_queries,
            search_root=search_root,
            max_depth=max_depth,
            only_dirs=only_dirs,
            only_files=only_files,
            canon_keys=canon_keys,
            expected_ext=expected_ext,
        )

        if exact_hits:
            return exact_hits
        return fuzzy_hits

    def _scoped_search(
        self,
        target,
        english_phonetic=None,
        symbol_variant=None,
        max_depth=5,
        only_dirs=False,
        only_files=False,
        search_root=None
    ):
        """Search strictly inside current_directory when inside an open folder, else Home."""
        home = self._home_root()
        if search_root is not None:
            return self._search_with_literal_and_symbol_logic(
                target=target,
                english_phonetic=english_phonetic,
                symbol_variant=symbol_variant,
                search_root=search_root,
                max_depth=max_depth,
                only_dirs=only_dirs,
                only_files=only_files,
            )

        raw_t = str(target or "").strip()
        is_explicit_path = self.security._looks_like_path(raw_t)
        active_dir = self.current_directory or home

        if active_dir != home and active_dir.is_dir() and not is_explicit_path:
            hits = self._search_with_literal_and_symbol_logic(
                target=target,
                english_phonetic=english_phonetic,
                symbol_variant=symbol_variant,
                search_root=active_dir,
                max_depth=1,
                only_dirs=only_dirs,
                only_files=only_files,
            )
            if hits:
                return hits

            hits = self._search_with_literal_and_symbol_logic(
                target=target,
                english_phonetic=english_phonetic,
                symbol_variant=symbol_variant,
                search_root=active_dir,
                max_depth=4,
                only_dirs=only_dirs,
                only_files=only_files,
            )
            if hits:
                return hits

            if not only_files:
                pinned = self._resolve_pinned_folder(raw_t)
                if pinned is not None:
                    return [pinned]
                norm_t = normalize_text(raw_t)
                std_map = {"home": home, "هوم": home, "الهوم": home}
                for pname in self.security.PROTECTED_NAMES:
                    std_map[pname.casefold()] = home / pname
                for k_name, ar_list in self.name_resolver.aliases.items():
                    if k_name in std_map and any(normalize_text(a) == norm_t for a in ar_list):
                        if std_map[k_name].exists():
                            return [std_map[k_name].resolve()]
                if norm_t in std_map and std_map[norm_t].exists():
                    return [std_map[norm_t].resolve()]

            return []

        return self._search_with_literal_and_symbol_logic(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            search_root=home,
            max_depth=max_depth,
            only_dirs=only_dirs,
            only_files=only_files,
        )

    def _open_path_with_xdg(self, path_obj):
        allowed, resolved, msg = self.security.validate_path_inside_home(path_obj, must_exist=True, allow_hidden=False)
        if not allowed:
            return False, msg

        self._record_focus()
        opener = (which("nautilus") if resolved.is_dir() else None) or which("xdg-open")
        if not opener:
            return False, "xdg-open is not installed."
        try:
            before_ids = {w["window_id"] for w in self.get_live_open_state()}
            subprocess.Popen(
                [opener, str(resolved)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True
            )
            if resolved.is_dir():
                self._set_current_directory(resolved, push_history=True)
                self._wait_until_new_window_or_app_opens([resolved.name, "nautilus", "thunar", "dolphin"], before_ids, timeout=3.5)
            else:
                self._wait_until_new_window_or_app_opens([resolved.stem], before_ids, timeout=2.5)
            self._record_focus()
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
        t_cf = str(target).strip().casefold()
        if t_cf in ("trash", "سلة المهملات", "المحذوفات", "المهملات", "سله المهملات", "recycle bin"):
            return self.list_trash()

        if parent_folder:
            parent_matches = self._scoped_search(
                target=parent_folder,
                max_depth=3,
                only_dirs=True
            )
            if len(parent_matches) == 1 and parent_matches[0].is_dir():
                parent_path = parent_matches[0]
                matches = self._scoped_search(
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

        pinned = self._resolve_pinned_folder(target)
        matches = self._scoped_search(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5
        )
        if not matches and pinned is not None:
            matches = [pinned]

        if not matches:
            scope_note = (
                f" داخل '{self.current_directory}'"
                if self.current_directory and self.current_directory != self._home_root()
                else " على الجهاز"
            )
            return False, f"الملف أو الفولدر '{target}' غير موجود{scope_note}."

        if len(matches) == 1:
            return self._open_path_with_xdg(matches[0])

        self._sync_pending_candidates(matches[:30], operation="open")
        return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح")

    def list_directory(self, target, english_phonetic=None, symbol_variant=None):
        if not target:
            folder = self.current_directory or self._home_root()
            return self._execute_list_on_path(folder)

        self._sync_pending_candidates([])
        t_cf = str(target).strip().casefold()
        if t_cf in ("trash", "سلة المهملات", "المحذوفات", "المهملات", "سله المهملات", "recycle bin"):
            return self.list_trash()

        matches = self._scoped_search(
            target=target,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            max_depth=5,
            only_dirs=True
        )

        if not matches:
            return False, f"الفولدر '{target}' غير موجود."

        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="list")
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح")

        return self._execute_list_on_path(matches[0])

    def _execute_list_on_path(self, folder: Path):
        ok, resolved, sec_msg = self.security.validate_path_inside_home(folder, must_exist=True, allow_hidden=False)
        if not ok:
            return False, sec_msg
        if not resolved.is_dir():
            return False, "The requested path is not a folder."

        open_ok, open_msg = self._open_path_with_xdg(resolved)
        if not open_ok:
            return False, open_msg
        try:
            items = sorted(resolved.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
            if not items:
                return True, f"Opened {resolved} (empty folder)."
            return True, f"Opened {resolved} ({len(items)} items)."
        except OSError:
            return True, f"Opened {resolved}."

    def go_home_folder(self):
        home = self._home_root()
        self._set_current_directory(home, push_history=True)
        return self._open_path_with_xdg(home)

    def go_back(self):
        """Go back to previous/parent folder if in folder context, else browser Alt+Left."""
        home = self._home_root()
        active_wins = self.get_live_open_state()
        active_id = self._get_active_window_id()
        active_is_fm = False
        for w in active_wins:
            try:
                norm_w = f"0x{int(w['window_id'], 16):08x}"
            except ValueError:
                norm_w = w["window_id"]
            if active_id and norm_w == active_id:
                comm = (w.get("comm") or "").lower()
                cls = (w.get("wm_class") or "").lower()
                if any(fm in comm or fm in cls for fm in ("nautilus", "thunar", "dolphin", "nemo", "files")):
                    active_is_fm = True
                break

        if active_is_fm or (self.last_context_kind == "folder" and self.current_directory != home):
            prev_dir = self.dir_history.pop() if self.dir_history else (
                self.current_directory.parent if self.current_directory != home else home
            )
            ok, resolved, _ = self.security.validate_path_inside_home(prev_dir, must_exist=True, allow_hidden=False)
            if ok and resolved.is_dir():
                self.current_directory = resolved
            else:
                self.current_directory = home
            self._sync_current_dir_context()
            if active_is_fm and PYAUTOGUI_AVAILABLE:
                pyautogui.hotkey("alt", "left")
                return True, f"Went back to {self.current_directory}."
            return self._open_path_with_xdg(self.current_directory)

        return self.browser_key("Alt+Left")

    def delete_item(self, target, confirm_callback=None, english_phonetic=None, symbol_variant=None, permanent=False):
        if not target:
            return False, "Target is missing."

        self.delete_batch = None
        self._sync_pending_candidates([])

        matches = self._scoped_search(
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

        # Single match: do NOT delete immediately. Validate inside Home, then ask
        # explicit confirmation naming the exact target path. Execute only after
        # the user affirms (confirm_action -> _perform_actual_delete).
        path = matches[0]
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

        question = (
            "هل تريدين مسح هذا العنصر:\n"
            f"{resolved_path}\n"
            "(قولي موافقة / تمام للتأكيد، أو إلغاء للتراجع)"
        )
        return self._request_voice_confirmation(
            question,
            {"kind": "delete", "path": str(resolved_path), "permanent": bool(permanent)}
        )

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
            matches = self._scoped_search(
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

        return self._perform_actual_delete(resolved_path, permanent=False)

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

        from urllib.parse import quote
        dest_in_trash = files_dir / trash_name
        deleted_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        info_path = info_dir / f"{trash_name}.trashinfo"
        encoded_orig = quote(str(resolved_path), safe="/")
        info_content = f"[Trash Info]\nPath={encoded_orig}\nDeletionDate={deleted_at}\n"

        shutil.move(str(resolved_path), str(dest_in_trash))
        info_path.write_text(info_content, encoding="utf-8")

        entry = {
            "trash_name": trash_name,
            "original_name": resolved_path.name,
            "original_path": str(resolved_path),
            "trash_file": str(dest_in_trash),
            "info_file": str(info_path),
            "deleted_at": deleted_at,
            "is_dir": dest_in_trash.is_dir(),
        }
        entries = self._load_trash_index()
        entries.append(entry)
        self._save_trash_index(entries)
        self._push_undo({"kind": "restore_trash", "entry": entry})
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

    def _open_trash_directly(self):
        files_dir, _, _ = self._trash_paths()
        files_dir.mkdir(parents=True, exist_ok=True)
        self._record_focus()
        try:
            if which("nautilus"):
                subprocess.Popen(
                    ["nautilus", "trash:///"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            elif which("gio"):
                subprocess.Popen(
                    ["gio", "open", "trash:///"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            elif which("xdg-open"):
                subprocess.Popen(
                    ["xdg-open", str(files_dir)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except OSError:
            pass

    def list_trash(self):
        self._open_trash_directly()
        entries = self._collect_trash_entries()
        entries.sort(key=lambda e: e.get("deleted_at", ""), reverse=True)
        if not entries:
            return True, "Opened Trash (currently empty)."
        recent = [f"{e['original_name']}" for e in entries[:5]]
        return True, f"Opened Trash ({len(entries)} items; most recent: {', '.join(recent)})."

    def empty_trash(self):
        entries = self._collect_trash_entries()
        if not entries:
            return True, "سلة المهملات (Trash) فارغة بالفعل."
        return self._request_voice_confirmation(
            f"تحذير: إفراغ سلة المهملات هيحذف {len(entries)} عناصر نهائياً ولا يمكن التراجع عنه.\nمتأكدة؟ (قولي موافقة / تمام للتأكيد، أو إلغاء)",
            {"kind": "empty_trash"}
        )

    def _perform_empty_trash(self):
        files_dir, info_dir, _ = self._trash_paths()
        removed = 0
        for d in (files_dir, info_dir):
            if not d.exists():
                continue
            for item in list(d.iterdir()):
                try:
                    if item.is_dir() and not item.is_symlink():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                    if d == files_dir:
                        removed += 1
                except OSError:
                    pass
        self._save_trash_index([])
        return True, f"Emptied Trash ({removed} items permanently removed)."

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
            p_matches = self._scoped_search(
                target=parent_folder, max_depth=4, only_dirs=True
            )
            if len(p_matches) == 1:
                search_root = p_matches[0]

        src_matches = self._scoped_search(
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
            pinned = self._resolve_pinned_folder(destination_path)
            if pinned is not None:
                dst_matches = [pinned]
        if not dst_matches:
            return False, f"الفولدر الوجهة '{destination_path}' غير موجود على الجهاز."

        destination_resolved = dst_matches[0].resolve()
        ok, src, dst, sec_msg = self.security.validate_move_target(source_resolved, destination_resolved)
        if not ok:
            return False, sec_msg

        new_path = dst / src.name
        if new_path.exists() or new_path.is_symlink():
            return self._request_voice_confirmation(
                f"العنصر '{new_path}' موجود بالفعل في الوجهة. هل تريدين استبداله؟",
                {"kind": "overwrite_move", "src": str(src), "dst": str(dst)}
            )

        return self._perform_move(src, dst, overwrite=False)

    def _perform_move(self, src: Path, dst_dir: Path, overwrite=False):
        ok, src_res, dst_res, sec_msg = self.security.validate_move_target(src, dst_dir)
        if not ok:
            return False, sec_msg
        try:
            new_path = dst_res / src_res.name
            if new_path.exists() or new_path.is_symlink():
                if not overwrite:
                    return False, "An item with the same name already exists."
                if new_path.is_dir() and not new_path.is_symlink():
                    shutil.rmtree(new_path)
                else:
                    new_path.unlink()
            shutil.move(str(src_res), str(new_path))
            self._push_undo({"kind": "move", "src": str(src_res), "dst": str(new_path)})
            if self.current_directory == src_res:
                self._set_current_directory(new_path, push_history=False)
            return True, f"Moved {src_res} to {new_path}."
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
            p_matches = self._scoped_search(
                target=parent_folder, max_depth=4, only_dirs=True
            )
            if len(p_matches) == 1:
                search_root = p_matches[0]

        src_matches = self._scoped_search(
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
            pinned = self._resolve_pinned_folder(destination_path)
            if pinned is not None:
                dest_candidate = pinned
            else:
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
            if not overwrite:
                self._push_undo({"kind": "delete_created", "path": str(dst_final)})
            return True, f"Copied {src} to {dst_final}."
        except OSError as error:
            return False, str(error)

    def rename_item(self, source_path, new_name, english_phonetic=None, symbol_variant=None):
        if not source_path or not new_name:
            return False, "Current name or new name is missing."

        self._sync_pending_candidates([])

        matches = self._scoped_search(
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
            self._push_undo({"kind": "rename", "old": str(src), "new": str(target_path)})
            if self.current_directory == src:
                self._set_current_directory(target_path, push_history=False)
            return True, f"Renamed '{src}' to '{target_path}'."
        except OSError as error:
            return False, str(error)

    def get_metadata(self, target, parent_folder=None, english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Target is missing."

        self._sync_pending_candidates([])
        search_root = None
        if parent_folder:
            p_matches = self._scoped_search(
                target=parent_folder, max_depth=4, only_dirs=True
            )
            if len(p_matches) == 1:
                search_root = p_matches[0]

        matches = self._scoped_search(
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
            # Content preview for small text-like files inside Home (safe, bounded read).
            if not resolved.is_dir() and resolved.suffix.lower() in (
                ".txt", ".md", ".log", ".csv", ".py", ".json", ".ini", ".cfg",
            ):
                try:
                    with resolved.open("r", encoding="utf-8", errors="replace") as fh:
                        preview_lines = []
                        for _ in range(6):
                            line = fh.readline()
                            if not line:
                                break
                            preview_lines.append(line.rstrip("\n"))
                    if preview_lines:
                        details += "\nPreview:\n" + "\n".join(f"  {ln}" for ln in preview_lines)
                except OSError:
                    pass
            return True, details
        except OSError as error:
            return False, str(error)

    # ------------------------------------------------------------------
    # .TXT COMPARE / MERGE (inside Home)
    # ------------------------------------------------------------------
    def _read_txt_lines(self, path: Path):
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                return fh.read().splitlines()
        except OSError:
            return None

    def compare_txt_files(self, source_path, secondary_target, parent_folder=None,
                          english_phonetic=None, symbol_variant=None):
        """Line/word diff comparison of two .txt files inside Home."""
        if not source_path or not secondary_target:
            return False, "Two .txt files are required for comparison."

        self._sync_pending_candidates([])
        base = self._resolve_folder_path(parent_folder) if parent_folder else (
            self.current_directory or self._home_root())

        matches = self._scoped_search(
            target=source_path, english_phonetic=english_phonetic,
            symbol_variant=symbol_variant, search_root=base,
            max_depth=5, only_files=True,
        )
        txt_matches = [m for m in matches if m.suffix.lower() == ".txt"]
        if len(txt_matches) != 1:
            if len(txt_matches) > 1:
                self._sync_pending_candidates(txt_matches[:30], operation="compare_txt")
                return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أقارن")
            return False, f"الملف النصي الأول '{source_path}' غير موجود أو غير محدد بشكل فريد."

        first = txt_matches[0]

        sec_matches = self._scoped_search(
            target=secondary_target, english_phonetic=english_phonetic,
            symbol_variant=symbol_variant, search_root=base,
            max_depth=5, only_files=True,
        )
        sec_txt = [m for m in sec_matches if m.suffix.lower() == ".txt"]
        if len(sec_txt) != 1:
            if len(sec_txt) > 1:
                self._sync_pending_candidates(sec_txt[:30], operation="compare_txt")
                return self._format_disambiguation_prompt(secondary_target, self.last_search_candidates, "أقارن")
            return False, f"الملف النصي الثاني '{secondary_target}' غير موجود أو غير محدد بشكل فريد."

        second = sec_txt[0]
        lines_a = self._read_txt_lines(first)
        lines_b = self._read_txt_lines(second)
        if lines_a is None or lines_b is None:
            return False, "Could not read one of the .txt files for comparison."

        diff_lines = []
        sm = difflib.SequenceMatcher(None, lines_a, lines_b)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            label = {"replace": "Changed", "delete": "Removed", "insert": "Added"}[tag]
            for k in range(max(i2 - i1, j2 - j1)):
                a_line = lines_a[i1 + k] if i1 + k < i2 else ""
                b_line = lines_b[j1 + k] if j1 + k < j2 else ""
                if tag == "replace":
                    diff_lines.append(f"  {label} line {i1 + k + 1}: '{a_line}' -> '{b_line}'")
                elif tag == "delete":
                    diff_lines.append(f"  {label} line {i1 + k + 1}: '{a_line}'")
                else:
                    diff_lines.append(f"  {label} line {j1 + k + 1}: '{b_line}'")

        words_a = " ".join(lines_a).split()
        words_b = " ".join(lines_b).split()
        summary = (
            f"Compare '{first.name}' vs '{second.name}':\n"
            f"  Lines: {len(lines_a)} vs {len(lines_b)}\n"
            f"  Words: {len(words_a)} vs {len(words_b)}\n"
        )
        if diff_lines:
            summary += "Differences:\n" + "\n".join(diff_lines[:40])
        else:
            summary += "The files are identical."
        return True, summary

    def merge_txt_files(self, source_path, secondary_target, output_name=None,
                        parent_folder=None, english_phonetic=None, symbol_variant=None):
        """Safely merge two .txt files inside Home into a new .txt with collision-free naming."""
        if not source_path or not secondary_target:
            return False, "Two .txt files are required for merging."

        self._sync_pending_candidates([])
        base = self._resolve_folder_path(parent_folder) if parent_folder else (
            self.current_directory or self._home_root())

        matches = self._scoped_search(
            target=source_path, english_phonetic=english_phonetic,
            symbol_variant=symbol_variant, search_root=base,
            max_depth=5, only_files=True,
        )
        txt_matches = [m for m in matches if m.suffix.lower() == ".txt"]
        if len(txt_matches) != 1:
            if len(txt_matches) > 1:
                self._sync_pending_candidates(txt_matches[:30], operation="merge_txt")
                return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أدمج")
            return False, f"الملف النصي الأول '{source_path}' غير موجود."

        first = txt_matches[0]

        sec_matches = self._scoped_search(
            target=secondary_target, english_phonetic=english_phonetic,
            symbol_variant=symbol_variant, search_root=base,
            max_depth=5, only_files=True,
        )
        sec_txt = [m for m in sec_matches if m.suffix.lower() == ".txt"]
        if len(sec_txt) != 1:
            if len(sec_txt) > 1:
                self._sync_pending_candidates(sec_txt[:30], operation="merge_txt")
                return self._format_disambiguation_prompt(secondary_target, self.last_search_candidates, "أدمج")
            return False, f"الملف النصي الثاني '{secondary_target}' غير موجود."

        second = sec_txt[0]
        lines_a = self._read_txt_lines(first) or []
        lines_b = self._read_txt_lines(second) or []
        if lines_a is None or lines_b is None:
            return False, "Could not read one of the .txt files for merging."

        out_name = (output_name or f"{first.stem}_{second.stem}_merged.txt")
        if not out_name.lower().endswith(".txt"):
            out_name += ".txt"
        out_path = (base / out_name).resolve()
        try:
            out_path.relative_to(self._home_root())
        except ValueError:
            return False, "Merge output must be inside your Home folder."
        err = self.security._check_extension(out_path.name, "output file")
        if err:
            return False, err

        ok, resolved_out, sec_msg = self.security.validate_write_target(out_path, overwrite=False)
        if not ok:
            if out_path.exists() or out_path.is_symlink():
                stem = out_path.stem
                suffix = out_path.suffix
                counter = 1
                while True:
                    cand = out_path.parent / f"{stem}_{counter}{suffix}"
                    ok2, resolved2, _ = self.security.validate_write_target(cand, overwrite=False)
                    if ok2 and not cand.exists():
                        resolved_out = resolved2
                        out_path = cand
                        break
                    counter += 1
                    if counter > 99:
                        return False, "Could not find a collision-free merge output name."
            else:
                return False, sec_msg

        try:
            merged = list(lines_a)
            merged.extend(lines_b)
            resolved_out.parent.mkdir(parents=True, exist_ok=True)
            resolved_out.write_text("\n".join(merged) + "\n", encoding="utf-8")
            self._push_undo({"kind": "delete_created", "path": str(resolved_out)})
            return True, f"Merged '{first.name}' and '{second.name}' into '{resolved_out.name}'."
        except OSError as error:
            return False, str(error)

    def edit_text_file(self, target, content=None, action="append", english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Text file name is missing."

        raw_suffix = Path(str(target).strip()).suffix.lower()
        if raw_suffix and raw_suffix not in self.security.TEXT_EDIT_EXTENSIONS:
            return False, "Text editing is restricted to simple .txt files only."

        self._sync_pending_candidates([])
        matches = self._scoped_search(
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
            self._push_undo({"kind": "edit_txt", "path": str(resolved), "prev": existing})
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
            matches = self._scoped_search(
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
            if target:
                base_folder = self._resolve_folder_path(target, english_phonetic=english_phonetic)
            else:
                base_folder = self.current_directory or home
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
                self._push_undo({"kind": "delete_created", "path": str(resolved)})
                return True, f"Created file: {resolved}"

            existed = folder.exists()
            folder.mkdir(parents=True, exist_ok=True)
            if not existed:
                self._push_undo({"kind": "delete_created", "path": str(folder)})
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
            hint_cf = str(parent_hint).strip().casefold()
            # Support case-sensitivity selection hints directly ("capital" / "lowercase" / "الكابيتال" / "السمول")
            if any(k in hint_cf for k in ("capital", "upper", "كابيتال", "كبير")):
                case_matches = [c for c in self.last_search_candidates if any(ch.isupper() for ch in c.name)]
                if len(case_matches) == 1:
                    return self._run_pending_operation_on_chosen(case_matches[0], confirm_callback)
            if any(k in hint_cf for k in ("lower", "small", "سمول", "صغير")):
                case_matches = [c for c in self.last_search_candidates if c.name == c.name.lower()]
                if len(case_matches) == 1:
                    return self._run_pending_operation_on_chosen(case_matches[0], confirm_callback)

            hint_resolved = self._resolve_folder_path(parent_hint)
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

    def scroll(self, direction, amount=4):
        try:
            amount = max(1, min(30, int(amount)))
        except (ValueError, TypeError):
            amount = 4

        direction = str(direction or "down").lower()
        is_up = direction in ("up", "upward", "أعلى", "فوق", "لفوق")

        if self.pdf_annotator_proc is not None and self.pdf_annotator_proc.poll() is None:
            write_annotator_command(
                self._pdf_cmd_file(),
                {"action": "scroll", "direction": "up" if is_up else "down", "amount": amount}
            )
            return True, "Scrolled up." if is_up else "Scrolled down."

        if PYAUTOGUI_AVAILABLE:
            try:
                clicks = amount * 3 if is_up else -(amount * 3)
                pyautogui.scroll(clicks)
                return True, "Scrolled up." if is_up else "Scrolled down."
            except Exception as err:
                print(f"[pyautogui] Scroll error: {err}")

        if which("xdotool"):
            btn = "4" if is_up else "5"
            res = self.run_command(["xdotool", "click", "--repeat", str(amount * 2), btn], timeout=3)
            if res and res.returncode == 0:
                return True, "Scrolled up." if is_up else "Scrolled down."

        return False, "Scroll failed: pyautogui is not available."

    def browser_key(self, key):
        if not PYAUTOGUI_AVAILABLE:
            return False, "pyautogui is not available."

        key_map = {
            "Alt+Left": ("alt", "left"),
            "Alt+Right": ("alt", "right"),
            "Alt+Home": ("alt", "home"),
        }
        try:
            if key in key_map:
                pyautogui.hotkey(*key_map[key])
            else:
                pyautogui.press(str(key).lower())
            return True, "Navigation command sent via pyautogui."
        except Exception as err:
            return False, f"Navigation failed: {err}"

    # =========================================
    # UNDO & NOTEPAD DICTATION HELPERS
    # =========================================

    def undo_last_action(self):
        if not self.undo_stack:
            if self.pdf_annotator_proc is not None and self.pdf_annotator_proc.poll() is None:
                return self._send_pdf_command("undo")
            return False, "لا توجد عملية سابقة للتراجع عنها."

        entry = self.undo_stack.pop()
        kind = entry.get("kind")

        try:
            if kind == "move":
                src = Path(entry["src"])
                dst = Path(entry["dst"])
                if dst.exists() or dst.is_symlink():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                    return True, f"Undid move: restored {src.name} to {src.parent}."
                return False, "Cannot undo move: target no longer exists."

            if kind == "rename":
                old_p = Path(entry["old"])
                new_p = Path(entry["new"])
                if new_p.exists() or new_p.is_symlink():
                    new_p.rename(old_p)
                    if self.current_directory == new_p:
                        self._set_current_directory(old_p, push_history=False)
                    return True, f"Undid rename: restored '{old_p.name}'."
                return False, "Cannot undo rename: item no longer exists."

            if kind == "delete_created":
                p = Path(entry["path"])
                if p.exists() or p.is_symlink():
                    ok, resolved, sec_msg = self.security.validate_delete_target(p)
                    if not ok:
                        return False, sec_msg
                    self._move_to_managed_trash(resolved)
                    # Do not keep the undo-of-undo entry recursively
                    if self.undo_stack and self.undo_stack[-1].get("kind") == "restore_trash":
                        self.undo_stack.pop()
                    return True, f"Undid creation: moved {resolved.name} to Trash."
                return False, "Created item no longer exists."

            if kind == "restore_trash":
                t_entry = entry["entry"]
                return self._perform_restore_entry(t_entry, Path(t_entry["original_path"]), overwrite=False)

            if kind == "edit_txt":
                p = Path(entry["path"])
                ok, resolved, sec_msg = self.security.validate_text_edit_target(p)
                if not ok:
                    return False, sec_msg
                resolved.write_text(entry.get("prev", ""), encoding="utf-8")
                return True, f"Undid text edit in {resolved.name}."

            if kind == "organize":
                restored = 0
                for src_s, dst_s in reversed(entry.get("moves", [])):
                    src_p, dst_p = Path(src_s), Path(dst_s)
                    if dst_p.exists() and not src_p.exists():
                        shutil.move(str(dst_p), str(src_p))
                        restored += 1
                return True, f"Undid organization: restored {restored} files."

        except OSError as error:
            return False, f"Undo failed: {error}"

        return False, "Nothing to undo."

    def _notepad_executable(self):
        for candidate in ("gnome-text-editor", "gedit", "xed", "mousepad", "kate"):
            exe = which(candidate)
            if exe:
                return exe
        return None

    def open_notepad_for_dictation(self, file_name, parent_folder=None):
        """Create/open a .txt file inside Home and open it directly in Notepad for voice dictation."""
        if not file_name or not str(file_name).strip():
            return False, None, "Please provide a .txt filename for writing."

        raw = str(file_name).strip()
        if not Path(raw).suffix:
            raw += ".txt"
        elif Path(raw).suffix.lower() != ".txt":
            return False, None, "Text editing and dictation are restricted to .txt files only."

        if self.security._looks_like_path(raw):
            ok, candidate, sec_msg = self.security.validate_path_inside_home(raw, must_exist=False, allow_hidden=False)
            if not ok:
                return False, None, sec_msg
        else:
            base = self.current_directory or self._home_root()
            if parent_folder:
                p_matches = self._scoped_search(target=parent_folder, max_depth=3, only_dirs=True)
                if len(p_matches) == 1:
                    base = p_matches[0]
            candidate = (base / Path(raw).name).resolve()

        ok, resolved, sec_msg = self.security.validate_path_inside_home(candidate, must_exist=False, allow_hidden=False)
        if not ok:
            return False, None, sec_msg

        err = self.security._check_extension(resolved.name, "file")
        if err:
            return False, None, err

        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            if not resolved.exists():
                resolved.write_text("", encoding="utf-8")
                self._push_undo({"kind": "delete_created", "path": str(resolved)})
        except OSError as error:
            return False, None, str(error)

        editor = self._notepad_executable()
        if not editor:
            return False, None, "No supported Notepad/text editor found on this system."

        self._record_focus()
        before_ids = {w["window_id"] for w in self.get_live_open_state()}
        try:
            self.notepad_proc = subprocess.Popen(
                [editor, str(resolved)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.notepad_file_path = resolved
            self._wait_until_new_window_or_app_opens(
                [resolved.name, os.path.basename(editor), "text editor"],
                before_ids,
                timeout=4.0,
            )
            live = self.get_live_open_state()
            self.notepad_win_id = None
            for w in reversed(live):
                if resolved.name.casefold() in (w.get("title") or "").casefold() or "texteditor" in (w.get("wm_class") or "").casefold():
                    self.notepad_win_id = w["window_id"]
                    self._focus_window_id(self.notepad_win_id)
                    break
            return True, resolved, f"Opened {resolved.name} in Notepad."
        except OSError as error:
            return False, None, f"Could not open Notepad: {error}"

    def _focus_notepad_window(self):
        if self.notepad_win_id:
            if self._focus_window_id(self.notepad_win_id):
                return True
        if self.notepad_file_path:
            wins, _ = self._match_live_targets([self.notepad_file_path.name, "gnome-text-editor", "gedit", "xed", "mousepad"])
            if wins:
                self.notepad_win_id = wins[-1]["window_id"]
                return self._focus_window_id(self.notepad_win_id)
        return False

    def notepad_dictation_type(self, text):
        self._focus_notepad_window()
        time.sleep(0.05)
        return self._type_raw_text(text)

    def notepad_dictation_key(self, key_spec):
        self._focus_notepad_window()
        time.sleep(0.05)
        return self.press_key(key_spec)

    def notepad_dictation_save(self):
        self._focus_notepad_window()
        time.sleep(0.05)
        if PYAUTOGUI_AVAILABLE:
            pyautogui.hotkey("ctrl", "s")
            time.sleep(0.15)
            return True, f"Saved {self.notepad_file_path.name if self.notepad_file_path else 'file'}."
        return False, "pyautogui is not available."

    def notepad_dictation_save_and_exit(self):
        self._focus_notepad_window()
        time.sleep(0.05)
        if PYAUTOGUI_AVAILABLE:
            pyautogui.hotkey("ctrl", "s")
            time.sleep(0.25)
        wid = self.notepad_win_id
        if wid and which("wmctrl"):
            self.run_command(["wmctrl", "-ic", wid], timeout=3)
        elif PYAUTOGUI_AVAILABLE:
            pyautogui.hotkey("ctrl", "w")
            time.sleep(0.1)
        fname = self.notepad_file_path.name if self.notepad_file_path else "file"
        self.notepad_win_id = None
        self.notepad_file_path = None
        time.sleep(0.2)
        self._restore_previous_focus(exclude_win_ids={wid} if wid else None)
        return True, f"Saved and closed {fname}."

    # =========================================
    # NEW FILE FEATURES INSIDE HOME
    # =========================================

    def _load_pinned_folders(self):
        try:
            if self.pinned_folders_file.exists():
                data = json.loads(self.pinned_folders_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_pinned_folders(self, data):
        self.pinned_folders_file.parent.mkdir(parents=True, exist_ok=True)
        self.pinned_folders_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _resolve_pinned_folder(self, alias_or_name):
        if not alias_or_name:
            return None
        pins = self._load_pinned_folders()
        norm_q = normalize_text(alias_or_name)
        for alias, path_str in pins.items():
            if normalize_text(alias) == norm_q:
                ok, resolved, _ = self.security.validate_path_inside_home(path_str, must_exist=True, allow_hidden=False)
                if ok and resolved.is_dir():
                    return resolved
        return None

    def pin_folder(self, action="pin", target=None, bookmark_name=None, english_phonetic=None):
        act = str(action or "pin").lower()
        pins = self._load_pinned_folders()

        if act == "list":
            if not pins:
                return True, "No pinned folders yet."
            lines = [f"{i}. {k} -> {v}" for i, (k, v) in enumerate(pins.items(), 1)]
            return True, "Pinned folders:\n" + "\n".join(lines)

        if act == "open":
            name = bookmark_name or target
            resolved = self._resolve_pinned_folder(name)
            if not resolved:
                return False, f"Pinned folder '{name}' was not found."
            return self._open_path_with_xdg(resolved)

        if act == "unpin":
            key_q = normalize_text(bookmark_name or target or "")
            removed = [k for k in list(pins.keys()) if normalize_text(k) == key_q]
            if not removed:
                return False, f"Bookmark '{bookmark_name or target}' not found."
            for k in removed:
                del pins[k]
            self._save_pinned_folders(pins)
            return True, f"Unpinned '{removed[0]}'."

        # Pin / bookmark folder
        if target:
            matches = self._scoped_search(target=target, english_phonetic=english_phonetic, max_depth=5, only_dirs=True)
            if not matches:
                return False, f"Folder '{target}' not found inside Home."
            if len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="open")
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أثبت")
            folder_path = matches[0]
        else:
            folder_path = self.current_directory or self._home_root()

        ok, resolved, sec_msg = self.security.validate_path_inside_home(folder_path, must_exist=True, allow_hidden=False)
        if not ok or not resolved.is_dir():
            return False, sec_msg or "Target must be an existing folder inside Home."

        alias = str(bookmark_name or resolved.name).strip()
        pins[alias] = str(resolved)
        self._save_pinned_folders(pins)
        return True, f"Pinned '{resolved.name}' as '{alias}'."

    def search_files(self, query=None, extension=None, recency=None, parent_folder=None, english_phonetic=None, symbol_variant=None):
        """Smart Search / Filter inside current folder or Home by partial name, type/extension, or recency."""
        home = self._home_root()
        root = self.current_directory or home
        if parent_folder:
            p_matches = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(p_matches) == 1:
                root = p_matches[0]
        ok_r, resolved_root, sec_msg = self.security.validate_path_inside_home(root, must_exist=True, allow_hidden=False)
        if not ok_r or not resolved_root.is_dir():
            return False, sec_msg

        ext_groups = {
            "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
            "images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
            "صور": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
            "video": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
            "videos": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
            "audio": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
            "docs": {".pdf", ".txt", ".doc", ".docx", ".md", ".odt"},
            "documents": {".pdf", ".txt", ".doc", ".docx", ".md", ".odt"},
        }
        allowed_exts = None
        if extension:
            ext_cf = str(extension).strip().casefold()
            if ext_cf in ext_groups:
                allowed_exts = ext_groups[ext_cf]
            else:
                if not ext_cf.startswith("."):
                    ext_cf = "." + ext_cf
                allowed_exts = {ext_cf}

        min_mtime = None
        if recency:
            rec_cf = str(recency).strip().casefold()
            now_ts = time.time()
            if any(k in rec_cf for k in ("today", "اليوم", "النهارده", "النهاردة")):
                min_mtime = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            elif any(k in rec_cf for k in ("yesterday", "امبارح", "أمس")):
                min_mtime = now_ts - 2 * 86400
            elif any(k in rec_cf for k in ("week", "أسبوع", "اسبوع")):
                min_mtime = now_ts - 7 * 86400
            elif any(k in rec_cf for k in ("month", "شهر")):
                min_mtime = now_ts - 30 * 86400
            elif any(k in rec_cf for k in ("recent", "latest", "جديد", "احدث", "أحدث")):
                min_mtime = now_ts - 7 * 86400

        query_norms = []
        if query:
            for c in self.name_resolver.english_candidates(query, english_phonetic=english_phonetic):
                query_norms.append(normalize_text(c))
            if symbol_variant:
                query_norms.append(normalize_text(symbol_variant))
            for ar_c in self.name_resolver.arabic_fallback_candidates(query, english_phonetic=english_phonetic):
                query_norms.append(normalize_text(ar_c))
        query_norms = [q for q in dict.fromkeys(query_norms) if q]

        results = []
        max_depth = 3 if resolved_root == home else 4
        for current, dirs, files in os.walk(resolved_root, followlinks=False):
            rel_parts = Path(current).relative_to(resolved_root).parts
            if len(rel_parts) >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]

            for fname in files:
                if fname.startswith("."):
                    continue
                fpath = Path(current) / fname
                try:
                    resolved_f = fpath.resolve()
                    resolved_f.relative_to(home)
                    if self.security._is_hidden(resolved_f):
                        continue
                    st = resolved_f.stat()
                except (OSError, RuntimeError, ValueError):
                    continue

                if allowed_exts and resolved_f.suffix.lower() not in allowed_exts:
                    continue
                if min_mtime is not None and st.st_mtime < min_mtime:
                    continue
                if query_norms:
                    fn_norm = normalize_text(resolved_f.name)
                    if not any(qn in fn_norm for qn in query_norms):
                        continue
                results.append((st.st_mtime, resolved_f))

        results.sort(key=lambda pair: pair[0], reverse=True)
        matched_paths = [p for _, p in results[:30]]
        if not matched_paths:
            return False, f"No matching files found inside {resolved_root}."

        if len(matched_paths) > 1:
            self._sync_pending_candidates(matched_paths, operation="open")

        lines = [f"{i}. {p}" for i, p in enumerate(matched_paths[:10], 1)]
        return True, f"Found {len(matched_paths)} file(s) in {resolved_root}:\n" + "\n".join(lines)

    def zip_items(self, source_path, destination_path=None, english_phonetic=None, symbol_variant=None, parent_folder=None):
        if not source_path:
            return False, "Source file or folder to compress is missing."

        search_root = None
        if parent_folder:
            pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(pm) == 1:
                search_root = pm[0]

        matches = self._scoped_search(
            target=source_path,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            search_root=search_root,
            max_depth=5,
        )
        if not matches:
            return False, f"'{source_path}' not found inside Home."
        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="open")
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أضغط")

        src = matches[0]
        ok_src, resolved_src, sec_msg = self.security.validate_path_inside_home(src, must_exist=True, allow_hidden=False)
        if not ok_src:
            return False, sec_msg

        if destination_path:
            raw_dst = str(destination_path).strip()
            if not raw_dst.lower().endswith(".zip"):
                raw_dst += ".zip"
            if self.security._looks_like_path(raw_dst):
                dst_cand = Path(raw_dst).expanduser()
                if not dst_cand.is_absolute():
                    dst_cand = self._home_root() / dst_cand
            else:
                dst_cand = resolved_src.parent / Path(raw_dst).name
        else:
            dst_cand = resolved_src.parent / f"{resolved_src.stem if resolved_src.is_file() else resolved_src.name}.zip"

        ok_w, resolved_dst, w_msg = self.security.validate_write_target(dst_cand, overwrite=False)
        if not ok_w:
            if dst_cand.exists() or dst_cand.is_symlink():
                return self._request_voice_confirmation(
                    f"الملف المضغوط '{dst_cand}' موجود بالفعل. هل تريدين استبداله؟",
                    {"kind": "overwrite_zip", "src": str(resolved_src), "dst": str(dst_cand)}
                )
            return False, w_msg

        return self._perform_zip(resolved_src, resolved_dst, overwrite=False)

    def _perform_zip(self, src: Path, dst_zip: Path, overwrite=False):
        ok_src, resolved_src, msg1 = self.security.validate_path_inside_home(src, must_exist=True, allow_hidden=False)
        if not ok_src:
            return False, msg1
        ok_dst, resolved_dst, msg2 = self.security.validate_write_target(dst_zip, overwrite=overwrite)
        if not ok_dst:
            return False, msg2

        try:
            resolved_dst.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(resolved_dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if resolved_src.is_file():
                    zf.write(resolved_src, arcname=resolved_src.name)
                else:
                    for current, dirs, files in os.walk(resolved_src, followlinks=False):
                        dirs[:] = [d for d in dirs if not d.startswith(".")]
                        for fname in files:
                            if fname.startswith("."):
                                continue
                            fpath = Path(current) / fname
                            if fpath.resolve() == resolved_dst:
                                continue
                            ok_f, rf, _ = self.security.validate_path_inside_home(fpath, must_exist=True, allow_hidden=False)
                            if ok_f:
                                zf.write(rf, arcname=str(rf.relative_to(resolved_src.parent)))
            if not overwrite:
                self._push_undo({"kind": "delete_created", "path": str(resolved_dst)})
            return True, f"Compressed to {resolved_dst}."
        except OSError as error:
            return False, str(error)

    def unzip_archive(self, source_path, destination_path=None, english_phonetic=None, symbol_variant=None, parent_folder=None):
        if not source_path:
            return False, "Archive file name is missing."

        search_root = None
        if parent_folder:
            pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(pm) == 1:
                search_root = pm[0]

        matches = self._scoped_search(
            target=source_path,
            english_phonetic=english_phonetic,
            symbol_variant=symbol_variant,
            search_root=search_root,
            max_depth=5,
            only_files=True,
        )
        zip_matches = [m for m in matches if m.suffix.lower() == ".zip"] or matches
        if not zip_matches:
            return False, f"Archive '{source_path}' not found inside Home."

        archive = zip_matches[0]
        ok_arc, resolved_arc, sec_msg = self.security.validate_path_inside_home(archive, must_exist=True, allow_hidden=False)
        if not ok_arc:
            return False, sec_msg

        if destination_path:
            dest_root = self._resolve_folder_path(destination_path)
            if dest_root is None:
                return False, "Extraction folder must be inside Home."
        else:
            dest_root = resolved_arc.parent / resolved_arc.stem

        ok_dst, resolved_dst, dst_msg = self.security.validate_path_inside_home(dest_root, must_exist=False, allow_hidden=False)
        if not ok_dst:
            return False, dst_msg

        try:
            with zipfile.ZipFile(resolved_arc, "r") as zf:
                members = zf.infolist()
                validated = []
                for info in members:
                    if info.is_dir():
                        continue
                    ok_m, target_file, m_msg = self.security.validate_archive_member_path(resolved_dst, info.filename)
                    if not ok_m:
                        return False, m_msg
                    ext_err = self.security._check_extension(target_file.name, "extracted file")
                    if ext_err:
                        return False, ext_err
                    validated.append((info, target_file))

                resolved_dst.mkdir(parents=True, exist_ok=True)
                for info, target_file in validated:
                    target_file.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_f, target_file.open("wb") as out_f:
                        shutil.copyfileobj(src_f, out_f, length=65536)

            return True, f"Extracted {len(validated)} file(s) to {resolved_dst}."
        except (zipfile.BadZipFile, OSError) as error:
            return False, f"Failed to extract archive: {error}"

    def scaffold_folder(self, folder_name, subfolders=None, parent_target=None, preset=None, english_phonetic=None):
        if not folder_name:
            return False, "Folder name is missing."

        presets = {
            "project": ["src", "tests", "docs"],
            "python": ["src", "tests", "docs"],
            "web": ["html", "css", "js", "assets"],
            "course": ["lectures", "labs", "assignments", "notes"],
            "media": ["images", "videos", "audio"],
        }

        sub_list = []
        if isinstance(subfolders, list):
            sub_list = [str(s).strip() for s in subfolders if str(s).strip()]
        elif isinstance(subfolders, str) and subfolders.strip():
            sub_list = [s.strip() for s in re.split(r"[,،;]+", subfolders) if s.strip()]

        if not sub_list and preset:
            sub_list = presets.get(str(preset).strip().casefold(), ["src", "docs", "notes"])
        if not sub_list:
            sub_list = ["src", "docs", "notes"]

        base_folder = self._resolve_folder_path(parent_target, english_phonetic=english_phonetic) if parent_target else (self.current_directory or self._home_root())
        if base_folder is None:
            return False, "Target folder must be inside Home."

        main_folder = (base_folder / str(folder_name).strip()).resolve()
        ok_main, resolved_main, sec_msg = self.security.validate_path_inside_home(main_folder, must_exist=False, allow_hidden=False)
        if not ok_main:
            return False, sec_msg

        try:
            existed = resolved_main.exists()
            resolved_main.mkdir(parents=True, exist_ok=True)
            created_subs = []
            for sub in sub_list:
                err = self.security._check_relative_part(sub, "subfolder")
                if err:
                    return False, err
                sub_path = (resolved_main / sub).resolve()
                ok_sub, resolved_sub, sub_msg = self.security.validate_path_inside_home(sub_path, must_exist=False, allow_hidden=False)
                if not ok_sub:
                    return False, sub_msg
                resolved_sub.mkdir(parents=True, exist_ok=True)
                created_subs.append(resolved_sub.name)

            if not existed:
                self._push_undo({"kind": "delete_created", "path": str(resolved_main)})
            return True, f"Created '{resolved_main}' with subfolders: {', '.join(created_subs)}."
        except OSError as error:
            return False, str(error)

    def organize_folder(self, target=None, extension=None, english_phonetic=None):
        """Organize files inside target folder (or current directory) into extension-named folders."""
        home = self._home_root()
        if target:
            matches = self._scoped_search(target=target, english_phonetic=english_phonetic, max_depth=5, only_dirs=True)
            if not matches:
                return False, f"Folder '{target}' not found inside Home."
            if len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="open")
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أنظم")
            folder = matches[0]
        else:
            folder = self.current_directory or home
            if folder == home:
                return "clarification", "Which folder inside Home would you like me to organize?"

        ok, resolved_dir, sec_msg = self.security.validate_path_inside_home(folder, must_exist=True, allow_hidden=False)
        if not ok or not resolved_dir.is_dir():
            return False, sec_msg or "Target must be an existing folder inside Home."

        only_ext = None
        if extension:
            e = str(extension).strip().casefold()
            only_ext = e if e.startswith(".") else f".{e}"

        moves = []
        try:
            for item in sorted(resolved_dir.iterdir()):
                if item.name.startswith(".") or item.is_dir() or item.is_symlink():
                    continue
                suffix = item.suffix.lower()
                if only_ext and suffix != only_ext:
                    continue
                bucket_name = suffix.lstrip(".") if suffix else "other"
                bucket_dir = resolved_dir / bucket_name
                bucket_dir.mkdir(exist_ok=True)
                dest = bucket_dir / item.name
                counter = 1
                while dest.exists() or dest.is_symlink():
                    dest = bucket_dir / f"{item.stem}_{counter}{item.suffix}"
                    counter += 1
                shutil.move(str(item), str(dest))
                moves.append((str(item), str(dest)))
        except OSError as error:
            return False, str(error)

        if not moves:
            return True, f"No matching files to organize in {resolved_dir}."

        self._push_undo({"kind": "organize", "moves": moves})
        return True, f"Organized {len(moves)} file(s) by extension inside {resolved_dir}."

    def find_duplicates(self, target=None, english_phonetic=None):
        """Scan a folder inside Home by content hash, list duplicates, and ask confirmation before Trashing copies."""
        home = self._home_root()
        if target:
            matches = self._scoped_search(target=target, english_phonetic=english_phonetic, max_depth=5, only_dirs=True)
            if not matches:
                return False, f"Folder '{target}' not found inside Home."
            folder = matches[0]
        else:
            folder = self.current_directory or home

        ok, resolved_root, sec_msg = self.security.validate_path_inside_home(folder, must_exist=True, allow_hidden=False)
        if not ok or not resolved_root.is_dir():
            return False, sec_msg or "Target must be a folder inside Home."

        size_groups = {}
        max_depth = 3 if resolved_root == home else 5
        for current, dirs, files in os.walk(resolved_root, followlinks=False):
            rel_parts = Path(current).relative_to(resolved_root).parts
            if len(rel_parts) >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
            for fname in files:
                if fname.startswith("."):
                    continue
                fpath = Path(current) / fname
                try:
                    rf = fpath.resolve()
                    rf.relative_to(home)
                    if self.security._is_hidden(rf) or not rf.is_file():
                        continue
                    size = rf.stat().st_size
                    size_groups.setdefault(size, []).append(rf)
                except (OSError, RuntimeError, ValueError):
                    continue

        hash_groups = {}
        for size, paths in size_groups.items():
            if len(paths) < 2:
                continue
            for p in paths:
                try:
                    h = hashlib.sha256()
                    with p.open("rb") as f:
                        while True:
                            chunk = f.read(65536)
                            if not chunk:
                                break
                            h.update(chunk)
                    digest = h.hexdigest()
                    hash_groups.setdefault((size, digest), []).append(p)
                except OSError:
                    continue

        dup_groups = [sorted(ps, key=lambda x: (len(x.parts), str(x))) for ps in hash_groups.values() if len(ps) >= 2]
        if not dup_groups:
            return True, f"No duplicate files found inside {resolved_root}."

        lines = []
        copies_to_trash = []
        for idx, grp in enumerate(dup_groups[:15], 1):
            keeper, copies = grp[0], grp[1:]
            copies_to_trash.extend(str(c) for c in copies)
            lines.append(f"{idx}. Keep: {keeper}\n   Duplicates: {', '.join(str(c) for c in copies)}")

        for grp in dup_groups[15:]:
            copies_to_trash.extend(str(c) for c in grp[1:])

        listing = "\n".join(lines)
        question = (
            f"Found {len(copies_to_trash)} duplicate copy/copies across {len(dup_groups)} group(s):\n"
            f"{listing}\n\n"
            f"Move the {len(copies_to_trash)} duplicate copies to Trash? (confirm / cancel)"
        )
        return self._request_voice_confirmation(question, {"kind": "trash_duplicates", "paths": copies_to_trash})

    def _perform_trash_duplicates(self, paths):
        trashed = 0
        for raw in paths:
            ok, resolved, _ = self.security.validate_delete_target(raw)
            if ok:
                try:
                    self._move_to_managed_trash(resolved)
                    trashed += 1
                except OSError:
                    pass
        return True, f"Moved {trashed} duplicate file(s) to Trash."