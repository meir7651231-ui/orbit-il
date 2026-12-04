"""Warning areas (package 10). The meteorological service names areas inside a Hebrew
sentence ("במישור החוף המרכזי והדרומי ובשפלה"); there is no code list in the feed. So an area
here is a key, a Hebrew name and the phrases that mean it in a warning.

VERIFIED in the feed recorded on 4.12.2026 (tests/adapters/fixtures/ims/): בקעת הירדן, מדבר יהודה,
ים המלח, מישור החוף המרכזי, מישור החוף הדרומי ("המרכזי והדרומי"), השפלה, הכרמל, מישור החוף הצפוני,
צפון השרון, צפון השומרון, הרי הצפון, הרי המרכז, עמק החולה. Every other phrase is an assumption about
how the service words that area, to be corrected when a warning for it is first seen.

A building's areas come from its city (CITY_AREAS); the owner corrects them on the weather
screen. A building in a city that is not listed has NO area: it gets no automatic run, the
screen says so, and the owner is told once.
"""
from __future__ import annotations

# key -> (Hebrew name, phrases in a warning text, region)
AREAS: dict[str, tuple[str, tuple[str, ...], str]] = {
    "coast_north": ("מישור החוף הצפוני", ("מישור החוף הצפוני",), "north"),
    "carmel": ("הכרמל", ("כרמל",), "north"),
    "galilee_upper": ("הגליל העליון", ("גליל העליון", "הרי הצפון", "בגליל"), "north"),
    "galilee_lower": ("הגליל התחתון", ("גליל התחתון", "הרי הצפון", "בגליל"), "north"),
    "golan": ("רמת הגולן והחרמון", ("גולן", "חרמון"), "north"),
    "hula": ("עמק החולה", ("עמק החולה", "אצבע הגליל"), "north"),
    "kinneret": ("הכינרת", ("כינרת", "כנרת"), "north"),
    "jezreel": ("עמק יזרעאל והעמקים", ("עמק יזרעאל", "העמקים", "בעמקים"), "north"),
    "jordan_valley": ("בקעת הירדן ועמק בית שאן", ("בקעת הירדן", "עמק בית שאן"), "north"),
    "sharon": ("השרון", ("שרון",), "center"),
    "coast_central": ("מישור החוף המרכזי (גוש דן)", ("מישור החוף המרכזי",), "center"),
    "shfela": ("השפלה", ("שפלה",), "center"),
    "samaria": ("השומרון", ("שומרון",), "center"),
    "jerusalem_hills": ("הרי ירושלים והרי המרכז", ("הרי ירושלים", "הרי המרכז", "בירושלים", "הרי יהודה"), "center"),
    "coast_south": ("מישור החוף הדרומי", ("מישור החוף הדרומי", "מישור החוף המרכזי והדרומי"), "south"),
    "judean_desert": ("מדבר יהודה וים המלח", ("מדבר יהודה", "ים המלח"), "south"),
    "negev_north": ("צפון הנגב", ("צפון הנגב", "בנגב"), "south"),
    "negev": ("הנגב", ("נגב",), "south"),
    "arava": ("הערבה", ("ערבה",), "south"),
    "eilat": ("אילת", ("אילת",), "south"),
}
REGION_PHRASES = {"north": ("צפון הארץ", "בצפון ובמרכז"), "center": ("מרכז הארץ", "בצפון ובמרכז", "במרכז ובדרום"),
                  "south": ("דרום הארץ", "במרכז ובדרום")}
COUNTRYWIDE = ("כל הארץ", "רוב אזורי הארץ", "רחבי הארץ", "כל אזורי הארץ")

CITY_AREAS: dict[str, tuple[str, ...]] = {
    "תל אביב": ("coast_central",), "תל אביב יפו": ("coast_central",), "רמת גן": ("coast_central",), "גבעתיים": ("coast_central",),
    "בני ברק": ("coast_central",), "חולון": ("coast_central",), "בת ים": ("coast_central",), "פתח תקווה": ("coast_central",),
    "ראשון לציון": ("coast_central",), "קריית אונו": ("coast_central",), "אור יהודה": ("coast_central",), "יהוד": ("coast_central",),
    "גבעת שמואל": ("coast_central",), "רמת השרון": ("coast_central", "sharon"), "הרצליה": ("coast_central", "sharon"),
    "רעננה": ("sharon",), "כפר סבא": ("sharon",), "הוד השרון": ("sharon",), "נתניה": ("sharon",), "חדרה": ("sharon", "coast_north"),
    "ראש העין": ("sharon", "shfela"), "רחובות": ("shfela",), "נס ציונה": ("shfela",), "לוד": ("shfela",), "רמלה": ("shfela",),
    "מודיעין": ("shfela",), "מודיעין מכבים רעות": ("shfela",), "יבנה": ("shfela", "coast_south"), "גדרה": ("shfela",),
    "קריית גת": ("shfela", "coast_south"), "בית שמש": ("shfela", "jerusalem_hills"), "ירושלים": ("jerusalem_hills",),
    "אשדוד": ("coast_south",), "אשקלון": ("coast_south",), "שדרות": ("coast_south", "negev_north"),
    "באר שבע": ("negev_north", "negev"), "דימונה": ("negev",), "ערד": ("negev", "judean_desert"), "אילת": ("eilat", "arava"),
    "חיפה": ("carmel", "coast_north"), "קריית אתא": ("coast_north",), "קריית ביאליק": ("coast_north",), "קריית מוצקין": ("coast_north",),
    "קריית ים": ("coast_north",), "נשר": ("carmel",), "טירת כרמל": ("carmel", "coast_north"), "עכו": ("coast_north",),
    "נהריה": ("coast_north",), "כרמיאל": ("galilee_lower",), "נצרת": ("galilee_lower", "jezreel"), "נוף הגליל": ("galilee_lower", "jezreel"),
    "עפולה": ("jezreel",), "בית שאן": ("jordan_valley",), "טבריה": ("kinneret", "galilee_lower"), "צפת": ("galilee_upper",),
    "קריית שמונה": ("hula", "galilee_upper"), "קצרין": ("golan",), "אריאל": ("samaria",), "זכרון יעקב": ("carmel", "coast_north"),
}


def _plain(text: str) -> str:
    return " ".join((text or "").replace("-", " ").replace("־", " ").replace('"', "").replace("'", "").split())


def areas_for_city(city: str | None) -> tuple[str, ...]:
    wanted = _plain(city or "").replace("קרית", "קריית")
    for name, areas in CITY_AREAS.items():
        if _plain(name) == wanted:
            return areas
    return ()


def clean_keys(keys: list[str] | tuple[str, ...] | None) -> list[str]:
    return [key for key in dict.fromkeys(keys or []) if key in AREAS]


def matches(area_keys: list[str] | tuple[str, ...], areas_text: str) -> bool:
    """Does a warning whose sentence names `areas_text` cover any of these areas?"""
    text = _plain(areas_text)
    if not text or not area_keys:
        return False
    if any(_plain(phrase) in text for phrase in COUNTRYWIDE):
        return True
    for key in area_keys:
        if key not in AREAS:
            continue
        _, phrases, region = AREAS[key]
        if any(_plain(phrase) in text for phrase in phrases) or any(_plain(p) in text for p in REGION_PHRASES[region]):
            return True
    return False


def names(area_keys: list[str] | tuple[str, ...]) -> str:
    return ", ".join(AREAS[key][0] for key in area_keys if key in AREAS)
