#!/usr/bin/env python3
"""Unified project-wide local JSON command cache & smart dynamic auto-corrector for Voxy."""

import copy
import difflib
import json
import os
import re
import threading
import unicodedata
from pathlib import Path

try:
    from name_resolver import BilingualNameResolver
except Exception:
    BilingualNameResolver = None


_ARABIC_MARKS = re.compile(
    r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]"
)

_ARABIC_UNIFY = str.maketrans({
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ٱ": "ا",
    "ى": "ي",
    "ئ": "ي",
    "ؤ": "و",
    "ة": "ه",
    "ی": "ي",
    "ک": "ك",
})

_PUNCT_RE = re.compile(r"[^\w\s\u0600-\u06FF.+\-*/=]")
_EDGE_PUNCT_RE = re.compile(r"^[\"'`.,!؟?،؛:()\[\]{}]+|[\"'`.,!؟?،؛:()\[\]{}]+$")

_CORE_COMMAND_WORDS = {
    "افتح", "اقفل", "شغل", "دور", "ابحث", "انزل", "اطلع", "علي", "وطي",
    "الصوت", "اكتم", "فك", "اعمل", "فولدر", "ملف", "فايل", "انسخ", "انقل", "غير",
    "امسح", "احذف", "رجع", "رتب", "نظم", "اضغط", "لخص", "قارن", "ادمج",
    "الساعة", "التاريخ", "الحرارة", "الطقس", "تراجع", "الغي", "خلاص", "فوكسي",
    "الحاسبة", "الكالكوليتر", "نوتباد", "النوتباد", "ناقص", "نقص", "زائد", "على", "في",
    "موجود", "فين", "مكانه", "مساره", "الباث", "متكررة", "متشابهة", "محتوى",
    "سلة", "المهملات", "داونلودز", "دوكيومنتس", "ديسكتوب", "هوم",
    "كام", "كم", "ايه", "إيه", "ازاي", "اللي", "بتساوي", "يساوي", "تساوي", "طيب",
    "open", "close", "switch", "scroll", "volume", "mute", "unmute",
    "search", "create", "folder", "file", "delete", "trash", "restore",
    "rename", "copy", "move", "time", "date", "temperature", "weather",
    "undo", "voxy", "summarize", "duplicates", "organize", "zip", "unzip",
    "downloads", "documents", "desktop", "pictures", "music", "videos", "home",
}

_CONTEXT_PRONOUN_RE = re.compile(
    r"\b(?:it|this|that|them|there|here|same|previous|last one|"
    r"اقفله|اقفلها|افتحه|افتحها|امسحه|امسحها|انقله|انسخه|"
    r"شغله|شغلها|عليه|عليها|نفس المكان|اللي فات|ده|دي|هنا|"
    r"لخصه|لخصهولي|مكانه|مساره|فين)\b",
    re.IGNORECASE,
)

_UNCACHEABLE_INTENTS = {
    "unknown",
    "conversational_response",
    "confirm_action",
    "delete_item",
    "trash_item",
    "empty_trash",
    "start_dictation",
    "type_text",
    "type_into_element",
    "edit_text_file",
    "undo_last_action",
    "select_search_result",
    "locate_file",
    "summarize_file",
    "find_duplicates",
    "get_temperature",
}

_TEMPLATE_SLOT_FIELDS = ("target", "folder_name", "file_name", "query")

_DYNAMIC_VOCAB_CACHE: set[str] | None = None
_DYNAMIC_VOCAB_LOCK = threading.Lock()


