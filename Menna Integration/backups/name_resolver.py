"""Modular bilingual name normalization and English-first -> Arabic fallback resolution.

Designed so additional aliases, phonetic mappings, or fuzzy rules can be
plugged into ``ALIAS_MAP`` or the transliteration tables without touching
the File Manager executor logic.
"""

import difflib
import re
import unicodedata
from pathlib import Path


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
_EASTERN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")

_EN_UNITS = {
    "zero": 0, "oh": 0, "one": 1, "a": 1, "an": 1, "two": 2, "three": 3,
    "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_EN_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_EN_SCALES = {
    "hundred": 100,
    "thousand": 1000,
    "million": 1000000,
    "billion": 1000000000,
}

# Normalized Arabic number words (after _ARABIC_UNIFY & diacritic removal: ة->ه, أ/إ/آ->ا, ى->ي)
_AR_UNITS = {
    "صفر": 0,
    "واحد": 1, "واحده": 1, "احد": 1, "احدي": 1,
    "اتنين": 2, "اثنين": 2, "اثنان": 2, "تنين": 2, "اتنان": 2,
    "تلاته": 3, "ثلاثه": 3, "تلات": 3, "ثلاث": 3,
    "اربعه": 4, "اربع": 4,
    "خمسه": 5, "خمس": 5,
    "سته": 6, "ست": 6,
    "سبعه": 7, "سبع": 7,
    "تمانيه": 8, "ثمانيه": 8, "تمان": 8, "ثمان": 8,
    "تسعه": 9, "تسع": 9,
    "عشره": 10, "عشر": 10,
    "حداشر": 11, "احداشر": 11,
    "اتناشر": 12, "اثناشر": 12,
    "تلتاشر": 13, "تلاتاشر": 13, "ثلاثه عشر": 13,
    "اربعتاشر": 14, "اربعطاشر": 14,
    "خمستاشر": 15, "خمسطاشر": 15,
    "ستاشر": 16, "سطاشر": 16,
    "سبعتاشر": 17, "سبعطاشر": 17,
    "تمنتاشر": 18, "تمانتاشر": 18, "ثمنتاشر": 18,
    "تسعتاشر": 19, "تسعطاشر": 19,
}
_AR_TENS = {
    "عشرين": 20, "عشرون": 20,
    "تلاتين": 30, "ثلاثين": 30, "ثلاثون": 30, "تلاتون": 30,
    "اربعين": 40, "اربعون": 40,
    "خمسين": 50, "خمسون": 50,
    "ستين": 60, "ستون": 60,
    "سبعين": 70, "سبعون": 70,
    "تمانين": 80, "ثمانين": 80, "ثمانون": 80,
    "تسعين": 90, "تسعون": 90,
}
_AR_HUNDREDS = {
    "ميه": 100, "مايه": 100, "مائه": 100, "مئه": 100,
    "ميتين": 200, "مئتين": 200, "مائتين": 200, "مايتين": 200, "مئتان": 200,
    "تلتميه": 300, "تلاتميه": 300, "ثلاثميه": 300, "ثلاثمائه": 300, "ثلاثمئه": 300,
    "ربعميه": 400, "اربعميه": 400, "اربعمائه": 400, "اربعمئه": 400,
    "خمسميه": 500, "خمسمائه": 500, "خمسمئه": 500,
    "ستميه": 600, "ستمائه": 600, "ستمئه": 600,
    "سبعميه": 700, "سبعمائه": 700, "سبعمئه": 700,
    "تمنميه": 800, "تمانميه": 800, "ثمانميه": 800, "ثمانمائه": 800, "ثمانمئه": 800,
    "تسعميه": 900, "تسعمائه": 900, "تسعمئه": 900,
}
_AR_SCALES = {
    "الف": 1000, "الفين": 2000, "الفان": 2000, "الاف": 1000,
    "مليون": 1000000, "مليونين": 2000000, "ملايين": 1000000,
}
_AR_ALL_NUM_WORDS = (
    set(_AR_UNITS) | set(_AR_TENS) | set(_AR_HUNDREDS) | set(_AR_SCALES)
)
_EN_ALL_NUM_WORDS = set(_EN_UNITS) | set(_EN_TENS) | set(_EN_SCALES)


