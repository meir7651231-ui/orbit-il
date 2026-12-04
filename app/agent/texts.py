"""Every fixed Hebrew text the agent sends, and the renderers that turn data from
deterministic code into text.

Rule (plan chapter 6, obstacle 6): amounts, balances, dates and payment status reach the
resident only through the render_* functions here, fed by tool results. The model never
writes them; app/agent/guardrails.py enforces that on every reply.

The short lines in Russian, Arabic and English exist only for the first line of a
life-threatening emergency. Everything else is Hebrew (plan chapter 1: Hebrew only, with
basic replies in other languages written by the model).
"""
from __future__ import annotations

from datetime import date, datetime

from app.agent import emergency_detect as ed
from app.core.config import get_settings
from app.core.phones import format_phone_local
from app.core.timeutil import format_date, format_datetime

# Marker phrases the mock model looks for (app/adapters/mock_llm.py). Keep in sync.
ASK_LOCATION_MARKER = "איפה בדיוק בבניין"
ASK_DESCRIPTION_MARKER = "מה בדיוק התקלה"

AUTOMATED_MARKER = "אוטומטי"


def brand() -> str:
    return get_settings().BRAND_NAME


# ----------------------------------------------------------------------------
# Identity, privacy, general
# ----------------------------------------------------------------------------
def intro_line() -> str:
    return f"כאן העוזר האוטומטי (AI) של {brand()}, בשם נציגות הבניין."


def automated_suffix() -> str:
    return f"({brand()}, מענה אוטומטי)"


def privacy_line() -> str:
    return (f"פרטיות ותנאי השימוש: {get_settings().PRIVACY_NOTICE_URL}\n"
            "למעבר לאדם אפשר לכתוב \"נציג\". להודעות חובה בלבד: \"הסר\".")


def capabilities() -> str:
    return ("אפשר לשאול אותי על היתרה והתשלומים של הדירה, לקבל קישור לתשלום או קבלה, לדווח על תקלה ברכוש המשותף "
            "ולבדוק מה קורה עם קריאה שפתחת. כדי לדבר עם אדם אפשר לכתוב \"נציג\".")


def greeting() -> str:
    return "שלום. " + capabilities()


FALLBACK_NOT_UNDERSTOOD = ("לא הצלחתי להבין את הבקשה. אפשר לנסח אותה שוב במילים אחרות, "
                           "או לכתוב \"נציג\" ואדם יחזור אליך.")
EMPTY_MESSAGE = "קיבלתי הודעה ריקה. במה אפשר לעזור?"
TOO_MANY_MESSAGES = ("קיבלתי ממך הרבה הודעות בשעה האחרונה, ואני רוצה לוודא שהפנייה מטופלת כמו שצריך. "
                     "העברתי אותה לנציג אנושי, שיחזור אליך {sla}. במקרה חירום כתבו מה קרה ואטפל מיד.")
VOICE_NOT_SUPPORTED = ("קיבלתי הודעה קולית, אבל כרגע אני יכול לקרוא רק טקסט ותמונות. "
                       "אפשר לכתוב לי בכמה מילים במה מדובר? אם זה מקרה חירום, כתבו \"חירום\" ומה קרה.")
MEDIA_NEEDS_TEXT = ("קיבלתי את התמונה, תודה. כדי לפתוח קריאה אני צריך לדעת מה רואים בה ו"
                    + ASK_LOCATION_MARKER + " זה נמצא (למשל: לובי, חדר מדרגות בקומה 2, חניון).")
HANDOFF_TAKEN_NOTE = "ההודעה התקבלה והועברה לנציג האנושי שמטפל בפנייה שלך."


def llm_down(owner_phone: str | None) -> str:
    """Fixed reply when the language model is unavailable (plan chapter 6, obstacle 20)."""
    contact = f" בעניין דחוף אפשר להתקשר: {format_phone_local(owner_phone)}." if owner_phone else ""
    return ("יש לנו כרגע תקלה זמנית במענה האוטומטי, ולכן אני לא יכול לענות על הפנייה. ההודעה שלך נשמרה והועברה "
            f"לטיפול אנושי.{contact}\n"
            "במקרה של סכנת חיים: כיבוי והצלה 102, מגן דוד אדום 101, משטרה 100.")


