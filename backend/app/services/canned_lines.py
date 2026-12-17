"""Load fixed lines from backend/app/templates/i18n/canned_lines.yaml.

MULTILANG_CANNED_ENABLED defaults off. Callers keep their current Python
wording until the flag is on. Chinese in the file is Simplified.
"""

from pathlib import Path
from typing import Any, Dict, Optional

_CACHE: Optional[dict] = None
_PATH = Path(__file__).resolve().parents[1] / "templates" / "i18n" / "canned_lines.yaml"


def canned_lines_path() -> Path:
    return _PATH


def load_canned_lines() -> dict:
    global _CACHE
    if _CACHE is None:
        import yaml

        with _PATH.open(encoding="utf-8") as handle:
            _CACHE = yaml.safe_load(handle) or {}
    return _CACHE


def lookup(key: str, language: str) -> str:
    node: Any = load_canned_lines()
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(key)
        node = node[part]
    if not isinstance(node, dict):
        raise KeyError(key)
    lang = language if language in node else "en"
    value = node.get(lang) or node.get("en")
    if not isinstance(value, str) or not value.strip():
        raise KeyError(f"{key}.{lang}")
    return value


def line(key: str, language: str, fallback: Optional[str] = None) -> Optional[str]:
    """YAML text when the flag is on. Otherwise the caller's current wording."""
    from app.services.phase0_flags import multilang_canned_enabled

    if not multilang_canned_enabled():
        return fallback
    return lookup(key, language or "en")


def missing_translations(tree: Optional[Dict[str, Any]] = None, prefix: str = "") -> list:
    """Keys whose leaf is missing en, ms, or zh."""
    tree = load_canned_lines() if tree is None else tree
    missing = []
    for key, value in (tree or {}).items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and any(lang in value for lang in ("en", "ms", "zh")) and all(
            isinstance(value.get(lang), str) for lang in ("en", "ms", "zh") if lang in value
        ) and not any(isinstance(child, dict) for child in value.values()):
            for lang in ("en", "ms", "zh"):
                if not isinstance(value.get(lang), str) or not value.get(lang).strip():
                    missing.append(f"{path}.{lang}")
            continue
        if isinstance(value, dict):
            missing.extend(missing_translations(value, path))
        else:
            missing.append(path)
    return missing
