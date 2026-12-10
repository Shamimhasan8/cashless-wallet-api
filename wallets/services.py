"""Transactional money movement services.

Every money operation follows one shape:

1. resolve tenant (done centrally by the middleware before any view),
2. validate the request shape,
3. open one database transaction and claim the tenant-scoped
   Idempotency-Key row,
4. lock every affected wallet row with SELECT ... FOR UPDATE in
   deterministic (UUID) order so opposing transfers cannot deadlock,
5. re-validate wallet state and balances UNDER those locks,
6. append the immutable ledger entries and update wallet balances in
   the same transaction, and
7. store the exact response on the idempotency record before commit.

Because a key claim, the ledger append, and the balance update share
one transaction, any failure rolls everything back: a failed operation
moves no money and consumes no idempotency key. Concurrent duplicates
of the same key serialize on the unique index: the loser's insert
blocks until the winner commits, then fails and replays the winner's
stored response without moving money again.

Money is integer pence throughout; the only accepted request form is a
GBP amount string parsed with integer arithmetic (never binary floats).
"""
import base64
import binascii
import hashlib
import json
import re
import uuid
from datetime import datetime

from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework.exceptions import APIException

from wallets.db import integrity_constraint_name
from wallets.models import IdempotencyRecord, LedgerEntry, Tenant, Wallet, WalletTransaction
from wallets.serializers import format_amount

# --- Monetary limits (integer pence) ------------------------------------
# Minimum amount for every money operation: GBP 1.00.
MIN_AMOUNT_PENCE = 100
# Assessment limit: a single withdrawal may not exceed GBP 5,000.00.
MAX_WITHDRAWAL_PENCE = 500_000
# Overflow guard for deposits and transfers, where the assessment sets
# no explicit maximum: GBP 1,000,000.00 per operation.
MAX_TRANSACTION_PENCE = 100_000_000
# Overflow guard for stored balances: GBP 10^12, far below the 2^63-1
# bigint ceiling, so no integer overflow is reachable even in the
# (structural) worst case of repeated maximum-size operations.
MAX_BALANCE_PENCE = 100_000_000_000_000

# Amounts must be GBP strings: digits with an optional two-decimal part
# ("10", "10.00"). Signs, one-decimal, three-decimal, whitespace,
# exponent, and non-ASCII forms are all rejected before any arithmetic.
# Explicit [0-9] ranges, not \d: Python's \d matches any Unicode decimal
# digit, so "১০.০০" (Bengali digits) would otherwise parse — and int()
# accepts Unicode digits too. ASCII-only keeps the input domain exact.
AMOUNT_PATTERN = re.compile(r"[0-9]+(\.[0-9]{2})?")

# Database constraint names used to translate race losers onto exact
# API errors (see wallets.db.integrity_constraint_name).
IDEMPOTENCY_UNIQUE_CONSTRAINT = "idempotency_record_unique_tenant_key"
REVERSAL_UNIQUE_CONSTRAINT = "ledger_entries_reversal_of_id_key"


class MoneyServiceError(APIException):
    """A money-domain failure rendered as {"error": {code, message}}.

    Raised by services and translated centrally by the DRF exception
    handler in wallets.api, so views never format errors themselves.
    """

    status_code = 400

    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        super().__init__(message)
        if status_code != self.status_code:
            self.status_code = status_code


# --- Request hashing ------------------------------------------------------


def canonical_request_hash(operation: str, data) -> str:
    """Hash the operation and the canonical request body.

    A key reused with a different operation or payload produces a
    different hash and is rejected rather than replayed.
    """
    canonical = json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(f"{operation}|{canonical}".encode("utf-8")).hexdigest()


# --- Amount parsing and validation ---------------------------------------


def parse_amount_pence(raw) -> int:
    """Convert a GBP amount string to integer pence, exactly.

    Accepts only strings matching digits with an optional two-decimal
    part; everything else (floats, numbers, extra decimals, signs,
    whitespace, non-ASCII digits) is rejected before any arithmetic.
    """
    if not isinstance(raw, str):
        raise MoneyServiceError(
            "invalid_amount",
            'Amount must be a GBP string such as "25.00".',
        )
    if not AMOUNT_PATTERN.fullmatch(raw):
        raise MoneyServiceError(
            "invalid_amount",
            'Amount must be a GBP string such as "25.00".',
        )
    pounds, _, pence = raw.partition(".")
    return int(pounds) * 100 + (int(pence) if pence else 0)


