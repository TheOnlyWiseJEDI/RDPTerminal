"use strict";

const drawer = document.querySelector("#configuration");
const drawerDivider = document.querySelector("#drawer-divider");
const workspace = document.querySelector("#workspace");
const maximizeDrawer = document.querySelector("#drawer-maximize");
const minimizeDrawer = document.querySelector("#drawer-minimize");
let draggingDrawer = false;
let drawerDragOrigin;
let normalDrawerHeight = 320;

function drawerPreference(key, value) {
    try {
        if (value === undefined) return localStorage.getItem("rdpterminal.drawer-" + key);
        localStorage.setItem("rdpterminal.drawer-" + key, value);
    } catch {
        // The drawer remains usable when browser storage is unavailable.
    }
}

const preferredHeight = drawerPreference("height");
if (/^\d{1,6}$/.test(preferredHeight)) normalDrawerHeight = Number(preferredHeight);

function drawerLimits() {
    const max = workspace.clientHeight;
    return [Math.min(156, max), max];
}

function sizeDrawer(height = normalDrawerHeight) {
    const [min, max] = drawerLimits();
    const clamped = Math.min(max, Math.max(min, Math.round(height)));
    drawer.style.setProperty("--drawer-height", clamped + "px");
    drawerDivider.setAttribute("aria-valuemin", min);
    drawerDivider.setAttribute("aria-valuemax", max);
    drawerDivider.setAttribute("aria-valuenow", clamped);
    return clamped;
}

function setDrawerMode(mode) {
    drawer.dataset.mode = mode;
    drawer.hidden = mode === "closed";
    drawerDivider.hidden = mode !== "normal";
    document.querySelector(".drawer-tabs").hidden = mode === "minimized";
    document.querySelector("#drawer-content").hidden = mode === "minimized";
    const minimized = mode === "minimized";
    const maximized = mode === "maximized";
    for (const [button, label, symbol] of [
        [minimizeDrawer, minimized ? "Restore drawer" : "Minimize drawer", minimized ? "▴" : "−"],
        [maximizeDrawer, maximized ? "Restore drawer" : "Maximize drawer", maximized ? "❐" : "□"],
    ]) {
        button.title = label;
        button.setAttribute("aria-label", label);
        button.firstElementChild.textContent = symbol;
    }
    sizeDrawer();
    drawerPreference("open", String(!drawer.hidden));
}

function rememberDrawerHeight(height) {
    normalDrawerHeight = height;
    drawerPreference("height", String(height));
}

drawerDivider.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    drawerDivider.focus({preventScroll: true});
    drawerDragOrigin = [event.clientY, drawer.offsetHeight];
    draggingDrawer = true;
    drawerDivider.setPointerCapture(event.pointerId);
    document.documentElement.classList.add("drawer-resizing");
});
drawerDivider.addEventListener("pointermove", event => {
    if (!draggingDrawer || !drawerDivider.hasPointerCapture(event.pointerId)) return;
    const [y, height] = drawerDragOrigin;
    sizeDrawer(height + y - event.clientY);
});
drawerDivider.addEventListener("lostpointercapture", () => {
    if (!draggingDrawer) return;
    draggingDrawer = false;
    document.documentElement.classList.remove("drawer-resizing");
    rememberDrawerHeight(drawer.offsetHeight);
});
drawerDivider.addEventListener("keydown", event => {
    const current = drawer.offsetHeight;
    const [min, max] = drawerLimits();
    const step = event.shiftKey ? 24 : 8;
    const heights = {ArrowDown: current - step, ArrowUp: current + step, Home: min, End: max};
    if (!Object.hasOwn(heights, event.key)) return;
    event.preventDefault();
    rememberDrawerHeight(sizeDrawer(heights[event.key]));
});
window.addEventListener("resize", () => {
    if (!draggingDrawer) sizeDrawer();
});

for (const divider of drawer.querySelectorAll("[data-resize-table]")) {
    const table = document.getElementById(divider.getAttribute("aria-controls"));
    const panel = table.parentElement;
    const footer = divider.parentElement;
    const minimumHeight = parseFloat(getComputedStyle(table).getPropertyValue("--table-min-height"));
    const key = `table-height-${divider.dataset.resizeTable}`;
    const saved = drawerPreference(key);
    let preferred = /^\d{1,6}$/.test(saved) ? Number(saved) : null;
    let drag;

    function showHeight(height) {
        if (height === null) table.style.removeProperty("--table-height");
        else table.style.setProperty("--table-height", `${height}px`);
    }

    // The table shrinks first. When the editor itself is taller than the panel,
    // the drawer content can scroll past the minimum-height table to its controls.
    function limits() {
        const height = panel.getBoundingClientRect().height;
        const min = Math.min(minimumHeight, Math.round(height));
        const available = Math.round(height - footer.getBoundingClientRect().height);
        return [min, Math.max(min, available)];
    }

    function rememberHeight(height) {
        preferred = height;
        drawerPreference(key, String(height));
    }

    showHeight(preferred);
    const sizes = new ResizeObserver(() => {
        if (!panel.clientHeight) return;
        const [min, max] = limits();
        divider.setAttribute("aria-valuemin", min);
        divider.setAttribute("aria-valuemax", max);
        divider.setAttribute("aria-valuenow", table.offsetHeight);
    });
    for (const element of [panel, table, footer]) sizes.observe(element);

    divider.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        event.preventDefault();
        divider.focus({preventScroll: true});
        const height = table.offsetHeight;
        drag = {y: event.clientY, height, next: height};
        divider.setPointerCapture(event.pointerId);
        document.documentElement.classList.add("drawer-resizing");
    });
    divider.addEventListener("pointermove", event => {
        if (!drag || !divider.hasPointerCapture(event.pointerId)) return;
        const [min, max] = limits();
        drag.next = Math.min(max, Math.max(min, Math.round(drag.height + event.clientY - drag.y)));
        showHeight(drag.next === drag.height ? preferred : drag.next);
    });
    divider.addEventListener("lostpointercapture", () => {
        if (!drag) return;
        document.documentElement.classList.remove("drawer-resizing");
        if (drag.next !== drag.height) rememberHeight(drag.next);
        drag = null;
    });
    divider.addEventListener("keydown", event => {
        const current = table.offsetHeight;
        const [min, max] = limits();
        const step = event.shiftKey ? 24 : 8;
        const heights = {ArrowUp: current - step, ArrowDown: current + step, Home: min, End: max};
        if (!Object.hasOwn(heights, event.key)) return;
        event.preventDefault();
        const height = Math.min(max, Math.max(min, heights[event.key]));
        if (height === current) return;
        showHeight(height);
        rememberHeight(height);
    });
}
