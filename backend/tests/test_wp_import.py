import json
from datetime import timezone

from sqlalchemy import func, select

from app.extensions import db
from app.models import ContentItem, EmailOutbox, Media
from app.services.html_to_markdown import embed_url, html_to_markdown
from app.services.markdown import render_markdown
from app.services.wp_import import FetchError, WordPressImporter, original_file_url, render_report

from .conftest import make_content, png_bytes

SITE = "old.example.org"
IMG = "https://oldsite.wordpress.com/wp-content/uploads/2020/01/photo.png"
MISSING = "https://oldsite.wordpress.com/wp-content/uploads/2020/01/missing.png"


def md(html: str, **kwargs) -> str:
    return html_to_markdown(html, **kwargs).markdown


# --- HTML to Markdown ----------------------------------------------------------------


def test_inline_formatting_and_breaks():
    out = md("<p><strong>Date : </strong>13-10-2013<br /><em>Venue</em> <a href='https://x.example/a_b'>here</a></p>")
    assert out == "**Date :** 13-10-2013\\\n*Venue* [here](https://x.example/a_b)\n"
    # Emphasis that ends on punctuation directly before a letter is closed before the punctuation.
    assert md("<p><strong>Team 1(</strong>Engineering)</p>") == "**Team 1**(Engineering)\n"
    assert md("<p><strong>a</strong><strong>, b</strong> c</p>") == "**a, b** c\n"
    assert md("<p><strong><span>Agenda</span><br /></strong></p>") == "**Agenda**\n"


def test_text_that_looks_like_markdown_is_escaped():
    out = md("<p>1. Not a list</p><p># not a heading *x* [y] snake_case &amp;amp;</p>")
    html = render_markdown(out)
    assert "<ol>" not in html and "<h" not in html and "<em>" not in html
    assert "1. Not a list" in html and "# not a heading *x* [y] snake_case &amp;amp;" in html


def test_tamil_headings_lists_quotes_code_and_tables():
    out = md(
        "<h2><strong>வணக்கம்</strong></h2><ul><li>ஒன்று<ul><li>உள்</li></ul></li><li>இரண்டு</li></ul>"
        "<ol start='3'><li>three</li></ol><blockquote><p>quote</p></blockquote>"
        "<pre class='wp-block-code'><code>ls -la | grep x\n</code></pre>"
        "<table><thead><tr><th>A</th><th>B</th></tr></thead><tbody><tr><td>1</td><td>a|b</td></tr></tbody></table>"
        "<hr />"
    )
    assert "## வணக்கம்" in out and "- ஒன்று\n  - உள்\n- இரண்டு" in out and "3. three" in out
    assert "> quote" in out and "```\nls -la | grep x\n```" in out
    assert "| A | B |\n| --- | --- |\n| 1 | a\\|b |" in out and out.rstrip().endswith("---")
    html = render_markdown(out)
    assert "<table>" in html and "<pre>" in html and "வணக்கம்" in html


def test_images_galleries_captions_and_embeds():
    html = (
        '<figure class="wp-block-image"><a href="https://o.example/p.jpg"><img src="https://o.example/p.jpg?w=300" '
        'data-orig-file="https://o.example/p.jpg" alt="Poster" /></a><figcaption>Event poster</figcaption></figure>'
        '<figure class="wp-block-gallery"><ul><li><figure><img src="https://o.example/a.jpg" alt="" /></figure></li>'
        '<li><figure><img src="https://o.example/b.jpg" alt="" /></figure></li></ul></figure>'
        '<figure class="wp-block-embed"><div><iframe src="https://www.youtube.com/embed/M2Gx1nCYNTw?rel=1"></iframe></div></figure>'
        '<div class="wp-block-file"><a href="https://o.example/doc.pdf">Order</a>'
        '<a href="https://o.example/doc.pdf" class="wp-block-file__button" download>Download</a></div>'
        '<div class="sharedaddy">Share this</div><script>alert(1)</script>'
    )
    result = html_to_markdown(html)
    assert result.markdown == (
        "![Poster](https://o.example/p.jpg)\n\n*Event poster*\n\n![](https://o.example/a.jpg)\n\n![](https://o.example/b.jpg)\n\n"
        "[https://www.youtube.com/watch?v=M2Gx1nCYNTw](https://www.youtube.com/watch?v=M2Gx1nCYNTw)\n\n"
        "[Order](https://o.example/doc.pdf)\n"
    )
    assert result.videos == ["https://www.youtube.com/watch?v=M2Gx1nCYNTw"] and len(result.images) == 3
    assert embed_url("//www.youtube-nocookie.com/embed/abcDEF123") == "https://www.youtube.com/watch?v=abcDEF123"


