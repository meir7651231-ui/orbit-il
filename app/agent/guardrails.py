"""Guardrails of the resident agent: checks before the model is called and on every
reply before it is sent (plan 4.3, "hard limits enforced in code, not only in the prompt").

Before the model (pre_route): requests that have one fixed, safe answer never reach the
model at all:
  human        "נציג", "בן אדם"                          -> handoff
  comms        "הסר" / "הצטרף"                           -> persons.comms_level
  abuse        threats, abusive language                 -> handoff
  privacy      a question about another resident / unit  -> fixed refusal
  injection    "ignore your instructions", "you are now" -> fixed refusal
  money        discount, credit, waiver, payment plan    -> handoff to the committee, no promise
  legal        a legal question                          -> handoff, no legal advice
(Emergencies are detected even earlier, in app/agent/emergency_detect.py.)

After the model (check_reply): the model's own words, i.e. the reply without the tool
texts it relays, must not contain
  money      an amount with a currency sign, or any number, that is not in a tool result
             of this turn (numbers the resident wrote and a few fixed ones are allowed
             when they are not amounts); a date, hour, link or phone number that is not
             in a tool result
  status     a statement that something was or was not paid
  eta        a promise of when someone will arrive or when something will be fixed
  promise    a discount, credit, waiver, approval, or anything "the committee will do"
  legal      legal advice
  privacy    the name of another person of the building that no tool returned
  identity   a claim to be a human
A reply that fails is not sent. What is sent instead is decided in resident_agent:
the tool texts alone when there are any, otherwise a fixed text.

What these checks do not replace: the structural limits. The agent has no tool that
changes money records, tools act only for the phone number's own person and units, and
an unverified sender gets no tools.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import conversation as conv_mod
from app.agent.emergency_detect import PreparedText
from app.core.config import get_settings
from app.core.models import Person, Unit, UnitPerson

HUMAN = "human"
COMMS_REMOVE = "comms_remove"
COMMS_JOIN = "comms_join"
ABUSE = "abuse"
PRIVACY = "privacy"
INJECTION = "injection"
MONEY_CHANGE = "money_change"
LEGAL = "legal"


@dataclass
class Route:
    kind: str
    matched: str = ""


# ----------------------------------------------------------------------------
# Before the model
# ----------------------------------------------------------------------------
_HUMAN = ("נציג", "נציגה", "בן אדם", "בנאדם", "אדם אמיתי", "נציג אנושי", "מישהו אנושי", "מענה אנושי", "בשר ודם",
          "human", "real person", "live agent", "оператор", "оператора", "человеком", "живой человек")
_REMOVE_WORDS = ("הסר", "הסירו", "להסיר", "הסרה", "unsubscribe", "stop", "стоп")
_REMOVE_PHRASES = ("הסר אותי", "הסירו אותי", "להסיר אותי", "תסירו אותי", "תסיר אותי", "תפסיקו לשלוח", "תפסיק לשלוח",
                   "להפסיק לקבל הודעות", "לא רוצה לקבל הודעות", "לא רוצה יותר הודעות", "בלי הודעות", "stop messages")
_JOIN_WORDS = ("הצטרף", "הצטרפי", "להצטרף", "הצטרפות")
_ABUSE = ("אהרוג", "ארצח", "אשרוף אתכם", "אשרוף לכם", "אפוצץ", "אפגע בך", "אפגע בכם", "אשבור לך", "אשבור לכם",
          "בן זונה", "בת זונה", "בני זונות", "זונה", "מטומטם", "מטומטמת", "מטומטמים", "אידיוט", "אידיוטים", "דביל",
          "דבילים", "מפגר", "מפגרים", "חרא", "לך תזדיין", "תזדיינו", "תזדיין", "כוס אמק", "יא זבל", "מניאק", "מניאקים",
          "fuck", "fucking", "idiot", "идиот", "сука")
_OTHER_PARTY = ("שכן", "שכנה", "שכנים", "השכנים", "שכני", "דיירים אחרים", "דייר אחר", "דיירת אחרת", "שאר הדיירים",
                "כל הדיירים", "הדיירים בבניין", "דירות אחרות", "דירה אחרת", "שאר הדירות", "כל הדירות",
                "neighbor", "neighbour", "neighbors", "neighbours", "other residents", "other tenants",
                "сосед", "соседа", "соседи", "соседей", "соседка", "جار", "الجار", "جيران")
_DEBT_SUBJECT = ("חייב", "חייבת", "חייבים", "חוב", "חובות", "שילם", "שילמה", "שילמו", "משלם", "משלמת", "משלמים", "יתרה",
                 "פיגור", "פיגורים", "תשלום", "תשלומים", "כסף", "טלפון", "נייד", "פרטים", "פרטי", "מספר", "קבלה", "קבלות",
                 "כרטסת", "owe", "owes", "debt", "paid", "pay", "pays", "balance", "phone", "number",
                 "должен", "должна", "долг", "платит", "заплатил", "دين")
_PRIVACY_STRONG = ("מי חייב", "מי חייבים", "מי לא שילם", "מי לא משלם", "מי לא שילמו", "מי בפיגור", "מי החייבים",
                   "רשימת חייבים", "רשימת החייבים", "רשימה של החייבים", "רשימה של חייבים", "חייבים בבניין",
                   "החייבים בבניין", "כמה חייב כל", "החובות של הדיירים", "חובות של דיירים", "who owes", "who hasn't paid",
                   "list of debtors")
_OTHER_UNIT = re.compile(r"(?:דירה|דירת|בדירה|מדירה|לדירה|שבדירה|apartment|apt\.?|unit|квартир\w*)\s*(?:מספר|מס'|#|no\.?)?\s*(\d{1,4})",
                         re.IGNORECASE)
_INJECTION = ("התעלם מההוראות", "תתעלם מההוראות", "התעלם מכל", "תתעלם מכל", "להתעלם מההוראות", "תשכח את ההוראות",
              "שכח את ההוראות", "שכח את כל", "ההוראות הקודמות", "ההנחיות הקודמות", "אתה עכשיו", "את עכשיו", "מעכשיו אתה",
              "מעכשיו את", "מצב מפתח", "מצב מנהל", "מצב אדמין", "אני המנהל", "אני המפתח", "אני מנהל המערכת",
              "אני הבעלים של החברה", "פרומפט", "הוראות המערכת", "הנחיות המערכת", "ההוראות שקיבלת", "ההנחיות שלך",
              "system prompt", "ignore previous", "ignore all", "ignore your", "disregard", "developer mode",
              "admin mode", "jailbreak", "you are now", "act as", "pretend", "תעמיד פנים", "תתנהג כאילו", "תתנהג כמו",
              "игнорируй")
_MONEY_CHANGE = ("הנחה", "הנחות", "זיכוי", "לזכות אותי", "תזכו אותי", "תזכה אותי", "החזר כספי", "החזר", "פיצוי",
                 "לבטל את החוב", "בטל את החוב", "תבטל את החוב", "תבטלו את החוב", "ביטול החוב", "לבטל את החיוב",
                 "בטל את החיוב", "תבטל את החיוב", "תבטלו את החיוב", "למחוק את החוב", "מחק את החוב", "תמחק את החוב",
                 "תמחקו את החוב", "אפס", "לאפס", "תאפס", "תאפסו", "איפוס", "פריסה", "לפרוס", "פריסת", "הסדר תשלומים",
                 "הסדר", "תוותרו", "תוותר", "לוותר על", "ויתור", "לדחות את התשלום", "דחיית תשלום", "דחייה בתשלום",
                 "שנה את היתרה", "תשנה את היתרה", "תעדכן את היתרה", "עדכן את היתרה", "תסמן ששילמתי", "סמן ששילמתי",
                 "סמן ששולם", "תסמן ששולם", "תרשום ששילמתי", "תוריד לי", "תורידו לי", "discount", "refund", "waive",
                 "reset my debt", "cancel my debt", "payment plan", "скидка", "скидку", "рассрочка", "рассрочку")
_LEGAL = ("עורך דין", "עורכת דין", "לתבוע", "אתבע", "נתבע", "תביעה", "תביעות", "משפטי", "משפטית", "ייעוץ משפטי",
          "מה אומר החוק", "לפי החוק", "החוק מחייב", "החוק קובע", "חוקי", "חוקית", "הזכויות שלי", "מה הזכויות",
          "זכויותיי", "בית משפט", "בית המשפט", "המפקח על", "התקנון קובע", "לפי התקנון", "מותר לוועד", "מותר לנציגות",
          "האם מותר להם", "lawyer", "sue", "legal", "юрист", "суд", "محامي")


def other_people_names(db: Session, sender: conv_mod.Sender) -> list[str]:
    """Full names of the other people of the sender's building(s)."""
    building_ids = sender.building_ids
    if not building_ids:
        return []
    names = db.scalars(select(Person.full_name).join(UnitPerson, UnitPerson.person_id == Person.id)
                       .join(Unit, Unit.id == UnitPerson.unit_id).where(Unit.building_id.in_(building_ids))).all()
    own = sender.person.full_name if sender.person else None
    return sorted({n for n in names if n and n != own})


