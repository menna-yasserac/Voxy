"""Business & Sales Mode controller for VOXY.

Supports:
1. Live Sales Mode: voice-driven Arabic/English customer purchase recording
   with SQLite persistence, clarification on missing prices, and daily reports.
2. Existing Sales File Analysis: safe, read-only discovery of .csv and .xlsx
   files in Downloads and Desktop, column inspection, metrics, and HTML report.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sales_database import SalesDatabase
from sales_excel import ensure_business_dirs, export_all_sales_files
from sales_report import (
    analyze_sales_file,
    compute_comparison_metrics,
    compute_daily_metrics,
    compute_period_metrics,
    copy_report_to_accessible_dir,
    default_accessible_report_dir,
    default_report_dir,
    parse_comparison_periods,
    parse_report_period,
    write_comparison_html,
    write_dashboard_html,
)


# ---------------------------------------------------------------------------
# Arabic & English Number / Unit / Customer Parsing Helpers
# ---------------------------------------------------------------------------

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")

_EN_UNITS: Dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_EN_TENS: Dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_EN_SCALES: Dict[str, int] = {
    "hundred": 100,
    "thousand": 1000,
}

_AR_NUM_WORDS: Dict[str, int] = {
    "صفر": 0,
    "واحد": 1, "واحدة": 1, "واحده": 1,
    "اتنين": 2, "اثنين": 2, "اثنان": 2, "تنتين": 2,
    "تلاتة": 3, "ثلاثة": 3, "تلاته": 3, "ثلاثه": 3, "ثلاث": 3, "تلات": 3,
    "أربعة": 4, "اربعة": 4, "اربعه": 4, "أربعه": 4, "اربع": 4, "أربع": 4,
    "خمسة": 5, "خمسه": 5, "خمس": 5,
    "ستة": 6, "سته": 6, "ست": 6,
    "سبعة": 7, "سبعه": 7, "سبع": 7,
    "تمانية": 8, "ثمانية": 8, "تمانيه": 8, "ثمانيه": 8, "تمن": 8, "ثمان": 8,
    "تسعة": 9, "تسعه": 9, "تسع": 9,
    "عشرة": 10, "عشره": 10, "عشر": 10,
    "حداشر": 11, "احداشر": 11,
    "اتناشر": 12, "اثناشر": 12,
    "تلتاشر": 13, "ثلاثتاشر": 13,
    "أربعتاشر": 14, "اربعتاشر": 14,
    "خمستاشر": 15, "خمسطاشر": 15,
    "ستاشر": 16,
    "سبعتاشر": 17,
    "تمنتاشر": 18, "ثمنتاشر": 18,
    "تسعتاشر": 19,
    "عشرين": 20, "عشرون": 20,
    "تلاتين": 30, "ثلاثين": 30, "ثلاثون": 30,
    "أربعين": 40, "اربعين": 40, "أربعون": 40,
    "خمسين": 50, "خمسون": 50,
    "ستين": 60, "ستون": 60,
    "سبعين": 70, "سبعون": 70,
    "تمانين": 80, "ثمانين": 80, "ثمانون": 80,
    "تسعين": 90, "تسعون": 90,
    "مية": 100, "ميه": 100, "مئة": 100, "مائة": 100,
    "ميتين": 200, "مئتين": 200, "مائتين": 200,
    "تلتمية": 300, "تلتوميه": 300, "ثلاثمئة": 300, "ثلاثمائة": 300,
    "ربعمية": 400, "ربعميه": 400, "أربعمئة": 400,
    "خمسمية": 500, "خمسميه": 500, "خمسمئة": 500,
    "ستمية": 600, "ستميه": 600, "ستمئة": 600,
    "سبعمية": 700, "سبعميه": 700, "سبعمئة": 700,
    "تمنمية": 800, "تمنميه": 800, "ثمانمئة": 800,
    "تسعمية": 900, "تسعميه": 900, "تسعمئة": 900,
    "ألف": 1000, "الف": 1000,
    "ألفين": 2000, "الفين": 2000,
}

_WORD_NUMBERS: Dict[str, float] = {
    # English
    "one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0,
    "five": 5.0, "six": 6.0, "seven": 7.0, "eight": 8.0, "nine": 9.0,
    "ten": 10.0, "eleven": 11.0, "twelve": 12.0, "dozen": 12.0,
    "half": 0.5, "quarter": 0.25,
    # Arabic
    "واحد": 1.0, "واحدة": 1.0, "واحده": 1.0,
    "اتنين": 2.0, "اثنين": 2.0, "اثنان": 2.0, "تنتين": 2.0,
    "تلاتة": 3.0, "ثلاثة": 3.0, "تلاته": 3.0, "ثلاث": 3.0,
    "أربعة": 4.0, "اربعة": 4.0, "اربعه": 4.0, "اربع": 4.0,
    "خمسة": 5.0, "خمسه": 5.0, "خمس": 5.0,
    "ستة": 6.0, "سته": 6.0, "ست": 6.0,
    "سبعة": 7.0, "سبعه": 7.0, "سبع": 7.0,
    "تمانية": 8.0, "ثمانية": 8.0, "تمانيه": 8.0,
    "تسعة": 9.0, "تسعه": 9.0, "تسع": 9.0,
    "عشرة": 10.0, "عشره": 10.0, "عشر": 10.0,
    "نص": 0.5, "نصف": 0.5, "ربع": 0.25, "تلت": 1.0 / 3.0, "ثلث": 1.0 / 3.0,
}

_ORDINAL_TO_NUM: Dict[str, int] = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4, "fifth": 5, "5th": 5,
    "الاول": 1, "الأول": 1, "اول": 1,
    "التاني": 2, "الثاني": 2, "تاني": 2, "ثاني": 2,
    "التالت": 3, "الثالث": 3, "تالت": 3, "ثالث": 3,
    "الرابع": 4, "رابع": 4,
    "الخامس": 5, "خامس": 5,
}

# Dual Arabic unit nouns -> (quantity=2, singular_unit)
_ARABIC_DUAL_UNITS: Dict[str, str] = {
    "علبتين": "علبة",
    "كرتونتين": "كرتونة",
    "كيلوين": "كيلو",
    "قطعتين": "قطعة",
    "زجاجتين": "زجاجة",
    "كيسين": "كيس",
    "حبتين": "حبة",
    "باكوين": "باكو",
    "برطمانين": "برطمان",
}

_UNIT_WORDS: Dict[str, str] = {
    # English
    "box": "box", "boxes": "box",
    "carton": "carton", "cartons": "carton",
    "kg": "kg", "kilo": "kg", "kilos": "kg", "kilogram": "kg", "kilograms": "kg",
    "gram": "gram", "grams": "gram", "g": "gram",
    "piece": "piece", "pieces": "piece", "pc": "piece", "pcs": "piece",
    "pack": "pack", "packs": "pack", "packet": "pack", "packets": "pack",
    "bottle": "bottle", "bottles": "bottle",
    "can": "can", "cans": "can",
    "bag": "bag", "bags": "bag",
    "jar": "jar", "jars": "jar",
    # Arabic
    "علبة": "علبة", "علبه": "علبة", "علب": "علبة",
    "كرتونة": "كرتونة", "كرتونه": "كرتونة", "كراتين": "كرتونة",
    "كيلو": "كيلو", "كيلوجرام": "كيلو", "كيلوغرام": "كيلو",
    "جرام": "جرام", "غرام": "جرام",
    "قطعة": "قطعة", "قطعه": "قطعة", "قطع": "قطعة",
    "زجاجة": "زجاجة", "زجاجه": "زجاجة", "ازازة": "زجاجة",
    "كيس": "كيس", "أكياس": "كيس", "اكياس": "كيس",
    "باكو": "باكو", "حبة": "حبة", "حبه": "حبة",
    "برطمان": "برطمان",
}


def _normalize_digits(text: str) -> str:
    return text.translate(_ARABIC_DIGITS)


def normalize_numbers(text: str) -> str:
    """Normalize Arabic-Indic digits and spoken Arabic/English numbers to Western digits."""
    if not text:
        return ""
    norm = _normalize_digits(text)

    # 1. Normalize English spoken numbers (e.g. "twenty-five", "one hundred", "fifty")
    tokens = norm.split()
    out_en: List[str] = []
    i = 0
    while i < len(tokens):
        raw_tok = tokens[i]
        m_punct = re.match(r"^([^A-Za-z]*)([A-Za-z]+(?:-[A-Za-z]+)*)([^A-Za-z]*)$", raw_tok)
        if not m_punct:
            out_en.append(raw_tok)
            i += 1
            continue

        lead, core, trail = m_punct.group(1), m_punct.group(2).casefold(), m_punct.group(3)
        # Check hyphenated like "twenty-five"
        parts = core.split("-")
        is_en_num = all(p in _EN_UNITS or p in _EN_TENS or p in _EN_SCALES for p in parts)
        if not is_en_num:
            out_en.append(raw_tok)
            i += 1
            continue

        # Consume consecutive English number tokens (and optional "and" between hundred/thousand and units)
        total = 0
        current = 0
        j = i
        last_trail = trail
        while j < len(tokens):
            m_j = re.match(r"^([^A-Za-z]*)([A-Za-z]+(?:-[A-Za-z]+)*)([^A-Za-z]*)$", tokens[j])
            if not m_j:
                break
            if j > i and m_j.group(1):
                break
            c_j = m_j.group(2).casefold()
            if c_j == "and" and j > i and j + 1 < len(tokens):
                # Peek next token to see if it's a number word
                nxt = re.sub(r"[^A-Za-z-]", "", tokens[j + 1]).casefold()
                if any(p in _EN_UNITS or p in _EN_TENS or p in _EN_SCALES for p in nxt.split("-")):
                    j += 1
                    continue
                break
            p_j = c_j.split("-")
            if not all(p in _EN_UNITS or p in _EN_TENS or p in _EN_SCALES for p in p_j):
                break
            for p in p_j:
                if p in _EN_UNITS:
                    current += _EN_UNITS[p]
                elif p in _EN_TENS:
                    current += _EN_TENS[p]
                elif p == "hundred":
                    current = (current if current > 0 else 1) * 100
                elif p == "thousand":
                    current = (current if current > 0 else 1) * 1000
                    total += current
                    current = 0
            last_trail = m_j.group(3)
            j += 1
            if last_trail:
                break

        val = total + current
        out_en.append(f"{lead}{val}{last_trail}")
        i = j

    # 2. Normalize Arabic spoken numbers (e.g. "خمسة وعشرين", "مية", "ألف وميتين")
    tokens2 = " ".join(out_en).split()
    out_ar: List[str] = []
    i = 0
    while i < len(tokens2):
        raw_tok = tokens2[i]
        m_ar = re.match(r"^([^\u0600-\u06FF]*)([\u0600-\u06FF]+)([^\u0600-\u06FF]*)$", raw_tok)
        if not m_ar:
            out_ar.append(raw_tok)
            i += 1
            continue

        lead, core, trail = m_ar.group(1), m_ar.group(2), m_ar.group(3)
        if core not in _AR_NUM_WORDS:
            out_ar.append(raw_tok)
            i += 1
            continue

        total = _AR_NUM_WORDS[core]
        j = i + 1
        last_trail = trail
        while j < len(tokens2) and not last_trail:
            tok_j = tokens2[j]
            # Handle "و" attached to next number word: "وعشرين", "وميتين"
            if tok_j.startswith("و") and len(tok_j) > 1:
                m_wj = re.match(r"^و([\u0600-\u06FF]+)([^\u0600-\u06FF]*)$", tok_j)
                if m_wj and m_wj.group(1) in _AR_NUM_WORDS:
                    total += _AR_NUM_WORDS[m_wj.group(1)]
                    last_trail = m_wj.group(2)
                    j += 1
                    continue
            # Handle standalone "و" followed by number word
            if tok_j == "و" and j + 1 < len(tokens2):
                m_nj = re.match(r"^([\u0600-\u06FF]+)([^\u0600-\u06FF]*)$", tokens2[j + 1])
                if m_nj and m_nj.group(1) in _AR_NUM_WORDS:
                    total += _AR_NUM_WORDS[m_nj.group(1)]
                    last_trail = m_nj.group(2)
                    j += 2
                    continue
            # Handle "آلاف" / "الاف" after 3..10
            if re.sub(r"[^\u0600-\u06FF]", "", tok_j) in ("آلاف", "الاف") and 2 <= total <= 10:
                total *= 1000
                j += 1
                continue
            break

        out_ar.append(f"{lead}{total}{last_trail}")
        i = j

    return " ".join(out_ar)


def _is_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


def _fmt_amount(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else f"{val:.2f}"


def extract_customer(text: str) -> Tuple[Optional[str], Optional[int], str]:
    """Extract customer label/number from an utterance and return remaining text."""
    norm = _normalize_digits(text).strip()

    # English: "Customer 1.", "Customer two:", "Customer Ahmed bought ..."
    m_en = re.match(
        r"^(?:customer|client)\s+(\d+|first|second|third|fourth|fifth|one|two|three|four|five|[A-Za-z]+)\s*[.,:،-]?\s*(.*)$",
        norm,
        re.IGNORECASE,
    )
    if m_en:
        ident = m_en.group(1).strip()
        rest = re.sub(r"^(?:bought|purchased|took|ordered)\s+", "", m_en.group(2).strip(), flags=re.IGNORECASE)
        low = ident.casefold()
        if low.isdigit():
            num = int(low)
            return f"Customer {num}", num, rest
        if low in _ORDINAL_TO_NUM:
            num = _ORDINAL_TO_NUM[low]
            return f"Customer {num}", num, rest
        if low in _WORD_NUMBERS and _WORD_NUMBERS[low] >= 1:
            num = int(_WORD_NUMBERS[low])
            return f"Customer {num}", num, rest
        return f"Customer {ident}", None, rest

    # English: "Ahmed bought three notebooks..."
    m_en_bought = re.match(
        r"^([A-Za-z]+)\s+(?:bought|purchased|took|ordered)\s+(.+)$",
        norm,
        re.IGNORECASE,
    )
    if m_en_bought and m_en_bought.group(1).casefold() not in ("i", "we", "you", "they", "he", "she"):
        name = m_en_bought.group(1).strip()
        rest = m_en_bought.group(2).strip()
        return name, None, rest

    # English: "I sold five items to Sarah."
    m_en_sold = re.match(
        r"^(?:i\s+|we\s+)?sold\s+(.+?)\s+to\s+([A-Za-z]+)\s*[.!?]*$",
        norm,
        re.IGNORECASE,
    )
    if m_en_sold:
        rest = m_en_sold.group(1).strip()
        name = m_en_sold.group(2).strip()
        return name, None, rest

    # Arabic: "العميل اشترى ..." (no customer name/number)
    m_ar_anon = re.match(
        r"^(?:العميل|عميل|الزبون)\s+(?:اشترى|اشتري|اخد|أخذ|طلب)\s+(.+)$",
        norm,
    )
    if m_ar_anon:
        return None, None, m_ar_anon.group(1).strip()

    # English: "the customer bought ..." (no customer name/number)
    m_en_anon = re.match(
        r"^(?:the\s+)?(?:customer|client)\s+(?:bought|purchased|took|ordered)\s+(.+)$",
        norm,
        re.IGNORECASE,
    )
    if m_en_anon:
        return None, None, m_en_anon.group(1).strip()

    # Arabic: "العميل الأول، ...", "العميل رقم 2 ...", "العميل أحمد اشترى ..."
    m_ar = re.match(
        r"^(?:العميل|عميل|الزبون)\s+(?:رقم\s+)?(\S+)\s*[.,:،-]?\s*(.*)$",
        norm,
    )
    if m_ar:
        ident = re.sub(r"[.,:،-]+$", "", m_ar.group(1).strip())
        rest = re.sub(r"^(?:اشترى|اشتري|اخد|أخذ|طلب)\s+", "", m_ar.group(2).strip())
        if ident.isdigit():
            num = int(ident)
            return f"العميل {num}", num, rest
        if ident in _ORDINAL_TO_NUM:
            num = _ORDINAL_TO_NUM[ident]
            return f"العميل {num}", num, rest
        if ident in _WORD_NUMBERS and _WORD_NUMBERS[ident] >= 1:
            num = int(_WORD_NUMBERS[ident])
            return f"العميل {num}", num, rest
        return ident, None, rest

    # Strip leading action verbs like "سجل ..." or "record ..."
    stripped = re.sub(
        r"^(?:سجل|احسب|أضف|اضف|record|add|log)\s+",
        "",
        norm,
        flags=re.IGNORECASE,
    ).strip()
    return None, None, stripped


def _split_item_clauses(text: str) -> List[str]:
    """Split a purchase utterance into individual product clauses."""
    # Split on commas or Arabic commas first
    raw_parts = re.split(r"[,،\n]+", text)
    clauses: List[str] = []
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        # Also split on " and " or " و" when followed by a number/quantity/dual unit
        subparts = re.split(
            r"\s+(?:and|و)(?=\s*(?:\d+|a\b|an\b|one\b|two\b|three\b|four\b|five\b|half\b|quarter\b|واحد|واحدة|اتنين|اثنين|تلاتة|ثلاثة|أربعة|خمسة|ربع|نص|نصف|علبتين|كيلوين|كرتونتين|قطعتين|زجاجتين|كيسين))",
            part,
            flags=re.IGNORECASE,
        )
        for sp in subparts:
            sp = sp.strip()
            # Handle attached Arabic "و" prefix like "وعلبتين بيض"
            if sp.startswith("و") and len(sp) > 2 and not sp.startswith("واحد"):
                candidate = sp[1:].strip()
                first_tok = candidate.split()[0] if candidate.split() else ""
                if (
                    first_tok.isdigit()
                    or first_tok in _WORD_NUMBERS
                    or first_tok in _ARABIC_DUAL_UNITS
                    or first_tok in _UNIT_WORDS
                ):
                    sp = candidate
            if sp:
                # Merge trailing price-only modifiers (e.g. "each for 130 EGP", "الواحدة بسعر 130 جنيه")
                if clauses and re.match(
                    r"^(?:each\s+(?:for|at)|for|at|@|الواحد[ةه]?\s+بسعر|بسعر|سعرها|سعره|بـ)\b",
                    sp,
                    re.IGNORECASE,
                ):
                    clauses[-1] = f"{clauses[-1]} {sp}"
                else:
                    clauses.append(sp)
    return clauses


def _parse_price_from_clause(clause: str) -> Tuple[Optional[float], str]:
    """Extract unit_price and return (price, clause_without_price_phrase)."""
    norm = normalize_numbers(clause)

    # Patterns ordered from most explicit to least explicit
    patterns = [
        # English: "each for 130 EGP", "for 15 pounds each", "for 200 EGP", "at 50 pounds", "for 200"
        r"(?:each\s+)?(?:for|at|@)\s+(\d+(?:\.\d+)?)\s*(?:egp|le|l\.e\.|pounds?|جنيه|ج\.م)?(?:\s+each)?\b",
        # Arabic: "سعر الواحدة 15 جنيه", "الواحدة بسعر 130 جنيه", "بسعر 200 جنيه", "سعرها 50 جنيه"
        r"(?:الواحد[ةه]?\s+)?(?:بسعر|سعرها|سعره|سعر)\s+(?:الواحد[ةه]?\s+)?(\d+(?:\.\d+)?)\s*(?:جنيه|ج\.م|egp)?",
        r"(?:بـ\s*|ب\s+)(\d+(?:\.\d+)?)\s*(?:جنيه|ج\.م|egp)?",
        # Trailing currency: "200 EGP", "200 جنيه"
        r"(\d+(?:\.\d+)?)\s*(?:egp|le|l\.e\.|pounds?|جنيه|ج\.م)(?:\s+each)?\b",
    ]

    for pat in patterns:
        m = re.search(pat, norm, re.IGNORECASE)
        if m:
            price = float(m.group(1))
            # Remove the matched price phrase from the clause
            cleaned = (norm[: m.start()] + " " + norm[m.end() :]).strip()
            cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,،.-")
            return price, cleaned

    return None, norm


def parse_purchase_clause(clause: str) -> Dict[str, Any]:
    """Parse a single item clause into product_name, quantity, unit, unit_price."""
    unit_price, remainder = _parse_price_from_clause(clause)

    tokens = remainder.split()
    quantity: Optional[float] = None
    unit: Optional[str] = None
    consumed_indices = set()

    for idx, tok in enumerate(tokens):
        low = tok.strip(".,،").casefold()
        if not low:
            continue

        # Check Arabic dual unit first (e.g., "علبتين" -> qty=2, unit="علبة")
        if low in _ARABIC_DUAL_UNITS and quantity is None:
            quantity = 2.0
            unit = _ARABIC_DUAL_UNITS[low]
            consumed_indices.add(idx)
            continue

        # Numeric digit token
        if re.fullmatch(r"\d+(?:\.\d+)?", low) and quantity is None:
            quantity = float(low)
            consumed_indices.add(idx)
            continue

        # Word number token (e.g. "one", "two", "quarter", "ربع", "واحدة")
        if low in _WORD_NUMBERS and quantity is None:
            quantity = _WORD_NUMBERS[low]
            consumed_indices.add(idx)
            continue

        # Unit token
        if low in _UNIT_WORDS and unit is None:
            unit = _UNIT_WORDS[low]
            consumed_indices.add(idx)
            continue

        # Skip filler words ("of", "من", "a", "an", "bought", "purchased", "sold", "اشتريت", "اشترى")
        if low in ("of", "من", "a", "an", "bought", "purchased", "sold", "اشتريت", "اشترى", "اشتري", "بعت", "باع"):
            consumed_indices.add(idx)
            continue

    # If a trailing Arabic "واحدة" / "واحد" appeared after the product name
    # (e.g., "علبة جبنة فيتا واحدة"), it was already consumed as quantity=1.0!
    product_tokens = [
        tok for i, tok in enumerate(tokens) if i not in consumed_indices
    ]
    product_name = " ".join(product_tokens).strip(" ,،.-")

    if quantity is None:
        quantity = 1.0
    if unit is None:
        unit = "وحدة" if _is_arabic(clause) else "unit"

    return {
        "product_name": product_name,
        "quantity": quantity,
        "unit": unit,
        "unit_price": unit_price,
    }


# ---------------------------------------------------------------------------
# BusinessMode State Machine
# ---------------------------------------------------------------------------

class BusinessModeManager:
    """Manages Live Sales Mode sessions and read-only Sales File Analysis."""

    def __init__(
        self,
        db: Optional[SalesDatabase] = None,
        allowed_search_dirs: Optional[List[Path]] = None,
        report_dir: Optional[Path] = None,
        accessible_report_dir: Optional[Path] = None,
    ):
        self.db = db or SalesDatabase()
        self.allowed_search_dirs = allowed_search_dirs or [
            Path.home() / "Downloads",
            Path.home() / "Desktop",
        ]
        self.report_dir = report_dir
        self.accessible_report_dir = accessible_report_dir

        # Live session state
        self.active: bool = False
        self.session_id: Optional[int] = None
        self.current_customer_name: Optional[str] = None
        self.current_customer_number: Optional[int] = None

        # Pending clarification state (e.g. missing price)
        self.pending_items: List[Dict[str, Any]] = []
        self.pending_missing_item: Optional[Dict[str, Any]] = None
        self.pending_lang: str = "en"

        # File disambiguation state
        self.pending_file_candidates: List[Path] = []

        # Last generated report path
        self.active_report_path: Optional[Path] = None
        self.active_accessible_report_path: Optional[Path] = None

    def start_sales_session(self, lang: str = "en") -> Dict[str, Any]:
        if not self.active:
            self.session_id = self.db.start_session()
            self.active = True
            self.current_customer_name = None
            self.current_customer_number = None
            self.pending_items = []
            self.pending_missing_item = None

        if lang == "ar":
            msg = "تم تفعيل وضع المبيعات. جاهز لتسجيل المبيعات."
        else:
            msg = "Sales mode activated. Ready to record customer purchases."

        return {
            "success": True,
            "session_id": self.session_id,
            "message": msg,
            "spoken_feedback": msg,
        }

    def record_purchase(self, raw_text: str) -> Dict[str, Any]:
        text = str(raw_text or "").strip()
        lang = "ar" if _is_arabic(text) else "en"

        if not self.active:
            return {
                "success": False,
                "message": (
                    "وضع المبيعات غير مفعل. قل 'فوكسي فعل وضع المبيعات' أولاً."
                    if lang == "ar"
                    else "Sales mode is not active. Say 'Voxy, activate sales mode' first."
                ),
            }

        # 1. Handle pending price clarification if one is active
        if self.pending_missing_item is not None:
            price, _ = _parse_price_from_clause(text)
            if price is None:
                # Also accept a bare number like "50" or "٥٠"
                m = re.search(r"(\d+(?:\.\d+)?)", _normalize_digits(text))
                if m:
                    price = float(m.group(1))
            if price is None:
                pname = self.pending_missing_item["product_name"]
                msg = (
                    f"لم أفهم السعر. ما هو سعر {pname}؟"
                    if lang == "ar"
                    else f"I didn't catch the price. How much is {pname}?"
                )
                return {
                    "success": False,
                    "needs_clarification": True,
                    "message": msg,
                    "spoken_feedback": msg,
                }

            self.pending_missing_item["unit_price"] = price
            # Save newly learned product to persistent catalog
            saved_prod = self.db.add_or_update_product(
                name=self.pending_missing_item["product_name"],
                unit_price=price,
                unit=self.pending_missing_item.get("unit") or "unit",
                is_demo_price=False,
            )
            self.pending_missing_item["product_id"] = saved_prod["product_id"]
            completed = list(self.pending_items) + [self.pending_missing_item]
            self.pending_items = []
            self.pending_missing_item = None
            return self._finalize_customer_transaction(completed, lang=self.pending_lang)

        # 2. Extract customer if stated
        cust_name, cust_num, remainder = extract_customer(text)
        if cust_name is not None:
            self.current_customer_name = cust_name
            self.current_customer_number = cust_num

        # Customer switch with no items yet (e.g. "Customer 2.")
        if cust_name is not None and not remainder:
            msg = (
                f"جاهز لتسجيل طلبات {cust_name}."
                if lang == "ar"
                else f"Ready for {cust_name}."
            )
            return {
                "success": True,
                "message": msg,
                "spoken_feedback": msg,
            }

        if not remainder:
            msg = (
                "لم أسمع تفاصيل المنتجات. من فضلك أعد الطلب."
                if lang == "ar"
                else "I didn't hear any products. Please repeat the purchase."
            )
            return {
                "success": False,
                "needs_clarification": True,
                "message": msg,
                "spoken_feedback": msg,
            }

        # 3. Parse item clauses
        clauses = _split_item_clauses(remainder)
        parsed_items = [parse_purchase_clause(c) for c in clauses]
        parsed_items = [it for it in parsed_items if it["product_name"]]

        if not parsed_items:
            msg = (
                "لم أتمكن من تحديد اسم المنتج. من فضلك أعد المحاولة."
                if lang == "ar"
                else "I could not identify the product name. Please repeat."
            )
            return {
                "success": False,
                "needs_clarification": True,
                "message": msg,
                "spoken_feedback": msg,
            }

        # 4. Look up catalog prices; if still missing, ask — NEVER guess!
        valid_items = []
        for it in parsed_items:
            if it["unit_price"] is None:
                prod = self.db.lookup_product(it["product_name"])
                if prod is not None:
                    it["unit_price"] = float(prod["current_price"])
                    it["product_id"] = prod["product_id"]
                    if it.get("unit") in (None, "", "unit"):
                        it["unit"] = prod["unit"]
                else:
                    self.pending_items = valid_items
                    self.pending_missing_item = it
                    self.pending_lang = lang
                    pname = it["product_name"]
                    unit = it["unit"]
                    msg = (
                        f"ما هو سعر {unit} {pname}؟"
                        if lang == "ar"
                        else f"What is the price per {unit} for {pname}?"
                    )
                    return {
                        "success": False,
                        "needs_clarification": True,
                        "message": msg,
                        "spoken_feedback": msg,
                    }
            valid_items.append(it)

        return self._finalize_customer_transaction(valid_items, lang=lang)

    def _finalize_customer_transaction(
        self, items: List[Dict[str, Any]], lang: str = "en"
    ) -> Dict[str, Any]:
        customer_name = self.current_customer_name or (
            "العميل" if lang == "ar" else "Customer"
        )

        tx = self.db.record_transaction(
            customer_name=customer_name,
            items=items,
            session_id=self.session_id,
            customer_number=self.current_customer_number,
        )
        # Reset current customer after finalizing so the next purchase gets a new sequential ID
        self.current_customer_name = None
        self.current_customer_number = None
        export_res = export_all_sales_files(self.db)
        total_str = _fmt_amount(tx["total_amount"])
        if lang == "ar":
            msg = f"تم. تم حفظ {tx['customer_name']}. الإجمالي: {total_str} جنيه."
            if not export_res.get("success"):
                msg += f" (تنبيه: تعذر تحديث ملف الإكسل: {export_res.get('error')})"
        else:
            msg = f"Done. {tx['customer_name']} saved. Total: {total_str} EGP."
            if not export_res.get("success"):
                msg += f" (Warning: Excel export failed: {export_res.get('error')})"

        return {
            "success": True,
            "transaction": tx,
            "excel_export": export_res,
            "message": msg,
            "spoken_feedback": msg,
        }

    def end_sales_session(self, lang: str = "en") -> Dict[str, Any]:
        if self.session_id is not None and self.active:
            self.db.end_session(self.session_id)
        self.active = False
        self.pending_items = []
        self.pending_missing_item = None

        if self.session_id is not None:
            transactions = self.db.get_transactions_for_session(self.session_id)
        else:
            transactions = self.db.get_transactions_for_date()
        metrics = compute_daily_metrics(transactions, currency="EGP")
        report_path = write_dashboard_html(metrics, output_dir=self.report_dir)
        accessible_path = copy_report_to_accessible_dir(
            report_path, accessible_dir=self.accessible_report_dir
        )
        self.active_report_path = report_path
        self.active_accessible_report_path = accessible_path

        rev_str = _fmt_amount(metrics["total_revenue"])
        tx_count = metrics["num_transactions"]
        if lang == "ar":
            msg = (
                f"تم إنهاء الجلسة. إجمالي المبيعات اليوم: {rev_str} جنيه "
                f"من {tx_count} معاملات. تم إنشاء التقرير اليومي."
            )
        else:
            msg = (
                f"Session ended. Daily revenue: {rev_str} EGP across "
                f"{tx_count} transactions. Daily report generated."
            )

        return {
            "success": True,
            "metrics": metrics,
            "report_path": str(report_path),
            "accessible_report_path": str(accessible_path),
            "message": msg,
            "spoken_feedback": msg,
        }

    # -----------------------------------------------------------------------
    # Existing Sales File Discovery & Analysis (Strictly Read-Only)
    # -----------------------------------------------------------------------

    def find_sales_files(self, query_name: Optional[str] = None) -> List[Path]:
        """Search ONLY allowed folders (Downloads, Desktop) for .csv / .xlsx files."""
        matches: List[Path] = []
        clean_q = (query_name or "").strip().casefold()
        # Strip extension if user spoke it
        for ext in (".csv", ".xlsx"):
            if clean_q.endswith(ext):
                clean_q = clean_q[: -len(ext)]

        for folder in self.allowed_search_dirs:
            try:
                resolved_folder = Path(folder).expanduser().resolve()
                if not resolved_folder.is_dir():
                    continue
                for entry in sorted(resolved_folder.iterdir()):
                    if not entry.is_file():
                        continue
                    resolved_entry = entry.resolve()
                    # Ensure entry stays inside allowed folder
                    try:
                        resolved_entry.relative_to(resolved_folder)
                    except ValueError:
                        continue
                    if resolved_entry.suffix.lower() not in (".csv", ".xlsx"):
                        continue
                    if not clean_q or clean_q in resolved_entry.stem.casefold() or clean_q in resolved_entry.name.casefold():
                        matches.append(resolved_entry)
            except OSError:
                continue

        return matches

    def analyze_existing_file(
        self,
        file_name: Optional[str] = None,
        selection: Optional[int] = None,
        lang: str = "en",
    ) -> Dict[str, Any]:
        # Handle selection from pending disambiguation
        if selection is not None and self.pending_file_candidates:
            idx = int(selection) - 1
            if 0 <= idx < len(self.pending_file_candidates):
                chosen = self.pending_file_candidates[idx]
                self.pending_file_candidates = []
                return self._run_file_analysis(chosen, lang=lang)

        candidates = self.find_sales_files(file_name)
        if not candidates:
            target_desc = f"'{file_name}'" if file_name else "sales"
            msg = (
                f"لم أجد ملف مبيعات باسم {target_desc} في مجلد التنزيلات أو سطح المكتب."
                if lang == "ar"
                else f"No {target_desc} CSV or Excel file found in Downloads or Desktop."
            )
            return {
                "success": False,
                "message": msg,
                "spoken_feedback": msg,
            }

        if len(candidates) > 1:
            self.pending_file_candidates = candidates
            names = ", ".join(f"{i}. {p.name}" for i, p in enumerate(candidates, 1))
            msg = (
                f"وجدت أكثر من ملف: {names}. أي ملف تريد تحليله؟"
                if lang == "ar"
                else f"Found multiple matching files: {names}. Which one should I analyze?"
            )
            return {
                "success": False,
                "needs_clarification": True,
                "candidates": [str(p) for p in candidates],
                "message": msg,
                "spoken_feedback": msg,
            }

        self.pending_file_candidates = []
        return self._run_file_analysis(candidates[0], lang=lang)

    def _run_file_analysis(self, file_path: Path, lang: str = "en") -> Dict[str, Any]:
        analysis = analyze_sales_file(file_path)
        if not analysis.get("success"):
            return analysis

        report_path = write_dashboard_html(analysis, output_dir=self.report_dir)
        accessible_path = copy_report_to_accessible_dir(
            report_path, accessible_dir=self.accessible_report_dir
        )
        self.active_report_path = report_path
        self.active_accessible_report_path = accessible_path

        rev_str = _fmt_amount(analysis["total_revenue"])
        tx_count = analysis["num_transactions"]
        if lang == "ar":
            msg = (
                f"تم تحليل ملف {file_path.name}. إجمالي الإيرادات: {rev_str} "
                f"من {tx_count} عملية. تم فتح التقرير."
            )
        else:
            msg = (
                f"Analyzed {file_path.name}. Total revenue: {rev_str} across "
                f"{tx_count} transactions. Report generated."
            )

        return {
            "success": True,
            "metrics": analysis,
            "report_path": str(report_path),
            "accessible_report_path": str(accessible_path),
            "message": msg,
            "spoken_feedback": msg,
        }

    def close_report(self, lang: str = "en") -> Dict[str, Any]:
        self.active_report_path = None
        self.active_accessible_report_path = None
        msg = (
            "تم إغلاق التقرير. بياناتك وملفاتك الأصلية محفوظة."
            if lang == "ar"
            else "Report closed. Your sales data and original files remain intact."
        )
        return {
            "success": True,
            "message": msg,
            "spoken_feedback": msg,
        }

    def open_report(self, lang: str = "en") -> Dict[str, Any]:
        """Reopen the latest generated sales report, or generate one if today has sales."""
        target = self.active_report_path
        if target is None or not Path(target).exists():
            report_dir = Path(self.report_dir) if self.report_dir else default_report_dir()
            reports = sorted(
                report_dir.glob("*.html"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            target = reports[0] if reports else None

        if target is None or not Path(target).exists():
            acc_dir = (
                Path(self.accessible_report_dir)
                if self.accessible_report_dir
                else default_accessible_report_dir()
            )
            acc_reports = sorted(
                acc_dir.glob("*.html"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            target = acc_reports[0] if acc_reports else None

        if target is None or not Path(target).exists():
            transactions = self.db.get_transactions_for_date()
            if transactions:
                metrics = compute_daily_metrics(transactions, currency="EGP")
                target = write_dashboard_html(metrics, output_dir=self.report_dir)
            else:
                msg = (
                    "لا يوجد تقرير مبيعات متاح حالياً. يمكنك بدء جلسة مبيعات أو تحليل ملف أولاً."
                    if lang == "ar"
                    else "No sales report is available yet. Start a sales session or analyze a file first."
                )
                return {"success": False, "message": msg, "spoken_feedback": msg}

        target = Path(target)
        accessible_path = copy_report_to_accessible_dir(
            target, accessible_dir=self.accessible_report_dir
        )
        self.active_report_path = target
        self.active_accessible_report_path = accessible_path
        msg = (
            "تم فتح تقرير المبيعات."
            if lang == "ar"
            else "Opening the sales report."
        )
        return {
            "success": True,
            "report_path": str(target),
            "accessible_report_path": str(accessible_path),
            "message": msg,
            "spoken_feedback": msg,
        }

    def open_resource(
        self,
        target: str,
        file_name: Optional[str] = None,
        lang: str = "en",
        security_manager: Any = None,
    ) -> Dict[str, Any]:
        """Open a VOXY_Business folder or spreadsheet using the OS default app."""
        import subprocess
        from datetime import date

        dirs = ensure_business_dirs()
        target_path: Optional[Path] = None

        if target == "business_folder":
            target_path = dirs["root"]
        elif target == "sales_folder":
            target_path = dirs["sales"]
        elif target == "reports_folder":
            target_path = dirs["reports"]
        elif target == "sales_xlsx":
            target_path = dirs["sales"] / "Sales.xlsx"
        elif target == "today_sales":
            target_path = dirs["sales"] / f"Sales_{date.today().isoformat()}.xlsx"
        elif target == "latest_sales":
            daily_files = sorted(dirs["sales"].glob("Sales_????-??-??.xlsx"))
            target_path = daily_files[-1] if daily_files else (dirs["sales"] / "Sales.xlsx")
        elif target == "catalog_xlsx":
            target_path = dirs["catalog"] / "Product_Catalog.xlsx"
        elif target == "specific_file" and file_name:
            for p in dirs["root"].rglob("*"):
                if p.is_file() and p.name.casefold() == file_name.strip().casefold():
                    target_path = p
                    break

        if target_path is None or not target_path.exists():
            msg = (
                "الملف أو المجلد المطلوب غير موجود."
                if lang == "ar"
                else "The requested file or folder does not exist."
            )
            return {"success": False, "message": msg, "spoken_feedback": msg}

        if security_manager is not None and hasattr(security_manager, "validate_path"):
            ok, reason = security_manager.validate_path(str(target_path), "read")
            if not ok:
                return {"success": False, "message": reason, "spoken_feedback": reason}

        try:
            subprocess.Popen(
                ["xdg-open", str(target_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            msg = (
                f"تعذر فتح {target_path.name}: {exc}"
                if lang == "ar"
                else f"Failed to open {target_path.name}: {exc}"
            )
            return {"success": False, "message": msg, "spoken_feedback": msg}

        msg = (
            f"تم فتح {target_path.name}."
            if lang == "ar"
            else f"Opened {target_path.name}."
        )
        return {
            "success": True,
            "path": str(target_path),
            "message": msg,
            "spoken_feedback": msg,
        }

    def continue_sales_session(self, lang: str = "en") -> Dict[str, Any]:
        """Resume or start sales recording without discarding existing data."""
        if not self.active:
            if self.session_id is None:
                self.session_id = self.db.start_session()
            self.active = True
        msg = (
            "تم استئناف تسجيل المبيعات. تقدر تسجل العملية الجديدة."
            if lang == "ar"
            else "Sales recording resumed. Ready for the next transaction."
        )
        return {
            "success": True,
            "session_id": self.session_id,
            "message": msg,
            "spoken_feedback": msg,
        }

    def query_sales(self, query: str = "", lang: str = "en") -> Dict[str, Any]:
        """Answer natural-language questions about today's recorded sales."""
        if self.session_id is not None:
            transactions = self.db.get_transactions_for_session(self.session_id)
        else:
            transactions = self.db.get_transactions_for_date()
        metrics = compute_daily_metrics(transactions, currency="EGP")
        q = (query or "").casefold()

        if not transactions:
            msg = (
                "لم يتم تسجيل أي مبيعات اليوم حتى الآن."
                if lang == "ar"
                else "No sales have been recorded today yet."
            )
            return {"success": True, "metrics": metrics, "message": msg, "spoken_feedback": msg}

        rev_str = _fmt_amount(metrics["total_revenue"])
        tx_count = metrics["num_transactions"]
        cust_count = metrics.get("total_customers", 0)

        if any(k in q for k in ("أكتر منتج", "اكتر منتج", "أكثر منتج", "اكثر منتج", "best-selling", "best selling", "top product", "most sold")):
            top_p = metrics["best_selling"][0] if metrics.get("best_selling") else None
            if top_p:
                msg = (
                    f"أكثر منتج مبيعاً اليوم هو {top_p['product_name']} "
                    f"بكمية {_fmt_amount(top_p['quantity'])} وإيرادات {_fmt_amount(top_p['revenue'])} جنيه."
                    if lang == "ar"
                    else f"Best-selling product today is {top_p['product_name']} "
                    f"({ _fmt_amount(top_p['quantity']) } units, { _fmt_amount(top_p['revenue']) } EGP)."
                )
            else:
                msg = "لا توجد بيانات منتجات كافية." if lang == "ar" else "No product data available."
        elif any(k in q for k in ("أكتر عميل", "اكتر عميل", "أكثر عميل", "اكثر عميل", "which customer", "top customer", "bought the most")):
            top_c = metrics["customer_breakdown"][0] if metrics.get("customer_breakdown") else None
            if top_c:
                msg = (
                    f"أكثر عميل شراءً اليوم هو {top_c['customer_name']} "
                    f"بإجمالي {_fmt_amount(top_c['revenue'])} جنيه."
                    if lang == "ar"
                    else f"Top customer today is {top_c['customer_name']} "
                    f"with {_fmt_amount(top_c['revenue'])} EGP."
                )
            else:
                msg = "لا توجد بيانات عملاء كافية." if lang == "ar" else "No customer data available."
        else:
            msg = (
                f"مبيعات اليوم: إجمالي الإيرادات {rev_str} جنيه من {tx_count} معاملات و{cust_count} عملاء."
                if lang == "ar"
                else f"Today's sales: {rev_str} EGP across {tx_count} transactions and {cust_count} customers."
            )

        return {
            "success": True,
            "metrics": metrics,
            "message": msg,
            "spoken_feedback": msg,
        }

    def generate_sales_report(
        self,
        query: str,
        lang: str = "en",
        today: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Generate a historical sales report without requiring an active Sales Mode session."""
        period_info = parse_report_period(
            query,
            today=today,
            available_years_fn=self.db.get_years_for_month,
        )
        if period_info.get("needs_clarification"):
            years = period_info.get("candidate_years") or []
            years_str = ", ".join(str(y) for y in years)
            if lang == "ar":
                m_name = period_info.get("label_ar") or "الشهر"
                msg = f"توجد مبيعات لشهر {m_name} في أكثر من سنة ({years_str}). أي سنة تقصد؟"
            else:
                m_name = period_info.get("label_en") or "that month"
                msg = f"I found sales for {m_name} in multiple years ({years_str}). Which year do you mean?"
            return {
                "success": False,
                "needs_clarification": True,
                "candidate_years": years,
                "message": msg,
                "spoken_feedback": msg,
            }

        txs = self.db.get_transactions_in_range(
            start_date=period_info.get("start_date"),
            end_date=period_info.get("end_date"),
        )
        if not txs:
            if lang == "ar":
                msg = "مفيش عمليات بيع مكتملة خلال الفترة دي."
            else:
                msg = "No completed sales were found for this period."
            return {
                "success": True,
                "empty": True,
                "period_info": period_info,
                "message": msg,
                "spoken_feedback": msg,
            }

        metrics = compute_period_metrics(txs, period_info)
        report_path = write_dashboard_html(metrics, output_dir=self.report_dir)
        accessible_path = copy_report_to_accessible_dir(
            report_path,
            accessible_dir=self.accessible_report_dir,
        )
        self.last_report_path = accessible_path or report_path

        rev_str = _fmt_amount(metrics["total_revenue"])
        tx_count = metrics["num_transactions"]
        if lang == "ar":
            label = period_info.get("label_ar") or "الفترة المحددة"
            msg = f"تم إنشاء تقرير المبيعات لـ {label}، وإجمالي الإيرادات هو {rev_str} جنيه من {tx_count} عملية بيع."
        else:
            label = period_info.get("label_en") or "the selected period"
            msg = f"Your sales report for {label} is ready. Total revenue is {rev_str} EGP across {tx_count} transactions."

        return {
            "success": True,
            "period_info": period_info,
            "metrics": metrics,
            "report_path": str(report_path),
            "accessible_report_path": str(accessible_path),
            "message": msg,
            "spoken_feedback": msg,
        }

    def generate_comparison_report(
        self,
        query: str,
        lang: str = "en",
        today: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Generate a comparison report between two historical periods."""
        parsed = parse_comparison_periods(
            query,
            today=today,
            available_years_fn=self.db.get_years_for_month,
        )
        if parsed.get("needs_clarification"):
            years = parsed.get("candidate_years") or []
            if years:
                years_str = ", ".join(str(y) for y in years)
                if lang == "ar":
                    m_name = parsed.get("label_ar") or "الشهر"
                    msg = f"توجد مبيعات لشهر {m_name} في أكثر من سنة ({years_str}). أي سنة تقصد؟"
                else:
                    m_name = parsed.get("label_en") or "that month"
                    msg = f"I found sales for {m_name} in multiple years ({years_str}). Which year do you mean?"
            else:
                msg = (
                    "يرجى تحديد الفترتين المطلوب مقارنتهما."
                    if lang == "ar"
                    else "Please specify the two periods you want to compare."
                )
            return {
                "success": False,
                "needs_clarification": True,
                "candidate_years": years,
                "message": msg,
                "spoken_feedback": msg,
            }

        pa = parsed["period_a"]
        pb = parsed["period_b"]
        txs_a = self.db.get_transactions_in_range(pa.get("start_date"), pa.get("end_date"))
        txs_b = self.db.get_transactions_in_range(pb.get("start_date"), pb.get("end_date"))
        metrics_a = compute_period_metrics(txs_a, pa)
        metrics_b = compute_period_metrics(txs_b, pb)
        comparison = compute_comparison_metrics(metrics_a, metrics_b)

        report_path = write_comparison_html(comparison, output_dir=self.report_dir)
        accessible_path = copy_report_to_accessible_dir(
            report_path,
            accessible_dir=self.accessible_report_dir,
        )
        self.last_report_path = accessible_path or report_path

        rev_a = _fmt_amount(metrics_a["total_revenue"])
        rev_b = _fmt_amount(metrics_b["total_revenue"])
        if lang == "ar":
            msg = (
                f"تم إنشاء تقرير المقارنة بين {pa.get('label_ar')} ({rev_a} جنيه) "
                f"و{pb.get('label_ar')} ({rev_b} جنيه)."
            )
        else:
            msg = (
                f"Comparison report ready: {pa.get('label_en')} ({rev_a} EGP) "
                f"vs {pb.get('label_en')} ({rev_b} EGP)."
            )

        return {
            "success": True,
            "comparison": comparison,
            "report_path": str(report_path),
            "accessible_report_path": str(accessible_path),
            "message": msg,
            "spoken_feedback": msg,
        }
