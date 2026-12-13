"use strict";

const $ = selector => document.querySelector(selector);
const desktop = $("#desktop");
const rdpSurface = $("#rdp-surface");
const overlay = $("#overlay");
const context = $("#context");
const forms = {
    targets: $("#target-form"),
    websites: $("#website-form"),
};
const settingsForm = $("#settings-form");
const retrieveMacButton = $("#retrieve-mac");
const testNetAlertX = $("#test-netalertx");
const disconnectAll = $("#disconnect-all");
const quickLinks = [...document.querySelectorAll("[data-quick-tab]")];
const tabs = [...drawer.querySelectorAll("[data-tab]")];
const savedTab = drawerPreference("tab");
let activeTab = tabs.some(tab => tab.dataset.tab === savedTab) ? savedTab : "targets";
let settingsDirty = false;
let savingSettings = false;
let disconnectingAll = false;
const waking = new Set();
const inFlight = new Set();
const reconnectRequests = new Set();
const deleting = new Set();
const kinds = ["targets", "websites"];
let inventory = {targets: [], websites: [], theme: "dark"};
let selected = null;
try {
    const saved = JSON.parse(sessionStorage.getItem("rdpterminal.selection"));
    if (saved?.kind === "targets" && Number.isSafeInteger(saved.id) && saved.id > 0) selected = saved;
    else {
        const restored = Number(sessionStorage.getItem("rdpterminal.selected-target"));
        if (Number.isSafeInteger(restored) && restored > 0) selected = {kind: "targets", id: restored};
    }
} catch {
    // Session storage is optional.
}
let contextRow = null;
let editor = null;
let noticeTimer;
let reads = 0;
let writes = 0;

async function api(path, data, {download = false} = {}) {
    const options = data === undefined ? {} : {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-RDP-Request": "1"},
        body: JSON.stringify(data),
    };
    const response = await fetch(path, options);
    if (response.status === 401) location.replace("/login");
    if (download && response.ok) return response;
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    return result;
}

async function mutate(path, data = {}) {
    reads++;
    writes++;
    try {
        return await api(path, data);
    } finally {
        if (--writes === 0 && path !== "/api/logout") refreshState();
    }
}

function notify(message) {
    const notice = $("#notice");
    clearTimeout(noticeTimer);
    notice.textContent = message;
    notice.hidden = false;
    noticeTimer = setTimeout(() => { notice.hidden = true; }, 4500);
}

function record(kind, id) {
    return inventory[kind].find(item => item.id === id);
}

function rowItem(row) {
    return record(row.dataset.kind, Number(row.dataset.id));
}

function showSelection(retry = false) {
    const item = selected ? record("targets", selected.id) : null;
    const state = reconnectRequests.has(item?.id) ? "connecting" : item?.state;
    const activeId = state === "connected" ? item.id : null;
    rdpSurface.dataset.targetId = activeId ? String(activeId) : "";
    viewRemote(activeId, retry);
    const status = $("#rdp-state");
    status.textContent = item?.error || ({
        connecting: "Establishing connection...",
        disconnecting: "Disconnecting…",
    }[state] ?? "");
    status.hidden = !status.textContent;
    for (const row of document.querySelectorAll("#targets .row")) {
        const current = selected?.id === Number(row.dataset.id);
        row.setAttribute("aria-current", String(current));
    }
}

function selectTarget(item) {
    selected = {kind: "targets", id: item.id};
    try {
        sessionStorage.setItem("rdpterminal.selection", JSON.stringify(selected));
        sessionStorage.removeItem("rdpterminal.selected-target");
    } catch {
        // Session storage is optional.
    }
    showSelection(true);
}

function websiteLink(id) {
    const link = document.createElement("a");
    link.href = `/api/websites/${id}/open`;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
}

function observedAgo(timestamp) {
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - timestamp));
    if (seconds < 10) return "just now";
    if (seconds < 60) return `${Math.floor(seconds / 10) * 10}s ago`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
    return `${Math.floor(seconds / 3600)}h ago`;
}

function updateMachineStatus(row, item) {
    if (row.dataset.state !== item.state) row.dataset.state = item.state;
    if (row.dataset.availability !== item.availability.indicator) row.dataset.availability = item.availability.indicator;
    const sources = item.availability.sources;
    const lines = [`RDP ${item.state}`];
    for (const [key, label] of [["ping", "Ping"], ["netalertx", "NetAlertX"]]) {
        const source = sources[key];
        if (!source) continue;
        const observation = source.observed_at ?
            ` Last observation ${observedAgo(source.observed_at)} (${new Date(source.observed_at * 1000).toLocaleString()}).` : "";
        const check = source.checked_at && source.checked_at !== source.observed_at ?
            ` Checked ${new Date(source.checked_at * 1000).toLocaleString()}.` : "";
        lines.push(`${label} ${source.state}. ${source.reason}${observation}${check}`);
    }
    if (!Object.keys(sources).length) lines.push("Monitoring disabled.");
    const title = [item.name, ...lines].join("\n");
    const label = [item.name, ...lines].join(", ");
    if (row.title !== title) row.title = title;
    if (row.getAttribute("aria-label") !== label) row.setAttribute("aria-label", label);
}