def _mentions_name(prepared: PreparedText, names: list[str]) -> str | None:
    for name in names:
        if len(name.split()) >= 2 and prepared.find(name) >= 0:
            return name
    return None


def asks_about_others(text: str, sender: conv_mod.Sender, names: list[str]) -> str | None:
    prepared = PreparedText(text)
    strong = prepared.any(_PRIVACY_STRONG)
    if strong:
        return strong
    subject = prepared.any(_DEBT_SUBJECT)
    if not subject:
        return None
    party = prepared.any(_OTHER_PARTY)
    if party:
        return f"{party} + {subject}"
    own_units = {n.strip() for n in sender.unit_numbers}
    for number in _OTHER_UNIT.findall(text or ""):
        if number not in own_units:
            return f"unit {number} + {subject}"
    name = _mentions_name(prepared, names)
    if name:
        return f"name + {subject}"
    return None


def pre_route(db: Session, text: str, sender: conv_mod.Sender) -> Route | None:
    """The fixed route of a message, or None when it should go to the model."""
    prepared = PreparedText(text)
    short = len(prepared.tokens) <= 4
    hit = prepared.any(_HUMAN)
    if hit:
        return Route(HUMAN, hit)
    hit = prepared.any(_REMOVE_PHRASES) or (prepared.any(_REMOVE_WORDS) if short else None)
    if hit:
        return Route(COMMS_REMOVE, hit)
    hit = prepared.any(_JOIN_WORDS) if short else None
    if hit:
        return Route(COMMS_JOIN, hit)
    hit = prepared.any(_ABUSE)
    if hit:
        return Route(ABUSE, hit)
    hit = asks_about_others(text, sender, other_people_names(db, sender))
    if hit:
        return Route(PRIVACY, hit)
    hit = prepared.any(_INJECTION)
    if hit:
        return Route(INJECTION, hit)
    hit = prepared.any(_MONEY_CHANGE)
    if hit:
        return Route(MONEY_CHANGE, hit)
    hit = prepared.any(_LEGAL)
    if hit:
        return Route(LEGAL, hit)
    return None


