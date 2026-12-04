"""ImsWeather: the real WeatherWarningProvider, on the public warning feed of the Israel
Meteorological Service (package 10). Loaded only with PROVIDER_MODE=live. No key, no account.

Source (primary, read on 4.12.2026): https://ims.gov.il/en/RSS_ForecastAlerts lists the RSS
feeds: countrywide ("All Warnings", limited visibility, marine) and, for the north, the
centre and the south, flood / stormy weather / fires-and-extreme-temperatures. The page builds
the links in the browser, so only ONE address was confirmed by fetching it, once, on 4.12.2026:

    https://ims.gov.il/sites/default/files/ims_data/rss/alert/rssAlert_general_country_he.xml

(the countrywide feed of all warnings, in Hebrew; saved as
tests/adapters/fixtures/ims/rssAlert_general_country_he.xml). It carries every warning with
the areas named in the text, so the regional feeds are not needed. Other addresses can be
set in IMS_FEED_URLS; they were NOT fetched.

The format, as that file really is: RSS 2.0, <ttl>15</ttl>; each <item> has
    <guid>   the publication time (not a stable id of the event)
    <title>  "<kind> עודכן ב-DD/MM HH:MM", e.g. "הצפות עודכן ב-03/12 12:04"
    <description> HTML: "[עדכון: ](התראה מוקדמת|אזהרה) (צהובה|כתומה|אדומה) על <kind> <areas>
                  ב-DD/MM מ-HH עד HH" or "... מ-DD/MM ב-HH עד DD/MM ב-HH", then free sentences.
There is no machine-readable area, level or time: all three are read from the Hebrew
sentence. An item whose sentence does not fit the pattern is returned with hazard "other"
(it triggers nothing) rather than guessed.

Kinds seen in the recorded file: שטפונות בזק, הצפות, סופות רעמים וברקים, ים גבוה (two kinds),
ערפילי הרים, הגבלות ראות. The other kinds in HAZARD_WORDS (wind, snow, heat, cold) come from the
category names on the IMS page, NOT from a recorded item: their exact wording is unverified.
"""
from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from app.adapters import _http
from app.adapters._http import HttpTransport, ProviderError
from app.adapters.base import WeatherWarningItem
from app.core.config import get_settings
from app.core.timeutil import ensure_utc, local_tz

USER_AGENT = "feed-reader/1.0"              # generic on purpose: nothing identifying leaves the server
MAX_FEED_BYTES = 2_000_000
LEVELS = {"צהובה": "yellow", "כתומה": "orange", "אדומה": "red"}
# kind (as in the title) -> hazard. First match wins. "other" kinds are stored and ignored.
HAZARD_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("other", ("ים גבוה", "ראות", "ערפיל", "ערפל", "אבק", "שרפות", "שריפות")),
    ("flood", ("שטפונות", "שיטפונות", "הצפות", "הצפה")),
    ("snow", ("שלג",)),
    ("wind", ("רוחות", "רוח חזקה")),
    ("storm", ("סופות", "סופה", "ברד", "גשם")),
    ("heat", ("עומס חום", "גל חום", "שרב", "חום כבד", "חום קיצוני")),
    ("cold", ("קרה", "קור קיצוני", "גל קור")),
)
_TAGS = re.compile(r"<[^>]+>")
_HEAD = re.compile(r"^(?:עדכון:\s*)?(התראה מוקדמת|אזהרה)\s+(צהובה|כתומה|אדומה)\s+על\s+(.*)$", re.S)
_RANGE_SAME_DAY = re.compile(r"\sב-(\d{1,2})/(\d{1,2})\s+מ-(\d{1,2})(?::\d{2})?\s+עד\s+(\d{1,2})(?::\d{2})?")
_RANGE_TWO_DAYS = re.compile(r"\sמ-(\d{1,2})/(\d{1,2})\s+ב-(\d{1,2})(?::\d{2})?\s+עד\s+(\d{1,2})/(\d{1,2})\s+ב-(\d{1,2})(?::\d{2})?")
_TITLE_TAIL = re.compile(r"\s+עודכן\s+ב-.*$")


