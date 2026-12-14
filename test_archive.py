"""Regression checks for the archive's guest, contact, and link boundaries."""
import json
from pathlib import Path
from shutil import rmtree
from tempfile import gettempdir
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
from uuid import uuid4

from archive_forum import (MANIFEST, SCHEMA, ThreadingHTTPServer, guest_attachment_permission,
                           guest_boards, output_files, serve)
from archive_markup import Markup, privacy_text
from archive_forum import page_links, topic_page_names, write_frontier_gm_thread
from archive_search import searchable_text
from archive_media import RecoveredImage, dropbox_image_key
from smf_dump import COLUMN


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.markup = Markup(
            {"game-iv.com"}, {"1"}, {"151": ["topic-151.html", "topic-151-2.html"]},
            {"25": ("151", "topic-151.html#msg25"), "48": ("151", "topic-151-2.html#msg48")},
            {"10": {"topic": "151", "path": "assets/10/file.jpg"}},
        )

    def test_guest_board_requires_group_profile_and_global_access(self):
        public = {"member_groups": "0,-1", "redirect": "", "id_profile": "1"}
        boards = {"1": public, "2": {**public, "member_groups": "2"},
                  "3": {**public, "id_profile": "2"}}
        settings = {"allow_guestAccess": "1"}
        self.assertEqual(guest_boards(boards, {"1"}, settings, 0), {"1"})
        self.assertEqual(guest_boards(boards, {"1"}, settings, 1), set())
        self.assertEqual(guest_boards(boards, {"1"}, {"allow_guestAccess": "0"}, 0), set())

    def test_attachment_access_uses_guest_profile_and_enabled_denials(self):
        grant = {"id_group": "-1", "permission": "view_attachments", "id_profile": "1", "add_deny": "1"}
        general_denial = {"id_group": "-1", "permission": "view_attachments", "add_deny": "0"}
        self.assertTrue(guest_attachment_permission([grant], "1", {}))
        self.assertFalse(guest_attachment_permission([grant], "2", {}))
        self.assertFalse(guest_attachment_permission(
            [grant, general_denial], "1", {"permission_enable_deny": "1"}))

    def test_legacy_links_resolve_only_exported_targets(self):
        self.assertEqual(self.markup.resolve("https://game-iv.com/index.php?topic=151.25"), "topic-151-2.html")
        self.assertEqual(self.markup.resolve("topic=151.msg48#msg48"), "topic-151-2.html#msg48")
        self.assertIsNone(self.markup.resolve("index.php?topic=152.msg25#msg25"))
        self.assertIsNone(self.markup.resolve("index.php?action=profile;u=1"))
        self.assertIsNone(self.markup.resolve("javascript:"))
        self.assertEqual(self.markup.resolve("https://other.test/index.php?topic=151"),
                         "https://other.test/index.php?topic=151")

    def test_legacy_attachment_requires_matching_topic(self):
        query = "index.php?action=dlattach;attach=10;topic="
        self.assertEqual(self.markup.resolve(query + "151"), "assets/10/file.jpg")
        self.assertIsNone(self.markup.resolve(query + "152"))

    def test_quote_uses_exported_provenance(self):
        valid = self.markup.render("[quote author=A link=topic=151.msg25#msg25 date=2][b]Hi[/b][/quote]")
        self.assertIn('<blockquote>', valid)
        self.assertIn('<strong>Hi</strong>', valid)
        self.assertIn('href="topic-151.html#msg25"', valid)
        for target in ("topic=152.msg25#msg25", "board=1"):
            with self.subTest(target=target):
                hidden = self.markup.render(
                    f"[quote author=Name link={target} date=2][quote]hidden[/quote]private[/quote] visible")
                self.assertIn("Quoted post unavailable", hidden)
                self.assertIn("visible", hidden)
                for word in ("Name", "hidden", "private"):
                    self.assertNotIn(word, hidden)

    def test_smileys_use_original_codes_and_post_setting(self):
        self.markup = Markup(set(), set(), {}, {}, {}, smileys={
            ":)": ("theme/smileys/smile.png", "Smiley"),
            "::)": ("theme/smileys/rolleyes.png", "Roll Eyes"),
            ">:(": ("theme/smileys/mad.png", "Angry"),
        })
        html = self.markup.render("Hi :) ::) &gt;:( [b]:)[/b] [quote]Hi :)[/quote]")
        self.assertEqual(html.count('class="smiley"'), 5)
        self.assertIn('src="theme/smileys/rolleyes.png" alt="::)" title="Roll Eyes"', html)
        for sample in ("[code]:)[/code]", "[nobbc]:)[/nobbc]", "[url=https://example.test]:)[/url]",
                       "https://example.test/face/:)", "one:)word"):
            self.assertNotIn('class="smiley"', self.markup.render(sample))
        self.assertEqual(self.markup.render("Hi :)", smileys_enabled=False), "Hi :)")

    def test_theme_assets_are_included_in_the_output_allowlist(self):
        manifest = {"boards": {}, "topics": {}, "assets": {}}
        self.assertNotIn("theme/mylogo.png", output_files(manifest))
        self.assertIn("theme/mylogo.png", output_files({**manifest, "theme_assets": ["theme/mylogo.png"]}))

    def test_running_server_loads_rebuilt_manifest(self):
        root = Path(gettempdir()) / ("game-iv-test-" + uuid4().hex)
        root.mkdir()
        host = ThreadingHTTPServer(("127.0.0.1", 0), None)
        self.addCleanup(rmtree, root)
        self.addCleanup(host.server_close)
        manifest = {"schema": SCHEMA, "boards": {}, "topics": {}, "posts": {},
                    "assets": {}, "page_size": 25}
        (root / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
        (root / "index.html").write_text("archive", encoding="utf-8")

        def use_test_server(address, handler):
            host.RequestHandlerClass = handler
            return host

        base = f"http://127.0.0.1:{host.server_port}/"
        worker = Thread(target=serve, args=(root, 0), daemon=True)
        with patch("archive_forum.ThreadingHTTPServer", side_effect=use_test_server):
            worker.start()
            try:
                with urlopen(base, timeout=5) as response:
                    self.assertEqual(response.read(), b"archive")
                (root / "theme").mkdir()
                (root / "theme/mylogo.png").write_bytes(b"logo")
                with self.assertRaises(HTTPError) as missing:
                    urlopen(base + "theme/mylogo.png", timeout=5)
                self.assertEqual(missing.exception.code, 404)
                missing.exception.close()
                new_manifest = root / "new-manifest.json"
                new_manifest.write_text(json.dumps({**manifest, "theme_assets": ["theme/mylogo.png"]}),
                                        encoding="utf-8")
                new_manifest.replace(root / MANIFEST)
                with urlopen(base + "theme/mylogo.png", timeout=5) as response:
                    self.assertEqual(response.read(), b"logo")
                for path in (MANIFEST, "index.php?board=21"):
                    with self.assertRaises(HTTPError) as excluded:
                        urlopen(base + path, timeout=5)
                    self.assertEqual(excluded.exception.code, 404)
                    excluded.exception.close()
            finally:
                host.shutdown()
                worker.join(timeout=5)

    def test_member_column_names_can_contain_digits(self):
        self.assertEqual(COLUMN.findall(b"`id_member`, `member_ip2`, `avatar`"),
                         [b"id_member", b"member_ip2", b"avatar"])

    def test_pagination_has_two_expandable_gaps_and_a_bounded_jump(self):
        html = page_links(topic_page_names("151", 500, 25), 8, "151")
        self.assertIn('data-first="2" data-last="6"', html)
        self.assertIn('data-first="12" data-last="19"', html)
        self.assertIn('data-topic="151"', html)
        self.assertIn('min="1" max="20"', html)
        self.assertIn('Go To', html)

    def test_recovered_images_preserve_embedding_and_plain_links(self):
        url = "http://dl.dropbox.com/u/42/Map%20Name.png"
        image = RecoveredImage("map.webp", "Map Name", 800, 600)
        self.markup.recover_image = {"/u/42/map name.png": image}.get
        embedded = self.markup.render(f"[img]{url}[/img]")
        self.assertIn('<img src="recovered-media/map.webp" alt="Map Name" width="800" height="600"', embedded)
        self.assertEqual(self.markup.render(f"[url={url}]Map[/url]"),
                         '<a href="recovered-media/map.webp">Map</a>')
        hidden = self.markup.render(f"[quote author=A link=topic=152.msg25][img]{url}[/img][/quote]")
        self.assertNotIn("map.webp", hidden)
        self.assertNotIn("<img", self.markup.render("[img]https://example.test/photo.png[/img]"))

    def test_dropbox_image_keys_normalize_only_public_file_urls(self):
        self.assertEqual(dropbox_image_key("https://dl.dropboxusercontent.com/u/42/Map%20Name.png"),
                         "/u/42/map name.png")
        self.assertIsNone(dropbox_image_key("https://example.test/u/42/Map%20Name.png"))
        self.assertIsNone(dropbox_image_key("https://dl.dropbox.com/s/secret/Map.png"))

    def test_frontier_gm_thread_has_attribution_search_and_downloads(self):
        root = Path(gettempdir()) / ("game-iv-test-" + uuid4().hex)
        root.mkdir()
        self.addCleanup(rmtree, root)
        with patch("archive_forum.SearchIndex") as index:
            filenames = write_frontier_gm_thread(root, "", index, {"703": ["topic-703.html"]})
        html = (root / filenames[0]).read_text(encoding="utf-8")
        self.assertIn("Frontier the Void 2.0 GM Talk", html)
        self.assertIn("<strong>killerrin</strong>", html)
        self.assertIn("Archive addition", html)
        self.assertIn("topic-703.html", html)
        self.assertIn('href="https://github.com/killerrin/Frontier-The-Void-GMTools"', html)
        self.assertIn('href="https://github.com/killerrin/Fotiv-Automator"', html)
        self.assertEqual(len(filenames), 4)
        self.assertTrue(all((root / name).is_file() for name in filenames))
        self.assertEqual(index.add.call_args.args[:3],
                         (filenames[0] + "#gm-materials", "Frontier the Void 2.0 GM Talk", "killerrin"))

    def test_reviewed_correspondence_posts_keep_author_date_and_search_anchor(self):
        root = Path(gettempdir()) / ("game-iv-test-" + uuid4().hex)
        root.mkdir()
        self.addCleanup(rmtree, root)
        excerpt = {"author": "Grif101", "time": 1453075200,
                   "title": "FTL rules", "body": "First draft\n\nUse <three> actions."}
        with patch("archive_forum.SearchIndex") as index:
            files = write_frontier_gm_thread(root, "", index, {}, [excerpt])
        html = (root / files[0]).read_text("utf-8")
        self.assertIn('id="gm-correspondence-1"', html)
        self.assertIn("<strong>Grif101</strong>", html)
        self.assertIn("2016-01-18", html)
        self.assertIn("<p>First draft</p><p>Use &lt;three&gt; actions.</p>", html)
        self.assertEqual(index.add.call_args.args[0], files[0] + "#gm-correspondence-1")

    def test_search_uses_visible_authored_text(self):
        html = ('my <strong>public</strong> post<br>line two <a href="secret">link</a>'
                '<blockquote>quoted post <blockquote>nested</blockquote></blockquote> tail')
        self.assertEqual(searchable_text(html), "my public post line two link tail")

    def test_contact_literals_and_session_labels(self):
        scrubbed = privacy_text("me&#64;example.com 192.0.2.4. 2001:db8::1")
        for value in ("me@example.com", "192.0.2.4", "2001:db8::1"):
            self.assertNotIn(value, scrubbed)
        self.assertNotIn("sesc", self.markup.render("[url]index.php?topic=151;sesc=internal[/url]"))
        self.assertIn("&lt;script&gt;", self.markup.render("&lt;script&gt;"))
        self.assertEqual(self.markup.render("[attach=1]", ["asset.jpg"]),
                         '<img src="asset.jpg" loading="lazy" alt="Attached image">')


if __name__ == "__main__":
    unittest.main()
