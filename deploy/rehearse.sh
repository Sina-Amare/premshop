#!/usr/bin/env bash
# Rehearses scripts/deploy.py on the production stack with throwaway secrets, the
# way the runbooks in docs/runbooks/ use it, and with it scripts/certificate.py,
# scripts/offsite.py and scripts/alarm.py: a first deploy; a deploy of an image
# that never answers, which must end back on the first image by itself; a deploy
# refused because its compose file changes db and redis; a deploy after a switch
# that was cut off, carrying a changed nginx file, which must take effect; an nginx
# that ends, which must come back; a renewed certificate; a rollback; copies to a storage that speaks S3 and
# the message that all is well; and restores into fresh volumes: the last backup, fetched
# from that storage with the uploads, must decrypt the seeded input with the right key and
# fail with a different one, start no worker before it is told to, with an alarm until then,
# and number a new order past those of the lost shop; the first, taken before any order, must
# fail without --allow-empty. CI runs it after deploy/smoke.sh.
#
#   bash deploy/rehearse.sh premshop:<commit> <commit> [<archive of deploy/pack.sh>]
#
# With an archive the images are removed first, and the first deploy loads them from it.
set -euo pipefail

image=$1
commit=$2
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
# The server's checkout, copied so the rehearsal can change its files.
checkout=$work/checkout
mkdir -p "$checkout/scripts"
cp -R "$here" "$checkout/deploy"
cp "$here"/../scripts/{deploy,offsite,alarm,certificate}.py "$checkout/scripts/"
broken=premshop:rehearsal-broken
second=premshop:rehearsal-second
# Another company's storage: outside the stack, at the machine's address. Versity S3 Gateway 1.12.0.
storage_image=versity/versitygw@sha256:6c597c8e9f7aa4ea25ebc1c414349949d1b385a08eac84705e1ec2a876bb8158
machine=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
export COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME:-premshop-rehearsal} PREMSHOP_IMAGE=$image
export PREMSHOP_HTTPS_PORT=${PREMSHOP_HTTPS_PORT:-8543} PREMSHOP_HTTP_PORT=${PREMSHOP_HTTP_PORT:-8180}
export PREMSHOP_ENV_FILE=$work/premshop.env PREMSHOP_TLS_DIR=$work/tls
export PREMSHOP_STATE_FILE=$work/state/deploy.json PREMSHOP_BACKUP_DIR=$work/backups
export PREMSHOP_HEALTH_URL=https://localhost:$PREMSHOP_HTTPS_PORT/healthz
# The health check verifies TLS against the certificate made below for this run.
export SSL_CERT_FILE=$work/tls/fullchain.pem

stack() {
    docker compose --env-file "$PREMSHOP_ENV_FILE" --file "$checkout/deploy/compose.yaml" "$@"
}
deploy() {
    python3 "$checkout/scripts/deploy.py" "$@" --health-timeout 60
}
offsite() {
    python3 "$checkout/scripts/offsite.py" "$@"
}
# With each profile: `down` leaves the volume of a service whose profile is not named.
wipe() {
    stack --profile '*' down --volumes --remove-orphans >/dev/null 2>&1
}
fail() {
    echo "rehearse: $*" >&2
    exit 1
}
finish() {
    status=$?
    [ "$status" -eq 0 ] || stack logs --no-color --tail 60 || true
    wipe || true
    docker rm --force --volumes premshop-rehearsal-storage >/dev/null 2>&1 || true
    [ -z "${monitor:-}" ] || kill "$monitor" 2>/dev/null || true
    docker image rm "$broken" "$second" >/dev/null 2>&1 || true
    rm -rf "$work"
    exit "$status"
}
trap finish EXIT
serving() {
    curl -s --cacert "$SSL_CERT_FILE" "$PREMSHOP_HEALTH_URL" \
        | python3 -c 'import json, sys; print(json.load(sys.stdin)["commit"])' 2>/dev/null || true
}
site_role() {
    stack exec -T web python - <"$here/site_role.py" || fail "the site's database role is wrong $1"
}
on() {
    [ "$(serving)" = "${1#premshop:}" ] || fail "/healthz does not report ${1#premshop:} $2"
    [ "$(stack ps --format '{{.Image}}' web worker supplier-worker | sort -u)" = "$1" ] \
        || fail "web, worker, and supplier-worker are not all on $1 $2"
    grep -q "\"current\": \"$1\"" "$PREMSHOP_STATE_FILE" || fail "the state file does not record $1 $2"
}

