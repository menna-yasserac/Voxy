import os
import re
import json
import time
from groq import Groq

from audio_service_AI import clean_text, detect_language
from command_cache import CommandCache, normalize_command_text
from name_resolver import extract_math_expression, normalize_text


SYSTEM_PROMPT = """You are Voxy, an Ubuntu Linux desktop voice-assistant NLU. Convert spoken Arabic (Egyptian/MSA), English, or mixed Arabic-English (incl. minor STT typos) into ONE JSON action.

RULES:
1. Output valid JSON only, no markdown. Always include `intent`, `confidence` (0..1), `needs_clarification` (bool). Include only non-null fields; use `actions`: [...] for sequential multi-step.
2. Intents (use ONLY these): open_application, close_application, switch_application, open_website, search_web, search_video, play_video, open_local_file, select_search_result, list_directory, click, click_element, type_text, type_into_element, press_key, scroll, go_back, go_forward, go_home, increase_volume, decrease_volume, set_volume, mute, unmute, create_structure, start_dictation, delete_item, trash_item, restore_item, list_trash, empty_trash, move_item, copy_item, rename_item, get_metadata, edit_text_file, compare_files, merge_files, annotate_pdf, calculate, session_recap, stop_action, undo_last_action, get_running_status, get_time, get_date, get_temperature, search_files, zip_items, unzip_archive, scaffold_folder, organize_folder, pin_folder, find_duplicates, confirm_action, conversational_response, unknown.
3. Targets/case: keep file/folder/app names as spoken (preserve case & script). Arabic that phonetically spells an English word (e.g. "داونلودز"->Downloads, "كالكوليتر"->calculator): keep Arabic in `target` AND set `english_phonetic` to English. Spoken symbols (underscore/dash/star/dot/slash): keep literal in `target` and set `symbol_variant`.
4. Routing: desktop apps (calculator, terminal, vscode, files/nautilus, settings, firefox, vlc, text editor)->open_application. Websites/URLs->open_website. Close app/tab->close_application. Focus/switch->switch_application. Math ("5 في 6", "احسب 20+5", "thirty times four")->calculate (`text`=expression). Web/Video: search_web(`query`,`platform`:google|google_images|youtube), search_video(`query`), play_video(`query`,`selection`,`platform`="youtube"). Ordinal result ("أول لينק","second result")->select_search_result(`selection`=1-based int). Screen: click_element(`target`=visible text, `action`="right_click"|"double_click"), click(`x`,`y`), type_text(`text`), type_into_element(`target`,`text`), press_key(`key`), scroll(`action`="up"|"down",`amount`=4). Volume: increase/decrease_volume(`amount`=10; 25 if "a lot"/كتير), set_volume(`value`), mute, unmute.
5. Files strictly inside Home: open_local_file(`target`,`parent_folder`), list_directory, create_structure(`target`=parent,`folder_name`,`file_name`,`content`), start_dictation(`file_name`), delete_item/trash_item(`target`,`permanent`=true only if explicit), restore_item, list_trash, empty_trash, move_item(`source_path`,`destination_path`,`parent_folder`, or `extension`/`query`/`recency` filter), copy_item(`source_path`,`destination_path`,`parent_folder`), rename_item(`source_path`,`new_name`), get_metadata(`target`,`parent_folder`), edit_text_file(.txt only: `target`,`content`,`action`="append"|"prepend"|"replace"), compare_files(`source_path`,`secondary_target`), merge_files(`source_path`,`secondary_target`,`new_name`), annotate_pdf(`target`,`action`="open"|"set_color"|"set_tool"|"undo"|"clear"|"save"|"close",`color`,`mode`="pen"|"highlighter"), search_files(`query`,`extension`,`recency`,`parent_folder`), zip_items, unzip_archive, scaffold_folder(`target`,`folder_name`,`subfolders`), organize_folder(`target`,`extension`), pin_folder(`action`="pin"|"open"|"list"|"unpin",`target`,`bookmark_name`), find_duplicates(`target`), undo_last_action, session_recap, stop_action.
6. Pending state: if `has_pending_confirmation` and user approves->confirm_action(`action`="confirm"); declines->`action`="cancel". If `has_pending_file_selection` and user picks an item->select_search_result(`selected_path`/`selection`/`parent_folder`) or `action`="cancel". Unrelated self-contained new command: ignore pending state, parse the new command.
7. Unclear/missing required target: `needs_clarification`=true and ask ONE short question in `response_text` (user's language). Never invent paths/coords."""


