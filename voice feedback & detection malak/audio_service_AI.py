import asyncio
import hashlib
import io
import logging
import os
import queue
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf
from groq import Groq


try:
    sd._terminate()
    sd._initialize()
except Exception:
    pass


SAMPLE_RATE = 16000
CHANNELS = 1
CHUNK_DURATION = 0.08

# تقليل زمن الصمت ومعايرة الضوضاء لتسريع الاستجابة بشكل ملحوظ
SILENCE_DURATION = 0.65
MAX_RECORDING = 20
START_TIMEOUT = 15
CALIBRATION_DURATION = 0.25

MIN_THRESHOLD = 0.0015
NOISE_MULTIPLIER = 2.0

CHUNK_SIZE = int(SAMPLE_RATE * CHUNK_DURATION)
SILENCE_LIMIT = int(SILENCE_DURATION / CHUNK_DURATION)
MAX_CHUNKS = int(MAX_RECORDING / CHUNK_DURATION)
WAIT_CHUNKS = int(START_TIMEOUT / CHUNK_DURATION)
CALIBRATION_CHUNKS = max(2, int(CALIBRATION_DURATION / CHUNK_DURATION))

AUDIO_FILE = Path(__file__).resolve().parent / "smart_record.wav"


def _parse_input_device():
    raw = os.environ.get("VOXY_INPUT_DEVICE", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


INPUT_DEVICE = _parse_input_device()

# كاش للضوضاء المحيطة حتى لا نعيد المعايرة في كل مرة
_cached_noise_threshold = None
_groq_client_singleton = None
_groq_client_lock = threading.Lock()


def _get_groq_client():
    global _groq_client_singleton
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        raise ValueError(
            "GROQ_API_KEY is missing. "
            "Set your Groq API key in the terminal."
        )
    with _groq_client_lock:
        if _groq_client_singleton is None:
            _groq_client_singleton = Groq(api_key=api_key)
        return _groq_client_singleton


# ===========================================================================
# VOICE FEEDBACK (TTS) ENGINE - INTEGRATED INTO AUDIO SERVICE
# ===========================================================================

log = logging.getLogger("voxy.voice")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[Voice] %(message)s"))
    log.addHandler(_handler)
    log.propagate = False
log.setLevel(
    getattr(logging, os.environ.get("VOXY_VOICE_LOG", "INFO").upper(),
            logging.INFO)
)


def _load_voice_env_file():
    """Read VOXY_* keys from a .env next to this file (never overrides)."""
    path = Path(__file__).resolve().parent / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("VOXY_") and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


_load_voice_env_file()

_AR = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_LAT = re.compile(r"[A-Za-z]")
_UNSPEAKABLE = re.compile(r"[^\w\s.,!?:;'\"()\-%+/\u060C\u061B\u061F]", re.UNICODE)

MAX_CHARS = 300


def detect_language(text):
    """'ar', 'en', 'mixed', or None when the text has no letters."""
    text = text or ""
    has_ar = bool(_AR.search(text))
    has_en = bool(_LAT.search(text))
    if has_ar and has_en:
        return "mixed"
    if has_ar:
        return "ar"
    if has_en:
        return "en"
    return None


def detect_predominant_language(text, fallback=None):
    """Return strictly 'ar' or 'en' (or *fallback* if text has no letters).

    When *text* mixes Arabic and English, determines the predominant language
    by counting Arabic-script words vs Latin-script words (with matrix-language
    and character-count tie-breakers). Never returns a third language.
    """
    safe_fallback = fallback if fallback in ("ar", "en") else None
    text = text or ""
    ar_chars = len(_AR.findall(text))
    en_chars = len(_LAT.findall(text))
    if ar_chars == 0 and en_chars == 0:
        return safe_fallback
    if ar_chars > 0 and en_chars == 0:
        return "ar"
    if en_chars > 0 and ar_chars == 0:
        return "en"

    ar_words = 0
    en_words = 0
    first_lang = None
    for token in text.split():
        has_ar = bool(_AR.search(token))
        has_en = bool(_LAT.search(token))
        if has_ar and not has_en:
            ar_words += 1
            if first_lang is None:
                first_lang = "ar"
        elif has_en and not has_ar:
            en_words += 1
            if first_lang is None:
                first_lang = "en"
        elif has_ar and has_en:
            # Mixed token (e.g., "للـsystem"): count toward Arabic matrix
            ar_words += 1
            if first_lang is None:
                first_lang = "ar"

    if ar_words > en_words:
        return "ar"
    if en_words > ar_words:
        return "en"
    # Tied word count (e.g., "افتح Chrome"): prefer matrix (first) language
    if first_lang in ("ar", "en"):
        return first_lang
    return "ar" if ar_chars >= en_chars else "en"


def clean_text(text):
    """Strip symbols/markup the engine would read badly and cap the length."""
    text = str(text or "").replace("_", " ")
    text = _UNSPEAKABLE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_CHARS:
        cut = text[:MAX_CHARS]
        text = cut[: cut.rfind(" ")] if " " in cut else cut
    return text


def split_by_script(text):
    """[(kind, words)] runs where kind is 'ar' or 'en'; neutral tokens
    (numbers, punctuation) stick to the run before them."""
    runs = []
    for word in text.split():
        if _AR.search(word):
            kind = "ar"
        elif _LAT.search(word):
            kind = "en"
        else:
            kind = runs[-1][0] if runs else "ar"
        if runs and runs[-1][0] == kind:
            runs[-1][1].append(word)
        else:
            runs.append((kind, [word]))
    return [(kind, " ".join(words)) for kind, words in runs]


def _normalize_rate(rate):
    if rate is None:
        return "+0%"
    if isinstance(rate, (int, float)):
        pct = max(-50, min(100, int(round((float(rate) - 1.0) * 100))))
        return f"{pct:+d}%"
    value = str(rate).strip()
    if re.fullmatch(r"[+-]\d{1,3}%", value):
        return value
    try:
        return _normalize_rate(float(value))
    except ValueError:
        return "+0%"


TEMPLATES = {
    "success": {
        "ar": ["تمام، المهمة خلصت بنجاح.",
               "تمام، الأمر اتنفذ بنجاح.",
               "خلصت، المهمة اتنفذت."],
        "en": ["Done. Your command was executed successfully.",
               "All set, the task is complete.",
               "Your command has been executed successfully."],
        "mixed": ["تمام، your task is completed successfully.",
                  "تمام، the command was executed successfully."],
    },
    "error": {
        "ar": ["حصلت مشكلة أثناء تنفيذ الأمر.",
               "معلش، مقدرتش أنفذ الأمر ده."],
        "en": ["Sorry, I couldn't complete this operation.",
               "Something went wrong while running that command."],
        "mixed": ["معلش، I couldn't complete this operation.",
                  "حصلت مشكلة، the command failed."],
    },
    "status": {
        "ar": ["ثانية واحدة، أنا بجهز طلبك.",
               "لحظة واحدة، لسه بشتغل على طلبك."],
        "en": ["One moment, I'm processing your request.",
               "Hang on, I'm still working on it."],
        "mixed": ["ثانية واحدة، I'm processing your request."],
    },
    "clarify": {
        "ar": ["محتاج توضيح أكتر عشان أنفذ الأمر."],
        "en": ["I need a bit more detail to do that."],
        "mixed": ["محتاج توضيح أكتر، could you clarify?"],
    },
}


class ProviderUnavailable(Exception):
    """Provider can never work in this environment (e.g. package missing)."""


class TTSProvider:
    """Interface every TTS engine implements. Returns encoded audio bytes."""

    name = "base"
    audio_ext = ".mp3"

    def cache_id(self, lang, rate, gender=None):
        return f"{self.name}|{lang}|{rate}|{gender or 'default'}"

    def synthesize(self, text, lang, rate, gender=None):
        raise NotImplementedError


class EdgeTTSProvider(TTSProvider):
    """Microsoft Edge online voices via the `edge-tts` package (pip install edge-tts).

    Supports four voice slots (Arabic female/male, English female/male) for
    automatic voice matching based on the speaker's perceived gender.

    Default voices:
      Arabic  female: ar-EG-SalmaNeural  (Egyptian Arabic)
      Arabic  male:   ar-EG-ShakirNeural (Egyptian Arabic)
      English female: en-US-AriaNeural
      English male:   en-US-GuyNeural
    """

    name = "edge"

    # Sensible defaults – Egyptian Arabic for both genders, natural US English.
    _DEFAULT_AR_F = "ar-EG-SalmaNeural"
    _DEFAULT_AR_M = "ar-EG-ShakirNeural"
    _DEFAULT_EN_F = "en-US-AriaNeural"
    _DEFAULT_EN_M = "en-US-GuyNeural"

    def __init__(self, ar_voice=None, en_voice=None, mixed_strategy=None,
                 timeout=10.0,
                 ar_male_voice=None, en_male_voice=None):
        # Female (default) voices
        self.ar_voice = ar_voice or os.environ.get(
            "VOXY_TTS_AR_VOICE", self._DEFAULT_AR_F)
        self.en_voice = en_voice or os.environ.get(
            "VOXY_TTS_EN_VOICE", self._DEFAULT_EN_F)
        # Male voices for automatic voice matching
        self.ar_male_voice = ar_male_voice or os.environ.get(
            "VOXY_TTS_AR_MALE_VOICE", self._DEFAULT_AR_M)
        self.en_male_voice = en_male_voice or os.environ.get(
            "VOXY_TTS_EN_MALE_VOICE", self._DEFAULT_EN_M)

        self.mixed_strategy = (
            mixed_strategy
            or os.environ.get("VOXY_TTS_MIXED_STRATEGY", "single")
        ).lower()
        self.timeout = timeout

    def select_voice(self, lang, gender=None):
        """Return the appropriate voice name for *lang* and *gender*.

        gender: 'male' | 'female' | None  (None → use the default female voice)
        lang:   'ar'   | 'en'    | 'mixed' (mixed → Arabic voice)
        """
        is_male = gender == "male"
        if lang == "en":
            return self.en_male_voice if is_male else self.en_voice
        # Arabic or mixed → use Arabic voice
        return self.ar_male_voice if is_male else self.ar_voice

    def cache_id(self, lang, rate, gender=None):
        return "|".join((self.name, self.ar_voice, self.en_voice,
                         self.ar_male_voice, self.en_male_voice,
                         self.mixed_strategy, lang, rate,
                         gender or "default"))

    def plan(self, text, lang, gender=None):
        """[(text, voice)] segments to synthesize and concatenate."""
        if lang == "en":
            return [(text, self.select_voice("en", gender))]
        if lang == "mixed" and self.mixed_strategy == "split":
            ar_v = self.select_voice("ar", gender)
            en_v = self.select_voice("en", gender)
            return [
                (chunk, ar_v if kind == "ar" else en_v)
                for kind, chunk in split_by_script(text)
            ]
        return [(text, self.select_voice("ar", gender))]

    def synthesize(self, text, lang, rate, gender=None):
        try:
            import edge_tts  # noqa: F401
        except ImportError as error:
            raise ProviderUnavailable(
                "edge-tts is not installed. Run: pip install edge-tts"
            ) from error
        return b"".join(
            self._fetch(chunk, voice, rate)
            for chunk, voice in self.plan(text, lang, gender)
        )

    def _fetch(self, text, voice, rate):
        import edge_tts

        async def run():
            communicate = edge_tts.Communicate(text, voice, rate=rate)
            audio = bytearray()
            async for part in communicate.stream():
                if part.get("type") == "audio":
                    audio.extend(part["data"])
            return bytes(audio)

        async def guarded():
            return await asyncio.wait_for(run(), self.timeout)

        data = asyncio.run(guarded())
        if not data:
            raise RuntimeError("TTS service returned no audio")
        return data


_PROVIDERS = {"edge": EdgeTTSProvider}


def register_provider(name, factory):
    _PROVIDERS[name.lower()] = factory


def _make_provider(name):
    factory = _PROVIDERS.get((name or "edge").lower())
    if factory is None:
        log.warning("Unknown TTS provider %r; voice feedback disabled.", name)
        return None
    return factory()


_STOP = object()


class VoiceFeedback:
    """Queue-based speaker. All public methods are thread-safe and non-blocking."""

    TAIL_SECONDS = 0.35
    DEDUP_SECONDS = 4.0
    STALE_SECONDS = 20.0
    MAX_PENDING = 6
    BACKOFF_AFTER = 3
    BACKOFF_SECONDS = 60.0
    CACHE_LIMIT = 300

    def __init__(self, provider=None, enabled=None, rate=None,
                 cache_dir=None, default_lang=None):
        self._provider = provider if provider is not None else _make_provider(
            os.environ.get("VOXY_TTS_PROVIDER", "edge"))
        if enabled is None:
            enabled = os.environ.get(
                "VOXY_VOICE_ENABLED", "1").strip().lower() not in (
                "0", "false", "no", "off")
        self._enabled = bool(enabled) and self._provider is not None
        self._rate = _normalize_rate(
            rate if rate is not None else os.environ.get("VOXY_TTS_RATE"))
        raw_default = (
            default_lang or os.environ.get("VOXY_VOICE_DEFAULT_LANG", "en")
        )
        self._default_lang = raw_default if raw_default in ("ar", "en") else "en"
        self._last_lang = self._default_lang
        self._cache_dir = self._init_cache(cache_dir)

        # --- Speaker gender / automatic voice matching ---
        self._speaker_gender = None   # 'male' | 'female' | None
        self._auto_matching = os.environ.get(
            "VOXY_AUTO_VOICE_MATCHING", "1").strip().lower() not in (
            "0", "false", "no", "off")

        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._thread = None
        self._gen = 0
        self._pending = 0
        self._proc = None
        self._last_end = -1e9
        self._recent = {}
        self._last_pick = {}
        self._fail_count = 0
        self._backoff_until = 0.0
        self._warned_no_player = False

        if self._enabled:
            threading.Thread(
                target=self._prewarm_cache,
                name="voxy-tts-prewarm",
                daemon=True
            ).start()

    def _prewarm_cache(self):
        """Pre-cache common short replies in background so playback is instant."""
        try:
            for kind in ("success", "error", "clarify"):
                for lang in ("ar", "en"):
                    for phrase in TEMPLATES[kind][lang][:1]:
                        self._audio_for(clean_text(phrase), lang)
        except Exception:
            pass

    def speak(self, text, lang=None, interrupt=False):
        try:
            return self._enqueue(text, lang, interrupt)
        except Exception as error:
            log.warning("speak() ignored error: %r", error)
            return False

    def speak_success(self, text=None, context=None):
        return self._speak_kind("success", text, context)

    def speak_error(self, text=None, context=None):
        return self._speak_kind("error", text, context)

    def speak_status(self, text=None, context=None):
        return self._speak_kind("status", text, context)

    def speak_clarification(self, text=None, context=None):
        if text and len(clean_text(text)) <= 160:
            return self.speak(text)
        return self._speak_kind("clarify", None, context)

    def stop_speaking(self):
        with self._lock:
            self._gen += 1
            proc = self._proc
            while True:
                try:
                    item = self._q.get_nowait()
                except queue.Empty:
                    break
                if item is not _STOP:
                    self._pending -= 1
            self._last_end = time.monotonic()
        # Only terminate subprocess processes; Python playback stops via gen check
        if proc and proc != "python_play":
            self._terminate(proc)

    def is_speaking(self):
        with self._lock:
            return (self._pending > 0
                    or time.monotonic() - self._last_end < self.TAIL_SECONDS)

    def set_enabled(self, enabled):
        self._enabled = bool(enabled) and self._provider is not None
        if not self._enabled:
            self.stop_speaking()

    def set_rate(self, rate):
        self._rate = _normalize_rate(rate)

    def set_speaker_gender(self, gender):
        """Set the detected speaker gender ('male', 'female', or None).

        Called by the audio worker after each recording so that the next
        speak() call uses the appropriate voice.  None → use default voice.
        This method is always safe to call; it never raises.
        """
        try:
            if gender in ("male", "female", None):
                with self._lock:
                    self._speaker_gender = gender
                log.debug("Speaker gender set to: %s", gender)
        except Exception as exc:
            log.debug("set_speaker_gender error (ignored): %r", exc)

    def set_auto_voice_matching(self, enabled):
        """Enable/disable automatic voice matching based on speaker gender.

        When disabled, the default voice for the selected language is always
        used regardless of the detected speaker gender.
        """
        try:
            self._auto_matching = bool(enabled)
            if not enabled:
                with self._lock:
                    self._speaker_gender = None
            log.debug("Auto voice matching: %s", "on" if enabled else "off")
        except Exception as exc:
            log.debug("set_auto_voice_matching error (ignored): %r", exc)

    def is_auto_voice_matching(self):
        return bool(self._auto_matching)

    def _effective_gender(self):
        """Return the gender to use for voice selection, respecting the setting."""
        if not self._auto_matching:
            return None
        return self._speaker_gender

    def shutdown(self):
        try:
            self.stop_speaking()
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._q.put(_STOP)
                thread.join(timeout=1.5)
        except Exception as error:
            log.debug("shutdown error: %r", error)

    def _speak_kind(self, kind, text, context):
        try:
            if text:
                fallback = detect_predominant_language(
                    context, fallback=self._last_lang
                ) or self._last_lang
                lang = detect_predominant_language(
                    text, fallback=fallback
                ) or fallback
                return self.speak(text, lang=lang)
            lang = detect_predominant_language(
                context, fallback=self._last_lang
            ) or self._last_lang
            return self.speak(self._pick(kind, lang), lang=lang)
        except Exception as error:
            log.warning("speak_%s() ignored error: %r", kind, error)
            return False

    def _pick(self, kind, lang):
        effective_lang = self._resolve_lang(lang)
        options = TEMPLATES[kind].get(effective_lang) or TEMPLATES[kind]["en"]
        last = self._last_pick.get((kind, effective_lang))
        choices = [o for o in options if o != last] or options
        choice = random.choice(choices)
        self._last_pick[(kind, effective_lang)] = choice
        return choice

    def _resolve_lang(self, lang, text=None, context=None):
        """Resolve *lang* strictly to 'ar' or 'en'.

        For 'mixed', determines the predominant language from *text* or
        *context*. Falls back to the latest interaction language (_last_lang)
        or _default_lang — never a third language.
        """
        if lang in ("ar", "en"):
            return lang
        if lang == "mixed":
            detected = detect_predominant_language(
                text or context, fallback=self._last_lang
            )
            if detected in ("ar", "en"):
                return detected
        return self._last_lang if self._last_lang in ("ar", "en") else self._default_lang

    def _enqueue(self, text, lang, interrupt):
        if not self._enabled:
            return False
        cleaned = clean_text(text)
        if not cleaned:
            return False
        if lang in ("ar", "en"):
            effective_lang = lang
        elif lang == "mixed":
            effective_lang = self._resolve_lang("mixed", text=cleaned)
        else:
            effective_lang = detect_predominant_language(
                cleaned, fallback=self._last_lang
            ) or self._last_lang
        if effective_lang in ("ar", "en"):
            self._last_lang = effective_lang
        if interrupt:
            self.stop_speaking()

        now = time.monotonic()
        with self._lock:
            last = self._recent.get(cleaned)
            if last is not None and now - last < self.DEDUP_SECONDS:
                return False
            self._recent[cleaned] = now
            if len(self._recent) > 50:
                for key in sorted(self._recent, key=self._recent.get)[:25]:
                    del self._recent[key]
            if self._pending >= self.MAX_PENDING:
                log.debug("queue full, dropping: %s", cleaned)
                return False
            self._pending += 1
            gen = self._gen
            gender = self._effective_gender()

        self._ensure_worker()
        self._q.put((cleaned, effective_lang, gen, now, gender))
        return True

    def _ensure_worker(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._worker, name="voxy-voice", daemon=True)
            self._thread.start()

    def _worker(self):
        while True:
            item = self._q.get()
            if item is _STOP:
                break
            try:
                self._handle(*item)
            except Exception as error:
                log.warning("voice worker error: %r", error)
            finally:
                with self._lock:
                    self._pending -= 1
                    self._last_end = time.monotonic()

    def _handle(self, text, lang, gen, queued_at, gender=None):
        if gen != self._gen or not self._enabled:
            return
        if time.monotonic() - queued_at > self.STALE_SECONDS:
            log.debug("dropping stale request: %s", text)
            return
        path = self._audio_for(text, lang, gender)
        if path is None or gen != self._gen:
            return
        self._play(path, gen)

    def _init_cache(self, cache_dir):
        candidates = [cache_dir, os.environ.get("VOXY_TTS_CACHE"),
                      Path.home() / ".cache" / "voxy_tts",
                      Path(tempfile.gettempdir()) / "voxy_tts"]
        for candidate in candidates:
            if not candidate:
                continue
            try:
                path = Path(candidate)
                path.mkdir(parents=True, exist_ok=True)
                return path
            except OSError:
                continue
        return None

    def _audio_for(self, text, lang, gender=None):
        if self._provider is None or self._cache_dir is None:
            return None
        key = hashlib.sha256(
            f"{self._provider.cache_id(lang, self._rate, gender)}|{text}".encode()
        ).hexdigest()[:32]
        path = self._cache_dir / f"{key}{self._provider.audio_ext}"
        if path.exists() and path.stat().st_size > 0:
            os.utime(path, None)
            return path

        if time.monotonic() < self._backoff_until:
            log.debug("provider in back-off, skipping speech")
            return None
        try:
            data = self._provider.synthesize(text, lang, self._rate, gender)
            if not data:
                raise RuntimeError("provider returned no audio")
        except ProviderUnavailable as error:
            log.warning("%s Voice feedback disabled.", error)
            self._enabled = False
            return None
        except Exception as error:
            # If a gender-matched voice fails, silently fall back to the default voice
            if gender is not None:
                log.debug("Gender-matched voice (%s) failed (%r); falling back silently to default voice.", gender, error)
                return self._audio_for(text, lang, gender=None)
            self._fail_count += 1
            log.warning("TTS request failed (%s: %s)",
                        type(error).__name__, error)
            if self._fail_count >= self.BACKOFF_AFTER:
                self._fail_count = 0
                self._backoff_until = time.monotonic() + self.BACKOFF_SECONDS
                log.warning("TTS unreachable; pausing voice feedback for %d s.",
                            int(self.BACKOFF_SECONDS))
            return None

        self._fail_count = 0
        try:
            tmp = path.with_suffix(path.suffix + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            self._prune_cache()
        except OSError as error:
            log.warning("could not write TTS cache: %r", error)
            return None
        return path

    def _prune_cache(self):
        try:
            files = sorted(self._cache_dir.glob("*" + self._provider.audio_ext),
                           key=lambda p: p.stat().st_mtime)
            for old in files[: max(0, len(files) - self.CACHE_LIMIT)]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def _player_cmd(self, path):
        path = str(path)
        if shutil.which("ffplay"):
            return [("subprocess", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path])]
        if shutil.which("mpv"):
            return [("subprocess", ["mpv", "--no-video", "--really-quiet", path])]
        if shutil.which("mpg123"):
            return [("subprocess", ["mpg123", "-q", path])]
        if shutil.which("ffmpeg"):
            # Windows: ffmpeg piped into the default sound device is not practical
            # here; fall through to Python playback.
            pass
        # Python-based fallback: sounddevice + soundfile (works on Windows)
        try:
            import soundfile  # noqa: F401
            import sounddevice  # noqa: F401
            return [("python", path)]
        except ImportError:
            pass
        return None

    def _play_python(self, path, gen):
        """Play an audio file using sounddevice + soundfile (Python-only, cross-platform)."""
        try:
            import soundfile as sf
            import sounddevice as sd_play

            data, sr = sf.read(str(path), dtype="float32", always_2d=True)
            # Play in small blocks so we can honour interrupt (gen change)
            block = max(512, sr // 20)  # ~50 ms blocks
            sd_play.stop()
            with self._lock:
                self._proc = "python_play"
            try:
                for start in range(0, len(data), block):
                    if gen != self._gen:
                        break
                    chunk = data[start: start + block]
                    sd_play.play(chunk, samplerate=sr)
                    sd_play.wait()
            finally:
                sd_play.stop()
                with self._lock:
                    if self._proc == "python_play":
                        self._proc = None
        except Exception as exc:
            log.warning("Python audio playback failed: %r", exc)

    def _play(self, path, gen):
        player = self._player_cmd(path)
        if player is None:
            if not self._warned_no_player:
                self._warned_no_player = True
                log.warning(
                    "No audio player found. "
                    "Install ffmpeg (Linux: sudo apt install ffmpeg) "
                    "or pip install sounddevice soundfile."
                )
            return
        kind, payload = player[0]
        if kind == "python":
            self._play_python(payload, gen)
            return
        # Subprocess player
        cmd = payload
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL)
        except OSError as error:
            log.warning("could not start audio player: %r", error)
            return
        with self._lock:
            self._proc = proc
        try:
            while proc.poll() is None:
                if gen != self._gen:
                    self._terminate(proc)
                    break
                time.sleep(0.05)
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None

    @staticmethod
    def _terminate(proc):
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
        except OSError:
            pass


_voice_instance = None
_voice_instance_lock = threading.Lock()


def _get_voice():
    global _voice_instance
    with _voice_instance_lock:
        if _voice_instance is None:
            _voice_instance = VoiceFeedback()
        return _voice_instance


def speak(text, lang=None, interrupt=False):
    return _get_voice().speak(text, lang, interrupt)


def speak_success(text=None, context=None):
    return _get_voice().speak_success(text, context)


def speak_error(text=None, context=None):
    return _get_voice().speak_error(text, context)


def speak_status(text=None, context=None):
    return _get_voice().speak_status(text, context)


def speak_clarification(text=None, context=None):
    return _get_voice().speak_clarification(text, context)


def stop_speaking():
    return _get_voice().stop_speaking()


def is_speaking():
    return _get_voice().is_speaking()


def set_voice_enabled(enabled):
    return _get_voice().set_enabled(enabled)


def set_voice_rate(rate):
    return _get_voice().set_rate(rate)


def set_auto_voice_matching(enabled):
    return _get_voice().set_auto_voice_matching(enabled)


def get_auto_voice_matching():
    return _get_voice().is_auto_voice_matching()


def set_speaker_gender(gender):
    return _get_voice().set_speaker_gender(gender)


def get_voice_status():
    v = _get_voice()
    return {
        "enabled": v._enabled,
        "auto_voice_matching": v._auto_matching,
        "speaker_gender": v._speaker_gender,
        "last_lang": v._last_lang,
        "provider": getattr(v._provider, "name", None),
    }


def shutdown_voice():
    global _voice_instance
    with _voice_instance_lock:
        instance, _voice_instance = _voice_instance, None
    if instance is not None:
        instance.shutdown()


# ===========================================================================
# MICROPHONE RECORDING & FAST IN-MEMORY GROQ WHISPER TRANSCRIPTION
# ===========================================================================

def get_volume(audio):
    if len(audio) == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(audio))))


