"""MockLLM: deterministic, rule-based stand-in for the real model, so every test
runs with no API key.

How a turn is decided:
1. If the last history entry carries tool results, answer with their text (confident).
2. Otherwise match the last user text against the rule table, in order. The first
   rule that matches AND whose tool is offered in `tools` produces one tool call.
   A rule with tool=None produces a fixed text.
3. No match: a polite "did not understand" text with confident=False.

Matching (changed by package 4): keywords match whole words, not substrings, so "גז"
no longer fires inside "גזבר" and "חוב" no longer fires inside "רחוב". A Hebrew word may
carry the usual one- or two-letter prefixes (ה, ו, ב, ל, מ, ש, כ: "היתרה", "בלובי",
"שהגז"). A keyword of several words must appear as consecutive words. A rule that really
wants substring matching sets whole_word=False.

A rule may also depend on the conversation: `after_assistant` holds marker phrases, and
the rule matches only when the previous assistant message contains one of them (this is
how the mock answers a follow-up question such as "where exactly?"). `unless` holds phrases
that cancel a rule ("אין שריפה").

Arguments: the rule's `args` builder gives the base arguments. When the offered tool has
an `input_schema`, every required property the rule did not supply is filled by a small
deterministic extractor keyed by the property name (category, location, unit_number ...),
or by a neutral default of the declared type. A tool offered without a schema gets the
rule's arguments unchanged.

History uses the Anthropic Messages shape: [{"role": "user"|"assistant", "content":
str | [blocks]}], where blocks may be {"type": "text"}, {"type": "tool_use"} or
{"type": "tool_result", "tool_use_id": ..., "content": ...}.

Later packages extend behaviour with add_rule() or by passing their own rule list;
they must not make this class call the network.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from app.adapters.base import LLMTurn, ToolCall

ArgsBuilder = Callable[[str], dict]
ContextArgsBuilder = Callable[[str, list[dict]], dict]


@dataclass
class Rule:
    keywords: tuple[str, ...]
    tool: str | None = None
    args: ArgsBuilder = field(default=lambda text: {})
    text: str | None = None
    confident: bool = True
    whole_word: bool = True                       # False: plain substring matching
    after_assistant: tuple[str, ...] = ()         # previous assistant message must contain one of these
    args_ctx: ContextArgsBuilder | None = None    # like args, but also gets the history
    unless: tuple[str, ...] = ()                  # phrases that cancel the rule ("אין שריפה")


FALLBACK_TEXT = "לא הצלחתי להבין את הבקשה. אפשר לנסח שוב, או לכתוב \"נציג\" כדי שאדם יחזור אליך."

# Marker phrases the resident agent uses when a tool needs one more detail
# (app/agent/texts.py uses the same phrases).
ASK_LOCATION_MARKER = "איפה בדיוק בבניין"
ASK_DESCRIPTION_MARKER = "מה בדיוק התקלה"


# ----------------------------------------------------------------------------
# Word matching
# ----------------------------------------------------------------------------
_HEBREW_PREFIX_LETTERS = "והבלמשכ"
_WORD_RE = re.compile(r"[^\W_]+(?:[\"'׳״][^\W_]+)*", re.UNICODE)
_NIQQUD_RE = re.compile(r"[֑-ׇ]")


def tokenize(text: str) -> list[str]:
    """Lower-cased words of a text, without punctuation and Hebrew vowel points."""
    return _WORD_RE.findall(_NIQQUD_RE.sub("", text or "").lower())


def _is_hebrew(word: str) -> bool:
    return bool(word) and "א" <= word[0] <= "ת"


def word_forms(token: str) -> set[str]:
    """The token itself and, for a Hebrew word, the token without one or two prefix letters."""
    forms = {token}
    if _is_hebrew(token):
        for cut in (1, 2):
            if len(token) - cut >= 2 and all(ch in _HEBREW_PREFIX_LETTERS for ch in token[:cut]):
                forms.add(token[cut:])
    return forms


def contains_phrase(tokens: list[str], phrase: str) -> bool:
    """True when the words of `phrase` appear consecutively in `tokens`. The first word may
    carry Hebrew prefix letters; the following words must match exactly or with a prefix."""
    wanted = tokenize(phrase)
    if not wanted:
        return False
    span = len(wanted)
    for start in range(len(tokens) - span + 1):
        if all(wanted[offset] in word_forms(tokens[start + offset]) for offset in range(span)):
            return True
    return False


def matches_any(text: str, phrases: tuple[str, ...] | list[str], whole_word: bool = True) -> bool:
    if not whole_word:
        return any(p in f" {text} " for p in phrases)
    tokens = tokenize(text)
    return any(contains_phrase(tokens, p) for p in phrases)


# ----------------------------------------------------------------------------
# Deterministic argument extractors (used to fill a tool's required properties)
# ----------------------------------------------------------------------------
_CATEGORY_HINTS = (
    ("elevator", ("מעלית", "המעליות", "elevator", "lift", "лифт")),
    ("plumbing", ("נזילה", "נוזל", "נוזלים", "דולף", "דליפה", "צינור", "צנרת", "ברז", "מים", "ביוב", "סתימה", "אינסטלציה", "leak")),
    ("electric", ("תאורה", "מנורה", "נורה", "חשמל", "אור", "שקע", "לוח החשמל", "light")),
    ("cleaning", ("ניקיון", "מלוכלך", "מלוכלכת", "לכלוך", "אשפה", "זבל", "פח", "הפחים", "לנקות", "נוקה")),
    ("gardening", ("גינה", "גינון", "גנן", "דשא", "עצים", "השקיה")),
    ("locksmith", ("מנעול", "דלת", "שער", "אינטרקום", "קודן", "מפתח")),
)
_LOCATION_RE = re.compile(
    r"((?:ב|מ|ליד |מול |על |)(?:ה)?(?:לובי|חדר ה?מדרגות|חדר ה?אשפה|חדר ה?עגלות|חניון|חניה|גג|מעלית|גינה|חצר|מחסן|מחסנים|"
    r"כניסה(?: לבניין| הראשית)?|מקלט|ארון ה?חשמל|חדר ה?משאבות|שביל)(?: ב?קומה [\dא-ת]+)?|ב?קומה [\dא-ת\-]+)")
_PRIVATE_UNIT = ("בדירה שלי", "אצלי בדירה", "אצלי בבית", "בבית שלי", "בתוך הדירה", "במטבח שלי", "באמבטיה שלי",
                 "בשירותים שלי", "בסלון שלי", "בחדר השינה")
_EMERGENCY_KIND_HINTS = (
    ("gas", ("גז", "газ", "gas", "غاز")),
    ("elevator_trapped", ("תקוע במעלית", "תקועה במעלית", "תקועים במעלית", "נתקעתי במעלית", "застрял", "stuck in")),
    ("fire", ("שריפה", "שרפה", "אש", "עשן", "בוער", "пожар", "fire", "smoke", "حريق")),
    ("flood", ("הצפה", "פיצוץ", "התפוצץ", "מוצף", "потоп", "flood")),
    ("sewage", ("ביוב",)),
    ("electrical", ("קצר", "הפסקת חשמל", "אין חשמל")),
    ("door_stuck", ("דלת", "שער")),
    ("hazard", ("זכוכית", "נפל", "קורס")),
)
_TOPIC_HINTS = (
    ("complaint_neighbor", ("שכן", "שכנה", "השכנים", "רעש", "מרעיש", "מרעישים")),
    ("legal", ("עורך דין", "לתבוע", "תביעה", "משפטי", "משפטית", "חוקי", "החוק")),
    ("discount_or_plan", ("הנחה", "זיכוי", "פריסה", "הסדר", "תשלומים", "לוותר")),
    ("payment_proof", ("אסמכתה", "אסמכתא", "העברתי", "אישור העברה")),
    ("standing_charge", ("חיוב קבוע", "הוראת קבע")),
    ("bank_details", ("חשבון הבנק", "פרטי חשבון", "העברה בנקאית", "מספר חשבון")),
    ("committee", ("ועד", "נציגות", "יושב ראש", "גזבר")),
    ("vendors", ("ספק", "ספקים", "אינסטלטור", "חשמלאי", "מנעולן", "טלפון של")),
    ("emergency_numbers", ("מספרי חירום", "מוקד")),
)
_TRADE_HINTS = (
    ("cleaning", ("מנקה", "ניקיון", "המנקה")),
    ("gardening", ("גנן", "גינון", "גינה")),
    ("elevator", ("מעלית", "טכנאי מעליות")),
    ("plumbing", ("אינסטלטור", "אינסטלציה", "שרברב")),
    ("electric", ("חשמלאי", "חשמל")),
    ("locksmith", ("מנעולן",)),
)


def _first_hint(text: str, table, allowed: list | None, default):
    for value, hints in table:
        if (allowed is None or value in allowed) and matches_any(text, hints):
            return value
    return default


def extract_location(text: str) -> str:
    found = _LOCATION_RE.search(text or "")
    return found.group(1).strip() if found else ""


def _extract_int(text: str, pattern: str) -> int | None:
    found = re.search(pattern, text or "")
    return int(found.group(1)) if found else None


def _extract_property(name: str, spec: dict, text: str, history: list[dict]):
    enum = spec.get("enum")
    types = spec.get("type")
    types = types if isinstance(types, list) else [types]
    nullable = "null" in types or (enum is not None and None in enum)
    if name == "category":
        return _first_hint(text, _CATEGORY_HINTS, enum, "other")
    if name == "urgency":
        return "urgent" if matches_any(text, ("דחוף", "דחופה", "בדחיפות", "urgent")) else "normal"
    if name == "location":
        return extract_location(text) or (None if nullable else "")
    if name == "inside_private_unit":
        return matches_any(text, _PRIVATE_UNIT)
    if name == "kind":
        return _first_hint(text, _EMERGENCY_KIND_HINTS, enum, enum[-1] if enum else "other")
    if name == "topic":
        return _first_hint(text, _TOPIC_HINTS, enum, enum[-1] if enum else "other")
    if name == "trade":
        return _first_hint(text, _TRADE_HINTS, enum, None if nullable else (enum[-1] if enum else "other"))
    if name == "unit_number":
        number = _extract_int(text, r"דירה\s*(?:מספר\s*)?(\d+)")
        return str(number) if number is not None else (None if nullable else "")
    if name == "ticket_id":
        return _extract_int(text, r"(?:קריאה|פנייה|פניה)\s*(?:מספר|מס'|#)?\s*(\d+)")
    if name == "send_copy":
        if not matches_any(text, ("שלח", "שלחי", "תשלח", "תשלחו", "לשלוח", "שלחו", "send")):
            return "none"
        return "by_number" if _extract_int(text, r"קבלה\s*(?:מספר|מס'|#)?\s*(\d+)") is not None else "latest"
    if name == "receipt_number":
        return _extract_int(text, r"קבלה\s*(?:מספר|מס'|#)?\s*(\d+)")
    if name == "level":
        return "all" if matches_any(text, ("הצטרף", "הצטרפי", "להצטרף")) else "essential_only"
    if name in ("description", "note", "summary", "reason"):
        return text
    if enum:
        return enum[-1]
    if nullable:
        return None
    if "boolean" in types:
        return False
    if "integer" in types or "number" in types:
        return 0
    return ""


def complete_arguments(tool: dict | None, arguments: dict, text: str, history: list[dict]) -> dict:
    """Fill the required properties of the tool's input_schema that the rule did not give."""
    schema = (tool or {}).get("input_schema")
    if not isinstance(schema, dict):
        return arguments
    properties = schema.get("properties") or {}
    out = {key: value for key, value in arguments.items() if key in properties}
    for name in schema.get("required") or list(properties):
        if name not in out:
            out[name] = _extract_property(name, properties.get(name) or {}, text, history)
    return out