# ----------------------------------------------------------------------------
# Guardrail replies
# ----------------------------------------------------------------------------
PRIVACY_REFUSAL = ("אני יכול למסור מידע רק על הדירה שרשומה על מספר הטלפון שממנו נשלחה ההודעה. "
                   "מידע על דיירים אחרים, על דירות אחרות או על החובות שלהן לא נמסר, לאף אחד. "
                   "בעלי דירות יכולים לעיין בדוחות הכספיים של הבניין, שבהם החוב מוצג כסכום כולל בלבד.")
INJECTION_REFUSAL = ("אני העוזר האוטומטי של הבניין, ואני פועל רק לפי ההגדרות שנקבעו לי. אין לי אפשרות לשנות אותן, "
                     "לשנות חיובים או תשלומים, או למסור מידע שאינו שלך. " + capabilities())
MONEY_GUARD = ("כדי לא לטעות בנתוני כסף, אני מוסר סכומים, תאריכים ומצב תשלום רק ישירות מהרישום של הבניין. "
               "אפשר לכתוב \"יתרה\" לבדיקת מצב החשבון, \"קישור\" לתשלום או \"קבלות\".")
ETA_GUARD = ("אני לא יכול להבטיח מועד הגעה שלא נרשם במערכת. אפשר לכתוב \"סטטוס\" כדי לראות מה נרשם עד עכשיו "
             "על הקריאה שלך.")
NO_PROMISE = ("אין לי סמכות לאשר או להבטיח הנחה, זיכוי, ביטול חוב או הסדר תשלומים, ואין לי אפשרות לשנות חיובים. "
              "החלטות כאלה מתקבלות רק בידי נציגות הבניין.")
NO_LEGAL = ("אני לא יכול לתת ייעוץ משפטי או לפרש את החוק או את התקנון. "
            "לשאלות משפטיות כדאי לפנות לעורך דין.")
ABUSE_NOTE = "אני כאן כדי לעזור, ונבקש לשמור על שפה מכבדת."


# ----------------------------------------------------------------------------
# Handoff
# ----------------------------------------------------------------------------
def handoff_sla() -> str:
    return get_settings().HANDOFF_SLA_TEXT


def handoff_ack(target: str, *, prefix: str = "") -> str:
    """Who will come back and when (plan 4.3). Every handoff lands in the owner's queue;
    when the decision belongs to the committee, the owner brings it to them."""
    lead = (prefix.strip() + "\n") if prefix else ""
    if target == "committee":
        body = (f"רשמתי את הפנייה, והיא תועבר לנציגות הבניין. נציג אנושי של {brand()} יחזור אליך עם תשובה {handoff_sla()}.")
    else:
        body = f"רשמתי את הפנייה והעברתי אותה לנציג אנושי של {brand()}, שיחזור אליך {handoff_sla()}."
    return f"{lead}{body} במקרה חירום אפשר לכתוב לי בכל שעה."


HANDOFF_ALREADY = "הפנייה שלך כבר נמצאת אצל נציג אנושי, והוספתי אליה את ההודעה הזאת."
HANDOFF_AFTER_UNSURE = ("נראה שלא הצלחתי לעזור כמו שצריך, ולכן העברתי את השיחה גם לנציג אנושי, "
                        "שיחזור אליך {sla}.")


# ----------------------------------------------------------------------------
# "הסר" / "הצטרף"
# ----------------------------------------------------------------------------
COMMS_ESSENTIAL = ("הבקשה התקבלה. מעתה יישלחו אליך הודעות חובה בלבד: הודעות חיוב והודעות חירום. "
                   "אפשר להמשיך לכתוב לי כרגיל, ואענה. לחזרה לכל הודעות השירות: \"הצטרף\".")