def normalize_command_text(text: str) -> str:
    """Unified Arabic/English normalization for cache keys and comparisons."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _ARABIC_MARKS.sub("", s)
    s = s.translate(_ARABIC_UNIFY)
    s = re.sub(r"\.(?=\s|$)", "", s)
    s = _PUNCT_RE.sub(" ", s)
    s = s.casefold().strip()
    return re.sub(r"\s+", " ", s)


def _clean_vocab_token(tok: str) -> str:
    t = _EDGE_PUNCT_RE.sub("", normalize_command_text(tok)).strip()
    if not t or t.isdigit() or len(t) < 3:
        return ""
    return t


def _phonetic_key(word: str) -> str:
    w = _clean_vocab_token(word)
    if not w:
        return ""
    if re.search(r"[\u0600-\u06FF]", w):
        trans = str.maketrans({
            "ط": "ت", "ق": "ك", "ظ": "ز", "ذ": "ز",
            "ص": "س", "ض": "د", "ث": "س",
        })
        w = w.translate(trans)
        if len(w) > 3:
            w = w[0] + re.sub(r"[اوي]", "", w[1:])
        return w
    w = re.sub(r"(.)\1+", r"\1", w)
    w = w.replace("ph", "f").replace("ck", "k").replace("qu", "kw")
    if len(w) > 3:
        w = w[0] + re.sub(r"[aeiouyh]", "", w[1:])
    return w


def _build_dynamic_vocabulary() -> set[str]:
    """Discover vocabulary automatically from .desktop apps, name_resolver, and Home folders."""
    global _DYNAMIC_VOCAB_CACHE
    with _DYNAMIC_VOCAB_LOCK:
        if _DYNAMIC_VOCAB_CACHE is not None:
            return set(_DYNAMIC_VOCAB_CACHE)

        vocab = set(_CORE_COMMAND_WORDS)

        if BilingualNameResolver is not None:
            try:
                resolver = BilingualNameResolver()
                for eng, ar_list in resolver.aliases.items():
                    for tok in str(eng).split():
                        ct = _clean_vocab_token(tok)
                        if ct:
                            vocab.add(ct)
                    for ar in ar_list:
                        for tok in str(ar).split():
                            ct = _clean_vocab_token(tok)
                            if ct:
                                vocab.add(ct)
            except Exception:
                pass

        desktop_dirs = (
            Path("/usr/share/applications"),
            Path("/usr/local/share/applications"),
            Path("/var/lib/snapd/desktop/applications"),
            Path("/var/lib/flatpak/exports/share/applications"),
            Path.home() / ".local/share/applications",
        )
        for d in desktop_dirs:
            if not d.is_dir():
                continue
            try:
                for df in d.glob("*.desktop"):
                    stem_tok = _clean_vocab_token(df.stem)
                    if stem_tok:
                        vocab.add(stem_tok)
                    try:
                        for line in df.read_text(encoding="utf-8", errors="ignore").splitlines()[:20]:
                            if line.startswith("Name="):
                                app_name = line.split("=", 1)[1].strip()
                                for tok in re.split(r"[\s\-_]+", app_name):
                                    ct = _clean_vocab_token(tok)
                                    if ct:
                                        vocab.add(ct)
                                break
                    except OSError:
                        continue
            except OSError:
                continue

        try:
            for entry in Path.home().iterdir():
                if not entry.name.startswith("."):
                    for tok in re.split(r"[\s\-_.]+", entry.name):
                        ct = _clean_vocab_token(tok)
                        if ct:
                            vocab.add(ct)
        except OSError:
            pass

        _DYNAMIC_VOCAB_CACHE = vocab
        return set(vocab)


def _best_vocab_match(
    token: str,
    vocab: set[str],
    phonetic_map: dict[str, list[str]],
    threshold: float = 0.84,
) -> str | None:
    if len(token) < 4 or token.isdigit() or token in vocab:
        return None

    t_len = len(token)
    best_word = None
    best_score = threshold

    pkey = _phonetic_key(token)
    if pkey and pkey in phonetic_map:
        for cand in phonetic_map[pkey]:
            if abs(len(cand) - t_len) <= 2:
                score = difflib.SequenceMatcher(None, token, cand).ratio()
                if score >= 0.78 and score > best_score - 0.05:
                    best_score = max(best_score, score)
                    best_word = cand
        if best_word:
            return best_word

    for cand in vocab:
        if abs(len(cand) - t_len) > 2:
            continue
        if cand[0] != token[0] and len(token) <= 5:
            continue
        score = difflib.SequenceMatcher(None, token, cand).ratio()
        if score > best_score:
            best_score = score
            best_word = cand
    return best_word


def autocorrect_command(
    raw_text: str,
    extra_terms: list[str] | set[str] | None = None,
    active_items: list[str] | None = None,
) -> tuple[str, bool]:
    """Purely algorithmic dynamic typo & split-word correction before command understanding."""
    raw = str(raw_text or "").strip()
    if not raw or raw.startswith("[Follow-up context"):
        return raw, False

    vocab = _build_dynamic_vocabulary()

    if extra_terms:
        for term in extra_terms:
            for tok in normalize_command_text(term).split():
                ct = _clean_vocab_token(tok)
                if ct:
                    vocab.add(ct)

    if active_items:
        for item in active_items:
            item_s = str(item or "").strip()
            if not item_s:
                continue
            item_clean = _clean_vocab_token(item_s)
            if item_clean:
                vocab.add(item_clean)
            stem_clean = _clean_vocab_token(Path(item_s).stem)
            if stem_clean:
                vocab.add(stem_clean)

    phonetic_map: dict[str, list[str]] = {}
    for w in vocab:
        pk = _phonetic_key(w)
        if pk:
            phonetic_map.setdefault(pk, []).append(w)

    tokens = raw.split()
    if not tokens or len(tokens) > 20:
        return raw, False

    merged_tokens = []
    changed = False
    i = 0
    while i < len(tokens):
        if i + 1 < len(tokens):
            t1 = _clean_vocab_token(tokens[i])
            t2 = _clean_vocab_token(tokens[i + 1])
            joined = f"{t1}{t2}" if (t1 and t2) else ""
            if joined and joined in vocab and t1 not in vocab and t2 not in vocab:
                merged_tokens.append(joined)
                changed = True
                i += 2
                continue
        merged_tokens.append(tokens[i])
        i += 1

    out_tokens = []
    for tok in merged_tokens:
        if any(ch in tok for ch in ("/", "\\", ":", "@", "~")) or re.fullmatch(r"[0-9+\-*/().=^%]+", tok):
            out_tokens.append(tok)
            continue

        lead_m = re.match(r"^([\"'`(\[]*)", tok)
        trail_m = re.search(r"([\"'`.,!؟?،؛:\)\]]*)$", tok)
        lead = lead_m.group(1) if lead_m else ""
        trail = trail_m.group(1) if trail_m else ""
        core = tok[len(lead): len(tok) - len(trail) if trail else len(tok)]

        norm_core = _clean_vocab_token(core)
        if not norm_core or norm_core in vocab or len(norm_core) < 4 or norm_core.isdigit():
            out_tokens.append(tok)
            continue

        ext_match = re.fullmatch(r"(.+)(\.[A-Za-z0-9]{1,6})", core)
        if ext_match:
            stem_raw, ext_raw = ext_match.group(1), ext_match.group(2)
            stem_norm = _clean_vocab_token(stem_raw)
            if stem_norm and stem_norm not in vocab:
                match_stem = _best_vocab_match(stem_norm, vocab, phonetic_map, threshold=0.82)
                if match_stem and match_stem != stem_norm:
                    out_tokens.append(f"{lead}{match_stem}{ext_raw}{trail}")
                    changed = True
                    continue

        match = _best_vocab_match(norm_core, vocab, phonetic_map, threshold=0.84)
        if match and match != norm_core:
            out_tokens.append(f"{lead}{match}{trail}")
            changed = True
        else:
            out_tokens.append(tok)

    if not changed:
        return raw, False
    return " ".join(out_tokens), True


class CommandCache:
    """In-memory JSON command cache with Exact, Parameterized Template ({slot}), and Fuzzy matching."""

    def __init__(self, cache_path: Path | None = None, max_entries: int = 500):
        self.cache_path = Path(
            cache_path or (Path.home() / ".local" / "share" / "voxy" / "command_cache.json")
        )
        self.max_entries = max(50, int(max_entries))
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        self._templates: list[dict] = []
        self._load()

    def _load(self):
        try:
            if self.cache_path.is_file():
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    valid = {}
                    for k, v in data.items():
                        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("payload"), dict):
                            valid[k] = v
                    self._entries = valid
                    self._rebuild_templates()
        except Exception:
            self._entries = {}
            self._templates = []

    def _extract_template(self, key: str, payload: dict) -> dict | None:
        if payload.get("actions"):
            return None
        for field in _TEMPLATE_SLOT_FIELDS:
            val = payload.get(field)
            if not isinstance(val, str) or not val.strip():
                continue
            val_norm = normalize_command_text(val)
            if not val_norm or val_norm == key or len(val_norm) < 2:
                continue
            pattern = r"(?<!\S)" + re.escape(val_norm) + r"(?!\S)"
            if re.search(pattern, key):
                tmpl_key = re.sub(pattern, "{slot}", key, count=1)
                prefix, suffix = tmpl_key.split("{slot}", 1)
                if not prefix.strip() and not suffix.strip():
                    continue
                regex_str = r"^" + re.escape(prefix) + r"(.+?)" + re.escape(suffix) + r"$"
                return {
                    "tmpl_key": tmpl_key,
                    "regex": re.compile(regex_str),
                    "slot_field": field,
                    "payload": copy.deepcopy(payload),
                }
        return None

    def _rebuild_templates(self):
        seen = set()
        tmpls = []
        for k, entry in self._entries.items():
            t = self._extract_template(k, entry["payload"])
            if t and t["tmpl_key"] not in seen:
                seen.add(t["tmpl_key"])
                tmpls.append(t)
        self._templates = tmpls

    def _persist(self):
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(".tmp")
            tmp_path.write_text(
                json.dumps(self._entries, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.cache_path)
        except OSError:
            pass

    def get_cached_phrases(self) -> list[str]:
        with self._lock:
            return list(self._entries.keys())

    def _restore_original_slot_case(self, raw_command: str, slot_norm: str) -> str:
        raw_clean = re.sub(r"[.!؟?,،؛:\"]+$", "", str(raw_command or "").strip()).strip()
        slot_tokens = slot_norm.split()
        raw_tokens = raw_clean.split()
        if not slot_tokens or len(slot_tokens) > len(raw_tokens):
            return slot_norm.rstrip(".")
        for i in range(len(raw_tokens) - len(slot_tokens) + 1):
            window = raw_tokens[i: i + len(slot_tokens)]
            if normalize_command_text(" ".join(window)) == slot_norm:
                return " ".join(window).strip(".,!؟?،؛:\"'").rstrip(".")
        return slot_norm.rstrip(".")

    def lookup(self, raw_command: str) -> dict | None:
        """Sub-millisecond lookup: Exact -> Parameterized Template ({slot}) -> Safe Fuzzy (>= 0.93)."""
        key = normalize_command_text(raw_command)
        if not key:
            return None

        with self._lock:
            entry = self._entries.get(key)
            if entry:
                payload = copy.deepcopy(entry["payload"])
                payload["_cache_hit"] = True
                return payload

            has_conjunction = bool(re.search(r"\b(?:and|then)\b|(?:^|\s)و(?=\S)", key))

            for tmpl in self._templates:
                if has_conjunction:
                    continue
                m = tmpl["regex"].match(key)
                if m:
                    slot_norm = m.group(1).strip()
                    if not slot_norm or len(slot_norm.split()) > 4:
                        continue
                    payload = copy.deepcopy(tmpl["payload"])
                    slot_val = self._restore_original_slot_case(raw_command, slot_norm)
                    payload[tmpl["slot_field"]] = slot_val
                    if "english_phonetic" in payload:
                        payload["english_phonetic"] = None
                    payload["_cache_hit"] = True
                    return payload

            if not has_conjunction:
                best_entry = None
                best_ratio = 0.93
                k_len = len(key)
                k_words = len(key.split())
                for ck, centry in self._entries.items():
                    if abs(len(ck) - k_len) > 3 or len(ck.split()) != k_words:
                        continue
                    ratio = difflib.SequenceMatcher(None, key, ck).ratio()
                    if ratio >= best_ratio:
                        best_ratio = ratio
                        best_entry = centry
                if best_entry is not None:
                    payload = copy.deepcopy(best_entry["payload"])
                    payload["_cache_hit"] = True
                    return payload

            return None

    def is_cache_eligible(
        self,
        raw_command: str,
        structured_json: dict,
        was_autocorrected: bool = False,
        has_pending_state: bool = False,
    ) -> bool:
        if was_autocorrected or has_pending_state:
            return False
        if not isinstance(structured_json, dict):
            return False
        if structured_json.get("needs_clarification"):
            return False

        raw = str(raw_command or "").strip()
        if not raw or len(raw) > 160 or raw.startswith("[Follow-up context"):
            return False
        if _CONTEXT_PRONOUN_RE.search(raw):
            return False

        actions = structured_json.get("actions") or []
        if actions:
            for act in actions:
                if not isinstance(act, dict):
                    return False
                if str(act.get("intent") or "").lower() in _UNCACHEABLE_INTENTS:
                    return False
        else:
            intent = str(structured_json.get("intent") or "").lower()
            if intent in _UNCACHEABLE_INTENTS:
                return False

        return True

    def store(self, raw_command: str, structured_json: dict) -> bool:
        """Store a verified, cache-eligible command payload and persist only on change."""
        key = normalize_command_text(raw_command)
        if not key or not isinstance(structured_json, dict):
            return False

        clean_payload = {
            k: v
            for k, v in structured_json.items()
            if not str(k).startswith("_")
        }

        with self._lock:
            existing = self._entries.get(key)
            if existing and existing.get("payload") == clean_payload:
                return False

            self._entries[key] = {
                "raw": str(raw_command).strip(),
                "payload": copy.deepcopy(clean_payload),
            }

            while len(self._entries) > self.max_entries:
                oldest_key = next(iter(self._entries))
                del self._entries[oldest_key]

            self._rebuild_templates()
            self._persist()
            return True
