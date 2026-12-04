"""Deterministic reading of a vendor's free text: price, VAT, date, hour, warranty, and
"how many minutes until you arrive". No model, no network.

Three uses:
  * the rule MockLLM runs for the tool `record_vendor_reply` (so tests need no API key);
  * the fallback of app.dispatch.vendor_agent when the LLM provider is down;
  * a cross-check of what a real model extracted (numbers_in()).

It is intentionally strict. A reply is `clear` only when it holds exactly one price and
says whether VAT is included; a range, an approximation, two prices or a price with no
word about VAT are reported as problems, and the vendor is asked (vendor terms 4.2: a
quote states a final price and whether it includes VAT).

Understood forms, for example:
    "אלף מאתיים כולל"                  1,200 NIS including VAT
    "850+מעמ יום ג'"                   850 NIS plus VAT, next Tuesday
    "3,500 ש\"ח לא כולל מע\"מ, 14.12"   3,500 NIS plus VAT, 14 December
    "שלושת אלפים וחמש מאות כולל מע\"מ"  3,500 NIS including VAT
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, time, timedelta

_QUOTE_MARKS = "\"'״׳`’”"

UNITS = {"אחד": 1, "אחת": 1, "שתיים": 2, "שניים": 2, "שתים": 2, "שלוש": 3, "שלושה": 3, "ארבע": 4, "ארבעה": 4,
         "חמש": 5, "חמישה": 5, "שש": 6, "שישה": 6, "ששה": 6, "שבע": 7, "שבעה": 7, "שמונה": 8, "תשע": 9, "תשעה": 9,
         "עשר": 10, "עשרה": 10}
TENS = {"עשרים": 20, "שלושים": 30, "ארבעים": 40, "חמישים": 50, "שישים": 60, "ששים": 60, "שבעים": 70, "שמונים": 80,
        "תשעים": 90}
HUNDREDS = {"מאה": 100, "מאתיים": 200, "מאתים": 200}
CONSTRUCT = {"שלושת": 3, "ארבעת": 4, "חמשת": 5, "ששת": 6, "שבעת": 7, "שמונת": 8, "תשעת": 9, "עשרת": 10}
CURRENCY = ("₪", "שח", "שקל", "שקלים", "שקלים חדשים", "nis", "ils")
WEEKDAYS = {"ראשון": 6, "שני": 0, "שלישי": 1, "רביעי": 2, "חמישי": 3, "שישי": 4, "שבת": 5,
            "א": 6, "ב": 0, "ג": 1, "ד": 2, "ה": 3, "ו": 4}          # values: Python weekday()
APPROXIMATE = ("בערך", "בסביבות", "משהו כמו", "פחות או יותר", "תלוי", "לפחות", "מינימום", "החל מ", "הערכה", "אולי",
               "נראה לי", "צריך לראות", "לבדוק במקום", "אחרי שאראה", "בין ")
VAT_EXCLUDED = (r"\+\s*מעמ", r"פלוס\s+מעמ", r"לא\s+כולל(?:\s+את)?\s+ה?מעמ", r"לפני\s+ה?מעמ", r"בלי\s+ה?מעמ", r"ללא\s+ה?מעמ",
                r"בתוספת\s+ה?מעמ", r"ועוד\s+ה?מעמ", r"לא\s+כולל\s*(?:[.,!]|$)")
VAT_INCLUDED = (r"כולל\s+ה?מעמ", r"כולל\s+הכו?ל", r"עם\s+ה?מעמ", r"עוסק\s+פטור", r"סופי\s+כולל", r"כולל\s*(?:[.,!]|$)")
MAX_ETA_DAYS = 120


@dataclass
class ParsedReply:
    amount_agorot: int | None = None
    vat: str = "unknown"                      # included | excluded | unknown
    eta_date: date | None = None
    eta_time: time | None = None
    warranty_text: str | None = None
    problems: list[str] = field(default_factory=list)   # no_amount | several_amounts | approximate | no_vat

    @property
    def clear(self) -> bool:
        return self.amount_agorot is not None and self.vat != "unknown" and not self.problems


def normalize(text: str) -> str:
    """Lower case, one kind of quote mark removed inside the usual abbreviations, single spaces."""
    text = (text or "").lower().replace("‏", "").replace("‎", "")
    for mark in _QUOTE_MARKS:
        text = text.replace(f"מע{mark}מ", "מעמ").replace(f"ש{mark}ח", "שח").replace(f"סה{mark}כ", "סהכ")
        text = text.replace(f"אחה{mark}צ", "אחהצ").replace(f"דק{mark}", "דקות ")
    text = text.replace("מע\"\"מ", "מעמ").replace("מע''מ", "מעמ").replace("ש''ח", "שח")
    return re.sub(r"[ \t]+", " ", text).strip()


# ----------------------------------------------------------------------------
# Dates and hours
# ----------------------------------------------------------------------------
_DATE_RE = re.compile(r"(?<![\d.,])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?![\d,])(?!\s*(?:אלף|שח|שקל|₪))")
_CLOCK_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
_HOUR_RE = re.compile(r"(?:בשעה|ב-|ב־|ב |בין |בסביבות |לקראת |עד )\s*([01]?\d|2[0-3])(?![\d.,/:])(?!\s*(?:אלף|שח|שקל|₪|%))")
_WEEKDAY_RE = re.compile(r"(?:ב?יום\s+)(ראשון|שני|שלישי|רביעי|חמישי|שישי|שבת|[א-ו])(?![א-ת])")
_IN_DAYS_RE = re.compile(r"(?:עוד|תוך|בתוך|בעוד)\s+(\d{1,2})\s+ימים")


def parse_date(text: str, today: date) -> date | None:
    """The day the vendor names, never in the past. Weekday names mean the next such day
    after today."""
    text = normalize(text)
    found = _DATE_RE.search(text)
    if found:
        day, month = int(found.group(1)), int(found.group(2))
        year = int(found.group(3)) if found.group(3) else today.year
        year += 2000 if year < 100 else 0
        try:
            candidate = date(year, month, day)
            if candidate < today and not found.group(3):
                candidate = date(year + 1, month, day)
            if today <= candidate <= today + timedelta(days=MAX_ETA_DAYS):
                return candidate
        except ValueError:
            pass
    if re.search(r"(?<![א-ת])מחרתיים(?![א-ת])", text):
        return today + timedelta(days=2)
    if re.search(r"(?<![א-ת])מחר(?![א-ת])", text):
        return today + timedelta(days=1)
    if re.search(r"(?<![א-ת])(?:היום|עוד היום|הערב|הלילה)(?![א-ת])", text):
        return today
    found = _WEEKDAY_RE.search(text)
    if found:
        ahead = (WEEKDAYS[found.group(1)] - today.weekday()) % 7
        return today + timedelta(days=ahead or 7)
    found = _IN_DAYS_RE.search(text)
    if found:
        return today + timedelta(days=int(found.group(1)))
    if re.search(r"(?:עוד|תוך|בתוך|בעוד)\s+יומיים", text):
        return today + timedelta(days=2)
    if re.search(r"(?:עוד|תוך|בתוך|בעוד)\s+שבוע(?![א-ת])", text):
        return today + timedelta(days=7)
    return None


def parse_time(text: str) -> time | None:
    text = normalize(text)
    found = _CLOCK_RE.search(text)
    if found:
        return time(int(found.group(1)), int(found.group(2)))
    found = _HOUR_RE.search(text)
    if found and 6 <= int(found.group(1)) <= 22:
        return time(int(found.group(1)), 0)
    return None


def parse_minutes(text: str) -> int | None:
    """"20 דקות", "רבע שעה", "חצי שעה", "שעה", "עשר דקות" -> minutes until arrival."""
    text = normalize(text)
    found = re.search(r"(\d{1,3})\s*(?:דקות|דקה|דק(?![א-ת])|min)", text)
    if found:
        return int(found.group(1))
    if "רבע שעה" in text:
        return 15
    if "שלושת רבעי שעה" in text:
        return 45
    if "שעה וחצי" in text:
        return 90
    if "חצי שעה" in text:
        return 30
    if "שעתיים" in text:
        return 120
    found = re.search(r"(\d)\s*שעות", text)
    if found:
        return int(found.group(1)) * 60
    for word, value in {**UNITS, **TENS}.items():
        if re.search(rf"(?<![א-ת])ו?{word}\s+דקות", text):
            return value
    if re.search(r"(?<![א-ת])(?:תוך |בתוך |עוד )?שעה(?![א-ת])", text):
        return 60
    return None


# ----------------------------------------------------------------------------
# Amounts
# ----------------------------------------------------------------------------
_STRIP = (
    re.compile(r"(?:קריאה|פנייה|פניה|הזמנה)\s*(?:מספר|מס|#)?\s*\d+"),
    re.compile(r"(?:חשבונית|קבלה)\s*(?:מס|מספר|#)?\s*:?\s*\d+"),
    re.compile(r"(?<!\d)0\d{1,2}[- ]?\d{3}[- ]?\d{4}(?!\d)"),
    _DATE_RE, _CLOCK_RE,
    re.compile(r"\d+\s*%|\d+\s*אחוז(?:ים)?|מאה אחוז"),
    re.compile(r"\d+(?:\.\d+)?\s*(?:דקות|דקה|שעות|ימים|ימי עסקים|שבועות|חודשים|שנים|מטר|מ\"ר|ס\"מ|יחידות|קומות)"),
    re.compile(r"בין\s+\d{1,2}\s+ל-?\s*\d{1,2}(?!\d)(?!\s*(?:אלף|שח|שקל|₪))"),
    re.compile(r"קומה\s+-?\d+|דירה\s+\d+|מספר\s+\d+"),
)
_DIGITS_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")
_TOKEN_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?|[^\W\d_]+|[₪+\-–]", re.UNICODE)


def _word_value(word: str) -> tuple[str, int] | None:
    """(kind, value) of a Hebrew number word, with or without a leading ו."""
    for candidate in (word, word[1:] if word.startswith("ו") and len(word) > 2 else None):
        if not candidate:
            continue
        if candidate in UNITS:
            return "unit", UNITS[candidate]
        if candidate in TENS:
            return "ten", TENS[candidate]
        if candidate in HUNDREDS:
            return "hundred", HUNDREDS[candidate]
        if candidate == "מאות":
            return "hundreds", 100
        if candidate == "אלף":
            return "thousand", 1000
        if candidate == "אלפיים":
            return "thousand2", 2000
        if candidate == "אלפים":
            return "thousands", 1000
        if candidate in CONSTRUCT:
            return "construct", CONSTRUCT[candidate]
        if candidate == "חצי":
            return "half", 0
    return None


def _amount_candidates(text: str) -> list[tuple[int, bool]]:
    """Every number in the text that may be a price: (agorot, has a currency word next to it)."""
    out: list[tuple[int, bool]] = []
    tokens = _TOKEN_RE.findall(text)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        value_agorot: int | None = None
        consumed = 1
        if token[0].isdigit():
            found = _DIGITS_RE.fullmatch(token)
            shekels = int(found.group(1).replace(",", ""))
            cents = int((found.group(2) or "0").ljust(2, "0"))
            value_agorot = shekels * 100 + cents
            following = tokens[index + 1] if index + 1 < len(tokens) else ""
            if following in ("אלף", "אלפים", "k"):
                value_agorot *= 1000
                consumed = 2
        else:
            kind = _word_value(token)
            if kind is not None and kind[0] != "half":
                total = current = 0
                seen_thousand = False
                position = index
                while position < len(tokens):
                    part = tokens[position]
                    if part[0].isdigit() and seen_thousand and current == 0 and "," not in part and "." not in part \
                            and int(part) < 1000:
                        current += int(part)                      # "אלף 200"
                        position += 1
                        break
                    piece = _word_value(part)
                    if piece is None:
                        break
                    name, number = piece
                    if name in ("unit", "ten", "construct"):
                        current += number
                    elif name == "hundred":
                        current += number
                    elif name == "hundreds":
                        current = (current or 1) * 100
                    elif name == "thousand":
                        total += (current or 1) * 1000
                        current, seen_thousand = 0, True
                    elif name == "thousand2":
                        total += 2000
                        current, seen_thousand = 0, True
                    elif name == "thousands":
                        total += (current or 1) * 1000
                        current, seen_thousand = 0, True
                    elif name == "half":
                        if not seen_thousand or current:
                            break
                        current += 500
                    position += 1
                consumed = position - index
                value_agorot = (total + current) * 100
        if value_agorot is None:
            index += 1
            continue
        before = tokens[index - 1] if index else ""
        after = tokens[index + consumed] if index + consumed < len(tokens) else ""
        has_currency = before in CURRENCY or after in CURRENCY
        out.append((value_agorot, has_currency))
        index += consumed
    return out


def _clean_for_amounts(text: str) -> str:
    for pattern in _STRIP:
        text = pattern.sub(" ", text)
    return text


def numbers_in(text: str) -> set[int]:
    """Every amount (agorot) the text could mean, for cross-checking a model's answer."""
    return {value for value, _ in _amount_candidates(_clean_for_amounts(normalize(text)))}


