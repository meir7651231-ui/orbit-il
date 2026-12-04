"""Every Hebrew text of the dispatch package: messages to vendors, to reporters, to the
committee and to the owner. Plain, polite Hebrew (plan chapter 7). No text here is
written by a model.

Amounts arrive already formatted ("1,200.00") from app.billing.common.ils; dates from
app.core.timeutil. Messages that the system starts end with the automatic signature;
replies inside a conversation do not (app.agent.conversation adds the identification).
"""
from __future__ import annotations

from datetime import date, datetime

from app.agent.texts import CATEGORY_HE, STATUS_HE, URGENCY_HE  # noqa: F401  (one vocabulary for residents and vendors)
from app.core.config import get_settings
from app.core.phones import format_phone_local
from app.core.timeutil import HEBREW_WEEKDAYS, format_date


def _brand() -> str:
    return get_settings().BRAND_NAME


def _sign() -> str:
    return f"{_brand()}, בשם נציגות הבניין (הודעה אוטומטית)"


def weekday_date(day: date) -> str:
    """'יום שלישי, 8.12.2026'."""
    return f"{HEBREW_WEEKDAYS[day.weekday()]}, {format_date(day)}"


def contact_text(person) -> str:
    if person is None:
        return "יימסר בהמשך"
    return f"{person.full_name}, {format_phone_local(person.phone_e164)}" if person.phone_e164 else person.full_name


# ----------------------------------------------------------------------------
# Vendors: quotes
# ----------------------------------------------------------------------------
def _photos_line(count: int) -> str:
    return ("\nמצורפת תמונה." if count == 1 else f"\nמצורפות {count} תמונות.") if count else ""


def quote_request(vendor_name: str, ticket_id: int, address: str, city: str, summary: str, photos: int) -> str:
    return (f"שלום {vendor_name},\n"
            f"נבקש הצעת מחיר לעבודה בבניין ב{address}, {city} (קריאה מספר {ticket_id}):\n{summary}.{_photos_line(photos)}\n"
            "נא להשיב כאן במחיר סופי בשקלים, לציין אם הוא כולל מע\"מ, ומתי אפשר לבצע. אפשר להוסיף תקופת אחריות.\n"
            "אם העבודה לא מתאימה, אפשר להשיב \"לא רלוונטי\".\n" + _sign())


def quote_reminder(vendor_name: str, ticket_id: int, summary: str) -> str:
    return (f"שלום {vendor_name},\nתזכורת: עדיין לא קיבלנו הצעת מחיר לקריאה מספר {ticket_id} ({summary}).\n"
            "נא להשיב במחיר סופי, אם הוא כולל מע\"מ, ומתי אפשר לבצע. אם לא נקבל תשובה עד מחר, הבקשה תיסגר.\n" + _sign())


def quote_recorded(ticket_id: int, amount_ils: str, includes_vat: bool, gross_ils: str, eta_text: str | None,
                   warranty: str | None) -> str:
    price = f"{amount_ils} ₪ כולל מע\"מ" if includes_vat else f"{amount_ils} ₪ לפני מע\"מ ({gross_ils} ₪ כולל מע\"מ)"
    lines = [f"תודה. רשמתי את ההצעה לקריאה מספר {ticket_id}: {price}."]
    if eta_text:
        lines.append(f"מועד ביצוע: {eta_text}.")
    if warranty:
        lines.append(f"אחריות: {warranty}.")
    lines.append("ההצעה הועברה לנציגות הבניין, ונעדכן כשתתקבל החלטה. אם משהו לא נרשם נכון, אפשר לשלוח כאן את ההצעה המתוקנת.")
    return "\n".join(lines)


def quote_clarify(ticket_id: int, *, has_amount: bool, amount_ils: str | None, has_vat: bool) -> str:
    if has_amount and not has_vat:
        return (f"תודה. לגבי קריאה מספר {ticket_id}: האם המחיר של {amount_ils} ₪ כולל מע\"מ? "
                "נא להשיב, למשל: \"" + f"{amount_ils.split('.')[0]} כולל מע\"מ" + "\".")
    return (f"תודה. כדי לרשום את ההצעה לקריאה מספר {ticket_id} אני צריך מחיר סופי אחד בשקלים, ולדעת אם הוא כולל מע\"מ. "
            "למשל: \"1,200 כולל מע\"מ, ביום שלישי\". אם צריך לראות את המקום לפני מתן מחיר, אפשר לכתוב \"נציג\".")


def quote_fix_unclear(ticket_id: int) -> str:
    return (f"ההצעה שלך לקריאה מספר {ticket_id} כבר רשומה ונמצאת אצל נציגות הבניין. "
            "לתיקון ההצעה אפשר לשלוח מחיר סופי חדש ולציין אם הוא כולל מע\"מ.")


UNCLEAR_TO_HUMAN = "לא הצלחתי להבין את הפרטים, ולכן העברתי את ההודעות לנציג אנושי שיחזור אליך."
DECLINE_ACK = "תודה על העדכון, רשמתי."
VENDOR_HUMAN_ACK = "העברתי את ההודעה לנציג אנושי, שיחזור אליך בהקדם."