function renderList(kind, items) {
    const list = $("#" + kind);
    const existing = new Map([...list.children].map(row => [Number(row.dataset.id), row]));
    const focusedId = document.activeElement?.dataset.kind === kind ? document.activeElement.dataset.id : null;
    let index = 0;
    for (const item of items) {
        let row = existing.get(item.id);
        if (!row) {
            if (kind === "targets") {
                row = document.createElement("button");
                row.type = "button";
            } else {
                row = websiteLink(item.id);
                row.append($("#globe").content.cloneNode(true));
            }
            row.className = "row";
            row.dataset.kind = kind;
            row.dataset.id = item.id;
            row.setAttribute("aria-haspopup", "menu");
            row.append(document.createElement("span"));
        }
        const label = row.querySelector("span");
        if (label.textContent !== item.name) label.textContent = item.name;
        if (kind === "websites") row.title = item.name;
        if (list.children[index] !== row) list.insertBefore(row, list.children[index] ?? null);
        existing.delete(item.id);
        index++;
    }
    for (const row of existing.values()) row.remove();
    if (focusedId && !document.activeElement?.matches(".row")) {
        list.querySelector(`[data-id="${focusedId}"]`)?.focus({preventScroll: true});
    }
}

function recordColumns(kind, item) {
    if (kind === "targets") return [item.name, item.host, item.port, item.mac_address];
    return [item.name];
}

const monitoringFields = ["monitor_ping", "monitor_netalertx"];

const machineActions = {connect: "Connect", wake: "Wake on LAN", edit: "Edit", delete: "Delete",
    disconnect: "Disconnect", fullscreen: "Full Screen"};

function wakeUnavailable(item) {
    if (!item.mac_address) return "Save a MAC address for this machine first.";
    if (!item.wake_broadcast) return item.legacy_wake_conflict ?
        "Review conflicting wake destinations in the machine editor." :
        "Save a broadcast address in the machine editor first.";
    if (waking.has(item.id)) return "Sending a wake packet…";
    return "";
}

function machineActionUnavailable(action, item) {
    switch (action) {
    case "connect":
        return disconnectingAll || inFlight.has(item.id) || item.state === "disconnecting" ?
            "Wait for the connection operation to finish." : "";
    case "disconnect":
        return canDisconnect(item.state) && !disconnectingAll && !inFlight.has(item.id) ?
            "" : "This machine has no RDP connection available to disconnect.";
    case "fullscreen":
        if (!document.fullscreenEnabled || !desktop.requestFullscreen) return "Full Screen is unavailable in this browser.";
        return item.state === "connected" ? "" : "Connect to this machine before entering Full Screen.";
    case "wake":
        return wakeUnavailable(item);
    case "delete":
        if (deleting.has(item.id)) return "Deleting this machine…";
        return ["connected", "connecting", "disconnecting"].includes(item.state) ?
            "Disconnect this machine before deleting it." : "";
    default:
        return "";
    }
}

function describeMachineAction(button, item) {
    const action = button.dataset.machineAction;
    const reason = machineActionUnavailable(action, item);
    const label = machineActions[action];
    button.setAttribute("aria-disabled", String(Boolean(reason)));
    button.title = reason || label;
    if (reason) button.setAttribute("aria-description", reason);
    else button.removeAttribute("aria-description");
}

function machineActionButton(action, item, activate) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.machineAction = action;
    button.dataset.machineId = item.id;
    button.className = "machine-action";
    button.setAttribute("aria-label", `${machineActions[action]} ${item.name}`);
    button.append($("#machine-icons").content.querySelector(`[data-icon="${action}"]`).cloneNode(true));
    button.addEventListener("click", event => {
        event.stopPropagation();
        const current = record("targets", item.id);
        if (current && !machineActionUnavailable(action, current)) activate(current);
    });
    return button;
}

function updateMachineActions() {
    const targets = new Map(inventory.targets.map(item => [item.id, item]));
    for (const button of document.querySelectorAll("[data-machine-action]")) {
        const item = targets.get(Number(button.dataset.machineId));
        if (item) describeMachineAction(button, item);
    }
}