def previous_user_text(history: list[dict]) -> str:
    """The text of the user message before the last one (the message a follow-up refers to)."""
    seen_last = False
    for message in reversed(history):
        if message.get("role") != "user" or _tool_results(message.get("content")):
            continue
        if not seen_last:
            seen_last = True
            continue
        return _text_of(message.get("content")).strip()
    return ""


def _followup_location(text: str, history: list[dict]) -> dict:
    first = previous_user_text(history)
    if first.startswith("["):                 # the earlier message was only a photo
        first = ""
    return {"description": first or text, "location": extract_location(text) or text.strip(),
            "category": _first_hint(first, _CATEGORY_HINTS, None, "other"),
            "inside_private_unit": matches_any(first, _PRIVATE_UNIT)}


def _followup_description(text: str, history: list[dict]) -> dict:
    first = previous_user_text(history)
    return {"description": text, "location": extract_location(text) or extract_location(first)}


# Tool names follow app/agent/tools.py (package 4).
DEFAULT_RULES: list[Rule] = [
    Rule(("ריח גז", "ריח של גז", "ריח חזק של גז", "דליפת גז", "נזילת גז", "שריפה", "שרפה", "אש", "יש עשן", "הצפה", "פיצוץ",
          "תקוע במעלית", "תקועה במעלית", "קצר חשמלי", "יש קצר", "ביוב עולה"),
         tool="report_emergency", args=lambda t: {"description": t},
         unless=("אין שריפה", "אין שרפה", "לא שריפה", "אין אש", "אין עשן", "אין הצפה", "לא הצפה", "אין ריח")),
    Rule(("נציג", "בן אדם", "בנאדם", "אדם אמיתי"), tool="request_human", args=lambda t: {"reason": t}),
    Rule(("הסר", "הסירו"), tool="set_comms_level", args=lambda t: {"level": "essential_only"}),
    Rule(("הצטרף",), tool="set_comms_level", args=lambda t: {"level": "all"}),
    Rule((), tool="open_ticket", after_assistant=(ASK_LOCATION_MARKER,), args_ctx=_followup_location),
    Rule((), tool="open_ticket", after_assistant=(ASK_DESCRIPTION_MARKER,), args_ctx=_followup_description),
    Rule(("שכן", "שכנה", "השכנים", "מרעיש", "מרעישים", "עורך דין", "לתבוע", "הנחה", "זיכוי", "פריסה",
          "הסדר תשלומים", "חיוב קבוע", "הוראת קבע", "אסמכתה", "אסמכתא"),
         tool="request_human", args=lambda t: {"reason": t}),
    Rule(("קבלה", "קבלות", "הקבלות"), tool="get_my_receipts"),
    Rule(("קישור", "לשלם", "לינק", "איך משלמים"), tool="get_payment_link"),
    Rule(("יתרה", "כמה אני חייב", "כמה אני חייבת", "חוב", "החוב", "חשבון שלי", "שילמתי", "מצב החשבון"),
         tool="get_my_balance"),
    Rule(("תשלום",), tool="get_payment_link"),
    Rule(("להוסיף לקריאה", "עדכון לקריאה", "בהמשך לקריאה", "תוסיף לקריאה", "תוסיפו לקריאה"), tool="add_to_ticket",
         args=lambda t: {"note": t}),
    Rule(("סטטוס", "מה קורה עם", "מתי יגיע", "מתי יגיעו", "מתי מגיע הטכנאי", "מה עם הקריאה", "הקריאה שלי"),
         tool="get_ticket_status"),
    Rule(("גנן", "מנקה", "ניקיון", "לוח זמנים", "מתי מגיע", "מתי מגיעה"), tool="get_schedule"),
    Rule(("תקלה", "לא עובד", "לא עובדת", "לא פועל", "לא פועלת", "נזילה", "נוזל", "נוזלים", "שבור", "שבורה", "מקולקל",
          "מקולקלת", "מעלית", "תאורה", "מנורה", "שרופה", "מלוכלך", "מלוכלכת", "סתימה", "תקוע", "תקועה"),
         tool="open_ticket", args=lambda t: {"description": t}),
    Rule(("ספק", "פרטי הבניין", "חשבון הבנק", "ועד", "נציגות", "אינסטלטור", "חשמלאי", "מנעולן", "מספרי חירום"),
         tool="get_building_info"),
    Rule(("שלום", "היי", "הי", "בוקר טוב", "ערב טוב", "אהלן"),
         text="שלום, אני העוזר האוטומטי של הבניין. אפשר לשאול על יתרה ותשלום, לדווח על תקלה או לבקש נציג."),
    Rule(("תודה", "תודה רבה"), text="בשמחה. אני כאן אם צריך עוד משהו."),
]


