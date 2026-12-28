"""
Which passwords an install accepts (#595): one check, called by SingleAccounts wherever a password is set (first
run, adding a user, a reset, changing one's own, the create-admin command). A password already set is never checked
again. A refusal says what is wrong and never repeats the password.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

from baler import auth

MIN_DISTINCT = 5
MAX_LENGTH = 256  # the checks below compare a password with itself: no point in doing that to a megabyte
# what "in a row" means: along the digits, the alphabet or a keyboard's rows and columns, forwards or backwards
_ROWS = ("0123456789" * 2, "abcdefghijklmnopqrstuvwxyz" * 2, "qwertyuiopasdfghjklzxcvbnm", "1qaz2wsx3edc4rfv5tgb6yhn7ujm8ik9ol0p",
         "q1w2e3r4t5y6u7i8o9p0", "1q2w3e4r5t6y7u8i9o0p")
_LINES = tuple(x for row in _ROWS for x in (row, row[::-1]))
_LEET = str.maketrans("@01345$7", "aoleasst")
_EDGES = re.compile(r"^[\W\d_]+|[\W\d_]+$")
RULES = (f"at least {auth.MIN_PASSWORD_LENGTH} characters, {MIN_DISTINCT} of them different; not a run (1234, qwerty) or "
         "a repeated part; not a commonly used password, with or without numbers or symbols around it; and not "
         "containing the person's name or the first part of their email address")


@functools.lru_cache(maxsize=1)
def _common() -> frozenset:
    text = (Path(__file__).parent / "common_passwords.txt").read_text(encoding="utf-8")
    return frozenset(x for x in text.split("\n") if x and not x.startswith("# "))


def _made_of_runs(low: str) -> bool:
    """Whether it is nothing but runs of three or more along _LINES, or of one character, one after another."""
    i = 0
    while i < len(low):
        n = max((n for n in range(3, len(low) - i + 1)
                 if low[i:i + n] == low[i] * n or any(low[i:i + n] in line for line in _LINES)), default=0)
        if not n:
            return False
        i += n
    return True


def _personal(email: str | None, name: str | None) -> set[str]:
    """The words of a person's name and of the first part of their email address, and each of the two in one piece."""
    out = set()
    for text in ((email or "").rpartition("@")[0], name or ""):
        words = [w for w in re.split(r"[\W_]+", text.casefold()) if w]
        out |= {*words, "".join(words)}
    return {w for w in out if len(w) >= 4}


def check(password, email: str | None = None, name: str | None = None, kinds: int = 1) -> None:
    """Raises ValueError saying what is wrong with a new password for this person. `kinds`: how many of lower case,
    upper case, digits and other characters it must mix (the setting sign_in.password_kinds)."""
    auth.check_new_password(password)
    if len(password) > MAX_LENGTH:
        raise ValueError(f"password must be at most {MAX_LENGTH} characters")
    low = password.casefold()
    if len(set(low)) < MIN_DISTINCT:
        raise ValueError(f"password must have at least {MIN_DISTINCT} different characters")
    if sum(map(any, zip(*((c.islower(), c.isupper(), c.isdigit(), not c.isalnum()) for c in password)))) < kinds:
        raise ValueError(f"password must mix at least {kinds} of: lower case, upper case, numbers, symbols")
    if any(low[p:] == low[:-p] for p in range(1, len(low) // 2 + 1)):
        raise ValueError("password must not be one part repeated")
    if _made_of_runs(low):
        raise ValueError("password must not be a run of characters in order, such as 1234, abcd or qwerty")
    core = _EDGES.sub("", low)
    if not _common().isdisjoint({low, core, core.translate(_LEET)}):
        raise ValueError("password must not be a commonly used one, nor one with numbers or symbols put around it")
    flat = re.sub(r"[\W_]+", "", low)
    if any(w in flat for w in _personal(email, name)):
        raise ValueError("password must not contain the person's name or the first part of their email address")
