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

# ----------------------------------------------------------------------------
# The look of every PDF the system produces
# ----------------------------------------------------------------------------
# One stylesheet for all documents. Print rules: A4, legible in black and white (colour is never
# the only carrier of meaning; the one blue is the lit windows of the mark and the bars of the small
# charts, which are always labelled in words and figures). Type: Heebo, as one static font per weight
# that holds the Hebrew and the Latin subset together (scripts/build_doc_fonts.py; with two fonts
# the text of a PDF cannot be copied or searched in reading order), and DejaVu Sans for any sign
# Heebo lacks. Every family name contains "DocHebrew": only bundled fonts may end up in a PDF.
DOC_INK = "#1d1d1f"
DOC_ACCENT = "#0071e3"

# The brand mark: a building front with lit windows. The same drawing as 07-sales/landing/mark.svg.
MARK_PATH = ("M12.5 3h7A5.5 5.5 0 0 1 25 8.5V27a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2V8.5A5.5 5.5 0 0 1 12.5 3z"
             "M18 7.5h2.5a1 1 0 0 1 1 1V11a1 1 0 0 1-1 1H18a1 1 0 0 1-1-1V8.5a1 1 0 0 1 1-1z"
             "M11.5 14H14a1 1 0 0 1 1 1v2.5a1 1 0 0 1-1 1h-2.5a1 1 0 0 1-1-1V15a1 1 0 0 1 1-1z"
             "M18 20.5h2.5a1 1 0 0 1 1 1V24a1 1 0 0 1-1 1H18a1 1 0 0 1-1-1v-2.5a1 1 0 0 1 1-1z")
MARK_LIT = ((10.5, 7.5), (17, 14), (10.5, 20.5))


def mark_svg(size_pt: float = 20, *, ink: str = DOC_INK, accent: str = DOC_ACCENT) -> str:
    """The mark as inline SVG for a PDF (fixed colours; a web page styles its own copy)."""
    lit = "".join(f'<rect x="{x}" y="{y}" width="4.5" height="4.5" rx="1" fill="{accent}"/>' for x, y in MARK_LIT)
    return (f'<svg class="doc-mark" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" width="{size_pt}pt" '
            f'height="{size_pt}pt"><path fill="{ink}" fill-rule="evenodd" d="{MARK_PATH}"/>{lit}</svg>')


