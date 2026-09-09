"""Variant wildcard matching tests."""

from apps.enrollment.variant_matching import (
    enrollment_matches_consumption,
    variant_specificity,
)


def test_null_enrollment_matches_any_consumption() -> None:
    assert enrollment_matches_consumption(None, "car") is True
    assert enrollment_matches_consumption(None, None) is True


def test_consumption_without_variant_only_uses_null_pool() -> None:
    assert enrollment_matches_consumption("car", None) is False
    assert enrollment_matches_consumption(None, None) is True


def test_exact_and_prefix_wildcard() -> None:
    assert enrollment_matches_consumption("car", "car") is True
    assert enrollment_matches_consumption("car/*", "car") is True
    assert enrollment_matches_consumption("car/*", "car/star") is True
    assert enrollment_matches_consumption("car/*", "home") is False


def test_fnmatch_star_pattern() -> None:
    assert enrollment_matches_consumption("car*", "car") is True
    assert enrollment_matches_consumption("car*", "cargo") is True


def test_specificity_order() -> None:
    assert variant_specificity("car") < variant_specificity("car/*")
    assert variant_specificity("car/*") < variant_specificity(None)