# ----------------------------------------------------------------------------
# Vendors: work order, schedule, completion, invoice
# ----------------------------------------------------------------------------
def price_terms(approved_agorot: int | None, *, contract: bool = False, capped: bool = False, emergency: bool = False) -> str:
    from app.billing.common import ils

    if contract:
        return "במסגרת חוזה השירות עם הבניין, בלי חיוב נפרד"
    amount = ils(approved_agorot or 0)
    if emergency:
        return (f"בלי אישור נוסף מותר לבצע רק את מה שנדרש להפסקת הסכנה או הנזק, עד {amount} ₪ כולל מע\"מ. "
                "המשך התיקון טעון הצעת מחיר ואישור")
    if capped:
        return f"מאושר עד {amount} ₪ כולל מע\"מ. עבודה מעבר לסכום הזה טעונה אישור מראש"
    return f"המחיר המאושר: {amount} ₪ כולל מע\"מ. חריגה מהמחיר טעונה אישור מראש"


def work_order(vendor_name: str, ticket_id: int, address: str, city: str, summary: str, contact_name: str | None,
               contact_phone: str | None, price_text: str, photos: int, *, again: bool = False) -> str:
    contact = f"{contact_name}, {contact_phone}" if contact_name and contact_phone else (contact_name or "יימסר בהמשך")
    head = "הזמנת עבודה (נשלחת שוב)" if again else "הזמנת עבודה"
    return (f"שלום {vendor_name},\n{head}, קריאה מספר {ticket_id}.\n"
            f"כתובת: {address}, {city}.\nאיש קשר: {contact}.\nהעבודה: {summary}.\n{price_text}.{_photos_line(photos)}\n"
            "נא להשיב כאן באיזה יום ובאיזו שעה תגיע. בסיום העבודה נא לשלוח \"בוצע\" עם תמונה, "
            "וחשבונית על שם נציגות הבית המשותף עם מספר הקריאה.\n" + _sign())


def recurring_order(vendor_name: str, ticket_id: int, address: str, title: str, when_text: str) -> str:
    return (f"שלום {vendor_name},\nמשימה תקופתית לפי חוזה השירות, קריאה מספר {ticket_id}: {title}, בבניין ב{address}.\n"
            f"המועד לפי הלוח: {when_text}. אם המועד משתנה, נא לכתוב כאן את המועד החדש.\n"
            "בסיום נא להשיב \"בוצע\", רצוי עם תמונה.\n" + _sign())


def photo_caption(ticket_id: int) -> str:
    return f"תמונה מהמקום, קריאה מספר {ticket_id}"


def work_order_reminder(vendor_name: str, ticket_id: int, address: str, summary: str) -> str:
    return (f"שלום {vendor_name},\nתזכורת: נשלחה אליך הזמנת עבודה לקריאה מספר {ticket_id} בבניין ב{address} ({summary}), "
            "ועדיין לא קיבלנו מועד הגעה.\nנא להשיב כאן באיזה יום ובאיזו שעה תגיע, או \"לא יכול\" אם העבודה לא מתאימה.\n" + _sign())


def schedule_ack(ticket_id: int, when_text: str) -> str:
    return (f"תודה. רשמתי הגעה לקריאה מספר {ticket_id}: {when_text}. עדכנתי את הדייר שדיווח. "
            "בסיום נא לשלוח \"בוצע\" עם תמונה.")


def schedule_clarify(ticket_id: int) -> str:
    return (f"לגבי קריאה מספר {ticket_id}: באיזה יום ובאיזו שעה תגיע? למשל: \"מחר ב-10\" או \"יום שלישי בבוקר\".")


def work_hint(ticket_id: int) -> str:
    return (f"לגבי קריאה מספר {ticket_id}: בסיום העבודה נא להשיב \"בוצע\" (רצוי עם תמונה). "
            "לשינוי המועד אפשר לכתוב את המועד החדש, ולכל דבר אחר: \"נציג\".")


TODAY = "היום"
NOT_SET = "טרם נקבע"
COMPLETION_REQUEST_SHORT = "אם העבודה הסתיימה, נא להשיב \"בוצע\" עם תמונה"
INVOICE_REQUEST_SHORT = "נא לשלוח חשבונית על שם נציגות הבית המשותף"


def visit_reminder(vendor_name: str, ticket_id: int, address: str, summary: str, when_text: str) -> str:
    return (f"שלום {vendor_name},\nתזכורת לביקור {when_text}: קריאה מספר {ticket_id} בבניין ב{address} ({summary}).\n"
            "אם יש שינוי במועד, נא לעדכן כאן. בסיום נא לשלוח \"בוצע\" עם תמונה.\n" + _sign())


def completion_request(vendor_name: str, ticket_id: int, address: str, summary: str) -> str:
    return (f"שלום {vendor_name},\nהאם הטיפול בקריאה מספר {ticket_id} בבניין ב{address} ({summary}) הסתיים?\n"
            "אם כן, נא להשיב \"בוצע\" עם תמונה של התוצאה. אם נקבע מועד אחר, נא לכתוב אותו כאן.\n" + _sign())


