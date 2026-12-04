"""Legal templates: fill the {{merge fields}} of 01-legal/*.md according to
01-legal/fields.json and produce PDFs (WeasyPrint, RTL, embedded Hebrew font).

Typical use (package 3, a formal arrears notice):

    doc = documents.render_pdf(db, "debt-letters", building_id=1, section="notice",
                               unit_id=7, debt_case_id=3, extra={"payment_link": url})
    doc.pdf          # bytes
    doc.missing      # merge fields that had no value (empty list when strict=True)
    text = documents.render_whatsapp(db, "debt-letters", building_id=1, section="reminder1",
                                     unit_id=7, charge_id=55, extra={"payment_link": url})

Conventions of the templates (docs/wp1-handoff.md):
- {{field}} is filled by the system; [square brackets] are filled by hand once by the
  owner or the lawyer and are left untouched here.
- fenced code blocks are WhatsApp message bodies; text after a "(PDF):" marker line is
  the PDF body of that section.
- block quotes that start with one of INSTRUCTION_MARKERS are instructions to the
  system or the committee and are never part of a produced document.
The "draft for lawyer review" marks in the templates are kept on purpose until a lawyer
approves the texts.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any

import markdown as md_lib
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import files
from app.core.config import get_settings
from app.core.models import (
    Agreement,
    AgreementType,
    AssemblyResolution,
    Building,
    Charge,
    ChargeStatus,
    ChargeType,
    CommitteeMember,
    CommitteeRole,
    DebtAction,
    DebtCase,
    DebtStage,
    PaymentAllocation,
    Person,
    Unit,
    UnitPerson,
    UnitRole,
    Vendor,
)
from app.core.phones import format_phone_local
from app.core.timeutil import format_date, format_datetime, format_period, local_today, to_local

FIELD_RE = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
PDF_MARKER_RE = re.compile(r"^\*\*נוסח (?:המסמך|המכתב) \(PDF\):\*\*\s*$", re.M)
INSTRUCTION_MARKERS = ("הערה למערכת", "כללים מחייבים", "תנאי למשלוח", "הנחיות לנציגות", "מוסכמות הנוסח")
BLANK = "________"

# Section shortcuts for templates that hold several texts.
SECTION_ALIASES: dict[str, dict[str, str]] = {
    "debt-letters": {"reminder1": "1.", "reminder2": "2.", "notice": "3.", "warning_letter": "4."},
    "privacy-notice": {"short": "א.", "full": "ב."},
    "assembly-kit": {"invitation": "א.", "agenda": "ב.", "resolutions": "ג.", "proxy": "ד.", "protocol": "ה."},
}

COMMITTEE_ROLE_HE = {"chair": "יו\"ר", "treasurer": "גזבר", "member": "חבר"}
CHARGE_TYPE_HE = {"monthly": "תשלום חודשי", "special": "תשלום מיוחד", "opening_balance": "יתרת פתיחה", "interest": "ריבית והוצאות"}


class MissingFieldsError(ValueError):
    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("merge fields without a value: " + ", ".join(missing))


class TemplateError(ValueError):
    pass


# ----------------------------------------------------------------------------
# fields.json and templates
# ----------------------------------------------------------------------------
@lru_cache
def _load_fields_cached(path: str, mtime: float) -> dict[str, dict]:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    return {f["name"]: f for f in spec["fields"]}


def load_fields() -> dict[str, dict]:
    """{field name: definition} from 01-legal/fields.json."""
    path = get_settings().legal_path / "fields.json"
    return _load_fields_cached(str(path), path.stat().st_mtime)


def template_names() -> list[str]:
    return sorted(p.stem for p in get_settings().legal_path.glob("*.md"))


def load_template(name: str) -> str:
    stem = name[:-3] if name.endswith(".md") else name
    path = get_settings().legal_path / f"{stem}.md"
    if not re.fullmatch(r"[a-z0-9-]+", stem) or not path.is_file():
        raise TemplateError(f"unknown template: {name}")
    return path.read_text(encoding="utf-8")


def fields_in(text: str) -> list[str]:
    seen: list[str] = []
    for name in FIELD_RE.findall(text):
        if name not in seen:
            seen.append(name)
    return seen


def split_sections(text: str) -> list[tuple[str, str]]:
    """Split a template on level-2 headings: [(heading, body), ...]. Text before the
    first heading is returned under the heading ''. Headings inside code fences are ignored."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    in_fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.startswith("## "):
            sections.append((line[3:].strip(), []))
        else:
            sections[-1][1].append(line)
    return [(title, "\n".join(body).strip("\n")) for title, body in sections]


