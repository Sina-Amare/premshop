# Deploy

`scripts/deploy.py deploy` backs up the database, migrates with the new image, checks that the encryption key reads the stored values, switches the workers and then `web`, waits for `/healthz` and the first page, and checks that each worker runs cleanly. On failure it returns to the prior image and exits 1. CI rehearses this and a restore (`deploy/rehearse.sh`).

## Once per server

`deploy/server/setup.sh` makes an empty Ubuntu 24.04 ready; its first lines say how it is called, for the relay and then for the shop's own server ([ADR-0039](../decisions/0039-the-server-and-its-relay.md)). The checkout goes to `/opt/premshop`. After it, on the shop's server, in the checkout:

1. Fill in `/etc/premshop/shop.env` in an editor. The setup has made its secrets: write the escrow's copy now ([restore.md](restore.md)).
2. Run `. /etc/premshop/settings`, in this and in every later session: it exports where the scripts find the environment file, the state file, the backups, the certificate and `/healthz`. No script or command below works without it.
3. `python3 scripts/environment.py check` names what the file still lacks; `paper` compares the escrow's copy.
4. Once the shop's name, its `www.` and the panel's lead to the server: `python3 scripts/certificate.py issue --dry-run`, then without `--dry-run`. Its `--help` says what to do when Let's Encrypt cannot be reached.
5. `docker load < <archive>`, `python3 scripts/environment.py check premshop:<commit>`, and the first deploy, as below.
6. Make the panel's first account: `docker exec -it premshop-web-1 python manage.py createsuperuser`, with a long random password (never `--noinput`, which skips password rules). Then run `manage.py setup_panel_totp <number>` the same way, yourself, in your own terminal, never through an agent: it prints the authenticator key and ten single-use backup codes once, ends that account's sessions, and clears its spent tries. Re-run it when phone and paper codes are both lost. `manage.py changepassword <number>` replaces a forgotten password and ends sessions. `manage.py shell -c "print(*User.objects.filter(is_staff=True))"` lists staff accounts.
7. `--help` of `offsite.py` and `alarm.py` says what each needs before its first run.

`/etc/cron.d/premshop` then runs the backup and its copy every hour, the alarm every five minutes and the certificate once a day; `journalctl -t premshop-backup`, `-t premshop-alarm` and `-t premshop-certificate` show what they said. Until the first deploy the first two fail, which is right.

The clock decides what is cancelled and deleted. After one that was wrong, empty the limits it left: `docker compose exec redis sh -c 'export REDISCLI_AUTH="$REDIS_PASSWORD"; redis-cli --scan --pattern "*rl:*" | xargs redis-cli del'`.

Keep every image the state file names: `docker image prune` would remove the one a failed deploy returns to.

## Migrations the previous image survives

A failed deploy and a rollback run the previous image on the schema the new one left, and nothing migrates down. The review of each migration checks that the image keeps working:

- A new column is nullable, or carries a database default (`db_default`). `AddField` with `default=` fills the existing rows and then drops the database default, so the previous image's inserts, which never name the column, would fail.
- Nothing is renamed or dropped in the deploy that stops using it. The code stops reading it first; a later deploy, once no image that reads it can return, renames or drops it.
- A background task's new argument has a default, for tasks the other image queued.

## Each deploy

1. Find the commit: a green run of `main` in CI. Its image is `premshop:<commit>`, with the full hash that `/healthz` reports. For a server that reaches no registry, download the run's artifact (kept 30 days; a change of docs alone has none), unpack it and copy the archive there.
2. Put the checkout on that commit, so the compose file and nginx configuration match the image: `git fetch` then `git checkout <commit>`. A changed file in `deploy/nginx/` is tested first and takes effect with the switch.
3. Run `nohup python3 scripts/deploy.py deploy premshop:<commit> > deploy.log 2>&1 &`, so a lost connection cannot cut it off, and follow it with `tail -f deploy.log`. Add `--load <archive>` when there is one.
4. Read the lines starting `deploy:`. A deploy that worked names its backup and ends with `premshop:<commit> is running and healthy` and status 0.
5. Send that backup off the server: `python3 scripts/offsite.py copy`.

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

1. Take a backup ([restore.md](restore.md), step 1).
2. A new major version of Postgres cannot read the old data directory: restore that backup into a new volume with the new compose file ([restore.md](restore.md)).
3. Any other change: `docker compose up --detach --wait db redis` recreates both on their volumes. Once `/healthz` answers, run the deploy.

## After a change in the environment file

A running container keeps the values it was made with, through a `restart` too. Run `python3 scripts/environment.py check premshop:<commit>`, then `dc up --detach --no-deps web worker supplier-worker nginx`. `dc` stands for `docker compose` with the flags at the end of this page.

## Replacing secrets

For an environment file that leaked. When the server itself was entered, build a new one instead.

1. Take a backup. Make new SMS, mail and supplier keys beside the old ones.
2. Write the new values in the file, the old field key in `FIELD_ENCRYPTION_KEY_FALLBACKS`, and test them with `dc run --rm --no-deps web python manage.py check`.
3. Run these in order. Postgres reads its passwords only when its volume is made, so `deploy/roles.sql` tells it:

   ```bash
   dc up --detach --wait db redis
   dc exec -T db psql --username premshop --dbname premshop < deploy/roles.sql
   dc up --detach --no-deps web nginx
   dc up --detach --no-deps worker supplier-worker
   dc run --rm --no-deps web python manage.py reencrypt_fields
   dc run --rm --no-deps --env FIELD_ENCRYPTION_KEY_FALLBACKS= web python manage.py verify_decrypt
   ```

   The last must succeed and print a new fingerprint.
4. Empty the fallback in the file, repeat the third and fourth commands, and run `verify_decrypt` once more.
5. Delete the old keys at the providers. Keep the old field key in escrow until the last backup made under it is gone.

Everyone signs in again, and the message logs no longer find older messages by number.

## Compose by hand

Each command needs the script's flags: `docker compose --env-file "$PREMSHOP_ENV_FILE" --file deploy/compose.yaml`, with `PREMSHOP_IMAGE` set to the image recorded as current.