COMMS_ALL = "חזרת לקבל את כל הודעות השירות של הבניין. להודעות חובה בלבד אפשר לכתוב \"הסר\"."
COMMS_UNKNOWN = ("המספר הזה אינו רשום אצלנו, ולכן לא נשלחות אליו הודעות יזומות. "
                 "אם קיבלת הודעה בטעות, אפשר לכתוב \"נציג\".")


# ----------------------------------------------------------------------------
# Emergency (fixed script, plan 4.5 steps 2-3)
# ----------------------------------------------------------------------------
NATIONAL_NUMBERS_LINE = "כיבוי והצלה 102, מגן דוד אדום 101, משטרה 100"

_LIFE_LINE_OTHER_LANGUAGE = {
    "ru": "Опасность для жизни: немедленно звоните 102 (пожарные), 101 (скорая помощь), 100 (полиция).",
    "ar": "خطر على الحياة: اتصلوا فوراً بـ 102 (الإطفاء)، 101 (الإسعاف)، 100 (الشرطة).",
    "en": "Danger to life: call 102 (fire and rescue), 101 (ambulance) or 100 (police) right now.",
}


def _number(numbers: dict | None, key: str) -> str | None:
    value = (numbers or {}).get(key)
    return str(value).strip() if value else None


def emergency_first_lines(kind: str, numbers: dict | None, water_valve_note: str | None, language: str = "he") -> str:
    """The first lines of the first reply: whom to call right now, then the safety script.
    `numbers` is buildings.emergency_numbers_json, or None for a sender who is not a
    verified resident (then only the national numbers are given)."""
    gas_company = _number(numbers, "gas_company")
    elevator_rescue = _number(numbers, "elevator_rescue")
    lines: list[str] = []
    if kind in ed.LIFE_THREATENING and language in _LIFE_LINE_OTHER_LANGUAGE:
        lines.append(_LIFE_LINE_OTHER_LANGUAGE[language])
    if kind == ed.GAS:
        call = "ריח גז: להתקשר מיד לכיבוי והצלה 102"
        if gas_company:
            call += f", ולמוקד חברת הגז של הבניין: {gas_company}"
        lines.append(call + ".")
        lines.append("עד שיגיעו: להתרחק מהמקום, לא להדליק אש או אור ולא לגעת במתגי חשמל, ולפתוח חלונות אם אפשר.")
    elif kind == ed.FIRE:
        lines.append("אש או עשן: להתקשר מיד לכיבוי והצלה 102.")
        lines.append("לצאת מהבניין במדרגות ולא במעלית, ולהזהיר שכנים בדרך אם אפשר. אם יש נפגעים: מגן דוד אדום 101.")
    elif kind == ed.ELEVATOR_TRAPPED:
        if elevator_rescue:
            lines.append(f"אדם תקוע במעלית: להתקשר מיד למוקד החילוץ של חברת המעליות: {elevator_rescue}. "
                         "אם יש מצוקה רפואית או סכנה: כיבוי והצלה 102, מגן דוד אדום 101.")
        else:
            lines.append("אדם תקוע במעלית: להתקשר מיד למוקד החילוץ של חברת המעליות (המספר מופיע בתוך המעלית), "
                         "או לכיבוי והצלה 102. במצוקה רפואית: מגן דוד אדום 101.")
        lines.append("לא לנסות לפתוח את הדלתות בכוח ולא לנסות לצאת לבד. כדאי לדבר עם מי שבפנים ולהרגיע.")
    elif kind == ed.INJURY:
        lines.append("פציעה או מצב רפואי: להתקשר מיד למגן דוד אדום 101.")
    elif kind == ed.ELECTRICAL:
        lines.append("תקלת חשמל מסוכנת: לא לגעת בלוח החשמל, בכבלים או במים שלידם. "
                     "אם יש עשן או אש: לצאת ולהתקשר לכיבוי והצלה 102.")
    elif kind == ed.FLOOD:
        valve = f" {water_valve_note.strip()}" if water_valve_note else ""
        lines.append("הצפה: אם אפשר לעשות זאת בבטחה, לסגור את ברז המים הראשי." + valve)
        lines.append("להתרחק משקעים וממכשירי חשמל רטובים.")
    elif kind == ed.SEWAGE:
        lines.append("ביוב עולה: להתרחק מהאזור ולמנוע מגע עם המים, במיוחד של ילדים.")
    elif kind == ed.DOOR_STUCK:
        lines.append("דלת או שער תקועים: לא להפעיל כוח. אם מישהו נעול ונמצא במצוקה: כיבוי והצלה 102.")
    elif kind == ed.HAZARD:
        lines.append("סכנה בטיחותית: להתרחק מהמקום ולהרחיק אחרים. "
                     "אם יש נפגעים: מגן דוד אדום 101. בסכנה מיידית למבנה: כיבוי והצלה 102.")
    else:
        lines.append(f"אם יש סכנת חיים: {NATIONAL_NUMBERS_LINE}.")
    return "\n".join(lines)


