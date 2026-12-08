"""Shared text normalizers for values that are written to the database.

Postgres text columns cannot hold U+0000, so a NUL character that reached an
INSERT failed the whole write (a 500 for an API request, and for a model answer
a ticket the worker retried forever). Free text drops the character, which
carries no meaning in a ticket or a reply. Identifiers refuse it instead:
dropping it would silently turn one id into a different one.
"""

NUL = "\x00"


def drop_nul(value: object) -> object:
    """Remove NUL characters from a string; pass any other value through."""
    return value.replace(NUL, "") if isinstance(value, str) else value


def refuse_nul(value: str) -> str:
    """Reject an identifier that contains a NUL character."""
    if NUL in value:
        raise ValueError("must not contain NUL characters")
    return value