def validate_amount(amount_pence: int, *, is_withdrawal: bool) -> None:
    """Enforce the documented monetary limits on integer pence."""
    if amount_pence < MIN_AMOUNT_PENCE:
        raise MoneyServiceError(
            "amount_below_minimum", "The minimum amount is GBP 1.00."
        )
    if is_withdrawal and amount_pence > MAX_WITHDRAWAL_PENCE:
        raise MoneyServiceError(
            "withdrawal_limit_exceeded",
            "A single withdrawal cannot exceed GBP 5,000.00.",
        )
    if amount_pence > MAX_TRANSACTION_PENCE:
        raise MoneyServiceError(
            "amount_too_large",
            "A single operation cannot exceed GBP 1,000,000.00.",
        )


# --- Tenant-scoped access -------------------------------------------------


def wallet_uuid_or_404(value) -> uuid.UUID:
    """Normalize a wallet identifier, mapping malformed input to 404."""
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        raise MoneyServiceError("not_found", "Wallet not found.", 404)


def get_wallet_or_404(tenant: Tenant, wallet_id) -> Wallet:
    """Fetch one wallet inside the tenant, or raise a 404 domain error.

    Cross-tenant wallet identifiers are indistinguishable from
    nonexistent ones: both raise not_found.
    """
    wallet_id = wallet_uuid_or_404(wallet_id)
    try:
        return Wallet.objects.get(tenant=tenant, id=wallet_id)
    except Wallet.DoesNotExist:
        raise MoneyServiceError("not_found", "Wallet not found.", 404)


def lock_wallets(tenant: Tenant, wallet_ids) -> dict:
    """SELECT ... FOR UPDATE the given wallets in deterministic order.

    Ordering by primary key means two concurrent transfers touching
    the same wallet pair lock rows in the same order, so they queue
    instead of deadlocking. Validation must run after this call so
    every check sees committed, lock-protected state.
    """
    ids = sorted({wallet_uuid_or_404(w) for w in wallet_ids})
    rows = (
        Wallet.objects.select_for_update()
        .filter(tenant=tenant, id__in=ids)
        .order_by("id")
    )
    locked = {row.id: row for row in rows}
    if len(locked) != len(ids):
        # A wallet is missing from this tenant: nonexistent and
        # cross-tenant identifiers get the same response.
        raise MoneyServiceError("not_found", "Wallet not found.", 404)
    return locked


# --- Idempotency core ------------------------------------------------------


def _replay(record: IdempotencyRecord, request_hash: str):
    """Return the stored response of an already-processed request.

    Replays never move money: the caller receives the exact stored
    response body and status. A different payload under the same key
    is a client bug and is rejected.
    """
    if record.request_hash != request_hash:
        raise MoneyServiceError(
            "idempotency_key_conflict",
            "This idempotency key was already used with a different request.",
        )
    if record.response_status is None:
        # Unreachable in practice: records only commit together with a
        # stored response. Guarding keeps the API honest if that ever
        # changes.
        raise MoneyServiceError("server_error", "Internal server error.", 500)
    return record.response_status, record.response_body


def _load_record(tenant: Tenant, key: str):
    return IdempotencyRecord.objects.filter(tenant=tenant, key=key).first()


def run_money_operation(operation, tenant, idempotency_key, request_hash, action):
    """Execute one idempotent money operation.

    action() must perform the locked, validated ledger work inside the
    open transaction and return (status_code, body_dict). The returned
    body is either a live dict (first execution) or the exact stored
    JSON text of the original response (replay); views branch on type.
    """
    existing = _load_record(tenant, idempotency_key)
    if existing is not None:
        # Sequential retry of a completed operation: replay, no money moves.
        return _replay(existing, request_hash)

    try:
        with transaction.atomic():
            record = IdempotencyRecord.objects.create(
                tenant=tenant,
                key=idempotency_key,
                operation=operation,
                request_hash=request_hash,
            )
            status_code, body = action()
            record.response_status = status_code
            record.response_body = json.dumps(
                body, separators=(",", ":"), ensure_ascii=True
            )
            record.save(update_fields=["response_status", "response_body"])
            return status_code, body
    except IntegrityError as exc:
        constraint = integrity_constraint_name(exc)
        if constraint == IDEMPOTENCY_UNIQUE_CONSTRAINT:
            # A concurrent duplicate of this key committed first: our
            # whole transaction rolled back, so replay the winner's
            # stored response without moving money.
            winner = _load_record(tenant, idempotency_key)
            if winner is None:
                raise
            return _replay(winner, request_hash)
        if constraint == REVERSAL_UNIQUE_CONSTRAINT:
            # Two concurrent reversals of the same deposit slipped past
            # the application check: the database still allows only one.
            raise MoneyServiceError(
                "transaction_already_reversed",
                "That deposit has already been reversed.",
                409,
            )
        raise