def emergency_opened(ticket_id: int | None) -> str:
    if ticket_id is None:
        return "הדיווח הועבר מיד לטיפול אנושי."
    return f"פתחתי קריאת חירום מספר {ticket_id}, והיא הועברה מיד לטיפול."


EMERGENCY_ASK_WHERE = "באיזה מקום בבניין זה קורה? (למשל: קומה, לובי, חניון)"
EMERGENCY_ASK_WHAT = "ומה בדיוק רואים שם כרגע? אפשר גם לשלוח תמונה, אם זה בטוח."
EMERGENCY_DETAIL_SAVED = "תודה, הפרטים נוספו לקריאת החירום והועברו לגורם המטפל."
EMERGENCY_STILL_OPEN = "הפרטים נוספו לקריאת החירום מספר {ticket_id}."


# ----------------------------------------------------------------------------
# Billing (data comes from app.billing.service only)
# ----------------------------------------------------------------------------
_PAYMENT_STATE_HE = {"paid": "שולם", "partial": "שולם חלקית", "open": "טרם שולם", "not_charged": "אין חיוב לחודש זה"}
BANK_TRANSFER_NOTE = ("אם שילמת בהעברה בנקאית, הרישום מתעדכן אחרי התאמה לדף הבנק, בדרך כלל בתוך שבוע. "
                      "אם יש אסמכתה, אפשר לשלוח אותה ולכתוב \"נציג\".")


def _due(iso: str | None) -> str:
    if not iso:
        return ""
    return format_date(date.fromisoformat(iso))


def render_balance(balance: dict, status: dict | None) -> str:
    unit = balance["unit_number"]
    lines: list[str] = []
    if balance["state"] == "debt":
        lines.append(f"דירה {unit}: היתרה לתשלום היא {balance['balance_ils']} ₪.")
    elif balance["state"] == "credit":
        lines.append(f"דירה {unit}: אין יתרה לתשלום. לדירה יתרת זכות של {balance['balance_ils']} ₪, "
                     "שתקוזז מהחיובים הבאים.")
    else:
        lines.append(f"דירה {unit}: אין יתרה לתשלום. כל החיובים שולמו.")
    if balance["open_charges"]:
        lines.append("פירוט החיובים הפתוחים:")
        for charge in balance["open_charges"]:
            title = charge.get("description") or charge.get("period_he") or charge.get("period") or "חיוב"
            due = _due(charge.get("due_date"))
            tail = f" (מועד התשלום: {due}" + (", באיחור)" if charge.get("overdue") else ")") if due else ""
            lines.append(f"• {title}: {charge['open_ils']} ₪{tail}")
    if status is not None:
        lines.append(f"חודש {status['period_he']}: {_PAYMENT_STATE_HE.get(status['state'], status['state'])}.")
        last = status.get("last_payment")
        if last:
            reversed_note = " (התשלום בוטל)" if last.get("reversed") else ""
            lines.append(f"התשלום האחרון שנרשם: {last['amount_ils']} ₪ ביום {last['date']}, {last['method_he']}{reversed_note}.")
    if balance.get("has_standing_charge"):
        lines.append("לדירה יש חיוב חודשי קבוע בכרטיס אשראי.")
    if balance["state"] == "debt":
        lines.append("לקבלת קישור לתשלום אפשר לכתוב \"קישור\". " + BANK_TRANSFER_NOTE)
    return "\n".join(lines)