def arrived_ack(ticket_id: int) -> str:
    return f"תודה, רשמתי שהתחלת לטפל בקריאה מספר {ticket_id}. בסיום נא לשלוח \"בוצע\" עם תמונה."


def done_ack(ticket_id: int, *, needs_invoice: bool, has_invoice: bool, has_reporter: bool = True) -> str:
    text = f"תודה, רשמתי שהעבודה בקריאה מספר {ticket_id} בוצעה."
    if has_reporter:
        text += " נבדוק מול הדייר שדיווח שהתקלה טופלה."
    if needs_invoice and not has_invoice:
        text += ("\nנא לשלוח כאן חשבונית (תמונה ברורה או PDF) על שם \"נציגות הבית המשותף\" בכתובת הבניין, "
                 "עם מספר הקריאה. בלי חשבונית העבודה לא תיכנס לרשימת התשלומים.")
    return text


def photo_saved(ticket_id: int) -> str:
    return f"התמונה נשמרה בקריאה מספר {ticket_id}. אם העבודה הסתיימה, נא להשיב \"בוצע\"."


def invoice_request(ticket_id: int) -> str:
    return (f"לגבי קריאה מספר {ticket_id}: עדיין חסרה חשבונית. נא לשלוח כאן תמונה ברורה או PDF של חשבונית "
            "על שם \"נציגות הבית המשותף\", עם מספר הקריאה.")


def invoice_ack(ticket_id: int, amount_ils: str | None) -> str:
    if amount_ils is None:
        return (f"תודה, החשבונית לקריאה מספר {ticket_id} התקבלה. מה הסכום הכולל בחשבונית, כולל מע\"מ? "
                "נא להשיב במספר בלבד.")
    return (f"תודה, החשבונית לקריאה מספר {ticket_id} התקבלה, על סך {amount_ils} ₪ כולל מע\"מ. "
            "היא תועבר לנציגות לאישור ולתשלום מחשבון הבניין, אחרי שהדייר יאשר שהתקלה טופלה.")


INVOICE_ASK_AMOUNT = "לא הצלחתי לקרוא את הסכום. מה הסכום הכולל בחשבונית, כולל מע\"מ? נא להשיב במספר אחד בלבד."


def invoice_reminder(vendor_name: str, ticket_id: int, summary: str) -> str:
    return (f"שלום {vendor_name},\nהעבודה בקריאה מספר {ticket_id} ({summary}) אושרה, אבל עדיין לא קיבלנו חשבונית.\n"
            "נא לשלוח כאן תמונה ברורה או PDF של חשבונית על שם \"נציגות הבית המשותף\", עם מספר הקריאה. "
            "בלי חשבונית התשלום אינו יכול לצאת.\n" + _sign())


REOPEN_PRICE_TEXT = "תיקון חוזר במסגרת האחריות, בלי תשלום נוסף"


def reopened_to_vendor(vendor_name: str, ticket_id: int, address: str, summary: str, note: str) -> str:
    said = f"\nמה שנמסר: {' '.join(note.split())[:200]}." if note and note.strip() else ""
    return (f"שלום {vendor_name},\nהדייר שדיווח על קריאה מספר {ticket_id} בבניין ב{address} ({summary}) מסר שהתקלה לא טופלה.{said}\n"
            f"נבקש לחזור ולתקן. {REOPEN_PRICE_TEXT}. נא להשיב כאן מתי תגיע.\n" + _sign())


# ----------------------------------------------------------------------------
# Vendors: emergencies
# ----------------------------------------------------------------------------
EMERGENCY_CONTEXT = "כוננות חירום"
UNVERIFIED_REPORTER = "מספר שאינו רשום בבניין (לא מאומת)"
CANCELLED_TO_VENDOR = "הקריאה בוטלה, ואין צורך להגיע או לשלוח הצעה"
CANCELLED_STATUS = "הקריאה בוטלה"
CANCELLED_DETAIL = "אם התקלה עדיין קיימת, אפשר לכתוב לנו כאן ונפתח קריאה חדשה"


def cancelled_to_vendor(vendor_name: str, ticket_id: int, summary: str) -> str:
    return f"שלום {vendor_name},\nלגבי קריאה מספר {ticket_id} ({summary}): {CANCELLED_TO_VENDOR}. תודה.\n" + _sign()


def cancelled_to_reporter(name: str, ticket_id: int, summary: str) -> str:
    return (f"שלום {name},\nעדכון על קריאה מספר {ticket_id} ({summary}): {CANCELLED_STATUS}.\n{CANCELLED_DETAIL}.\n" + _sign())
DETAIL_KIND = "פרט נוסף מהמדווח"
EMERGENCY_DECLINED_ACK = "רשמתי שאינך יכול להגיע. הקריאה מועברת מיד לכונן הבא."
EMERGENCY_ALREADY_TAKEN = "תודה. בינתיים כונן אחר כבר אישר הגעה לאירוע הזה, ואין צורך לצאת."
ON_CALL_REMOVED = ("רשמתי את בקשתך להפסיק לקבל קריאות חירום. לא יישלחו אליך יותר שיחות והודעות כוננות, "
                   "ומנהל החברה עודכן. הזמנות עבודה רגילות ימשיכו להגיע כרגיל.")


