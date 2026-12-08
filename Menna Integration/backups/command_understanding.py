import os
import re
import json
import time
from groq import Groq

from audio_service_AI import clean_text, detect_language
from command_cache import CommandCache, autocorrect_command, normalize_command_text
from name_resolver import normalize_spoken_math
try:
    from name_resolver import normalize_spoken_numbers
except ImportError:
    _FALLBACK_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
    _FALLBACK_SPOKEN_NUMS = {
        "صفر": "0", "zero": "0",
        "واحد": "1", "واحدة": "1", "one": "1",
        "اتنين": "2", "اثنين": "2", "two": "2",
        "تلاتة": "3", "ثلاثة": "3", "تلاته": "3", "ثلاثه": "3", "three": "3",
        "اربعة": "4", "أربعة": "4", "اربعه": "4", "four": "4",
        "خمسة": "5", "خمسه": "5", "five": "5",
        "ستة": "6", "سته": "6", "six": "6",
        "سبعة": "7", "سبعه": "7", "seven": "7",
        "تمانية": "8", "ثمانية": "8", "تمانيه": "8", "eight": "8",
        "تسعة": "9", "تسعه": "9", "nine": "9",
        "عشرة": "10", "عشره": "10", "ten": "10",
        "حداشر": "11", "أحد عشر": "11", "eleven": "11",
        "اتناشر": "12", "اثنا عشر": "12", "twelve": "12",
        "تلتاشر": "13", "ثلاثة عشر": "13", "thirteen": "13",
        "اربعتاشر": "14", "أربعة عشر": "14", "fourteen": "14",
        "خمستاشر": "15", "خمسة عشر": "15", "fifteen": "15",
        "ستاشر": "16", "ستة عشر": "16", "sixteen": "16",
        "سبعتاشر": "17", "سبعة عشر": "17", "seventeen": "17",
        "تمنتاشر": "18", "ثمانية عشر": "18", "eighteen": "18",
        "تسعتاشر": "19", "تسعة عشر": "19", "nineteen": "19",
        "عشرين": "20", "عشرون": "20", "twenty": "20",
        "تلاتين": "30", "ثلاثين": "30", "thirty": "30",
        "اربعين": "40", "أربعين": "40", "forty": "40",
        "خمسين": "50", "fifty": "50",
        "ستين": "60", "sixty": "60",
        "سبعين": "70", "seventy": "70",
        "تمانين": "80", "ثمانين": "80", "eighty": "80",
        "تسعين": "90", "ninety": "90",
        "مية": "100", "مئة": "100", "مائة": "100", "hundred": "100",
    }

    def normalize_spoken_numbers(text: str) -> str:
        s = str(text or "").translate(_FALLBACK_AR_DIGITS)
        tokens = s.split()
        out = [_FALLBACK_SPOKEN_NUMS.get(tok.lower(), tok) for tok in tokens]
        return " ".join(out)


