"""WP2Rust converter CLI: wp2rust convert <input> --out <dir>.

Input: WordPress backup zip, site directory (wp-content + SQL/WXR),
WXR file, SQL dump, or a single theme/plugin zip/directory.
Output bundle: site-backup.zip (RustyWP restore format), backup.json,
media/, themes/<slug>/, plugin-scaffolds/<slug>/, report.{json,md,html}.
"""
from __future__ import annotations

import argparse
import html
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from . import content as C
from . import plugins as P
from . import theme as T

VERSION = "0.1.0"


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    for info in zf.infolist():
        name = info.filename
        if name.endswith("/"):
            continue
        target = (dest / name).resolve()
        if not str(target).startswith(str(dest_resolved)):
            raise ValueError(f"Unsafe path in zip: {name}")
        if info.file_size > 200 * 1024 * 1024:
            raise ValueError(f"File too large in zip: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as fh:
            shutil.copyfileobj(src, fh)


def _find(root: Path, patterns: list[str]) -> Path | None:
    for pat in patterns:
        hits = sorted(root.rglob(pat))
        hits = [h for h in hits if "__MACOSX" not in h.parts]
        if hits:
            return hits[0]
    return None


def _find_wp_content(root: Path) -> Path | None:
    if (root / "wp-content").is_dir():
        return root / "wp-content"
    if (root / "plugins").is_dir() or (root / "themes").is_dir() or (root / "uploads").is_dir():
        return root
    hits = sorted(p for p in root.rglob("wp-content") if p.is_dir())
    return hits[0] if hits else None


def _detect_single_package(root: Path) -> tuple[str, Path] | None:
    """Theme/plugin zip alone: style.css with Theme Name, or plugin header."""
    style = root / "style.css"
    if style.is_file() and "Theme Name:" in style.read_text("utf-8", "ignore")[:8192]:
        return "theme", root
    for php in sorted(root.glob("*.php")):
        if "Plugin Name:" in php.read_text("utf-8", "ignore")[:8192]:
            return "plugin", root
    # One level down (zip containing a single folder).
    subdirs = [d for d in root.iterdir() if d.is_dir() and d.name != "__MACOSX"]
    if len(subdirs) == 1:
        return _detect_single_package(subdirs[0])
    return None


def convert(input_path: Path, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {
        "tool": "wp2rust", "version": VERSION,
        "input": str(input_path), "items": [], "manual_tasks": [],
        "notes": [], "stats": {},
    }
    with tempfile.TemporaryDirectory(prefix="wp2rust-") as tmp:
        work = Path(tmp)
        root = input_path
        if input_path.is_file() and input_path.suffix.lower() == ".zip":
            root = work / "input"
            root.mkdir()
            with zipfile.ZipFile(input_path) as zf:
                _safe_extract(zf, root)
        elif input_path.is_file() and input_path.suffix.lower() in (".xml", ".sql"):
            root = work / "input"
            root.mkdir()
            shutil.copy(input_path, root / input_path.name)
        elif not input_path.is_dir():
            raise ValueError(f"Input not found: {input_path}")

        single = None
        wp_content = _find_wp_content(root)
        wxr = _find(root, ["*.xml"]) if root.is_dir() else None
        sql = _find(root, ["*.sql"]) if root.is_dir() else None
        if wp_content is None and not wxr and not sql:
            single = _detect_single_package(root)
        if single:
            kind, pkg = single
            if kind == "theme":
                item = T.convert_theme(pkg, out_dir / "themes")
                report["items"].append({"kind": "theme", **item})
            else:
                fake = work / "plugins"
                fake.mkdir()
                shutil.copytree(pkg, fake / pkg.name)
                for plugin in P.analyse_plugins(fake, None):
                    report["items"].append({"kind": "plugin", **plugin})
                    if plugin["classification"] not in ("native-equivalent",):
                        P.generate_scaffold(plugin, out_dir / "plugin-scaffolds")
            return _finish(report, out_dir)

        # ---- content
        site = None
        if sql:
            site = C.parse_sql_site(sql)
            report["notes"].append(f"Content source: SQL dump ({sql.name})")
        if wxr:
            wxr_site = C.parse_wxr(wxr)
            if site is None or len(wxr_site.posts) > len(site.posts):
                # WXR usually has fuller content; keep SQL options/plugins.
                if site is not None:
                    wxr_site.active_theme = site.active_theme
                    wxr_site.active_plugins = site.active_plugins
                    wxr_site.redirects = site.redirects
                    wxr_site.options = site.options
                    if site.cf7_forms and not wxr_site.cf7_forms:
                        wxr_site.cf7_forms = site.cf7_forms
                site = wxr_site
                report["notes"].append(f"Content source: WXR export ({wxr.name})")
        if site is None:
            site = C.SiteData()
            report["notes"].append("No WXR/SQL content found; theme/plugins only.")

        # ---- forms (CF7)
        forms = []
        for f in site.cf7_forms:
            converted = P.convert_cf7_form(f["markup"], f["title"] or "Contact form")
            for field in converted["fields"]:
                field["name"] = C.slugify(field["name"]).replace("-", "_")
            converted["cf7_id"] = f["id"]
            if converted["fields"]:
                forms.append(converted)
        if not forms and any("contact-form-7" in p for p in site.active_plugins):
            forms.append({"slug": "contact", "name": "Contact form", "cf7_id": None,
                          "fields": [
                              {"name": "your_name", "label": "Your name", "type": "text",
                               "required": True, "options": []},
                              {"name": "your_email", "label": "Your email", "type": "email",
                               "required": True, "options": []},
                              {"name": "your_message", "label": "Message", "type": "textarea",
                               "required": True, "options": []}]})
            report["manual_tasks"].append(
                "Contact Form 7 form definition not found in export; a default "
                "contact form was created — check fields against the original.")

        # ---- media
        uploads = wp_content / "uploads" if wp_content else None
        media_map, media_rows, media_notes = C.collect_media(
            uploads, site.site_url, out_dir / "media")
        report["notes"].extend(media_notes)

        backup, stats = C.build_backup(site, media_map, forms)
        backup["media"] = [{k: v for k, v in row.items() if k != "sha256"}
                           for row in media_rows]
        stats["media"] = len(media_rows)
        report["stats"] = stats
        if stats["elementor_pages"]:
            report["manual_tasks"].append(
                f"{stats['elementor_pages']} page(s) use Elementor; content was "
                "imported as-is and those sections need manual rebuild.")
        report["manual_tasks"].append(
            "User passwords were not carried over (WordPress hashes are "
            "incompatible); set new passwords or use password reset.")
        (out_dir / "backup.json").write_text(
            json.dumps(backup, indent=2, ensure_ascii=False), "utf-8")
        with zipfile.ZipFile(out_dir / "site-backup.zip", "w",
                             zipfile.ZIP_DEFLATED) as zf:
            zf.write(out_dir / "backup.json", "backup.json")
            for row in media_rows:
                zf.write(out_dir / "media" / row["filename"],
                         f"media/{row['filename']}")
        report["items"].append({
            "kind": "content", "name": site.title or "Site content",
            "status": "converted", "score": 90 if site.posts else 0,
            "notes": f"{stats['posts']} posts, {stats['pages']} pages, "
                     f"{stats['comments']} comments, {stats['media']} media, "
                     f"{stats['menus']} menus, {stats['forms']} forms, "
                     f"{stats['redirects']} redirects"})

        # ---- theme
        themes_dir = wp_content / "themes" if wp_content else None
        if themes_dir and themes_dir.is_dir():
            candidates = [d for d in sorted(themes_dir.iterdir())
                          if d.is_dir() and (d / "style.css").is_file()]
            active = next((d for d in candidates if d.name == site.active_theme),
                          candidates[0] if candidates else None)
            for theme_dir in candidates:
                item = T.convert_theme(theme_dir, out_dir / "themes")
                item["active"] = theme_dir == active
                report["items"].append({"kind": "theme", **item})
                report["manual_tasks"].extend(
                    f"Theme {item.get('slug')}: {t}" for t in item.get("manual_tasks", []))

        # ---- plugins
        plugins_dir = wp_content / "plugins" if wp_content else None
        for plugin in P.analyse_plugins(plugins_dir, site.active_plugins or None):
            report["items"].append({"kind": "plugin", **plugin})
            report["manual_tasks"].extend(
                f"Plugin {plugin['slug']}: {t}" for t in plugin.get("manual_tasks", []))
            if plugin["classification"] not in ("native-equivalent",):
                P.generate_scaffold(plugin, out_dir / "plugin-scaffolds")

    return _finish(report, out_dir)


def _finish(report: dict, out_dir: Path) -> dict:
    scores = [i["score"] for i in report["items"] if isinstance(i.get("score"), (int, float))]
    report["score"] = round(sum(scores) / len(scores)) if scores else 0
    report["verdict"] = (
        "Almost home 🦀" if report["score"] >= 90 else
        "Migratable with review" if report["score"] >= 70 else
        "Heavy shell — manual work needed" if report["score"] >= 40 else
        "Manual rebuild")
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str), "utf-8")
    (out_dir / "report.md").write_text(_report_md(report), "utf-8")
    (out_dir / "report.html").write_text(_report_html(report), "utf-8")
    return report