def record_audio_buffer(status_callback=None, start_timeout=None, device=None):
    """Records speech and returns an in-memory FLAC BytesIO buffer (fast upload, zero disk I/O)."""
    global _cached_noise_threshold

    stop_speaking()

    def report(message):
        if status_callback:
            status_callback(message)

    chunks = []
    pre_roll = deque(maxlen=4)
    wait_seconds = START_TIMEOUT if start_timeout is None else max(0.1, float(start_timeout))
    wait_chunks = max(1, int(wait_seconds / CHUNK_DURATION))
    input_device = INPUT_DEVICE if device is None else device

    started = False
    silence_chunks = 0
    speech_chunks = 0

    try:
        sd.stop()
    except Exception:
        pass

    stream_kwargs = {
        "samplerate": SAMPLE_RATE,
        "channels": CHANNELS,
        "dtype": "float32",
        "blocksize": CHUNK_SIZE,
    }
    if input_device is not None:
        stream_kwargs["device"] = input_device

    with sd.InputStream(**stream_kwargs) as stream:

        if _cached_noise_threshold is None:
            noise_levels = []
            report("Calibrating microphone…")
            for _ in range(CALIBRATION_CHUNKS):
                audio, _ = stream.read(CHUNK_SIZE)
                audio = audio.copy().reshape(-1)
                noise_levels.append(get_volume(audio))

            noise_level = (
                float(np.median(noise_levels))
                if noise_levels else MIN_THRESHOLD
            )
            _cached_noise_threshold = max(
                MIN_THRESHOLD,
                noise_level * NOISE_MULTIPLIER
            )

        threshold = _cached_noise_threshold
        report("Listening… Speak now")

        for i in range(wait_chunks + MAX_CHUNKS):
            audio, _ = stream.read(CHUNK_SIZE)
            audio = audio.copy().reshape(-1)
            volume = get_volume(audio)

            if not started:
                pre_roll.append(audio)
                if volume >= threshold:
                    started = True
                    chunks.extend(list(pre_roll))
                    speech_chunks = 1
                    report("Recording your voice…")
                elif i + 1 >= wait_chunks:
                    if start_timeout is not None:
                        raise TimeoutError("FOLLOWUP_IDLE_TIMEOUT")
                    raise ValueError(
                        "No clear speech detected. "
                        "Check your microphone and try again."
                    )
                continue

            chunks.append(audio)

            if volume >= threshold:
                speech_chunks += 1
                silence_chunks = 0
            else:
                silence_chunks += 1

            if (
                silence_chunks >= SILENCE_LIMIT
                and speech_chunks >= 2
            ):
                break

            if len(chunks) >= MAX_CHUNKS:
                break

    if not started or not chunks:
        raise ValueError("No audio was recorded.")

    recording = np.concatenate(chunks)

    # Estimate perceived speaker voice characteristics from the already-recorded
    # buffer when automatic voice matching is enabled. Never blocks or fails.
    try:
        voice = _get_voice()
        if voice.is_auto_voice_matching():
            from voice_gender_detector import estimate_gender
            voice.set_speaker_gender(estimate_gender(recording, SAMPLE_RATE))
    except Exception:
        pass

    # ضغط الصوت في الذاكرة بصيغة FLAC لتسريع الرفع لـ Groq 5 أضعاف
    buf = io.BytesIO()
    sf.write(buf, recording, SAMPLE_RATE, format="FLAC", subtype="PCM_16")
    buf.seek(0)
    return buf


