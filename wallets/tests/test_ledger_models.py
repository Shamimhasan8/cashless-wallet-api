"""Tests for the immutable ledger models and their database constraints.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
import uuid

from django.db import IntegrityError, ProgrammingError, connection, transaction
from django.test import TestCase

from wallets.models import LedgerEntry, Tenant, Wallet, WalletTransaction

VALID_MOBILE = "07123456789"

# Discovered from PostgreSQL: the UNIQUE constraint generated for the
# OneToOneField reversal_of. Money services match this exact name when
# translating database races onto API errors.
REVERSAL_UNIQUE_CONSTRAINT = "ledger_entries_reversal_of_id_key"


def create_entry(tenant, wallet, *, amount=100, entry_type=LedgerEntry.Type.DEPOSIT,
                 balance_after=None):
    """Insert one ledger row directly, bypassing the money services."""
    txn = WalletTransaction.objects.create(
        tenant=tenant, type=WalletTransaction.Type.DEPOSIT
    )
    return LedgerEntry.objects.create(
        transaction=txn,
        wallet=wallet,
        type=entry_type,
        amount=amount,
        balance_after=amount if balance_after is None else balance_after,
    )


class LedgerEntryConstraintTests(TestCase):
    """Database constraints on the ledger entry table."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Primary")
        self.wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )

    def test_entry_insert_persists_signed_amount(self):
        entry = create_entry(self.tenant, self.wallet, amount=250)
        self.assertEqual(entry.amount, 250)
        self.assertEqual(entry.balance_after, 250)
        self.assertEqual(self.wallet.entries.count(), 1)

    def test_zero_amount_rejected_by_check_constraint(self):
        # Nested atomic keeps the test transaction usable after the
        # database error is caught.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                create_entry(self.tenant, self.wallet, amount=0)

    def test_negative_balance_after_rejected_by_check_constraint(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                create_entry(
                    self.tenant, self.wallet, amount=100, balance_after=-1
                )

    def test_duplicate_reversal_rejected_by_unique_reference(self):
        """Database-enforced prevention of duplicate reversals.

        Two reversal entries pointing at the same deposit violate the
        UNIQUE constraint on reversal_of, regardless of application
        checks, closing any concurrent double-reversal race.
        """
        deposit = create_entry(self.tenant, self.wallet, amount=500)
        first_reversal_txn = WalletTransaction.objects.create(
            tenant=self.tenant, type=WalletTransaction.Type.DEPOSIT_REVERSAL
        )
        LedgerEntry.objects.create(
            transaction=first_reversal_txn,
            wallet=self.wallet,
            type=LedgerEntry.Type.DEPOSIT_REVERSAL,
            amount=-500,
            balance_after=0,
            reversal_of=deposit,
        )
        second_reversal_txn = WalletTransaction.objects.create(
            tenant=self.tenant, type=WalletTransaction.Type.DEPOSIT_REVERSAL
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    transaction=second_reversal_txn,
                    wallet=self.wallet,
                    type=LedgerEntry.Type.DEPOSIT_REVERSAL,
                    amount=-500,
                    balance_after=0,
                    reversal_of=deposit,
                )

    def test_plain_entries_without_reversal_reference_allowed(self):
        # NULL reversal_of never conflicts (Postgres UNIQUE ignores NULLs).
        create_entry(self.tenant, self.wallet, amount=100)
        create_entry(self.tenant, self.wallet, amount=200)
        self.assertEqual(self.wallet.entries.count(), 2)

    def test_transaction_tenant_scoped(self):
        """A transaction created for one tenant is invisible to another."""
        other = Tenant.objects.create(name="Other")
        entry = create_entry(self.tenant, self.wallet, amount=100)
        self.assertFalse(
            WalletTransaction.objects.filter(
                tenant=other, id=entry.transaction_id
            ).exists()
        )


class LedgerImmutabilityTests(TestCase):
    """The database trigger blocks UPDATE and DELETE on ledger entries."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Primary")
        self.wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        self.entry = create_entry(self.tenant, self.wallet, amount=300)

    def test_update_blocked_by_trigger(self):
        # PostgreSQL RAISE EXCEPTION (SQLSTATE P0001) surfaces through
        # Django + psycopg3 as django.db.utils.ProgrammingError.
        with self.assertRaises(ProgrammingError):
            with transaction.atomic():
                LedgerEntry.objects.filter(id=self.entry.id).update(amount=999)

    def test_delete_blocked_by_trigger(self):
        with self.assertRaises(ProgrammingError):
            with transaction.atomic():
                LedgerEntry.objects.filter(id=self.entry.id).delete()

    def test_entry_unchanged_after_blocked_mutation_attempts(self):
        try:
            with transaction.atomic():
                LedgerEntry.objects.filter(id=self.entry.id).update(amount=999)
        except ProgrammingError:
            pass
        fresh = LedgerEntry.objects.get(id=self.entry.id)
        self.assertEqual(fresh.amount, 300)
        self.assertEqual(fresh.balance_after, 300)


class LedgerSchemaTests(TestCase):
    """The migration installed the expected schema objects."""

    def test_constraints_and_trigger_present_in_database(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'ledger_entries'::regclass"
            )
            names = {row[0] for row in cursor.fetchall()}
        expected = {
            "ledger_entries_pkey",
            "ledger_entries_reversal_of_id_key",
            "ledger_entry_amount_nonzero",
            "ledger_entry_balance_nonnegative",
        }
        self.assertTrue(expected.issubset(names))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tgname FROM pg_trigger "
                "WHERE tgrelid = 'ledger_entries'::regclass AND NOT tgisinternal"
            )
            triggers = {row[0] for row in cursor.fetchall()}
        self.assertIn("wallets_ledgerentry_immutable_trigger", triggers)
