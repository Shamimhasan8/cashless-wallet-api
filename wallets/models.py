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
