"""Package 10, feature 2: the building warns in advance.

    areas.py        the warning areas of the meteorological service, and city -> areas
    weather.py      official warnings -> one preparation run per building and warning
    inspections.py  the catalogue of periodic inspections and each building's calendar,
                    on top of app.dispatch.recurring (no parallel task mechanism)
    notify.py       the Hebrew messages
    jobs.py         the two scheduled jobs: weather_warnings_poll, inspection_calendar_watch
    routes.py       the committee screens

Nothing here is an emergency channel. Home Front Command alerts are NOT relayed at all
(research document 2.3: no official interface; a delay is a risk to life): for those, people
use the official application.
"""
HAZARD_HE = {"flood": "הצפות ושיטפונות", "storm": "סופות רעמים וגשם", "wind": "רוחות חזקות", "snow": "שלג",
             "heat": "חום קיצוני", "cold": "קור קיצוני וקרה", "other": "אחר"}
LEVEL_HE = {"yellow": "צהובה", "orange": "כתומה", "red": "אדומה"}
LEVEL_ORDER = {"yellow": 1, "orange": 2, "red": 3}
INSPECTION_STATUS_HE = {"valid": "בתוקף לפי התאריך שהוזן", "due_soon": "מתקרבת", "overdue": "באיחור", "unknown": "לא ידוע",
                        "not_applicable": "לא רלוונטי לבניין"}
