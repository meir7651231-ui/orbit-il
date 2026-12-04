"""An unknown phone number (plan 4.3 step 2).

A number the committee did not register is asked three fixed questions (name, address
and unit, owner or tenant) and is then recorded as "waiting for committee verification".
Until a committee member approves, the sender gets general information only: no tool is
available to them, the model is never called for them, and no reply contains anything
about a building, not even whether the address they gave exists in the system
(acceptance criterion 6). Emergencies are still handled (router), with the national
emergency numbers only.

State lives in conversations.state_json["onboarding"]:
  stage: name -> address -> unit -> role -> pending -> approved | rejected
  name, address_text, unit_number, role, building_id (the building the address matched,
  never shown to the sender), at

Verification: when the address matched a building, its committee approvers get a
WhatsApp message and answer "אשר דייר <n>" / "דחה דייר <n>" (committee_commands), where
<n> is the conversation id. With no match the request goes to the owner's handoff queue.
approve() creates the unit_persons link; nothing else gives a person access.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import conversation as conv_mod
from app.agent import handoff, texts
from app.agent.emergency_detect import PreparedText
from app.billing import common
from app.core import audit, messaging
from app.core.models import Building, BuildingStatus, Conversation, Person, Unit, UnitPerson, UnitRole
from app.core.timeutil import local_today, utcnow

VERIFY_TEMPLATE = "committee_verify_resident"
_UNIT_RE = re.compile(r"(?:דירה|דירת|apartment|apt\.?|кв\.?|квартира)\s*(?:מספר|מס'|#)?\s*(\d{1,4})", re.IGNORECASE)
_TENANT = ("שוכר", "שוכרת", "שוכרים", "בשכירות", "שכירות", "tenant", "renting", "арендатор", "снимаю")
_OWNER = ("בעל", "בעלת", "בעלים", "בעלי", "הבעלים", "שלי", "owner", "владелец", "собственник")


def _match_building(db: Session, address_text: str) -> Building | None:
    """The single building whose address words all appear in the text, else None."""
    prepared = PreparedText(address_text)
    numbers = set(re.findall(r"\d+", address_text or ""))
    found = []
    for building in db.scalars(select(Building).where(Building.status.in_(
            [BuildingStatus.ACTIVE, BuildingStatus.ONBOARDING, BuildingStatus.OFFBOARDING]))):
        street_words = re.sub(r"\d+", " ", building.address or "").strip()
        house_numbers = set(re.findall(r"\d+", building.address or ""))
        if street_words and prepared.find(street_words) >= 0 and house_numbers <= numbers:
            found.append(building)
    return found[0] if len(found) == 1 else None


def _parse_role(text: str) -> str | None:
    prepared = PreparedText(text)
    if prepared.any(_TENANT):
        return UnitRole.TENANT.value
    if prepared.any(_OWNER):
        return UnitRole.OWNER.value
    return None


def _finish(db: Session, conversation: Conversation, sender: conv_mod.Sender, state: dict) -> str:
    person = sender.person
    if person is None:
        person = Person(full_name=(state.get("name") or "לא ידוע")[:200], phone_e164=sender.phone, verified=False)
        db.add(person)
        db.flush()
        sender.person = person
    conversation.person_id = person.id
    state.update({"stage": "pending", "at": utcnow().isoformat(), "person_id": person.id})
    conv_mod.set_state(conversation, onboarding=state)
    audit.record(db, action="resident_verification_requested", entity="conversations", entity_id=conversation.id,
                 building_id=state.get("building_id"), actor_name="agent",
                 after={"phone": sender.phone, "name": state.get("name"), "unit_number": state.get("unit_number"),
                        "role": state.get("role"), "address_text": (state.get("address_text") or "")[:200]})
    building_id = state.get("building_id")
    approvers = common.committee_people(db, building_id, approvers=True) if building_id else []
    if approvers:
        text = texts.verify_request_to_committee(conversation.id, state.get("name") or "לא ידוע", sender.phone,
                                                 state.get("unit_number"), state.get("role"))
        for approver in approvers:
            if approver.phone_e164:
                messaging.send_template(db, approver.phone_e164, VERIFY_TEMPLATE,
                                        {"request_id": conversation.id, "name": state.get("name") or "",
                                         "phone": sender.phone, "unit_number": state.get("unit_number") or "",
                                         "role": texts.ONBOARDING_ROLE_HE.get(state.get("role") or "", ""), "text": text},
                                        building_id=building_id)
    else:
        handoff.request(db, conversation, sender, reason="unverified_sender",
                        summary=f"{state.get('name')}; {state.get('address_text')}; דירה {state.get('unit_number')}")
    return texts.ONBOARDING_PENDING


def handle(db: Session, conversation: Conversation, sender: conv_mod.Sender, text: str) -> str:
    """The reply to a message from a number that is not registered. Never calls the model."""
    text = (text or "").strip()
    state = dict(conv_mod.get_state(conversation).get("onboarding") or {})
    stage = state.get("stage")
    if stage is None:
        conv_mod.set_state(conversation, onboarding={"stage": "name", "at": utcnow().isoformat()})
        conv_mod.log_decision(db, conversation, "route_unknown_sender", {"phone": sender.phone})
        return texts.onboarding_welcome()
    if stage == "name":
        if not text:
            return texts.onboarding_welcome()
        state.update({"stage": "address", "name": text[:100]})
        conv_mod.set_state(conversation, onboarding=state)
        return texts.ONBOARDING_ASK_ADDRESS
    if stage == "address":
        unit = _UNIT_RE.search(text)
        building = _match_building(db, text)
        state.update({"address_text": text[:300], "building_id": building.id if building else None})
        if unit:
            state.update({"stage": "role", "unit_number": unit.group(1)})
            conv_mod.set_state(conversation, onboarding=state)
            return texts.ONBOARDING_ASK_ROLE
        state["stage"] = "unit"
        conv_mod.set_state(conversation, onboarding=state)
        return texts.ONBOARDING_ASK_UNIT
    if stage == "unit":
        number = re.search(r"\d{1,4}", text)
        state.update({"stage": "role", "unit_number": number.group(0) if number else None})
        conv_mod.set_state(conversation, onboarding=state)
        return texts.ONBOARDING_ASK_ROLE
    if stage == "role":
        state["role"] = _parse_role(text)
        return _finish(db, conversation, sender, state)
    if stage == "rejected":
        return texts.ONBOARDING_REJECTED
    return texts.ONBOARDING_STILL_PENDING


# ----------------------------------------------------------------------------
# Committee decision (called by committee_commands)
# ----------------------------------------------------------------------------
def decide(db: Session, approver: conv_mod.Sender, request_id: int, approve: bool) -> str:
    conversation = db.get(Conversation, request_id)
    state = dict((conversation.state_json or {}).get("onboarding") or {}) if conversation is not None else {}
    if not state or state.get("stage") != "pending":
        return texts.COMMAND_NOT_FOUND
    building_id = state.get("building_id")
    if building_id is None or building_id not in approver.approver_building_ids:
        return texts.COMMAND_NOT_FOUND          # do not reveal requests of other buildings
    person = db.get(Person, state.get("person_id")) if state.get("person_id") else None
    if person is None or not conversation.phone_e164:
        return texts.COMMAND_NOT_FOUND
    actor = f"person:{approver.person_id}"
    if not approve:
        state["stage"] = "rejected"
        conv_mod.set_state(conversation, onboarding=state)
        audit.record(db, action="resident_verification_rejected", entity="conversations", entity_id=conversation.id,
                     building_id=building_id, actor_name=actor, after={"person_id": person.id})
        messaging.send_text(db, conversation.phone_e164, texts.ONBOARDING_REJECTED, building_id=building_id, essential=True)
        return f"נרשם. הבקשה של {person.full_name} נדחתה, והמספר לא יקבל מידע על הבניין."
    unit = db.scalar(select(Unit).where(Unit.building_id == building_id, Unit.number == str(state.get("unit_number"))))
    if unit is None:
        return (f"לא מצאתי בבניין דירה מספר {state.get('unit_number')}, ולכן לא רשמתי את {person.full_name}. "
                "אפשר לעדכן את רשימת הדיירים בלוח הבקרה, או לדחות את הבקשה.")
    role = UnitRole(state["role"]) if state.get("role") in ("owner", "tenant") else UnitRole.TENANT
    db.add(UnitPerson(unit_id=unit.id, person_id=person.id, role=role, is_payer=False, from_date=local_today()))
    person.verified = True
    person.whatsapp_opt_in_at = person.whatsapp_opt_in_at or utcnow()
    conversation.building_id = building_id
    state["stage"] = "approved"
    conv_mod.set_state(conversation, onboarding=state)
    audit.record(db, action="resident_verification_approved", entity="conversations", entity_id=conversation.id,
                 building_id=building_id, actor_name=actor,
                 after={"person_id": person.id, "unit_id": unit.id, "role": role.value})
    messaging.send_text(db, conversation.phone_e164, texts.ONBOARDING_APPROVED, building_id=building_id, essential=True)
    return (f"אושר. {person.full_name} נרשם/ה לדירה {unit.number} ({texts.ONBOARDING_ROLE_HE[role.value]}), "
            "בלי סימון כמשלם/ת. שינויים אפשר לעשות בלוח הבקרה.")
