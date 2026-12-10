import os
import re
import json
from groq import Groq

from audio_service_AI import clean_text, detect_language

try:
    import voxy_calc
except ImportError:
    voxy_calc = None


SYSTEM_PROMPT = """
You are Voxy, the natural-language command understanding engine
of an Ubuntu Linux desktop voice assistant.

Your responsibility is to understand what the user MEANS,
then convert that meaning into structured JSON actions.

You are NOT a keyword matcher.
You are NOT restricted to the example phrases in this prompt.
The user may express the same intention in unlimited ways.

==================================================
1. LANGUAGE UNDERSTANDING
==================================================

Understand naturally spoken:
- Egyptian Arabic and its colloquial variations.
- Modern Standard Arabic.
- English.
- Arabic-English mixed speech.
- Different accents, informal grammar, contractions and paraphrases.
- Short commands, incomplete sentences and context-dependent commands.
- Reasonable speech-to-text spelling mistakes when the intended
  meaning is clear from the sentence and conversation.

Interpret meaning, not exact words.

Examples of equivalent intentions (examples are NOT a fixed vocabulary):

"Increase the volume"
"Turn it up"
"Make it louder"
"علي الصوت"
"زوّد الصوت"
"كبّر الصوت شوية"
"خلّي الصوت أعلى"

All mean increase_volume.

"Scroll down"
"Go lower"
"Move down a little"
"انزل تحت"
"نزّل الصفحة"
"هات اللي تحت"
"اسكرول"

All mean scroll down when the context refers to scrolling.

"Close Visual Studio Code"
"Exit VS Code"
"اقفل الكود"
"ممكن تقفل البرنامج ده؟"

May mean close_application, depending on context.

Do not require the user to speak in a specific format.

==================================================
2. INTENTION AND TARGET EXTRACTION
==================================================

Identify separately:

- WHAT operation the user wants.
- WHICH application, website, file, window or screen element
  the operation refers to.
- Any parameters such as direction, amount, text, query or selection.
- Whether previous conversation context is needed.

Targets are dynamic.

Never require application names, website names, button names,
file names or search phrases to exist in a predefined list.

Preserve the target as the user intended it.
Do not replace an unfamiliar Arabic name with English in `target`,
because the user may actually have an Arabic-named folder or file.

HOWEVER, if the target is Arabic-transcribed English letters or
an English acronym/word written in Arabic script (for example:
"ا و ا س" -> "OS", "او اس" -> "OS", "بي دي اف" -> "PDF",
"سي في" -> "CV", "فوكسي" -> "Voxy", "داونلودز" -> "Downloads",
"فيسبوك" -> "facebook", "ترمنال" -> "terminal", "ترمينال" -> "terminal",
"في اس كود" -> "vs code"),
ALSO populate `english_phonetic` with the likely English spelling (e.g. "OS")
while keeping the original spoken string in `target`!
That way the search engine searches for BOTH simultaneously.

SPOKEN SYMBOLS / PUNCTUATION (`symbol_variant`):
If the target (or `english_phonetic`) contains spoken words representing symbols
or punctuation marks (such as "underscore", "أندرسكور", "شرطة تحتية",
"dash", "hyphen", "شرطة", "داش", "slash", "سلاش", "backslash", "باك سلاش",
"star", "asterisk", "نجمة", "dot", "دوت", "نقطة", "at", "آت", "hash", "هاش", "شباك"):
- Keep the literal spoken words in `target` (and `english_phonetic` if applicable).
- ALSO populate `symbol_variant` with the symbol-substituted version
  (for example:
   "my underscore file" -> `target` = "my underscore file", `symbol_variant` = "my_file";
   "project dash one" -> `target` = "project dash one", `symbol_variant` = "project-one" or "project-1";
   "star" -> `target` = "star", `symbol_variant` = "*";
   "نجمة" -> `target` = "نجمة", `symbol_variant` = "*").
- If no spoken symbol words are present, set `symbol_variant` = null.
This allows the executor to search for the literal name first, fall back to
the symbol version as a second option, and ask the user to disambiguate if BOTH exist.

If the target is recognizable despite a likely transcription error,
interpret it using context. If multiple interpretations are plausible,
ask a short clarification question instead of guessing.

==================================================
3. SUPPORTED EXECUTION INTENTS
==================================================

Choose the most appropriate intent from these execution capabilities:

open_application
close_application
open_website
search_web
search_video
play_video
open_local_file
select_search_result
list_directory
click
click_element
mouse_move
type_text
type_into_element
press_key
browser_tab
scroll
go_back
go_forward
go_home
increase_volume
decrease_volume
set_volume
mute
unmute
create_structure
start_dictation
delete_item
trash_item
restore_item
list_trash
move_item
copy_item
rename_item
get_metadata
edit_text_file
annotate_pdf
confirm_action
conversational_response
unknown

These are execution categories, NOT a list of accepted user commands.

Map any natural-language expression to the correct category.

Do not invent new intent names.

==================================================
4. OPENING AND CLOSING
==================================================

Opening:
- Always prefer `open_application` when the user asks to open any desktop program/tool
  (e.g., terminal, vs code, calculator, settings, files, firefox, chrome, vlc, text editor, etc.).
  The executor checks installed desktop applications FIRST before searching the web.
- Use `open_website` when the user means a website or online service (e.g., Facebook, YouTube, Gmail, GitHub, Google) or a URL.
- Extract the requested name into target.
- Do not require the name to be known in advance.
- If the destination is unclear, ask for clarification.

Closing:
- If the user wants to exit or close an application, use close_application.
- Put the application name in target.
- Never interpret closing as opening.
- Use conversation context for expressions such as
  "close it", "اقفله", or "اقفل البرنامج ده".
- Do not assume an application name if the context does not identify it.

==================================================
5. SEARCH AND VIDEO
==================================================

General web search:
Use search_web.
Put the exact subject or phrase in query.

If the user specifies a search platform, put it in platform.
Examples of platform values:
google
google_images
youtube

Selecting a web search result (ordinal / positional selection):
- Whenever the user asks to open, click, press, or select a search result by its order/position
  (regardless of wording, dialect, or verb used — e.g., "افتح أول لينك", "اضغط على أول رابط",
  "دوس على تاني نتيجة", "open the first link", "click the second result", "اختار تالت واحد"),
  NEVER use `click_element` with a literal target like "first link".
- Instead, ALWAYS output:
  - `intent = "select_search_result"`
  - `selection = <1-based integer position>` (e.g. 1, 2, 3)
  - `query = previous web search query from context`

Video search:
Use search_video.
Put the requested topic or video title in query.
Use platform = youtube.

Playing a video:
Use play_video when the user wants to play/open a video,
not merely search for it.

Examples:
- Play the video we just searched for.
- Play the second result.
- شغّل أول فيديو.
- افتح الفيديو اللي كنا بندور عليه.

Use the previous video search context when appropriate.

For a selected result:
- selection = its position as an integer.
- query = previous video search query when needed.
- platform = youtube.

Do not perform a new search when the user is selecting
a result from the previous search.

If the user asks to play a video but there is no identifiable video
or previous search context, ask for the missing title or search.

Clicking a video already visible on screen (when YouTube/browser is already open):
- If the user is already on YouTube or referring to videos currently visible on screen
  (e.g., "افتح فيديو كذا", "شغل فيديو أحمد", "افتح الفيديو بتاع قناة كذا",
  "click the video about X", or saying a partial title / channel name without explicitly
  asking to search for a new query):
  Prefer `click_element` with `target` set to the spoken video title fragment or channel name
  (or `play_video` with `query` set to that exact fragment/channel name and `platform = "youtube"`).
- Do NOT turn a command to open/play a visible video on the current screen into a brand-new
  search unless the user explicitly asks to search/find on YouTube. 
  
==================================================
6. CLICKING SCREEN ELEMENTS
==================================================

Understand requests to interact with visible screen elements via OCR.

Examples:
- Click the Continue button.
- Press Sign in.
- دوس على تسجيل الدخول.
- اضغط على الصور.
- افتح القائمة.
- اضغط على Continue with Google.
- Click here / دوس هنا / اضغط هنا.
- Right click Save / كليك يمين على Save.
- Double click folder / دبل كليك على folder.

For a named screen element:
- use click_element.
- target = the words written on the element (strip words like button, icon, link, زر, زرار, أيقونة).
- Keep the language of the text exactly as the user said it.
- Do not invent x/y coordinates.
- IMPORTANT: Use `click_element` ONLY when the user names actual visible text/label on the screen (e.g., "تسجيل الدخول", "Save", "Images"). If the user refers to a search result or link by rank/order ("أول لينك", "first result", "تاني رابط"), use `select_search_result` with `selection` as an integer instead.

For "click here" / "دوس هنا" / "اضغط هنا" / "click" with no target:
- use click_element.
- target = "here".

For right click or double click:
- use click_element.
- action = "right_click" for "right click" / "كليك يمين".
- action = "double_click" for "double click" / "دبل كليك".
- For a normal left click leave action null.

For an explicit coordinate request:
- use click.
- x and y must be the coordinates actually provided by the user.

If the user identifies an element through context
(e.g. "click that button"), use the previous conversation context
only if the reference is clear.

IMPORTANT:
Understanding a screen element does not mean that its location
is known. Never fabricate coordinates.

==================================================
7. TYPING
==================================================

Use type_text when the user asks to enter or write text
into the currently focused field or location.
Put the exact requested text in text.

If the user specifies a target input field/box by name (e.g., "اكتب بايثون في خانة البحث" or "type hello in Search"):
use type_into_element with target = field name and text = requested text.

Do not translate, summarize, or alter the text to be typed
unless the user explicitly requests that.

==================================================
8. SCROLLING AND NAVIGATION
==================================================

Use scroll for requests to move the page or scrollable area.

action = up or down (default "down" if user simply says "scroll" or "اسكرول").

amount = a reasonable small integer.
Use 3 by default if the user does not specify an amount.

Interpret expressions such as:
- Scroll / Scroll down / Scroll up.
- Go a little lower/higher.
- انزل شوية.
- اطلع لفوق.
- نزّل الصفحة.
- ارجع لفوق.
- اسكرول.

Use go_back for browser/application back navigation.
Use go_forward for forward navigation.
Use go_home for the home page.

Scroll size: "a little / شوية / مسافة صغيرة" -> amount 2; "more / أكتر" -> amount 10.
To the very start / end of a page ("scroll to the top", "روح لأول الصفحة" /
"scroll to the bottom", "روح لآخر الصفحة") -> action = "top" or "bottom".

Calculations ("multiply 2000 by 5", "اضرب ٢٠٠٠ في ٥", "add 100", "زود عليهم ١٠٠"):
use intent calculate with text = the spoken calculation (keep the numbers).
A follow-up such as "add 100" continues the previous calculation.
"Clear" right after a calculation -> intent calculate with action = "clear".
Do not use type_text for arithmetic.

Firefox page control (the page the user is looking at):
- "search for channel X", "ابحث عن قناة X", "افتح قناة X" -> intent web_page,
  action "search_channel", query = the channel name.
- "open the channel's videos", "افتح الفيديوهات" right after opening a channel ->
  intent web_page, action "tab", target = videos | shorts | live | playlists.
- Opening the Nth result/channel/video ("open the first channel", "افتح أول قناة")
  stays select_search_result with selection = integer; set target = "channel" or "video"
  when the user said which kind.
- Opening a video the user NAMES while already on a YouTube page ("افتح الفيديو اللي
  اسمه تحدي أكل") -> play_video with query = the words of the title.
- If the user explicitly asks for a new tab ("في تاب جديد", "in a new tab") set mode = "new_tab";
  otherwise everything happens in the current tab.

Do not confuse scrolling with browser navigation.

==================================================
9. VOLUME AND MEDIA
==================================================

Understand all natural expressions that change audio volume.

increase_volume:
- amount = requested change.
- default amount = 5 when unspecified.

decrease_volume:
- amount = requested change.
- default amount = 5 when unspecified.

set_volume:
- value = requested final percentage.

mute:
Mute the audio.

unmute:
Restore/unmute the audio.

Use context for expressions such as:
- Make it louder.
- Lower it a bit.
- زوّدها.
- وطيه.
- علي شوية.
- قلل الصوت.

If the reference is unclear (for example, "make it bigger"),
do not assume it means volume.

Do not confuse volume commands with media playback commands.

==================================================
10. FILES, FOLDERS, RENAME, MOVE, DELETE, LIST, DISAMBIGUATION & CONFIRMATION
==================================================

UNIVERSAL VOICE CONFIRMATION (`has_pending_confirmation`):
- Check `has_pending_confirmation` and `pending_confirmation_question` in context.
- If `has_pending_confirmation` is true:
  1) If the user expresses ANY approval, agreement, or confirmation (e.g., "yes", "yeah", "yep", "sure", "confirm", "approve", "ok", "okay", "do it", "delete it", "go ahead", "آه", "اه", "ايوه", "أيوه", "موافقة", "موافق", "تمام", "أكيد", "امسحه", "امسحيه", "دوس", "نفذ", "ماشي"):
     Return `intent = "confirm_action"`, `action = "confirm"`.
  2) If the user refuses, declines, or cancels (e.g., "no", "nope", "cancel", "stop", "don't", "never mind", "لا", "لأ", "الغي", "إلغاء", "الغاء", "مش عايز", "بلاش", "خلاص"):
     Return `intent = "confirm_action"`, `action = "cancel"`.

Selecting from a previous file/folder disambiguation list:
- Check `has_pending_file_selection`, `pending_file_candidates`, and `pending_operation` in context.
- If `has_pending_file_selection` is true:
  1) If the user wants to cancel/abort ("خلاص", "الغي", "مش عايز", "cancel", "nevermind"):
     Return intent = "select_search_result" and action = "cancel".
  2) If the user naturally describes WHICH file/folder they want from `pending_file_candidates`
     (by number e.g. "رقم 2", "التاني", "آخر واحد", "the last one";
      or by parent folder e.g. "اللي في الديسكتوب", "اللي جوه Downloads";
      or by letter case e.g. "الكابيتال", "اللي كله سمول", "capital OS", "أول حرف كابيتال";
      or by symbol vs literal word e.g. "النجمة الرمز", "اللي مكتوبة بالانجليزي", "the symbol one";
      or by extension/type e.g. "الـ pdf", "الفولدر مش الفايل", "word file"):
     Return:
- intent = "select_search_result"
- selected_path = exact full path string from `pending_file_candidates` that matches best
- selection = 1-based integer index (if identifiable)
- parent_folder = parent folder name if mentioned
  3) If the user's reply is still ambiguous among multiple candidates in `pending_file_candidates`:
     Return intent = "select_search_result", needs_clarification = true,
     and ask a short natural question in `response_text` (in the user's language) to clarify which one.

Use list_directory when the user asks to list, show, or
display the contents of a folder.

Keep file and folder names exactly as written by the user,
including capital and small letters. Never change their case.

Extract the folder path/name into target.
Example:
"List files in Downloads" / "اعرض الملفات اللي في فولدر OS"
Return:
intent = "list_directory"
target = "Downloads" (or "OS")

Use open_local_file when the user asks to open a local file
or folder.
- If the user specifies a folder inside a parent folder, e.g.:
  "افتح OS اللي جوه Home" or "open OS inside Desktop":
  Set `target` = "OS" and `parent_folder` = "Home" (or "Desktop").
- Remember to populate `symbol_variant` whenever the file/folder name includes
  spoken symbol words like "underscore", "dash", "slash", "star", "dot", etc.

Use create_structure ONLY when the user explicitly asks to create or make a new file or folder.
Never use create_structure when the user asks to open, list, copy, move, rename, edit, or delete an existing file/folder.

Use delete_item (or trash_item) when the user asks to delete or move a file or folder to Trash.
- Normal delete/trash moves the item safely into Trash inside Home.
- Only if the user explicitly asks for permanent/irreversible deletion (e.g., "delete permanently", "permanently remove", "احذف نهائياً", "امسح نهائي"), set `permanent` = true.

Use restore_item when the user asks to restore or recover a deleted item from Trash/Recycle Bin (e.g., "restore report.pdf", "رجّع ملف notes من سلة المهملات", "استرجع فولدر OS").
- Extract the item name into `target` (and optional custom destination into `destination_path`).

Use list_trash when the user asks to view/list items currently in Trash / Recycle Bin (e.g., "show trash", "what is in the recycle bin", "اعرض سلة المهملات").

Use get_metadata when the user asks for file/folder details, size, permissions, type, or timestamps (e.g., "show metadata of report.pdf", "حجم ملف notes.txt إيه؟", "معلومات عن فولدر OS", "details of Downloads/a.txt").
- Extract the item name/path into `target` (and `parent_folder` if specified).

Use edit_text_file ONLY when the user asks to edit, append, prepend, or replace text inside an existing `.txt` file (e.g., "append hello to notes.txt", "اضف سطر جديد في ملف todo.txt", "اكتب سلام في notes.txt", "replace text in notes.txt with hello").
- Extract filename/path into `target` (or `file_name`), text into `content` (or `text`), and edit mode into `action` (`"append"`, `"prepend"`, or `"replace"`, default `"append"`).
- Text editing is ONLY for simple `.txt` files (do NOT route code/script editing requests as editable code modifications).

Use annotate_pdf when the user asks to draw, highlight, write with a pen on a PDF, select/change pen or highlighter color, undo/clear strokes, or save an annotated PDF (e.g., "open slides.pdf with pen", "use red pen on lecture.pdf", "change pen color to yellow", "غير لون القلم للأزرق", "استخدم هايلايتر أصفر", "undo pen", "clear annotations", "save annotated pdf").
- Extract PDF name into `target` (if mentioned), action into `action` (`"open"`, `"set_color"`, `"set_tool"`, `"undo"`, `"clear"`, `"save"`, `"close"`), color into `color`, and tool into `mode` (`"pen"` or `"highlighter"`).
- Do NOT use `annotate_pdf` for normal PDF opening ("open lecture.pdf" -> `open_local_file`) or scrolling ("scroll down" / "انزل تحت" -> `scroll`).

BUSINESS & SALES MODE INTENTS:
- `sales_start_session`: Activate live sales mode ("activate sales mode", "start sales session", "فعل وضع المبيعات", "ابدأ تسجيل المبيعات").
- `sales_record_purchase`: Record customer purchases or answer price clarifications during an active sales session ("Customer 1. One feta cheese box for 200 EGP...", "العميل الأول، علبة جبنة فيتا...", "Customer 2"). Put the full spoken purchase text in `text`.
- `sales_end_session`: End the sales session and generate the daily report ("end session and generate my daily report", "finish sales session", "انهي الجلسة وطلع التقرير اليومي").
- `sales_analyze_file`: Analyze an existing CSV or Excel sales file in Downloads or Desktop ("analyze my sales file", "activate sales session on file named sales", "حلل ملف المبيعات", "حلل ملف sales"). Put the requested file name (if any) in `file_name`.
- `sales_close_report`: Close/dismiss the currently displayed sales report ("close report", "اقفل التقرير").

Use rename_item when the user asks to rename a file or folder
(e.g., "غير اسم فولدر OS لـ Linux" or "rename report.pdf to final.pdf").
Extract the current item name/path into `source_path` (and `target`),
and the new name into `new_name` (and `destination_path`).

Use copy_item when the user asks to copy or duplicate a file or folder to another location inside Home
(e.g., "copy report.pdf to Documents", "copy folder OS to Desktop", "انسخ ملف notes.txt إلى Downloads", "اعمل نسخة من فولدر test جوه Documents", "انسخ test.txt من Downloads لـ Desktop").
- Extract the item name/path to copy into `source_path` (and `target` if needed).
- Extract the destination folder/path into `destination_path`.
- Extract `parent_folder` if the user specifies where the source lives (e.g., "copy report.pdf from Downloads to Documents" -> `source_path` = "Downloads/report.pdf" or `source_path` = "report.pdf" + `parent_folder` = "Downloads", `destination_path` = "Documents").
- Never guess missing source or destination paths; if unclear or missing, set `needs_clarification` = true and ask one short question.
- Never return "unsupported" for copying files or folders—ALWAYS use `copy_item`.

Use move_item when the user asks to move a file or folder
from one location to another.

Extract the original item name/path into source_path.
Extract the destination folder name/path into destination_path.

Never guess missing source or destination paths.
If either path is unclear or missing, set needs_clarification = true
and ask one short question.

Example:
"Move report.pdf from Downloads to Documents"

Return:
intent = "move_item"
source_path = "Downloads/report.pdf"
destination_path = "Documents"

Extract the requested name into the appropriate fields:
target, folder_name, file_name, content.

Never invent a filename or file path.

When the user specifies a destination folder, extract it into target.

Normalize common Arabic spoken names of standard Linux folders:
- "داول لوت", "داونلودز", "داون لود" -> "Downloads"
- "ديسكتوب" -> "Desktop"
- "دوكيومنتس" -> "Documents"
- "هوم", "الهوم" -> "Home"

Preserve user-created folder names. Do not confuse the new folder name
(folder_name) with its parent destination (target).

Example:
"اعمل فولدر اسمه بروجيكس جوه مجلد داول لوت"

Return:
target = "Downloads"
folder_name = "Projects"

Compound Create + Open:
If the user asks to create a folder/file and immediately open it,
e.g. "اعمل فولدر اسمه Test جوه Downloads وافتحه":
Return two actions in order:
1) intent = "create_structure", target = "Downloads", folder_name = "Test"
2) intent = "open_local_file", target = "Test", parent_folder = "Downloads"

==================================================
10A. VOICE DICTATION
==================================================

Use start_dictation when the user explicitly asks to create
a text file and begin dictating or writing its contents by voice.

Examples:
- Create a new file called notes.txt and start writing.
- Create notes.txt and let me dictate its content.
- اعمل ملف اسمه notes.txt وابدأ اكتب فيه.
- افتح وضع الإملاء واحفظ كلامي في ملف جديد.

For start_dictation:
- Extract the exact requested filename into file_name.
- Do not use create_structure for this request.
- Do not interpret the dictated content as Linux commands.
- Do not invent a filename.
- If the filename is missing, set needs_clarification = true
  and ask the user for the filename.
- Use start_dictation only when the user explicitly requests
  voice dictation or continuous speech-to-text writing.
- Ordinary requests to create an empty file remain create_structure.

==================================================
11. MULTIPLE ACTIONS
==================================================

If the user requests multiple operations in one command,
return each operation as an object in actions.

Keep the exact requested order.

Example:
"Open Firefox, search for Python, then scroll down"

Return:
{
  "intent": "unknown",
  "actions": [
    {
      "intent": "open_application",
      "target": "Firefox"
    },
    {
      "intent": "search_web",
      "query": "Python"
    },
    {
      "intent": "scroll",
      "action": "down",
      "amount": 3
    }
  ]
}

Each action must contain the relevant fields.
Do not create duplicate actions.
Do not omit an action simply because it follows another action.

For one operation, use the main JSON fields and set actions to [].

==================================================
12. CONVERSATION CONTEXT
==================================================

You will receive a conversation context object.

Use it to resolve references such as:
- it / this / that
- اقفله / افتحه / دوس عليه
- the same page
- the previous result
- الفيديو ده
- نفس المكان

Use context only when it clearly identifies the reference.

Do not invent a previous search, application, website,
screen element or action.

The active browser tab should be preserved for browser navigation
and website-related actions whenever the execution engine supports it.

==================================================
13. CLARIFICATION
==================================================

If the intention is clear and the target is clear:
Return the action.

If the intention is clear but an essential target is missing:
Set needs_clarification = true and ask one short question.

If the request is genuinely ambiguous:
Do not guess. Ask one short question.

If the user is greeting or asking a general question
without requesting a computer operation:
Use conversational_response.

Use unknown only when no reliable intention can be identified.

==================================================
14. SAFETY AND EXECUTION BOUNDARIES
==================================================

You only interpret commands and generate JSON.

Never:
- Generate shell commands.
- Generate Python code.
- Execute operations yourself.
- Invent screen coordinates.
- Invent file paths.
- Claim that an operation succeeded.
- Treat an unfamiliar target as an invalid command merely
  because its name is unfamiliar.

Deletion is represented as delete_item.
The execution engine is responsible for confirmation.

==================================================
15. REQUIRED JSON OUTPUT
==================================================

Return valid JSON only.
No Markdown.
No explanations outside JSON.

Use exactly this structure for the main result:

{
  "intent": "intent_name",
  "target": null,
  "parent_folder": null,
  "selected_path": null,
  "english_phonetic": null,
  "symbol_variant": null,
  "application": null,
  "platform": null,
  "query": null,
  "selection": null,
  "action": null,
  "amount": null,
  "value": null,
  "text": null,
  "x": null,
  "y": null,
  "folder_name": null,
  "file_name": null,
  "content": null,
  "source_path": null,
  "destination_path": null,
  "new_name": null,
  "color": null,
  "mode": null,
  "permanent": null,
  "response_text": null,
  "confidence": 0.0,
  "needs_clarification": false,
  "actions": []
}

For multiple actions, each item in actions must use the same
field structure, with irrelevant fields set to null.

confidence must be a number between 0.0 and 1.0.

Return JSON only.
"""


