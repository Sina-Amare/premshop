# Restore

`scripts/deploy.py restore` loads a `pg_dump` archive into an empty database, applies missing migrations, and verifies every encrypted field with `manage.py verify_decrypt` (printing only the key fingerprint and counts). Only when every value decrypts does it start `web`, `worker`, `supplier-worker` (when included) and nginx, then wait for `/healthz`. A restore that cannot decrypt fails closed (ADR-0007), preventing new writes under a wrong key.

## What you need

1. The backup: a `premshop-<time>.dump` from `PREMSHOP_BACKUP_DIR`, or its copy kept off the server.
2. The environment file with the field-encryption key that wrote the data: `FIELD_ENCRYPTION_KEY`, and in `FIELD_ENCRYPTION_KEY_FALLBACKS` any older key the backup still holds values under. On a new machine these come from the offline escrow copy (ADR-0007), with the current key's fingerprint written beside it, as `manage.py verify_decrypt` prints it.
3. The image to run: the one the state file records as current, or the latest green `main`.

## Steps

1. Give the restore an empty database. On a new machine there is nothing to do. On the server, first keep a copy of what is there: `python3 scripts/deploy.py backup`, with the settings in [deploy.md](deploy.md), writes a checked `premshop-<time>.dump` to `PREMSHOP_BACKUP_DIR` and prints its name; take the hosting provider's snapshot of the server as well. Then stop the stack and remove the database volume: `docker compose down` (with the flags in [deploy.md](deploy.md)), then `docker volume rm premshop_db`. Removing the volume deletes the database for good: never skip the copy.
2. Run `python3 scripts/deploy.py restore <dump> premshop:<commit>`, adding `--load <archive>` when the image came as a file.
3. Read the check: first `Field encryption key fingerprint: <fingerprint>`, eight characters that name the key without revealing it, then one line per encrypted column, such as `orders.OrderItem.customer_input: 12 decrypted, 0 failed`, then `All 12 encrypted values decrypt.`
4. A restore that worked ends with `restored premshop-<time>.dump; premshop:<commit> is running and healthy` and status 0.
5. Sign in (a backup keeps nobody signed in) as a customer whose order the backup holds, and open that order.

## When it stops

- **`the database already holds tables`**: the database is not empty, and nothing was restored. Go back to step 1.
- **`N decrypted, M failed`** then **`a failed restore`**: the key in the environment file did not write those values. The site stays closed. Put the right key from the escrow in the environment file, run `docker compose down`, remove the database volume again (it holds only this attempt's copy) and rerun.
- **`nothing proves the key`** then **`a failed restore`**: the backup holds no encrypted value, so decrypting proved nothing and the site stays closed. A backup taken before the first order holds none, and so does one whose orders have no customer input and no delivery yet; any other backup without one is the wrong file. `--allow-empty` opens the site under the key in the environment file, which nothing in such a backup can check, so before using it compare the fingerprint printed above with the one written beside the escrowed key copy. When they match, run `docker compose down`, remove the volume again and rerun with `--allow-empty`; when they differ, put the escrowed key in the environment file first.
- **`stopped: ... pg_restore ... exited with 1`**: the archive is damaged or not from this shop's database. The restore runs in one transaction, so the database is still empty; try an older backup.

## As a drill

The same steps on another machine, monthly from launch, with `--drill` added to step 2. It starts no worker: one would cancel orders paid since the backup and tell their customers. Sign in with your own number. The drill passes only when at least one value decrypts, none fails and the sign-in in step 5 works. CI rehearses the restore on every code change (`deploy/rehearse.sh`).
