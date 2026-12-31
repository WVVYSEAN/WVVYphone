"""Shared phone-presence rule. Presence is not carrier or ownership verification."""
import re


def has_phone(value):
    return isinstance(value, str) and bool(re.search(r"[0-9]", value.strip()))