# --- Ledger helpers --------------------------------------------------------


def iso_z(moment) -> str:
    """UTC timestamp in the same form the wallet endpoints render:
    ISO 8601 with a Z suffix, never a mixed +00:00 suffix."""
    return moment.isoformat().replace("+00:00", "Z")


def _append_entry(txn, wallet, entry_type, amount, balance_after, reversal_of=None):
    return LedgerEntry.objects.create(
        transaction=txn,
        wallet=wallet,
        type=entry_type,
        amount=amount,
        balance_after=balance_after,
        reversal_of=reversal_of,
    )


def _require_active(wallet: Wallet) -> None:
    """Frozen wallets cannot send funds; they can still receive."""
    if wallet.status != Wallet.Status.ACTIVE:
        raise MoneyServiceError(
            "wallet_frozen",
            "Wallet is frozen; operations that remove funds are not allowed.",
        )


def _apply_new_balance(wallet: Wallet, new_balance: int) -> None:
    wallet.balance = new_balance
    wallet.save(update_fields=["balance"])


# --- Money operations ------------------------------------------------------


def deposit(tenant, wallet_id, amount_raw, idempotency_key, request_hash):
    """Credit a wallet. Frozen wallets may receive deposits."""

    def action():
        amount = parse_amount_pence(amount_raw)
        validate_amount(amount, is_withdrawal=False)
        wallet_key = wallet_uuid_or_404(wallet_id)
        wallet = lock_wallets(tenant, [wallet_key])[wallet_key]
        new_balance = wallet.balance + amount
        if new_balance > MAX_BALANCE_PENCE:
            raise MoneyServiceError(
                "wallet_balance_limit_exceeded",
                "The wallet balance limit would be exceeded.",
            )
        txn = WalletTransaction.objects.create(
            tenant=tenant, type=WalletTransaction.Type.DEPOSIT
        )
        _append_entry(txn, wallet, LedgerEntry.Type.DEPOSIT, amount, new_balance)
        _apply_new_balance(wallet, new_balance)
        return 201, {
            "id": str(txn.id),
            "type": txn.type,
            "amount": format_amount(amount),
            "wallet_id": str(wallet.id),
            "wallet_balance": format_amount(new_balance),
            "status": "completed",
            "created_at": iso_z(txn.created_at),
        }

    return run_money_operation(
        "deposit", tenant, idempotency_key, request_hash, action
    )


def withdraw(tenant, wallet_id, amount_raw, idempotency_key, request_hash):
    """Debit an active wallet with sufficient funds."""

    def action():
        amount = parse_amount_pence(amount_raw)
        validate_amount(amount, is_withdrawal=True)
        wallet_key = wallet_uuid_or_404(wallet_id)
        wallet = lock_wallets(tenant, [wallet_key])[wallet_key]
        _require_active(wallet)
        if wallet.balance < amount:
            raise MoneyServiceError("insufficient_funds", "Insufficient funds.")
        new_balance = wallet.balance - amount
        txn = WalletTransaction.objects.create(
            tenant=tenant, type=WalletTransaction.Type.WITHDRAWAL
        )
        _append_entry(
            txn, wallet, LedgerEntry.Type.WITHDRAWAL, -amount, new_balance
        )
        _apply_new_balance(wallet, new_balance)
        return 201, {
            "id": str(txn.id),
            "type": txn.type,
            "amount": format_amount(amount),
            "wallet_id": str(wallet.id),
            "wallet_balance": format_amount(new_balance),
            "status": "completed",
            "created_at": iso_z(txn.created_at),
        }

    return run_money_operation(
        "withdrawal", tenant, idempotency_key, request_hash, action
    )