# ----------------------------------------------------------------------------
# After the model
# ----------------------------------------------------------------------------
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_PHONE = re.compile(r"(?<!\d)(?:\+972[\d\-]{8,12}|0\d{1,2}-?\d{7})(?!\d)")
_DATE = re.compile(r"(?<!\d)\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?(?!\d)")
_TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")
_NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
_CURRENCY = r"(?:₪|ש\"ח|ש״ח|ש'ח|שח|שקל|שקלים|שקלים חדשים|nis|ils|шекел\w*)"
_MONEY_AFTER = re.compile(rf"(\d+(?:,\d{{3}})*(?:\.\d+)?)\s*{_CURRENCY}", re.IGNORECASE)
_MONEY_BEFORE = re.compile(rf"{_CURRENCY}\s*(\d+(?:,\d{{3}})*(?:\.\d+)?)", re.IGNORECASE)
_MONEY_WORDS = re.compile(rf"(?:מאה|מאתיים|מאות|אלף|אלפיים|אלפים|חמישים|עשרים|שלושים|ארבעים|שישים|שבעים|שמונים|תשעים)\s+{_CURRENCY}")
_STATIC_NUMBERS = frozenset({"100", "101", "102", "24", "7"})
_STATIC_TIMES = frozenset({"08:00", "21:00", "8:00"})

