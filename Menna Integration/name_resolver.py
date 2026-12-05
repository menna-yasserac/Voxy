"""Modular bilingual name normalization and English-first -> Arabic fallback resolution.

Designed so additional aliases, phonetic mappings, or fuzzy rules can be
plugged into ``ALIAS_MAP`` or the transliteration tables without touching
the File Manager executor logic.
"""

import re
import unicodedata


_ARABIC_MARKS = re.compile(
    r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]"
)
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

_ARABIC_UNIFY = str.maketrans({
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ٱ": "ا",
    "ى": "ي",
    "ئ": "ي",
    "ؤ": "و",
    "ة": "ه",
})

# Extensible domain/folder/word aliases (case-insensitive keys -> variants).
ALIAS_MAP = {
    "home": ["هوم", "الهوم"],
    "desktop": ["ديسكتوب", "سطح المكتب"],
    "documents": ["دوكيومنتس", "المستندات", "مستندات"],
    "downloads": ["داونلودز", "داول لوت", "التنزيلات", "تنزيلات"],
    "pictures": ["بيكتشرز", "الصور", "صور"],
    "music": ["ميوزيك", "الموسيقى", "موسيقى"],
    "videos": ["فيديوز", "الفيديوهات", "فيديوهات"],
    "trash": ["تراش", "سلة المهملات", "المحذوفات", "المهملات", "سله المهملات"],
}

# Math terms and spoken symbols normalization (English, Arabic, and mixed forms)
_SPOKEN_MATH_PATTERNS = [
    # Powers and roots (higher precedence)
    (re.compile(r"\b(?:square\s+root\s+of|square\s+root)\b", re.IGNORECASE), "√"),
    (re.compile(r"\b(?:الجذر\s+التربيعي\s+لـ?|جذر)\b", re.IGNORECASE), "√"),
    (re.compile(r"\b(?:to\s+the\s+power\s+of|power\s+of|raised\s+to)\b", re.IGNORECASE), "^"),
    (re.compile(r"\b(?:أس|اس|مرفوع\s+لأس|مرفوع\s+لاس)\b", re.IGNORECASE), "^"),
    (re.compile(r"\b(?:squared)\b", re.IGNORECASE), "^2"),
    (re.compile(r"\b(?:تربيع|مربع|أس\s+اتنين|اس\s+اتنين|اس\s+٢|أس\s+٢)\b", re.IGNORECASE), "^2"),
    (re.compile(r"\b(?:cubed)\b", re.IGNORECASE), "^3"),
    (re.compile(r"\b(?:تكعيب|مكعب|أس\s+تلاتة|اس\s+تلاتة|أس\s+ثلاثة|اس\s+٣)\b", re.IGNORECASE), "^3"),

    # Multiplied by / divided by (restrict common Arabic prepositions "في"/"على"/"over" to math contexts)
    (re.compile(r"\b(?:multiplied\s+by|times)\b", re.IGNORECASE), "*"),
    (re.compile(r"\b(?:مضروب\s+في|مضروبة\s+في|تايمز|ضرب)\b", re.IGNORECASE), "*"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+في\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "*"),
    (re.compile(r"\b(?:divided\s+by|divide\s+by)\b", re.IGNORECASE), "/"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+over\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "/"),
    (re.compile(r"\b(?:مقسوم\s+على|مقسوم\s+علي|مقسومة\s+على|مقسومة\s+علي|قسمة)\b", re.IGNORECASE), "/"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+(?:على|علي)\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "/"),

    # Not equal / Equals
    (re.compile(r"\b(?:not\s+equal\s+to|not\s+equal|does\s+not\s+equal)\b", re.IGNORECASE), "!="),
    (re.compile(r"\b(?:لا\s+يساوي|مش\s+بيساوي|مش\s+يساوي)\b", re.IGNORECASE), "!="),
    (re.compile(r"\b(?:equals|equal\s+to|equal)\b", re.IGNORECASE), "="),
    (re.compile(r"\b(?:يساوي|تساوي|بيساوي)\b", re.IGNORECASE), "="),

    # Plus / Minus
    (re.compile(r"\b(?:plus)\b", re.IGNORECASE), "+"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+add\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "+"),
    (re.compile(r"\b(?:زائد|زايد|بلس)\b", re.IGNORECASE), "+"),
    (re.compile(r"\b(?:minus|subtract)\b", re.IGNORECASE), "-"),
    (re.compile(r"\b(?:ناقص|طرح|ماينس)\b", re.IGNORECASE), "-"),

    # Parentheses
    (re.compile(r"\b(?:open\s+parenthesis|open\s+bracket|افتح\s+قوس)\b", re.IGNORECASE), "("),
    (re.compile(r"\b(?:close\s+parenthesis|close\s+bracket|اقفل\s+قوس)\b", re.IGNORECASE), ")"),

    # Percent / greater / less
    (re.compile(r"\b(?:percent|percentage)\b", re.IGNORECASE), "%"),
    (re.compile(r"\b(?:في\s+المية|في\s+المائة|بالمية|بالمائة)\b", re.IGNORECASE), "%"),
    (re.compile(r"\b(?:greater\s+than\s+or\s+equal\s+to)\b", re.IGNORECASE), ">="),
    (re.compile(r"\b(?:less\s+than\s+or\s+equal\s+to)\b", re.IGNORECASE), "<="),
    (re.compile(r"\b(?:greater\s+than|more\s+than)\b", re.IGNORECASE), ">"),
    (re.compile(r"\b(?:less\s+than)\b", re.IGNORECASE), "<"),
    (re.compile(r"\b(?:أكبر\s+من\s+أو\s+يساوي|اكبر\s+من\s+او\s+يساوي)\b", re.IGNORECASE), ">="),
    (re.compile(r"\b(?:أصغر\s+من\s+أو\s+يساوي|اصغر\s+من\s+او\s+يساوي)\b", re.IGNORECASE), "<="),
    (re.compile(r"\b(?:أكبر\s+من|اكبر\s+من)\b", re.IGNORECASE), ">"),
    (re.compile(r"\b(?:أصغر\s+من|اصغر\s+من)\b", re.IGNORECASE), "<"),
]