# The alarm asks for the site by its names, as a visitor does.
getent hosts panel.localhost >/dev/null || fail "add '127.0.0.1 panel.localhost' to /etc/hosts"
mkdir "$work/tls"
# As one bought elsewhere is put in place; it vouches for itself.
certificate() {
    openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost \
        -addext subjectAltName=DNS:localhost,DNS:www.localhost,DNS:panel.localhost \
        -keyout "$work/bought-key.pem" -out "$work/bought.pem" 2>/dev/null
    SSL_CERT_FILE=$work/bought.pem python3 "$checkout/scripts/certificate.py" \
        install "$work/bought.pem" "$work/bought-key.pem" || fail "the certificate was refused"
}
secret() { openssl rand -hex 24; }
key() { openssl rand -base64 32 | tr '+/' '-_'; }
umask 077
# EMAIL_HOST is under .invalid, which never resolves (RFC 2606): no message leaves.
cat >"$PREMSHOP_ENV_FILE" <<EOF
SECRET_KEY=$(secret)
SITE_URL=https://localhost
PANEL_URL=https://panel.localhost
EMAIL_HOST=smtp.invalid
EMAIL_HOST_USER=rehearsal
EMAIL_HOST_PASSWORD=$(secret)
DEFAULT_FROM_EMAIL=support@premshop.ir
FIELD_ENCRYPTION_KEY=$(key)
ADMIN_PATH=rehearsal-panel/
# A made-up key: SMS.ir refuses it, so no message can leave either.
SMS_IR_API_KEY=$(secret)
SMS_IR_LINE_NUMBER=500000000000000
POSTGRES_PASSWORD=$(secret)
POSTGRES_SITE_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
OFFSITE_REPOSITORY=s3:http://$machine:9445/copies
OFFSITE_PASSWORD=$(secret)
OFFSITE_KEY_ID=rehearsal
OFFSITE_SECRET_KEY=$(secret)
HEARTBEAT_URL=http://127.0.0.1:9446/ping
EOF
certificate
wrong=$work/wrong-key.env
sed "s/^FIELD_ENCRYPTION_KEY=.*/FIELD_ENCRYPTION_KEY=$(key)/" "$PREMSHOP_ENV_FILE" >"$wrong"

load=() packed=()
if [ -n "${3:-}" ]; then
    mapfile -t packed < <(stack --profile '*' config --images | sort -u)
    docker image rm --force "${packed[@]}" >/dev/null
    load=(--load "$3")
fi
deploy deploy "$image" "${load[@]}" | tee "$work/first.log" || fail "the first deploy of $image failed"
for one in "${packed[@]}"; do
    # Compose would quietly pull one that is missing, which the server cannot.
    grep -qxF "Loaded image: $one" "$work/first.log" || fail "the archive does not hold $one"
done
on "$image" "after the first deploy"
site_role "after the first deploy"

# The same code under other tags: one whose web process exits at once, and one
# that answers as a second release would.
docker build --quiet --tag "$broken" - >/dev/null <<EOF
FROM $image
CMD ["python", "-c", "raise SystemExit('this image fails on purpose')"]
EOF
docker build --quiet --tag "$second" - >/dev/null <<EOF
FROM $image
ENV GIT_COMMIT=${second#premshop:}
EOF

# One order item with encrypted input, placed through the order service.
stack run --rm --no-deps -T web python manage.py shell --command "$(cat <<'EOF'
from decimal import Decimal
from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product
from apps.orders.services import OrderLine, place_order

category = Category.objects.create(name="Rehearsal", slug="rehearsal")
product = Product.objects.create(
    category=category, name="Rehearsal", slug="rehearsal", status=Product.Status.ACTIVE,
    warranty=Product.Warranty.DAYS_7,
)
plan = Plan.objects.create(
    product=product, title="Rehearsal", sale_price=Decimal("200000"),
    cost_price=Decimal("100000"), duration_days=30, max_quantity=1, input_type="email",
    requires_customer_input=True, telegram_required=False,
)
buyer = User.objects.create_user("rehearsal@example.test")
place_order(user=buyer, lines=[OrderLine(plan, 1, "rehearsal-input@example.test")])
EOF
)"

if deploy deploy "$broken"; then
    fail "the deploy of an image that never answers reported success"
