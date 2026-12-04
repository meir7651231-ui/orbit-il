"""Who may write to a building, and who is believed (package 10).

Every building has one inbound address, <token>@<INBOUND_EMAIL_DOMAIN>. The token is 20
random characters: it cannot be guessed, and it is the ONLY thing that ties a message to a
building. A sender is processed automatically only when BOTH hold:

  1. approved  - the address in the From header, or its exact domain, is on the building's
                 list (mail_senders), put there by the company owner or a committee member;
  2. verified  - the receiving service reports that the message really came from that
                 domain: DKIM passed, or SPF passed for an envelope sender of the same domain.

Anything else is quarantined with the reason in Hebrew and waits for a person. A From header
is trivially forged, which is why approval alone is not enough; and a verdict the provider
did not give counts as "not verified".
"""
from __future__ import annotations

import re
import secrets
from email.utils import parseaddr

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.config import get_settings
from app.core.models import MailAddress, MailSender

TOKEN_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"          # no look-alikes (0/o, 1/l/i)
TOKEN_LENGTH = 20                                            # about 99 bits
_ADDRESS = re.compile(r"^[a-z0-9._%+-]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+$")
_DOMAIN = re.compile(r"^@[a-z0-9-]+(\.[a-z0-9-]+)+$")


class TrustError(ValueError):
    """Shown to the person as it is (Hebrew)."""


def new_token() -> str:
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(TOKEN_LENGTH))


def address_of(db: Session, building_id: int, *, create: bool = False) -> MailAddress | None:
    row = db.scalar(select(MailAddress).where(MailAddress.building_id == building_id))
    if row is None and create:
        row = MailAddress(building_id=building_id, token=new_token(), active=True)
        db.add(row)
        db.flush()
        audit.record(db, action="mail_address_created", entity="mail_addresses", entity_id=row.id, building_id=building_id)
    return row


def rotate_address(db: Session, building_id: int) -> MailAddress:
    """A new token: the old address stops working at once (use when it leaked)."""
    row = address_of(db, building_id, create=True)
    row.token = new_token()
    db.flush()
    audit.record(db, action="mail_address_rotated", entity="mail_addresses", entity_id=row.id, building_id=building_id)
    return row


def full_address(row: MailAddress | None) -> str | None:
    domain = get_settings().INBOUND_EMAIL_DOMAIN.strip().lower()
    if row is None or not domain:
        return None
    return f"{row.token}@{domain}"


def building_for_recipient(db: Session, recipient: str) -> int | None:
    """The building of an envelope recipient; None for anything that is not exactly one of
    our addresses (wrong domain, unknown or switched-off token)."""
    _, address = parseaddr(recipient or "")
    local, _, domain = address.strip().lower().partition("@")
    wanted = get_settings().INBOUND_EMAIL_DOMAIN.strip().lower()
    if not local or not wanted or domain != wanted:
        return None
    row = db.scalar(select(MailAddress).where(MailAddress.token == local, MailAddress.active.is_(True)))
    return row.building_id if row else None


def clean_address(header: str) -> tuple[str, str]:
    """('display name', 'address in lower case') of a From header; address '' when it is not
    one plain ASCII address (several addresses, non-ASCII look-alike domains, garbage)."""
    name, address = parseaddr(header or "")
    address = address.strip().lower()
    if "," in (header or "").replace(name or "", "") or not _ADDRESS.match(address):
        return (name or "").strip()[:300], ""
    return (name or "").strip()[:300], address


def domain_of(address: str) -> str:
    return address.rpartition("@")[2].lower()


def normalize_pattern(text: str) -> str:
    """'Bills@Example.co.il' -> 'bills@example.co.il'; 'example.co.il' / '@example.co.il' -> '@example.co.il'."""
    value = (text or "").strip().lower()
    if "@" not in value:
        value = "@" + value
    if not (_ADDRESS.match(value) or _DOMAIN.match(value)):
        raise TrustError("יש להקליד כתובת דוא\"ל מלאה (למשל bills@example.co.il) או שם מתחם (למשל example.co.il).")
    return value