PDF_CSS = """
@font-face { font-family: 'DocHebrew'; src: url('FONT_DOC_REGULAR'); font-weight: 400; }
@font-face { font-family: 'DocHebrew'; src: url('FONT_DOC_MEDIUM'); font-weight: 500; }
@font-face { font-family: 'DocHebrew'; src: url('FONT_DOC_BOLD'); font-weight: 700; }
@font-face { font-family: 'DocHebrewFallback'; src: url('FONT_REGULAR'); font-weight: normal; }
@font-face { font-family: 'DocHebrewFallback'; src: url('FONT_BOLD'); font-weight: bold; }
@page { size: A4; margin: 1.8cm 2.1cm 2.3cm 2.1cm;
        @bottom-right { content: "FOOTER_TEXT"; direction: rtl; font-family: 'DocHebrew', 'DocHebrewFallback';
                        font-size: 7.5pt; color: #6e6e73; vertical-align: top; padding-top: 14pt; }
        @bottom-left { content: "עמוד " counter(page) " מתוך " counter(pages); direction: rtl;
                       font-family: 'DocHebrew', 'DocHebrewFallback';
                       font-size: 7.5pt; color: #6e6e73; vertical-align: top; padding-top: 14pt; } }
html { direction: rtl; }
body { font-family: 'DocHebrew', 'DocHebrewFallback', sans-serif; font-size: 10pt; line-height: 1.55;
       color: #1d1d1f; text-align: right; font-variant-numeric: tabular-nums; }

/* masthead (first page) */
.doc-mast { display: flex; align-items: center; justify-content: space-between; padding-bottom: 9pt;
            border-bottom: 0.75pt solid #1d1d1f; margin: 0 0 18pt; }
.doc-brand { display: flex; align-items: center; font-size: 13pt; font-weight: 700; letter-spacing: -0.01em; }
.doc-brand .doc-mark { margin-left: 6pt; }
.doc-kicker { font-size: 8pt; color: #6e6e73; font-weight: 500; }

/* type */
h1 { font-size: 21pt; line-height: 1.2; font-weight: 700; letter-spacing: -0.02em; margin: 0 0 6pt; }
h2 { font-size: 12.5pt; line-height: 1.3; font-weight: 700; letter-spacing: -0.01em; margin: 16pt 0 5pt; break-after: avoid; }
h3 { font-size: 10.5pt; line-height: 1.35; font-weight: 700; margin: 14pt 0 4pt; break-after: avoid; }
h1 + p { color: #48484d; }
p { margin: 0 0 7pt; orphans: 2; widows: 2; }
strong, b { font-weight: 700; }
ul, ol { margin: 0 0 7pt; padding-right: 16pt; padding-left: 0; }
li { margin-bottom: 2.5pt; }
li > p { margin-bottom: 3pt; }
blockquote { margin: 9pt 0; padding: 7pt 11pt; background: #f5f5f7; border-right: 2pt solid #1d1d1f; border-radius: 3pt; color: #2c2c2e; }
blockquote p:last-child { margin-bottom: 0; }
code { font-family: 'DocHebrew', 'DocHebrewFallback', monospace; font-size: 9.5pt; }
hr { border: 0; border-top: 0.5pt solid #c7c7cc; margin: 14pt 0; }
a { color: #1d1d1f; text-decoration: underline; word-break: break-all; }

/* tables: rules, not boxes */
table { border-collapse: collapse; width: 100%; margin: 4pt 0 8pt; font-size: 9pt; line-height: 1.45; }
th, td { border: 0; border-bottom: 0.4pt solid #c7c7cc; padding: 3.4pt 6pt; text-align: right; vertical-align: top; }
th:first-child, td:first-child { padding-right: 0; }
th:last-child, td:last-child { padding-left: 0; }
thead th, tr:first-child > th { font-size: 8pt; font-weight: 700; color: #48484d; border-bottom: 0.9pt solid #1d1d1f; vertical-align: bottom; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
th.num, td.num { text-align: left; white-space: nowrap; }
tr.total > td { font-weight: 700; border-top: 0.9pt solid #1d1d1f; border-bottom: 0; }

/* the key figures of a document, as a row of tiles */
.doc-figures { display: flex; margin: 14pt -4pt 6pt; }
.doc-figure { flex: 1 1 0; margin: 0 4pt; padding: 9pt 10pt 8pt; background: #f5f5f7; border-radius: 7pt; break-inside: avoid; }
.doc-figure-label { font-size: 7.5pt; font-weight: 500; color: #48484d; line-height: 1.3; }
.doc-figure-value { font-size: 15pt; font-weight: 700; letter-spacing: -0.02em; line-height: 1.25; margin-top: 2pt; white-space: nowrap; }
.doc-figure-value small { font-size: 8.5pt; font-weight: 500; letter-spacing: 0; }
.doc-figure-note { font-size: 7.5pt; color: #48484d; line-height: 1.3; margin-top: 1pt; }

/* small charts: bars are inline SVG, every bar is labelled in words and figures */
.doc-chart { margin: 8pt 0 4pt; break-inside: avoid; }
.doc-chart table { margin: 0; font-size: 8.5pt; }
.doc-chart td { border: 0; padding: 2.5pt 0; vertical-align: middle; }
.doc-chart td.doc-chart-label { width: 22%; color: #48484d; }
.doc-chart td.doc-chart-bar { padding: 2.5pt 8pt; }
.doc-chart td.doc-chart-value { width: 20%; text-align: left; white-space: nowrap; font-weight: 700; }
.doc-chart svg { display: block; width: 100%; height: 9pt; }
.doc-columns { margin: 8pt 0 10pt; break-inside: avoid; }
.doc-columns-plot { display: block; width: 100%; height: 70pt; }
.doc-columns table { margin: 2pt 0 0; table-layout: fixed; font-size: 7.5pt; }
.doc-columns td { border: 0; padding: 0; text-align: center; color: #48484d; }
.doc-legend { font-size: 8pt; color: #48484d; margin-bottom: 4pt; }
.doc-swatch { margin-left: 12pt; }
.doc-swatch svg { display: inline-block; width: 6.5pt; height: 6.5pt; margin-left: 3pt; }
.doc-keep { white-space: nowrap; }
.doc-note { font-size: 8.5pt; color: #48484d; }
.doc-tag { display: inline-block; font-size: 8pt; font-weight: 700; border: 0.75pt solid #1d1d1f; border-radius: 3pt; padding: 1.5pt 6pt; }

/* a receipt */
.doc-receipt-head { display: flex; justify-content: space-between; align-items: flex-end; margin-bottom: 4pt; }
.doc-receipt-head h1 { margin: 0; }
.doc-parties { display: flex; margin: 12pt -4pt 4pt; }
.doc-party { flex: 1 1 0; margin: 0 4pt; }
.doc-party p { margin: 0; }
.doc-label { font-size: 7.5pt; font-weight: 500; color: #6e6e73; }
.doc-amount { margin: 10pt 0; padding: 10pt 12pt; background: #f5f5f7; border-radius: 7pt; font-size: 13pt; }
.doc-amount p { margin: 0; }
"""


