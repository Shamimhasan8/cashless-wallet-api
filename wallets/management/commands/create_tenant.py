"""Management command to create tenants.

Tenants are operational records, created by operators, not by API
clients; there is deliberately no tenant registration endpoint. The
command validates the organization name and prints the new tenant's
UUID for use in the X-Tenant-ID header.
"""
import uuid

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from wallets.models import Tenant


class Command(BaseCommand):
    help = "Create a tenant and print its UUID."

    def add_arguments(self, parser):
        parser.add_argument("name", type=str, help="Organization name.")

    def handle(self, *args, **options):
        name = (options["name"] or "").strip()
        try:
            tenant = Tenant(name=name)
            tenant.full_clean()
        except ValidationError as exc:
            problems = "; ".join(
                f"{field}: {' '.join(errors)}" for field, errors in exc.message_dict.items()
            )
            raise CommandError(f"Invalid tenant name. {problems}") from exc
        try:
            tenant.save()
        except Exception as exc:
            # IntegrityError (duplicate name) or DB outage surfaces as a
            # plain operator-facing message, never raw database output.
            raise CommandError(f"Could not create tenant: {exc}") from exc
        self.stdout.write(self.style.SUCCESS(str(tenant.id)))
        self.stderr.write(f"Created tenant '{tenant.name}' ({tenant.id}).")