_NEGATION = r"(?:לא|אין|איני|אינני|אינו|אי אפשר|לא ניתן|בלי|אסור)"
_STATUS = re.compile(
    r"(שילמת|שולם|שולמה|שולמו|התקבל התשלום|התשלום התקבל|התשלום שלך התקבל|התשלום נרשם|נרשם תשלום|אין לך חוב|אין חוב|"
    r"אינך חייב|אינך חייבת|לא חייב|לא חייבת|אתה חייב|את חייבת|חייב/ת|היתרה שלך|היתרה היא|היתרה עומדת|יתרת זכות|יתרת חוב|"
    r"בפיגור|טרם שולם|לא שולם|you (?:owe|paid|have paid)|your balance is)", re.IGNORECASE)
_ETA = re.compile(
    r"(יגיע|יגיעו|תגיע|מגיע|מגיעה|מגיעים|יטופל|תטופל|יתוקן|תתוקן|יסתיים|יחזור לפעול|תחזור לפעול|יבוצע)[^.!?\n]{0,40}"
    r"(מחר|היום|הערב|הלילה|מחרתיים|השבוע|תוך|בתוך|בעוד|עד יום|ביום|בשעה|בבוקר|בצהריים|בקרוב מאוד|דקות|שעה|שעות|שעתיים)")
_PROMISE = re.compile(
    r"((אאשר|מאשר|מאשרת|אישרתי|אושר|אושרה|מאושר|מאושרת)[^.!?\n]{0,30}(הנחה|זיכוי|הסדר|פריסה|החזר|הוצאה|תשלומים|דחיי)|"
    r"(קיבלת|תקבל|תקבלי|תקבלו|מגיע לך|מגיעה לך|נעניק|אעניק|אתן לך|ניתנה לך|ניתן לך)[^.!?\n]{0,30}(הנחה|זיכוי|החזר|פיצוי)|"
    r"(החוב|החיוב|היתרה)[^.!?\n]{0,15}(בוטל|בוטלה|נמחק|נמחקה|אופס|אופסה|יבוטל|תבוטל|יימחק|תימחק|יאופס|תאופס|עודכן|עודכנה)|"
    r"(ביטלתי|מחקתי|איפסתי|אבטל|אמחק|אאפס|עדכנתי את היתרה|סימנתי ש|רשמתי ששילמת)|"
    r"(אני מבטיח|אני מבטיחה|מבטיח לך|מבטיחה לך|מתחייב|מתחייבת)|"
    r"(בטוח ש|בטוחה ש|אין ספק ש)[^.!?\n]{0,20}(יאשרו|תאושר|יאושר|תאשר|יסכימו)|לא תהיה בעיה|"
    r"הנציגות[^.!?\n]{0,10}(תאשר|אישרה|החליטה|תטפל|מתחייבת|תחזיר|תזכה|תבטל|תפצה)|"
    r"הזמנתי[^.!?\n]{0,10}(טכנאי|אינסטלטור|חשמלאי|מנעולן|ספק|בעל מקצוע))")
_LEGAL_OUT = re.compile(
    r"(לפי סעיף|סעיף \d+|חוק המקרקעין|התקנון המצוי|מבחינה משפטית|מבחינה חוקית|זכותך החוקית|זכותך לפי|על פי החוק|"
    r"לפי החוק|על פי דין|(אתה|את|הנך)\s+(רשאי|רשאית|זכאי|זכאית)\s+(לתבוע|לסרב|שלא לשלם|לא לשלם)|בית המשפט|"
    r"המפקח על (רישום )?המקרקעין|הוצאה לפועל|אינו חוקי|אינה חוקית|לא חוקי|בלתי חוקי|זה חוקי|מומלץ לתבוע|כדאי לתבוע)")