fi
on "$image" "after the failed deploy returned by itself"
echo "rehearse: a failed health check returned the stack to $image by itself"

# A deploy never recreates db or redis: a compose file that changes them stops it
# before the backup.
db=$(stack ps --quiet db)
backups=$(ls "$PREMSHOP_BACKUP_DIR")
cp "$checkout/deploy/compose.yaml" "$work/compose.yaml"
sed -i 's/retries: 12/retries: 13/' "$checkout/deploy/compose.yaml"
if deploy deploy "$second" | tee "$work/stores.log"; then
    fail "a deploy whose compose file changes db and redis went ahead"
fi
grep -q "changes the db or redis service" "$work/stores.log" || fail "the refused deploy gave no reason"
[ "$(stack ps --quiet db)" = "$db" ] || fail "the refused deploy recreated the database"
[ "$(ls "$PREMSHOP_BACKUP_DIR")" = "$backups" ] || fail "the refused deploy took a backup"
cp "$work/compose.yaml" "$checkout/deploy/compose.yaml"
on "$image" "after the refused deploy"
echo "rehearse: a compose file that changes db and redis stopped the deploy before anything changed"

# A changed nginx file takes effect with the deploy that brings it, though nginx
# itself is not recreated.
sed -i 's|^location = /maintenance.html {|location = /rehearsal { return 200 changed; }\n&|' \
    "$checkout/deploy/nginx/files.conf"
