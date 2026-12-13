"use strict";

const divider = document.querySelector("#navigator-divider");
const widthPreference = "rdpterminal.navigator-width";
const defaultWidth = 144;
let draggingNavigator = false;
let dragOrigin;
let savedWidth = defaultWidth;

try {
    const stored = localStorage.getItem(widthPreference);
    if (stored !== null && /^\d{1,5}$/.test(stored)) savedWidth = Number(stored);
} catch {
    // Private browsing can disable storage.
}

function navigatorLimits() {
    const max = Math.min(400, Math.floor(innerWidth * .45), Math.max(48, innerWidth - 220));
    return [Math.min(104, max), Math.max(1, max)];
}

function resizeNavigator(width) {
    const [min, max] = navigatorLimits();
    const clamped = Math.max(min, Math.min(max, Math.round(width)));
    document.documentElement.style.setProperty("--sidebar-width", clamped + "px");
    divider.setAttribute("aria-valuemin", min);
    divider.setAttribute("aria-valuemax", max);
    divider.setAttribute("aria-valuenow", clamped);
    return clamped;
}

function rememberNavigatorWidth(width) {
    savedWidth = width;
    try {
        localStorage.setItem(widthPreference, String(width));
    } catch {
        // The current page still keeps the chosen width.
    }
}

divider.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    divider.focus();
    dragOrigin = [event.clientX, Number(divider.getAttribute("aria-valuenow"))];
    draggingNavigator = true;
    divider.setPointerCapture(event.pointerId);
    document.documentElement.classList.add("resizing");
    document.dispatchEvent(new Event("navigatorresize"));
});
divider.addEventListener("pointermove", event => {
    if (draggingNavigator && divider.hasPointerCapture(event.pointerId)) {
        resizeNavigator(dragOrigin[1] + event.clientX - dragOrigin[0]);
    }
});
divider.addEventListener("lostpointercapture", () => {
    if (!draggingNavigator) return;
    draggingNavigator = false;
    document.documentElement.classList.remove("resizing");
    rememberNavigatorWidth(Number(divider.getAttribute("aria-valuenow")));
    document.dispatchEvent(new Event("navigatorresize"));
});
divider.addEventListener("keydown", event => {
    const current = Number(divider.getAttribute("aria-valuenow"));
    const [min, max] = navigatorLimits();
    const step = event.shiftKey ? 24 : 8;
    const widths = {ArrowLeft: current - step, ArrowRight: current + step, Home: min, End: max};
    if (!Object.hasOwn(widths, event.key)) return;
    event.preventDefault();
    rememberNavigatorWidth(resizeNavigator(widths[event.key]));
    document.dispatchEvent(new Event("navigatorresize"));
});
window.addEventListener("resize", () => {
    if (!draggingNavigator) resizeNavigator(savedWidth);
});
resizeNavigator(savedWidth);
