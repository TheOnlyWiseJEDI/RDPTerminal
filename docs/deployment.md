# HTTPS, security and troubleshooting

## HTTPS and trusted access

The default Docker bridge configuration publishes the web port on all IPv4 interfaces. Use direct HTTP only on a trusted or restricted network. For remote access, use an HTTPS reverse proxy and enable `RDPTERMINAL_SECURE_COOKIE=1` so the browser sends the session cookie over HTTPS. Keep the upstream HTTP endpoint private and keep guacd off public networks. See the RDPTerminal README for Docker Hub installation, proxy settings and upgrades.

## Certificate verification

The browser checks the certificate for the RDPTerminal website. Separately, each remote desktop should present a trusted RDP certificate that matches its saved hostname or address. If RDP certificate validation fails, check the address and certificate first. Use [the machine's certificate option](machines.md#connection-settings) only if you knowingly accept the risk of impersonation.

## Docker Ping package

Debian Bookworm's `iputils-ping` remains affected by CVE-2025-47268. A crafted ICMP Echo Reply can disrupt Ping or produce incorrect measurements. Availability monitoring is optional and advisory. This issue applies to the Ping check when it is enabled. [Debian security tracker](https://security-tracker.debian.org/tracker/CVE-2025-47268)

## Upstream guacd security

RDPTerminal uses the official `guacamole/guacd:1.6.0` image, which bundles FreeRDP 2.11.7 and uses Alpine Linux 3.18. Alpine 3.18 reached the end of regular support on May 9, 2025. [Apache Guacamole 1.6.0 release](https://guacamole.apache.org/releases/1.6.0/) · [Apache image build](https://github.com/apache/guacamole-server/blob/1.6.0/Dockerfile) · [Alpine support dates](https://alpinelinux.org/releases/)

- **CVE-2026-25941.** A malicious or compromised RDP server can trigger an out-of-bounds read in affected FreeRDP clients when the RDP graphics channel (GFX) is negotiated. The bundled version is affected, and the issue can cause a client crash or disclose memory. [FreeRDP advisory](https://github.com/FreeRDP/FreeRDP/security/advisories/GHSA-3546-x645-5cf8)
- **CVE-2026-45700.** The FreeRDP advisory describes a planar bitmap decoder flaw affecting some third-party decoding integrations. Whether an RDP server can reach the affected path through this guacd build remains unverified. [FreeRDP advisory](https://github.com/FreeRDP/FreeRDP/security/advisories/GHSA-mpxh-8fq3-x8mh) · [Debian security tracker](https://security-tracker.debian.org/tracker/CVE-2026-45700)

Connect only to trusted RDP targets and keep guacd inaccessible to untrusted clients. Reassess these findings when Apache publishes a new stable guacd image. [Apache Guacamole releases](https://guacamole.apache.org/releases/)

## Troubleshoot sign-in, connections and clipboard

- **Sign-in fails or sends you back to the login page.** Open the configured HTTPS address. If the URL or cookie settings changed, clear cookies for the site and try again. Ask the administrator to check the configured origin and secure-cookie settings if the problem continues.
- **RDP fails to connect.** Check that the machine is on, Remote Desktop is enabled, and the account can sign in remotely. Verify the saved hostname, port, username, and domain, and confirm the deployment can reach the machine's RDP port.
- **The desktop is blank.** Single-click the connected machine to reopen its view. If it stays blank, double-click it to restart the RDP connection. An intermittent display issue in guacd 1.6.0 can cause a blank desktop. [Apache Guacamole issue GUACAMOLE-2270](https://issues.apache.org/jira/browse/GUACAMOLE-2270)
- **Clipboard does not work.** Check that you are using HTTPS and that your browser allows clipboard access. Click the desktop and try the [clipboard shortcuts](workspace.md#display-and-clipboard).
- **Availability looks wrong.** Hover over the machine to see which check returned the result. Check for blocked ICMP if Ping fails. For NetAlertX, use **Test Connection** in Settings and check the device's MAC or address and last scan in NetAlertX. See [Availability monitoring](settings.md#machine-availability).

Open **Log** and click **Refresh** to check recent RDPTerminal activity.

## Wake-on-LAN in Docker

If the packet is sent but the machine stays off, start with the [Wake-on-LAN settings](machines.md#wake-on-lan). A broadcast sent from Docker's bridge may never reach the physical LAN. The optional Linux host-network configuration can send broadcasts from the Docker host's network. It still depends on the target and network allowing Wake-on-LAN. The same `compose.host.yaml` override works with `compose.release.yaml` and `docker-compose.yaml` and publishes guacd only on loopback.
