import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wp2rust import content as C
from wp2rust import plugins as P
from wp2rust import theme as T
from wp2rust.cli import convert

FIXTURE = Path.home() / "workspace/rustywp/test-sites/realistic-company"

WXR = """<?xml version="1.0"?><rss version="2.0"
 xmlns:content="http://purl.org/rss/1.0/modules/content/"
 xmlns:excerpt="http://wordpress.org/export/1.2/excerpt/"
 xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:wp="http://wordpress.org/export/1.2/"><channel>
<title>Test Site</title><link>https://old.example</link><description>Tag</description>
<wp:base_site_url>https://old.example</wp:base_site_url>
<wp:author><wp:author_id>1</wp:author_id><wp:author_login>boss</wp:author_login>
<wp:author_email>boss@old.example</wp:author_email></wp:author>
<wp:category><wp:term_id>2</wp:term_id><wp:category_nicename>news</wp:category_nicename>
<wp:cat_name><![CDATA[News]]></wp:cat_name></wp:category>
<wp:term><wp:term_id>3</wp:term_id><wp:term_taxonomy>nav_menu</wp:term_taxonomy>
<wp:term_slug>main</wp:term_slug><wp:term_name><![CDATA[Main]]></wp:term_name></wp:term>
<item><title>Hello</title><link>https://old.example/hello/</link>
<dc:creator><![CDATA[boss]]></dc:creator>
<content:encoded><![CDATA[<p>Hi</p><img src="https://old.example/wp-content/uploads/2026/01/pic.png">]]></content:encoded>
<wp:post_id>10</wp:post_id><wp:post_date>2026-01-01 10:00:00</wp:post_date>
<wp:post_name>hello</wp:post_name><wp:status>publish</wp:status><wp:post_type>post</wp:post_type>
<category domain="category" nicename="news"><![CDATA[News]]></category>
<wp:postmeta><wp:meta_key>_yoast_wpseo_title</wp:meta_key>
<wp:meta_value><![CDATA[Hello %%sep%% Test Site]]></wp:meta_value></wp:postmeta>
<wp:comment><wp:comment_author>Ann</wp:comment_author>
<wp:comment_author_email>ann@x.fi</wp:comment_author_email>
<wp:comment_content>Nice</wp:comment_content><wp:comment_approved>1</wp:comment_approved>
<wp:comment_date>2026-01-02 10:00:00</wp:comment_date></wp:comment></item>
<item><title>Contact</title><dc:creator><![CDATA[boss]]></dc:creator>
<content:encoded><![CDATA[[contact-form-7 id="7" title="Quote"]]]></content:encoded>
<wp:post_id>11</wp:post_id><wp:post_name>contact</wp:post_name>
<wp:status>publish</wp:status><wp:post_type>page</wp:post_type></item>
<item><title>Quote</title><wp:post_id>7</wp:post_id><wp:post_name>quote</wp:post_name>
<wp:status>publish</wp:status><wp:post_type>wpcf7_contact_form</wp:post_type>
<wp:postmeta><wp:meta_key>_form</wp:meta_key>
<wp:meta_value><![CDATA[<label>Your name [text* your-name]</label>
<label>Email [email* your-email]</label>
<label>Service [select service "Cleaning" "Moving"]</label>
[textarea message][submit "Send"]]]></wp:meta_value></wp:postmeta></item>
<item><title>Hello</title><wp:post_id>20</wp:post_id><wp:post_name>menu-hello</wp:post_name>
<wp:status>publish</wp:status><wp:post_type>nav_menu_item</wp:post_type>
<wp:menu_order>1</wp:menu_order>
<category domain="nav_menu" nicename="main"><![CDATA[Main]]></category>
<wp:postmeta><wp:meta_key>_menu_item_object_id</wp:meta_key>
<wp:meta_value>10</wp:meta_value></wp:postmeta></item>
</channel></rss>"""


def make_site(root: Path) -> Path:
    (root / "wp-content/themes/mytheme").mkdir(parents=True)
    (root / "wp-content/plugins/myplugin").mkdir(parents=True)
    (root / "wp-content/uploads/2026/01").mkdir(parents=True)
    (root / "export.xml").write_text(WXR)
    (root / "wp-content/uploads/2026/01/pic.png").write_bytes(b"\x89PNG fake")
    theme = root / "wp-content/themes/mytheme"
    (theme / "style.css").write_text(
        "/*\nTheme Name: My Theme\nVersion: 1.2\nAuthor: Me\nDescription: Test\n*/\nbody{color:red}")
    (theme / "header.php").write_text(
        "<header><h1><?php bloginfo('name'); ?></h1><?php wp_nav_menu(); ?></header>")
    (theme / "index.php").write_text(
        "<?php get_header(); ?><?php while (have_posts()) : the_post(); ?>"
        "<article><h2><?php the_title(); ?></h2><?php the_excerpt(); ?></article>"
        "<?php endwhile; ?><?php get_footer(); ?>")
    (theme / "single.php").write_text(
        "<?php get_header(); ?><h1><?php the_title(); ?></h1>"
        "<div><?php the_content(); ?></div><?php some_custom_function(); ?>"
        "<?php get_footer(); ?>")
    (theme / "footer.php").write_text("<footer>Bye</footer>")
    plugin = root / "wp-content/plugins/myplugin"
    (plugin / "myplugin.php").write_text(
        "<?php\n/*\nPlugin Name: My Plugin\nVersion: 0.5\n*/\n"
        "add_action('publish_post', 'x');\nadd_shortcode('mything', 'y');\n")
    return root


