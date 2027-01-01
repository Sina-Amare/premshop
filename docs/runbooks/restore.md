# Restore

`scripts/deploy.py restore` loads a `pg_dump` archive into an empty database, applies missing migrations, and verifies every encrypted field with `manage.py verify_decrypt`. Only when every value decrypts do `web` and nginx start (ADR-0007): nothing new is written under a wrong key. The workers wait for `start-workers`: the copy knows nothing that happened after it was made, and a worker would cancel every order paid since and tell its customer.

## What you need

1. The backup: a `premshop-<time>.dump` from `PREMSHOP_BACKUP_DIR`. It holds no product pictures or films: those are in the `premshop_media` volume. A new machine needs `deploy/server/setup.sh`, the escrow's lines (2), both names leading to it, the certificate ([deploy.md](deploy.md)) and `docker load --input <archive>`; then `python3 scripts/offsite.py fetch` brings the last backup and the uploads. Never deploy there first: the next copy, which `fetch` would take, is then of an empty shop.
2. The environment file with the key that wrote the data: `FIELD_ENCRYPTION_KEY`, and in `FIELD_ENCRYPTION_KEY_FALLBACKS` any older key the backup still holds values under. On a new machine these replace the ones its setup made; they come from the offline escrow copy (ADR-0007), which has the current key's fingerprint and the storage's four lines beside it.
3. The image to run: the one the state file records as current, or the latest green `main`.

## Steps

1. Give the restore an empty database. On a new machine there is nothing to do. On the server, first take `python3 scripts/deploy.py backup`, with the settings in [deploy.md](deploy.md), and move that file elsewhere: the hourly line deletes it after two days. While the old database answers, also print what the older copy lacks ("What the copy does not know"). Then `docker compose down` (with the flags in [deploy.md](deploy.md)) and `docker volume rm premshop_db`, which deletes the database for good.
2. Run `nohup python3 scripts/deploy.py restore <dump> premshop:<commit> > restore.log 2>&1 &`, adding `--load <archive>` when the image came as a file.
3. Read the check: first `Field encryption key fingerprint: <fingerprint>`, then one line per encrypted column, such as `orders.OrderItem.customer_input: 12 decrypted, 0 failed`, then `All 12 encrypted values decrypt.`
4. It ends with `restored premshop-<time>.dump; premshop:<commit> is running and healthy`, then how old the copy is, and status 0. New orders get numbers above every one given before.
5. Sign in (a backup keeps nobody signed in) as a customer whose order the backup holds, and open that order.
6. After a real loss, go through the next section, then run `python3 scripts/deploy.py start-workers`.

## What the copy does not know

Until `start-workers` a deploy refuses to run, and the panel and the alarm say that the shop's automatic work is stopped. When the old database still answered in step 1, this lists the orders it knew more about than the copy; its `accounts_user` table has the numbers, Telegram links and staff to compare:

```bash
docker compose exec -T db psql --username premshop --dbname premshop --command "
SELECT o.order_number, u.phone, o.placement_email, o.total_amount, p.bank_ref,
       p.status AS payment, i.status,
       i.delivered_at, r.amount AS refund, r.status, r.bank_ref AS refund_ref
FROM orders_orderitem i JOIN orders_order o ON o.id = i.order_id
JOIN accounts_user u ON u.id = o.user_id
LEFT JOIN payments_payment p ON p.order_id = o.id
LEFT JOIN payments_refund r ON r.order_item_id = i.id
WHERE greatest(o.created_at, p.verified_at, r.created_at, r.executed_at, i.delivered_at,
               o.cancelled_at) > '<time of the copy>'
   OR EXISTS (SELECT FROM orders_orderitemevent e
              WHERE e.order_item_id = i.id AND e.created_at > '<time of the copy>')
ORDER BY 1" --command "
SELECT * FROM payments_unmatchedmoney WHERE greatest(created_at, closed_at) > '<time of the copy>'
" --command "SELECT * FROM payments_returnedtransfer WHERE created_at > '<time of the copy>'"
```

Otherwise use the bank statement, the mail and SMS services' sent lists, the shop's Telegram chat and the suppliers' order lists.

1. **Accounts, first, since the shop is open:** a changed number is the old one, a disconnected Telegram is connected, staff who left or changed passwords sign in as before, and a replaced authenticator key or used backup codes return. Repeat each change, run `manage.py catalogue_key --off`, and rerun `manage.py setup_panel_totp <number>` for affected staff.
2. **Money received:** record each transfer on its order, unless its payment is `undone` (undo that here too), and the rest as unmatched money. An order the copy lacks no longer exists: write to its customer, who orders again, and record the payment there.
3. **Refunds sent** still show as owed. Record each with the bank's reference and time, then those the bank returned, and compare every owed refund with the statement before sending.
4. **Deliveries made** still wait in the queue. Record the details already sent; never buy or send twice. **Details customers sent** are missing: record them, or day 21 cancels a paid order for good.
5. **Prices, stock, discount codes and content** are the copy's. Check what is on sale.

## When it stops

- **`the database already holds tables`**: nothing was restored. Go back to 1.
- **`N decrypted, M failed`** then **`a failed restore`**: the key in the environment file did not write those values, and the site stays closed. Put the right key from the escrow there, run `docker compose down`, remove the database volume again (it holds only this attempt's copy) and rerun. When only a few are named and the key is right, they are damaged: rerun with `--accept-unreadable`.
- **`nothing proves the key`** then **`a failed restore`**: the backup holds no encrypted value, and the site stays closed. Only one from before the first order is so; any other is the wrong file. When the fingerprint above is the escrowed key's, remove the volume as above and rerun with `--allow-empty`; otherwise put that key in the environment file first.
- **`is left as it is`**: the shop is open, without workers, and its address did not answer. Repair that and go on at step 5.
- **Interrupted**: start again at 1.
- **`unsupported version`** from `pg_restore`: a newer Postgres than the server's made this archive. Not damaged.
- **`stopped: ... pg_restore ... exited with 1`**: the archive is damaged or not from this shop. The restore runs in one transaction, so the database is still empty; try an older backup.

## As a drill

The same steps on another machine, from `fetch` up to step 5, monthly from launch: never run `start-workers` there. After the setup delete `/etc/cron.d/premshop`, so its copies and alarms do not mix with the shop's, copy `/etc/premshop/tls` over, and lead both names to that machine itself. Sign in with your own number. The drill passes only when at least one value decrypts, none fails and the sign-in works.