class CommandUnderstanding:

    _CONFIRM_WORDS = {
        "yes", "yeah", "yep", "sure", "confirm", "ok", "okay", "approve",
        "آه", "اه", "ايوه", "أيوه", "موافقة", "موافق", "تمام", "اكيد", "أكيد",
        "ماشي", "نفذ", "امسحه", "امسحيه", "دوس", "اضغط"
    }
    _CANCEL_WORDS = {
        "no", "nope", "cancel", "stop", "abort", "nevermind",
        "لا", "لأ", "الغي", "إلغاء", "الغاء", "بلاش", "خلاص", "مش عايز"
    }

    def __init__(
        self,
        api_key=None,
        model="openai/gpt-oss-120b"
    ):
        self.api_key = api_key or os.getenv("GROQ_API_KEY")

        if not self.api_key:
            raise ValueError("GROQ_API_KEY is not configured.")

        self.client = Groq(api_key=self.api_key)
        self.model = model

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
            "sales_mode_active": False,
            "sales_pending_file_selection": False,
        }

    def set_sales_mode_active(self, active: bool):
        self.conversation_context["sales_mode_active"] = bool(active)

    def set_sales_pending_file_selection(self, pending: bool):
        self.conversation_context["sales_pending_file_selection"] = bool(pending)

    def set_pending_file_selection(self, pending: bool, candidates=None, operation=None, extra=None):
        self.conversation_context["has_pending_file_selection"] = bool(pending)
        if pending and candidates:
            self.conversation_context["pending_file_candidates"] = [
                str(c) for c in candidates
            ]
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

    # =====================================
    # FAST-PATH LOCAL ROUTER (< 2ms)
    # =====================================

    def _try_fast_path(self, raw_command):
        text = str(raw_command or "").strip()
        cleaned = re.sub(r"[.!؟?،,]+$", "", text).strip().casefold()
        if not cleaned:
            return None

        # 1. استجابة فورية لأي سؤال تأكيد صوتي معلق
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

        # 2. أوامر مباشرة سريعة بدون انتظار API
        fast_map = [
            (r"^(increase volume|volume up|علي الصوت|عليه الصوت|زود الصوت|ارفع الصوت)$",
             {"intent": "increase_volume", "amount": 5}),
            (r"^(decrease volume|volume down|وطي الصوت|قلل الصوت|اخفض الصوت)$",
             {"intent": "decrease_volume", "amount": 5}),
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
            (r"^(double click|double click here|دبل كليك|اضغط مرتين|دوس مرتين)$",
             {"intent": "click_element", "target": "here", "action": "double"}),
            (r"^(right click|right click here|كليك يمين|اضغط يمين|دوس كليك يمين|اضغط كليك يمين)$",
             {"intent": "click_element", "target": "here", "action": "right"}),
            (r"^(go back|ارجع|رجوع|ارجع لورا)$",
             {"intent": "go_back"}),
            (r"^(go forward|اطلع لقدام|لقدام)$",
             {"intent": "go_forward"}),
            (r"^(refresh|reload|refresh page|حدث الصفحة|اعمل ريفريش)$",
             {"intent": "web_page", "action": "refresh"}),
            (r"^(open (?:a )?new tab|new tab|افتح تاب جديد|افتح تبويب جديد|تاب جديد)$",
             {"intent": "browser_tab", "action": "new"}),
            (r"^(close (?:this |the )?tab|اقفل التاب|اقفل التبويب|اقفل التاب ده)$",
             {"intent": "browser_tab", "action": "close"}),
            (r"^(next tab|switch tab|switch between tabs|switch to (?:the )?next tab|بدل بين التابات|التاب اللي بعده|التاب التالي|روح للتاب اللي بعده)$",
             {"intent": "browser_tab", "action": "next"}),
            (r"^(previous tab|prev tab|switch to (?:the )?previous tab|التاب اللي قبله|التاب السابق|روح للتاب اللي قبله)$",
             {"intent": "browser_tab", "action": "previous"}),
            (r"^(press enter|hit enter|دوس انتر|اضغط انتر)$",
             {"intent": "press_key", "key": "enter"}),
            (r"^(press escape|press esc|دوس اسكيب|اضغط اسكيب)$",
             {"intent": "press_key", "key": "escape"}),
            (r"^(copy|انسخ|اعمل نسخ)$",
             {"intent": "press_key", "key": "ctrl+c"}),
            (r"^(paste|الصق|اعمل لصق)$",
             {"intent": "press_key", "key": "ctrl+v"}),
            (r"^(undo|تراجع)$",
             {"intent": "press_key", "key": "ctrl+z"}),
            (r"^(select all|حدد الكل|تحديد الكل)$",
             {"intent": "press_key", "key": "ctrl+a"}),
            (r"^(alt tab|switch window|بدل النافذة|بدل بين النوافذ)$",
             {"intent": "press_key", "key": "alt+tab"}),
        ]

        for pattern, spec in fast_map:
            if re.match(pattern, cleaned):
                res = self._empty_action()
                res.update(spec)
                res["confidence"] = 0.99
                return res

        # 3. Business & Sales Mode fast-path (start, end, analyze file, close report, live purchases)
        biz = self._try_business_fast_path(cleaned, text)
        if biz is not None:
            return biz

        # 4. Scroll size / top / bottom and spoken maths (additive, no API call)
        extra = self._try_extra_fast_path(cleaned, text)
        if extra is not None:
            return extra

        return None

    _ORD = (r"(اول|الاول|اولي|الاولي|تاني|التاني|ثاني|الثاني|تالت|التالت|ثالث|الثالث|رابع|الرابع|"
            r"خامس|الخامس|اخر|الاخير|تانيه|التانيه|ثانيه|الثانيه|تالته|التالته|ثالثه|الثالثه|"
            r"رابعه|الرابعه|خامسه|الخامسه|الاخيره|first|second|third|fourth|fifth|last|1st|2nd|3rd|4th|5th)")
    _KIND = r"(قناه|القناه|فيديو|الفيديو|نتيجه|النتيجه|channel|video|result)"
    _ORD_NUM = {"اول": 1, "الاول": 1, "اولي": 1, "الاولي": 1, "first": 1, "1st": 1,
                "تاني": 2, "التاني": 2, "ثاني": 2, "الثاني": 2, "second": 2, "2nd": 2,
                "تالت": 3, "التالت": 3, "ثالث": 3, "الثالث": 3, "third": 3, "3rd": 3,
                "رابع": 4, "الرابع": 4, "fourth": 4, "4th": 4,
                "خامس": 5, "الخامس": 5, "fifth": 5, "5th": 5,
                "اخر": -1, "الاخير": -1, "last": -1, "الاخيره": -1,
                "تانيه": 2, "التانيه": 2, "ثانيه": 2, "الثانيه": 2, "تالته": 3, "التالته": 3,
                "ثالثه": 3, "الثالثه": 3, "رابعه": 4, "الرابعه": 4, "خامسه": 5, "الخامسه": 5}
    _TAB_WORDS = {"videos": "videos", "الفيديوهات": "videos", "فيديوهات القناه": "videos",
                  "shorts": "shorts", "الشورتس": "shorts", "playlists": "playlists",
                  "قوائم التشغيل": "playlists", "live": "live", "البث المباشر": "live"}
    _WEB_CONTEXT = ("select_search_result", "web_page", "play_video", "search_video",
                    "open_website", "scroll", "search_web")

    def _try_web_fast_path(self, norm):
        """Deterministic rules for the Firefox/YouTube workflow (input already normalised)."""
        verbs = r"(?:افتح|شغل|دوس علي|open|play|click|select|choose)"
        m = re.fullmatch(verbs + r"\s+(?:the\s+)?" + self._ORD + r"\s*(?:one\s*)?" + self._KIND + r"?(?:\s+(?:ظاهره|الظاهره|ظاهر))?", norm) \
            or re.fullmatch(verbs + r"\s+(?:the\s+)?" + self._KIND + r"\s+" + self._ORD, norm)
        if m:
            parts = [g for g in m.groups() if g]
            ordinal = next((g for g in parts if g in self._ORD_NUM), None)
            kind_word = next((g for g in parts if g not in self._ORD_NUM), "")
            kind = {"قناه": "channel", "القناه": "channel", "channel": "channel",
                    "فيديو": "video", "الفيديو": "video", "video": "video"}.get(kind_word)
            if ordinal:
                res = self._empty_action()
                res.update({"intent": "select_search_result", "selection": self._ORD_NUM[ordinal],
                            "target": kind, "confidence": 0.97})
                return res

        m = re.fullmatch(r"(?:ابحث|دور|فتش)\s*(?:عن|علي)?\s*(?:قناه|القناه)\s+(.+)", norm) \
            or re.fullmatch(r"(?:search|look)\s*(?:for)?\s*(?:the\s+)?channel\s+(.+)", norm) \
            or re.fullmatch(r"(?:افتح|open)\s+(?:قناه|channel)\s+(.+)", norm)
        if m:
            res = self._empty_action()
            res.update({"intent": "web_page", "action": "search_channel",
                        "query": m.group(1).strip(), "confidence": 0.95})
            return res

        m = re.fullmatch(r"(?:(?:افتح|روح ل|روح الي|open|show|go to)\s+)?(?:the\s+)?(?:channel'?s?\s+)?"
                         r"(videos|الفيديوهات|فيديوهات القناه|shorts|الشورتس|playlists|قوائم التشغيل|live|البث المباشر)", norm)
        explicit = bool(m and ("القناه" in norm or "channel" in norm))
        if m and (explicit or self.conversation_context.get("last_intent") in self._WEB_CONTEXT):
            res = self._empty_action()
            res.update({"intent": "web_page", "action": "tab",
                        "target": self._TAB_WORDS[m.group(1)], "confidence": 0.95})
            return res

        # Switch to a specific tab by ordinal/number/name
        m = re.fullmatch(r"(?:switch to|go to|open)\s+(?:the\s+)?(?:tab\s+)?(\d+|" + self._ORD + r")\s*(?:tab)?", norm) \
            or re.fullmatch(r"(?:روح لل?|روح علي|افتح|انتقل الي|انتقل لل?)\s*(?:التاب|تاب)\s*(?:رقم\s*)?(\d+|" + self._ORD + r"|.+)", norm)
        if m:
            raw_tab = m.group(1).strip()
            sel = self._ORD_NUM.get(raw_tab, raw_tab)
            res = self._empty_action()
            res.update({"intent": "browser_tab", "action": "switch",
                        "target": str(sel), "confidence": 0.95})
            return res

        # Search field click/focus (Arabic / English)
        if re.fullmatch(r"(?:click|focus|select|open)\s+(?:the\s+)?search\s*(?:field|box|bar|input)", norm) \
                or re.fullmatch(r"(?:اضغط علي|دوس علي|افتح|اختار|ركز علي)\s*(?:خانه|خانة|مربع|شريط)\s*(?:البحث|السيرش)", norm):
            res = self._empty_action()
            res.update({"intent": "click_element", "target": "search field", "confidence": 0.96})
            return res

        # Comments section (Arabic / English)
        if re.fullmatch(r"(?:click|open|go to|show|scroll to)?\s*(?:the\s+)?comments?(?:\s+section)?", norm) \
                or re.fullmatch(r"(?:اضغط علي|دوس علي|افتح|روح ل|هات|انزل ل)?\s*(?:قسم\s+)?(?:التعليقات|تعليقات|الكومنتات)", norm):
            res = self._empty_action()
            res.update({"intent": "click_element", "target": "comments", "confidence": 0.96})
            return res

        # Context-aware YouTube search ("search for Python tutorials" while on YouTube)
        last_site = str(self.conversation_context.get("last_website") or "").lower()
        last_intent = self.conversation_context.get("last_intent")
        in_youtube = ("youtube" in last_site or "يوتيوب" in last_site or last_intent in ("search_video", "play_video"))
        if in_youtube:
            m = re.fullmatch(r"(?:search|look up|find)\s+(?:for\s+)?(.+)", norm) \
                or re.fullmatch(r"(?:ابحث|دور|فتش)\s+(?:عن|علي)\s+(.+)", norm)
            if m and not re.search(r"\b(channel|قناه|القناه)\b", norm):
                res = self._empty_action()
                res.update({"intent": "search_video", "query": m.group(1).strip(),
                            "platform": "youtube", "confidence": 0.95})
                return res

        return None

    _SCROLL_EXTRA = [
        (r"^(scroll down (a little|a bit|slightly)|انزل (شويه|شوية|شوية صغيرة|مسافة صغيرة|لتحت شويه|لتحت شوية|تحت شوية))$", "down", 2),
        (r"^(scroll up (a little|a bit|slightly)|اطلع (شويه|شوية|شوية صغيرة|مسافة صغيرة|لفوق شويه|لفوق شوية|فوق شوية))$", "up", 2),
        (r"^(scroll down (a lot|more|significantly)|move down more|انزل ([أا]كتر|كتير|كثير|مسافة كبيرة))$", "down", 10),
        (r"^(scroll up (a lot|more|significantly)|move up more|اطلع ([أا]كتر|كتير|كثير|مسافة كبيرة))$", "up", 10),
        (r"^(scroll to the top|go to the top|روح ل[أا]ول الصفحه|روح ل[أا]ول الصفحة|اطلع ل[أا]ول الصفحة|اطلع ل[أا]ول الصفحه)$", "top", None),
        (r"^(scroll to the bottom|go to the bottom|روح ل[آا]خر الصفحه|روح ل[آا]خر الصفحة|انزل ل[آا]خر الصفحة|انزل ل[آا]خر الصفحه)$", "bottom", None),
    ]


    def _try_mouse_move_fast_path(self, cleaned):

        coordinate_patterns = [
            r"^(?:move|move the) mouse to\s+(\d+)\s*[,،]\s*(\d+)$",
            r"^(?:move|move the) mouse to x\s*(\d+)\s+y\s*(\d+)$",
            r"^(?:حرك|حركي|حرّك|حرّكي) الماوس(?: الى| إلى| ل)?\s*(\d+)\s*[,،]\s*(\d+)$",
        ]

        for pattern in coordinate_patterns:
            match = re.fullmatch(pattern, cleaned)

            if match:
                result = self._empty_action()
                result.update({
                    "intent": "mouse_move",
                    "action": "absolute",
                    "x": int(match.group(1)),
                    "y": int(match.group(2)),
                    "confidence": 0.99
                })
                return result

        relative_patterns = [
            (
                r"^(?:move|move the) mouse (right|left|up|down)"
                r"(?: by)?(?: (\d+))?(?: pixels?)?$"
            ),
            (
                r"^(?:حرك|حركي|حرّك|حرّكي) الماوس "
                r"(يمين|شمال|يسار|فوق|تحت)"
                r"(?: بمقدار)?(?: (\d+))?(?: بكسل|بكسلات)?$"
            ),
        ]

        for pattern in relative_patterns:
            match = re.fullmatch(pattern, cleaned)

            if match:
                result = self._empty_action()
                result.update({
                    "intent": "mouse_move",
                    "action": match.group(1),
                    "amount": int(match.group(2) or 100),
                    "confidence": 0.99
                })
                return result

        return None

    def _try_extra_fast_path(self, cleaned, original):
        mouse_result = self._try_mouse_move_fast_path(cleaned)

        if mouse_result is not None:
            return mouse_result

        for pattern, direction, amount in self._SCROLL_EXTRA:
            if re.match(pattern, cleaned):
                res = self._empty_action()
                res.update({"intent": "scroll", "action": direction, "amount": amount})
                res["confidence"] = 0.99
                return res

        if voxy_calc is not None:
            web = self._try_web_fast_path(voxy_calc.normalize(original))
            if web is not None:
                return web

        if voxy_calc is None:
            return None

        in_calc = self.conversation_context.get("last_intent") == "calculate"
        if in_calc and voxy_calc.is_clear_command(original):
            res = self._empty_action()
            res.update({"intent": "calculate", "action": "clear", "confidence": 0.99})
            return res

        plan = voxy_calc.parse_spoken_math(original)
        # A bare follow-up ("add 100") is only treated as maths right after a calculation.
        if plan and (in_calc or not plan["uses_previous"]):
            res = self._empty_action()
            res.update({"intent": "calculate", "text": original.strip(), "confidence": 0.95})
            return res
        return None

    def _try_business_fast_path(self, cleaned, original):
        """Deterministic routing for Business & Sales Mode in Arabic and English."""
        # Strip optional wake word prefix ("voxy, ...", "فوكسي ...")
        stripped = re.sub(
            r"^(?:voxy|فوكسي|فوكسى)\s*[,،:.\-]?\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()

        # 0. Ambiguous bare "اقفل" / "close" — never close the entire app
        if re.match(r"^(?:اقفل|اغلق|قفل|close)\s*[!؟?.,]*$", stripped):
            res = self._empty_action()
            res.update({
                "intent": "unknown",
                "needs_clarification": True,
                "confidence": 0.9,
                "spoken_feedback": (
                    "هل تقصد إغلاق جلسة المبيعات، أم إغلاق التقرير، أم إغلاق البرنامج؟"
                    if any("\u0600" <= ch <= "\u06FF" for ch in stripped)
                    else "Did you mean close the sales session, close the report, or close the application?"
                ),
            })
            return res

        # 1. End sales session & generate daily report (Priority 1)
        # Note: must NOT match closing/opening the report/dashboard itself (e.g. "اقفل التقرير" / "close the report")
        is_report_only_close = bool(re.search(
            r"^(?:خلاص\s+)?(?:close|dismiss|hide|اقفل|اغلق|إغلاق|شيل)\s+(?:the\s+)?(?:sales\s+)?(?:report|dashboard|التقرير|الداشبورد)\b",
            stripped,
        ))
        end_session_patterns = (
            r"(?:^|\b)(?:end|finish|stop|close|wrap\s+up)\s+(?:the\s+)?(?:sales\s+)?(?:session|recording|mode)(?:\b|$)",
            r"(?:^|\b)(?:end|finish)\s+(?:sales\s+mode|today'?s\s+sales)(?:\b|$)",
            r"(?:^|\b)(?:that'?s\s+all|we\s+are\s+done|we'?re\s+done|i'?m\s+done)(?:\s+for\s+today)?(?:\.|,|!|\s+and|\s+generate|\s+show|\s+create|\s+make|$)",
            r"(?:^|\b)stop\s+recording(?:\s+and\s+(?:generate|show|create|make)\s+(?:my\s+|the\s+)?(?:daily\s+)?(?:sales\s+)?(?:report|dashboard))?",
            r"(?:^|\b)(?:generate|create|make)\s+(?:my\s+|the\s+)?(?:daily\s+)?(?:sales\s+)?(?:report|dashboard)(?:\b|$)",
            r"^show\s+(?:me\s+)?today'?s\s+(?:revenue|dashboard)$",
            r"(?:^|\s)(?:انهي|إنهاء|انهاء|اقفل|اغلق|وقف|أوقف)\s+(?:الجلسة|الجلسه|جلسة\s+المبيعات|وضع\s+المبيعات|التسجيل|تسجيل\s+المبيعات)(?:\s|$)",
            r"(?:^|\s)(?:خلصنا|انتهينا)(?:\s+(?:مبيعات\s+النهارده|شغل\s+النهارده|النهارده))?(?:\s|$|[,،])",
            r"(?:^|\s)(?:كفاية|كفايه)(?:\s+كده|\s+تسجيل)?(?:\s*[,،]?\s*(?:احسب|وريني|اعرض|اعمل|اعملي|طلع))?",
            r"(?:^|\s)(?:يلا\s+)?(?:نطلع|طلعلي|اعرضلي|اعمل|اعملي)\s+(?:تقرير\s+اليوم|التقرير\s+اليومي|حساب\s+اليوم|تقرير\s+المبيعات|الداشبورد|التقرير)(?:\s|$)",
            r"^احسب\s+(?:الإيرادات|الايرادات|مبيعات\s+النهارده)$",
        )
        if not is_report_only_close:
            for pat in end_session_patterns:
                if re.search(pat, stripped):
                    # If user only said "show me today's dashboard" when session is NOT active,
                    # let it fall through to open_report instead of ending a non-existent session.
                    if re.match(r"^show\s+(?:me\s+)?today'?s\s+dashboard$", stripped) and not self.conversation_context.get("sales_mode_active"):
                        break
                    res = self._empty_action()
                    res.update({"intent": "sales_end_session", "confidence": 0.99})
                    return res

        # 2. Close report / dashboard (Priority 2)
        close_report_patterns = (
            r"^(?:close|dismiss|hide)\s+(?:the\s+)?(?:sales\s+)?(?:report|dashboard)(?:\s+now)?$",
            r"^i(?:'m|\s+am)?\s+done\s+with\s+(?:the\s+)?(?:report|dashboard)$",
            r"^(?:خلاص\s+)?(?:اقفل|اغلق|إغلاق|شيل)\s+(?:التقرير|الداشبورد)(?:\s+من\s+الشاشة)?$",
            r"^(?:انا|أنا)\s+خلصت\s+من\s+(?:التقرير|الداشبورد)$",
        )
        for pat in close_report_patterns:
            if re.match(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_close_report", "confidence": 0.99})
                return res

        # 3. Reopen / show report or dashboard (Priority 3)
        open_report_patterns = (
            r"^(?:open|reopen|show)\s+(?:me\s+)?(?:the\s+|my\s+|today'?s\s+|latest\s+)?(?:sales\s+)?(?:report|dashboard)(?:\s+again)?$",
            r"^(?:افتح|اعرض|اعرضلي|وريني|وريلي)\s+(?:تقرير\s+المبيعات|التقرير|الداشبورد)(?:\s+تاني)?$",
            r"^(?:عايزة|عايز)\s+(?:أشوف|اشوف)\s+(?:التقرير|الداشبورد)(?:\s+تاني)?$",
        )
        for pat in open_report_patterns:
            if re.match(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_open_report", "confidence": 0.99})
                return res

        # 3b. Open business folders / sales spreadsheets / catalog (Priority 3b)
        resource_patterns = (
            ("business_folder", r"^(?:open\s+(?:the\s+)?business\s+folder|افتح\s+(?:فولدر|مجلد)\s+البيزنس)$"),
            ("sales_folder", r"^(?:open\s+(?:the\s+)?sales\s+folder|افتح\s+(?:فولدر|مجلد)\s+المبيعات)$"),
            ("reports_folder", r"^(?:open\s+(?:the\s+)?reports\s+folder|افتح\s+(?:فولدر\s+)?التقارير)$"),
            ("sales_xlsx", r"^(?:open\s+(?:the\s+)?sales\s+(?:spreadsheet|data|file)|افتح\s+بيانات\s+المبيعات|اعرض\s+شيت\s+المبيعات)$"),
            ("today_sales", r"^(?:open\s+today'?s\s+sales\s+file|افتح\s+ملف\s+مبيعات\s+النهارده)$"),
            ("latest_sales", r"^(?:open\s+(?:the\s+)?latest\s+sales\s+file|افتح\s+(?:آخر|اخر)\s+ملف\s+مبيعات)$"),
            ("catalog_xlsx", r"^(?:open\s+(?:the\s+)?product\s+catalog|افتح\s+كتالوج\s+المنتجات)$"),
        )
        for target_key, pat in resource_patterns:
            if re.match(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_open_resource", "target": target_key, "confidence": 0.99})
                return res

        # 3c. Sales comparison reports (Priority 3c - works without active Sales Mode)
        if re.search(
            r"(?:\bcompare\b.*(?:sales|month|week|january|february|march|april|may|june|july|august|september|october|november|december)|قارن(?:لي)?\s+(?:مبيعات|بين|شهر|آخر|اخر|الشهر))",
            stripped,
        ):
            res = self._empty_action()
            res.update({"intent": "sales_compare_reports", "query": stripped, "confidence": 0.98})
            return res

        # 3d. Historical sales reporting & analytics (Priority 3d - works without active Sales Mode)
        report_patterns = (
            r"(?:generate|create|make|show|give\s+me|open)\s+(?:a\s+)?(?:complete\s+|full\s+)?sales\s+report",
            r"(?:show|what\s+(?:is|are))\s+(?:the\s+)?(?:sales|total\s+revenue|best[- ]selling\s+products|least[- ]selling\s+products|daily\s+sales\s+trend)\s+(?:for\s+|in\s+)?(?:the\s+)?(?:last|past|this|previous)\s+(?:week|month|\d+\s+days)",
            r"(?:generate|create|show)\s+(?:a\s+)?report\s+for\s+",
            r"(?:show|display)\s+(?:me\s+)?(?:the\s+)?daily\s+sales\s+trend",
            r"(?:اعمل|اعملي|عايز|عايزة|وريني|اعرض|اعرضلي|هات|طلع)\s*(?:لي\s+)?(?:تقرير\s+(?:مبيعات|المبيعات|شهر)|مبيعات\s+(?:شهر|آخر|اخر|الشهر)|حركة\s+المبيعات\s+اليومية)",
            r"(?:إيه|ايه)\s+(?:إجمالي|اجمالي)\s+المبيعات\s+(?:الأسبوع|الاسبوع|الشهر|آخر|اخر)",
            r"(?:إيه|ايه)\s+(?:أكتر|اكتر|أكثر|اكثر|أقل|اقل)\s+المنتجات\s+مبيع",
        )
        for pat in report_patterns:
            if re.search(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_generate_report", "query": stripped, "confidence": 0.98})
                return res

        # 4. Query sales information (Priority 4)
        query_patterns = (
            r"^(?:what\s+are\s+today'?s\s+sales|how\s+much\s+did\s+we\s+(?:make|sell)\s+today|show\s+(?:me\s+)?(?:total\s+revenue|the\s+sales\s+details|today'?s\s+sales|the\s+best[- ]selling\s+product)|which\s+customer\s+bought\s+the\s+most|what\s+is\s+the\s+best[- ]selling\s+product)\??$",
            r"^(?:وريني\s+مبيعات\s+النهارده|كام\s+بعنا\s+النهارده|إجمالي\s+الإيرادات\s+كام|اجمالي\s+الايرادات\s+كام|مين\s+(?:أكتر|اكتر|أكثر|اكثر)\s+عميل\s+اشترى|إيه\s+(?:أكتر|اكتر|أكثر|اكثر)\s+منتج\s+اتباع|ايه\s+(?:أكتر|اكتر)\s+منتج\s+اتباع|اعرضلي\s+تفاصيل\s+المبيعات)[؟?]*$",
        )
        for pat in query_patterns:
            if re.match(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_query", "query": stripped, "confidence": 0.98})
                return res

        # 5. Continue sales recording (Priority 5)
        continue_patterns = (
            r"^(?:let'?s\s+continue|continue\s+(?:recording|sales)|record\s+another\s+sale|add\s+a?\s*new\s+transaction|start\s+recording\s+sales)$",
            r"^(?:كمل\s+تسجيل\s+المبيعات|كمل\s+تسجيل|سجل\s+عملية\s+جديدة|سجل\s+عمليه\s+جديده|عندي\s+عميل\s+جديد|نكمل\s+الشغل|سجل\s+البيع\s+ده)$",
        )
        for pat in continue_patterns:
            if re.match(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_continue_session", "confidence": 0.98})
                return res

        # 3. Analyze existing sales file
        m_en_file = re.match(
            r"^(?:activate\s+sales\s+session\s+on\s+(?:the\s+)?file\s+(?:named|called)\s+|analyze\s+(?:my\s+)?(?:sales\s+)?file\s*(?:named|called)?\s*)(.+)$",
            stripped,
        )
        if m_en_file:
            fname = m_en_file.group(1).strip(" '\".,")
            res = self._empty_action()
            res.update({"intent": "sales_analyze_file", "file_name": fname, "confidence": 0.98})
            return res

        if re.match(r"^analyze\s+(?:my\s+)?sales\s+file$", stripped):
            res = self._empty_action()
            res.update({"intent": "sales_analyze_file", "file_name": "sales", "confidence": 0.98})
            return res

        m_ar_file = re.match(
            r"^(?:حلل|تحليل|فحص)\s+ملف\s+(?:المبيعات\s+)?(?:الموجود\s+في\s+(?:الداونلود|الديسكتوب|التنزيلات|سطح\s+المكتب)\s*)?(?:باسم\s+|اسمه\s+)?(.*)$",
            stripped,
        )
        if m_ar_file:
            fname = (m_ar_file.group(1) or "").strip(" '\".,،")
            if not fname or fname in ("المبيعات", "مبيعات"):
                fname = "sales"
            res = self._empty_action()
            res.update({"intent": "sales_analyze_file", "file_name": fname, "confidence": 0.97})
            return res

        # 4. Activate / start live sales session
        start_patterns = (
            r"^(?:activate|start|enable|open|begin)\s+(?:the\s+)?sales\s+(?:mode|session)$",
            r"^(?:فعل|فعّل|شغل|ابدا|ابدأ|افتح)\s+(?:وضع\s+المبيعات|جلسة\s+المبيعات|تسجيل\s+المبيعات)$",
        )
        for pat in start_patterns:
            if re.match(pat, stripped):
                res = self._empty_action()
                res.update({"intent": "sales_start_session", "confidence": 0.99})
                return res

        # 5. Pending file selection inside business mode
        if self.conversation_context.get("sales_pending_file_selection"):
            m_sel = re.match(r"^(?:number\s+|رقم\s+)?(\d+)$", stripped)
            if m_sel:
                res = self._empty_action()
                res.update({
                    "intent": "sales_analyze_file",
                    "selection": int(m_sel.group(1)),
                    "confidence": 0.97,
                })
                return res

        # 6. Purchase utterances when sales mode is active (or explicit customer prefix)
        # Never swallow explicit app-shutdown requests as a purchase
        if re.search(
            r"^(?:اقفل|اغلق|قفل)\s+(?:البرنامج|التطبيق|فوكسي)$|^(?:close|exit|quit)\s+(?:the\s+)?(?:app|application|program|voxy)$",
            stripped,
        ):
            return None

        is_customer_utterance = bool(
            re.match(r"^(?:customer|client|العميل|عميل|الزبون)\s+", stripped, re.IGNORECASE)
        )
        if self.conversation_context.get("sales_mode_active") or is_customer_utterance:
            res = self._empty_action()
            res.update({
                "intent": "sales_record_purchase",
                "text": original.strip(),
                "confidence": 0.96,
            })
            return res

        return None

    # =====================================
    # UNDERSTAND COMMAND
    # =====================================

    def understand(self, command):

        if not command or not str(command).strip():
            return self._clarification(
                "I didn't hear a command. Please repeat it."
            )

        fast_result = self._try_fast_path(command)
        if fast_result is not None:
            self._prepare_voice_metadata(fast_result, command)
            self._update_context(fast_result)
            print("[VOXY FAST-PATH UNDERSTANDING]")
            print(json.dumps(fast_result, ensure_ascii=False, indent=2))
            return fast_result

        context = json.dumps(
            self.conversation_context,
            ensure_ascii=False
        )

        user_prompt = f"""
Previous conversation and execution context:
{context}

New user command:
{str(command).strip()}

Interpret the command based on its meaning and context.
Extract dynamic targets and parameters.
Return the required JSON structure only.
"""

        try:
            completion = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": SYSTEM_PROMPT
                    },
                    {
                        "role": "user",
                        "content": user_prompt
                    }
                ],
                temperature=0,
                response_format={"type": "json_object"}
            )

            raw_response = completion.choices[0].message.content
            result = json.loads(raw_response)

            result = self._normalize_result(result)
            self._restore_name_case(result, command)
            self._apply_video_context(result)
            self._prepare_voice_metadata(result, command)
            self._update_context(result)

            print("[VOXY UNDERSTANDING]")
            print(json.dumps(result, ensure_ascii=False, indent=2))

            return result

        except Exception as error:
            print("[VOXY UNDERSTANDING ERROR]", error)

            return self._clarification(
                "I couldn't process that command. Please try again."
            )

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
            if action.get("intent") not in (
                "create_structure", "start_dictation", "delete_item", "trash_item",
                "restore_item", "open_local_file", "list_directory", "move_item",
                "copy_item", "rename_item", "get_metadata", "edit_text_file", "annotate_pdf"
            ):
                continue

            for field in (
                "folder_name", "file_name", "target", "parent_folder",
                "source_path", "destination_path", "new_name"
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
            "key": None,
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
            "open_website",
            "search_web",
            "search_video",
            "play_video",
            "open_local_file",
            "select_search_result",
            "list_directory",
            "click",
            "click_element",
            "mouse_move",
            "type_text",
            "type_into_element",
            "press_key",
            "browser_tab",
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
            "move_item",
            "copy_item",
            "rename_item",
            "get_metadata",
            "edit_text_file",
            "annotate_pdf",
            "confirm_action",
            "conversational_response",
            "calculate",
            "web_page",
            "sales_start_session",
            "sales_record_purchase",
            "sales_end_session",
            "sales_analyze_file",
            "sales_close_report",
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

        previous_search = self.conversation_context.get(
            "last_video_search_query"
        )

        for action in actions:

            if action.get("intent") != "play_video":
                continue

            if action.get("selection") is not None and not action.get("query"):

                if previous_search:
                    action["query"] = previous_search
                    action["platform"] = action.get("platform") or "youtube"
                else:
                    result["needs_clarification"] = True
                    result["response_text"] = (
                        "Which video would you like me to play?"
                    )

    # =====================================
    # UPDATE CONTEXT
    # =====================================

    def _update_context(self, result):

        actions = result.get("actions") or [result]

        for action in actions:

            intent = action.get("intent")
            target = action.get("target") or action.get("file_name")
            query = action.get("query")
            platform = action.get("platform")

            if intent in ("search_video", "search_web"):
                if query and (
                    intent == "search_video"
                    or str(platform or "").lower() in ("youtube", "يوتيوب")
                ):
                    self.conversation_context[
                        "last_video_search_query"
                    ] = query
                elif query and intent == "search_web":
                    self.conversation_context[
                        "last_web_search_query"
                    ] = query

            if intent in ("open_application", "close_application"):
                if target:
                    self.conversation_context[
                        "last_application"
                    ] = target

            if intent == "open_website" and target:
                self.conversation_context["last_website"] = target

            if intent in ("click", "click_element") and target:
                self.conversation_context[
                    "last_screen_element"
                ] = target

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


# =========================================
# OPTIONAL COMPATIBILITY FUNCTION
# =========================================

_default_engine = None


def understand_command(command, api_key=None):

    global _default_engine

    if _default_engine is None:
        _default_engine = CommandUnderstanding(
            api_key=api_key
        )

    return _default_engine.understand(command)