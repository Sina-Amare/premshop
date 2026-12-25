# Deploy

`scripts/deploy.py deploy` backs up the database, migrates with the new image, checks that the encryption key reads the stored values, switches the workers and then `web`, waits for `/healthz` and the first page, and checks that each worker runs cleanly. On failure it returns to the prior image and exits 1. CI rehearses this and a restore (`deploy/rehearse.sh`).

## Once per server

The script needs only the server's own `python3` and Docker. It reads these from the environment, the first four also as flags:

| Setting | Holds |
|---|---|
| `PREMSHOP_ENV_FILE` | the environment file with every secret, readable by root alone (`.env.example` lists them) |
| `PREMSHOP_STATE_FILE` | the record of the image running now and the one before it; only the script writes it |
| `PREMSHOP_BACKUP_DIR` | where each deploy's backup goes, `premshop-<time>.dump`, readable by its owner alone |
| `PREMSHOP_HEALTH_URL` | the address of `/healthz` the script checks, on `SITE_URL`'s host |
| `PREMSHOP_TLS_DIR` | the directory of `fullchain.pem` and `privkey.pem` for the shop's name, its `www.` and the panel's, as copies: certbot's `live` folder holds links out of it |

After each renewal copy both files there and run `docker compose kill --signal HUP nginx`. Until then nginx serves the old certificate.

After the first deploy, make the panel's first account: `manage.py createsuperuser` in `web`, with a long random password (never `--noinput`, which skips password rules). Next, run `manage.py setup_panel_totp <number>` yourself in your own terminal, never through an agent: it prints the authenticator key and ten single-use backup codes once, ends that account's sessions, and clears its spent tries. Re-run it to recover access if both phone and paper codes are lost. `manage.py changepassword <number>` replaces a forgotten password and ends sessions. `manage.py shell -c "print(*User.objects.filter(is_staff=True))"` lists staff accounts.

Root's crontab needs two lines. Every hour: a backup, sent to another company's storage and kept here for two days, then one a day for two weeks. Every five minutes: word to an outside monitor whether all is well. `--help` of `offsite.py` and `alarm.py` says what each needs first:

```bash
. <file that exports the settings above> && cd <checkout> && python3 scripts/deploy.py backup && { find "$PREMSHOP_BACKUP_DIR" -name 'premshop-*.dump*' -mtime +1 '(' -mtime +14 -o ! -name '*T03*' ')' -delete; python3 scripts/offsite.py copy; }
. <the same file> && cd <checkout> && python3 scripts/alarm.py
```

The clock decides what is cancelled and deleted. Keep `timedatectl` at `System clock synchronized: yes`, with a time server the server can reach, and make Docker wait for `time-sync.target` at boot. After a clock that was wrong, empty the limits it left: `docker compose exec redis sh -c 'export REDISCLI_AUTH="$REDIS_PASSWORD"; redis-cli --scan --pattern "*rl:*" | xargs redis-cli del'`.

Keep every image the state file names: `docker image prune` would remove the one a failed deploy returns to.

## Migrations the previous image survives

A failed deploy and a rollback run the previous image on the schema the new one left, and nothing migrates down. The review of each migration checks that the image keeps working:

- A new column is nullable, or carries a database default (`db_default`). `AddField` with `default=` fills the existing rows and then drops the database default, so the previous image's inserts, which never name the column, would fail.
- Nothing is renamed or dropped in the deploy that stops using it. The code stops reading it first; a later deploy, once no image that reads it can return, renames or drops it.
- A background task's new argument has a default, for tasks the other image queued.

## Each deploy

1. Take the provider's snapshot.
2. Find the commit: a green run of `main` in CI. Its image is `premshop:<commit>`, with the full hash that `/healthz` reports. For a server that reaches no registry, download the run's artifact (kept 30 days; a change of docs alone has none), unpack it and copy the archive there.
3. Put the checkout on that commit, so the compose file and nginx configuration match the image: `git fetch` then `git checkout <commit>`. A changed file in `deploy/nginx/` is tested first and takes effect with the switch.
4. Run `nohup python3 scripts/deploy.py deploy premshop:<commit> > deploy.log 2>&1 &`, so a lost connection cannot cut it off, and follow it with `tail -f deploy.log`. Add `--load <archive>` when there is one.
5. Read the lines starting `deploy:`. A deploy that worked names its backup and ends with `premshop:<commit> is running and healthy` and status 0.
6. Send that backup off the server: `python3 scripts/offsite.py copy`.

## When it stops

- **`another command holds`**: nothing changed. Wait for it to end.
- **`workers still wait`**: nothing changed. Finish [restore.md](restore.md) first.
- **`changes the db or redis service`**: nothing changed; a deploy never recreates either. See "Changing db or redis" or "Replacing secrets".
- **`only ... MB free on the disk`**: nothing changed; a deploy needs 1 GB. Remove old `premshop` images the state file does not name.
- **`the backup came out empty, cut short or not a pg_dump archive`**: nothing changed. `db` is down, refused `pg_dump`, or disk is full (`docker compose ps db`, logs, `df -h`).
- **`nginx refuses the files in deploy/nginx/`**: nothing changed. Return the checkout to the running commit at once so nginx restarts cleanly, then fix on `main`.
- **`stopped: ... migrate exited with 1`**: old image keeps serving and ignores added tables.
- **`the encryption key does not read every stored value`** (rollback too): nothing switched; the lines above name the rows. `Field encryption key <id> is missing`: restore that key to the env file (`FIELD_ENCRYPTION_KEY_FALLBACKS` during rotation). `Cannot decrypt encrypted field`: damaged data; `--accept-unreadable` skips those few rows when the key is right.
- **`returning to premshop:<old>` then `back on premshop:<old>`**: new image failed health checks and rolled back (exit 1). Read the printed `/healthz` or worker state and logs.
- **`is not healthy either`**: neither image answers and visitors see maintenance; follow "When the return fails" in [rollback.md](rollback.md).
- **Interrupted**: re-run the same deploy. The state file updates only after health checks pass, so `rollback` steps one release further back.

## Changing db or redis

A new Postgres version or setting in `deploy/compose.yaml`, or a newer image from an archive, is applied by hand, because the recreated database may not start on its old data directory:

1. Take the provider's snapshot and a backup ([restore.md](restore.md), step 1).
2. A new major version of Postgres cannot read the old data directory: restore that backup into a new volume with the new compose file ([restore.md](restore.md)).
3. Any other change: `docker compose up --detach --wait db redis` recreates both on their volumes. Once `/healthz` answers, run the deploy.

## Replacing secrets

For an environment file that leaked. When the server itself was entered, build a new one instead. `dc` stands for `docker compose` with the flags at the end of this page.

1. Take a backup. Make new SMS, mail and supplier keys beside the old ones.
2. Write the new values in the file, the old field key in `FIELD_ENCRYPTION_KEY_FALLBACKS`, and test them with `dc run --rm --no-deps web python manage.py check`.
3. Run these in order. Postgres reads its passwords only when its volume is made, so `deploy/roles.sql` tells it:

   ```bash
   dc up --detach --wait db redis
   dc exec -T db psql --username premshop --dbname premshop < deploy/roles.sql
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
