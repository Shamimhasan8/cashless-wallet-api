"""Wallet API serializers.

The wallet creation serializer accepts only owner_name and mobile.
Tenant ownership, initial balance, and status are server-controlled:
tenant comes from request.tenant, and balance/status are non-editable
model fields defaulting to 0 pence and active, so a client body can
never supply them.
"""
import re

from rest_framework import serializers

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