def _css_string(text: str) -> str:
    """Plain text as the inside of a CSS double-quoted string."""
    return re.sub(r'[\\"\n\r\f]', lambda m: f"\\{ord(m.group(0)):x} ", text)


def markdown_to_html(text: str) -> str:
    # The templates indent nested list items by 2-3 spaces; Python-Markdown needs 4.
    text = re.sub(r"(?m)^ {2,3}(?=(?:[-*]|\d+\.) )", "    ", text)
    return md_lib.markdown(text, extensions=["tables", "sane_lists", "nl2br"], output_format="html")


_TABLE_RE = re.compile(r"<table>(.*?)</table>", re.S)
_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)
_CELL_RE = re.compile(r"<(t[hd])((?:\s[^>]*)?)>(.*?)</t[hd]>", re.S)
_NUMERIC_HEADER = re.compile(r"₪|%")
_PLAIN_NUMBER = re.compile(r"^\s*(?:<strong>)?-?[\d,]+(?:\.\d+)?%?(?:</strong>)?\s*$")
_TOTAL_ROW = re.compile(r"^\s*(?:<strong>)?\s*(?:סך |סה\"כ)")


def polish_tables(html: str) -> str:
    """Presentation only: columns whose heading names an amount (₪, %, area) are set as figures
    (aligned to one edge, never wrapped), and a row that starts with "סך" is set as the total.
    The cells' text is not touched."""
    def table(match: re.Match) -> str:
        rows = _ROW_RE.findall(match.group(1))
        if not rows:
            return match.group(0)
        header = _CELL_RE.findall(rows[0])
        numeric = {i for i, (tag, _attrs, inner) in enumerate(header) if tag == "th" and _NUMERIC_HEADER.search(inner)}

        def row(row_match: re.Match) -> str:
            cells = _CELL_RE.findall(row_match.group(1))
            total = bool(cells) and cells[0][0] == "td" and bool(_TOTAL_ROW.search(cells[0][2]))
            if len(cells) != len(header) or any("colspan" in attrs for _t, attrs, _i in cells):
                return f'<tr class="total">{row_match.group(1)}</tr>' if total else row_match.group(0)
            out = []
            for index, (tag, attrs, inner) in enumerate(cells):
                if index in numeric and "class=" not in attrs:
                    attrs += ' class="num"'
                    if _PLAIN_NUMBER.match(inner):      # a bare figure reads left to right: "-350.00", not "350.00-"
                        attrs += ' dir="ltr"'
                out.append(f"<{tag}{attrs}>{inner}</{tag}>")
            return ('<tr class="total">' if total else "<tr>") + "".join(out) + "</tr>"

        return "<table>" + _ROW_RE.sub(row, match.group(1)) + "</table>"

    return _TABLE_RE.sub(table, html)


def masthead_html(kicker: str = "") -> str:
    """The head of a document the company itself issues: the mark, the brand name, and what the
    document is. `kicker` is plain text."""
    brand = escape(get_settings().BRAND_NAME)
    return (f'<div class="doc-mast"><div class="doc-brand">{mark_svg(19)}<span>{brand}</span></div>'
            f'<div class="doc-kicker">{escape(kicker)}</div></div>')


def figure_amount(amount_text: str) -> str:
    """A formatted amount as a key figure: the number large (read left to right, so a minus sign
    stays in front), the shekel sign small."""
    return f'<span dir="ltr">{escape(amount_text)}</span> <small>₪</small>'


def figures_html(figures: list[tuple[str, str, str]]) -> str:
    """A row of key figures: [(label, value, note)]. Label and note are plain text; the value is
    ready HTML (a figure with its unit)."""
    tiles = "".join(
        f'<div class="doc-figure"><div class="doc-figure-label">{escape(label)}</div>'
        f'<div class="doc-figure-value">{value}</div>'
        + (f'<div class="doc-figure-note">{escape(note)}</div>' if note else "") + "</div>"
        for label, value, note in figures)
    return f'<div class="doc-figures">{tiles}</div>'


CHART_SECOND = "#aeaeb2"       # the second series: clearly lighter than the blue, also on a grey printer