def _norm_num_token(tok: str) -> str:
    s = unicodedata.normalize("NFKC", tok)
    s = _ARABIC_MARKS.sub("", s)
    s = s.translate(_ARABIC_UNIFY).translate(_EASTERN_DIGITS)
    return s.casefold()


def _split_attached_wa(tokens: list[str]) -> list[str]:
    """Split Arabic attached 'و' (e.g. 'وعشرين' -> 'و', 'عشرين') when followed by a number word or digit."""
    out = []
    for tok in tokens:
        nt = _norm_num_token(tok)
        if nt.startswith("و") and len(nt) >= 3:
            rest = nt[1:]
            if rest in _AR_ALL_NUM_WORDS or rest.isdigit():
                out.append("و")
                out.append(rest)
                continue
        out.append(tok)
    return out


def _parse_number_span(tokens: list[str], start: int) -> tuple[str | None, int]:
    """Try to parse a spoken Arabic/English/mixed number starting at *start*.

    Returns (numeric_string, next_index) or (None, start).
    """
    n = len(tokens)
    if start >= n:
        return None, start

    first_norm = _norm_num_token(tokens[start])
    if first_norm in ("and", "و"):
        return None, start
    if first_norm in ("a", "an"):
        if start + 1 >= n or _norm_num_token(tokens[start + 1]) not in _EN_SCALES:
            return None, start

    total = 0
    current = 0
    saw_number = False
    i = start
    decimal_digits = None

    while i < n:
        tok = _norm_num_token(tokens[i])

        if tok in ("and", "و"):
            if not saw_number or i + 1 >= n:
                break
            nxt = _norm_num_token(tokens[i + 1])
            if nxt in _EN_ALL_NUM_WORDS or nxt in _AR_ALL_NUM_WORDS or nxt.isdigit():
                i += 1
                continue
            if nxt in ("نص", "نصف", "half"):
                decimal_digits = "5"
                i += 2
                break
            if nxt in ("ربع", "quarter"):
                decimal_digits = "25"
                i += 2
                break
            break

        if tok in ("point", "dot", "بوينت", "فاصله", "نقطه") and saw_number and decimal_digits is None:
            j = i + 1
            frac_parts = []
            while j < n:
                ft = _norm_num_token(tokens[j])
                if ft.isdigit():
                    frac_parts.append(ft)
                    j += 1
                elif ft in _EN_UNITS and _EN_UNITS[ft] < 10 and ft not in ("a", "an"):
                    frac_parts.append(str(_EN_UNITS[ft]))
                    j += 1
                elif ft in _AR_UNITS and _AR_UNITS[ft] < 10:
                    frac_parts.append(str(_AR_UNITS[ft]))
                    j += 1
                else:
                    break
            if frac_parts:
                decimal_digits = "".join(frac_parts)
                i = j
            break

        if i + 1 < n and _norm_num_token(tokens[i + 1]) in ("عشر", "عشره") and tok in _AR_UNITS and 1 <= _AR_UNITS[tok] <= 9:
            current += 10 + _AR_UNITS[tok]
            saw_number = True
            i += 2
            continue

        if tok in _EN_UNITS:
            if tok in ("a", "an") and (i + 1 >= n or _norm_num_token(tokens[i + 1]) not in _EN_SCALES):
                break
            current += _EN_UNITS[tok]
            saw_number = True
            i += 1
        elif tok in _EN_TENS:
            current += _EN_TENS[tok]
            saw_number = True
            i += 1
        elif tok in _EN_SCALES:
            scale = _EN_SCALES[tok]
            if current == 0:
                current = 1
            current *= scale
            if scale >= 1000:
                total += current
                current = 0
            saw_number = True
            i += 1
        elif tok in _AR_UNITS:
            current += _AR_UNITS[tok]
            saw_number = True
            i += 1
        elif tok in _AR_TENS:
            current += _AR_TENS[tok]
            saw_number = True
            i += 1
        elif tok in _AR_HUNDREDS:
            current += _AR_HUNDREDS[tok]
            saw_number = True
            i += 1
        elif tok in _AR_SCALES:
            scale = _AR_SCALES[tok]
            if tok in ("الفين", "الفان"):
                total += 2000
                current = 0
            elif tok == "مليونين":
                total += 2000000
                current = 0
            else:
                if current == 0:
                    current = 1
                total += current * scale
                current = 0
            saw_number = True
            i += 1
        elif tok.isdigit() and not saw_number:
            if i + 1 < n and _norm_num_token(tokens[i + 1]) in (set(_EN_SCALES) | set(_AR_SCALES)):
                current += int(tok)
                saw_number = True
                i += 1
            else:
                break
        else:
            break

    if not saw_number:
        return None, start

    val = total + current
    if decimal_digits is not None:
        return f"{val}.{decimal_digits}", i
    return str(val), i


