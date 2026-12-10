"""Centralized API error formatting.

Every API error uses the required contract:

    {"error": {"code": "...", "message": "..."}}

The DRF exception handler in api.py maps framework and Django
exceptions onto this shape; api_error() builds responses directly.
Nothing leaks stack traces, SQL, or database error text.
"""
from rest_framework.response import Response
from rest_framework.status import HTTP_400_BAD_REQUEST


def api_error(status: int, error: dict) -> Response:
    """Build an error response in the required contract shape."""
    return Response({"error": error}, status=status)


def error_payload(code: str, message: str) -> dict:
    """Build the inner error object."""
    return {"code": code, "message": message}