def bars_html(rows: list[tuple[str, int, str]], *, scale: int | None = None, track: bool = False) -> str:
    """A small horizontal bar chart: [(label, quantity, printed value)]. The bars are inline SVG
    and grow from the right; every bar carries its label and its printed value, so the chart reads
    the same in black and white. `scale` is the quantity of a full-width bar (default: the largest);
    `track` draws the full width behind the bar (a share of a whole)."""
    full = max([scale or 0, *[max(quantity, 0) for _l, quantity, _v in rows], 1])
    out = []
    for index, (label, quantity, value) in enumerate(rows):
        width = round(max(quantity, 0) * 1000 / full)
        fill = DOC_ACCENT if index == 0 else CHART_SECOND
        back = '<rect x="0" y="0" width="1000" height="24" rx="4" fill="#e8e8ed"/>' if track else ""
        bar = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 24" preserveAspectRatio="none">{back}'
               f'<rect x="{1000 - width}" y="0" width="{width}" height="24" rx="4" fill="{fill}"/></svg>')
        out.append(f'<tr><td class="doc-chart-label">{escape(label)}</td><td class="doc-chart-bar">{bar}</td>'
                   f'<td class="doc-chart-value">{escape(value)}</td></tr>')
    return f'<div class="doc-chart"><table>{"".join(out)}</table></div>'


def columns_html(groups: list[tuple[str, int, int]], first: str, second: str) -> str:
    """A small column chart of two series over time: [(label, first quantity, second quantity)],
    read right to left. The columns are inline SVG; the labels and the legend are text. It is an
    illustration of a table printed next to it, so it carries no figures of its own."""
    if not groups:
        return ""
    top = max([1, *[max(a, b, 0) for _l, a, b in groups]])
    slot = 1000 / len(groups)
    width = min(slot * 0.26, 46)
    columns = ['<rect x="0" y="199" width="1000" height="1" fill="#8e8e93"/>']
    for index, (_label, a, b) in enumerate(groups):
        centre = 1000 - slot * (index + 0.5)
        for offset, quantity, fill in ((2, a, DOC_ACCENT), (-width - 2, b, CHART_SECOND)):
            height = round(max(quantity, 0) * 190 / top, 1)
            columns.append(f'<rect x="{centre + offset:.1f}" y="{199 - height:.1f}" width="{width:.1f}" height="{height}" '
                           f'rx="3" fill="{fill}"/>')
    labels = "".join(f"<td>{escape(label)}</td>" for label, _a, _b in groups)
    legend = (f'<span class="doc-swatch"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" '
              f'rx="2" fill="{DOC_ACCENT}"/></svg>{escape(first)}</span>'
              f'<span class="doc-swatch"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" '
              f'rx="2" fill="{CHART_SECOND}"/></svg>{escape(second)}</span>')
    return (f'<div class="doc-columns"><div class="doc-legend">{legend}</div>'
            f'<svg class="doc-columns-plot" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 200" preserveAspectRatio="none">'
            f'{"".join(columns)}</svg><table><tr>{labels}</tr></table></div>')


def html_document(body_html: str, title: str = "", *, masthead: bool = True) -> str:
    """The full HTML of a PDF. With `masthead` the first page opens with the company's masthead
    (unless the body brings its own); a document issued in the name of a building's committee
    (a letter, a protocol) is rendered without it. Every page carries a quiet footer."""
    brand = get_settings().BRAND_NAME
    running = title if re.search(r"[א-ת]", title) else ""        # never a file or template name
    footer = " · ".join(part for part in ((brand if masthead else ""), running) if part)
    css = (PDF_CSS.replace("FONT_DOC_REGULAR", (FONT_DIR / "HeeboDoc-Regular.ttf").as_uri())
           .replace("FONT_DOC_MEDIUM", (FONT_DIR / "HeeboDoc-Medium.ttf").as_uri())
           .replace("FONT_DOC_BOLD", (FONT_DIR / "HeeboDoc-Bold.ttf").as_uri())
           .replace("FONT_REGULAR", (FONT_DIR / "DejaVuSans.ttf").as_uri())
           .replace("FONT_BOLD", (FONT_DIR / "DejaVuSans-Bold.ttf").as_uri())
           .replace("FOOTER_TEXT", _css_string(footer)))
    head = masthead_html(title) if masthead and 'class="doc-mast"' not in body_html else ""
    return (f'<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
            f"<title>{escape(title)}</title><style>{css}</style></head><body>{head}{polish_tables(body_html)}</body></html>")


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


def html_to_pdf(body_html: str, title: str = "", *, masthead: bool = True) -> bytes:
    """Render an HTML fragment as an RTL Hebrew A4 PDF with the embedded fonts."""
    from weasyprint import HTML

    return HTML(string=html_document(body_html, title, masthead=masthead), url_fetcher=_local_only_fetcher()).write_pdf(
        presentational_hints=True)      # honours <ol start="..."> so clause numbers match the template


def markdown_to_pdf(text: str, title: str = "", *, masthead: bool = False) -> bytes:
    """A legal template as a PDF. These are documents of the building's committee (letters to a
    unit, assembly papers) or a contract between two parties, so by default they do not open with
    the company's masthead."""
    return html_to_pdf(markdown_to_html(text), title, masthead=masthead)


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
