"use strict";

const remoteSurface = document.querySelector("#rdp-surface");
const clipboardLimit = 256 * 1024;
const clipboardTimeout = 3000;
// guacd announces clipboard formats on stream end, with no Windows-ready
// signal in Guacamole. Allow CLIPRDR time to process the announcement.
const clipboardSettleTime = 250;
let remoteViewer = null;

function workspacePixels() {
    const rect = remoteSurface.getBoundingClientRect();
    const dpr = window.devicePixelRatio;
    // Use whole device pixels inside the surface, including when browser zoom
    // puts the existing CSS margin or navigator edge between device pixels.
    const left = Math.ceil(rect.left * dpr);
    const top = Math.ceil(rect.top * dpr);
    return {
        dpr,
        left: left / dpr - rect.left,
        top: top / dpr - rect.top,
        width: Math.floor(rect.right * dpr) - left,
        height: Math.floor(rect.bottom * dpr) - top,
    };
}

function workspaceDimensions({initial = false} = {}) {
    const pixels = workspacePixels();
    if (document.hidden || remoteSurface.hidden || pixels.width <= 0 || pixels.height <= 0) return null;
    if (!initial && Math.min(pixels.width, pixels.height) < 200) return null;
    return {
        width: Math.min(4096, Math.max(200, pixels.width)),
        height: Math.min(4096, Math.max(200, pixels.height)),
        dpi: Math.min(768, Math.max(1, Math.round(96 * pixels.dpr))),
    };
}

function releaseRemoteInput() {
    remoteViewer?.release();
}

function detachRemote() {
    if (!remoteViewer) return;
    const view = remoteViewer;
    view.release();
    remoteViewer = null;
    view.cleanup();
    view.client.disconnect();
    remoteSurface.replaceChildren();
}

