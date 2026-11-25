"""Convert WordPress post HTML into the Markdown dialect the site renderer supports.

The renderer (services/markdown.py) is CommonMark plus tables and strikethrough with raw
HTML disabled, so everything here is expressed in plain Markdown: embedded players become
links to the original video, captions become an italic line under the image, and so on.
Nothing is summarised or reworded; text is carried over as written.
"""

import re
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

BLOCK_TAGS = {
    "p", "div", "section", "article", "figure", "ul", "ol", "li", "blockquote", "pre", "table", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6", "iframe", "video", "figcaption", "header", "footer", "center",
    "dl", "dt", "dd", "address", "details", "summary", "aside", "main", "nav", "form",
}
SKIP_TAGS = {"script", "style", "noscript", "object", "embed", "svg", "button", "input", "select", "textarea", "source"}
# WordPress/Jetpack chrome that is not part of the article.
SKIP_CLASS_PARTS = (
    "sharedaddy", "jp-relatedposts", "wpcnt", "swiper-button", "slideshow_button", "slideshow_pagination",
    "swiper-pagination", "wp-block-file__button", "screen-reader-text", "wp-block-file__embed",
)
IMAGE_EXT_RE = re.compile(r"\.(jpe?g|png|gif|webp|bmp|tiff?|heic|avif)$", re.I)
ESCAPE_RE = re.compile(r"([\\`*_\[\]])")
ENTITY_RE = re.compile(r"&(?=#?[A-Za-z0-9]+;)")
LINE_START_RE = re.compile(r"^(\s*)(#{1,6}\s|[-+]\s|\d+[.)]\s|>|={3,}\s*$|-{3,}\s*$|~{3,}|\|)")
YOUTUBE_ID_RE = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:embed/|v/)|youtu\.be/)([A-Za-z0-9_-]{6,})")


@dataclass
class Conversion:
    markdown: str = ""
    images: list[str] = field(default_factory=list)      # URLs written into the Markdown, in order
    videos: list[str] = field(default_factory=list)      # original URLs of embedded players / video files
    external_links: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)       # things an editor should look at


def _classes(tag: Tag) -> str:
    value = tag.get("class") or []
    return " ".join(value) if isinstance(value, list) else str(value)


def _clean_ws(text: str) -> str:
    return re.sub(r"[ \t\r\n\f\v ]+", " ", text)


def escape_text(text: str) -> str:
    text = ESCAPE_RE.sub(r"\\\1", text)
    # Text that literally reads like an HTML entity (e.g. "&amp;") must not be decoded by the renderer.
    return ENTITY_RE.sub(r"\\&", text)


EDGE_RE = re.compile(r"^((?:\s|\\\n)*)(.*?)((?:\\\n|\s)*)$", re.S)


def _wrap(marker: str, inner: str, before: str = "", after: str = "") -> str:
    """Wrap ``inner`` in an emphasis marker.

    Markers must hug the text, so surrounding whitespace and line breaks move outside them.
    ``before``/``after`` are the characters next to the element in the source: CommonMark will not
    close emphasis between punctuation and a letter ("**Team 1(**Engineering"), so punctuation
    at such an edge is moved outside the markers as well.
    """
    lead, core, trail = EDGE_RE.match(inner).groups()
    if after and re.match(r"\w", after) and not trail:
        if m := re.search(r"[^\w\s*~`\])]+$", core):
            core, trail = core[: m.start()], m.group(0) + trail
            core, extra = EDGE_RE.match(core).groups()[1:]
            trail = extra + trail
    if before and re.match(r"\w", before) and not lead:
        if m := re.match(r"[^\w\s*~`\[(!]+", core):
            lead, core = lead + m.group(0), core[m.end():]
            extra, core = EDGE_RE.match(core).groups()[:2]
            lead += extra
    # Bold or italic punctuation on its own carries nothing and breaks the Markdown around it.
    if not core or not re.search(r"\w", core):
        return inner
    return f"{lead}{marker}{core}{marker}{trail}"


def _escape_line_start(m: re.Match) -> str:
    """Stop text such as "1. Intro" or "# tag" at the start of a line being read as a list or heading."""
    indent, token = m.group(1), m.group(2)
    if token[0].isdigit():
        digits = re.match(r"\d+", token).group(0)
        return f"{indent}{digits}\\{token[len(digits):]}"
    return f"{indent}\\{token}"