function renderManagement(kind, items) {
    const list = $("#manage-" + kind);
    const focused = document.activeElement;
    const id = focused.dataset.edit;
    list.replaceChildren(...items.map(item => {
        const row = document.createElement("tr");
        for (const value of recordColumns(kind, item)) row.insertCell().textContent = value;
        const button = document.createElement("button");
        button.type = "button";
        button.dataset.edit = item.id;
        button.textContent = item.name;
        button.setAttribute("aria-pressed", String(editor?.kind === kind && editor.id === item.id));
        row.cells[0].replaceChildren(button);
        row.addEventListener("click", () => editRecord(kind, record(kind, item.id)));
        if (kind === "targets") {
            const dot = document.createElement("span");
            dot.className = "machine-status";
            dot.setAttribute("aria-hidden", "true");
            const name = document.createElement("span");
            name.className = "machine-table-value";
            name.textContent = name.title = item.name;
            button.replaceChildren(dot, name);
            const host = document.createElement("span");
            host.className = "machine-table-value";
            host.textContent = host.title = item.host;
            row.cells[1].replaceChildren(host);
            for (const field of monitoringFields) {
                const enabled = Boolean(item[field]);
                const cell = row.insertCell();
                cell.className = "monitoring-config";
                cell.dataset.enabled = String(enabled);
                cell.setAttribute("aria-label", enabled ? "Enabled" : "Disabled");
                cell.textContent = enabled ? "✓" : "—";
            }
            const actions = document.createElement("div");
            actions.className = "machine-actions";
            row.insertCell().append(actions);
            for (const [action, activate] of [
                ["connect", target => connectionAction(target, "connect", true)],
                ["wake", wakeTarget],
                ["edit", openTargetEditor],
                ["delete", target => deleteRecord(kind, target)],
            ]) actions.append(machineActionButton(action, item, activate));
        }
        return row;
    }));
    if (!focused.isConnected) {
        if (id) list.querySelector(`[data-edit="${id}"]`)?.focus({preventScroll: true});
        const {machineId, machineAction} = focused.dataset;
        if (machineId) list.querySelector(`[data-machine-action="${machineAction}"][data-machine-id="${machineId}"]`)
            ?.focus({preventScroll: true});
    }
}

function applyState(next) {
    const previous = inventory;
    const previousSelection = selected && record("targets", selected.id);
    inventory = next;
    for (const id of reconnectRequests) {
        if (!inFlight.has(id)) reconnectRequests.delete(id);
    }
    document.documentElement.dataset.theme = next.theme;
    renderSettings();
    if (selected && !record("targets", selected.id)) selected = null;
    const rows = items => items.map(({id, name}) => [id, name]);
    for (const kind of kinds) {
        if (JSON.stringify(rows(previous[kind])) !== JSON.stringify(rows(next[kind]))) renderList(kind, next[kind]);
    }
    for (const [index, row] of [...$("#targets").children].entries()) updateMachineStatus(row, next.targets[index]);
    for (const kind of Object.keys(forms)) {
        const managed = items => items.map(item => [item.id, ...recordColumns(kind, item),
            ...monitoringFields.map(field => item[field])]);
        if (JSON.stringify(managed(previous[kind])) !== JSON.stringify(managed(next[kind]))) {
            renderManagement(kind, next[kind]);
        }
    }
    for (const [index, row] of [...$("#manage-targets").rows].entries()) {
        const status = row.querySelector(".machine-status");
        const source = $("#targets").children[index];
        const title = source.title.slice(next.targets[index].name.length + 1);
        const button = status.parentElement;
        if (button.title !== title) {
            button.title = title;
            button.setAttribute("aria-description", title.replaceAll("\n", " "));
        }
        status.dataset.state = source.dataset.state;
        status.dataset.availability = source.dataset.availability;
    }
    updateDisconnectAll();
    if (contextRow && !contextRow.isConnected) closeContext();
    const current = selected && record("targets", selected.id);
    if (previousSelection?.id !== current?.id || previousSelection?.state !== current?.state ||
            previousSelection?.error !== current?.error ||
            (current?.state === "connected" && !rdpSurface.dataset.targetId)) showSelection();
}

