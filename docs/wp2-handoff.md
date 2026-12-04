# חבילה 2: שרת, מסד נתונים ומתאמים, מסמך מסירה

## מה נבנה

| נתיב | תוכן |
|---|---|
| `pyproject.toml`, `Makefile`, `.env.example`, `alembic.ini`, `.gitignore` | תלויות, יעדי `install` / `test` / `run` / `seed` / `lint` (וגם `wheels`, `migrate`, `clean`), כל משתני הסביבה |
| `app/main.py` | אפליקציית FastAPI, `/health`, טעינת הרחבות של חבילות מאוחרות (`EXTENSION_MODULES`) |
| `app/core/config.py` | הגדרות ממשתני סביבה, כולל `BRAND_NAME` ו-`PRIVACY_NOTICE_URL` |
| `app/core/db.py` | מנוע, סשנים, `Base` (עם `id`, `created_at`, `updated_at`), `begin_immediate`, `drop_all` |
| `app/core/models.py` | כל 34 הטבלאות של 5.3 ועוד `documents`; כל ה-enums |
| `app/core/migrations/` | Alembic; `versions/0001_initial_schema.py` יוצר את כל הסכמה |
| `app/core/auth.py` | כניסה בקוד חד-פעמי, טוקן סשן חתום, `building_router()` ובדיקת הרשאה לבניין |
| `app/core/audit.py` | יומן ביקורת אוטומטי לרשומות כספיות, ו-`audit.record()` לאירועים אחרים |
| `app/core/scheduler.py` | טבלת המשימות של 5.4, `@job(name)`, `run_once(name, run_key, fn)` |
| `app/core/messaging.py` | תור ההודעות היוצאות (`outbox`) וחלון השליחה |
| `app/core/webhooks.py`, `app/core/hooks.py` | שלושת ה-webhooks, אידמפוטנטיות, ונקודות ההרחבה לחבילות 3–5 |
| `app/core/mock_routes.py` | `/mock/pay/{id}`, `/mock/inbound` (רק במצב mock) |
| `app/core/api.py` | יבוא אקסל והעלאת מסמכים (JSON) |
| `app/core/importer.py`, `app/static/building-template.xlsx` | יבוא בניין מאקסל; התבנית נבנית ב-`scripts/make_building_template.py` |
| `app/core/documents.py`, `app/static/fonts/` | מילוי תבניות `01-legal/` לפי `fields.json`, והפקת PDF בעברית מימין לשמאל |
| `app/core/files.py`, `timeutil.py`, `phones.py`, `routing.py` | אחסון קבצים, שעון ולוח שנה, טלפונים, רשימת נתיבים |
| `app/adapters/base.py`, `mock_*.py`, `factory.py` | חמשת הממשקים בדיוק כמו ב-5.2, חמישה מימושי דמה, מפעל לפי `PROVIDER_MODE` |
| `scripts/seed_demo.py` | בניין הדמו "הדקל 12" |
| `tests/core/` | 166 בדיקות |
| `docs/changes.md` | כל התוספות והסטיות מ-5.2 ומ-5.3 |

## איך מתקינים, מריצים ובודקים

```
make install     # יוצר .venv ומתקין. אם קיימת התיקייה vendor/wheels ההתקנה נעשית בלי רשת
make test        # כל הבדיקות, בלי רשת ובלי מפתחות
make seed        # מריץ migrations ויוצר את בניין הדמו (לא עושה דבר אם כבר קיים)
make run         # מריץ migrations ומעלה שרת על http://localhost:8000
make lint
```

