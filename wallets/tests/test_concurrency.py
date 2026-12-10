"""Concurrency, idempotency-race, and rollback tests.

Real threads, a start barrier, and thread-local PostgreSQL connections
(each APIClient request opens its own connection; Django connections
are thread-local by construction and cannot be shared). Every worker
records its PostgreSQL backend pid as evidence that the two requests
truly used independent database connections.

Wallets are funded through real deposit operations, so every test
begins from consistent financial state and the strengthened race
tests end by running the verify_ledger reconciliation command against
the committed data.

TransactionTestCase is required so each worker's transaction commits
for real: a plain TestCase would hide everything from other
connections inside one wrapping test transaction.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
import threading
import uuid as uuid_lib
from unittest import mock

from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase

from rest_framework.test import APIClient

from wallets.models import IdempotencyRecord, LedgerEntry, Tenant, Wallet, WalletTransaction
from wallets.serializers import format_amount

VALID_MOBILE = "07123456789"
OTHER_MOBILE = "07987654321"
THIRD_MOBILE = "07555555555"


class ThreadedMoneyTests(TransactionTestCase):
    """Two simultaneous money requests against one PostgreSQL instance."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.source = Wallet.objects.create(
            tenant=self.tenant, owner_name="Source", mobile=VALID_MOBILE
        )
        self.dest_a = Wallet.objects.create(
            tenant=self.tenant, owner_name="DestA", mobile=OTHER_MOBILE
        )
        self.dest_b = Wallet.objects.create(
            tenant=self.tenant, owner_name="DestB", mobile=THIRD_MOBILE
        )
        self.headers = {"HTTP_X_TENANT_ID": str(self.tenant.id)}
        self.client = APIClient()

    def fund(self, wallet, pence):
        """Fund a wallet through a real deposit so tests begin from
        consistent financial state (balance backed by ledger)."""
        response = self.client.post(
            f"/api/v1/wallets/{wallet.id}/deposits/",
            {"amount": format_amount(pence)},
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"fund-{uuid_lib.uuid4()}",
            **self.headers,
        )
        assert response.status_code == 201, response.content

    def run_threads(self, workers):
        """Start every worker behind one barrier; collect (name, status,
        content, backend_pid) tuples."""
        barrier = threading.Barrier(len(workers), timeout=15)
        results = []
        results_lock = threading.Lock()

        def runner(name, make_request):
            try:
                barrier.wait()
                client = APIClient()
                response = make_request(client)
                # Supplementary evidence of an independent connection:
                # the backend pid of this thread's own database handle.
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pid = cursor.fetchone()[0]
                outcome = (name, response.status_code, response.content,
                           backend_pid)
            except Exception as exc:  # worker crash must not hang the test
                outcome = (name, "EXCEPTION", repr(exc), None)
            finally:
                with results_lock:
                    results.append(outcome)
                # Each worker closes its thread-local connections.
                connections.close_all()

        threads = [
            threading.Thread(target=runner, args=worker, daemon=True)
            for worker in workers
        ]
        for thread_ in threads:
            thread_.start()
        for thread_ in threads:
            thread_.join(timeout=60)
        for thread_ in threads:
            self.assertFalse(thread_.is_alive(), "worker thread hung")
        return {name: (status, content, pid)
                for name, status, content, pid in results}

    def deposit_request(self, wallet, amount, key):
        def make(client):
            return client.post(
                f"/api/v1/wallets/{wallet.id}/deposits/",
                {"amount": amount},
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
                **self.headers,
            )
        return make

    def transfer_request(self, source, destination, amount, key):
        def make(client):
            return client.post(
                "/api/v1/transfers/",
                {
                    "source_wallet_id": str(source.id),
                    "destination_wallet_id": str(destination.id),
                    "amount": amount,
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
                **self.headers,
            )
        return make

    def reversal_request(self, wallet, transaction_id, key):
        def make(client):
            return client.post(
                f"/api/v1/wallets/{wallet.id}/reversals/",
                {"transaction_id": transaction_id},
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
                **self.headers,
            )
        return make

    def test_two_simultaneous_transfers_exactly_one_succeeds(self):
        """The mandated race: two transfers, each for the full balance,
        leave exactly one winner and one insufficient_funds loser, with
        correct final balances, exactly two linked ledger entries for
        the winner, and a ledger that reconciles."""
        self.fund(self.source, 1000)
        outcomes = self.run_threads([
            ("A", self.transfer_request(self.source, self.dest_a, "10.00", "race-a")),
            ("B", self.transfer_request(self.source, self.dest_b, "10.00", "race-b")),
        ])
        statuses = sorted(outcomes[name][0] for name in ("A", "B"))
        self.assertEqual(statuses, [201, 400])

        winner, loser = (
            ("A", "B") if outcomes["A"][0] == 201 else ("B", "A")
        )
        self.assertEqual(outcomes[loser][0], 400)
        self.assertIn(b"insufficient_funds", outcomes[loser][1])

        # Final balances: the source is drained, only the winning
        # destination was credited.
        self.source.refresh_from_db()
        self.dest_a.refresh_from_db()
        self.dest_b.refresh_from_db()
        self.assertEqual(self.source.balance, 0)
        winner_dest = self.dest_a if winner == "A" else self.dest_b
        loser_dest = self.dest_b if winner == "A" else self.dest_a
        self.assertEqual(winner_dest.balance, 1000)
        self.assertEqual(loser_dest.balance, 0)

        # Exactly one transfer committed: one transaction, two linked
        # entries netting to zero, no duplicate money movement.
        self.assertEqual(
            WalletTransaction.objects.filter(type="transfer").count(), 1
        )
        self.assertEqual(
            LedgerEntry.objects.filter(type="transfer_out").count(), 1
        )
        self.assertEqual(
            LedgerEntry.objects.filter(type="transfer_in").count(), 1
        )
        winning_txn = WalletTransaction.objects.get(type="transfer")
        entries = list(winning_txn.entries.all())
        self.assertEqual(len(entries), 2)
        self.assertEqual(sum(entry.amount for entry in entries), 0)

        # The funding deposit plus the winner's claim survived; the
        # loser's claim rolled back with its transaction.
        self.assertEqual(IdempotencyRecord.objects.count(), 2)
        self.assertEqual(
            IdempotencyRecord.objects.filter(key="race-b").count()
            + IdempotencyRecord.objects.filter(key="race-a").count(),
            1,
        )
        # Both workers used independent PostgreSQL connections.
        self.assertNotEqual(outcomes["A"][2], outcomes["B"][2])

        # The committed financial state reconciles cleanly.
        call_command("verify_ledger")

    def test_concurrent_duplicate_idempotency_key_moves_money_once(self):
        """Two simultaneous requests sharing one Idempotency-Key: one
        executes, the loser blocks on the unique index and replays the
        stored response - identical bodies, one deposit."""
        outcomes = self.run_threads([
            ("A", self.deposit_request(self.source, "25.00", "same-key")),
            ("B", self.deposit_request(self.source, "25.00", "same-key")),
        ])
        for name in ("A", "B"):
            self.assertEqual(outcomes[name][0], 201, outcomes[name])
        self.assertEqual(outcomes["A"][1], outcomes["B"][1])

        self.source.refresh_from_db()
        self.assertEqual(self.source.balance, 2500)
        self.assertEqual(LedgerEntry.objects.count(), 1)
        self.assertEqual(IdempotencyRecord.objects.count(), 1)
        self.assertNotEqual(outcomes["A"][2], outcomes["B"][2])

    def test_sequential_retry_replays_committed_response(self):
        """A retry that arrives after the first request has truly
        committed replays the exact stored response - no new money."""
        client = APIClient()
        first = client.post(
            f"/api/v1/wallets/{self.source.id}/deposits/",
            {"amount": "25.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="seq-key",
            **self.headers,
        )
        second = client.post(
            f"/api/v1/wallets/{self.source.id}/deposits/",
            {"amount": "25.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="seq-key",
            **self.headers,
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        self.source.refresh_from_db()
        self.assertEqual(self.source.balance, 2500)
        self.assertEqual(LedgerEntry.objects.count(), 1)

    def test_concurrent_duplicate_reversals_exactly_one_succeeds(self):
        """Two reversals of one deposit race under different keys: the
        wallet lock serializes them and exactly one reversal commits."""
        client = APIClient()
        deposit = client.post(
            f"/api/v1/wallets/{self.source.id}/deposits/",
            {"amount": "50.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="dep-before-race",
            **self.headers,
        ).json()
        outcomes = self.run_threads([
            ("A", self.reversal_request(self.source, deposit["id"], "rev-a")),
            ("B", self.reversal_request(self.source, deposit["id"], "rev-b")),
        ])
        statuses = sorted(outcomes[name][0] for name in ("A", "B"))
        self.assertEqual(statuses, [201, 409])
        self.source.refresh_from_db()
        self.assertEqual(self.source.balance, 0)
        self.assertEqual(
            LedgerEntry.objects.filter(type="deposit_reversal").count(), 1
        )

    def test_opposing_transfers_never_deadlock(self):
        """A->B and B->A race: deterministic (UUID-ordered) locking means
        they queue instead of deadlocking, and both succeed."""
        self.fund(self.source, 1000)
        self.fund(self.dest_a, 1000)
        outcomes = self.run_threads([
            ("A", self.transfer_request(self.source, self.dest_a, "5.00", "ab-1")),
            ("B", self.transfer_request(self.dest_a, self.source, "5.00", "ab-2")),
        ])
        for name in ("A", "B"):
            self.assertEqual(outcomes[name][0], 201, outcomes[name])
        self.source.refresh_from_db()
        self.dest_a.refresh_from_db()
        self.assertEqual(self.source.balance, 1000)
        self.assertEqual(self.dest_a.balance, 1000)
        self.assertEqual(
            WalletTransaction.objects.filter(type="transfer").count(), 2
        )
        # No deadlock left inconsistent state behind.
        call_command("verify_ledger")


class TransferRollbackTests(TestCase):
    """Transfer atomicity: an injected failure mid-transaction leaves no
    partial state."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        self.counterparty = Wallet.objects.create(
            tenant=self.tenant, owner_name="Bob", mobile=OTHER_MOBILE
        )
        Wallet.objects.filter(id=self.wallet.id).update(balance=3000)

    def test_failure_after_first_entry_rolls_everything_back(self):
        """The first ledger entry INSERT succeeds, the second raises:
        the whole transaction - both entries, the transaction row, both
        balance updates, and the idempotency claim - must disappear."""
        from wallets.services import transfer

        real_save = LedgerEntry.save
        save_calls = []

        def fail_on_second_save(self, *args, **kwargs):
            save_calls.append(self.type)
            if len(save_calls) >= 2:
                raise RuntimeError("injected failure on second entry")
            return real_save(self, *args, **kwargs)

        with mock.patch.object(LedgerEntry, "save", fail_on_second_save):
            with self.assertRaises(RuntimeError):
                transfer(
                    self.tenant, self.wallet.id, self.counterparty.id,
                    "10.00", "rollback-key",
                )

        # Nothing survived: no entries, no transaction row, no claim.
        self.assertEqual(LedgerEntry.objects.count(), 0)
        self.assertEqual(WalletTransaction.objects.count(), 0)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)
        # Balances are untouched.
        self.wallet.refresh_from_db()
        self.counterparty.refresh_from_db()
        self.assertEqual(self.wallet.balance, 3000)
        self.assertEqual(self.counterparty.balance, 0)
        # The first entry was genuinely written before the failure.
        self.assertEqual(len(save_calls), 2)
