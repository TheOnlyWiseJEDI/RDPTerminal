"use strict";

const documentationMenu = document.querySelector("#documentation-menu");
const documentationReader = document.querySelector("#documentation-reader");
const documentationStatus = document.querySelector("#documentation-status");
let loadingDocumentation = false;

function showGuide(anchor, focus = false) {
    const destination = document.getElementById(anchor);
    if (!destination || !documentationReader.contains(destination)) return;
    const guide = destination.closest("article");
    for (const article of documentationReader.querySelectorAll("article")) {
        article.hidden = article !== guide;
    }
    for (const link of documentationMenu.querySelectorAll("a")) {
        if (link.hash === `#${guide.id}`) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    }
    documentationReader.scrollTop = destination === guide ? 0 : destination.offsetTop;
    if (focus) {
        destination.tabIndex = -1;
        destination.focus({preventScroll: true});
    }
}

async function loadDocumentation() {
    if (loadingDocumentation || documentationMenu.childElementCount) return;
    loadingDocumentation = true;
    documentationStatus.textContent = "Loading documentation...";
    try {
        const guides = await api("/api/documentation");
        for (const {id, title, html} of guides) {
            const link = document.createElement("a");
            link.href = `#${id}`;
            link.textContent = title;
            documentationMenu.append(link);
            const article = document.createElement("article");
            article.id = id;
            article.hidden = true;
            // The authenticated endpoint renders the bundled guides with HTML disabled.
            article.innerHTML = html;
            documentationReader.append(article);
        }
        documentationStatus.hidden = true;
        showGuide(guides[0].id);
    } catch (error) {
        documentationStatus.textContent = error.message;
    } finally {
        loadingDocumentation = false;
    }
}

document.querySelector("#documentation").addEventListener("click", event => {
    const link = event.target.closest('a[href^="#"]');
    if (!link) return;
    event.preventDefault();
    showGuide(link.hash.slice(1), documentationReader.contains(link));
});
