"""Tests for the tenant-scoped idempotency record model.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
from django.db import IntegrityError, transaction
from django.test import TestCase

from wallets.models import IdempotencyRecord, Tenant

# The constraint name money services match when translating a lost
# insert race onto an idempotent replay.
IDEMPOTENCY_UNIQUE_CONSTRAINT = "idempotency_record_unique_tenant_key"


class IdempotencyRecordTests(TestCase):
    """Database-enforced tenant scoping of idempotency keys."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Primary")
        self.other = Tenant.objects.create(name="Other")

    def make_record(self, tenant, key="payment-1", **overrides):
        fields = dict(
            tenant=tenant,
            key=key,
            operation=IdempotencyRecord.Operation.DEPOSIT,
            request_hash="a" * 64,
            response_status=201,
            response_body='{"ok": true}',
        )
        fields.update(overrides)
        return IdempotencyRecord.objects.create(**fields)

    def test_record_created(self):
        record = self.make_record(self.tenant)
        self.assertEqual(record.operation, "deposit")
        self.assertEqual(record.request_hash, "a" * 64)
        self.assertTrue(IdempotencyRecord.objects.filter(id=record.id).exists())

    def test_same_key_same_tenant_rejected_by_database(self):
        """Database-enforced idempotency uniqueness.

        A second request with the same (tenant, key) - sequential or
        concurrent - cannot insert; the money service translates this
        violation into a replay of the stored response.
        """
        self.make_record(self.tenant, key="payment-1")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.make_record(self.tenant, key="payment-1")

    def test_same_key_across_tenants_allowed(self):
        """The uniqueness scope is the tenant, not the global database."""
        self.make_record(self.tenant, key="payment-1")
        self.make_record(self.other, key="payment-1")
        self.assertEqual(IdempotencyRecord.objects.count(), 2)

    def test_unique_constraint_present_in_database(self):
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'idempotency_records'::regclass"
            )
            names = {row[0] for row in cursor.fetchall()}
        self.assertIn(IDEMPOTENCY_UNIQUE_CONSTRAINT, names)
