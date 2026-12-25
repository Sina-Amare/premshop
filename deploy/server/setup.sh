#!/usr/bin/env bash
# Makes an empty Ubuntu 24.04 ready, as root. ADR-0039 says why it is built this way.
#
# First the relay, a small server abroad that carries the calls the shop's server cannot make
# itself. From any machine with the checkout:
#
#   scp deploy/server/setup.sh root@<relay>:
#   ssh root@<relay> bash setup.sh relay <shop server's address> [<supplier's host>...]
#
# Then the shop's server, from its checkout in /opt/premshop. The certificate is the relay's
# /etc/stunnel/relay.pem, which is no secret; without the last two everything is called directly.
#
#   bash deploy/server/setup.sh main [<relay's address> <relay's certificate>]
#
# It may run again at any time: it puts its own settings back and leaves the environment file, the
# certificates, the packages and the shop as they are. It turns passwords off for SSH, and stops
# before anything else until a key has let you in.
set -euo pipefail

# Where the relay leads, besides the hosts of the suppliers it is given.
LEADS_TO=(
    api.telegram.org api.smtp2go.com hc-ping.com github.com
    acme-v02.api.letsencrypt.org acme-staging-v02.api.letsencrypt.org
)
# A browser opens one or two, and a mobile network puts many visitors behind one address.
# nginx holds 4096 in all.
CONNECTIONS_PER_ADDRESS=200
SETTINGS=/etc/premshop

say() { echo "setup: $*"; }
fail() {
    echo "setup: stopped: $*" >&2
    exit 1
}
put() { install -D --mode "${2:-644}" /dev/stdin "$1"; }

# Unless sshd itself says no. (Not through `grep --quiet`: it ends the pipe early, and that counts
# as a failure here.)
password_opens_ssh() { [[ $(sshd -T) != *'passwordauthentication no'* ]]; }

key_was_used() {
    local who=${SUDO_USER:-root}
    ! password_opens_ssh \
        || [ -n "$(journalctl --quiet --identifier sshd --grep "^Accepted publickey for $who from")" ] \
        || fail "no key has let $who in yet, and from here on nothing else will. On your computer" \
            "run ssh-copy-id, sign in again without a password, and repeat this"
}

packages() {
    local missing=() one
    for one in "$@"; do
        dpkg --status "$one" >/dev/null 2>&1 || missing+=("$one")
    done
    # An update in the middle of a day could restart what the shop runs on.
    [ "${#missing[@]}" -gt 0 ] || return 0
    say "bringing the system up to date and installing ${missing[*]}"
    # The provider's own first steps hold apt for a while after the first start.
    cloud-init status --wait >/dev/null 2>&1 || true
    export DEBIAN_FRONTEND=noninteractive
    local apt=(apt-get --quiet --yes -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confold)
    dpkg --configure -a
    "${apt[@]}" update
    "${apt[@]}" upgrade --with-new-pkgs
    "${apt[@]}" install --no-install-recommends "${missing[@]}"
}

only_keys_open_ssh() {
    # Read before the provider's own file, which may allow passwords: the first word counts.
    put /etc/ssh/sshd_config.d/00-premshop.conf <<'END'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
END
    sshd -t
    systemctl try-reload-or-restart ssh
    ! password_opens_ssh || fail "SSH still takes passwords: something else in /etc/ssh says so"
}

# Docker opens its ports past ufw, so this stands before Docker's rules, at the first hook a packet
# meets. It is a table of its own: a flush of the rest would take Docker's and fail2ban's with it.
firewall() {
    local ssh
    ssh=$(sshd -T | sed -n 's/^port //p' | paste --serial --delimiters ,)
    # Only when it is on, since switching it off also resets a rule of Docker's.
    [[ $(ufw status 2>/dev/null || true) != *"Status: active"* ]] || ufw --force disable >/dev/null
    put $SETTINGS/firewall.nft <<END
table inet premshop
delete table inet premshop
table inet premshop {
    set visitors {
        type ipv4_addr
        size 65536
        flags dynamic
    }
    chain arriving {
        type filter hook prerouting priority mangle; policy drop;
        iifname { "lo", "docker0" } accept
        iifname "br-*" accept
        ct state established,related accept
        ct state invalid drop
        meta l4proto { icmp, ipv6-icmp } accept
        udp dport { 68, 546 } accept
        tcp dport { $ssh } accept
$1
    }
}
END
    nft --check --file $SETTINGS/firewall.nft
    put /etc/systemd/system/premshop-firewall.service <<END
[Unit]
Description=What reaches this server
DefaultDependencies=no
Wants=network-pre.target
Before=network-pre.target shutdown.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft --file $SETTINGS/firewall.nft

[Install]
WantedBy=sysinit.target
END
    put /etc/fail2ban/jail.d/premshop.local <<END
[sshd]
port = $ssh
END
    systemctl daemon-reload
    systemctl --quiet enable premshop-firewall fail2ban
    systemctl restart premshop-firewall fail2ban
}

