# יומן שינויים בחוזים: ממשקים (5.2) וסכמה (5.3)

לפי הכלל בפרק 7 של תוכנית האב: כל שינוי בחתימת ממשק או בסכמה נרשם כאן, עם ה-migration שמבצע אותו.

## חבילה 2 (migration `0001`, הסכמה הראשונית)

חתימות חמשת הממשקים זהות ל-5.2 (נבדק ב-`tests/core/test_adapters.py` מול הטקסט של התוכנית). כל 34 הטבלאות והשדות של 5.3 קיימים (נבדק ב-`tests/core/test_schema.py`). התוספות והסטיות:

### תוספות שנדרשו בעקבות חבילה 1

| # | מה | פירוט | למה |
|---|---|---|---|
| 1 | הגדרה `PRIVACY_NOTICE_URL` | משתנה סביבה ב-`app/core/config.py` וב-`.env.example` | שדה המיזוג `privacy_notice_url` ב-`fields.json` |
| 2 | טבלה חדשה `documents` | `building_id` (חובה), `unit_id`, `debt_case_id` (רשות), `doc_type` (`fee_resolution` / `committee_appointment` / `agreed_bylaws` / `land_registry_extract` / `delivery_proof` / `other`), `title`, `file_path`, `original_filename`, `content_type`, `size_bytes`, `uploaded_by_person_id`, `uploaded_at`, `notes` | מסמכים שהנציגות מעלה לתיק תביעה: פריטים 5, 6, 7, 8 ו-12 ב-`claim-file-checklist.md` |
| 3 | עמודה `vendors.available_shabbat_holidays` (בוליאני, ברירת מחדל לא) | זמינות הספק בשבת ובחג | תנאי הספקים (חבילה 1). **שימו לב:** מכשול 22 בתוכנית מזכיר שדה כזה ב-`building_vendors`; הוא נשמר ברשומת הספק, כפי שהוגדר במשימה. אם חבילה 5 תצטרך ערך שונה לכל בניין, תוסיף עמודה ב-migration משלה |

### תוספות נוספות לסכמה (כולן מוסיפות בלבד; דבר לא הוסר ולא שונה שם)

| # | טבלה | עמודות | למה |
|---|---|---|---|
| 4 | `outbox` | `building_id`, `priority` (`normal`/`emergency`), `proactive`, `not_before`, `sent_at`, `provider_message_id`, `delivery_status`, `last_error` | חלון השליחה של 5.4 (קריטריון 9), מעקב מסירה וניסיונות חוזרים |
| 5 | `users` | `otp_hash`, `otp_expires_at`, `otp_attempts`, `active` | 5.3 מתאר "login באמצעות קוד חד-פעמי" במילים; אלה העמודות שמממשות אותו |
| 6 | `audit_log` | `building_id` (רשות) | סינון היומן לפי בניין בלוח הבקרה |
| 7 | `conversations` | `phone_e164` | 5.3: "person_id (או phone_e164 לא מזוהה)" |

### סטיות אחרות מ-5.3

| # | מה | פירוט |
|---|---|---|
| 8 | `agreements.building_id` אינו חובה | רשומות `privacy_notice_version` ו-`vendor_terms` הן כלל-חברתיות ונשמרות בלי בניין |
| 9 | טבלאות-בת בלי `building_id` | `unit_persons`, `payment_allocations`, `recurring_mandates`, `ticket_events`, `quotes`, `emergency_dispatches`, `messages`, `debt_actions`, `payment_plans`: בדיוק כמו ברשימת השדות של 5.3. הן מסוננות דרך רשומת האב (דירה, תשלום, קריאה, תיק חוב). כל טבלה שיש לה `building_id` ב-5.3 קיבלה אותו כחובה |
| 10 | ערכי enum נאכפים בקוד ולא ב-CHECK של מסד הנתונים | הוספת ערך בעתיד לא דורשת migration. השמה של ערך לא חוקי נכשלת מיד ב-Python |
| 11 | מפתח זר מעגלי `payments.receipt_id` ↔ `receipts.payment_id` | ב-PostgreSQL האילוץ נוסף אחרי יצירת שתי הטבלאות; ב-SQLite הוא בתוך `CREATE TABLE`. ה-migration מטפל בשני המקרים |
| 12 | טבלת `jobs` משמשת גם כפנקס אידמפוטנטיות של webhooks | שורות בשם `payment_event` (אירוע תשלום שנכשל או זוכה) ו-`voice_result` (תוצאת שיחה), עם `run_key` ייחודי |

### מבני הנתונים שמסביב לממשקים (5.2 נותן רק את שמות השדות בהערות)

הוגדרו ב-`app/adapters/base.py`: `InboundMessage`, `PaymentEvent`, `CallResult`, `LLMTurn` לפי ההערות בתוכנית; `PaymentLink(id, url, amount_agorot, expires_at)`, `ChargeResult(success, provider_payment_id, fee_agorot, error_code)`, `RefundResult(success, provider_refund_id, error_code)`, `InvoiceCustomer(name, address, tax_id, email, phone)`, `InvoiceLine(description, quantity, unit_price_agorot כולל מע"מ, vat_rate_pct)`, `IssuedDoc(provider_doc_id, number, pdf_path, total_agorot, vat_agorot)`, `ToolCall(id, name, arguments)`. `PaymentEvent.unit_ref` הוא `"<building_id>:<unit_id>"`; `status` הוא `succeeded` / `failed` / `refunded`.

### פורמטים של שדות JSON שהוגדרו בחבילה 2

- `assembly_resolutions.votes_for_units_json`: רשימה של `{"unit_id": int, "present": "self"|"proxy"|"absent", "vote": "for"|"against"|"abstain"|null}`. דירה שאינה ברשימה נחשבת נעדרת.

## חבילה 3 (migration `0002`, גבייה והנהלת חשבונות)

חתימות חמשת הממשקים (5.2) לא שונו. בסכמה (5.3) ארבעה שינויים, כולם ב-`app/core/migrations/versions/0002_billing_additions.py` וב-`app/core/models.py`. שום עמודה לא הוסרה ולא שונה שמה.

| # | טבלה | מה | למה |
|---|---|---|---|
| 13 | `payment_allocations` | `charge_id` כבר אינו חובה (NULL מותר) | שורת הקצאה בלי חיוב היא **יתרת זכות** של הדירה (תשלום יתר). כך סכום ההקצאות של כל תשלום שווה תמיד לסכום התשלום (קריטריון 3 של חבילה 3), גם כשאין עדיין חיוב לשייך אליו. כשנוצר חיוב חדש, שורת הזכות מקבלת את ה-`charge_id` שלו (או מתפצלת) |
| 14 | `payments` | עמודה חדשה `settled_bank_transaction_id` (מספר שלם, רשות, עם אינדקס, **בלי אילוץ מפתח זר**) | מקשרת תשלום אשראי/Bit לשורת הבנק שבה חברת הסליקה זיכתה אותו ("מתאים את זיכויי הסולק לתשלומים שנרשמו", 4.2 שלב 5). זיכוי אחד מכסה תשלומים רבים, ולכן `bank_transactions.matched_payment_id` אינו מספיק. בלי אילוץ מפתח זר כדי לא ליצור מעגל שני בין `payments` ל-`bank_transactions`; הקוד (`bank_import._match_settlement`) הוא היחיד שכותב את העמודה |
| 15 | `buildings` | עמודה חדשה `monthly_budget_agorot` (רשות) | התקציב החודשי שמתחלק בין הדירות בשיטת `by_area` (קריטריון 1). כשהיא ריקה, התקציב הוא סכום `units.monthly_fee_agorot` |
| 16 | `buildings` | עמודה חדשה `opening_bank_balance_agorot` (רשות) | יתרת חשבון הבנק לפני שורת הבנק הראשונה, לצורך השוויון החשבונאי (קריטריון 7). ממולאת לבד ביבוא דף הבנק הראשון (היתרה בשורה הראשונה פחות סכומה). כשהיא ריקה, היא נגזרת מהשורה הראשונה שקיימת, ואם אין בה יתרה: 0 |

### ערכים ופורמטים שהוגדרו בחבילה 3 (בלי שינוי סכמה)