def parse_amount(text: str) -> tuple[int | None, list[str]]:
    """(agorot, problems). A price is a number of at least 50, or any number with a
    currency word next to it."""
    norm = normalize(text)
    cleaned = _clean_for_amounts(norm)
    problems: list[str] = []
    if re.search(r"\d\s*[-–]\s*\d", cleaned) or any(marker in f"{cleaned} " for marker in APPROXIMATE):
        problems.append("approximate")
    candidates = [(value, marked) for value, marked in _amount_candidates(cleaned) if marked or value >= 5_000]
    distinct = sorted({value for value, _ in candidates})
    if not distinct:
        return None, ["no_amount"]
    if len(distinct) > 1:
        total = re.search(r"(?:סהכ|סך הכל|סך הכול|סופי|בסך הכל)\D{0,12}(\d[\d,]*)", norm)
        if total and int(total.group(1).replace(",", "")) * 100 in distinct:
            return int(total.group(1).replace(",", "")) * 100, problems
        return None, problems + ["several_amounts"]
    return distinct[0], problems


def parse_vat(text: str) -> str:
    norm = normalize(text)
    if any(re.search(pattern, norm) for pattern in VAT_EXCLUDED):
        return "excluded"
    if any(re.search(pattern, norm) for pattern in VAT_INCLUDED):
        return "included"
    return "unknown"


def parse_warranty(text: str) -> str | None:
    for clause in re.split(r"[,.;\n]", text or ""):
        if "אחריות" in clause:
            return " ".join(clause.split())[:300]
    return None


def parse_invoice_number(text: str) -> str | None:
    found = re.search(r"(?:חשבונית|קבלה)\s*(?:מס|מספר|#)?['׳.]?\s*:?\s*(\d{2,})", normalize(text))
    return found.group(1) if found else None


def parse_reply(text: str, today: date) -> ParsedReply:
    """Everything at once. `problems` lists why the reply is not a usable quote."""
    amount, problems = parse_amount(text)
    vat = parse_vat(text)
    if amount is not None and vat == "unknown":
        problems = problems + ["no_vat"]
    if "approximate" in problems or "several_amounts" in problems:
        amount = None
    return ParsedReply(amount_agorot=amount, vat=vat, eta_date=parse_date(text, today), eta_time=parse_time(text),
                       warranty_text=parse_warranty(text), problems=problems)