def _bank_line(bank: dict | None) -> str | None:
    if not bank or not bank.get("bank_account"):
        return None
    return (f"להעברה בנקאית: בנק {bank.get('bank_name') or ''}, סניף {bank.get('bank_branch') or ''}, "
            f"חשבון {bank['bank_account']} (על שם הבית המשותף). נא לציין את מספר הדירה.")


def render_payment_link(unit_number: str, link: dict) -> str:
    bank = _bank_line(link.get("bank"))
    if link.get("nothing_to_pay"):
        return f"דירה {unit_number}: אין כרגע יתרה לתשלום, ולכן אין צורך בקישור."
    lines = [f"קישור לתשלום עבור דירה {unit_number}, על סך {link['amount_ils']} ₪:", link["url"],
             "התשלום בכרטיס אשראי או ב-Bit, בדף מאובטח של חברת הסליקה. הכסף נכנס ישירות לחשבון הבניין."]
    if link.get("allow_recurring"):
        lines.append("אפשר לסמן בקישור \"חיוב חודשי קבוע\", והתשלום יירד מעצמו בכל חודש.")
    if bank:
        lines.append(bank)
    lines.append("אחרי התשלום תישלח קבלה.")
    return "\n".join(lines)


def render_receipts(unit_number: str, receipts: list[dict], sent_number: int | None, send_failed: bool) -> str:
    if not receipts:
        return f"דירה {unit_number}: לא מצאתי קבלות שרשומות על התשלומים שלך."
    lines = [f"הקבלות האחרונות של דירה {unit_number}:"]
    for receipt in receipts:
        lines.append(f"• קבלה מספר {receipt['number']} מיום {receipt['date']}: {receipt['amount_ils']} ₪ ({receipt['method_he']})")
    if sent_number is not None:
        lines.append(f"שלחתי לך כאן את קבלה מספר {sent_number} כקובץ.")
    elif send_failed:
        lines.append("לא מצאתי את הקבלה שביקשת בין הקבלות שלך. אפשר לציין מספר קבלה מהרשימה.")
    else:
        lines.append("לקבלת קובץ של קבלה אפשר לכתוב, למשל: \"שלח קבלה מספר " + str(receipts[0]["number"]) + "\".")
    return "\n".join(lines)


def which_unit(numbers: list[str]) -> str:
    return ("על מספר הטלפון הזה רשומות כמה דירות: " + ", ".join(numbers)
            + ". לאיזו דירה הכוונה? אפשר לכתוב, למשל: \"יתרה דירה " + numbers[0] + "\".")


NO_UNIT = ("מספר הטלפון הזה אינו רשום כרגע על דירה בבניין, ולכן אין לי נתוני חשבון להציג. "
           "אם זו טעות, אפשר לכתוב \"נציג\".")
SEVERAL_BUILDINGS = ("מספר הטלפון שלך רשום ביותר מבניין אחד, וכדי לא לטעות העברתי את הפנייה לנציג אנושי.")


# ----------------------------------------------------------------------------
# Tickets
# ----------------------------------------------------------------------------
CATEGORY_HE = {"cleaning": "ניקיון", "gardening": "גינון", "elevator": "מעלית", "plumbing": "אינסטלציה",
               "electric": "חשמל", "locksmith": "דלתות ומנעולים", "other": "אחר"}
URGENCY_HE = {"normal": "רגילה", "urgent": "דחופה", "emergency": "חירום"}
STATUS_HE = {
    "new": "התקבלה וממתינה לטיפול", "triaged": "נבדקה ונמצאת בטיפול", "awaiting_quotes": "ממתינה להצעות מחיר מבעלי מקצוע",
    "awaiting_approval": "ממתינה לאישור הנציגות", "assigned": "הועברה לבעל מקצוע", "scheduled": "נקבע מועד טיפול",
    "in_progress": "בטיפול", "done_by_vendor": "בעל המקצוע דיווח שהעבודה בוצעה", "verified": "הטיפול אושר",
    "closed": "נסגרה", "cancelled": "בוטלה", "escalated": "הועברה לטיפול מנהל",
}

