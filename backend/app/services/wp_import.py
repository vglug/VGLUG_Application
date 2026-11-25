"""Import posts from a WordPress.com site into blogs, events and meetups.

The importer is additive and repeatable: every imported item remembers the address of the
post it came from (``ContentItem.source_url``) and every downloaded file remembers where it was
downloaded from (``Media.source_url``), so running it again skips what is already here.
Existing content is never deleted or overwritten.
"""

import html
import io
import json
import logging
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from flask import current_app
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified
from werkzeug.datastructures import FileStorage

from ..errors import ApiError
from ..extensions import db
from ..models import ContentItem, EventDetails, Media, utcnow
from ..validation import SLUG_RE, slugify
from .content import TYPE_PATHS
from .html_to_markdown import HtmlToMarkdown, html_to_text
from .markdown import render_markdown
from .media_refs import media_url, sync_content_media
from .storage import FILE_TYPES, create_media_record, detect_type, save_upload

log = logging.getLogger(__name__)

API_ROOT = "https://public-api.wordpress.com/rest/v1.1/sites"
USER_AGENT = "Mozilla/5.0 (compatible; site-content-migration)"
PAGE_SIZE = 100
MEDIA_CATEGORY = {"blog": "blogs", "event": "events", "meetup": "meetups"}
MIN_BODY_CHARS = 20  # the admin editor refuses to publish a shorter body
VIDEO_EXTENSIONS = {"mp4", "m4v", "webm"}
# Hosts whose /wp-content/uploads/ files accept ?w= resizing and whose bare URL is the original file.
WP_PHOTON_RE = re.compile(r"^i\d\.wp\.com/")
LOCAL_IMAGE_BLOCK_RE = re.compile(r"^!\[[^\]]*\]\((/media/[^)\s]+)\)$")


class FetchError(Exception):
    pass


class TooLarge(FetchError):
    pass


