"use strict";

const backupDialog = $("#backup-dialog");
const backupForm = $("#backup-form");
const backupSubmit = $("#backup-submit");
const backupError = $("#backup-error");
const backupCancel = backupForm.querySelector("[data-close-dialog]");
const backupFields = backupForm.elements;
let restoreMode = false;
let backupPending = false;
let restoreComplete = false;

function openBackup(restore) {
    restoreMode = restore;
    backupForm.reset();
    backupError.hidden = true;
    const label = restore ? "Restore backup" : "Download backup";
    $("#backup-title").textContent = label;
    backupSubmit.textContent = label;
    for (const section of backupForm.querySelectorAll("[data-download], [data-restore]")) {
        section.hidden = restore !== section.hasAttribute("data-restore");
    }
    for (const name of ["file", "replace", "admin_password", "confirmation"]) {
        const field = backupFields[name];
        field.disabled = field.closest("[hidden]") !== null;
        field.required = !field.disabled;
    }
    backupFields.passphrase.minLength = restore ? 1 : 12;
    backupDialog.showModal();
    (restore ? backupFields.file : backupFields.passphrase).focus();
}

function readBackup(file) {
    // Version 1 uses a 4 MiB plaintext limit plus at most 64 bytes of envelope overhead.
    if (!file || !file.size || file.size > 4 * 1024 ** 2 + 64) {
        throw new Error("Choose a backup file within the 4 MiB configuration limit.");
    }
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(",", 2)[1]);
        reader.onerror = () => reject(new Error("The backup file could not be read."));
        reader.readAsDataURL(file);
    });
}

async function downloadConfiguration(passphrase, confirmation) {
    if (passphrase !== confirmation) throw new Error("The backup passphrases do not match.");
    const response = await api("/api/backup/download", {passphrase, confirmation}, {download: true});
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1] ??
        "rdpterminal.rdpbackup";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

$("#download-backup").addEventListener("click", () => openBackup(false));
$("#restore-backup").addEventListener("click", () => openBackup(true));
backupCancel.addEventListener("click", () => backupDialog.close());
backupDialog.addEventListener("close", () => backupForm.reset());
backupDialog.addEventListener("cancel", event => {
    if (backupPending || restoreComplete) event.preventDefault();
});
backupForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (backupPending) return;
    backupPending = true;
    backupSubmit.disabled = true;
    backupCancel.disabled = true;
    backupError.hidden = true;
    const label = backupSubmit.textContent;
    backupSubmit.textContent = restoreMode ? "Restoring…" : "Encrypting…";
    if (restoreMode) {
        // The restore invalidates the current session. Leave its result visible until sign-in.
        reads++;
        writes++;
    }
    try {
        const passphrase = backupFields.passphrase.value;
        if (restoreMode) {
            const admin_password = backupFields.admin_password.value;
            const backup = await readBackup(backupFields.file.files[0]);
            await api("/api/backup/restore", {passphrase, admin_password, backup, replace: backupFields.replace.checked});
            restoreComplete = true;
            try {
                sessionStorage.removeItem("rdpterminal.selection");
                sessionStorage.removeItem("rdpterminal.selected-target");
            } catch {
                // Browser storage is optional.
            }
            backupForm.hidden = true;
            $("#backup-restored").hidden = false;
            backupDialog.setAttribute("aria-labelledby", "backup-restored-title");
            $("#backup-sign-in").focus();
        } else {
            await downloadConfiguration(passphrase, backupFields.confirmation.value);
            backupDialog.close();
            notify("Encrypted backup download started.");
        }
    } catch (error) {
        backupError.textContent = error.message;
        backupError.hidden = false;
    } finally {
        for (const name of ["passphrase", "confirmation", "admin_password"]) backupFields[name].value = "";
        if (restoreMode && !restoreComplete) writes--;
        backupPending = false;
        backupSubmit.textContent = label;
        backupSubmit.disabled = false;
        backupCancel.disabled = false;
    }
});