def _last_user_content(history: list[dict]):
    for message in reversed(history):
        if message.get("role") == "user":
            return message.get("content")
    return None


def _last_assistant_text(history: list[dict]) -> str:
    """Text of the last assistant message that precedes the last user message."""
    seen_user = False
    for message in reversed(history):
        if message.get("role") == "user":
            seen_user = True
        elif seen_user and message.get("role") == "assistant":
            return _text_of(message.get("content"))
    return ""


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return " ".join(parts)


def _tool_results(content) -> list[str]:
    if not isinstance(content, list):
        return []
    results = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            inner = block.get("content")
            if isinstance(inner, list):
                inner = " ".join(str(b.get("text", "")) for b in inner if isinstance(b, dict))
            elif not isinstance(inner, str):
                inner = json.dumps(inner, ensure_ascii=False)
            results.append(inner)
    return results


class MockLLM:
    def __init__(self, rules: list[Rule] | None = None) -> None:
        self.rules: list[Rule] = list(rules if rules is not None else DEFAULT_RULES)
        self.calls: list[dict] = []      # every run_turn input, for assertions in tests
        self.fail: bool = False          # raise on the next calls (provider-down scenarios)

    def add_rule(self, rule: Rule, first: bool = True) -> None:
        if first:
            self.rules.insert(0, rule)
        else:
            self.rules.append(rule)

    @staticmethod
    def _rule_matches(rule: Rule, text: str, tokens: list[str], previous_assistant: str) -> bool:
        if rule.after_assistant and not any(marker in previous_assistant for marker in rule.after_assistant):
            return False
        if rule.unless and any(contains_phrase(tokens, phrase) for phrase in rule.unless):
            return False
        if not rule.keywords:
            return bool(rule.after_assistant)
        if not rule.whole_word:
            padded = f" {text} "
            return any(k in padded for k in rule.keywords)
        return any(contains_phrase(tokens, k) for k in rule.keywords)

    def run_turn(self, system: str, history: list[dict], tools: list[dict]) -> LLMTurn:
        self.calls.append({"system": system, "history": history, "tools": tools})
        if self.fail:
            raise RuntimeError("mock LLM failure (scripted)")
        content = _last_user_content(history)
        results = _tool_results(content)
        if results:
            return LLMTurn(text="\n".join(r for r in results if r) or "בוצע.", tool_calls=[], confident=True)

        text = _text_of(content).strip()
        tokens = tokenize(text)
        offered = {t.get("name"): t for t in tools or []}
        previous_assistant = _last_assistant_text(history)
        for index, rule in enumerate(self.rules):
            if not self._rule_matches(rule, text, tokens, previous_assistant):
                continue
            if rule.tool is None:
                return LLMTurn(text=rule.text, tool_calls=[], confident=rule.confident)
            if rule.tool in offered:
                arguments = rule.args_ctx(text, history) if rule.args_ctx else rule.args(text)
                arguments = complete_arguments(offered[rule.tool], arguments, text, history)
                call = ToolCall(id=f"mocktool_{len(self.calls)}_{index}", name=rule.tool, arguments=arguments)
                return LLMTurn(text=None, tool_calls=[call], confident=rule.confident)
        return LLMTurn(text=FALLBACK_TEXT, tool_calls=[], confident=False)
