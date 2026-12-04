"""Israeli phone numbers: normalisation to E.164 and local display."""
from __future__ import annotations

import re

_MOBILE = re.compile(r"^5\d{8}$")            # 05X-XXXXXXX
_LANDLINE = re.compile(r"^[23489]\d{7}$")    # 0X-XXXXXXX
_VOIP = re.compile(r"^7\d{8}$")              # 07X-XXXXXXX


class InvalidPhone(ValueError):
    pass


def normalize_phone(raw: object, mobile_only: bool = False) -> str:
    """'050-123 4567' / '0501234567' / '+972501234567' / 501234567.0 -> '+972501234567'.
    Raises InvalidPhone for anything that is not a valid Israeli number."""
    if raw is None:
        raise InvalidPhone("empty")
    text = str(raw).strip()
    if re.fullmatch(r"\d+\.0", text):        # Excel turned the number into a float
        text = text[:-2]
    digits = re.sub(r"[\s\-().]", "", text)
    if digits.startswith("+"):
        digits = digits[1:]
        if not digits.startswith("972"):
            raise InvalidPhone("not an Israeli number")
    if not digits.isdigit():
        raise InvalidPhone("not a number")
    if digits.startswith("972"):
        national = digits[3:].lstrip("0")
    elif digits.startswith("0"):
        national = digits[1:]
    elif len(digits) == 9 and digits[0] in "57":   # Excel dropped the leading zero
        national = digits
    else:
        raise InvalidPhone("unknown format")
    if _MOBILE.match(national):
        return "+972" + national
    if not mobile_only and (_LANDLINE.match(national) or _VOIP.match(national)):
        return "+972" + national
    raise InvalidPhone("wrong length or prefix")


def is_valid_phone(raw: object, mobile_only: bool = False) -> bool:
    try:
        normalize_phone(raw, mobile_only)
        return True
    except InvalidPhone:
        return False


def format_phone_local(e164: str | None) -> str:
    """'+972501234567' -> '050-1234567' (fields.json format `phone`)."""
    if not e164:
        return ""
    if not e164.startswith("+972"):
        return e164
    national = "0" + e164[4:]
    cut = 3 if len(national) == 10 else 2
    return f"{national[:cut]}-{national[cut:]}"