function renderSettings(reset = false) {
    const settings = inventory.settings;
    if (!settings) return;
    const fields = settingsForm.elements;
    const effective = $("#effective-listener");
    const address = `Current listener ${settings.effective_host}:${settings.effective_port}`;
    if (effective.textContent !== address) effective.textContent = address;
    const pending = $("#pending-listener");
    const overridden = [];
    if (settings.bind_host_overridden) overridden.push("bind address");
    if (settings.bind_port_overridden) overridden.push("TCP port");
    pending.hidden = !settings.restart_required && !overridden.length;
    let saved = `Saved ${settings.bind_host}:${settings.bind_port}.`;
    if (overridden.length) saved += ` Startup overrides ${overridden.join(" and ")}.`;
    if (settings.restart_required) saved += " Restart required.";
    if (pending.textContent !== saved) pending.textContent = saved;
    if (!settingsDirty) {
        fields.theme.value = inventory.theme;
        for (const key of ["bind_host", "bind_port", "ping_interval", "netalertx_interval", "netalertx_url"]) {
            const value = String(settings[key]);
            if (fields[key].value !== value) fields[key].value = value;
        }
        if (reset) {
            fields.netalertx_token.value = "";
            fields.clear_netalertx_token.checked = false;
            $("#netalertx-result").hidden = true;
            $("#settings-error").hidden = true;
        }
        $("#netalertx-token-hint").hidden = !settings.has_netalertx_token;
        $("#clear-netalertx-token").hidden = !settings.has_netalertx_token;
    }
    $("#netalertx-http-warning").hidden = !/^http:\/\//i.test(fields.netalertx_url.value.trim());
}

async function refreshState() {
    if (writes) return;
    const request = ++reads;
    try {
        const next = await api("/api/state");
        if (request === reads) applyState(next);
    } catch (error) {
        if (request === reads) notify(error.message);
    }
}

async function connectionAction(target, action, reveal = false) {
    if (!target || disconnectingAll || inFlight.has(target.id) || reconnectRequests.has(target.id)) return;
    if (action === "connect") {
        if (reveal && !drawer.hidden && !closeDrawer()) return;
        selectTarget(target);
        if (!["disconnected", "failed"].includes(target.state)) return;
    } else if (action === "reconnect") {
        if (target.state !== "connected") return;
    } else if (!canDisconnect(target.state)) {
        return;
    }
    inFlight.add(target.id);
    updateDisconnectAll();
    let next;
    try {
        const data = action === "disconnect" ? {} : workspaceDimensions({initial: true});
        if (!data) {
            notify("The desktop workspace must be visible to connect.");
            return;
        }
        if (action === "reconnect") {
            reconnectRequests.add(target.id);
            selectTarget(target);
        }
        next = await mutate(`/api/targets/${target.id}/${action}`, data);
    } catch (error) {
        if (reconnectRequests.delete(target.id)) showSelection();
        notify(error.message);
    } finally {
        inFlight.delete(target.id);
        // The response closes the duplicate-click window before the next poll.
        if (next && !writes) applyState(next);
        else updateDisconnectAll();
    }
}

function canDisconnect(state) {
    return ["connecting", "connected"].includes(state);
}

let fullscreenTrigger;

async function fullscreenTarget(item) {
    if (machineActionUnavailable("fullscreen", item)) return;
    fullscreenTrigger = document.activeElement;
    try {
        // The request must run during the menu gesture, before attaching a viewer.
        await desktop.requestFullscreen();
        const target = record("targets", item.id);
        if (document.fullscreenElement !== desktop) return;
        if (target?.state !== "connected") {
            await document.exitFullscreen();
            notify("The machine disconnected before Full Screen opened.");
            return;
        }
        selectTarget(target);
        rdpSurface.querySelector(".remote-display")?.focus({preventScroll: true});
    } catch {
        fullscreenTrigger = null;
        notify("The browser could not enter Full Screen.");
    }
}

document.addEventListener("fullscreenchange", () => {
    const notice = $("#notice");
    if (document.fullscreenElement === desktop) {
        desktop.append(notice);
    } else if (notice.parentElement === desktop) {
        document.querySelector(".shell").append(notice);
        fullscreenTrigger?.focus({preventScroll: true});
        fullscreenTrigger = null;
    }
});

function updateOverlay() {
    const open = contextRow !== null || draggingNavigator;
    if (open) releaseRemoteInput();
    overlay.hidden = !open;
    desktop.inert = open;
}

function closeContext(restoreFocus = false) {
    if (restoreFocus) contextRow?.focus();
    context.hidden = true;
    contextRow = null;
    updateOverlay();
}

function menuButton(label, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.setAttribute("role", "menuitem");
    button.addEventListener("click", () => {
        if (button.getAttribute("aria-disabled") === "true") return;
        closeContext(true);
        action();
    });
    return button;
}

