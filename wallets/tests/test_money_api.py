"""API contract tests for the money movement and freeze endpoints.

Every test goes through the full HTTP stack (URL routing, middleware,
serializer, view, service) against real PostgreSQL, and asserts the
exact error contract {"error": {"code": ..., "message": ...}}.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
import uuid

from django.test import TestCase

from rest_framework.test import APIClient

from wallets.models import (
    IdempotencyRecord,
    LedgerEntry,
    Tenant,
    Wallet,
    WalletTransaction,
)
from wallets.serializers import format_amount

VALID_MOBILE = "07123456789"
OTHER_MOBILE = "07987654321"


class MoneyAPITestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.other = Tenant.objects.create(name="Globex")
        self.client = APIClient()
        self.wallet = self.create_wallet(self.tenant, VALID_MOBILE, "Alice")
        self.counterparty = self.create_wallet(self.tenant, OTHER_MOBILE, "Bob")

    def create_wallet(self, tenant, mobile, name):
        response = self.client.post(
            "/api/v1/wallets/",
            {"owner_name": name, "mobile": mobile},
            format="json",
            HTTP_X_TENANT_ID=str(tenant.id),
        )
        assert response.status_code == 201, response.content
        wallet_id = uuid.UUID(response.json()["id"])
        return Wallet.objects.get(id=wallet_id)

    def fund(self, wallet, pence):
        """Fund a wallet through a real deposit operation so tests
        begin from consistent financial state: every balance is backed
        by a ledger entry and reconciliation would pass."""
        response = self.client.post(
            f"/api/v1/wallets/{wallet.id}/deposits/",
            {"amount": format_amount(pence)},
            format="json",
            **self.auth(), **{"HTTP_IDEMPOTENCY_KEY": f"fund-{uuid.uuid4()}"},
        )
        assert response.status_code == 201, response.content
        wallet.refresh_from_db()

    def auth(self, tenant=None):
        return {"HTTP_X_TENANT_ID": str(tenant.id if tenant else self.tenant.id)}

    def key(self, value):
        return {"HTTP_IDEMPOTENCY_KEY": value}

    def deposit(self, wallet, amount="10.00", key="deposit-key-1", tenant=None,
                headers=None):
        return self.client.post(
            f"/api/v1/wallets/{wallet.id}/deposits/",
            {"amount": amount},
            format="json",
            **(headers or {}), **self.auth(tenant), **self.key(key),
        )

    def withdraw(self, wallet, amount="10.00", key="withdraw-key-1", tenant=None):
        return self.client.post(
            f"/api/v1/wallets/{wallet.id}/withdrawals/",
            {"amount": amount},
            format="json",
            **self.auth(tenant), **self.key(key),
        )

    def transfer(self, source, destination, amount="10.00", key="transfer-key-1",
                 tenant=None):
        return self.client.post(
            "/api/v1/transfers/",
            {
                "source_wallet_id": str(source.id),
                "destination_wallet_id": str(destination.id),
                "amount": amount,
            },
            format="json",
            **self.auth(tenant), **self.key(key),
        )


class DepositAPITests(MoneyAPITestCase):
    def test_deposit_201_contract(self):
        response = self.deposit(self.wallet, "25.00")
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(
            set(body),
            {"id", "type", "amount", "wallet_id", "wallet_balance", "status",
             "created_at"},
        )
        self.assertEqual(body["type"], "deposit")
        self.assertEqual(body["amount"], "25.00")
        self.assertEqual(body["wallet_id"], str(self.wallet.id))
        self.assertEqual(body["wallet_balance"], "25.00")
        self.assertEqual(body["status"], "completed")

    def test_deposit_missing_idempotency_key_400(self):
        response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/deposits/",
            {"amount": "10.00"},
            format="json",
            **self.auth(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "idempotency_key_missing",
                    "message": (
                        "The Idempotency-Key header is required for money "
                        "operations."
                    ),
                }
            },
        )

    def test_deposit_overlong_key_400(self):
        response = self.deposit(self.wallet, key="k" * 256)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "idempotency_key_invalid")

    def test_deposit_amount_must_be_string_400(self):
        response = self.deposit(self.wallet, amount=10.5)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_amount")

    def test_deposit_malformed_amount_400(self):
        for bad in ("10.5", "ten", "-1.00", " 10.00"):
            with self.subTest(bad=bad):
                response = self.deposit(self.wallet, amount=bad,
                                        key=f"key-{abs(hash(bad))}")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json()["error"]["code"], "invalid_amount"
                )

    def test_deposit_unknown_wallet_404_contract(self):
        unknown = uuid.uuid4()
        response = self.client.post(
            f"/api/v1/wallets/{unknown}/deposits/",
            {"amount": "10.00"},
            format="json",
            **self.auth(), **self.key("unknown-wallet"),
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json(),
            {"error": {"code": "not_found", "message": "Wallet not found."}},
        )

    def test_deposit_retry_replays_byte_identical_response(self):
        first = self.deposit(self.wallet, "25.00", key="stable-key")
        second = self.deposit(self.wallet, "25.00", key="stable-key")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2500)
        self.assertEqual(LedgerEntry.objects.count(), 1)

    def test_deposit_same_key_different_payload_409(self):
        self.deposit(self.wallet, "25.00", key="conflict-key")
        response = self.deposit(self.wallet, "30.00", key="conflict-key")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "idempotency_key_conflict",
                    "message": (
                        "This idempotency key was already used with a different "
                        "request."
                    ),
                }
            },
        )


class OversizedAmountAPITests(MoneyAPITestCase):
    """Extremely long amount strings must fail as client errors (400
    invalid_amount), never as unexpected HTTP 500s."""

    def test_oversized_amount_string_rejected_not_500(self):
        huge = "9" * 5000
        endpoints = (
            f"/api/v1/wallets/{self.wallet.id}/deposits/",
            f"/api/v1/wallets/{self.wallet.id}/withdrawals/",
        )
        for index, url in enumerate(endpoints):
            with self.subTest(endpoint=url):
                response = self.client.post(
                    url,
                    {"amount": huge},
                    format="json",
                    **self.auth(), **self.key(f"oversized-{index}"),
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json()["error"]["code"], "invalid_amount"
                )
        transfer = self.client.post(
            "/api/v1/transfers/",
            {
                "source_wallet_id": str(self.wallet.id),
                "destination_wallet_id": str(self.counterparty.id),
                "amount": huge,
            },
            format="json",
            **self.auth(), **self.key("oversized-transfer"),
        )
        self.assertEqual(transfer.status_code, 400)
        self.assertEqual(
            transfer.json()["error"]["code"], "invalid_amount"
        )
        # No money moved and no idempotency key was consumed.
        self.assertEqual(LedgerEntry.objects.count(), 0)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 0)


class IdempotencyIdentityAPITests(MoneyAPITestCase):
    """Idempotency binds to the complete semantic request identity:
    operation, target resources, and amount, with ownership checked
    before any replay. All through the public API endpoints."""

    def test_same_key_different_wallet_same_tenant_409(self):
        first = self.deposit(self.wallet, "25.00", key="wallet-identity")
        second = self.deposit(self.counterparty, "25.00", key="wallet-identity")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json()["error"]["code"], "idempotency_key_conflict"
        )
        # Only the first wallet was credited.
        self.wallet.refresh_from_db()
        self.counterparty.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2500)
        self.assertEqual(self.counterparty.balance, 0)
        self.assertEqual(LedgerEntry.objects.count(), 1)

    def test_same_key_other_tenants_wallet_404_before_replay(self):
        """A replay attempt against another tenant's wallet must 404:
        ownership is validated before any stored response is returned.
        The caller keeps their own (valid) tenant header and an
        already-claimed key, but points the URL at a foreign wallet."""
        other_wallet = self.create_wallet(self.other, VALID_MOBILE, "Eve")
        self.deposit(self.wallet, "25.00", key="cross-tenant-replay")
        response = self.deposit(
            other_wallet, "25.00", key="cross-tenant-replay"
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")
        other_wallet.refresh_from_db()
        self.assertEqual(other_wallet.balance, 0)
        self.assertEqual(LedgerEntry.objects.count(), 1)

    def test_same_key_different_operation_409(self):
        self.deposit(self.wallet, "10.00", key="operation-identity")
        self.fund(self.wallet, 10_000)
        response = self.withdraw(self.wallet, "10.00", key="operation-identity")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"]["code"], "idempotency_key_conflict"
        )

    def test_withdrawal_same_key_different_wallet_409(self):
        self.fund(self.wallet, 5000)
        self.fund(self.counterparty, 5000)
        first = self.withdraw(self.wallet, "10.00", key="wd-identity")
        second = self.withdraw(
            self.counterparty, "10.00", key="wd-identity"
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.wallet.refresh_from_db()
        self.counterparty.refresh_from_db()
        self.assertEqual(self.wallet.balance, 4000)
        self.assertEqual(self.counterparty.balance, 5000)

    def test_transfer_same_key_swapped_wallets_409(self):
        self.fund(self.wallet, 5000)
        self.fund(self.counterparty, 5000)
        first = self.transfer(
            self.wallet, self.counterparty, "10.00", key="tr-identity"
        )
        swapped = self.transfer(
            self.counterparty, self.wallet, "10.00", key="tr-identity"
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(swapped.status_code, 409)
        self.assertEqual(
            swapped.json()["error"]["code"], "idempotency_key_conflict"
        )

    def test_reversal_same_key_different_transaction_409(self):
        first_deposit = self.deposit(self.wallet, "10.00", key="dep-one").json()
        second_deposit = self.deposit(self.wallet, "10.00", key="dep-two").json()
        first = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": first_deposit["id"]},
            format="json",
            **self.auth(), **self.key("rev-identity"),
        )
        second = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": second_deposit["id"]},
            format="json",
            **self.auth(), **self.key("rev-identity"),
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json()["error"]["code"], "idempotency_key_conflict"
        )
        self.assertEqual(
            LedgerEntry.objects.filter(type="deposit_reversal").count(), 1
        )

    def test_reversal_same_key_foreign_wallet_404(self):
        """The reversal endpoint's wallet URL targets another tenant's
        wallet: 404 before any replay, even though the caller's own
        tenant already claimed this key for the same transaction."""
        other_wallet = self.create_wallet(self.other, VALID_MOBILE, "Eve")
        deposit = self.deposit(self.wallet, "10.00", key="rev-cross-dep").json()
        first = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": deposit["id"]},
            format="json",
            **self.auth(), **self.key("rev-cross"),
        )
        self.assertEqual(first.status_code, 201)
        response = self.client.post(
            f"/api/v1/wallets/{other_wallet.id}/reversals/",
            {"transaction_id": deposit["id"]},
            format="json",
            **self.auth(), **self.key("rev-cross"),
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_completed_retry_replays_after_state_changes(self):
        """A legitimate retry returns the original response even after
        the wallet was frozen and its balance changed - replayed
        requests never re-run business checks."""
        first = self.deposit(self.wallet, "25.00", key="stable-retry")
        self.assertEqual(first.status_code, 201)
        self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/", **self.auth()
        )
        # Retry while frozen: the stored response replays, the frozen
        # rule does not apply to a completed operation.
        second = self.deposit(self.wallet, "25.00", key="stable-retry")
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        self.assertEqual(LedgerEntry.objects.count(), 1)

        self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/unfreeze/", **self.auth()
        )
        withdrawal = self.withdraw(self.wallet, "10.00", key="wd-retry")
        self.assertEqual(withdrawal.status_code, 201)
        drain = self.withdraw(self.wallet, "15.00", key="wd-drain")
        self.assertEqual(drain.status_code, 201)
        # Balance is now 0.00, far below the withdrawal amount; the
        # completed withdrawal still replays its stored response.
        replay = self.withdraw(self.wallet, "10.00", key="wd-retry")
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(withdrawal.content, replay.content)
        self.assertEqual(LedgerEntry.objects.count(), 3)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 0)

    def test_equivalent_amount_forms_replay(self):
        """"10.00" and "10" parse to the same pence: one identity."""
        first = self.deposit(self.wallet, "10.00", key="equiv-form")
        second = self.deposit(self.wallet, "10", key="equiv-form")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        self.assertEqual(LedgerEntry.objects.count(), 1)

    def test_transfer_retry_replays_byte_identical(self):
        self.fund(self.wallet, 5000)
        first = self.transfer(
            self.wallet, self.counterparty, "10.00", key="tr-retry"
        )
        second = self.transfer(
            self.wallet, self.counterparty, "10.00", key="tr-retry"
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        # One funding deposit, then exactly two linked transfer entries.
        self.assertEqual(LedgerEntry.objects.count(), 3)
        self.assertEqual(WalletTransaction.objects.count(), 2)

    def test_reversal_retry_replays_byte_identical(self):
        deposit = self.deposit(self.wallet, "50.00", key="rev-retry-dep").json()
        first = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": deposit["id"]},
            format="json",
            **self.auth(), **self.key("rev-retry"),
        )
        second = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": deposit["id"]},
            format="json",
            **self.auth(), **self.key("rev-retry"),
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        self.assertEqual(
            LedgerEntry.objects.filter(type="deposit_reversal").count(), 1
        )


class WithdrawalAPITests(MoneyAPITestCase):
    def test_withdrawal_201_contract(self):
        self.fund(self.wallet, 3000)
        response = self.withdraw(self.wallet, "10.00")
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["type"], "withdrawal")
        self.assertEqual(body["amount"], "10.00")
        self.assertEqual(body["wallet_balance"], "20.00")

    def test_withdrawal_insufficient_funds_contract(self):
        response = self.withdraw(self.wallet, "10.00")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "insufficient_funds",
                    "message": "Insufficient funds.",
                }
            },
        )

    def test_withdrawal_above_5000_contract(self):
        self.fund(self.wallet, 10_000_000)
        response = self.withdraw(self.wallet, "5000.01")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "limit_exceeded",
                    "message": "A single withdrawal cannot exceed GBP 5,000.00.",
                }
            },
        )

    def test_frozen_wallet_withdrawal_contract(self):
        self.fund(self.wallet, 3000)
        self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/", **self.auth()
        )
        response = self.withdraw(self.wallet, "10.00")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "wallet_frozen",
                    "message": (
                        "Wallet is frozen; operations that remove funds are "
                        "not allowed."
                    ),
                }
            },
        )


class TransferAPITests(MoneyAPITestCase):
    def test_transfer_201_contract(self):
        self.fund(self.wallet, 3000)
        response = self.transfer(self.wallet, self.counterparty, "10.00")
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(
            set(body),
            {"id", "type", "amount", "source_wallet_id", "destination_wallet_id",
             "source_balance", "destination_balance", "status", "created_at"},
        )
        self.assertEqual(body["type"], "transfer")
        self.assertEqual(body["amount"], "10.00")
        self.assertEqual(body["source_balance"], "20.00")
        self.assertEqual(body["destination_balance"], "10.00")

    def test_self_transfer_contract(self):
        self.fund(self.wallet, 3000)
        response = self.transfer(self.wallet, self.wallet, "10.00")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "same_wallet_transfer",
                    "message": "Source and destination wallets must be different.",
                }
            },
        )

    def test_transfer_cross_tenant_destination_404(self):
        other_wallet = self.create_wallet(self.other, VALID_MOBILE, "Eve")
        self.fund(self.wallet, 3000)
        response = self.transfer(self.wallet, other_wallet, "10.00")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_transfer_invalid_uuid_400_validation(self):
        response = self.client.post(
            "/api/v1/transfers/",
            {
                "source_wallet_id": "not-a-uuid",
                "destination_wallet_id": str(self.counterparty.id),
                "amount": "10.00",
            },
            format="json",
            **self.auth(), **self.key("bad-uuid-key"),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "validation_failed")

    def test_transfer_frozen_destination_still_receives(self):
        self.fund(self.wallet, 3000)
        self.client.post(
            f"/api/v1/wallets/{self.counterparty.id}/freeze/", **self.auth()
        )
        response = self.transfer(self.wallet, self.counterparty, "10.00")
        self.assertEqual(response.status_code, 201)


class ReversalAPITests(MoneyAPITestCase):
    def deposit_once(self, amount="50.00"):
        response = self.deposit(self.wallet, amount, key="reversal-source")
        assert response.status_code == 201, response.content
        return response.json()

    def reverse(self, transaction_id, key="reversal-key-1"):
        return self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": transaction_id},
            format="json",
            **self.auth(), **self.key(key),
        )

    def test_reversal_201_contract(self):
        original = self.deposit_once()
        response = self.reverse(original["id"])
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(
            set(body),
            {"id", "type", "amount", "reverses_transaction_id", "wallet_id",
             "wallet_balance", "status", "created_at"},
        )
        self.assertEqual(body["type"], "deposit_reversal")
        self.assertEqual(body["amount"], "50.00")
        self.assertEqual(body["reverses_transaction_id"], original["id"])
        self.assertEqual(body["wallet_balance"], "0.00")

    def test_reversal_unknown_transaction_404(self):
        self.deposit_once()
        response = self.reverse(str(uuid.uuid4()))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json(),
            {"error": {"code": "not_found", "message": "Transaction not found."}},
        )

    def test_reversal_duplicate_409_contract(self):
        original = self.deposit_once()
        first = self.reverse(original["id"], key="reversal-1")
        second = self.reverse(original["id"], key="reversal-2")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json(),
            {
                "error": {
                    "code": "already_reversed",
                    "message": "That deposit has already been reversed.",
                }
            },
        )

    def test_reversal_of_withdrawal_rejected(self):
        self.fund(self.wallet, 3000)
        withdrawal = self.withdraw(self.wallet, "10.00", key="wd-src").json()
        response = self.reverse(withdrawal["id"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"]["code"], "invalid_reversal_target"
        )

    def test_reversal_of_cross_tenant_deposit_404(self):
        # A deposit made under another tenant is invisible here: the
        # transaction lookup is tenant-scoped, so the reversal 404s.
        other_wallet = self.create_wallet(self.other, "07700000001", "Carol")
        dep = self.client.post(
            f"/api/v1/wallets/{other_wallet.id}/deposits/",
            {"amount": "10.00"},
            format="json",
            HTTP_X_TENANT_ID=str(self.other.id),
            HTTP_IDEMPOTENCY_KEY="other-tenant-deposit",
        ).json()
        response = self.reverse(dep["id"])
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")


class FreezeUnfreezeAPITests(MoneyAPITestCase):
    def test_freeze_returns_wallet_body(self):
        response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/", **self.auth()
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["id"], str(self.wallet.id))
        self.assertEqual(body["status"], "frozen")

    def test_unfreeze_returns_active_wallet(self):
        self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/", **self.auth()
        )
        response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/unfreeze/", **self.auth()
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "active")

    def test_repeated_freeze_is_idempotent(self):
        first = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/", **self.auth()
        )
        second = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/", **self.auth()
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "frozen")

    def test_freeze_cross_tenant_wallet_404(self):
        response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/freeze/",
            **self.auth(self.other),
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")


class RoutingErrorContractTests(MoneyAPITestCase):
    """API routing failures render the same JSON error contract."""

    def test_unknown_api_path_returns_json_404(self):
        response = self.client.get("/api/v1/definitely-not-a-route/", **self.auth())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json(),
            {"error": {"code": "not_found", "message": "Resource not found."}},
        )

    def test_unknown_root_path_without_header_401_with_header_404(self):
        # The tenant middleware is the trust boundary and runs before
        # URL resolution: no header, no access, even on unknown paths.
        bare = self.client.get("/nothing-here/")
        self.assertEqual(bare.status_code, 401)
        self.assertEqual(bare.json()["error"]["code"], "tenant_invalid")
        # With a valid tenant header, an unmatched route gets the JSON
        # 404 contract.
        known = self.client.get("/nothing-here/", **self.auth())
        self.assertEqual(known.status_code, 404)
        self.assertEqual(known.json()["error"]["code"], "not_found")

    def test_disallowed_method_returns_json_405(self):
        response = self.client.delete(
            f"/api/v1/wallets/{self.wallet.id}/", **self.auth()
        )
        self.assertEqual(response.status_code, 405)
        self.assertEqual(
            response.json()["error"]["code"], "method_not_allowed"
        )

    def test_handler_functions_render_contract_directly(self):
        from django.test import RequestFactory

        from config.urls import (
            api_method_not_allowed,
            api_routing_not_found,
            api_server_error,
        )

        factory = RequestFactory()
        request = factory.get("/irrelevant")
        import json as json_lib
        for handler, code, status in (
            (api_routing_not_found, "not_found", 404),
            (api_method_not_allowed, "method_not_allowed", 405),
            (api_server_error, "server_error", 500),
        ):
            response = handler(request)
            self.assertEqual(response.status_code, status)
            self.assertEqual(
                json_lib.loads(response.content)["error"]["code"], code
            )

    def test_missing_tenant_header_on_money_endpoint_401(self):
        response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/deposits/",
            {"amount": "10.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="no-tenant",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "tenant_invalid")

    def test_missing_amount_returns_invalid_amount(self):
        response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/deposits/",
            {},
            format="json",
            **self.auth(), **self.key("missing-amount"),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "invalid_amount",
                    "message": "Amount is required as a GBP string such as \"25.00\".",
                }
            },
        )
        # The transfer endpoint shares the same rule.
        transfer = self.client.post(
            "/api/v1/transfers/",
            {
                "source_wallet_id": str(self.wallet.id),
                "destination_wallet_id": str(self.counterparty.id),
            },
            format="json",
            **self.auth(), **self.key("missing-amount-tr"),
        )
        self.assertEqual(transfer.status_code, 400)
        self.assertEqual(
            transfer.json()["error"]["code"], "invalid_amount"
        )

    def test_empty_amount_returns_invalid_amount(self):
        response = self.deposit(self.wallet, amount="", key="empty-amount")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_amount")

    def test_validation_errors_use_exact_two_field_contract(self):
        """Serializer validation failures carry exactly code and message
        - no extra details field."""
        response = self.client.post(
            "/api/v1/wallets/",
            {"owner_name": "Alice", "mobile": "123"},
            format="json",
            **self.auth(),
        )
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(set(body), {"error"})
        self.assertEqual(set(body["error"]), {"code", "message"})
        self.assertEqual(body["error"]["code"], "validation_failed")

    def test_database_outage_returns_503_not_401(self):
        """A real PostgreSQL failure is an infrastructure error, never a
        tenant-invalid response."""
        from unittest import mock

        from django.db import OperationalError

        with mock.patch.object(
            Tenant.objects,
            "get",
            side_effect=OperationalError("connection refused"),
        ):
            response = self.client.get(
                f"/api/v1/wallets/{self.wallet.id}/", **self.auth()
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "code": "service_unavailable",
                    "message": "The service is temporarily unavailable.",
                }
            },
        )
        # No database internals leak into the response.
        self.assertNotIn(b"connection", response.content.lower())