def emergency_call(vendor_name: str, address: str, city: str, kind_he: str, summary: str, ticket_id: int,
                   contact_name: str | None, contact_phone: str | None, limit_ils: str) -> str:
    contact = f"\nאיש קשר במקום: {contact_name}, {contact_phone}." if contact_name and contact_phone else ""
    return (f"קריאת חירום מ{address}, {city}: {kind_he}.\n{summary}.{contact}\n"
            f"קריאה מספר {ticket_id}. לאישור הגעה נא להשיב 1 (או להקיש 1 בשיחה הקולית). אם אינך יכול להגיע, נא להשיב 2.\n"
            f"בלי אישור נוסף מותר לבצע רק את הנדרש להפסקת הסכנה או הנזק, עד {limit_ils} ₪ כולל מע\"מ.\n"
            f"{vendor_name}, תודה. {_sign()}")


def emergency_detail(ticket_id: int, address: str, text: str) -> str:
    return f"עדכון לקריאת החירום מספר {ticket_id} ב{address}: {' '.join(text.split())[:400]}"


def emergency_accepted_ack(ticket_id: int, *, asked_eta: bool) -> str:
    text = f"תודה, רשמתי שאתה בדרך לקריאת החירום מספר {ticket_id}. פרטי האירוע נשלחו בהודעה נפרדת."
    return text + (" תוך כמה דקות תגיע בערך?" if asked_eta else "")


def emergency_how_to_answer(ticket_id: int) -> str:
    return f"קריאת החירום מספר {ticket_id} ממתינה לתשובתך. לאישור הגעה נא להשיב 1. אם אינך יכול להגיע, נא להשיב 2."


def eta_ack(minutes: int) -> str:
    return f"תודה, עדכנתי את הדייר שהגעתך צפויה {eta_text(minutes)}. בסיום הטיפול נא לשלוח \"בוצע\"."


def eta_hint(ticket_id: int) -> str:
    return (f"לגבי קריאת החירום מספר {ticket_id}: תוך כמה דקות תגיע? כשהטיפול מסתיים נא להשיב \"בוצע\". "
            "לכל דבר אחר: \"נציג\".")


def eta_text(minutes: int) -> str:
    if minutes == 60:
        return "בתוך כשעה"
    if minutes > 60 and minutes % 60 == 0:
        return f"בתוך כ-{minutes // 60} שעות"
    return f"בתוך כ-{minutes} דקות"


def eta_from(minutes: int, said_at: datetime) -> str:
    """For the resident's status: the estimate and when it was given (an estimate ages)."""
    return f"{eta_text(minutes)} (לפי הודעת בעל המקצוע בשעה {said_at:%H:%M})"


# ----------------------------------------------------------------------------
# Vendors: documents
# ----------------------------------------------------------------------------
DOCUMENT_HE = {"license": "הרישיון המקצועי", "insurance": "פוליסת הביטוח"}


def vendor_document_expiry(vendor_name: str, kind: str, expiry_text: str, expired: bool) -> str:
    state = f"פג בתאריך {expiry_text}" if expired else f"יפוג בתאריך {expiry_text}"
    tail = ("עד שיתקבל מסמך מעודכן לא נוכל להפנות אליך עבודות." if expired
            else "כדי שנוכל להמשיך להפנות אליך עבודות, נא לשלוח כאן צילום של המסמך המעודכן לפני המועד.")
    return f"שלום {vendor_name},\nלפי הרישום שלנו, תוקף {DOCUMENT_HE[kind]} שלך {state}.\n{tail}\n{_sign()}"


# ----------------------------------------------------------------------------
# Reporters (residents)
# ----------------------------------------------------------------------------
def visit_confirmation(name: str, address: str, vendor_name: str, when_text: str, summary: str, ticket_id: int) -> str:
    return (f"שלום {name},\nנקבע ביקור של בעל מקצוע בבניין ב{address}: {vendor_name}, {when_text}.\n"
            f"העבודה: {summary} (קריאה מספר {ticket_id}).\n"
            "אם צריך לתאם גישה או שהמועד אינו מתאים, אפשר להשיב כאן.\n" + _sign())


def satisfaction_check(name: str, ticket_id: int, summary: str) -> str:
    return (f"שלום {name},\nבעל המקצוע דיווח שהטיפול בקריאה מספר {ticket_id} ({summary}) הסתיים.\n"
            "האם התקלה טופלה? אפשר להשיב \"כן\" או \"לא\". אם לא נקבל תשובה בתוך 48 שעות, נסגור את הקריאה.\n" + _sign())


def satisfaction_thanks(ticket_id: int) -> str:
    return f"תודה על העדכון. רשמתי שהתקלה בקריאה מספר {ticket_id} טופלה."


def satisfaction_reopened(ticket_id: int) -> str:
    return (f"תודה על העדכון, ומצטערים שהתקלה לא נפתרה. פתחתי מחדש את קריאה מספר {ticket_id} "
            "וביקשתי מבעל המקצוע לחזור ולתקן. נעדכן כשייקבע מועד.")


