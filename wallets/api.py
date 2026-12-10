"""API layer: exception handling and tenant-scoped view base.

Every API error uses the required contract
{"error": {"code": ..., "message": ...}}. wallet_api_exception_handler
maps DRF, Django, and tenant-resolution exceptions onto that shape so
ordinary validation failures, malformed JSON, missing resources, and
rejected methods all render identically, without leaking stack traces,
SQL, or database error text.
"""
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler
from wallets.errors import error_payload
from wallets.models import Wallet
from wallets.services import MoneyServiceError
from wallets.tenancy import TenantResolutionError

# Framework exceptions mapped onto stable error codes. Codes beyond the
# assessment's required ones are documented in README "Error codes".
EXCEPTION_CODES = {
    "ParseError": ("parse_error", "Malformed request body."),
    "AuthenticationFailed": ("tenant_invalid", "A valid tenant ID is required."),
    "NotAuthenticated": ("tenant_invalid", "A valid tenant ID is required."),
    "PermissionDenied": ("permission_denied", "Permission denied."),
    "NotFound": ("not_found", "Resource not found."),
    "MethodNotAllowed": ("method_not_allowed", "HTTP method not allowed."),
    "NotAcceptable": ("not_acceptable", "Cannot satisfy the Accept header."),
    "UnsupportedMediaType": ("unsupported_media_type", "Unsupported media type."),
    "Throttled": ("throttled", "Request was throttled."),
}

# Field-level DRF validation errors keep their structure under this code.
VALIDATION_CODE = "validation_failed"
VALIDATION_MESSAGE = "Request validation failed."


def wallet_api_exception_handler(exc, context):
    """Render every API exception in the required error contract."""
    if isinstance(exc, TenantResolutionError):
        return exc.response

    if isinstance(exc, MoneyServiceError):
        # Money-domain failures carry their own code and message.
        return Response(
            {"error": error_payload(exc.code, str(exc.detail))},
            status=exc.status_code,
        )

    response = drf_exception_handler(exc, context)
    if response is None:
        # Unhandled exception in a DEBUG-off deployment: contract without
        # stack traces, SQL, or database internals.
        return Response(
            {"error": error_payload("server_error", "Internal server error.")},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    if not isinstance(exc, APIException):
        # Http404 and other Django exceptions already converted by DRF's
        # handler into a plain response; normalize the shape.
        code, message = EXCEPTION_CODES.get(
            type(exc).__name__, ("server_error", "Internal server error.")
        )
        return Response(
            {"error": error_payload(code, message)}, status=response.status_code
        )

    code, message = EXCEPTION_CODES.get(
        type(exc).__name__,
        (exc.default_code, getattr(exc, "default_detail", "Internal server error.")),
    )
    detail = exc.detail
    if isinstance(detail, (dict, list)):
        # Field-level validation errors: contract plus a details object.
        return Response(
            {
                "error": {
                    "code": VALIDATION_CODE,
                    "message": VALIDATION_MESSAGE,
                    "details": detail,
                }
            },
            status=exc.status_code,
        )
    # Some mapped messages differ from DRF's default detail text.
    return Response(
        {"error": error_payload(code, message)}, status=exc.status_code
    )


class TenantScopedViewMixin:
    """Centralized tenant scoping for every wallet API view.

    Views using this mixin read request.tenant (resolved once by
    TenantResolutionMiddleware) and scope their queryset to that tenant.
    Cross-tenant wallet identifiers therefore surface as plain 404s:
    the response must not reveal whether another tenant's wallet exists.

    Money services in later milestones subclass this same boundary
    instead of re-implementing tenant filtering per view.
    """

    def get_queryset(self):
        return Wallet.objects.filter(tenant=self.request.tenant)
