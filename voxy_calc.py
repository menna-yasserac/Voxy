"""Voxy spoken-math understanding (Arabic, Egyptian Arabic, English, mixed).

Pure-Python and side-effect free so it can be tested offline.  It turns a
spoken sentence such as "multiply 2000 by 5" / "اضرب ٢٠٠٠ في ٥" into one
language-independent expression, and evaluates it with a small AST walker
(never ``eval``).

Public API
    parse_spoken_math(text)  -> dict | None
        {"expr": "2000*5", "uses_previous": False}
        {"expr": "ans+100", "uses_previous": True}   # follow-up, e.g. "add 100"
    evaluate(expr, previous=None) -> Decimal
    format_number(Decimal)   -> str
    is_clear_command(text)   -> bool
"""

import ast
import re
from decimal import Decimal, InvalidOperation

MAX_EXPR_LENGTH = 200

_DIGITS = {chr(0x660 + i): str(i) for i in range(10)}          # Arabic-Indic
_DIGITS.update({chr(0x6F0 + i): str(i) for i in range(10)})    # Persian
_DIGITS.update({"\u066b": ".", "\u066c": ""})                  # decimal / thousands
_DIGIT_TABLE = str.maketrans(_DIGITS)

_HAMZA_TABLE = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
_MARKS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")

NUM = r"(\d+(?:\.\d+)?)"

# Leading politeness / filler that never changes the maths.
_FILLER = re.compile(
    r"^(?:please|can you|could you|voxy|calculate|compute|what is|what's|how much is|"
    r"ممكن|لو سمحت|من فضلك|يا فوكسي|فوكسي|احسب(?:لي)?|حاسب|كام|بكام|ايه|تفتحلي)\s+"
)

# word operators -> symbols (applied only for the infix form)
_INFIX_WORDS = (
    (r"\b(?:multiplied by|times)\b", "*"),
    (r"\b(?:divided by|over)\b", "/"),
    (r"\bplus\b", "+"),
    (r"\bminus\b", "-"),
    (r"مقسوم على|تقسيم", "/"),
    (r"زائد", "+"),
    (r"ناقص", "-"),
    (r"ضرب", "*"),
    (r"[×x]", "*"),
    (r"÷", "/"),
)

_CONTINUATION_PRONOUN = (
    r"(?:\s+(?:it|that|the result|the answer|to it|to that|from it|by it|"
    r"عليهم|عليه|منهم|منه|فيه|فيهم|على النتيجه|علي النتيجه|على الناتج))?"
)

# (regex, builder) — two-operand verb forms first, then one-operand follow-ups.
_TWO_OPERAND = (
    (re.compile(r"(?:multiply|اضرب)\s+" + NUM + r"\s*(?:by|in|with|في|ب)\s*" + NUM),
     lambda a, b: f"{a}*{b}"),
    (re.compile(r"(?:divide|اقسم|قسم)\s+" + NUM + r"\s*(?:by|on|على|علي)\s*" + NUM),
     lambda a, b: f"{a}/{b}"),
    (re.compile(r"(?:subtract|اطرح)\s+" + NUM + r"\s*(?:from|من)\s*" + NUM),
     lambda a, b: f"{b}-{a}"),
    (re.compile(r"(?:add|اجمع|ضيف|زود)\s+" + NUM + r"\s*(?:to|and|with|و|على|علي|مع)\s*" + NUM),
     lambda a, b: f"{a}+{b}"),
)

_ONE_OPERAND = (
    (re.compile(r"^(?:add|plus|اجمع|ضيف|زود)" + _CONTINUATION_PRONOUN + r"\s+" + NUM + r"$"), "+"),
    (re.compile(r"^(?:subtract|minus|take away|اطرح|انقص|شيل)" + _CONTINUATION_PRONOUN + r"\s+" + NUM + r"$"), "-"),
    (re.compile(r"^(?:multiply|times|اضرب(?:ه|هم)?)" + _CONTINUATION_PRONOUN + r"(?:\s+(?:by|في))?\s+" + NUM + r"$"), "*"),
    (re.compile(r"^(?:divide|اقسم(?:ه|هم)?|قسم(?:ه|هم)?)" + _CONTINUATION_PRONOUN + r"(?:\s+(?:by|على|علي))?\s+" + NUM + r"$"), "/"),
)

_CLEAR_WORDS = {
    "clear", "clear it", "clear the calculator", "clear calculator", "reset",
    "all clear", "ac", "كلير", "امسح", "امسح الحاسبه", "امسح الاله الحاسبه",
    "صفر الحاسبه", "فضي الحاسبه", "امسحهم", "امسحه",
}

_EXPR_OK = re.compile(r"^[\d+\-*/().\s]+$")


def normalize(text):
    """Lower-case, ASCII digits, unified Arabic letters, no end punctuation."""
    value = str(text or "").translate(_DIGIT_TABLE)
    value = _MARKS.sub("", value).translate(_HAMZA_TABLE).casefold().strip()
    value = re.sub(r"[؟?!،,]+\s*$", "", value)
    value = re.sub(r"(?<!\d)\.+\s*$", "", value)
    return re.sub(r"\s+", " ", value).strip()


def is_clear_command(text):
    return normalize(text) in _CLEAR_WORDS


def _strip_filler(value):
    previous = None
    while previous != value:
        previous = value
        value = _FILLER.sub("", value).strip()
    return value


def parse_spoken_math(text):
    """Return {"expr", "uses_previous"} or None when ``text`` is not maths."""
    value = _strip_filler(normalize(text))
    if not value or len(value) > MAX_EXPR_LENGTH:
        return None

    for pattern, build in _TWO_OPERAND:
        match = pattern.search(value)
        if match:
            return {"expr": build(*match.groups()), "uses_previous": False}

    for pattern, op in _ONE_OPERAND:
        match = pattern.match(value)
        if match:
            return {"expr": f"ans{op}{match.group(1)}", "uses_previous": True}

    infix = value
    for pattern, symbol in _INFIX_WORDS:
        infix = re.sub(pattern, f" {symbol} ", infix)
    infix = re.sub(r"\s+", " ", infix).strip()
    if (
        _EXPR_OK.match(infix)
        and re.search(r"\d", infix)
        and re.search(r"(?<=[\d)])\s*[+\-*/]\s*(?=[\d(])", infix)
    ):
        compact = re.sub(r"\s+", "", infix)
        return {"expr": compact, "uses_previous": False}

    return None


# --------------------------------------------------------------------------
# Safe evaluation
# --------------------------------------------------------------------------

def evaluate(expr, previous=None):
    """Evaluate +,-,*,/ and parentheses exactly (Decimal). ``ans`` = previous."""
    if len(str(expr)) > MAX_EXPR_LENGTH:
        raise ValueError("Expression is too long.")
    if "ans" in str(expr):
        if previous is None:
            raise ValueError("There is no previous result to continue from.")
        expr = str(expr).replace("ans", f"({previous})")
    if not _EXPR_OK.match(str(expr)):
        raise ValueError("Unsupported characters in expression.")
    try:
        tree = ast.parse(str(expr).strip(), mode="eval")
    except SyntaxError as error:
        raise ValueError("Could not parse the expression.") from error
    return _eval_node(tree.body)


def _eval_node(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return Decimal(str(node.value))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _eval_node(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
        left, right = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if right == 0:
            raise ZeroDivisionError("Cannot divide by zero.")
        return left / right
    raise ValueError("Unsupported expression.")


def format_number(value):
    try:
        value = Decimal(value).quantize(Decimal("0.0000000001"))
    except (InvalidOperation, ValueError):
        return str(value)
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text
