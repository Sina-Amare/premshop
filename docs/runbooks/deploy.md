# Deploy

`scripts/deploy.py deploy` backs up the database, migrates with the new image, checks that the encryption key reads the stored values, switches `web`, `worker` and `supplier-worker` behind nginx's maintenance page, waits for `/healthz`, and checks that each worker runs without restarts or tracebacks. On failure it returns to the prior image and exits 1. Migrations only add, so rollbacks never down-migrate as long as each migration follows the rule below. CI rehearses this via `deploy/rehearse.sh`.

## Once per server

The script runs with the server's own `python3` and needs nothing installed beyond Docker. It reads four settings, as flags or from the environment:

| Setting | Holds |
|---|---|
| `PREMSHOP_ENV_FILE` | the environment file with every secret, readable by root alone ([development](../development.md#production-image) lists what it needs) |
| `PREMSHOP_STATE_FILE` | the record of the image running now and the one before it; the script writes it, nobody edits it |
| `PREMSHOP_BACKUP_DIR` | where each deploy's database backup goes, one `premshop-<time>.dump` per deploy, readable by its owner alone; `python3 scripts/deploy.py backup` writes one at any time |
| `PREMSHOP_HEALTH_URL` | the address of `/healthz` the script checks, on a host `ALLOWED_HOSTS` accepts |

After the first deploy, make the panel's first account: `manage.py createsuperuser` in the `web` service, with a long random password and never with `--noinput`, which skips the password rules. `manage.py changepassword <number>` replaces a forgotten one and ends that account's sign-ins.

Keep every image the state file names: `docker image prune` would remove the one a failed deploy returns to.

## Migrations the previous image survives

A failed deploy and a rollback both run the previous image on the schema the new one left, so every migration has to keep that image working. Nothing checks this yet; the review of the change that adds the migration does:

- A new column is nullable, or carries a database default (`db_default`). `AddField` with `default=` fills the existing rows and then drops the database default, so the previous image's inserts, which never name the column, would fail.
- Nothing is renamed or dropped in the deploy that stops using it. The code stops reading it first; a later deploy, once no image that reads it can return, renames or drops it.

## Each deploy

1. Take the hosting provider's snapshot of the server.
2. Find the commit: a green run of `main` in CI. Its image is `premshop:<commit>` with the full 40-character hash, the value `/healthz` reports.
3. Put the checkout on that commit, so the compose file and nginx configuration match the image: `git fetch` then `git checkout <commit>`. The deploy tests `deploy/nginx/` with `nginx -t` before anything else and reloads nginx after the switch, so a changed file takes effect with it.
4. Run `python3 scripts/deploy.py deploy premshop:<commit>`, adding `--load <archive>` when the image comes as a file, not by a pull.
5. Read the lines it prints, each starting `deploy:`. A deploy that worked ends with `premshop:<commit> is running and healthy` and status 0, and names the backup it took.
6. Copy that backup off the server.

## When it stops

- **`another command holds`**: nothing changed. A deploy, rollback or restore is already running: wait for it to end.
- **`changes the db or redis service`**: nothing changed. The compose file defines the database or Redis differently from the containers running, and a deploy never recreates either: see "Changing db or redis" below.
- **`the backup came out empty, cut short or not a pg_dump archive`**: nothing changed. The database container is down or refused `pg_dump`, or the disk is full: `docker compose ps db`, then its logs, and `df -h`.
- **`nginx refuses the files in deploy/nginx/`**: nothing changed, and the old image still serves under nginx's old configuration. A rollback and a restore test the files too. Put the checkout back on the running image's commit at once, since nginx would read the refused files at its next restart, then fix the file on `main` and deploy that commit.
- **`stopped: ... migrate --noinput exited with 1`**: nothing switched, and the old image is still serving. A migration that failed part way leaves the tables it already added, which the old image ignores.
- **`the encryption key does not read every stored value`**: nothing switched, and the old image is still serving. The lines above name the values. `Field encryption key <id> is missing`: put that key back in the environment file, after a rotation in `FIELD_ENCRYPTION_KEY_FALLBACKS`. `Cannot decrypt encrypted field`: a damaged value, to repair from a backup.
- **`returning to premshop:<old>` then `back on premshop:<old>`**: the new image failed its health check and the site is back on the old one; the status is 1. The last `/healthz` answer, or the worker's state, is printed. Read the new image's logs before trying again.
- **`is not healthy either`**: neither image answers, and visitors see the maintenance page. The cause is usually outside the image: the database, Redis or the environment file. Follow "When the return fails" in [rollback.md](rollback.md).
- **Interrupted**: run the same deploy again. The state file changes only after a health check passes, so it still names the image that ran before, and `rollback` would go one release further back.

## Changing db or redis

A change to the `db` or `redis` service in `deploy/compose.yaml` (a new Postgres version, a new setting) is made by hand, because recreating the database on its old data directory may leave it unable to start:

1. Take the provider's snapshot of the server and a backup ([restore.md](restore.md), step 1).
2. A new major version of Postgres cannot read the old data directory: restore that backup into a new volume with the new compose file ([restore.md](restore.md)).
3. Any other change: `docker compose up --detach --wait db redis` recreates both on their volumes. Check that `docker compose ps` shows them healthy and that `/healthz` answers, then run the deploy.

Every `docker compose` command by hand needs the same flags the script passes: `docker compose --env-file "$PREMSHOP_ENV_FILE" --file deploy/compose.yaml`, with `PREMSHOP_IMAGE` set to the image recorded as current.
