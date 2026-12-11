#!/usr/bin/env python3
"""RustyWP scanner prototype (WP2Rust compatibility scanner).

Static analysis only: never executes PHP from the scanned site.
Prototype implemented in Python because no Rust toolchain was available;
the CLI and report schema are the contract for the future Rust binary.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "0.1.0"
CLASS_SCORES = {
    "native-equivalent": 100,
    "auto-convertible": 90,
    "convertible-with-review": 70,
    "partial": 40,
    "manual-unsupported": 0,
}

# slug substring -> (classification, reason)
KNOWLEDGE = [
    ("woocommerce", "manual-unsupported", "WooCommerce parity is post-MVP (spec §3); store data/orders need a dedicated migration."),
    ("elementor", "manual-unsupported", "Elementor/Divi page-builder parity is post-MVP (spec §3)."),
    ("divi", "manual-unsupported", "Elementor/Divi page-builder parity is post-MVP (spec §3)."),
    ("wordpress-seo", "native-equivalent", "Yoast SEO: RustyWP built-ins cover SEO meta, OpenGraph, sitemap, robots (spec §8)."),
    ("yoast", "native-equivalent", "Yoast SEO: RustyWP built-ins cover SEO meta, OpenGraph, sitemap, robots (spec §8)."),
    ("rank-math", "native-equivalent", "Rank Math: covered by RustyWP SEO/sitemap/redirect built-ins (spec §8)."),
    ("contact-form-7", "native-equivalent", "Contact Form 7: covered by RustyWP contact-form built-in with spam honeypot (spec §8)."),
    ("wpforms", "native-equivalent", "WPForms (simple forms): covered by RustyWP contact-form built-in; complex forms need review."),
    ("akismet", "native-equivalent", "Akismet: covered by RustyWP spam-protection built-in."),
    ("updraftplus", "native-equivalent", "UpdraftPlus: covered by RustyWP backups/export built-in (spec §8)."),
    ("redirection", "native-equivalent", "Redirection: covered by RustyWP redirects manager built-in (spec §8)."),
    ("wp-super-cache", "native-equivalent", "Page-cache plugin: not needed; RustyWP ships cache headers/page cache (spec §8)."),
    ("w3-total-cache", "native-equivalent", "Cache plugin: not needed; RustyWP ships cache headers/page cache (spec §8)."),
    ("wordfence", "partial", "Wordfence: login rate-limiting is built in, but WAF/malware-scan parity is partial."),
    ("jetpack", "partial", "Jetpack: some modules have native equivalents; stats/remote services are partial."),
    ("learnpress", "manual-unsupported", "LMS parity is post-MVP (spec §3)."),
    ("learndash", "manual-unsupported", "LMS parity is post-MVP (spec §3)."),
    ("memberpress", "manual-unsupported", "Membership parity is post-MVP (spec §3)."),
]

PATTERNS = {
    "hooks": re.compile(r"\badd_(?:action|filter)\s*\(\s*['\"]([^'\"]+)['\"]"),
    "shortcodes": re.compile(r"\badd_shortcode\s*\(\s*['\"]([^'\"]+)['\"]"),
    "blocks": re.compile(r"\bregister_block_type\s*\(\s*['\"]([^'\"]+)['\"]"),
    "rest_routes": re.compile(r"\bregister_rest_route\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]"),
    "cron": re.compile(r"\bwp_schedule_(?:event|single_event)\s*\("),
    "external_api": re.compile(r"\bwp_remote_(get|post|head|request)\s*\("),
    "post_types": re.compile(r"\bregister_post_type\s*\(\s*['\"]([^'\"]+)['\"]"),
    "taxonomies": re.compile(r"\bregister_taxonomy\s*\(\s*['\"]([^'\"]+)['\"]"),
    "admin_pages": re.compile(r"\badd_(?:menu|submenu|options)_page\s*\("),
    "create_tables": re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\{\$wpdb->prefix\})?[`\"']?([\w-]+)", re.I),
    "prefix_tables": re.compile(r"\$wpdb->prefix\s*\.\s*['\"]([\w-]+)['\"]|\{\$wpdb->prefix\}([\w-]+)"),
    "eval": re.compile(r"\beval\s*\("),
    "shell": re.compile(r"\b(?:shell_exec|passthru|proc_open|popen)\s*\("),
    "file_write": re.compile(r"\bfile_put_contents\s*\("),
    "ajax": re.compile(r"\badd_action\s*\(\s*['\"]wp_ajax_"),
}

HEADER_RE = lambda field: re.compile(rf"^\s*\*?\s*{re.escape(field)}:\s*(.+?)\s*$", re.M | re.I)

# Third-party / non-shipped code should not inflate size or hook counts.
EXCLUDE_DIRS = {"vendor", "vendor_prefixed", "node_modules", "tests", "test", ".git"}
# Words the CREATE TABLE regex can grab from comments, placeholders (%1$s) or
# concatenated variable table names; never real table names.
TABLE_STOPWORDS = {"if", "not", "exists", "and", "for", "command", "failed",
                   "statement", "schema", "table", "the", "a", "an"}
# Core tables / usermeta keys referenced via $wpdb->prefix; not custom tables.
CORE_TABLE_SUFFIXES = {"posts", "postmeta", "options", "users", "usermeta",
                       "comments", "commentmeta", "terms", "term_taxonomy",
                       "term_relationships", "termmeta", "links",
                       "capabilities", "user_level", "user-settings"}


def clean_custom_tables(names, require_underscore=False):
    out = set()
    for n in names:
        low = n.lower()
        if low in TABLE_STOPWORDS or low in CORE_TABLE_SUFFIXES:
            continue
        if require_underscore and "_" not in n and "-" not in n:
            continue
        out.add(n)
    return sorted(out)


def parse_headers(text: str, fields: list[str]) -> dict:
    head = text[:8192]
    out = {}
    for f in fields:
        m = HEADER_RE(f).search(head)
        if m:
            out[f.lower().replace(" ", "_")] = m.group(1).strip()
    return out


def read_text(path: Path, limit: int = 2_000_000) -> str:
    try:
        return path.read_bytes()[:limit].decode("utf-8", "ignore")
    except OSError:
        return ""


def analyse_php_files(files: list[Path]) -> dict:
    found = {k: [] for k in PATTERNS}
    counts = Counter()
    php_lines = 0
    for f in files:
        text = read_text(f)
        php_lines += text.count("\n") + 1
        for key, pat in PATTERNS.items():
            for m in pat.finditer(text):
                counts[key] += 1
                if key == "rest_routes":
                    val = f"{m.group(1)}{m.group(2)}"
                elif key == "prefix_tables":
                    val = m.group(1) or m.group(2)
                elif m.groups():
                    val = m.group(1)
                else:
                    val = key
                if val and val not in found[key]:
                    found[key].append(val)
    # Drop truncated dynamic names from string concatenation, e.g.
    # add_action('load-' . $x) or register_block_type('yoast-seo/' . $name).
    hooks = sorted(h for h in found["hooks"] if not h.endswith(("_", "-", "/")))
    blocks = sorted(b for b in found["blocks"] if not b.endswith("/"))
    return {
        "php_files": len(files),
        "php_lines": php_lines,
        "hooks": hooks,
        "hook_count": counts["hooks"],
        "shortcodes": sorted(found["shortcodes"]),
        "blocks": blocks,
        "rest_routes": sorted(found["rest_routes"]),
        "cron_schedules": counts["cron"],
        "external_api_calls": counts["external_api"],
        "custom_post_types": sorted(found["post_types"]),
        "taxonomies": sorted(found["taxonomies"]),
        "admin_pages": counts["admin_pages"],
        "ajax_handlers": counts["ajax"],
        "custom_tables": sorted(set(clean_custom_tables(found["create_tables"], require_underscore=True)) | set(clean_custom_tables(found["prefix_tables"]))),
        "risky": {
            "eval": counts["eval"],
            "shell": counts["shell"],
            "file_write": counts["file_write"],
        },
    }


def classify(slug: str, name: str, kind: str, a: dict, extra: dict) -> tuple[str, list[str]]:
    hay = f"{slug} {name}".lower()
    for needle, cls, reason in KNOWLEDGE:
        if needle in hay:
            return cls, [reason]
    reasons = []
    if a["risky"]["eval"] or a["risky"]["shell"]:
        return "manual-unsupported", ["Uses eval/shell execution; blocked by the RustyWP security gate (spec §7)."]
    complexity = 0
    if a["custom_tables"]:
        complexity += 2
        reasons.append(f"Custom tables: {', '.join(a['custom_tables'][:5])} (needs declared plugin tables via guarded data API).")
    if a["rest_routes"]:
        complexity += 1
        reasons.append(f"{len(a['rest_routes'])} REST route(s) to port to the SDK rest API.")
    if a["cron_schedules"]:
        complexity += 1
        reasons.append("Schedules cron jobs (SDK cron::schedule).")
    if a["external_api_calls"]:
        complexity += 1
        reasons.append(f"{a['external_api_calls']} external HTTP call(s); outbound hosts must be allow-listed in the manifest.")
    if a["custom_post_types"] or a["taxonomies"]:
        complexity += 1
        reasons.append("Registers custom post types/taxonomies (SDK supports these).")
    if a["admin_pages"]:
        complexity += 1
        reasons.append("Has admin screens/settings to port.")
    if a["php_lines"] > 20000:
        complexity += 2
        reasons.append(f"Large codebase ({a['php_lines']} PHP lines).")
    elif a["php_lines"] > 5000:
        complexity += 1
        reasons.append(f"Medium codebase ({a['php_lines']} PHP lines).")
    if kind == "theme":
        if extra.get("block_theme"):
            reasons.insert(0, "Block theme: theme.json/templates convert deterministically (spec §3).")
            return ("auto-convertible" if complexity <= 1 else "convertible-with-review"), reasons
        reasons.insert(0, "Classic theme: CSS/JS kept, PHP templates converted to Tera + view components.")
        return ("convertible-with-review" if complexity <= 3 else "partial"), reasons
    if complexity == 0:
        reasons.insert(0, "Only hooks/shortcodes/blocks patterns the deterministic transpiler covers.")
        return "auto-convertible", reasons
    if complexity <= 2:
        return "convertible-with-review", reasons
    if complexity <= 4:
        reasons.append("Several subsystems to port; expect partial parity until reviewed.")
        return "partial", reasons
    reasons.append("Many interlocking subsystems; manual porting likely.")
    return "manual-unsupported", reasons


def scan_item(kind: str, slug: str, path: Path, main_file: Path | None) -> dict:
    if path.is_dir():
        php_files = sorted(p for p in path.rglob("*.php") if p.is_file() and not (set(p.relative_to(path).parts) & EXCLUDE_DIRS))
    else:
        php_files = [path]
    analysis = analyse_php_files(php_files)
    extra = {}
    headers = {}
    if kind == "theme":
        style = path / "style.css"
        headers = parse_headers(read_text(style), ["Theme Name", "Version", "Author", "Template", "Description"])
        # theme.json alone does not make a block theme (classic themes like
        # Astra ship one for editor styles); require HTML block templates.
        extra["block_theme"] = any((path / d).is_dir() and any((path / d).glob("*.html"))
                                   for d in ("templates", "block-templates"))
        extra["child_theme_of"] = headers.get("template")
        name = headers.get("theme_name", slug)
    else:
        headers = parse_headers(read_text(main_file), ["Plugin Name", "Version", "Author", "Description"]) if main_file else {}
        name = headers.get("plugin_name", slug)
    cls, reasons = classify(slug, name, kind, analysis, extra)
    return {
        "kind": kind,
        "slug": slug,
        "name": name,
        "version": headers.get("version"),
        "author": headers.get("author"),
        "classification": cls,
        "score": CLASS_SCORES[cls],
        "reasons": reasons,
        "analysis": analysis,
        **{k: v for k, v in extra.items() if v},
    }


def find_wp_content(root: Path) -> Path | None:
    if (root / "wp-content").is_dir():
        return root / "wp-content"
    if (root / "plugins").is_dir() or (root / "themes").is_dir():
        return root
    for p in sorted(root.rglob("wp-content")):
        if p.is_dir():
            return p
    return None


def scan_plugins(wp_content: Path) -> list[dict]:
    items = []
    pdir = wp_content / "plugins"
    if not pdir.is_dir():
        return items
    for entry in sorted(pdir.iterdir()):
        if entry.is_dir():
            main = None
            for php in sorted(entry.glob("*.php")):
                if "Plugin Name:" in read_text(php)[:8192]:
                    main = php
                    break
            items.append(scan_item("plugin", entry.name, entry, main))
        elif entry.suffix == ".php" and "Plugin Name:" in read_text(entry)[:8192]:
            items.append(scan_item("plugin", entry.stem, entry, entry))
    return items


def scan_themes(wp_content: Path) -> list[dict]:
    items = []
    tdir = wp_content / "themes"
    if not tdir.is_dir():
        return items
    for entry in sorted(tdir.iterdir()):
        if entry.is_dir() and (entry / "style.css").exists():
            items.append(scan_item("theme", entry.name, entry, None))
    return items


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def scan_wxr(path: Path) -> dict:
    counts = Counter()
    shortcodes = Counter()
    meta_keys = Counter()
    try:
        tree = ET.parse(path)
    except ET.ParseError as e:
        return {"file": path.name, "error": str(e)}
    for el in tree.iter():
        name = local(el.tag)
        if name == "post_type" and el.text:
            counts[el.text.strip()] += 1
        elif name == "author":
            counts["_authors"] += 1
        elif name == "category" and el.get("domain"):
            counts[f"term:{el.get('domain')}"] += 1
        elif name in ("category", "tag"):
            # Channel-level wp:category / wp:tag definitions (no domain attr)
            counts[f"term:{name}"] += 1
        elif name == "term":
            tax = next((c.text.strip() for c in el if local(c.tag) == "term_taxonomy" and c.text), "term")
            counts[f"term:{tax}"] += 1
        elif name == "meta_key" and el.text:
            meta_keys[el.text.strip()] += 1
        elif name == "encoded" and el.text:
            for sc in re.findall(r"\[([a-zA-Z0-9_-]+)[\s\]]", el.text):
                shortcodes[sc] += 1
    return {
        "file": path.name,
        "posts": counts.get("post", 0),
        "pages": counts.get("page", 0),
        "media": counts.get("attachment", 0),
        "other_post_types": {k: v for k, v in counts.items()
                             if k not in ("post", "page", "attachment", "_authors") and not k.startswith("term:")},
        "authors": counts.get("_authors", 0),
        "terms": {k[5:]: v for k, v in counts.items() if k.startswith("term:")},
        "shortcodes_in_content": dict(shortcodes),
        "builder_meta_keys": {k: v for k, v in meta_keys.items()
                              if k.startswith(("_elementor", "_et_pb", "_bricks"))},
    }


def scan_sql(path: Path) -> dict:
    text = read_text(path, limit=50_000_000)
    tables = clean_custom_tables(PATTERNS["create_tables"].findall(text))
    inserts = Counter(re.findall(r"INSERT\s+INTO\s+[`\"']?([\w-]+)", text, re.I))
    post_types = Counter(re.findall(r"'(post|page|attachment|revision|nav_menu_item)'", text))
    return {
        "file": path.name,
        "tables": tables,
        "custom_tables": [t for t in tables if not re.search(
            r"_(posts|postmeta|options|users|usermeta|comments|commentmeta|terms|term_taxonomy|term_relationships|termmeta|links)$", t)],
        "insert_statements_by_table": dict(inserts),
        "post_type_mentions_estimate": dict(post_types),
    }


def wordpress_version(root: Path) -> str | None:
    vf = root / "wp-includes" / "version.php"
    if vf.exists():
        m = re.search(r"\$wp_version\s*=\s*'([^']+)'", read_text(vf))
        if m:
            return m.group(1)
    return None


def scan_site(root: Path) -> dict:
    root = root.resolve()
    warnings = []
    wp_content = find_wp_content(root)
    if wp_content is None:
        raise SystemExit(f"No wp-content directory found under {root}")
    plugins = scan_plugins(wp_content)
    themes = scan_themes(wp_content)
    items = themes + plugins
    # Content exports live at backup root, not inside wp-content (plugins
    # ship their own .sql/.xml files that are not site content).
    def outside_wp_content(p):
        return wp_content not in p.parents
    wxr = [scan_wxr(p) for p in sorted(root.rglob("*.xml"))
           if outside_wp_content(p) and ("wxr" in p.name.lower() or "export" in p.name.lower() or "wordpress" in p.name.lower())]
    sql = [scan_sql(p) for p in sorted(root.rglob("*.sql")) if outside_wp_content(p)]
    uploads = wp_content / "uploads"
    media_files = sum(1 for p in uploads.rglob("*") if p.is_file()) if uploads.is_dir() else 0
    if not wxr and not sql:
        warnings.append("No WXR export or SQL dump found; content counts unavailable.")
    if not plugins:
        warnings.append("No plugins found.")
    # A manual/partial plugin that is actually used in content (shortcodes or
    # page-builder meta) matters far more than its equal share of the score.
    used_shortcodes = Counter()
    builder_meta = Counter()
    for w in wxr:
        used_shortcodes.update(w.get("shortcodes_in_content", {}))
        builder_meta.update(w.get("builder_meta_keys", {}))
    for i in items:
        if i["classification"] in ("manual-unsupported", "partial"):
            hits = [sc for sc in used_shortcodes if sc == i["slug"] or sc.startswith(i["slug"] + "-")]
            meta_hits = [k for k in builder_meta if i["slug"].split("-")[0] in k]
            if hits or meta_hits:
                warnings.append(
                    f"{i['name']} is {i['classification']} but appears used in site content "
                    f"(shortcodes: {', '.join(hits) or 'none'}; builder meta: {', '.join(meta_hits) or 'none'}). "
                    "Those pages will need manual rebuilding; the headline score treats every plugin equally.")
    score = round(sum(i["score"] for i in items) / len(items)) if items else 0
    verdict = ("Ready to migrate" if score >= 85 else
               "Migratable with review" if score >= 65 else
               "Partial migration only" if score >= 40 else
               "Not recommended yet")
    return {
        "schema_version": SCHEMA_VERSION,
        "tool": "rustywp-scanner (WP2Rust) prototype",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "site": {
            "path": str(root),
            "wordpress_version": wordpress_version(root),
            "wp_content": str(wp_content),
            "media_files_in_uploads": media_files,
        },
        "content": {"wxr": wxr, "sql": sql},
        "items": items,
        "summary": {
            "migration_score": score,
            "verdict": verdict,
            "themes": len(themes),
            "plugins": len(plugins),
            "by_classification": dict(Counter(i["classification"] for i in items)),
        },
        "warnings": warnings,
    }


def render_markdown(r: dict) -> str:
    s = r["summary"]
    lines = [
        "# RustyWP compatibility report",
        "",
        f"**Migration score: {s['migration_score']}/100 — {s['verdict']}**",
        "",
        f"- Site: `{r['site']['path']}`",
        f"- WordPress version: {r['site']['wordpress_version'] or 'unknown'}",
        f"- Themes: {s['themes']} · Plugins: {s['plugins']} · Media files in uploads: {r['site']['media_files_in_uploads']}",
    ]
    for w in r["content"]["wxr"]:
        if "error" not in w:
            lines.append(f"- WXR `{w['file']}`: {w['posts']} posts, {w['pages']} pages, {w['media']} media, {w['authors']} authors")
    for q in r["content"]["sql"]:
        lines.append(f"- SQL `{q['file']}`: {len(q['tables'])} tables, custom: {', '.join(q['custom_tables']) or 'none'}")
    lines += ["", "| Item | Kind | Version | Classification | Score | Key findings |",
              "|---|---|---|---|---|---|"]
    for i in r["items"]:
        a = i["analysis"]
        findings = []
        if a["hooks"]:
            findings.append(f"{len(a['hooks'])} hooks")
        if a["shortcodes"]:
            findings.append("shortcodes: " + ", ".join(a["shortcodes"]))
        if a["blocks"]:
            findings.append("blocks: " + ", ".join(a["blocks"]))
        if a["rest_routes"]:
            findings.append(f"{len(a['rest_routes'])} REST routes")
        if a["cron_schedules"]:
            findings.append("cron")
        if a["external_api_calls"]:
            findings.append(f"{a['external_api_calls']} external API calls")
        if a["custom_tables"]:
            findings.append("tables: " + ", ".join(a["custom_tables"][:4]))
        lines.append(f"| {i['name']} (`{i['slug']}`) | {i['kind']} | {i['version'] or '?'} | "
                     f"{i['classification']} | {i['score']} | {'; '.join(findings) or '—'} |")
    lines += ["", "## Reasons", ""]
    for i in r["items"]:
        lines.append(f"- **{i['name']}** ({i['classification']}): " + " ".join(i["reasons"]))
    if r["warnings"]:
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in r["warnings"]]
    lines += ["", "_Static analysis only; no PHP was executed. Scores follow the RustyWP MVP spec §3/§8._", ""]
    return "\n".join(lines)


def render_html(r: dict) -> str:
    md_rows = []
    for i in r["items"]:
        md_rows.append(
            f"<tr><td>{html.escape(i['name'])}<br><code>{html.escape(i['slug'])}</code></td>"
            f"<td>{i['kind']}</td><td>{html.escape(i['version'] or '?')}</td>"
            f"<td>{i['classification']}</td><td>{i['score']}</td>"
            f"<td>{html.escape(' '.join(i['reasons']))}</td></tr>")
    s = r["summary"]
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>RustyWP compatibility report</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#1a1a1a}}
table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #ccc;padding:.5rem;text-align:left}}
.score{{font-size:2rem;font-weight:700}}</style></head><body>
<h1>RustyWP compatibility report</h1>
<p class="score">{s['migration_score']}/100 — {html.escape(s['verdict'])}</p>
<p>{s['themes']} theme(s), {s['plugins']} plugin(s). Static analysis only; no PHP was executed.</p>
<table><tr><th>Item</th><th>Kind</th><th>Version</th><th>Classification</th><th>Score</th><th>Reasons</th></tr>
{''.join(md_rows)}</table></body></html>
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="rustywp-scanner",
                                 description="Scan a WordPress site/backup folder for RustyWP migration compatibility.")
    ap.add_argument("site", help="WordPress site or backup directory containing wp-content")
    ap.add_argument("--out", default="rustywp-report", help="Output directory (default: rustywp-report)")
    ap.add_argument("--format", default="json,md,html", help="Comma list: json,md,html")
    args = ap.parse_args(argv)
    report = scan_site(Path(args.site))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    formats = {f.strip() for f in args.format.split(",")}
    written = []
    if "json" in formats:
        (out / "report.json").write_text(json.dumps(report, indent=2))
        written.append("report.json")
    if "md" in formats:
        (out / "report.md").write_text(render_markdown(report))
        written.append("report.md")
    if "html" in formats:
        (out / "report.html").write_text(render_html(report))
        written.append("report.html")
    s = report["summary"]
    print(f"Migration score: {s['migration_score']}/100 — {s['verdict']} "
          f"({s['themes']} themes, {s['plugins']} plugins)")
    for i in report["items"]:
        print(f"  {i['classification']:<24} {i['kind']:<6} {i['name']} {i['version'] or ''}")
    print("Wrote: " + ", ".join(str(out / w) for w in written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