def get_section(template: str, section: str | None) -> str:
    """Return the text of one section. `section` is an alias from SECTION_ALIASES, or
    the beginning (or any part) of the level-2 heading. None returns the whole template."""
    text = load_template(template)
    if section is None:
        return text
    stem = template[:-3] if template.endswith(".md") else template
    wanted = SECTION_ALIASES.get(stem, {}).get(section, section)
    parts = split_sections(text)
    for title, body in parts:
        if title.startswith(wanted):
            return body
    for title, body in parts:
        if title and wanted in title:
            return body
    raise TemplateError(f"section {section!r} not found in {template}")


def strip_instructions(text: str) -> str:
    """Remove block quotes that are instructions (INSTRUCTION_MARKERS)."""
    out: list[str] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(">") and any(marker in line for marker in INSTRUCTION_MARKERS):
            while i < len(lines) and lines[i].startswith(">"):
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def whatsapp_bodies(text: str) -> list[str]:
    """The WhatsApp message bodies (fenced code blocks) of a template or section."""
    return [m.strip("\n") for m in FENCE_RE.findall(text)]


def pdf_body(text: str) -> str:
    """The part of a template or section that becomes a PDF: the text after the
    '(PDF):' marker if there is one, otherwise everything except WhatsApp bodies and
    instructions. Horizontal rules at the edges are dropped."""
    marker = PDF_MARKER_RE.search(text)
    if marker:
        text = text[marker.end():]
    else:
        text = FENCE_RE.sub("", text)
    text = strip_instructions(text).strip()
    text = re.sub(r"\n-{3,}\s*$", "", text).strip()
    return text


# ----------------------------------------------------------------------------
# Value formatting (formats of fields.json)
# ----------------------------------------------------------------------------
def format_ils(agorot: int | None) -> str:
    """Agorot -> shekels: thousands separator, decimals only when not whole. No ₪ sign."""
    if agorot is None:
        return ""
    sign = "-" if agorot < 0 else ""
    shekels, rest = divmod(abs(int(agorot)), 100)
    return f"{sign}{shekels:,}" + (f".{rest:02d}" if rest else "")


def format_value(value: Any, spec: dict) -> str | None:
    """Format a raw value by the field's `format`. None/'' -> default_he or None (missing)."""
    fmt = spec.get("format", "text")
    if value is None or value == "":
        return spec.get("default_he")
    if fmt == "ils":
        return format_ils(value)
    if fmt == "date":
        return format_date(value)
    if fmt == "datetime":
        return format_datetime(value)
    if fmt == "period":
        return format_period(str(value))
    if fmt == "pct":
        return f"{float(value):.2f}"
    if fmt == "enum_he":
        key = str(value).lower() if isinstance(value, bool) else str(getattr(value, "value", value))
        return spec.get("values_he", {}).get(key, key)
    if fmt == "phone":
        return format_phone_local(str(value))
    if fmt == "list":
        return ", ".join(str(v) for v in value) if isinstance(value, list | tuple) else str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# ----------------------------------------------------------------------------
