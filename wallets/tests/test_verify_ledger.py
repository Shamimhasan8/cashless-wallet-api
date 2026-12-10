"""Tests for the verify_ledger reconciliation command.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from wallets.models import LedgerEntry, Tenant, Wallet, WalletTransaction
from wallets.services import canonical_request_hash, deposit, reverse_deposit, transfer

VALID_MOBILE = "07123456789"
OTHER_MOBILE = "07987654321"


def run_verify():
    """Run verify_ledger, capturing output whether or not it fails.

    Returns (failed, stdout, stderr).
    """
    stdout, stderr = StringIO(), StringIO()
    failed = False
    try:
        call_command("verify_ledger", stdout=stdout, stderr=stderr)
    except CommandError:
        failed = True
    return failed, stdout.getvalue(), stderr.getvalue()


class VerifyLedgerTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        self.counterparty = Wallet.objects.create(
            tenant=self.tenant, owner_name="Bob", mobile=OTHER_MOBILE
        )

    def seed_true_ledger(self):
        """Drive real money operations so every invariant holds."""
        dep = deposit(
            self.tenant, self.wallet.id, "50.00", "v-dep",
            canonical_request_hash("deposit", {"amount": "50.00"}),
        )
        deposit(
            self.tenant, self.wallet.id, "20.00", "v-dep-2",
            canonical_request_hash("deposit", {"amount": "20.00"}),
        )
        transfer(
            self.tenant, self.wallet.id, self.counterparty.id, "10.00", "v-tr",
            canonical_request_hash(
                "transfer",
                {"source_wallet_id": str(self.wallet.id),
                 "destination_wallet_id": str(self.counterparty.id),
                 "amount": "10.00"},
            ),
        )
        # Balance is 60.00, enough to reverse the full 50.00 deposit.
        reverse_deposit(
            self.tenant, self.wallet.id, dep[1]["id"], "v-rev",
            canonical_request_hash(
                "reversal", {"transaction_id": dep[1]["id"]}
            ),
        )

    def test_consistent_ledger_passes_with_counts(self):
        self.seed_true_ledger()
        failed, stdout, _ = run_verify()
        self.assertFalse(failed)
        self.assertIn("no mismatches", stdout)
        self.assertIn("2 wallet(s)", stdout)
        self.assertIn("1 transfer transaction(s)", stdout)
        self.assertIn("1 reversal(s)", stdout)

    def test_ledgerless_wallets_pass(self):
        """Wallets with no entries yet are consistent by definition."""
        failed, stdout, _ = run_verify()
        self.assertFalse(failed)
        self.assertIn("2 wallet(s)", stdout)
        self.assertIn("0 ledger entries", stdout)
        self.assertIn("no mismatches", stdout)

    def test_corrupted_wallet_balance_reported(self):
        """The exact scenario reconciliation exists for: the stored
        balance drifted from the ledger. Wallets are mutable, so the
        corruption is a plain balance update."""
        self.seed_true_ledger()
        Wallet.objects.filter(id=self.wallet.id).update(balance=999)
        failed, _, stderr = run_verify()
        self.assertTrue(failed)
        self.assertIn("stored balance 999", stderr)
        self.assertIn(str(self.wallet.id), stderr)

    def test_dangling_transfer_entry_reported(self):
        """A transfer transaction must carry exactly two balancing
        entries; a lone transfer_in row is a structural break."""
        txn = WalletTransaction.objects.create(
            tenant=self.tenant, type=WalletTransaction.Type.TRANSFER
        )
        LedgerEntry.objects.create(
            transaction=txn,
            wallet=self.wallet,
            type=LedgerEntry.Type.TRANSFER_IN,
            amount=1000,
            balance_after=1000,
        )
        Wallet.objects.filter(id=self.wallet.id).update(balance=1000)
        failed, _, stderr = run_verify()
        self.assertTrue(failed)
        self.assertIn("balancing entries", stderr)

    def test_non_mirroring_reversal_reported(self):
        """A reversal entry must mirror its deposit exactly."""
        deposit_txn = WalletTransaction.objects.create(
            tenant=self.tenant, type=WalletTransaction.Type.DEPOSIT
        )
        deposit_entry = LedgerEntry.objects.create(
            transaction=deposit_txn,
            wallet=self.wallet,
            type=LedgerEntry.Type.DEPOSIT,
            amount=5000,
            balance_after=5000,
        )
        reversal_txn = WalletTransaction.objects.create(
            tenant=self.tenant, type=WalletTransaction.Type.DEPOSIT_REVERSAL
        )
        # Amount does not mirror: -1000 instead of -5000.
        LedgerEntry.objects.create(
            transaction=reversal_txn,
            wallet=self.wallet,
            type=LedgerEntry.Type.DEPOSIT_REVERSAL,
            amount=-1000,
            balance_after=4000,
            reversal_of=deposit_entry,
        )
        Wallet.objects.filter(id=self.wallet.id).update(balance=4000)
        failed, _, stderr = run_verify()
        self.assertTrue(failed)
        self.assertIn("does not mirror", stderr)