REPORTER_COMING_SHORT = "בעל מקצוע בדרך"
REPORTER_OWNER_SHORT = "הועברה לטיפול אישי של מנהל החברה"
REPORTER_OWNER_DETAIL = "במקרה של סכנה מיידית יש להתקשר ל-100, 101 או 102"


def reporter_vendor_coming(name: str, ticket_id: int, vendor_name: str, minutes: int | None) -> str:
    when = f" זמן ההגעה המשוער: {eta_text(minutes)}." if minutes is not None else " נעדכן כשיימסר זמן הגעה משוער."
    return (f"שלום {name},\nעדכון לקריאת החירום מספר {ticket_id}: {vendor_name} אישר הגעה ונמצא בדרך.{when}\n"
            f"{REPORTER_OWNER_DETAIL}.\n" + _sign())


def reporter_emergency_owner(name: str, ticket_id: int, *, tried: bool) -> str:
    lead = ("לא הצלחנו להשיג את הכוננים של הבניין, ולכן " if tried else "")
    return (f"שלום {name},\nעדכון לקריאת החירום מספר {ticket_id}: {lead}האירוע הועבר לטיפול אישי של מנהל החברה "
            f"ושל נציגות הבניין, והם עודכנו עכשיו.\n{REPORTER_OWNER_DETAIL}.\n" + _sign())


def second_report(description: str, location: str | None) -> str:
    where = f" ({location})" if location else ""
    return f"דיווח נוסף מדייר אחר{where}: {description}"


# What the resident sees in "status" (app.dispatch.jobs.ticket_status)
STATUS_VENDOR_COMING = "בעל המקצוע אישר הגעה ונמצא בדרך"
STATUS_NO_ETA_YET = "בעל המקצוע עדיין לא מסר זמן הגעה משוער."
STATUS_CALLING = "מזעיקים כונן"
STATUS_OWNER_HANDLING = "בטיפול אישי של מנהל החברה"
STATUS_WAITING_DATE = "הזמנת העבודה נשלחה לבעל המקצוע, ונעדכן כשייקבע מועד."
STATUS_WAITING_CONFIRMATION = "נשמח לדעת אם התקלה טופלה: אפשר להשיב \"כן\" או \"לא\"."


def status_merged(merged_id: int, ticket_id: int) -> str:
    return f"הדיווח צורף לקריאה מספר {ticket_id}, שנפתחה על אותה תקלה. מצב הקריאה:"


# ----------------------------------------------------------------------------
# Committee
# ----------------------------------------------------------------------------
def quote_line(quote_id: int, vendor_name: str, gross_ils: str, eta_text_: str | None, warranty: str | None,
               rating: float | None) -> str:
    parts = [f"הצעה {quote_id}: {vendor_name}, {gross_ils} ₪ כולל מע\"מ"]
    parts.append(f"ביצוע: {eta_text_}" if eta_text_ else "מועד ביצוע לא נמסר")
    if warranty:
        parts.append(warranty)
    parts.append(f"דירוג קודם {rating:.1f}" if rating is not None else "בלי דירוג קודם")
    return ", ".join(parts)


def quote_missing_line(vendor_name: str, status: str) -> str:
    return f"{vendor_name}: " + ("ממתינים להצעה" if status == "requested" else "לא התקבלה הצעה")


def reason_single(vendor_name: str) -> str:
    return f"התקבלה הצעה אחת, של {vendor_name}, כפי שנדרש לסכום הזה. ההמלצה היא לאשר אותה אם המחיר נראה סביר."


def reason_cheapest(vendor_name: str, diff_ils: str, *, tie: bool) -> str:
    if tie:
        return f"ההמלצה: {vendor_name}. המחיר זהה להצעה הבאה, ומועד הביצוע או הדירוג הקודם טובים יותר."
    return f"ההמלצה: {vendor_name}, ההצעה הזולה ביותר (זולה ב-{diff_ils} ₪ מההצעה הבאה), בלי יתרון מובהק להצעה אחרת."


def reason_better_rated(vendor_name: str, diff_ils: str, rating: float, cheapest_name: str, cheapest_rating: float) -> str:
    return (f"ההמלצה: {vendor_name}. ההצעה יקרה ב-{diff_ils} ₪ בלבד מהזולה ביותר ({cheapest_name}), "
            f"והדירוג הקודם גבוה בהרבה ({rating:.1f} לעומת {cheapest_rating:.1f}).")


REASON_CHOSEN = "ההצעה שנבחרה ואושרה."
COMPARISON_FOOTER = ("כל המחירים כוללים מע\"מ. החברה אינה מקבלת עמלה מאף ספק. הנציגות רשאית לבחור כל הצעה "
                     "ולהוסיף ספק משלה לבקשת ההצעות.")


def comparison_caption(ticket_id: int) -> str:
    return f"השוואת הצעות מחיר, קריאה מספר {ticket_id}"


