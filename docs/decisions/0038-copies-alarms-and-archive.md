# ADR-0038 — What leaves the server: copies, alarms, and the image it starts from

**Status:** Accepted · 2026-12-25

**Context.** The shop starts on one rented server, which may reach neither Docker Hub nor Telegram by itself. A backup beside its database is lost with it, nobody hears when a shop stops, and a hole may be published long after the merge.

**Decision.**

*Copies.* `scripts/offsite.py copy`, after each hourly backup, sends that backup and the uploads to another company's object storage.

- restic encrypts and checks them on the server. It runs from its own image, a service of `deploy/compose.yaml` that only the script starts, so one line pins it and it comes with the other images.
- The environment file is never in a copy. Whoever has the storage has neither the copies' password nor the field key.
- The password and the storage's keys are blank in the site's own containers, which never need them.
- 48 hourly, 14 daily, 8 weekly and 6 monthly copies stay. Deleted account details live on in a copy for up to six months, encrypted twice.
- It has a lock and a record of its own: neither a deploy nor the next backup waits for a slow upload. The record holds the time of the backup, not of the upload, so an old backup sent again counts as old.

*Alarms.* `scripts/alarm.py`, every five minutes, tells a monitor outside "all is well", or each fault in plain words. The monitor also raises the alarm when it hears nothing, which is the only sign a dead server gives.

- It looks from the outside where it can: at both addresses by name, over their certificates. Whether the workers work is asked of `manage.py check_automatic_work`, which reads what the panel's first page reads.
- A fault has to last a minute, so a deploy raises none.
- No message holds a customer, an address of the site or the panel's path: the monitor belongs to somebody else.

*The archive.* CI packs the tested image with the others the stack runs (`deploy/pack.sh`), rehearses a deploy, a rollback and a restore from that file, and keeps it for 30 days when the commit is on `main`. `scripts/deploy.py deploy --load` takes it. A pull request packs and rehearses and leaves nothing.

*Known holes.* A weekly run audits the Python and npm packages and scans the images of the last archive for serious holes that have a fix (`deploy/scan.sh`). The scanner is pinned by digest and gets the images and nothing else. A hole that can wait is written in `deploy/accepted-holes.yaml` with its reason and its last day; after that day the run fails again.

- Redis and nginx moved from Alpine to Debian images, which are built again with every fix to the system in them.
- The shop's own image no longer carries pip, which it never used.

**Alternatives.** *`pg_dump` piped to `openssl` and an upload client:* the retention, the check of what the storage holds and the uploads' unchanged files would be ours to write. *Object lock at the storage:* it stops a stolen key from deleting copies, and restic then cannot drop old ones; the provider has to be known first. *A monitor that only opens the shop's page:* it cannot see a stopped worker, a full disk or copies that no longer leave. *Alerts by the shop's own Telegram worker:* it is one of the things that stop. *A registry the server can reach:* one more account and secret on the server, for a file moved once a release. *The scan in every pull request:* a hole published overnight would stop unrelated work.

**Consequences.** The offline escrow of [ADR-0007](0007-credential-encryption-key-escrow-retention.md) holds the storage's four lines as well; without the password no copy opens. The storage's own versioning, where it has it, is worth turning on: a key that may write may also delete. The archive is public like the repository, and it holds no secret. GitHub stops a schedule in a public repository that saw no commit for 60 days.

**Revisit when** the shop has a second server, or the storage offers locks that restic can live with.