def http_get(url: str, *, max_bytes: int, timeout: int = 60, retries: int = 3, pause: float = 1.5) -> bytes:
    """GET with retries. Raises TooLarge when the body exceeds ``max_bytes`` and FetchError otherwise."""
    last = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(_ascii_url(url), headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - http(s) only, checked below
                data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise TooLarge(f"larger than {max_bytes // (1024 * 1024)} MB")
            return data
        except TooLarge:
            raise
        except urllib.error.HTTPError as exc:
            last = FetchError(f"HTTP {exc.code}")
            if exc.code in (400, 401, 403, 404, 410):
                break  # retrying will not help
        except Exception as exc:  # noqa: BLE001 - network errors come in many shapes
            last = FetchError(f"{exc.__class__.__name__}: {exc}")
        if attempt < retries:
            time.sleep(pause * attempt)
    raise last or FetchError("download failed")


def _ascii_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise FetchError("not an http(s) address")
    return urlunsplit((
        parts.scheme,
        parts.netloc.encode("idna").decode() if not parts.netloc.isascii() else parts.netloc,
        quote(parts.path, safe="/%:@!$&'()*+,;=~-._"),
        quote(parts.query, safe="=&%:@!$'()*+,;/?~-._"),
        "",
    ))


def is_wp_upload(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.netloc.lower()
    return host.endswith(".files.wordpress.com") or (
        "/wp-content/uploads/" in parts.path and (host.endswith(".wordpress.com") or host.endswith("vglug.org"))
    )


def original_file_url(url: str) -> str:
    """The address of the full-size original, without WordPress resizing parameters."""
    url = html.unescape(url.strip())
    if url.startswith("//"):
        url = "https:" + url
    parts = urlsplit(url)
    rest = parts.netloc + parts.path
    if WP_PHOTON_RE.match(rest):  # i0.wp.com/<host>/<path> is a resizing proxy
        url = "https://" + WP_PHOTON_RE.sub("", rest)
        parts = urlsplit(url)
    if is_wp_upload(url):
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _norm_title(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.casefold())


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass
class PostResult:
    source_url: str
    title: str
    type: str
    outcome: str = ""  # imported | updated | skipped_imported | skipped_existing | failed | dry_run
    content_id: int | None = None
    path: str = ""
    notes: list[str] = field(default_factory=list)
    error: str = ""
    images: int = 0
    videos: int = 0
    external_links: int = 0


@dataclass
class Report:
    site: str
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime | None = None
    found: dict = field(default_factory=lambda: {"blog": 0, "event": 0, "meetup": 0})
    results: list[PostResult] = field(default_factory=list)
    images_downloaded: int = 0
    images_reused: int = 0
    videos_stored: int = 0
    failed_images: list[tuple[str, str, str]] = field(default_factory=list)  # (post url, file url, reason)
    links_rewritten: int = 0
    fetch_errors: list[str] = field(default_factory=list)

    def count(self, outcome: str, ctype: str | None = None) -> int:
        return sum(1 for r in self.results if r.outcome == outcome and (ctype is None or r.type == ctype))


class WordPressImporter:
    def __init__(self, site: str, *, cache_dir: str | Path | None = None, refresh: bool = False,
                 dry_run: bool = False, update_existing: bool = False, only_type: str | None = None,
                 limit: int | None = None, echo=None, fetch=http_get, workers: int = 4):
        self.site = site.strip().removeprefix("https://").removeprefix("http://").strip("/")
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.refresh = refresh
        self.dry_run = dry_run
        self.update_existing = update_existing
        self.only_type = only_type
        self.limit = limit
        self.echo = echo or (lambda message: None)
        self.fetch = fetch
        self.workers = workers
        self.report = Report(site=self.site)
        self._category_tree: dict[int, tuple[str, int]] = {}
        self._media_cache: dict[str, Media | None] = {}
        self._prefetched: dict[str, bytes | Exception] = {}
        self._current: PostResult | None = None

    # -- source ---------------------------------------------------------------------------

    def _api_json(self, path: str, cache_name: str) -> dict:
        cache_file = self.cache_dir / cache_name if self.cache_dir else None
        if cache_file and cache_file.is_file() and not self.refresh:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        raw = self.fetch(f"{API_ROOT}/{self.site}/{path}", max_bytes=64 * 1024 * 1024, timeout=180)
        data = json.loads(raw.decode("utf-8"))
        if cache_file:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data

    def fetch_posts(self) -> list[dict]:
        """Every published post, oldest first, following pagination to the end."""
        posts: dict[int, dict] = {}
        page, found = 1, None
        while True:
            try:
                data = self._api_json(
                    f"posts/?number={PAGE_SIZE}&page={page}&order=ASC&order_by=date&status=publish&type=post",
                    f"posts-{page:03d}.json",
                )
            except (FetchError, ValueError) as exc:
                self.report.fetch_errors.append(f"Post list page {page} could not be read: {exc}")
                self.echo(f"  ! page {page} of the post list could not be read: {exc}")
                break
            found = data.get("found", found)
            batch = data.get("posts") or []
            for post in batch:
                posts[post["ID"]] = post
            self.echo(f"  fetched page {page}: {len(batch)} posts ({len(posts)}/{found})")
            if len(batch) < PAGE_SIZE or (found is not None and len(posts) >= found):
                break
            page += 1
        if found is not None and len(posts) < found:
            self.report.fetch_errors.append(f"The site reports {found} posts but only {len(posts)} could be read.")
        try:
            cats = self._api_json("categories/?number=1000", "categories.json").get("categories") or []
            self._category_tree = {c["ID"]: (c["slug"], c.get("parent") or 0) for c in cats}
        except (FetchError, ValueError) as exc:
            self.report.fetch_errors.append(f"The category list could not be read: {exc}")
        return sorted(posts.values(), key=lambda p: (p.get("date") or "", p["ID"]))

    def classify(self, post: dict) -> str:
        """Event and Meetup categories (including their sub-categories) decide the type; the rest are blogs."""
        slugs = set()
        for cat in (post.get("categories") or {}).values():
            slug, parent = cat.get("slug", ""), cat.get("parent") or 0
            slugs.add(slug)
            seen = set()
            while parent and parent not in seen:
                seen.add(parent)
                slug, parent = self._category_tree.get(parent, ("", 0))
                slugs.add(slug)
        if "event" in slugs:
            return "event"
        if "meetup" in slugs:
            return "meetup"
        return "blog"

    # -- media ----------------------------------------------------------------------------

    def _note(self, message: str):
        if self._current is not None and message not in self._current.notes:
            self._current.notes.append(message)

    def _existing_media(self, source: str) -> Media | None:
        if source not in self._media_cache:
            self._media_cache[source] = db.session.scalar(
                select(Media).where(Media.source_url == source, Media.status == "ready").order_by(Media.id)
            )
        return self._media_cache[source]

    def _download(self, source: str, limit: int) -> bytes:
        if source in self._prefetched:
            data = self._prefetched.pop(source)
            if isinstance(data, Exception):
                raise data
            return data
        try:
            return self.fetch(source, max_bytes=limit)
        except TooLarge:
            if not is_wp_upload(source):
                raise
            # The original is over the upload limit; take the largest resized copy WordPress offers.
            data = self.fetch(source + "?w=2560", max_bytes=limit)
            self._note(f"An image was larger than the upload limit and was stored at 2560px wide: {source}")
            return data

    def prefetch(self, sources: list[str]):
        """Download a post's files in parallel; errors are kept and raised when the file is used."""
        limit = current_app.config["MAX_IMAGE_BYTES"]
        todo = [s for s in dict.fromkeys(sources) if s not in self._prefetched and self._existing_media(s) is None]
        if not todo or self.dry_run:
            return

        def grab(source):
            try:
                return source, self._download_plain(source, limit)
            except Exception as exc:  # noqa: BLE001
                return source, exc

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for source, data in pool.map(grab, todo):
                self._prefetched[source] = data

    def _download_plain(self, source: str, limit: int) -> bytes:
        try:
            return self.fetch(source, max_bytes=limit)
        except TooLarge:
            if not is_wp_upload(source):
                raise
            return self.fetch(source + "?w=2560", max_bytes=limit)

    def store_file(self, url: str, ctype: str, *, alt: str = "", caption: str = "", video: bool = False) -> Media | None:
        """Download ``url`` into local media storage (or reuse an earlier download). None on failure."""
        source = original_file_url(url)
        existing = self._existing_media(source)
        if existing is not None:
            self.report.images_reused += 1
            return existing
        if self.dry_run:
            return None
        cfg = current_app.config
        try:
            data = self._download(source, cfg["MAX_VIDEO_BYTES" if video else "MAX_IMAGE_BYTES"])
            detected = detect_type(data[:16])
            if detected is None and not video:
                data, detected = self._reencode(data)
            if detected is None:
                raise FetchError("not a supported image or video format")
            _, kind, _, ext = FILE_TYPES[detected]
            if (kind == "video") != video:
                raise FetchError(f"expected {'a video' if video else 'an image'} but received {kind}")
            stem = unquote(urlsplit(source).path.rsplit("/", 1)[-1]).rsplit(".", 1)[0] or "file"
            upload = FileStorage(stream=io.BytesIO(data), filename=f"{stem}.{ext}")
            stored = save_upload(upload, MEDIA_CATEGORY[ctype])
            media = create_media_record(
                stored, category=MEDIA_CATEGORY[ctype], original_filename=f"{stem}.{ext}", admin_id=None,
                alt_text=alt, caption=caption, source_url=source[:1000],
            )
        except (FetchError, ApiError, OSError) as exc:
            reason = exc.message if isinstance(exc, ApiError) else str(exc)
            self.report.failed_images.append((self._current.source_url if self._current else "", source, reason))
            self._media_cache[source] = None
            return None
        self._media_cache[source] = media
        if video:
            self.report.videos_stored += 1
        else:
            self.report.images_downloaded += 1
        return media

    @staticmethod
    def _reencode(data: bytes) -> tuple[bytes, str | None]:
        """Formats the site cannot serve (BMP, TIFF...) are converted losslessly to PNG."""
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.load()
                out = io.BytesIO()
                img.convert("RGBA" if "A" in img.getbands() or img.mode == "P" else "RGB").save(out, "PNG")
                return out.getvalue(), "png"
        except Exception:  # noqa: BLE001 - anything Pillow cannot read is simply unsupported
            return data, None

    # -- one post -------------------------------------------------------------------------

    def _slug_for(self, post: dict, title: str, ctype: str, own_id: int | None = None) -> str:
        candidate = (post.get("slug") or "").strip().lower()
        if not SLUG_RE.match(candidate) or len(candidate) > 180:
            candidate = slugify(title)
            if candidate == "item":
                candidate = f"post-{post['ID']}"
        stmt = select(ContentItem.id).where(ContentItem.type == ctype, ContentItem.slug == candidate)
        if own_id:
            stmt = stmt.where(ContentItem.id != own_id)
        if db.session.scalar(stmt):
            candidate = f"{candidate[:170]}-{post['ID']}"
        return candidate

    @staticmethod
    def _excerpt(post: dict) -> str:
        text = html_to_text(post.get("excerpt") or "")
        text = re.sub(r"\s*(\[(…|\.\.\.|&hellip;)\]|Continue reading.*)$", "", text).strip()
        if len(text) > 500:
            text = text[:499].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        return text

    def _terms(self, post: dict, key: str) -> list[str]:
        names = [html.unescape(v.get("name") or k) for k, v in (post.get(key) or {}).items()]
        return [" ".join(n.split())[:80] for n in names if n.strip()]

    def _image_sources(self, post: dict) -> list[str]:
        soup = BeautifulSoup(post.get("content") or "", "html.parser")
        sources = []
        for img in soup.find_all("img"):
            src = img.get("data-orig-file") or img.get("src") or ""
            if src and not src.startswith("data:") and "emoji" not in " ".join(img.get("class") or []):
                sources.append(original_file_url(src))
        if post.get("featured_image"):
            sources.append(original_file_url(post["featured_image"]))
        return sources

    def convert(self, post: dict, ctype: str) -> tuple[str, Media | None, object]:
        """Returns (markdown, cover, conversion)."""
        stored: dict[str, Media] = {}

        def resolve_image(url: str, alt: str, caption: str) -> str | None:
            media = self.store_file(url, ctype, alt=alt, caption=caption)
            if media is None:
                if not self.dry_run:
                    self._note(f"An image could not be copied and still loads from its original address: {url}")
                return None
            local = media_url(media.relative_path)
            stored[local] = media
            return local

        def resolve_video(url: str) -> str | None:
            ext = urlsplit(url).path.rsplit(".", 1)[-1].lower()
            if ext in VIDEO_EXTENSIONS:
                media = self.store_file(url, ctype, video=True)
                if media is not None:
                    return media_url(media.relative_path)
            self._note(f"A video file is linked at its original address and was not copied: {url}")
            return None

        converter = HtmlToMarkdown(
            base_url=f"https://{self.site}/", resolve_image=resolve_image, resolve_video=resolve_video
        )
        conversion = converter.convert(post.get("content") or "")
        for note in conversion.notes:
            self._note(note)
        markdown = conversion.markdown

        for link in conversion.external_links:
            if is_wp_upload(link) and not re.search(r"\.(jpe?g|png|gif|webp)$", urlsplit(link).path, re.I):
                self._note(f"A linked file is still hosted on the old site: {link}")

        # Formatting that did not survive as Markdown shows up as stray markers in the rendered page.
        rendered = BeautifulSoup(render_markdown(markdown), "html.parser").get_text()
        original = BeautifulSoup(post.get("content") or "", "html.parser").get_text()
        if (rendered.count("**") > original.count("**")) or (rendered.count("](") > original.count("](")):
            self._note("Some bold, italic or link markers may show as plain text; check the formatting.")

        cover = None
        if post.get("featured_image"):
            cover = self.store_file(post["featured_image"], ctype)
            if cover is None and not self.dry_run:
                self._note(f"The featured image could not be copied: {post['featured_image']}")
        blocks = markdown.strip().split("\n\n") if markdown.strip() else []
        if blocks and (m := LOCAL_IMAGE_BLOCK_RE.match(blocks[0].strip())) and m.group(1) in stored:
            first = stored[m.group(1)]
            rest = blocks[1:]
            if first.caption and rest and html_to_text(render_markdown(rest[0])) == first.caption:
                rest = rest[1:]
            remaining = "\n\n".join(rest)
            # The article opens with this image. The page shows the cover above the body, so it
            # becomes the cover instead of appearing twice - unless the image is all the post has,
            # in which case it stays in the body (the editor will not save an empty body).
            if (cover is None or cover.id == first.id) and len(remaining.strip()) >= MIN_BODY_CHARS:
                cover = first
                markdown = remaining + "\n"
            elif cover is not None and cover.id == first.id:
                cover = None
        if len(markdown) > 200_000:
            self._note("The article is longer than the editor allows (200,000 characters); it must be shortened before it can be re-saved.")
        return markdown, cover, conversion

    def import_post(self, post: dict) -> PostResult:
        source_url = re.sub(r"^http://", "https://", post.get("URL") or f"https://{self.site}/?p={post['ID']}")
        title = " ".join(html.unescape(post.get("title") or "").split()) or f"Untitled post {post['ID']}"
        ctype = self.classify(post)
        result = PostResult(source_url=source_url, title=title, type=ctype)
        self._current = result

        existing = db.session.scalar(select(ContentItem).where(ContentItem.source_url == source_url))
        if existing is not None and not (self.update_existing and existing.updated_by_id is None):
            result.outcome, result.content_id = "skipped_imported", existing.id
            return result
        if existing is None:
            # A post someone already re-created by hand (under any type) is not imported a second time.
            for other in db.session.scalars(select(ContentItem).where(ContentItem.source_url.is_(None))):
                if _norm_title(other.title) == _norm_title(title):
                    result.outcome, result.content_id = "skipped_existing", other.id
                    return result

        if len(title) > 200:
            title = title[:199].rstrip() + "…"
            self._note("The title was longer than 200 characters and was shortened.")
        self.prefetch(self._image_sources(post))
        markdown, cover, conversion = self.convert(post, ctype)
        self._prefetched.clear()
        result.images, result.videos = len(conversion.images), len(conversion.videos)
        result.external_links = len(conversion.external_links)
        if self.dry_run:
            result.outcome = "dry_run"
            return result

        published = _parse_date(post.get("date")) or utcnow()
        modified = _parse_date(post.get("modified")) or published
        item = existing or ContentItem(type=ctype, source_url=source_url)
        item.title = title
        item.slug = self._slug_for(post, title, ctype, own_id=item.id)
        item.summary = self._excerpt(post)
        item.body_md = markdown
        item.status = "published"
        item.cover_media_id = cover.id if cover else None
        item.author_name = " ".join(((post.get("author") or {}).get("name") or "").split())[:120]
        item.categories = self._terms(post, "categories")
        item.tags = self._terms(post, "tags")
        item.published_at = published
        item.source_modified_at = modified
        # Historical posts must never be emailed to subscribers as if they were new.
        item.announced_at = item.announced_at or utcnow()
        item.created_at = published
        item.updated_at = modified
        if existing is not None:
            flag_modified(item, "updated_at")  # otherwise re-importing would stamp today's date
        if not markdown.strip():
            self._note("The post has no body text.")
        if ctype in ("event", "meetup") and item.event is None:
            # WordPress posts carry no structured date or venue; the publication date stands in.
            item.event = EventDetails(starts_at=published, timezone="Asia/Kolkata", event_status="completed")
        item.import_notes = "\n".join(result.notes)
        item.import_status = "needs_review" if result.notes else "imported"
        db.session.add(item)
        sync_content_media(item)
        db.session.commit()
        result.outcome = "updated" if existing is not None else "imported"
        result.content_id = item.id
        result.path = f"/{TYPE_PATHS[ctype]}/{item.id}-{item.slug}"
        return result

    # -- whole run ------------------------------------------------------------------------

    def rewrite_internal_links(self) -> int:
        """Point links between imported posts at their new pages instead of the old site."""
        items = db.session.scalars(select(ContentItem).where(ContentItem.source_url.is_not(None))).all()
        targets = {}
        for item in items:
            path = urlsplit(item.source_url).path.rstrip("/")
            if path:
                targets[path] = f"/{TYPE_PATHS[item.type]}/{item.id}-{item.slug}"
        hosts = "|".join(re.escape(h) for h in {self.site, "www." + self.site, "villupuramglug.wordpress.com"})
        link_re = re.compile(rf"\]\(<?https?://(?:{hosts})(/\d{{4}}/\d{{2}}/\d{{2}}/[^)\s>#?]+?)/?>?\)")
        changed = 0
        for item in items:
            if item.updated_by_id is not None:
                continue  # an admin has edited it since; leave their text alone
            count = 0

            def swap(match):
                nonlocal count
                target = targets.get(unquote(match.group(1)).rstrip("/")) or targets.get(match.group(1).rstrip("/"))
                if not target:
                    return match.group(0)
                count += 1
                return f"]({target})"

            body = link_re.sub(swap, item.body_md)
            if count:
                item.body_md = body
                # Keep the original "last modified" date rather than stamping today's.
                item.updated_at = item.source_modified_at or item.updated_at
                flag_modified(item, "updated_at")
                changed += count
        db.session.commit()
        return changed

    def run(self) -> Report:
        self.echo(f"Reading posts from {self.site} …")
        posts = self.fetch_posts()
        for post in posts:
            self.report.found[self.classify(post)] += 1
        if self.only_type:
            posts = [p for p in posts if self.classify(p) == self.only_type]
        if self.limit:
            posts = posts[: self.limit]
        total = len(posts)
        for index, post in enumerate(posts, 1):
            try:
                result = self.import_post(post)
            except Exception as exc:  # noqa: BLE001 - one bad post must not stop the run
                db.session.rollback()
                log.exception("Import failed for %s", post.get("URL"))
                result = self._current or PostResult(source_url=post.get("URL", ""), title="", type="blog")
                result.outcome, result.error = "failed", f"{exc.__class__.__name__}: {exc}"
            finally:
                self._prefetched.clear()
            self.report.results.append(result)
            flag = {"imported": "+", "updated": "~", "failed": "!", "dry_run": "?"}.get(result.outcome, "=")
            self.echo(f"[{index}/{total}] {flag} {result.type:6} {result.title[:70]}"
                      + (f"  ({len(result.notes)} note(s))" if result.notes else "")
                      + (f"  ERROR {result.error}" if result.error else ""))
        if not self.dry_run:
            self.report.links_rewritten = self.rewrite_internal_links()
        self.report.finished_at = utcnow()
        return self.report


# -- reporting ----------------------------------------------------------------------------


def render_report(report: Report) -> str:
    r = report
    lines = [
        f"# WordPress import report — {r.site}",
        "",
        f"- Started: {r.started_at:%Y-%m-%d %H:%M:%S} UTC",
        f"- Finished: {r.finished_at:%Y-%m-%d %H:%M:%S} UTC" if r.finished_at else "- Finished: (not finished)",
        "",
        "## Posts",
        "",
        "| Type | Found on old site | Imported this run | Updated | Already imported | Already on new site | Failed |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for ctype, label in (("blog", "Blogs"), ("event", "Events"), ("meetup", "Meetups")):
        lines.append(
            f"| {label} | {r.found[ctype]} | {r.count('imported', ctype)} | {r.count('updated', ctype)} | "
            f"{r.count('skipped_imported', ctype)} | {r.count('skipped_existing', ctype)} | {r.count('failed', ctype)} |"
        )
    lines.append(
        f"| **Total** | {sum(r.found.values())} | {r.count('imported')} | {r.count('updated')} | "
        f"{r.count('skipped_imported')} | {r.count('skipped_existing')} | {r.count('failed')} |"
    )
    done = [x for x in r.results if x.outcome in ("imported", "updated", "dry_run")]
    lines += [
        "",
        "## Media and links",
        "",
        f"- Images downloaded and stored locally: {r.images_downloaded}",
        f"- Images reused from an earlier download (no duplicate stored): {r.images_reused}",
        f"- Image downloads that failed: {len(r.failed_images)}",
        f"- Video files stored locally: {r.videos_stored}",
        f"- Embedded videos and players kept as links to the original: {sum(x.videos for x in done)}",
        f"- External links preserved: {sum(x.external_links for x in done)}",
        f"- Links between old posts re-pointed to the new pages: {r.links_rewritten}",
    ]
    if r.fetch_errors:
        lines += ["", "## Problems reading the old site", ""] + [f"- {e}" for e in r.fetch_errors]

    def section(title: str, rows: list[str], empty: str):
        lines.extend(["", f"## {title}", ""])
        lines.extend(rows or [empty])

    section("Failed posts", [f"- {x.title} — {x.source_url} — {x.error}" for x in r.results if x.outcome == "failed"], "None.")
    section("Failed image downloads", [f"- {file} — {reason} (post: {post})" for post, file, reason in r.failed_images], "None.")
    section(
        "Duplicates skipped",
        [f"- {x.title} — {x.source_url} — "
         + ("imported earlier" if x.outcome == "skipped_imported" else "an item with the same title already existed on the new site")
         + f" (item {x.content_id})" for x in r.results if x.outcome.startswith("skipped")],
        "None.",
    )
    review = [x for x in r.results if x.notes and x.outcome in ("imported", "updated")]
    rows = []
    for x in review:
        rows.append(f"- **{x.title}** ({x.type}, {x.path}) — {x.source_url}")
        rows.extend(f"  - {note}" for note in x.notes)
    section(f"Posts needing manual review ({len(review)})", rows, "None.")
    return "\n".join(lines) + "\n"


def write_report(report: Report, directory: str | Path) -> tuple[Path, Path]:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.strftime("%Y%m%d-%H%M%S")
    summary = directory / f"wordpress-import-{stamp}.md"
    detail = directory / f"wordpress-import-{stamp}.jsonl"
    summary.write_text(render_report(report), encoding="utf-8")
    with detail.open("w", encoding="utf-8") as out:
        for x in report.results:
            out.write(json.dumps(x.__dict__, ensure_ascii=False) + "\n")
    return summary, detail
