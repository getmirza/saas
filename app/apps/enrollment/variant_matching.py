"""Variant path matching for enrollment consumption (supports ``*`` / ``?`` wildcards)."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase


def enrollment_matches_consumption(
    enrollment_variant: str | None,
    consumption_variant: str | None,
) -> bool:
    """
    Return True when ``consumption_variant`` may draw from this enrollment.

    - ``enrollment.variant is None`` → universal pool (any consumption variant).
    - Exact string match.
    - Trailing ``/*`` → ``car/*`` matches ``car`` and ``car/...``.
    - Other ``*`` / ``?`` → ``fnmatch`` rules (case-sensitive).
    """
    if enrollment_variant is None or enrollment_variant == "":
        return True
    if consumption_variant is None or consumption_variant == "":
        # Unscoped consumption may only use the universal pool.
        return False

    if enrollment_variant == consumption_variant:
        return True

    if enrollment_variant.endswith("/*"):
        prefix = enrollment_variant[:-2]
        return consumption_variant == prefix or consumption_variant.startswith(f"{prefix}/")

    if "*" in enrollment_variant or "?" in enrollment_variant:
        return fnmatchcase(consumption_variant, enrollment_variant)

    return False


def variant_specificity(enrollment_variant: str | None) -> tuple[int, int]:
    """Sort key: lower = higher priority (exact, then wildcard, then null)."""
    if enrollment_variant is None or enrollment_variant == "":
        return (2, 0)
    if "*" not in enrollment_variant and "?" not in enrollment_variant:
        return (0, -len(enrollment_variant))
    return (1, -len(enrollment_variant))


def mongo_variant_hint(consumption_variant: str | None) -> dict[str, object]:
    """
    Broad Mongo pre-filter; apply :func:`enrollment_matches_consumption` in Python.

    Keeps queries index-friendly while allowing stored wildcard patterns.
    """
    if consumption_variant is None or consumption_variant == "":
        return {
            "$or": [
                {"variant": None},
                {"variant": ""},
                {"variant": {"$exists": False}},
            ]
        }

    return {
        "$or": [
            {"variant": None},
            {"variant": ""},
            {"variant": consumption_variant},
            {"variant": {"$regex": r"[\*\?]"}},
            {"variant": {"$regex": r"/\*$"}},
        ]
    }