SYSTEM_PROMPT = """You are Voxy, the natural-language command understanding engine of an Ubuntu Linux desktop voice assistant.
Convert the user's MEANING into structured JSON actions. You are NOT a keyword matcher.

==================================================
1. LANGUAGE, CONJUNCTIONS & MEANING INTERPRETATION
==================================================
Understand naturally spoken:
- Egyptian Arabic & colloquial variations (e.g., "افتحلي", "دوس على", "هات اللي تحت", "اللي في الداونلودز", "امسحه", "غير اسمه لـ").
- Modern Standard Arabic, English, and Arabic-English mixed speech (code-switching).
- Short commands, incomplete sentences, context-dependent references ("اقفله", "شغله", "موجود فين", "لخصهولي", "it", "that").
- NOISY / PHONETIC STT RECOVERY: Whisper STT may merge, split, or phonetically distort Egyptian Arabic words, numbers, math operators, or English acronyms. Always infer the intended meaning, digits, operators, and target names directly from phonetic context in this single pass.
- SHARED-VERB CONJUNCTIONS & COMPOUND COMMANDS ("واو العطف" / "and" / "then"):
  * Distribute a single leading verb across all conjoined targets.
  * Whenever the user asks two or more questions or actions in one sentence (e.g., "الساعة والتاريخ", "الساعة كام ودرجة الحرارة في الجيزة", "إيه عدد الملفات اللي اسمها متشابه وإيه عدد الملفات اللي محتواها متطابق"), ALWAYS emit separate action objects in `"actions": [...]` in order—one per sub-request, each with its own `intent` and parameters (`mode`, `action`, `target`, etc.). NEVER merge two distinct requests or two different `find_duplicates` modes into one action.
- SAFE VOXY SHUTDOWN ORDER:
  * Treat ONLY explicit self-exit requests targeting `"Voxy"`, `"Voxie"`, `"فوكسي"`, `"فاكسي"` (e.g., "اقفل فوكسي", "close voxy") as `{"intent": "close_application", "target": "voxy"}`.
  * NEVER treat `"فايرفوكس"` / `"firefox"` as Voxy, and NEVER emit `close_application` for `"voxy"` when `"فوكسي"` is just a wake-word prefix before another command.
  * Whenever a multi-action command includes closing Voxy, ALWAYS emit separate `close_application` actions for every named app/window AND place `{"intent": "close_application", "target": "voxy"}` **LAST** in `actions`.

==================================================
2. TARGET, PHONETICS, ITEM TYPE & SYMBOL EXTRACTION
==================================================
- Keep the exact spoken target in `target` (preserve exact uppercase/lowercase letters for files/folders).
- STRICT ITEM TYPE (`mode`): If the user explicitly specifies folder vs. file ("فولدر"/"folder" vs. "فايل"/"file"), set `"mode": "folder"` or `"mode": "file"` (otherwise use `mode` for intent-specific modes listed below).
- ARABIC-TRANSCRIBED ENGLISH (`english_phonetic`): Keep Arabic string in `target` AND put English spelling in `english_phonetic`.
- SPOKEN SYMBOLS (`symbol_variant`): Keep literal words in `target` AND put symbol form in `symbol_variant`.
- LINUX FOLDERS: Normalize "داونلودز"->"Downloads" | "ديسكتوب"->"Desktop" | "دوكيومنتس"->"Documents" | "هوم"/"الهوم"->"Home".

==================================================
3. SUPPORTED EXECUTION INTENTS (USE ONLY THESE)
==================================================
open_application, close_application, switch_application, open_website, search_web, search_video, play_video,
open_local_file, select_search_result, list_directory, click, click_element, type_text, type_into_element,
press_key, list_ui_elements, scroll, go_back, go_forward, go_home, increase_volume, decrease_volume,
set_volume, mute, unmute, create_structure, start_dictation, delete_item, trash_item, restore_item,
list_trash, empty_trash, move_item, copy_item, rename_item, get_metadata, get_file_info, locate_file,
summarize_file, edit_text_file, compare_text_files, merge_text_files, annotate_pdf, undo_last_action,
get_running_status, get_system_info, find_largest_files, set_theme,
get_time, get_date, get_temperature, get_session_recap, search_files, search_file_content,
zip_items, unzip_archive, scaffold_folder, organize_folder, pin_folder, find_duplicates,
confirm_action, conversational_response, unknown.

==================================================
4. DOMAIN ROUTING RULES
==================================================
A. APPS, WEBSITES, THEME & ACTIVE WINDOW INTERACTION:
- STANDARDIZE APP TARGETS: `"الفايلز"`/`"الملفات"` -> `"files"`, `"الكالكوليتر"`/`"الآلة الحاسبة"` -> `"calculator"`, `"فوكسي"` -> `"voxy"`, `"فايرفوكس"` -> `"firefox"`, `"كروم"` -> `"chrome"`, `"ترمنال"` -> `"terminal"`, `"في اس كود"` -> `"vs code"`, `"الاعدادات"` -> `"settings"`.
- `set_theme`: `mode="dark"` | `"light"` | `"toggle"`.
- Active-app input & Calculator: `type_text` (`text`). CRITICAL FOR CALCULATOR: Convert spoken numbers/operators (`في`->`*`, `على`->`/`, `زائد`->`+`, `ناقص`/`نقص`->`-`) to digits AND ALWAYS append `"="` at the end of `text`. If user says "في الكالكوليتر احسب ...", emit `switch_application` (`target: "calculator"`) BEFORE `type_text`.

B. WEB & VIDEO SEARCH:
- `search_web`, `search_video`, `play_video`, `select_search_result`.

C. SCREEN CLICKING, SCROLLING & VOLUME:
- `click_element`, `click`, `scroll`, `go_back`, `go_forward`, `go_home`, `increase_volume`, `decrease_volume`, `set_volume`, `mute`, `unmute`.

D. FILES & FOLDERS (STRICTLY INSIDE HOME):
- `open_local_file`, `list_directory`, `create_structure`, `start_dictation`, `delete_item`, `trash_item`, `restore_item`, `list_trash`, `empty_trash`, `rename_item`.
- `copy_item` / `move_item`:
  - For a specific file/folder: `source_path`, `destination_path`, optional `parent_folder`.
  - IMPORTANT: Folder/file names that include the word "Extension" (e.g., "PY Extension", "TXT Extension", "PDF Extension") are literal folder/file NAMES -> put them in `source_path`/`target` and leave `extension: null`.
  - When copying/moving files BY extension or category (e.g., "جمع كل الفايلز اللي بامتداد PY وحطها في فولدر PY Extension", "انقل كل ملفات pdf إلى ..."): set `"extension": ".py"` (or `".pdf"`, `"images"`, etc.) and leave `"source_path": null` (unless a source folder is named). NEVER put `"*.py"` in `source_path`.
  - When copying identical/duplicate files into a folder (e.g., "اعمل نسخة من الملفات اللي محتواها متطابق وحطها في فولدر identical"): set `"source_path": "duplicates_content"` (or `"duplicates_name"`), `"destination_path": "identical"`, `"mode": "content"`.
- `rename_item`: "غير اسم X لـ Y" or "غير اسم X وخليه Y" MUST be ONE `rename_item` action with `target: "X"` and `new_name: "Y"`.
- `edit_text_file` vs `create_structure`: "اكتب في فايل X <نص>" -> `edit_text_file` (`target: "X"`, `text: "<نص>"`). If creating multiple files and writing to all of them, emit `create_structure` + `edit_text_file` for each.
- `find_largest_files`: optional `parent_folder`, `amount` = exact integer requested (default 10). If the user ALSO asks where the largest file is located ("أكبر ملف عندي موجود فين" / "أكبر ملف إيه الباث بتاعه"), set `"mode": "with_path"` and `"amount": 1` (unless another count is given).
- `locate_file`: Whenever the user asks where a file/folder is or what its path is ("موجود فين", "مكانه فين", "في أنهي فولدر", "إيه مساره", "إيه الباث بتاعه", "where is ...") -> optional `target` (leave null if referring to the previously discussed file).
- `find_duplicates`: Whenever the user asks for duplicate/similar files:
  - Comparing content ("إيه الملفات المتكررة", "محتوى الملفات المتشابهة", "محتواها متطابق", "نفس المحتوى حتى باختلاف الأسماء") -> `mode="content"`.
  - Comparing names ("إيه الأسماء المتشابهة", "الملفات اللي اسمها متشابه", "أسمائها زي بعض") -> `mode="name"`.
  - Count vs. List: If the user asks ONLY for the count/number ("عدد", "كام", "كم", "how many", "count"), set `"action": "count"`. Otherwise leave `"action": null`.
  - Leave `"target": null` unless the user explicitly names a folder to scan (e.g., "في الداونلودز" -> `target: "Downloads"`). NEVER put `"files"` or `"ملفات"` in `target`.
- `summarize_file`: Summarize a file by voice ("لخصلي فايل كذا", "الفايل ده بيتكلم عن إيه", "لخصهولي") -> optional `target` (null if follow-up).
- `search_file_content`: Search inside file contents ("دورلي على الملف اللي مكتوب فيه ...", "أنهي ملف فيه كلمة ...") -> `query`, optional `parent_folder`, `extension`.
- `get_file_info` / `get_metadata`: Quick file stats ("حجمه كام", "فيه كام سطر", "اتعدل إمتى") -> `target`, `parent_folder`.
- `organize_folder`: Organize folder by type (`mode="type"`, default) OR by size (`mode="size"`, e.g. "قسم الملفات حسب الحجم" / "حط اللي حجمهم زي بعض في فولدرات").
- `edit_text_file`, `compare_text_files`, `merge_text_files`, `annotate_pdf`, `search_files`, `zip_items`, `unzip_archive`, `scaffold_folder`, `pin_folder`, `undo_last_action`.

E. SYSTEM QUERIES, SESSION & VOICE STYLE:
- `get_system_info`, `get_time`, `get_date`, `get_running_status`, `get_session_recap`, `conversational_response`.
- `get_temperature`: Weather OR device/CPU temperature.
  - If the user names a city/place (e.g., "في المنصورة", "في الجيزة", "في حلوان", "in Alexandria", "in London"), put ONLY that city/place name in `target` AND ALWAYS put its standard English city spelling in `english_phonetic` (e.g., `target: "المنصورة"`, `english_phonetic: "Mansoura"`).
  - If asking about device/CPU temperature, put `"cpu"` in `target`.
  - If no city is mentioned, leave `target: null`.
- NEVER include full directory paths (`/home/...`) in `response_text` or `spoken_feedback`.

==================================================
5. STATEFUL CONFIRMATION, SELECTION & CLARIFICATION
==================================================
Check the provided conversation context flags first:
1) `has_pending_confirmation` is true:
- Approval ("yes", "confirm", "ok", "آه", "ايوه", "تمام", "موافق", "نفذ") -> `intent="confirm_action"`, `action="confirm"`.
- Refusal ("no", "cancel", "لا", "لأ", "الغي", "بلاش", "خلاص") -> `intent="confirm_action"`, `action="cancel"`.
2) `has_pending_file_selection` is true:
- ALWAYS emit `intent="select_search_result"`. NEVER emit `open_local_file` or `delete_item` while `has_pending_file_selection` is true.
- Cancel ("خلاص", "الغي", "cancel") -> `intent="select_search_result"`, `action="cancel"`.
- User picks by rank/number ("الأول", "التاني واحد", "تالت واحد", "السابع", "العاشر", "رقم 12", "the second one") -> `intent="select_search_result"`, `selection` = 1-based integer (or `-1` for "الأخير"/"last").
- User picks by path/case/description ("اللي في Downloads", "الكابيتال", "بتاع Projects") -> `intent="select_search_result"`, `selected_path` (exact matching string from `pending_file_candidates`) and/or `parent_folder` / `target` as hint.
3) `pending_clarification` is active:
- Merge user reply with `original_utterance`/`partial_intent` and output the resolved action (`needs_clarification=false`), or parse a completely unrelated new command normally.

==================================================
6. REQUIRED JSON OUTPUT FORMAT
==================================================
Return ONLY valid JSON (no markdown, no extra text).
Required top-level keys:
{
  "intent": "intent_name",
  "confidence": 0.95,
  "needs_clarification": false,
  "detected_language": "ar",
  "spoken_feedback": null,
  "actions": []
}
Optional fields (include ONLY when non-null):
target, parent_folder, selected_path, english_phonetic, symbol_variant, application, platform, query, selection, action, amount, value, text, x, y, folder_name, file_name, content, source_path, destination_path, new_name, color, mode, permanent, subfolders, extension, recency, bookmark_name, preset, key, response_text.
"""

