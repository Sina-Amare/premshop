# Deploy

`scripts/deploy.py deploy` backs up the database, migrates with the new image, checks that the encryption key reads the stored values, switches the workers and then `web`, waits for `/healthz` and the first page, and checks that each worker runs cleanly. On failure it returns to the prior image and exits 1. CI rehearses this via `deploy/rehearse.sh`.

## Once per server

The script needs only the server's own `python3` and Docker. It reads these from the environment, the first four also as flags:

| Setting | Holds |
|---|---|
| `PREMSHOP_ENV_FILE` | the environment file with every secret, readable by root alone ([development](../development.md#production-image) lists what it needs) |
| `PREMSHOP_STATE_FILE` | the record of the image running now and the one before it; only the script writes it |
| `PREMSHOP_BACKUP_DIR` | where each deploy's backup goes, `premshop-<time>.dump`, readable by its owner alone; `python3 scripts/deploy.py backup` writes one at any time |
| `PREMSHOP_HEALTH_URL` | the address of `/healthz` the script checks, on a host `ALLOWED_HOSTS` accepts |
| `PREMSHOP_TLS_DIR` | the directory of `fullchain.pem` and `privkey.pem`, as copies: certbot's `live` folder holds links that lead out of it |

After each renewal copy both files there and run `docker compose exec nginx kill -HUP 1`. Until then nginx serves the old certificate, and once that expires every deploy and rollback fails its health check.

After the first deploy, make the panel's first account: `manage.py createsuperuser` in the `web` service, with a long random password and never with `--noinput`, which skips the password rules. `manage.py changepassword <number>` replaces a forgotten one and ends that account's sign-ins. `manage.py shell -c "print(*User.objects.filter(is_staff=True))"` lists the accounts that enter the panel.

Every hour, from root's crontab, back the database up and drop copies older than two weeks. The shop cancels an unpaid order after a day, so a copy a day old already lacks payments:

```bash
. <file that exports the settings above> && cd <checkout> && python3 scripts/deploy.py backup && find "$PREMSHOP_BACKUP_DIR" -name 'premshop-*.dump' -mtime +14 -delete
```

Copy each one off the server as well: beside the database it is lost with it.

The clock decides what is cancelled and deleted. Keep `timedatectl` at `System clock synchronized: yes`, with a time server the server can reach, and make Docker wait for `time-sync.target` at boot. After a clock that was wrong, empty the limits it left: `docker compose exec redis sh -c 'export REDISCLI_AUTH="$REDIS_PASSWORD"; redis-cli --scan --pattern "*rl:*" | xargs redis-cli del'`.

Keep every image the state file names: `docker image prune` would remove the one a failed deploy returns to.

## Migrations the previous image survives

A failed deploy and a rollback run the previous image on the schema the new one left, and nothing migrates down. The review of each migration checks that the image keeps working:

- A new column is nullable, or carries a database default (`db_default`). `AddField` with `default=` fills the existing rows and then drops the database default, so the previous image's inserts, which never name the column, would fail.
- Nothing is renamed or dropped in the deploy that stops using it. The code stops reading it first; a later deploy, once no image that reads it can return, renames or drops it.
- A background task's new argument has a default, for tasks the other image queued.

## Each deploy

1. Take the hosting provider's snapshot of the server.
2. Find the commit: a green run of `main` in CI. Its image is `premshop:<commit>`, with the full hash that `/healthz` reports.
3. Put the checkout on that commit, so the compose file and nginx configuration match the image: `git fetch` then `git checkout <commit>`. A changed file in `deploy/nginx/` is tested first and takes effect with the switch.
4. Run `nohup python3 scripts/deploy.py deploy premshop:<commit> > deploy.log 2>&1 &`, so a lost connection cannot cut it off, and follow it with `tail -f deploy.log`. Add `--load <archive>` when the image comes as a file. For a server that cannot reach Docker Hub, `docker save` the three images `deploy/compose.yaml` names into the same archive.
5. Read the lines starting `deploy:`. A deploy that worked names its backup and ends with `premshop:<commit> is running and healthy` and status 0.
6. Copy that backup off the server.

## When it stops

- **`another command holds`**: nothing changed. A deploy, backup, rollback or restore is running: wait for it to end.
- **`workers still wait`**: nothing changed. The shop was restored: finish [restore.md](restore.md) first.
- **`changes the db or redis service`**: nothing changed. A deploy never recreates either: see "Changing db or redis" below, or "Replacing secrets" after a new password.
- **`only ... MB free on the disk`**: nothing changed. A deploy needs 1 GB. Remove old images by name, never one the state file names.
- **`the backup came out empty, cut short or not a pg_dump archive`**: nothing changed. The database container is down or refused `pg_dump`, or the disk is full: `docker compose ps db`, then its logs, and `df -h`.
- **`nginx refuses the files in deploy/nginx/`**: nothing changed. Put the checkout back on the running image's commit at once, since nginx would read the refused files at its next restart, then fix the file on `main`.
- **`stopped: ... migrate --noinput exited with 1`**: the old image is still serving, and ignores any table a half-done migration added.
- **`the encryption key does not read every stored value`** (a rollback says it too): nothing switched. The lines above name the values. `Field encryption key <id> is missing`: put that key back in the environment file, after a rotation in `FIELD_ENCRYPTION_KEY_FALLBACKS`. `Cannot decrypt encrypted field`: a damaged value. When only a few are named and the key is right, `--accept-unreadable` goes on without them.
- **`returning to premshop:<old>` then `back on premshop:<old>`**: the new image failed its health check and the site is back on the old one; the status is 1. The last `/healthz` answer, or the worker's state, is printed. Read its logs first.
- **`is not healthy either`**: neither image answers, and visitors see the maintenance page. Follow "When the return fails" in [rollback.md](rollback.md).
- **Interrupted**: run the same deploy again. The state file changes only after a health check passes, so it still names the image that ran before, and `rollback` would go one release further back.

## Changing db or redis

A new Postgres version or setting in `deploy/compose.yaml` is applied by hand, because the recreated database may not start on its old data directory:

1. Take the provider's snapshot of the server and a backup ([restore.md](restore.md), step 1).
2. A new major version of Postgres cannot read the old data directory: restore that backup into a new volume with the new compose file ([restore.md](restore.md)).
3. Any other change: `docker compose up --detach --wait db redis` recreates both on their volumes. Once `/healthz` answers, run the deploy.

## Replacing secrets

For an environment file that leaked. When the server itself was entered, build a new one instead. `dc` stands for `docker compose` with the flags at the end of this page.

1. Take a backup. Make new SMS, mail and supplier keys beside the old ones.
2. Write the new values in the file, the old field key in `FIELD_ENCRYPTION_KEY_FALLBACKS`, and test them with `dc run --rm --no-deps web python manage.py check`.
3. Run these in order. Postgres reads its password from the file only once, when its volume is made, so it is told by hand:

   ```bash
   dc up --detach --wait db redis
   printf '%s\n' '\getenv pw POSTGRES_PASSWORD' "ALTER ROLE premshop PASSWORD :'pw';" | dc exec -T db psql --username premshop --dbname premshop
   dc up --detach --no-deps web
   dc up --detach --no-deps worker supplier-worker
   dc run --rm --no-deps web python manage.py reencrypt_fields
   dc run --rm --no-deps --env FIELD_ENCRYPTION_KEY_FALLBACKS= web python manage.py verify_decrypt
   ```

   The last one must succeed and print a new fingerprint. Never use `restart` or `exec` here: those containers keep the old file.
4. Empty the fallback in the file, repeat the third and fourth commands, and run `verify_decrypt` once more.
5. Delete the old keys at the providers. Keep the old field key in escrow until the last backup made under it is gone.

Everyone signs in again, and the message logs no longer find older messages by number.

## Compose by hand

Every `docker compose` command by hand needs the same flags the script passes: `docker compose --env-file "$PREMSHOP_ENV_FILE" --file deploy/compose.yaml`, with `PREMSHOP_IMAGE` set to the image recorded as current.
