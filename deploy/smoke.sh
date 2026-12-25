#!/usr/bin/env bash
# Runs the production stack from a built image with throwaway secrets and checks
# it through nginx over HTTPS, the way the server will run it. CI runs it on
# every code change; docs/development.md runs it locally.
#
#   bash deploy/smoke.sh premshop:<commit> <commit>
set -euo pipefail

image=$1
commit=$2
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
url="https://localhost:${PREMSHOP_HTTPS_PORT:=8443}"
panel="https://panel.localhost:$PREMSHOP_HTTPS_PORT"
export PREMSHOP_IMAGE=$image PREMSHOP_HTTPS_PORT PREMSHOP_HTTP_PORT=${PREMSHOP_HTTP_PORT:-8080}
export PREMSHOP_ENV_FILE=$work/premshop.env PREMSHOP_TLS_DIR=$work/tls

stack() {
    docker compose --project-name premshop-smoke --env-file "$PREMSHOP_ENV_FILE" \
        --file "$here/compose.yaml" "$@"
}
fail() {
    echo "smoke: $*" >&2
    exit 1
}
finish() {
    status=$?
    [ "$status" -eq 0 ] || stack logs --no-color --tail 60 || true
    stack down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$work"
    exit "$status"
}
trap finish EXIT

mkdir "$work/tls"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
    -keyout "$work/tls/privkey.pem" -out "$work/tls/fullchain.pem" 2>/dev/null
secret() { openssl rand -hex 24; }
umask 077
# Every value production refuses to start without. EMAIL_HOST is under .invalid,
# which never resolves (RFC 2606), so no message can leave the stack.
cat >"$PREMSHOP_ENV_FILE" <<EOF
SECRET_KEY=$(secret)
SITE_URL=https://localhost
PANEL_URL=https://panel.localhost
EMAIL_HOST=smtp.invalid
EMAIL_HOST_USER=smoke
EMAIL_HOST_PASSWORD=$(secret)
DEFAULT_FROM_EMAIL=support@premshop.ir
FIELD_ENCRYPTION_KEY=$(openssl rand -base64 32 | tr '+/' '-_')
ADMIN_PATH=smoke-panel/
# A made-up key: SMS.ir refuses it, so no message can leave either.
SMS_IR_API_KEY=$(secret)
SMS_IR_LINE_NUMBER=500000000000000
POSTGRES_PASSWORD=$(secret)
POSTGRES_SITE_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
EOF

leaked=$(docker run --rm --user root --entrypoint find "$image" / -xdev \( -name .env \
    -o -name '.env.*' -o -path /app/docs-local -o -path /app/backups -o -path /app/.git \
    -o -path '/app/media/*' \) -print)
[ -z "$leaked" ] || fail "private files in the image: $leaked"

stack up --detach --wait db redis
# As scripts/deploy.py does it: the site's role, then the tables.
stack exec -T db psql --quiet --username premshop --dbname premshop <"$here/roles.sql"
stack run --rm --no-deps migrate >/dev/null
# seed_catalog seeds only a development database; this one is thrown away at the end.
stack run --rm --no-deps -e DJANGO_SETTINGS_MODULE=config.settings.dev -e DEBUG=true \
    web python manage.py seed_catalog --no-images >/dev/null
stack up --detach web worker supplier-worker nginx

for _ in $(seq 60); do
    curl -skf "$url/healthz" >/dev/null && break
    sleep 1
done
python3 - "$(curl -sk "$url/healthz")" "$commit" <<'EOF' || fail "/healthz does not report $commit"
import json, sys
health = json.loads(sys.argv[1])
assert health["status"] == "ok" and health["commit"] == sys.argv[2], health
EOF

