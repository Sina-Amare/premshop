# ADR-0015 — Error tracking: sentry-sdk reporting to self-hosted GlitchTip

**Status:** Accepted · 2026-09-01

**Context:** Production errors must be visible without customer complaints, but sentry.io is unreachable for the operator (US SaaS, Iran access), and any foreign error service both risks account closure and receives whatever the app sends it.

**Decision:** The app uses the standard `sentry-sdk` with hard scrubbing (`send_default_pii=False`, no request bodies, a tested `before_send` scrubber for credential/token keys, delivery-link URL truncation). The backend is **self-hosted GlitchTip** — open source, Sentry-SDK-compatible — running as one more container on the VPS from the soft deploy. Before the server exists, the SDK no-ops with an empty DSN.

**Alternatives considered:** sentry.io (unreachable); hosted GlitchTip free tier (same reachability class of risk); self-hosted Sentry (operationally enormous); no tracking (invisible production failures).

**Consequences:** No foreign account, no blocks, dashboard reachable exactly where the site is. Known limitation: the tracker shares the VPS's fate — the *external* dead-man/uptime monitor is a separate concern whose provider must also be chosen for operator reachability.

**Amendment — 2027-01-01: a crash is told in the operator's channel.** GlitchTip never ran: it asks about 512 MB of a 4 GB server and a place nobody looks at every day, so a crash reached nobody. In production a handler on the loggers of Django's requests and of Huey (`apps/core/crash_alert.py`) now queues one Telegram message to the operator: the page's name or «کار خودکار», the kind of error, the line of our code and the time. Never the address, a value or the error's own text, which can hold what a customer typed. The same error of the same page speaks once in six hours and the whole shop five times an hour. A message that can't leave is tried for a day; one that may have arrived is not sent again. The traceback stays in the server's log, which the next deploy removes. It sees no page that hangs, no error in a visitor's browser, and nothing while Redis or the worker is down: those are `scripts/alarm.py`'s. `SENTRY_DSN` still works for whoever sets it.