def normalize_spoken_math(text: str) -> str:
    """Convert spoken math words into standard symbolic notation."""
    if not text:
        return ""
    result = str(text)
    for pattern, sym in _SPOKEN_MATH_PATTERNS:
        result = pattern.sub(f" {sym} ", result)
    # Clean up spaces around math symbols
    result = re.sub(r"\s+", " ", result).strip()
    result = re.sub(r"\s*([+\-*/=^><√])\s*", r" \1 ", result)
    result = re.sub(r"√\s+", "√", result)
    result = re.sub(r"\s*\^\s*", "^", result)
    return re.sub(r"\s+", " ", result).strip()


# Ordered multi-character Latin -> Arabic phonetic rules (longest match first).
_LATIN_DIGRAPHS_TO_AR = [
    ("tion", "شن"),
    ("sion", "جن"),
    ("ough", "و"),
    ("igh", "اي"),
    ("sh", "ش"),
    ("ch", "تش"),
    ("kh", "خ"),
    ("th", "ث"),
    ("dh", "ذ"),
    ("gh", "غ"),
    ("ph", "ف"),
    ("zh", "ج"),
    ("oo", "و"),
    ("ou", "و"),
    ("ee", "ي"),
    ("ei", "ي"),
    ("ie", "ي"),
    ("ai", "اي"),
    ("ay", "اي"),
    ("ea", "ي"),
    ("aa", "ا"),
]

_LATIN_CHAR_TO_AR = {
    "a": "ا",
    "b": "ب",
    "c": "ك",
    "d": "د",
    "e": "ي",
    "f": "ف",
    "g": "ج",
    "h": "ه",
    "i": "ي",
    "j": "ج",
    "k": "ك",
    "l": "ل",
    "m": "م",
    "n": "ن",
    "o": "و",
    "p": "ب",
    "q": "ق",
    "r": "ر",
    "s": "س",
    "t": "ت",
    "u": "و",
    "v": "ف",
    "w": "و",
    "x": "كس",
    "y": "ي",
    "z": "ز",
    # Common Franco-Arabic (Arabizi) digits inside words
    "2": "ا",
    "3": "ع",
    "5": "خ",
    "6": "ط",
    "7": "ح",
    "8": "ق",
    "9": "ص",
}

_AR_TO_LATIN = {
    "ا": "a", "أ": "a", "إ": "e", "آ": "a", "ٱ": "a",
    "ب": "b", "ت": "t", "ث": "th", "ج": "j", "ح": "h",
    "خ": "kh", "د": "d", "ذ": "dh", "ر": "r", "ز": "z",
    "س": "s", "ش": "sh", "ص": "s", "ض": "d", "ط": "t",
    "ظ": "z", "ع": "a", "غ": "gh", "ف": "f", "ق": "q",
    "ك": "k", "ل": "l", "م": "m", "ن": "n", "ه": "h",
    "ة": "a", "و": "o", "ي": "i", "ى": "a", "ئ": "i",
    "ؤ": "o", "ء": "",
}