def words_to_numbers(text: str) -> str:
    """Convert spoken/written Arabic, English, and mixed number words into digits."""
    if not text:
        return ""
    raw = str(text).translate(_EASTERN_DIGITS)
    raw = re.sub(
        r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)-([a-zA-Z]+)\b",
        r"\1 \2",
        raw,
        flags=re.IGNORECASE,
    )
    raw = re.sub(r"([+\-*/=^()√%×÷])", r" \1 ", raw)
    tokens = _split_attached_wa(raw.split())
    out = []
    i = 0
    while i < len(tokens):
        num_str, next_i = _parse_number_span(tokens, i)
        if num_str is not None:
            out.append(num_str)
            i = next_i
        else:
            out.append(tokens[i])
            i += 1
    return " ".join(out)


def normalize_spoken_numbers(text: str) -> str:
    """Alias for converting spoken Arabic/English number words to digits."""
    return words_to_numbers(text)


_SPOKEN_MATH_PATTERNS = [
    (re.compile(r"\b(?:square\s+root\s+of|square\s+root)\b", re.IGNORECASE), "√"),
    (re.compile(r"\b(?:الجذر\s+التربيعي\s+لـ?|جذر)\b", re.IGNORECASE), "√"),
    (re.compile(r"\b(?:to\s+the\s+power\s+of|power\s+of|raised\s+to)\b", re.IGNORECASE), "^"),
    (re.compile(r"\b(?:أس|اس|مرفوع\s+لأس|مرفوع\s+لاس)\b", re.IGNORECASE), "^"),
    (re.compile(r"\b(?:squared)\b", re.IGNORECASE), "^2"),
    (re.compile(r"\b(?:تربيع|مربع|أس\s+اتنين|اس\s+اتنين|اس\s+2|أس\s+2)\b", re.IGNORECASE), "^2"),
    (re.compile(r"\b(?:cubed)\b", re.IGNORECASE), "^3"),
    (re.compile(r"\b(?:تكعيب|مكعب|أس\s+تلاتة|اس\s+تلاتة|أس\s+ثلاثة|اس\s+3|أس\s+3)\b", re.IGNORECASE), "^3"),

    (re.compile(r"\b(?:multiplied\s+by|times)\b", re.IGNORECASE), "*"),
    (re.compile(r"(?<=[0-9\)\]])\s*[xX×]\s*(?=[0-9\(\[√\-])"), " * "),
    (re.compile(r"\b(?:مضروب\s+في|مضروبة\s+في|تايمز|ضرب)\b", re.IGNORECASE), "*"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+في\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "*"),
    (re.compile(r"\b(?:divided\s+by|divide\s+by)\b", re.IGNORECASE), "/"),
    (re.compile(r"(?<=[0-9\)\]])\s*÷\s*(?=[0-9\(\[√\-])"), " / "),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+over\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "/"),
    (re.compile(r"\b(?:مقسوم\s+على|مقسوم\s+علي|مقسومة\s+على|مقسومة\s+علي|قسمة|على|علي)\b(?=[\s0-9\(])", re.IGNORECASE), "/"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+(?:على|علي)\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "/"),

    (re.compile(r"\b(?:not\s+equal\s+to|not\s+equal|does\s+not\s+equal)\b", re.IGNORECASE), "!="),
    (re.compile(r"\b(?:لا\s+يساوي|مش\s+بيساوي|مش\s+يساوي)\b", re.IGNORECASE), "!="),
    (re.compile(r"\b(?:equals|equal\s+to|equal)\b", re.IGNORECASE), "="),
    (re.compile(r"\b(?:يساوي|تساوي|بيساوي|بتساوي)\b", re.IGNORECASE), "="),

    (re.compile(r"\b(?:plus)\b", re.IGNORECASE), "+"),
    (re.compile(r"(?<=[0-9\u0660-\u0669a-zA-Z\)\]])\s+add\s+(?=[0-9\u0660-\u0669a-zA-Z\(\[√])", re.IGNORECASE), "+"),
    (re.compile(r"\b(?:زائد|زايد|بلس)\b", re.IGNORECASE), "+"),
    (re.compile(r"\b(?:minus|subtract)\b", re.IGNORECASE), "-"),
    (re.compile(r"\b(?:ناقص|نقص|ناقصة|طرح|ماينس|ماينص|سالب)\b", re.IGNORECASE), "-"),

    (re.compile(r"\b(?:open\s+parenthesis|open\s+bracket|افتح\s+قوس)\b", re.IGNORECASE), "("),
    (re.compile(r"\b(?:close\s+parenthesis|close\s+bracket|اقفل\s+قوس)\b", re.IGNORECASE), ")"),

    (re.compile(r"\b(?:percent|percentage)\b", re.IGNORECASE), "%"),
    (re.compile(r"\b(?:في\s+المية|في\s+المائة|في\s+الميه|بالمية|بالمائة|بالميه)\b", re.IGNORECASE), "%"),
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
    """Convert spoken Arabic/English number words and math terms into clean symbolic notation."""
    if not text:
        return ""
    result = words_to_numbers(str(text))
    for pattern, sym in _SPOKEN_MATH_PATTERNS:
        result = pattern.sub(f" {sym} ", result)
    result = re.sub(r"\s+", " ", result).strip()
    result = re.sub(r"\s*([+\-*/=^><√%])\s*", r" \1 ", result)
    result = re.sub(r"√\s+", "√", result)
    result = re.sub(r"\s*\^\s*", "^", result)
    return re.sub(r"\s+", " ", result).strip()


