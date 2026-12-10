"""Tests for the transactional money movement services.

Everything here runs against real PostgreSQL through the service layer:
locking, validation, atomic ledger appends, balance updates, reversal
rules, and idempotency semantics. API contract tests live in
test_money_api.py; concurrency races live in test_concurrency.py.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
import json
import uuid

from django.test import TestCase

from wallets import services
from wallets.models import (
    IdempotencyRecord,
    LedgerEntry,
    Tenant,
    Wallet,
    WalletTransaction,
)
from wallets.services import (
    MAX_BALANCE_PENCE,
    MAX_WITHDRAWAL_PENCE,
    MoneyServiceError,
    canonical_request_hash,
    deposit,
    reverse_deposit,
    transfer,
    unfreeze,
    withdraw,
    freeze,
)

VALID_MOBILE = "07123456789"
OTHER_MOBILE = "07987654321"


class ServiceTestCase(TestCase):
    """Shared helpers for money service tests."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Primary")
        self.other = Tenant.objects.create(name="Other")
        self.wallet = self.make_wallet(self.tenant, VALID_MOBILE)
        self.counterparty = self.make_wallet(self.tenant, OTHER_MOBILE)

    def make_wallet(self, tenant, mobile, name="Holder"):
        return Wallet.objects.create(
            tenant=tenant, owner_name=name, mobile=mobile
        )

    def fund(self, wallet, pence):
        """Direct balance funding for arranging test preconditions."""
        Wallet.objects.filter(id=wallet.id).update(balance=pence)
        wallet.refresh_from_db()

    def call(self, func, *args, key=None, body=None, operation=None):
        """Invoke a service with a fresh idempotency key."""
        key = key or f"key-{uuid.uuid4()}"
        operation = operation or func.__name__
        payload = body if body is not None else {}
        return func(*args, key, canonical_request_hash(operation, payload))

    def assertError(self, context, code, status=None):
        with self.assertRaises(MoneyServiceError) as caught:
            context()
        self.assertEqual(caught.exception.code, code)
        if status is not None:
            self.assertEqual(caught.exception.status_code, status)
        return caught.exception


class AmountParsingTests(ServiceTestCase):
    def test_plain_pounds_and_two_decimals(self):
        self.assertEqual(services.parse_amount_pence("10"), 1000)
        self.assertEqual(services.parse_amount_pence("10.00"), 1000)
        self.assertEqual(services.parse_amount_pence("0.05"), 5)
        self.assertEqual(services.parse_amount_pence("5000.00"), 500000)

    def test_non_string_and_malformed_amounts_rejected(self):
        for bad in (10, 10.5, None, True, "10.5", "10.000", "-5.00", "+5.00",
                    "abc", "", " 10.00", "10.00 ", "1e3", "£10.00", "১০.০০",
                    "0x10", "10,00"):
            with self.subTest(bad=bad):
                self.assertError(
                    lambda: services.parse_amount_pence(bad), "invalid_amount"
                )

    def test_amount_below_minimum_rejected(self):
        for amount in ("0.99", "0.00", "0"):
            with self.subTest(amount=amount):
                status, body = None, None
                with self.assertRaises(MoneyServiceError) as caught:
                    self.call(
                        deposit, self.tenant, self.wallet.id, amount,
                        body={"amount": amount}, operation="deposit",
                    )
                self.assertEqual(caught.exception.code, "amount_below_minimum")

    def test_minimum_amount_accepted(self):
        status, body = self.call(
            deposit, self.tenant, self.wallet.id, "1.00",
            body={"amount": "1.00"}, operation="deposit",
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["amount"], "1.00")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 100)

    def test_withdrawal_limit_boundary(self):
        self.fund(self.wallet, MAX_WITHDRAWAL_PENCE + 100)
        status, body = self.call(
            withdraw, self.tenant, self.wallet.id, "5000.00",
            body={"amount": "5000.00"}, operation="withdrawal",
        )
        self.assertEqual(status, 201)
        self.assertError(
            lambda: self.call(
                withdraw, self.tenant, self.wallet.id, "5000.01",
                body={"amount": "5000.01"}, operation="withdrawal",
            ),
            "withdrawal_limit_exceeded",
        )

    def test_operation_amount_overflow_guard(self):
        self.assertError(
            lambda: self.call(
                deposit, self.tenant, self.wallet.id, "1000000.01",
                body={"amount": "1000000.01"}, operation="deposit",
            ),
            "amount_too_large",
        )
        # A hugely overlong digit string parses to a big integer but must
        # still be rejected by the limit, never overflow anything.
        self.assertError(
            lambda: self.call(
                deposit, self.tenant, self.wallet.id, "9" * 30,
                body={"amount": "9" * 30}, operation="deposit",
            ),
            "amount_too_large",
        )


