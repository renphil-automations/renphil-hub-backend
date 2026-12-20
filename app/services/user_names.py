"""A person's First Name, Last Name and `name` (middleware plan MW48).

Airtable's Users "Name" is a formula of First Name and Last Name, and the Hub
can send only those two (never "Name"). So that a person made in the Hub has
the same name on both sides, the Hub keeps ONE rule: whenever a person has
both a First Name and a Last Name, `users.name` is "First Last".

Applied where the two are set by the Hub itself: Add user, the admin's edit,
the profile update and sign-in (Google's given and family name). Never for a
person linked to Airtable: their names come from Airtable through the sync.
The Hub never splits a full name to guess the two.
"""

from __future__ import annotations

from typing import Any


def clean(value: Any) -> str | None:
    """A name part as stored: trimmed, inner runs of spaces collapsed; blank
    (or not text) is None."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text or None


def full_name(first_name: Any, last_name: Any) -> str | None:
    """"First Last", or None unless BOTH parts are there."""
    first, last = clean(first_name), clean(last_name)
    return f"{first} {last}" if first and last else None


def has_both(user: Any) -> bool:
    return full_name(getattr(user, "first_name", None), getattr(user, "last_name", None)) is not None


def apply_name_rule(user: Any) -> bool:
    """Set `user.name` to "First Last" when the row has both parts. True when
    the name changed. A row missing either part keeps its name."""
    name = full_name(user.first_name, user.last_name)
    if name is None or user.name == name:
        return False
    user.name = name
    return True


def same_name(a: Any, b: Any) -> bool:
    """Two names that read the same: trimmed, spaces collapsed, case ignored."""
    left, right = clean(a), clean(b)
    return left is not None and right is not None and left.casefold() == right.casefold()


__all__ = ["apply_name_rule", "clean", "full_name", "has_both", "same_name"]
