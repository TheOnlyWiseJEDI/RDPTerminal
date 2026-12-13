# Using RDPTerminal

## Work with machines

- **Single-click** to select a machine and return to its desktop if it is already connected.
- **Double-click** to open a connection or restart the RDP connection for a connected machine. For keyboard access, press **Enter** on a machine to connect or return to its live desktop.
- **Right-click** or press **Shift+F10** to open actions for a machine. Use **Connect**, **Disconnect**, **Edit**, or **Wake on LAN** as available.
- Choose **Full Screen** from the connected machine's menu to show its desktop fullscreen. Press **Esc** or use the browser's fullscreen controls to exit.

Hover over a machine to see its connection and monitoring status. See [Availability monitoring](settings.md#machine-availability) for the status colors.

## Resize the workspace

Drag the navigator's right edge to change its width. Tab to the divider and use Left or Right to resize it with the keyboard.

Open **Machines**, **Settings**, or **Log** from the icons at the top of the navigator. Drag the top edge of the configuration drawer to adjust its height, or use the header buttons to minimize, maximize, restore, or close it. In **Machines** and **Links**, drag the handle below the table to give the list or form more room. Focus either horizontal handle and use Up or Down to resize it with the keyboard. The browser remembers these sizes.

## Display and clipboard

Resizing the browser or navigator, or entering fullscreen, can change the remote resolution while the connection stays open. If a machine keeps its original resolution, RDPTerminal scales its display down to fit when needed.

Click inside the desktop first. On HTTPS, use **Ctrl+C** and **Ctrl+V** (**Cmd+C** and **Cmd+V** on Mac) to copy and paste plain text between the desktop and your device. Allow clipboard access if the browser asks. Paste large text in smaller pieces if it exceeds the 256 KiB limit.

If ordinary paste fails, try **Ctrl+Shift+V** (**Cmd+Shift+V** on Mac) to read the local clipboard. After copying text in the remote desktop, use **Ctrl+Shift+C** (**Cmd+Shift+C** on Mac) if the browser needs a separate action to copy the received text to your device.

## Saved Links

Open the **Links** tab in the drawer and use **+** to save a display name and HTTP or HTTPS address. Click a saved link in the navigator to open it in a new local browser tab using your device's network and browser cookies. Right-click a link for **Open in new tab** and **Edit link**.

## Connection lifetime

Switching machines, closing the browser, or using **Log out** leaves RDP connections running. Sign back in and single-click a connected machine to return. If you open that desktop from another browser, control moves to the browser that just opened it.

Use **Disconnect** for one machine or **Disconnect all** for every active connection, including those in the background. **Disconnect all** asks for confirmation and keeps you signed in. To end your work in Windows as well, sign out from within the remote desktop before disconnecting.

Disconnecting or restarting an RDP connection ends the connection to Windows. The remote machine's session policy determines whether you can resume your Windows desktop afterward. Restarting RDPTerminal or guacd (its RDP gateway) ends all active connections. After an RDPTerminal restart, sign in again. Double-click the machines you want to open again.
