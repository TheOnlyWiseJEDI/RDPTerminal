# Machine configuration and Wake-on-LAN

Open **Machines** and click **+** to add a machine, or select one in the table to edit it. Use **Save target** to apply your changes.

## Connection settings

| Field | What to enter |
| --- | --- |
| **Display name** | The name you want to see in the navigator. |
| **Host or IP address** | The address as reachable from the RDPTerminal deployment. |
| **RDP port** | The machine's TCP port for Remote Desktop. The default is 3389. |
| **Username** and **Domain (optional)** | The remote account name and, if required, its Windows domain. |
| **Password (optional)** | The remote account's password. Leave it blank when editing to keep the stored password, or select **Remove stored password** to clear it. |

Keep certificate verification enabled and use a trusted RDP certificate that matches the address you enter. **Allow an unverified RDP certificate** bypasses this check for the machine and makes it possible for another host to impersonate it. See [Certificate verification](deployment.md#certificate-verification) if a connection is rejected.

## Graphics

All three options start enabled for new machines. Save your changes, then disconnect and reconnect to apply them.

- **Font smoothing** makes text edges smoother. Try turning it off if you prefer sharper edges on your display.
- **RDP graphics pipeline (GFX)** uses the newer RDP graphics mode. Try turning it off if a machine has graphics compatibility problems.
- **Desktop background** shows the remote wallpaper. Turn it off if you want to reduce bandwidth use.

## Monitoring and MAC address

Select **Ping**, **NetAlertX**, both, or neither under **Availability / Monitoring**. Both start off. See [Availability monitoring](settings.md#machine-availability) to choose a check and interpret its results.

Enter the network adapter's **MAC address** if you know it. With NetAlertX configured, **Retrieve MAC** looks up the hostname or IP in the current form. Confirm any replacement and click **Save target** to keep it. See [NetAlertX setup](settings.md#connect-netalertx).

## Wake-on-LAN

1. Enable Wake-on-LAN on the target's firmware and network adapter. In the machine editor, enter the MAC address of the adapter that can wake it.
2. Enter the **Broadcast IPv4 address** for the target's subnet. The broadcast sends the wake request across that subnet so the sleeping adapter can receive it. Enter the **UDP port** your network uses for wake packets. The default is 9.
3. Save the machine. Choose **Wake on LAN** from its navigator menu or the Machines table. Clear the broadcast address to disable the action.

The target and network must support Wake-on-LAN. After the app confirms it sent the packet, check whether the machine starts. If it stays off, check the adapter settings, MAC address, broadcast address, UDP port, and firewall. Docker bridge networking may keep broadcasts from reaching the physical LAN. See [Wake-on-LAN in Docker](deployment.md#wake-on-lan-in-docker).
