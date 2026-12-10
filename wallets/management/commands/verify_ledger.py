"""Recompute wallet balances from the immutable ledger and report
mismatches.

The ledger is the source of truth: a wallet's stored balance must
equal the sum of its entries, and each entry's balance_after must
match the running sum at that point. The command re-derives both from
ledger entries alone and also verifies structural invariants: every
transfer transaction carries exactly two entries that net to zero,
and every reversal entry mirrors the deposit entry it references.

Reports every problem to stderr and exits non-zero on any mismatch,
so CI or an operator cron can fail loudly on drift. It never repairs
data: reconciliation reports, humans decide.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Sum

from wallets.models import LedgerEntry, Wallet, WalletTransaction


class Command(BaseCommand):
    help = (
        "Verify stored wallet balances and ledger structure against "
        "recomputed ledger truth; report every mismatch."
    )

    def handle(self, *args, **options):
        problems = []

        wallets = list(Wallet.objects.order_by("id"))
        entry_total = 0
        for wallet in wallets:
            running_total = 0
            chain_reported = False
            entries = wallet.entries.order_by("created_at", "id")
            for entry in entries.iterator():
                entry_total += 1
                running_total += entry.amount
                if not chain_reported and running_total != entry.balance_after:
                    problems.append(
                        f"wallet {wallet.id}: entry {entry.id} states "
                        f"balance_after {entry.balance_after} pence but the "
                        f"running ledger total is {running_total} pence"
                    )
                    chain_reported = True
            if running_total != wallet.balance:
                problems.append(
                    f"wallet {wallet.id} ({wallet.mobile}): stored balance "
                    f"{wallet.balance} pence but the ledger recomputes "
                    f"{running_total} pence"
                )

        transfers = WalletTransaction.objects.filter(
            type=WalletTransaction.Type.TRANSFER
        ).annotate(entry_count=Count("entries"), net=Sum("entries__amount"))
        transfer_count = 0
        for txn in transfers:
            transfer_count += 1
            if txn.entry_count != 2 or (txn.net or 0) != 0:
                problems.append(
                    f"transfer transaction {txn.id}: expected exactly two "
                    f"balancing entries, found {txn.entry_count} netting "
                    f"{txn.net or 0} pence"
                )

        reversals = LedgerEntry.objects.filter(
            reversal_of__isnull=False
        ).select_related("reversal_of")
        reversal_count = 0
        for entry in reversals:
            reversal_count += 1
            original = entry.reversal_of
            if (
                original.type != LedgerEntry.Type.DEPOSIT
                or original.wallet_id != entry.wallet_id
                or entry.amount != -original.amount
            ):
                problems.append(
                    f"reversal entry {entry.id} does not mirror deposit "
                    f"entry {original.id}"
                )

        if problems:
            for problem in problems:
                self.stderr.write(self.style.ERROR(problem))
            raise CommandError(
                f"Ledger verification failed with {len(problems)} "
                f"problem(s)."
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Ledger verification passed: {len(wallets)} wallet(s), "
                f"{entry_total} ledger entr"
                f"{'y' if entry_total == 1 else 'ies'}, "
                f"{transfer_count} transfer transaction(s), "
                f"{reversal_count} reversal(s), no mismatches."
            )
        )