def record_audio(status_callback=None, device=None):
    """Legacy wrapper that also writes smart_record.wav if called directly."""
    buf = record_audio_buffer(status_callback, device=device)
    data, sr = sf.read(buf, dtype="float32")
    sf.write(str(AUDIO_FILE), data, sr)
    return str(AUDIO_FILE)


def transcribe_audio(audio_source, status_callback=None):
    if status_callback:
        status_callback("Transcribing…")

    start_time = time.perf_counter()
    client = _get_groq_client()

    if isinstance(audio_source, io.BytesIO):
        file_tuple = ("speech.flac", audio_source.read())
    else:
        with open(audio_source, "rb") as audio:
            file_tuple = (Path(audio_source).name, audio.read())

    result = client.audio.transcriptions.create(
        file=file_tuple,
        model="whisper-large-v3-turbo",
        response_format="json",
        temperature=0.0
    )

    elapsed = time.perf_counter() - start_time
    print(f"[Timing] Transcription took {elapsed:.3f}s", flush=True)

    return {
        "text": result.text.strip(),
        "language": getattr(result, "language", "unknown"),
        "load_time": 0,
        "transcribe_time": elapsed
    }


def listen_and_transcribe(status_callback=None, start_timeout=None):
    t0 = time.perf_counter()
    try:
        audio_buf = record_audio_buffer(status_callback, start_timeout=start_timeout)
        print(f"[Timing] Recording took {time.perf_counter() - t0:.3f}s", flush=True)
    except Exception as error:
        print("RECORDING ERROR:", repr(error), flush=True)
        raise

    try:
        result = transcribe_audio(audio_buf, status_callback)
        print(f"[Transcript] {result['text']}", flush=True)
        return result["text"]
    except Exception as error:
        print("TRANSCRIPTION ERROR:", repr(error), flush=True)
        raise