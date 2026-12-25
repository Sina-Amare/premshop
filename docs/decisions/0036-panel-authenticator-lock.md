# ADR-0036 — Panel authenticator code, backup codes and weekly sign-in

**Status:** Accepted · 2026-12-25

**Context.** The operator panel exposes customer details, order controls and stored credentials. With the panel reachable on the internet, a mobile number and password alone leave every record behind one secret.

**Decision.**

- Every staff sign-in requires a 6-digit RFC 6238 TOTP code (HMAC-SHA1, 30-second steps, accepting the previous, current and next step) alongside the mobile number and password on the same login form. Persian digits are accepted. The check is closed by default: a staff account without a key cannot enter, and no setting disables it in any environment.
- Keys live in `StaffTotp` (`apps/accounts/models.py`), one row per staff user. The Base32 secret uses `EncryptedTextField`, so `verify_decrypt` and `reencrypt_fields` cover it automatically, and `last_used_step` blocks replay. Verification runs inside a transaction holding a `select_for_update()` lock on the row, so concurrent requests carrying the same code allow at most one sign-in.
- Ten numbered, digit-only single-use backup codes are stored per staff account as password hashes keyed by slot (`01` through `10`). Because each printed code carries its slot number, verification checks one hash instead of ten, and digits keep the phone's numeric keypad active. `StaffTotp` is never registered in the admin, so a stolen panel session cannot read or replace a key.
- `PanelSignInBackend` (`apps/accounts/backends.py`) marks sessions opened with both password and code. `PanelSite.has_permission` requires it, keeping earlier password-only `ModelBackend` sessions out without an extra session flag.
- Every panel sign-in sets a fixed 7-day expiry timestamp (`request.session.set_expiry(timedelta(days=7))`), so activity during the week never extends the session past seven days.
- Attempt limits per phone (10 in 15 minutes) and per IP (30 in an hour) are spent uniformly across wrong numbers, wrong passwords, wrong codes and accounts without a key, and are cleared only after both password and code succeed. Wrong codes after a valid password also spend a separate per-account budget of 10 tries per 24 hours; anyone without the password cannot spend it. Damaged or unreadable keys fail closed with the same generic login error and log no secret or code.
- `PanelSignInEvent` records staff sign-in outcomes (`signed_in`, `wrong_password`, `wrong_code`, `no_key`, `too_many_tries`) with IP and timestamp, kept for one year and purged by `clean_panel_sign_in_events`. Each closed phone, IP or daily-code window writes at most one `too_many_tries` row so repeated refused posts cannot drown real attempts. Non-staff input is never stored, avoiding mistyped passwords in the username field. Its read-only admin list is restricted to superusers unless `view_panelsigninevent` is granted.
- Successful sign-ins and right-password attempts that fail the second factor (wrong code, no key configured, or unreadable stored key) queue out-of-band alerts through Huey after commit to `OPERATOR_TELEGRAM_CHAT_ID` and `OPERATOR_ALERT_EMAIL` (as protected mail), each stating the exact reason. If both are blank, sign-in proceeds and a warning is logged.
- `manage.py setup_panel_totp <phone>` locks the `User` row before `StaffTotp` (matching sign-in's lock order) and replaces the key via `UPDATE` without reading the old ciphertext, so damaged or lost-key rows can always be recovered. It prints the key and backup codes once, ends all sessions for that account and clears its spent tries.

**Alternatives considered.** *A second screen for the code:* confirms a guessed password before asking for the code and adds intermediate session state. *A third-party TOTP package (`pyotp` or `django-otp`):* adds a dependency and admin screens where ten lines of standard-library `hmac` suffice. *A development flag to skip the code:* risks being copied to production and leaves the real sign-in path untested locally.

**Consequences.** Every staff account needs `setup_panel_totp` run before entering the panel, and existing password-only panel sessions end on deploy. Staff sign in again weekly even while active. Tests posting the login form provision a `StaffTotp` row; tests using `force_login` sign in under `PanelSignInBackend` via `apps/conftest.py`.

**Revisit when** hardware security keys (WebAuthn) or self-service colleague onboarding are required.