_CALC_WRAPPER_RE = re.compile(
    r"\b(?:calculate|compute|evaluate|solve|what\s+is|what's|whats|type|enter|write|"
    r"in\s+calculator|on\s+calculator|the\s+calculator|calculator|"
    r"احسب|احسبي|احسبلي|اكتب|اكتبي|اكتبلي|بتساوي\s+كام|يساوي\s+كام|كام|"
    r"في\s+الحاسبة|في\s+الحاسبه|في\s+الاله\s+الحاسبه|في\s+الآلة\s+الحاسبة|"
    r"على\s+الحاسبة|علي\s+الحاسبه)\b",
    re.IGNORECASE,
)


def extract_math_expression(text: str) -> str | None:
    """Extract a clean arithmetic expression if *text* represents a math calculation, else None."""
    if not text:
        return None
    converted = normalize_spoken_math(text)
    cleaned = _CALC_WRAPPER_RE.sub(" ", converted)
    cleaned = re.sub(r"[؟?،,!]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    compact = cleaned.replace(" ", "").rstrip("=")
    if not compact:
        return None
    if re.fullmatch(r"[0-9.\+\-\*/\^()%√]+", compact) and re.search(r"[0-9]", compact) and re.search(r"[\+\-\*/\^%√]", compact):
        if re.fullmatch(r"-\d+(?:\.\d+)?", compact):
            return None
        return compact
    return None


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
    "a": "ا", "b": "ب", "c": "ك", "d": "د", "e": "ي", "f": "ف",
    "g": "ج", "h": "ه", "i": "ي", "j": "ج", "k": "ك", "l": "ل",
    "m": "م", "n": "ن", "o": "و", "p": "ب", "q": "ق", "r": "ر",
    "s": "س", "t": "ت", "u": "و", "v": "ف", "w": "و", "x": "كس",
    "y": "ي", "z": "ز",
    "2": "ا", "3": "ع", "5": "خ", "6": "ط", "7": "ح", "8": "ق", "9": "ص",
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


def detect_script_and_case_hints(text: str) -> dict:
    """Detect explicit user hints about script (arabic/english) or letter case (upper/lower)."""
    norm = normalize_text(text)
    script = None
    if re.search(r"(?:بالعربي|عربي|بحروف\s*عربي|\barabic\b)", norm):
        script = "arabic"
    elif re.search(r"(?:بالانجليزي|انجليزي|انجلش|بالانجلش|\benglish\b)", norm):
        script = "english"

    case = None
    if re.search(r"(?:كابيتال|الكابيتال|حروف\s*كبيره|\bcapital\b|\buppercase\b|\ball\s*caps\b)", norm):
        case = "upper"
    elif re.search(r"(?:سمول|السمول|حروف\s*صغيره|\bsmall\b|\blowercase\b)", norm):
        case = "lower"

    return {"script": script, "case": case}


def rank_and_disambiguate_names(
    names: list[str],
    query: str = "",
    english_phonetic: str | None = None,
    raw_utterance: str = "",
) -> dict:
    """Rank candidate filenames/foldernames and indicate whether choice is unambiguous."""
    if not names:
        return {"best": None, "ambiguous": False, "ranked": []}
    if len(names) == 1:
        return {"best": names[0], "ambiguous": False, "ranked": [(names[0], 1.0)]}

    queries = [str(q).strip() for q in (query, english_phonetic) if q and str(q).strip()]
    if not queries:
        return {"best": None, "ambiguous": True, "ranked": [(n, 0.0) for n in names]}

    scored = []
    for name in names:
        stem = Path(name).stem
        best_score = 0.0
        for q in queries:
            if name == q or stem == q:
                best_score = max(best_score, 1.0)
            elif name.casefold() == q.casefold() or stem.casefold() == q.casefold():
                best_score = max(best_score, 0.92)
            elif compact_text(name) == compact_text(q) or compact_text(stem) == compact_text(q):
                best_score = max(best_score, 0.88)
            else:
                ratio = max(
                    difflib.SequenceMatcher(None, normalize_text(name), normalize_text(q)).ratio(),
                    difflib.SequenceMatcher(None, normalize_text(stem), normalize_text(q)).ratio(),
                )
                best_score = max(best_score, ratio * 0.8)
        scored.append((name, best_score))

    scored.sort(key=lambda item: item[1], reverse=True)
    top_name, top_score = scored[0]
    second_score = scored[1][1]
    ambiguous = (top_score - second_score) < 0.05
    return {"best": top_name, "ambiguous": ambiguous, "ranked": scored}


def transliterate_arabic_to_english(text: str) -> list[str]:
    """Convert an Arabic-script name to plausible Latin phonetic spellings."""
    cleaned = normalize_text(text)
    if not cleaned or not contains_arabic(cleaned):
        return []

    out = []
    for idx, ch in enumerate(cleaned):
        is_word_start = (idx == 0 or cleaned[idx - 1] in (" ", "-", "_"))
        if is_word_start and ch == "ي":
            out.append("y")
        elif is_word_start and ch == "و":
            out.append("w")
        else:
            out.append(_AR_TO_LATIN.get(ch, ch))
    primary = re.sub(r"\s+", " ", "".join(out)).strip()

    variants = []
    if primary:
        variants.append(primary)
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
        if i + 1 < len(w) and w[i + 1] == ch and ch.isalpha():
            i += 1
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

    for eng, ar_list in ALIAS_MAP.items():
        if lowered == eng:
            for item in ar_list:
                norm_item = normalize_text(item)
                if norm_item and norm_item not in variants:
                    variants.append(norm_item)

    if contains_latin(raw):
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

    if contains_arabic(raw):
        norm_raw = normalize_text(raw)
        if norm_raw and norm_raw not in variants:
            variants.append(norm_raw)

    return variants


def _latin_phonetic_skeleton(word: str) -> str:
    """Convert a Latin/transliterated word into a compact phonetic consonant skeleton."""
    w = re.sub(r"[^a-z0-9]", "", str(word or "").casefold())
    if not w:
        return ""
    if w.isdigit():
        return w

    starts_with_vowel = w[0] in ("a", "e", "i", "o", "u")

    out = []
    i = 0
    while i < len(w):
        if w.startswith("ph", i):
            out.append("f")
            i += 2
            continue
        if w.startswith("ck", i):
            out.append("k")
            i += 2
            continue
        if w.startswith("qu", i):
            out.append("k")
            i += 2
            continue
        if w.startswith("sh", i):
            out.append("sh")
            i += 2
            continue
        if w.startswith("ch", i):
            out.append("ch")
            i += 2
            continue
        if w.startswith("kh", i):
            out.append("kh")
            i += 2
            continue
        if w.startswith("gh", i):
            out.append("gh")
            i += 2
            continue
        if w.startswith("th", i):
            out.append("th")
            i += 2
            continue

        ch = w[i]
        while i + 1 < len(w) and w[i + 1] == ch:
            i += 1

        if ch == "x":
            out.append("ks")
        elif ch in ("p", "b"):
            out.append("b")
        elif ch in ("v", "f"):
            out.append("f")
        elif ch in ("q", "k"):
            out.append("k")
        elif ch == "c":
            nxt = w[i + 1] if i + 1 < len(w) else ""
            out.append("s" if nxt in ("e", "i", "y") else "k")
        elif ch in ("g", "j"):
            out.append("j")
        elif ch in ("a", "e", "i", "o", "u"):
            if i == 0 and starts_with_vowel:
                out.append("A")
        elif ch in ("w", "y"):
            if i == 0:
                out.append(ch)
        else:
            out.append(ch)
        i += 1

    skel = "".join(out)
    skel = re.sub(r"(.)\1+", r"\1", skel)
    return skel or w


def canonical_phonetic_keys(text: str, strip_ext: bool = False) -> set[str]:
    """Return shared Arabic/English canonical phonetic keys for cross-language matching."""
    raw = str(text or "").strip()
    if not raw:
        return set()

    ext = ""
    stem = raw
    if strip_ext and "." in raw and not raw.startswith(".") and " " not in raw.rsplit(".", 1)[1]:
        base, maybe_ext = raw.rsplit(".", 1)
        if 1 <= len(maybe_ext) <= 6 and maybe_ext.isalnum():
            stem = base
            ext = "." + maybe_ext.casefold()

    norm = normalize_text(stem)
    if not norm:
        return set()

    keys = set()

    for eng, ar_list in ALIAS_MAP.items():
        if norm == eng or any(normalize_text(a) == norm for a in ar_list):
            keys.add(f"alias:{eng}{ext}")

    latin_forms = [norm] if not contains_arabic(norm) else []
    if contains_arabic(norm):
        ar_trimmed = re.sub(r"ه\b", "", norm).strip() or norm
        for src in dict.fromkeys([norm, ar_trimmed]):
            latin_forms.extend(transliterate_arabic_to_english(src))

    for form in latin_forms:
        words = [w for w in re.split(r"[\s_\-\.]+", form) if w]
        if not words:
            continue
        skels = [_latin_phonetic_skeleton(w) for w in words]
        skels = [s for s in skels if s]
        if skels:
            joined_spaces = "_".join(skels)
            joined_compact = "".join(skels)
            if len(joined_compact) >= 2:
                keys.add(joined_spaces + ext)
                keys.add(joined_compact + ext)
            else:
                keys.add(re.sub(r"[\s_\-]+", "", form) + ext)

    return keys


def canonical_phonetic_key(text: str, strip_ext: bool = False) -> str:
    """Return primary shared canonical phonetic key for *text*."""
    keys = sorted(canonical_phonetic_keys(text, strip_ext=strip_ext))
    return keys[0] if keys else normalize_text(text)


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

        norm_target = normalize_text(target)
        for eng, ar_list in self.aliases.items():
            if any(normalize_text(a) == norm_target for a in ar_list):
                add(eng)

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