FREE_MAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com", "walla.co.il", "walla.com", "hotmail.com", "outlook.com",
                               "yahoo.com", "live.com", "icloud.com", "012.net.il", "bezeqint.net", "netvision.net.il",
                               "nana10.co.il", "zahav.net.il", "protonmail.com", "proton.me"})


def approve_sender(db: Session, building_id: int, pattern: str, *, by_person_id: int | None, label: str = "",
                   utility: str | None = None, vendor_id: int | None = None) -> MailSender:
    from app.intake import UTILITIES

    pattern = normalize_pattern(pattern)
    if pattern.startswith("@") and pattern[1:] in FREE_MAIL_DOMAINS:
        raise TrustError("אי אפשר לאשר מתחם של שירות דוא\"ל כללי (כמו Gmail): כל אחד יכול לפתוח בו כתובת. "
                         "יש לאשר כתובת מלאה.")
    if utility and utility not in UTILITIES:
        raise TrustError("סוג הספק אינו מוכר.")
    row = db.scalar(select(MailSender).where(MailSender.building_id == building_id, MailSender.pattern == pattern))
    if row is None:
        row = MailSender(building_id=building_id, pattern=pattern)
        db.add(row)
    row.label, row.utility, row.vendor_id = (label or "").strip()[:200] or None, utility or None, vendor_id
    row.approved_by_person_id, row.active = by_person_id, True
    db.flush()
    audit.record(db, action="mail_sender_approved", entity="mail_senders", entity_id=row.id, building_id=building_id,
                 after={"pattern": pattern, "utility": utility, "vendor_id": vendor_id})
    return row


def remove_sender(db: Session, sender: MailSender) -> None:
    sender.active = False
    db.flush()
    audit.record(db, action="mail_sender_removed", entity="mail_senders", entity_id=sender.id,
                 building_id=sender.building_id, after={"pattern": sender.pattern})


def senders(db: Session, building_id: int) -> list[MailSender]:
    return list(db.scalars(select(MailSender).where(MailSender.building_id == building_id, MailSender.active.is_(True))
                           .order_by(MailSender.pattern)))


def match_sender(db: Session, building_id: int, address: str) -> MailSender | None:
    """The approved entry for this address: the full address first, then its exact domain."""
    if not address:
        return None
    rows = {row.pattern: row for row in senders(db, building_id)}
    return rows.get(address) or rows.get("@" + domain_of(address))


def is_verified(address: str, envelope_sender: str, spf: str | None, dkim: str | None) -> bool:
    if (dkim or "").lower() == "pass":
        return True
    _, envelope = clean_address(envelope_sender)
    return (spf or "").lower() == "pass" and bool(envelope) and domain_of(envelope) == domain_of(address)


def judge(db: Session, building_id: int, from_header: str, envelope_sender: str, spf: str | None,
          dkim: str | None) -> tuple[MailSender | None, str | None]:
    """(approved sender, None) when the message may be processed automatically; otherwise
    (None, the reason in Hebrew)."""
    _, address = clean_address(from_header)
    if not address:
        return None, "כתובת השולח אינה כתובת דוא\"ל רגילה אחת (ייתכן ניסיון התחזות)."
    sender = match_sender(db, building_id, address)
    if sender is None:
        return None, f"השולח {address} אינו ברשימת השולחים המאושרים של הבניין."
    if not is_verified(address, envelope_sender, spf, dkim):
        return None, (f"ההודעה נושאת את הכתובת {address}, שמאושרת לבניין, אבל לא ניתן לאמת שהיא באמת נשלחה "
                      "מהמתחם הזה (בדיקות SPF ו-DKIM לא עברו או לא התקבלו). ייתכן זיוף של כתובת השולח.")
    return sender, None
