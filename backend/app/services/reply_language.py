"""Keep a customer reply in the customer's language.

Canned lines exist in English, Malay, and Chinese. A line chosen in the
wrong language is swapped for the same key. A wrong-language line with no
match is dropped.
"""

import re
from typing import Dict, Iterable, List, Optional, Tuple

_CJK = re.compile(r"[\u4e00-\u9fff]")
_MS_MARK = re.compile(
    r"\b(?:anda|bajet|hartanah|kawasan|gambar|sewa|boleh|saya|terima|kasih|"
    r"jenis|lokasi|pemilik|agensi|nama|pejabat|dibuka|pukul|isnin|jumaat)\b",
    re.IGNORECASE,
)

_CATALOG: Optional[List[Tuple[str, Dict[str, str]]]] = None


def _add(rows: List[Tuple[str, Dict[str, str]]], triple: Dict[str, str]) -> None:
    cleaned = {
        lang: str(triple.get(lang) or "").strip()
        for lang in ("en", "ms", "zh")
        if str(triple.get(lang) or "").strip()
    }
    if len(cleaned) >= 2:
        rows.append((cleaned.get("en") or next(iter(cleaned.values())), cleaned))


def _walk_yaml(node, rows: List[Tuple[str, Dict[str, str]]]) -> None:
    if not isinstance(node, dict):
        return
    if all(isinstance(node.get(lang), str) for lang in ("en", "ms", "zh")):
        _add(rows, node)
        return
    for child in node.values():
        _walk_yaml(child, rows)


def _python_triples() -> Iterable[Dict[str, str]]:
    from app.services.agent_logic import _ONGOING_FALLBACK, _PHOTO_ALREADY_WITH_TEAM
    from app.services.photo_quality import PHOTO_ACK_HANDOVER, PHOTO_ACK_PLAIN, TEXT_TURN_NEUTRAL
    from app.services.qualification_questions import _steps_for

    yield dict(_PHOTO_ALREADY_WITH_TEAM)
    yield dict(_ONGOING_FALLBACK)
    yield dict(PHOTO_ACK_HANDOVER)
    yield dict(PHOTO_ACK_PLAIN)
    yield dict(TEXT_TURN_NEUTRAL)
    yield {
        "en": "What is your budget?",
        "ms": "Berapakah bajet anda?",
        "zh": "您的预算是多少？",
    }
    yield {
        "en": "What type of property are you looking for?",
        "ms": "Jenis hartanah apa yang anda cari?",
        "zh": "您想找哪一类房产？",
    }
    yield {
        "en": "Which area are you looking in?",
        "ms": "Kawasan mana yang anda minati?",
        "zh": "您想看哪个地区？",
    }
    for role in ("buyer", "seller", "landlord", "tenant", "agent"):
        for step in _steps_for(role, {}):
            yield {lang: step.get(lang) or "" for lang in ("en", "ms", "zh")}


def canned_catalog() -> List[Tuple[str, Dict[str, str]]]:
    global _CATALOG
    if _CATALOG is None:
        rows: List[Tuple[str, Dict[str, str]]] = []
        try:
            from app.services.canned_lines import load_canned_lines

            _walk_yaml(load_canned_lines(), rows)
        except Exception:
            pass
        for triple in _python_triples():
            _add(rows, triple)
        rows.sort(key=lambda item: max(len(text) for text in item[1].values()), reverse=True)
        _CATALOG = rows
    return _CATALOG


def reply_language(text: str) -> str:
    raw = str(text or "")
    if _CJK.search(raw):
        return "zh"
    try:
        from app.services.system_prompts import detect_customer_language

        detected = detect_customer_language(raw)
    except Exception:
        detected = "en"
    if detected == "ms" or _MS_MARK.search(raw):
        return "ms"
    return "en"


def swap_canned_language(text: str, language: str) -> str:
    """Replace known canned lines with the same key in ``language``."""
    target = language if language in {"en", "ms", "zh"} else "en"
    reply = str(text or "")
    if not reply.strip():
        return reply
    for _key, triple in canned_catalog():
        wanted = triple.get(target)
        if not wanted:
            continue
        for lang, source in triple.items():
            if lang == target or not source or source not in reply:
                continue
            reply = reply.replace(source, wanted)
    return reply


def enforce_reply_language(
    text: str,
    language: str,
    *,
    asked_english: bool = False,
    signed_only: bool = False,
) -> str:
    """Swap or drop a reply that is not in the customer's language."""
    reply = str(text or "").strip()
    if not reply or "mecard.my" in reply:
        return reply
    target = "en" if asked_english else (language if language in {"en", "ms", "zh"} else "en")
    if signed_only and target != "en":
        # The signed handover line stays English until the canned-line flag is on.
        return reply
    reply = swap_canned_language(reply, target)
    if reply_language(reply) == target:
        return reply
    kept = []
    for sentence in re.split(r"(?<=[?？.。!！])\s+", reply):
        piece = sentence.strip()
        if not piece:
            continue
        swapped = swap_canned_language(piece, target)
        if reply_language(swapped) == target:
            kept.append(swapped)
    return " ".join(kept).strip()
