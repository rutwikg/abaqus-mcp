"""Validate names that become directories and command-line arguments.

A job name is used as a folder under the runs directory and is passed to
``cmd /c abaqus.bat job=<name>``. Unchecked, ``../x`` escapes the runs directory
and ``x&other`` is a second command, so every name is checked at the boundary.
"""

from __future__ import annotations

import re

# Abaqus itself wants a letter first and no more than 80 characters.
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{0,79}\Z")
_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|COM\d|LPT\d)\Z", re.I)


class InvalidName(ValueError):
    pass


def check_name(name: str, what: str = "job name") -> str:
    if not isinstance(name, str) or not _NAME.match(name) or _RESERVED.match(name):
        raise InvalidName(
            "Invalid %s %r. Use a letter first, then letters, digits, '_' or '-' "
            "(80 characters at most)." % (what, name))
    return name


def name_from_stem(stem: str) -> str:
    """A valid job name derived from a file stem such as '2024 bracket.v3'."""
    clean = re.sub(r"[^A-Za-z0-9_\-]", "_", stem)[:78]
    if not clean or not clean[0].isalpha():
        clean = "j_" + clean
    return check_name(clean)