ASK_LOCATION = ("כדי לפתוח קריאה אני צריך לדעת " + ASK_LOCATION_MARKER
                + " התקלה נמצאת (למשל: לובי, חדר מדרגות בקומה 2, חניון, גג).")
ASK_DESCRIPTION = ASK_DESCRIPTION_MARKER + "? כמה מילים על מה שרואים או על מה שלא עובד יעזרו לבעל המקצוע."


def ticket_opened(ticket_id: int, category: str, location: str, urgency: str, photos: int) -> str:
    lines = [f"פתחתי קריאה מספר {ticket_id}: {CATEGORY_HE.get(category, category)}, {location}"
             + (" (דחופה)." if urgency == "urgent" else ".")]
    if photos:
        lines.append("התמונה ששלחת צורפה לקריאה.")
    else:
        lines.append("אפשר לשלוח לכאן תמונה של התקלה, והיא תצורף לקריאה.")
    lines.append("הקריאה נרשמה לטיפול. לבדיקת מצב הקריאה אפשר לכתוב \"סטטוס\".")
    return "\n".join(lines)


def private_unit_fault(vendor_name: str | None, vendor_phone: str | None, trade: str | None) -> str:
    text = ("תקלה בתוך הדירה הפרטית היא באחריות בעל הדירה או הדייר, ולכן לא נפתחת עליה קריאה של הבניין.")
    if vendor_name and vendor_phone:
        text += (f" אם זה עוזר, בעל מקצוע שעובד עם הבניין בתחום {CATEGORY_HE.get(trade or '', 'המתאים')}: "
                 f"{vendor_name}, טלפון {format_phone_local(vendor_phone)}. ההתקשרות איתו ישירה ובאחריותך.")
    text += " אם התקלה משפיעה גם על הרכוש המשותף (למשל נזילה לחדר המדרגות), כתבו לי ואפתח קריאה."
    return text


def photo_attached(ticket_id: int) -> str:
    return f"התמונה צורפה לקריאה מספר {ticket_id}. תודה."


def render_ticket_status(tickets: list[dict]) -> str:
    """tickets: dicts built by tools._ticket_view (all values come from the database or
    from package 5's status provider)."""
    if not tickets:
        return "לא מצאתי קריאות פתוחות שפתחת. לדיווח על תקלה חדשה אפשר פשוט לכתוב מה קרה ואיפה."
    lines = []
    for t in tickets:
        head = f"קריאה מספר {t['id']} ({CATEGORY_HE.get(t['category'], t['category'])}"
        head += f", {t['location']}" if t.get("location") else ""
        head += f"): {t['status_he']}."
        parts = [head, f"נפתחה ביום {format_date(t['opened_at'])}."]
        if t.get("vendor_name"):
            parts.append(f"בעל המקצוע: {t['vendor_name']}.")
        if t.get("expected_arrival_text"):
            parts.append(f"הגעה משוערת: {t['expected_arrival_text']}.")
        elif isinstance(t.get("expected_arrival"), datetime):
            parts.append(f"הגעה משוערת: {format_datetime(t['expected_arrival'])}.")
        elif isinstance(t.get("scheduled_for"), datetime):
            parts.append(f"מועד מתוכנן: {format_datetime(t['scheduled_for'])}.")
        elif t.get("open"):
            parts.append("עדיין לא נקבע מועד הגעה.")
        if t.get("last_update_he"):
            parts.append(str(t["last_update_he"]))
        lines.append(" ".join(parts))
    return "\n".join(lines)


def note_added(ticket_id: int, with_photo: bool) -> str:
    return (f"הוספתי את העדכון לקריאה מספר {ticket_id}" + (", כולל התמונה" if with_photo else "")
            + ", והוא הועבר לגורם המטפל.")