# A switch cut off halfway: the old containers are gone, the new ones never started.
PREMSHOP_IMAGE=$second stack up --no-start --no-deps web worker supplier-worker >/dev/null 2>&1
[ "$(serving)" != "${image#premshop:}" ] || fail "the cut-off switch still serves"
deploy deploy "$second" || fail "the deploy of $second failed"
on "$second" "after its deploy"
[ "$(curl -s --cacert "$SSL_CERT_FILE" "https://localhost:$PREMSHOP_HTTPS_PORT/rehearsal")" = changed ] \
    || fail "nginx did not take up the changed file"
echo "rehearse: the deploy started what a cut-off switch left and reloaded nginx with the changed file"
# After a crash or a reboot Docker starts only what it does not count as stopped by hand.
stack exec -T nginx sh -c 'kill -QUIT 1'
for _ in $(seq 30); do
    [ "$(serving)" = "${second#premshop:}" ] && break
    sleep 1
done
on "$second" "after nginx ended by itself"
echo "rehearse: nginx came back after it ended"
# A renewed certificate. $SSL_CERT_FILE is the same file, so the old one is refused from here on.
certificate
for _ in $(seq 30); do
    [ "$(serving)" = "${second#premshop:}" ] && break
    sleep 1
done
on "$second" "with its renewed certificate"
echo "rehearse: nginx took up a renewed certificate"
deploy rollback || fail "rollback failed"
on "$image" "after the rollback"
echo "rehearse: rollback returned the stack to $image"

docker run --detach --name premshop-rehearsal-storage --publish "$machine:9445:7070" --volume /srv \
    --env ROOT_ACCESS_KEY=rehearsal \
    --env ROOT_SECRET_KEY="$(sed -n 's/^OFFSITE_SECRET_KEY=//p' "$PREMSHOP_ENV_FILE")" \
    --entrypoint sh "$storage_image" -c 'mkdir /srv/copies && exec versitygw posix /srv' >/dev/null
stack exec -T web sh -c 'mkdir media/products && echo picture >media/products/rehearsal.txt'
if offsite copy; then
    fail "a copy to a storage without a repository reported success"
fi
offsite restic init || fail "the repository could not be made"
# The names of their files differ, and still they are one series, of which old copies go.
for _ in 1 2 3; do
    deploy backup || fail "the backup failed"
    offsite copy || fail "the backup did not leave the server"
done
kept=$(offsite restic snapshots --json | python3 -c 'import json, sys; print(len(json.load(sys.stdin)))')
[ "$kept" -lt 3 ] || fail "no old copy was dropped"
strangers=$(offsite restic ls latest | grep '^/' \
    | grep -Ev '^/copy(/database(/premshop-[0-9TZ]+\.dump)?|/media(/.*)?)?$' || true)
[ -z "$strangers" ] || fail "a copy holds more than the backup and the uploads: $strangers"
echo "rehearse: the backups leave the server and the old copies are dropped"

python3 - "$work/heard" <<'EOF' &
import http.server, sys
class Monitor(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        said = self.rfile.read(int(self.headers["Content-Length"])).decode()
        with open(sys.argv[1], "w") as file:
            file.write(f"{self.path}\n{said}\n")
        self.send_response(200)
        self.end_headers()
http.server.HTTPServer(("127.0.0.1", 9446), Monitor).serve_forever()
EOF
monitor=$!
python3 "$checkout/scripts/alarm.py" || fail "the alarm finds a fault in a shop that runs well"
[ "$(cat "$work/heard")" = $'/ping\nall is well' ] || fail "the monitor did not hear that all is well"

# The last backup holds the order.
dump=$PREMSHOP_BACKUP_DIR/$(ls "$PREMSHOP_BACKUP_DIR" | sort | tail -1)
contents=$(stack exec -T db pg_restore --list <"$dump")
[[ $contents == *"TABLE DATA public orders_order "* ]] || fail "the backup holds no orders"
[[ $contents != *"TABLE DATA public django_session "* ]] || fail "the backup holds sign-ins"
# An empty machine: the checkout, the images and the environment file, and nothing else.
wipe
mv "$PREMSHOP_BACKUP_DIR" "$work/lost"
mv "$work/state" "$work/lost-state"
offsite fetch || fail "the last copy could not be fetched"
[ "$(ls "$PREMSHOP_BACKUP_DIR")" = "$(basename "$dump")" ] || fail "fetched something else than the last backup"
cmp "$dump" "$work/lost/$(basename "$dump")" || fail "the fetched backup is another file"
deploy restore "$dump" "$image" | tee "$work/restore.log" || fail "the restore failed"
stack exec -T web sh -c 'grep -q picture media/products/rehearsal.txt && touch media/new media/products/new' \
    || fail "the uploads did not come back, or the shop cannot write beside them"
grep -q "orders.OrderItem.customer_input: 1 decrypted, 0 failed" "$work/restore.log" \
    || fail "the restore did not decrypt the seeded input"
[ "$(serving)" = "${image#premshop:}" ] || fail "the restored shop does not serve $image"
site_role "after the restore"
[[ $(stack ps --all --services) != *worker* ]] || fail "the restore started a worker by itself"
last="SELECT max(order_number) + 100 < nextval('orders_order_number_seq') FROM orders_order"
[ "$(stack exec -T db psql -U premshop -d premshop -Atc "$last")" = t ] \
    || fail "the next order would take a number given before the loss"
if python3 "$checkout/scripts/alarm.py"; then
    fail "the alarm finds no fault in a shop without workers"
fi
grep -qx /ping/fail "$work/heard" && grep -qx "worker is not running" "$work/heard" \
    || fail "the monitor did not hear that no worker runs"
deploy start-workers || fail "the workers did not start"
on "$image" "after the restore"
echo "rehearse: a restore opens the shop, starts no worker before start-workers and skips used numbers"
if grep -q rehearsal-input "$work/restore.log"; then
    fail "the restore printed a decrypted value"
fi

wipe
if deploy restore "$dump" "$image" --env-file "$wrong" | tee "$work/wrong.log"; then
    fail "a restore under a different key reported success"
fi
grep -q "orders.OrderItem.customer_input: 0 decrypted, 1 failed" "$work/wrong.log" \
    || fail "the restore under a different key did not report the value it could not read"
[[ $(stack ps --status running --services) != *web* ]] || fail "web runs after a failed restore"
echo "rehearse: the restore decrypts with the right key and fails, closed, with a different one"

# The first backup was taken before any order, so it holds no value that proves the key.
first=$work/lost/$(ls "$work/lost" | sort | head -1)
wipe
if deploy restore "$first" "$image" 2>&1 | tee "$work/empty.log"; then
    fail "a restore of a backup with no encrypted value reported success"
fi
grep -q "nothing proves the key" "$work/empty.log" || fail "the empty restore gave no reason"
[[ $(stack ps --status running --services) != *web* ]] || fail "web runs after a restore that proved no key"
echo "rehearse: a backup with no encrypted value fails the restore without --allow-empty"

wipe
deploy restore "$first" "$image" --allow-empty || fail "the restore with --allow-empty failed"
[ "$(serving)" = "${image#premshop:}" ] || fail "the restored empty shop does not serve $image"
