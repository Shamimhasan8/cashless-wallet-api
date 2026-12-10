"""Tenant-scoped wallet API views.

POST /api/v1/wallets/ creates a wallet for the resolved tenant.
GET /api/v1/wallets/<uuid>/ retrieves one wallet, scoped to the tenant.
POST /api/v1/wallets/<uuid>/deposits/ deposits funds (idempotent).
POST /api/v1/wallets/<uuid>/withdrawals/ withdraws funds (idempotent).
POST /api/v1/transfers/ moves funds between two tenant wallets (idempotent).
POST /api/v1/wallets/<uuid>/reversals/ reverses a deposit (idempotent).
POST /api/v1/wallets/<uuid>/freeze/ and /unfreeze/ change wallet state.

Tenant identity comes from TenantResolutionMiddleware via
request.tenant; the serializer never accepts tenant, balance, or status
from client input, so ownership and initial state are server-controlled.
A cross-tenant wallet identifier is indistinguishable from a nonexistent
one: both return 404 not_found.

Money endpoints require an Idempotency-Key header; the service claims it
inside the movement's transaction, so retries replay the stored response
without moving money again.
"""
import uuid as uuid_lib

from django.db import IntegrityError
from django.http import HttpResponse

from rest_framework import status as http
from rest_framework.response import Response
from rest_framework.views import APIView

from wallets import services
from wallets.api import TenantScopedViewMixin
from wallets.db import integrity_constraint_name
from wallets.errors import error_payload
from wallets.models import Wallet
from wallets.serializers import (
    MoneyAmountSerializer,
    ReversalSerializer,
    TransferSerializer,
    WalletSerializer,
)
from wallets.services import MoneyServiceError, canonical_request_hash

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


# --- Money movement endpoints ----------------------------------------------

# Header carrying the caller-chosen idempotency key. Required for every
# money movement endpoint: a claim row is inserted inside the same
# database transaction as the movement, so retries of the same key
# replay the stored response instead of moving money twice.
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
MAX_IDEMPOTENCY_KEY_LENGTH = 255


def money_response(status_code, body):
    """Render a money service result.

    The service returns a live body dict for the first execution and
    the exact stored JSON text for an idempotent replay; replayed
    responses are therefore byte-identical to the original.
    """
    if isinstance(body, str):
        return HttpResponse(body, status=status_code, content_type="application/json")
    return Response(body, status=status_code)


class MoneyEndpointMixin(TenantScopedViewMixin):
    """Shared behavior for the four idempotent money endpoints."""

    def require_idempotency_key(self, request) -> str:
        key = request.headers.get(IDEMPOTENCY_KEY_HEADER)
        if key is None or not key.strip():
            raise MoneyServiceError(
                "idempotency_key_required",
                "The Idempotency-Key header is required for money operations.",
            )
        if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise MoneyServiceError(
                "idempotency_key_invalid",
                "The Idempotency-Key header must be at most 255 characters.",
            )
        return key


class WalletDepositView(MoneyEndpointMixin, APIView):
    """Deposit funds into one wallet of the resolved tenant."""

    def post(self, request, wallet_uuid):
        key = self.require_idempotency_key(request)
        serializer = MoneyAmountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        status_code, body = services.deposit(
            request.tenant,
            wallet_uuid,
            serializer.validated_data["amount"],
            key,
            canonical_request_hash("deposit", request.data),
        )
        return money_response(status_code, body)


class WalletWithdrawalView(MoneyEndpointMixin, APIView):
    """Withdraw funds from one active wallet with sufficient balance."""

    def post(self, request, wallet_uuid):
        key = self.require_idempotency_key(request)
        serializer = MoneyAmountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        status_code, body = services.withdraw(
            request.tenant,
            wallet_uuid,
            serializer.validated_data["amount"],
            key,
            canonical_request_hash("withdrawal", request.data),
        )
        return money_response(status_code, body)


class TransferCreateView(MoneyEndpointMixin, APIView):
    """Transfer funds between two wallets of the same tenant."""

    def post(self, request):
        key = self.require_idempotency_key(request)
        serializer = TransferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        status_code, body = services.transfer(
            request.tenant,
            data["source_wallet_id"],
            data["destination_wallet_id"],
            data["amount"],
            key,
            canonical_request_hash("transfer", request.data),
        )
        return money_response(status_code, body)


class WalletReversalView(MoneyEndpointMixin, APIView):
    """Reverse a deposit with a new compensating ledger entry."""

    def post(self, request, wallet_uuid):
        key = self.require_idempotency_key(request)
        serializer = ReversalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        status_code, body = services.reverse_deposit(
            request.tenant,
            wallet_uuid,
            serializer.validated_data["transaction_id"],
            key,
            canonical_request_hash("reversal", request.data),
        )
        return money_response(status_code, body)


# --- Wallet state endpoints -------------------------------------------------

class WalletFreezeView(TenantScopedViewMixin, APIView):
    """Freeze a wallet; frozen wallets cannot send funds.

    Freezing is a state transition, not money movement: no
    Idempotency-Key is required and repeated freezes are idempotent.
    """

    def post(self, request, wallet_uuid):
        wallet = services.freeze(request.tenant, wallet_uuid)
        return Response(WalletSerializer(wallet).data)


class WalletUnfreezeView(TenantScopedViewMixin, APIView):
    """Unfreeze a frozen wallet."""

    def post(self, request, wallet_uuid):
        wallet = services.unfreeze(request.tenant, wallet_uuid)
        return Response(WalletSerializer(wallet).data)


class WalletHistoryView(TenantScopedViewMixin, APIView):
    """Cursor-paginated ledger entries of one wallet, newest first.

    GET /api/v1/wallets/<uuid>/transactions/?cursor=<token>. Pages hold
    exactly 20 entries ordered newest first; ordering is stable because
    the unique entry id breaks created_at ties deterministically. The
    cursor is opaque and tampered values fail with invalid_cursor.
    """

    def get(self, request, wallet_uuid):
        payload = services.list_wallet_entries(
            request.tenant, wallet_uuid, request.query_params.get("cursor")
        )
        return Response(payload)
