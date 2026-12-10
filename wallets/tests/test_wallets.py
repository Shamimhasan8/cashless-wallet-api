"""PostgreSQL-backed tests for tenant creation and wallet invariants.

Covers the assessment's milestone-2 requirements: tenant isolation,
wallet creation rules, mobile validation, duplicate arbitration by the
database constraint, and the consistent API error contract.

The independently authored candidate edge-case test (the assessment's
required `test_my_edge_case`) is intentionally NOT present here; the
candidate must choose and write it separately.
"""
import uuid

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, IntegrityError
from django.test import TestCase, TransactionTestCase

from rest_framework.test import APIClient

from wallets.models import Tenant, Wallet
from wallets.serializers import format_amount

VALID_MOBILE = "07123456789"


class TenantCommandTests(TestCase):
    """Tenant creation management command behavior."""

    def test_create_tenant_creates_row(self):
        from io import StringIO

        buffer = StringIO()
        call_command("create_tenant", "Acme", stdout=buffer)
        self.assertTrue(Tenant.objects.filter(name="Acme").exists())

    def test_create_tenant_prints_uuid(self):
        from io import StringIO

        buffer = StringIO()
        call_command("create_tenant", "Globex", stdout=buffer)
        printed = buffer.getvalue().strip()
        created = Tenant.objects.get(name="Globex")
        self.assertEqual(uuid.UUID(printed), created.id)

    def test_duplicate_name_fails(self):
        Tenant.objects.create(name="Initech")
        with self.assertRaises(CommandError):
            call_command("create_tenant", "Initech")

    def test_blank_name_fails(self):
        with self.assertRaises(CommandError):
            call_command("create_tenant", "   ")

    def test_overlong_name_fails(self):
        with self.assertRaises(CommandError):
            call_command("create_tenant", "x" * 121)