def _report_md(r: dict) -> str:
    lines = [f"# WP2Rust conversion report 🦀", "",
             f"**Score: {r['score']}/100 — {r['verdict']}**", "",
             f"Input: `{r['input']}`", ""]
    if r.get("stats"):
        lines += ["## Content", ""]
        lines += [f"- {k}: {v}" for k, v in r["stats"].items()]
        lines.append("")
    lines += ["## Items", "",
              "| Kind | Name | Status | Score | Notes |",
              "|---|---|---|---|---|"]
    for i in r["items"]:
        notes = i.get("notes") or "; ".join(i.get("reasons", [])) or ""
        if isinstance(notes, list):
            notes = "; ".join(notes)
        lines.append(f"| {i.get('kind','')} | {i.get('name','')} | "
                     f"{i.get('status') or i.get('classification','')} | "
                     f"{i.get('score','')} | {str(notes)[:160]} |")
    if r["manual_tasks"]:
        lines += ["", "## Manual tasks", ""]
        lines += [f"- [ ] {t}" for t in r["manual_tasks"]]
    if r["notes"]:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in r["notes"]]
    lines += ["", "## Next steps", "",
              "1. Start RustyWP, restore `site-backup.zip` (Admin → Backup, or "
              "`rustywp backup restore site-backup.zip --force`).",
              "2. Install the converted theme from `themes/` (Admin → Themes).",
              "3. Review plugin scaffolds in `plugin-scaffolds/` and manual tasks above.",
              "4. Set user passwords, check menus/SEO/forms, then point DNS. "
              "Keep the WordPress backup until verified. Rollback = restore old site."]
    return "\n".join(lines) + "\n"


