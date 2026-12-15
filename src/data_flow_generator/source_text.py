"""Read project files without guessing a Windows code page or losing identifiers."""

import codecs
from pathlib import Path

from .models import InvalidSQLError


def read_source(path: Path) -> str:
    raw = path.read_bytes()
    encoding = (
        "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    )
    try:
        text = raw.decode(encoding)
        if "\0" not in text:
            # Match Path.read_text's universal newline handling.
            return text.replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        pass
    raise InvalidSQLError(
        f"Could not read {path.name} as text. Save it as UTF-8 or UTF-16 with a byte order mark."
    )