class DepositServiceTests(ServiceTestCase):
    def test_deposit_updates_balance_and_appends_entry(self):
        status, body = self.call(deposit, self.tenant, self.wallet.id, "25.00",
                                 body={"amount": "25.00"}, operation="deposit")
        self.assertEqual(status, 201)
        self.assertEqual(body["type"], "deposit")
        self.assertEqual(body["amount"], "25.00")
        self.assertEqual(body["wallet_balance"], "25.00")
        self.assertEqual(body["status"], "completed")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2500)
        entry = LedgerEntry.objects.get()
        self.assertEqual(entry.amount, 2500)
        self.assertEqual(entry.balance_after, 2500)
        self.assertEqual(entry.type, "deposit")
        txn = WalletTransaction.objects.get()
        self.assertEqual(txn.type, "deposit")
        self.assertEqual(txn.tenant, self.tenant)

    def test_frozen_wallet_can_receive_deposits(self):
        freeze(self.tenant, self.wallet.id)
        status, body = self.call(deposit, self.tenant, self.wallet.id, "5.00",
                                 body={"amount": "5.00"}, operation="deposit")
        self.assertEqual(status, 201)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 500)

    def test_deposit_unknown_wallet_404(self):
        self.assertError(
            lambda: self.call(deposit, self.tenant, uuid.uuid4(), "5.00",
                              body={"amount": "5.00"}, operation="deposit"),
            "not_found", 404,
        )

    def test_deposit_cross_tenant_wallet_404(self):
        other_wallet = self.make_wallet(self.other, VALID_MOBILE)
        self.assertError(
            lambda: self.call(deposit, self.tenant, other_wallet.id, "5.00",
                              body={"amount": "5.00"}, operation="deposit"),
            "not_found", 404,
        )

    def test_deposit_rejects_balance_overflow(self):
        self.fund(self.wallet, MAX_BALANCE_PENCE)
        self.assertError(
            lambda: self.call(deposit, self.tenant, self.wallet.id, "1.00",
                              body={"amount": "1.00"}, operation="deposit"),
            "wallet_balance_limit_exceeded",
        )
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, MAX_BALANCE_PENCE)


class WithdrawServiceTests(ServiceTestCase):
    def test_withdraw_updates_balance_and_appends_negative_entry(self):
        self.fund(self.wallet, 3000)
        status, body = self.call(withdraw, self.tenant, self.wallet.id, "10.00",
                                 body={"amount": "10.00"}, operation="withdrawal")
        self.assertEqual(status, 201)
        self.assertEqual(body["wallet_balance"], "20.00")
        self.assertEqual(body["amount"], "10.00")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2000)
        entry = LedgerEntry.objects.get()
        self.assertEqual(entry.amount, -1000)
        self.assertEqual(entry.balance_after, 2000)

    def test_withdraw_insufficient_funds(self):
        self.fund(self.wallet, 500)
        self.assertError(
            lambda: self.call(withdraw, self.tenant, self.wallet.id, "10.00",
                              body={"amount": "10.00"}, operation="withdrawal"),
            "insufficient_funds",
        )
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 500)
        self.assertEqual(LedgerEntry.objects.count(), 0)

    def test_withdraw_exactly_balance_allowed(self):
        self.fund(self.wallet, 1000)
        status, body = self.call(withdraw, self.tenant, self.wallet.id, "10.00",
                                 body={"amount": "10.00"}, operation="withdrawal")
        self.assertEqual(status, 201)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 0)

    def test_frozen_wallet_cannot_withdraw(self):
        self.fund(self.wallet, 3000)
        freeze(self.tenant, self.wallet.id)
        self.assertError(
            lambda: self.call(withdraw, self.tenant, self.wallet.id, "10.00",
                              body={"amount": "10.00"}, operation="withdrawal"),
            "wallet_frozen",
        )
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 3000)
        self.assertEqual(LedgerEntry.objects.count(), 0)