def approval_request(ticket_id: int, address: str, summary: str, comparison: str, reason: str, amount_ils: str, *,
                     fewer: bool, wanted: int, received: int, corrected: bool = False) -> str:
    head = "הצעת המחיר עודכנה, ולכן נדרש אישור מחדש" if corrected else "נדרש אישור של חבר נציגות"
    lines = [f"{head} לתיקון בבניין ב{address}, קריאה מספר {ticket_id}: {summary}.", comparison, reason]
    if fewer:
        lines.append(f"שימו לב: התקבלו {received} הצעות מתוך {wanted} שנדרשות לסכום הזה.")
    lines.append(f"הסכום לאישור: {amount_ils} ₪ כולל מע\"מ.")
    lines.append(f"לאישור ההצעה המומלצת נא להשיב: אשר קריאה {ticket_id}. לדחייה: דחה קריאה {ticket_id}. "
                 "לבחירת הצעה אחרת: אשר הצעה ומספר ההצעה.")
    lines.append(_sign())
    return "\n".join(lines)


def approval_reminder(name: str, ticket_id: int, summary: str, *, second: bool) -> str:
    lead = "עדיין לא התקבלה החלטה" if second else "תזכורת: ממתינה לאישור"
    return (f"שלום {name},\n{lead} בקריאה מספר {ticket_id} ({summary}). העבודה לא תוזמן בלי אישור של חבר נציגות.\n"
            f"לאישור נא להשיב: אשר קריאה {ticket_id}. לדחייה: דחה קריאה {ticket_id}.\n" + _sign())


def approved_reply(ticket_id: int, vendor_name: str, amount_ils: str) -> str:
    return (f"האישור נרשם. הזמנת העבודה לקריאה מספר {ticket_id} נשלחה אל {vendor_name}, "
            f"על סך {amount_ils} ₪ כולל מע\"מ. נעדכן את הדייר שדיווח כשייקבע מועד.")


def rejected_reply(ticket_id: int) -> str:
    return (f"נרשם. העבודה בקריאה מספר {ticket_id} לא הוזמנה, והקריאה הועברה למנהל החברה להמשך טיפול "
            "(הצעות נוספות או סגירה).")


APPROVAL_CONFLICT = ("לא ניתן לרשום את האישור הזה ממך: חבר נציגות אינו מאשר תשלום לעצמו או עבודה שנוגעת לדירה שלו. "
                     "חבר נציגות אחר יכול לאשר.")
APPROVAL_NOT_WAITING = "הקריאה הזאת אינה ממתינה כרגע לאישור. הפרטים בלוח הבקרה."
EXPENSE_ALREADY_DECIDED = "ההוצאה הזאת כבר אינה ממתינה לאישור."


def expense_approval_request(expense_id: int, ticket_id: int, vendor_name: str, amount_ils: str, summary: str,
                             approved_ils: str, *, over: bool, emergency: bool) -> str:
    lines = [f"התקבלה חשבונית של {vendor_name} על סך {amount_ils} ₪ כולל מע\"מ, עבור קריאה מספר {ticket_id} ({summary}). "
             "החשבונית מצורפת."]
    if over:
        lines.append(f"שימו לב: הסכום גבוה מהסכום שאושר מראש ({approved_ils} ₪).")
    elif emergency:
        lines.append(f"העבודה הוזמנה כקריאת חירום, בתוך תקרת החירום של הבניין ({approved_ils} ₪).")
    else:
        lines.append(f"העבודה הוזמנה בלי אישור מוקדם, בתוך התקרה שנקבעה בהסכם ({approved_ils} ₪).")
    lines.append(f"לאישור ההוצאה לתשלום נא להשיב: אשר הוצאה {expense_id}. לדחייה: דחה הוצאה {expense_id}.")
    lines.append(_sign())
    return "\n".join(lines)


def invoice_caption(ticket_id: int, vendor_name: str) -> str:
    return f"חשבונית של {vendor_name}, קריאה מספר {ticket_id}"


def expense_approved_reply(expense_id: int, amount_ils: str) -> str:
    return f"הוצאה {expense_id} על סך {amount_ils} ₪ אושרה, ותיכנס לרשימת התשלומים הקרובה."


def expense_rejected_reply(expense_id: int) -> str:
    return f"נרשם. הוצאה {expense_id} לא אושרה, ומנהל החברה עודכן."


def committee_emergency(address: str, kind_he: str, who: str, summary: str, ticket_id: int, vendor_name: str | None,
                        limit_ils: str) -> str:
    action = (f"הכונן {vendor_name} מוזעק עכשיו בהודעה ובשיחה." if vendor_name
              else "אין כונן זמין למקרה הזה, ולכן מנהל החברה מוזעק עכשיו.")
    return (f"התראת חירום בבניין ב{address}: {kind_he}.\nדיווח: {who}. התיאור: {summary}.\n"
            f"קריאת חירום מספר {ticket_id} נפתחה. {action}\n"
            f"לפי ההסכם, בחירום מותר להזמין טיפול מיידי עד {limit_ils} ₪ בלי אישור מוקדם. נעדכן כאן בהמשך.\n" + _sign())


