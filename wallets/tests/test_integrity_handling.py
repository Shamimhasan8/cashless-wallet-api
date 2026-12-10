"""Tests for narrowed integrity-error handling in wallet creation.

The previous implementation caught every IntegrityError and translated
it into 409 duplicate_mobile. These tests pin the fixed behavior: only
the composite UNIQUE (tenant, mobile) constraint maps to that response;
any other violation surfaces as a 500 server error instead of being
disguised as a friendly duplicate-mobile message.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
from django.db import IntegrityError, transaction
from django.test import TestCase

from rest_framework.test import APIClient
from unittest import mock

from wallets.db import integrity_constraint_name
from wallets.models import Tenant, Wallet
from wallets.serializers import WalletSerializer

VALID_MOBILE = "07123456789"
WALLET_UNIQUE_MOBILE_CONSTRAINT = "wallet_unique_mobile_per_tenant"


def trigger_violation(tenant, **overrides) -> IntegrityError:
    """Run a raw create that violates a constraint and return the error."""
    fields = dict(tenant=tenant, owner_name="Alice", mobile=VALID_MOBILE)
    fields.update(overrides)
    with transaction.atomic():
        try:
            Wallet.objects.create(**fields)
        except IntegrityError as exc:
            return exc
    raise AssertionError("expected an IntegrityError")


class IntegrityConstraintNameTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Primary")

    def test_reads_duplicate_mobile_constraint_name(self):
        Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        exc = trigger_violation(self.tenant, mobile=VALID_MOBILE)
        self.assertEqual(
            integrity_constraint_name(exc), WALLET_UNIQUE_MOBILE_CONSTRAINT
        )

    def test_reads_other_constraint_names_undisguised(self):
        # A balance CHECK violation is a different constraint; it must
        # not be mistaken for the mobile uniqueness constraint.
        exc = trigger_violation(self.tenant, mobile="07111111111", balance=-1)
        self.assertEqual(
            integrity_constraint_name(exc), "wallet_balance_nonnegative"
        )

    def test_unknown_exception_yields_none(self):
        # Synthetic exceptions without a database cause carry no name.
        self.assertIsNone(integrity_constraint_name(IntegrityError("boom")))


class NarrowedWalletCreationErrorTests(TestCase):
    """The view maps exactly one violation; everything else is a 500."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.client = APIClient()

    def auth(self):
        return {"HTTP_X_TENANT_ID": str(self.tenant.id)}

    def test_duplicate_mobile_still_maps_to_409(self):
        payload = {"owner_name": "Alice", "mobile": VALID_MOBILE}
        first = self.client.post(
            "/api/v1/wallets/", payload, format="json", **self.auth()
        )
        second = self.client.post(
            "/api/v1/wallets/", payload, format="json", **self.auth()
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["error"]["code"], "duplicate_mobile")

    def test_foreign_integrity_error_not_disguised_as_duplicate(self):
        # Re-raise a real balance-CHECK violation out of the serializer
        # save to prove the view does not translate it to 409.
        Wallet.objects.create(
            tenant=self.tenant, owner_name="Original", mobile="07111111111"
        )
        foreign_exc = trigger_violation(
            self.tenant, mobile="07222222222", balance=-1
        )
        with mock.patch.object(WalletSerializer, "save", side_effect=foreign_exc):
            response = self.client.post(
                "/api/v1/wallets/",
                {"owner_name": "Alice", "mobile": VALID_MOBILE},
                format="json",
                **self.auth(),
            )
        # The central exception handler renders the unexpected failure
        # as a 500 server_error without leaking database internals.
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["error"]["code"], "server_error")
        # No wallet was created by the failed request.
        self.assertFalse(
            Wallet.objects.filter(owner_name="Alice").exists()
        )