class TransferServiceTests(ServiceTestCase):
    def test_transfer_creates_two_linked_entries(self):
        self.fund(self.wallet, 3000)
        status, body = self.call(
            transfer, self.tenant, self.wallet.id, self.counterparty.id, "10.00",
            body={"source_wallet_id": str(self.wallet.id),
                  "destination_wallet_id": str(self.counterparty.id),
                  "amount": "10.00"},
            operation="transfer",
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["type"], "transfer")
        self.assertEqual(body["amount"], "10.00")
        self.assertEqual(body["source_balance"], "20.00")
        self.assertEqual(body["destination_balance"], "10.00")
        self.wallet.refresh_from_db()
        self.counterparty.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2000)
        self.assertEqual(self.counterparty.balance, 1000)

        txn = WalletTransaction.objects.get()
        entries = list(txn.entries.order_by("amount"))
        self.assertEqual(entries[0].type, "transfer_out")
        self.assertEqual(entries[0].amount, -1000)
        self.assertEqual(entries[0].balance_after, 2000)
        self.assertEqual(entries[0].wallet_id, self.wallet.id)
        self.assertEqual(entries[1].type, "transfer_in")
        self.assertEqual(entries[1].amount, 1000)
        self.assertEqual(entries[1].balance_after, 1000)
        self.assertEqual(entries[1].wallet_id, self.counterparty.id)
        # Net effect of a transfer on the ledger is zero.
        self.assertEqual(sum(e.amount for e in entries), 0)

    def test_self_transfer_rejected(self):
        self.fund(self.wallet, 3000)
        self.assertError(
            lambda: self.call(
                transfer, self.tenant, self.wallet.id, self.wallet.id, "10.00",
                body={"source_wallet_id": str(self.wallet.id),
                      "destination_wallet_id": str(self.wallet.id),
                      "amount": "10.00"},
                operation="transfer",
            ),
            "self_transfer_not_allowed",
        )
        self.assertEqual(LedgerEntry.objects.count(), 0)

    def test_transfer_insufficient_funds(self):
        self.fund(self.wallet, 500)
        self.assertError(
            lambda: self.call(
                transfer, self.tenant, self.wallet.id, self.counterparty.id,
                "10.00",
                body={"source_wallet_id": str(self.wallet.id),
                      "destination_wallet_id": str(self.counterparty.id),
                      "amount": "10.00"},
                operation="transfer",
            ),
            "insufficient_funds",
        )
        self.wallet.refresh_from_db()
        self.counterparty.refresh_from_db()
        self.assertEqual(self.wallet.balance, 500)
        self.assertEqual(self.counterparty.balance, 0)
        self.assertEqual(LedgerEntry.objects.count(), 0)

    def test_frozen_source_cannot_send(self):
        self.fund(self.wallet, 3000)
        freeze(self.tenant, self.wallet.id)
        self.assertError(
            lambda: self.call(
                transfer, self.tenant, self.wallet.id, self.counterparty.id,
                "10.00",
                body={"source_wallet_id": str(self.wallet.id),
                      "destination_wallet_id": str(self.counterparty.id),
                      "amount": "10.00"},
                operation="transfer",
            ),
            "wallet_frozen",
        )

    def test_frozen_destination_can_receive(self):
        self.fund(self.wallet, 3000)
        freeze(self.tenant, self.counterparty.id)
        status, body = self.call(
            transfer, self.tenant, self.wallet.id, self.counterparty.id, "10.00",
            body={"source_wallet_id": str(self.wallet.id),
                  "destination_wallet_id": str(self.counterparty.id),
                  "amount": "10.00"},
            operation="transfer",
        )
        self.assertEqual(status, 201)
        self.counterparty.refresh_from_db()
        self.assertEqual(self.counterparty.balance, 1000)
        self.assertEqual(self.counterparty.status, "frozen")

    def test_transfer_cross_tenant_destination_404(self):
        other_wallet = self.make_wallet(self.other, VALID_MOBILE)
        self.fund(self.wallet, 3000)
        self.assertError(
            lambda: self.call(
                transfer, self.tenant, self.wallet.id, other_wallet.id, "10.00",
                body={"source_wallet_id": str(self.wallet.id),
                      "destination_wallet_id": str(other_wallet.id),
                      "amount": "10.00"},
                operation="transfer",
            ),
            "not_found", 404,
        )