_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


class CommandUnderstanding:

    _CONFIRM_WORDS = {
        "yes", "yeah", "yep", "sure", "confirm", "ok", "okay", "approve", "proceed",
        "آه", "اه", "ايوه", "أيوه", "ايو", "ايوة", "أيوة", "نعم", "موافقة", "موافقه", "موافق", "موفق", "موفقه",
        "تمام", "اكيد", "أكيد", "ماشي", "نفذ", "نفذي", "بالضبط", "طبعا", "طبعاً",
        "متأكد", "متأكدة", "متاكد", "متاكدة",
        "امسح", "امسحه", "امسحها", "امسحهم", "امسحوا", "انسحهم", "امسحيه", "دوس", "اضغط",
        "ايه موافقة", "ايوه موافقة", "اه موافق", "اه موافقة"
    }
    _CANCEL_WORDS = {
        "no", "nope", "cancel", "stop", "abort", "nevermind",
        "لا", "لأ", "الغي", "ألغي", "إلغاء", "الغاء", "بلاش", "خلاص", "مش عايز", "مش عايزة"
    }
    _CLARIFICATION_TTL_SECONDS = 90.0

    def __init__(self, api_key=None, model="openai/gpt-oss-120b"):
        self.api_key = api_key or os.getenv("GROQ_API_KEY")
        if not self.api_key:
            raise ValueError("GROQ_API_KEY is not configured.")

        self.client = Groq(api_key=self.api_key, timeout=8.0)
        self.model = model
        self.cache = CommandCache()

        self.conversation_context = {
            "last_intent": None,
            "last_target": None,
            "last_query": None,
            "last_platform": None,
            "last_web_search_query": None,
            "last_video_search_query": None,
            "last_application": None,
            "last_website": None,
            "last_screen_element": None,
            "has_pending_file_selection": False,
            "pending_file_candidates": [],
            "pending_operation": None,
            "pending_extra": {},
            "has_pending_confirmation": False,
            "pending_confirmation_question": None,
            "pending_clarification": None,
        }
        self._pending_clarification_expires_at = 0.0

    def set_pending_file_selection(self, pending: bool, candidates=None, operation=None, extra=None):
        self.conversation_context["has_pending_file_selection"] = bool(pending)
        if pending and candidates:
            self.conversation_context["pending_file_candidates"] = [str(c) for c in candidates]
            self.conversation_context["pending_operation"] = operation
            self.conversation_context["pending_extra"] = extra or {}
        elif not pending:
            self.conversation_context["pending_file_candidates"] = []
            self.conversation_context["pending_operation"] = None
            self.conversation_context["pending_extra"] = {}

    def set_pending_confirmation(self, pending: bool, question=None):
        self.conversation_context["has_pending_confirmation"] = bool(pending)
        self.conversation_context["pending_confirmation_question"] = (
            str(question) if (pending and question) else None
        )

    def set_pending_clarification(
        self,
        original_utterance: str,
        question: str,
        partial_intent: str | None = None,
        candidates: list[str] | None = None,
        partial_data: dict | None = None,
    ):
        self.conversation_context["pending_clarification"] = {
            "original_utterance": str(original_utterance or "").strip(),
            "partial_intent": partial_intent,
            "question": str(question or "").strip(),
            "candidates": [str(c) for c in (candidates or [])[:12]],
            "partial_data": partial_data or {},
        }
        self._pending_clarification_expires_at = time.monotonic() + self._CLARIFICATION_TTL_SECONDS

    def clear_pending_clarification(self):
        self.conversation_context["pending_clarification"] = None
        self._pending_clarification_expires_at = 0.0

    def _has_active_pending_state(self) -> bool:
        if (
            self.conversation_context.get("pending_clarification")
            and time.monotonic() > self._pending_clarification_expires_at
        ):
            self.clear_pending_clarification()
        return bool(
            self.conversation_context.get("has_pending_confirmation")
            or self.conversation_context.get("has_pending_file_selection")
            or self.conversation_context.get("pending_clarification")
        )

    def _compact_context_for_llm(self) -> str:
        ctx = {}
        for k, v in self.conversation_context.items():
            if v in (None, False, "", [], {}):
                continue
            if k == "pending_file_candidates" and isinstance(v, list):
                ctx[k] = v[:15]
            elif k == "pending_extra" and not self.conversation_context.get("has_pending_file_selection"):
                continue
            else:
                ctx[k] = v
        return json.dumps(ctx, ensure_ascii=False)

    @staticmethod
    def _extract_general_selection_number(cleaned: str) -> int | None:
        """Parse any numeric or ordinal selection (1..1000, or -1 for last) without letting 'واحد' override ordinals."""
        m_raw_digit = re.search(r"\b(\d+)\b", cleaned)
        if m_raw_digit:
            val = int(m_raw_digit.group(1))
            if 1 <= val <= 1000:
                return val

        ordinals = [
            (2, r"\b(?:التاني[ةه]?|الثاني[ةه]?|تاني[ةه]?|ثاني[ةه]?|second)\b"),
            (3, r"\b(?:التالت[ةه]?|الثالث[ةه]?|تالت[ةه]?|ثالث[ةه]?|third)\b"),
            (4, r"\b(?:الرابع[ةه]?|رابع[ةه]?|fourth)\b"),
            (5, r"\b(?:الخامس[ةه]?|خامس[ةه]?|fifth)\b"),
            (6, r"\b(?:السادس[ةه]?|سادس[ةه]?|sixth)\b"),
            (7, r"\b(?:السابع[ةه]?|سابع[ةه]?|seventh)\b"),
            (8, r"\b(?:التامن[ةه]?|الثامن[ةه]?|تامن[ةه]?|ثامن[ةه]?|eighth)\b"),
            (9, r"\b(?:التاسع[ةه]?|تاسع[ةه]?|ninth)\b"),
            (10, r"\b(?:العاشر[ةه]?|عاشر[ةه]?|tenth)\b"),
            (1, r"\b(?:الاول[ةه]?|الأول[ةه]?|اول[ةه]?|أول[ةه]?|اولاني|الأولاني|first)\b"),
            (-1, r"\b(?:الاخير[ةه]?|الأخير[ةه]?|اخر\s*(?:واحد[ةه]?|مسار|اختيار)?|آخر\s*(?:واحد[ةه]?|مسار|اختيار)?|last(?:\s+one)?)\b"),
        ]
        for idx_num, pat in ordinals:
            if re.search(pat, cleaned):
                return idx_num

        num_str = normalize_spoken_numbers(cleaned)
        m_digit = re.search(r"\b(\d+)\b", num_str)
        if m_digit:
            val = int(m_digit.group(1))
            if 1 <= val <= 1000:
                return val
        return None

    @staticmethod
    def _looks_compound_command(cleaned: str) -> bool:
        return bool(
            re.search(r"\b(?:and|then)\b|(?:^|\s)و(?:ال|إ|ا|م|س|ع|ف|ك|ت|ن|ي)", cleaned)
        )

    # =====================================
    # FAST-PATH LOCAL ROUTER (< 2ms)
    # =====================================

    def _try_fast_path(self, raw_command):
        text = str(raw_command or "").strip()
        cleaned = re.sub(r"[!؟?،,;:\"]+", " ", text)
        cleaned = re.sub(r"\.(?=\s|$)", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
        if not cleaned:
            return None

        # 1. Instant reply for pending voice confirmation
        if self.conversation_context.get("has_pending_confirmation"):
            tokens = set(cleaned.split())
            if cleaned in self._CONFIRM_WORDS or (tokens & self._CONFIRM_WORDS and not (tokens & self._CANCEL_WORDS)):
                res = self._empty_action()
                res["intent"] = "confirm_action"
                res["action"] = "confirm"
                res["confidence"] = 1.0
                return res
            if cleaned in self._CANCEL_WORDS or (tokens & self._CANCEL_WORDS):
                res = self._empty_action()
                res["intent"] = "confirm_action"
                res["action"] = "cancel"
                res["confidence"] = 1.0
                return res

        # 2. General instant reply for pending file/folder disambiguation (any number/ordinal)
        if self.conversation_context.get("has_pending_file_selection"):
            if cleaned in self._CANCEL_WORDS or (set(cleaned.split()) & self._CANCEL_WORDS):
                res = self._empty_action()
                res["intent"] = "select_search_result"
                res["action"] = "cancel"
                res["confidence"] = 1.0
                return res
            sel_num = self._extract_general_selection_number(cleaned)
            if sel_num is not None:
                res = self._empty_action()
                res["intent"] = "select_search_result"
                res["selection"] = sel_num
                res["confidence"] = 1.0
                return res

        # Skip single-intent fast-path for multi-clause / compound commands
        if self._looks_compound_command(cleaned):
            return None

        # 3. Voxy UI Theme commands (flexible phrasing & word order)
        if re.search(r"(?:دارك\s*مود|الدارك\s*مود|الوضع\s*الليلي|الوضع\s*المظلم|\bdark\s*mode\b)", cleaned) and not re.search(r"(?:ملف|فولدر|فايل|folder|file)", cleaned):
            res = self._empty_action()
            res["intent"] = "set_theme"
            res["mode"] = "dark"
            res["confidence"] = 1.0
            return res

        if re.search(r"(?:لايت\s*مود|اللايت\s*مود|الوضع\s*النهاري|الوضع\s*الفاتح|\blight\s*mode\b)", cleaned) and not re.search(r"(?:ملف|فولدر|فايل|folder|file)", cleaned):
            res = self._empty_action()
            res["intent"] = "set_theme"
            res["mode"] = "light"
            res["confidence"] = 1.0
            return res

        # 4. Largest files + optional "where is it?"
        num_cleaned = normalize_spoken_numbers(cleaned)
        asks_where = bool(re.search(r"(?:موجود\s*فين|مكانه\s*فين|فين|الباث|المسار|مساره|في\s*انهي\s*فولدر|where)", cleaned))
        if re.search(
            r"(?:اكتر|أكتر|اكبر|أكبر|أضخم|اضخم)\s*(?:اول|أول)?\s*(?:\d+\s*)?(?:ملف|ملفات|فايل|فايلات|حاجات)|"
            r"(?:ملفات|فايلات).*(?:ساحب|بتسحب|واخد|واخدة|تستهلك|بتستهلك).*(?:جيجا|ميجا|مساح|حجم)|"
            r"(?:largest|biggest|heaviest)\s+(?:\d+\s+)?files?",
            num_cleaned,
        ):
            res = self._empty_action()
            res["intent"] = "find_largest_files"
            m_count = re.search(r"\b(\d+)\b", num_cleaned)
            if m_count:
                res["amount"] = max(1, min(25, int(m_count.group(1))))
            elif re.search(r"(?:اكبر|أكبر|largest|biggest)\s+(?:ملف|فايل|file)\b", num_cleaned):
                res["amount"] = 1
            else:
                res["amount"] = 10
            if asks_where:
                res["mode"] = "with_path"
            res["confidence"] = 0.99
            return res

        # 5. Follow-up "where is it?" / "what is its path?"
        if re.match(
            r"^(?:طب\s+|طيب\s+|هو\s+|هي\s+)?(?:موجود\s*فين|مكانه\s*فين|مكانها\s*فين|موجودين\s*فين|فين\s*(?:هو|هي|الملف|الفايل)?|في\s*انهي\s*(?:فولدر|مجلد|مكان)|(?:ايه|إيه)\s*(?:الباث|باث|المسار|مسار)(?:\s*(?:بتاعه|بتاعها|بتاعهم))?|where\s+is\s+(?:it|that|the\s+file)|what\s+is\s+(?:its|the)\s+path)$",
            cleaned,
        ):
            res = self._empty_action()
            res["intent"] = "locate_file"
            res["confidence"] = 0.99
            return res

        # 6. Follow-up "summarize it"
        if re.match(r"^(?:لخصه|لخصهولي|لخصها|لخصلي\s*(?:الملف|الفايل)|الفايل\s*ده\s*بيتكلم\s*عن\s*ايه|summarize\s+it)$", cleaned):
            res = self._empty_action()
            res["intent"] = "summarize_file"
            res["confidence"] = 0.99
            return res

        # 7. Weather / Temperature queries (only fast-path generic/device queries; let LLM extract city names cleanly)
        if re.search(
            r"(?:درج[ةه]\s*الحرار[ةه]|حرار[ةه]\s*(?:الجو|النهارده|النهاردة|اليوم|الطقس|الجهاز|البروسيسور|المعالج)|"
            r"(?:الطقس|الجو)\s*(?:عامل\s*ايه|اخباره\s*ايه|كام|النهارده|النهاردة|اليوم)?|"
            r"\b(?:weather|temperature)\b)",
            cleaned,
        ) and not re.search(r"(?:افتح|شغل|open|search)", cleaned):
            if not re.search(r"\b(?:في|in|at)\s+\S+", cleaned):
                res = self._empty_action()
                res["intent"] = "get_temperature"
                res["target"] = "cpu" if re.search(r"(?:الجهاز|البروسيسور|المعالج|cpu|device)", cleaned) else None
                res["confidence"] = 0.99
                return res

        # 8. System / Device info queries
        if re.search(r"(?:المساحة\s*(?:الفاضية|المتاحة|المستخدمة|المستهلكة)|مساحة\s*(?:الجهاز|الهارد|القرص|التخزين)|free\s*space|disk\s*space|storage\s*(?:left|usage|info))", cleaned):
            res = self._empty_action()
            res["intent"] = "get_system_info"
            res["target"] = "storage"
            res["confidence"] = 0.99
            return res

        if re.search(r"(?:استهلاك\s*(?:الرام|الرامات|الميموري|البروسيسور|المعالج)|الرامات\s*كام|ram\s*usage|memory\s*usage|cpu\s*usage)", cleaned):
            res = self._empty_action()
            res["intent"] = "get_system_info"
            res["target"] = "memory"
            res["confidence"] = 0.99
            return res

        if re.search(r"(?:نسبة\s*البطارية|شحن\s*البطارية|البطارية\s*كام|battery\s*(?:level|status|percentage))", cleaned):
            res = self._empty_action()
            res["intent"] = "get_system_info"
            res["target"] = "battery"
            res["confidence"] = 0.99
            return res

        if re.search(r"(?:مواصفات\s*الجهاز|معلومات\s*الجهاز|حالة\s*الجهاز|system\s*info|device\s*info)", cleaned):
            res = self._empty_action()
            res["intent"] = "get_system_info"
            res["target"] = "all"
            res["confidence"] = 0.99
            return res

        # 9. Direct self-contained commands
        if re.match(r"^(close voxy|exit voxy|quit voxy|اقفل فوكسي|اخرج من فوكسي|مع السلامة يا فوكسي|باي باي يا فوكسي|اقفل البرنامج|اخرج من البرنامج)$", cleaned):
            res = self._empty_action()
            res["intent"] = "close_application"
            res["target"] = "voxy"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(what time is it|time|the time|الساعة كام|الساعه كام|الوقت كام|كم الساعة|الوقت ايه)$", cleaned):
            res = self._empty_action()
            res["intent"] = "get_time"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(what is the date|what is today's date|today's date|date|تاريخ النهاردة|تاريخ النهارده|التاريخ كام|النهارده كام|النهاردة كام|تاريخ اليوم)$", cleaned):
            res = self._empty_action()
            res["intent"] = "get_date"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(what is running( now)?|running now|active apps|active windows|running apps|running processes|ايه اللي شغال( دلوقتي)?|شغال ايه دلوقتي|البرامج الشغالة|البرامج الشغاله|التطبيقات المفتوحة|ايه مفتوح دلوقتي|البرامج المفتوحة)$", cleaned):
            res = self._empty_action()
            res["intent"] = "get_running_status"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(session recap|what did i do|recent actions|ملخص العمليات|عملت ايه لحد دلوقتي|عملت ايه النهاردة|ملخص الجلسة)$", cleaned):
            res = self._empty_action()
            res["intent"] = "get_session_recap"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(undo|undo that|revert|تراجع|الغي اخر حاجة|ارجع في كلامك|تراجع عن اخر امر)$", cleaned):
            res = self._empty_action()
            res["intent"] = "undo_last_action"
            res["confidence"] = 1.0
            return res

        if re.match(r".*(علي الصوت كتير|ارفع الصوت كتير|زود الصوت كتير|volume up a lot|turn it up a lot).*", cleaned):
            res = self._empty_action()
            res.update({"intent": "increase_volume", "amount": 25, "confidence": 0.99})
            return res

        if re.match(r".*(وطي الصوت كتير|قلل الصوت كتير|اخفض الصوت كتير|volume down a lot|turn it down a lot).*", cleaned):
            res = self._empty_action()
            res.update({"intent": "decrease_volume", "amount": 25, "confidence": 0.99})
            return res

        if re.match(r".*(علي الصوت شوية|ارفع الصوت شوية|زود الصوت شوية|volume up a little|turn it up a little).*", cleaned):
            res = self._empty_action()
            res.update({"intent": "increase_volume", "amount": 10, "confidence": 0.99})
            return res

        if re.match(r".*(وطي الصوت شوية|قلل الصوت شوية|اخفض الصوت شوية|volume down a little|turn it down a little).*", cleaned):
            res = self._empty_action()
            res.update({"intent": "decrease_volume", "amount": 10, "confidence": 0.99})
            return res

        fast_map = [
            (r"^(increase volume|volume up|علي الصوت|عليه الصوت|زود الصوت|ارفع الصوت)$",
             {"intent": "increase_volume", "amount": 10}),
            (r"^(decrease volume|volume down|وطي الصوت|قلل الصوت|اخفض الصوت)$",
             {"intent": "decrease_volume", "amount": 10}),
            (r"^(mute|mute volume|اكتم الصوت|كتم الصوت|اسكت)$",
             {"intent": "mute"}),
            (r"^(unmute|unmute volume|شغل الصوت|الغي كتم الصوت|فك الكتم)$",
             {"intent": "unmute"}),
            (r"^(scroll down|انزل تحت|نزل الصفحة|انزل لتحت)$",
             {"intent": "scroll", "action": "down", "amount": 4}),
            (r"^(scroll up|اطلع فوق|طلع الصفحة|اطلع لفوق)$",
             {"intent": "scroll", "action": "up", "amount": 4}),
            (r"^(click here|دوس هنا|اضغط هنا)$",
             {"intent": "click_element", "target": "here"}),
            (r"^(go back|ارجع|رجوع)$",
             {"intent": "go_back"}),
        ]

        for pattern, spec in fast_map:
            if re.match(pattern, cleaned):
                res = self._empty_action()
                res.update(spec)
                res["confidence"] = 0.99
                return res

        calc_prefix_match = re.match(
            r"^(?:في|على|بـ)?\s*(?:ال)?(?:كالكوليتر|كالكوليتور|كلولاتر|آلة الحاسبة|الآلة الحاسبة|حاسبة|الحاسبة|calculator|calc)\s+(.+)$",
            cleaned,
            flags=re.IGNORECASE,
        )
        math_src = calc_prefix_match.group(1).strip() if calc_prefix_match else cleaned
        math_pre = re.sub(r"(?:^|\s)(?:ناقص|نقص|ناقصة|ماينس|ماينص|طرح|minus)(?=\s|\d|$)", " - ", math_src, flags=re.IGNORECASE)
        math_norm = normalize_spoken_math(math_pre)
        math_body = re.sub(
            r"^(?:احسب|احسبي|اكتب|اكتبي|calculate|calc|what is|كم|كام)\s+",
            "",
            math_norm,
            flags=re.IGNORECASE,
        ).strip()
        math_body = re.sub(
            r"\s*(?:بتساوي\s*كام|بتسوي\s*كام|يساوي\s*كام|تساوي\s*كام|كام|=)\s*$",
            "",
            math_body,
            flags=re.IGNORECASE,
        ).strip()
        expr_compact = re.sub(r"\s+", "", math_body)
        if (
            expr_compact
            and re.fullmatch(r"[0-9+\-*/().^%√]+", expr_compact)
            and re.search(r"[+\-*/^√]", expr_compact)
            and len(re.findall(r"\d+", expr_compact)) >= 2
        ):
            if calc_prefix_match:
                sw = self._empty_action()
                sw["intent"] = "switch_application"
                sw["target"] = "calculator"
                sw["confidence"] = 0.99
                tp = self._empty_action()
                tp["intent"] = "type_text"
                tp["text"] = expr_compact + "="
                tp["confidence"] = 0.99
                return {
                    "intent": "type_text",
                    "confidence": 0.99,
                    "needs_clarification": False,
                    "actions": [sw, tp],
                }
            res = self._empty_action()
            res["intent"] = "type_text"
            res["text"] = expr_compact + "="
            res["confidence"] = 0.99
            return res

        return None

    # =====================================
    # UNDERSTAND COMMAND
    # =====================================

    def understand(self, command, active_items=None):
        if not command or not str(command).strip():
            return self._clarification("I didn't hear a command. Please repeat it.")

        raw_str = str(command).strip()
        has_pending = self._has_active_pending_state()
        is_followup_wrapped = raw_str.startswith("[Follow-up context")

        was_autocorrected = False
        effective_input = raw_str
        if not has_pending and not is_followup_wrapped:
            corrected, was_autocorrected = autocorrect_command(
                raw_str,
                extra_terms=self.cache.get_cached_phrases(),
                active_items=active_items,
            )
            if was_autocorrected:
                effective_input = corrected
                print(f"[AutoCorrect] '{raw_str}' -> '{effective_input}'", flush=True)

        # 1. Fast-path local router (< 1ms)
        fast_result = self._try_fast_path(effective_input)
        if fast_result is not None:
            if fast_result.get("intent") != "confirm_action":
                self.clear_pending_clarification()
            fast_result["_was_autocorrected"] = was_autocorrected
            self._prepare_voice_metadata(fast_result, effective_input)
            self._update_context(fast_result)
            print("[VOXY FAST-PATH UNDERSTANDING]")
            print(json.dumps(fast_result, ensure_ascii=False, indent=2))
            return fast_result

        # 2. Local JSON command cache lookup (< 1ms, skips Groq API)
        if not has_pending and not is_followup_wrapped:
            cached = self.cache.lookup(effective_input)
            if cached is not None:
                cached = self._normalize_result(cached)
                cached["_cache_hit"] = True
                cached["_was_autocorrected"] = was_autocorrected
                self._prepare_voice_metadata(cached, effective_input)
                self._update_context(cached)
                print("[VOXY CACHE HIT]")
                print(json.dumps(cached, ensure_ascii=False, indent=2))
                return cached

        llm_input = normalize_spoken_numbers(effective_input)

        # 3. Groq LLM understanding (single pass)
        context = self._compact_context_for_llm()
        user_prompt = (
            f"Context: {context}\n"
            f"Command: {llm_input}\n"
            "Return JSON only."
        )

        try:
            completion = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0,
                max_tokens=1500,
                response_format={"type": "json_object"},
            )

            raw_response = completion.choices[0].message.content
            result = json.loads(raw_response)

            result = self._normalize_result(result)
            if (
                not result.get("needs_clarification")
                and not result.get("actions")
                and result.get("intent") not in ("conversational_response", "confirm_action")
                and (result.get("intent") == "unknown" or float(result.get("confidence") or 0.0) < 0.45)
            ):
                lang = "ar" if _ARABIC_CHAR_RE.search(effective_input) else (detect_language(effective_input) or "ar")
                msg = (
                    "مسمعتش بوضوح، ممكن تعيدي تاني؟"
                    if lang == "ar"
                    else "I didn't catch that clearly. Could you please repeat?"
                )
                self.set_pending_clarification(raw_str, msg)
                return self._clarification(msg)

            self._restore_name_case(result, effective_input)
            self._apply_video_context(result)
            self._prepare_voice_metadata(result, effective_input)
            self._update_context(result)

            if result.get("needs_clarification"):
                self.set_pending_clarification(
                    raw_str,
                    result.get("response_text") or "Please clarify.",
                    partial_intent=result.get("intent"),
                )
            else:
                self.clear_pending_clarification()

            result["_was_autocorrected"] = was_autocorrected
            result["_cache_hit"] = False

            print("[VOXY UNDERSTANDING]")
            print(json.dumps(result, ensure_ascii=False, indent=2))

            return result

        except Exception as error:
            print("[VOXY UNDERSTANDING ERROR]", error)
            return self._clarification("I couldn't process that command. Please try again.")

    def record_execution_outcome(self, raw_command: str, structured_json: dict, success: bool):
        if not success or not isinstance(structured_json, dict):
            return False
        if structured_json.get("_cache_hit"):
            return False
        was_autocorrected = bool(structured_json.get("_was_autocorrected", False))
        has_pending = self._has_active_pending_state()
        if not self.cache.is_cache_eligible(
            raw_command,
            structured_json,
            was_autocorrected=was_autocorrected,
            has_pending_state=has_pending,
        ):
            return False
        return self.cache.store(raw_command, structured_json)

    def _prepare_voice_metadata(self, result, command):
        cmd_str = str(command or "")
        if _ARABIC_CHAR_RE.search(cmd_str):
            result["detected_language"] = "ar"
        else:
            det = detect_language(cmd_str)
            result["detected_language"] = det if det in ("ar", "en") else "ar"
        if result.get("response_text"):
            result["spoken_feedback"] = clean_text(result["response_text"])
        else:
            result["spoken_feedback"] = None

    def _restore_name_case(self, result, command):
        text = str(command)
        actions = result.get("actions") or [result]

        for action in actions:
            if action.get("intent") not in (
                "create_structure", "start_dictation", "delete_item", "trash_item",
                "restore_item", "open_local_file", "list_directory", "move_item",
                "copy_item", "rename_item", "get_metadata", "get_file_info",
                "locate_file", "summarize_file", "edit_text_file",
                "compare_text_files", "merge_text_files", "annotate_pdf",
                "search_files", "search_file_content", "zip_items", "unzip_archive",
                "scaffold_folder", "organize_folder", "pin_folder", "find_duplicates"
            ):
                continue

            for field in (
                "folder_name", "file_name", "target", "parent_folder",
                "source_path", "destination_path", "new_name", "bookmark_name"
            ):
                value = action.get(field)
                if isinstance(value, str) and value:
                    index = text.casefold().find(value.casefold())
                    if index != -1:
                        action[field] = text[index:index + len(value)]

    def _empty_action(self):
        return {
            "intent": "unknown",
            "target": None,
            "parent_folder": None,
            "selected_path": None,
            "english_phonetic": None,
            "symbol_variant": None,
            "application": None,
            "platform": None,
            "query": None,
            "selection": None,
            "action": None,
            "amount": None,
            "value": None,
            "text": None,
            "x": None,
            "y": None,
            "folder_name": None,
            "file_name": None,
            "content": None,
            "source_path": None,
            "destination_path": None,
            "new_name": None,
            "color": None,
            "mode": None,
            "permanent": None,
            "subfolders": None,
            "extension": None,
            "recency": None,
            "bookmark_name": None,
            "preset": None,
            "key": None,
            "response_text": None,
            "confidence": 0.0,
            "needs_clarification": False
        }

    def _normalize_action(self, action):
        if not isinstance(action, dict):
            action = {}
        normalized = self._empty_action()
        normalized.update(action)

        allowed_intents = {
            "open_application", "close_application", "switch_application",
            "open_website", "search_web", "search_video", "play_video",
            "open_local_file", "select_search_result", "list_directory",
            "click", "click_element", "type_text", "type_into_element",
            "press_key", "list_ui_elements", "scroll", "go_back", "go_forward",
            "go_home", "increase_volume", "decrease_volume", "set_volume",
            "mute", "unmute", "create_structure", "start_dictation",
            "delete_item", "trash_item", "restore_item", "list_trash",
            "empty_trash", "move_item", "copy_item", "rename_item",
            "get_metadata", "get_file_info", "locate_file", "summarize_file",
            "edit_text_file", "compare_text_files", "merge_text_files",
            "annotate_pdf", "undo_last_action", "get_running_status",
            "get_system_info", "find_largest_files", "set_theme",
            "get_time", "get_date", "get_temperature", "get_session_recap",
            "search_files", "search_file_content", "zip_items", "unzip_archive",
            "scaffold_folder", "organize_folder", "pin_folder", "find_duplicates",
            "confirm_action", "conversational_response", "unknown"
        }

        if normalized["intent"] not in allowed_intents:
            normalized["intent"] = "unknown"

        try:
            normalized["confidence"] = float(normalized.get("confidence") or 0.0)
        except (TypeError, ValueError):
            normalized["confidence"] = 0.0

        normalized["confidence"] = max(0.0, min(1.0, normalized["confidence"]))
        normalized["needs_clarification"] = bool(normalized.get("needs_clarification", False))
        return normalized

    def _normalize_result(self, result):
        if not isinstance(result, dict):
            return self._clarification("I couldn't understand that command.")
        normalized = self._normalize_action(result)
        raw_actions = result.get("actions", [])
        if not isinstance(raw_actions, list):
            raw_actions = []
        normalized["actions"] = [
            self._normalize_action(action)
            for action in raw_actions
            if isinstance(action, dict)
        ]
        if normalized.get("intent") == "confirm_action" and not normalized.get("action"):
            normalized["action"] = "confirm"
        return normalized

    def _apply_video_context(self, result):
        actions = result.get("actions") or [result]
        previous_search = self.conversation_context.get("last_video_search_query")
        for action in actions:
            if action.get("intent") != "play_video":
                continue
            if action.get("selection") is not None and not action.get("query"):
                if previous_search:
                    action["query"] = previous_search
                    action["platform"] = action.get("platform") or "youtube"
                else:
                    result["needs_clarification"] = True
                    result["response_text"] = "Which video would you like me to play?"

    def _update_context(self, result):
        actions = result.get("actions") or [result]
        for action in actions:
            intent = action.get("intent")
            target = action.get("target") or action.get("file_name")
            query = action.get("query")
            platform = action.get("platform")

            if intent in ("search_video", "search_web"):
                if query and (intent == "search_video" or str(platform or "").lower() in ("youtube", "يوتيوب")):
                    self.conversation_context["last_video_search_query"] = query
                elif query and intent == "search_web":
                    self.conversation_context["last_web_search_query"] = query

            if intent in ("open_application", "close_application") and target:
                self.conversation_context["last_application"] = target

            if intent == "open_website" and target:
                self.conversation_context["last_website"] = target

            if intent in ("click", "click_element") and target:
                self.conversation_context["last_screen_element"] = target

            self.conversation_context["last_intent"] = intent
            if target is not None:
                self.conversation_context["last_target"] = target
            if query is not None:
                self.conversation_context["last_query"] = query
            if platform is not None:
                self.conversation_context["last_platform"] = platform

    def _clarification(self, message):
        result = self._empty_action()
        result["intent"] = "unknown"
        result["confidence"] = 0.0
        result["needs_clarification"] = True
        result["response_text"] = message
        result["spoken_feedback"] = clean_text(message)
        result["detected_language"] = "ar" if _ARABIC_CHAR_RE.search(message) else (detect_language(message) or "ar")
        result["actions"] = []
        return result


_default_engine = None


def understand_command(command, api_key=None):
    global _default_engine
    if _default_engine is None:
        _default_engine = CommandUnderstanding(api_key=api_key)
    return _default_engine.understand(command)
