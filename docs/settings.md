# Controls

Open **Settings** from the navigator or from the configuration drawer. Use **Save settings** to apply changes.

## Appearance

Use **Theme** to choose **Dark** (the default) or **Light**.

## Application listener

**Bind address** controls which local IPv4 address or hostname the app listens on. **TCP port** is the listening port (1–65535). **Current listener** shows the address and port in use. Saved changes apply on restart if no startup override takes precedence. From highest to lowest, the order is command-line options, environment variables, saved values, then the defaults (`0.0.0.0:3320`). Restarting ends active RDP connections.

In Docker bridge mode, the app listens inside the container on port 3320. The address and port you open in a browser or use as a proxy upstream are set by the host's published endpoint in Compose. The current bridge file publishes host port 3320 on all interfaces. In the optional Linux host-network mode, `RDPTERMINAL_PUBLISH_ADDRESS` and `RDPTERMINAL_PUBLISH_PORT` in `.env` set the web listener directly. Saved listener fields take lower priority than either mode's startup configuration. See the README for deployment settings.

## Machine availability

Choose **Ping**, **NetAlertX**, both, or neither in the machine editor. You can connect to any saved machine regardless of its monitoring status.

| Control | When to use it |
| --- | --- |
| **Ping interval (seconds)** | Set how often RDPTerminal checks machines with **Ping** enabled. The default is 30 seconds (range 5–3600). Ping requires no additional service, but machines that block ICMP may appear offline. |
| **NetAlertX interval (seconds)** | Set how often RDPTerminal reads your existing NetAlertX inventory for machines that use it. The default is 60 seconds (range 15–3600). Results reflect NetAlertX's latest scan. A shorter interval fetches those results more often. |

Enable NetAlertX by itself to reuse its results without sending separate pings from RDPTerminal.

| Dot | Meaning |
| --- | --- |
| Green | RDP is connected. |
| Amber | RDP is connecting or disconnecting. |
| Blue | At least one enabled check reports online. |
| Red | Every enabled check reports offline. |
| Gray | Monitoring is off or the result is unknown. This includes a check still pending, expired, or failed, or a mix of offline and unknown. |

RDP connection and transition colors take priority. Hover over the machine to see each enabled check's result and observation time when available.

### Connect NetAlertX

1. In **NetAlertX API base URL**, enter the actual address of your NetAlertX REST API listener or its proxy. Include the scheme, any custom port, and any proxy base path. Use the API address that serves the device inventory. The address you use for the NetAlertX web interface may be different.
2. Paste the NetAlertX `API_TOKEN` into **NetAlertX bearer token**. Use HTTPS to protect the token in transit. Use HTTP only on a trusted private network, where the token travels unencrypted.
3. Click **Test Connection** to check the entered address and token. A successful test reports the number of devices returned. Click **Save settings**, then enable **NetAlertX** on the machines you want to monitor. [NetAlertX API documentation](https://docs.netalertx.com/API/)

Leave the token field blank to keep the saved token. When switching to a different API origin, enter its token or select **Clear stored token**.

With NetAlertX monitoring enabled, RDPTerminal can fill an empty MAC address when it finds a unique match for the machine's IP. After a MAC is saved, NetAlertX uses it to identify the machine. See [Machine configuration and Wake-on-LAN](machines.md) to retrieve or change a MAC.

## Backup and restore

Use **Download backup** to save an encrypted copy of your configuration, or **Restore backup** to replace the saved configuration with a compatible file. See [Backup and restore](backup-restore.md) for the restore requirements.
