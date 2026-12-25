"""Rules for a NEW password (registration, reset, change). Login never applies them, so existing users can sign in.

Follows NIST SP 800-63B: a minimum length, no composition rules, a refusal list of common passwords, and a
generous maximum (``api.models.MAX_PASSWORD_LENGTH``). The list is plain data in ``api/data/common_passwords.txt``.
"""

from __future__ import annotations

from functools import cache
from importlib import resources


# NIST 800-63B asks for at least 8 characters when a second factor is available and at least 15 when the password
# is the only factor; 2FA here is optional, so this sits between the two. Held in one place for the models and the CLI.
MIN_PASSWORD_LENGTH = 12

COMMON_PASSWORD_MESSAGE = "This password is too common; choose a different one"  # noqa: S105


@cache
def _common_passwords() -> frozenset[str]:
    text = resources.files("api").joinpath("data/common_passwords.txt").read_text(encoding="utf-8")
    return frozenset(line.strip().lower() for line in text.splitlines() if line.strip() and not line.startswith("#"))


def is_common_password(password: str) -> bool:
    """True when the password, case-folded, is on the list, or is a listed password plus trailing digits or symbols."""
    folded = password.strip().lower()
    common = _common_passwords()
    if folded in common:
        return True
    stem = folded.rstrip("0123456789!@#$%^&*._-")
    return bool(stem) and stem != folded and stem in common


def check_new_password(password: str, email: str | None = None) -> None:
    """Raise ValueError (safe to show the user) when ``password`` may not be set."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    if is_common_password(password):
        raise ValueError(COMMON_PASSWORD_MESSAGE)
    if email:
        local = email.strip().lower().split("@", 1)[0]
        if len(local) >= 4 and password.strip().lower() in {local, email.strip().lower()}:
            raise ValueError("Password must not be your email address")