def transfer(
    tenant, source_wallet_id, destination_wallet_id, amount_raw,
    idempotency_key, request_hash,
):
    """Move funds between two wallets of the same tenant.

    Creates exactly two linked ledger entries (transfer_out on the
    source, transfer_in on the destination) under one transaction row.
    A frozen source is rejected; a frozen destination may receive.
    """

    def action():
        source_id = wallet_uuid_or_404(source_wallet_id)
        destination_id = wallet_uuid_or_404(destination_wallet_id)
        if source_id == destination_id:
            raise MoneyServiceError(
                "self_transfer_not_allowed",
                "Source and destination wallets must be different.",
            )
        amount = parse_amount_pence(amount_raw)
        validate_amount(amount, is_withdrawal=False)
        locked = lock_wallets(tenant, [source_id, destination_id])
        source = locked[source_id]
        destination = locked[destination_id]
        _require_active(source)
        if source.balance < amount:
            raise MoneyServiceError("insufficient_funds", "Insufficient funds.")
        new_source_balance = source.balance - amount
        new_destination_balance = destination.balance + amount
        if new_destination_balance > MAX_BALANCE_PENCE:
            raise MoneyServiceError(
                "wallet_balance_limit_exceeded",
                "The wallet balance limit would be exceeded.",
            )
        txn = WalletTransaction.objects.create(
            tenant=tenant, type=WalletTransaction.Type.TRANSFER
        )
        _append_entry(
            txn, source, LedgerEntry.Type.TRANSFER_OUT, -amount, new_source_balance
        )
        _append_entry(
            txn, destination, LedgerEntry.Type.TRANSFER_IN, amount,
            new_destination_balance,
        )
        _apply_new_balance(source, new_source_balance)
        _apply_new_balance(destination, new_destination_balance)
        return 201, {
            "id": str(txn.id),
            "type": txn.type,
            "amount": format_amount(amount),
            "source_wallet_id": str(source.id),
            "destination_wallet_id": str(destination.id),
            "source_balance": format_amount(new_source_balance),
            "destination_balance": format_amount(new_destination_balance),
            "status": "completed",
            "created_at": iso_z(txn.created_at),
        }

    return run_money_operation(
        "transfer", tenant, idempotency_key, request_hash, action
    )


def reverse_deposit(tenant, wallet_id, transaction_id, idempotency_key, request_hash):
    """Compensate a deposit with a new reversal entry.

    Only deposits may be reversed, in full. The reversal entry points
    at the original deposit entry through the unique reversal_of
    reference, so the database prevents a second reversal even if the
    pre-lock check were bypassed. Frozen wallets and wallets whose
    remaining balance is lower than the deposit are rejected.
    """

    def action():
        wallet_key = wallet_uuid_or_404(wallet_id)
        wallet = lock_wallets(tenant, [wallet_key])[wallet_key]
        try:
            original_txn = WalletTransaction.objects.get(
                id=uuid.UUID(str(transaction_id)), tenant=tenant
            )
        except (WalletTransaction.DoesNotExist, ValueError):
            raise MoneyServiceError("not_found", "Transaction not found.", 404)
        if original_txn.type != WalletTransaction.Type.DEPOSIT:
            raise MoneyServiceError(
                "invalid_reversal_target",
                "Only deposit transactions can be reversed.",
            )
        original_entry = original_txn.entries.get()
        if original_entry.wallet_id != wallet.id:
            raise MoneyServiceError(
                "invalid_reversal_target",
                "That deposit belongs to a different wallet.",
            )
        if LedgerEntry.objects.filter(reversal_of=original_entry).exists():
            raise MoneyServiceError(
                "transaction_already_reversed",
                "That deposit has already been reversed.",
                409,
            )
        _require_active(wallet)
        if wallet.balance < original_entry.amount:
            raise MoneyServiceError(
                "insufficient_funds",
                "Wallet balance is lower than the deposit to reverse.",
            )
        new_balance = wallet.balance - original_entry.amount
        txn = WalletTransaction.objects.create(
            tenant=tenant, type=WalletTransaction.Type.DEPOSIT_REVERSAL
        )
        _append_entry(
            txn, wallet, LedgerEntry.Type.DEPOSIT_REVERSAL,
            -original_entry.amount, new_balance, reversal_of=original_entry,
        )
        _apply_new_balance(wallet, new_balance)
        return 201, {
            "id": str(txn.id),
            "type": txn.type,
            "amount": format_amount(original_entry.amount),
            "reverses_transaction_id": str(original_txn.id),
            "wallet_id": str(wallet.id),
            "wallet_balance": format_amount(new_balance),
            "status": "completed",
            "created_at": iso_z(txn.created_at),
        }

    return run_money_operation(
        "reversal", tenant, idempotency_key, request_hash, action
    )


