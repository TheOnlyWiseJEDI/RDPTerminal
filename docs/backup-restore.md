# Backup and restore

A portable backup contains your saved machines and their credentials, graphics, monitoring and wake settings, saved Links, theme, saved listener, and NetAlertX settings and token. Browser preferences, browser sign-ins, live desktops, clipboard contents, recent monitoring results, and activity history stay outside the backup.

## Download a backup

1. Save any edits you want to include.
2. Open **Settings**, find **Backup and restore**, and click **Download backup**.
3. Enter and confirm a separate passphrase of 12–1024 characters, then click **Download backup** in the dialog.

Store the encrypted `.rdpbackup` file somewhere safe, and keep the passphrase separately, such as in a password manager. You need the passphrase to restore the file.

## Restore a backup

You can restore a compatible backup on this installation or another RDPTerminal installation. Restore replaces the destination's saved configuration and administrator password with the backed-up ones. Download a backup of the destination first if you want to keep its configuration.

1. Sign in to the destination. For a new installation, set an initial administrator password during setup.
2. Use **Disconnect all** and wait for every RDP connection to close, including those in the background.
3. In **Settings**, click **Restore backup**. Select the file and enter its backup passphrase and the destination's current administrator password. Confirm complete configuration replacement and click **Restore backup** in the dialog.
4. After **Configuration restored** appears, click **Sign in** and use the administrator password from the backup. Restore signs out every browser. The destination keeps its activity history and resumes monitoring with the restored settings.

The restored configuration applies immediately. Saved listener changes apply at the next restart when startup settings allow them. Check [Application listener](settings.md#application-listener) before restarting if the saved address or port changed.

Backups support up to 4 MiB of saved configuration. If a reverse proxy rejects a large restore upload, allow at least 6 MiB for the request body.