# Context: where every field's value comes from
# ----------------------------------------------------------------------------
@dataclass
class Subjects:
    """The rows a document is about. Only building is mandatory."""
    db: Session
    building: Building
    unit: Unit | None = None
    charge: Charge | None = None
    debt_case: DebtCase | None = None
    debt_action: DebtAction | None = None
    vendor: Vendor | None = None
    assembly: AssemblyResolution | None = None
    recipient: str = "payer"          # "payer" or "owner" (the copy sent to the unit owner)
    today: date = field(default_factory=local_today)

    def row_for(self, table: str, flt: str | None = None) -> Any:
        if table == "buildings":
            return self.building
        if table == "units":
            return self.unit
        if table == "charges":
            return self.charge
        if table == "debt_cases":
            return self.debt_case
        if table == "debt_actions":
            return self.debt_action
        if table == "vendors":
            return self.vendor
        if table == "assembly_resolutions":
            return self.assembly
        if table == "agreements":
            return self.agreement(_filter_type(flt))
        return None

    def agreement(self, type_: str | None) -> Agreement | None:
        if type_ is None:
            return None
        stmt = select(Agreement).where(Agreement.type == type_)
        if type_ == AgreementType.MANAGEMENT.value:
            stmt = stmt.where(Agreement.building_id == self.building.id)
        else:   # version records may be company-wide (building_id empty) or per building
            stmt = stmt.where((Agreement.building_id == self.building.id) | (Agreement.building_id.is_(None)))
        return self.db.scalars(stmt.order_by(Agreement.id.desc())).first()

    # -- people ----------------------------------------------------------------
    def committee(self) -> list[tuple[CommitteeMember, Person]]:
        rows = self.db.execute(
            select(CommitteeMember, Person).join(Person, Person.id == CommitteeMember.person_id)
            .where(CommitteeMember.building_id == self.building.id).order_by(CommitteeMember.id)).all()
        order = {CommitteeRole.CHAIR: 0, CommitteeRole.TREASURER: 1, CommitteeRole.MEMBER: 2}
        return sorted(((m, p) for m, p in rows), key=lambda mp: (order.get(mp[0].role, 9), mp[0].id))

    def chair(self) -> Person | None:
        members = self.committee()
        for member, person in members:
            if member.role == CommitteeRole.CHAIR:
                return person
        for member, person in members:
            if member.can_approve:
                return person
        return None

    def unit_people(self, unit_id: int, *, role: UnitRole | None = None, payer: bool = False) -> list[Person]:
        stmt = (select(Person).join(UnitPerson, UnitPerson.person_id == Person.id)
                .where(UnitPerson.unit_id == unit_id,
                       (UnitPerson.to_date.is_(None)) | (UnitPerson.to_date >= self.today))
                .order_by(UnitPerson.id))
        if role is not None:
            stmt = stmt.where(UnitPerson.role == role)
        if payer:
            stmt = stmt.where(UnitPerson.is_payer.is_(True))
        return list(self.db.scalars(stmt))


def _filter_type(flt: str | None) -> str | None:
    match = re.search(r"type='([a-z_]+)'", flt or "")
    return match.group(1) if match else None


def _owner_name(s: Subjects) -> str | None:
    if s.unit is None:
        return None
    names = [p.full_name for p in s.unit_people(s.unit.id, role=UnitRole.OWNER)]
    return " ו".join(names) if names else None


def _recipient_name(s: Subjects) -> str | None:
    if s.unit is None:
        return None
    if s.recipient == "owner":
        return _owner_name(s)
    payers = s.unit_people(s.unit.id, payer=True)
    return payers[0].full_name if payers else _owner_name(s)


def _monthly_management_fee(s: Subjects) -> int:
    b = s.building
    return max((b.units_count or 0) * (b.fee_per_unit_agorot or 0), b.min_fee_agorot or 0)


