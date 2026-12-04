"""Package 7, acceptance criteria 4-7, checked on the texts of 07-sales/.

4. every market number in the materials is one of the numbers of chapter 3 of the plan and
   comes with its source; no "cheapest" / "number 1" claims;
5. the four pillars of the offer appear in every material;
6. no template of a proactive marketing WhatsApp / SMS message;
7. pitch-script.md answers 15 objections.
"""
from __future__ import annotations

import re

import pytest

from tests.sales.conftest import MATERIALS, REPO, SALES, all_texts, read

PLAN = (REPO / "00-master-plan.md").read_text(encoding="utf-8")
PLAN_MARKET = PLAN[PLAN.index("## 3. שוק ומתחרים"):PLAN.index("## 4. מה המערכת עושה")]
ALL = all_texts()


def test_all_outputs_exist():
    for name in [*MATERIALS, "landing/index.html", "landing/style.css"]:
        path = SALES / name
        assert path.is_file() and path.stat().st_size > 500, name
    assert (REPO / "app" / "dashboard" / "routes_leads.py").is_file()
    assert (REPO / "docs" / "wp7-handoff.md").is_file()


# ---- criterion 5: the four pillars ----------------------------------------------------------------
PILLARS = {
    "first month free": r"חודש (?:ה)?ראשון חינם",
    "cheaper than the current company": r"זול מ(?:ה)?חבר(?:ה הנוכחית|ת ניהול)|חיסכון",
    "cancel at any time": r"ביטול בכל עת|לבטל בכל עת",
    "separate bank account": r"חשבון (?:ה)?בנק (?:נפרד|על שם הבניין|של הבניין)|חשבון על שם הבניין",
    "full transparency": r"שקיפות",
}
PILLAR_FILES = [*MATERIALS, "landing/index.html"]


@pytest.mark.parametrize("name", PILLAR_FILES)
def test_four_pillars_in_every_material(name):
    text = re.sub(r"[*_>]", "", ALL[name])
    missing = [pillar for pillar, pattern in PILLARS.items() if not re.search(pattern, text)]
    assert not missing, f"{name} lacks: {missing}"
    assert re.search(r"30 יום", text), f"{name}: the notice period"


@pytest.mark.parametrize("name", PILLAR_FILES)
def test_price_is_stated_the_same_everywhere(name):
    text = ALL[name]
    assert "39 ₪" in text or "39 שקלים" in text
    for wrong in ("39 ₪ לדירה לחודש לפני מע", "39 ₪ + מע", "פלוס מע\"מ", "בתוספת מע\"מ"):
        assert wrong not in text


# ---- criterion 4: market numbers and unfounded claims ----------------------------------------------
# Every shekel amount that may appear in the kit, and where it comes from.
PRICE_LIST = {"39", "590", "0"}                                    # plan 3.4
PRICE_EXAMPLES = {"468", "49.17", "936", "1,560", "624"}            # 12 / 24 / 40 (and 16) apartments x the rule
CONTRACT = {"500", "3,000", "1,500"}                               # approval ceilings, agreement section 6
SPAM_LAW = {"1,000"}                                               # plan 2.7, finding 39
MARKET = {"120", "100", "138"}                                     # plan 3.1: 80-120, 80-100, 100 and ~138 per apartment
MARKET_DERIVED = {"1,440", "2,880", "4,800"}                       # 12 / 24 / 40 apartments x 80-120 (upper ends)
CALCULATOR_EXAMPLE = {"2,400", "1,464", "17,568"}                  # 24 apartments paying 100 today
DEMO_DATA = {"700", "500.00", "350"}                               # the demo building, the Excel example row
ALLOWED = (PRICE_LIST | PRICE_EXAMPLES | CONTRACT | SPAM_LAW | MARKET | MARKET_DERIVED | CALCULATOR_EXAMPLE | DEMO_DATA)
AMOUNT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:₪|שקלים|שקל\b)")
RANGE = re.compile(r"(\d[\d,]*)\s*[–-]\s*(\d[\d,]*)\s*₪")


@pytest.mark.parametrize("name", sorted(ALL))
def test_every_amount_is_a_known_number(name):
    text = ALL[name]
    if name.endswith(".js"):
        text = "\n".join(line for line in text.splitlines() if "₪" in line and '"' in line and "money(" not in line)
    unknown = sorted({amount for amount in AMOUNT.findall(text) if amount not in ALLOWED})
    assert not unknown, f"{name}: amounts with no source: {unknown}"


