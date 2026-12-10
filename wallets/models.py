"""Wallet domain models and their database constraints.

Money is stored as integer pence (minor units), never binary floating
point. Serialization converts pence to a two-decimal GBP amount string;
see README "Money representation" for the design reasoning.
"""
import uuid

from django.db import models


class Tenant(models.Model):
    """An organization operating wallets under one tenant identifier."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tenants"
        verbose_name = "tenant"
        verbose_name_plural = "tenants"

    def __str__(self):
        return self.name


class Wallet(models.Model):
    """A GBP wallet owned by a person within a single tenant."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        FROZEN = "frozen", "Frozen"

    # Money as integer pence: exact storage, no binary floating point.
    PENCE = "pence"
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="wallets",
        editable=False,
    )
    owner_name = models.CharField(max_length=120)
    # UK mobile numbers: 11 ASCII digits starting with 07.
    mobile = models.CharField(max_length=11)
    balance = models.BigIntegerField(
        default=0,
        editable=False,
        help_text="Balance in integer pence (GBP minor units).",
    )
    status = models.CharField(
        max_length=6,
        choices=Status.choices,
        default=Status.ACTIVE,
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wallets"
        constraints = [
            # Same mobile may exist under different tenants, never twice
            # in one tenant. Enforced by the database, not only serializers,
            # so concurrent inserts cannot create duplicates.
            models.UniqueConstraint(
                fields=["tenant", "mobile"],
                name="wallet_unique_mobile_per_tenant",
            ),
            # Solvency: a wallet balance can never be negative.
            models.CheckConstraint(
                condition=models.Q(balance__gte=0),
                name="wallet_balance_nonnegative",
            ),
            # Canonical UK mobile format at the storage boundary: exactly 11
            # ASCII digits starting with "07". The Postgres bracket-range
            # [0-9] excludes Unicode digits such as Bengali numerals.
            models.CheckConstraint(
                condition=models.Q(mobile__regex=r"^07[0-9]{9}$"),
                name="wallet_mobile_uk_format",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["active", "frozen"]),
                name="wallet_status_domain",
            ),
        ]
        indexes = [
            models.Index(fields=["tenant", "status"], name="wallet_tenant_status"),
        ]

    def __str__(self):
        return f"{self.owner_name} ({self.mobile}) [{self.tenant.name}]"


