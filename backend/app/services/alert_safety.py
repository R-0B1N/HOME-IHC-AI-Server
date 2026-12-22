"""Admin and handover WhatsApp alert recipients.

The seed numbers stay the current production defaults when ADMIN_ALERT_RECIPIENTS
is unset, so production behaviour does not change.

ADMIN_ALERTS_DRY_RUN and ADMIN_ALERT_RECIPIENTS_OVERRIDE are ignored unless
ENVIRONMENT is exactly staging. On staging, dry-run defaults to on: the send
is logged with a masked number and no message content.
"""

import logging
import os
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Current production seed. Irene first, then the admin fallback number.
DEFAULT_ALERT_NUMBERS = ("+601165144931", "+14709202239")


def environment_is_staging() -> bool:
    return os.getenv("ENVIRONMENT", "").strip().lower() == "staging"


def _parse_numbers(raw: str) -> List[str]:
    numbers = []
    for part in str(raw or "").replace(";", ",").split(","):
        number = part.strip()
        if number:
            numbers.append(number)
    return numbers


def configured_seed_numbers(fallback_numbers: Optional[List[str]] = None) -> List[str]:
    """
    Hard-coded recipients, or ADMIN_ALERT_RECIPIENTS when that env is set.

    When the env is unset, the primary number stays Irene's line and the
    remaining numbers are the caller's fallback list. The service default
    fallback is the current admin number.
    """
    raw = os.getenv("ADMIN_ALERT_RECIPIENTS", "")
    parsed = _parse_numbers(raw)
    if parsed:
        return parsed
    primary = DEFAULT_ALERT_NUMBERS[0]
    if fallback_numbers is None:
        extras = list(DEFAULT_ALERT_NUMBERS[1:])
    else:
        extras = []
        for item in fallback_numbers:
            number = str(item or "").strip()
            if number and number != primary and number not in extras:
                extras.append(number)
    return [primary, *extras]


def primary_alert_phone() -> str:
    return configured_seed_numbers()[0]


def seed_alert_recipients(fallback_numbers: Optional[List[str]] = None) -> List[Dict[str, str]]:
    numbers = configured_seed_numbers(fallback_numbers)
    recipients = []
    for index, phone in enumerate(numbers):
        if index == 0:
            name = "Irene Leong (Main Number)" if phone == DEFAULT_ALERT_NUMBERS[0] else "Primary alert"
        else:
            name = f"Admin ({phone})"
        recipients.append({"phone": phone, "name": name})
    return recipients


def staging_override_numbers() -> Optional[List[str]]:
    """Comma-separated replacement list. Ignored outside staging."""
    if not environment_is_staging():
        return None
    raw = os.getenv("ADMIN_ALERT_RECIPIENTS_OVERRIDE", "")
    if not str(raw).strip():
        return None
    parsed = _parse_numbers(raw)
    return parsed or None


def alerts_dry_run() -> bool:
    """Log-only alerts. Defaults on for staging and is ignored everywhere else."""
    if not environment_is_staging():
        return False
    raw = os.getenv("ADMIN_ALERTS_DRY_RUN")
    if raw is None or str(raw).strip() == "":
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def mask_recipient(phone: str) -> str:
    digits = "".join(character for character in str(phone or "") if character.isdigit())
    if len(digits) < 4:
        return "***"
    return f"***{digits[-4:]}"


def apply_recipient_policy(recipients: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """On staging, ADMIN_ALERT_RECIPIENTS_OVERRIDE replaces every recipient."""
    override = staging_override_numbers()
    if override is None:
        return list(recipients or [])
    return [{"phone": phone, "name": "staging-override"} for phone in override]


def handover_fallback_recipient() -> Optional[str]:
    """
    Number used when no specialist matches area and tags.

    Unset means the current admin-alert list. This does not name a person in code.
    """
    raw = os.getenv("HANDOVER_FALLBACK_RECIPIENT", "").strip()
    return raw or None


def phones_to_alert(original_phones: List[str]) -> List[str]:
    """
    Destinations for one handover fan-out.

    On staging, ADMIN_ALERT_RECIPIENTS_OVERRIDE replaces the whole list, so a
    matched specialist and the admin copies are not texted.
    """
    override = staging_override_numbers()
    if override is not None:
        return list(override)
    seen = []
    for phone in original_phones or []:
        number = str(phone or "").strip()
        if number and number not in seen:
            seen.append(number)
    return seen


def send_admin_alert(send_func: Callable[..., Any], **kwargs) -> Any:
    """
    Send one handover/admin template, or log it when staging dry-run is on.

    When a staging override is set, a number that is not on that list is not
    sent. The log line has the masked recipient only. Template body and
    parameters are not logged.
    """
    phone = str(kwargs.get("to_phone") or "")
    override = staging_override_numbers()
    if override is not None and phone not in override:
        logger.info("admin_alert_skipped_not_override recipient=%s", mask_recipient(phone))
        return {"skipped": "not_override_recipient"}
    _record_simulated_alert(phone)
    if alerts_dry_run():
        logger.info("admin_alert_dry_run recipient=%s", mask_recipient(phone))
        return {"dry_run": True, "messages": [{"id": "dry-run"}]}
    return send_func(**kwargs)


def _record_simulated_alert(phone: str) -> None:
    """Capture the post-policy recipient for the staging simulator. No-op otherwise."""
    from app.services.outbound_capture import record

    digits = "".join(character for character in str(phone or "") if character.isdigit())
    last4 = digits[-4:] if len(digits) >= 4 else digits or "----"
    record("admin_alert", recipient=f"…•{last4}")
