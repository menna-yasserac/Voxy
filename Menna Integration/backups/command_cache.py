"""Project-wide local JSON command cache with unified Arabic/English normalization
and fuzzy auto-correction for Voxy.

Covers all domains (Applications, Browser/Sites, System Controls, and Files).
Loads into memory at startup for sub-millisecond lookups and writes to disk
only when new cache-eligible commands are added.
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import re
import threading
from pathlib import Path

from name_resolver import (
    ALIAS_MAP,
    contains_arabic,
    extract_math_expression,
    normalize_text,
    transliterate_arabic_to_english,
)

_PUNCT_RE = re.compile(r"[.!؟?،,؛;:\"'()\[\]{}]+")

# Pronouns / deictic / correction markers that depend on ephemeral context
_CONTEXT_DEPENDENT_TOKENS = {
    "it", "this", "that", "these", "those", "there", "them", "him", "her",
    "its", "their", "same", "previous", "last", "first", "second", "third",
    "instead", "another", "wrong",
    "ده", "دي", "دول", "دا", "هنا", "هناك", "كده", "كدا", "نفس", "تاني",
    "الاول", "الاولي", "التاني", "التانيه", "التالت", "التالته", "الاخير",
    "بدل", "قصدي", "مش", "لا", "لأ", "غلط", "عليه", "عليها", "فيه", "فيها",
    "منه", "منها", "له", "لها",
    "افتحه", "افتحيه", "اقفله", "اقفليه", "شغله", "شغليه",
    "عدله", "عدليه", "انقله", "انقليه", "غيره", "غيريه", "بدله", "بدليه",
    "انسخه", "انسخيه", "امسحه", "امسحيه", "احذفه", "احذفيه",
}

# Destructive / one-off / free-form intents that must never be cached
_NON_CACHEABLE_INTENTS = {
    "unknown",
    "ignored_noise",
    "confirm_action",
    "cancel_action",
    "stop_action",
    "conversational_response",
    "start_dictation",
    "select_search_result",
    "delete_item",
    "trash_item",
    "empty_trash",
    "find_duplicates",
    "organize_folder",
    "undo_last_action",
    "session_recap",
    "compare_files",
    "merge_files",
}

# Known vocabulary for token-level and phrase-level typo auto-correction
_KNOWN_APPS_AND_SITES = {
    "calculator", "gnome-calculator", "firefox", "chrome", "google chrome",
    "terminal", "files", "nautilus", "vscode", "vs code", "code",
    "libreoffice", "writer", "calc", "vlc", "spotify", "settings",
    "notepad", "gedit", "youtube", "google", "github", "gmail", "chatgpt",
    "facebook", "twitter", "instagram", "linkedin", "reddit", "wikipedia",
    "الحاسبه", "اله حاسبه", "فايرفوكس", "كروم", "جوجل كروم",
    "الترمينال", "الملفات", "الاعدادات", "يوتيوب", "جوجل", "فيسبوك",
    "جيميل", "جيت هاب", "واتساب", "تليجرام",
}

_KNOWN_ACTION_VERBS = {
    "open", "close", "switch", "search", "play", "list", "show", "create",
    "make", "move", "copy", "rename", "delete", "trash", "restore", "compare",
    "merge", "zip", "unzip", "extract", "organize", "pin", "unpin", "scroll",
    "increase", "decrease", "volume", "mute", "unmute", "click", "type",
    "calculate", "inspect", "metadata", "details", "undo", "recap", "stop",
    "افتح", "اقفل", "شغل", "ابحث", "دور", "اعرض", "اعمل", "انشي", "انقل",
    "انسخ", "غير", "امسح", "احذف", "رجع", "استرجع", "قارن", "ادمج", "اضغط",
    "فك", "نظم", "ثبت", "انزل", "اطلع", "علي", "وطي", "اكتم", "احسب",
}

_KNOWN_FOLDER_WORDS = set(ALIAS_MAP.keys()) | {
    normalize_text(v) for vals in ALIAS_MAP.values() for v in vals
}

_KNOWN_SYSTEM_PHRASES = {
    "what time is it", "what is the date", "what is the temperature",
    "what is running", "increase volume", "decrease volume", "mute", "unmute",
    "scroll down", "scroll up", "go back", "go forward", "undo",
    "الساعه كام", "تاريخ النهارده", "درجه الحراره كام", "ايه اللي شغال",
    "علي الصوت", "وطي الصوت", "اكتم الصوت", "شغل الصوت",
    "انزل تحت", "اطلع فوق", "ارجع", "تراجع",
}


def normalize_command_text(text: str) -> str:
    """Unified Arabic/English normalization for command cache keys."""
    if not text:
        return ""
    s = _PUNCT_RE.sub(" ", str(text))
    return normalize_text(s)


class CommandCache:
    """In-memory + JSON-backed command understanding cache across all domains."""

    def __init__(self, cache_path: str | Path | None = None):
        if cache_path is None:
            cache_path = Path.home() / ".config" / "voxy" / "command_cache.json"
        self.cache_path = Path(cache_path)
        self._lock = threading.RLock()
        self._entries: dict[str, dict] = {}
        self._vocab: set[str] = {
            norm for norm in (
                normalize_command_text(v)
                for v in (
                    _KNOWN_APPS_AND_SITES
                    | _KNOWN_ACTION_VERBS
                    | _KNOWN_FOLDER_WORDS
                    | _KNOWN_SYSTEM_PHRASES
                )
            )
            if norm and len(norm) >= 3
        }
        self._load()

    @staticmethod
    def has_context_dependency(raw_command: str) -> bool:
        """Return True if *raw_command* relies on pronouns, deictic words, or follow-up markers."""
        raw_str = str(raw_command or "").strip()
        if not raw_str or raw_str.startswith("[Follow-up context"):
            return True
        norm = normalize_command_text(raw_str)
        if not norm:
            return False
        tokens = set(norm.split())
        return bool(tokens & _CONTEXT_DEPENDENT_TOKENS)

    def _load(self):
        with self._lock:
            self._entries = {}
            try:
                if self.cache_path.exists():
                    raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        entries = raw.get("entries", raw)
                        if isinstance(entries, dict):
                            for k, v in entries.items():
                                nk = normalize_command_text(k)
                                if nk and isinstance(v, dict) and isinstance(v.get("payload"), dict):
                                    self._entries[nk] = v
            except Exception as err:
                print(f"[CommandCache] Failed to load cache: {err}")

    def _save(self):
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(".tmp")
            payload = {"version": 1, "entries": self._entries}
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.cache_path)
        except Exception as err:
            print(f"[CommandCache] Failed to save cache: {err}")

    def register_vocab(self, items):
        """Register additional known app, site, or Home item names for auto-correction."""
        if not items:
            return
        with self._lock:
            for item in items:
                norm = normalize_command_text(str(item or ""))
                if norm and len(norm) >= 3:
                    self._vocab.add(norm)

    def lookup(self, raw_command: str, extra_vocab=None) -> tuple[dict | None, str | None]:
        """Return (cached_payload_copy, matched_key) on exact or high-confidence fuzzy hit."""
        if self.has_context_dependency(raw_command):
            return None, None
        norm = normalize_command_text(raw_command)
        if not norm:
            return None, None

        with self._lock:
            entry = self._entries.get(norm)
            if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
                return copy.deepcopy(entry["payload"]), norm

            # Try normalized auto-corrected key before fuzzy scan
            corrected, ambiguous = self.auto_correct(raw_command, extra_vocab=extra_vocab)
            if not ambiguous:
                corr_norm = normalize_command_text(corrected)
                if corr_norm and corr_norm != norm:
                    entry = self._entries.get(corr_norm)
                    if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
                        return copy.deepcopy(entry["payload"]), corr_norm

            # Near-spelling / near-phonetic match against cached phrases (must preserve numbers)
            if len(norm) >= 4 and self._entries:
                norm_digits = re.findall(r"\d+", norm)
                best_key = None
                best_score = 0.0
                for key in self._entries:
                    if abs(len(key) - len(norm)) > max(4, int(len(key) * 0.25)):
                        continue
                    if re.findall(r"\d+", key) != norm_digits:
                        continue
                    score = difflib.SequenceMatcher(None, norm, key).ratio()
                    if score > best_score:
                        best_score = score
                        best_key = key
                if best_key and best_score >= 0.90:
                    entry = self._entries[best_key]
                    if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
                        return copy.deepcopy(entry["payload"]), best_key

        return None, None

    def auto_correct(self, raw_command: str, extra_vocab=None) -> tuple[str, list[str]]:
        """Fast auto-correction for near-spelling/near-phonetic typos against known commands, apps, sites, and active items.

        Returns (corrected_text, close_ambiguous_candidates).
        """
        raw = str(raw_command or "").strip()
        norm = normalize_command_text(raw)
        if not norm or len(norm) > 80 or self.has_context_dependency(raw):
            return raw, []
        if extract_math_expression(raw) is not None:
            return raw, []

        with self._lock:
            if extra_vocab:
                vocab = set(self._vocab)
                for item in extra_vocab:
                    nv = normalize_command_text(str(item or ""))
                    if nv and len(nv) >= 3:
                        vocab.add(nv)
            else:
                vocab = self._vocab

            # 1. O(1) exact vocab/cache hit
            if norm in vocab or norm in self._entries:
                return raw, []

            norm_digits = re.findall(r"\d+", norm)
            norm_len = len(norm)
            max_diff = max(3, int(norm_len * 0.28))
            best_phrase = None
            best_score = 0.0
            second_phrase = None
            second_score = 0.0

            # Only compare against phrases of similar length & identical numbers
            for cand in vocab:
                if abs(len(cand) - norm_len) > max_diff:
                    continue
                if re.findall(r"\d+", cand) != norm_digits:
                    continue
                score = difflib.SequenceMatcher(None, norm, cand).ratio()
                if score > best_score:
                    second_score, second_phrase = best_score, best_phrase
                    best_score, best_phrase = score, cand
                elif score > second_score:
                    second_score, second_phrase = score, cand

            if best_phrase and best_score >= 0.88:
                if second_phrase and (best_score - second_score) < 0.03 and second_score >= 0.85:
                    return raw, [best_phrase, second_phrase]
                return best_phrase, []

            # 2. Token-level auto-correction for typos (e.g., "open calcualtor" -> "open calculator")
            tokens = norm.split()
            if len(tokens) <= 7:
                changed = False
                new_tokens = []
                for tok in tokens:
                    tlen = len(tok)
                    if tlen < 4 or tok in vocab or tok.isdigit():
                        new_tokens.append(tok)
                        continue
                    tok_best = None
                    tok_score = 0.0
                    for v in vocab:
                        if " " in v or abs(len(v) - tlen) > 2:
                            continue
                        # Keep script consistent at token level so Arabic folder names aren't overwritten
                        if contains_arabic(tok) != contains_arabic(v):
                            continue
                        sc = difflib.SequenceMatcher(None, tok, v).ratio()
                        if sc > tok_score:
                            tok_score = sc
                            tok_best = v
                    if tok_best and tok_score >= 0.85:
                        new_tokens.append(tok_best)
                        changed = True
                    else:
                        new_tokens.append(tok)

                if changed:
                    return " ".join(new_tokens), []

        # 3. Close ambiguous candidates (only return if very close pair exists)
        ambiguous = []
        if best_phrase and 0.72 <= best_score < 0.88 and second_phrase and second_score >= 0.70 and (best_score - second_score) < 0.04:
            ambiguous.extend([best_phrase, second_phrase])

        return raw, ambiguous

    @staticmethod
    def is_cache_eligible(raw_command: str, payload: dict) -> bool:
        """Determine whether a successfully executed command should be persisted in JSON cache."""
        if not raw_command or not isinstance(payload, dict):
            return False
        raw_str = str(raw_command).strip()
        if not raw_str or raw_str.startswith("[Follow-up context"):
            return False
        if payload.get("needs_clarification") or payload.get("needs_confirmation"):
            return False

        intent = payload.get("intent")
        if intent in _NON_CACHEABLE_INTENTS:
            return False

        actions = payload.get("actions") or []
        if actions:
            for act in actions:
                if not isinstance(act, dict):
                    return False
                if act.get("intent") in _NON_CACHEABLE_INTENTS:
                    return False
                if float(act.get("confidence") or 0.0) < 0.65:
                    return False
        else:
            if float(payload.get("confidence") or 0.0) < 0.65:
                return False

        # Never cache free-form long text or content edits
        if intent in ("type_text", "type_into_element"):
            txt = str(payload.get("text") or "")
            if len(txt) > 40:
                return False
        if intent == "edit_text_file" and payload.get("content"):
            return False

        # Never cache context-dependent pronouns or immediate corrections
        norm = normalize_command_text(raw_str)
        if not norm or len(norm) > 120:
            return False
        tokens = set(norm.split())
        if tokens & _CONTEXT_DEPENDENT_TOKENS:
            return False

        return True

    def store(self, raw_command: str, payload: dict) -> bool:
        """Persist a cache-eligible command payload to memory and disk. Returns True if stored."""
        if not self.is_cache_eligible(raw_command, payload):
            return False
        norm = normalize_command_text(raw_command)
        if not norm:
            return False

        clean_payload = copy.deepcopy(payload)
        clean_payload.pop("spoken_feedback", None)

        with self._lock:
            if norm in self._entries and self._entries[norm].get("payload") == clean_payload:
                return False
            self._entries[norm] = {
                "raw": str(raw_command).strip(),
                "payload": clean_payload,
            }
            self._vocab.add(norm)
            self._save()
            return True

    def invalidate(self, raw_command: str) -> bool:
        """Remove an entry from memory and disk if it caused an error or user correction."""
        norm = normalize_command_text(raw_command)
        if not norm:
            return False
        with self._lock:
            if norm in self._entries:
                del self._entries[norm]
                self._save()
                return True
        return False
