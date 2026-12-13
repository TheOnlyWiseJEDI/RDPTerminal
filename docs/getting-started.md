# Getting started

RDPTerminal puts your remote desktops in a browser. It keeps RDP connections running on the server so you can switch desktops, close the browser, or return from another device.

## Sign in and add a machine

Open the RDPTerminal address and sign in with the administrator password set during installation. For installation and updates, see the README that accompanies RDPTerminal.

1. Open **Machines** at the top of the navigator and click **+**.
2. Enter a display name, the machine's hostname or IP address, and your remote desktop username. Keep port 3389 unless the machine uses a different RDP port. Enter a domain and password if your remote account needs them.
3. Click **Save target** and close the drawer. See [Machine configuration and Wake-on-LAN](machines.md) for certificate, graphics, and monitoring options.

## Open and switch desktops

Double-click the machine in the navigator to connect. Once connected, click the desktop to send keyboard input to it.

To switch to another live desktop, single-click its name. You can also single-click a connected machine after signing back in to return to its live desktop. Open a new connection to another machine by double-clicking its name.

To end a connection, right-click the machine and choose **Disconnect**. Use **Disconnect all** at the bottom of the navigator to end background connections too. See [what happens to your connections](workspace.md#connection-lifetime) when you close the browser, log out, or reconnect.

Use the information icon near **Disconnect all** to reopen **Documentation**. For access from another device, see [HTTPS and trusted access](deployment.md#https-and-trusted-access).