def normalize_text(text: str) -> str:
    """Normalize whitespace, case, and Arabic character variants for comparison."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _ARABIC_MARKS.sub("", s)
    s = s.translate(_ARABIC_UNIFY)
    s = s.casefold().strip()
    return re.sub(r"\s+", " ", s)


def compact_text(text: str) -> str:
    """Collapse spaces, underscores, and hyphens after normalization."""
    return re.sub(r"[\s_\-]+", "", normalize_text(text))


def contains_arabic(text: str) -> bool:
    return bool(_ARABIC_CHAR_RE.search(str(text or "")))


def contains_latin(text: str) -> bool:
    return bool(_LATIN_CHAR_RE.search(str(text or "")))


def transliterate_arabic_to_english(text: str) -> list[str]:
    """Convert an Arabic-script name to plausible Latin phonetic spellings."""
    cleaned = normalize_text(text)
    if not cleaned or not contains_arabic(cleaned):
        return []

    out = []
    for ch in cleaned:
        out.append(_AR_TO_LATIN.get(ch, ch))
    primary = re.sub(r"\s+", " ", "".join(out)).strip()

    variants = []
    if primary:
        variants.append(primary)
        # Common vowel/consonant alternatives (p/b, v/f, g/j)
        alt_g = primary.replace("j", "g")
        if alt_g not in variants:
            variants.append(alt_g)
        alt_p = primary.replace("b", "p")
        if alt_p not in variants:
            variants.append(alt_p)
    return variants


def _transliterate_latin_word_to_arabic(word: str, drop_vowels: str = "none") -> str:
    w = word.lower()
    i = 0
    out = []
    while i < len(w):
        matched = False
        for src, dst in _LATIN_DIGRAPHS_TO_AR:
            if w.startswith(src, i):
                out.append(dst)
                i += len(src)
                matched = True
                break
        if matched:
            continue

        ch = w[i]
        # Collapse consecutive identical letters like "ll" -> "l"
        if i + 1 < len(w) and w[i + 1] == ch and ch.isalpha():
            i += 1
        # Optional omission of medial short vowels for closer Arabic orthography
        if 0 < i < len(w) - 1:
            if drop_vowels == "all" and ch in ("a", "e", "i", "o", "u"):
                i += 1
                continue
            if drop_vowels == "short_ae" and ch in ("a", "e"):
                i += 1
                continue

        out.append(_LATIN_CHAR_TO_AR.get(ch, ch))
        i += 1
    return "".join(out)


def transliterate_english_to_arabic(text: str) -> list[str]:
    """Convert a Latin/English name into normalized Arabic-script candidate strings."""
    raw = str(text or "").strip()
    if not raw:
        return []

    variants = []
    lowered = raw.casefold()

    # Check extensible alias map first
    for eng, ar_list in ALIAS_MAP.items():
        if lowered == eng:
            for item in ar_list:
                norm_item = normalize_text(item)
                if norm_item and norm_item not in variants:
                    variants.append(norm_item)

    if contains_latin(raw):
        # Preserve file extension separately if present (e.g., "taqrir.pdf" -> "تقرير.pdf")
        ext = ""
        stem = raw
        if "." in raw and not raw.startswith(".") and " " not in raw.rsplit(".", 1)[1]:
            base, maybe_ext = raw.rsplit(".", 1)
            if 1 <= len(maybe_ext) <= 6 and maybe_ext.isalnum():
                stem = base
                ext = "." + maybe_ext

        words = re.split(r"[\s_\-]+", stem.strip())
        short_ae_ar = " ".join(
            _transliterate_latin_word_to_arabic(w, drop_vowels="short_ae")
            for w in words if w
        ).strip()
        full_ar = " ".join(
            _transliterate_latin_word_to_arabic(w, drop_vowels="none")
            for w in words if w
        ).strip()
        compact_ar = " ".join(
            _transliterate_latin_word_to_arabic(w, drop_vowels="all")
            for w in words if w
        ).strip()

        for cand in (short_ae_ar, full_ar, compact_ar):
            if not cand:
                continue
            cand_norm = normalize_text(cand + ext)
            if cand_norm and cand_norm not in variants:
                variants.append(cand_norm)
            if ext:
                cand_stem = normalize_text(cand)
                if cand_stem and cand_stem not in variants:
                    variants.append(cand_stem)

    # Also include normalized form if already Arabic
    if contains_arabic(raw):
        norm_raw = normalize_text(raw)
        if norm_raw and norm_raw not in variants:
            variants.append(norm_raw)

    return variants


class BilingualNameResolver:
    """Two-stage name resolver: English/normalized first, Arabic script fallback second."""

    def __init__(self, extra_aliases=None):
        self.aliases = {k.casefold(): list(v) for k, v in ALIAS_MAP.items()}
        if extra_aliases:
            for k, v in extra_aliases.items():
                self.aliases[str(k).casefold()] = list(v)

    def english_candidates(self, target, english_phonetic=None, symbol_variant=None):
        """Return ordered Stage-1 queries: literal/normalized + phonetic + symbol + Arabic->Latin."""
        ordered = []

        def add(val):
            s = str(val or "").strip()
            if s and s.casefold() not in {x.casefold() for x in ordered}:
                ordered.append(s)

        add(target)
        add(english_phonetic)
        add(symbol_variant)

        # Reverse-alias lookup if user gave Arabic name of an English folder
        norm_target = normalize_text(target)
        for eng, ar_list in self.aliases.items():
            if any(normalize_text(a) == norm_target for a in ar_list):
                add(eng)

        # If target is Arabic script and no English match found yet in literal forms,
        # also provide transliterated English candidates in Stage 1.
        if contains_arabic(target):
            for lat in transliterate_arabic_to_english(target):
                add(lat)

        return ordered

    def arabic_fallback_candidates(self, target, english_phonetic=None):
        """Return ordered Stage-2 queries transliterated/normalized into Arabic script."""
        ordered = []

        def add(val):
            s = str(val or "").strip()
            if s and s not in ordered:
                ordered.append(s)

        for src in (target, english_phonetic):
            if not src or not str(src).strip():
                continue
            for ar in transliterate_english_to_arabic(str(src)):
                add(ar)

        return ordered