function openContext(row, x, y) {
    const kind = row.dataset.kind;
    const item = rowItem(row);
    if (!item) return;
    closeContext();
    if (kind === "targets") {
        const action = (name, activate) => {
            const button = menuButton(machineActions[name], () => {
                const target = rowItem(row);
                if (target && !machineActionUnavailable(name, target)) activate(target);
            });
            button.dataset.machineAction = name;
            button.dataset.machineId = item.id;
            describeMachineAction(button, item);
            return button;
        };
        const separator = document.createElement("div");
        separator.setAttribute("role", "separator");
        context.replaceChildren(
            action("connect", target => connectionAction(target, "connect", true)),
            action("disconnect", target => connectionAction(target, "disconnect")),
            action("fullscreen", fullscreenTarget),
            separator,
            action("edit", openTargetEditor),
            action("wake", wakeTarget),
        );
    } else {
        const open = websiteLink(item.id);
        open.setAttribute("role", "menuitem");
        open.textContent = "Open in new tab";
        open.addEventListener("click", () => closeContext(true));
        const edit = menuButton("Edit link", () => {
            if (showDrawerTab(kind)) editRecord(kind, item);
        });
        context.replaceChildren(open, edit);
    }
    contextRow = row;
    context.hidden = false;
    context.style.left = `${Math.max(0, Math.min(x, innerWidth - context.offsetWidth - 3))}px`;
    context.style.top = `${Math.max(0, Math.min(y, innerHeight - context.offsetHeight - 3))}px`;
    updateOverlay();
    context.querySelector('[role="menuitem"]:not(:disabled)').focus();
}

function updateDisconnectAll() {
    disconnectAll.disabled = disconnectingAll || inFlight.size > 0 ||
        !inventory.targets.some(target => canDisconnect(target.state));
    updateMachineActions();
}

async function disconnectAllSessions() {
    if (disconnectAll.disabled || !window.confirm("Disconnect all RDP sessions, including those in the background?")) {
        return;
    }
    disconnectingAll = true;
    updateDisconnectAll();
    try {
        const {failed, requested, ...next} = await mutate("/api/targets/disconnect-all");
        if (!writes) applyState(next);
        if (failed.length) {
            const names = failed.map(id => record("targets", id)?.name ?? `#${id}`);
            notify(`Disconnect requested for ${requested}. Could not request disconnect for ${names.join(", ")}.`);
        } else if (requested) {
            notify(`Disconnect requested for ${requested} RDP session${requested === 1 ? "" : "s"}.`);
        }
    } catch (error) {
        notify(error.message);
    } finally {
        disconnectingAll = false;
        updateDisconnectAll();
    }
}

async function wakeTarget(item) {
    const {id} = item;
    if (wakeUnavailable(item)) return;
    waking.add(id);
    updateMachineActions();
    try {
        await api(`/api/targets/${id}/wake`, {});
        notify("Wake packet sent.");
    } catch (error) {
        notify(error.message);
    } finally {
        waking.delete(id);
        updateMachineActions();
    }
}

function canLeaveEditor() {
    if (editor?.saving || savingSettings) return false;
    return !(editor?.dirty || settingsDirty) || window.confirm("Discard unsaved configuration changes?");
}

function markSelectedRecord() {
    for (const button of drawer.querySelectorAll("[data-edit]")) {
        const list = button.closest("tbody");
        const selected = list.id === `manage-${editor?.kind}` && Number(button.dataset.edit) === editor.id;
        button.setAttribute("aria-pressed", String(selected));
    }
}

function closeEditor() {
    if (!editor) return;
    const form = forms[editor.kind];
    editor = null;
    form.reset();
    form.hidden = true;
    form.querySelector("[data-form-error]").hidden = true;
    if (form === forms.targets) {
        $("#mac-result").hidden = true;
        retrieveMacButton.disabled = false;
    }
    markSelectedRecord();
}

function updateDrawerTabs() {
    for (const tab of tabs) {
        const selected = tab.dataset.tab === activeTab;
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        document.getElementById(tab.getAttribute("aria-controls")).hidden = !selected;
    }
    for (const link of quickLinks) {
        const expanded = link.dataset.quickTab === activeTab &&
            !drawer.hidden && drawer.dataset.mode !== "minimized";
        link.setAttribute("aria-expanded", String(expanded));
    }
}

function showDrawerTab(kind, focus = false) {
    const entering = drawer.hidden || drawer.dataset.mode === "minimized" || kind !== activeTab;
    if (kind !== activeTab) {
        if (!canLeaveEditor()) return false;
        closeEditor();
        settingsDirty = false;
        renderSettings(true);
        activeTab = kind;
        drawerPreference("tab", kind);
        $("#drawer-content").scrollTop = 0;
    }
    if (drawer.hidden || drawer.dataset.mode === "minimized") setDrawerMode("normal");
    updateDrawerTabs();
    if (entering && kind === "activity") refreshActivity();
    if (entering && kind === "documentation") loadDocumentation();
    if (focus) tabs.find(tab => tab.dataset.tab === kind).focus();
    return true;
}