- `payments`: תשלום שבוטל (זיכוי מהסולק, צ'ק שחזר, הקלדה שגויה) אינו נמחק. נוספת שורת תשלום **בסכום שלילי**, עם `provider_payment_id = "reversal:<id של התשלום המקורי>"` והקצאות שליליות שמשקפות את המקור.
- `expenses.category`: `"עמלות סליקה"` (עמלת הסולק על כל תשלום; `invoice_number = "fee:<payment id>"`, או `"transfer:<bank transaction id>"` לעמלת העברה של הסולק), `"עמלות בנק"` (נרשמת אוטומטית מדף הבנק), `"דמי ניהול"` (חשבונית החברה; `invoice_number` = `company_invoices.provider_doc_id`).
- `payment_plans.installments_json`: רשימה של `{"due_date": "YYYY-MM-DD", "amount_agorot": int}`. `payment_plans.status`: `active` / `broken` / `completed` / `cancelled`.
- `payment_batches.items_json`: רשימה של `{"expense_id", "vendor_id", "vendor", "category", "amount_agorot", "invoice_number"}`.
- `debt_actions.delivery_proof`: `"whatsapp:outbox:<id>,<id>"` (שורות ה-`outbox` שנשאו את ההודעה), עם קידומת `"committee_list;"` או `"committee;"` כשההודעה נשלחה לנציגות, או `"undeliverable:no_phone"`. `debt_actions.document_file_path`: ה-PDF שנשלח; בתזכורות 1 ו-2: קובץ טקסט עם נוסח ההודעה; ביום 75: קובץ ה-ZIP.
- `debt_cases.opened_at` הוא רגע "יום 10" של התיק; ספירת הימים היא `opened_at` פחות 10 ימים.
- `jobs`: שורות אידמפוטנטיות נוספות בשם `payment_request` (`payment_request:<unit_id>:<period>`) ו-`collection_status` (`collection_status:<building_id>:<period>`).
- `audit_log.action` חדשים: `bank_statement_imported`, `bank_line_ignored`, `charge_cancelled`, `payment_reversed`, `mandate_cancelled`, `recurring_charge_failed`, `warning_letter_approved`, `payment_plan_approved`, `payment_plan_broken`, `debt_contact`, `debt_ladder_error`, `claim_file_built`.
- שמות תבניות הוואטסאפ שהחבילה שולחת (חבילה 4 מגישה ל-Meta תבניות באותם שמות): `payment_request`, `payment_receipt` (מסמך), `debt_reminder_1`, `debt_reminder_2`, `debt_notice`, `debt_warning_letter`, `recurring_charge_failed`, `committee_collection_status`, `committee_debt_followup`, `committee_approve_warning_letter`, `committee_claim_file_ready`, `committee_payment_batch`, `committee_management_invoice`. ב-`params` של כל תבנית יש שדות בשמות, ועוד `text`: הנוסח המלא בעברית.

### שינויים בקוד של חבילה 2 (בלי שינוי חוזה)

| # | קובץ | מה | למה |
|---|---|---|---|
| 17 | `app/core/webhooks.py`, `app/core/mock_routes.py` | `begin_immediate(db)` בתחילת `POST /webhooks/payments` ו-`GET /mock/pay/{id}` | מספר הקבלה נלקח בתוך הטרנזקציה של ה-webhook; כך 20 webhooks בו-זמנית מקבלים מספרים רצופים במקום "database is locked" |
| 18 | `pyproject.toml` | `pypdf` עבר מתלויות הפיתוח לתלויות הריצה | איחוד קובצי PDF בתיק התביעה (מכתב + דף תיעוד, אישורי מסירה שהועלו) |
| 19 | `tests/conftest.py` | `import app.main` בראש הקובץ | ה-hook של חבילה 3 נרשם בזמן טעינת `app.billing.jobs`; בלי הטעינה המוקדמת, שחזור רשימות ה-hooks בסוף כל בדיקה היה מוחק אותו |
| 20 | `tests/core/test_scheduler.py` | הבדיקה "משימה בלי גוף מדולגת" משתמשת עכשיו ב-`ticket_sla_watch` במקום ב-`debt_ladder` | ל-`debt_ladder` יש עכשיו גוף (ההערה בבדיקה עצמה ציינה "package 3") |

## חבילה 4 (migration `0003`, סוכן הוואטסאפ לדיירים)

חתימות חמשת הממשקים (5.2) לא שונו. `LLMProvider.run_turn(system, history, tools)` משמש כמו שהוא: `tools` היא רשימת הגדרות כלים במבנה של Anthropic (`name`, `description`, `strict`, `input_schema`), ו-`history` במבנה Messages (כולל בלוקים של `tool_use` ו-`tool_result`).

### סכמה

| # | טבלה | מה | למה |
|---|---|---|---|
| 21 | `outbox` | עמודה חדשה `essential` (בוליאני, חובה, ברירת מחדל לא). ב-`app/core/migrations/versions/0003_agent_additions.py` | "הסר" (2.7): הודעה שאינה הודעת חובה לא נשלחת למי ש-`comms_level = essential_only`. הדגל נשמר בשורה כדי שהבדיקה תחזור גם ברגע השליחה, להודעה שחיכתה לבוקר. שורות שהיו בתור בזמן ה-migration מסומנות `essential`, כדי שיישלחו כפי שהיו נשלחות קודם |
| 22 | `outbox.status` | ערך חדש `suppressed` (בלי migration: ערכי enum נאכפים בקוד, סעיף 10 למעלה) | הודעה שלא נשלחה בגלל "הסר". נשארת כשורה, עם `last_error = "suppressed: recipient comms_level=essential_only"`, ואינה נספרת ככישלון |

### שינויים בקוד של חבילות 2 ו-3 (בלי שינוי חוזה)

| # | קובץ | מה | למה |
|---|---|---|---|
| 23 | `app/core/messaging.py` | פרמטר רשות `essential` ב-`enqueue` / `send_text` / `send_template` / `send_document`; אכיפת "הסר" בזמן ההכנסה לתור וב-`dispatch_due`; `ESSENTIAL_TEMPLATES`, `ESSENTIAL_TEMPLATE_PREFIXES`, `is_essential()` | חבילה 2 השאירה את האכיפה לחבילה 4. קריאה קיימת בלי הפרמטר מתנהגת כמו קודם, מלבד מקרה אחד: הודעה יזומה שאינה חיוב ואינה חירום, לנמען שכתב "הסר" |
| 24 | `app/billing/notify.py` | `send` ו-`send_file` מעבירים `essential=True` | הודעות הגבייה הן הודעות חובה (הקבלה נשלחת כמסמך, ובלי הסימון הייתה נחסמת) |
| 25 | `app/adapters/mock_llm.py` | התאמה לפי מילים שלמות (עם תחיליות עבריות) במקום תת-מחרוזת; שדות חדשים ב-`Rule`: `whole_word`, `after_assistant`, `args_ctx`, `unless`; השלמת ארגומנטים לפי `input_schema` של הכלי; טבלת כללים מורחבת | סעיף 11 ב"מה נשאר פתוח" של חבילה 2 ("גז" בתוך "גזבר"). `Rule(keywords, tool, args, text, confident)` הישן ממשיך לעבוד |
| 26 | `app/core/config.py`, `.env.example` | הגדרות חדשות: `HANDOFF_SLA_TEXT`, `AGENT_SESSION_GAP_HOURS`, `AGENT_MAX_TOOL_ROUNDS`, `AGENT_HISTORY_MESSAGES` | סוכן הדיירים |
| 27 | `tests/conftest.py` | שחזור נקודות ההרחבה של `app.agent.events` אחרי כל בדיקה | כמו רשימות ה-hooks של חבילה 2 |
| 28 | `tests/core/test_webhooks.py` | ארבע בדיקות סופרות עכשיו רק הודעות נכנסות (`direction = in`) במקום את כל שורות `messages` | מאז חבילה 4 הסוכן עונה על כל הודעה נכנסת, והתשובה נרשמת גם היא ב-`messages`. מה שהבדיקות מוודאות (הודעה נכנסת אחת לכל `provider_message_id`) לא השתנה |

### ערכים ופורמטים שהוגדרו בחבילה 4 (בלי שינוי סכמה)

- `tickets.category`: ערכי `Trade` (`cleaning` / `gardening` / `elevator` / `plumbing` / `electric` / `locksmith` / `other`), כמו בנתוני הדמו.
- `ticket_events.type` שהסוכן כותב: `opened` (האירוע הראשון; `data_json` הוא ה-`info` שמתואר ב-`app/agent/events.py`), `photo_added` (`{"media_path"}`), `note_added` (`{"text"}`), `detail_added` (פרט נוסף לקריאת חירום: `{"text", "answers": "where" | "what" | null, "media_paths", "kind"}`). `actor` הוא `person:<id>`, או `system` לפונה לא מזוהה. חבילה 5 מתבקשת לכתוב אירוע `report_added` עם `actor = person:<id>` כשהיא מאחדת דיווח כפול, כדי שהמדווח הנוסף יראה את הקריאה ב-`get_ticket_status`.
- `conversations.state_json`: `handoff` (`opened_at`, `reason`, `topic`, `target`, `summary`, `items`, `taken_at`, `taken_by_person_id`), `unsure_streak`, `emergency` (`ticket_id`, `kind`, `awaiting`, `at`), `last_ticket` (`id`, `at`), `pending_media` (רשימת `{path, at}`), `onboarding` (`stage`, `name`, `address_text`, `unit_number`, `role`, `building_id`, `person_id`, `at`).
- `messages.llm_tool_calls_json`: רשימה של `{"name", "arguments", "ok", "data"}` לכל כלי שהופעל בתור.
- `jobs`: שורות אידמפוטנטיות בשם `agent_alert` (`agent_alert:llm_failure:<שעה>`), להתראה אחת לשעה לבעלים.
- `audit_log.action` חדשים: `agent_reply`, `route_<סוג>` (`route_human`, `route_comms_remove`, `route_comms_join`, `route_abuse`, `route_privacy`, `route_injection`, `route_money_change`, `route_legal`, `route_unknown_sender`), `guardrail_blocked`, `tool_refused`, `privacy_refusal`, `private_unit_fault`, `ticket_opened`, `emergency_reported`, `emergency_alert`, `handoff_requested`, `handoff_alert`, `handoff_taken`, `handoff_reply`, `handoff_resolved`, `message_for_human`, `llm_failure`, `agent_error`, `agent_handler_error`, `comms_level_changed`, `resident_verification_requested` / `_approved` / `_rejected`, `committee_command`, `committee_command_refused`, `warning_letter_rejected`.
- שמות תבניות וואטסאפ חדשים שהקוד שולח: `owner_alert`, `committee_verify_resident`, `committee_emergency_alert`. כל התבניות, כולל אלה של חבילה 3, מנוסחות ב-`app/agent/templates/whatsapp_templates.json`.
- `persons.verified = false` בלי שורת `unit_persons`: מספר לא מוכר שמסר פרטים וממתין לאימות הנציגות.

## חבילה 5 (בלי migration: ספקים, קריאות שירות וחירום)

חתימות חמשת הממשקים (5.2) לא שונו. **בסכמה (5.3) אין שום שינוי**, ולכן אין migration חדש: כל מה שהחבילה שומרת נכנס לטבלאות הקיימות (`tickets`, `ticket_events`, `quotes`, `emergency_dispatches`, `recurring_tasks`, `expenses`, `outbox`). `VoiceProvider.call_and_collect(to, audio_key, timeout_sec)` משמש כמו שהוא, עם `audio_key = "emergency_he"` ו-`timeout_sec = 30`.

### סטייה אחת מ-5.4: משימה מתוזמנת נוספת

| # | מה | פירוט | למה |
|---|---|---|---|
| 29 | משימה חדשה `emergency_escalation_watch` ב-`app/core/scheduler.py` (`SCHEDULE`), כל דקה, בלי `run_key` | מריצה את `app.dispatch.emergency.tick`: הצעדים של דקות 5, 10 ו-15 בשיגור חירום (4.5 שלב 6), ושליחת עדכון "מי בדרך" לדייר אחרי תשובת הסוכן | ב-5.4 אין משימה שרצה בתדירות כזאת חוץ מ-`outbox_dispatch`, ו-`ticket_sla_watch` רצה פעם בשעה. כל צעד נרשם כאירוע `emergency_step` ואינו חוזר, ולכן אין צורך ב-`run_key`. **דורש עדכון של סעיף 5.4 בתוכנית** (לא שיניתי את התוכנית) |

### שינויים בקוד של חבילות 2 ו-4 (בלי שינוי חוזה)

| # | קובץ | מה | למה |
|---|---|---|---|
| 30 | `app/core/messaging.py` | שבעה שמות נוספו ל-`ESSENTIAL_TEMPLATES`: `vendor_quote_request`, `vendor_quote_reminder`, `vendor_work_order`, `vendor_visit_reminder`, `vendor_completion_request`, `vendor_emergency_call`, `vendor_document_expiry` | הודעות תפעוליות לספק על עבודה שהתבקש לבצע הן הודעות חובה: ספק שרשום גם כדייר וכתב "הסר" חייב לקבל הזמנת עבודה או קריאת חירום. אי אפשר היה להשתמש בקידומת `vendor_`, כי `vendor_visit_confirmation` (לדייר) אינה הודעת חובה |
| 31 | `app/agent/events.py` | נקודת הרחבה חמישית: `events.on_resident_message` (`resident_message_handlers`), וגם ב-`snapshot()` / `restore()` | התשובה של הדייר ל"האם התקלה טופלה?" צריכה להיקלט לפני המודל (סעיף 3 ב"עוד שלושה דברים" במסמך המסירה של חבילה 4) |
| 32 | `app/agent/router.py` | קריאה ל-`resident_message_handlers` אחרי בדיקת החירום ופקודות הנציגות, ולפני הסוכן. מטפל שמחזיר `True` ענה בעצמו, והסוכן שותק | כנ"ל |
| 33 | `app/agent/texts.py` | נוסח `VENDOR_ACK` שונה: "לא מצאתי קריאה פתוחה שההודעה שייכת אליה, ולכן העברתי אותה לנציג אנושי" במקום "המענה האוטומטי לבעלי מקצוע עדיין אינו פעיל" | ההודעה נשלחת עכשיו רק כשספק כותב ואין לו בקשת הצעה, הזמנת עבודה או קריאת חירום פתוחה |
| 34 | `app/agent/templates/whatsapp_templates.json` | שמונה תבניות חדשות (שבע לספקים ו-`committee_ticket_update`), ועדכון השדה `sent_by` בחמש תבניות קיימות | התבניות שהחבילה שולחת; נוסח להגשה ל-Meta |
| 35 | `pyproject.toml` | `dispatch/prompts/*` ו-`dispatch/static/**/*` נוספו ל-package-data | הפרומפט וקובץ ההקלטה |
| 36 | `scripts/run_scenario.py` | תרחיש `dispatch` | קריטריון 11 |

### בדיקות קיימות ששונו (מה שהן מוודאות נשמר)

| # | בדיקה | מה שונה | למה |
|---|---|---|---|
| 37 | `tests/core/test_scheduler.py::test_schedule_lists_all_jobs_of_plan_5_4_and_unhandled_jobs_are_skipped` | רשימת המשימות הצפויה היא 15 המשימות של 5.4 ועוד `emergency_escalation_watch`; "משימה בלי גוף מדולגת" נבדק על `anonymize_closed_buildings` במקום `ticket_sla_watch` | סעיף 29; ל-`ticket_sla_watch` יש עכשיו גוף (כמו השינוי של חבילה 3, סעיף 20) |
| 38 | `tests/agent/test_criteria.py::test_emergency_detected_without_llm_and_ticket_opened_in_one_turn` (23 ניסוחים) | במקום `status == new`: הסטטוס הוא `triaged`, `assigned` או `escalated`, והאירוע הראשון של הקריאה הוא `opened` | שיגור החירום של חבילה 5 רץ באותו תור ומקדם את הקריאה מיד. כל שאר הבדיקה (זיהוי בלי LLM, קריאה אחת ב-`emergency`, מספר החירום בתשובה הראשונה, עדיפות חירום) לא שונה |
| 39 | `tests/agent/test_flows.py::test_ticket_is_recorded_and_announced_to_package_5` | הסטטוס הצפוי `escalated` במקום `new` (בבניין הבדיקה אין חשמלאי, ולכן ה-triage מעביר לבעלים); שני האירועים של הסוכן נבדקים כשני הראשונים; נוסף וידוא שהמעבר הראשון היה מ-`new` | המטפל של חבילה 5 רץ עכשיו גם הוא. "הסוכן לא משבץ ולא מעריך" עדיין נבדק |
| 40 | `tests/agent/test_flows.py::test_emergency_goes_to_the_registered_handler_instead_of_the_fallback_alert` | המטפל של חבילה 5 מוסר בתחילת הבדיקה (`emergency_reported_handlers.clear()`; ה-conftest משחזר) | הבדיקה מוודאת שהסוכן עצמו אינו שולח התראה כשיש מטפל רשום. השיגור עצמו נבדק ב-`tests/dispatch/test_emergency.py` |
| 41 | `tests/agent/test_flows.py::test_a_failing_handler_does_not_lose_the_ticket_or_the_reply` | במקום `types == ["opened"]`: האירוע הראשון הוא `opened` ו-`half_done` אינו קיים | אחרי `opened` באים האירועים של המטפל (התקין) של חבילה 5 |
| 42 | `tests/agent/test_flows.py::test_command_parsing` | "אשר קריאה 9" מפוענח עכשיו כסוג `ticket`; "מילה לא מוכרת" נבדק על "אשר בקשה 9" | הסוג `ticket` נרשם בחבילה 5, כפי שההערה בבדיקה צפתה |
| 43 | `tests/agent/eval_conversations.yaml`, השיחה `ticket-full-flow-with-photo` | סטטוס הקריאה אחרי הפתיחה `awaiting_quotes` במקום `new`, והטקסט בבירור הסטטוס "ממתינה להצעות מחיר" במקום "התקבלה וממתינה לטיפול". בשיחה `emergency-notifies-committee-fallback` שונתה רק ההערה (`note`) | ה-triage רץ בתור שבו נפתחה הקריאה. הציפיות האחרות של שתי השיחות לא שונו |
| 44 | `tests/agent/test_flows.py::test_sim_chat_full_conversation` | שורת הסטטוס הצפויה "הועברה לבעל מקצוע" (עם שם הספק ו"עדיין לא נקבע מועד הגעה") במקום "התקבלה וממתינה לטיפול" | בבניין הדמו ה-triage משבץ את האינסטלטור מיד (דמי ביקור ושעת עבודה מתחת לתקרה המיידית). הבדיקה עדיין מוודאת שיחה מלאה: יתרה, קישור, קריאה עם תמונה ובירור סטטוס |

### ערכים ופורמטים שהוגדרו בחבילה 5 (בלי שינוי סכמה)

- `ticket_events.type` שהחבילה כותבת. מעברי סטטוס (שם האירוע הוא הסטטוס החדש; `data_json["from"]` הוא הסטטוס הקודם): `triaged`, `awaiting_quotes`, `awaiting_approval`, `assigned` (`vendor_id`, `approved_agorot`, `basis`: `contract` / `instant_limit` / `quote` / `emergency_limit` / `manual`, `approved_by_person_id`, ובפתיחה חוזרת `reopened: true`), `scheduled` (`date`, `time`, `time_known`, `when_text`), `in_progress`, `done_by_vendor`, `verified` (`how`: `reporter` / `timeout` / `no_reporter` / `committee`), `closed`, `cancelled` (`reason`, ובאיחוד `merged_into`), `escalated` (`from` הוא השלב שממנו הוסלמה, `reason`: `sla` / `no_vendor` / `offboarding` / `no_quotes` / `approval_rejected` / `approval_timeout` / `vendor_declined` / `vendor_silent` / `emergency_unanswered` / `emergency_no_on_call`).
- אירועים אחרים: `triage` (`route`, `estimate_agorot`, `basis`, התקרות), `vendor_contact` (`vendor_id`, `about`, `outbox_id`), `work_order_sent`, `quotes_requested`, `quote_received`, `quote_no_response`, `quote_reminder`, `quote_chosen`, `comparison_pdf` (`file_path`), `approval_requested`, `approval_followup` (`step`), `approved`, `approval_rejected`, `vendor_unclear`, `vendor_declined`, `vendor_photo`, `vendor_skipped` (`reason`: `license_expired` / `insurance_expired` / `inactive` / `no_phone` / `shabbat_or_holiday`), `rescheduled`, `day_reminder`, `completion_requested`, `work_order_followup`, `done_photo`, `satisfaction_asked`, `satisfaction_answer`, `invoice_received` (`file_path`, `amount_agorot`, `invoice_number`), `invoice_reminder`, `invoice_missing_owner`, `expense_recorded` (`expense_id`), `vendor_rated`, `recurring_done`, `report_added`, `urgency_raised`, `notice_pending` (עדכון לדייר שממתין לדקה הבאה), `emergency_started` (`kind`, `trade`, `steps`, `unverified_reporter`), `emergency_step` (`index`, `minute`, `target`), `emergency_accepted`, `emergency_declined`, `eta` (`minutes`), `voice_error`, `incident_report` (`file_path`).
- האירוע `opened` של קריאה שלא נפתחה משיחה (`app.dispatch.tickets.create`): `source` (`dashboard` / `recurring` / `system`), ורשות `recurring_task_id`, `due`, `unit_id` (קריאה שנוגעת לדירה אחת; ראו כלל "הדירה שלו" ב-`app/dispatch/approvals.py`).
- `tickets.parent_ticket_id`: בקריאה שאוחדה (דיווח כפול) מצביע על הקריאה שנשארה; הקריאה שאוחדה מקבלת סטטוס `cancelled`.
- `tickets.approved_agorot`: המחיר שאושר כולל מע"מ (מסלול הצעות), או התקרה שמותר להזמין בלי אישור (התקרה המיידית / תקרת החירום), או 0 בעבודה במסגרת חוזה שירות.
- `emergency_dispatches`: שורה לכל ניסיון ולכל ערוץ. `attempt_no` הוא מספר הצעד בשיגור. `result`: `accepted` / `no_answer` / `declined`, ו-`NULL` כשעדיין ממתינים. `escalated_to`: בשורה של ספק שלא ענה, למי עברו (`vendor:<id>` או `owner`); בשורות החיוג לבעלים וליו"ר הנציגות (`vendor_id` ריק): `owner:person:<id>` / `committee:person:<id>`.
- `vendors.price_list_json`: `{"visit": אגורות, "hour": אגורות, "items": {"<שם פריט בעברית>": אגורות}}`. `items` רשות; נתוני הדמו כוללים רק `visit` ו-`hour`.
- `vendors.rating`: 1.0 עד 5.0, מחושב מחדש בסגירת קריאה, בפתיחה חוזרת, בהצעה שלא נענתה ובקריאת חירום שלא נענתה (הנוסחה ב-`app/dispatch/vendor_quality.py`).
- `expenses.category` להוצאה מקריאה: שם המקצוע בעברית (`אינסטלציה`, `חשמל`, `מעלית`, `ניקיון`, `גינון`, `דלתות ומנעולים`, `אחר`).
- `recurring_tasks.rrule`: תת-קבוצה של RRULE: `FREQ=DAILY|WEEKLY|MONTHLY|YEARLY`, `INTERVAL`, ו-`BYDAY` בכלל שבועי.
- קבצים שנוצרים: `buildings/<id>/quotes/...ticket-<N>-quotes.pdf` (טבלת השוואה), `buildings/<id>/incidents/...ticket-<N>-incident.pdf` (דוח אירוע).
- `audit_log.action` חדשים: `ticket_opened` (גם מלוח הבקרה וממשימה תקופתית), `ticket_assigned`, `ticket_approved`, `ticket_approval_rejected`, `ticket_escalated`, `ticket_cancelled`, `ticket_merged`, `ticket_reopened`, `ticket_closed`, `work_order_refused`, `quote_vendor_added`, `expense_rejected`, `emergency_dispatch_started`; והתראות לבעלים (דרך `handoff.alert_owner`): `vendor_not_eligible`, `vendor_documents_watch`, `vendor_unresponsive`, `vendor_left_on_call`, `on_call_vendor_unreliable`, `ticket_needs_owner`, `ticket_overdue`, `ticket_quality_dispute`, `fewer_quotes_than_required`, `no_committee_approver`, `invoice_over_approved`, `invoice_missing`, `emergency_dispatch`, `emergency_unanswered`, `recurring_rule_error`.
- שמות תבניות וואטסאפ שהחבילה שולחת: לספקים `vendor_quote_request`, `vendor_quote_reminder`, `vendor_work_order`, `vendor_visit_reminder`, `vendor_completion_request`, `vendor_emergency_call`, `vendor_document_expiry`; לדיירים `ticket_update`, `vendor_visit_confirmation`, `satisfaction_check`; לנציגות `committee_approval_request`, `committee_emergency_alert`, `committee_ticket_update`; לבעלים `owner_alert`. בכל תבנית `params["text"]` הוא הנוסח המלא.
- פקודות נציגות חדשות בוואטסאפ: "אשר / דחה קריאה N" (`ticket`), "אשר הצעה N" (`quote`, המספר הוא `quotes.id`), "אשר / דחה הוצאה N" (`expense`).

## חבילה 6 (migration `0004`: לוח בקרה לנציגות ודוח חודשי)

חתימות חמשת הממשקים (5.2) לא שונו. בסכמה (5.3) שינוי אחד.

### סכמה

| # | טבלה | מה | למה |
|---|---|---|---|
| 45 | `users` | עמודה חדשה `sessions_valid_from` (תאריך ושעה, רשות). ב-`app/core/migrations/versions/0004_dashboard_additions.py` | ביטול סשן מצד השרת (סעיף 6 ב"מה נשאר פתוח" של חבילה 2). טוקן שהונפק ברגע הזה או לפניו נדחה. נקבע ביציאה מהמערכת, בהשבתת משתמש ובלחיצה על "ניתוק הכניסות הפתוחות" במסך המשתמשים |

### סטיות מ-5.4

| # | מה | פירוט |
|---|---|---|
| 46 | נתיבי בעל הדירה תחת `/owner/...`, לא תחת `/dashboard/...` | הבדיקה `tests/core/test_isolation.py` דורשת ש-`owner_viewer` יקבל 403 בכל נתיב שיש בו `{building_id}`. לכן נתיבי בעל הדירה אינם נושאים מזהה בניין; הכול נגזר מהמשתמש המחובר (`owned_unit_ids`, `owned_building_ids`) |
| 47 | נתיבים שאינם בטבלה של 5.4: `/`, `/login`, `/login/verify`, `/logout`, `/owner/...` | מסכי הכניסה ואזור בעלי הדירות |
| 48 | גוף למשימה `monthly_close_and_report` (ב-`app/dashboard/reports.py`) | המשימה רשומה ב-5.4 ושייכת לחבילה 6. בינואר וביולי היא מפיקה גם את הדוח החצי שנתי, ובינואר גם את חבילת האסיפה השנתית. **אין** משימה מתוזמנת חדשה: רשימת התשלומים השבועית והתזכורת לדף בנק מופעלות ומוצגות בלוח הבקרה (סעיף פתוח 3 של חבילה 3) |

### שינויים בקוד של חבילות קודמות (בלי שינוי חוזה)

| # | קובץ | מה | למה |
|---|---|---|---|
| 49 | `app/core/auth.py` | (א) הטוקן נושא את רגע ההנפקה (`iat`, באלפיות שנייה); `read_session()`, `session_revoked()`, `revoke_sessions()`, `set_user_active()`, `logout()`, `set_session_cookie()`. (ב) CSRF: `csrf_token_for()`, `submitted_csrf_token()`; `get_current_user` דורש את הטוקן בכל בקשה משנה (POST/PUT/PATCH/DELETE) שמזדהה **בעוגייה**. (ג) הגבלת קצב: `RateLimiter`, `auth_limiter`, `rate_limit_auth` (תלות של כל `/auth/*`), `phone_code_allowed`. (ד) `CurrentUser.csrf_token`. (ה) `POST /auth/logout` מבטל את הסשן גם בשרת | שלושת הפערים שחבילה 2 השאירה לחבילה 6 |
| 50 | `app/core/auth.py`, שינוי התנהגות | כותרת `Authorization: Bearer` גוברת עכשיו על העוגייה (קודם: העוגייה קודמת). בקשה עם Bearer אינה נדרשת ל-CSRF | בקשה שמזדהה בכותרת אינה חשופה ל-CSRF. `create_session_token(user_id)` ו-`read_session_token(token)` שומרים על החתימה הקודמת |
| 51 | `app/core/models.py` | `User.sessions_valid_from` | סעיף 45 |
| 52 | `app/core/config.py`, `.env.example` | הגדרות חדשות: `AUTH_RATE_LIMIT_MAX` (30), `AUTH_RATE_LIMIT_WINDOW_SECONDS` (300), `AUTH_CODES_PER_PHONE_PER_HOUR` (5), `BANK_STATEMENT_REMINDER_DAYS` (7), `REPORT_REVIEW_MONTHS` (3), `COST_PER_TEMPLATE_MESSAGE_AGOROT` (10), `COST_PER_LLM_REPLY_AGOROT` (15), `MESSAGE_COST_ALERT_AGOROT` (2,500) | הגבלת הקצב; תזכורת דף בנק; בדיקת הדוח בידי הבעלים (4.7 שלב 3); אומדן עלויות (מכשול 18). שני מחירי היחידה הם **הערכה שלי**, לא מחיר שאומת |
| 53 | `app/main.py` | מודול הרחבה רשאי לחשוף `setup(app)`, והפונקציה נקראת אחרי חיבור ה-router | דפי השגיאה ב-HTML (401, 403, 404, 429) וכותרות האבטחה צריכים גישה לאפליקציה עצמה. קוד הסטטוס והתשובה ב-JSON לא השתנו |
| 54 | `app/agent/templates/whatsapp_templates.json` | שלוש תבניות חדשות: `committee_monthly_report`, `building_monthly_report` (לא הודעת חובה), `committee_month_close_blocked` | ההודעות שהחבילה שולחת. נוסח להגשה ל-Meta |
| 55 | `Makefile` | `make seed` מריץ גם את `scripts/seed_dashboard_demo.py` | מצב דמו ללוח הבקרה (ראו למטה). `scripts/seed_demo.py` עצמו לא שונה |
| 56 | `app/templates/.gitkeep` | נמחק | התיקייה כבר אינה ריקה |

### בדיקות קיימות ששונו

| # | קובץ | מה שונה | למה |
|---|---|---|---|
| 57 | `tests/conftest.py` | שורה אחת ב-`clean_state`: `auth.auth_limiter.reset()` | מונה הגבלת הקצב חי בזיכרון התהליך; בלי איפוס, בדיקות שפונות ל-`/auth/*` היו משפיעות זו על זו. שום בדיקה קיימת לא שונתה, ומה שהן מוודאות נשמר |

### ערכים ופורמטים שהוגדרו בחבילה 6 (בלי שינוי סכמה)

- `monthly_reports.totals_json`, כשהדוח הופק: `bank_opening_agorot`, `bank_closing_agorot`, `income_agorot`, `expenses_agorot`, `net_agorot`, `income_by_type`, `expenses_by_category`, `collection_rate_bp`, `charged_agorot`, `collected_agorot`, `total_debt_agorot`, `units_in_debt`, `tickets_opened`, `tickets_closed`, `emergencies`, `management_fee_paid_agorot`. כשהסגירה חסומה: `{"blocked": true, "gaps": [...]}`, וכל פער הוא `{"kind": "unmatched_transaction" | "statement_incomplete" | "difference" | "statement_gap", "text": נוסח בעברית, ...}`.
- `monthly_reports.status`: `blocked` (יש פערים) → `draft` (הופק; בשלושת החודשים הראשונים של הבניין ממתין לבדיקת הבעלים) → `reviewed` → `sent`. אחרי תקופת הבדיקה הדוח עובר ישר ל-`sent`.
- `documents` עם `notes = "generated"` ו-`doc_type = other`: דוחות שהמערכת הפיקה (דוח חצי שנתי, חבילת אסיפה שנתית). רק אלה נגישים לבעל דירה; מסמכים שהנציגות העלתה אינם נגישים לו.
- `jobs`: שורות אידמפוטנטיות בשם `month_close_gaps` (`month_close_gaps:<building_id>:<period>`: רשימת הפערים נשלחת פעם אחת), ו-`dashboard_demo` (סימון שמצב הדמו כבר נוצר).
- `audit_log.action` חדשים: `sessions_revoked`, `user_deactivated`, `user_activated`, `user_created`, `user_role_changed`, `month_close_blocked`, `month_closed`, `monthly_report_review` (התראה לבעלים), `monthly_report_reviewed`, `monthly_report_sent`, `report_downloaded`, `full_export_built`, `manual_payment_recorded`, `special_charge_created`, `expense_approved`, `payment_batch_created`, `unit_balances_viewed`, `unit_statement_viewed`, `unit_statement_downloaded`, `debtor_list_viewed`, `debt_document_downloaded`, `ledger_downloaded`. הצפייה במסכים הרגישים נרשמת (סעיף פתוח 8 של חבילה 2).
- עוגיות: `session` (כמו קודם), `login_csrf` (טוקן הטופס שלפני הכניסה, `SameSite=Strict`), `flash` (הודעה חד-פעמית אחרי פעולה, 60 שניות).
- משתמש (`users`) נוצר לבד בבקשת הקוד הראשונה של חבר נציגות (`committee`) או של בעל דירה (`owner_viewer`). שוכר אינו מקבל משתמש.

## חבילה 8 (migration `0005`: מתאמים אמיתיים, מחזור חיי נתונים, עלייה לאוויר)

חמשת ה-Protocols שב-`app/adapters/base.py` **לא שונו**. מה שנוסף הוא שיטות רשות על המתאמים האמיתיים (סעיף 66), והמסגרת מגלה אותן ב-`getattr`.

### סכמה

| # | שינוי | למה |
|---|---|---|
| 58 | `leads`: `consent_at`, `consent_version`, `notes`, `city`, `email`, `do_not_contact_at` (כולם nullable) | סעיף פתוח של חבילה 7: ההסכמה נרשמה רק ביומן הביקורת, וההערות של הבעלים נשמרו בתוך `status`. שורת `lead_consent` ביומן נשארת |
| 59 | `buildings`: `offboarding_notice_at`, `end_date`, `closed_at`, `anonymized_at` (כולם nullable) | סיום התקשרות (4.8): בלי התאריכים אי אפשר לדעת מתי לסגור ומתי להתמים. `downgrade` מסיר את עשר העמודות |

### סטיות מ-5.4

| # | שינוי | למה |
|---|---|---|
| 60 | משימה מתוזמנת חדשה: `purge_expired_leads`, כל יום ב-03:30 | הודעת הפרטיות לפונים (`07-sales/landing/privacy.html`) מתחייבת למחיקה אחרי 12 חודשים. ליד בסטטוס `won` אינו נמחק |
| 61 | גוף למשימה `anonymize_closed_buildings` (`app/dashboard/lifecycle.py`) | המשימה הייתה רשומה ב-5.4 בלי גוף. היא גם סוגרת בניין שיום השירות האחרון שלו עבר, ואחרי `ANONYMIZE_AFTER_DAYS` מתמימה |
| 62 | `scheduler.failure_handlers`: רשימת פונקציות שנקראות כשמשימה נכשלת; נעילה שמבטיחה שהמתזמן רץ בתהליך אחד (PostgreSQL advisory lock, או `flock` על `VAR_DIR/scheduler.lock`) | התראה לבעלים על משימה שנכשלה; הרצה עם יותר מתהליך אחד |

### שינויים בקוד של חבילות קודמות

| # | קובץ | מה | למה |
|---|---|---|---|
| 63 | `app/core/webhooks.py` | אימות לפי ספק במצב `live`: Meta `X-Hub-Signature-256`; Twilio `X-Twilio-Signature`; Grow מפתח סודי בכתובת ועוד שדות חתומים. `GET /webhooks/whatsapp` (אימות המנוי של Meta). גוף בפורמט form (Grow, Twilio). תשובת TwiML ל-Twilio. תקרת גוף 1MB. `process_voice_result()`. במצב `mock` החתימה הקודמת (`X-Signature`) בתוקף, והבדיקות הקיימות לא שונו | כל ספק חותם אחרת; החתימה הכללית של חבילה 2 לא תתקבל מאף אחד מהם |
| 64 | `app/core/config.py`, `.env.example` | הגדרות חדשות: `WHATSAPP_API_BASE`, `WHATSAPP_GRAPH_VERSION`, `GROW_API_BASE`, `GROW_VERIFY_CALLBACK`, `GROW_OFFER_STANDING_CHARGE`, `GROW_FEE_BP`, `GROW_FEE_FIXED_AGOROT`, `GROW_BIT_EXTRA_BP`, `MORNING_API_BASE`, `TWILIO_API_BASE`, `OFFBOARDING_NOTICE_DAYS` (30), `ANONYMIZE_AFTER_DAYS` (90), `LEAD_RETENTION_MONTHS` (12), `AGENT_MAX_MESSAGES_PER_HOUR` (40). `LIVE_REQUIRED`: המשתנים שבלעדיהם השרת מסרב לעלות במצב `live`. `check_production_safety` מחמיר: סוד באורך 32 לפחות, כתובות https ציבוריות, ואין `mock` בייצור בלי `ALLOW_MOCK_IN_PRODUCTION=true` | מתאמים אמיתיים; ממצאי סקירת האבטחה |
| 65 | `app/core/models.py` | העמודות של סעיפים 58, 59 | — |
| 66 | `app/adapters/*` | קבצים חדשים: `_http.py`, `whatsapp_cloud.py`, `grow_payments.py`, `morning_invoices.py`, `twilio_voice.py`, `anthropic_llm.py`. שיטות רשות מעבר ל-Protocol: `verify_webhook`, `decode_webhook`, `after_webhook`, `parse_statuses`, `webhook_response`, `verify_subscription`. `factory.py`: רק נוסח הודעת השגיאה | 5.3; `WhatsAppCloudMessaging.send_template` מקבל גם `header_document` (רשות) |
| 67 | `app/core/messaging.py` | `with_building_fields()` משלים `brand_name` ו-`privacy_notice_url`; `service_message` ו-`document_delivery` ברשימת תבניות החובה | תבניות אמיתיות מקבלות רק את המשתנים שלהן |
| 68 | `app/core/auth.py` | `safe_equal()` (השוואה בזמן קבוע), `LOGIN_CODE_RE` | המתאם של Meta מזהה הודעת קוד כניסה ושולח אותה בתבנית אימות; ממצא אבטחה |
| 69 | `app/core/mock_routes.py` | `/mock/inbound` למנהל בלבד כשהשרת רץ בייצור | ממצא אבטחה: בייצור במצב הדגמה הנתיב היה פתוח |
| 70 | `app/main.py` | שלושה מודולי הרחבה חדשים (`lifecycle`, `owner_push`, `public_pages`); Sentry רק כש-`SENTRY_DSN` מוגדר; בייצור אין `/docs`, `/redoc`, `/openapi.json` | ממצא אבטחה |
| 71 | `app/dashboard/auth_otp.py` | `/` מפנה אורח ל-`/landing/` ומשתמש מחובר ללוח הבקרה | החלטה שהושארה לחבילה 8 |
| 72 | `app/dashboard/routes_leads.py`, `routes_admin.py`, `templates/admin/leads.html` | ההסכמה נרשמת גם בעמודות; `city`, `email`; התראה לבעלים על ליד חדש; תקרת גוף 20KB; תקרה כוללת של 60 לידים לשעה; במסך: הערות, "לא לפנות", מחיקה | סעיפים פתוחים של חבילה 7; ממצאי אבטחה |
| 73 | `app/dashboard/alerts.py` | `MARKER_JOB_NAMES`; פענוח "case N" לדירה | התראת "שלב נחסם" אחת לדירה לשבוע |
| 74 | `app/billing/debt.py`, `recurring.py`, `expenses.py`; `app/dispatch/emergency.py` | פרמטרים שחסרו לתבניות; `_owner_voice_result` | `params_missing_from_sender` בקובץ התבניות התרוקן |
| 75 | **`app/billing/receipts.py::next_number`** | הנעילה על שורת הבניין היא `FOR NO KEY UPDATE` במקום `FOR UPDATE` | **באג שנמצא בהרצה על PostgreSQL:** שני תשלומים בו-זמנית לאותו בניין נתקעו ב-deadlock (שורת התשלום כבר מחזיקה `FOR KEY SHARE` על הבניין דרך המפתח הזר). ב-SQLite הבאג אינו קיים |
| 76 | `app/agent/resident_agent.py`, `texts.py` | תקרת הודעות לשעה לדייר (מסלול `rate_limit`, נוסח `TOO_MANY_MESSAGES`) | הגנה על חשבון המודל |
| 77 | `app/agent/templates/whatsapp_templates.json` | תבניות חדשות: `service_message`, `document_delivery`, ותבנית אימות `login_code` (תחת `authentication_templates`). ה-HEADER הוסר מ-`committee_approve_warning_letter` | כלל 24 השעות של Meta; מבנה תבנית האימות שונה משל תבנית שירות |
| 78 | `pyproject.toml`, `Makefile`, `vendor/wheels/` | גרסה 0.8.0. dev: `pytest-xdist`, `anthropic`. prod: `psycopg`, `anthropic`, `sentry-sdk`. `make test` רץ במקביל (`-n auto`, `PYTHONHASHSEED=0`); חדשים: `test-serial`, `test-postgres`, `run-prod`, `backup`, `restore-check`, `docker` | מהירות החבילה; מתאם המודל; PostgreSQL |

### בדיקות קיימות ששונו (מה שהן מוודאות נשמר)

| # | קובץ | מה שונה | למה |
|---|---|---|---|
| 79 | `tests/conftest.py` | `clean_state` קורא ל-`reset_database()`: מחיקת שורות (ב-PostgreSQL: `TRUNCATE ... RESTART IDENTITY`) במקום מחיקה ויצירה של כל הטבלאות | מהירות. כל בדיקה עדיין מתחילה ממסד ריק עם מזהים מ-1 |
| 80 | `tests/core/test_app.py::test_production_refuses_the_development_secret` | הסביבה שבבדיקה קיבלה סוד ארוך, כתובות ציבוריות ואישורי ספקים | בלי זה השרת היה מסרב מסיבה אחרת. עדיין נבדק שסוד הפיתוח נדחה |
| 81 | `tests/core/test_scheduler.py::test_schedule_lists_all_jobs_...` | הרשימה כוללת את `purge_expired_leads`; "אין גוף, מדלגים" נבדק על משימה שהגוף שלה הוסר ב-monkeypatch | לכל המשימות יש עכשיו גוף |
| 82 | `tests/core/test_adapters.py::test_factory_returns_mocks_by_default_and_explains_live_mode` | במצב `live` המפעל טוען עכשיו מתאם אמיתי; ההסבר על מודול חסר נבדק מול רישום מוחלף | המתאמים קיימים |
| 83 | `tests/dashboard/test_security.py` | `/` מפנה אורח ל-`/landing/` ולא ל-`/login` | סעיף 71 |

### ערכים ופורמטים שהוגדרו בחבילה 8 (בלי שינוי סכמה)

- `buildings.payment_provider_account_ref` במצב `live`: `"<userId>:<pageCode>"` של Grow. בלי הערך הזה לא נוצר קישור תשלום לבניין; אין נפילה חזרה לחשבון של החברה.
- `payments.provider_payment_id` מ-Grow: `grow-<transactionId>-<transactionToken>`.
- `jobs`: שורות אידמפוטנטיות בשמות `grow_charge` (`grow_charge:<מפתח>`), `morning_invoice` (`morning_invoice:<hash>`), `welcome` (`welcome:<building_id>:<person_id>`).
- `audit_log.action` חדשים: `building_activated`, `welcome_sent`, `offboarding_notice`, `building_closed`, `building_anonymized`, `leads_purged`, `lead_deleted`.
- `buildings.status`: `onboarding` → `active` (`activate_building`) → `offboarding` (`give_notice`) → `closed` (ביום `end_date`). `anonymized_at` מסמן שההתממה בוצעה.
- מה ההתממה מוחקת ומה היא משאירה: ראש הקובץ `app/dashboard/lifecycle.py`.
- קובצי הקלטה: `tests/adapters/fixtures/<ספק>/*.json`, לכל אחד שדה `_source` שאומר מאיפה המבנה ומה בו לא אומת. נוצרים מ-`tests/adapters/make_fixtures.py`.

## חבילה 9 (migration `0006`: מסכים לנתוני יסוד ולסיום התקשרות)

### סכמה

| # | שינוי | למה |
|---|---|---|
| 84 | `units.active` (בוליאני, ברירת מחדל אמת, `server_default`) | "הוצאת דירה משימוש": ב-5.3 אין לדירה מצב. דירה שאינה בשימוש אינה מקבלת חיובים חדשים; הכרטסת וההיסטוריה שלה נשארות. `downgrade` מסיר את העמודה |
| 85 | `recurring_tasks.paused` (בוליאני, ברירת מחדל שקר, `server_default`) | "השהיית משימה תקופתית": בלי העמודה ההשהיה הייתה מוחקת את המועד הבא. `downgrade` מסיר את העמודה |

### שינויים בקוד כספי (`app/billing/`)

| # | קובץ | מה | למה |
|---|---|---|---|
| 86 | **`app/billing/charges.py`** | `building_units()` קיבל פרמטר רשות `active_only` (ברירת מחדל: שקר, כלומר ההתנהגות הקודמת). `monthly_budget`, `monthly_amounts`, `create_monthly_charges` ו-`create_special_charges` קוראים לו עם `active_only=True` | בלי זה דירה שהוצאה משימוש ממשיכה לקבל חיוב חודשי, ובבניין שמחויב לפי שטח אי אפשר להוציא דירה בכלל (דירה בלי שטח מפילה את יצירת החיובים). אין שינוי בחישוב עצמו; כל עוד כל הדירות בשימוש התוצאה זהה לאגורה. חיובים קיימים אינם נקראים ואינם משתנים |
| 87 | **`app/billing/company_billing.py::units_count`** | סופר רק דירות שבשימוש | דמי הניהול של החברה הם לפי דירה; דירה שנרשמה בטעות או אוחדה אינה אמורה להיספר. **החלטה מסחרית שהבעלים צריך לאשר** |

### שינויים בקוד של חבילות קודמות

| # | קובץ | מה | למה |
|---|---|---|---|
| 88 | `app/dispatch/recurring.py` | `open_due` מדלג על משימה מושהית; `schedule` (מה שהסוכן עונה לדייר) ו"המשימות הקרובות" ב-`overview` אינם מציגים אותה | סעיף 85 |
| 89 | `app/dashboard/lifecycle.py` | `send_welcome(..., only_person_ids=...)`: פרמטר רשות. בלי הפרמטר ההתנהגות כמו קודם | דייר שנוסף מהמסך לבניין פעיל מקבל את הודעת הפתיחה עם יידוע הפרטיות (2.6), לבד, בלי לגעת בשאר הדיירים |
| 90 | `app/dashboard/web.py`, `templates/error.html` | טופס של המסכים שהגיע עם שדה חסר או לא תקין מקבל דף שגיאה בעברית (422) במקום JSON. ה-API ומי שאינו מבקש HTML ממשיכים לקבל JSON | פתוח 15 של חבילה 6 |
| 91 | `app/dashboard/routes_committee.py`, `templates/committee/billing.html`, `expenses.html`, `_macros.html` | דפדוף (40 שורות בדף) ברשימות החיובים, התשלומים וההוצאות; הוצאות שממתינות לאישור תמיד בראש הרשימה | פתוח 10 של חבילה 6 |
| 92 | `app/main.py` | שני מודולי הרחבה: `app.dashboard.routes_setup`, `app.dashboard.routes_admin_setup` | המסכים החדשים |
| 93 | `templates/base.html`, `admin/buildings.html`, `admin/vendors.html`, `committee/units.html`, `committee/unit.html`, `committee/vendors.html`, `static/app.css` | פריט "ניהול הבניין" בתפריט הבניין; כפתורים וקישורים למסכים החדשים; עיצוב לדפדוף ולטפסים החדשים | — |

### קבצים חדשים

`app/dashboard/masterdata.py` (הכללים והכתיבה), `app/dashboard/routes_setup.py` (`/dashboard/{building_id}/setup/...`), `app/dashboard/routes_admin_setup.py` (`/admin/buildings/...`, `/admin/vendors/...`), `app/templates/setup/*.html` (12), `app/core/migrations/versions/0006_masterdata_additions.py`, `scripts/browser_check_wp9.cjs`, `tests/masterdata/` (42 בדיקות), `docs/wp9-handoff.md`.

### ערכים חדשים (בלי שינוי סכמה)

- `audit_log.action` חדשים: `building_created`, `unit_fee_changed`, `unit_deactivated`, `unit_reactivated`, `unit_setup_viewed`, `person_created`, `person_updated`, `unit_person_added`, `unit_person_ended`, `unit_payer_changed`, `tenant_swapped`, `committee_member_added` / `_updated` / `_removed`, `user_role_changed` (כבר היה קיים בכניסה), `vendor_created` / `_updated` / `_activated` / `_deactivated`, `building_vendor_added` / `_updated` / `_removed`, `recurring_task_added` / `_updated` / `_paused` / `_resumed`. שינויי `buildings` ו-`units` נרשמים גם אוטומטית (`create` / `update`), כמו כל רשומה כספית.
- `sessions_revoked.after_json.reason` חדשים: `phone_changed`, `committee_member_removed`.
- `buildings.units_count` מתעדכן למספר הדירות שבשימוש בכל הוספה, הוצאה משימוש והחזרה.
- `unit_persons.to_date`: היום האחרון של אדם בדירה. הרשומה אינה נמחקת. מי שעזב מסומן `is_payer=false`.

## חבילה 10 (migrations `0007`, `0008`: חשבונות בדוא"ל; הבניין מזהיר מראש)

המסירה המלאה: `docs/wp10-handoff.md`.

### סכמה (טבלאות חדשות בלבד; אף טבלה קיימת לא שונתה)

| # | שינוי | למה |
|---|---|---|
| 94 | migration `0007`: `mail_addresses` (כתובת הדוא"ל של בניין: `token` ייחודי), `mail_senders` (שולחים מאושרים לבניין), `mail_messages` (ייחודי לפי `building_id` + `provider_message_id`), `mail_attachments`, `utility_bills`, `utility_notices` | תכונה 1. `downgrade` מוחק את שש הטבלאות |
| 95 | migration `0008`: `weather_settings`, `weather_warnings` (ייחודי לפי `external_id`), `weather_runs` (ייחודי לפי `building_id` + `hazard` + `event_date`), `building_inspections` (ייחודי לפי `building_id` + `type_key`), `inspection_records` | תכונה 2. `downgrade` מוחק את חמש הטבלאות |
| 96 | הטבלאות החדשות אינן `__audited__`; כל החלטה עליהן נכתבת ל-`audit_log` ב-`audit.record()` | `tests/core/test_audit.py` בונה רשומה לכל טבלה מבוקרת אוטומטית; לא רציתי לערוך אותו. עמודות הסטטוס הן מחרוזות שנבדקות בפייתון |

### ממשקי ספקים (תוספת ל-5.2; חמשת הממשקים של התוכנית לא שונו)

| # | שינוי | למה |
|---|---|---|
| 97 | `app/adapters/base.py`: `InboundEmailProvider.parse_webhook(fields, attachments) -> InboundEmail` ו-`WeatherWarningProvider.fetch_warnings() -> list[WeatherWarningItem]`, עם `EmailAttachment`, `InboundEmail`, `WeatherWarningItem` | שתי התכונות. התוכנית עצמה (5.2) לא נערכה, לפי ההוראה; **סעיף 5.2 צריך להתעדכן** |
| 98 | `app/adapters/factory.py`: `inbound_email` (`MockInboundEmail` / `MailgunInboundEmail`), `weather` (`MockWeather` / `ImsWeather`); `get_inbound_email()`, `get_weather()` | — |

### משימות מתוזמנות (תוספת ל-5.4)

| # | שינוי | למה |
|---|---|---|
| 99 | `app/core/scheduler.py`: `weather_warnings_poll` (כל 15 דקות, `run_key` לרבע שעה) ו-`inspection_calendar_watch` (יומי 07:15, אחרי `recurring_tasks_open`) | קריאת הזנת האזהרות; תזכורות, בקשת אישור והתראת איחור של לוח הבדיקות. **סעיף 5.4 צריך להתעדכן** |

### נתיבים חדשים (תוספת ל-5.4)

`POST /webhooks/inbound-email`; `/dashboard/{building_id}/mail` (וכן `/mail/address`, `/mail/senders`, `/mail/senders/{id}/remove`, `/mail/messages/{id}/release`, `/mail/messages/{id}/reject`, `/mail/attachments/{id}`, `/mail/bills/{id}`); `/dashboard/{building_id}/utilities`, `/utilities/leak-check`; `/dashboard/{building_id}/inspections` (וכן `/inspections/{id}/record`, `/inspections/{id}/configure`, `/inspections/records/{id}/certificate`); `/dashboard/{building_id}/weather`.

### שינויים בקוד כספי ובכללי האישור

**אין.** `app/billing/` ו-`app/dispatch/approvals.py`, `triage.py`, `completion.py` לא נערכו. חשבון מדוא"ל הופך להוצאה רק דרך `expenses.record_expense` הקיים (נולד `pending_approval`); משימות מזג אוויר, בדיקת נזילה ובדיקות תקופתיות הן קריאות רגילות דרך `tickets.create` + `jobs.intake` / `jobs.open_ticket` / המשימות התקופתיות הקיימות.

### שינויים בקוד של חבילות קודמות

| # | קובץ | מה | למה |
|---|---|---|---|
| 100 | `app/core/models.py` | 11 המודלים החדשים, בסוף הקובץ לפני `_coerce_enums_on_assignment()` | `create_all` וה-migrations קוראים את המודלים מכאן |
| 101 | `app/core/config.py`, `.env.example` | 14 הגדרות חדשות (`INBOUND_EMAIL_*`, `MAIL_*`, `UTILITY_ANOMALY_*`, `WEATHER_POLL_ENABLED`, `IMS_FEED_URLS`, `INSPECTION_*`). אף אחת אינה ב-`LIVE_REQUIRED`: שתי התכונות רשות | — |
| 102 | `app/core/messaging.py` | `vendor_inspection_reminder` נוסף ל-`ESSENTIAL_TEMPLATES` | תזכורת תפעולית לספק, כמו שאר תבניות הספקים |
| 103 | `app/agent/templates/whatsapp_templates.json` | שתי תבניות חדשות: `committee_building_notice` (משתנה טקסט אחד; ייתכן ש-Meta תדרוש לפצל), `vendor_inspection_reminder` | ההודעות של שתי התכונות. הודעה לדיירים משתמשת בתבנית הקיימת `building_maintenance_notice` |
| 104 | `app/main.py` | ארבעה מודולי הרחבה: `app.intake.webhook`, `app.intake.routes`, `app.foresight.jobs`, `app.foresight.routes` | — |
| 105 | `pyproject.toml` | `intake/prompts/*` ב-`package-data` | פרומפט החילוץ |

לא נערכו: `00-master-plan.md`, `01-legal/`, שום תבנית HTML קיימת, `app/static/app.css`, `base.html`.

### בדיקות קיימות ששונו (מה שהן מוודאות נשמר)

| # | קובץ | מה שונה | למה |
|---|---|---|---|
| 106 | `tests/core/test_scheduler.py::test_schedule_lists_all_jobs_...` | הרשימה כוללת את `weather_warnings_poll` ואת `inspection_calendar_watch` | סעיף 99 |

### ערכים ופורמטים שהוגדרו בחבילה 10

- כתובת בניין: `<token>@<INBOUND_EMAIL_DOMAIN>`; `token` הוא 20 תווים אקראיים (בלי 0/o/1/l/i). אין שום דרך אחרת לקשור הודעה לבניין.
- `mail_senders.pattern`: כתובת מלאה באותיות קטנות, או `@domain` למתחם שלם (התאמה מדויקת, בלי תת-מתחמים). מתחם של דוא"ל חינמי אינו מתקבל.
- `mail_messages.status`: `received` → `quarantined` | `needs_review` | `processed` | `rejected`. `kind`: `bill` | `notice` | `other`.
- `utility_bills.status`: `pending_review` → `confirmed` | `rejected`, או `duplicate`. `method`: שם הפרופיל של המפענח, `llm`, `manual` או `none`. `consumption_milli`: אלפיות של `consumption_unit` (`kwh` / `m3`). `confidence`: 0 עד 100.
- `utility_bills.anomaly_json`: `{by, per_day, pct, count, anomalous, sentence, ticket_id?}`.
- קבצים: `buildings/<id>/mail/…` (ההודעה המקורית כ-JSON, והצרופות), `buildings/<id>/inspections/…` (אישורי בדיקה).
- `weather_warnings.hazard`: `flood` | `storm` | `wind` | `snow` | `heat` | `cold` | `other`. `level`: `yellow` | `orange` | `red`.
- `weather_settings.tasks_json`: `{<מפתח משימה>: {"enabled": bool, "trade": str}}`; `areas_json`: רשימת מפתחות מ-`app/foresight/areas.py` או `null` (לפי העיר).
- אירוע `opened` של קריאה: `source` חדשים `weather`, `utility_alert`; `weather_task`, `weather_run_id`.
- `recurring_tasks.title` של בדיקה תקופתית מתחיל ב"בדיקה תקופתית: "; `next_due` שלה הוא יום **פתיחת הקריאה** (המועד פחות `INSPECTION_OPEN_DAYS`).
- `jobs`: שורות אידמפוטנטיות בשמות `inbound_email` (`inbound_email_token:<hash>`), `intake_notice`, `weather_upgrade`, `inspection_calendar` (`inspection:<id>:<מועד>:remind|overdue`, `inspection:<id>:ticket:<ticket>:certificate`, `inspection:building:<id>:unknown:<רבעון>`).
- `audit_log.action` חדשים: `mail_address_created`, `mail_address_rotated`, `mail_sender_approved`, `mail_sender_removed`, `mail_received`, `mail_unknown_recipient`, `mail_quarantined`, `mail_released`, `mail_rejected`, `mail_attachment_downloaded`, `mail_payment_change_request`, `mail_waiting`, `utility_bill_duplicate`, `utility_bill_corrected`, `utility_bill_confirmed`, `utility_bill_rejected`, `utility_notice_received`, `utility_anomaly`, `utility_abnormal_notice`, `utility_planned_outage`, `leak_check_opened`, `weather_settings_saved`, `weather_preparation_run`, `weather_preparation`, `weather_area_unknown`, `weather_feed_unavailable`, `inspection_configured`, `inspection_recorded`, `inspection_overdue`, `inspection_dates_missing`, `inspection_certificate_downloaded`.
- קובצי הקלטה: `tests/adapters/fixtures/ims/rssAlert_general_country_he.xml` (ההזנה האמיתית, נקראה פעם אחת ב-4.12.2026); `tests/adapters/fixtures/mailgun/*.json` (נכתבו ביד מהתיעוד); `tests/intake/fixtures/*.txt` (חשבונות סינתטיים).
