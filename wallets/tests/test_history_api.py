"""Tests for the cursor-paginated wallet transaction history.

Pagination must return exactly 20 entries per page, newest first, with
a stable order even when entries share one timestamp, and must never
skip or repeat entries across page walks.

The candidate's independently authored edge-case test
(`test_my_edge_case`) is intentionally not present in this suite; it
must be written separately by the candidate.
"""
from django.test import TestCase
from django.utils import timezone

from rest_framework.test import APIClient

from wallets.models import LedgerEntry, Tenant, Wallet, WalletTransaction
from wallets.services import HISTORY_PAGE_SIZE

VALID_MOBILE = "07123456789"
OTHER_MOBILE = "07987654321"


class HistoryAPITestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme")
        self.other = Tenant.objects.create(name="Globex")
        self.client = APIClient()
        self.wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Alice", mobile=VALID_MOBILE
        )

    def auth(self, tenant=None):
        return {"HTTP_X_TENANT_ID": str(tenant.id if tenant else self.tenant.id)}

    def deposit(self, wallet, amount, n):
        return self.client.post(
            f"/api/v1/wallets/{wallet.id}/deposits/",
            {"amount": amount},
            format="json",
            **self.auth(), **{"HTTP_IDEMPOTENCY_KEY": f"dep-{n}"},
        )

    def history(self, wallet=None, cursor=None, tenant=None):
        wallet = wallet or self.wallet
        url = f"/api/v1/wallets/{wallet.id}/transactions/"
        if cursor:
            url += f"?cursor={cursor}"
        return self.client.get(url, **self.auth(tenant))

    def seed_entries(self, count, same_timestamp=False):
        """Create ledger rows directly for pagination arrangement."""
        if same_timestamp:
            moment = timezone.now()
            entries = []
            for index in range(count):
                txn = WalletTransaction.objects.create(
                    tenant=self.tenant, type=WalletTransaction.Type.DEPOSIT
                )
                entries.append(
                    LedgerEntry(
                        transaction=txn,
                        wallet=self.wallet,
                        type=LedgerEntry.Type.DEPOSIT,
                        amount=100,
                        balance_after=100 * (index + 1),
                        created_at=moment,
                    )
                )
            # bulk_create bypasses auto_now_add, giving every row the
            # same created_at so the id tie-break can be exercised.
            LedgerEntry.objects.bulk_create(entries)
        else:
            for index in range(count):
                self.deposit(self.wallet, "1.00", index)
        return LedgerEntry.objects.count()