upkeep() {
    timedatectl set-timezone Asia/Tehran
    # Security fixes, and the restart that some of them need, at the shop's quietest hour.
    put /etc/systemd/system/apt-daily-upgrade.timer.d/premshop.conf <<'END'
[Timer]
OnCalendar=
OnCalendar=*-*-* 03:30
RandomizedDelaySec=15m
Persistent=false
END
    put /etc/apt/apt.conf.d/52premshop <<'END'
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:45";
END
    put /etc/systemd/journald.conf.d/premshop.conf <<'END'
[Journal]
SystemMaxUse=300M
MaxRetentionSec=14day
END
    # Tried in turn, so that one out of reach stops nothing.
    put /etc/systemd/timesyncd.conf.d/premshop.conf <<'END'
[Time]
NTP=ir.pool.ntp.org time.cloudflare.com ntp.ubuntu.com
END
    # Swap is for what sleeps; Redis asks for the second line, to save while it serves.
    put /etc/sysctl.d/60-premshop.conf <<'END'
vm.swappiness = 10
vm.overcommit_memory = 1
END
    sysctl --quiet --load /etc/sysctl.d/60-premshop.conf
    if [ -z "$(swapon --show --noheadings)" ]; then
        fallocate --length 2G /swapfile
        chmod 600 /swapfile
        mkswap /swapfile >/dev/null
        swapon /swapfile
        echo '/swapfile none swap sw 0 0' >>/etc/fstab
    fi
    systemctl daemon-reload
    systemctl restart apt-daily-upgrade.timer systemd-journald systemd-timesyncd
}

# Before Docker is there, so that its first start already reads them.
docker_settings() {
    # A new version of Docker takes over the running containers instead of ending them.
    put /etc/docker/daemon.json <<'END'
{"live-restore": true, "bip": "172.17.0.1/16"}
END
    # The clock decides what the shop cancels and deletes. With no time server in reach the shop
    # starts all the same, by the clock of the machine under it, and scripts/alarm.py says so.
    put /etc/systemd/system/docker.service.d/premshop.conf <<'END'
[Unit]
Wants=time-sync.target
After=time-sync.target
END
    put /etc/systemd/system/systemd-time-wait-sync.service.d/premshop.conf <<'END'
[Service]
TimeoutStartSec=90
END
    systemctl daemon-reload
    systemctl --quiet enable systemd-time-wait-sync
}

# A proxy for the host and the containers. What it carries leaves inside TLS that only the relay
# can end, so that the names in it are read by nobody on the way.
road_to_relay() {
    put $SETTINGS/relay.pem <"$2"
    put /etc/stunnel/premshop.conf <<END
foreground = yes
client = yes
sslVersionMin = TLSv1.3

[relay]
accept = 172.17.0.1:3128
connect = $1:443
CAfile = $SETTINGS/relay.pem
verifyPeer = yes
# A greeting without a name looks like no browser's.
sni = relay.premshop.ir
END
    put /etc/systemd/system/stunnel@premshop.service.d/premshop.conf <<'END'
[Unit]
# Its address is Docker's.
After=docker.service

[Service]
Restart=always
RestartSec=5
END
    systemctl daemon-reload
    systemctl --quiet enable stunnel@premshop
    systemctl restart stunnel@premshop
    sed --in-place 's|^\(# \)\?HTTPS_PROXY=.*|HTTPS_PROXY=http://172.17.0.1:3128|' $SETTINGS/shop.env
    # systemd calls it started a moment before it listens.
    timeout 20 bash -c 'until : </dev/tcp/172.17.0.1/3128; do sleep 1; done' 2>/dev/null || true
    local host
    for host in "${LEADS_TO[@]}"; do
        if curl --silent --show-error --output /dev/null --max-time 20 --proxy http://172.17.0.1:3128 \
            "https://$host/"; then
            say "through the relay: $host answers"
        else
            say "through the relay: NO ANSWER from $host"
        fi
    done
}

