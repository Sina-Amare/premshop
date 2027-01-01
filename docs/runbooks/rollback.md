# Rollback

`scripts/deploy.py rollback` checks that the encryption key reads the stored values, switches back to the recorded prior image, stops `supplier-worker` if that image predates it, and waits for `/healthz`. The database stays untouched, which holds while every migration follows [deploy.md](deploy.md), "Migrations the previous image survives".

For a release that misbehaves after its health check; one that fails it returns by itself.

An older release may read a warranty of 25 days as none: set those to 7 or 28 first.

## Steps

1. Run `nohup python3 scripts/deploy.py rollback > rollback.log 2>&1 &`, with the settings in [deploy.md](deploy.md).
2. It prints `premshop:<previous> is running and healthy` and exits with status 0. A second rollback returns to the release you left.
3. Find the fault in the release you left, fix it on `main`, and deploy that.

## When it stops

- **`no previous image is recorded`**: only one release has run on this server. Deploy a fix instead.
- **`is not on this machine`**: the previous image was removed. Load it again (`docker load --input <archive>`, or pull it) and rerun.
- **`returning to premshop:<current>`**: the previous image failed its health check, so the script went back.

## When the return fails

`is not healthy either` means neither image answers `/healthz`, and visitors see the maintenance page. A cause that defeats both images is rarely in either:

1. `docker compose ps` (with the flags in [deploy.md](deploy.md)): `db` and `redis` should be healthy.
2. `docker compose logs --tail 100 web db redis`: the first error usually names the cause.
3. Fix that cause. The image is already running, so `/healthz` then answers `"status": "ok"` with its commit.

When data has to go back as well, restore the backup the deploy took ([restore.md](restore.md)). That loses every order since: a last resort.
