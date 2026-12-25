#!/bin/sh
# Starts nginx, or tests its files (-t), or has the running one take them up (reload).
# The site's two names come from SITE_URL and PANEL_URL of the environment file, the lines
# Django reads, and are written into premshop.conf here.
set -eu

host() {
    host=${1#*://}
    host=${host%%/*}
    echo "${host%%:*}"
}
SITE_URL=${SITE_URL%/}
SHOP_HOST=$(host "$SITE_URL")
PANEL_HOST=$(host "$PANEL_URL")
export SITE_URL SHOP_HOST PANEL_HOST ADMIN_PATH
# nginx's own variables look the same, so the four are named. Moved into place whole: at a
# start and a reload together, one of them would read what the other has half written.
envsubst '$SITE_URL $SHOP_HOST $PANEL_HOST $ADMIN_PATH' \
    </etc/nginx/conf.d/premshop.conf >"/run/premshop.$$"
mv "/run/premshop.$$" /run/premshop.conf

if [ "${1:-}" = reload ]; then
    # From inside, and to the main process: nginx may have started this moment and not have
    # written its pid yet. The shell's own `kill`: the image has no program of that name.
    kill -HUP 1
    exit
fi
exec nginx -c /etc/nginx/conf.d/nginx.conf "$@"