function closeDrawer() {
    if (!canLeaveEditor()) return false;
    closeEditor();
    settingsDirty = false;
    renderSettings(true);
    setDrawerMode("closed");
    updateDrawerTabs();
    const trigger = quickLinks.find(link => link.dataset.quickTab === activeTab) ?? quickLinks[0];
    trigger.focus();
    return true;
}

function openTargetEditor(item) {
    if (showDrawerTab("targets")) editRecord("targets", item);
}

async function editRecord(kind, item) {
    if (editor?.kind === kind && editor.id === item?.id) return;
    if (!canLeaveEditor()) return;
    closeEditor();
    const current = editor = {kind, id: item?.id};
    markSelectedRecord();
    const form = forms[kind];
    const label = {targets: "target", websites: "link"}[kind];
    form.querySelector("[data-form-title]").textContent = `${item ? "Edit" : "Add"} ${label}`;
    form.querySelector("[data-delete]").hidden = !item;
    for (const name of ["name", "host", "port", "username", "domain", "mac_address", "wake_broadcast", "wake_port"]) {
        if (form.elements[name] && item) form.elements[name].value = item[name];
    }
    if (kind === "websites") {
        form.elements.url.setCustomValidity("");
        if (item) {
            try {
                const {url} = await api(`/api/websites/${item.id}/edit`, {});
                if (editor !== current) return;
                form.elements.url.value = url;
            } catch (error) {
                if (editor === current) {
                    closeEditor();
                    notify(error.message);
                }
                return;
            }
        }
    } else if (kind === "targets") {
        current.initialMac = item?.mac_address ?? "";
        form.elements.monitor_ping.checked = Boolean(item?.monitor_ping);
        form.elements.monitor_netalertx.checked = Boolean(item?.monitor_netalertx);
        $("#password-hint").hidden = !item?.has_password;
        $("#clear-password").hidden = !item?.has_password;
        form.elements.ignore_certificate.checked = Boolean(item?.ignore_certificate);
        form.elements.font_smoothing.checked = Boolean(item?.font_smoothing ?? true);
        form.elements.gfx_enabled.checked = Boolean(item?.gfx_enabled ?? true);
        form.elements.desktop_background.checked = Boolean(item?.desktop_background ?? true);
        $("#legacy-wake-conflict").hidden = !item?.legacy_wake_conflict || Boolean(item.wake_broadcast);
    }
    form.hidden = false;
    if (drawer.dataset.mode !== "minimized") form.elements.name.focus();
}

function validWebsite(value) {
    try {
        const url = new URL(value);
        return /^https?:\/\//i.test(value) && !/[\s\\\u0000-\u001f\u007f]/u.test(value) &&
            !url.username && !url.password && (!url.port || Number(url.port) > 0);
    } catch {
        return false;
    }
}

async function saveRecord(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const current = editor;
    const data = Object.fromEntries(new FormData(form));
    if (current.kind === "targets") {
        data.port = Number(data.port);
        data.wake_port = Number(data.wake_port);
        if (current.id && data.mac_address === current.initialMac) delete data.mac_address;
        data.monitor_ping = form.elements.monitor_ping.checked;
        data.monitor_netalertx = form.elements.monitor_netalertx.checked;
        data.clear_password = form.elements.clear_password.checked;
        data.ignore_certificate = form.elements.ignore_certificate.checked;
        data.font_smoothing = form.elements.font_smoothing.checked;
        data.gfx_enabled = form.elements.gfx_enabled.checked;
        data.desktop_background = form.elements.desktop_background.checked;
    } else {
        data.url = data.url.trim();
        if (!validWebsite(data.url)) {
            form.elements.url.setCustomValidity("Enter an absolute HTTP or HTTPS URL without embedded credentials.");
            form.elements.url.reportValidity();
            return;
        }
    }
    await editRequest(form, current, data);
}