def _signer_name(s: Subjects) -> str | None:
    agreement = s.agreement(AgreementType.MANAGEMENT.value)
    if agreement is None or agreement.signed_by_person_id is None:
        return None
    person = s.db.get(Person, agreement.signed_by_person_id)
    return person.full_name if person else None


def _pay_by_date(s: Subjects) -> date:
    base: datetime | None = None
    if s.debt_action is not None and s.debt_action.stage == DebtStage.WARNING_LETTER:
        base = s.debt_action.at
    elif s.debt_case is not None:
        base = s.db.scalar(select(func.max(DebtAction.at)).where(
            DebtAction.debt_case_id == s.debt_case.id, DebtAction.stage == DebtStage.WARNING_LETTER))
    start = to_local(base).date() if base else s.today
    return start + timedelta(days=14)


def md_table(header: list[str], rows: list[list[str]]) -> str:
    def cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")
    lines = ["| " + " | ".join(cell(h) for h in header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def _debt_table(s: Subjects) -> str | None:
    """One row per open/partial charge of the unit. Interest rows appear only when the
    building has a recorded basis for interest (late_interest_basis)."""
    if s.unit is None:
        return None
    charges = s.db.scalars(
        select(Charge).where(Charge.unit_id == s.unit.id, Charge.building_id == s.building.id,
                             Charge.status.in_([ChargeStatus.OPEN, ChargeStatus.PARTIAL]))
        .order_by(Charge.period, Charge.id)).all()
    rows, total = [], 0
    for charge in charges:
        if charge.type == ChargeType.INTEREST and not (s.building.late_interest_basis or "").strip():
            continue
        paid = s.db.scalar(select(func.coalesce(func.sum(PaymentAllocation.amount_agorot), 0))
                           .where(PaymentAllocation.charge_id == charge.id)) or 0
        balance = charge.amount_agorot - paid
        total += balance
        period = format_period(charge.period) if re.fullmatch(r"\d{4}-\d{2}", charge.period or "") else (charge.period or "")
        rows.append([period, CHARGE_TYPE_HE.get(str(charge.type.value), str(charge.type.value)),
                     format_ils(charge.amount_agorot), format_ils(paid), format_ils(balance)])
    if not rows:
        return None
    rows.append(["**סך הכול**", "", "", "", f"**{format_ils(total)}**"])
    return md_table(["חודש", "סוג החיוב", "סכום החיוב (₪)", "שולם על החשבון (₪)", "יתרה לתשלום (₪)"], rows)


VOTE_HE = {"for": "בעד", "against": "נגד", "abstain": "נמנע", None: "לא הצביע"}
PRESENCE_HE = {"self": "נכח/ה", "proxy": "ייפוי כוח", "absent": "לא נכח/ה", None: "לא נכח/ה"}


def _assembly_votes_table(s: Subjects) -> str | None:
    """votes_for_units_json format (defined by package 2):
    [{"unit_id": 12, "present": "self" | "proxy" | "absent", "vote": "for" | "against" | "abstain" | null}, ...]
    Units that are not listed are shown as absent."""
    if s.assembly is None:
        return None
    votes = {int(v["unit_id"]): v for v in (s.assembly.votes_for_units_json or []) if isinstance(v, dict) and "unit_id" in v}
    units = s.db.scalars(select(Unit).where(Unit.building_id == s.building.id).order_by(Unit.id)).all()
    total_area = sum(float(u.area_sqm or 0) for u in units)
    rows = []
    for unit in units:
        vote = votes.get(unit.id, {})
        share = (float(unit.area_sqm or 0) / total_area * 100) if total_area else 0
        owners = " ו".join(p.full_name for p in s.unit_people(unit.id, role=UnitRole.OWNER))
        rows.append([unit.number, f"{float(unit.area_sqm or 0):g}", f"{share:.2f}%", owners,
                     PRESENCE_HE.get(vote.get("present"), "לא נכח/ה"), VOTE_HE.get(vote.get("vote"), "לא הצביע")])
    return md_table(["דירה", "שטח (מ\"ר)", "חלק ברכוש המשותף", "בעלים", "נוכחות", "הצבעה"], rows)


DERIVED: dict[str, Callable[[Subjects], Any]] = {
    "monthly_management_fee": _monthly_management_fee,
    "committee_members_list": lambda s: [f"{p.full_name} ({COMMITTEE_ROLE_HE.get(m.role.value, m.role.value)})"
                                         for m, p in s.committee()] or None,
    "committee_chair_name": lambda s: (s.chair().full_name if s.chair() else None),
    "committee_chair_phone": lambda s: (s.chair().phone_e164 if s.chair() else None),
    "bank_signatories_list": lambda s: [p.full_name for m, p in s.committee() if m.is_bank_signatory] or None,
    "signer_name": _signer_name,
    "assembly_votes_table": _assembly_votes_table,
    "owner_name": _owner_name,
    "recipient_name": _recipient_name,
    "debt_table": _debt_table,
    "pay_by_date": _pay_by_date,
}
# db fields whose empty value falls back to the production date
TODAY_FALLBACK = {"agreement_signed_at", "letter_date"}


def build_context(db: Session, building_id: int, *, unit_id: int | None = None, charge_id: int | None = None,
                  debt_case_id: int | None = None, debt_action_id: int | None = None,
                  vendor_id: int | None = None, assembly_resolution_id: int | None = None,
                  recipient: str = "payer", extra: dict[str, Any] | None = None,
                  only: list[str] | None = None) -> dict[str, str]:
    """Resolve merge fields to display strings. Fields with no value are left out.

    `extra` gives values directly (already formatted strings win as they are), e.g.
    {"payment_link": "https://..."}; it is how runtime fields are supplied.
    Rows that belong to another building are rejected (building isolation)."""
    building = db.get(Building, building_id)
    if building is None:
        raise LookupError(f"building {building_id} not found")
    s = Subjects(db=db, building=building, recipient=recipient)

    def owned(model, pk, label):
        if pk is None:
            return None
        row = db.get(model, pk)
        if row is None or getattr(row, "building_id", building_id) != building_id:
            raise LookupError(f"{label} {pk} not found in building {building_id}")
        return row

    s.unit = owned(Unit, unit_id, "unit")
    s.charge = owned(Charge, charge_id, "charge")
    s.debt_case = owned(DebtCase, debt_case_id, "debt case")
    s.assembly = owned(AssemblyResolution, assembly_resolution_id, "assembly resolution")
    s.vendor = db.get(Vendor, vendor_id) if vendor_id is not None else None
    if debt_action_id is not None:
        s.debt_action = db.get(DebtAction, debt_action_id)
        if s.debt_action is None:
            raise LookupError(f"debt action {debt_action_id} not found")
        case = db.get(DebtCase, s.debt_action.debt_case_id)
        if case is None or case.building_id != building_id:
            raise LookupError(f"debt action {debt_action_id} not found in building {building_id}")
        s.debt_case = s.debt_case or case
    for row in (s.charge, s.debt_case):
        if row is not None and s.unit is None:
            s.unit = db.get(Unit, row.unit_id)
    if s.assembly is None:
        s.assembly = db.scalars(select(AssemblyResolution).where(AssemblyResolution.building_id == building_id)
                                .order_by(AssemblyResolution.id.desc())).first()

    settings = get_settings()
    context: dict[str, str] = {}
    extra = extra or {}
    for name, spec in load_fields().items():
        if only is not None and name not in only:
            continue
        if name in extra:
            raw = extra[name]
            value = raw if isinstance(raw, str) else format_value(raw, spec)
        else:
            kind = spec.get("kind")
            if kind == "config":
                raw = getattr(settings, spec["config_key"], None)
            elif kind == "runtime":
                raw = s.today if name == "today_date" else None
            elif kind == "derived":
                fn = DERIVED.get(name)
                raw = fn(s) if fn else None
            else:
                row = s.row_for(spec["table"], spec.get("filter"))
                raw = getattr(row, spec["field"], None) if row is not None else None
                if raw is None and name in TODAY_FALLBACK:
                    raw = s.today
            value = format_value(raw, spec)
        if value is not None and value != "":
            context[name] = value
    return context


# ----------------------------------------------------------------------------
# Filling and PDF
# ----------------------------------------------------------------------------
_MD_SPECIAL = re.compile(r"([\\`*_\[\]])")


def _escape_for_markdown(value: str) -> str:
    return _MD_SPECIAL.sub(r"\\\1", escape(value, quote=False))


def fill(text: str, context: dict[str, str], *, strict: bool = True, for_markdown: bool = False) -> tuple[str, list[str]]:
    """Replace {{fields}}. Returns (text, missing field names). With strict=True a
    missing field raises MissingFieldsError; otherwise it becomes a blank line to fill
    by hand. for_markdown=True escapes Markdown/HTML characters in plain values (table
    fields are inserted as they are)."""
    specs = load_fields()
    missing: list[str] = []

    def replace(match: re.Match) -> str:
        name = match.group(1)
        if name not in context:
            if name not in missing:
                missing.append(name)
            return BLANK
        value = context[name]
        if for_markdown and specs.get(name, {}).get("format") != "table":
            return _escape_for_markdown(value)
        return value

    result = FIELD_RE.sub(replace, text)
    if missing and strict:
        raise MissingFieldsError(missing)
    return result, missing


FONT_DIR = Path(__file__).resolve().parents[1] / "static" / "fonts"

PDF_CSS = """
@font-face { font-family: 'DocHebrew'; src: url('FONT_REGULAR'); font-weight: normal; }
@font-face { font-family: 'DocHebrew'; src: url('FONT_BOLD'); font-weight: bold; }
@page { size: A4; margin: 2cm 2cm 2.2cm 2cm;
        @bottom-center { content: counter(page) " / " counter(pages); font-family: 'DocHebrew'; font-size: 8pt; color: #666; } }
html { direction: rtl; }
body { font-family: 'DocHebrew', sans-serif; font-size: 10.5pt; line-height: 1.55; color: #111; text-align: right; }
h1 { font-size: 16pt; margin: 0 0 10pt; }
h2 { font-size: 13pt; margin: 14pt 0 6pt; }
h3 { font-size: 11.5pt; margin: 12pt 0 5pt; }
p { margin: 0 0 7pt; }
ul, ol { margin: 0 0 7pt; padding-right: 18pt; padding-left: 0; }
table { border-collapse: collapse; width: 100%; margin: 8pt 0; font-size: 9.5pt; }
th, td { border: 0.5pt solid #777; padding: 3pt 5pt; text-align: right; vertical-align: top; }
th { background: #eee; }
blockquote { margin: 8pt 0; padding: 4pt 10pt; border-right: 2pt solid #999; color: #333; }
code { font-family: 'DocHebrew', monospace; font-size: 9.5pt; }
hr { border: 0; border-top: 0.5pt solid #999; margin: 12pt 0; }
a { color: #111; word-break: break-all; }
"""


def markdown_to_html(text: str) -> str:
    # The templates indent nested list items by 2-3 spaces; Python-Markdown needs 4.
    text = re.sub(r"(?m)^ {2,3}(?=(?:[-*]|\d+\.) )", "    ", text)
    return md_lib.markdown(text, extensions=["tables", "sane_lists", "nl2br"], output_format="html")


def html_document(body_html: str, title: str = "") -> str:
    css = (PDF_CSS.replace("FONT_REGULAR", (FONT_DIR / "DejaVuSans.ttf").as_uri())
           .replace("FONT_BOLD", (FONT_DIR / "DejaVuSans-Bold.ttf").as_uri()))
    return (f'<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
            f"<title>{escape(title)}</title><style>{css}</style></head><body>{body_html}</body></html>")


LOCAL_PROTOCOLS = ("file", "data")


def _local_only_fetcher():
    """PDF generation never touches the network: only local files (the fonts) and
    data: URLs can be loaded. Works with both WeasyPrint fetcher APIs."""
    try:
        from weasyprint.urls import URLFetcher  # WeasyPrint >= 66

        return URLFetcher(allowed_protocols=LOCAL_PROTOCOLS)
    except ImportError:                                 # older WeasyPrint: function fetcher
        from weasyprint import default_url_fetcher

        def fetch(url: str, *args, **kwargs):
            if not url.lower().startswith(tuple(f"{p}:" for p in LOCAL_PROTOCOLS)):
                raise ValueError(f"URI uses disallowed protocol: {url}")
            return default_url_fetcher(url, *args, **kwargs)

        return fetch


def html_to_pdf(body_html: str, title: str = "") -> bytes:
    """Render an HTML fragment as an RTL Hebrew A4 PDF with the embedded font."""
    from weasyprint import HTML

    return HTML(string=html_document(body_html, title), url_fetcher=_local_only_fetcher()).write_pdf(
        presentational_hints=True)      # honours <ol start="..."> so clause numbers match the template


def markdown_to_pdf(text: str, title: str = "") -> bytes:
    return html_to_pdf(markdown_to_html(text), title)


@dataclass
class RenderedDocument:
    template: str
    section: str | None
    markdown: str
    pdf: bytes
    missing: list[str]
    file_path: str | None = None       # storage key when save=True


def render_markdown(db: Session, template: str, building_id: int, *, section: str | None = None,
                    strict: bool = True, extra: dict[str, Any] | None = None, **subjects) -> tuple[str, list[str]]:
    """The filled PDF body of a template (or one section) as Markdown."""
    body = pdf_body(get_section(template, section))
    context = build_context(db, building_id, extra=extra, only=fields_in(body), **subjects)
    return fill(body, context, strict=strict, for_markdown=True)


def render_pdf(db: Session, template: str, building_id: int, *, section: str | None = None,
               strict: bool = True, save: bool = False, filename: str | None = None,
               extra: dict[str, Any] | None = None, **subjects) -> RenderedDocument:
    """Fill a legal template and produce a PDF.

    subjects: unit_id, charge_id, debt_case_id, debt_action_id, vendor_id,
    assembly_resolution_id, recipient ("payer"/"owner"). strict=False leaves a blank
    line for every field without a value and lists them in .missing.
    save=True stores the PDF under buildings/<id>/generated/ and sets .file_path."""
    text, missing = render_markdown(db, template, building_id, section=section, strict=strict, extra=extra, **subjects)
    title_match = re.search(r"^#{1,3}\s+(.+)$", text, re.M)
    pdf = markdown_to_pdf(text, title=title_match.group(1) if title_match else template)
    doc = RenderedDocument(template=template, section=section, markdown=text, pdf=pdf, missing=missing)
    if save:
        name = filename or f"{template}{'-' + section if section else ''}.pdf"
        doc.file_path = files.get_storage().save(files.building_key(building_id, "generated", name), pdf)
    return doc


def render_whatsapp(db: Session, template: str, building_id: int, *, section: str | None = None, index: int = 0,
                    strict: bool = True, extra: dict[str, Any] | None = None, **subjects) -> str:
    """The filled WhatsApp body number `index` of a template section (plain text)."""
    bodies = whatsapp_bodies(get_section(template, section))
    if index >= len(bodies):
        raise TemplateError(f"{template} / {section}: no WhatsApp body number {index}")
    context = build_context(db, building_id, extra=extra, only=fields_in(bodies[index]), **subjects)
    text, _ = fill(bodies[index], context, strict=strict)
    return text