shop_folders() {
    local checkout=$1 site
    install -d --mode 700 $SETTINGS /var/lib/premshop /var/backups/premshop
    # nginx reads it from inside its container, as a user of its own.
    install -d --mode 755 $SETTINGS/tls
    [ -e $SETTINGS/shop.env ] \
        || python3 "$checkout/scripts/environment.py" --env-file $SETTINGS/shop.env new
    site=$(sed -n 's/^SITE_URL=//p' $SETTINGS/shop.env)
    put $SETTINGS/settings <<END
export PREMSHOP_ENV_FILE=$SETTINGS/shop.env
export PREMSHOP_TLS_DIR=$SETTINGS/tls
export PREMSHOP_STATE_FILE=/var/lib/premshop/deploy.json
export PREMSHOP_BACKUP_DIR=/var/backups/premshop
export PREMSHOP_HEALTH_URL=$site/healthz
END
    # certbot's own timer knows neither the relay nor where nginx reads.
    systemctl --quiet disable --now certbot.timer
    # Backups stay for two days, and then one a day for two weeks.
    put /etc/cron.d/premshop <<END
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
MAILTO=""
7 * * * * root . $SETTINGS/settings && cd $checkout && { python3 scripts/deploy.py backup && { find "\$PREMSHOP_BACKUP_DIR" -name 'premshop-*.dump*' -mtime +1 '(' -mtime +14 -o ! -name '*T03*' ')' -delete; python3 scripts/offsite.py copy; }; } 2>&1 | logger -t premshop-backup
*/5 * * * * root . $SETTINGS/settings && cd $checkout && python3 scripts/alarm.py 2>&1 | logger -t premshop-alarm
23 5 * * * root . $SETTINGS/settings && cd $checkout && python3 scripts/certificate.py issue 2>&1 | logger -t premshop-certificate
END
}

main_server() {
    local checkout
    checkout=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
    [ "$checkout" = /opt/premshop ] || fail "the checkout belongs in /opt/premshop, not $checkout"
    [ $# -eq 0 ] || [ -r "${2:-}" ] || fail "with the relay's address goes its certificate"
    key_was_used
    docker_settings
    packages ca-certificates certbot curl docker.io docker-compose-v2 fail2ban git nftables \
        openssl python3-systemd stunnel4 systemd-timesyncd unattended-upgrades
    only_keys_open_ssh
    firewall "        # The set counts each address that has connections open, and forgets the others.
        ip version 4 tcp dport { 80, 443 } ct state new add @visitors { ip saddr ct count over $CONNECTIONS_PER_ADDRESS } drop
        ip version 4 tcp dport { 80, 443 } accept"
    upkeep
    shop_folders "$checkout"
    [ $# -eq 0 ] || road_to_relay "$1" "$2"
    say "ready. SSH takes keys alone; it and the ports 80 and 443 are open, and nothing else"
    say "next: fill in $SETTINGS/shop.env, then . $SETTINGS/settings and scripts/environment.py check"
}

relay_server() {
    [[ ${1:-} =~ ^[0-9]+(\.[0-9]+){3}$ ]] || fail "say the address of the shop's server"
    local shop=$1
    shift
    key_was_used
    packages ca-certificates curl fail2ban nftables openssl python3-systemd stunnel4 \
        systemd-timesyncd tinyproxy unattended-upgrades
    only_keys_open_ssh
    firewall "        ip saddr $shop tcp dport 443 accept"
    upkeep
    printf '^%s$\n' "${LEADS_TO[@]}" "$@" | sed 's/\./\\./g' | put /etc/tinyproxy/leads-to
    put /etc/tinyproxy/tinyproxy.conf <<'END'
User tinyproxy
Group tinyproxy
Listen 127.0.0.1
Port 8888
ConnectPort 443
Filter "/etc/tinyproxy/leads-to"
FilterExtended Yes
FilterDefaultDeny Yes
Timeout 120
MaxClients 100
DisableViaHeader Yes
Syslog On
LogLevel Notice
END
    if [ ! -e /etc/stunnel/relay.pem ]; then
        (umask 077 && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
            -days 7300 -subj /CN=relay -keyout /etc/stunnel/relay.key -out /etc/stunnel/relay.pem) \
            2>/dev/null
    fi
    put /etc/stunnel/premshop.conf <<'END'
foreground = yes
sslVersionMin = TLSv1.3
setuid = stunnel4
setgid = stunnel4

[relay]
accept = 443
connect = 127.0.0.1:8888
cert = /etc/stunnel/relay.pem
key = /etc/stunnel/relay.key
END
    put /etc/systemd/system/stunnel@premshop.service.d/premshop.conf <<'END'
[Service]
Restart=always
RestartSec=5
END
    systemctl daemon-reload
    systemctl --quiet enable tinyproxy stunnel@premshop
    systemctl restart tinyproxy stunnel@premshop
    say "ready. The shop's server alone reaches the relay, which leads to:"
    printf '  %s\n' "${LEADS_TO[@]}" "$@"
    say "next: copy /etc/stunnel/relay.pem from here to the shop's server"
}

setup() {
    [ "$(id --user)" = 0 ] || fail "this needs root"
    [ "$(. /etc/os-release && echo "$ID $VERSION_ID")" = "ubuntu 24.04" ] \
        || fail "this is written for Ubuntu 24.04"
    case ${1:-} in
        main) main_server "${@:2}" ;;
        relay) relay_server "${@:2}" ;;
        *) fail "say main or relay" ;;
    esac
    if [ -e /run/reboot-required ]; then
        say "the update asks for one restart; do it now: systemctl reboot"
    fi
}

# All of it is read before anything runs: a checkout may change this file meanwhile.
setup "$@"
exit
