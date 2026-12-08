
#!/usr/bin/env python3
"""
Voxy - Linux AI Assistant (Pure Voice GUI)

Same backend (audio_service_AI, command_understanding, execution).
Voice feedback is integrated directly inside audio_service_AI and hooked here.
"""
import math
import os
import random
import re
import textwrap
import threading
import time
import traceback
from array import array
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env", override=True)
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

import audio_service_AI
from wake_word_service import WakeWordService
from audio_service_AI import is_trivial_filler_or_noise, listen_and_transcribe
from command_understanding import CommandUnderstanding
from execution import LinuxExecutor
from name_resolver import normalize_spoken_math

try:
    import voice_feedback
except Exception:
    voice_feedback = None

try:
    import sounddevice as sd
except Exception:
    sd = None

try:
    import arabic_reshaper
except Exception:
    arabic_reshaper = None

try:
    from bidi.algorithm import get_display as _bidi_get_display
except Exception:
    _bidi_get_display = None

_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN_OR_DIGIT_RE = re.compile(r"[A-Za-z0-9_./\\:-]+")


def _fallback_bidi_rtl(line: str) -> str:
    """Lightweight RTL visual ordering fallback when python-bidi is unavailable."""
    tokens = re.findall(r"\s+|\S+", line)
    if not tokens:
        return line
    reversed_tokens = []
    for tok in reversed(tokens):
        if tok.isspace():
            reversed_tokens.append(tok)
        elif _ARABIC_CHAR_RE.search(tok):
            # Reverse Arabic characters visually while keeping embedded LTR runs intact
            parts = re.split(r"([A-Za-z0-9_./\\:-]+)", tok)
            vis_parts = []
            for p in reversed(parts):
                if not p:
                    continue
                if _LATIN_OR_DIGIT_RE.fullmatch(p):
                    vis_parts.append(p)
                else:
                    vis_parts.append(p[::-1])
            reversed_tokens.append("".join(vis_parts))
        else:
            # Keep English words/paths/numbers left-to-right
            reversed_tokens.append(tok)
    return "".join(reversed_tokens)


def format_arabic_display(text, max_line_chars=None):
    """Apply Arabic reshaping + bidi ONLY for GUI rendering, preserving raw text elsewhere."""
    s = str(text or "")
    if not s or not _ARABIC_CHAR_RE.search(s):
        return s
    try:
        raw_lines = s.splitlines() or [s]
        wrapped_lines = []
        for raw_line in raw_lines:
            if max_line_chars and len(raw_line) > max_line_chars:
                wrapped_lines.extend(
                    textwrap.wrap(
                        raw_line,
                        width=max_line_chars,
                        break_long_words=False,
                        break_on_hyphens=False,
                    ) or [raw_line]
                )
            else:
                wrapped_lines.append(raw_line)

        formatted = []
        for line in wrapped_lines:
            if _ARABIC_CHAR_RE.search(line):
                reshaped = arabic_reshaper.reshape(line) if arabic_reshaper is not None else line
                if _bidi_get_display is not None:
                    try:
                        formatted.append(_bidi_get_display(reshaped, base_dir="R"))
                    except TypeError:
                        formatted.append(_bidi_get_display(reshaped))
                else:
                    formatted.append(_fallback_bidi_rtl(reshaped))
            else:
                formatted.append(line)
        return "\n".join(formatted)
    except Exception:
        return s


LIVE_MIC_LEVEL = True
FOLLOWUP_WINDOW_SECONDS = 7.0
PROGRESS_HEARTBEAT_MS = 30000

# =====================================
# COLORS
# =====================================

ORANGE = "#F97316"
DEEP = "#D9480F"
DEEP_HOVER = "#EA5A14"
MIC = "#EA580C"
GREEN = "#34D399"
RED = "#F21F2B"

DARK = {
    "bg": "#0F0F14", "side": "#16161D", "side_line": "#23232E",
    "card": "#1B1B25", "line": "#2E2E3C", "field": "#17171F",
    "text": "#FFFFFF", "muted": "#B4B4C4", "hover": "#1E1E28",
    "chip_line": "#33333F", "toggle_on": "#2A2A36", "glow": "#2C1738",
}

LIGHT = {
    "bg": "#F3F3F5", "side": "#E9E9EC", "side_line": "#D5D5DB",
    "card": "#FFFFFF", "line": "#D5D5DB", "field": "#FFFFFF",
    "text": "#202126", "muted": "#5C5D63", "hover": "#DEDEE3",
    "chip_line": "#C9C9D1", "toggle_on": "#D5D5DB", "glow": "#F6D5E6",
}

STOPS = [(0.0, "#F97316"), (0.55, "#EC4899"), (1.0, "#A855F7")]
BAR_HEIGHTS = [24, 34, 46, 58, 70, 84, 96, 104, 104, 96, 84, 70, 58, 46, 34, 24]


def _rgb(color):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def blend(fg, bg, alpha):
    """fg drawn over bg with the given alpha (0..1)."""
    f, b = _rgb(fg), _rgb(bg)
    return "#%02x%02x%02x" % tuple(
        int(f[i] * alpha + b[i] * (1 - alpha)) for i in range(3)
    )


def grad(t):
    t = max(0.0, min(1.0, t))
    for (t0, c0), (t1, c1) in zip(STOPS, STOPS[1:]):
        if t <= t1:
            return blend(c1, c0, (t - t0) / (t1 - t0))
    return STOPS[-1][1]


def rrect_points(x1, y1, x2, y2, r):
    return [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]


# =====================================
# SMALL WIDGETS
# =====================================