def committee_emergency_accepted(address: str, ticket_id: int, vendor_name: str, minute: int) -> str:
    return (f"עדכון לקריאת החירום מספר {ticket_id} ב{address}: {vendor_name} אישר הגעה "
            f"({minute} דקות אחרי הדיווח). דוח אירוע יישלח בבוקר.\n" + _sign())


def committee_accepted_short(vendor_name: str) -> str:
    return f"{vendor_name} אישר הגעה"


COMMITTEE_UNANSWERED_SHORT = "לא הושג כונן, מנהל החברה מטפל"


def committee_emergency_unanswered(address: str, ticket_id: int, names: list[str]) -> str:
    tried = f"הכוננים ({', '.join(names)}) לא ענו" if names else "אין כונן זמין למקרה הזה"
    return (f"עדכון לקריאת החירום מספר {ticket_id} ב{address}: {tried}. מנהל החברה הוזעק ומטפל אישית, "
            "ואנחנו מתקשרים גם אליך. אם ידוע לך בעל מקצוע זמין, אפשר להזמין אותו ולעדכן כאן.\n" + _sign())


INCIDENT_REPORT_SHORT = "דוח אירוע חירום מצורף"


def incident_caption(ticket_id: int) -> str:
    return f"דוח אירוע חירום, קריאה מספר {ticket_id}"


def incident_report_message(name: str, address: str, ticket_id: int, kind_he: str, vendor_name: str | None,
                            owner_called: bool) -> str:
    outcome = (f"{vendor_name} אישר הגעה וטיפל באירוע" if vendor_name
               else "האירוע הועבר לטיפול אישי של מנהל החברה" if owner_called else "האירוע עדיין בטיפול")
    return (f"שלום {name},\nמצורף דוח אירוע החירום בבניין ב{address} (קריאה מספר {ticket_id}, {kind_he}): {outcome}.\n"
            "בדוח: מי הוזעק, מתי, ומה הייתה התוצאה של כל ניסיון.\n" + _sign())


CHANNEL_HE = {"whatsapp": "הודעת וואטסאפ", "voice": "שיחה קולית"}
RESULT_HE = {"accepted": "אישר", "no_answer": "לא ענה", "declined": "מסר שאינו יכול", None: "ממתין"}
INCIDENT_OUTCOME_OWNER = "אף כונן לא אישר הגעה. מנהל החברה ויושב ראש הנציגות הוזעקו, והאירוע עבר לטיפול אישי."
INCIDENT_OUTCOME_OPEN = "האירוע עדיין בטיפול."


def incident_outcome_accepted(vendor_name: str, when_text: str, eta_minutes: int | None) -> str:
    eta = f" זמן ההגעה שמסר: {eta_text(eta_minutes)}." if eta_minutes is not None else ""
    return f"{vendor_name} אישר הגעה ({when_text}).{eta}"


def incident_limit_note(limit_ils: str) -> str:
    return (f"לפי הסכם הניהול, בחירום מותר להזמין בלי אישור מוקדם רק את הנדרש להפסקת הסכנה או הנזק, עד {limit_ils} ₪. "
            "החשבונית תועבר לנציגות לאישור כשתתקבל.")


def escalation_target_he(escalated_to: str | None) -> str:
    if not escalated_to:
        return ""
    if escalated_to.startswith("owner"):
        return "מנהל החברה"
    if escalated_to.startswith("committee"):
        return "יושב ראש הנציגות"
    return escalated_to


# ----------------------------------------------------------------------------
# Owner alerts (template owner_alert: "התראה למנהל (מותג): <text>")
# ----------------------------------------------------------------------------
_REASON_HE = {"license_expired": "תוקף הרישיון פג", "insurance_expired": "תוקף הביטוח פג", "inactive": "הספק אינו פעיל"}


def owner_vendor_ineligible(vendor_name: str, reason: str, expiry_text: str, context: str) -> str:
    return (f"הספק {vendor_name} לא שובץ ({context}): {_REASON_HE.get(reason, reason)} בתאריך {expiry_text}. "
            "נדרש מסמך מעודכן, או ספק חלופי")


def owner_expiry_list(findings: list[dict]) -> str:
    state_he = {"expired": "פג", "expiring": "יפוג", "missing": "לא הוזן"}
    parts = []
    for item in findings:
        when = f" ב-{format_date(item['expiry'])}" if item["expiry"] else ""
        parts.append(f"{item['name']}: {DOCUMENT_HE[item['kind']]} {state_he[item['state']]}{when}")
    return "מעקב רישיונות וביטוחים של ספקים: " + "; ".join(parts)


def owner_no_vendor(ticket_id: int, address: str, category_he: str, summary: str, *, offboarding: bool) -> str:
    if offboarding:
        return (f"קריאה {ticket_id} ב{address} ({summary}) דורשת הוצאה מעל התקרה המיידית, והבניין בתהליך סיום התקשרות. "
                "לא נפתחה התחייבות חדשה; נדרשת החלטה")
    return f"קריאה {ticket_id} ב{address} ({summary}): אין ספק זמין בתחום {category_he}. נדרש שיבוץ ידני"