class ReversalServiceTests(ServiceTestCase):
    def deposit_once(self, amount="50.00"):
        status, body = self.call(
            deposit, self.tenant, self.wallet.id, amount,
            body={"amount": amount}, operation="deposit",
        )
        return body

    def test_reversal_compensates_deposit(self):
        original = self.deposit_once("50.00")
        status, body = self.call(
            reverse_deposit, self.tenant, self.wallet.id, original["id"],
            body={"transaction_id": original["id"]}, operation="reversal",
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["type"], "deposit_reversal")
        self.assertEqual(body["amount"], "50.00")
        self.assertEqual(body["reverses_transaction_id"], original["id"])
        self.assertEqual(body["wallet_balance"], "0.00")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 0)

        reversal_entry = LedgerEntry.objects.get(type="deposit_reversal")
        self.assertEqual(reversal_entry.amount, -5000)
        self.assertEqual(reversal_entry.balance_after, 0)
        self.assertEqual(
            reversal_entry.reversal_of_id,
            LedgerEntry.objects.get(type="deposit").id,
        )
        # The deposit row itself was never mutated.
        original_entry = reversal_entry.reversal_of
        self.assertEqual(original_entry.amount, 5000)

    def test_reversal_only_for_deposits(self):
        self.fund(self.wallet, 3000)
        withdrawal = self.call(
            withdraw, self.tenant, self.wallet.id, "10.00",
            body={"amount": "10.00"}, operation="withdrawal",
        )[1]
        self.assertError(
            lambda: self.call(
                reverse_deposit, self.tenant, self.wallet.id, withdrawal["id"],
                body={"transaction_id": withdrawal["id"]}, operation="reversal",
            ),
            "invalid_reversal_target",
        )

    def test_reversal_unknown_transaction_404(self):
        self.deposit_once()
        self.assertError(
            lambda: self.call(
                reverse_deposit, self.tenant, self.wallet.id, uuid.uuid4(),
                body={"transaction_id": str(uuid.uuid4())}, operation="reversal",
            ),
            "not_found", 404,
        )

    def test_reversal_cross_tenant_transaction_404(self):
        original = self.deposit_once()
        self.assertError(
            lambda: self.call(
                reverse_deposit, self.other, self.wallet.id, original["id"],
                body={"transaction_id": original["id"]}, operation="reversal",
            ),
            "not_found", 404,
        )

    def test_reversal_wrong_wallet_rejected(self):
        original = self.deposit_once()
        self.assertError(
            lambda: self.call(
                reverse_deposit, self.tenant, self.counterparty.id,
                original["id"],
                body={"transaction_id": original["id"]}, operation="reversal",
            ),
            "invalid_reversal_target",
        )

    def test_duplicate_reversal_rejected(self):
        original = self.deposit_once()
        self.call(
            reverse_deposit, self.tenant, self.wallet.id, original["id"],
            body={"transaction_id": original["id"]}, operation="reversal",
        )
        exc = self.assertError(
            lambda: self.call(
                reverse_deposit, self.tenant, self.wallet.id, original["id"],
                body={"transaction_id": original["id"]}, operation="reversal",
            ),
            "transaction_already_reversed", 409,
        )

    def test_reversal_of_spent_deposit_rejected(self):
        """A deposit already spent cannot push the wallet negative."""
        original = self.deposit_once("50.00")
        self.call(
            transfer, self.tenant, self.wallet.id, self.counterparty.id, "40.00",
            body={"source_wallet_id": str(self.wallet.id),
                  "destination_wallet_id": str(self.counterparty.id),
                  "amount": "40.00"},
            operation="transfer",
        )
        # Remaining balance 10.00 < 50.00 to reverse.
        self.assertError(
            lambda: self.call(
                reverse_deposit, self.tenant, self.wallet.id, original["id"],
                body={"transaction_id": original["id"]}, operation="reversal",
            ),
            "insufficient_funds",
        )
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 1000)

    def test_frozen_wallet_reversal_rejected(self):
        """Design decision: freeze blocks every outflow, including reversals."""
        original = self.deposit_once("50.00")
        freeze(self.tenant, self.wallet.id)
        self.assertError(
            lambda: self.call(
                reverse_deposit, self.tenant, self.wallet.id, original["id"],
                body={"transaction_id": original["id"]}, operation="reversal",
            ),
            "wallet_frozen",
        )
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 5000)
        self.assertFalse(
            LedgerEntry.objects.filter(type="deposit_reversal").exists()
        )