function viewRemote(targetId, retry = false) {
    if (remoteViewer && remoteViewer.id === targetId && (!remoteViewer.closed || !retry)) return;
    detachRemote();
    if (!targetId) return;

    let resizeTimer;
    let lastSize;
    let fitFrame = null;
    let presented = false;
    let pixelRatio = window.devicePixelRatio;
    let mousePosition = {x: 0, y: 0};
    let remoteClipboard;
    let pendingPaste;
    let pendingCopy;
    let pasteSequence = 0;
    let copySequence = 0;
    const bindings = new AbortController();
    const endpoint = new URL(`/api/targets/${targetId}/stream`, location.href);
    endpoint.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const tunnel = new Guacamole.WebSocketTunnel(endpoint.href);
    const client = new Guacamole.Client(tunnel);
    const display = client.getDisplay();
    const element = display.getElement();
    const input = document.createElement("div");
    input.className = "remote-display";
    input.style.visibility = "hidden";
    input.append(element);
    remoteSurface.replaceChildren(input);
    const keyboard = new Guacamole.Keyboard(input);
    // Events originate on the focusable input wrapper and bubble from the display.
    input.tabIndex = 0;
    const mouse = new Guacamole.Mouse(element);
    const canInput = () => remoteViewer === viewer && !viewer.closed &&
        document.activeElement === input && !remoteSurface.parentElement.inert && !document.hidden;
    for (const type of ["keydown", "keyup"]) {
        remoteSurface.addEventListener(type, event => {
            if (event.key === "Escape" && document.fullscreenElement === remoteSurface.parentElement) {
                event.stopPropagation(); // Leave the browser's fullscreen exit gesture available.
            }
        }, {capture: true, signal: bindings.signal});
    }
    const viewer = {
        id: targetId,
        client,
        closed: false,
        release() {
            cancelPaste();
            copySequence++;
            finishCopy();
            keyboard.reset();
            if (mouse.currentState.left || mouse.currentState.right || mouse.currentState.middle) {
                client.sendMouseState(new Guacamole.Mouse.State(mousePosition));
                mouse.currentState.left = mouse.currentState.right = mouse.currentState.middle = false;
            }
        },
        cleanup() {
            clearTimeout(resizeTimer);
            clearInterval(pixelRatioTimer);
            if (fitFrame !== null) cancelAnimationFrame(fitFrame);
            display.onresize = null;
            observer.disconnect();
            bindings.abort();
        },
        resize,
    };
    remoteViewer = viewer;

    function scheduleFit() {
        if (fitFrame === null) fitFrame = requestAnimationFrame(fitDisplay);
    }

    function fitDisplay() {
        fitFrame = null;
        if (document.hidden || remoteSurface.hidden) return;
        const pixels = workspacePixels();
        const width = display.getWidth(), height = display.getHeight();
        if (!width || !height || pixels.width <= 0 || pixels.height <= 0) return;
        const fit = Math.min(1, pixels.width / width, pixels.height / height);
        const scale = fit / pixels.dpr;
        if (!presented || display.getScale() !== scale) display.scale(scale);
        input.style.left = `${pixels.left + Math.floor((pixels.width - width * fit) / 2) / pixels.dpr}px`;
        input.style.top = `${pixels.top + Math.floor((pixels.height - height * fit) / 2) / pixels.dpr}px`;
        if (!presented) {
            // The default layer is sized while Guacamole draws its frame.
            // Reveal the fitted display on the next browser paint and then size the owner.
            presented = true;
            input.style.removeProperty("visibility");
            if (document.fullscreenElement === remoteSurface.parentElement) input.focus({preventScroll: true});
            requestSize();
        }
    }

    function resize() {
        if (remoteViewer !== viewer || viewer.closed) return;
        pixelRatio = window.devicePixelRatio;
        scheduleFit();
        if (presented) requestSize();
    }

    function requestSize() {
        clearTimeout(resizeTimer);
        if (draggingNavigator) return;
        resizeTimer = setTimeout(() => {
            const dimensions = workspaceDimensions();
            if (!dimensions) return;
            const width = dimensions.width & ~1;
            const size = `${width}x${dimensions.height}`;
            if (size === lastSize) return;
            client.sendSize(width, dimensions.height);
            lastSize = size;
        }, 350);
    }

    function closed() {
        if (remoteViewer !== viewer || viewer.closed) return;
        viewer.release();
        viewer.closed = true;
        viewer.cleanup();
        client.disconnect();
        remoteSurface.replaceChildren();
        notify("Desktop viewer detached. Select the target to attach again.");
        refreshState();
    }

    const observer = new ResizeObserver(resize);
    observer.observe(remoteSurface);
    // DPR can change while the CSS box and window dimensions stay the same.
    const pixelRatioTimer = setInterval(() => {
        if (!document.hidden && pixelRatio !== window.devicePixelRatio) resize();
    }, 500);
    display.onresize = scheduleFit;
    display.showCursor(true);
    input.addEventListener("mousedown", () => input.focus({preventScroll: true}), {capture: true});
    input.addEventListener("blur", viewer.release);
    // Guacamole's mouse helper uses integer layout offsets. Measure against
    // the rendered display to retain fractional origins at non-integer DPR.
    for (const type of ["mousemove", "mousedown", "mouseup", "wheel"]) {
        element.addEventListener(type, event => {
            const bounds = element.getBoundingClientRect();
            if (!bounds.width || !bounds.height) return;
            const dpr = window.devicePixelRatio;
            const scale = display.getScale() * dpr;
            const coordinate = (position, origin, length) =>
                Math.max(0, Math.min(length - 1, (position * dpr - Math.round(origin * dpr)) / scale));
            mousePosition = {
                x: coordinate(event.clientX, bounds.left, display.getWidth()),
                y: coordinate(event.clientY, bounds.top, display.getHeight()),
            };
        }, {capture: true, passive: true});
    }
    keyboard.onkeydown = keysym => {
        if (!canInput()) return true;
        client.sendKeyEvent(1, keysym);
        return false;
    };
    keyboard.onkeyup = keysym => client.sendKeyEvent(0, keysym);
    mouse.onEach(["mousedown", "mousemove", "mouseup"], event => {
        if (canInput()) client.sendMouseState(new Guacamole.Mouse.State({...event.state, ...mousePosition}));
    });

    function clipboardWarning(message) {
        console.warn(`RDP clipboard: ${message}`);
        if (canInput()) notify(message);
    }

    function controlShortcut(key) {
        keyboard.reset();
        client.sendKeyEvent(1, 0xffe3);
        client.sendKeyEvent(1, key);
        client.sendKeyEvent(0, key);
        client.sendKeyEvent(0, 0xffe3);
    }

    function cancelPaste() {
        clearTimeout(pendingPaste?.timer);
        pendingPaste = undefined;
    }

    async function pasteLocal(readText) {
        if (pendingPaste) return;
        copySequence++;
        finishCopy();
        const paste = pendingPaste = {id: String(++pasteSequence)};
        paste.timer = setTimeout(() => {
            cancelPaste();
            clipboardWarning("Timed out reading local clipboard text.");
        }, clipboardTimeout);
        let text;
        try {
            text = await readText();
        } catch {
            if (pendingPaste === paste) {
                cancelPaste();
                clipboardWarning("The browser could not read local clipboard text.");
            }
            return;
        }
        if (pendingPaste !== paste) return;
        clearTimeout(paste.timer);
        if (!canInput()) {
            cancelPaste();
            return;
        }
        const payload = new TextEncoder().encode(text);
        if (!payload.length || text.includes("\0") || payload.length >= clipboardLimit ||
                (text.length + 1) * 2 > clipboardLimit) {
            cancelPaste();
            clipboardWarning("Paste requires nonempty plain text that fits the 256 KiB clipboard limit.");
            return;
        }

        try {
            const stream = client.createOutputStream();
            paste.index = String(stream.index);
            // The optional request ID is consumed by our tunnel, allowing it
            // to confirm forwarding even after Guacamole frees the stream index.
            tunnel.sendMessage("clipboard", stream.index, "text/plain", paste.id);
            // StringWriter in Guacamole 1.6 encodes UTF-16 surrogate halves
            // individually. Send the browser's UTF-8 bytes instead.
            const writer = new Guacamole.ArrayBufferWriter(stream);
            writer.sendData(payload);
            writer.sendEnd();
            paste.timer = setTimeout(() => {
                cancelPaste();
                clipboardWarning("Timed out forwarding clipboard text to the desktop.");
            }, clipboardTimeout);
        } catch {
            cancelPaste();
            clipboardWarning("Could not send clipboard text to the desktop.");
        }
    }

    const guacamoleInstruction = tunnel.oninstruction;
    tunnel.oninstruction = (opcode, args) => {
        if (opcode === "clipboard-ready") {
            const paste = pendingPaste;
            if (!paste || paste.id !== args[0]) return;
            clearTimeout(paste.timer);
            if (args[1] !== "0") {
                cancelPaste();
                clipboardWarning("The tunnel rejected the clipboard text.");
                return;
            }
            paste.timer = setTimeout(() => {
                cancelPaste();
                if (canInput()) controlShortcut(0x76);
            }, clipboardSettleTime);
            return;
        }
        if (opcode === "ack" && pendingPaste?.index === args[0] && Number(args[2]) >= 256) {
            cancelPaste();
            clipboardWarning("Guacamole rejected the clipboard stream.");
        }
        guacamoleInstruction(opcode, args);
    };

    function finishCopy(text) {
        if (!pendingCopy) return;
        clearTimeout(pendingCopy.timer);
        const {resolve} = pendingCopy;
        pendingCopy = undefined;
        resolve(text);
    }

    async function copyRemote() {
        cancelPaste();
        finishCopy();
        const sequence = ++copySequence;
        let resolve;
        const incoming = new Promise(done => { resolve = done; });
        pendingCopy = {resolve, timer: setTimeout(finishCopy, clipboardTimeout)};
        // Start the permission check during the key gesture. The data promise
        // resolves when Windows sends the completed clipboard stream.
        let write;
        try {
            if (navigator.clipboard?.write && window.ClipboardItem) {
                const plainText = incoming.then(text => {
                    if (text === undefined || !canInput() || copySequence !== sequence) {
                        throw new DOMException("Copy cancelled", "AbortError");
                    }
                    return new Blob([text], {type: "text/plain"});
                });
                plainText.catch(() => {});
                write = navigator.clipboard.write([new ClipboardItem({"text/plain": plainText})])
                    .then(() => true, () => false);
            }
        } catch {
            // A browser that cannot accept promised data can try writeText.
        }
        controlShortcut(0x63);
        const text = await incoming;
        if (text === undefined || !canInput()) return;
        try {
            if (!await write && canInput() && copySequence === sequence) {
                await navigator.clipboard.writeText(text);
            }
        } catch {
            clipboardWarning("The browser could not copy Windows clipboard text. Try Ctrl+Shift+C.");
        }
    }

    // Keep native paste enabled so browsers can provide text through the
    // trusted paste event without granting an asynchronous read permission.
    remoteSurface.addEventListener("keydown", event => {
        const key = event.key.toLowerCase();
        if (!canInput() || !(event.ctrlKey || event.metaKey) || event.altKey || !["c", "v"].includes(key)) return;
        event.stopImmediatePropagation();
        if (key === "c" || event.shiftKey || event.repeat) event.preventDefault();
        if (event.repeat) return;
        if (key === "v") {
            keyboard.reset();
            if (event.shiftKey) void pasteLocal(() => navigator.clipboard.readText());
        } else if (!event.shiftKey) {
            void copyRemote();
        } else if (remoteClipboard === undefined) {
            keyboard.reset();
            clipboardWarning("Copy text in Windows before using Ctrl+Shift+C.");
        } else {
            keyboard.reset();
            copySequence++;
            finishCopy();
            void (async () => {
                try {
                    await navigator.clipboard.writeText(remoteClipboard);
                } catch {
                    clipboardWarning("The browser could not write clipboard text.");
                }
            })();
        }
    }, {capture: true, signal: bindings.signal});
    remoteSurface.addEventListener("paste", event => {
        if (!canInput()) return;
        event.preventDefault();
        void pasteLocal(() => event.clipboardData?.getData("text/plain"));
    }, {capture: true, signal: bindings.signal});

    client.onclipboard = (stream, mimetype) => {
        if (mimetype !== "text/plain") {
            stream.sendAck("Plain text only", 256);
            return;
        }
        const copy = pendingCopy;
        const decoder = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true});
        let bytes = 0, data = "", failed = false;
        stream.onblob = blob => {
            if (failed) return;
            try {
                const chunk = Uint8Array.from(atob(blob), char => char.charCodeAt(0));
                bytes += chunk.byteLength;
                if (bytes > clipboardLimit) throw new RangeError();
                data += decoder.decode(chunk, {stream: true});
            } catch {
                failed = true;
                stream.sendAck("Invalid clipboard data", 256);
                clipboardWarning("Invalid or oversized text received from the desktop clipboard.");
            }
        };
        stream.onend = () => {
            if (failed) return;
            try {
                data += decoder.decode();
            } catch {
                clipboardWarning("Incomplete UTF-8 received from the desktop clipboard.");
                return;
            }
            // Empty streams can represent a failed remote read or a non-text selection.
            if (!data || data.includes("\0") || !canInput()) return;
            remoteClipboard = data;
            if (pendingCopy === copy) finishCopy(data);
        };
    };
    window.addEventListener("blur", viewer.release, {signal: bindings.signal});
    window.addEventListener("resize", resize, {signal: bindings.signal});
    document.addEventListener("fullscreenchange", resize, {signal: bindings.signal});
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) viewer.release();
        resize();
    }, {signal: bindings.signal});
    client.onerror = closed;
    tunnel.onstatechange = state => {
        if (state === Guacamole.Tunnel.State.CLOSED) closed();
    };
    client.onstatechange = state => {
        if (state === Guacamole.Client.State.DISCONNECTED) closed();
    };
    client.connect("");
}

document.addEventListener("navigatorresize", () => {
    if (draggingNavigator) releaseRemoteInput();
    remoteViewer?.resize();
});
window.addEventListener("pagehide", detachRemote);