class RButton(tk.Canvas):
    """Rounded button drawn on a canvas (used for sidebar navigation & theme toggle)."""

    def __init__(self, parent, text, command, w, h, fill, hover, fg, bg,
                 font, radius=14, outline="", anchor="center", padx=18):
        super().__init__(parent, width=w, height=h, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._bw, self._bh, self._br = w, h, radius
        self._text, self._command = text, command
        self._fill, self._hover, self._fg = fill, hover, fg
        self._font, self._outline = font, outline
        self._anchor, self._padx = anchor, padx
        self._current = fill
        self._draw()
        self.bind("<Enter>", lambda e: self._paint_with(self._hover))
        self.bind("<Leave>", lambda e: self._paint_with(self._fill))
        self.bind("<ButtonRelease-1>", self._click)

    def _draw(self):
        self.delete("all")
        self.create_polygon(
            rrect_points(1, 1, self._bw - 1, self._bh - 1, self._br),
            smooth=True, fill=self._current,
            outline=self._outline, width=1
        )
        if self._anchor == "w":
            self.create_text(self._padx, self._bh / 2, text=self._text,
                             fill=self._fg, font=self._font, anchor="w")
        else:
            self.create_text(self._bw / 2, self._bh / 2, text=self._text,
                             fill=self._fg, font=self._font)

    def _paint_with(self, color):
        self._current = color
        self._draw()

    def _click(self, event):
        if 0 <= event.x <= self._bw and 0 <= event.y <= self._bh:
            if self._command:
                self._command()

    def restyle(self, fill, hover, fg=None):
        self._fill, self._hover = fill, hover
        if fg:
            self._fg = fg
        self._current = fill
        self._draw()


class Switch(tk.Canvas):
    """On/off switch used in Settings."""

    def __init__(self, parent, value, command, bg, off_color, disabled=False):
        super().__init__(parent, width=50, height=28, bg=bg,
                         highlightthickness=0, bd=0,
                         cursor="" if disabled else "hand2")
        on = off_color if disabled else (ORANGE if value else off_color)
        self.create_polygon(rrect_points(1, 1, 49, 27, 13),
                            smooth=True, fill=on, outline="")
        x = 36 if value else 14
        knob_color = "#A0A0AC" if disabled else "white"
        self.create_oval(x - 10, 4, x + 10, 24, fill=knob_color, outline="")
        if not disabled:
            self.bind("<ButtonRelease-1>", lambda e: command())


class SideCard(tk.Canvas):
    """Microphone card in the sidebar with a 7-bar live level meter."""

    def __init__(self, parent, P, family, w=188, h=78):
        super().__init__(parent, width=w, height=h, bg=P["side"],
                         highlightthickness=0, bd=0)
        self.P = P
        self.create_polygon(rrect_points(1, 1, w - 1, h - 1, 18), smooth=True,
                            fill=P["card"], outline=P["line"])
        self.create_text(16, 20, text="MICROPHONE", anchor="w",
                         fill=P["muted"], font=(family, 8))
        self.create_text(16, 50, text="Default input", anchor="w",
                         fill=P["text"], font=(family, 11))
        self.bars = [
            self.create_line(0, 0, 0, 0, width=4, capstyle="round", fill=ORANGE)
            for _ in range(7)
        ]
        self.w = w
        self.update_level(0.0, 0.0)

    def update_level(self, t, level):
        for i, bar in enumerate(self.bars):
            amp = 0.18 + 0.82 * min(
                1.0, level * (0.5 + 0.7 * abs(math.sin(t * 7 + i * 0.9)))
            )
            x = self.w - 16 - (6 - i) * 8
            half = 11 * amp
            self.coords(bar, x, 50 - half + 2, x, 50 + half - 2)


class Stage(tk.Canvas):
    """Home visual: glow, animated logo, VOXY title, status pill, mic + rings."""

    W, H = 520, 400
    MIC_Y = 300

    def __init__(self, parent, P, family, on_mic):
        super().__init__(parent, width=self.W, height=self.H, bg=P["bg"],
                         highlightthickness=0, bd=0)
        self.P, self.family, self.on_mic = P, family, on_mic
        self.cx = self.W / 2
        self.ox, self.oy = self.cx - 100, 14
        self.amps = [0.45] * 16
        self._dy = 0.0
        self._text = None
        cx, bg = self.cx, P["bg"]

        self.glow = [self.create_oval(0, 0, 1, 1, fill=bg, outline="")
                     for _ in range(7)]

        self.bars = [
            self.create_line(0, 0, 0, 0, width=6, capstyle="round",
                             fill=blend(grad(i / 15), bg, 0.5))
            for i in range(16)
        ]

        for leg in ((68, 20, 100, 100), (100, 100, 132, 20)):
            for s in range(12):
                a, b = s / 12, (s + 1) / 12
                x1 = leg[0] + (leg[2] - leg[0]) * a
                y1 = leg[1] + (leg[3] - leg[1]) * a
                x2 = leg[0] + (leg[2] - leg[0]) * b
                y2 = leg[1] + (leg[3] - leg[1]) * b
                t = (((x1 + x2) / 2 - 68) / 64 + ((y1 + y2) / 2 - 20) / 80) / 2
                self.create_line(
                    self.ox + x1, self.oy + y1, self.ox + x2, self.oy + y2,
                    width=16, capstyle="round", fill=grad(t), tags="vlogo"
                )

        title_font = tkfont.Font(family=family, size=26, weight="bold")
        letters, gap = "VOXY", 7
        widths = [title_font.measure(c) for c in letters]
        x = cx - (sum(widths) + gap * 3) / 2
        for i, ch in enumerate(letters):
            self.create_text(x, 162, text=ch, anchor="w", font=title_font,
                             fill=grad(i / 3 * 0.55))
            x += widths[i] + gap

        self.pill_font = tkfont.Font(family=family, size=13)
        self.pill = self.create_polygon(0, 0, 0, 0, 0, 0, smooth=True,
                                        fill=P["card"], outline=P["line"])
        self.dot = self.create_oval(0, 0, 0, 0, fill=ORANGE, outline="")
        self.pill_text = self.create_text(0, 206, anchor="w", text="",
                                          fill=P["text"], font=self.pill_font)

        my = self.MIC_Y
        self.rings = [
            self.create_oval(0, 0, 1, 1, outline=ORANGE, width=2, state="hidden")
            for _ in range(2)
        ]
        self.create_oval(cx - 52, my - 52, cx + 52, my + 52,
                         fill=blend(ORANGE, bg, 0.10), outline="", tags="mic")
        self.create_oval(cx - 45, my - 45, cx + 45, my + 45,
                         fill=blend(ORANGE, bg, 0.20), outline="", tags="mic")
        self.mic = self.create_oval(cx - 38, my - 38, cx + 38, my + 38,
                                    fill=MIC, outline="", tags="mic")
        self.create_line(cx, my - 12, cx, my - 1, width=11, capstyle="round",
                         fill="white", tags="mic")
        self.create_arc(cx - 12, my - 9, cx + 12, my + 13, start=180,
                        extent=180, style="arc", outline="white", width=2.5,
                        tags="mic")
        self.create_line(cx, my + 13, cx, my + 20, width=2.5, fill="white",
                         tags="mic")
        self.create_line(cx - 6, my + 20, cx + 6, my + 20, width=2.5,
                         fill="white", capstyle="round", tags="mic")

        self.tag_bind("mic", "<Button-1>", lambda e: self.on_mic())
        self.tag_bind("mic", "<Enter>", lambda e: (
            self.itemconfig(self.mic, fill="#FB6A1C"),
            self.configure(cursor="hand2")))
        self.tag_bind("mic", "<Leave>", lambda e: (
            self.itemconfig(self.mic, fill=MIC),
            self.configure(cursor="")))

        self.create_text(cx, 390, text="Press the mic or say “Voxy”",
                         fill=P["muted"], font=(family, 10))

    def set_text(self, text):
        display_text = format_arabic_display(text, max_line_chars=54)
        if display_text == self._text:
            return
        self._text = display_text
        w = max(300, self.pill_font.measure(display_text) + 28 * 2 + 24)
        left = self.cx - w / 2
        self.coords(self.pill, *rrect_points(left, 184, left + w, 228, 22))
        self.coords(self.dot, left + 25, 201, left + 35, 211)
        self.coords(self.pill_text, left + 49, 206)
        self.itemconfig(self.pill_text, text=display_text)

    def update_anim(self, t, state, level):
        P, cx, my = self.P, self.cx, self.MIC_Y
        pulse = 0.5 - 0.5 * math.cos(2 * math.pi * t / 4)
        dy = -6 * math.sin(2 * math.pi * t / 4)

        for j, oval in enumerate(self.glow):
            r = (150 - j * 17) * (1 + 0.10 * pulse)
            a = ((j + 1) / 7) * (0.75 + 0.25 * pulse)
            cy = self.oy + 66
            self.coords(oval, cx - r, cy - r * 0.6, cx + r, cy + r * 0.6)
            self.itemconfig(oval, fill=blend(P["glow"], P["bg"], a))

        for i, h in enumerate(BAR_HEIGHTS):
            if state == "listening":
                e = abs(math.sin(t * 6.0 + i * 0.85))
                target = 0.4 + 0.6 * min(1.0, level * (0.45 + 0.9 * e))
            elif state == "processing":
                target = 0.4 + 0.35 * (0.5 + 0.5 * math.sin(t * 5.7 + (i % 8) * 0.8))
            else:
                target = 0.42 + 0.06 * math.sin(t * 0.9 + i * 0.5)
            self.amps[i] += (target - self.amps[i]) * 0.35
            half = h * self.amps[i] / 2
            x = self.ox + 10 + i * 11.6 + 3
            c = self.oy + 60 + dy
            self.coords(self.bars[i], x, c - half + 3, x, c + half - 3)

        self.move("vlogo", 0, dy - self._dy)
        self._dy = dy

        if state == "listening":
            a = 0.3 + 0.7 * (0.5 + 0.5 * math.cos(2 * math.pi * t / 1.2))
            dot = blend(ORANGE, P["card"], a)
        elif state == "processing":
            dot = ORANGE
        else:
            dot = P["muted"]
        self.itemconfig(self.dot, fill=dot)

        for k, ring in enumerate(self.rings):
            if state == "listening":
                p = ((t / 2.4) + k * 0.5) % 1.0
                r = 38 * (1 + 0.9 * p)
                self.coords(ring, cx - r, my - r, cx + r, my + r)
                self.itemconfig(ring, state="normal",
                                outline=blend(ORANGE, P["bg"], 0.55 * (1 - p)))
            else:
                self.itemconfig(ring, state="hidden")


# =====================================
# LIVE MICROPHONE LEVEL (for animation only)
# =====================================

class MicLevel:

    def __init__(self):
        self.value = 0.0
        self.stream = None
        self.active = False

    def start(self):
        if sd is None or not LIVE_MIC_LEVEL or self.stream is not None:
            return
        try:
            self.stream = sd.RawInputStream(
                samplerate=16000, channels=1, dtype="int16",
                blocksize=800, callback=self._callback
            )
            self.stream.start()
            self.active = True
        except Exception:
            self.stream = None
            self.active = False

    def stop(self):
        stream, self.stream = self.stream, None
        self.active = False
        self.value = 0.0
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _callback(self, indata, frames, time_info, status):
        try:
            samples = array("h", bytes(indata))
            if samples:
                rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768
                self.value = min(1.0, rms * 10)
        except Exception:
            pass


# =====================================
# MAIN APP
# =====================================

class VoxyApp(tk.Tk):

    def __init__(self):
        super().__init__()

        self.title("Voxy - Linux AI Assistant")
        self.geometry("1100x740")
        self.minsize(880, 660)

        families = set(tkfont.families())
        self.family = next(
            (f for f in ("Space Grotesk", "Inter", "Ubuntu", "Noto Sans",
                         "DejaVu Sans") if f in families),
            "TkDefaultFont"
        )
        self.option_add("*Font", (self.family, 11))

        self.light_mode = False
        self._app_icon = None

        self.history = []
        self.current_page = "Home"

        saved_settings = self._load_voice_settings()
        self.sound_feedback = bool(saved_settings.get("voice_feedback", True))
        self.confirm_before_action = True

        self._audio_busy = False
        self.continuous_listening = True
        self._capture_mode = "wake"
        self._closing = False

        # Follow-up conversational context
        self._last_context_command = ""
        self._last_context_json = None
        self._last_context_result = ""
        self._last_context_expires_at = 0.0
        self._is_followup_turn = False

        # Voice dictation state
        self.dictation_mode = False
        self.dictation_paused = False
        self.dictation_file_name = None
        self.dictation_buffer = ""
        self._ignore_next_audio_result = False

        # Voice feedback bookkeeping
        self._voice_last_command = ""
        self._voice_last_status = None
        self._voice_last_speak_success = False
        self._voice_proc_token = None

        # Command debouncing state & spoken transcript display
        self._last_cmd_norm = ""
        self._last_cmd_ts = 0.0
        self._executing_lock = threading.Lock()
        self._queued_command = None
        self._active_spoken_text = ""

        api_key = os.environ.get("GROQ_API_KEY")

        if not api_key:
            raise RuntimeError(
                "GROQ_API_KEY is missing.\n"
                "Set your API key before starting Voxy."
            )

        self.command_engine = CommandUnderstanding(api_key)
        self.execution = LinuxExecutor(understanding_engine=self.command_engine)
        self.execution.on_exit_voxy = lambda: self.after(0, self._on_close)
        self.execution.on_set_theme = self._executor_set_theme
        self.execution.speak_callback = lambda msg: self._vf("speak_status", text=msg)

        self.language = tk.StringVar(value="English")
        self.status_message = tk.StringVar(value="How Can I Help You Today ?")
        self.command_var = tk.StringVar()
        self.status_message.trace_add("write", self._on_status)

        self._vf("set_voice_enabled", self.sound_feedback)

        self.ui_state = "idle"
        self.notice = None

        self.stage = None
        self.side_card = None
        self.bottom = None
        self.mic_level = MicLevel()
        self.wake_word = WakeWordService(self._on_wake_word)
        self.level = 0.0
        self._t0 = time.time()

        try:
            assets = Path(__file__).resolve().parent / "system integration" / "assets"
            if not (assets / "voxy_icon.png").exists():
                assets = Path(__file__).resolve().parent / "assets"
            self._app_icon = tk.PhotoImage(file=str(assets / "voxy_icon.png"))
            self.iconphoto(True, self._app_icon)
        except tk.TclError:
            pass

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_shell()
        self.show_page("Home")
        self.after(33, self._tick)
        self.after(1000, self.wake_word.start)

    # -------------------------------------
    # helpers
    # -------------------------------------

    @property
    def P(self):
        return LIGHT if self.light_mode else DARK

    def f(self, size, weight="normal"):
        return (self.family, size, weight)

    def _clear_followup_context(self):
        self._last_context_command = ""
        self._last_context_json = None
        self._last_context_result = ""
        self._last_context_expires_at = 0.0
        self._is_followup_turn = False

    def _build_contextual_command(self, command):
        if (
            not self._is_followup_turn
            or not self._last_context_command
            or time.monotonic() > self._last_context_expires_at
        ):
            return command

        if (
            getattr(self.execution, "last_search_candidates", None)
            or getattr(self.execution, "pending_confirmation_payload", None)
            or self.command_engine.conversation_context.get("pending_clarification")
        ):
            return command

        ctx_parts = [f"Previous command: {self._last_context_command}"]
        if isinstance(self._last_context_json, dict):
            prev_platform = self._last_context_json.get("platform")
            prev_app = self._last_context_json.get("application")
            prev_target = self._last_context_json.get("target")
            if not prev_platform and self._last_context_json.get("actions"):
                first_act = self._last_context_json["actions"][0]
                if isinstance(first_act, dict):
                    prev_platform = first_act.get("platform")
                    prev_app = prev_app or first_act.get("application")
                    prev_target = prev_target or first_act.get("target")
            if prev_platform:
                ctx_parts.append(f"Active platform: {prev_platform}")
            if prev_app:
                ctx_parts.append(f"Active app: {prev_app}")
            if prev_target:
                ctx_parts.append(f"Active target: {prev_target}")
        if self._last_context_result:
            ctx_parts.append(f"Previous result: {self._last_context_result}")

        context_header = " | ".join(ctx_parts)
        return (
            f"[Follow-up context ({context_header}) — "
            f"if the new request is a continuation like searching, selecting, or acting inside the previously opened app/platform/site, apply it there]\n"
            f"New command: {command}"
        )

    # -------------------------------------
    # voice feedback helpers (via audio_service_AI)
    # -------------------------------------

    def _vf(self, name, *args, **kwargs):
        fn = getattr(audio_service_AI, name, None)
        if fn is None and voice_feedback is not None:
            fallback_name = "shutdown" if name == "shutdown_voice" else name
            fn = getattr(voice_feedback, fallback_name, None)
        if fn is None:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception as error:
            print("[Voice] ignored error:", repr(error), flush=True)
            if voice_feedback is not None:
                fallback_name = "shutdown" if name == "shutdown_voice" else name
                fallback = getattr(voice_feedback, fallback_name, None)
                if fallback is not None and fallback is not fn:
                    try:
                        return fallback(*args, **kwargs)
                    except Exception as fallback_error:
                        print("[Voice] legacy fallback ignored:", repr(fallback_error), flush=True)
            return None

    def _voice_announce_result(self, success, message, spoken_override=None):
        if not self.sound_feedback:
            self._voice_last_status = None
            self._voice_last_speak_success = False
            return

        status = self._voice_last_status
        command = self._voice_last_command
        speak_on_success = self._voice_last_speak_success
        self._voice_last_status = None
        self._voice_last_speak_success = False

        if status in ("Needs Clarification", "Needs Confirmation"):
            self._vf("speak_clarification", spoken_override or message, context=command)
        elif success:
            if speak_on_success:
                self._vf("speak_success", text=spoken_override or message, context=command)
        else:
            self._vf("speak_error", text=spoken_override or message, context=command)

    def _voice_schedule_processing_hint(self, command):
        """Provide concise voice progress feedback every ~30s during long-running tasks."""
        if not self.sound_feedback:
            return
        token = object()
        self._voice_proc_token = token
        self.after(PROGRESS_HEARTBEAT_MS, self._voice_processing_hint, token, command)

    def _voice_processing_hint(self, token, command):
        if (
            self.sound_feedback
            and self.ui_state == "processing"
            and self._voice_proc_token is token
        ):
            if not self._vf("is_speaking"):
                self._vf("speak_status", context=command)
            self.after(PROGRESS_HEARTBEAT_MS, self._voice_processing_hint, token, command)

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self.continuous_listening = False
        self.execution.cancel_current_action()
        try:
            self.wake_word.stop()
        except Exception:
            pass
        try:
            self.mic_level.stop()
        except Exception:
            pass
        self._vf("shutdown_voice")
        try:
            self.quit()
            self.destroy()
        except Exception:
            pass
        threading.Timer(0.4, lambda: os._exit(0)).start()

    def _on_status(self, *args):
        if self.stage is not None and self.stage.winfo_exists():
            self.stage.set_text(self.status_message.get())

    def _btn(self, parent, text, command, w, h, bg, fill=None, hover=None,
             fg="white", outline="", radius=14, size=12, weight="bold",
             anchor="center"):
        return RButton(
            parent, text, command, w, h,
            fill or DEEP, hover or DEEP_HOVER, fg, bg,
            self.f(size, weight), radius, outline, anchor
        )

    # -------------------------------------
    # animation loop (30 fps)
    # -------------------------------------

    def _tick(self):
        if self._closing:
            return
        now = time.time() - self._t0

        if self.ui_state == "listening":
            if self.mic_level.active:
                raw = self.mic_level.value
            else:
                raw = max(
                    0.0,
                    (0.30 + 0.45 * abs(math.sin(now * 3.1)))
- (0.6 + 0.4 * abs(math.sin(now * 7.3 + 1)))
                    + random.uniform(0, 0.08),
                )
        else:
            raw = 0.0
        self.level += (raw - self.level) * 0.3

        try:
            if self.stage is not None and self.stage.winfo_exists():
                self.stage.update_anim(now, self.ui_state, self.level)
            if self.side_card is not None and self.side_card.winfo_exists():
                self.side_card.update_level(now, self.level)
            self.after(33, self._tick)
        except tk.TclError:
            pass

    # =====================================
    # MAIN INTERFACE
    # =====================================

    def _build_shell(self):
        P = self.P
        self.configure(bg=P["bg"])

        self.body = tk.Frame(self, bg=P["bg"])
        self.body.pack(fill="both", expand=True)

        self.sidebar = tk.Frame(self.body, bg=P["side"], width=220)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        tk.Frame(self.body, bg=P["side_line"], width=1).pack(side="left", fill="y")

        logo = tk.Canvas(self.sidebar, width=44, height=30, bg=P["side"],
                         highlightthickness=0)
        logo.pack(pady=(26, 0))
        pts = [(20, 20), (100, 108), (180, 20)]
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            for s in range(8):
                a, b = s / 8, (s + 1) / 8
                logo.create_line(
                    (x1 + (x2 - x1) * a) * 0.2 + 2, (y1 + (y2 - y1) * a) * 0.2 + 3,
                    (x1 + (x2 - x1) * b) * 0.2 + 2, (y1 + (y2 - y1) * b) * 0.2 + 3,
                    width=4, capstyle="round",
                    fill=grad((x1 + (x2 - x1) * a - 20) / 320)
                )
        tk.Label(self.sidebar, text="Voxy", fg=P["text"], bg=P["side"],
                 font=self.f(14, "bold")).pack(pady=(2, 22))

        self.nav_buttons = {}
        for name, icon in (("Home", "⌂"), ("History", "◴"), ("Settings", "⚙")):
            button = self._btn(
                self.sidebar, f"{icon}    {name}",
                lambda n=name: self.show_page(n), 188, 46, P["side"],
                fill=P["side"], hover=P["hover"], fg=P["text"], size=12,
                weight="normal", anchor="w"
            )
            button.pack(pady=3)
            self.nav_buttons[name] = button

        tk.Frame(self.sidebar, bg=P["side"]).pack(fill="both", expand=True)

        self.side_card = SideCard(self.sidebar, P, self.family)
        self.side_card.pack(pady=(0, 20))

        main = tk.Frame(self.body, bg=P["bg"])
        main.pack(side="left", fill="both", expand=True)

        topbar = tk.Frame(main, bg=P["bg"], height=56)
        topbar.pack(fill="x")
        topbar.pack_propagate(False)
        self._theme_toggle(topbar).pack(side="right", padx=22, pady=10)

        self.content = tk.Frame(main, bg=P["bg"])
        self.content.pack(fill="both", expand=True, padx=28, pady=(0, 14))

    def _theme_toggle(self, parent):
        P = self.P
        box = tk.Frame(parent, bg=P["card"], highlightthickness=1,
                       highlightbackground=P["line"])
        for symbol, light in (("☼", True), ("☾", False)):
            active = self.light_mode == light
            self._btn(
                box, symbol, lambda l=light: self.set_theme(l), 38, 32,
                P["card"], fill=P["toggle_on"] if active else P["card"],
                hover=P["toggle_on"], fg=P["text"], radius=10, size=13,
                weight="normal"
            ).pack(side="left", padx=3, pady=3)
        return box

    def _style_nav(self):
        P = self.P
        for name, button in self.nav_buttons.items():
            if name == self.current_page:
                button.restyle(DEEP, DEEP_HOVER, "white")
            else:
                button.restyle(P["side"], P["hover"], P["text"])

    def clear_content(self):
        self.stage = None
        self.bottom = None
        for widget in self.content.winfo_children():
            widget.destroy()

    def show_page(self, page):
        self.current_page = page
        self._style_nav()
        self.clear_content()

        if page == "Home":
            self._home_page()
        elif page == "History":
            self._history_page()
        else:
            self._settings_page()

        if (
            page == "Home"
            and self.continuous_listening
            and not self._audio_busy
            and not self.dictation_mode
        ):
            self.after(150, self._start_wake_listener)

    def set_theme(self, light):
        if self.light_mode == light:
            return
        self.light_mode = light
        self._rebuild()

    def toggle_theme(self):
        self.set_theme(not self.light_mode)

    def _executor_set_theme(self, mode):
        target = str(mode or "toggle").lower()
        if target == "dark":
            want_light = False
        elif target == "light":
            want_light = True
        else:
            want_light = not self.light_mode
        self.after(0, self.set_theme, want_light)
        return "light" if want_light else "dark"

    def _rebuild(self):
        self.stage = None
        self.side_card = None
        self.bottom = None
        self.body.destroy()
        self._build_shell()
        self.show_page(self.current_page)

    # =====================================
    # HOME PAGE (PURE VOICE DISPLAY)
    # =====================================

    def _home_page(self):
        P = self.P
        wrap = tk.Frame(self.content, bg=P["bg"])
        wrap.pack(expand=True)

        self.stage = Stage(wrap, P, self.family, self.start_listening)
        self.stage.pack()
        self.stage.set_text(self.status_message.get())

        self.bottom = tk.Frame(wrap, bg=P["bg"])
        self.bottom.pack(pady=(8, 0))
        self._render_bottom()

    def _render_bottom(self):
        if self.bottom is None or not self.bottom.winfo_exists():
            return
        for widget in self.bottom.winfo_children():
            widget.destroy()

        if self.notice:
            self._notice_card(self.bottom)
        elif self._active_spoken_text:
            self._transcript_pill(self.bottom, self._active_spoken_text)

    def _transcript_pill(self, parent, raw_text):
        """Read-only display card showing the recognized spoken command."""
        P = self.P
        is_ar = bool(_ARABIC_CHAR_RE.search(raw_text))
        formatted = format_arabic_display(raw_text, max_line_chars=52)

        pill = tk.Frame(
            parent, bg=P["card"], padx=18, pady=10,
            highlightthickness=1, highlightbackground=P["line"]
        )
        pill.pack(pady=(4, 0))

        header_text = "سمعتك بتقول:" if is_ar else "You said:"
        tk.Label(
            pill,
            text=format_arabic_display(header_text),
            bg=P["card"],
            fg=P["muted"],
            font=self.f(9),
            anchor="e" if is_ar else "w",
        ).pack(fill="x")

        tk.Label(
            pill,
            text=f"“{formatted}”",
            bg=P["card"],
            fg=P["text"],
            font=self.f(11, "bold"),
            justify="right" if is_ar else "left",
            anchor="e" if is_ar else "w",
        ).pack(fill="x", pady=(2, 0))

    def _notice_card(self, parent):
        P, n = self.P, self.notice
        card = tk.Frame(parent, bg=P["bg"])
        card.pack()

        is_clarification = bool(n.get("clarification", False))

        if is_clarification:
            color = ORANGE
            badge_char = "?"
            title_color = ORANGE
        elif n["ok"]:
            color = GREEN
            badge_char = "✓"
            title_color = P["text"]
        else:
            color = RED
            badge_char = "!"
            title_color = RED

        if self._active_spoken_text:
            is_cmd_ar = bool(_ARABIC_CHAR_RE.search(self._active_spoken_text))
            cmd_disp = format_arabic_display(self._active_spoken_text, max_line_chars=56)
            tk.Label(
                card,
                text=f"“{cmd_disp}”",
                fg=P["muted"],
                bg=P["bg"],
                font=self.f(10),
                justify="right" if is_cmd_ar else "left",
            ).pack(pady=(0, 6))

        icon = tk.Canvas(card, width=44, height=44, bg=P["bg"],
                         highlightthickness=0)
        icon.pack(pady=(0, 4))
        icon.create_oval(2, 2, 42, 42, fill=color, outline="")
        icon.create_text(22, 22, text=badge_char, fill="white",
                         font=self.f(18, "bold"))

        raw_title = str(n["title"] or "")
        is_title_ar = bool(_ARABIC_CHAR_RE.search(raw_title))
        tk.Label(
            card,
            text=format_arabic_display(raw_title, max_line_chars=50),
            fg=title_color,
            bg=P["bg"],
            font=self.f(13, "bold"),
            justify="right" if is_title_ar else "center",
        ).pack()

        raw_msg = str(n["message"] or "")
        is_msg_ar = bool(_ARABIC_CHAR_RE.search(raw_msg))
        formatted_msg = format_arabic_display(raw_msg, max_line_chars=58)

        msg_box = tk.Frame(
            card, bg=P["card"], padx=18, pady=12,
            highlightthickness=1, highlightbackground=P["line"]
        )
        msg_box.pack(pady=(8, 4))

        tk.Label(
            msg_box,
            text=formatted_msg,
            fg=P["text"],
            bg=P["card"],
            font=self.f(11),
            justify="right" if is_msg_ar else "left",
        ).pack()

    def _dismiss_notice(self):
        self._vf("stop_speaking")
        self.notice = None
        self._active_spoken_text = ""
        self._clear_followup_context()
        if hasattr(self.execution, "_sync_pending_candidates"):
            self.execution._sync_pending_candidates([])
        elif hasattr(self.execution, "last_search_candidates"):
            self.execution.last_search_candidates = []
        if hasattr(self.execution, "clear_pending_confirmation"):
            self.execution.clear_pending_confirmation()
        if hasattr(self.command_engine, "set_pending_file_selection"):
            self.command_engine.set_pending_file_selection(False)
        if hasattr(self.command_engine, "clear_pending_clarification"):
            self.command_engine.clear_pending_clarification()
        self._render_bottom()

    # =====================================
    # MICROPHONE
    # =====================================

    def _on_wake_word(self):
        try:
            self.after(0, self._handle_wake_word)
        except tk.TclError:
            pass

    def _handle_wake_word(self):
        if (
            self._closing
            or not self.continuous_listening
            or self._audio_busy
        ):
            return

        if self.current_page != "Home":
            self.after(500, self._start_wake_listener)
            return

        self._clear_followup_context()
        self._capture_mode = "command"
        self.status_message.set("Listening…")
        self.start_listening(followup=False)

    def _start_wake_listener(self):
        if (
            not self._closing
            and self.continuous_listening
            and not self._audio_busy
            and not self.dictation_mode
            and self.current_page == "Home"
        ):
            self._clear_followup_context()
            self._capture_mode = "wake"
            if self.ui_state != "processing":
                self.ui_state = "idle"
                self.status_message.set("Waiting for “Voxy”…")
            self.wake_word.start()

    def start_listening(self, followup=False):
        if self._closing or self._audio_busy:
            return

        if self.ui_state == "processing":
            self._vf("stop_speaking")

        if not followup and not self.dictation_mode:
            self._clear_followup_context()

        self.wake_word.stop()
        self._vf("stop_speaking")

        self._audio_busy = True
        self._capture_mode = "followup" if followup else "command"
        self._is_followup_turn = bool(followup) and not self.dictation_mode
        if self.ui_state != "processing":
            self.ui_state = "listening"
        if not (self.notice and self.notice.get("clarification")):
            self.notice = None
            if not followup:
                self._active_spoken_text = ""
            self._render_bottom()

        if self.dictation_mode:
            self.status_message.set(f"Dictating to {self.dictation_file_name}…")
        else:
            self.status_message.set(
                "Listening for follow-up (7s)…" if followup else "Listening… Speak now!"
            )
        self.mic_level.start()

        threading.Thread(
            target=self._audio_worker,
            args=(followup,),
            daemon=True
        ).start()

    def _update_audio_status(self, message):
        def update():
            if not self._closing:
                self.status_message.set(message)
        try:
            self.after(0, update)
        except tk.TclError:
            pass

    def _audio_worker(self, followup=False):
        try:
            recognized_text = listen_and_transcribe(
                status_callback=self._update_audio_status,
                start_timeout=(
                    None if self.dictation_mode
                    else (FOLLOWUP_WINDOW_SECONDS if followup else None)
                )
            )
            self.after(
                0,
                self._process_recognized_speech,
                recognized_text,
                followup
            )
        except TimeoutError as error:
            if str(error) == "FOLLOWUP_IDLE_TIMEOUT":
                self.after(0, self._followup_timeout)
                return
            self.after(0, self._show_audio_error, str(error))
        except Exception as error:
            print("AUDIO WORKER ERROR:", flush=True)
            traceback.print_exc()
            try:
                self.after(0, self._show_audio_error, str(error))
            except tk.TclError:
                pass

    def _followup_timeout(self):
        self._audio_busy = False
        self.mic_level.stop()
        self._clear_followup_context()

        if self.continuous_listening and not self._closing:
            self._start_wake_listener()

    def _pause_dictation(self):
        if not self.dictation_mode or self.dictation_paused:
            return
        self.dictation_paused = True
        self.status_message.set("Dictation paused. Say 'resume writing' to continue.")
        self._render_bottom()

    def _resume_dictation(self):
        if not self.dictation_mode or not self.dictation_paused:
            return
        self.dictation_paused = False
        self.status_message.set("Dictation resumed. Speak now.")
        self._render_bottom()
        if not self._audio_busy:
            self.after(300, self.start_listening)

    def _finish_dictation(self):
        if not self.dictation_mode:
            return

        self._ignore_next_audio_result = self._audio_busy
        ok, msg = self.execution.notepad_dictation_save_and_exit()

        self.dictation_mode = False
        self.dictation_paused = False
        self.dictation_file_name = None
        self.dictation_buffer = ""

        self.notice = {
            "ok": ok,
            "clarification": False,
            "title": "Notepad Saved & Closed" if ok else "Dictation Close Error",
            "message": msg,
        }
        self.status_message.set(msg)
        self._render_bottom()
        if self.continuous_listening and not self._audio_busy and not self._closing:
            self.after(1200, self._start_wake_listener)

    def _is_cancel_command(self, text: str) -> bool:
        cleaned = re.sub(r"[.!؟?,،]+$", "", str(text or "").strip()).strip().casefold()
        return cleaned in {
            "stop", "cancel", "abort", "stop it", "cancel that", "nevermind",
            "stop operation", "cancel operation",
            "وقف", "توقف", "قف", "الغي", "ألغي", "إلغاء", "الغاء",
            "كنسل", "كنسلها", "وقف العملية", "الغي العملية", "خلاص الغي",
            "خلاص", "اسكت", "اسكتي",
        }

    def _process_recognized_speech(self, recognized_text, followup=False):
        self._audio_busy = False
        self.mic_level.stop()

        if getattr(self, "_ignore_next_audio_result", False):
            self._ignore_next_audio_result = False
            return

        if self.dictation_mode:
            if not recognized_text or is_trivial_filler_or_noise(recognized_text):
                self.status_message.set("Dictation in Notepad is active…")
                self.after(300, self._resume_listening)
                return

            spoken = recognized_text.strip()
            normalized = spoken.lower().strip()
            for mark in ".,!?؟،؛:،\"'":
                normalized = normalized.replace(mark, "")
            normalized = " ".join(normalized.split())

            # Strip optional polite/wake prefixes for dictation control matching
            ctrl = re.sub(
                r"^(?:خلاص|طيب|تمام|يا\s+فوكسي|فوكسي|voxy)\s+",
                "",
                normalized,
            ).strip()
            ctrl = re.sub(
                r"^(?:خلاص|طيب|يا\s+فوكسي|فوكسي|voxy)\s+",
                "",
                ctrl,
            ).strip()

            is_pause = bool(re.fullmatch(
                r"(?:pause(?:\s+(?:writing|dictation))?|stop\s+(?:writing|dictation)|"
                r"وقف(?:ي)?\s*(?:الكتابة|الكتابه|الاملاء|الإملاء|مؤقت)?|ايقاف\s+مؤقت|إيقاف\s+مؤقت|استنى|استني)",
                ctrl,
            ))
            is_resume = bool(re.fullmatch(
                r"(?:(?:resume|continue)\s+(?:writing|dictation)|"
                r"(?:كمل|كملي|استكمل|استكملي|اكمل|اكملي)\s*(?:الكتابة|الكتابه|الاملاء|الإملاء)?)",
                ctrl,
            ))
            is_exit = bool(re.fullmatch(
                r"(?:exit|quit|close|save\s+and\s+(?:exit|close|quit|finish)|"
                r"(?:finish|stop)\s+(?:writing|dictation)(?:\s+and\s+save)?|"
                r"close\s+(?:the\s+)?(?:notepad|file|editor)|"
                r"(?:اعمل\s+)?(?:سيف|حفظ|احفظ|احفظي)\s+و\s*(?:اقفل|اقفلي|اخرج|اخرجي|انهي|انهى)(?:\s+(?:النوت\s*باد|النوت\s*بد|نوت\s*باد|نوتباد|notepad|الملف|الفايل))?|"
                r"(?:اقفل|اقفلي|قفل|اخرج|اخرجي|انهي|انهى|خلص|خلصي)\s*(?:النوت\s*باد|النوت\s*بد|نوت\s*باد|نوتباد|notepad|الملف|الفايل|الكتابة|الكتابه|الاملاء|الإملاء)?(?:\s+و\s*(?:احفظ|احفظي|سيف))?|"
                r"(?:خلصت|كفاية|كفايه)(?:\s+(?:كتابة|كتابه|املاء|إملاء))?)",
                ctrl,
            ))
            is_save = (not is_exit) and bool(re.fullmatch(
                r"(?:save(?:\s+(?:the\s+)?file)?|(?:اعمل\s+)?(?:سيف|حفظ|احفظ|احفظي)(?:\s+(?:الملف|الفايل))?)",
                ctrl,
            ))
            is_newline = bool(re.fullmatch(
                r"(?:new\s*line|next\s+line|سطر\s+جديد|انزل(?:ي)?\s+سطر(?:\s+جديد)?)",
                ctrl,
            ))
            is_paragraph = bool(re.fullmatch(
                r"(?:new\s+paragraph|فقر[ةه]\s+جديد[ةه])",
                ctrl,
            ))
            is_undo = bool(re.fullmatch(
                r"(?:undo|تراجع|امسح(?:ي)?\s+اخر\s+(?:حاجة|حاجه|سطر|كلمة|كلمه))",
                ctrl,
            ))
            is_clear = bool(re.fullmatch(
                r"(?:clear\s+(?:all|file|the\s+file|notepad|text)|delete\s+all|"
                r"(?:امسح|امسحي|فضي)\s+(?:الكل|كل\s+(?:حاجة|حاجه)|محتوى\s+(?:الملف|الفايل)(?:\s+\S+)?|اللي\s+(?:في|جوه)\s+(?:الملف|الفايل)|الملف|الفايل))",
                ctrl,
            ))

            if is_pause:
                self._pause_dictation()
            elif is_resume:
                self._resume_dictation()
            elif is_save:
                def _do_save():
                    ok_s, msg_s = self.execution.notepad_dictation_save()
                    self.after(0, lambda: self.status_message.set(msg_s if ok_s else "Save failed."))
                threading.Thread(target=_do_save, daemon=True).start()
            elif is_exit:
                self._finish_dictation()
                return
            elif is_newline:
                threading.Thread(target=self.execution.notepad_dictation_key, args=("return",), daemon=True).start()
                self.status_message.set("New line added.")
            elif is_paragraph:
                def _do_para():
                    self.execution.notepad_dictation_key("return")
                    self.execution.notepad_dictation_key("return")
                threading.Thread(target=_do_para, daemon=True).start()
                self.status_message.set("New paragraph added.")
            elif is_undo:
                threading.Thread(target=self.execution.notepad_dictation_key, args=("ctrl+z",), daemon=True).start()
                self.status_message.set("Undid last edit.")
            elif is_clear:
                def _do_clear():
                    self.execution.notepad_dictation_key("ctrl+a")
                    self.execution.notepad_dictation_key("backspace")
                threading.Thread(target=_do_clear, daemon=True).start()
                self.status_message.set("Cleared Notepad content.")
            elif re.match(r"^(?:يا\s+)?(?:فوكسي|voxy)\b", normalized):
                # User directly addressed Voxy with a command while dictation is open
                cmd_body = re.sub(r"^(?:يا\s+)?(?:فوكسي|voxy)\s*", "", normalized).strip()
                if cmd_body:
                    self.command_var.set(cmd_body)
                    self.submit_command()
                    return
            elif self.dictation_paused:
                self.status_message.set("Still paused. Say 'resume writing' to continue.")
                self._render_bottom()
            else:
                def _type_chunk(raw_text=spoken):
                    segments = re.split(r"\b(?:new\s+line|newline|سطر\s+جديد)\b", raw_text, flags=re.IGNORECASE)
                    for idx, seg in enumerate(segments):
                        part = normalize_spoken_math(seg.strip())
                        if part:
                            self.execution.notepad_dictation_type(part + " ")
                        if idx < len(segments) - 1:
                            self.execution.notepad_dictation_key("return")
                threading.Thread(target=_type_chunk, daemon=True).start()
                self.status_message.set(f"Dictating in Notepad ({self.dictation_file_name})…")

            if self.dictation_mode and not self._audio_busy:
                self.after(300, self._resume_listening)
            return

        cleaned = (recognized_text or "").strip()
        if is_trivial_filler_or_noise(cleaned):
            if followup:
                self._followup_timeout()
            elif self.continuous_listening and not self._closing:
                self._start_wake_listener()
            else:
                self.ui_state = "idle"
                self.status_message.set("How Can I Help You Today ?")
            return

        # Responsive voice cancel/interrupt if user speaks while Processing
        if self.ui_state == "processing":
            if self._is_cancel_command(cleaned):
                self.execution.cancel_current_action()
                self._vf("stop_speaking")
                self.status_message.set("Cancelling current action…")
                return
            self._queued_command = cleaned
            self.status_message.set(f"Queued: {cleaned}")
            return

        self._is_followup_turn = bool(followup)
        self.command_var.set(cleaned)
        self.submit_command()

    def _show_audio_error(self, error_message):
        self._audio_busy = False
        self.mic_level.stop()

        if getattr(self, "_ignore_next_audio_result", False):
            self._ignore_next_audio_result = False
            return

        if "No clear speech detected" in str(error_message):
            if self.dictation_mode and not self._closing:
                self.status_message.set(f"Dictating in Notepad ({self.dictation_file_name})…")
                self.after(300, self._resume_listening)
                return
            if self.continuous_listening and not self._closing:
                self._start_wake_listener()
            else:
                self.ui_state = "idle"
                self.status_message.set("How Can I Help You Today ?")
            return

        if self.ui_state != "processing":
            self.ui_state = "idle"

        print("Audio error:", error_message, flush=True)

        if self.dictation_mode:
            self.status_message.set("Dictation is still active. Please try speaking again.")
            self._render_bottom()
            if self.continuous_listening:
                self.after(1200, self._resume_listening)
            return

        if self.notice and self.notice.get("clarification"):
            self.status_message.set("Listening error. Please try again.")
            if self.continuous_listening and not self._closing:
                self.after(1200, self._resume_listening)
            return

        if self.continuous_listening and not self._closing:
            self.status_message.set("Returning to wake-word mode…")
            self.after(800, self._start_wake_listener)
        else:
            self.status_message.set("Listening error. Please try again.")
            self.notice = {
                "ok": False,
                "clarification": False,
                "title": "Microphone / Transcription Error",
                "message": error_message,
            }
            self._render_bottom()

    def _resume_listening(self):
        if self._closing or not self.continuous_listening or self._audio_busy:
            return

        if self._vf("is_speaking"):
            self.after(200, self._resume_listening)
            return

        if self.dictation_mode:
            if self.current_page == "Home":
                self.start_listening(followup=False)
            return

        if self.current_page == "Home":
            self.start_listening(followup=True)
        else:
            self._start_wake_listener()

    # =====================================
    # COMMAND SUBMISSION
    # =====================================

    def submit_command(self):
        command = self.command_var.get().strip()

        if not command:
            self.status_message.set("How Can I Help You Today ?")
            return

        norm_cmd = re.sub(r"\s+", " ", command.casefold()).strip()
        now_ts = time.monotonic()
        repeatable = any(
            k in norm_cmd
            for k in (
                "scroll", "volume", "louder", "quieter", "undo", "back", "forward",
                "click", "next", "انزل", "اطلع", "علي الصوت", "وطي الصوت", "زود", "قلل",
                "تراجع", "ارجع", "دوس", "اضغط", "نعم", "لا", "اه", "تمام", "yes", "no"
            )
        )
        if not repeatable and norm_cmd == self._last_cmd_norm and (now_ts - self._last_cmd_ts) < 2.0:
            print(f"[Debounce] Ignored duplicate trigger: {command}", flush=True)
            self.command_var.set("")
            if self.continuous_listening and not self._audio_busy and not self._closing:
                self.after(200, self._resume_listening)
            return
        self._last_cmd_norm = norm_cmd
        self._last_cmd_ts = now_ts

        if (
            not self._is_followup_turn
            and self._last_context_command
            and time.monotonic() <= self._last_context_expires_at
        ):
            self._is_followup_turn = True

        self._processing_screen(command)

    def _processing_screen(self, command):
        self.ui_state = "processing"
        self.execution.cancel_event.clear()
        self._active_spoken_text = command
        if not (self.notice and self.notice.get("clarification")):
            self.notice = None
        if self.current_page == "Home":
            self._render_bottom()

        self.status_message.set("Processing your command…")

        self._voice_last_command = command
        self._voice_schedule_processing_hint(command)

        # Keep wake listener active during Processing so mic is never locked
        if self.continuous_listening and not self._audio_busy and not self.dictation_mode:
            self.after(250, self.wake_word.start)

        threading.Thread(
            target=self._execute_real_pipeline,
            args=(command,),
            daemon=True
        ).start()

    # =====================================
    # SECURITY CONFIRMATION
    # =====================================

    def request_delete_confirmation(self, item_name):
        result = {"confirmed": False}
        finished = threading.Event()

        def show_dialog():
            try:
                result["confirmed"] = messagebox.askyesno(
                    "Security Confirmation",
                    (
                        "Are you sure you want to delete "
                        f"this item?\n\n{item_name}"
                    ),
                    parent=self
                )
            finally:
                finished.set()

        self.after(0, show_dialog)

        if not finished.wait(timeout=120):
            return False

        return result["confirmed"]

    # =====================================
    # PIPELINE HELPERS
    # =====================================

    def _format_execution_result(self, result):
        if not isinstance(result, dict):
            return str(result)

        if result.get("needs_clarification") or result.get("needs_confirmation"):
            return str(result.get("message", "Please clarify your choice."))

        message = result.get("message", "")
        details = result.get("results", [])

        if not isinstance(details, list) or not details:
            return str(message or result)

        lines = []
        for index, item in enumerate(details, start=1):
            if isinstance(item, dict):
                item_message = item.get("message", item.get("error", str(item)))
                item_success = item.get("success")
                mark = (
                    "✓" if item_success is True
                    else "✗" if item_success is False
                    else "•"
                )
                lines.append(f"{mark} {index}. {item_message}")
            else:
                lines.append(f"• {index}. {item}")

        return "\n".join(lines)

    # =====================================
    # VOICE DICTATION
    # =====================================

    def _begin_dictation(self, file_name, parent_folder=None):
        if not isinstance(file_name, str) or not file_name.strip():
            self._result_screen(False, "Please provide a filename for writing in Notepad.")
            return

        ok_open, resolved, msg = self.execution.open_notepad_for_dictation(
            file_name, parent_folder=parent_folder
        )
        if not ok_open or resolved is None:
            self._result_screen(False, msg)
            return

        self._clear_followup_context()
        self.dictation_mode = True
        self.dictation_paused = False
        self.dictation_file_name = resolved.name
        self.dictation_buffer = ""
        self.ui_state = "idle"
        self.command_var.set("")
        self._active_spoken_text = ""

        self.notice = None
        self.status_message.set(f"Dictating in Notepad: {resolved.name}")
        self._render_bottom()
        self.start_listening(followup=False)

    # =====================================
    # GROQ + EXECUTION PIPELINE
    # =====================================

    def _execute_real_pipeline(self, command):
        needs_clarification = False
        spoken_override = None
        structured_json = None
        success = False
        message = ""

        try:
            effective_command = self._build_contextual_command(command)

            print(f"\n[Pipeline] Processing command: {command}", flush=True)
            if effective_command != command:
                print(f"[Pipeline] Contextualized prompt:\n{effective_command}", flush=True)

            active_items = self.execution.get_active_directory_items()
            structured_json = self.command_engine.understand(
                effective_command,
                active_items=active_items,
            )

            print("[Pipeline] Understanding Output:", structured_json, flush=True)

            if not isinstance(structured_json, dict):
                raise ValueError("Command understanding returned invalid command data.")

            actions = structured_json.get("actions") or []
            spoken_override = structured_json.get("spoken_feedback")

            if structured_json.get("needs_clarification"):
                success = False
                needs_clarification = True
                message = structured_json.get("response_text", "Please clarify your command.")
                status = "Needs Clarification"

            elif (
                structured_json.get("intent") == "conversational_response"
                and not actions
            ):
                success = True
                message = structured_json.get("response_text") or "How can I help?"
                spoken_override = structured_json.get("spoken_feedback") or message
                self._voice_last_speak_success = True
                status = "Success"

            elif (
                structured_json.get("intent") == "unknown"
                and not actions
            ):
                success = False
                message = structured_json.get("response_text", "I didn't catch that clearly. Please repeat.")
                status = "Failed"

            elif actions and not all(
                isinstance(action, dict)
                and action.get("intent")
                and action.get("intent") != "unknown"
                for action in actions
            ):
                success = False
                message = "One or more actions could not be understood. Please repeat the command."
                status = "Failed"

            elif structured_json.get("intent") == "start_dictation":
                file_name = structured_json.get("file_name") or structured_json.get("target")
                parent_folder = structured_json.get("parent_folder")
                print("[Pipeline] Starting Notepad voice dictation.", flush=True)
                self._voice_last_status = "Success"
                self._voice_last_speak_success = True
                self.after(0, self._add_history, command, "Success")
                self.after(0, self._begin_dictation, file_name, parent_folder)
                return

            else:
                top_intent = structured_json.get("intent")
                if top_intent not in ("confirm_action", "select_search_result"):
                    if getattr(self.execution, "pending_confirmation_payload", None) is not None:
                        self.execution.clear_pending_confirmation()
                    if getattr(self.execution, "last_search_candidates", None):
                        self.execution._sync_pending_candidates([])

                print("[Pipeline] Sending command to LinuxExecutor...", flush=True)

                result = self.execution.execute_actions(
                    structured_json,
                    confirm_callback=self.request_delete_confirmation,
                    speak_feedback=False
                )

                print("[Pipeline] Execution Result:", repr(result), flush=True)

                if not isinstance(result, dict):
                    raise TypeError(
                        "LinuxExecutor returned an invalid result: "
                        f"{type(result).__name__}"
                    )

                has_pending = bool(getattr(self.execution, "last_search_candidates", None))
                if hasattr(self.command_engine, "set_pending_file_selection"):
                    self.command_engine.set_pending_file_selection(
                        has_pending,
                        getattr(self.execution, "last_search_candidates", []),
                        operation=getattr(self.execution, "pending_operation", None),
                        extra={
                            k: v for k, v in getattr(self.execution, "pending_extra", {}).items()
                            if k != "confirm_callback"
                        }
                    )

                if result.get("needs_confirmation"):
                    success = False
                    needs_clarification = True
                    message = self._format_execution_result(result)
                    spoken_override = message if len(message) <= 140 else "متأكدة إنك عايزة تكملي العملية دي؟ قولي موافقة أو إلغاء."
                    self.command_engine.set_pending_clarification(
                        command,
                        message,
                        partial_intent=structured_json.get("intent"),
                    )
                    status = "Needs Confirmation"
                elif result.get("needs_clarification"):
                    success = False
                    needs_clarification = True
                    message = self._format_execution_result(result)
                    spoken_override = message if len(message) <= 140 else "لقيت أكتر من اختيار، اختاري اللي عايزاه من القائمة."
                    self.command_engine.set_pending_clarification(
                        command,
                        message,
                        partial_intent=structured_json.get("intent"),
                        candidates=result.get("pending_candidates"),
                    )
                    status = "Needs Clarification"
                else:
                    success = bool(result.get("success", False))
                    message = self._format_execution_result(result)
                    if result.get("spoken_summary"):
                        spoken_override = result["spoken_summary"]
                    self._voice_last_speak_success = True

                    if not message:
                        message = (
                            "Command execution completed."
                            if success
                            else "The command could not be executed."
                        )

                    status = "Success" if success else "Failed"

                    if success and hasattr(self.command_engine, "record_execution_outcome"):
                        self.command_engine.record_execution_outcome(command, structured_json, success)

        except Exception as error:
            print("\n[Pipeline Exception]", flush=True)
            traceback.print_exc()
            success = False
            needs_clarification = False
            message = f"Execution error: {error}"
            status = "Failed"

        if success or needs_clarification:
            self._last_context_command = command
            self._last_context_json = structured_json
            self._last_context_result = message
            self._last_context_expires_at = time.monotonic() + FOLLOWUP_WINDOW_SECONDS + 3.0
        self._is_followup_turn = False

        print(f"[Pipeline] Final Status: {status}", flush=True)

        self._voice_last_status = status
        self.after(0, self._add_history, command, status)
        self.after(0, self._result_screen, success, message, needs_clarification, spoken_override)

    # =====================================
    # RESULT
    # =====================================

    def _result_screen(self, success, message, needs_clarification=False, spoken_override=None):
        self.ui_state = "idle"

        self._voice_announce_result(success, message, spoken_override=spoken_override)

        queued = self._queued_command
        self._queued_command = None
        if queued and not needs_clarification:
            self.command_var.set(queued)
            self.submit_command()
            return

        if needs_clarification:
            self.notice = {
                "ok": False,
                "clarification": True,
                "title": "في انتظار ردك",
                "message": message,
            }
            self.status_message.set("Listening for your answer…")
            self.command_var.set("")

            if self.current_page == "Home":
                self._render_bottom()

            self.after(1200, self._resume_listening)
            return

        self.notice = {
            "ok": success,
            "clarification": False,
            "title": "Done!" if success else "Something Went Wrong",
            "message": message,
        }

        self.status_message.set("How Can I Help You Today ?")
        self.command_var.set("")

        if self.current_page == "Home":
            self._render_bottom()

        if self.continuous_listening and not self._closing:
            self.after(1800, self._resume_listening)

    # =====================================
    # HISTORY
    # =====================================

    def _add_history(self, command, status):
        self.history.insert(
            0,
            {
                "command": command,
                "time": datetime.now().strftime("%I:%M %p"),
                "status": status
            }
        )

    def _history_page(self):
        P = self.P

        tk.Label(self.content, text="Command History", fg=P["text"],
                 bg=P["bg"], font=self.f(22, "bold")).pack(anchor="w", pady=(6, 14))

        top = tk.Frame(self.content, bg=P["bg"])
        top.pack(fill="x", pady=(0, 10))

        tk.Label(top, text="Recent commands", fg=P["muted"], bg=P["bg"],
                 font=self.f(10)).pack(side="left")

        self._btn(top, "▤  Clear History", self.clear_history, 150, 36,
                  P["bg"], fill=P["card"], hover=P["hover"], fg=P["text"],
                  outline=P["line"], radius=12, size=10,
                  weight="normal").pack(side="right")

        table = tk.Frame(self.content, bg=P["bg"])
        table.pack(fill="both", expand=True)

        header = tk.Frame(table, bg=P["card"], highlightthickness=1,
                          highlightbackground=P["line"])
        header.pack(fill="x", pady=(0, 6))

        for label, width in (("Command", 1), ("Time", 12), ("Status", 12)):
            tk.Label(
                header,
                text=label,
                bg=P["card"],
                fg=P["muted"],
                anchor="w",
                padx=12,
                pady=9,
                width=width,
                font=self.f(10, "bold")
            ).pack(
                side="left",
                fill="x",
                expand=(label == "Command")
            )

        if not self.history:
            tk.Label(
                table,
                text="No commands yet",
                bg=P["bg"],
                fg=P["muted"],
                font=self.f(11)
            ).pack(pady=35)

        for item in self.history:
            row = tk.Frame(table, bg=P["card"], highlightthickness=1,
                           highlightbackground=P["line"])
            row.pack(fill="x", pady=3)

            raw_cmd = str(item["command"] or "")
            is_cmd_ar = bool(_ARABIC_CHAR_RE.search(raw_cmd))
            tk.Label(
                row,
                text="◉  " + format_arabic_display(raw_cmd, max_line_chars=65),
                bg=P["card"],
                fg=P["text"],
                anchor="e" if is_cmd_ar else "w",
                justify="right" if is_cmd_ar else "left",
                padx=12,
                pady=10,
                font=self.f(11)
            ).pack(
                side="left",
                fill="x",
                expand=True
            )

            tk.Label(
                row,
                text=item["time"],
                bg=P["card"],
                fg=P["muted"],
                width=12,
                font=self.f(10)
            ).pack(side="left")

            ok = item["status"] == "Success"
            mark = (
                "✓" if ok
                else "×" if item["status"] == "Failed"
                else "?"
            )

            tk.Label(
                row,
                text=mark,
                bg=P["card"],
                fg=GREEN if ok else (
                    RED if item["status"] == "Failed" else ORANGE
                ),
                width=5,
                font=self.f(15, "bold")
            ).pack(side="right")

    def clear_history(self):
        if messagebox.askyesno(
            "Clear History",
            "Delete all command history?",
            parent=self
        ):
            self.history.clear()
            self.show_page("History")

    # =====================================
    # SETTINGS
    # =====================================

    def _settings_page(self):
        P = self.P

        tk.Label(self.content, text="Settings", fg=P["text"], bg=P["bg"],
                 font=self.f(22, "bold")).pack(anchor="w", pady=(6, 14))

        panel = tk.Frame(self.content, bg=P["bg"])
        panel.pack(fill="x")

        self._setting_row(panel, "◎", "Language", self._language_control)
        self._setting_row(panel, "◖", "Voice Feedback", self._sound_control)
        self._setting_row(panel, "◇", "Confirmation before action",
                          self._confirmation_control)
        self._setting_row(panel, "☼", "Mode", self._mode_control)

    @staticmethod
    def _settings_file_path():
        return Path.home() / ".config" / "voxy" / "settings.json"

    def _load_voice_settings(self):
        import json
        try:
            path = self._settings_file_path()
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_voice_settings(self):
        import json
        try:
            path = self._settings_file_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if path.exists():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(existing, dict):
                        data = existing
                except Exception:
                    pass
            data["voice_feedback"] = bool(self.sound_feedback)
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as error:
            print("[Settings] could not persist settings:", repr(error), flush=True)

    def _setting_row(self, parent, icon, title, control_builder):
        P = self.P

        row = tk.Frame(parent, bg=P["card"], highlightthickness=1,
                       highlightbackground=P["line"])
        row.pack(fill="x", pady=5, ipady=4)

        tk.Label(row, text=icon, bg=P["card"], fg=ORANGE,
                 font=self.f(15), width=3).pack(side="left", padx=(8, 2),
                                                pady=8)

        tk.Label(row, text=title, bg=P["card"], fg=P["text"],
                 font=self.f(12), anchor="w").pack(side="left", fill="x",
                                                   expand=True, pady=10)

        control_builder(row)

    def _language_control(self, row):
        P = self.P

        menu = tk.OptionMenu(row, self.language, "English", "Arabic")
        menu.configure(
            bg=P["field"],
            fg=P["text"],
            activebackground=ORANGE,
            activeforeground="white",
            highlightthickness=1,
            highlightbackground=P["line"],
            bd=0,
            relief="flat",
            width=10,
            font=self.f(11)
        )
        menu["menu"].configure(
            bg=P["field"],
            fg=P["text"],
            activebackground=ORANGE,
            activeforeground="white"
        )
        menu.pack(side="right", padx=14, pady=6)

    def _sound_control(self, row):
        Switch(
            row, self.sound_feedback,
            lambda: self._set_sound(not self.sound_feedback),
            self.P["card"], self.P["line"]
        ).pack(side="right", padx=16)

    def _set_sound(self, value):
        self.sound_feedback = bool(value)
        self._vf("set_voice_enabled", self.sound_feedback)
        self._save_voice_settings()
        self.show_page("Settings")

    def _confirmation_control(self, row):
        Switch(
            row, self.confirm_before_action,
            lambda: self._set_confirmation(not self.confirm_before_action),
            self.P["card"], self.P["line"]
        ).pack(side="right", padx=16)

    def _set_confirmation(self, value):
        self.confirm_before_action = value
        self.show_page("Settings")

    def _mode_control(self, row):
        self._theme_toggle(row).pack(side="right", padx=12, pady=6)


if __name__ == "__main__":
    app = VoxyApp()
    app.mainloop()