class IdempotencyServiceTests(ServiceTestCase):
    def test_sequential_retry_replays_without_moving_money(self):
        body = {"amount": "25.00"}
        key = "deposit-retry-1"
        first_status, first_body = deposit(
            self.tenant, self.wallet.id, "25.00", key,
            canonical_request_hash("deposit", body),
        )
        second_status, second_body = deposit(
            self.tenant, self.wallet.id, "25.00", key,
            canonical_request_hash("deposit", body),
        )
        self.assertEqual(first_status, second_status)
        self.assertEqual(first_status, 201)
        # Replay returns the exact stored response text.
        self.assertEqual(second_status, 201)
        self.assertEqual(second_body, json.dumps(first_body, separators=(",", ":")))
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2500)
        self.assertEqual(LedgerEntry.objects.count(), 1)
        self.assertEqual(IdempotencyRecord.objects.count(), 1)

    def test_same_key_different_payload_conflict(self):
        key = "deposit-conflict-1"
        deposit(
            self.tenant, self.wallet.id, "25.00", key,
            canonical_request_hash("deposit", {"amount": "25.00"}),
        )
        self.assertError(
            lambda: deposit(
                self.tenant, self.wallet.id, "30.00", key,
                canonical_request_hash("deposit", {"amount": "30.00"}),
            ),
            "idempotency_key_conflict",
        )
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 2500)

    def test_same_key_different_operation_conflict(self):
        """A key claimed by a deposit cannot drive a withdrawal."""
        key = "cross-operation-1"
        deposit(
            self.tenant, self.wallet.id, "25.00", key,
            canonical_request_hash("deposit", {"amount": "25.00"}),
        )
        self.assertError(
            lambda: withdraw(
                self.tenant, self.wallet.id, "5.00", key,
                canonical_request_hash("withdrawal", {"amount": "5.00"}),
            ),
            "idempotency_key_conflict",
        )

    def test_key_scoped_per_tenant(self):
        key = "shared-key"
        other_wallet = self.make_wallet(self.other, VALID_MOBILE)
        first = deposit(
            self.tenant, self.wallet.id, "10.00", key,
            canonical_request_hash("deposit", {"amount": "10.00"}),
        )
        second = deposit(
            self.other, other_wallet.id, "10.00", key,
            canonical_request_hash("deposit", {"amount": "10.00"}),
        )
        self.assertEqual(first[0], 201)
        self.assertEqual(second[0], 201)
        self.assertEqual(IdempotencyRecord.objects.count(), 2)

    def test_failed_operation_does_not_consume_key(self):
        """Unsuccessful operations roll back their key claim, so the
        caller may retry with the same key after fixing the problem."""
        key = "retry-after-failure"
        self.assertError(
            lambda: withdraw(
                self.tenant, self.wallet.id, "25.00", key,
                canonical_request_hash("withdrawal", {"amount": "25.00"}),
            ),
            "insufficient_funds",
        )
        self.assertEqual(IdempotencyRecord.objects.count(), 0)
        deposit(
            self.tenant, self.wallet.id, "50.00", key,
            canonical_request_hash("deposit", {"amount": "50.00"}),
        )
        self.assertEqual(IdempotencyRecord.objects.count(), 1)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 5000)


class FreezeServiceTests(ServiceTestCase):
    def test_freeze_unfreeze_roundtrip(self):
        frozen = freeze(self.tenant, self.wallet.id)
        self.assertEqual(frozen.status, "frozen")
        self.assertEqual(unfreeze(self.tenant, self.wallet.id).status, "active")

    def test_repeated_freeze_is_idempotent(self):
        freeze(self.tenant, self.wallet.id)
        freeze(self.tenant, self.wallet.id)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.status, "frozen")

    def test_freeze_cross_tenant_wallet_404(self):
        other_wallet = self.make_wallet(self.other, VALID_MOBILE)
        self.assertError(
            lambda: freeze(self.tenant, other_wallet.id), "not_found", 404
        )


class RequestHashTests(TestCase):
    def test_hash_ignores_key_order(self):
        self.assertEqual(
            canonical_request_hash("deposit", {"a": 1, "b": 2}),
            canonical_request_hash("deposit", {"b": 2, "a": 1}),
        )

    def test_hash_separates_operations_and_payloads(self):
        self.assertNotEqual(
            canonical_request_hash("deposit", {"amount": "1.00"}),
            canonical_request_hash("withdrawal", {"amount": "1.00"}),
        )
        self.assertNotEqual(
            canonical_request_hash("deposit", {"amount": "1.00"}),
            canonical_request_hash("deposit", {"amount": "2.00"}),
        )