async function editRequest(form, current, data, action = "") {
    const path = `/api/${current.kind}${current.id ? "/" + current.id : ""}${action}`;
    if (current.saving) return;
    current.saving = true;
    const controls = [...form.elements].filter(control => !control.disabled && control.tagName !== "FIELDSET");
    for (const control of controls) control.disabled = true;
    const errorMessage = form.querySelector("[data-form-error]");
    errorMessage.hidden = true;
    try {
        const next = await mutate(path, data);
        if (!writes) applyState(next);
        if (editor === current) {
            closeEditor();
            if (drawer.dataset.mode !== "minimized") drawer.querySelector(`[data-add="${current.kind}"]`).focus();
        }
    } catch (error) {
        errorMessage.textContent = error.message;
        errorMessage.hidden = false;
    } finally {
        current.saving = false;
        for (const control of controls) control.disabled = false;
    }
}

async function deleteRecord(kind, item) {
    if (!item) return;
    const current = editor?.kind === kind && editor.id === item.id ? editor : null;
    if (current?.saving) return;
    if (!window.confirm(`Delete ${item.name}?`)) return;
    if (current) {
        await editRequest(forms[kind], current, {}, "/delete");
        return;
    }
    deleting.add(item.id);
    updateMachineActions();
    try {
        const next = await mutate(`/api/${kind}/${item.id}/delete`);
        if (!writes) applyState(next);
        if (document.activeElement === document.body) $("[data-add=targets]").focus();
    } catch (error) {
        notify(error.message);
    } finally {
        deleting.delete(item.id);
        updateMachineActions();
    }
}

async function refreshActivity() {
    try {
        const entries = await api("/api/activity");
        $("#activity-list").replaceChildren(...entries.map(entry => {
            const item = document.createElement("li");
            const time = document.createElement("time");
            time.textContent = new Date(entry.time.replace(" ", "T") + "Z").toLocaleString();
            item.append(time, " · " + entry.message);
            return item;
        }));
    } catch (error) {
        notify(error.message);
    }
}

for (const kind of kinds) {
    const list = $("#" + kind);
    list.addEventListener("contextmenu", event => {
        const row = event.target.closest(".row");
        if (!row) return;
        event.preventDefault();
        openContext(row, event.clientX, event.clientY);
    });
    list.addEventListener("keydown", event => {
        const row = event.target.closest(".row");
        if (!row) return;
        if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
            event.preventDefault();
            const bounds = row.getBoundingClientRect();
            openContext(row, bounds.left + 8, bounds.bottom);
        } else if (kind === "targets" && event.key === "Enter" && !event.repeat) {
            event.preventDefault();
            connectionAction(rowItem(row), "connect");
        }
    });
}
for (const [kind, form] of Object.entries(forms)) {
    form.addEventListener("submit", saveRecord);
    form.addEventListener("input", () => { editor.dirty = true; });
    form.querySelector("[data-cancel]").addEventListener("click", () => {
        if (!canLeaveEditor()) return;
        closeEditor();
        drawer.querySelector(`[data-add="${kind}"]`).focus();
    });
    form.querySelector("[data-delete]").addEventListener("click", () => deleteRecord(kind, record(kind, editor.id)));
}
$("#targets").addEventListener("click", event => {
    const row = event.target.closest(".row");
    if (row) selectTarget(rowItem(row));
});
$("#targets").addEventListener("dblclick", event => {
    const row = event.target.closest(".row");
    const target = row && rowItem(row);
    if (target) connectionAction(target, target.state === "connected" ? "reconnect" : "connect");
});
forms.websites.elements.url.addEventListener("input", event => event.target.setCustomValidity(""));
for (const button of document.querySelectorAll("[data-add]")) {
    button.addEventListener("click", () => editRecord(button.dataset.add));
}

for (const button of quickLinks) {
    button.addEventListener("click", () => showDrawerTab(button.dataset.quickTab, true));
}
for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => showDrawerTab(tab.dataset.tab, true));
    tab.addEventListener("keydown", event => {
        const positions = {
            ArrowLeft: (index + tabs.length - 1) % tabs.length,
            ArrowRight: (index + 1) % tabs.length,
            Home: 0,
            End: tabs.length - 1,
        };
        if (!Object.hasOwn(positions, event.key)) return;
        event.preventDefault();
        showDrawerTab(tabs[positions[event.key]].dataset.tab, true);
    });
}
minimizeDrawer.addEventListener("click", () => {
    setDrawerMode(drawer.dataset.mode === "minimized" ? "normal" : "minimized");
    updateDrawerTabs();
});
maximizeDrawer.addEventListener("click", () => {
    setDrawerMode(drawer.dataset.mode === "maximized" ? "normal" : "maximized");
    updateDrawerTabs();
});
$("#drawer-close").addEventListener("click", closeDrawer);
disconnectAll.addEventListener("click", disconnectAllSessions);