def test_market_numbers_are_the_plans_numbers():
    """The registry above really is chapter 3 of the plan."""
    assert "80–120 ₪ לדירה לחודש, לפני מע\"מ" in PLAN_MARKET and "midrag.co.il/Content/Price/18485" in PLAN_MARKET
    assert "80–100 ₪ לדירה לחודש" in PLAN_MARKET and "100 ₪ לדירה" in PLAN_MARKET and "138 ₪ לדירה" in PLAN_MARKET
    assert "936 ₪" in PLAN_MARKET and "590 ₪" in PLAN_MARKET
    for low, high, units in (("960", "1,440", 12), ("1,920", "2,880", 24), ("3,200", "4,800", 40)):
        assert (int(low.replace(",", "")), int(high.replace(",", ""))) == (units * 80, units * 120)


@pytest.mark.parametrize("name", sorted(ALL))
def test_market_ranges_come_with_their_source(name):
    text = ALL[name]
    ranges = {match.group(0) for match in RANGE.finditer(text)}
    for low, high in RANGE.findall(text):
        assert (low, high) in {("80", "120"), ("80", "100"), ("960", "1,440"), ("1,920", "2,880"), ("3,200", "4,800")}, \
            f"{name}: range {low}-{high} is not in chapter 3 of the plan"
    if ranges:
        assert "מידרג" in text, f"{name}: a market range without its source"
        assert "לפני מע\"מ" in text, f"{name}: the market range is before VAT and must say so"


BANNED_CLAIMS = [r"הכי זול", r"הזול ביותר", r"הזול בשוק", r"הזולים ביותר", r"מספר 1\b", r"מס' 1\b", r"מספר אחת", r"#1",
                 r"המוביל(?:ה|ים)?\b", r"הטוב(?:ה|ים)? ביותר", r"100% גבייה", r"מובטח", r"אלפי (?:לקוחות|בניינים|דיירים)",
                 r"מאות (?:לקוחות|בניינים)", r"מאושר (?:על ידי|בידי|ע\"י)", r"בעל(?:ת|י)? רישיון", r"בפיקוח (?:משרד|רשות)",
                 r"אושר (?:על ידי|בידי) עו", r"לקוחות מרוצים", r"ללא סיכון"]


@pytest.mark.parametrize("name", sorted(ALL))
def test_no_unfounded_claims(name):
    text = ALL[name]
    # the kit tells the owner which phrases NOT to use; those instruction lines are not claims
    lines = [line for line in text.splitlines() if not re.search(r"לא (?:אומרים|מבטיחים|מציגים|מוסיפים)|אין להשתמש", line)]
    body = "\n".join(lines)
    found = [pattern for pattern in BANNED_CLAIMS if re.search(pattern, body)]
    assert not found, f"{name}: {found}"


@pytest.mark.parametrize("name", sorted(ALL))
def test_no_named_competitor_and_no_invented_proof(name):
    text = ALL[name]
    for competitor in ("Bllink", "בלינק", "Dreampo", "VaadBot", "L.D.R", "A.G.R", "PayBox", "פייבוקס"):
        assert competitor not in text, f"{name} names {competitor}"
    assert not re.search(r"\d+\s*(?:בניינים|לקוחות|ועדים) (?:כבר|סומכים|בחרו|מנוהלים)", text)
    assert not re.search(r"[\"״][^\"״\n]{10,}[\"״]\s*[-–,]\s*(?:[א-ת]+ [א-ת]\.|יו\"ר ועד|חבר ועד ב)", text), "looks like a testimonial"


# ---- criterion 6: no proactive marketing message template --------------------------------------------
def message_like_blocks(text: str) -> list[str]:
    """Fenced blocks and block quotes: the places where a ready-to-send wording would live."""
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.S)
    quote: list[str] = []
    for line in [*text.splitlines(), ""]:
        if line.startswith(">"):
            quote.append(line.lstrip("> ").strip())
        elif quote:
            blocks.append("\n".join(quote))
            quote = []
    return blocks


@pytest.mark.parametrize("name", MATERIALS)
def test_no_marketing_message_template(name):
    text = ALL[name]
    for block in message_like_blocks(text):
        first = next((line for line in block.splitlines() if line.strip()), "")
        assert not re.match(r"^[#* ]*(?:שלום|היי|הי|אהלן)\b", first), f"{name}: a ready-made message: {first[:60]}"
        assert not re.search(r"להסרה השיבו|להסרה:|הסר לקבלת", block), f"{name}: an unsubscribe line of a marketing message"
        assert not re.search(r"wa\.me|whatsapp\.com/send|sms:", block), name
    assert not re.search(r"(?:תבנית|נוסח)(?: מוכן)? ל(?:הודעת|מסרון|SMS)[^.\n]*שיווקי", text) or name == "outreach-rules.md"


