"use strict";

const form = document.querySelector("#login-form");
const error = document.querySelector("#login-error");
const requestOptions = {mode: "same-origin", redirect: "manual", cache: "no-store"};
form.addEventListener("submit", async event => {
    event.preventDefault();
    const submit = form.querySelector("button");
    submit.disabled = true;
    error.hidden = true;
    try {
        const response = await fetch("/api/login", {
            ...requestOptions,
            method: "POST",
            headers: {"Content-Type": "application/json", "X-RDP-Request": "1"},
            body: JSON.stringify({password: form.elements.password.value}),
        });
        if (response.type === "opaqueredirect") throw new Error("The sign-in endpoint redirected unexpectedly.");
        const result = await response.json().catch(() => null);
        if (response.status !== 200 || result?.signed_in !== true) {
            const message = !response.ok && typeof result?.error === "string" && result.error;
            throw new Error(message || `Unexpected sign-in response (HTTP ${response.status}).`);
        }
        const session = await fetch("/api/session", requestOptions);
        if (session.status === 401) throw new Error("The session cookie did not reach the app or is no longer valid.");
        if (session.status !== 204) throw new Error("The app could not verify the sign-in session.");
        location.replace("/");
    } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
        submit.disabled = false;
        form.elements.password.select();
    }
});
