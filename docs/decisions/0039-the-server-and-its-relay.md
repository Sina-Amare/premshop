# ADR-0039 — The server, its relay, and what reaches either

**Status:** Accepted · 2026-12-25 · amended 2027-01-01

**Amendment — 2027-01-01: the relay opens the road.** On the night of 2026-12-31 most connections from the shop's server to servers abroad began to hang after the greeting: of 238 packets it sent on the stalled ones, 4 arrived. Another port, TLS 1.2, smaller packets and SSH from the shop's server failed alike. So the relay now calls the shop's server and keeps one SSH connection open, inside TLS, on which the shop's server reaches the proxy; it passed 300 of 300 where the old road passed 12 of 60. SSH without the TLS around it passed none. This replaces the road in *The relay* below. What was said against SSH is met this way: the relay's key opens one address to listen on and no shell, port 8443 answers the relay alone, and from outside the login is a TLS connection. The relay has no open port but its SSH.

**Context.** One person rents the server and sets it up once, perhaps again in a hurry after a loss. It stands inside Iran, close to the customers and to SMS.ir. From there Telegram, some suppliers and the monitor may be out of reach, and Docker's own package source may refuse its address.

**Decision.** `deploy/server/setup.sh` makes an empty Ubuntu 24.04 ready, in one of two modes, and may run again at any time.

*The way in.* SSH takes keys alone. The script first looks in the server's own log for a sign-in with a key and stops without one, so nobody is locked out. Everything runs as root: Docker and the environment file ask for it, and a second account that may use Docker would be root under another name.

*The firewall.* Docker opens its published ports before ufw sees a packet, so the rules stand in an nftables table of their own at the first hook, ahead of Docker's. SSH, 80 and 443 are open. One address may hold 200 connections to the web: a mobile network puts many customers behind one, and nginx holds 4096 in all.

*Upkeep.* Docker comes from Ubuntu, with security fixes for as long as the system has them. Those arrive at night, with a restart an hour later when one needs it, and Docker is replaced under running containers. At a start Docker waits for a time server for 90 seconds; with none in reach the shop runs by the machine's clock and the alarm says so.

*The relay.* A small server abroad carries the calls that the shop's cannot make.

- It leads to a list of hosts and nowhere else, and only the shop's server reaches it.
- A plain proxy would name each host in clear text on the way out of the country, where a filter reads it. So the road between the two servers is TLS (stunnel), and the proxy (tinyproxy) listens on the relay's own loopback. Since 2027-01-01 it is the relay that opens it (the amendment above).
- To the site it is an ordinary `HTTPS_PROXY`, at an address that the containers and the server share. What the site says to Telegram stays encrypted end to end; the relay sees names, not contents.
- SMS and mail do not take it. A supplier can be named in `NO_PROXY`.

*The certificate.* `scripts/certificate.py issue` runs daily and asks Let's Encrypt through the relay, by a proof over port 80 for the shop, its `www.` and the panel. A certificate reaches nginx only when a browser would take it for all three. `install` does the same for a bought one, which is the way out of a long cut from the world.

*The environment file.* `scripts/environment.py new` writes it once from `.env.example` with every secret that nobody has to know. `check` names what is left, and prints no value.

**Alternatives.** *Ansible or another tool:* one more thing to install and learn, for two servers. *ufw with Docker's own chain:* two sets of rules that each change the other. *A VPN between the servers:* it reaches the whole server, and its protocols are the first to be blocked. *SSH as the tunnel:* the relay would hold an account for the shop's server, and a login that lasts for weeks stands out. *The whole shop abroad:* SMS.ir and the payment gateways expect calls from inside the country. *A certificate by a DNS record:* the registrar's key would have to lie on the server. *Email on each failed renewal:* the alarm already tells of a certificate two weeks before its end.

**Consequences.** Two servers to pay for and to rent again after a loss; without the relay the shop sells, sends its SMS and mail, and only Telegram, the suppliers' lists and the alarm stop. A shop that nobody deployed for months still gets its system's fixes, and may be away for a minute at 04:45. The images' fixes come only with a deploy.

**Revisit when** the shop has a second server for itself, or a CDN stands in front of it: the limit for each address would then count the CDN.