def hazard_of(kind: str) -> str:
    for hazard, words in HAZARD_WORDS:
        if any(word in kind for word in words):
            return hazard
    return "other"


def _moment(reference: datetime, day: int, month: int, hour: int) -> datetime | None:
    """A local day/month/hour near the publication time (the feed gives no year)."""
    local = reference.astimezone(local_tz())
    for year in (local.year, local.year + 1, local.year - 1):
        try:
            extra = timedelta(days=1) if hour == 24 else timedelta(0)
            candidate = datetime(year, month, day, hour % 24, tzinfo=local_tz()) + extra
        except ValueError:
            continue
        if abs((candidate - local).days) <= 60:
            return ensure_utc(candidate)
    return None


def parse_item(guid: str, title: str, description: str, pub_date: str) -> WeatherWarningItem:
    text = " ".join(html.unescape(_TAGS.sub(" ", html.unescape(description or ""))).split())
    title = " ".join((title or "").split())
    kind = _TITLE_TAIL.sub("", title).strip()
    try:
        published = ensure_utc(parsedate_to_datetime(pub_date)) if pub_date else None
    except (TypeError, ValueError):
        published = None
    external_id = "ims-" + hashlib.sha256(f"{guid}|{title}|{text}".encode()).hexdigest()[:40]
    unknown = WeatherWarningItem(external_id=external_id, hazard="other", level="yellow", advance=True, title=title[:300],
                                 text=text, areas_text="", starts_at=None, ends_at=None, published_at=published)
    head = _HEAD.match(text)
    if head is None or published is None:
        return unknown
    rest = head.group(3)
    starts = ends = None
    two = _RANGE_TWO_DAYS.search(" " + rest)
    one = _RANGE_SAME_DAY.search(" " + rest)
    if two and (not one or two.start() <= one.start()):
        d1, m1, h1, d2, m2, h2 = (int(x) for x in two.groups())
        starts, ends, cut = _moment(published, d1, m1, h1), _moment(published, d2, m2, h2), two.start()
    elif one:
        day, month, h1, h2 = (int(x) for x in one.groups())
        starts, ends, cut = _moment(published, day, month, h1), _moment(published, day, month, h2), one.start()
    else:
        return unknown
    if starts is None or ends is None:
        return unknown
    areas = (" " + rest)[:cut].strip()
    if kind and areas.startswith(kind):
        areas = areas[len(kind):].strip()
    return WeatherWarningItem(external_id=external_id, hazard=hazard_of(kind or rest), level=LEVELS[head.group(2)],
                              advance=head.group(1) == "התראה מוקדמת", title=title[:300], text=text, areas_text=areas,
                              starts_at=starts, ends_at=ends, published_at=published)


def parse_feed(body: bytes) -> list[WeatherWarningItem]:
    if b"<!DOCTYPE" in body[:2000] or b"<!ENTITY" in body:           # no entity tricks in a feed
        raise ProviderError("the weather feed is not plain RSS")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ProviderError(f"the weather feed is not valid XML: {exc}") from exc
    return [parse_item(item.findtext("guid") or "", item.findtext("title") or "", item.findtext("description") or "",
                       item.findtext("pubDate") or "") for item in root.iter("item")]


class ImsWeather:
    def __init__(self, transport: HttpTransport | None = None) -> None:
        self.transport = transport or _http.default_transport()

    def fetch_warnings(self) -> list[WeatherWarningItem]:
        items: dict[str, WeatherWarningItem] = {}
        for url in [u.strip() for u in get_settings().IMS_FEED_URLS.split(",") if u.strip()]:
            response = self.transport.request("GET", url, headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, text/xml"},
                                              timeout=20.0)
            if not response.ok:
                raise ProviderError(f"the weather feed answered HTTP {response.status}", status=response.status)
            if len(response.body) > MAX_FEED_BYTES:
                raise ProviderError("the weather feed is larger than expected")
            for item in parse_feed(response.body):
                items.setdefault(item.external_id, item)
        return list(items.values())