fetch() {
    curl -sk -o "$work/page" -w '%{http_code}' "$url$1"
}
page() {
    [ "$(fetch "$1")" = 200 ] || fail "$1 did not answer 200"
    grep -Eq '/static/css/app\.[0-9a-f]{12}\.css' "$work/page" || fail "$1 has no hashed stylesheet"
}
page /
category=$(grep -Eo 'href="/c/[^"]+/"' "$work/page" | head -1 | cut -d'"' -f2)
page "$category"
product=$(grep -Eo 'href="/p/[^"]+/"' "$work/page" | head -1 | cut -d'"' -f2)
page "$product"
echo "smoke: home, $category and $product answer 200 with a hashed stylesheet"

css=$(grep -Eo '/static/css/app\.[0-9a-f]{12}\.css' "$work/page" | head -1)
headers=$(curl -sk -D - -o /dev/null -H 'Accept-Encoding: gzip' "$url$css")
grep -qi '^cache-control: .*immutable' <<<"$headers" || fail "$css is not cached as immutable"
grep -qi '^content-encoding: gzip' <<<"$headers" || fail "$css is not compressed"
# The panel's preview frame has an opaque origin, and fonts load in CORS mode.
font=$(curl -sk "$url$css" | grep -Eo '/static/fonts/[^")]+\.woff2' | head -1)
[ -n "$font" ] || fail "$css names no font"
headers=$(curl -sk -D - -o /dev/null -H 'Origin: null' "$url$font")
grep -qi '^access-control-allow-origin: \*' <<<"$headers" \
    || fail "$font is refused to the panel's preview frame: $headers"

# Six requests that are held up leave the shop open for the next visitor.
stack exec -T web python - <<'EOF' || fail "a few waiting requests stop every other page"
import socket, urllib.request
waiting = [socket.create_connection(("127.0.0.1", 8000)) for _ in range(6)]
for one in waiting:
    one.sendall(b"GET / HTTP/1.1\r\n")
headers = {"Host": "localhost", "X-Forwarded-Proto": "https"}
request = urllib.request.Request("http://127.0.0.1:8000/healthz", headers=headers)
assert urllib.request.urlopen(request, timeout=10).status == 200
EOF

# Nor do thousands of connections whose greeting never ends.
stack exec -T web python - <<'EOF' || fail "unfinished connections shut nginx to every other visitor"
import resource, socket, ssl
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
waiting = [socket.create_connection(("nginx", 443), 5) for _ in range(4500)]
for one in waiting:
    one.sendall(b"\x16\x03\x01\x02\x00\x01")
visitor = ssl._create_unverified_context().wrap_socket(
    socket.create_connection(("nginx", 443), 10), server_hostname="localhost"
)
visitor.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
assert visitor.recv(65536).startswith(b"HTTP/1.1 200")
EOF

# A request whose visitor left still counts until web is done with it, as web draws it anyway.
# With web held still, forty that are left at once have to meet the limit of one address.
stack pause web
stack exec -T worker python - <<'EOF' || fail "requests left at once are not counted against their address"
import socket, ssl, time
context = ssl._create_unverified_context()
def ask():
    nginx = socket.create_connection(("nginx", 443), 5)
    one = context.wrap_socket(nginx, server_hostname="localhost")
    one.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
    return one
for _ in range(40):
    left = ask()
    time.sleep(0.02)
    left.close()
last = ask()
last.settimeout(3)
answer = b""
while b"</html>" not in answer:
    answer += last.recv(65536)
assert answer.startswith(b"HTTP/1.1 429") and b'lang="fa"' in answer
EOF
stack unpause web

# Each side answers on its own name alone, and no other name gets an answer.
answers() {
    expected=$1
    shift
    got=$(curl -sk -o /dev/null -w '%{http_code} %{redirect_url}' "$@" || true)
    [ "${got% }" = "$expected" ] || fail "$* answered ${got% } instead of $expected"
}
answers 200 "$panel/smoke-panel/login/"
answers 200 "$panel/healthz"
answers 200 "$panel$css"
answers "302 $panel/smoke-panel/login/?next=/smoke-panel/" "$panel/smoke-panel/"
answers "302 https://localhost/" "$panel/"
answers "302 https://localhost$product?from=panel" "$panel$product?from=panel"
answers "302 https://localhost/admin/" "$panel/admin/"
for path in /smoke-panel/ /smoke-panel /smoke-panel/login/ /admin/; do
    answers 404 "$url$path"