class WalletTransaction(models.Model):
    """One money operation initiated by a caller.

    Every operation creates exactly one row here: deposits, withdrawals,
    and deposit reversals attach a single ledger entry; transfers attach
    two linked entries (out on the source wallet, in on the destination
    wallet). The type records the operation requested, which can differ
    from the entry types it produces.
    """

    class Type(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        WITHDRAWAL = "withdrawal", "Withdrawal"
        TRANSFER = "transfer", "Transfer"
        DEPOSIT_REVERSAL = "deposit_reversal", "Deposit reversal"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="transactions",
        editable=False,
    )
    type = models.CharField(
        max_length=20,
        choices=Type.choices,
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wallet_transactions"
        verbose_name = "wallet transaction"
        verbose_name_plural = "wallet transactions"

    def __str__(self):
        return f"{self.type} transaction {self.id}"


class LedgerEntry(models.Model):
    """An immutable append-only record of one balance change on one wallet.

    Amounts are signed integer pence: positive entries credit the wallet
    (deposit, transfer in), negative entries debit it (withdrawal,
    transfer out, deposit reversal). The wallet's stored balance always
    equals the sum of its entries; manage.py verify_ledger recomputes and
    checks this.

    Rows are never updated or deleted. Application code only INSERTs,
    and a database trigger additionally blocks UPDATE and DELETE so the
    invariant survives every code path (see the migration that creates
    the trigger). A reversal points at the deposit entry it compensates
    through a unique reference, so the database itself prevents a
    second reversal of the same deposit.
    """

    class Type(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        WITHDRAWAL = "withdrawal", "Withdrawal"
        TRANSFER_OUT = "transfer_out", "Transfer out"
        TRANSFER_IN = "transfer_in", "Transfer in"
        DEPOSIT_REVERSAL = "deposit_reversal", "Deposit reversal"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    transaction = models.ForeignKey(
        WalletTransaction,
        on_delete=models.PROTECT,
        related_name="entries",
        editable=False,
    )
    wallet = models.ForeignKey(
        Wallet,
        on_delete=models.PROTECT,
        related_name="entries",
        editable=False,
    )
    type = models.CharField(max_length=20, choices=Type.choices, editable=False)
    # Signed pence; never zero. A debit is negative, a credit positive.
    amount = models.BigIntegerField(editable=False)
    # Wallet balance in pence immediately after this entry applied.
    balance_after = models.BigIntegerField(editable=False)
    # Set only on deposit-reversal entries: the deposit entry being
    # compensated. UNIQUE at the database, enforcing at most one
    # reversal per deposit even under concurrent attempts.
    reversal_of = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversal",
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ledger_entries"
        verbose_name = "ledger entry"
        verbose_name_plural = "ledger entries"
        constraints = [
            # Zero-pence entries are never valid: the minimum amount is
            # GBP 1.00 and no operation can produce a zero change.
            models.CheckConstraint(
                condition=models.Q(amount__gt=0) | models.Q(amount__lt=0),
                name="ledger_entry_amount_nonzero",
            ),
            # The running balance chain can never go negative; the wallet
            # table enforces the same on current balances.
            models.CheckConstraint(
                condition=models.Q(balance_after__gte=0),
                name="ledger_entry_balance_nonnegative",
            ),
        ]
        indexes = [
            # Serves wallet history ordered newest-first with the
            # deterministic id tie-break used by cursor pagination.
            models.Index(
                fields=["wallet", "created_at", "id"],
                name="ledger_entry_wallet_time",
            ),
        ]

    def __str__(self):
        return f"{self.type} {self.amount} pence on wallet {self.wallet_id}"


class IdempotencyRecord(models.Model):
    """Stored outcome of one money operation processed for a tenant.

    The Idempotency-Key request header scopes retry safety: within a
    tenant, a key can be claimed by exactly one request because of the
    composite UNIQUE constraint on (tenant, key). Concurrent duplicates
    serialize on that index in the database - the loser's insert blocks
    until the winner commits, then fails and replays the stored response.

    Only successful operations persist a record (together with their
    exact response); failures roll the record back, so a key is never
    consumed by an unsuccessful operation and the caller may safely
    retry with the same key. Records are retained for the lifetime of
    the database in this assessment scope.
    """

    class Operation(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        WITHDRAWAL = "withdrawal", "Withdrawal"
        TRANSFER = "transfer", "Transfer"
        REVERSAL = "reversal", "Deposit reversal"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="idempotency_records",
        editable=False,
    )
    key = models.CharField(max_length=255)
    operation = models.CharField(
        max_length=20,
        choices=Operation.choices,
        editable=False,
    )
    # SHA-256 hex digest of the complete semantic request identity:
    # the operation, the normalized target resource UUIDs (wallets, and
    # the original transaction for reversals), and the canonical
    # payload. A key reused with any different request is rejected as
    # a conflict, never replayed. See services.canonical_request_hash.
    request_hash = models.CharField(max_length=64, editable=False)
    response_status = models.PositiveSmallIntegerField(null=True, editable=False)
    # Exact serialized JSON response body for byte-identical replay.
    response_body = models.TextField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "idempotency_records"
        verbose_name = "idempotency record"
        verbose_name_plural = "idempotency records"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "key"],
                name="idempotency_record_unique_tenant_key",
            ),
        ]

    def __str__(self):
        return f"{self.operation} idempotency key {self.key} [{self.tenant.name}]"