def _link_dest(url: str) -> str:
    if re.search(r"[\s()<>]", url):
        return "<" + url.replace("<", "%3C").replace(">", "%3E").replace("\n", "") + ">"
    return url


def embed_url(src: str) -> str:
    """Turn a player URL into the address of the video itself."""
    src = src.strip()
    if src.startswith("//"):
        src = "https:" + src
    if m := YOUTUBE_ID_RE.search(src):
        video_id = m.group(1)
        if video_id == "videoseries":
            playlist = parse_qs(urlsplit(src).query).get("list", [""])[0]
            return f"https://www.youtube.com/playlist?list={playlist}" if playlist else src
        return f"https://www.youtube.com/watch?v={video_id}"
    return src


class HtmlToMarkdown:
    """One instance converts one document.

    ``resolve_image(url, alt, caption)`` and ``resolve_video(url)`` map a source URL to the URL
    that should appear in the Markdown (for example a locally stored copy). Returning ``None``
    keeps the original address.
    """

    def __init__(
        self,
        base_url: str = "",
        resolve_image: Callable[[str, str, str], str | None] | None = None,
        resolve_video: Callable[[str], str | None] | None = None,
        resolve_link: Callable[[str], str | None] | None = None,
    ):
        self.base_url = base_url
        self.resolve_image = resolve_image
        self.resolve_video = resolve_video
        self.resolve_link = resolve_link
        self.result = Conversion()

    # -- public ---------------------------------------------------------------------------

    def convert(self, html: str) -> Conversion:
        soup = BeautifulSoup(html or "", "html.parser")
        self._merge_adjacent_emphasis(soup)
        blocks = self._blocks(soup)
        text = "\n\n".join(b for b in blocks if b.strip())
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        self.result.markdown = text + "\n" if text else ""
        return self.result

    # -- helpers --------------------------------------------------------------------------

    @staticmethod
    def _merge_adjacent_emphasis(soup):
        """<strong>a</strong><strong>b</strong> is one bold run; written separately it yields "**a****b**"."""
        for code in soup.find_all("code"):
            # Back-to-back code spans would merge into one malformed span.
            if isinstance(code.next_sibling, Tag) and code.next_sibling.name == "code":
                code.insert_after(" ")
        for tag in soup.find_all(["strong", "b", "em", "i"]):
            while isinstance(tag.next_sibling, Tag) and tag.next_sibling.name == tag.name:
                nxt = tag.next_sibling
                for child in list(nxt.contents):
                    tag.append(child)
                nxt.decompose()

    @staticmethod
    def _neighbour(node, forward: bool) -> str:
        """The character of running text just after (or before) ``node``, within its block."""
        cur = node
        while cur is not None and getattr(cur, "name", None) not in BLOCK_TAGS:
            sib = cur.next_sibling if forward else cur.previous_sibling
            while sib is not None:
                if isinstance(sib, Tag) and sib.name in ("br", "img") or getattr(sib, "name", None) in BLOCK_TAGS:
                    return ""
                text = sib.get_text() if isinstance(sib, Tag) else str(sib)
                if text:
                    return text[0] if forward else text[-1]
                sib = sib.next_sibling if forward else sib.previous_sibling
            cur = cur.parent
        return ""

    def _abs(self, url: str) -> str:
        url = (url or "").strip()
        if url.startswith("//"):
            return "https:" + url
        return urljoin(self.base_url, url) if self.base_url else url

    def _skip(self, tag: Tag) -> bool:
        if tag.name in SKIP_TAGS:
            if tag.name in ("object", "embed"):
                data = tag.get("data") or tag.get("src") or ""
                self._note(f"An embedded document was not carried over: {self._abs(data)}" if data else "An embedded object was not carried over.")
            return True
        classes = _classes(tag)
        return any(part in classes for part in SKIP_CLASS_PARTS)

    def _note(self, message: str):
        if message not in self.result.notes:
            self.result.notes.append(message)

    def _is_block(self, node) -> bool:
        if not isinstance(node, Tag):
            return False
        if node.name in BLOCK_TAGS:
            return True
        if node.name == "img":
            return False
        # An inline wrapper (span, a, strong...) that contains block content is treated as a block.
        return node.name in ("span", "a", "strong", "b", "em", "i", "font", "u") and node.find(
            ["p", "div", "figure", "ul", "ol", "table", "blockquote", "pre", "iframe", "video", "h1", "h2", "h3", "h4", "h5", "h6"]
        ) is not None

    # -- block level ----------------------------------------------------------------------

    def _blocks(self, parent) -> list[str]:
        """Markdown blocks for the children of ``parent``; runs of inline nodes form paragraphs."""
        out: list[str] = []
        inline: list = []

        def flush():
            if inline:
                text = self._paragraph(inline)
                if text:
                    out.append(text)
                inline.clear()

        for child in parent.children:
            if isinstance(child, NavigableString):
                if type(child) is NavigableString:  # comments/doctype are subclasses; skip them
                    inline.append(child)
                continue
            if self._skip(child):
                continue
            if self._is_block(child):
                flush()
                out.extend(self._block(child))
            else:
                inline.append(child)
        flush()
        return out

    def _paragraph(self, nodes) -> str:
        text = "".join(self._inline(n) for n in nodes)
        return self._tidy_paragraph(text)

    def _tidy_paragraph(self, text: str) -> str:
        # Two bold runs side by side ("**a****b**") are one bold run.
        text = re.sub(r"(?<!\*)\*\*\*\*(?!\*)", "", text)
        lines = [ln.strip(" ") for ln in text.split("\n")]
        # Drop empty lines created by stray <br>s at the edges and collapse repeated breaks.
        cleaned: list[str] = []
        for ln in lines:
            bare = ln.rstrip("\\").strip()
            if not bare:
                if cleaned and not cleaned[-1].endswith("\\"):
                    cleaned[-1] += "\\"
                continue
            cleaned.append(ln if ln.startswith(("![", "[")) else LINE_START_RE.sub(_escape_line_start, ln, count=1))
        while cleaned and cleaned[-1].endswith("\\"):
            cleaned[-1] = cleaned[-1][:-1].rstrip()
            if not cleaned[-1]:
                cleaned.pop()
        return "\n".join(cleaned).strip()

    def _block(self, tag: Tag) -> list[str]:
        name = tag.name
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            return self._heading(tag)
        if name == "p":
            return self._blocks(tag) if tag.find(self._is_block) else [self._paragraph(tag.children)]
        if name in ("ul", "ol"):
            # Galleries and slideshows are marked up as lists of figures; they are not real lists.
            items = [li for li in tag.find_all("li", recursive=False) if not self._skip(li)]
            if items and all(li.find("img") and not li.get_text(strip=True) for li in items):
                return [b for li in items for b in self._blocks(li)]
            return [self._list(tag)]
        if name == "blockquote":
            inner = "\n\n".join(b for b in self._blocks(tag) if b.strip())
            return ["\n".join(("> " + ln).rstrip() for ln in inner.split("\n"))] if inner else []
        if name == "pre":
            return [self._code_block(tag)]
        if name == "table":
            return self._table(tag)
        if name == "hr":
            return ["---"]
        if name == "figure":
            return self._figure(tag)
        if name == "iframe":
            return self._iframe(tag)
        if name == "video":
            return self._video(tag)
        if name == "figcaption":
            text = self._paragraph(tag.children)
            return [_wrap("*", text)] if text else []
        if name == "dt":
            text = self._paragraph(tag.children)
            return [_wrap("**", text)] if text else []
        return self._blocks(tag)

    def _heading(self, tag: Tag) -> list[str]:
        level = int(tag.name[1])
        text = self._paragraph(tag.children).replace("\\\n", " ").replace("\n", " ").strip()
        # A heading is already bold; WordPress authors often wrap the whole heading in <strong>.
        if m := re.fullmatch(r"\*\*(.+)\*\*", text):
            if "**" not in m.group(1):
                text = m.group(1)
        if not text:
            return []
        if text.startswith("!["):  # an image placed inside a heading
            return [text]
        return ["#" * level + " " + text]

    def _list(self, tag: Tag, depth: int = 0) -> str:
        ordered = tag.name == "ol"
        try:
            number = int(tag.get("start") or 1)
        except ValueError:
            number = 1
        lines: list[str] = []
        for li in tag.find_all("li", recursive=False):
            if self._skip(li):
                continue
            marker = f"{number}. " if ordered else "- "
            number += 1
            blocks = self._blocks(li)
            body = "\n\n".join(b for b in blocks if b.strip()) or ""
            pad = " " * len(marker)
            item_lines = body.split("\n") if body else [""]
            # Nested lists directly follow their parent text without a blank line.
            compact: list[str] = []
            for i, ln in enumerate(item_lines):
                if ln == "" and i + 1 < len(item_lines) and re.match(r"\s*(- |\d+\. )", item_lines[i + 1]):
                    continue
                compact.append(ln)
            lines.append(marker + compact[0])
            lines.extend((pad + ln).rstrip() for ln in compact[1:])
        return "\n".join(lines)

    def _code_block(self, tag: Tag) -> str:
        for br in tag.find_all("br"):
            br.replace_with("\n")
        code = tag.get_text().replace("\r\n", "\n").replace(" ", " ").strip("\n")
        longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
        fence = "`" * max(3, longest + 1)
        return f"{fence}\n{code}\n{fence}"

    def _table(self, tag: Tag) -> list[str]:
        rows: list[list[str]] = []
        header_rows = 0
        spans = False
        for tr in tag.find_all("tr"):
            if tr.find_parent("table") is not tag:
                continue
            cells = []
            for cell in tr.find_all(["th", "td"], recursive=False):
                if cell.get("colspan") not in (None, "1") or cell.get("rowspan") not in (None, "1"):
                    spans = True
                text = " ".join(b.replace("\\\n", " ").replace("\n", " ") for b in self._blocks(cell) if b.strip())
                cells.append(text.replace("|", "\\|").strip())
            if not cells:
                continue
            if tr.find_parent("thead") is not None or (not rows and tr.find("th") and not tr.find("td")):
                header_rows += 1
            rows.append(cells)
        if not rows:
            return []
        if spans:
            self._note("A table with merged cells was flattened; check its layout.")
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        if header_rows == 0:
            # Markdown tables need a header row; the first source row takes that place.
            header_rows = 1
        header, body = rows[0], rows[1:]
        lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * width) + " |"]
        lines += ["| " + " | ".join(r) + " |" for r in body]
        out = ["\n".join(lines)]
        caption = tag.find("caption")
        if caption and (text := self._paragraph(caption.children)):
            out.append(_wrap("*", text))
        return out

    def _figure(self, tag: Tag) -> list[str]:
        """Images, galleries, embeds and tables are all wrapped in <figure> by WordPress."""
        out: list[str] = []
        own_caption = None
        for child in tag.children:
            if isinstance(child, NavigableString):
                if type(child) is NavigableString and child.strip():
                    out.append(self._tidy_paragraph(escape_text(_clean_ws(str(child)))))
                continue
            if self._skip(child):
                continue
            if child.name == "figcaption":
                own_caption = child
            elif child.name == "img":
                caption = tag.find("figcaption", recursive=False)
                out.append(self._image(child, caption=self._plain(caption) if caption else ""))
            elif child.name == "a" and child.find("img") and not child.get_text(strip=True):
                caption = tag.find("figcaption", recursive=False)
                out.append(self._linked_image(child, caption=self._plain(caption) if caption else ""))
            elif self._is_block(child):
                out.extend(self._block(child))
            else:
                text = self._paragraph([child])
                if text:
                    out.append(text)
        if own_caption is not None:
            text = self._paragraph(own_caption.children).replace("\\\n", " ").replace("\n", " ")
            if text:
                out.append(_wrap("*", text))
        return out

    def _iframe(self, tag: Tag) -> list[str]:
        src = tag.get("src") or tag.get("data-src") or ""
        if not src:
            return []
        url = embed_url(self._abs(src))
        self.result.videos.append(url)
        return [f"[{escape_text(url)}]({_link_dest(url)})"]

    def _video(self, tag: Tag) -> list[str]:
        src = tag.get("src") or ""
        if not src and (source := tag.find("source")):
            src = source.get("src") or ""
        if not src:
            return []
        url = self._abs(src)
        self.result.videos.append(url)
        local = self.resolve_video(url) if self.resolve_video else None
        if local:
            return [f"![Video]({_link_dest(local)})"]
        return [f"[{escape_text(url)}]({_link_dest(url)})"]

    # -- inline level ---------------------------------------------------------------------

    def _plain(self, tag: Tag) -> str:
        return _clean_ws(tag.get_text(" ")).strip()

    def _image(self, img: Tag, caption: str = "") -> str:
        src = img.get("data-orig-file") or img.get("src") or img.get("data-src") or ""
        if not src:
            return ""
        classes = _classes(img)
        alt = _clean_ws(img.get("alt") or "").strip()
        if "emoji" in classes or "wp-smiley" in classes:
            return escape_text(alt)
        url = self._abs(src)
        if url.startswith("data:"):
            self._note("An image embedded as inline data was not carried over.")
            return ""
        new_url = self.resolve_image(url, alt, caption) if self.resolve_image else None
        final = new_url or url
        self.result.images.append(final)
        return f"![{escape_text(alt)}]({_link_dest(final)})"

    def _linked_image(self, a: Tag, caption: str = "") -> str:
        parts = [self._image(img, caption) for img in a.find_all("img")]
        image = " ".join(p for p in parts if p)
        if not image:
            return ""
        href = self._abs(a.get("href") or "")
        # WordPress links images to their own file or attachment page; that link is redundant.
        if not href or IMAGE_EXT_RE.search(urlsplit(href).path) or a.get("rel") and "attachment" in " ".join(a.get("rel")):
            return image
        host = urlsplit(href).netloc
        if a.find("img", attrs={"data-permalink": True}) is not None and host.endswith(("vglug.org", "wordpress.com")):
            return image
        href = self._link(href)
        return f"[{image}]({_link_dest(href)})"

    def _link(self, href: str) -> str:
        if self.resolve_link:
            href = self.resolve_link(href) or href
        if href.startswith(("http://", "https://")) and href not in self.result.external_links:
            self.result.external_links.append(href)
        return href

    def _inline(self, node) -> str:
        if isinstance(node, NavigableString):
            if type(node) is not NavigableString:
                return ""
            return escape_text(_clean_ws(str(node)))
        if self._skip(node):
            return ""
        name = node.name
        if name == "br":
            return "\\\n"
        if name == "img":
            return self._image(node)
        inner = "".join(self._inline(c) for c in node.children)
        if name in ("strong", "b", "em", "i", "cite", "del", "s", "strike"):
            marker = "**" if name in ("strong", "b") else "*" if name in ("em", "i", "cite") else "~~"
            # Bold inside bold (or italic inside italic) adds nothing and cannot be written in Markdown.
            if node.find_parent(["strong", "b"] if marker == "**" else ["em", "i", "cite"] if marker == "*" else ["del", "s", "strike"]):
                return inner
            return _wrap(marker, inner, self._neighbour(node, False), self._neighbour(node, True))
        if name in ("code", "kbd", "tt", "samp"):
            code = _clean_ws(node.get_text())
            if not code.strip():
                return ""
            ticks = "`" * (max((len(m) for m in re.findall(r"`+", code)), default=0) + 1)
            pad = " " if code.startswith("`") or code.endswith("`") else ""
            return f"{ticks}{pad}{code.strip() if not pad else code}{pad}{ticks}"
        if name == "a":
            return self._anchor(node, inner)
        if name == "iframe":
            return " ".join(self._iframe(node))
        if name == "video":
            return " ".join(self._video(node))
        return inner

    def _anchor(self, a: Tag, inner: str) -> str:
        href = (a.get("href") or "").strip()
        if a.find("img") and not a.get_text(strip=True):
            return self._linked_image(a)
        if not href or href.startswith(("#", "javascript:")) or a.find_parent("a") is not None:
            return inner
        if not inner.strip():
            return ""
        href = self._abs(href)
        if not href.startswith(("http://", "https://", "mailto:", "/")):
            return inner
        href = self._link(href)
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()):]
        label = inner.strip().replace("\\\n", " ").replace("\n", " ")
        return f"{lead}[{label}]({_link_dest(href)}){trail}"


def html_to_markdown(html: str, **kwargs) -> Conversion:
    return HtmlToMarkdown(**kwargs).convert(html)


def html_to_text(html: str) -> str:
    """Plain text of an HTML fragment (used for titles and excerpts)."""
    return _clean_ws(BeautifulSoup(html or "", "html.parser").get_text(" ")).strip()