document.addEventListener("click", event => {
    if (contextRow && !context.contains(event.target)) closeContext(true);
}, true);
context.addEventListener("contextmenu", event => event.preventDefault());
document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || document.fullscreenElement || (!contextRow && !drawer.contains(event.target))) return;
    event.preventDefault();
    if (contextRow) closeContext(true);
    else closeDrawer();
});
context.addEventListener("keydown", event => {
    if (!["ArrowDown", "ArrowUp", "Home", "End", "Tab"].includes(event.key)) return;
    if (event.key === "Tab") {
        closeContext(true);
        return;
    }
    event.preventDefault();
    const items = [...context.querySelectorAll('[role="menuitem"]:not(:disabled)')];
    const index = items.indexOf(document.activeElement);
    const offset = event.key === "ArrowDown" ? 1 : -1;
    const next = {Home: 0, End: items.length - 1}[event.key] ?? (index + offset + items.length) % items.length;
    items[next].focus();
});
retrieveMacButton.addEventListener("click", async () => {
    const fields = forms.targets.elements;
    if (!fields.host.reportValidity()) return;
    const current = editor;
    const host = fields.host.value;
    const result = $("#mac-result");
    retrieveMacButton.disabled = true;
    result.hidden = false;
    result.textContent = "Looking up the current address…";
    try {
        const {mac_address: mac} = await api("/api/targets/retrieve-mac", {host});
        if (editor !== current || current.saving) return;
        if (fields.host.value !== host) {
            result.textContent = "The address changed during the lookup. Try again.";
            return;
        }
        const existing = fields.mac_address.value.trim() || record("targets", current.id)?.mac_address || current.initialMac;
        const canonical = value => value.replace(/[:.\-]/g, "").toUpperCase();
        if (existing && canonical(existing) !== canonical(mac) &&
                !window.confirm(`Replace ${existing} with ${mac}?`)) {
            result.textContent = `Proposed MAC ${mac}. Current MAC kept.`;
            return;
        }
        fields.mac_address.value = mac;
        current.dirty = true;
        result.textContent = "MAC added to the editor. Save the target to keep it.";
    } catch (error) {
        if (editor === current) result.textContent = error.message;
    } finally {
        if (editor === current) retrieveMacButton.disabled = false;
    }
});

function netAlertXInputs() {
    const fields = settingsForm.elements;
    return {
        netalertx_url: fields.netalertx_url.value.trim(),
        netalertx_token: fields.netalertx_token.value,
        clear_netalertx_token: fields.clear_netalertx_token.checked,
    };
}

settingsForm.addEventListener("input", () => {
    settingsDirty = true;
    $("#netalertx-http-warning").hidden = !/^http:\/\//i.test(settingsForm.elements.netalertx_url.value.trim());
});
testNetAlertX.addEventListener("click", async () => {
    if (!settingsForm.elements.netalertx_url.reportValidity()) return;
    const result = $("#netalertx-result");
    testNetAlertX.disabled = true;
    result.hidden = false;
    result.textContent = "Testing the API connection…";
    try {
        const {devices} = await api("/api/settings/test-netalertx", netAlertXInputs());
        result.textContent = `Connected. ${devices} ${devices === 1 ? "device" : "devices"} returned.`;
    } catch (error) {
        result.textContent = error.message;
    } finally {
        testNetAlertX.disabled = false;
    }
});
settingsForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (savingSettings) return;
    savingSettings = true;
    const fields = settingsForm.elements;
    const data = {...netAlertXInputs(), theme: fields.theme.value};
    data.bind_host = fields.bind_host.value;
    for (const key of ["bind_port", "ping_interval", "netalertx_interval"]) data[key] = Number(fields[key].value);
    const controls = [...fields].filter(control => !control.disabled && control.tagName !== "FIELDSET");
    for (const control of controls) control.disabled = true;
    const message = $("#settings-error");
    message.hidden = true;
    try {
        const next = await mutate("/api/settings", data);
        settingsDirty = false;
        if (!writes) applyState(next);
        renderSettings(true);
    } catch (error) {
        message.textContent = error.message;
        message.hidden = false;
    } finally {
        savingSettings = false;
        for (const control of controls) control.disabled = false;
    }
});
$("#refresh-activity").addEventListener("click", refreshActivity);
$("#logout").addEventListener("click", async () => {
    try {
        await mutate("/api/logout");
        location.replace("/login");
    } catch (error) {
        notify(error.message);
    }
});
window.addEventListener("focus", refreshState);
window.addEventListener("pageshow", refreshState);
document.addEventListener("navigatorresize", updateOverlay);
if (drawerPreference("open") === "true") showDrawerTab(activeTab);
else updateDrawerTabs();
setInterval(refreshState, 3000);
refreshState();
