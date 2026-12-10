"""Wallet API serializers.

The wallet creation serializer accepts only owner_name and mobile.
Tenant ownership, initial balance, and status are server-controlled:
tenant comes from request.tenant, and balance/status are non-editable
model fields defaulting to 0 pence and active, so a client body can
never supply them.

The money request serializers below validate only request shape (string
amounts, UUID identifiers). Format and limit rules run in the money
service, where each violation maps to its own documented error code.
"""
import re

from rest_framework import serializers

from wallets.errors import MoneyServiceError
from wallets.models import Wallet

# Exactly 11 ASCII digits beginning with 07.
UK_MOBILE_PATTERN = r"^07[0-9]{9}$"


def format_amount(pence: int) -> str:
    """Render integer pence as an exact GBP amount string.

    balance 1234 becomes "12.34"; 5 becomes "0.05"; 0 becomes "0.00".
    The string form avoids binary floating-point parsing on any client.
    """
    sign = "-" if pence < 0 else ""
    magnitude = -pence if pence < 0 else pence
    return f"{sign}{magnitude // 100}.{magnitude % 100:02d}"


class WalletSerializer(serializers.ModelSerializer):
    # Balance is returned as an exact two-decimal GBP amount string,
    # never a float, so clients cannot parse it as binary floating point.
    balance = serializers.SerializerMethodField()
    # DRF CharFields trim surrounding whitespace before validation by
    # default; mobile numbers must be judged as-sent, so trailing-space
    # input is rejected rather than silently repaired.
    mobile = serializers.CharField(trim_whitespace=False)

    class Meta:
        model = Wallet
        fields = ["id", "owner_name", "mobile", "balance", "status", "created_at"]
        read_only_fields = ["id", "balance", "status", "created_at"]

    def get_balance(self, obj) -> str:
        return format_amount(obj.balance)

    def validate_owner_name(self, value: str) -> str:
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Owner name cannot be blank.")
        return name

    def validate_mobile(self, value: str) -> str:
        # ASCII-only full match on the raw value: any unexpected
        # whitespace (or other characters) is rejected, not stripped and
        # silently repaired. Mobile numbers are canonical data.
        if not re.fullmatch(UK_MOBILE_PATTERN, value):
            raise serializers.ValidationError(
                "Mobile must be 11 digits starting with 07."
            )
        return value


class StrictAmountField(serializers.CharField):
    """Amounts must arrive as JSON strings, never numbers.

    DRF's CharField coerces numeric input to strings (10.5 -> "10.5",
    10 -> "10"). For money that leniency would blur the input contract:
    a JSON float is never an acceptable amount form, so non-string
    input is rejected here with the assessment's invalid_amount code
    and never reaches the money service.
    """

    def to_internal_value(self, data):
        if not isinstance(data, str):
            raise MoneyServiceError(
                "invalid_amount", 'Amount must be a GBP string such as "25.00".'
            )
        return super().to_internal_value(data)


def require_amount(attrs):
    """Serializer-level check: the amount key must be present.

    A missing amount is an invalid monetary amount, so it uses the
    same invalid_amount code as malformed values instead of a generic
    field error.
    """
    if not attrs.get("amount"):
        raise MoneyServiceError(
            "invalid_amount", 'Amount is required as a GBP string such as "25.00".'
        )
    return attrs


class MoneyAmountSerializer(serializers.Serializer):
    """Request body for deposit and withdrawal endpoints.

    The amount must be a GBP amount string; format and limit checks run
    in the money service so each violation maps to its own documented
    error code instead of a generic field error. Missing and mistyped
    amounts map to invalid_amount rather than a generic validation
    error, per the assessment's error-code contract.
    """

    amount = StrictAmountField(required=False, allow_blank=True,
                               trim_whitespace=False)

    def validate(self, attrs):
        return require_amount(attrs)


class TransferSerializer(serializers.Serializer):
    """Request body for the transfer endpoint."""

    source_wallet_id = serializers.UUIDField()
    destination_wallet_id = serializers.UUIDField()
    amount = StrictAmountField(required=False, allow_blank=True,
                               trim_whitespace=False)

    def validate(self, attrs):
        return require_amount(attrs)


class ReversalSerializer(serializers.Serializer):
    """Request body for the deposit reversal endpoint."""

    transaction_id = serializers.UUIDField()
