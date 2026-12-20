"""Validate the independent readers' textual and numeric inputs."""

import re


def unicode_string(value: object, label: str) -> str:
    if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
        raise ValueError(f"{label} must be a string of Unicode scalar values")
    return value


def bounded_decimal(digits: str) -> int:
    """Count every digit before conversion, including leading zeroes (spec 14.2)."""
    if len(digits) > 1_000:
        raise ValueError("decimal input exceeds 1000 digits")
    return int(digits)