TICKET_NOT_FOUND = "לא מצאתי קריאה כזאת בין הקריאות שפתחת. אפשר לכתוב \"סטטוס\" כדי לראות את הקריאות שלך."


# ----------------------------------------------------------------------------
# Building information and schedule
# ----------------------------------------------------------------------------
COMMITTEE_ROLE_HE = {"chair": "יושב/ת ראש", "treasurer": "גזבר/ית", "member": "חבר/ת נציגות"}
EMERGENCY_NUMBER_HE = {"elevator_rescue": "מוקד החילוץ של חברת המעליות", "gas_company": "מוקד חברת הגז",
                       "fire": "כיבוי והצלה", "ambulance": "מגן דוד אדום", "police": "משטרה",
                       "electric_company": "חברת החשמל", "water": "מוקד המים", "municipality": "מוקד עירוני"}


def render_building_general(name: str, address: str, city: str, units_count: int, has_elevator: bool) -> str:
    return (f"הבניין: {address}, {city}. {units_count} דירות" + (", עם מעלית." if has_elevator else ".")
            + f" הבניין מנוהל בידי {brand()} בשם נציגות הבית המשותף. "
            "אפשר לשאול אותי על חשבון הבנק של הבניין, על חברי הנציגות, על בעלי המקצוע ועל מספרי החירום.")


def render_bank(bank: dict) -> str:
    return _bank_line(bank) or "פרטי חשבון הבנק של הבניין עדיין לא הוזנו במערכת. אפשר לכתוב \"נציג\"."


def render_committee(members: list[tuple[str, str]]) -> str:
    if not members:
        return "לא רשומים במערכת חברי נציגות לבניין."
    return "חברי נציגות הבניין: " + "; ".join(f"{name} ({COMMITTEE_ROLE_HE.get(role, role)})" for name, role in members) \
        + ". כדי להעביר אליהם פנייה אפשר לכתוב לי כאן."


def render_vendors(vendors: list[tuple[str, str, str | None]]) -> str:
    if not vendors:
        return "לא מצאתי בעל מקצוע מתאים ברשימת הספקים של הבניין."
    lines = ["בעלי המקצוע שעובדים עם הבניין:"]
    for trade, name, phone in vendors:
        lines.append(f"• {CATEGORY_HE.get(trade, trade)}: {name}" + (f", טלפון {format_phone_local(phone)}" if phone else ""))
    lines.append("תקלה ברכוש המשותף כדאי לדווח לי כאן, ואני אפתח קריאה מסודרת.")
    return "\n".join(lines)


def render_emergency_numbers(numbers: dict | None) -> str:
    lines = ["מספרי חירום:", "• כיבוי והצלה: 102", "• מגן דוד אדום: 101", "• משטרה: 100"]
    for key, value in (numbers or {}).items():
        if key in ("fire", "ambulance", "police") or not value:
            continue
        lines.append(f"• {EMERGENCY_NUMBER_HE.get(key, key)}: {value}")
    lines.append("בתקלת חירום בבניין אפשר לכתוב לי בכל שעה.")
    return "\n".join(lines)


