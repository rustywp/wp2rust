import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rustywp_scanner as rs

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample-site"


class ScannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = rs.scan_site(FIXTURE)
        cls.by_slug = {i["slug"]: i for i in cls.report["items"]}

    def test_inventory(self):
        self.assertEqual(self.report["summary"]["themes"], 1)
        self.assertEqual(self.report["summary"]["plugins"], 3)
        self.assertEqual(self.by_slug["sample-theme"]["version"], "1.2.0")
        self.assertEqual(self.by_slug["hello-shortcodes"]["name"], "Hello Shortcodes")

    def test_classifications(self):
        self.assertEqual(self.by_slug["woocommerce"]["classification"], "manual-unsupported")
        self.assertEqual(self.by_slug["contact-form-7"]["classification"], "native-equivalent")
        self.assertEqual(self.by_slug["hello-shortcodes"]["classification"], "auto-convertible")
        self.assertEqual(self.by_slug["sample-theme"]["classification"], "convertible-with-review")

    def test_static_analysis(self):
        woo = self.by_slug["woocommerce"]["analysis"]
        self.assertIn("wc_orders", woo["custom_tables"])
        self.assertTrue(woo["rest_routes"])
        self.assertEqual(woo["cron_schedules"], 1)
        self.assertEqual(woo["external_api_calls"], 1)
        hello = self.by_slug["hello-shortcodes"]["analysis"]
        self.assertEqual(hello["shortcodes"], ["hello"])
        self.assertEqual(hello["blocks"], ["hello/banner"])

    def test_content_counts(self):
        wxr = self.report["content"]["wxr"][0]
        self.assertEqual((wxr["posts"], wxr["pages"], wxr["media"]), (2, 1, 1))
        self.assertEqual(wxr["shortcodes_in_content"].get("hello"), 1)
        sql = self.report["content"]["sql"][0]
        self.assertIn("wp_wc_orders", sql["custom_tables"])

    def test_score_and_reports(self):
        # (70 theme + 90 hello + 100 cf7 + 0 woo) / 4 = 65
        self.assertEqual(self.report["summary"]["migration_score"], 65)
        md = rs.render_markdown(self.report)
        self.assertIn("Migration score: 65/100", md)
        self.assertIn("manual-unsupported", md)
        self.assertIn("<table>", rs.render_html(self.report))
        json.dumps(self.report)  # must be JSON-serialisable

    def test_cli_writes_files(self):
        with tempfile.TemporaryDirectory() as td:
            rc = rs.main([str(FIXTURE), "--out", td])
            self.assertEqual(rc, 0)
            for name in ("report.json", "report.md", "report.html"):
                self.assertTrue((Path(td) / name).exists(), name)


if __name__ == "__main__":
    unittest.main()


class RealWorldRegressionTests(unittest.TestCase):
    """Bugs found scanning a realistic site (Astra + Yoast/CF7/Akismet/
    UpdraftPlus/Wordfence/Redirection/Elementor, Dec 2026)."""

    def test_create_table_junk_filtered(self):
        # Placeholder/concatenated/comment mentions must not become tables.
        names = ["IF", "and", "command", "failed", "statement", "schema",
                 "redirection_items", "wc_orders"]
        self.assertEqual(
            rs.clean_custom_tables(names, require_underscore=True),
            ["redirection_items", "wc_orders"])

    def test_core_prefix_refs_not_custom_tables(self):
        self.assertEqual(
            rs.clean_custom_tables(["capabilities", "user-settings", "posts", "my_table"]),
            ["my_table"])

    def test_classic_theme_with_theme_json_is_not_block_theme(self):
        with tempfile.TemporaryDirectory() as td:
            theme = Path(td) / "wp-content" / "themes" / "classic"
            theme.mkdir(parents=True)
            (theme / "style.css").write_text("/*\nTheme Name: Classic\nVersion: 1.0\n*/\n")
            (theme / "theme.json").write_text("{}")
            (theme / "index.php").write_text("<?php // classic template\n")
            report = rs.scan_site(Path(td))
            item = report["items"][0]
            self.assertNotIn("block_theme", item)
            self.assertIn("Classic theme", item["reasons"][0])

    def test_vendor_code_excluded_and_dynamic_hooks_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            plug = Path(td) / "wp-content" / "plugins" / "demo"
            (plug / "vendor" / "lib").mkdir(parents=True)
            (plug / "demo.php").write_text(
                "<?php\n/*\nPlugin Name: Demo\nVersion: 1.0\n*/\n"
                "add_action('init', 'x');\nadd_action('load-' . $s, 'y');\n")
            (plug / "vendor" / "lib" / "big.php").write_text(
                "<?php\n" + "add_action('vendor_hook', 'z');\n" * 50)
            report = rs.scan_site(Path(td))
            a = report["items"][0]["analysis"]
            self.assertEqual(a["hooks"], ["init"])
            self.assertEqual(a["php_files"], 1)