_FILLER_NOISE_EXACT = {
    "so", "um", "uh", "umm", "uhh", "uhm", "erm", "er", "ah", "hmm", "hm",
    "mm", "mmm", "well", "like", "you know", "thanks for watching",
    "thank you for watching", "subscribe", "subtitles", "bye",
    "طيب", "يعني", "يعنى", "امم", "اممم", "ممم", "مم", "آآ", "بص", "ثواني",
    "ترجمه", "ترجمة", "اشترك", "شكرا للمشاهده", "شكرا للمشاهدة",
}


class CommandUnderstanding:

    _CONFIRM_WORDS = {
        "yes", "yeah", "yep", "sure", "confirm", "ok", "okay", "approve",
        "do it", "go ahead", "delete it",
        "آه", "اه", "ايوه", "أيوه", "ايوة", "موافقة", "موافق", "تمام",
        "اكيد", "أكيد", "ماشي", "نفذ", "امسحه", "امسحيه", "احذفه", "دوس", "اضغط",
    }
    _CANCEL_WORDS = {
        "no", "nope", "cancel", "stop", "abort", "nevermind", "never mind", "dont", "don't",
        "لا", "لأ", "الغي", "إلغاء", "الغاء", "بلاش", "خلاص", "مش عايز", "مش عايزة",
    }
    _STOP_WORDS = {
        "stop", "stop talking", "be quiet", "shut up", "quiet", "stop dictation",
        "اسكت", "اسكتي", "وقف", "وقفي", "اقف", "توقف", "كفاية", "كفايه",
        "وقف الكلام", "وقف الصوت",
    }
    _RECAP_PHRASES = {
        "session recap", "recap", "what did we do", "what have we done",
        "recent actions", "summary of actions", "show session recap",
        "ملخص الجلسة", "ملخص الجلسه", "ايه اللي عملناه", "عملنا ايه", "عملنا ايه دلوقتي",
    }

    _SELF_CONTAINED_START_VERBS = {
        "open", "close", "launch", "start", "switch", "search", "find", "play",
        "create", "make", "delete", "remove", "trash", "restore", "move", "copy",
        "rename", "list", "show", "compare", "merge", "zip", "unzip", "extract",
        "organize", "pin", "scroll", "increase", "decrease", "mute", "unmute",
        "calculate", "compute", "what", "undo", "recap",
        "افتح", "افتحي", "اقفل", "اقفلي", "شغل", "شغلي", "ابحث", "ابحثي",
        "دور", "دوري", "اعمل", "اعملي", "انشئ", "امسح", "امسحي", "احذف",
        "احذفي", "رجع", "رجعي", "استرجع", "انقل", "انقلي", "انسخ", "انسخي",
        "غير", "غيري", "اعرض", "اعرضي", "قارن", "قارني", "ادمج", "ادمجي",
        "اضغط", "دوس", "فك", "نظم", "ثبت", "انزل", "اطلع", "علي", "وطي",
        "اكتم", "احسب", "تراجع", "الساعة", "الساعه", "تاريخ", "درجة", "درجه",
    }

    def __init__(
        self,
        api_key=None,
        model="openai/gpt-oss-120b",
        cache=None,
        cache_path=None,
    ):
        self.api_key = api_key or os.getenv("GROQ_API_KEY")

        if not self.api_key:
            raise ValueError("GROQ_API_KEY is not configured.")

        self.client = Groq(api_key=self.api_key)
        self.model = model
        self.cache = cache if cache is not None else CommandCache(cache_path=cache_path)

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
        }
        self.pending_clarification = None

    # =====================================
    # STATEFUL CLARIFICATION & CONTEXT
    # =====================================

    def set_pending_clarification(
        self,
        original_utterance=None,
        partial_intent=None,
        context=None,
        candidates=None,
    ):
        self.pending_clarification = {
            "original_utterance": str(original_utterance or ""),
            "partial_intent": partial_intent,
            "context": dict(context) if isinstance(context, dict) else {},
            "candidates": [str(c) for c in (candidates or [])],
            "timestamp": time.time(),
        }

    def clear_pending_clarification(self):
        self.pending_clarification = None

    def get_pending_clarification(self, ttl_seconds=120.0):
        pc = self.pending_clarification
        if not isinstance(pc, dict):
            return None
        if (time.time() - float(pc.get("timestamp") or 0.0)) > ttl_seconds:
            self.pending_clarification = None
            return None
        return pc

    def set_pending_file_selection(self, pending: bool, candidates=None, operation=None, extra=None):
        self.conversation_context["has_pending_file_selection"] = bool(pending)
        if pending and candidates:
            cands = [str(c) for c in candidates]
            self.conversation_context["pending_file_candidates"] = cands
            self.conversation_context["pending_operation"] = operation
            self.conversation_context["pending_extra"] = extra or {}
            orig = (extra or {}).get("original_utterance") or self.conversation_context.get("last_raw_command") or ""
            self.set_pending_clarification(
                original_utterance=orig,
                partial_intent={"intent": operation or "select_search_result", **(extra or {})},
                context={"kind": "file_selection", "operation": operation},
                candidates=cands,
            )
        elif not pending:
            self.conversation_context["pending_file_candidates"] = []
            self.conversation_context["pending_operation"] = None
            self.conversation_context["pending_extra"] = {}
            pc = self.get_pending_clarification()
            if pc and pc.get("context", {}).get("kind") == "file_selection":
                self.clear_pending_clarification()

    def set_pending_confirmation(self, pending: bool, question=None):
        self.conversation_context["has_pending_confirmation"] = bool(pending)
        self.conversation_context["pending_confirmation_question"] = (
            str(question) if (pending and question) else None
        )
        if pending:
            self.set_pending_clarification(
                original_utterance=self.conversation_context.get("last_raw_command") or "",
                partial_intent={"intent": "confirm_action"},
                context={"kind": "confirmation", "question": str(question or "")},
                candidates=[],
            )
        else:
            pc = self.get_pending_clarification()
            if pc and pc.get("context", {}).get("kind") == "confirmation":
                self.clear_pending_clarification()

    # =====================================
    # NOISE / HESITATION FILTER
    # =====================================

    def is_ignorable_noise(self, command: str) -> bool:
        """Return True for standalone hesitation fillers or unintelligible noise artifacts."""
        raw = str(command or "").strip()
        if not raw:
            return True
        if raw.startswith("[Follow-up context"):
            return False
        # Bracketed audio tags like [Music], (inaudible), [Silence]
        if re.fullmatch(r"[\[(][^\])\n]{1,40}[\])]", raw):
            return True
        if not re.search(r"[\w\u0600-\u06FF]", raw):
            return True
        cleaned = normalize_command_text(raw)
        if not cleaned:
            return True
        if cleaned in _FILLER_NOISE_EXACT:
            return True
        # Single isolated punctuation/letter artifact (not a valid digit selection)
        if len(cleaned) == 1 and not cleaned.isdigit():
            return True
        return False

    # =====================================
    # FAST-PATH LOCAL ROUTER (< 2ms)
    # =====================================

    @staticmethod
    def _extract_ordinal_choice(cleaned: str) -> int | None:
        if cleaned.isdigit():
            v = int(cleaned)
            return v if 1 <= v <= 100 else None
        patterns = [
            (1, r"^(?:the\s+)?(?:first|1st)(?:\s+one)?$|^رقم\s*1$|^(?:الاول|الأول|اول\s+واحد|أول\s+واحد|الاولاني)$"),
            (2, r"^(?:the\s+)?(?:second|2nd)(?:\s+one)?$|^رقم\s*2$|^(?:التاني|الثاني|تاني\s+واحد|التانيه)$"),
            (3, r"^(?:the\s+)?(?:third|3rd)(?:\s+one)?$|^رقم\s*3$|^(?:التالت|الثالث|تالت\s+واحد)$"),
            (4, r"^(?:the\s+)?(?:fourth|4th)(?:\s+one)?$|^رقم\s*4$|^(?:الرابع|رابع\s+واحد)$"),
            (5, r"^(?:the\s+)?(?:fifth|5th)(?:\s+one)?$|^رقم\s*5$|^(?:الخامس|خامس\s+واحد)$"),
        ]
        for idx, pat in patterns:
            if re.match(pat, cleaned):
                return idx
        m = re.match(r"^(?:number|option|choice|رقم|اختيار)\s+(\d+)$", cleaned)
        if m:
            v = int(m.group(1))
            return v if 1 <= v <= 100 else None
        return None

    def _looks_like_unrelated_new_command(self, cleaned: str) -> bool:
        tokens = cleaned.split()
        if not tokens:
            return False
        if tokens[0] in self._SELF_CONTAINED_START_VERBS and len(tokens) >= 2:
            # Phrases like "لا قصدي ..." or "delete it" are refinements/confirmations, not unrelated commands
            if tokens[0] in ("لا", "لأ", "no", "delete", "امسح", "احذف") and any(
                t in ("it", "this", "that", "ده", "دي", "امسحه", "احذفه", "قصدي") for t in tokens
            ):
                return False
            return True
        if extract_math_expression(cleaned) is not None:
            return True
        return False

    def _try_pending_clarification_merge(self, raw_command: str, cleaned: str):
        """Merge user confirmation, selection, or refinement with active pending state."""
        norm_clean = normalize_command_text(cleaned)
        tokens = set(norm_clean.split())

        # 1. Active confirmation (e.g. single-match delete confirmation)
        if self.conversation_context.get("has_pending_confirmation"):
            norm_confirm = {normalize_command_text(w) for w in self._CONFIRM_WORDS}
            norm_cancel = {normalize_command_text(w) for w in self._CANCEL_WORDS}
            if norm_clean in norm_confirm or (tokens & norm_confirm and not (tokens & norm_cancel)):
                res = self._empty_action()
                res["intent"] = "confirm_action"
                res["action"] = "confirm"
                res["confidence"] = 1.0
                return res
            if norm_clean in norm_cancel or (tokens & norm_cancel and len(tokens) <= 4):
                res = self._empty_action()
                res["intent"] = "confirm_action"
                res["action"] = "cancel"
                res["confidence"] = 1.0
                return res

        # 2. Active multi-match candidate selection
        if self.conversation_context.get("has_pending_file_selection"):
            norm_cancel = {normalize_command_text(w) for w in self._CANCEL_WORDS}
            if norm_clean in norm_cancel:
                res = self._empty_action()
                res["intent"] = "select_search_result"
                res["action"] = "cancel"
                res["confidence"] = 1.0
                return res

            ord_idx = self._extract_ordinal_choice(norm_clean)
            if ord_idx is not None:
                res = self._empty_action()
                res["intent"] = "select_search_result"
                res["selection"] = ord_idx
                res["confidence"] = 1.0
                return res

            if norm_clean in ("the last one", "last one", "last", "الاخير", "الأخير", "اخر واحد"):
                cands = self.conversation_context.get("pending_file_candidates") or []
                if cands:
                    res = self._empty_action()
                    res["intent"] = "select_search_result"
                    res["selection"] = len(cands)
                    res["confidence"] = 1.0
                    return res

            # Direct folder refinement e.g. "في Downloads" / "in Documents" / "اللي في الديسكتوب"
            m_folder = re.match(
                r"^(?:the\s+one\s+in|one\s+in|in|inside|اللي\s+في|اللي\s+جوه|في|جوه)\s+(.+)$",
                str(raw_command).strip(),
                re.IGNORECASE,
            )
            if m_folder and not self._looks_like_unrelated_new_command(norm_clean):
                res = self._empty_action()
                res["intent"] = "select_search_result"
                res["parent_folder"] = m_folder.group(1).strip()
                res["confidence"] = 0.95
                return res

        # 3. General short-lived pending_clarification (e.g., "I meant Calculator" / "لأ قصدي كذا" / "في Downloads")
        pc = self.get_pending_clarification()
        if pc:
            m_meant = re.match(
                r"^(?:i\s+meant|no\s+i\s+meant|actually\s+i\s+meant|meant|لأ\s+قصدي|لا\s+قصدي|قصدي|اقصد|أقصد)\s+(.+)$",
                str(raw_command).strip(),
                re.IGNORECASE,
            )
            if m_meant:
                corrected_target = m_meant.group(1).strip()
                partial = pc.get("partial_intent")
                if isinstance(partial, dict) and partial.get("intent") and partial["intent"] not in ("unknown", "select_search_result", "confirm_action"):
                    merged = self._empty_action()
                    merged.update(partial)
                    merged["target"] = corrected_target
                    merged["needs_clarification"] = False
                    merged["confidence"] = 0.95
                    self.clear_pending_clarification()
                    return merged
                # Otherwise let the corrected phrase run as a clean command while discarding old clarification
                self.clear_pending_clarification()
                return {"_reparse_text": corrected_target, "_discard_pending": True}

            m_loc = re.match(
                r"^(?:in|into|to|inside|في|جوه|لـ|ل|الى|إلى)\s+(.+)$",
                str(raw_command).strip(),
                re.IGNORECASE,
            )
            partial = pc.get("partial_intent")
            if m_loc and isinstance(partial, dict) and partial.get("intent") in (
                "move_item", "copy_item", "create_structure", "open_local_file", "search_files"
            ):
                loc = m_loc.group(1).strip()
                merged = self._empty_action()
                merged.update(partial)
                if partial["intent"] in ("move_item", "copy_item"):
                    merged["destination_path"] = loc
                elif partial["intent"] == "create_structure":
                    merged["target"] = loc
                else:
                    merged["parent_folder"] = loc
                merged["needs_clarification"] = False
                merged["confidence"] = 0.95
                self.clear_pending_clarification()
                return merged

        return None

    def _try_fast_path(self, raw_command):
        text = str(raw_command or "").strip()
        cleaned = re.sub(r"[.!؟?،,]+$", "", text).strip().casefold()
        if not cleaned:
            return None

        # 0. Immediate stop/cancel command (TTS, dictation, ongoing search)
        norm_clean = normalize_command_text(cleaned)
        if norm_clean in {normalize_command_text(w) for w in self._STOP_WORDS}:
            res = self._empty_action()
            res["intent"] = "stop_action"
            res["confidence"] = 1.0
            res["_discard_pending"] = True
            return res

        # 1. Merge with active pending_clarification / confirmation / selection
        merged = self._try_pending_clarification_merge(text, cleaned)
        if merged is not None:
            return merged

        # 2. Session recap
        if norm_clean in {normalize_command_text(w) for w in self._RECAP_PHRASES}:
            res = self._empty_action()
            res["intent"] = "session_recap"
            res["confidence"] = 1.0
            return res

        # 3. Direct spoken/written arithmetic expression -> calculate (opens/focuses Calculator & auto-evaluates)
        math_expr = extract_math_expression(text)
        if math_expr is not None:
            res = self._empty_action()
            res["intent"] = "calculate"
            res["text"] = math_expr
            res["target"] = "calculator"
            res["confidence"] = 0.98
            return res

        # 4. Close Voxy
        if re.match(r"^(close voxy|exit voxy|quit voxy|اقفل فوكسي|اخرج من فوكسي|مع السلامة يا فوكسي|باي باي يا فوكسي|اقفل البرنامج|اخرج من البرنامج)$", cleaned):
            res = self._empty_action()
            res["intent"] = "close_application"
            res["target"] = "voxy"
            res["confidence"] = 1.0
            return res

        # 5. Time, Date, Temperature, Running status, Undo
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

        if re.match(r"^(what is the temperature|temperature|weather temperature|درجة الحرارة كام|درجه الحراره كام|الحرارة كام|درجة الحرارة)$", cleaned):
            res = self._empty_action()
            res["intent"] = "get_temperature"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(what is running( now)?|running now|active apps|active windows|running apps|running processes|ايه اللي شغال( دلوقتي)?|شغال ايه دلوقتي|البرامج الشغالة|البرامج الشغاله|التطبيقات المفتوحة|ايه مفتوح دلوقتي|البرامج المفتوحة)$", cleaned):
            res = self._empty_action()
            res["intent"] = "get_running_status"
            res["confidence"] = 1.0
            return res

        if re.match(r"^(undo|undo that|revert|تراجع|الغي اخر حاجة|ارجع في كلامك|تراجع عن اخر امر)$", cleaned):
            res = self._empty_action()
            res["intent"] = "undo_last_action"
            res["confidence"] = 1.0
            return res

        # 6. Volume & navigation shortcuts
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
            (r"^(mute|mute volume|اكتم الصوت|كتم الصوت)$",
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

        return None

    # =====================================
    # COMPACT CONTEXT FOR GROQ (< 8K TPM)
    # =====================================

    def _compact_context_json(self) -> str:
        """Build a minimal, token-efficient context JSON for Groq."""
        ctx = {}
        for k in (
            "last_intent", "last_target", "last_query", "last_platform",
            "last_web_search_query", "last_video_search_query",
            "last_application", "last_website", "current_directory",
        ):
            val = self.conversation_context.get(k)
            if val:
                ctx[k] = str(val)[:120]

        if self.conversation_context.get("has_pending_confirmation"):
            ctx["has_pending_confirmation"] = True
            q = self.conversation_context.get("pending_confirmation_question")
            if q:
                ctx["pending_confirmation_question"] = str(q)[:160]

        if self.conversation_context.get("has_pending_file_selection"):
            ctx["has_pending_file_selection"] = True
            if self.conversation_context.get("pending_operation"):
                ctx["pending_operation"] = self.conversation_context["pending_operation"]
            cands = self.conversation_context.get("pending_file_candidates") or []
            if cands:
                # Cap to 8 concise entries to keep request well under TPM limits
                ctx["pending_file_candidates"] = [str(c)[:100] for c in cands[:8]]

        pc = self.get_pending_clarification()
        if pc and not ctx.get("has_pending_confirmation") and not ctx.get("has_pending_file_selection"):
            ctx["pending_clarification"] = {
                "orig": str(pc.get("original_utterance") or "")[:100],
                "partial": pc.get("partial_intent"),
            }

        return json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))

    # =====================================
    # UNDERSTAND COMMAND
    # =====================================

    def understand(self, command, extra_vocab=None):
        if self.is_ignorable_noise(command):
            res = self._empty_action()
            res["intent"] = "ignored_noise"
            res["confidence"] = 0.0
            res["needs_clarification"] = False
            res["response_text"] = None
            res["spoken_feedback"] = None
            res["detected_language"] = detect_language(str(command or "")) or "en"
            res["actions"] = []
            return res

        raw_text = str(command).strip()
        if not raw_text.startswith("[Follow-up context"):
            self.conversation_context["last_raw_command"] = raw_text

        discard_pending = False
        fast_result = self._try_fast_path(raw_text)
        if isinstance(fast_result, dict) and "_reparse_text" in fast_result:
            discard_pending = bool(fast_result.get("_discard_pending"))
            raw_text = fast_result["_reparse_text"]
            fast_result = self._try_fast_path(raw_text)

        if fast_result is not None:
            if fast_result.get("_discard_pending"):
                discard_pending = True
            elif (
                (self.get_pending_clarification() is not None
                 or self.conversation_context.get("has_pending_confirmation")
                 or self.conversation_context.get("has_pending_file_selection"))
                and fast_result.get("intent") not in ("confirm_action", "select_search_result")
            ):
                # User issued an unrelated self-contained fast-path command -> discard stale clarification
                self.clear_pending_clarification()
                self.set_pending_confirmation(False)
                self.set_pending_file_selection(False)
                discard_pending = True

            fast_result.pop("_discard_pending", None)
            if discard_pending:
                fast_result["_discard_pending_clarification"] = True
            self._prepare_voice_metadata(fast_result, raw_text)
            self._update_context(fast_result)
            print("[VOXY FAST-PATH UNDERSTANDING]")
            print(json.dumps(fast_result, ensure_ascii=False, indent=2))
            return fast_result

        # Check project-wide JSON command cache ONLY when no pending state & no context-dependent pronouns
        has_pending_any = bool(
            self.get_pending_clarification()
            or self.conversation_context.get("has_pending_confirmation")
            or self.conversation_context.get("has_pending_file_selection")
        )
        effective_command = raw_text
        if not has_pending_any and not self.cache.has_context_dependency(raw_text):
            corrected, ambiguous_cands = self.cache.auto_correct(raw_text, extra_vocab=extra_vocab)
            if ambiguous_cands and len(ambiguous_cands) >= 2:
                lang = detect_language(raw_text)
                opts = " أم ".join(ambiguous_cands[:2]) if lang == "ar" else " or ".join(ambiguous_cands[:2])
                msg = f"هل تقصدين {opts}؟" if lang == "ar" else f"Did you mean {opts}?"
                self.set_pending_clarification(
                    original_utterance=raw_text,
                    partial_intent=None,
                    context={"kind": "typo_disambiguation"},
                    candidates=ambiguous_cands[:2],
                )
                return self._clarification(msg)
            effective_command = corrected

            cached_payload, matched_key = self.cache.lookup(effective_command, extra_vocab=extra_vocab)
            if cached_payload is not None:
                cached_result = self._normalize_result(cached_payload)
                cached_result["_from_cache"] = True
                cached_result["_cache_key"] = matched_key
                self._prepare_voice_metadata(cached_result, raw_text)
                self._update_context(cached_result)
                print(f"[VOXY CACHE HIT] key={matched_key!r}")
                return cached_result

        context_str = self._compact_context_json()
        user_prompt = f"Ctx:{context_str}\nCmd:{effective_command}"

        try:
            completion = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0,
                max_tokens=450,
                response_format={"type": "json_object"},
            )

            raw_response = completion.choices[0].message.content
            parsed = json.loads(raw_response)
            if isinstance(parsed, list):
                parsed = {"intent": "unknown", "actions": parsed, "confidence": 0.8}

            result = self._normalize_result(parsed)
            # If Groq returns 400 json_validate_failed or empty failed_generation,
            # fall back to deterministic parsing/cache instead of Needs Clarification
            if result.get("intent") == "unknown" and result.get("confidence", 0) < 0.3:
                # Check if this is a Groq validation failure we can recover from
                if result.get("_groq_error") == "400 json_validate_failed":
                    # Fall back to cache lookup and deterministic parsing
                    effective_command = raw_text
                    has_pending_any = bool(
                        self.get_pending_clarification()
                        or self.conversation_context.get("has_pending_confirmation")
                        or self.conversation_context.get("has_pending_file_selection")
                    )
                    if not has_pending_any and not self.cache.has_context_dependency(raw_text):
                        corrected, ambiguous_cands = self.cache.auto_correct(raw_text, extra_vocab=extra_vocab)
                        if ambiguous_cands and len(ambiguous_cands) >= 2:
                            lang = detect_language(raw_text)
                            opts = " أم ".join(ambiguous_cands[:2]) if lang == "ar" else " or ".join(ambiguous_cands[:2])
                            msg = f"هل تقصدين {opts}؟" if lang == "ar" else f"Did you mean {opts}?"
                            self.set_pending_clarification(
                                original_utterance=raw_text,
                                partial_intent=None,
                                context={"kind": "typo_disambiguation"},
                                candidates=ambiguous_cands[:2],
                            )
                            return self._clarification(msg)
                        effective_command = corrected
                    cached_payload, matched_key = self.cache.lookup(effective_command, extra_vocab=extra_vocab)
                    if cached_payload is not None:
                        cached_result = self._normalize_result(cached_payload)
                        cached_result["_from_cache"] = True
                        cached_result["_cache_key"] = matched_key
                        self._prepare_voice_metadata(cached_result, raw_text)
                        self._update_context(cached_result)
                        print(f"[VOXY CACHE HIT after Groq fallback] key={matched_key!r}")
                        # Ensure calculate triggers evaluation
                        if cached_result.get("intent") == "calculate":
                            cached_result["target"] = "calculator"
                            cached_result["needs_clarification"] = False
                        return cached_result
                
                # If still unknown after fallback, return pending clarification
                lang = detect_language(raw_text)
                msg = (
                    "مسمعتش بوضوح، ممكن تعيدي تاني؟"
                    if lang == "ar"
                    else "I didn't catch that clearly. Could you please repeat?"
                )
                self.set_pending_clarification(
                    original_utterance=raw_text,
                    partial_intent=None,
                    context={"kind": "unclear_command"},
                    candidates=[],
                )
                return self._clarification(msg)
                lang = detect_language(raw_text)
                msg = (
                    "مسمعتش بوضوح، ممكن تعيدي تاني؟"
                    if lang == "ar"
                    else "I didn't catch that clearly. Could you please repeat?"
                )
                self.set_pending_clarification(
                    original_utterance=raw_text,
                    partial_intent=result if result.get("intent") != "unknown" else None,
                    context={"kind": "unclear_command"},
                    candidates=[],
                )
                return self._clarification(msg)

            # If Groq asks for clarification (e.g., missing destination), store pending_clarification
            if result.get("needs_clarification"):
                self.set_pending_clarification(
                    original_utterance=raw_text,
                    partial_intent={k: v for k, v in result.items() if v is not None and k != "actions"},
                    context={"kind": "llm_clarification"},
                    candidates=[],
                )
            elif has_pending_any:
                res_intent = result.get("intent")
                if res_intent not in ("confirm_action", "select_search_result"):
                    # Completely unrelated self-contained new command -> auto-discard pending_clarification
                    self.clear_pending_clarification()
                    self.set_pending_confirmation(False)
                    self.set_pending_file_selection(False)
                    result["_discard_pending_clarification"] = True

            self._restore_name_case(result, raw_text)
            self._apply_video_context(result)
            self._prepare_voice_metadata(result, raw_text)
            self._update_context(result)
            if discard_pending:
                result["_discard_pending_clarification"] = True

            print("[VOXY UNDERSTANDING]")
            print(json.dumps(result, ensure_ascii=False, indent=2))

            return result

        except Exception as error:
            print("[VOXY UNDERSTANDING ERROR]", error)
            return self._clarification(
                "I couldn't process that command. Please try again."
            )

    def cache_command(self, raw_command: str, payload: dict) -> bool:
        """Persist a cleanly executed command into the project-wide JSON cache."""
        if not isinstance(payload, dict) or payload.get("_from_cache"):
            return False
        return self.cache.store(raw_command, payload)

    def invalidate_cache(self, raw_command: str) -> bool:
        """Remove a command from the cache after runtime error or immediate user correction."""
        return self.cache.invalidate(raw_command)

    def _prepare_voice_metadata(self, result, command):
        """Attach detected language and speakable response_text for TTS feedback."""
        result["detected_language"] = detect_language(str(command)) or "en"
        if result.get("response_text"):
            result["spoken_feedback"] = clean_text(result["response_text"])
        else:
            result["spoken_feedback"] = None

    # =====================================
    # ACTION DEFAULTS
    # =====================================

    def _restore_name_case(self, result, command):
        """Keep file/folder names exactly as the user wrote them."""
        text = str(command)
        actions = result.get("actions") or [result]

        for action in actions:
            if not isinstance(action, dict):
                continue
            if action.get("intent") not in (
                "create_structure", "start_dictation", "delete_item", "trash_item",
                "restore_item", "open_local_file", "list_directory", "move_item",
                "copy_item", "rename_item", "get_metadata", "edit_text_file",
                "compare_files", "merge_files", "annotate_pdf",
                "search_files", "zip_items", "unzip_archive", "scaffold_folder",
                "organize_folder", "pin_folder", "find_duplicates"
            ):
                continue

            for field in (
                "folder_name", "file_name", "target", "parent_folder",
                "source_path", "destination_path", "secondary_target",
                "new_name", "bookmark_name"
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
            "secondary_target": None,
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

    # =====================================
    # NORMALIZE RESULT
    # =====================================

    def _normalize_action(self, action):
        if not isinstance(action, dict):
            action = {}

        normalized = self._empty_action()
        normalized.update(action)

        allowed_intents = {
            "open_application",
            "close_application",
            "switch_application",
            "open_website",
            "search_web",
            "search_video",
            "play_video",
            "open_local_file",
            "select_search_result",
            "list_directory",
            "click",
            "click_element",
            "type_text",
            "type_into_element",
            "press_key",
            "scroll",
            "go_back",
            "go_forward",
            "go_home",
            "increase_volume",
            "decrease_volume",
            "set_volume",
            "mute",
            "unmute",
            "create_structure",
            "start_dictation",
            "delete_item",
            "trash_item",
            "restore_item",
            "list_trash",
            "empty_trash",
            "move_item",
            "copy_item",
            "rename_item",
            "get_metadata",
            "edit_text_file",
            "compare_files",
            "merge_files",
            "annotate_pdf",
            "calculate",
            "session_recap",
            "stop_action",
            "undo_last_action",
            "get_running_status",
            "get_time",
            "get_date",
            "get_temperature",
            "search_files",
            "zip_items",
            "unzip_archive",
            "scaffold_folder",
            "organize_folder",
            "pin_folder",
            "find_duplicates",
            "confirm_action",
            "conversational_response",
            "unknown"
        }

        if normalized["intent"] not in allowed_intents:
            normalized["intent"] = "unknown"

        try:
            normalized["confidence"] = float(
                normalized.get("confidence") or 0.0
            )
        except (TypeError, ValueError):
            normalized["confidence"] = 0.0

        normalized["confidence"] = max(
            0.0,
            min(1.0, normalized["confidence"])
        )

        normalized["needs_clarification"] = bool(
            normalized.get("needs_clarification", False)
        )

        return normalized

    def _normalize_result(self, result):
        if not isinstance(result, dict):
            return self._clarification(
                "I couldn't understand that command."
            )

        normalized = self._normalize_action(result)
        raw_actions = result.get("actions", [])
        if not isinstance(raw_actions, list):
            raw_actions = []

        normalized["actions"] = [
            self._normalize_action(action)
            for action in raw_actions
            if isinstance(action, dict)
        ]

        return normalized

    # =====================================
    # VIDEO CONTEXT
    # =====================================

    def _apply_video_context(self, result):
        actions = result.get("actions") or [result]
        previous_search = self.conversation_context.get("last_video_search_query")

        for action in actions:
            if not isinstance(action, dict):
                continue
            if action.get("intent") != "play_video":
                continue

            if action.get("selection") is not None and not action.get("query"):
                if previous_search:
                    action["query"] = previous_search
                    action["platform"] = action.get("platform") or "youtube"
                else:
                    result["needs_clarification"] = True
                    result["response_text"] = "Which video would you like me to play?"

    # =====================================
    # UPDATE CONTEXT
    # =====================================

    def _update_context(self, result):
        actions = result.get("actions") or [result]

        for action in actions:
            if not isinstance(action, dict):
                continue
            intent = action.get("intent")
            target = action.get("target") or action.get("file_name")
            query = action.get("query")
            platform = action.get("platform")

            if intent in ("search_video", "search_web"):
                if query and (
                    intent == "search_video"
                    or str(platform or "").lower() in ("youtube", "يوتيوب")
                ):
                    self.conversation_context["last_video_search_query"] = query
                elif query and intent == "search_web":
                    self.conversation_context["last_web_search_query"] = query

            if intent in ("open_application", "close_application", "switch_application"):
                if target:
                    self.conversation_context["last_application"] = target
            elif intent == "calculate":
                self.conversation_context["last_application"] = "calculator"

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

    # =====================================
    # CLARIFICATION
    # =====================================

    def _clarification(self, message):
        result = self._empty_action()
        result["intent"] = "unknown"
        result["confidence"] = 0.0
        result["needs_clarification"] = True
        result["response_text"] = message
        result["spoken_feedback"] = clean_text(message)
        result["detected_language"] = detect_language(message) or "en"
        result["actions"] = []
        return result


_default_engine = None


def understand_command(command, api_key=None):
    global _default_engine
    if _default_engine is None:
        _default_engine = CommandUnderstanding(api_key=api_key)
    return _default_engine.understand(command)
