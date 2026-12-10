"""Helpers for inspecting database integrity errors.

Catching IntegrityError broadly is dangerous: every constraint
violation on any column would masquerade as whichever error the
except-block happens to build. These helpers read the PostgreSQL
constraint name out of the raised exception so callers translate
exactly one violation into exactly one API error and let anything
unexpected surface as a server error instead of being disguised.
"""
from django.db import IntegrityError


def integrity_constraint_name(exc: IntegrityError) -> str | None:
    """Return the PostgreSQL constraint name behind an IntegrityError.

    Django wraps the adapter's error and keeps it as __cause__. With
    psycopg 3 the original error carries a diagnostic with the
    constraint name; a few paths also expose it directly on the error
    object. Returns None when the violation carries no discoverable
    constraint (non-PostgreSQL engines, synthetic exceptions).
    """
    cause = getattr(exc, "__cause__", None)
    diagnostic = getattr(cause, "diag", None)
    name = getattr(diagnostic, "constraint_name", None)
    if name:
        return str(name)
    fallback = getattr(cause, "constraint_name", None)
    return str(fallback) if fallback else None