def test_outreach_rules_follow_the_plan():
    text = read("outreach-rules.md")
    for must in ("הסכמה מפורשת", "1,000 ₪", "דף הנחיתה", "פלאייר", "המלצה", "שיחת טלפון אנושית", "חיוג אוטומטי",
                 "הודעות שירות בלבד", "audit_log", "lead_consent", "פרסומת"):
        assert must in text, must
    assert "אין נוסח מוכן להודעת וואטסאפ או מסרון שיווקית" in text
    words = len(re.sub(r"[|*#>`-]", " ", text).split())
    assert words <= 750, f"one page: {words} words"


# ---- criterion 7 and the counts the plan names ---------------------------------------------------------
def test_pitch_script_has_15_objections_with_answers():
    text = read("pitch-script.md")
    section = text[text.index("## חלק ג"):text.index("## אם שואלים משהו")]
    parts = re.split(r"^### (\d+)\. ", section, flags=re.M)[1:]
    numbers, bodies = parts[0::2], parts[1::2]
    assert numbers == [str(n) for n in range(1, 16)]
    for number, body in zip(numbers, bodies, strict=True):
        question, _, answer = body.partition("\n")
        assert question.strip().startswith('"') and len(answer.strip()) > 120, f"objection {number}"
    for required in ("ומה אם ה-AI טועה", "מי מגיע בלילה", "איפה הכסף"):
        assert required in section
    assert "חלק א: שיחת טלפון" in text and "חלק ב: פגישה של 15 דקות" in text


def test_pitch_deck_has_10_slides_with_notes():
    text = read("pitch-deck.md")
    slides = re.split(r"^## שקף (\d+):", text, flags=re.M)[1:]
    assert slides[0::2] == [str(n) for n in range(1, 11)]
    for number, body in zip(slides[0::2], slides[1::2], strict=True):
        assert "**על המסך**" in body and "**הערות למציג**" in body, f"slide {number}"


def test_faq_has_25_questions_for_committees_and_residents():
    text = read("faq.md")
    numbers = re.findall(r"^### (\d+)\. .+\?$", text, flags=re.M)
    assert numbers == [str(n) for n in range(1, 26)]
    assert "## שאלות של חברי ועד" in text and "## שאלות של דיירים" in text


def test_pricing_examples_and_sources():
    text = read("pricing.md")
    for row in ("| 12 |", "| 24 |", "| 40 |"):
        assert row in text
    for amount in ("**590 ₪**", "**936 ₪**", "**1,560 ₪**"):
        assert amount in text
    assert "## מה כלול במחיר" in text and "## מה לא כלול" in text and "## השוואה לשוק" in text
    for source in ("midrag.co.il/Content/Price/18485", "midrag.co.il/Content/Tip/18756", "pro.co.il"):
        assert source in text and source in PLAN_MARKET


def test_other_materials_have_their_parts():
    flyer = read("flyer.md")
    assert "פלאייר A5" in flyer and "מודעה ללוח המודעות" in flyer and "עוזר אוטומטי" in flyer
    kit = read("onboarding-kit.md")
    for part in ("איך בוחרים נציגות בעשר דקות", "כינוס האסיפה", "פתיחת חשבון בנק על שם הבניין", "מילוי קובץ האקסל"):
        assert part in kit, part
    demo = read("demo-script.md")
    assert "scripts/sim_chat.py" in demo and "/login" in demo and "5 דקות" in demo and "סביבת הדגמה" in demo


def test_excel_columns_in_the_kit_are_the_templates_columns():
    from app.core.importer import UNIT_COLUMNS

    kit = read("onboarding-kit.md")
    missing = [title for title in UNIT_COLUMNS if not all(part.strip() in kit for part in title.split(","))]
    assert not missing, missing


@pytest.mark.parametrize("name", sorted(ALL))
def test_automatic_assistant_is_disclosed_where_the_service_is_described(name):
    if name in ("landing/privacy.html", "landing/app.js", "pricing.md", "onboarding-kit.md", "outreach-rules.md",
                "pitch-deck.md", "pitch-script.md", "flyer.md", "faq.md", "demo-script.md", "landing/index.html"):
        text = ALL[name]
        if "וואטסאפ" in text and name not in ("landing/privacy.html", "landing/app.js"):
            assert "אוטומטי" in text, f"{name} describes the WhatsApp service without saying it is automatic"
