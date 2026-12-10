"""Centralized tenant resolution and tenant-scoped data access.

The assessment identifies tenants through the X-Tenant-ID request header.
A middleware resolves that header once per request and attaches the
Tenant instance to request.tenant; every wallet view then scopes its
queryset to that tenant through TenantScopedViewMixin. Money services
introduced in later milestones reuse the same boundary.

This header mechanism satisfies the assessment but is NOT production
authentication: the UUID is a shared bearer secret with no principal,
signature, expiry or revocation. See README "Tenant isolation".
"""
import uuid

from django.db import OperationalError, ProgrammingError

from wallets.errors import api_error, error_payload
from wallets.models import Tenant

TENANT_HEADER = "X-Tenant-ID"

# Missing, malformed and unknown tenant identifiers share one response:
# the caller must not learn whether the tenant exists.
TENANT_INVALID_CODE = "tenant_invalid"
TENANT_INVALID_MESSAGE = "A valid tenant ID is required."

# A database outage is an infrastructure failure, not a caller problem.
SERVICE_UNAVAILABLE_CODE = "service_unavailable"
SERVICE_UNAVAILABLE_MESSAGE = "The service is temporarily unavailable."


class TenantResolutionError(Exception):
    """Raised when X-Tenant-ID is missing, malformed, or unknown.

    The middleware converts this to the 401 tenant_invalid response
    instead of letting it propagate: middleware exceptions never reach
    DRF's exception handler.
    """

    def __init__(self):
        super().__init__(TENANT_INVALID_MESSAGE)
        self.response = api_error(
            401, error_payload(TENANT_INVALID_CODE, TENANT_INVALID_MESSAGE)
        )


class TenantResolutionMiddleware:
    """Resolve request.tenant from the X-Tenant-ID header once per request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        header = request.headers.get(TENANT_HEADER)
        if header is None:
            return TenantResolutionError().response
        try:
            tenant_id = uuid.UUID(header)
        except (ValueError, AttributeError, TypeError):
            return TenantResolutionError().response
        try:
            tenant = Tenant.objects.get(id=tenant_id)
        except Tenant.DoesNotExist:
            return TenantResolutionError().response
        except (OperationalError, ProgrammingError):
            # A real database outage must not masquerade as an invalid
            # tenant: report a service error without leaking connection
            # details or database internals.
            return api_error(
                503,
                error_payload(
                    SERVICE_UNAVAILABLE_CODE, SERVICE_UNAVAILABLE_MESSAGE
                ),
            )
        request.tenant = tenant
        return self.get_response(request)