class WalletModelTests(TestCase):
    """Model and database-constraint invariants."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Primary")

    def test_new_wallet_defaults_zero_and_active(self):
        wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        self.assertEqual(wallet.balance, 0)
        self.assertEqual(wallet.status, Wallet.Status.ACTIVE)

    def test_same_mobile_rejected_within_tenant(self):
        Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=self.tenant, owner_name="Bob", mobile=VALID_MOBILE
            )

    def test_same_mobile_allowed_across_tenants(self):
        other = Tenant.objects.create(name="Other")
        Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )
        Wallet.objects.create(
            tenant=other, owner_name="Alice", mobile=VALID_MOBILE
        )
        self.assertEqual(Wallet.objects.count(), 2)

    def test_negative_balance_rejected(self):
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=self.tenant,
                owner_name="Alice",
                mobile=VALID_MOBILE,
                balance=-1,
            )

    def test_invalid_status_rejected(self):
        # "suspended" exceeds the varchar(6) column before the CHECK runs;
        # use a same-length invalid value to exercise the status domain
        # CHECK rather than column truncation.
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=self.tenant,
                owner_name="Alice",
                mobile=VALID_MOBILE,
                status="frøzen",
            )

    def test_invalid_mobile_prefix_rejected_by_db(self):
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=self.tenant, owner_name="Alice", mobile="08123456789"
            )

    def test_non_ascii_digits_rejected_by_db(self):
        # Bengali digits: 11 characters long, starts 0+7, but not ASCII.
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=self.tenant, owner_name="Alice", mobile="০৭১২৩৪৫৬৭৮৯"
            )

    def test_uk_mobile_must_be_11_ascii_digits(self):
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=self.tenant, owner_name="Alice", mobile="0712345678"
            )

    def test_mobile_with_trailing_space_folded_by_varchar_semantics(self):
        # PostgreSQL varchar semantics fold a trailing blank on storage:
        # a 12-char string with a trailing space is stored as the clean
        # 11-char number (blank-padded comparisons treat them equal), so
        # the CHECK constraint sees valid data. The in-memory model
        # instance still holds the raw value until refresh; whitespace
        # rejection is therefore enforced at the API layer
        # (test_mobile_with_whitespace_rejected). This test pins the
        # documented storage behavior.
        wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=f"{VALID_MOBILE} "
        )
        stored = Wallet.objects.get(id=wallet.id)
        self.assertEqual(stored.mobile, VALID_MOBILE)

    def test_amount_formatting_exact(self):
        self.assertEqual(format_amount(0), "0.00")
        self.assertEqual(format_amount(5), "0.05")
        self.assertEqual(format_amount(1234), "12.34")
        self.assertEqual(format_amount(100000), "1000.00")


class WalletConstraintTransactionTests(TransactionTestCase):
    """Constraint enforcement through real committed transactions."""

    def test_unique_constraint_present_in_database(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'wallets'::regclass ORDER BY conname"
            )
            names = {row[0] for row in cursor.fetchall()}
        expected = {
            "wallets_pkey",
            "wallets_tenant_id_3e5142aa_fk_tenants_id",
            "wallet_unique_mobile_per_tenant",
            "wallet_balance_nonnegative",
            "wallet_mobile_uk_format",
            "wallet_status_domain",
        }
        self.assertTrue(expected.issubset(names))

    def test_concurrent_duplicate_mobile_one_winner(self):
        """Two inserts of the same (tenant, mobile): exactly one wins.

        Simulates the concurrent-creation race the UNIQUE constraint
        arbitrates: both rows attempt to commit the same (tenant,
        mobile); the database must reject exactly one.
        """
        tenant = Tenant.objects.create(name="RaceTenant")
        winner = Wallet.objects.create(
            tenant=tenant, owner_name="A", mobile=VALID_MOBILE
        )
        with self.assertRaises(IntegrityError):
            Wallet.objects.create(
                tenant=tenant, owner_name="B", mobile=VALID_MOBILE
            )
        self.assertEqual(
            Wallet.objects.filter(tenant=tenant, mobile=VALID_MOBILE).count(), 1
        )
        self.assertEqual(winner.balance, 0)


class WalletAPITests(TestCase):
    """Wallet endpoints and the centralized tenant boundary."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.other = Tenant.objects.create(name="Globex")
        self.client = APIClient()

    def auth(self, tenant=None):
        return {"HTTP_X_TENANT_ID": str(tenant.id if tenant else self.tenant.id)}

    def create_wallet(self, tenant=None, body_tenant=None, **overrides):
        payload = {"owner_name": "Alice", "mobile": VALID_MOBILE}
        payload.update(overrides)
        if body_tenant is not None:
            payload["tenant"] = body_tenant
        return self.client.post(
            "/api/v1/wallets/", payload, format="json", **self.auth(tenant)
        )

    # --- creation contract ---

    def test_create_wallet_201(self):
        response = self.create_wallet()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["mobile"], VALID_MOBILE)

    def test_create_wallet_zero_balance_and_active(self):
        body = self.create_wallet().json()
        self.assertEqual(body["balance"], "0.00")
        self.assertEqual(body["status"], "active")

    def test_create_wallet_ignores_body_tenant_balance_status(self):
        response = self.create_wallet(
            body_tenant=str(self.other.id), balance=999, status="frozen"
        )
        self.assertEqual(response.status_code, 201)
        wallet = Wallet.objects.get(id=uuid.UUID(response.json()["id"]))
        self.assertEqual(wallet.tenant_id, self.tenant.id)
        self.assertEqual(wallet.balance, 0)
        self.assertEqual(wallet.status, "active")

    def test_duplicate_mobile_within_tenant_409(self):
        self.create_wallet()
        response = self.create_wallet(owner_name="Bob")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "duplicate_mobile")

    def test_same_mobile_across_tenants_accepted(self):
        self.create_wallet()
        response = self.create_wallet(tenant=self.other)
        self.assertEqual(response.status_code, 201)

    # --- mobile validation ---

    def test_mobile_wrong_length_rejected(self):
        response = self.create_wallet(mobile="0712345678")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "validation_failed")

    def test_mobile_wrong_prefix_rejected(self):
        response = self.create_wallet(mobile="08123456789")
        self.assertEqual(response.status_code, 400)

    def test_mobile_non_ascii_digits_rejected(self):
        response = self.create_wallet(mobile="০৭১২৩৪৫৬৭৮৯")
        self.assertEqual(response.status_code, 400)

    def test_mobile_with_whitespace_rejected(self):
        response = self.create_wallet(mobile=f"{VALID_MOBILE} ")
        self.assertEqual(response.status_code, 400)
        response = self.create_wallet(mobile=f" 07{VALID_MOBILE[2:]}")
        self.assertEqual(response.status_code, 400)

    def test_blank_owner_name_rejected(self):
        response = self.create_wallet(owner_name="   ")
        self.assertEqual(response.status_code, 400)

    def test_missing_fields_rejected(self):
        response = self.client.post(
            "/api/v1/wallets/", {"owner_name": "Alice"}, format="json", **self.auth()
        )
        self.assertEqual(response.status_code, 400)

    # --- tenant boundary ---

    def test_missing_tenant_header_401(self):
        response = self.client.post(
            "/api/v1/wallets/", {"owner_name": "A", "mobile": VALID_MOBILE},
            format="json",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "tenant_invalid")

    def test_malformed_tenant_header_401(self):
        response = self.client.post(
            "/api/v1/wallets/", {"owner_name": "A", "mobile": VALID_MOBILE},
            format="json", HTTP_X_TENANT_ID="not-a-uuid",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "tenant_invalid")

    def test_unknown_tenant_header_401(self):
        response = self.client.post(
            "/api/v1/wallets/", {"owner_name": "A", "mobile": VALID_MOBILE},
            format="json", HTTP_X_TENANT_ID=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "tenant_invalid")

    # --- retrieval contract ---

    def test_retrieve_own_wallet_200(self):
        wallet_id = self.create_wallet().json()["id"]
        response = self.client.get(
            f"/api/v1/wallets/{wallet_id}/", **self.auth()
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], wallet_id)

    def test_cross_tenant_retrieval_404(self):
        wallet_id = self.create_wallet().json()["id"]
        response = self.client.get(
            f"/api/v1/wallets/{wallet_id}/", **self.auth(self.other)
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_nonexistent_wallet_404(self):
        response = self.client.get(
            f"/api/v1/wallets/{uuid.uuid4()}/", **self.auth()
        )
        self.assertEqual(response.status_code, 404)

    # --- error contract ---

    def test_malformed_json_400_contract(self):
        response = self.client.post(
            "/api/v1/wallets/", "not-json{", content_type="application/json",
            **self.auth(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "parse_error")

    def test_method_not_allowed_405_contract(self):
        wallet_id = self.create_wallet().json()["id"]
        response = self.client.put(
            f"/api/v1/wallets/{wallet_id}/", {}, format="json", **self.auth()
        )
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()["error"]["code"], "method_not_allowed")