def _report_html(r: dict) -> str:
    rows = "".join(
        f"<tr><td>{html.escape(str(i.get('kind','')))}</td>"
        f"<td>{html.escape(str(i.get('name','')))}</td>"
        f"<td>{html.escape(str(i.get('status') or i.get('classification','')))}</td>"
        f"<td>{i.get('score','')}</td></tr>" for i in r["items"])
    tasks = "".join(f"<li>{html.escape(t)}</li>" for t in r["manual_tasks"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>WP2Rust report — {r['score']}/100</title>
<style>body{{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#2B211F}}
h1{{color:#FF6B4A}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #eee;padding:.5rem;text-align:left}}
.score{{font-size:3rem;font-weight:800}}</style></head><body>
<h1>WP2Rust conversion report 🦀</h1>
<p class="score">{r['score']}/100</p><p>{html.escape(r['verdict'])}</p>
<table><tr><th>Kind</th><th>Name</th><th>Status</th><th>Score</th></tr>{rows}</table>
<h2>Manual tasks</h2><ul>{tasks}</ul>
<p>Restore <code>site-backup.zip</code> in RustyWP, install the theme from
<code>themes/</code>, review scaffolds, set passwords, verify, then switch DNS.</p>
</body></html>"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wp2rust",
                                     description="Convert WordPress to RustyWP 🦀")
    sub = parser.add_subparsers(dest="command", required=True)
    conv = sub.add_parser("convert", help="Convert a WP backup/site/theme/plugin")
    conv.add_argument("input")
    conv.add_argument("--out", required=True)
    conv.add_argument("--json", action="store_true", help="Print report JSON")
    args = parser.parse_args(argv)
    if args.command == "convert":
        try:
            report = convert(Path(args.input), Path(args.out))
        except Exception as exc:  # noqa: BLE001 - CLI surface
            print(f"wp2rust: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        else:
            print(f"🦀 Converted. Score {report['score']}/100 — {report['verdict']}")
            print(f"Report: {Path(args.out) / 'report.md'}")
            if report["manual_tasks"]:
                print(f"Manual tasks: {len(report['manual_tasks'])} (see report)")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
