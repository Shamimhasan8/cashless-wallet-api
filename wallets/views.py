"""Tenant-scoped wallet API views.

POST /api/v1/wallets/ creates a wallet for the resolved tenant.
GET /api/v1/wallets/<uuid>/ retrieves one wallet, scoped to the tenant.

Tenant identity comes from TenantResolutionMiddleware via
request.tenant; the serializer never accepts tenant, balance, or status
from client input, so ownership and initial state are server-controlled.
A cross-tenant wallet identifier is indistinguishable from a nonexistent
one: both return 404 not_found.
"""
import uuid as uuid_lib

from django.db import IntegrityError

from rest_framework import status as http
from rest_framework.response import Response
from rest_framework.views import APIView

from wallets.api import TenantScopedViewMixin
from wallets.db import integrity_constraint_name
from wallets.errors import error_payload
from wallets.models import Wallet
from wallets.serializers import WalletSerializer

# The only integrity violation wallet creation can legitimately hit.
# Anything else must surface as a server error, never masquerade as a
# duplicate-mobile response.
WALLET_UNIQUE_MOBILE_CONSTRAINT = "wallet_unique_mobile_per_tenant"


class WalletListCreateView(TenantScopedViewMixin, APIView):
    """Create a wallet for the resolved tenant."""

    def post(self, request):
        serializer = WalletSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            wallet = serializer.save(tenant=request.tenant)
        except IntegrityError as exc:
            # Only the composite UNIQUE (tenant, mobile) constraint maps
            # to 409 duplicate_mobile. A broad except here would disguise
            # unrelated violations (FK, CHECK, data-length errors) as a
            # friendly duplicate response; instead they are re-raised and
            # the central exception handler renders a 500 that leaks no
            # internals.
            if integrity_constraint_name(exc) != WALLET_UNIQUE_MOBILE_CONSTRAINT:
                raise
            return Response(
                {
                    "error": error_payload(
                        "duplicate_mobile",
                        "A wallet with this mobile number already exists for this tenant.",
                    )
                },
                status=http.HTTP_409_CONFLICT,
            )
        return Response(
            WalletSerializer(wallet).data, status=http.HTTP_201_CREATED
        )


class WalletDetailView(TenantScopedViewMixin, APIView):
    """Retrieve a wallet, scoped to the resolved tenant."""

    def get(self, request, wallet_uuid):
        try:
            wallet_id = uuid_lib.UUID(str(wallet_uuid))
        except (ValueError, AttributeError, TypeError):
            wallet_id = None
        wallet = (
            self.get_queryset().filter(id=wallet_id).first()
            if wallet_id is not None
            else None
        )
        if wallet is None:
            return Response(
                {"error": error_payload("not_found", "Wallet not found.")},
                status=http.HTTP_404_NOT_FOUND,
            )
        return Response(WalletSerializer(wallet).data)