def owner_fewer_vendors(ticket_id: int, address: str, asked: int, wanted: int) -> str:
    return (f"קריאה {ticket_id} ב{address} דורשת {wanted} הצעות מחיר, ונמצאו רק {asked} ספקים כשירים בתחום. "
            "אפשר להוסיף ספק לבקשה")


def owner_no_quotes(ticket_id: int, address: str, summary: str) -> str:
    return f"קריאה {ticket_id} ב{address} ({summary}): לא התקבלה אף הצעת מחיר. נדרש טיפול ידני"


def owner_vendor_unresponsive(vendor_name: str, ticket_id: int) -> str:
    return f"הספק {vendor_name} לא ענה לשתי בקשות להצעת מחיר ברצף (האחרונה: קריאה {ticket_id}). כדאי לבדוק מולו"


def owner_vendor_silent(ticket_id: int, address: str, vendor_name: str) -> str:
    return f"קריאה {ticket_id} ב{address}: הספק {vendor_name} לא קבע מועד, גם אחרי תזכורת. נדרשת התערבות"


def owner_vendor_declined(ticket_id: int, address: str, vendor_name: str) -> str:
    return f"קריאה {ticket_id} ב{address}: הספק {vendor_name} מסר שלא יבצע את העבודה. נדרש שיבוץ מחדש"


def owner_vendor_left_on_call(vendor_name: str, buildings: int) -> str:
    return f"הספק {vendor_name} ביקש להפסיק כוננות חירום והוסר מהכוננות ב-{buildings} בניינים. נדרש כונן חלופי"


def owner_on_call_unreliable(vendor_name: str, missed: int) -> str:
    return f"הכונן {vendor_name} לא ענה ל-{missed} קריאות חירום ברצף. לפי הנוהל יש להחליף אותו"


def owner_no_approver(ticket_id: int, address: str) -> str:
    return f"קריאה {ticket_id} ב{address} ממתינה לאישור, ואין בבניין חבר נציגות עם טלפון שמורשה לאשר"


def owner_approval_rejected(ticket_id: int, address: str, note: str) -> str:
    said = f" ההערה: {' '.join(note.split())[:200]}." if note and note.strip() else ""
    return f"קריאה {ticket_id} ב{address}: חבר נציגות דחה את הצעת המחיר.{said} נדרשת החלטה: הצעות נוספות או סגירה"


def owner_approval_timeout(ticket_id: int, address: str) -> str:
    return f"קריאה {ticket_id} ב{address} ממתינה לאישור הנציגות כבר 96 שעות, אחרי שתי תזכורות. נדרשת פנייה אישית"


def owner_expense_rejected(expense_id: int, amount_ils: str, note: str) -> str:
    said = f" ההערה: {' '.join(note.split())[:200]}." if note and note.strip() else ""
    return f"חבר נציגות דחה את הוצאה {expense_id} על סך {amount_ils} ₪.{said} נדרש בירור מול הספק"


def owner_invoice_over(ticket_id: int, vendor_name: str, amount_ils: str, approved_ils: str) -> str:
    return (f"קריאה {ticket_id}: החשבונית של {vendor_name} ({amount_ils} ₪) גבוהה מהסכום שאושר ({approved_ils} ₪). "
            "ההוצאה ממתינה לאישור הנציגות")


def owner_invoice_missing(ticket_id: int, vendor_name: str) -> str:
    return f"קריאה {ticket_id}: הספק {vendor_name} לא שלח חשבונית גם אחרי שתי תזכורות. הקריאה אינה יכולה להיסגר"


def owner_reopened(ticket_id: int, address: str, vendor_name: str, count: int) -> str:
    return f"קריאה {ticket_id} ב{address} נפתחה מחדש {count} פעמים (הספק: {vendor_name}). ייתכן שיש מחלוקת על איכות העבודה"


def owner_overdue(ticket_id: int, address: str, summary: str, urgency_he: str, status_he: str, vendor_name: str | None) -> str:
    vendor = f", הספק: {vendor_name}" if vendor_name else ""
    return f"קריאה {ticket_id} ב{address} ({summary}; {urgency_he}) פתוחה מעבר ליעד. מצב: {status_he}{vendor}"


def owner_bad_rule(title: str, rrule: str) -> str:
    return f"המשימה התקופתית \"{title}\" לא נפתחה: כלל החזרה אינו נתמך ({rrule})"


def owner_emergency(address: str, kind_he: str, who: str, phone: str, summary: str, ticket_id: int,
                    vendor_name: str | None) -> str:
    action = f"הכונן {vendor_name} מוזעק" if vendor_name else "אין כונן זמין, נדרש טיפול אישי מיידי"
    return (f"דיווח חירום: {kind_he}, {address}. מדווח: {who}, {phone}. תוכן: {summary}. "
            f"קריאה מספר {ticket_id}. {action}")


def owner_emergency_unanswered(address: str, ticket_id: int, summary: str, names: list[str]) -> str:
    tried = f"הכוננים לא ענו ({', '.join(names)})" if names else "אין כונן זמין"
    return f"חירום בלי מענה ב{address}, קריאה {ticket_id}: {summary}. {tried}. נדרש טיפול אישי מיידי"
