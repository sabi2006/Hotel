"""Document identifiers.

Ids are 24-character lowercase hex strings, the same shape the API has always
exposed, so existing clients, tokens and stored references keep working.
"""

import re
import secrets

_HEX24 = re.compile(r"^[0-9a-f]{24}$")


class InvalidId(ValueError):
    """Raised when a value is not a valid document id."""


class ObjectId(str):
    """A validated 24-char hex id. It is a ``str``, so it compares equal to its text."""

    def __new__(cls, value=None):
        if value is None:
            return super().__new__(cls, secrets.token_hex(12))
        text = str(value).lower()
        if not _HEX24.match(text):
            raise InvalidId(f"{value!r} is not a valid id")
        return super().__new__(cls, text)

    @staticmethod
    def is_valid(value) -> bool:
        return isinstance(value, str) and bool(_HEX24.match(value.lower()))
