"""Render the explicitly published guides for the authenticated drawer."""

from pathlib import Path
import re

from markdown_it import MarkdownIt

DOCS = Path(__file__).resolve().parent.parent / "docs"
GUIDES = (
    "getting-started", "workspace", "machines", "settings", "backup-restore", "deployment",
)
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
INTERNAL_LINK = re.compile(r"(?:([a-z-]+)\.md)?(?:#([a-z0-9-]+))?")


def render_guide(guide, source):
    tokens = MARKDOWN.parse(source)
    guide_id = f"doc-{guide}"
    title = guide
    headings = set()
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            text = tokens[index + 1].content
            if token.tag == "h1":
                title = text
            slug = re.sub(r"[^a-z0-9 -]", "", text.lower()).strip().replace(" ", "-")
            base_anchor = f"{guide_id}--{slug}"
            anchor = base_anchor
            suffix = 2
            while anchor in headings:
                anchor = f"{base_anchor}-{suffix}"
                suffix += 1
            headings.add(anchor)
            token.attrSet("id", anchor)
        for child in token.children or ():
            if child.type != "link_open":
                continue
            href = child.attrs.pop("href", "")
            if re.match(r"https?://[^/\\]", href, flags=re.IGNORECASE):
                child.attrSet("href", href)
                child.attrSet("target", "_blank")
                child.attrSet("rel", "noopener noreferrer")
                continue
            match = INTERNAL_LINK.fullmatch(href)
            if match and href:
                destination, section = match.groups()
                destination = destination or guide
                if destination in GUIDES:
                    anchor = f"doc-{destination}"
                    if section:
                        anchor = f"{anchor}--{section}"
                    child.attrSet("href", f"#{anchor}")
    return {"id": guide_id, "title": title, "html": MARKDOWN.renderer.render(tokens, MARKDOWN.options, {})}


def load_guides():
    guides = []
    for guide in GUIDES:
        path = DOCS / f"{guide}.md"
        if path.resolve() != path:
            raise ValueError("Documentation must use the bundled files.")
        guides.append(render_guide(guide, path.read_text(encoding="utf-8")))
    return guides
