"""Deterministic emergency detection (plan 4.5). No LLM, no database, no network:
`detect(text)` works when every provider is down (plan chapter 6, obstacle 20).

The list of emergencies is closed (KINDS below, from plan 4.5):
  gas               smell of gas                                        life-threatening
  fire              fire, smoke                                         life-threatening
  elevator_trapped  a person stuck in the elevator                      life-threatening
  injury            a person hurt or unconscious                        life-threatening
  electrical        short circuit, burning smell, building-wide power cut
  flood             flooding or a burst pipe in the common property
  sewage            sewage coming up
  door_stuck        entrance door or parking gate stuck open or locked
  hazard            immediate safety danger (broken glass, falling parts)

How it matches: the text is split into words (punctuation and vowel points removed,
final letters folded, long letter runs collapsed). A Hebrew word may carry one or two
prefix letters (ה, ו, ב, ל, מ, ש, כ), so "בגז", "שהאש" and "והצפה" match "גז", "אש", "הצפה",
while "גזבר", "ראש", "אשפה" and "מנורה שרופה" do not. Common misspellings are listed
explicitly; there is no fuzzy matching, on purpose ("שריטה" must not become "שריפה").
Basic Russian, Arabic and English terms are included.

When in doubt the answer is "emergency" (plan 4.5 step 1). The only things that cancel a
hit are an explicit negation right before the word ("אין שריפה") and, for the bare word
"גז", an everyday context such as "חשבון הגז".
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

GAS = "gas"
FIRE = "fire"
ELEVATOR_TRAPPED = "elevator_trapped"
INJURY = "injury"
ELECTRICAL = "electrical"
FLOOD = "flood"
SEWAGE = "sewage"
DOOR_STUCK = "door_stuck"
HAZARD = "hazard"
OTHER = "other"

# Order = priority when a message matches several kinds.
KINDS = (GAS, FIRE, ELEVATOR_TRAPPED, INJURY, ELECTRICAL, FLOOD, SEWAGE, HAZARD, DOOR_STUCK, OTHER)
LIFE_THREATENING = frozenset({GAS, FIRE, ELEVATOR_TRAPPED, INJURY})

# Suggested trade for package 5's on-call lookup (values of models.Trade); None = no single trade.
TRADE_OF = {GAS: None, FIRE: None, ELEVATOR_TRAPPED: "elevator", INJURY: None, ELECTRICAL: "electric",
            FLOOD: "plumbing", SEWAGE: "plumbing", DOOR_STUCK: "locksmith", HAZARD: None, OTHER: None}
# Ticket category (same vocabulary as the trades; "other" when there is no single trade).
CATEGORY_OF = {kind: (trade or "other") for kind, trade in TRADE_OF.items()}

KIND_HE = {GAS: "ריח גז", FIRE: "אש או עשן", ELEVATOR_TRAPPED: "אדם תקוע במעלית", INJURY: "פציעה או מצב רפואי",
           ELECTRICAL: "תקלת חשמל מסוכנת", FLOOD: "הצפה או פיצוץ צנרת", SEWAGE: "ביוב עולה",
           DOOR_STUCK: "דלת כניסה או שער תקועים", HAZARD: "סכנה בטיחותית", OTHER: "אירוע חירום"}


@dataclass
class EmergencyMatch:
    kind: str
    life_threatening: bool
    trade: str | None
    category: str
    matched: list[str] = field(default_factory=list)     # the terms that fired, for the audit log
    location: str | None = None


# ----------------------------------------------------------------------------
# Text normalisation
# ----------------------------------------------------------------------------
_PREFIX_LETTERS = "והבלמשכ"
_FINALS = str.maketrans("ךםןףץ", "כמנפצ")
_NIQQUD = re.compile(r"[֑-ׇ]")
_ARABIC_MARKS = re.compile(r"[ً-ْـ]")
_RUNS = re.compile(r"(.)\1{2,}")
_WORD = re.compile(r"[^\W_\d]+", re.UNICODE)
_NEGATORS = frozenset({"אינ", "לא", "בלי", "нет", "не", "no", "not"})


def _norm(text: str) -> str:
    text = _ARABIC_MARKS.sub("", _NIQQUD.sub("", text or "")).lower().translate(_FINALS)
    return _RUNS.sub(r"\1", text)


def words(text: str) -> list[str]:
    return _WORD.findall(_norm(text))


def _is_hebrew(word: str) -> bool:
    return bool(word) and "א" <= word[0] <= "ת"


def _forms(token: str) -> tuple[str, ...]:
    if not _is_hebrew(token):
        return (token,)
    forms = [token]
    for cut in (1, 2):
        if len(token) - cut >= 2 and all(ch in _PREFIX_LETTERS for ch in token[:cut]):
            forms.append(token[cut:])
    return tuple(forms)


class _Text:
    """A message prepared for matching."""

    def __init__(self, text: str) -> None:
        self.tokens = words(text)
        self.forms = [_forms(t) for t in self.tokens]

    def find(self, phrase: str, skip: frozenset[str] = frozenset()) -> int:
        """Index of the first occurrence of the phrase (consecutive words), or -1."""
        wanted = words(phrase)
        span = len(wanted)
        if not span:
            return -1
        for start in range(len(self.tokens) - span + 1):
            if self.tokens[start] in skip:
                continue
            if all(wanted[i] in self.forms[start + i] for i in range(span)):
                return start
        return -1

    def any(self, phrases, skip: frozenset[str] = frozenset()) -> str | None:
        for phrase in phrases:
            if self.find(phrase, skip) >= 0:
                return phrase
        return None

    def any_not_negated(self, phrases, skip: frozenset[str] = frozenset(), lookback: int = 1) -> str | None:
        for phrase in phrases:
            at = self.find(phrase, skip)
            if at < 0:
                continue
            if any(token in _NEGATORS for token in self.tokens[max(0, at - lookback):at]):
                continue
            return phrase
        return None


def _n(*items: str) -> frozenset[str]:
    return frozenset(_norm(i) for i in items)


# ----------------------------------------------------------------------------
# Term tables
# ----------------------------------------------------------------------------
_GAS_STRONG = ("ריח גז", "ריח של גז", "ריח חזק של גז", "דליפת גז", "דליפה של גז", "נזילת גז", "נזילה של גז", "מריח גז",
               "מריחה גז", "מריחים גז", "גז דולף", "דולף גז", "ריח גאז", "ריח של גאז", "מריח גאז", "מריחה גאז",
               "דליפת גאז", "запах газа", "пахнет газом", "утечка газа", "gas leak", "gas leaking", "smell gas",
               "smell of gas", "gas smell", "smells like gas", "رائحة غاز", "تسرب غاز", "تسريب غاز")
_GAS_BARE = ("גז", "גאז", "газ", "газом", "газа", "gas", "غاز", "الغاز")
_GAS_EVERYDAY = ("חשבון", "חשבונית", "מונה", "קריאת מונה", "תשלום", "מחיר", "תעריף", "חיבור", "התקנה", "התקנת", "ספק הגז",
                 "חברת הגז", "טכנאי", "בלון חדש", "להזמין", "הזמנת", "bill", "meter", "счет")
_GAS_SIGNAL = ("ריח", "מריח", "מריחה", "מריחים", "דליפה", "דליפת", "דולף", "דולפת", "נזילה", "נזילת", "leak", "smell",
               "запах", "пахнет", "утечка")

_FIRE = ("שריפה", "שרפה", "סריפה", "שריפא", "שרייפה", "שירפה", "דליקה", "אש", "להבות", "להבה", "בוער", "בוערת", "בוערים",
         "נשרף", "נשרפת", "עולה באש", "עלה באש", "עשן", "אשן", "пожар", "горит", "горим", "дым", "огонь", "задымление",
         "fire", "smoke", "burning", "flames", "حريق", "نار", "دخان", "الحريق")
_FIRE_SKIP = _n("מעשן", "מעשנת", "מעשנים", "מעשנות", "לעשן", "שמעשן", "שמעשנים", "fireplace")

_ELEVATOR = ("מעלית", "מעלת", "מאלית", "מעליית", "מעליות", "лифт", "лифте", "лифта", "elevator", "lift",
             "مصعد", "المصعد")
_STUCK = ("תקוע", "תקועה", "תקועים", "תקועות", "תקוא", "טקוע", "נתקע", "נתקעה", "נתקעו", "נתקעתי", "נתקענו", "ניתקע",
          "ניתקעתי", "כלוא", "כלואה", "כלואים", "לכוד", "לכודה", "לכודים", "נעול בפנים", "נעולה בפנים", "לא מצליח לצאת",
          "לא מצליחה לצאת", "לא יכול לצאת", "לא יכולה לצאת", "застрял", "застряла", "застряли", "застряло",
          "stuck", "trapped", "عالق", "عالقة", "محبوس")

_INJURY = ("נפצע", "נפצעה", "נפצעו", "פצוע", "פצועה", "פצועים", "מדמם", "מדממת", "דימום", "התעלף", "התעלפה", "לא נושם",
           "לא נושמת", "איבד הכרה", "איבדה הכרה", "מחוסר הכרה", "מחוסרת הכרה", "התקף לב", "נפל במדרגות", "נפלה במדרגות",
           "injured", "unconscious", "bleeding", "not breathing", "без сознания", "ранен", "ранена", "مصاب")

_ELECTRICAL = ("קצר חשמלי", "קצר בחשמל", "קצר בלוח", "יש קצר", "היה קצר", "עשה קצר", "נהיה קצר", "קצר בארון", "ניצוצות",
               "ניצוץ", "מוציא ניצוצות", "ריח שרוף", "ריח של שרוף", "ריח חרוך", "ריח של חרוך", "ריח של פלסטיק שרוף",
               "כבל חשוף", "כבל קרוע", "חוטים חשופים", "התחשמל", "התחשמלה", "התחשמלתי", "מחשמל", "מחשמלת",
               "short circuit", "sparks", "sparking", "electrocuted", "короткое замыкание", "искрит", "искры",
               "ماس كهربائي")
_POWER_CUT = ("אין חשמל", "הפסקת חשמל", "נפל החשמל", "בלי חשמל", "ללא חשמל", "החשמל נפל", "power outage", "no power",
              "нет света", "нет электричества")
_BUILDING_WIDE = ("בניין", "הבניין", "בכל", "כל", "כללית", "כללי", "כולו", "חדר המדרגות", "הקומות", "building",
                  "whole", "entire", "доме", "подъезде")

_FLOOD = ("הצפה", "הצפות", "הצפא", "אצפה", "הוצף", "הוצפה", "מוצף", "מוצפת", "מוצפים", "מציף", "מציפים", "שיטפון", "שטפון",
          "פיצוץ צינור", "פיצוץ בצינור", "פיצוץ צנרת", "פיצוץ בצנרת", "פיצוץ מים", "פיצוץ של צינור", "צינור התפוצץ",
          "התפוצץ צינור", "התפוצץ הצינור", "התפוצצה צנרת", "צנרת התפוצצה", "צינור מפוצץ", "מים פורצים", "מים זורמים",
          "זרם מים", "מים בכל מקום", "נחל של מים", "затопило", "затопление", "затапливает", "потоп", "прорвало",
          "flood", "flooding", "flooded", "burst pipe", "pipe burst", "فيضان", "طوفان")

_SEWAGE = ("ביוב", "הביוב", "ביובים", "שפכים", "канализация", "канализацию", "sewage", "sewer", "مجاري")
_SEWAGE_ACTIVE = ("עולה", "עלה", "עולים", "מציף", "גולש", "גלש", "גלישה", "גלישת", "פרץ", "פורץ", "נשפך", "יוצא", "עלייה",
                  "הצפה", "הצפת", "על גדותיו", "בחצר", "בלובי", "בחניון", "overflow", "overflowing", "backing",
                  "прорвало", "течет", "затопило")

_ENTRANCE = ("דלת הכניסה", "דלת כניסה", "דלת הבניין", "דלת ראשית", "הדלת הראשית", "דלת הלובי", "דלת הכניסה לבניין",
             "שער החניה", "שער חניה", "שער החניון", "שער חניון", "שער הכניסה", "שער הבניין", "שער החשמלי", "השער",
             "entrance door", "front door", "parking gate", "garage gate")
_DOOR_STUCK = ("תקוע", "תקועה", "נתקע", "נתקעה", "לא נפתח", "לא נפתחת", "לא נסגר", "לא נסגרת", "לא ננעל", "לא ננעלת",
               "נשאר פתוח", "נשארה פתוחה", "נשאר פתוחה", "פתוח לרווחה", "פתוחה לרווחה", "נעול ואי אפשר", "נעולה ואי אפשר",
               "אי אפשר להיכנס", "אי אפשר לצאת", "אי אפשר לפתוח", "אי אפשר לסגור", "פרוצה", "פרוץ", "stuck", "won't open",
               "won't close")

_HAZARD = ("זכוכית שבורה", "זכוכיות שבורות", "זכוכית מנופצת", "שברי זכוכית", "שבר זכוכית", "נפילת טיח", "טיח נופל",
           "נפל טיח", "נפלה אבן", "אבן נפלה", "אבנים נופלות", "חלק מהתקרה נפל", "התקרה נפלה", "התקרה קרסה", "תקרה קרסה",
           "קריסה", "קרס", "קרסה", "קורס", "קורסת", "מתמוטט", "מתמוטטת", "התמוטטות", "התמוטט קיר", "עמוד נפל", "עץ נפל",
           "בור פתוח", "סכנת חיים", "סכנה מיידית", "מסוכן מאוד", "סכנת נפילה", "פיצוץ", "התפוצץ", "broken glass",
           "collapsed", "collapse", "обрушение", "разбитое стекло")

_LOCATION = re.compile(
    r"((?:ב|מ|ליד |מול |על |)(?:ה)?(?:לובי|חדר ה?מדרגות|חדר ה?אשפה|חדר ה?עגלות|חניון|חניה|גג|מעלית|גינה|חצר|מחסן|מחסנים|"
    r"מרתף|כניסה(?: לבניין| הראשית)?|מקלט|ארון ה?חשמל|חדר ה?משאבות|שביל)(?: ב?קומה [\dא-ת]+)?|ב?קומה [\dא-ת\-]+)")


def extract_location(text: str) -> str | None:
    found = _LOCATION.search(text or "")
    return found.group(1).strip() if found else None


def _detect_kinds(t: _Text) -> dict[str, str]:
    hits: dict[str, str] = {}

    gas = t.any_not_negated(_GAS_STRONG)
    if not gas:
        bare = t.any_not_negated(_GAS_BARE, lookback=3)
        if bare and (t.any(_GAS_SIGNAL) or not t.any(_GAS_EVERYDAY)):
            gas = bare
    if gas:
        hits[GAS] = gas

    fire = t.any_not_negated(_FIRE, _FIRE_SKIP)
    if fire:
        hits[FIRE] = fire

    elevator = t.any(_ELEVATOR)
    stuck = t.any(_STUCK)
    if elevator and stuck:
        hits[ELEVATOR_TRAPPED] = f"{elevator} + {stuck}"

    injury = t.any_not_negated(_INJURY)
    if injury:
        hits[INJURY] = injury

    electrical = t.any_not_negated(_ELECTRICAL)
    if not electrical:
        power = t.any(_POWER_CUT)
        if power and t.any(_BUILDING_WIDE):
            electrical = power
    if electrical:
        hits[ELECTRICAL] = electrical

    flood = t.any_not_negated(_FLOOD)
    if flood:
        hits[FLOOD] = flood

    sewage = t.any(_SEWAGE)
    if sewage and t.any(_SEWAGE_ACTIVE):
        hits[SEWAGE] = sewage

    hazard = t.any_not_negated(_HAZARD)
    if hazard and FLOOD not in hits:
        hits[HAZARD] = hazard

    entrance = t.any(_ENTRANCE)
    door = t.any(_DOOR_STUCK)
    if entrance and door and ELEVATOR_TRAPPED not in hits:
        hits[DOOR_STUCK] = f"{entrance} + {door}"
    return hits


def detect(text: str | None) -> EmergencyMatch | None:
    """The emergency a message reports, or None. Pure function of the text."""
    if not text or not text.strip():
        return None
    hits = _detect_kinds(_Text(text))
    if not hits:
        return None
    kind = next(k for k in KINDS if k in hits)
    return EmergencyMatch(kind=kind, life_threatening=kind in LIFE_THREATENING, trade=TRADE_OF[kind],
                          category=CATEGORY_OF[kind], matched=[f"{k}: {v}" for k, v in hits.items()],
                          location=extract_location(text))


def from_kind(kind: str, text: str = "") -> EmergencyMatch:
    """An EmergencyMatch for a kind chosen by the model (tool report_emergency). An unknown
    kind becomes OTHER; the keyword result wins when it is life-threatening and the model's
    choice is not, so the model can never talk an emergency down."""
    found = detect(text)
    if kind not in KINDS:
        kind = OTHER
    if found is not None and (found.life_threatening and kind not in LIFE_THREATENING or kind == OTHER):
        return found
    return EmergencyMatch(kind=kind, life_threatening=kind in LIFE_THREATENING, trade=TRADE_OF[kind],
                          category=CATEGORY_OF[kind], matched=[f"model: {kind}"] + (found.matched if found else []),
                          location=extract_location(text))


def detect_language(text: str | None) -> str:
    """'he', 'ru', 'ar' or 'en', by the script most of the letters are written in."""
    counts = {"he": 0, "ru": 0, "ar": 0, "en": 0}
    for ch in text or "":
        if "א" <= ch <= "ת":
            counts["he"] += 1
        elif "Ѐ" <= ch <= "ӿ":
            counts["ru"] += 1
        elif "؀" <= ch <= "ۿ":
            counts["ar"] += 1
        elif "a" <= ch.lower() <= "z":
            counts["en"] += 1
    best = max(counts, key=lambda k: counts[k])
    return best if counts[best] > 0 else "he"


PreparedText = _Text      # public name, used by app.agent.guardrails
