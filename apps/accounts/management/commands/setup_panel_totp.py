"""Create or replace a staff account's panel authenticator key and backup codes.

Prints the key and ten single-use backup codes once, signs that account out
everywhere, and clears its spent sign-in attempts. Run by the owner directly on
the machine or server — never through an agent, because it prints the key.
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from apps.accounts import totp
from apps.accounts.models import StaffTotp, User
from apps.accounts.validators import normalize_mobile_phone
from apps.core import ratelimit
from apps.core.fields import field_keys


class Command(BaseCommand):
    help = "Create or replace a staff account's TOTP key and backup codes, printed once."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("phone", help="Mobile number of the staff account.")

    def handle(self, *args: Any, **options: Any) -> None:
        raw_phone = str(options["phone"])
        try:
            phone = normalize_mobile_phone(raw_phone)
        except ValidationError as error:
            raise CommandError(f"Invalid mobile number: {error.messages[0]}") from None
        if not phone:
            raise CommandError("A mobile number is required.")

        try:
            field_keys()
        except ImproperlyConfigured as error:
            raise CommandError(str(error)) from None

        with transaction.atomic():
            # Lock the user row first, matching authenticate_panel's lock order (User -> StaffTotp).
            user = User.objects.select_for_update(no_key=True).filter(phone=phone).first()
            if user is None:
                raise CommandError(f"No user found with phone {phone}.")
            if not user.is_staff:
                raise CommandError("That account does not have panel access (is_staff is false).")
            if not user.is_active:
                raise CommandError("That account is inactive.")
            had_key = StaffTotp.objects.filter(user=user).exists()
            secret, backup_codes = totp.provision_for_user(user)
            user.end_sessions()
            ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, phone)
            ratelimit.reset(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(user.pk))
            # Shown before the commit: a failure anywhere above, or of the terminal itself, then
            # leaves the old key and its sessions as they were.
            self._show("Replaced" if had_key else "Created", user, secret, backup_codes)

    def _show(self, action: str, user: User, secret: str, backup_codes: list[str]) -> None:
        label = user.get_username()
        self.stdout.write(f"{action} panel authenticator key for {label}.")
        self.stdout.write("Existing sessions were ended and spent sign-in tries were cleared.")
        self.stdout.write("")
        self.stdout.write("Authenticator app setup (shown once):")
        self.stdout.write(f"  Account:   PremShop ({label})")
        self.stdout.write(f"  Key:       {totp.format_secret(secret)}")
        self.stdout.write("  Type:      Time-based (TOTP), 6 digits, 30 seconds, SHA1")
        self.stdout.write(f"  URI:       {totp.provisioning_uri(secret, label)}")
        self.stdout.write("")
        self.stdout.write("Single-use backup codes (write on paper, shown once):")
        for code in backup_codes:
            self.stdout.write(f"  {code}")
        self.stdout.flush()
