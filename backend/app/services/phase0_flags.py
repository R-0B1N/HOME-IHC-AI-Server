"""Code defaults for Phase 0 conversation-quality behaviour.

Each flag is an environment variable. An empty or missing value uses the
default below, so staging can run the new behaviour without a compose or
.env change. Set a flag to 0 / false / no / off to roll that behaviour back.
"""

import os


def _on(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def human_takeover_pause_enabled() -> bool:
    """Pause auto-replies after a human agent sends in the conversation."""
    return _on("HUMAN_TAKEOVER_PAUSE_ENABLED", True)


def human_pause_minutes() -> int:
    raw = os.getenv("HUMAN_PAUSE_MINUTES", "120")
    try:
        minutes = int(str(raw).strip())
    except (TypeError, ValueError):
        minutes = 120
    return minutes if minutes > 0 else 120


def history_human_label_enabled() -> bool:
    """Label staff outgoing messages as Agent (human) in the LLM history."""
    return _on("HISTORY_HUMAN_LABEL_ENABLED", True)


def photo_ack_guard_enabled() -> bool:
    """Photo acknowledgement only on a real image turn, and no team promise without a handover."""
    return _on("PHOTO_ACK_GUARD_ENABLED", True)


def listing_match_strict_enabled() -> bool:
    """Accept a photo listing match only when the title or address is actually in the turn."""
    return _on("LISTING_MATCH_STRICT_ENABLED", True)


def staff_reply_swap_guard_enabled() -> bool:
    """Do not replace a whole reply when a listing matched, and clear images when a reply is swapped."""
    return _on("STAFF_REPLY_SWAP_GUARD_ENABLED", True)


def business_card_skip_sign_enabled() -> bool:
    """A business card does not arm the property-sign flow."""
    return _on("BUSINESS_CARD_SKIP_SIGN_ENABLED", True)


def photo_request_word_boundary_enabled() -> bool:
    """A photo request matches whole words, not a substring."""
    return _on("PHOTO_REQUEST_WORD_BOUNDARY_ENABLED", True)


def note_strip_tolerant_enabled() -> bool:
    """Vision-note stripping keeps working when the OCR text contains ]."""
    return _on("NOTE_STRIP_TOLERANT_ENABLED", True)


def unavailable_placeholder_enabled() -> bool:
    """Treat 'Message content unavailable' and deleted placeholders as non-content."""
    return _on("UNAVAILABLE_PLACEHOLDER_ENABLED", True)


def seller_phrase_enabled() -> bool:
    """Help-to-sell phrases and 'selling price' count as seller evidence."""
    return _on("SELLER_PHRASE_ENABLED", True)


def style_contract_enabled() -> bool:
    """Short replies: 2–3 sentences, one question, no repeated greeting or filler closer."""
    return _on("STYLE_CONTRACT_ENABLED", True)


def signed_handover_wording_enabled() -> bool:
    """Handover lines use the signed-doc sentence about the assigned agent."""
    return _on("SIGNED_HANDOVER_WORDING_ENABLED", True)


def vision_read_budget_enabled() -> bool:
    """Read more customer photos in the vision call. Does not change the vLLM server config."""
    return _on("VISION_READ_BUDGET_ENABLED", True)


def seller_early_handover_enabled() -> bool:
    """
    When on, a seller hands over with property type plus location or price.

    Default off. The signed Seller doc does not state an exact moment, and the
    current rule (type + location + asking price) stays until Nick turns this on.
    """
    return _on("SELLER_EARLY_HANDOVER_ENABLED", False)
