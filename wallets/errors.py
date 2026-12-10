"""Centralized API error formatting.

Every API error uses the required contract:

    {"error": {"code": "...", "message": "..."}}

The DRF exception handler in api.py maps framework and Django
exceptions onto this shape; api_error() builds responses directly.
Nothing leaks stack traces, SQL, or database error text.
"""
from django.http import JsonResponse
from rest_framework.exceptions import APIException

# Standard HTTP status for a client-created conflict (duplicate resource).
HTTP_409_CONFLICT = 409


class MoneyServiceError(APIException):
    """A money-domain failure rendered as {"error": {code, message}}.

    Raised by serializers and services and translated centrally by the
    DRF exception handler in wallets.api, so views never format errors
    themselves.
    """

    status_code = 400

    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        super().__init__(message)
        if status_code != self.status_code:
            self.status_code = status_code


def api_error(status: int, error: dict) -> JsonResponse:
    """Build an error response in the required contract shape.

    JsonResponse (not DRF's Response) so middleware-level returns are
    rendered immediately: DRF Response objects are lazy
    SimpleTemplateResponses that blow up as ContentNotRenderedError when
    a plain Django middleware (CommonMiddleware) reads response.content
    on its way out.
    """
    return JsonResponse({"error": error}, status=status)


def error_payload(code: str, message: str) -> dict:
    """Build the inner error object."""
    return {"code": code, "message": message}
