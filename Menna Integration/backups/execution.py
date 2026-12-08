import ast
import operator
import os
import re
import sys
import json
import time
import shutil
import socket
import difflib
import subprocess
import threading
import urllib.request
import urllib.error
import zipfile
import hashlib
import glob
import xml.etree.ElementTree as ET
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from pathlib import Path
from urllib.parse import quote_plus, unquote, urlparse, parse_qs

from audio_service_AI import (
    speak,
    speak_clarification,
    speak_error,
    speak_success,
)
from name_resolver import (
    BilingualNameResolver,
    compact_text,
    normalize_text,
    normalize_spoken_math,
    rank_and_disambiguate_names,
    detect_script_and_case_hints,
    contains_arabic,
    contains_latin,
)
from pdf_annotator import normalize_pen_color, write_annotator_command
from security import SecurityManager

try:
    from groq import Groq
except Exception:
    Groq = None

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
            return False, "Mouse control is not available."
        try:
            px, py = float(x), float(y)
            pyautogui.moveTo(px, py, duration=0.15)
            pyautogui.click(x=px, y=py, clicks=(2 if double else 1), button=button)
            return True, f"Clicked at ({int(px)}, {int(py)})."
        except Exception as err:
            return False, str(err)


def which(name):
    return shutil.which(name)


_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


_EXT_GROUPS = {
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
    "images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
    "صور": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
    "الصور": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
    "video": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
    "videos": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
    "فيديو": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
    "فيديوهات": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
    "audio": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
    "صوت": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
    "صوتيات": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
    "docs": {".pdf", ".txt", ".doc", ".docx", ".md", ".odt"},
    "documents": {".pdf", ".txt", ".doc", ".docx", ".md", ".odt"},
    "مستندات": {".pdf", ".txt", ".doc", ".docx", ".md", ".odt"},
    "المستندات": {".pdf", ".txt", ".doc", ".docx", ".md", ".odt"},
    "text": {".txt", ".md", ".log", ".csv"},
    "archive": {".zip", ".tar", ".gz", ".rar", ".7z"},
    "archives": {".zip", ".tar", ".gz", ".rar", ".7z"},
}


def _resolve_extension_filter(extension) -> set[str] | None:
    if not extension:
        return None
    ext_cf = str(extension).strip().casefold()
    if not ext_cf:
        return None
    if ext_cf in _EXT_GROUPS:
        return set(_EXT_GROUPS[ext_cf])
    parts = [p.strip() for p in re.split(r"[,،\s]+", ext_cf) if p.strip()]
    out = set()
    for p in parts:
        if p in _EXT_GROUPS:
            out.update(_EXT_GROUPS[p])
        else:
            out.add(p if p.startswith(".") else f".{p}")
    return out or None


def _resolve_item_type_flags(mode=None, item_type=None) -> tuple[bool, bool]:
    raw = normalize_text(mode or item_type or "")
    if not raw:
        return False, False
    if raw in ("folder", "folders", "dir", "directory", "فولدر", "الفولدر", "مجلد", "المجلد", "فولدرات", "مجلدات"):
        return True, False
    if raw in ("file", "files", "فايل", "الفايل", "ملف", "الملف", "فايلات", "ملفات"):
        return False, True
    return False, False