# --- Status transitions -----------------------------------------------------


def freeze(tenant, wallet_id) -> Wallet:
    """Freeze a wallet. Repeated freezes are idempotent state changes."""
    with transaction.atomic():
        wallet_key = wallet_uuid_or_404(wallet_id)
        wallet = lock_wallets(tenant, [wallet_key])[wallet_key]
        if wallet.status != Wallet.Status.FROZEN:
            wallet.status = Wallet.Status.FROZEN
            wallet.save(update_fields=["status"])
    return wallet


def unfreeze(tenant, wallet_id) -> Wallet:
    """Unfreeze a wallet. Repeated unfreezes are idempotent state changes."""
    with transaction.atomic():
        wallet_key = wallet_uuid_or_404(wallet_id)
        wallet = lock_wallets(tenant, [wallet_key])[wallet_key]
        if wallet.status != Wallet.Status.ACTIVE:
            wallet.status = Wallet.Status.ACTIVE
            wallet.save(update_fields=["status"])
    return wallet


# --- Wallet transaction history ---------------------------------------------

# Assessment requirement: 20 entries per page, newest first.
HISTORY_PAGE_SIZE = 20

# Stable newest-first ordering: created_at descending with the entry id
# (unique) as the deterministic tie-break, so entries sharing one
# timestamp have a fixed page position and cursors never skip or repeat.
HISTORY_ORDERING = ("-created_at", "-id")


def encode_cursor(entry: LedgerEntry) -> str:
    """Opaque cursor pointing at the last entry of the current page."""
    payload = json.dumps(
        [entry.created_at.isoformat(), str(entry.id)], separators=(",", ":")
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_cursor(token: str):
    """Return (created_at, entry_id) for a cursor token, or raise 400.

    Any tampering (bad base64, wrong JSON shape, unparsable timestamp
    or id) surfaces as invalid_cursor, never as a server error.
    """
    try:
        timestamp_raw, entry_id_raw = json.loads(
            base64.urlsafe_b64decode(token.encode("ascii"))
        )
        created_at = datetime.fromisoformat(timestamp_raw)
        entry_id = uuid.UUID(str(entry_id_raw))
    except (ValueError, TypeError, AttributeError, KeyError, binascii.Error):
        raise MoneyServiceError("invalid_cursor", "The cursor is invalid.")
    return created_at, entry_id


def list_wallet_entries(tenant, wallet_id, cursor_token=None) -> dict:
    """One page of a wallet's ledger entries, newest first.

    The wallet is resolved through the same tenant-scoped access as
    every other operation, so cross-tenant history reads 404 exactly
    like wallet retrieval.
    """
    wallet = get_wallet_or_404(tenant, wallet_id)
    entries = wallet.entries.order_by(*HISTORY_ORDERING)
    if cursor_token:
        created_at, entry_id = decode_cursor(cursor_token)
        entries = entries.filter(
            Q(created_at__lt=created_at)
            | Q(created_at=created_at, id__lt=entry_id)
        )
    page = list(entries[: HISTORY_PAGE_SIZE + 1])
    has_next = len(page) > HISTORY_PAGE_SIZE
    results = page[:HISTORY_PAGE_SIZE]
    next_cursor = encode_cursor(results[-1]) if (has_next and results) else None
    return {
        "results": [
            {
                "id": str(entry.id),
                "transaction_id": str(entry.transaction_id),
                "type": entry.type,
                # Signed GBP amount: debits negative, ledger truth.
                "amount": format_amount(entry.amount),
                "balance_after": format_amount(entry.balance_after),
                "reverses_entry_id": (
                    str(entry.reversal_of_id) if entry.reversal_of_id else None
                ),
                "created_at": iso_z(entry.created_at),
            }
            for entry in results
        ],
        "next_cursor": next_cursor,
    }