class HistoryPaginationTests(HistoryAPITestCase):
    def test_first_page_has_20_entries_and_next_cursor(self):
        self.seed_entries(25)
        response = self.history()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body["results"]), HISTORY_PAGE_SIZE)
        self.assertIsNotNone(body["next_cursor"])

    def test_ordering_is_newest_first(self):
        self.seed_entries(3)
        body = self.history().json()
        created = [item["created_at"] for item in body["results"]]
        self.assertEqual(created, sorted(created, reverse=True))

    def test_page_walk_covers_every_entry_exactly_once(self):
        total = self.seed_entries(45)
        seen = []
        cursor = None
        for _ in range(10):
            response = self.history(cursor=cursor)
            body = response.json()
            seen.extend(item["id"] for item in body["results"])
            cursor = body["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(len(seen), total)
        self.assertEqual(len(set(seen)), total)  # no repeats
        self.assertEqual(cursor, None)  # terminated cleanly

    def test_last_partial_page(self):
        self.seed_entries(25)
        first = self.history().json()
        second = self.history(cursor=first["next_cursor"])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.json()["results"]), 5)
        self.assertIsNone(second.json()["next_cursor"])

    def test_identical_timestamps_have_stable_tie_break_order(self):
        """Entries sharing created_at paginate by unique id, newest id
        first: no entry is skipped or duplicated across pages."""
        self.seed_entries(25, same_timestamp=True)
        first = self.history().json()
        second = self.history(cursor=first["next_cursor"]).json()
        all_ids = (
            [item["id"] for item in first["results"]]
            + [item["id"] for item in second["results"]]
        )
        self.assertEqual(len(all_ids), 25)
        self.assertEqual(len(set(all_ids)), 25)
        expected = list(
            LedgerEntry.objects.order_by("-created_at", "-id").values_list(
                "id", flat=True
            )
        )
        self.assertEqual(all_ids, [str(id_) for id_ in expected])

    def test_empty_wallet_history(self):
        response = self.history()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"results": [], "next_cursor": None})

    def test_entry_body_contract(self):
        self.deposit(self.wallet, "50.00", 1)
        body = self.history().json()
        entry = body["results"][0]
        self.assertEqual(
            set(entry),
            {"id", "transaction_id", "type", "amount", "balance_after",
             "reverses_entry_id", "created_at"},
        )
        self.assertEqual(entry["type"], "deposit")
        self.assertEqual(entry["amount"], "50.00")
        self.assertEqual(entry["balance_after"], "50.00")
        self.assertIsNone(entry["reverses_entry_id"])

    def test_history_shows_signed_transfer_and_reversal_amounts(self):
        self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/deposits/",
            {"amount": "50.00"},
            format="json",
            **self.auth(), **{"HTTP_IDEMPOTENCY_KEY": "dep-1"},
        )
        counterparty = Wallet.objects.create(
            tenant=self.tenant, owner_name="Bob", mobile=OTHER_MOBILE
        )
        self.client.post(
            "/api/v1/transfers/",
            {
                "source_wallet_id": str(self.wallet.id),
                "destination_wallet_id": str(counterparty.id),
                "amount": "20.00",
            },
            format="json",
            **self.auth(), **{"HTTP_IDEMPOTENCY_KEY": "tr-1"},
        )
        # Top the wallet back up so the original deposit is no longer
        # spent and can legally be reversed.
        self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/deposits/",
            {"amount": "30.00"},
            format="json",
            **self.auth(), **{"HTTP_IDEMPOTENCY_KEY": "dep-2"},
        )
        deposit_entry_id = next(
            item["id"]
            for item in self.history().json()["results"]
            if item["type"] == "deposit" and item["amount"] == "50.00"
        )
        deposit_txn = next(
            item["transaction_id"]
            for item in self.history().json()["results"]
            if item["id"] == deposit_entry_id
        )
        reversal_response = self.client.post(
            f"/api/v1/wallets/{self.wallet.id}/reversals/",
            {"transaction_id": deposit_txn},
            format="json",
            **self.auth(), **{"HTTP_IDEMPOTENCY_KEY": "rev-1"},
        )
        self.assertEqual(reversal_response.status_code, 201, reversal_response.content)

        results = self.history().json()["results"]
        reversal = next(e for e in results if e["type"] == "deposit_reversal")
        transfer_out = next(e for e in results if e["type"] == "transfer_out")
        original_deposit = next(
            e for e in results if e["id"] == reversal["reverses_entry_id"]
        )
        self.assertEqual(transfer_out["amount"], "-20.00")
        self.assertEqual(transfer_out["balance_after"], "30.00")
        self.assertEqual(reversal["amount"], "-50.00")
        # 50 + 30 - 20 - 50 = 10 pounds remaining after the reversal.
        self.assertEqual(reversal["balance_after"], "10.00")
        self.assertEqual(original_deposit["amount"], "50.00")
        self.assertEqual(original_deposit["balance_after"], "50.00")


class HistoryBoundaryTests(HistoryAPITestCase):
    def test_cross_tenant_history_404(self):
        other_wallet = Wallet.objects.create(
            tenant=self.other, owner_name="Eve", mobile="07700000001"
        )
        response = self.history(wallet=other_wallet, tenant=self.tenant)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_history_of_own_wallet_200(self):
        response = self.history()
        self.assertEqual(response.status_code, 200)

    def test_invalid_cursor_400_contract(self):
        self.seed_entries(3)
        for bad in ("garbage!", "aGVsbG8=", "####", "e30=", "bnVsbA=="):
            with self.subTest(bad=bad):
                response = self.history(cursor=bad)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(),
                    {"error": {"code": "invalid_cursor", "message": "The cursor is invalid."}},
                )

    def test_cursor_from_other_wallet_cannot_leak_rows(self):
        """A cursor encodes a timestamp/id position, not wallet state, so
        passing a foreign cursor cannot read another wallet's rows: the
        page filter still scopes to the requesting wallet."""
        other_wallet = Wallet.objects.create(
            tenant=self.tenant, owner_name="Bob", mobile=OTHER_MOBILE
        )
        for index in range(21):
            self.deposit(other_wallet, "1.00", 100 + index)
        foreign = self.history(wallet=other_wallet).json()["next_cursor"]
        self.assertIsNotNone(foreign)
        self.deposit(self.wallet, "10.00", 200)
        response = self.history(cursor=foreign)
        self.assertEqual(response.status_code, 200)
        # Every returned entry belongs to the requesting wallet.
        for item in response.json()["results"]:
            self.assertEqual(
                LedgerEntry.objects.get(id=item["id"]).wallet_id, self.wallet.id
            )