- `python scripts/seed_demo.py --reset` מוחק את **כל** הנתונים ויוצר את הדמו מחדש.
- התקנה בלי רשת: במכונה עם רשת מריצים פעם אחת `make wheels`, שיוצר את `vendor/wheels` (כ-41MB, לא נכנס ל-Git, תלוי בגרסת פייתון ובמערכת ההפעלה). במכונה שאין בה לא רשת ולא התיקייה הזאת, `make install` ייכשל.
- דרישת מערכת אחת מחוץ ל-pip: ספריית Pango (בשביל WeasyPrint). ב-Debian/Ubuntu: `apt install libpango-1.0-0 libpangoft2-1.0-0`.
- כניסה לדמו: `POST /auth/request-code` עם `{"phone": "050-1234567"}` (יו"ר הנציגות) או `050-0000001` (בעל החברה). הקוד מופיע בשורה האחרונה של `var/outbox.jsonl`. אחר כך `POST /auth/verify` עם `phone` ו-`code`.
- הבדיקות רצות על SQLite זמני. אפשר להריץ אותן גם על PostgreSQL: `TEST_DATABASE_URL=postgresql://... make test` (דורש `pip install ".[prod]"`).

## קריטריוני הקבלה

כולם נבדקו בהרצה בפועל. הפקודות והתוצאות נמצאות בדוח המסירה של החבילה; הבדיקה האוטומטית של כל קריטריון:

| # | קריטריון | איפה נבדק |
|---|---|---|
| 1 | `make install && make test` בלי רשת | הורץ בעותק נקי של המאגר, בתוך מרחב רשת מנותק (`unshare -n`), עם `vendor/wheels` |
| 2 | `make seed && make run`, `/health` מחזיר `{"status":"ok"}` | הורץ; וגם `tests/core/test_app.py` |
| 3 | כל טבלה ושדה מ-5.3 בסכמה | `tests/core/test_schema.py` (קורא את הטבלה מתוך התוכנית ומשווה למסד שנוצר ב-migration) |
| 4 | webhook כפול יוצר רשומה אחת | `tests/core/test_webhooks.py` |
| 5 | יבוא אקסל שגוי מחזיר שגיאות ואינו כותב | `tests/core/test_importer.py` |
| 6 | 403 על כל נתיב של בניין אחר | `tests/core/test_isolation.py` |
| 7 | שינוי ברשומה כספית יוצר שורת `audit_log` | `tests/core/test_audit.py` |
| 8 | אותו `run_key` לא רץ פעמיים | `tests/core/test_scheduler.py` |
| 9 | הודעה יזומה בשבת או אחרי 21:00 ממתינה; חירום נשלח מיד | `tests/core/test_messaging.py` |

## מה חבילה 3 (גבייה והנהלת חשבונות) צריכה לדעת

1. **תשלום שמגיע מהסולק.** `POST /webhooks/payments` (וגם `/mock/pay/{id}`) יוצר שורת `payments` אחת, בסכום ברוטו, עם העמלה ב-`fee_agorot` ו-`source=webhook`, ואז קורא ל-hooks. כל השאר שלכם: הקצאה לחיובים, קבלה, רישום העמלה כהוצאה, יצירת `recurring_mandates` מתוך `event.token`.
   ```python
   from app.core import hooks

   @hooks.on_payment_event
   def handle(db, event, payment):   # payment הוא None כשהסטטוס אינו succeeded
       ...
   ```
   ה-hook רץ בתוך הטרנזקציה של ה-webhook. אם הוא זורק חריגה, גם שורת התשלום מתבטלת והסולק ישלח שוב. אין לקרוא ל-`db.commit()` בתוך ה-hook.
2. **משימות מתוזמנות.** רושמים את גוף המשימה לפי השם מ-5.4: `@scheduler.job("create_monthly_charges")` על פונקציה `(db, now)`. המתזמן מוסיף לבד `run_key` לפי התקופה (`create_monthly_charges:2027-01`) ולא מריץ פעמיים. להרצה ידנית או בבדיקה: `scheduler.run_scheduled(name, now)`. למשימה משלכם: `scheduler.run_once(name, run_key, fn)`. משימה שנכשלה נרשמת כ-`failed` ואינה חוזרת אלא עם `retry_failed=True`. המודול `app.billing.jobs` נטען אוטומטית ב-`app/main.py` אם הוא קיים; אם יש בו `router`, הוא מחובר.
3. **יומן ביקורת.** כל הוספה, עדכון ומחיקה של רשומה כספית דרך ה-ORM נרשמים לבד (הרשימה: `models.FINANCIAL_MODELS`). **עדכון המוני ב-SQL (`session.execute(update(...))`) עוקף את היומן, ולכן אסור ברשומות כספיות.** לאירוע שאינו שינוי שורה: `audit.record(db, action=..., entity=..., entity_id=..., building_id=...)`. במשימה או בסקריפט: `with audit.actor("person:5"):`.
4. **מספרי קבלות בלי חורים.** יש אילוץ ייחודיות על `(building_id, number)`. בטרנזקציה שקוראת את המספר האחרון ואז כותבת, קוראים קודם כול ל-`app.core.db.begin_immediate(session)`: ב-SQLite הכותבים ימתינו בתור במקום להיכשל ב-"database is locked". ב-PostgreSQL הפונקציה לא עושה דבר, ושם צריך `SELECT ... FOR UPDATE` על שורת הבניין או ניסיון חוזר על הפרת הייחודיות.
5. **הודעות.** שולחים רק דרך `app.core.messaging` (`send_text`, `send_template`, `send_document`), לא ישירות לספק. ברירת המחדל היא הודעה יזומה שמכבדת את חלון השליחה; `proactive=False` לתשובה בתוך שיחה; `emergency=True` לחירום. הפונקציות אינן עושות commit.
6. **מסמכים ומכתבים.** `documents.render_pdf(db, "debt-letters", building_id, section="notice" | "warning_letter", unit_id=..., debt_case_id=..., debt_action_id=..., recipient="payer" | "owner", extra={"payment_link": url}, save=True)` ו-`documents.render_whatsapp(..., section="reminder1" | "reminder2" | "notice" | "warning_letter")`. את `payment_link` מספקים ב-`extra` (מ-`factory.get_payments().create_payment_link(...)`). שדה בלי ערך זורק `MissingFieldsError`; עם `strict=False` נשאר קו ריק והשדה מופיע ב-`.missing`. הערות "טיוטה לבדיקת עורך דין" נשארות ב-PDF בכוונה עד לאישור עו"ד.
7. **מסמכים שהנציגות מעלה לתיק תביעה** נמצאים בטבלת `documents`, לפי `doc_type`: `fee_resolution` (פריט 5 ברשימה), `committee_appointment` (6), `agreed_bylaws` (7), `land_registry_extract` (8), `delivery_proof` (12). העלאה: `POST /api/buildings/{building_id}/documents` (multipart: `file`, `doc_type`, ורשות `unit_id`, `debt_case_id`, `title`, `notes`). הקובץ עצמו: `files.get_storage().read(doc.file_path)`.
8. **יתרות פתיחה.** היבוא שומר את יתרת החוב ב-`units.opening_balance_agorot` (חיובי = חוב) ואינו יוצר חיוב. יצירת חיוב מסוג `opening_balance` היא שלכם.
9. **שעון לסימולציות.** כל הקוד קורא את הזמן מ-`timeutil.utcnow()`. לסימולציה של 80 יום: `with timeutil.frozen_time(datetime(...)):` או `timeutil.set_clock(fn)`. אין להשתמש ב-`datetime.now()`.
10. **ספק התשלומים המדומה.** סכום שמסתיים ב-13 אגורות נדחה, גם בקישור וגם ב-`charge_token`. `charge_token` אידמפוטנטי לפי `idempotency_key`. העמלה המדומה: 1.4% ועוד 1.20 ₪ לאשראי, 1.7% ועוד 1.20 ₪ ל-Bit. token תקין מתחיל ב-`mocktok_`.
11. **Enums.** השמה של מחרוזת לעמודת enum (`charge.status = "paid"`) נשמרת מיד כחבר ה-enum (`ChargeStatus.PAID`), וערך לא חוקי זורק `ValueError` בהשמה.
12. **הפרדה בין בניינים.** נתיב חדש של בניין נבנה עם `auth.building_router("/prefix")`, כך שהנתיב כולל `{building_id}` והבדיקה ב-`test_isolation.py` מכסה אותו לבד. מזהים שמגיעים בגוף הבקשה (דירה, תיק חוב) צריך לבדוק ידנית שהם שייכים לאותו בניין; ראו `upload_document` ב-`app/core/api.py`.
13. **בדיקות.** `tests/conftest.py` נותן `db`, `client`, `two_buildings`, `make_building`, `make_user`, `auth_headers`, ו-`fresh(db)` (לקרוא לו אחרי שהאפליקציה כתבה, כדי שהסשן של הבדיקה יראה את השינוי). כל בדיקה מתחילה ממסד ריק.
14. **נתוני הדמו.** 24 דירות ב-350 ₪ בשיטת `fixed`; שלושת החודשים שקדמו לחודש הנוכחי; דירה 7 לא שילמה חודשיים ויש לה `debt_case` בשלב `notice`; דירה 20 לא שילמה את החודש האחרון; דירה 15 שילמה חצי. לדירות 4, 9, 13, 16, 19, 22 יש שוכר שהוא המשלם. יתרת פתיחה בבנק 12,500 ₪. הנתונים נכתבו כשורות ישירות, לא דרך לוגיקת גבייה.

## סטיות מהתוכנית

הפירוט המלא ב-`docs/changes.md`. בקצרה:

1. **שלוש התוספות מחבילה 1:** ההגדרה `PRIVACY_NOTICE_URL`; הטבלה `documents`; העמודה `vendors.available_shabbat_holidays` (התוכנית, במכשול 22, מזכירה שדה כזה ב-`building_vendors`).
2. **תוספות לסכמה:** עמודות נוספות ב-`outbox`, ב-`users`, ב-`audit_log` וב-`conversations`; `agreements.building_id` אינו חובה.
3. **טבלאות-בת בלי `building_id`**, בדיוק כמו ברשימת השדות של 5.3, אף שהמשפט הכללי שם אומר "כל טבלה תפעולית".
4. **שבת וחג:** התוכנית קובעת "עד מוצאי שבת". בפועל כל יום השבת או החג חסום, והשליחה מתחדשת ב-08:00 ביום החול הבא. זה מחמיר מהתוכנית, לא מקל. יום העצמאות אינו נחשב יום מנוחה.
5. **קבצים ונתיבים שאינם ברשימת התוצר:** `app/core/{messaging,hooks,webhooks,mock_routes,api,phones,routing}.py`, `app/adapters/_state.py`, `alembic.ini`, `scripts/make_building_template.py`; הנתיבים `/auth/*`, `/api/buildings/{building_id}...`, `/admin/buildings/import`. מסכי הכניסה עצמם נשארו לחבילה 6.
6. **גרסאות:** נבדק על Python 3.13 (התוכנית: 3.12; `requires-python >= 3.12`). ספריית הבדיקות היא `httpx2`, כי גרסת Starlette הנוכחית דורשת אותה.
7. **הגנה שלא בתוכנית:** ב-`APP_ENV=production` השרת מסרב לעלות עם `SECRET_KEY` של פיתוח, או במצב mock בלי `ALLOW_MOCK_IN_PRODUCTION=true`.

## מה נשאר פתוח

1. **התקנה במכונה נקייה בלי רשת** אפשרית רק עם `vendor/wheels` שנבנה מראש לאותה פלטפורמה.
2. **אימות חתימות ה-webhooks** הוא כללי (HMAC-SHA256 על גוף הבקשה). חבילה 8 צריכה להחליף אותו בסכמה המדויקת של כל ספק, ולהוסיף את `GET /webhooks/whatsapp` לאימות מול Meta.
3. **משימת `anonymize_closed_buildings`** רשומה בלוח הזמנים אבל אין לה גוף, והתוכנית אינה משייכת אותה לחבילה. דורש החלטה.
4. **`comms_level=essential_only`** ("הסר") אינו נאכף בתור ההודעות. מי ששולח הודעה צריך לבדוק אותו; מתאים לחבילה 4.
5. **המתזמן רץ בתוך תהליך השרת.** `SCHEDULER_ENABLED=true` רק בתהליך אחד. טבלת `jobs` מונעת ריצה כפולה של משימות עם `run_key`, אבל `outbox_dispatch` רץ בלי מפתח.
6. **סשן אינו ניתן לביטול מצד השרת** לפני שפג תוקפו (12 שעות), אלא על ידי סימון המשתמש כלא פעיל. אין הגבלת קצב כללית על `/auth/*`, רק קוד אחד לדקה למשתמש וחמישה ניסיונות לקוד. חבילה 6 צריכה להוסיף הגנת CSRF לטפסים (העוגייה מוגדרת `SameSite=Lax`).
7. **אין הצפנה במנוחה** לקבצים ולמסד המקומי (דרישת 2.6); זה עניין של סביבת הייצור, בחבילה 8.
8. **יומן הביקורת אינו רושם קריאות** (צפייה ברשימת חייבים, למשל), מלבד הורדת מסמך. אם העו"ד ידרוש יומן גישה מלא, חבילה 6 תוסיף `audit.record` במסכים הרגישים.
9. **WeasyPrint** מזהיר שגרסאות עתידיות ידרשו את ספריית המערכת HarfBuzz-Subset; כרגע ההפקה עובדת בלעדיה.
10. **הגופן** המשובץ הוא DejaVu Sans (רישיון חופשי, כולל עברית ואת הסימן ₪). אם ייבחר גופן מותג, מחליפים שני קבצים ב-`app/static/fonts/`.
11. **`MockLLM`** מזהה לפי מילות מפתח גסות (למשל "גז" נמצא גם בתוך "גזבר"). חבילה 4 אמורה להחליף או להרחיב את טבלת הכללים שלו (`add_rule`).
12. **המסמכים המשפטיים** עדיין טיוטות שלא אושרו בידי עו"ד; ראו `docs/wp1-handoff.md`.
