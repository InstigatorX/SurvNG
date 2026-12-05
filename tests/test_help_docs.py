from __future__ import annotations

import html
import re
import unittest

from fastapi import HTTPException
from fastapi.testclient import TestClient

from survng.app.help_docs import (
    GUIDE_PAGES,
    REFERENCE_DIR,
    _markdown_to_html,
    _rewrite_href,
    _safe_slug,
)
from survng.app.main import app


class HelpDocsTest(unittest.TestCase):
    def test_guide_home_and_pages_are_served(self) -> None:
        client = TestClient(app)
        home = client.get("/help")
        self.assertEqual(home.status_code, 200)
        self.assertIn("text/html", home.headers["content-type"])
        self.assertIn("Welcome to SurvNG", home.text)
        self.assertIn("Documentation", home.text)

        for slug, label in GUIDE_PAGES:
            if slug == "index":
                continue
            with self.subTest(slug=slug):
                response = client.get(f"/help/{slug}")
                self.assertEqual(response.status_code, 200)
                self.assertIn(html.escape(label), response.text)
                self.assertIn('class="help-article"', response.text)

    def test_reference_docs_are_served(self) -> None:
        client = TestClient(app)
        response = client.get("/help/reference/adaptive-motion")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Motion triggers and validation", response.text)
        self.assertIn("Additional detail for this topic", response.text)

    def test_help_stylesheet_is_served(self) -> None:
        client = TestClient(app)
        response = client.get("/help/assets/help.css")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/css", response.headers["content-type"])
        self.assertIn(".help-shell", response.text)
        home = client.get("/help")
        self.assertIn("/help/assets/help.css", home.text)
        self.assertIn("help-figure", home.text)
        self.assertIn("/help/assets/images/live-command-center.png", home.text)

    def test_guide_images_are_served(self) -> None:
        client = TestClient(app)
        response = client.get("/help/assets/images/live-command-center.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertGreater(len(response.content), 1000)

    def test_unknown_pages_return_404(self) -> None:
        client = TestClient(app)
        self.assertEqual(client.get("/help/not-a-real-page").status_code, 404)
        self.assertEqual(client.get("/help/reference/missing-doc").status_code, 404)
        with self.assertRaises(HTTPException) as raised:
            _safe_slug("../config")
        self.assertEqual(raised.exception.status_code, 404)

    def test_markdown_links_rewrite_to_help_routes(self) -> None:
        self.assertEqual(_rewrite_href("concepts.md", "/survng"), "/survng/help/concepts")
        self.assertEqual(_rewrite_href("index.md", "/survng"), "/survng/help")
        self.assertEqual(
            _rewrite_href("../adaptive-motion.md", "/survng"),
            "/survng/help/reference/adaptive-motion",
        )
        self.assertEqual(
            _rewrite_href("storage-retention.md", ""),
            "/help/reference/storage-retention",
        )
        self.assertEqual(
            _rewrite_href("images/live-command-center.png", "/survng"),
            "/survng/help/assets/images/live-command-center.png",
        )
        self.assertEqual(_rewrite_href("/incidents", "/survng"), "/survng/incidents")
        self.assertEqual(
            _rewrite_href("access.md#sign-out-and-cached-pictures", "/survng"),
            "/survng/help/access#sign-out-and-cached-pictures",
        )
        self.assertEqual(
            _rewrite_href("../storage.md#quotas", ""),
            "/help/reference/storage#quotas",
        )
        self.assertEqual(_rewrite_href("index.md#start", ""), "/help#start")
        self.assertTrue(_rewrite_href("https://example.com/x", "/survng").startswith("https://"))

    def test_reference_links_resolve_within_the_addendum(self) -> None:
        # "storage" is both a guide page and an addendum page: from the
        # addendum, a same-folder link means the addendum page.
        self.assertEqual(
            _rewrite_href("storage.md", "/survng", reference=True),
            "/survng/help/reference/storage",
        )
        self.assertEqual(
            _rewrite_href("storage-retention.md#limits", "", reference=True),
            "/help/reference/storage-retention#limits",
        )
        self.assertEqual(
            _rewrite_href("guide/live.md", "/survng", reference=True),
            "/survng/help/live",
        )
        self.assertEqual(_rewrite_href("guide/index.md", "", reference=True), "/help")
        html_body = _markdown_to_html("See [storage](storage.md).", "", reference=True)
        self.assertIn('href="/help/reference/storage"', html_body)

    def test_every_help_link_and_anchor_resolves(self) -> None:
        client = TestClient(app)
        # Links carry the app's base path (for example /survng/help/live).
        link = re.compile(r'href="((?:/[A-Za-z0-9_-]+)?/help(?:/[^"#]*)?)(?:#([^"]*))?"')
        pages = ["/help" if slug == "index" else f"/help/{slug}" for slug, _label in GUIDE_PAGES]
        pages += [f"/help/reference/{path.stem}" for path in sorted(REFERENCE_DIR.glob("*.md"))]
        rendered: dict[str, str] = {}

        def fetch(target: str) -> str | None:
            if target not in rendered:
                response = client.get(target)
                rendered[target] = response.text if response.status_code == 200 else ""
            return rendered[target] or None

        for page in pages:
            body = fetch(page)
            self.assertIsNotNone(body, page)
            found = sorted(set(link.findall(body or "")))
            self.assertTrue(found, f"no help links found on {page}")
            for target, anchor in found:
                if "/help/assets/" in target:
                    continue
                with self.subTest(page=page, target=target, anchor=anchor):
                    target_body = fetch(target)
                    self.assertIsNotNone(target_body)
                    if anchor:
                        self.assertIn(f'id="{anchor}"', target_body or "")

    def test_markdown_renderer_handles_basics(self) -> None:
        html_body = _markdown_to_html(
            "# Title\n\nSee [Live](live.md) and `code`.\n\n"
            "![Live grid](images/live-command-center.png)\n\n"
            "- one\n- two\n\n"
            "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n```bash\necho hi\n```\n",
            "/survng",
        )
        self.assertIn('<h1 id="title">Title</h1>', html_body)
        self.assertIn('href="/survng/help/live"', html_body)
        self.assertIn('src="/survng/help/assets/images/live-command-center.png"', html_body)
        self.assertIn("<code>code</code>", html_body)
        self.assertIn("<ul>", html_body)
        self.assertIn("<table>", html_body)
        self.assertIn("echo hi", html_body)


if __name__ == "__main__":
    unittest.main()