done
answers 404 --header 'Host: localhost' "$panel/smoke-panel/login/"
answers "301 https://localhost$product" --resolve "www.localhost:$PREMSHOP_HTTPS_PORT:127.0.0.1" \
    "https://www.localhost:$PREMSHOP_HTTPS_PORT$product"
answers 000 --header 'Host: elsewhere.example' "$url/"
answers 000 --resolve "elsewhere.example:$PREMSHOP_HTTPS_PORT:127.0.0.1" \
    "https://elsewhere.example:$PREMSHOP_HTTPS_PORT/"
answers 000 "https://127.0.0.1:$PREMSHOP_HTTPS_PORT/"
answers 000 --header 'Host: elsewhere.example' "http://localhost:$PREMSHOP_HTTP_PORT/"
# Two films and their posters fit in the panel's product form and nowhere else.
head -c 11M /dev/zero >"$work/films"
answers 413 --data-binary "@$work/films" "$url/smoke-panel/catalog/product/add/"
answers 413 --data-binary "@$work/films" "$panel/smoke-panel/"
answers 403 --data-binary "@$work/films" "$panel/smoke-panel/catalog/product/add/"
# Django holds the same without nginx in front of it.
stack exec -T web python - <<'EOF' || fail "Django answers for one side on the other's name"
import http.client
def ask(host, path):
    web = http.client.HTTPConnection("127.0.0.1", 8000, timeout=10)
    web.request("GET", path, headers={"Host": host, "X-Forwarded-Proto": "https"})
    answer = web.getresponse()
    return answer.status, answer.getheader("Location")
assert ask("panel.localhost", "/smoke-panel/login/") == (200, None)
assert ask("panel.localhost", "/account/") == (302, "https://localhost/account/")
assert ask("localhost", "/smoke-panel/login/") == (404, None)
assert ask("localhost", "/smoke-panel") == (404, None)
assert ask("elsewhere.example", "/")[0] == 400
EOF
echo "smoke: the shop and the panel each answer on their own name, and no other name does"

# Every deploy runs roles.sql again, which also ends a grant given by hand.
stack exec -T db psql --quiet --username premshop --dbname premshop \
    --command "GRANT TRUNCATE ON payments_refund TO premshop_site"
stack exec -T db psql --quiet --username premshop --dbname premshop <"$here/roles.sql"
stack exec -T web python - <"$here/site_role.py" || fail "the site's database role is not as it should be"
# The commands an operator runs by hand, as that role.
stack exec -T web python manage.py verify_decrypt --allow-empty >/dev/null || fail "verify_decrypt failed"
stack exec -T -e DJANGO_SUPERUSER_PASSWORD="$(secret)" web python manage.py createsuperuser \
    --noinput --phone 09121110001 >/dev/null || fail "createsuperuser failed"
stack exec -T web python manage.py setup_panel_totp 09121110001 >/dev/null || fail "setup_panel_totp failed"
echo "smoke: the site's database role reads and writes rows and is refused everything else"

# Public media answers through nginx; legacy supplier avatars stay 404 across equivalent paths.
stack exec -T web python - <<'EOF'
from pathlib import Path
for rel, body in (
    ("products/smoke-ok.txt", "public-media-ok"),
    ("suppliers/smoke-orphan.txt", "private-supplier-avatar"),
):
    target = Path("/app/media") / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
EOF
[ "$(fetch /media/products/smoke-ok.txt)" = 200 ] || fail "public media did not answer 200"
for blocked in \
    /media/suppliers \
    /media/suppliers/ \
    /media/suppliers/smoke-orphan.txt \
    /media//suppliers/smoke-orphan.txt \
    /media/Suppliers/smoke-orphan.txt \
    /media/./suppliers/smoke-orphan.txt \
    /media/products/../suppliers/smoke-orphan.txt; do
    code=$(curl -sk --path-as-is -o /dev/null -w '%{http_code}' "$url$blocked")
    [ "$code" = 404 ] || fail "legacy supplier path $blocked answered $code instead of 404"