def test_original_file_url():
    assert original_file_url(IMG + "?w=300&amp;h=200") == IMG
    assert original_file_url("https://i0.wp.com/oldsite.files.wordpress.com/2020/a.jpg?resize=1,2") == (
        "https://oldsite.files.wordpress.com/2020/a.jpg"
    )
    assert original_file_url("https://cdn.example/a.jpg?token=1") == "https://cdn.example/a.jpg?token=1"


# --- Importer ------------------------------------------------------------------------


def _post(pid, title, content, *, cats=("Blogposts",), date="2020-01-05T10:00:00+05:30", slug=None, **extra):
    post = {
        "ID": pid, "title": title, "content": content, "excerpt": f"<p>{title} excerpt [&hellip;]</p>",
        "date": date, "modified": "2021-02-03T04:05:06+05:30", "slug": slug or f"post-{pid}",
        "URL": f"http://{SITE}/2020/01/05/{slug or f'post-{pid}'}/", "author": {"name": "Original Author"},
        "featured_image": "", "tags": {"Linux": {"name": "Linux"}},
        "categories": {c: {"name": c, "slug": c.lower(), "parent": 0, "ID": i + 1} for i, c in enumerate(cats)},
    }
    post.update(extra)
    return post


def _fetcher(posts, calls):
    def fetch(url, *, max_bytes, timeout=60, **_):
        calls.append(url)
        if "/posts/" in url:
            return json.dumps({"found": len(posts), "posts": posts if "page=1&" in url else []}).encode()
        if "/categories/" in url:
            return json.dumps({"categories": [
                {"ID": 1, "slug": "event", "parent": 0}, {"ID": 2, "slug": "meetup", "parent": 0},
                {"ID": 9, "slug": "hackathon", "parent": 2},
            ]}).encode()
        if url == IMG:
            return png_bytes()
        raise FetchError("HTTP 404")
    return fetch


def _run(app, posts, **kwargs):
    calls = []
    with app.app_context():
        importer = WordPressImporter(SITE, fetch=_fetcher(posts, calls), workers=1, **kwargs)
        return importer.run(), calls