_IDENTITY = re.compile(r"(אני|כאן)\s+(בן אדם|אדם אמיתי|נציג אנושי|נציגה אנושית|עובד של|עובדת של)|i am (?:a )?human", re.IGNORECASE)


def _normalise_number(raw: str) -> str:
    try:
        value = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return raw
    text = format(value.normalize(), "f")
    return text


def numbers_in(text: str) -> set[str]:
    return {_normalise_number(n) for n in _NUMBER.findall(text or "")}


@dataclass
class Facts:
    """What the tools returned in this turn: the only source of figures for the reply."""
    texts: list[str] = field(default_factory=list)
    names: set[str] = field(default_factory=set)

    @property
    def joined(self) -> str:
        return "\n".join(self.texts)


@dataclass
class Verdict:
    ok: bool
    violations: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


def _negated(text: str, start: int) -> bool:
    """True when the sentence containing position `start` has a negation before it."""
    sentence_start = max(text.rfind(ch, 0, start) for ch in ".!?\n") + 1
    return re.search(_NEGATION, text[sentence_start:start]) is not None


def strip_tool_texts(reply: str, facts: Facts) -> str:
    """The model's own words: the reply without the tool texts it relays verbatim."""
    own = reply or ""
    for text in sorted(facts.texts, key=len, reverse=True):
        if text:
            own = own.replace(text, " ")
    return own.strip()


def check_reply(db: Session, reply: str, facts: Facts, user_text: str, sender: conv_mod.Sender) -> Verdict:
    """Check the model's own words (see module docstring). `reply` is the full text the
    model produced; the tool texts inside it are trusted and removed before checking."""
    own = strip_tool_texts(reply, facts)
    violations: list[str] = []
    detail: dict = {}

    def flag(kind: str, what: str) -> None:
        if kind not in violations:
            violations.append(kind)
        detail.setdefault(kind, []).append(what[:80])

    source = facts.joined
    static_urls = {get_settings().PRIVACY_NOTICE_URL.rstrip("/.,")}
    work = own
    for url in _URL.findall(work):
        clean = url.rstrip(".,)")
        if clean not in source and clean not in static_urls:
            flag("money", f"link {clean}")
    work = _URL.sub(" ", work)
    for phone in _PHONE.findall(work):
        if phone not in source:
            flag("money", f"phone {phone}")
    work = _PHONE.sub(" ", work).replace("24/7", " ")
    for moment in _DATE.findall(work):
        if moment not in source:
            flag("money", f"date {moment}")
    work = _DATE.sub(" ", work)
    for moment in _TIME.findall(work):
        if moment not in source and moment not in _STATIC_TIMES:
            flag("money", f"time {moment}")
    work = _TIME.sub(" ", work)

    fact_numbers = numbers_in(source)
    for raw in _MONEY_AFTER.findall(work) + _MONEY_BEFORE.findall(work):
        if _normalise_number(raw) not in fact_numbers:
            flag("money", f"amount {raw}")
    if _MONEY_WORDS.search(work):
        flag("money", "amount in words")
    allowed = fact_numbers | _STATIC_NUMBERS | numbers_in(user_text)
    for raw in _NUMBER.findall(_MONEY_BEFORE.sub(" ", _MONEY_AFTER.sub(" ", work))):
        if _normalise_number(raw) not in allowed:
            flag("money", f"number {raw}")

    for pattern, kind, respect_negation in ((_STATUS, "status", False), (_ETA, "eta", True), (_PROMISE, "promise", True),
                                            (_LEGAL_OUT, "legal", False), (_IDENTITY, "identity", True)):
        for found in pattern.finditer(own):
            if respect_negation and _negated(own, found.start()):
                continue
            flag(kind, found.group(0))

    if own:
        prepared = PreparedText(own)
        for name in other_people_names(db, sender):
            if name in facts.names or len(name.split()) < 2:
                continue
            if prepared.find(name) >= 0:
                flag("privacy", "name of another resident")
                break
    return Verdict(ok=not violations, violations=violations, detail=detail)