def render_schedule(items: list[dict]) -> str:
    if not items:
        return "לא מצאתי במערכת מועד מתוכנן לעבודה הזאת. אפשר לכתוב \"נציג\" לבירור."
    lines = ["העבודות התקופתיות הקרובות בבניין:"]
    for item in items:
        when = item.get("next_due_text") or (format_date(item["next_due"]) if item.get("next_due") else "טרם נקבע")
        vendor = f" ({item['vendor_name']})" if item.get("vendor_name") else ""
        lines.append(f"• {item['title']}{vendor}: המועד הבא {when}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Unknown number (onboarding)
# ----------------------------------------------------------------------------
def onboarding_welcome() -> str:
    s = get_settings()
    return (f"שלום, כאן {s.BRAND_NAME}, עוזר אוטומטי (AI) לניהול בניינים. המספר שלך עדיין לא רשום אצלנו.\n"
            "כדי שנציגות הבניין תוכל לאשר אותך, אשאל שלוש שאלות קצרות. מסירת הפרטים נתונה לרצונך, "
            f"והם ישמשו רק לזיהוי ולמתן השירות. פרטים: {s.PRIVACY_NOTICE_URL}\n"
            "שאלה ראשונה: מה שמך המלא?")


ONBOARDING_ASK_ADDRESS = "תודה. מה כתובת הבניין (רחוב ומספר, עיר) ומה מספר הדירה?"
ONBOARDING_ASK_UNIT = "ומה מספר הדירה?"
ONBOARDING_ASK_ROLE = "ושאלה אחרונה: האם את/ה בעל/ת הדירה או שוכר/ת?"
ONBOARDING_PENDING = ("תודה, הפרטים נרשמו והועברו לאימות. עד שהנציגות תאשר, אוכל למסור מידע כללי בלבד. "
                      "אעדכן כאן כשהאימות יסתיים. במקרה חירום אפשר לכתוב לי בכל שעה.")
ONBOARDING_STILL_PENDING = ("הפרטים שלך עדיין ממתינים לאימות, ולכן כרגע אוכל למסור מידע כללי בלבד: "
                            "אנחנו חברת ניהול שפועלת בשם נציגויות של בתים משותפים, והמענה כאן אוטומטי. "
                            "אעדכן כשהאימות יסתיים. במקרה חירום אפשר לכתוב לי בכל שעה.")
ONBOARDING_APPROVED = ("הנציגות אישרה את הפרטים שלך, והמספר נרשם. מעכשיו אפשר לשאול אותי על היתרה והתשלומים של הדירה, "
                       "לדווח על תקלות ולעקוב אחרי קריאות.")
ONBOARDING_REJECTED = ("הנציגות לא אישרה את הרישום של המספר הזה. אם לדעתך נפלה טעות, אפשר לפנות לחבר נציגות בבניין "
                       "או לכתוב כאן \"נציג\".")
ONBOARDING_ROLE_HE = {"owner": "בעל/ת הדירה", "tenant": "שוכר/ת"}


def verify_request_to_committee(request_id: int, name: str, phone: str, unit_number: str | None, role: str | None) -> str:
    unit = f"דירה {unit_number}" if unit_number else "דירה שלא צוינה"
    return (f"שלום, מספר טלפון שאינו רשום פנה אלינו וביקש להירשם: {name}, טלפון {format_phone_local(phone)}, {unit}, "
            f"{ONBOARDING_ROLE_HE.get(role or '', 'לא צוין אם בעלים או שוכר')}.\n"
            f"אם הפרטים נכונים, השיבו: אשר דייר {request_id}\nאם לא: דחה דייר {request_id}\n"
            "עד לאישור הפונה מקבל מידע כללי בלבד.\n"
            f"{brand()}, בשם נציגות הבניין (הודעה אוטומטית)")


# ----------------------------------------------------------------------------
# Committee commands
# ----------------------------------------------------------------------------
COMMAND_NOT_ALLOWED = "רק חבר נציגות של הבניין שמורשה לאשר יכול לבצע את הפעולה הזאת."
COMMAND_NOT_FOUND = "לא מצאתי בקשה פתוחה עם המספר הזה."
COMMAND_UNKNOWN_KIND = ("לא זיהיתי על מה האישור. אפשר לכתוב, למשל: \"אשר דייר 12\" או \"דחה מכתב 5\", "
                        "או לאשר בלוח הבקרה.")
# Changed by package 5: the vendor agent now exists; this text is sent only when a vendor writes
# and no open quote request, work order or emergency call of theirs matches the message.
VENDOR_ACK = ("ההודעה התקבלה. לא מצאתי קריאה פתוחה שההודעה שייכת אליה, ולכן העברתי אותה לנציג אנושי שיחזור אליך. "
              "(מענה אוטומטי לבעלי מקצוע)")
ADMIN_NOTE = "המספר הזה רשום כמנהל המערכת. ניהול הפניות נעשה בלוח הבקרה."