done

# Headers a visitor writes buy no fresh search budget: nginx overwrites X-Real-IP,
# and X-Forwarded-For is never read (apps/core/ratelimit.py).
limit=$(stack exec -T web python -c \
    'from apps.core.ratelimit import SEARCH_PER_IP; print(SEARCH_PER_IP.times)')
search() {
    curl -sk -o /dev/null -w '%{http_code}' -H "X-Forwarded-For: 198.51.100.$1" \
        -H "X-Real-IP: 192.0.2.$1" "$url/search/?q=smoke"
}
for n in $(seq "$limit"); do
    [ "$(search "$n")" = 200 ] || fail "search $n of $limit was refused"
done
[ "$(search 0)" = 429 ] || fail "forged X-Forwarded-For and X-Real-IP headers lifted the search limit"
# Another address still searches, so the limit counts the visitor nginx saw, not nginx.
other=$(stack exec -T web python - <<'EOF'
import socket, ssl
# The certificate made above for this run alone, unchecked as curl -k leaves it.
visitor = ssl._create_unverified_context().wrap_socket(
    socket.create_connection(("nginx", 443), 10), server_hostname="localhost"
)
visitor.sendall(b"GET /search/?q=smoke HTTP/1.1\r\nHost: localhost\r\n\r\n")
print(visitor.recv(65536).split()[1].decode())
EOF
)
[ "$other" = 200 ] || fail "a second address was refused search ($other): the limit counts nginx"
echo "smoke: forged client headers leave the search limit at $limit a minute per visitor"

# Plain HTTP leads to HTTPS, but for the proof a certificate authority fetches from each name.
proof=$work/tls/webroot/.well-known/acme-challenge
(umask 022 && mkdir -p "$proof" && echo ours >"$proof/smoke")
for name in localhost www.localhost panel.localhost; do
    answers "301 https://$name/" --header "Host: $name" "http://localhost:$PREMSHOP_HTTP_PORT/"
    [ "$(curl -s --header "Host: $name" \
        "http://localhost:$PREMSHOP_HTTP_PORT/.well-known/acme-challenge/smoke")" = ours ] \
        || fail "no certificate could be had for $name"
done

reply=$(stack exec -T redis redis-cli ping 2>&1 || true)
[[ $reply == *NOAUTH* ]] || fail "Redis answered without its password: $reply"
for svc in worker supplier-worker; do
    [[ $(stack ps --status running --services) == *"$svc"* ]] || fail "the $svc is not running"
    # A crash-looping worker is "running" between its restarts, and one that cannot
    # reach Redis may stay up and only log the error. Compose writes a container's
    # stderr, where Django logs, to its own stderr, so each log check reads both.
    cid=$(stack ps --all --quiet "$svc")
    [ "$(docker inspect --format '{{.RestartCount}}' "$cid")" = 0 ] || fail "the $svc restarted"
    svc_logs=$(stack logs --no-color "$svc" 2>&1)
    [[ $svc_logs != *Traceback* ]] || fail "the $svc logged a traceback"
done

# A token over HTTP, over HTTPS to Django, and over HTTPS while Django is down.
token=/track/smoke-private-token/
curl -s -o /dev/null "http://localhost:$PREMSHOP_HTTP_PORT$token"
fetch "$token" >/dev/null
stack stop web >/dev/null
[ "$(fetch /)" = 503 ] || fail "with web stopped, / did not answer 503"
heading=$(sed -n 's:.*<h1>\(.*\)</h1>.*:\1:p' "$here/nginx/maintenance.html")
grep -qF "$heading" "$work/page" || fail "the maintenance page lacks its heading"
fetch "$token" >/dev/null
logs=$(stack logs --no-color nginx web 2>&1)
[[ $logs == *"/track/"* && $logs != *smoke-private-token* ]] || fail "a tracking token reached a log"

echo "smoke: all checks passed for $commit"