def test_import_creates_content_once(app, client, admin):
    posts = [
        _post(1, "தமிழ் பதிவு &#8211; One", f'<p>முதல் பத்தி</p><figure><img src="{IMG}?w=300" alt="Photo" /></figure>'
                                              f'<p>See <a href="http://{SITE}/2020/01/05/the-event/">the event</a></p>',
              slug="%e0%ae%a4"),
        _post(2, "The Event", f'<figure><img src="{IMG}" alt="Photo" /></figure><p>Body of the event post.</p>',
              cats=("Event", "Meetup"), slug="the-event"),
        _post(3, "A Hackathon", f'<p>Text first.</p><p><img src="{MISSING}" alt="" /></p>',
              slug="a-hackathon", categories={"Hackathon": {"name": "Hackathon", "slug": "hackathon", "parent": 2, "ID": 9}}),
    ]
    report, calls = _run(app, posts)
    assert report.found == {"blog": 1, "event": 1, "meetup": 1}
    assert report.count("imported") == 3 and report.count("failed") == 0
    # One file serves both posts that use it; the missing one is reported, not fatal.
    assert report.images_downloaded == 1 and report.images_reused >= 1 and len(report.failed_images) == 1
    assert calls.count(IMG) == 1

    with app.app_context():
        blog = db.session.scalar(select(ContentItem).where(ContentItem.type == "blog"))
        event = db.session.scalar(select(ContentItem).where(ContentItem.type == "event"))
        meetup = db.session.scalar(select(ContentItem).where(ContentItem.type == "meetup"))
        assert blog.title == "தமிழ் பதிவு – One" and blog.slug == "one" and blog.status == "published"
        assert blog.author_name == "Original Author" and blog.tags == ["Linux"] and blog.categories == ["Blogposts"]
        assert blog.summary == "தமிழ் பதிவு – One excerpt"
        assert blog.published_at.astimezone(timezone.utc).isoformat() == "2020-01-05T04:30:00+00:00"
        assert blog.updated_at == blog.source_modified_at and blog.source_modified_at.year == 2021
        assert blog.source_url == f"https://{SITE}/2020/01/05/%e0%ae%a4/" and blog.import_status == "imported"
        assert "முதல் பத்தி" in blog.body_md and "![Photo](/media/blogs/" in blog.body_md
        # The link to another imported post now points at its new page.
        assert f"[the event](/events/{event.id}-the-event)" in blog.body_md
        # An image that opens the article becomes its cover rather than being shown twice.
        assert event.cover is not None and "/media/" not in event.body_md and event.body_md.strip() == "Body of the event post."
        assert event.event.event_status == "completed" and event.event.starts_at == event.published_at
        assert meetup.import_status == "needs_review" and MISSING in meetup.body_md and MISSING in meetup.import_notes
        assert db.session.scalar(select(func.count()).select_from(Media).where(Media.source_url == IMG)) == 1
        # Historical posts are never announced to subscribers.
        assert db.session.scalar(select(func.count()).select_from(EmailOutbox)) == 0
        assert all(i.announced_at is not None for i in (blog, event, meetup))
        blog_id, event_id, meetup_id = blog.id, event.id, meetup.id

    # Public pages, with the stored image visible to visitors.
    detail = client.get(f"/api/content/blog/{blog_id}").get_json()["data"]
    assert detail["author"] == "Original Author" and detail["tags"] == ["Linux"] and "<img" in detail["body_html"]
    # A post without a cover still gets a card image: the first image in its body.
    card = client.get("/api/content?type=blog").get_json()["data"][0]
    assert card["cover"] is None and card["card_image"]["url"] in detail["body_html"]
    cover = client.get(f"/api/content/event/{event_id}").get_json()["data"]["cover"]
    assert client.get(cover["url"]).status_code == 200

    # The admin editor receives the full Markdown and can change author, categories and tags.
    item = admin.get(f"/api/admin/content/meetup/{meetup_id}").get_json()["data"]
    assert item["source_url"].endswith("/a-hackathon/") and item["import_status"] == "needs_review"
    listed = admin.get("/api/admin/content/meetup?status=needs_review").get_json()["data"]
    assert [i["id"] for i in listed] == [meetup_id]
    payload = {
        "title": item["title"], "slug": item["slug"], "summary": item["summary"], "body_md": item["body_md"] + "\nEdited.",
        "status": "published", "event": item["event_form"], "author_name": " New  Author ",
        "categories": ["Meetup", "meetup", " Camps "], "tags": ["a", ""], "mark_reviewed": True,
    }
    saved = admin.put(f"/api/admin/content/meetup/{meetup_id}", json=payload)
    assert saved.status_code == 200, saved.get_json()
    data = saved.get_json()["data"]
    assert data["author"] == "New Author" and data["categories"] == ["Meetup", "Camps"] and data["tags"] == ["a"]
    assert data["import_status"] == "imported"

    # A second run changes nothing: no duplicates, no new downloads, admin edits kept.
    report2, calls2 = _run(app, posts, update_existing=True)
    assert report2.count("imported") == 0 and report2.count("skipped_imported") == 1 and report2.count("updated") == 2
    assert IMG not in calls2
    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(ContentItem)) == 3
        assert db.session.get(ContentItem, meetup_id).body_md.endswith("Edited.")
    assert "| **Total** | 3 |" in render_report(report2)


def test_import_skips_posts_already_on_the_site_and_survives_bad_source(app, admin):
    existing = make_content(admin, "blog", title="Mini  Conference – 2023")
    posts = [_post(5, "Mini Conference - 2023", "<p>Same post, written by hand earlier.</p>", cats=("Event",))]
    report, _ = _run(app, posts)
    assert report.count("skipped_existing") == 1 and report.results[0].content_id == existing["id"]
    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(ContentItem)) == 1

    def broken(url, **_):
        raise FetchError("HTTP 503")

    with app.app_context():
        report = WordPressImporter(SITE, fetch=broken).run()
    assert report.results == [] and report.fetch_errors and "could not be read" in render_report(report)


def test_image_only_post_keeps_its_image_in_the_body(app, seeded):
    _run(app, [_post(8, "Poster", f'<figure><img src="{IMG}" alt="Poster" /></figure><p>download</p>')])
    with app.app_context():
        item = db.session.scalar(select(ContentItem))
        assert item.cover is None and item.body_md.startswith("![Poster](/media/blogs/") and "download" in item.body_md


def test_dry_run_stores_nothing(app, seeded):
    report, _ = _run(app, [_post(7, "Dry", f'<p>Text</p><p><img src="{IMG}" /></p>')], dry_run=True)
    assert report.count("dry_run") == 1
    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(ContentItem)) == 0
        assert db.session.scalar(select(func.count()).select_from(Media)) == 0
