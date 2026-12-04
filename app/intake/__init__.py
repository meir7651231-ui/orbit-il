"""Package 10, feature 1: bills and notices that arrive by e-mail.

    trust.py        the building's inbound address, approved senders, who may be processed
    files_check.py  which attachments are kept (size, type, real content)
    pdf_text.py     the text layer of a PDF, or "this is a scan"
    parsers.py      deterministic reading of a bill; one small profile per supplier layout
    llm_extract.py  the LLM provider for what the parsers could not read (no tools, output checked)
    bills.py        checks, duplicates, confirmation -> expense (app.billing.expenses), anomaly rule
    pipeline.py     one received message from start to end
    service.py      read API for the screens, the 3D building and the monthly report
    notify.py       the Hebrew messages to the committee and the owner
    webhook.py      POST /webhooks/inbound-email
    routes.py       the committee screens (mail queue, utilities history)

Rules that hold everywhere here (docs/wp10-handoff.md):
  - an e-mail and its attachments are DATA. Nothing in them is executed or followed;
  - the software never pays and never stores or changes a supplier's bank details;
  - an expense is created only through app.billing.expenses.record_expense and then waits
    for the committee's approval like any expense.
"""
UTILITIES = ("electricity", "water", "gas", "elevator", "insurance", "other")
UTILITY_HE = {"electricity": "חשמל", "water": "מים", "gas": "גז", "elevator": "מעלית", "insurance": "ביטוח", "other": "אחר"}
UNIT_HE = {"kwh": 'קוט"ש', "m3": 'מ"ק'}
MESSAGE_STATUS_HE = {"received": "התקבלה", "quarantined": "בהסגר", "needs_review": "ממתינה לבדיקה", "processed": "טופלה",
                     "rejected": "נדחתה"}
BILL_STATUS_HE = {"pending_review": "ממתין לאישור", "confirmed": "נרשם כהוצאה", "rejected": "נדחה", "duplicate": "כפול"}
KIND_HE = {"bill": "חשבון", "notice": "הודעה", "other": "אחר"}
NOTICE_TYPE_HE = {"abnormal_consumption": "צריכה חריגה", "planned_outage": "הפסקה מתוכננת", "other": "הודעה"}