class LinuxExecutor:

    SKIP_DIRS = {
        "proc", "sys", "dev", "run", "snap",
        "node_modules", "__pycache__", ".cache",
        "Trash", ".Trash-1000", ".git", ".venv", "venv",
        "models", "whisper.cpp",
    }

    SAFE_TEXT_EXTS = {".txt", ".md", ".csv", ".log"}
    READABLE_CONTENT_EXTS = {".txt", ".md", ".csv", ".log", ".py", ".json", ".yaml", ".yml", ".pdf", ".docx"}

    INFO_INTENTS = {
        "find_largest_files", "get_system_info", "get_time", "get_date",
        "get_temperature", "get_running_status", "get_session_recap",
        "compare_text_files", "get_metadata", "get_file_info", "locate_file",
        "summarize_file", "search_files", "search_file_content",
        "find_duplicates", "list_trash", "conversational_response",
    }

    APP_ALIASES = {
        "terminal": [
            "gnome-terminal", "ptyxis", "konsole", "xfce4-terminal",
            "mate-terminal", "tilix", "alacritty", "kitty", "x-terminal-emulator"
        ],
        "الترمنال": ["gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"],
        "الترمينال": ["gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"],
        "ترمينال": ["gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"],
        "vs code": ["code"],
        "vscode": ["code"],
        "visual studio code": ["code"],
        "في اس كود": ["code"],
        "files": ["nautilus", "thunar", "dolphin", "nemo"],
        "file manager": ["nautilus", "thunar", "dolphin", "nemo"],
        "settings": ["gnome-control-center"],
        "calculator": ["gnome-calculator", "kcalc", "galculator"],
        "الالة الحاسبة": ["gnome-calculator", "kcalc", "galculator"],
        "الحاسبة": ["gnome-calculator", "kcalc", "galculator"],
        "text editor": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
        "notepad": ["gnome-text-editor", "gedit", "xed", "mousepad", "kate"],
    }

    LARGE_COPY_BYTES = 50 * 1024 * 1024
    LARGE_COPY_ITEMS = 50
    HEARTBEAT_INTERVAL_SEC = 18.0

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

        self.current_directory = self.security.home
        self.dir_history = []
        self.last_context_kind = None
        self.last_discussed_files: list[Path] = []
        self.focus_history = []
        self.undo_stack = []
        self.session_actions = []
        self.on_exit_voxy = None
        self.on_set_theme = None
        self.on_start_dictation = None
        self.cancel_event = threading.Event()

        self.notepad_proc = None
        self.notepad_file_path = None
        self.notepad_win_id = None

        self.pinned_folders_file = Path.home() / ".local" / "share" / "voxy" / "pinned_folders.json"

        self.last_search_candidates = []
        self.pending_operation = None
        self.pending_extra = {}

        self.pending_confirmation_payload = None
        self.pending_confirmation_question = None
        self.delete_batch = None

        self.memory_file = Path.home() / ".local" / "share" / "voxy" / "learned_sites.json"
        self.learned_sites = self._load_learned_sites()

        self._desktop_app_index = None
        self._desktop_index_lock = threading.Lock()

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

    def clear_auto_save(self):
        pass

    def cancel_current_action(self):
        self.cancel_event.set()

    def _remember_files(self, paths):
        valid = []
        for p in (paths or []):
            try:
                pp = Path(p)
                if pp.exists():
                    valid.append(pp)
            except Exception:
                pass
        if valid:
            self.last_discussed_files = valid[:10]

    def _human_location(self, path: Path, lang: str = "ar") -> str:
        home = self._home_root()
        try:
            rel_parent = path.parent.resolve().relative_to(home)
        except Exception:
            return path.parent.name or "Home"
        parts = list(rel_parent.parts)
        if not parts:
            return "الهوم (Home)" if lang == "ar" else "Home"
        if len(parts) == 1:
            return parts[0]
        if lang == "ar":
            return f"{parts[0]} جوه {' / '.join(parts[1:])}"
        return " / ".join(parts)

    def _record_session_action(self, intent: str, summary: str):
        if not summary:
            return
        self.session_actions.append({
            "time": datetime.now().strftime("%I:%M %p"),
            "intent": intent,
            "summary": str(summary).splitlines()[0][:120],
        })
        if len(self.session_actions) > 25:
            self.session_actions = self.session_actions[-25:]

    def get_active_directory_items(self) -> list[str]:
        folder = self.current_directory or self._home_root()
        items = []
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if not entry.name.startswith("."):
                        items.append(entry.name)
                        if len(items) >= 120:
                            break
        except OSError:
            pass
        return items

    @staticmethod
    def _shorten_paths_for_speech(text: str) -> str:
        if not text:
            return ""
        s = re.sub(r"(?:\n|\s+)(?:Path|المسار)\s*:[^\n]*", "", str(text), flags=re.IGNORECASE)
        s = re.sub(r"\(\s*(?:/[^\n\)]+){2,}\s*\)", "", s)

        def _repl(match):
            raw_p = match.group(0).rstrip(".,;:!?)\"'")
            p = Path(raw_p)
            return p.name or raw_p

        s = re.sub(r"(?:/[^\s\n\[\]\"']+){2,}", _repl, s)
        return re.sub(r"\s+", " ", s).strip()

    @staticmethod
    def _sep_agnostic(name: str) -> str:
        """Normalize separators (_, -, *, ., spaces) so spoken/typed variants match identically."""
        s = normalize_text(name)
        return re.sub(r"[\s_\-*.,:;]+", "", s)

    # =========================================
    # PENDING SELECTION & CONFIRMATION SYNC
    # =========================================

    def _sync_pending_candidates(self, candidates, operation=None, extra=None):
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

    def _request_voice_confirmation(self, question, payload, spoken_summary=None):
        self.pending_confirmation_question = str(question)
        self.pending_confirmation_payload = payload
        if self.understanding_engine and hasattr(self.understanding_engine, "set_pending_confirmation"):
            self.understanding_engine.set_pending_confirmation(True, self.pending_confirmation_question)
        if spoken_summary:
            return "confirmation", self.pending_confirmation_question, spoken_summary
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
            return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def normalize_name(self, name):
        if isinstance(name, list):
            name = name[0] if name else ""
        elif isinstance(name, dict):
            name = name.get("target") or name.get("application") or ""
        name = str(name or "").strip().lower()
        return re.sub(r"\s+", " ", name)

    def _ordered_candidates(self, primary, fallback_english=None):
        ordered = []
        for item in (primary, fallback_english):
            if isinstance(item, list):
                for sub in item:
                    if sub and str(sub).strip():
                        val = str(sub).strip()
                        if val not in ordered:
                            ordered.append(val)
            elif isinstance(item, dict):
                val = str(item.get("target") or item.get("application") or "").strip()
                if val and val not in ordered:
                    ordered.append(val)
            elif item and str(item).strip():
                val = str(item).strip()
                if val not in ordered:
                    ordered.append(val)
        return ordered

    def _build_desktop_app_index(self):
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
                for desktop_file in d.glob("*.desktop"):
                    stem = desktop_file.stem.lower()
                    app_name, generic_name, keywords, exec_cmd = "", "", "", ""
                    no_display = False
                    try:
                        for line in desktop_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if line.startswith("NoDisplay=true"):
                                no_display = True
                                break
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
                    entries.append({
                        "stem": stem, "name": app_name,
                        "generic": generic_name, "keywords": keywords, "cmd": parts,
                    })
            except OSError:
                continue
        return entries

    def _get_desktop_app_index(self):
        with self._desktop_index_lock:
            if self._desktop_app_index is None:
                self._desktop_app_index = self._build_desktop_app_index()
            return self._desktop_app_index

    def _find_installed_desktop_app(self, query_names):
        if isinstance(query_names, str):
            query_names = [query_names]
        elif not isinstance(query_names, (list, tuple, set)):
            return None

        clean_queries = [self.normalize_name(q) for q in query_names if q and str(q).strip()]
        if not clean_queries:
            return None

        for q in clean_queries:
            if q in self.APP_ALIASES:
                for bin_candidate in self.APP_ALIASES[q]:
                    exe = which(bin_candidate)
                    if exe:
                        return [exe]

        for q in clean_queries:
            for cand in (q, q.replace(" ", "-"), q.replace(" ", "")):
                exe = which(cand)
                if exe:
                    return [exe]

        index = self._get_desktop_app_index()
        for q in clean_queries:
            best_cmd, best_score = None, 0
            for entry in index:
                if not isinstance(entry, dict):
                    continue
                app_name = entry.get("name", "")
                stem = entry.get("stem", "")
                generic_name = entry.get("generic", "")
                keywords = entry.get("keywords", "")
                parts = entry.get("cmd")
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
                    best_cmd = parts
            if best_cmd:
                return list(best_cmd)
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
                    proc_map[pid] = {"pid": pid, "comm": comm.lower(), "args": args.lower()}
        return proc_map

    def _get_active_window_id(self):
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

    def _restore_previous_focus(self, exclude_win_ids=None):
        exclude = set()
        for w in (exclude_win_ids or []):
            try:
                exclude.add(f"0x{int(w, 16):08x}")
            except (ValueError, TypeError):
                exclude.add(str(w))

        live = self.get_live_open_state()
        live_ids = {}
        for item in live:
            if not isinstance(item, dict) or "window_id" not in item:
                continue
            try:
                norm = f"0x{int(item['window_id'], 16):08x}"
            except (ValueError, TypeError):
                norm = str(item["window_id"])
            live_ids[norm] = item["window_id"]

        for wid in reversed(self.focus_history):
            if wid in exclude:
                continue
            if wid in live_ids and self._focus_window_id(live_ids[wid]):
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
        open_items = []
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
                    if not isinstance(p_info, dict):
                        p_info = {}
                    open_items.append({
                        "window_id": win_id, "pid": pid,
                        "wm_class": wm_class.lower(), "title": title,
                        "comm": p_info.get("comm", ""), "args": p_info.get("args", ""),
                    })
        return open_items

    def _match_live_targets(self, query_names):
        if isinstance(query_names, str):
            query_names = [query_names]
        elif not isinstance(query_names, (list, tuple, set)):
            return [], []

        clean_queries = []
        for q in query_names:
            if not q or not str(q).strip():
                continue
            norm = self.normalize_name(q)
            clean_queries.append(norm)
            clean_queries.append(norm.replace(" ", ""))
            installed_cmd = self._find_installed_desktop_app([norm])
            if isinstance(installed_cmd, list) and installed_cmd:
                clean_queries.append(os.path.basename(str(installed_cmd[0])).lower())

        clean_queries = list(dict.fromkeys(q for q in clean_queries if q))
        if not clean_queries:
            return [], []

        live_windows = self.get_live_open_state()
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
                if q_cf == title_cf or q_cf in wm_class_cf or q_cf in comm_cf or (len(q_cf) >= 3 and q_cf in haystack):
                    matched_windows.append(win)
                    if win.get("pid"):
                        matched_pids.add(win["pid"])
                    break

        if not matched_windows and not matched_pids:
            proc_map = self._get_process_info_map()
            for pid, info in proc_map.items():
                if not isinstance(info, dict):
                    continue
                for q in clean_queries:
                    q_cf = q.casefold()
                    comm = info.get("comm", "")
                    args = info.get("args", "")
                    if q_cf == comm or comm.startswith(q_cf) or (len(q_cf) >= 4 and f"/{q_cf}" in args) or (len(q_cf) >= 5 and q_cf in args):
                        matched_pids.add(pid)
                        break

        return matched_windows, list(matched_pids)

    def _wait_until_new_window_or_app_opens(self, query_names, before_win_ids, timeout=5.0, poll_interval=0.06):
        start = time.time()
        while time.time() - start < timeout:
            live_now = self.get_live_open_state()
            new_wins = [w for w in live_now if isinstance(w, dict) and w.get("window_id") not in before_win_ids]
            if new_wins:
                self._focus_window_id(new_wins[-1].get("window_id"))
                return True
            matched_wins, matched_pids = self._match_live_targets(query_names)
            if matched_wins:
                self._focus_window_id(matched_wins[-1].get("window_id"))
                return True
            if matched_pids and (time.time() - start) >= 0.45:
                return True
            time.sleep(poll_interval)
        _, matched_pids = self._match_live_targets(query_names)
        return bool(matched_pids)

    # =========================================
    # PYAUTOGUI, OCR & CALCULATOR
    # =========================================

    def _click_with_pyautogui(self, x, y, button="left", double=False):
        btn = str(button or "left").lower()
        if PYAUTOGUI_AVAILABLE:
            try:
                px, py = float(x), float(y)
                pyautogui.moveTo(px, py, duration=0.12)
                time.sleep(0.04)
                pyautogui.click(x=px, y=py, clicks=(2 if double else 1), interval=0.08, button=btn)
                return True, f"Clicked at ({int(px)}, {int(py)})."
            except Exception as err:
                print(f"[pyautogui] Click error: {err}")
        if SCREEN_CONTROL_AVAILABLE:
            return click_xy(x, y, button=btn, double=double)
        return False, "Mouse click is not available."

    def _normalize_atspi_result(self, result, operation):
        if isinstance(result, dict):
            return bool(result.get("success", False)), str(result.get("message") or result.get("error") or f"AT-SPI {operation} completed.")
        if isinstance(result, tuple) and len(result) >= 2:
            return bool(result[0]), str(result[1])
        if isinstance(result, bool):
            return result, (f"AT-SPI {operation} completed." if result else f"AT-SPI {operation} failed.")
        return False, f"Unexpected AT-SPI {operation} response."

    def list_ui_elements(self):
        if not self.atspi:
            return False, "AT-SPI is not available.", []
        try:
            result = self.atspi.list_elements()
            if isinstance(result, dict):
                if not result.get("success", False):
                    return False, result.get("message", "") or "Could not read UI elements.", []
                return True, "UI elements retrieved.", result.get("elements", [])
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
            return text if (text >= 1 or text == -1) else None
        norm = self.normalize_name(text)
        if not norm:
            return None
        if norm == "-1":
            return -1
        if norm.isdigit():
            val = int(norm)
            return val if val >= 1 else None
        num_match = re.search(r"\b(\d+)(?:st|nd|rd|th)?\b", norm)
        if num_match:
            val = int(num_match.group(1))
            if val >= 1:
                return val
        ordinals = [
            (2, r"\b(second|تاني[ةه]?|ثاني[ةه]?|الثاني[ةه]?|التاني[ةه]?)\b"),
            (3, r"\b(third|تالت[ةه]?|ثالث[ةه]?|الثالث[ةه]?|التالت[ةه]?)\b"),
            (4, r"\b(fourth|رابع[ةه]?|الرابع[ةه]?)\b"),
            (5, r"\b(fifth|خامس[ةه]?|الخامس[ةه]?)\b"),
            (6, r"\b(sixth|سادس[ةه]?|السادس[ةه]?)\b"),
            (7, r"\b(seventh|سابع[ةه]?|السابع[ةه]?)\b"),
            (8, r"\b(eighth|تامن[ةه]?|ثامن[ةه]?|الثامن[ةه]?|التامن[ةه]?)\b"),
            (9, r"\b(ninth|تاسع[ةه]?|التاسع[ةه]?)\b"),
            (10, r"\b(tenth|عاشر[ةه]?|العاشر[ةه]?)\b"),
            (1, r"\b(first|اول[ةه]?|أول[ةه]?|الأول[ةه]?|الاول[ةه]?|اولاني|الأولاني)\b"),
            (-1, r"\b(last|الاخير[ةه]?|الأخير[ةه]?|اخر\s*(?:واحد[ةه]?|مسار|اختيار)?|آخر\s*(?:واحد[ةه]?|مسار|اختيار)?)\b"),
        ]
        for idx, pat in ordinals:
            if re.search(pat, norm):
                return idx
        return None

    def click_element(self, data, bypass_confirm=False):
        if not isinstance(data, dict):
            return False, "Invalid click data."
        element_name = data.get("element_name") or data.get("element") or data.get("target") or data.get("selection")
        click_kind = str(data.get("action") or "").lower()
        button = "right" if "right" in click_kind else "left"
        double = "double" in click_kind

        x, y = data.get("x"), data.get("y")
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
                return False, "Mouse click is not available."

        if x is not None and y is not None:
            try:
                px, py = float(x), float(y)
            except (TypeError, ValueError):
                return False, "Invalid coordinates."
            return self._click_with_pyautogui(px, py, button=button, double=double)

        if element_name and self.atspi and button == "left" and not double:
            try:
                result = self.atspi.click(str(element_name))
                success, message = self._normalize_atspi_result(result, "click")
                if success:
                    return True, message
            except Exception as error:
                print(f"[AT-SPI] Click error: {error}")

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
                    return False, f"I found '{element_name}' in more than one place. Please say a longer or more specific name."
                target_x = match["x"] / self.screen.scale
                target_y = match["y"] / self.screen.scale
                ok, message = self._click_with_pyautogui(target_x, target_y, button=button, double=double)
                if not ok:
                    return False, message
                return True, f"Clicked '{match['text']}'."
            except Exception as error:
                return False, str(error)

        return False, f"Could not click '{element_name}'."

    def _copy_to_clipboard(self, text_str: str) -> bool:
        for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            if which(cmd[0]):
                try:
                    proc = subprocess.run(cmd, input=text_str, text=True, capture_output=True, timeout=3)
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

    def _read_from_clipboard(self) -> str:
        for cmd in (["wl-paste", "-n"], ["xclip", "-o", "-selection", "clipboard"], ["xsel", "--clipboard", "--output"]):
            if which(cmd[0]):
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                    if proc.returncode == 0 and proc.stdout.strip():
                        return proc.stdout.strip()
                except Exception:
                    pass
        return ""

    def _is_calculator_active(self, element_name=None) -> bool:
        if element_name and any(k in self.normalize_name(element_name) for k in ("calculator", "calc", "gnome-calculator", "الحاسبة", "الالة الحاسبة")):
            return True
        active_id = self._get_active_window_id()
        if not active_id:
            return False
        for win in self.get_live_open_state():
            if not isinstance(win, dict):
                continue
            try:
                norm_w = f"0x{int(win['window_id'], 16):08x}"
            except (ValueError, KeyError, TypeError):
                norm_w = str(win.get("window_id") or "")
            if norm_w == active_id:
                hay = f"{win.get('comm', '')} {win.get('wm_class', '')} {win.get('title', '')}".lower()
                return any(k in hay for k in ("calculator", "gnome-calculator", "gnome-calculato", "kcalc", "galculator"))
        return False

    def _focus_calculator_window(self, wait_timeout: float = 2.5) -> bool:
        deadline = time.time() + wait_timeout
        while time.time() < deadline:
            wins, _ = self._match_live_targets(["calculator", "gnome-calculator", "gnome-calculato", "kcalc", "galculator"])
            if wins:
                wid = wins[-1].get("window_id")
                if self._focus_window_id(wid):
                    time.sleep(0.06)
                    return True
            if which("wmctrl"):
                res = self.run_command(["wmctrl", "-a", "Calculator"], timeout=1)
                if res and res.returncode == 0:
                    time.sleep(0.06)
                    return True
            time.sleep(0.05)
        return False

    def _read_calculator_display(self) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return ""
        sentinel = "__VOXY_CALC_EMPTY__"
        self._copy_to_clipboard(sentinel)
        try:
            pyautogui.hotkey("ctrl", "c")
            time.sleep(0.08)
            val = self._read_from_clipboard()
            if val and val != sentinel:
                val_clean = val.replace("−", "-").replace("٫", ".").strip()
                if re.search(r"\d", val_clean):
                    return val_clean
        except Exception:
            pass
        return ""

    @staticmethod
    def _safe_eval_math(expr_str: str) -> str:
        cleaned = str(expr_str or "").replace("^", "**").strip()
        if not cleaned or len(cleaned) > 120:
            return ""
        ops = {
            ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
            ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
            ast.USub: operator.neg, ast.UAdd: operator.pos,
        }

        def _eval(node):
            if isinstance(node, ast.Expression):
                return _eval(node.body)
            if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
                return node.value
            if isinstance(node, ast.BinOp) and type(node.op) in ops:
                left = _eval(node.left)
                right = _eval(node.right)
                if isinstance(node.op, ast.Pow) and abs(right) > 100:
                    raise ValueError("Exponent too large")
                return ops[type(node.op)](left, right)
            if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
                return ops[type(node.op)](_eval(node.operand))
            raise ValueError("Unsupported expression")

        try:
            tree = ast.parse(cleaned, mode="eval")
            val = _eval(tree)
            if isinstance(val, float):
                if val.is_integer():
                    return str(int(val))
                return f"{val:.6g}"
            return str(val)
        except Exception:
            return ""

    def _type_into_calculator(self, raw_text: str, lang: str = "ar"):
        self._focus_calculator_window(wait_timeout=2.5)
        expr = normalize_spoken_math(raw_text)
        expr = re.sub(r"\s+", "", expr)
        expr_clean = re.sub(r"[^0-9+\-*/().=^%√]", "", expr)
        if not expr_clean:
            expr_clean = str(raw_text).strip()

        to_type = expr_clean.rstrip("=")
        calc_result = ""

        if PYAUTOGUI_AVAILABLE:
            try:
                pyautogui.hotkey("ctrl", "a")
                pyautogui.press("backspace")
                time.sleep(0.03)
                if self._copy_to_clipboard(to_type):
                    time.sleep(0.04)
                    pyautogui.hotkey("ctrl", "v")
                else:
                    pyautogui.write(to_type, interval=0.015)
                time.sleep(0.04)
                pyautogui.press("return")
                time.sleep(0.18)
                calc_result = self._read_calculator_display()
            except Exception as err:
                print(f"[Calculator] Input error: {err}")
        elif which("xdotool"):
            res = self.run_command(["xdotool", "type", "--delay", "15", to_type], timeout=5)
            if res and res.returncode == 0:
                self.run_command(["xdotool", "key", "Return"], timeout=2)
                time.sleep(0.18)

        if not calc_result:
            calc_result = self._safe_eval_math(to_type)

        if calc_result:
            msg = f"{to_type} = {calc_result}"
            spoken = f"الناتج {calc_result}" if lang == "ar" else f"The result is {calc_result}."
            return True, msg, spoken

        return True, f"Calculated '{to_type}' in Calculator."

    def _type_raw_text(self, text):
        text_str = str(text)
        if PYAUTOGUI_AVAILABLE:
            try:
                needs_unicode_paste = bool(re.search(r"[^\x20-\x7E\n\t]", text_str))
                if needs_unicode_paste or len(text_str) > 24:
                    if self._copy_to_clipboard(text_str):
                        time.sleep(0.04)
                        pyautogui.hotkey("ctrl", "v")
                        return True, "Text pasted."
                pyautogui.write(text_str, interval=0.015)
                return True, "Text typed."
            except Exception as err:
                print(f"[pyautogui] Type error: {err}")
        if which("wtype") and session_type() == "wayland":
            res = self.run_command(["wtype", "--", text_str], timeout=20)
            if res and res.returncode == 0:
                return True, "Text typed."
        return False, "Typing failed."

    def type_text(self, text, element_name=None, lang="ar"):
        if text is None:
            return False, "No text provided."

        text_str = str(text).strip()
        looks_like_calc_expr = bool(
            re.fullmatch(r"[0-9+\-*/().=^%√\s]+", text_str)
            and re.search(r"[+\-*/^√=]", text_str)
            and re.search(r"\d", text_str)
        )
        if self._is_calculator_active(element_name) or (not element_name and looks_like_calc_expr):
            return self._type_into_calculator(text_str, lang=lang)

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
            time.sleep(0.12)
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
            self.memory_file.write_text(json.dumps(self.learned_sites, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _read_active_firefox_url_for_domain(self, domain_hint):
        try:
            import lz4.block
        except ImportError:
            return None
        ff_dir = Path.home() / ".mozilla" / "firefox"
        if not ff_dir.exists():
            return None
        clean_hint = re.sub(r"[^a-z0-9]", "", str(domain_hint or "").lower())
        if len(clean_hint) < 3:
            return None
        for recovery_file in ff_dir.glob("*.default*/sessionstore-backups/recovery.jsonlz4"):
            try:
                raw = recovery_file.read_bytes()
                if raw[:8] != b"mozLz40\0":
                    continue
                session_data = json.loads(lz4.block.decompress(raw[8:]).decode("utf-8", errors="ignore"))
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
                session_data = json.loads(lz4.block.decompress(raw[8:]).decode("utf-8", errors="ignore"))
                for win in session_data.get("windows", []):
                    tabs = win.get("tabs", [])
                    selected_tab_idx = win.get("selected", 1) - 1
                    ordered_tabs = ([tabs[selected_tab_idx]] + tabs if 0 <= selected_tab_idx < len(tabs) else tabs)
                    for tab in ordered_tabs:
                        entries = tab.get("entries", [])
                        idx = tab.get("index", len(entries)) - 1
                        if 0 <= idx < len(entries):
                            qs = parse_qs(urlparse(entries[idx].get("url", "")).query)
                            if "q" in qs and qs["q"]:
                                return qs["q"][0]
                            if "search_query" in qs and qs["search_query"]:
                                return qs["search_query"][0]
            except Exception:
                continue
        return None

    def _verify_website(self, url, timeout=4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"}, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.geturl()
        except urllib.error.HTTPError as error:
            return url if error.code in (403, 405, 429) else None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None

    def _fetch_top_search_url(self, query):
        urls = self._fetch_search_result_urls(query, limit=1)
        return urls[0] if urls else None

    def _fetch_search_result_urls(self, query, limit=10):
        urls = []
        try:
            ddg_url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
            req = urllib.request.Request(ddg_url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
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
            if isinstance(entry, dict) and entry.get("url"):
                for save_k in lookup_keys:
                    self.learned_sites[save_k] = {"url": entry["url"]}
                self._save_learned_sites()
                return entry["url"], "learned_direct_url"

        candidate_slug = phonetic_key or raw_key
        resolved_url = None
        if re.match(r"^[a-zA-Z0-9-]+\.[a-zA-Z]{2,}(/.*)?$", candidate_slug):
            resolved_url = self._verify_website("https://" + candidate_slug)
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
        urls, notes = [], []
        for act in website_actions:
            site = act.get("target") or act.get("platform")
            url, _ = self._resolve_website(site, english_phonetic=act.get("english_phonetic"))
            if url:
                urls.append(url)
                notes.append(str(site))
        if not urls:
            return False, "Could not resolve any of the requested websites."
        try:
            before_ids = {w["window_id"] for w in self.get_live_open_state() if isinstance(w, dict) and "window_id" in w}
            cmd = [firefox]
            for u in urls:
                cmd.extend(["--new-tab", u])
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self._wait_until_new_window_or_app_opens(["firefox"], before_ids, timeout=6.0)
            return True, f"Opened {', '.join(notes)} in Firefox."
        except OSError as error:
            return False, f"Could not open Firefox tabs: {error}"

    # =========================================
    # MAIN EXECUTION
    # =========================================

    def _is_voxy_close_action(self, action_data: dict) -> bool:
        if not isinstance(action_data, dict) or str(action_data.get("intent") or "").lower() != "close_application":
            return False
        cands = self._ordered_candidates(action_data.get("target") or action_data.get("application"), action_data.get("english_phonetic"))
        return any(
            re.fullmatch(r"(?:voxy|voxie|فوكسي|فاكسي|فوكس)", self.normalize_name(c)) is not None
            for c in cands
        )

    def _format_single_spoken(self, r: dict, lang: str) -> str:
        if r.get("spoken_summary") and str(r["spoken_summary"]).strip():
            return self._shorten_paths_for_speech(str(r["spoken_summary"]).strip())
        raw_msg = str(r.get("message") or "").strip()
        if not raw_msg:
            return ""
        raw_msg = re.sub(r"\n(?:Path|المسار):.*$", "", raw_msg, flags=re.IGNORECASE | re.DOTALL).strip()
        intent = r.get("intent", "")
        if intent in self.INFO_INTENTS:
            return self._shorten_paths_for_speech(raw_msg)
        if lang == "ar":
            m_open = re.match(r"^(?:Opened|Focused)\s+(.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_open:
                target_label = re.sub(r"\s+in Firefox.*$", "", m_open.group(1)).strip()
                return f"تم فتح {target_label}."
            m_close = re.match(r"^Closed\s+(.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_close:
                return f"تم إغلاق {m_close.group(1)}."
            m_switch = re.match(r"^Switched to\s+(.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_switch:
                return f"تم التبديل إلى {m_switch.group(1)}."
            m_vol = re.match(r"^Volume set to (\d+%)\.?$", raw_msg, re.IGNORECASE)
            if m_vol:
                return f"الصوت بقى {m_vol.group(1)}."
            if "Volume muted" in raw_msg:
                return "تم كتم الصوت."
            if "Volume unmuted" in raw_msg:
                return "تم تشغيل الصوت."
            m_cf = re.match(r"^Created folder:\s*(.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_cf:
                return f"تم إنشاء فولدر {m_cf.group(1)}."
            m_cfile = re.match(r"^Created file:\s*(.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_cfile:
                return f"تم إنشاء ملف {m_cfile.group(1)}."
            m_ren = re.match(r"^Renamed '(.+?)' to '(.+?)'\.?$", raw_msg, re.IGNORECASE)
            if m_ren:
                return f"تم تغيير الاسم إلى {m_ren.group(2)}."
            m_trash = re.match(r"^Moved '?(.+?)'? to Trash\.?$", raw_msg, re.IGNORECASE)
            if m_trash:
                return f"تم نقل {m_trash.group(1)} إلى سلة المهملات."
            m_pdel = re.match(r"^Permanently deleted '?(.+?)'?\.?$", raw_msg, re.IGNORECASE)
            if m_pdel:
                return f"تم حذف {m_pdel.group(1)} نهائياً."
            m_mov = re.match(r"^Moved (.+?) to (.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_mov:
                return f"تم نقل {m_mov.group(1)} إلى {m_mov.group(2)}."
            m_cop = re.match(r"^Copied (.+?) to (.+?)\.?$", raw_msg, re.IGNORECASE)
            if m_cop:
                return f"تم نسخ {m_cop.group(1)} إلى {m_cop.group(2)}."
            if _ARABIC_CHAR_RE.search(raw_msg):
                return self._shorten_paths_for_speech(raw_msg)
            return ""
        return self._shorten_paths_for_speech(raw_msg)

    def _build_clean_spoken_summary(self, results: list[dict], success: bool, lang: str) -> str:
        if not results:
            if success:
                return "تمام، تم التنفيذ." if lang == "ar" else "Done."
            return "حصلت مشكلة أثناء التنفيذ." if lang == "ar" else "Something went wrong."

        if not success:
            err_msg = next((r.get("message") for r in results if not r.get("success") and r.get("message")), None)
            if err_msg:
                return self._shorten_paths_for_speech(err_msg)
            return "حصلت مشكلة أثناء التنفيذ." if lang == "ar" else "Something went wrong."

        parts = []
        for r in results:
            piece = self._format_single_spoken(r, lang)
            if piece:
                parts.append(piece)

        if parts:
            return " ".join(parts)

        return "تمام، تم التنفيذ." if lang == "ar" else "Done."

    def execute_actions(self, command_data, confirm_callback=None, speak_feedback=False):
        if not isinstance(command_data, dict):
            return {"success": False, "message": "Invalid command data.", "results": []}

        self.cancel_event.clear()

        allowed, sec_message = self.security.validate_actions(command_data)
        if not allowed:
            output = {"success": False, "message": sec_message, "results": [{"success": False, "message": sec_message}]}
            if speak_feedback:
                self._speak_outcome(output, command_data)
            return output

        actions = command_data.get("actions")
        if not isinstance(actions, list) or not actions:
            actions = [command_data]

        valid_actions = [a for a in actions if isinstance(a, dict)]
        if not valid_actions:
            return {"success": False, "message": "No valid actions.", "results": []}

        top_lang = command_data.get("detected_language")
        raw_utterance = command_data.get("raw_utterance") or command_data.get("utterance") or ""
        if _ARABIC_CHAR_RE.search(raw_utterance):
            top_lang = "ar"
        top_lang = top_lang if top_lang in ("ar", "en") else "ar"
        for a in valid_actions:
            if "_detected_language" not in a:
                a["_detected_language"] = top_lang
            if raw_utterance and "_raw_utterance" not in a:
                a["_raw_utterance"] = raw_utterance

        voxy_close_actions = [a for a in valid_actions if self._is_voxy_close_action(a)]
        non_voxy_actions = [a for a in valid_actions if not self._is_voxy_close_action(a)]
        valid_actions = non_voxy_actions + voxy_close_actions

        has_dependency = len(valid_actions) > 1 and any(
            a.get("intent") in (
                "open_application", "close_application", "switch_application", "open_local_file",
                "create_structure", "start_dictation", "scaffold_folder", "move_item", "copy_item",
                "delete_item", "trash_item", "restore_item", "rename_item",
                "edit_text_file", "compare_text_files", "merge_text_files",
                "annotate_pdf", "zip_items", "unzip_archive",
                "organize_folder", "pin_folder", "click", "click_element",
                "type_text", "type_into_element", "press_key", "scroll",
                "confirm_action", "undo_last_action", "set_theme"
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
                "spoken_summary": self._build_clean_spoken_summary(results, success, top_lang),
                "results": results
            }
            if speak_feedback:
                self._speak_outcome(output, command_data)
            return output

        delete_actions = [a for a in actions_to_run if a.get("intent") == "delete_item"]
        if len(delete_actions) >= 2:
            other_run = [a for a in actions_to_run if a.get("intent") != "delete_item"]
            other_non_voxy = [a for a in other_run if not self._is_voxy_close_action(a)]
            other_voxy = [a for a in other_run if self._is_voxy_close_action(a)]
            for action_data in other_non_voxy:
                res = self.execute_one(action_data, confirm_callback)
                results.append(res)
                if res.get("needs_confirmation") or res.get("needs_clarification"):
                    break
            else:
                batch_res = self._run_delete_batch(delete_actions, confirm_callback)
                results.append(batch_res)
                if not batch_res.get("needs_confirmation") and not batch_res.get("needs_clarification"):
                    for action_data in other_voxy:
                        results.append(self.execute_one(action_data, confirm_callback))
            actions_to_run = []
        elif has_dependency or len(actions_to_run) == 1:
            for action_data in actions_to_run:
                if self.cancel_event.is_set():
                    results.append({"success": False, "intent": action_data.get("intent"), "message": "Cancelled by user."})
                    break
                res = self.execute_one(action_data, confirm_callback)
                results.append(res)
                if res.get("needs_confirmation") or res.get("needs_clarification"):
                    break
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(actions_to_run))) as pool:
                futures = [pool.submit(self.execute_one, action_data, confirm_callback) for action_data in actions_to_run]
                for future in futures:
                    results.append(future.result())

        for r in results:
            if r.get("needs_confirmation"):
                output = {
                    "success": False, "needs_confirmation": True, "needs_clarification": True,
                    "message": r.get("message", "Please confirm this action."),
                    "spoken_summary": r.get("spoken_summary") or self._shorten_paths_for_speech(r.get("message", "")),
                    "results": results
                }
                if speak_feedback:
                    self._speak_outcome(output, command_data)
                return output

            if r.get("needs_clarification"):
                output = {
                    "success": False, "needs_clarification": True,
                    "message": r.get("message", "Please clarify your choice."),
                    "spoken_summary": r.get("spoken_summary") or self._shorten_paths_for_speech(r.get("message", "")),
                    "pending_candidates": [str(p) for p in self.last_search_candidates],
                    "results": results
                }
                if speak_feedback:
                    self._speak_outcome(output, command_data)
                return output

        success = all(r.get("success", False) for r in results)
        spoken_summary = self._build_clean_spoken_summary(results, success, top_lang)
        output = {
            "success": success,
            "message": "All actions completed." if success else "One or more actions failed.",
            "spoken_summary": spoken_summary,
            "results": results
        }
        if speak_feedback:
            self._speak_outcome(output, command_data)
        return output

    def _speak_outcome(self, outcome, command_data):
        raw_u = str(command_data.get("raw_utterance") or command_data.get("utterance") or "")
        lang = "ar" if _ARABIC_CHAR_RE.search(raw_u) else (command_data.get("detected_language") or "ar")
        context = str(command_data.get("target") or command_data.get("query") or command_data.get("response_text") or "")
        if outcome.get("needs_confirmation") or outcome.get("needs_clarification"):
            spoken_q = outcome.get("spoken_summary") or self._shorten_paths_for_speech(outcome.get("message"))
            speak_clarification(spoken_q, context=context)
        elif not outcome.get("success"):
            results = outcome.get("results") or []
            err_msg = next((r.get("message") for r in results if not r.get("success") and r.get("message")), outcome.get("message"))
            speak_error(text=self._shorten_paths_for_speech(err_msg), context=context)
        else:
            results = outcome.get("results") or []
            msg = outcome.get("spoken_summary") or next((r.get("message") for r in results if r.get("message")), None)
            if not msg:
                msg = "تم." if lang == "ar" else "Done."
            speak_success(text=self._shorten_paths_for_speech(msg), context=context)

    def execute_one(self, data, confirm_callback=None):
        if not isinstance(data, dict):
            return {"success": False, "intent": "unknown", "message": "Invalid action payload."}

        intent = str(data.get("intent", "unknown")).lower()
        target = data.get("target") or data.get("application") or ""
        if isinstance(target, list):
            target = target[0] if target else ""
        query = data.get("query") or target
        action = str(data.get("action") or "").lower()
        phonetic = data.get("english_phonetic")
        symbol_variant = data.get("symbol_variant")
        lang = data.get("_detected_language") or "ar"
        raw_utterance = data.get("_raw_utterance") or ""
        if _ARABIC_CHAR_RE.search(raw_utterance):
            lang = "ar"
        mode = data.get("mode") or data.get("item_type")

        handlers = {
            "open_application": lambda: self.open_application(target, english_phonetic=phonetic, symbol_variant=symbol_variant, mode=mode, raw_utterance=raw_utterance),
            "close_application": lambda: self.close_application(target, english_phonetic=phonetic),
            "switch_application": lambda: self.switch_application(target, english_phonetic=phonetic),
            "set_theme": lambda: self.set_theme(mode=data.get("mode") or target or data.get("value") or "toggle", lang=lang),
            "open_website": lambda: self.open_website(target or data.get("platform"), english_phonetic=phonetic),
            "search_web": lambda: self.search_web(query, data.get("platform")),
            "search_video": lambda: self.search_video(query),
            "play_video": lambda: self.play_video(query, data.get("platform") or "youtube", data.get("selection")),
            "open_local_file": lambda: self.open_local_file(target or data.get("file_name") or data.get("folder_name") or query, parent_folder=data.get("parent_folder"), english_phonetic=phonetic, symbol_variant=symbol_variant, mode=mode, raw_utterance=raw_utterance),
            "select_search_result": lambda: self.select_search_result(selection=data.get("selection"), parent_hint=data.get("parent_folder") or target, selected_path=data.get("selected_path"), action=action, needs_clarification=data.get("needs_clarification", False), response_text=data.get("response_text"), confirm_callback=confirm_callback, query_hint=data.get("query") or raw_utterance),
            "list_directory": lambda: self.list_directory(target, english_phonetic=phonetic, symbol_variant=symbol_variant, raw_utterance=raw_utterance),
            "click": lambda: self.click_element(data),
            "click_element": lambda: self.click_element(data),
            "type_text": lambda: self.type_text(data.get("text") or target, data.get("element_name") or data.get("element"), lang=lang),
            "type_into_element": lambda: self.type_text(data.get("text"), data.get("element_name") or data.get("element") or target, lang=lang),
            "press_key": lambda: self.press_key(data.get("key") or action or target),
            "list_ui_elements": lambda: self.list_ui_elements_result(),
            "scroll": lambda: self.scroll(action, data.get("amount", 4)),
            "go_back": lambda: self.go_back(),
            "go_forward": lambda: self.browser_key("Alt+Right"),
            "go_home": lambda: self.go_home_folder() if self.last_context_kind == "folder" else self.browser_key("Alt+Home"),
            "increase_volume": lambda: self.change_volume("up", data.get("amount", 10)),
            "decrease_volume": lambda: self.change_volume("down", data.get("amount", 10)),
            "set_volume": lambda: self.set_volume(data.get("value", 50)),
            "mute": lambda: self.mute(True),
            "unmute": lambda: self.mute(False),
            "create_structure": lambda: self.create_structure(data.get("folder_name"), data.get("file_name"), data.get("content", ""), target, english_phonetic=phonetic, mode=mode, parent_folder=data.get("parent_folder")),
            "start_dictation": lambda: self.start_dictation_session(file_name=data.get("file_name") or target, parent_folder=data.get("parent_folder"), initial_content=data.get("content") or data.get("text") or "", english_phonetic=phonetic, symbol_variant=symbol_variant, lang=lang, raw_utterance=raw_utterance),
            "delete_item": lambda: self.delete_item(data.get("file_name") or data.get("folder_name") or target, confirm_callback, english_phonetic=phonetic, symbol_variant=symbol_variant, permanent=bool(data.get("permanent", False)), lang=lang, mode=mode, raw_utterance=raw_utterance, extension=data.get("extension"), parent_folder=data.get("parent_folder")),
            "trash_item": lambda: self.delete_item(data.get("file_name") or data.get("folder_name") or target, confirm_callback, english_phonetic=phonetic, symbol_variant=symbol_variant, permanent=False, lang=lang, mode=mode, raw_utterance=raw_utterance, extension=data.get("extension"), parent_folder=data.get("parent_folder")),
            "restore_item": lambda: self.restore_item(data.get("file_name") or data.get("folder_name") or target, destination_path=data.get("destination_path"), english_phonetic=phonetic, symbol_variant=symbol_variant),
            "list_trash": lambda: self.list_trash(),
            "empty_trash": lambda: self.empty_trash(),
            "move_item": lambda: self.move_item(data.get("source_path") or data.get("file_name") or data.get("folder_name") or target, data.get("destination_path"), english_phonetic=phonetic, symbol_variant=symbol_variant, parent_folder=data.get("parent_folder"), extension=data.get("extension"), mode=mode, lang=lang, raw_utterance=raw_utterance),
            "copy_item": lambda: self.copy_item(data.get("source_path") or data.get("file_name") or data.get("folder_name") or target, data.get("destination_path"), english_phonetic=phonetic, symbol_variant=symbol_variant, parent_folder=data.get("parent_folder"), extension=data.get("extension"), mode=mode, lang=lang, raw_utterance=raw_utterance),
            "rename_item": lambda: self.rename_item(data.get("source_path") or data.get("file_name") or data.get("folder_name") or target, data.get("new_name") or data.get("destination_path"), english_phonetic=phonetic, symbol_variant=symbol_variant, mode=mode, raw_utterance=raw_utterance),
            "get_metadata": lambda: self.get_metadata(data.get("file_name") or data.get("folder_name") or target, parent_folder=data.get("parent_folder"), english_phonetic=phonetic, symbol_variant=symbol_variant, mode=mode, raw_utterance=raw_utterance),
            "get_file_info": lambda: self.get_metadata(data.get("file_name") or data.get("folder_name") or target, parent_folder=data.get("parent_folder"), english_phonetic=phonetic, symbol_variant=symbol_variant, mode=mode, raw_utterance=raw_utterance),
            "locate_file": lambda: self.locate_file(data.get("file_name") or data.get("folder_name") or target, parent_folder=data.get("parent_folder"), english_phonetic=phonetic, symbol_variant=symbol_variant, lang=lang, raw_utterance=raw_utterance),
            "summarize_file": lambda: self.summarize_file(data.get("file_name") or target, parent_folder=data.get("parent_folder"), english_phonetic=phonetic, symbol_variant=symbol_variant, lang=lang, raw_utterance=raw_utterance),
            "find_largest_files": lambda: self.find_largest_files(parent_folder=data.get("parent_folder") or (target if target and target.lower() not in ("device", "system", "الجهاز") else None), limit=data.get("amount") or 10, with_path=(str(mode or "").lower() == "with_path"), lang=lang),
            "get_system_info": lambda: self.get_system_info(category=target or data.get("query") or data.get("mode") or "all", lang=lang),
            "edit_text_file": lambda: self.edit_text_file(data.get("file_name") or data.get("source_path") or target, content=data.get("content") if data.get("content") is not None else data.get("text"), action=action or "append", english_phonetic=phonetic, symbol_variant=symbol_variant),
            "compare_text_files": lambda: self.compare_text_files(data.get("source_path") or data.get("file_name") or target, data.get("destination_path") or data.get("query"), english_phonetic=phonetic),
            "merge_text_files": lambda: self.merge_text_files(data.get("source_path") or data.get("file_name") or target, data.get("destination_path") or data.get("query"), output_name=data.get("new_name"), english_phonetic=phonetic),
            "annotate_pdf": lambda: self.annotate_pdf(target=data.get("file_name") or target, action=action or "open", color=data.get("color"), mode=data.get("mode"), destination_path=data.get("destination_path"), english_phonetic=phonetic, symbol_variant=symbol_variant),
            "undo_last_action": lambda: self.undo_last_action(),
            "get_running_status": lambda: self.get_running_status(lang=lang),
            "get_time": lambda: self.get_time(lang=lang),
            "get_date": lambda: self.get_date(lang=lang),
            "get_temperature": lambda: self.get_temperature(query=target or query or "", english_phonetic=phonetic, lang=lang),
            "get_session_recap": lambda: self.get_session_recap(lang=lang),
            "search_files": lambda: self.search_files(query=data.get("query") or target, extension=data.get("extension"), recency=data.get("recency"), parent_folder=data.get("parent_folder"), english_phonetic=phonetic, symbol_variant=symbol_variant, lang=lang),
            "search_file_content": lambda: self.search_file_content(query=data.get("query") or target, parent_folder=data.get("parent_folder"), extension=data.get("extension"), lang=lang),
            "zip_items": lambda: self.zip_items(source_path=data.get("source_path") or target, destination_path=data.get("destination_path") or data.get("new_name"), english_phonetic=phonetic, symbol_variant=symbol_variant, parent_folder=data.get("parent_folder")),
            "unzip_archive": lambda: self.unzip_archive(source_path=data.get("source_path") or data.get("file_name") or target, destination_path=data.get("destination_path"), english_phonetic=phonetic, symbol_variant=symbol_variant, parent_folder=data.get("parent_folder")),
            "scaffold_folder": lambda: self.scaffold_folder(folder_name=data.get("folder_name") or target, subfolders=data.get("subfolders"), parent_target=target if data.get("folder_name") else data.get("parent_folder"), preset=data.get("preset"), english_phonetic=phonetic),
            "organize_folder": lambda: self.organize_folder(target=target or data.get("parent_folder"), extension=data.get("extension"), mode=mode or "type", english_phonetic=phonetic),
            "pin_folder": lambda: self.pin_folder(action=action or "pin", target=target, bookmark_name=data.get("bookmark_name") or data.get("new_name"), english_phonetic=phonetic),
            "find_duplicates": lambda: self.find_duplicates(target=target or data.get("parent_folder"), mode=mode or "content", action=action, english_phonetic=phonetic, lang=lang, raw_utterance=raw_utterance),
            "confirm_action": lambda: self.confirm_pending_action(action),
            "conversational_response": lambda: (True, data.get("response_text") or ("أهلاً بيكي، أقدر أساعدك في إيه؟" if lang == "ar" else "How can I help?")),
        }

        handler = handlers.get(intent)
        if not handler:
            return {"success": False, "intent": intent, "message": f"Unsupported intent: {intent}"}

        try:
            outcome = handler()
            if isinstance(outcome, tuple) and len(outcome) >= 2:
                status_flag, message = outcome[0], outcome[1]
                spoken_summary = outcome[2] if len(outcome) >= 3 else None
                if status_flag == "confirmation":
                    return {
                        "success": False, "needs_confirmation": True, "needs_clarification": True,
                        "intent": intent, "message": message,
                        "spoken_summary": spoken_summary or self._shorten_paths_for_speech(message),
                    }
                if status_flag == "clarification":
                    return {
                        "success": False, "needs_clarification": True,
                        "intent": intent, "message": message,
                        "spoken_summary": spoken_summary or self._shorten_paths_for_speech(message),
                    }
                if bool(status_flag) and intent not in ("get_session_recap", "confirm_action"):
                    self._record_session_action(intent, message)
                return {"success": bool(status_flag), "intent": intent, "message": message, "spoken_summary": spoken_summary}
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

        dec_norm = str(decision or "").strip().lower()
        if dec_norm in ("cancel", "no", "false", "refuse", "reject", "لا", "لأ", "الغي", "ألغي", "إلغاء", "الغاء", "بلاش"):
            return True, "تم إلغاء العملية."

        kind = payload.get("kind")
        if kind == "delete":
            return self._perform_actual_delete(Path(payload["path"]), permanent=bool(payload.get("permanent", False)))
        if kind == "permanent_delete":
            return self._perform_actual_delete(Path(payload["path"]), permanent=True)
        if kind == "overwrite_create":
            return self._write_file_confirmed(Path(payload["path"]), payload.get("content", ""), overwrite=True)
        if kind == "overwrite_copy":
            return self._perform_copy(Path(payload["src"]), Path(payload["dst"]), overwrite=True)
        if kind == "overwrite_move":
            return self._perform_move(Path(payload["src"]), Path(payload["dst"]), overwrite=True)
        if kind in ("overwrite_edit", "clear_edit"):
            return self._perform_text_edit(Path(payload["path"]), payload.get("content", ""), mode="replace")
        if kind == "overwrite_restore":
            return self._perform_restore_entry(payload["entry"], Path(payload["dst"]), overwrite=True)
        if kind == "overwrite_pdf_save":
            return self._send_pdf_command("save", output_path=payload["dst"])
        if kind == "overwrite_zip":
            return self._perform_zip(Path(payload["src"]), Path(payload["dst"]), overwrite=True)
        if kind == "empty_trash":
            return self._perform_empty_trash()
        if kind == "trash_duplicates":
            return self._perform_trash_duplicates(payload.get("paths", []))
        if kind == "organize_folder":
            return self._perform_organize_folder(Path(payload["folder"]), only_ext=payload.get("only_ext"), mode=payload.get("mode", "type"))
        if kind == "close_app":
            return self.close_application(payload["name"], english_phonetic=payload.get("english_phonetic"), bypass_confirm=True)
        if kind == "delete_many":
            done, failed = [], []
            for raw in payload.get("paths", []):
                ok, msg = self._perform_actual_delete(Path(raw), permanent=bool(payload.get("permanent", False)))
                (done if ok else failed).append(msg)
            if failed:
                return False, "\n".join(done + failed)
            return True, (f"تم مسح {len(done)} عناصر:\n" + "\n".join(done))
        if kind == "click":
            return self.click_element(payload["data"], bypass_confirm=True)
        if kind == "click_xy":
            return self._click_with_pyautogui(payload["x"], payload["y"], button=payload.get("button", "left"), double=payload.get("double", False))
        return False, "Unknown pending confirmation payload."

    # =========================================
    # VOXY THEME, LARGEST FILES, LOCATE & SYSTEM INFO
    # =========================================

    def set_theme(self, mode="toggle", lang="ar"):
        raw = str(mode or "toggle").strip().lower()
        if raw in ("dark", "دارك", "ليلي", "مظلم"):
            target_mode = "dark"
        elif raw in ("light", "لايت", "نهاري", "فاتح"):
            target_mode = "light"
        else:
            target_mode = "toggle"

        if callable(self.on_set_theme):
            try:
                applied = self.on_set_theme(target_mode)
                final_mode = applied if applied in ("dark", "light") else target_mode
                if lang == "ar":
                    label = "الوضع الليلي (Dark Mode)" if final_mode == "dark" else "الوضع النهاري (Light Mode)"
                    msg = f"تم تحويل فوكسي إلى {label}."
                else:
                    msg = f"Switched Voxy to {final_mode} mode."
                return True, msg, msg
            except Exception as err:
                return False, f"Theme change failed: {err}"
        return False, ("واجهة فوكسي غير متصلة لتغيير الثيم حالياً." if lang == "ar" else "Voxy UI theme handler is not connected.")

    def find_largest_files(self, parent_folder=None, limit=10, with_path=False, lang="ar"):
        home = self._home_root()
        root = home
        if parent_folder:
            matches = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(matches) == 1:
                root = matches[0]
            elif len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="open")
                return self._format_disambiguation_prompt(parent_folder, self.last_search_candidates, "أفحص")
            else:
                return False, (f"الفولدر '{parent_folder}' غير موجود داخل Home." if lang == "ar" else f"Folder '{parent_folder}' not found inside Home.")

        ok_r, resolved_root, sec_msg = self.security.validate_path_inside_home(root, must_exist=True, allow_hidden=False)
        if not ok_r or not resolved_root.is_dir():
            return False, sec_msg

        try:
            top_n = max(1, min(25, int(limit or 10)))
        except (TypeError, ValueError):
            top_n = 10

        sized_files = []
        stack = [resolved_root]
        while stack:
            curr_dir = stack.pop()
            try:
                with os.scandir(curr_dir) as it:
                    for entry in it:
                        name = entry.name
                        if name.startswith("."):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if name not in self.SKIP_DIRS:
                                    stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                sz = entry.stat(follow_symlinks=False).st_size
                                if sz > 0:
                                    sized_files.append((sz, Path(entry.path)))
                        except OSError:
                            continue
            except OSError:
                continue

        if not sized_files:
            msg = f"مفيش ملفات في {resolved_root.name}." if lang == "ar" else f"No files found in {resolved_root.name}."
            return True, msg, msg

        sized_files.sort(key=lambda pair: pair[0], reverse=True)
        top_items = sized_files[:top_n]
        self._remember_files([p for _, p in top_items])

        lines = [f"{i}. {p.name} — {_format_bytes(sz)}" for i, (sz, p) in enumerate(top_items, 1)]
        speak_items = top_items[:5]
        if lang == "ar":
            header = f"أكبر {len(top_items)} ملفات:"
            if len(top_items) == 1:
                sz1, p1 = top_items[0]
                if with_path:
                    loc = self._human_location(p1, lang="ar")
                    spoken = f"أكبر ملف هو {p1.name} بحجم {_format_bytes(sz1)} وموجود في {loc}."
                    lines[0] = f"1. {p1.name} — {_format_bytes(sz1)} ({loc})"
                else:
                    spoken = f"أكبر ملف هو {p1.name} بحجم {_format_bytes(sz1)}."
            else:
                parts = [f"{i}. {p.name} بحجم {_format_bytes(sz)}" for i, (sz, p) in enumerate(speak_items, 1)]
                spoken = f"أكبر {len(top_items)} ملفات هي: " + "، ".join(parts)
                if len(top_items) > len(speak_items):
                    spoken += "، والباقي معروض على الشاشة."
                else:
                    spoken += "."
        else:
            header = f"Top {len(top_items)} largest files:"
            if len(top_items) == 1:
                sz1, p1 = top_items[0]
                if with_path:
                    loc = self._human_location(p1, lang="en")
                    spoken = f"The largest file is {p1.name} at {_format_bytes(sz1)}, located in {loc}."
                else:
                    spoken = f"The largest file is {p1.name} at {_format_bytes(sz1)}."
            else:
                parts = [f"{i}. {p.name} ({_format_bytes(sz)})" for i, (sz, p) in enumerate(speak_items, 1)]
                spoken = f"Top {len(top_items)} largest files are: " + ", ".join(parts) + "."

        return True, header + "\n" + "\n".join(lines), spoken

    def locate_file(self, target=None, parent_folder=None, english_phonetic=None, symbol_variant=None, lang="ar", raw_utterance=""):
        if not target:
            if not self.last_discussed_files:
                msg = "قوليلي اسم الملف أو الفولدر اللي عايزة تعرفي مكانه." if lang == "ar" else "Which file or folder would you like me to locate?"
                return "clarification", msg, msg
            items = self.last_discussed_files[:3]
            if len(items) == 1:
                p = items[0]
                loc = self._human_location(p, lang=lang)
                msg = f"{p.name} موجود في {loc} ({p})" if lang == "ar" else f"{p.name} is in {loc} ({p})"
                spoken = f"{p.name} موجود في {loc}." if lang == "ar" else f"{p.name} is in {loc}."
                return True, msg, spoken
            lines = [f"{p.name}: {self._human_location(p, lang=lang)}" for p in items]
            spoken = "، ".join(lines) + "." if lang == "ar" else "; ".join(lines) + "."
            return True, "\n".join(lines), spoken

        search_root = None
        if parent_folder:
            pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
            if len(pm) == 1:
                search_root = pm[0]

        matches = self._scoped_search(
            target=target, english_phonetic=english_phonetic,
            symbol_variant=symbol_variant, search_root=search_root,
            max_depth=5, raw_utterance=raw_utterance,
        )
        if not matches:
            return False, (f"ملقيتش '{target}' داخل Home." if lang == "ar" else f"Could not find '{target}' inside Home.")

        self._remember_files(matches)
        if len(matches) == 1:
            p = matches[0]
            loc = self._human_location(p, lang=lang)
            msg = f"{p.name} موجود في {loc}\n{p}" if lang == "ar" else f"{p.name} is in {loc}\n{p}"
            spoken = f"{p.name} موجود في {loc}." if lang == "ar" else f"{p.name} is in {loc}."
            return True, msg, spoken

        lines = [f"{i}. {p.name} في {self._human_location(p, lang=lang)}" for i, p in enumerate(matches[:5], 1)]
        spoken = f"لقيت {len(matches)} نسخ: " + "، ".join(f"{p.name} في {self._human_location(p, lang='ar')}" for p in matches[:3]) + "."
        return True, "\n".join(lines), spoken

    def _extract_readable_text(self, path: Path, max_chars: int = 8000) -> str:
        ext = path.suffix.lower()
        if ext in (".txt", ".md", ".csv", ".log", ".py", ".json", ".yaml", ".yml"):
            return path.read_text(encoding="utf-8", errors="ignore")[:max_chars]
        if ext == ".pdf":
            if which("pdftotext"):
                res = self.run_command(["pdftotext", "-l", "8", str(path), "-"], timeout=8)
                if res and res.returncode == 0 and res.stdout.strip():
                    return res.stdout[:max_chars]
            try:
                from pypdf import PdfReader
                reader = PdfReader(str(path))
                chunks = []
                for page in reader.pages[:8]:
                    chunks.append(page.extract_text() or "")
                    if sum(len(c) for c in chunks) >= max_chars:
                        break
                return "\n".join(chunks)[:max_chars]
            except Exception:
                return ""
        if ext == ".docx":
            try:
                with zipfile.ZipFile(path, "r") as zf:
                    xml_bytes = zf.read("word/document.xml")
                root = ET.fromstring(xml_bytes)
                return " ".join(elem.text for elem in root.iter() if elem.text)[:max_chars]
            except Exception:
                return ""
        return ""

    def summarize_file(self, target=None, parent_folder=None, english_phonetic=None, symbol_variant=None, lang="ar", raw_utterance=""):
        if not target:
            if not self.last_discussed_files:
                msg = "قوليلي اسم الملف اللي عايزة ألخصه." if lang == "ar" else "Which file would you like me to summarize?"
                return "clarification", msg, msg
            chosen = self.last_discussed_files[0]
        else:
            search_root = None
            if parent_folder:
                pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
                if len(pm) == 1:
                    search_root = pm[0]
            matches = self._scoped_search(
                target=target, english_phonetic=english_phonetic,
                symbol_variant=symbol_variant, search_root=search_root,
                max_depth=5, only_files=True, raw_utterance=raw_utterance,
            )
            if not matches:
                return False, (f"الملف '{target}' غير موجود داخل Home." if lang == "ar" else f"File '{target}' not found inside Home.")
            if len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="summarize")
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "ألخص")
            chosen = matches[0]

        ok, resolved, sec_msg = self.security.validate_read_target(chosen)
        if not ok:
            return False, sec_msg

        self._remember_files([resolved])
        content = self._extract_readable_text(resolved, max_chars=6000).strip()
        if not content:
            return False, (f"الملف {resolved.name} فاضي أو مفيهوش نص يتقري." if lang == "ar" else f"'{resolved.name}' has no readable text.")

        api_key = os.getenv("GROQ_API_KEY")
        if Groq is None or not api_key:
            preview = " ".join(content.split())[:260]
            return True, f"ملخص {resolved.name}: {preview}", f"ملخص {resolved.name}: {preview}"

        try:
            client = Groq(api_key=api_key, timeout=8.0)
            prompt_lang = "Egyptian Arabic (العامية المصرية الواضحة)" if lang == "ar" else "clear English"
            resp = client.chat.completions.create(
                model="llama-3.1-8b-instant",
                messages=[
                    {"role": "system", "content": f"Summarize the following file content concisely in 3 to 4 sentences in {prompt_lang}. Output ONLY the summary with zero intro."},
                    {"role": "user", "content": f"Filename: {resolved.name}\n\n{content}"},
                ],
                temperature=0.2,
                max_tokens=320,
            )
            summary = (resp.choices[0].message.content or "").strip()
            if not summary:
                raise ValueError("Empty summary")
            spoken = f"ملخص {resolved.name}: {summary}" if lang == "ar" else f"Summary of {resolved.name}: {summary}"
            return True, spoken, spoken
        except Exception:
            preview = " ".join(content.split())[:240]
            return True, f"{resolved.name}: {preview}", f"{resolved.name}: {preview}"

    def search_file_content(self, query, parent_folder=None, extension=None, lang="ar"):
        q = str(query or "").strip()
        if not q:
            return False, ("قوليلي الكلمة اللي عايزة أدور عليها جوه الملفات." if lang == "ar" else "Please specify the text to search for.")

        home = self._home_root()
        root = home
        if parent_folder:
            pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(pm) == 1:
                root = pm[0]

        ok_r, resolved_root, sec_msg = self.security.validate_path_inside_home(root, must_exist=True, allow_hidden=False)
        if not ok_r or not resolved_root.is_dir():
            return False, sec_msg

        allowed_exts = _resolve_extension_filter(extension) or self.READABLE_CONTENT_EXTS
        q_cf = q.casefold()
        hits = []

        for current, dirs, files in os.walk(resolved_root, followlinks=False):
            if len(Path(current).relative_to(resolved_root).parts) >= 4:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
            for fname in files:
                if fname.startswith("."):
                    continue
                fp = Path(current) / fname
                if fp.suffix.lower() not in allowed_exts:
                    continue
                ok_f, resolved_f, _ = self.security.validate_read_target(fp)
                if not ok_f:
                    continue
                try:
                    if resolved_f.stat().st_size > 2 * 1024 * 1024:
                        continue
                    txt = self._extract_readable_text(resolved_f, max_chars=25000)
                    if q_cf in txt.casefold():
                        hits.append(resolved_f)
                        if len(hits) >= 20:
                            break
                except OSError:
                    continue
            if len(hits) >= 20:
                break

        if not hits:
            return False, (f"ملقيتش أي ملف مكتوب فيه '{q}'." if lang == "ar" else f"No files found containing '{q}'.")

        self._remember_files(hits)
        names = [p.name for p in hits[:5]]
        msg = f"لقيت {len(hits)} ملف فيه '{q}': " + "، ".join(names) if lang == "ar" else f"Found {len(hits)} file(s) containing '{q}': {', '.join(names)}"
        spoken = f"لقيت الكلمة دي في: {' و '.join(names[:3])}." if lang == "ar" else f"Found it in: {', '.join(names[:3])}."
        return True, msg, spoken

    def get_system_info(self, category="all", lang="ar"):
        cat = str(category or "all").strip().lower()
        home = self._home_root()
        sections, spoken_parts = [], []

        if cat in ("all", "general", "system", "device", "storage", "disk", "space"):
            try:
                usage = shutil.disk_usage(home)
                pct_used = int(round((usage.used / max(1, usage.total)) * 100))
                if lang == "ar":
                    sections.append(f"المساحة (Storage): الفاضي {_format_bytes(usage.free)} من أصل {_format_bytes(usage.total)} (المستخدم {_format_bytes(usage.used)} - {pct_used}%)")
                    spoken_parts.append(f"المساحة الفاضية {_format_bytes(usage.free)} من {_format_bytes(usage.total)}")
                else:
                    sections.append(f"Storage: {_format_bytes(usage.free)} free of {_format_bytes(usage.total)} ({pct_used}% used)")
                    spoken_parts.append(f"{_format_bytes(usage.free)} free of {_format_bytes(usage.total)}")
            except OSError:
                pass

        if cat in ("all", "general", "system", "device", "memory", "ram"):
            try:
                meminfo = {}
                for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        num = re.search(r"(\d+)", v)
                        if num:
                            meminfo[k.strip()] = int(num.group(1)) * 1024
                total_ram = meminfo.get("MemTotal", 0)
                avail_ram = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
                used_ram = max(0, total_ram - avail_ram)
                if total_ram > 0:
                    pct_ram = int(round((used_ram / total_ram) * 100))
                    if lang == "ar":
                        sections.append(f"الرامات (RAM): المستخدم {_format_bytes(used_ram)} من {_format_bytes(total_ram)} ({pct_ram}%)")
                        spoken_parts.append(f"الرامات المستخدمة {_format_bytes(used_ram)} من {_format_bytes(total_ram)}")
                    else:
                        sections.append(f"RAM: {_format_bytes(used_ram)} used of {_format_bytes(total_ram)} ({pct_ram}%)")
                        spoken_parts.append(f"RAM usage is {pct_ram}%")
            except OSError:
                pass

        if cat in ("all", "general", "system", "device", "cpu", "processor"):
            try:
                cores = os.cpu_count() or 1
                load1, _, _ = os.getloadavg()
                sections.append(f"المعالج (CPU): {cores} أنوية | متوسط الحمل {load1:.2f}" if lang == "ar" else f"CPU: {cores} cores, load {load1:.2f}")
                if cat in ("cpu", "processor"):
                    spoken_parts.append(f"المعالج {cores} أنوية ومتوسط الحمل {load1:.2f}" if lang == "ar" else f"CPU has {cores} cores")
            except OSError:
                pass

        if cat in ("all", "general", "system", "device", "battery", "power"):
            bat_dirs = sorted(glob.glob("/sys/class/power_supply/BAT*"))
            if bat_dirs:
                try:
                    bdir = Path(bat_dirs[0])
                    cap = (bdir / "capacity").read_text(encoding="utf-8").strip()
                    status = (bdir / "status").read_text(encoding="utf-8").strip()
                    if lang == "ar":
                        st_ar = "بيشحن" if status.lower() == "charging" else ("مشحون بالكامل" if status.lower() == "full" else "على البطارية")
                        sections.append(f"البطارية: {cap}% ({st_ar})")
                        spoken_parts.append(f"البطارية {cap} في المية و{st_ar}")
                    else:
                        sections.append(f"Battery: {cap}% ({status})")
                        spoken_parts.append(f"Battery is at {cap} percent")
                except OSError:
                    pass
            elif cat in ("battery", "power"):
                msg = "الجهاز متصل بالكهرباء مباشرة (بدون بطارية)." if lang == "ar" else "No battery detected (AC power)."
                return True, msg, msg

        if cat in ("all", "network", "wifi", "ip"):
            local_ip = ""
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.connect(("8.8.8.8", 80))
                    local_ip = s.getsockname()[0]
            except OSError:
                pass
            if lang == "ar":
                sections.append(f"الشبكة: {'متصل | IP: ' + local_ip if local_ip else 'غير متصل'}")
                if cat in ("network", "wifi", "ip"):
                    spoken_parts.append(f"عنوان الآي بي {local_ip}" if local_ip else "الجهاز غير متصل بالشبكة")
            else:
                sections.append(f"Network: {'IP ' + local_ip if local_ip else 'Offline'}")
                if cat in ("network", "wifi", "ip"):
                    spoken_parts.append(f"IP {local_ip}" if local_ip else "Offline")

        if not sections:
            return False, ("تعذر قراءة معلومات الجهاز حالياً." if lang == "ar" else "Could not read system information.")
        full_text = "\n".join(sections)
        spoken = ("، ".join(spoken_parts[:2]) + ".") if spoken_parts else sections[0]
        return True, full_text, spoken

    # =========================================
    # OPEN & CLOSE APPLICATION / FOLDER
    # =========================================

    def open_application(self, name, english_phonetic=None, symbol_variant=None, new_window=False, mode=None, raw_utterance=""):
        if isinstance(name, list):
            name = next((str(x) for x in name if x), "")
        elif isinstance(name, dict):
            name = name.get("target") or name.get("application") or ""
        if not name:
            return False, "Application or website name is missing."

        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        if only_dirs or only_files:
            return self.open_local_file(name, english_phonetic=english_phonetic, symbol_variant=symbol_variant, mode=mode, raw_utterance=raw_utterance)

        candidates = self._ordered_candidates(name, english_phonetic)
        wants_new = bool(new_window) or any(k in self.normalize_name(c) for c in candidates for k in ("new window", "نافذة جديدة"))

        if not wants_new:
            matched_wins, _ = self._match_live_targets(candidates)
            if matched_wins:
                chosen = matched_wins[-1]
                if isinstance(chosen, dict) and chosen.get("window_id"):
                    self._record_focus()
                    if self._focus_window_id(chosen["window_id"]):
                        self.last_context_kind = "app"
                        return True, f"Focused {name}."

        launch_cmd = self._find_installed_desktop_app(candidates)
        if isinstance(launch_cmd, list) and launch_cmd:
            self._record_focus()
            bin_name = os.path.basename(str(launch_cmd[0]))
            if bin_name == "ptyxis" and "--new-window" not in launch_cmd:
                launch_cmd.append("--new-window")
            before_ids = {w["window_id"] for w in self.get_live_open_state() if isinstance(w, dict) and "window_id" in w}
            try:
                proc = subprocess.Popen(launch_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                opened = self._wait_until_new_window_or_app_opens(candidates + [bin_name], before_ids, timeout=4.0, poll_interval=0.05)
                if opened or proc.poll() == 0:
                    self.last_context_kind = "app"
                    return True, f"Opened {name}."
                return False, f"Launched {name}, but its window did not appear in time."
            except OSError as error:
                return False, f"Could not launch {name}: {error}"

        pinned = self._resolve_pinned_folder(name)
        if pinned is not None:
            return self._open_path_with_xdg(pinned)

        matched_paths = self._scoped_search(target=name, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, raw_utterance=raw_utterance)
        if len(matched_paths) == 1:
            return self._open_path_with_xdg(matched_paths[0])
        elif len(matched_paths) > 1:
            self._sync_pending_candidates(matched_paths[:30], operation="open")
            return self._format_disambiguation_prompt(name, self.last_search_candidates, "أفتح")

        return self.open_website(name, english_phonetic=english_phonetic)

    @staticmethod
    def _has_unsaved_draft(win) -> bool:
        if not isinstance(win, dict):
            return False
        cls = (win.get("wm_class") or "").casefold()
        comm = (win.get("comm") or "").casefold()
        args = (win.get("args") or "").casefold()
        if "texteditor" not in cls and "text-edit" not in comm and "gnome-text-editor" not in args and "org.gnome.texteditor" not in args:
            return False
        home = Path.home()
        for folder in (home / ".local/share/org.gnome.TextEditor/drafts", home / ".var/app/org.gnome.TextEditor/data/org.gnome.TextEditor/drafts"):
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
        if re.match(r"^[\*\u25cf\u25e6]", t) or re.search(r"[\*\u25cf\u25e6]\s*(?:[-\u2013\u2014]|$)", t):
            return True
        return bool(re.search(r"\((?:modified)\)|\[(?:modified)\]|unsaved", t, re.I))

    def _pick_target_window(self, matched_windows):
        if not matched_windows:
            return None
        active_id = self._get_active_window_id()
        if active_id:
            for w in matched_windows:
                if isinstance(w, dict) and "window_id" in w:
                    try:
                        if f"0x{int(w['window_id'], 16):08x}" == active_id:
                            return w
                    except (ValueError, TypeError):
                        if w["window_id"] == active_id:
                            return w
        for wid in reversed(self.focus_history):
            for w in matched_windows:
                if isinstance(w, dict) and "window_id" in w:
                    try:
                        if f"0x{int(w['window_id'], 16):08x}" == wid:
                            return w
                    except (ValueError, TypeError):
                        if w["window_id"] == wid:
                            return w
        return matched_windows[-1]

    def close_application(self, name, english_phonetic=None, bypass_confirm=False):
        if not name:
            return False, "Application or folder name is missing."
        candidates = self._ordered_candidates(name, english_phonetic)
        if any(re.fullmatch(r"(?:voxy|voxie|فوكسي|فاكسي|فوكس)", self.normalize_name(c)) is not None for c in candidates):
            if callable(self.on_exit_voxy):
                try:
                    self.on_exit_voxy()
                except Exception:
                    pass
            else:
                threading.Timer(0.25, lambda: os._exit(0)).start()
            return True, "Closing Voxy. Goodbye!"

        matched_windows, matched_pids = self._match_live_targets(candidates)
        if not matched_windows and not matched_pids:
            return False, f"Could not find any open window, folder, or application matching '{name}'."

        target_win = self._pick_target_window(matched_windows)
        if not bypass_confirm:
            check_wins = [target_win] if target_win else []
            has_unsaved = any(self._title_looks_unsaved(win.get("title") or "") or self._has_unsaved_draft(win) for win in check_wins if isinstance(win, dict))
            if has_unsaved:
                return self._request_voice_confirmation(
                    f"في شغل مش محفوظ في {name}، متأكدة إنك عايزة تقفلي؟",
                    {"kind": "close_app", "name": name, "english_phonetic": english_phonetic}
                )

        if isinstance(target_win, dict) and target_win.get("window_id"):
            win_id = target_win["window_id"]
            wm_class = (target_win.get("wm_class") or "").lower()
            comm = (target_win.get("comm") or "").lower()
            is_browser = any(b in wm_class or b in comm for b in ("firefox", "chrome", "chromium", "brave"))
            is_browser_app = any(b in self.normalize_name(c) for c in candidates for b in ("firefox", "chrome", "chromium", "brave", "browser", "المتصفح", "فايرفوكس", "كروم"))

            if is_browser and not is_browser_app and PYAUTOGUI_AVAILABLE:
                self._focus_window_id(win_id)
                time.sleep(0.08)
                pyautogui.hotkey("ctrl", "w")
                time.sleep(0.15)
                self._restore_previous_focus(exclude_win_ids={win_id})
                return True, f"Closed {name}."

            closed_ok = False
            if which("wmctrl"):
                res = self.run_command(["wmctrl", "-ic", win_id], timeout=3)
                closed_ok = bool(res and res.returncode == 0)
            if not closed_ok and which("xdotool"):
                try:
                    res = self.run_command(["xdotool", "windowclose", str(int(win_id, 16))], timeout=3)
                    closed_ok = bool(res and res.returncode == 0)
                except ValueError:
                    pass
            if not closed_ok and target_win.get("pid"):
                self.run_command(["kill", "-TERM", str(target_win["pid"])], timeout=2)
            time.sleep(0.15)
            self._restore_previous_focus(exclude_win_ids={win_id})
            return True, f"Closed {name}."

        if matched_pids:
            for pid in matched_pids:
                self.run_command(["kill", "-TERM", str(pid)], timeout=2)
            time.sleep(0.15)
        return True, f"Closed {name}."

    def switch_application(self, target, english_phonetic=None):
        norm = self.normalize_name(target)
        if not norm or norm in ("previous", "back", "last", "السابق", "اللي قبله", "اللي قبلها"):
            current = self._get_active_window_id()
            if self._restore_previous_focus(exclude_win_ids={current} if current else None):
                return True, "Switched back to previous window."
            return False, "No previous window in focus history."
        candidates = self._ordered_candidates(target, english_phonetic)
        if norm in ("calculator", "calc", "الحاسبة", "الالة الحاسبة", "الكالكوليتر"):
            for extra_c in ("calculator", "gnome-calculator", "الحاسبة"):
                if extra_c not in candidates:
                    candidates.append(extra_c)
        matched_windows, _ = self._match_live_targets(candidates)
        if not matched_windows:
            return self.open_application(target, english_phonetic=english_phonetic)
        self._record_focus()
        chosen = matched_windows[-1]
        if isinstance(chosen, dict) and self._focus_window_id(chosen.get("window_id")):
            return True, f"Switched to {chosen.get('title') or target}."
        return False, f"Could not focus '{target}'."

    def press_key(self, key_spec):
        if not PYAUTOGUI_AVAILABLE:
            return False, "Key press is not available."
        raw = str(key_spec or "").strip().lower()
        if not raw:
            return False, "Key is missing."
        if raw in {"ctrl+alt+del", "ctrl+alt+delete", "super", "win"}:
            return False, "That system shortcut is not allowed."
        aliases = {
            "enter": "return", "return": "return", "انتر": "return", "tab": "tab",
            "escape": "esc", "esc": "esc", "backspace": "backspace", "delete": "delete",
            "space": "space", "up": "up", "down": "down", "left": "left", "right": "right",
            "equals": "=", "equal": "=", "يساوي": "=",
        }
        mapped = aliases.get(raw, raw)
        try:
            if "+" in mapped:
                pyautogui.hotkey(*[p.strip() for p in mapped.split("+") if p.strip()])
            else:
                pyautogui.press(mapped)
            return True, f"Pressed {key_spec}."
        except Exception as err:
            return False, f"Key press failed: {err}"

    def get_running_status(self, lang="en"):
        live = self.get_live_open_state()
        active_id = self._get_active_window_id()
        is_ar = (lang == "ar")
        if live:
            items, active_label = [], None
            for win in live:
                if not isinstance(win, dict):
                    continue
                app_name = win.get("comm") or str(win.get("wm_class") or "").split(".")[-1] or "app"
                title = str(win.get("title") or "").strip()
                label = f"{app_name}: {title}" if title else app_name
                try:
                    norm_w = f"0x{int(win['window_id'], 16):08x}"
                except (ValueError, KeyError, TypeError):
                    norm_w = win.get("window_id")
                if active_id and norm_w == active_id:
                    active_label = label
                if label not in items:
                    items.append(label)
            if is_ar:
                head = f"النافذة النشطة دلوقتي: {active_label}. " if active_label else ""
                return True, f"{head}البرامج المفتوحة حالياً ({len(items)}): " + "، ".join(items[:8])
            head = f"Currently active: {active_label}. " if active_label else ""
            return True, f"{head}Open windows ({len(items)}): " + ", ".join(items[:8])
        return True, ("مفيش تطبيقات ظاهرة مفتوحة دلوقتي غير فوكسي." if is_ar else "No other user applications appear open right now.")

    def get_session_recap(self, lang="en"):
        is_ar = (lang == "ar")
        if not self.session_actions:
            return True, ("مفيش عمليات اتنفذت في الجلسة دي لسه." if is_ar else "No actions have been completed in this session yet.")
        recent = self.session_actions[-8:]
        lines = [f"{i}. [{a['time']}] {a['summary']}" for i, a in enumerate(recent, 1)]
        header = "ملخص آخر العمليات:" if is_ar else "Recent session actions:"
        return True, header + "\n" + "\n".join(lines)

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
            days_ar = {0: "الإثنين", 1: "الثلاثاء", 2: "الأربعاء", 3: "الخميس", 4: "الجمعة", 5: "السبت", 6: "الأحد"}
            months_ar = {1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل", 5: "مايو", 6: "يونيو", 7: "يوليو", 8: "أغسطس", 9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر"}
            return True, f"النهارده {days_ar[now.weekday()]}، {now.day} {months_ar[now.month]} {now.year}."
        return True, f"Today is {now.strftime('%A, %B')} {now.day}, {now.year}."

    @staticmethod
    def _extract_weather_city(query: str) -> str:
        s = str(query or "").strip()
        if not s:
            return ""
        s = re.sub(
            r"(?:درج[ةه]\s*الحرار[ةه]|حرار[ةه]|الطقس|الجو|عامل\s*ايه|اخباره\s*ايه|"
            r"دلوقتي|النهارد[ةه]|اليوم|كام|كم|ما\s*هي|ايه|إيه|"
            r"what(?:'s|\s+is)?\s+the|current|today|now|weather|temperature|temp)",
            " ",
            s,
            flags=re.IGNORECASE,
        )
        s = re.sub(r"^(?:في|بـ|in|at|for)\s+", "", s.strip(), flags=re.IGNORECASE)
        s = re.sub(r"\s+(?:في|in|at)\s*$", "", s.strip(), flags=re.IGNORECASE)
        s = re.sub(r"[.!؟?,،؛:\"]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        if s.casefold() in ("", "في", "in", "at", "هنا", "here", "موقعي"):
            return ""
        return s

    def _get_user_country_code(self) -> str:
        if getattr(self, "_cached_country_code", None) is not None:
            return self._cached_country_code
        code = ""
        try:
            req = urllib.request.Request("http://ip-api.com/json/?fields=status,countryCode", headers={"User-Agent": "Voxy/1.0"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                geo = json.loads(resp.read().decode("utf-8"))
                if geo.get("status") == "success":
                    code = str(geo.get("countryCode") or "").upper()
        except Exception:
            pass
        self._cached_country_code = code
        return code

    def _geocode_and_fetch_city_weather(self, city_name: str, phonetic_name: str = ""):
        clean_city = str(city_name or "").strip()
        clean_phonetic = str(phonetic_name or "").strip()
        if not clean_city and not clean_phonetic:
            return None, "", ""

        queries = []
        for raw_c in (clean_city, clean_phonetic):
            if not raw_c:
                continue
            if raw_c not in queries:
                queries.append(raw_c)
            if raw_c.startswith("ال") and len(raw_c) > 4:
                stripped = raw_c[2:]
                if stripped not in queries:
                    queries.append(stripped)

        all_candidates = []
        for cand_city in queries:
            langs = ["ar", "en"] if _ARABIC_CHAR_RE.search(cand_city) else ["en"]
            for g_lang in langs:
                try:
                    geo_url = (
                        f"https://geocoding-api.open-meteo.com/v1/search"
                        f"?name={quote_plus(cand_city)}&count=5&language={g_lang}&format=json"
                    )
                    req = urllib.request.Request(geo_url, headers={"User-Agent": "Voxy/1.0"})
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        gdata = json.loads(resp.read().decode("utf-8"))
                        for r in (gdata.get("results") or []):
                            if r.get("latitude") is not None and r.get("longitude") is not None:
                                all_candidates.append(r)
                except Exception:
                    continue

        if all_candidates:
            user_cc = self._get_user_country_code()
            def _cand_score(r):
                pop = float(r.get("population") or 0)
                cc = str(r.get("country_code") or "").upper()
                mult = 5.0 if (user_cc and cc == user_cc) else 1.0
                return (pop + 1000.0) * mult

            all_candidates.sort(key=_cand_score, reverse=True)
            top = all_candidates[0]
            lat, lon = top.get("latitude"), top.get("longitude")
            resolved_name = top.get("name") or clean_city or clean_phonetic
            country = top.get("country") or top.get("country_code") or ""
            try:
                w_url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m&timezone=auto"
                w_req = urllib.request.Request(w_url, headers={"User-Agent": "Voxy/1.0"})
                with urllib.request.urlopen(w_req, timeout=3) as w_resp:
                    temp = json.loads(w_resp.read().decode("utf-8")).get("current", {}).get("temperature_2m")
                    if temp is not None:
                        display_label = clean_city if _ARABIC_CHAR_RE.search(clean_city) else resolved_name
                        geo_tag = f"{resolved_name}, {country}" if country else resolved_name
                        return float(temp), display_label, geo_tag
            except Exception:
                pass

        for wttr_q in (clean_phonetic, clean_city):
            if not wttr_q:
                continue
            try:
                req = urllib.request.Request(f"https://wttr.in/{quote_plus(wttr_q)}?format=j1", headers={"User-Agent": "Voxy/1.0"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    w = json.loads(resp.read().decode("utf-8"))
                    cur = (w.get("current_condition") or [{}])[0]
                    temp = cur.get("temp_C")
                    if temp is not None:
                        return float(temp), (clean_city or wttr_q), wttr_q
            except Exception:
                pass

        return None, "", ""

    def _fetch_live_weather(self):
        city, lat, lon = "", None, None
        try:
            req = urllib.request.Request("http://ip-api.com/json/?fields=status,city,lat,lon", headers={"User-Agent": "Voxy/1.0"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                geo = json.loads(resp.read().decode("utf-8"))
                if geo.get("status") == "success":
                    city, lat, lon = geo.get("city", ""), geo.get("lat"), geo.get("lon")
        except Exception:
            pass

        if lat is not None and lon is not None:
            try:
                url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m"
                req = urllib.request.Request(url, headers={"User-Agent": "Voxy/1.0"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    temp = json.loads(resp.read().decode("utf-8")).get("current", {}).get("temperature_2m")
                    if temp is not None:
                        return float(temp), city or "موقعك"
            except Exception:
                pass

        try:
            req = urllib.request.Request("https://wttr.in/?format=j1", headers={"User-Agent": "Voxy/1.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                w = json.loads(resp.read().decode("utf-8"))
                cur = (w.get("current_condition") or [{}])[0]
                temp = cur.get("temp_C")
                area = ((w.get("nearest_area") or [{}])[0].get("areaName") or [{}])[0].get("value", "")
                if temp is not None:
                    return float(temp), area or city or "موقعك"
        except Exception:
            pass

        return None, ""

    def get_temperature(self, query="", english_phonetic=None, lang="ar"):
        q_cf = str(query or "").casefold()
        asks_device = any(k in q_cf for k in ("cpu", "device", "system", "laptop", "pc", "المعالج", "الجهاز", "اللابتوب", "البروسيسور"))

        if asks_device:
            temps = []
            for p in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
                try:
                    val = int(Path(p).read_text(encoding="utf-8").strip()) / 1000.0
                    if -20.0 <= val <= 130.0:
                        temps.append(val)
                except Exception:
                    continue
            if temps:
                avg_t = sum(temps) / len(temps)
                msg = f"درجة حرارة الجهاز الحالية حوالي {avg_t:.1f} درجة مئوية." if lang == "ar" else f"Your system temperature is currently around {avg_t:.1f}°C."
                return True, msg, msg

        city_req = self._extract_weather_city(query)
        if not city_req and english_phonetic:
            city_req = self._extract_weather_city(english_phonetic)

        if city_req:
            phonetic_city = self._extract_weather_city(english_phonetic) if english_phonetic else ""
            temp_c, city_label, geo_tag = self._geocode_and_fetch_city_weather(city_req, phonetic_city)
            if temp_c is not None:
                display_city = city_req if _ARABIC_CHAR_RE.search(city_req) else (city_label or city_req)
                spoken = (
                    f"درجة الحرارة دلوقتي في {display_city} حوالي {round(temp_c)} درجة مئوية."
                    if lang == "ar"
                    else f"Current temperature in {display_city} is {round(temp_c)}°C."
                )
                screen_msg = f"{spoken} ({geo_tag})" if geo_tag else spoken
                return True, screen_msg, spoken
            err = (
                f"تعذر جلب درجة الحرارة في {city_req} حالياً."
                if lang == "ar"
                else f"Could not fetch live weather temperature for {city_req} right now."
            )
            return False, err, err

        temp_c, city = self._fetch_live_weather()
        if temp_c is not None:
            if lang == "ar":
                loc_part = f" في {city}" if city else ""
                msg = f"درجة الحرارة دلوقتي{loc_part} حوالي {round(temp_c)} درجة مئوية."
            else:
                loc_part = f" in {city}" if city else ""
                msg = f"Current temperature{loc_part} is {round(temp_c)}°C."
            return True, msg, msg

        msg = "تعذر جلب درجة حرارة الطقس حالياً، تأكدي من الاتصال بالإنترنت." if lang == "ar" else "Could not fetch live weather temperature right now."
        return False, msg, msg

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
            local_app = self._find_installed_desktop_app(self._ordered_candidates(website, english_phonetic))
            if local_app:
                return self.open_application(website, english_phonetic=english_phonetic)
        url, _ = self._resolve_website(website, english_phonetic=english_phonetic)
        if not url:
            return False, "Could not resolve the requested website."
        firefox = which("firefox") or which("firefox-esr")
        if not firefox:
            return False, "Firefox is not installed."
        try:
            self._record_focus()
            before_ids = {w["window_id"] for w in self.get_live_open_state() if isinstance(w, dict) and "window_id" in w}
            subprocess.Popen([firefox, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self._wait_until_new_window_or_app_opens(["firefox"], before_ids, timeout=5.0)
            time.sleep(0.1)
            self._focus_browser_window("firefox")
            self._record_focus()
            self.last_context_kind = "browser"
            label = website if not norm_site.startswith(("http://", "https://")) else url
            return True, f"Opened {label} in Firefox."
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
        result = self.run_command(command + ["--flat-playlist", "--dump-single-json", f"ytsearch10:{query}"], timeout=30)
        self.last_video_ids, self.last_video_titles = [], []
        if result and result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
                for entry in payload.get("entries") or []:
                    if entry.get("id"):
                        self.last_video_ids.append(entry["id"])
                        self.last_video_titles.append(entry.get("title", ""))
            except (json.JSONDecodeError, AttributeError):
                pass
        url = "https://www.youtube.com/results?search_query=" + quote_plus(query)
        success, message = self.browser_navigate(url)
        return (True, f"Showing YouTube results for {query}.") if success else (False, message)

    def play_video(self, query=None, platform="youtube", selection=None):
        if str(platform or "youtube").lower() not in ("youtube", "يوتيوب", ""):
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
            ok, msg = self.browser_navigate(f"https://www.youtube.com/watch?v={vid_id}")
            return (True, f"Playing '{title}' on YouTube.") if ok else (False, msg)
        search_term = str(query or self.last_video_query or "").strip()
        if not search_term:
            return False, "No video title or selection was provided."
        command = ["yt-dlp"] if which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]
        limit = max(5, (sel_idx + 1) if sel_idx is not None else 1)
        result = self.run_command(command + ["--flat-playlist", "--dump-single-json", f"ytsearch{limit}:{search_term}"], timeout=25)
        if result and result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
                entries = [e for e in (payload.get("entries") or []) if e.get("id")]
                if entries:
                    self.last_video_query = search_term
                    self.last_video_ids = [e["id"] for e in entries]
                    self.last_video_titles = [e.get("title", "") for e in entries]
                    chosen = entries[sel_idx if (sel_idx is not None and sel_idx < len(entries)) else 0]
                    ok, msg = self.browser_navigate(f"https://www.youtube.com/watch?v={chosen['id']}")
                    return (True, f"Playing '{chosen.get('title', search_term)}' on YouTube.") if ok else (False, msg)
            except (json.JSONDecodeError, AttributeError):
                pass
        return self.browser_navigate("https://www.youtube.com/results?search_query=" + quote_plus(search_term))

    # =========================================
    # VOLUME
    # =========================================

    def volume_backend(self):
        return "wpctl" if which("wpctl") else ("pactl" if which("pactl") else None)

    def _get_current_volume_state(self, backend):
        if backend == "wpctl":
            res = self.run_command(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=2)
            if res and res.returncode == 0:
                m = re.search(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)", res.stdout)
                if m:
                    return max(0, min(100, int(round(float(m.group(1)) * 100)))), "[MUTED]" in res.stdout.upper()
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
        if direction == "up":
            if is_muted:
                self.mute(False)
            if current is not None and current <= 10 and step < 10:
                step = 10
        if current is not None:
            target_vol = max(0, min(100, current + step if direction == "up" else current - step))
            cmd = ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{target_vol}%"] if backend == "wpctl" else ["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{target_vol}%"]
            result = self.run_command(cmd)
            return (True, f"Volume set to {target_vol}%.") if (result and result.returncode == 0) else (False, "Volume change failed.")
        val = f"{step}%+" if direction == "up" else f"{step}%-"
        pval = f"+{step}%" if direction == "up" else f"-{step}%"
        result = self.run_command(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", val] if backend == "wpctl" else ["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", pval])
        return (True, f"Volume {'increased' if direction == 'up' else 'decreased'} by {step}%.") if (result and result.returncode == 0) else (False, "Volume change failed.")

    def set_volume(self, value):
        backend = self.volume_backend()
        if not backend:
            return False, "No supported volume controller found."
        try:
            value = max(0, min(100, int(value)))
        except (ValueError, TypeError):
            return False, "Invalid volume percentage."
        result = self.run_command(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{value}%"] if backend == "wpctl" else ["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{value}%"])
        return (True, f"Volume set to {value}%.") if (result and result.returncode == 0) else (False, "Could not set volume.")

    def mute(self, enabled=True):
        backend = self.volume_backend()
        if not backend:
            return False, "No supported volume controller found."
        val = "1" if enabled else "0"
        result = self.run_command(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", val] if backend == "wpctl" else ["pactl", "set-sink-mute", "@DEFAULT_AUDIO_SINK@", val])
        return (True, "Volume muted." if enabled else "Volume unmuted.") if (result and result.returncode == 0) else (False, "Could not change mute state.")

    # =========================================
    # HOME SCOPE, TRASH & BILINGUAL FILE SEARCH
    # =========================================

    def _home_root(self) -> Path:
        return self.security.home

    def _trash_paths(self):
        home = self._home_root()
        trash_root = home / ".local" / "share" / "Trash"
        return trash_root / "files", trash_root / "info", home / ".local" / "share" / "voxy" / "trash_index.json"

    def _pdf_cmd_file(self) -> Path:
        return self._home_root() / ".local" / "share" / "voxy" / "pdf_annotator_cmd.json"

    def _resolve_folder_path(self, folder_name, english_phonetic=None, default_to_home=False):
        home = self._home_root()
        if not folder_name or str(folder_name).strip().casefold() in ("default", "افتراضي", "الافتراضي"):
            return home if default_to_home else (self.current_directory or home)
        candidates = self.name_resolver.english_candidates(folder_name, english_phonetic=english_phonetic)
        if not candidates:
            return home
        for cand in candidates:
            if cand.casefold() in ("home", "هوم", "الهوم"):
                return home
            ok, resolved = self.security._inside_home(cand, must_exist=False)
            if ok and resolved is not None and resolved.exists() and not self.security._is_hidden(resolved):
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
        home = self._home_root()
        base = (search_root or home).resolve()
        explicit_hits, blocked_explicit = [], False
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
            if (only_dirs and not resolved.is_dir()) or (only_files and resolved.is_dir()):
                continue
            if resolved not in explicit_hits:
                explicit_hits.append(resolved)
        return explicit_hits, blocked_explicit

    def _fast_search_candidates(self, query_names, search_root=None, max_depth=5, only_dirs=False, only_files=False, exact_only=False):
        home = self._home_root()
        root = (search_root or home).resolve()
        try:
            root.relative_to(home)
        except ValueError:
            return [], []
        clean_queries = [str(q).strip().rstrip("/") for q in query_names if q and str(q).strip()]
        if not clean_queries or not root.exists():
            return [], []
        if not only_files:
            for q in clean_queries:
                if q.casefold() in ("home", "هوم", "الهوم"):
                    return [home], []
        explicit_hits, blocked_explicit = self._resolve_explicit_home_queries(clean_queries, root, only_dirs=only_dirs, only_files=only_files)
        if explicit_hits:
            return explicit_hits, []
        if blocked_explicit and all(self.security._looks_like_path(q) for q in clean_queries):
            return [], []

        exact_matches, fuzzy_matches, seen_paths = [], [], set()
        norm_targets = {normalize_text(Path(q).name) for q in clean_queries}
        compact_targets = {compact_text(Path(q).name) for q in clean_queries}
        sep_targets = {self._sep_agnostic(Path(q).name) for q in clean_queries if self._sep_agnostic(Path(q).name)}

        for current, dirs, files in os.walk(root, followlinks=False):
            rel_parts = Path(current).relative_to(root).parts
            if len(rel_parts) >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
            items_to_check = ([] if only_files else dirs) + ([] if only_dirs else files)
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
                item_sep = self._sep_agnostic(item)
                stem_norm = normalize_text(Path(item).stem)
                stem_compact = compact_text(Path(item).stem)
                stem_sep = self._sep_agnostic(Path(item).stem)
                if (
                    item_norm in norm_targets
                    or (not only_dirs and stem_norm in norm_targets)
                    or item_compact in compact_targets
                    or (not only_dirs and stem_compact in compact_targets)
                    or (item_sep and item_sep in sep_targets)
                    or (not only_dirs and stem_sep and stem_sep in sep_targets)
                ):
                    exact_matches.append(full_path)
                    seen_paths.add(p_str)
                    continue
                if exact_only:
                    continue
                is_similar = False
                for nt in norm_targets:
                    if (len(nt) >= 3 and (nt in item_norm or item_norm in nt)) or difflib.SequenceMatcher(None, nt, item_norm).ratio() >= 0.72 or (not only_dirs and stem_norm and difflib.SequenceMatcher(None, nt, stem_norm).ratio() >= 0.72):
                        is_similar = True
                        break
                if not is_similar and sep_targets:
                    for st_q in sep_targets:
                        if len(st_q) >= 4 and (st_q in item_sep or difflib.SequenceMatcher(None, st_q, item_sep).ratio() >= 0.80):
                            is_similar = True
                            break
                if is_similar:
                    fuzzy_matches.append(full_path)
                    seen_paths.add(p_str)

        exact_matches.sort(key=lambda p: (len(p.parts), str(p)))
        fuzzy_matches.sort(key=lambda p: (len(p.parts), str(p)))
        return exact_matches, fuzzy_matches

    def _apply_script_and_case_filter(self, matches: list[Path], target: str, english_phonetic=None, raw_utterance="") -> list[Path]:
        if len(matches) <= 1:
            return matches
        hints = detect_script_and_case_hints(raw_utterance)
        filtered = list(matches)
        if hints["script"] == "arabic":
            ar_only = [p for p in filtered if contains_arabic(p.name)]
            if ar_only:
                filtered = ar_only
        elif hints["script"] == "english":
            en_only = [p for p in filtered if contains_latin(p.name) and not contains_arabic(p.name)]
            if en_only:
                filtered = en_only
        if hints["case"] == "upper":
            up_only = [p for p in filtered if p.stem.isupper() or any(c.isupper() for c in p.stem)]
            if up_only:
                filtered = up_only
        elif hints["case"] == "lower":
            lo_only = [p for p in filtered if p.stem.islower()]
            if lo_only:
                filtered = lo_only
        if len(filtered) <= 1:
            return filtered
        names_map = {}
        for p in filtered:
            names_map.setdefault(p.name, []).append(p)
        if len(names_map) > 1:
            ranked_info = rank_and_disambiguate_names(list(names_map.keys()), query=target, english_phonetic=english_phonetic, raw_utterance=raw_utterance)
            if ranked_info["best"] and not ranked_info["ambiguous"]:
                return names_map.get(ranked_info["best"], filtered)
        return filtered

    def _search_with_literal_and_symbol_logic(self, target, english_phonetic=None, symbol_variant=None, search_root=None, max_depth=5, only_dirs=False, only_files=False, exact_only=False, raw_utterance=""):
        if self.security._looks_like_path(str(target or "")):
            ok_path, _ = self.security._inside_home(str(target), must_exist=False)
            if not ok_path:
                return []
        all_queries, seen_q = [], set()

        def add_q(q):
            s = str(q or "").strip()
            if s and s.casefold() not in seen_q:
                seen_q.add(s.casefold())
                all_queries.append(s)

        for q in self.name_resolver.english_candidates(target, english_phonetic=english_phonetic, symbol_variant=symbol_variant):
            add_q(q)
        if symbol_variant:
            add_q(symbol_variant)
        for q in self.name_resolver.arabic_fallback_candidates(target, english_phonetic=english_phonetic):
            add_q(q)
        exact_matches, fuzzy_matches = self._fast_search_candidates(all_queries, search_root=search_root, max_depth=max_depth, only_dirs=only_dirs, only_files=only_files, exact_only=exact_only)
        chosen = exact_matches if exact_matches else fuzzy_matches
        return self._apply_script_and_case_filter(chosen, target=str(target or ""), english_phonetic=english_phonetic, raw_utterance=raw_utterance)

    def _scoped_search(self, target, english_phonetic=None, symbol_variant=None, max_depth=5, only_dirs=False, only_files=False, search_root=None, raw_utterance=""):
        home = self._home_root()
        if search_root is not None:
            return self._search_with_literal_and_symbol_logic(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=max_depth, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        raw_t = str(target or "").strip()
        is_explicit_path = self.security._looks_like_path(raw_t)
        active_dir = self.current_directory or home
        if active_dir != home and active_dir.is_dir() and not is_explicit_path:
            for d in (1, 4):
                hits = self._search_with_literal_and_symbol_logic(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=active_dir, max_depth=d, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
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
        return self._search_with_literal_and_symbol_logic(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=home, max_depth=max_depth, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)

    def _open_path_with_xdg(self, path_obj):
        allowed, resolved, msg = self.security.validate_path_inside_home(path_obj, must_exist=True, allow_hidden=False)
        if not allowed:
            return False, msg
        self._remember_files([resolved])
        self._record_focus()
        opener = (which("nautilus") if resolved.is_dir() else None) or which("xdg-open")
        if not opener:
            return False, "xdg-open is not installed."
        try:
            before_ids = {w["window_id"] for w in self.get_live_open_state() if isinstance(w, dict) and "window_id" in w}
            subprocess.Popen([opener, str(resolved)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            if resolved.is_dir():
                self._set_current_directory(resolved, push_history=True)
                self._wait_until_new_window_or_app_opens([resolved.name, "nautilus", "thunar", "dolphin"], before_ids, timeout=3.0)
            else:
                self._wait_until_new_window_or_app_opens([resolved.stem], before_ids, timeout=2.0)
            self._record_focus()
            return True, f"Opened {resolved.name}\nPath: {resolved}"
        except OSError as error:
            return False, str(error)

    def _format_disambiguation_prompt(self, target, candidates, action_verb="أفتح"):
        """Show paths on screen so the user sees each option, but NEVER speak paths."""
        lines = []
        for i, p in enumerate(candidates, 1):
            kind = "Folder" if p.is_dir() else "File"
            lines.append(f"{i}. {p}  [{kind}]")

        msg = f"لقيت {len(candidates)} اختيارات لـ '{target}'، تحبي {action_verb} أنهي واحد؟\n" + "\n".join(lines)
        spoken = f"لقيت {len(candidates)} اختيارات لـ {target}، تحبي {action_verb} أنهي واحد؟"
        return "clarification", msg, spoken

    # =========================================
    # FILE OPERATIONS
    # =========================================

    def open_local_file(self, target, parent_folder=None, english_phonetic=None, symbol_variant=None, mode=None, raw_utterance=""):
        if not target:
            return False, "File or folder name is missing."
        self._sync_pending_candidates([])
        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        t_cf = str(target).strip().casefold()
        if not only_files and t_cf in ("trash", "سلة المهملات", "المحذوفات", "المهملات", "سله المهملات", "recycle bin"):
            return self.list_trash()
        if parent_folder:
            parent_matches = self._scoped_search(target=parent_folder, max_depth=3, only_dirs=True, raw_utterance=raw_utterance)
            if len(parent_matches) == 1 and parent_matches[0].is_dir():
                parent_path = parent_matches[0]
                matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=parent_path, max_depth=2, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
                if len(matches) == 1:
                    return self._open_path_with_xdg(matches[0])
                elif len(matches) > 1:
                    self._sync_pending_candidates(matches[:30], operation="open")
                    return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح")
                else:
                    return False, f"الملف أو الفولدر '{target}' غير موجود داخل '{parent_path.name}'."
        pinned = None if only_files else self._resolve_pinned_folder(target)
        matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        if not matches and pinned is not None:
            matches = [pinned]
        if not matches:
            kind_label = "الفولدر" if only_dirs else ("الملف" if only_files else "الملف أو الفولدر")
            return False, f"{kind_label} '{target}' غير موجود على الجهاز."
        if len(matches) == 1:
            return self._open_path_with_xdg(matches[0])
        self._sync_pending_candidates(matches[:30], operation="open")
        return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح")

    def list_directory(self, target, english_phonetic=None, symbol_variant=None, raw_utterance=""):
        if not target:
            return self._execute_list_on_path(self.current_directory or self._home_root())
        self._sync_pending_candidates([])
        t_cf = str(target).strip().casefold()
        if t_cf in ("trash", "سلة المهملات", "المحذوفات", "المهملات", "سله المهملات", "recycle bin"):
            return self.list_trash()
        matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, only_dirs=True, raw_utterance=raw_utterance)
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
            return True, f"Opened {resolved.name} ({len(items)} items)." if items else f"Opened {resolved.name} (empty folder)."
        except OSError:
            return True, f"Opened {resolved.name}."

    def go_home_folder(self):
        home = self._home_root()
        self._set_current_directory(home, push_history=True)
        return self._open_path_with_xdg(home)

    def go_back(self):
        home = self._home_root()
        active_wins = self.get_live_open_state()
        active_id = self._get_active_window_id()
        active_is_fm = False
        for w in active_wins:
            if isinstance(w, dict) and "window_id" in w:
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
            prev_dir = self.dir_history.pop() if self.dir_history else (self.current_directory.parent if self.current_directory != home else home)
            ok, resolved, _ = self.security.validate_path_inside_home(prev_dir, must_exist=True, allow_hidden=False)
            self.current_directory = resolved if (ok and resolved.is_dir()) else home
            self._sync_current_dir_context()
            if active_is_fm and PYAUTOGUI_AVAILABLE:
                pyautogui.hotkey("alt", "left")
                return True, f"Went back to {self.current_directory.name}."
            return self._open_path_with_xdg(self.current_directory)
        return self.browser_key("Alt+Left")

    def delete_item(self, target, confirm_callback=None, english_phonetic=None, symbol_variant=None, permanent=False, lang="en", mode=None, raw_utterance="", extension=None, parent_folder=None):
        self.delete_batch = None
        self._sync_pending_candidates([])
        ext_filter = _resolve_extension_filter(extension)
        if ext_filter:
            scan_dir = None
            folder_q = parent_folder or target
            if folder_q:
                fm = self._scoped_search(target=folder_q, english_phonetic=english_phonetic, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
                if len(fm) == 1:
                    scan_dir = fm[0]
            if scan_dir is None:
                scan_dir = self._home_root()
            files = self._collect_files_by_extension_in_dir(scan_dir, ext_filter)
            if not files:
                return False, (f"مفيش ملفات بالامتداد المطلوب في {scan_dir.name}." if lang == "ar" else f"No matching files found in {scan_dir.name}.")
            safe_paths = []
            for fp in files:
                ok_d, res_d, _ = self.security.validate_delete_target(fp)
                if ok_d:
                    safe_paths.append(res_d)
            if not safe_paths:
                return False, ("مفيش ملفات قابلة للحذف في المجلد ده." if lang == "ar" else "No deletable matching files found.")
            preview = "\n".join(f"{i}. {p}" for i, p in enumerate(safe_paths[:15], 1))
            if len(safe_paths) > 15:
                preview += f"\n... (+{len(safe_paths) - 15})"
            q = (
                f"متأكدة إنك عايزة تمسحي {len(safe_paths)} ملف من {scan_dir.name}؟\n{preview}"
                if lang == "ar"
                else f"Are you sure you want to delete {len(safe_paths)} matching file(s) from {scan_dir.name}?\n{preview}"
            )
            sp = (
                f"متأكدة إنك عايزة تمسحي {len(safe_paths)} ملف من {scan_dir.name}؟"
                if lang == "ar"
                else f"Are you sure you want to delete {len(safe_paths)} matching file(s) from {scan_dir.name}?"
            )
            return self._request_voice_confirmation(q, {"kind": "delete_many", "paths": [str(p) for p in safe_paths], "permanent": bool(permanent)}, spoken_summary=sp)
        if not target:
            return False, "Target is missing."
        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        if not matches:
            kind_label = "الفولدر" if only_dirs else ("الملف" if only_files else "الملف أو الفولدر")
            return False, f"{kind_label} '{target}' غير موجود على الجهاز."
        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="delete", extra={"confirm_callback": confirm_callback, "permanent": bool(permanent), "lang": lang})
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أمسح")
        return self._execute_delete_on_path(matches[0], confirm_callback, permanent=bool(permanent), lang=lang)

    def _run_delete_batch(self, delete_actions, confirm_callback=None):
        self.delete_batch = {"paths": [], "notes": [], "queue": list(delete_actions)}
        outcome = self._advance_delete_batch(confirm_callback)
        status, message = outcome[0], outcome[1]
        spoken_summary = outcome[2] if len(outcome) >= 3 else None
        if status == "confirmation":
            return {"success": False, "needs_confirmation": True, "needs_clarification": True, "intent": "delete_item", "message": message, "spoken_summary": spoken_summary}
        if status == "clarification":
            return {"success": False, "needs_clarification": True, "intent": "delete_item", "message": message, "spoken_summary": spoken_summary}
        return {"success": bool(status), "intent": "delete_item", "message": message}

    def _advance_delete_batch(self, confirm_callback=None):
        batch = self.delete_batch
        while batch and batch["queue"]:
            data = batch["queue"].pop(0)
            target = data.get("file_name") or data.get("folder_name") or data.get("target")
            only_dirs, only_files = _resolve_item_type_flags(mode=data.get("mode") or data.get("item_type"))
            matches = self._scoped_search(target=target, english_phonetic=data.get("english_phonetic"), symbol_variant=data.get("symbol_variant"), max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=data.get("_raw_utterance") or "")
            if not matches:
                batch["notes"].append(f"'{target}' غير موجود.")
                continue
            if len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="delete", extra={"confirm_callback": confirm_callback})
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
        protected = {home} | {home / name for name in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")}
        parent = resolved_path.parent.resolve()
        if (parent != home and home not in parent.parents) or resolved_path in protected:
            batch["notes"].append(f"{resolved_path.name}: This item cannot be deleted.")
            return
        if resolved_path not in batch["paths"]:
            batch["paths"].append(resolved_path)

    def _finish_delete_batch(self):
        batch, self.delete_batch = self.delete_batch, None
        paths = [p for p in batch["paths"] if not any(o != p and o in p.parents for o in batch["paths"])]
        notes = "\n".join(batch["notes"])
        if not paths:
            return False, notes or "مفيش حاجة تتمسح."
        names_only = "، ".join(p.name for p in paths)
        listing = "\n".join(f"{i}. {p}" for i, p in enumerate(paths, 1))
        question = f"متأكدة إنك عايزة تمسحي {len(paths)} عناصر:\n{listing}"
        if notes:
            question += f"\n(اتخطيت:\n{notes})"
        spoken = f"متأكدة إنك عايزة تمسحي {names_only}؟"
        return self._request_voice_confirmation(question, {"kind": "delete_many", "paths": [str(p) for p in paths], "permanent": False}, spoken_summary=spoken)

    def _execute_delete_on_path(self, path: Path, confirm_callback=None, permanent=False, lang="ar"):
        allowed, resolved_path, sec_msg = self.security.validate_delete_target(path)
        if not allowed:
            return False, sec_msg
        home = self._home_root()
        parent = resolved_path.parent.resolve()
        protected = {home} | {home / name for name in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")}
        if (parent != home and home not in parent.parents) or resolved_path in protected:
            return False, "This item cannot be deleted."

        if permanent:
            question = (
                f"تحذير: الحذف النهائي لا يمكن التراجع عنه.\nمتأكدة إنك عايزة تمسحي نهائياً '{resolved_path.name}'؟\nالمسار: {resolved_path}"
                if lang == "ar"
                else f"Warning: Permanent deletion cannot be undone. Are you sure you want to permanently delete '{resolved_path.name}'?\nPath: {resolved_path}"
            )
            spoken = (
                f"تحذير: الحذف النهائي لا يمكن التراجع عنه. متأكدة إنك عايزة تمسحي نهائياً {resolved_path.name}؟"
                if lang == "ar"
                else f"Warning: Permanent deletion cannot be undone. Are you sure you want to permanently delete {resolved_path.name}?"
            )
            return self._request_voice_confirmation(question, {"kind": "permanent_delete", "path": str(resolved_path)}, spoken_summary=spoken)

        question = (
            f"متأكدة إنك عايزة تمسحي '{resolved_path.name}'؟\nالمسار: {resolved_path}"
            if lang == "ar"
            else f"Are you sure you want to delete '{resolved_path.name}'?\nPath: {resolved_path}"
        )
        spoken = (
            f"متأكدة إنك عايزة تمسحي {resolved_path.name}؟"
            if lang == "ar"
            else f"Are you sure you want to delete {resolved_path.name}?"
        )
        return self._request_voice_confirmation(question, {"kind": "delete", "path": str(resolved_path), "permanent": False}, spoken_summary=spoken)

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
            trash_name = f"{Path(base_name).stem}_{int(time.time())}_{counter}{Path(base_name).suffix}"
            counter += 1
        from urllib.parse import quote
        dest_in_trash = files_dir / trash_name
        deleted_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        info_path = info_dir / f"{trash_name}.trashinfo"
        info_content = f"[Trash Info]\nPath={quote(str(resolved_path), safe='/')}\nDeletionDate={deleted_at}\n"
        shutil.move(str(resolved_path), str(dest_in_trash))
        info_path.write_text(info_content, encoding="utf-8")
        entry = {
            "trash_name": trash_name, "original_name": resolved_path.name,
            "original_path": str(resolved_path), "trash_file": str(dest_in_trash),
            "info_file": str(info_path), "deleted_at": deleted_at, "is_dir": dest_in_trash.is_dir(),
        }
        entries = self._load_trash_index()
        entries.append(entry)
        self._save_trash_index(entries)
        self._push_undo({"kind": "restore_trash", "entry": entry})
        return True, f"Moved '{resolved_path.name}' to Trash.\nPath: {resolved_path}"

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
            return True, f"Permanently deleted '{resolved_path.name}'.\nPath: {resolved_path}"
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
                orig_path, deleted_at = "", ""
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
                            "trash_name": item.name, "original_name": Path(orig_path).name or item.name,
                            "original_path": orig_path, "trash_file": str(item),
                            "info_file": str(info_p) if info_p.exists() else "", "deleted_at": deleted_at, "is_dir": item.is_dir(),
                        }
        return [e for e in by_name.values() if Path(e["trash_file"]).exists()]

    def _open_trash_directly(self):
        files_dir, _, _ = self._trash_paths()
        files_dir.mkdir(parents=True, exist_ok=True)
        self._record_focus()
        try:
            if which("nautilus"):
                subprocess.Popen(["nautilus", "trash:///"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            elif which("gio"):
                subprocess.Popen(["gio", "open", "trash:///"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            elif which("xdg-open"):
                subprocess.Popen(["xdg-open", str(files_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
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
        return self._request_voice_confirmation(f"تحذير: إفراغ سلة المهملات هيحذف {len(entries)} عناصر نهائياً.\nمتأكدة؟", {"kind": "empty_trash"})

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
        queries = []
        for q in self.name_resolver.english_candidates(target, english_phonetic=english_phonetic, symbol_variant=symbol_variant):
            if q not in queries:
                queries.append(q)
        for q in self.name_resolver.arabic_fallback_candidates(target, english_phonetic=english_phonetic):
            if q not in queries:
                queries.append(q)
        q_norms = {normalize_text(Path(q).name) for q in queries if q}
        q_compacts = {compact_text(Path(q).name) for q in queries if q}
        exact, fuzzy = [], []
        for e in entries:
            name = e.get("original_name") or Path(e["trash_file"]).name
            n_norm, n_comp, s_norm = normalize_text(name), compact_text(name), normalize_text(Path(name).stem)
            if n_norm in q_norms or s_norm in q_norms or n_comp in q_compacts:
                exact.append(e)
            elif any((len(qn) >= 3 and (qn in n_norm or n_norm in qn)) or difflib.SequenceMatcher(None, qn, n_norm).ratio() >= 0.72 for qn in q_norms):
                fuzzy.append(e)
        matched = exact or fuzzy
        if not matched:
            return False, f"العنصر '{target}' غير موجود في سلة المهملات."
        if len(matched) > 1:
            trash_map = {str(Path(e["trash_file"]).resolve()): e for e in matched[:30]}
            self._sync_pending_candidates([Path(e["trash_file"]).resolve() for e in matched[:30]], operation="restore", extra={"trash_map": trash_map, "destination_path": destination_path})
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أسترجع")
        return self._execute_restore_entry(matched[0], destination_path=destination_path)

    def _execute_restore_entry(self, entry: dict, destination_path=None):
        if destination_path:
            dst_folder = self._resolve_folder_path(destination_path)
            if dst_folder is None:
                return False, "Restore destination must be inside your Home folder."
            dst = (dst_folder / entry["original_name"]) if (dst_folder.exists() and dst_folder.is_dir()) else dst_folder
        else:
            dst = Path(entry["original_path"])
        ok, resolved_dst, msg = self.security.validate_path_inside_home(dst, must_exist=False, allow_hidden=False)
        if not ok:
            return False, msg
        if resolved_dst.exists() or resolved_dst.is_symlink():
            return self._request_voice_confirmation(f"العنصر '{resolved_dst.name}' موجود بالفعل. هل تريدين استبداله؟", {"kind": "overwrite_restore", "entry": entry, "dst": str(resolved_dst)})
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
                    return False, f"'{final_dst.name}' already exists."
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
            return True, f"Restored {entry['original_name']}."
        except OSError as error:
            return False, str(error)

    def _collect_files_by_extension_in_dir(self, folder: Path, allowed_exts: set[str]) -> list[Path]:
        collected, home = [], self._home_root()
        for current, dirs, files in os.walk(folder, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS)
            for fname in sorted(files):
                if fname.startswith("."):
                    continue
                fp = (Path(current) / fname).resolve()
                try:
                    fp.relative_to(home)
                except ValueError:
                    continue
                if not self.security._is_hidden(fp) and fp.is_file() and fp.suffix.lower() in allowed_exts:
                    collected.append(fp)
        return collected

    def _batch_move_files(self, files: list[Path], destination_path: str, lang="en"):
        dst_matches = self._search_with_literal_and_symbol_logic(target=destination_path, max_depth=5, only_dirs=True, exact_only=True)
        if dst_matches:
            dst_dir = dst_matches[0].resolve()
        else:
            pinned = self._resolve_pinned_folder(destination_path)
            if pinned is not None:
                dst_dir = pinned
            else:
                dst_cand = self._resolve_folder_path(destination_path, default_to_home=True)
                if dst_cand is None:
                    return False, "Destination must be inside your Home folder."
                ok_d, resolved_d, d_msg = self.security.validate_path_inside_home(dst_cand, must_exist=False, allow_hidden=False)
                if not ok_d:
                    return False, d_msg
                resolved_d.mkdir(parents=True, exist_ok=True)
                dst_dir = resolved_d

        moved, skipped, moves_undo = 0, 0, []
        for src_f in files:
            if self.cancel_event.is_set():
                if moves_undo:
                    self._push_undo({"kind": "organize", "moves": moves_undo})
                return False, f"Move cancelled ({moved} moved)."
            try:
                if src_f.resolve().parent == dst_dir or dst_dir in src_f.resolve().parents:
                    continue
            except OSError:
                pass
            ok, src_res, dst_res, _ = self.security.validate_move_target(src_f, dst_dir)
            if not ok:
                skipped += 1
                continue
            target_file = self._unique_dest_path(dst_res / src_res.name)
            try:
                shutil.move(str(src_res), str(target_file))
                moves_undo.append((str(src_res), str(target_file)))
                moved += 1
            except OSError:
                skipped += 1
        if moves_undo:
            self._push_undo({"kind": "organize", "moves": moves_undo})
        if moved == 0:
            return False, ("لم يتم نقل أي ملفات مطابقة." if lang == "ar" else f"Could not move matching files to {dst_dir.name}.")
        return True, (f"تم نقل {moved} ملف إلى {dst_dir.name}.\nالمسار: {dst_dir}" if lang == "ar" else f"Moved {moved} file(s) to {dst_dir.name}.\nPath: {dst_dir}")

    def _batch_copy_files(self, files: list[Path], destination_path: str, lang="ar"):
        dst_matches = self._search_with_literal_and_symbol_logic(target=destination_path, max_depth=5, only_dirs=True, exact_only=True)
        if dst_matches:
            dst_dir = dst_matches[0].resolve()
        else:
            pinned = self._resolve_pinned_folder(destination_path)
            if pinned is not None:
                dst_dir = pinned
            else:
                dst_cand = self._resolve_folder_path(destination_path, default_to_home=True)
                if dst_cand is None:
                    return False, "Destination must be inside your Home folder."
                ok_d, resolved_d, d_msg = self.security.validate_path_inside_home(dst_cand, must_exist=False, allow_hidden=False)
                if not ok_d:
                    return False, d_msg
                resolved_d.mkdir(parents=True, exist_ok=True)
                dst_dir = resolved_d

        copied, denied_files, other_failed = 0, 0, 0
        for src_f in files:
            if self.cancel_event.is_set():
                return False, f"Copy cancelled ({copied} copied)."
            try:
                if src_f.resolve().parent == dst_dir or dst_dir in src_f.resolve().parents:
                    continue
            except OSError:
                pass
            target_file = self._unique_dest_path(dst_dir / src_f.name)
            ok, src_res, dst_res, _ = self.security.validate_copy_target(src_f, target_file, overwrite=False, target_is_final=True)
            if not ok:
                other_failed += 1
                continue
            try:
                shutil.copy2(str(src_res), str(dst_res))
                copied += 1
            except PermissionError:
                denied_files += 1
            except OSError:
                other_failed += 1

        if denied_files or other_failed:
            if lang == "ar":
                parts = [f"تم نسخ {copied} ملف"]
                if denied_files:
                    parts.append(f"{denied_files} ملف Permission denied")
                if other_failed:
                    parts.append(f"{other_failed} ملف تعذر نسخه")
                msg = "، و".join(parts) + "."
            else:
                parts = [f"Copied {copied} file(s)"]
                if denied_files:
                    parts.append(f"{denied_files} file(s) permission denied")
                if other_failed:
                    parts.append(f"{other_failed} failed")
                msg = ", ".join(parts) + "."
            return copied > 0, msg, msg
        if copied == 0:
            return False, ("لم يتم العثور على ملفات مطابقة للنسخ." if lang == "ar" else f"No matching files found to copy to {dst_dir.name}.")
        return True, (f"تم نسخ {copied} ملف إلى {dst_dir.name}.\nالمسار: {dst_dir}" if lang == "ar" else f"Copied {copied} file(s) to {dst_dir.name}.\nPath: {dst_dir}")

    def move_item(self, source_path, destination_path, english_phonetic=None, symbol_variant=None, parent_folder=None, extension=None, mode=None, lang="en", raw_utterance=""):
        if not destination_path:
            return False, "Destination path is missing."
        self._sync_pending_candidates([])
        ext_filter = _resolve_extension_filter(extension)
        if not ext_filter and source_path:
            m_ext = re.fullmatch(r"\*\s*\.([A-Za-z0-9.]{1,15})|\.([A-Za-z0-9]{1,10})", str(source_path).strip())
            if m_ext:
                ext_filter = _resolve_extension_filter(m_ext.group(1) or m_ext.group(2))
                source_path = None
        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        if ext_filter:
            src_folder = None
            if parent_folder:
                pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
                if len(pm) == 1:
                    src_folder = pm[0]
            elif source_path:
                sm = self._scoped_search(target=source_path, english_phonetic=english_phonetic, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
                if len(sm) == 1:
                    src_folder = sm[0]
            if src_folder is None:
                raw_cf = normalize_text(raw_utterance or "")
                if self.current_directory and any(k in raw_cf for k in ("هنا", "الفولدر ده", "الفولدر الحالي", "المجلد الحالي", "current folder", "this folder", "here")):
                    src_folder = self.current_directory
                else:
                    src_folder = self._home_root()
            files = self._collect_files_by_extension_in_dir(src_folder, ext_filter)
            if not files:
                return False, (f"مفيش ملفات مطابقة في {src_folder.name}." if lang == "ar" else f"No matching files found in {src_folder.name}.")
            return self._batch_move_files(files, destination_path, lang=lang)

        if (
            str(source_path or "").strip().lower() in ("duplicates", "duplicates_content", "duplicates_name", "identical")
            or str(mode or "").strip().lower() == "content"
        ):
            cmp_mode = "name" if str(source_path or "").strip().lower() == "duplicates_name" else "content"
            dup_files = self._collect_duplicate_files_for_copy(mode=cmp_mode)
            if not dup_files:
                return False, ("مفيش ملفات متطابقة للنسخ." if lang == "ar" else "No duplicate files found to copy.")
            return self._batch_copy_files(dup_files, destination_path, lang=lang)
        if not source_path:
            return False, "Source or destination path is missing."
        search_root = None
        if parent_folder:
            p_matches = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
            if len(p_matches) == 1:
                search_root = p_matches[0]
        src_matches = self._scoped_search(target=source_path, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        if not src_matches:
            return False, f"العنصر '{source_path}' غير موجود على الجهاز."
        if len(src_matches) > 1:
            self._sync_pending_candidates(src_matches[:30], operation="move", extra={"destination_path": destination_path})
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أنقل")
        return self._execute_move_on_path(src_matches[0], destination_path)

    def _execute_move_on_path(self, source_resolved: Path, destination_path: str):
        dst_matches = self._search_with_literal_and_symbol_logic(target=destination_path, max_depth=5, only_dirs=True)
        if not dst_matches:
            pinned = self._resolve_pinned_folder(destination_path)
            if pinned is not None:
                dst_matches = [pinned]
        if not dst_matches:
            return False, f"الفولدر الوجهة '{destination_path}' غير موجود على الجهاز."
        if len(dst_matches) > 1:
            self._sync_pending_candidates(dst_matches[:30], operation="move_dst", extra={"source_path": str(source_resolved)})
            return self._format_disambiguation_prompt(destination_path, self.last_search_candidates, "أنقل جوه")
        destination_resolved = dst_matches[0].resolve()
        ok, src, dst, sec_msg = self.security.validate_move_target(source_resolved, destination_resolved)
        if not ok:
            return False, sec_msg
        new_path = dst / src.name
        if new_path.exists() or new_path.is_symlink():
            return self._request_voice_confirmation(f"العنصر '{new_path.name}' موجود بالفعل في الوجهة. هل تريدين استبداله؟", {"kind": "overwrite_move", "src": str(src), "dst": str(dst)})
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
            return True, f"Moved {src_res.name} to {dst_res.name}.\nPath: {new_path}"
        except OSError as error:
            return False, str(error)

    def copy_item(self, source_path, destination_path, english_phonetic=None, symbol_variant=None, parent_folder=None, extension=None, mode=None, lang="ar", raw_utterance=""):
        if not destination_path:
            return False, "Destination path is missing."
        self._sync_pending_candidates([])
        ext_filter = _resolve_extension_filter(extension)
        if not ext_filter and source_path:
            m_ext = re.fullmatch(r"\*\s*\.([A-Za-z0-9.]{1,15})|\.([A-Za-z0-9]{1,10})", str(source_path).strip())
            if m_ext:
                ext_filter = _resolve_extension_filter(m_ext.group(1) or m_ext.group(2))
                source_path = None
        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        if ext_filter:
            src_folder = None
            if parent_folder:
                pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
                if len(pm) == 1:
                    src_folder = pm[0]
            elif source_path:
                sm = self._scoped_search(target=source_path, english_phonetic=english_phonetic, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
                if len(sm) == 1:
                    src_folder = sm[0]
            if src_folder is None:
                raw_cf = normalize_text(raw_utterance or "")
                if self.current_directory and any(k in raw_cf for k in ("هنا", "الفولدر ده", "الفولدر الحالي", "المجلد الحالي", "current folder", "this folder", "here")):
                    src_folder = self.current_directory
                else:
                    src_folder = self._home_root()
            files = self._collect_files_by_extension_in_dir(src_folder, ext_filter)
            if not files:
                return False, (f"مفيش ملفات مطابقة في {src_folder.name}." if lang == "ar" else f"No matching files found in {src_folder.name}.")
            return self._batch_copy_files(files, destination_path, lang=lang)

        if not source_path:
            return False, "Source or destination path is missing."
        search_root = None
        if parent_folder:
            p_matches = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
            if len(p_matches) == 1:
                search_root = p_matches[0]
        src_matches = self._scoped_search(target=source_path, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        if not src_matches:
            return False, f"العنصر '{source_path}' غير موجود على الجهاز."
        if len(src_matches) > 1:
            self._sync_pending_candidates(src_matches[:30], operation="copy", extra={"destination_path": destination_path, "lang": lang})
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أنسخ")
        return self._execute_copy_on_path(src_matches[0], destination_path, lang=lang)

    def _execute_copy_on_path(self, source_resolved: Path, destination_path: str, lang="ar"):
        dst_matches = self._search_with_literal_and_symbol_logic(target=destination_path, max_depth=5, only_dirs=True, exact_only=True)
        if len(dst_matches) > 1:
            self._sync_pending_candidates(dst_matches[:30], operation="copy_dst", extra={"source_path": str(source_resolved), "lang": lang})
            return self._format_disambiguation_prompt(destination_path, self.last_search_candidates, "أنسخ جوه")
        if dst_matches:
            dest_candidate = dst_matches[0]
        else:
            pinned = self._resolve_pinned_folder(destination_path)
            if pinned is not None:
                dest_candidate = pinned
            else:
                dest_candidate = self._resolve_folder_path(destination_path, default_to_home=True)
                if dest_candidate is None:
                    return False, "Destination must be inside your Home folder."
                ok_new_dir, resolved_new_dir, dir_msg = self.security.validate_path_inside_home(dest_candidate, must_exist=False, allow_hidden=False)
                if not ok_new_dir:
                    return False, dir_msg
                resolved_new_dir.mkdir(parents=True, exist_ok=True)
                dest_candidate = resolved_new_dir
        ok, src, dst_final, sec_msg = self.security.validate_copy_target(source_resolved, dest_candidate, overwrite=False)
        if not ok:
            if dst_final is not None and (dst_final.exists() or dst_final.is_symlink()):
                return self._request_voice_confirmation(f"العنصر '{dst_final.name}' موجود بالفعل. هل تريدين استبداله؟", {"kind": "overwrite_copy", "src": str(src), "dst": str(dst_final)})
            return False, sec_msg
        return self._perform_copy(src, dst_final, overwrite=False, lang=lang)

    def _perform_copy(self, source_path: Path, dest_path: Path, overwrite=False, lang="ar"):
        ok, src, dst_final, sec_msg = self.security.validate_copy_target(source_path, dest_path, overwrite=overwrite, target_is_final=True)
        if not ok:
            return False, sec_msg

        copied_count = 0
        denied_files = 0
        denied_dirs = 0
        other_errors = 0

        try:
            dst_final.parent.mkdir(parents=True, exist_ok=True)
            if src.is_file():
                if dst_final.is_symlink() and overwrite:
                    dst_final.unlink()
                shutil.copy2(str(src), str(dst_final))
                copied_count = 1
            else:
                if dst_final.exists() and overwrite:
                    shutil.rmtree(dst_final)
                dst_final.mkdir(parents=True, exist_ok=True)
                for current, dirs, files in os.walk(src, followlinks=False):
                    dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
                    if self.cancel_event.is_set():
                        return False, f"Copy cancelled ({copied_count} items copied)."
                    rel = Path(current).relative_to(src)
                    target_dir = dst_final / rel
                    try:
                        target_dir.mkdir(parents=True, exist_ok=True)
                    except PermissionError:
                        denied_dirs += 1
                        dirs[:] = []
                        continue
                    except OSError:
                        other_errors += 1
                        dirs[:] = []
                        continue

                    for fname in files:
                        if fname.startswith("."):
                            continue
                        if self.cancel_event.is_set():
                            return False, f"Copy cancelled ({copied_count} items copied)."
                        src_f = Path(current) / fname
                        dst_f = target_dir / fname
                        try:
                            shutil.copy2(str(src_f), str(dst_f))
                            copied_count += 1
                        except PermissionError:
                            denied_files += 1
                        except OSError:
                            other_errors += 1

            if not overwrite:
                self._push_undo({"kind": "delete_created", "path": str(dst_final)})

            if denied_files or denied_dirs or other_errors:
                if lang == "ar":
                    parts = [f"تم نسخ {copied_count} عنصر"]
                    if denied_files:
                        parts.append(f"{denied_files} ملف Permission denied")
                    if denied_dirs:
                        parts.append(f"{denied_dirs} فولدر Permission denied")
                    if other_errors:
                        parts.append(f"{other_errors} عنصر تعذر نسخه")
                    msg = "، و".join(parts) + "."
                else:
                    parts = [f"Copied {copied_count} item(s)"]
                    if denied_files:
                        parts.append(f"{denied_files} file(s) permission denied")
                    if denied_dirs:
                        parts.append(f"{denied_dirs} folder(s) permission denied")
                    if other_errors:
                        parts.append(f"{other_errors} failed")
                    msg = ", ".join(parts) + "."
                return copied_count > 0, msg, msg

            return True, f"Copied {src.name} to {dst_final.parent.name}.\nPath: {dst_final}"
        except PermissionError:
            msg = "1 ملف Permission denied." if lang == "ar" else "Permission denied."
            return False, msg, msg
        except OSError as error:
            return False, str(error)

    def rename_item(self, source_path, new_name, english_phonetic=None, symbol_variant=None, mode=None, raw_utterance=""):
        if not source_path or not new_name:
            return False, "Current name or new name is missing."
        self._sync_pending_candidates([])
        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        matches = self._scoped_search(target=source_path, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        if not matches:
            return False, f"العنصر '{source_path}' غير موجود على الجهاز."
        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="rename", extra={"new_name": new_name})
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أغير اسم")
        return self._execute_rename_on_path(matches[0], new_name)

    def _execute_rename_on_path(self, source_resolved: Path, new_name: str):
        ok, src, sec_msg = self.security.validate_path_inside_home(source_resolved, must_exist=True, allow_hidden=False)
        if not ok:
            return False, sec_msg
        if self.security._is_protected(src):
            return False, "This folder is protected and cannot be renamed."
        clean_new_name = Path(str(new_name).strip()).name
        if not clean_new_name or clean_new_name.startswith("."):
            return False, "Invalid new name."
        if src.is_file() and src.suffix and not Path(clean_new_name).suffix:
            clean_new_name = clean_new_name + src.suffix
        ext_err = self.security._check_extension(clean_new_name, "new name")
        if ext_err:
            return False, ext_err
        try:
            target_path = src.parent / clean_new_name
            if target_path.exists() or target_path.is_symlink():
                return False, f"يوجد بالفعل عنصر باسم '{clean_new_name}'."
            src.rename(target_path)
            self._push_undo({"kind": "rename", "old": str(src), "new": str(target_path)})
            if self.current_directory == src:
                self._set_current_directory(target_path, push_history=False)
            return True, f"Renamed '{src.name}' to '{target_path.name}'.\nPath: {target_path}"
        except OSError as error:
            return False, str(error)

    def get_metadata(self, target, parent_folder=None, english_phonetic=None, symbol_variant=None, mode=None, raw_utterance=""):
        if not target:
            if self.last_discussed_files:
                return self._execute_metadata_on_path(self.last_discussed_files[0])
            return False, "Target is missing."
        self._sync_pending_candidates([])
        only_dirs, only_files = _resolve_item_type_flags(mode=mode)
        search_root = None
        if parent_folder:
            p_matches = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True, raw_utterance=raw_utterance)
            if len(p_matches) == 1:
                search_root = p_matches[0]
        matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=5, only_dirs=only_dirs, only_files=only_files, raw_utterance=raw_utterance)
        if not matches:
            return False, f"الملف أو الفولدر '{target}' غير موجود على الجهاز."
        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="metadata")
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أعرض معلومات")
        return self._execute_metadata_on_path(matches[0])

    def _execute_metadata_on_path(self, path: Path):
        ok, resolved, sec_msg = self.security.validate_path_inside_home(path, must_exist=True, allow_hidden=False)
        if not ok:
            return False, sec_msg
        self._remember_files([resolved])
        try:
            st = resolved.stat()
            kind = "Folder" if resolved.is_dir() else "File"
            modified = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            size_bytes = st.st_size
            lines = [f"Name     : {resolved.name}", f"Type     : {kind}", f"Size     : {_format_bytes(size_bytes)}", f"Modified : {modified}"]
            spoken_extra = ""
            if resolved.is_dir():
                children = list(resolved.iterdir())
                lines.append(f"Items    : {len(children)}")
                spoken_extra = f"، وفيه {len(children)} عنصر"
            elif resolved.suffix.lower() in self.SAFE_TEXT_EXTS and size_bytes <= 1024 * 1024:
                txt = resolved.read_text(encoding="utf-8", errors="ignore")
                n_lines, n_words = len(txt.splitlines()), len(txt.split())
                lines.append(f"Lines    : {n_lines} | Words: {n_words}")
                spoken_extra = f"، {n_lines} سطر و {n_words} كلمة"
            spoken = f"{resolved.name}: الحجم {_format_bytes(size_bytes)}{spoken_extra}، وآخر تعديل {modified}."
            return True, "\n".join(lines), spoken
        except OSError as error:
            return False, str(error)

    def edit_text_file(self, target, content=None, action="append", english_phonetic=None, symbol_variant=None):
        if not target:
            return False, "Text file name is missing."
        raw_suffix = Path(str(target).strip()).suffix.lower()
        if raw_suffix and raw_suffix not in self.SAFE_TEXT_EXTS:
            return False, "Text editing is restricted to safe text files (.txt, .md, .csv, .log) only."
        self._sync_pending_candidates([])
        matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, only_files=True)
        txt_matches = [m for m in matches if m.suffix.lower() in self.SAFE_TEXT_EXTS]
        if not txt_matches:
            return False, f"الملف النصي '{target}' غير موجود داخل Home."
        if len(txt_matches) > 1:
            self._sync_pending_candidates(txt_matches[:30], operation="edit_txt", extra={"content": content or "", "action": action or "append"})
            return self._format_disambiguation_prompt(target, self.last_search_candidates, "أعدل")
        return self._execute_edit_text_on_path(txt_matches[0], content=content, mode=action)

    def _execute_edit_text_on_path(self, path: Path, content=None, mode="append"):
        ok, resolved, sec_msg = self.security.validate_text_edit_target(path)
        if not ok:
            return False, sec_msg
        text = str(content or "")
        edit_mode = str(mode or "append").lower()
        if edit_mode in ("clear", "empty", "erase", "مسح", "تفريغ"):
            return self._request_voice_confirmation(f"هل تريدين مسح كل محتوى {resolved.name}؟", {"kind": "clear_edit", "path": str(resolved), "content": ""})
        if edit_mode in ("replace", "write", "overwrite"):
            return self._request_voice_confirmation(f"هل تريدين استبدال محتوى {resolved.name}؟", {"kind": "overwrite_edit", "path": str(resolved), "content": text})
        return self._perform_text_edit(resolved, text, mode="append" if edit_mode not in ("prepend",) else edit_mode)

    def _perform_text_edit(self, path: Path, text: str, mode="append"):
        ok, resolved, sec_msg = self.security.validate_text_edit_target(path)
        if not ok:
            return False, sec_msg
        try:
            existing = resolved.read_text(encoding="utf-8")
            if mode in ("replace", "write", "overwrite", "clear"):
                updated = text
            elif mode == "prepend":
                updated = text + ("\n" if (text and existing and not text.endswith("\n")) else "") + existing
            else:
                updated = existing + ("\n" if (existing and not existing.endswith("\n") and text) else "") + text
            resolved.write_text(updated, encoding="utf-8")
            self._push_undo({"kind": "edit_txt", "path": str(resolved), "prev": existing})
            return True, f"Updated {resolved.name}."
        except OSError as error:
            return False, str(error)

    def compare_text_files(self, first_target, second_target, english_phonetic=None):
        if not first_target or not second_target:
            return False, "Two text file names are required to compare."
        m1 = [m for m in self._scoped_search(first_target, english_phonetic=english_phonetic, max_depth=5, only_files=True) if m.suffix.lower() in self.SAFE_TEXT_EXTS]
        m2 = [m for m in self._scoped_search(second_target, english_phonetic=english_phonetic, max_depth=5, only_files=True) if m.suffix.lower() in self.SAFE_TEXT_EXTS]
        if not m1 or not m2:
            return False, "One or both text files were not found inside Home."
        ok1, p1, msg1 = self.security.validate_text_edit_target(m1[0])
        ok2, p2, msg2 = self.security.validate_text_edit_target(m2[0])
        if not ok1:
            return False, msg1
        if not ok2:
            return False, msg2
        try:
            t1, t2 = p1.read_text(encoding="utf-8", errors="ignore"), p2.read_text(encoding="utf-8", errors="ignore")
            l1, l2 = t1.splitlines(), t2.splitlines()
            s1, s2 = set(l1), set(l2)
            summary = f"Comparison: {p1.name} ({len(l1)} lines) vs {p2.name} ({len(l2)} lines). Common lines: {len(s1 & s2)}."
            return True, summary, summary
        except OSError as err:
            return False, str(err)

    def merge_text_files(self, first_target, second_target, output_name=None, english_phonetic=None):
        if not first_target or not second_target:
            return False, "Two text file names are required to merge."
        m1 = [m for m in self._scoped_search(first_target, english_phonetic=english_phonetic, max_depth=5, only_files=True) if m.suffix.lower() in self.SAFE_TEXT_EXTS]
        m2 = [m for m in self._scoped_search(second_target, english_phonetic=english_phonetic, max_depth=5, only_files=True) if m.suffix.lower() in self.SAFE_TEXT_EXTS]
        if not m1 or not m2:
            return False, "One or both text files were not found inside Home."
        ok1, p1, msg1 = self.security.validate_text_edit_target(m1[0])
        ok2, p2, msg2 = self.security.validate_text_edit_target(m2[0])
        if not ok1:
            return False, msg1
        if not ok2:
            return False, msg2
        base_name = Path(str(output_name).strip()).name if output_name else f"{p1.stem}_{p2.stem}_merged.txt"
        if not Path(base_name).suffix:
            base_name += ".txt"
        dest = self._unique_dest_path(p1.parent / base_name)
        ok_w, resolved_dst, w_msg = self.security.validate_write_target(dest, overwrite=False)
        if not ok_w:
            return False, w_msg
        try:
            c1, c2 = p1.read_text(encoding="utf-8", errors="ignore"), p2.read_text(encoding="utf-8", errors="ignore")
            resolved_dst.write_text(c1 + ("\n" if (c1 and not c1.endswith("\n")) else "") + c2, encoding="utf-8")
            self._push_undo({"kind": "delete_created", "path": str(resolved_dst)})
            return True, f"Merged {p1.name} and {p2.name} into {resolved_dst.name}."
        except OSError as err:
            return False, str(err)

    def _unique_dest_path(self, dest: Path) -> Path:
        if not dest.exists() and not dest.is_symlink():
            return dest
        counter = 1
        while True:
            cand = dest.with_name(f"{dest.stem}_{counter}{dest.suffix}")
            if not cand.exists() and not cand.is_symlink():
                return cand
            counter += 1

    def _send_pdf_command(self, action, color=None, mode=None, output_path=None):
        payload = {"action": action}
        if color:
            payload["color"] = normalize_pen_color(color)
        if mode:
            payload["mode"] = mode
        if output_path:
            payload["output_path"] = str(output_path)
        write_annotator_command(self._pdf_cmd_file(), payload)
        return True, "PDF annotator updated."

    def annotate_pdf(self, target=None, action="open", color=None, mode=None, destination_path=None, english_phonetic=None, symbol_variant=None):
        act = str(action or "open").lower()
        norm_color = normalize_pen_color(color) if color else None
        if target:
            matches = self._scoped_search(target=target, english_phonetic=english_phonetic, symbol_variant=symbol_variant, max_depth=5, only_files=True)
            pdf_matches = [m for m in matches if m.suffix.lower() == ".pdf"]
            if not pdf_matches:
                return False, f"ملف PDF '{target}' غير موجود داخل Home."
            if len(pdf_matches) > 1:
                self._sync_pending_candidates(pdf_matches[:30], operation="annotate_pdf", extra={"action": act, "color": norm_color or "red", "mode": mode or "pen"})
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفتح للكتابة بالقلم")
            return self._execute_annotate_pdf_on_path(pdf_matches[0], action=act, color=norm_color, mode=mode, destination_path=destination_path)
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
        if action in ("set_color", "set_tool", "undo", "clear", "save", "close") and (self.pdf_annotator_proc is not None and self.pdf_annotator_proc.poll() is None):
            return self._send_pdf_command(action, color=use_color if color else None, mode=mode)
        annotator_script = Path(__file__).resolve().parent / "pdf_annotator.py"
        if not annotator_script.is_file():
            return False, "PDF annotator module is missing."
        try:
            self.pdf_annotator_proc = subprocess.Popen([sys.executable, str(annotator_script), str(resolved), use_color, use_mode, str(self._pdf_cmd_file())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True, f"Opened PDF annotator for {resolved.name}."
        except OSError as error:
            return False, f"Could not launch PDF annotator: {error}"

    def _write_file_confirmed(self, file_path: Path, content: str, overwrite=False):
        ok, resolved, msg = self.security.validate_write_target(file_path, overwrite=overwrite)
        if not ok:
            return False, msg
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(str(content or ""), encoding="utf-8")
        return True, f"Created file: {resolved.name}\nPath: {resolved}"

    def create_structure(self, folder_name=None, file_name=None, content="", target=None, english_phonetic=None, mode=None, parent_folder=None):
        if str(mode or "").strip().lower() in ("file", "ملف", "فايل") and not file_name:
            cand_file = target or folder_name
            if cand_file:
                file_name = str(cand_file).strip()
                folder_name = None
                target = parent_folder
        home = self._home_root()
        try:
            base_folder = self._resolve_folder_path(target, english_phonetic=english_phonetic, default_to_home=True) if (target and str(target).strip().casefold() not in ("default", "افتراضي", "الافتراضي")) else home
            if base_folder is None:
                return False, "Target folder must be inside your Home directory."
            base_folder = base_folder.resolve()
            if home not in (base_folder, *base_folder.parents):
                return False, "Target folder must be inside home directory."
            folder = (base_folder / folder_name if folder_name else base_folder).resolve()
            if base_folder not in (folder, *folder.parents) or self.security._is_hidden(folder):
                return False, "Invalid or hidden folder path."
            if file_name:
                file_path = (folder / file_name).resolve()
                ok, resolved, sec_msg = self.security.validate_write_target(file_path, overwrite=False)
                if not ok:
                    if file_path.exists() or file_path.is_symlink():
                        ok_ov, resolved_ov, ov_msg = self.security.validate_write_target(file_path, overwrite=True)
                        if not ok_ov:
                            return False, ov_msg
                        folder.mkdir(parents=True, exist_ok=True)
                        return self._request_voice_confirmation(f"الملف '{resolved_ov.name}' موجود بالفعل. هل تريدين استبدال محتواه؟", {"kind": "overwrite_create", "path": str(resolved_ov), "content": str(content or "")})
                    return False, sec_msg
                folder.mkdir(parents=True, exist_ok=True)
                resolved.write_text(str(content or ""), encoding="utf-8")
                self._remember_files([resolved])
                self._push_undo({"kind": "delete_created", "path": str(resolved)})
                return True, f"Created file: {resolved.name}\nPath: {resolved}"
            existed = folder.exists()
            folder.mkdir(parents=True, exist_ok=True)
            if not existed:
                self._push_undo({"kind": "delete_created", "path": str(folder)})
            return True, f"Created folder: {folder.name}\nPath: {folder}"
        except OSError as error:
            return False, str(error)

    # =========================================
    # DISAMBIGUATION & SEARCH RESULT SELECTION
    # =========================================

    def _parse_selection_number(self, selection):
        if selection is None:
            return None
        if isinstance(selection, int):
            return selection if (selection >= 1 or selection == -1) else None
        raw = str(selection).strip()
        if raw == "-1":
            return -1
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
            if self.delete_batch is not None:
                self._batch_add_path(chosen_path)
                return self._advance_delete_batch(cb)
            return self._execute_delete_on_path(chosen_path, cb, permanent=bool(extra.get("permanent", False)), lang=extra.get("lang", "ar"))
        elif op == "move":
            return self._execute_move_on_path(chosen_path, extra.get("destination_path", ""))
        elif op == "move_dst":
            return self._perform_move(Path(extra["source_path"]), chosen_path, overwrite=False)
        elif op == "copy":
            return self._execute_copy_on_path(chosen_path, extra.get("destination_path", ""), lang=extra.get("lang", "ar"))
        elif op == "copy_dst":
            return self._perform_copy(Path(extra["source_path"]), chosen_path / Path(extra["source_path"]).name, overwrite=False, lang=extra.get("lang", "ar"))
        elif op == "rename":
            return self._execute_rename_on_path(chosen_path, extra.get("new_name", ""))
        elif op == "metadata":
            return self._execute_metadata_on_path(chosen_path)
        elif op == "summarize":
            return self.summarize_file(str(chosen_path))
        elif op == "edit_txt":
            return self._execute_edit_text_on_path(chosen_path, content=extra.get("content", ""), mode=extra.get("action", "append"))
        elif op == "dictation":
            return self.start_dictation_session(file_name=str(chosen_path), initial_content=extra.get("initial_content", ""), lang=extra.get("lang", "ar"))
        elif op == "restore":
            entry = (extra.get("trash_map") or {}).get(str(chosen_path.resolve()))
            return self._execute_restore_entry(entry, destination_path=extra.get("destination_path")) if entry else (False, "Selected item is no longer in Trash.")
        elif op == "annotate_pdf":
            return self._execute_annotate_pdf_on_path(chosen_path, action=extra.get("action", "open"), color=extra.get("color", "red"), mode=extra.get("mode", "pen"))
        else:
            return self._open_path_with_xdg(chosen_path)

    def _filter_candidates_by_hint(self, candidates: list[Path], hint_text: str) -> list[Path]:
        if not hint_text or not candidates:
            return []
        hint_norm = normalize_text(hint_text)
        hints = detect_script_and_case_hints(hint_text)
        only_dirs, only_files = _resolve_item_type_flags(mode=hint_text)
        filtered = list(candidates)
        if only_dirs:
            filtered = [c for c in filtered if c.is_dir()]
        elif only_files:
            filtered = [c for c in filtered if c.is_file()]
        if hints["script"] == "arabic":
            ar_cands = [c for c in filtered if contains_arabic(c.name)]
            if ar_cands:
                filtered = ar_cands
        elif hints["script"] == "english":
            en_cands = [c for c in filtered if contains_latin(c.name) and not contains_arabic(c.name)]
            if en_cands:
                filtered = en_cands
        if len(filtered) == 1 and len(filtered) < len(candidates):
            return filtered
        alias_terms = {hint_norm}
        for eng, ar_list in self.name_resolver.aliases.items():
            if normalize_text(eng) == hint_norm or any(normalize_text(a) in hint_norm for a in ar_list):
                alias_terms.add(normalize_text(eng))
                for a in ar_list:
                    alias_terms.add(normalize_text(a))
        path_hits = [c for c in filtered if any(t and len(t) >= 3 and (t in [normalize_text(p) for p in c.parts] or t in normalize_text(str(c))) for t in alias_terms)]
        return path_hits if path_hits else (filtered if len(filtered) < len(candidates) else [])

    def select_search_result(self, selection=None, parent_hint=None, selected_path=None, action=None, needs_clarification=False, response_text=None, confirm_callback=None, query_hint=None):
        sel_num = self._parse_selection_number(selection)
        if sel_num is None and parent_hint:
            sel_num = self._extract_ordinal_index(parent_hint)
        if not self.last_search_candidates:
            if sel_num is not None:
                idx = sel_num - 1
                ocr_ok, ocr_msg = self._click_search_result_via_ocr(idx)
                if ocr_ok:
                    return True, ocr_msg
                web_query = query_hint or self.last_web_search_query or self._read_current_firefox_search_query()
                if web_query:
                    urls = self._fetch_search_result_urls(web_query, limit=max(10, idx + 1))
                    if 0 <= idx < len(urls):
                        return self.browser_navigate(urls[idx])
                if self.last_video_ids:
                    return self.play_video(selection=sel_num)
                return False, f"Could not find result #{sel_num} on the screen."
            return False, "There is no active search list to choose from."
        if str(action or "").lower() == "cancel":
            self.delete_batch = None
            self._sync_pending_candidates([])
            return True, "تم إلغاء اختيار الملف."
        if needs_clarification:
            return "clarification", response_text or f"مش واضح تقصدي أنهي واحد من الـ {len(self.last_search_candidates)} اختيارات، وضحي أكتر."
        if selected_path:
            target_str = str(selected_path).strip()
            for cand in self.last_search_candidates:
                if str(cand) == target_str or str(cand.resolve()) == target_str:
                    return self._run_pending_operation_on_chosen(cand, confirm_callback)
        if sel_num is not None:
            idx = (len(self.last_search_candidates) - 1) if sel_num == -1 else (sel_num - 1)
            if 0 <= idx < len(self.last_search_candidates):
                return self._run_pending_operation_on_chosen(self.last_search_candidates[idx], confirm_callback)
        combined_hint = " ".join(str(x) for x in (parent_hint, selection, query_hint) if x and not str(x).isdigit()).strip()
        if combined_hint:
            hint_matches = self._filter_candidates_by_hint(self.last_search_candidates, combined_hint)
            if len(hint_matches) == 1:
                return self._run_pending_operation_on_chosen(hint_matches[0], confirm_callback)
            if 1 < len(hint_matches) < len(self.last_search_candidates):
                op_curr = self.pending_operation or "open"
                extra_curr = dict(self.pending_extra)
                self._sync_pending_candidates(hint_matches, operation=op_curr, extra=extra_curr)
                return self._format_disambiguation_prompt(combined_hint, self.last_search_candidates, "أختار")
        return "clarification", f"اختاري رقم من 1 لـ {len(self.last_search_candidates)}."

    # =========================================
    # SCROLL & BROWSER NAVIGATION
    # =========================================

    def scroll(self, direction, amount=4):
        try:
            amount = max(1, min(30, int(amount)))
        except (ValueError, TypeError):
            amount = 4
        is_up = str(direction or "down").lower() in ("up", "upward", "أعلى", "فوق", "لفوق")
        if self.pdf_annotator_proc is not None and self.pdf_annotator_proc.poll() is None:
            write_annotator_command(self._pdf_cmd_file(), {"action": "scroll", "direction": "up" if is_up else "down", "amount": amount})
            return True, "Scrolled up." if is_up else "Scrolled down."
        if PYAUTOGUI_AVAILABLE:
            try:
                pyautogui.scroll(amount * 3 if is_up else -(amount * 3))
                return True, "Scrolled up." if is_up else "Scrolled down."
            except Exception as err:
                print(f"[pyautogui] Scroll error: {err}")
        if which("xdotool"):
            res = self.run_command(["xdotool", "click", "--repeat", str(amount * 2), "4" if is_up else "5"], timeout=3)
            if res and res.returncode == 0:
                return True, "Scrolled up." if is_up else "Scrolled down."
        return False, "Scroll failed."

    def browser_key(self, key):
        if not PYAUTOGUI_AVAILABLE:
            return False, "Navigation is not available."
        key_map = {"Alt+Left": ("alt", "left"), "Alt+Right": ("alt", "right"), "Alt+Home": ("alt", "home")}
        try:
            if key in key_map:
                pyautogui.hotkey(*key_map[key])
            else:
                pyautogui.press(str(key).lower())
            return True, "Navigation command sent."
        except Exception as err:
            return False, f"Navigation failed: {err}"

    # =========================================
    # UNDO & FOCUS-SAFE NOTEPAD DICTATION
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
                src, dst = Path(entry["src"]), Path(entry["dst"])
                if dst.exists() or dst.is_symlink():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                    return True, f"Undid move: restored {src.name}."
            elif kind == "rename":
                old_p, new_p = Path(entry["old"]), Path(entry["new"])
                if new_p.exists() or new_p.is_symlink():
                    new_p.rename(old_p)
                    return True, f"Undid rename: restored '{old_p.name}'."
            elif kind == "delete_created":
                p = Path(entry["path"])
                if p.exists() or p.is_symlink():
                    ok, resolved, sec_msg = self.security.validate_delete_target(p)
                    if not ok:
                        return False, sec_msg
                    self._move_to_managed_trash(resolved)
                    if self.undo_stack and self.undo_stack[-1].get("kind") == "restore_trash":
                        self.undo_stack.pop()
                    return True, f"Undid creation: moved {resolved.name} to Trash."
            elif kind == "restore_trash":
                t_entry = entry["entry"]
                return self._perform_restore_entry(t_entry, Path(t_entry["original_path"]), overwrite=False)
            elif kind == "edit_txt":
                p = Path(entry["path"])
                ok, resolved, sec_msg = self.security.validate_text_edit_target(p)
                if not ok:
                    return False, sec_msg
                resolved.write_text(entry.get("prev", ""), encoding="utf-8")
                return True, f"Undid text edit in {resolved.name}."
            elif kind == "organize":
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

    def start_dictation_session(self, file_name, parent_folder=None, initial_content="", english_phonetic=None, symbol_variant=None, lang="ar", raw_utterance=""):
        if not file_name or not str(file_name).strip():
            return False, ("قوليلي اسم الملف النصي اللي عايزة تكتبي فيه." if lang == "ar" else "Please specify a text filename.")
        raw = str(file_name).strip()
        if Path(raw).suffix and Path(raw).suffix.lower() not in self.SAFE_TEXT_EXTS:
            return False, "Text editing and dictation are restricted to safe text files (.txt, .md, .csv, .log) only."
        if not self.security._looks_like_path(raw):
            search_root = None
            if parent_folder:
                pm = self._scoped_search(target=parent_folder, max_depth=3, only_dirs=True, raw_utterance=raw_utterance)
                if len(pm) == 1:
                    search_root = pm[0]
            matches = self._scoped_search(target=raw, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=5, only_files=True, raw_utterance=raw_utterance)
            txt_matches = [m for m in matches if m.suffix.lower() in self.SAFE_TEXT_EXTS]
            if len(txt_matches) > 1:
                self._sync_pending_candidates(txt_matches[:30], operation="dictation", extra={"initial_content": initial_content, "lang": lang})
                return self._format_disambiguation_prompt(raw, self.last_search_candidates, "أكتب في")
            if len(txt_matches) == 1:
                file_name = str(txt_matches[0])
        ok, resolved, msg = self.open_notepad_for_dictation(file_name, parent_folder=parent_folder, initial_content=initial_content)
        if not ok:
            return False, msg
        if callable(self.on_start_dictation):
            try:
                self.on_start_dictation(resolved)
            except Exception as err:
                print(f"[Dictation Callback] {err}")
        spoken = f"فتحت {resolved.name} وجاهزة للإملاء." if lang == "ar" else f"Opened {resolved.name}. Start dictating."
        return True, msg, spoken

    def open_notepad_for_dictation(self, file_name, parent_folder=None, initial_content=""):
        if not file_name or not str(file_name).strip():
            return False, None, "Please provide a .txt filename for writing."
        raw = str(file_name).strip()
        if not Path(raw).suffix:
            raw += ".txt"
        elif Path(raw).suffix.lower() not in self.SAFE_TEXT_EXTS:
            return False, None, "Text editing and dictation are restricted to safe text files (.txt, .md, .csv, .log) only."
        if self.security._looks_like_path(raw):
            ok, candidate, sec_msg = self.security.validate_path_inside_home(raw, must_exist=False, allow_hidden=False)
            if not ok:
                return False, None, sec_msg
        else:
            base = self._home_root()
            if parent_folder:
                p_matches = self._scoped_search(target=parent_folder, max_depth=3, only_dirs=True)
                if len(p_matches) == 1:
                    base = p_matches[0]
            candidate = (base / Path(raw).name).resolve()
        ok, resolved, sec_msg = self.security.validate_text_edit_target(candidate, must_exist=False)
        if not ok:
            return False, None, sec_msg
        err = self.security._check_extension(resolved.name, "file")
        if err:
            return False, None, err
        existed_before = resolved.exists()
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            if not existed_before:
                resolved.write_text("", encoding="utf-8")
                self._push_undo({"kind": "delete_created", "path": str(resolved)})
        except OSError as error:
            return False, None, str(error)
        editor = self._notepad_executable()
        if not editor:
            return False, None, "No supported Notepad/text editor found on this system."
        self._record_focus()
        before_ids = {w["window_id"] for w in self.get_live_open_state() if isinstance(w, dict) and "window_id" in w}
        try:
            self.notepad_proc = subprocess.Popen([editor, str(resolved)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self.notepad_file_path = resolved
            self._remember_files([resolved])
            self._wait_until_new_window_or_app_opens([resolved.name, os.path.basename(editor), "text editor"], before_ids, timeout=4.0)
            live = self.get_live_open_state()
            self.notepad_win_id = None
            for w in reversed(live):
                if isinstance(w, dict) and (resolved.name.casefold() in (w.get("title") or "").casefold() or "texteditor" in (w.get("wm_class") or "").casefold()):
                    self.notepad_win_id = w["window_id"]
                    self._focus_window_id(self.notepad_win_id)
                    break
            if PYAUTOGUI_AVAILABLE:
                time.sleep(0.15)
                pyautogui.hotkey("ctrl", "end")
                time.sleep(0.05)
                if existed_before and resolved.stat().st_size > 0:
                    pyautogui.press("return")
            if initial_content:
                self.notepad_dictation_type(str(initial_content))
            return True, resolved, f"Opened {resolved.name} in Notepad."
        except OSError as error:
            return False, None, f"Could not open Notepad: {error}"

    def _focus_notepad_window(self):
        if self.notepad_win_id and self._focus_window_id(self.notepad_win_id):
            time.sleep(0.12)
            return True
        if self.notepad_file_path:
            if which("wmctrl"):
                res = self.run_command(["wmctrl", "-a", self.notepad_file_path.name], timeout=2)
                if res and res.returncode == 0:
                    time.sleep(0.12)
                    return True
            wins, _ = self._match_live_targets([self.notepad_file_path.name, "gnome-text-editor", "gedit", "xed", "mousepad"])
            if wins and isinstance(wins[-1], dict):
                self.notepad_win_id = wins[-1].get("window_id")
                ok = self._focus_window_id(self.notepad_win_id)
                time.sleep(0.12)
                return ok
        return False

    def notepad_dictation_type(self, text):
        self._focus_notepad_window()
        return self._type_raw_text(text)

    def notepad_dictation_key(self, key_spec):
        self._focus_notepad_window()
        return self.press_key(key_spec)

    def notepad_dictation_save(self):
        self._focus_notepad_window()
        if PYAUTOGUI_AVAILABLE:
            pyautogui.hotkey("ctrl", "s")
            time.sleep(0.30)
            return True, f"Saved {self.notepad_file_path.name if self.notepad_file_path else 'file'}."
        return False, "Save shortcut is not available."

    def notepad_dictation_save_and_exit(self):
        self._focus_notepad_window()
        if PYAUTOGUI_AVAILABLE:
            pyautogui.hotkey("ctrl", "s")
            time.sleep(0.30)
        wid = self.notepad_win_id
        if wid and which("wmctrl"):
            self.run_command(["wmctrl", "-ic", wid], timeout=3)
        elif PYAUTOGUI_AVAILABLE:
            pyautogui.hotkey("ctrl", "q")
            time.sleep(0.12)
        fname = self.notepad_file_path.name if self.notepad_file_path else "file"
        self.notepad_win_id = None
        self.notepad_file_path = None
        time.sleep(0.15)
        self._restore_previous_focus(exclude_win_ids={wid} if wid else None)
        return True, f"Saved and closed {fname}."

    # =========================================
    # FILE FEATURES (SEARCH, ZIP, SCAFFOLD, ORGANIZE, DUPLICATES)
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
            return True, "Pinned folders:\n" + "\n".join(f"{i}. {k}" for i, k in enumerate(pins.keys(), 1))
        if act == "open":
            resolved = self._resolve_pinned_folder(bookmark_name or target)
            return self._open_path_with_xdg(resolved) if resolved else (False, "Pinned folder was not found.")
        if act == "unpin":
            key_q = normalize_text(bookmark_name or target or "")
            removed = [k for k in list(pins.keys()) if normalize_text(k) == key_q]
            if not removed:
                return False, "Bookmark not found."
            for k in removed:
                del pins[k]
            self._save_pinned_folders(pins)
            return True, f"Unpinned '{removed[0]}'."
        folder_path = (self._scoped_search(target=target, english_phonetic=english_phonetic, max_depth=5, only_dirs=True) or [None])[0] if target else (self.current_directory or self._home_root())
        if folder_path is None:
            return False, f"Folder '{target}' not found inside Home."
        ok, resolved, sec_msg = self.security.validate_path_inside_home(folder_path, must_exist=True, allow_hidden=False)
        if not ok or not resolved.is_dir():
            return False, sec_msg or "Target must be an existing folder inside Home."
        alias = str(bookmark_name or resolved.name).strip()
        pins[alias] = str(resolved)
        self._save_pinned_folders(pins)
        return True, f"Pinned '{resolved.name}' as '{alias}'."

    def search_files(self, query=None, extension=None, recency=None, parent_folder=None, english_phonetic=None, symbol_variant=None, lang="en"):
        home = self._home_root()
        root = self.current_directory or home
        if parent_folder:
            p_matches = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(p_matches) == 1:
                root = p_matches[0]
        ok_r, resolved_root, sec_msg = self.security.validate_path_inside_home(root, must_exist=True, allow_hidden=False)
        if not ok_r or not resolved_root.is_dir():
            return False, sec_msg

        allowed_exts = _resolve_extension_filter(extension)
        min_mtime = None
        if recency:
            rec_cf = str(recency).strip().casefold()
            now_ts = time.time()
            if any(k in rec_cf for k in ("today", "اليوم", "النهارده", "النهاردة")):
                min_mtime = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            elif any(k in rec_cf for k in ("yesterday", "امبارح", "أمس")):
                min_mtime = now_ts - 2 * 86400
            elif any(k in rec_cf for k in ("week", "أسبوع", "اسبوع", "recent", "latest", "جديد", "احدث", "أحدث")):
                min_mtime = now_ts - 7 * 86400
            elif any(k in rec_cf for k in ("month", "شهر")):
                min_mtime = now_ts - 30 * 86400

        query_norms = []
        if query:
            for c in self.name_resolver.english_candidates(query, english_phonetic=english_phonetic):
                query_norms.append(normalize_text(c))
            if symbol_variant:
                query_norms.append(normalize_text(symbol_variant))
            for ar_c in self.name_resolver.arabic_fallback_candidates(query, english_phonetic=english_phonetic):
                query_norms.append(normalize_text(ar_c))
        query_norms = [q for q in dict.fromkeys(query_norms) if q]

        exact_results, partial_results = [], []
        max_depth = 4 if resolved_root == home else 5
        for current, dirs, files in os.walk(resolved_root, followlinks=False):
            if len(Path(current).relative_to(resolved_root).parts) >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
            for fname in files:
                if fname.startswith("."):
                    continue
                try:
                    resolved_f = (Path(current) / fname).resolve()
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
                    fn_norm, stem_norm = normalize_text(resolved_f.name), normalize_text(resolved_f.stem)
                    if fn_norm in query_norms or stem_norm in query_norms:
                        exact_results.append((st.st_mtime, resolved_f))
                    elif any(qn in fn_norm for qn in query_norms):
                        partial_results.append((st.st_mtime, resolved_f))
                else:
                    exact_results.append((st.st_mtime, resolved_f))

        exact_results.sort(key=lambda pair: pair[0], reverse=True)
        partial_results.sort(key=lambda pair: pair[0], reverse=True)
        matched_paths = [p for _, p in (exact_results or partial_results)[:30]]
        if not matched_paths:
            return False, f"No matching files found inside {resolved_root.name}."
        self._remember_files(matched_paths)
        if len(matched_paths) > 1:
            self._sync_pending_candidates(matched_paths, operation="open")

        lines = [f"{i}. {p.name}" for i, p in enumerate(matched_paths[:10], 1)]
        screen_msg = f"Found {len(matched_paths)} file(s):\n" + "\n".join(lines)
        first_two = [p.name for p in matched_paths[:2]]
        if lang == "ar":
            if len(matched_paths) == 1:
                spoken = f"لقيت ملف واحد: {first_two[0]}."
            elif len(matched_paths) <= 2:
                spoken = f"لقيت {len(matched_paths)} ملفات: {' و '.join(first_two)}."
            else:
                spoken = f"لقيت {len(matched_paths)} ملفات، أول اتنين هما: {' و '.join(first_two)}، والباقي على الشاشة."
        else:
            spoken = f"Found {len(matched_paths)} file(s): {', '.join(first_two)}."
        return True, screen_msg, spoken

    def zip_items(self, source_path, destination_path=None, english_phonetic=None, symbol_variant=None, parent_folder=None):
        if not source_path:
            return False, "Source file or folder to compress is missing."
        search_root = None
        if parent_folder:
            pm = self._scoped_search(target=parent_folder, max_depth=4, only_dirs=True)
            if len(pm) == 1:
                search_root = pm[0]
        matches = self._scoped_search(target=source_path, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=5)
        if not matches:
            return False, f"'{source_path}' not found inside Home."
        if len(matches) > 1:
            self._sync_pending_candidates(matches[:30], operation="open")
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أضغط")
        ok_src, resolved_src, sec_msg = self.security.validate_path_inside_home(matches[0], must_exist=True, allow_hidden=False)
        if not ok_src:
            return False, sec_msg
        if destination_path:
            dst_raw = str(destination_path).strip()
            if not dst_raw.lower().endswith(".zip"):
                dst_raw += ".zip"
            dst_cand = Path(dst_raw) if self.security._looks_like_path(dst_raw) else (resolved_src.parent / Path(dst_raw).name)
        else:
            dst_cand = resolved_src.parent / f"{resolved_src.stem}.zip"
        ok_dst, resolved_dst, dst_msg = self.security.validate_write_target(dst_cand, overwrite=False)
        if not ok_dst:
            if resolved_dst is not None and (resolved_dst.exists() or resolved_dst.is_symlink()):
                return self._request_voice_confirmation(f"الأرشيف '{resolved_dst.name}' موجود بالفعل. هل تريدين استبداله؟", {"kind": "overwrite_zip", "src": str(resolved_src), "dst": str(resolved_dst)})
            return False, dst_msg
        return self._perform_zip(resolved_src, resolved_dst, overwrite=False)

    def _perform_zip(self, src: Path, dst_zip: Path, overwrite=False):
        ok_src, r_src, s_msg = self.security.validate_path_inside_home(src, must_exist=True, allow_hidden=False)
        if not ok_src:
            return False, s_msg
        ok_dst, r_dst, d_msg = self.security.validate_write_target(dst_zip, overwrite=overwrite)
        if not ok_dst:
            return False, d_msg
        try:
            r_dst.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(r_dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if r_src.is_file():
                    zf.write(r_src, arcname=r_src.name)
                else:
                    for current, dirs, files in os.walk(r_src, followlinks=False):
                        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
                        rel_dir = Path(current).relative_to(r_src.parent)
                        for fname in files:
                            if fname.startswith("."):
                                continue
                            fp = Path(current) / fname
                            if fp.resolve() != r_dst:
                                zf.write(fp, arcname=str(rel_dir / fname))
            self._push_undo({"kind": "delete_created", "path": str(r_dst)})
            return True, f"Compressed '{r_src.name}' into '{r_dst.name}'."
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
        matches = self._scoped_search(target=source_path, english_phonetic=english_phonetic, symbol_variant=symbol_variant, search_root=search_root, max_depth=5, only_files=True)
        zip_matches = [m for m in matches if m.suffix.lower() == ".zip"]
        if not zip_matches:
            return False, f"Archive '{source_path}' not found inside Home."
        if len(zip_matches) > 1:
            self._sync_pending_candidates(zip_matches[:30], operation="open")
            return self._format_disambiguation_prompt(source_path, self.last_search_candidates, "أفك ضغط")
        ok_a, resolved_arc, a_msg = self.security.validate_path_inside_home(zip_matches[0], must_exist=True, allow_hidden=False)
        if not ok_a:
            return False, a_msg
        if destination_path:
            dst_base = self._resolve_folder_path(destination_path, default_to_home=True)
            if dst_base is None:
                return False, "Extraction destination must be inside your Home folder."
            extract_root = dst_base / resolved_arc.stem if dst_base.exists() and dst_base.is_dir() else dst_base
        else:
            extract_root = resolved_arc.parent / resolved_arc.stem
        extract_root = self._unique_dest_path(extract_root)
        ok_r, resolved_root, r_msg = self.security.validate_path_inside_home(extract_root, must_exist=False, allow_hidden=False)
        if not ok_r:
            return False, r_msg
        try:
            with zipfile.ZipFile(resolved_arc, "r") as zf:
                members = zf.infolist()
                for info in members:
                    if not info.is_dir():
                        ok_m, _, m_msg = self.security.validate_archive_member_path(resolved_root, info.filename)
                        if not ok_m:
                            return False, m_msg
                resolved_root.mkdir(parents=True, exist_ok=True)
                extracted = 0
                for info in members:
                    if info.is_dir():
                        continue
                    ok_m, target_file, m_msg = self.security.validate_archive_member_path(resolved_root, info.filename)
                    if not ok_m:
                        return False, m_msg
                    ext_err = self.security._check_extension(target_file.name, "extracted file")
                    if ext_err:
                        return False, ext_err
                    target_file.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_stream, open(target_file, "wb") as out_stream:
                        shutil.copyfileobj(src_stream, out_stream)
                    extracted += 1
            self._push_undo({"kind": "delete_created", "path": str(resolved_root)})
            return True, f"Extracted {extracted} file(s) from '{resolved_arc.name}' into '{resolved_root.name}'."
        except (zipfile.BadZipFile, OSError) as error:
            return False, f"Could not extract archive: {error}"

    def scaffold_folder(self, folder_name, subfolders=None, parent_target=None, preset=None, english_phonetic=None):
        if not folder_name:
            return False, "Project folder name is missing."
        presets = {
            "python": ["src", "tests", "docs", "data"],
            "web": ["src", "public", "assets", "styles"],
            "ml": ["data", "notebooks", "models", "src", "reports"],
            "ai": ["data", "notebooks", "models", "src", "reports"],
            "project": ["src", "docs", "assets", "notes"],
            "university": ["Lectures", "Assignments", "Labs", "Exams", "Notes"],
            "study": ["Lectures", "Summaries", "Exercises", "References"],
        }
        if isinstance(subfolders, list) and subfolders:
            subs = [str(s).strip() for s in subfolders if str(s).strip()]
        elif preset and str(preset).strip().lower() in presets:
            subs = presets[str(preset).strip().lower()]
        else:
            subs = presets["project"]
        base_dir = self._resolve_folder_path(parent_target, english_phonetic=english_phonetic, default_to_home=True) if (parent_target and str(parent_target).strip().casefold() not in ("default", "افتراضي", "الافتراضي")) else (self.current_directory or self._home_root())
        if base_dir is None:
            return False, "Parent folder must be inside your Home directory."
        root_project = (base_dir / Path(str(folder_name).strip()).name).resolve()
        ok_p, resolved_root, sec_msg = self.security.validate_path_inside_home(root_project, must_exist=False, allow_hidden=False)
        if not ok_p:
            return False, sec_msg
        existed = resolved_root.exists()
        try:
            resolved_root.mkdir(parents=True, exist_ok=True)
            created_subs = []
            for sub in subs[:30]:
                sub_clean = str(sub).strip().strip("/\\")
                if not sub_clean or sub_clean.startswith(".") or ".." in sub_clean.split("/"):
                    continue
                ok_s, resolved_sub, _ = self.security.validate_path_inside_home((resolved_root / sub_clean).resolve(), must_exist=False, allow_hidden=False)
                if ok_s:
                    resolved_sub.mkdir(parents=True, exist_ok=True)
                    created_subs.append(sub_clean)
            if not existed:
                self._push_undo({"kind": "delete_created", "path": str(resolved_root)})
            return True, f"Created project '{resolved_root.name}' with folders: {', '.join(created_subs)}."
        except OSError as error:
            return False, str(error)

    def organize_folder(self, target=None, extension=None, mode="type", english_phonetic=None):
        if target:
            matches = self._scoped_search(target=target, english_phonetic=english_phonetic, max_depth=5, only_dirs=True)
            if not matches:
                return False, f"Folder '{target}' not found inside Home."
            if len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="open")
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أنظم")
            folder = matches[0]
        else:
            folder = self.current_directory or self._home_root()
        ok, resolved, sec_msg = self.security.validate_path_inside_home(folder, must_exist=True, allow_hidden=False)
        if not ok or not resolved.is_dir():
            return False, sec_msg or "Target must be an existing folder inside Home."
        only_ext = f".{str(extension).strip().lstrip('.').lower()}" if extension and str(extension).strip().lstrip(".") else None
        file_count = sum(1 for item in resolved.iterdir() if not item.name.startswith(".") and item.is_file() and not item.is_symlink() and (not only_ext or item.suffix.lower() == only_ext))
        if file_count == 0:
            return True, f"No matching files to organize in '{resolved.name}'."
        org_mode = "size" if str(mode or "").lower() in ("size", "حجم", "الحجم") else "type"
        label = "حسب الحجم" if org_mode == "size" else "حسب النوع"
        return self._request_voice_confirmation(
            f"هل تريدين تنظيم {file_count} ملف داخل '{resolved.name}' في مجلدات {label}؟",
            {"kind": "organize_folder", "folder": str(resolved), "only_ext": only_ext, "mode": org_mode}
        )

    def _perform_organize_folder(self, resolved: Path, only_ext=None, mode="type"):
        ok, resolved, sec_msg = self.security.validate_path_inside_home(resolved, must_exist=True, allow_hidden=False)
        if not ok or not resolved.is_dir():
            return False, sec_msg or "Target must be an existing folder inside Home."
        categories = {
            ".pdf": "Documents", ".doc": "Documents", ".docx": "Documents", ".txt": "Documents", ".md": "Documents",
            ".xls": "Spreadsheets", ".xlsx": "Spreadsheets", ".csv": "Spreadsheets", ".ppt": "Presentations", ".pptx": "Presentations",
            ".jpg": "Images", ".jpeg": "Images", ".png": "Images", ".gif": "Images", ".webp": "Images", ".svg": "Images",
            ".mp4": "Videos", ".mkv": "Videos", ".avi": "Videos", ".mov": "Videos",
            ".mp3": "Audio", ".wav": "Audio", ".flac": "Audio", ".ogg": "Audio",
            ".zip": "Archives", ".tar": "Archives", ".gz": "Archives", ".rar": "Archives", ".7z": "Archives",
            ".py": "Code", ".js": "Code", ".ts": "Code", ".html": "Code", ".css": "Code", ".json": "Code",
        }
        moves = []
        try:
            for item in sorted(resolved.iterdir()):
                if item.name.startswith(".") or not item.is_file() or item.is_symlink():
                    continue
                if only_ext and item.suffix.lower() != only_ext:
                    continue
                if mode == "size":
                    sz = item.stat().st_size
                    cat_name = "Small_Under_100KB" if sz < 100 * 1024 else ("Medium_100KB_to_10MB" if sz <= 10 * 1024 * 1024 else "Large_Over_10MB")
                else:
                    cat_name = categories.get(item.suffix.lower(), "Other")
                cat_dir = resolved / cat_name
                cat_dir.mkdir(exist_ok=True)
                dest_file = self._unique_dest_path(cat_dir / item.name)
                shutil.move(str(item), str(dest_file))
                moves.append((str(item), str(dest_file)))
        except OSError as error:
            return False, str(error)
        if not moves:
            return True, f"No matching files to organize in '{resolved.name}'."
        self._push_undo({"kind": "organize", "moves": moves})
        return True, f"Organized {len(moves)} file(s) inside '{resolved.name}'."

    @staticmethod
    def _normalize_similar_filename(name: str) -> str:
        stem = Path(name).stem.casefold()
        stem = re.sub(r"(?:[\s_\-]*(?:\(\d+\)|copy|نسخة|v\d+|final|edited|new|\d+))+$", "", stem)
        stem = re.sub(r"[\s_\-]+", "", stem)
        return stem or Path(name).stem.casefold()

    def _collect_duplicate_files_for_copy(self, mode="content") -> list[Path]:
        home = self._home_root()
        all_files: list[Path] = []
        for current, dirs, files in os.walk(home, followlinks=False):
            if len(Path(current).relative_to(home).parts) >= 4:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
            for fname in files:
                if fname.startswith("."):
                    continue
                fp = Path(current) / fname
                try:
                    if fp.is_file() and not fp.is_symlink() and not self.security._is_hidden(fp.resolve()):
                        all_files.append(fp.resolve())
                except OSError:
                    continue
        if mode == "name":
            by_norm: dict[str, list[Path]] = {}
            for fp in all_files:
                k = self._normalize_similar_filename(fp.name)
                if len(k) >= 2:
                    by_norm.setdefault(k, []).append(fp)
            return [p for g in by_norm.values() if len(g) > 1 for p in g]
        by_size: dict[int, list[Path]] = {}
        for fp in all_files:
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            if sz > 0:
                by_size.setdefault(sz, []).append(fp)
        by_hash: dict[str, list[Path]] = {}
        for sz, group in by_size.items():
            if len(group) < 2:
                continue
            for fp in group:
                try:
                    h = hashlib.sha256(fp.read_bytes()).hexdigest()
                    by_hash.setdefault(h, []).append(fp)
                except OSError:
                    continue
        return [p for g in by_hash.values() if len(g) > 1 for p in g]

    def find_duplicates(self, target=None, mode="content", action=None, english_phonetic=None, lang="ar", raw_utterance=""):
        if target and str(target).strip().casefold() in ("files", "file", "ملفات", "فايلات", "الملفات", "الفايلات", "جهاز", "الجهاز", "system", "device"):
            target = None

        if target:
            matches = self._scoped_search(target=target, english_phonetic=english_phonetic, max_depth=5, only_dirs=True)
            if not matches:
                return False, f"Folder '{target}' not found inside Home."
            if len(matches) > 1:
                self._sync_pending_candidates(matches[:30], operation="open")
                return self._format_disambiguation_prompt(target, self.last_search_candidates, "أفحص")
            folder = matches[0]
        else:
            folder = self.current_directory or self._home_root()

        ok, resolved, sec_msg = self.security.validate_path_inside_home(folder, must_exist=True, allow_hidden=False)
        if not ok or not resolved.is_dir():
            return False, sec_msg or "Target must be an existing folder inside Home."

        all_files: list[Path] = []
        for current, dirs, files in os.walk(resolved, followlinks=False):
            if len(Path(current).relative_to(resolved).parts) >= 4:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in self.SKIP_DIRS]
            for fname in files:
                if fname.startswith("."):
                    continue
                fp = Path(current) / fname
                try:
                    if fp.is_file() and not fp.is_symlink() and not self.security._is_hidden(fp.resolve()):
                        all_files.append(fp.resolve())
                except OSError:
                    continue

        cmp_mode = "name" if str(mode or "").lower() in ("name", "names", "اسم", "أسماء", "اسماء") else "content"
        count_only = (str(action or "").lower() == "count") or bool(
            re.search(r"(?:^|\s)(?:عدد|كم|كام|count|how\s+many)(?:\s|$)", str(raw_utterance or ""), re.I)
        )

        if cmp_mode == "name":
            by_norm: dict[str, list[Path]] = {}
            for fp in all_files:
                key = self._normalize_similar_filename(fp.name)
                if len(key) >= 2:
                    by_norm.setdefault(key, []).append(fp)
            groups = [g for g in by_norm.values() if len(g) > 1]
            if not groups:
                msg = f"مفيش ملفات أسمائها متشابهة في {resolved.name}." if lang == "ar" else f"No similar filenames found in {resolved.name}."
                return True, msg, msg

            self._remember_files([p for g in groups for p in g])
            total_files = sum(len(g) for g in groups)
            lines = [f"{i}. " + " ، ".join(p.name for p in g[:4]) for i, g in enumerate(groups[:6], 1)]
            if count_only:
                spoken = (
                    f"عدد الملفات اللي أسمائها متشابهة {total_files} ملف، في {len(groups)} مجموعة."
                    if lang == "ar"
                    else f"There are {total_files} files with similar names across {len(groups)} groups."
                )
                return True, spoken + "\n" + "\n".join(lines), spoken

            spoken_parts = [" و ".join(p.name for p in g[:3]) for g in groups[:3]]
            if lang == "ar":
                spoken = f"لقيت {len(groups)} مجموعات أسمائها متشابهة: " + "؛ ".join(spoken_parts) + "."
            else:
                spoken = f"Found {len(groups)} group(s) of similar names: " + "; ".join(spoken_parts) + "."
            return True, "\n".join(lines), spoken

        text_items: list[tuple[Path, str]] = []
        bin_by_size: dict[int, list[Path]] = {}
        for fp in all_files:
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            if sz == 0:
                continue
            if fp.suffix.lower() in self.READABLE_CONTENT_EXTS and sz <= 1024 * 1024:
                raw_txt = self._extract_readable_text(fp, max_chars=20000)
                norm_txt = re.sub(r"\s+", " ", raw_txt).strip().casefold()
                if len(norm_txt) >= 12:
                    text_items.append((fp, norm_txt))
                    continue
            bin_by_size.setdefault(sz, []).append(fp)

        content_groups: list[list[Path]] = []
        visited: set[Path] = set()

        by_text_hash: dict[str, list[tuple[Path, str]]] = {}
        for fp, norm_txt in text_items:
            h = hashlib.sha256(norm_txt.encode("utf-8", errors="ignore")).hexdigest()
            by_text_hash.setdefault(h, []).append((fp, norm_txt))
        for h_group in by_text_hash.values():
            if len(h_group) > 1:
                g_paths = [p for p, _ in h_group]
                content_groups.append(g_paths)
                visited.update(g_paths)

        remaining = [(fp, txt) for fp, txt in text_items if fp not in visited]
        for idx, (fp1, txt1) in enumerate(remaining):
            if fp1 in visited:
                continue
            group = [fp1]
            for fp2, txt2 in remaining[idx + 1:]:
                if fp2 in visited:
                    continue
                len_ratio = min(len(txt1), len(txt2)) / max(1, max(len(txt1), len(txt2)))
                if len_ratio < 0.55:
                    continue
                if difflib.SequenceMatcher(None, txt1[:4000], txt2[:4000]).ratio() >= 0.80:
                    group.append(fp2)
                    visited.add(fp2)
            if len(group) > 1:
                visited.add(fp1)
                content_groups.append(group)

        for b_group in bin_by_size.values():
            if len(b_group) < 2:
                continue
            by_hash: dict[str, list[Path]] = {}
            for fp in b_group:
                try:
                    h = hashlib.sha256(fp.read_bytes()).hexdigest()
                    by_hash.setdefault(h, []).append(fp)
                except OSError:
                    continue
            for h_group in by_hash.values():
                if len(h_group) > 1:
                    content_groups.append(h_group)

        if not content_groups:
            msg = f"مفيش ملفات محتواها متكرر أو متشابه في {resolved.name}." if lang == "ar" else f"No duplicate-content files found in {resolved.name}."
            return True, msg, msg

        self._remember_files([p for g in content_groups for p in g])
        total_files = sum(len(g) for g in content_groups)
        lines = [f"{i}. " + " ، ".join(p.name for p in g[:4]) for i, g in enumerate(content_groups[:6], 1)]
        if count_only:
            spoken = (
                f"عدد الملفات اللي محتواها متطابق {total_files} ملف، في {len(content_groups)} مجموعة."
                if lang == "ar"
                else f"There are {total_files} files with matching content across {len(content_groups)} groups."
            )
            return True, spoken + "\n" + "\n".join(lines), spoken

        spoken_parts = [" و ".join(p.name for p in g[:3]) for g in content_groups[:3]]
        if lang == "ar":
            spoken = f"لقيت {len(content_groups)} مجموعات محتواها متشابه: " + "؛ ".join(spoken_parts) + "."
        else:
            spoken = f"Found {len(content_groups)} group(s) with matching content: " + "; ".join(spoken_parts) + "."
        return True, "\n".join(lines), spoken

    def _perform_trash_duplicates(self, path_strings):
        trashed = 0
        for p_str in path_strings:
            ok, resolved, _ = self.security.validate_delete_target(Path(p_str))
            if ok and resolved.exists():
                m_ok, _ = self._move_to_managed_trash(resolved)
                if m_ok:
                    trashed += 1
        return True, f"Moved {trashed} duplicate file(s) to Trash."