class ConverterTests(unittest.TestCase):
    def test_php_unserialize(self):
        self.assertEqual(C.php_unserialize('a:2:{i:0;s:3:"foo";i:1;i:42;}'), ["foo", 42])
        self.assertEqual(C.php_unserialize('a:1:{s:5:"admin";b:1;}'), {"admin": True})
        self.assertIsNone(C.php_unserialize('O:8:"stdClass":0:{}'))

    def test_sql_parse(self):
        sql = ("INSERT INTO `wp_options` VALUES (1,'blogname','It\\'s Mine'),"
               "(2,'active_plugins','a:1:{i:0;s:9:\"akismet/a\";}');\n"
               "INSERT INTO wp_posts (ID,post_title,post_name,post_status,post_type,"
               "post_content,post_author,post_date) VALUES "
               "(5,'Hi, there','hi','publish','post','<p>x</p>',1,'2026-01-01 00:00:00');")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "db.sql"
            p.write_text(sql)
            site = C.parse_sql_site(p)
        self.assertEqual(site.title, "It's Mine")
        self.assertEqual(site.active_plugins, ["akismet"])
        self.assertEqual(site.posts[0]["title"], "Hi, there")

    def test_cf7(self):
        form = P.convert_cf7_form(
            '<label>Name [text* your-name]</label>[email* your-email]'
            '[select service "A" "B"][checkbox agree "Yes"][submit]',
            "Quote form")
        kinds = {f["name"]: f for f in form["fields"]}
        self.assertTrue(kinds["your_name"]["required"])
        self.assertEqual(kinds["your_email"]["type"], "email")
        self.assertEqual(kinds["service"]["options"], ["A", "B"])

    def test_end_to_end_synthetic(self):
        with tempfile.TemporaryDirectory() as td:
            src = make_site(Path(td) / "site")
            out = Path(td) / "out"
            report = convert(src, out)
            backup = json.loads((out / "backup.json").read_text())
            self.assertGreaterEqual(report["score"], 40)
            hello = next(p for p in backup["posts"] if p["slug"] == "hello")
            self.assertEqual(hello["seo_title"], "Hello - Test Site")
            self.assertIn("/uploads/pic.png", hello["content"])
            contact = next(p for p in backup["posts"] if p["slug"] == "contact")
            self.assertIn("[form ", contact["content"])
            self.assertEqual(len(backup["forms"]), 1)
            self.assertEqual(backup["menus"][0]["name"], "Main")
            self.assertEqual(backup["menu_items"][0]["url"], "/hello")
            self.assertEqual(len(backup["comments"]), 1)
            self.assertTrue((out / "site-backup.zip").is_file())
            self.assertTrue((out / "report.md").is_file())
            theme_out = out / "themes/mytheme"
            self.assertTrue((theme_out / "theme.toml").is_file())
            single = (theme_out / "templates/single.html").read_text()
            self.assertIn("post.title", single)
            self.assertNotIn("<?php", single)
            scaffold = out / "plugin-scaffolds/myplugin"
            self.assertTrue((scaffold / "plugin.toml").is_file())
            self.assertTrue((scaffold / "src/lib.rs").is_file())

    def test_zip_input_and_traversal_guard(self):
        with tempfile.TemporaryDirectory() as td:
            src = make_site(Path(td) / "site")
            zpath = Path(td) / "backup.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                for f in src.rglob("*"):
                    if f.is_file():
                        zf.write(f, f.relative_to(src))
            report = convert(zpath, Path(td) / "out")
            self.assertGreater(report["score"], 0)
            evil = Path(td) / "evil.zip"
            with zipfile.ZipFile(evil, "w") as zf:
                zf.writestr("../escape.txt", "x")
            with self.assertRaises(ValueError):
                convert(evil, Path(td) / "out2")

    def test_block_theme(self):
        with tempfile.TemporaryDirectory() as td:
            theme = Path(td) / "blocky"
            (theme / "templates").mkdir(parents=True)
            (theme / "style.css").write_text("/*\nTheme Name: Blocky\n*/\n")
            (theme / "templates/index.html").write_text(
                "<!-- wp:site-title /--><!-- wp:query --><!-- wp:post-template -->"
                "<!-- wp:post-title /--><!-- /wp:post-template --><!-- /wp:query -->")
            (theme / "templates/single.html").write_text(
                "<!-- wp:post-title /--><!-- wp:post-content /-->")
            item = T.convert_theme(theme, Path(td) / "out")
            self.assertEqual(item["type"], "block")
            single = (Path(td) / "out/blocky/templates/single.html").read_text()
            self.assertIn("post.content", single)

    @unittest.skipUnless(FIXTURE.is_dir(), "realistic fixture missing")
    def test_realistic_fixture(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            report = convert(FIXTURE, out)
            backup = json.loads((out / "backup.json").read_text())
            slugs = {p["slug"] for p in backup["posts"]}
            self.assertIn("about", slugs)
            self.assertIn("winter-cleaning-checklist", slugs)
            self.assertTrue(backup["menus"])
            self.assertTrue(backup["forms"])
            kinds = {i["kind"] for i in report["items"]}
            self.assertTrue({"content", "theme", "plugin"} <= kinds)
            plugin_slugs = {i["slug"] for i in report["items"] if i["kind"] == "plugin"}
            self.assertIn("elementor", plugin_slugs)
            self.assertTrue((out / "themes/astra/theme.toml").is_file())


if __name__ == "__main__":
    unittest.main()
