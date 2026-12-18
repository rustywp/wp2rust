"""Analyse WordPress plugins for RustyWP migration and scaffold ports.

Static analysis only: no PHP is executed. Classification names and scores
match the WP2Rust scanner (``scanner/rustywp_scanner.py``):
``native-equivalent`` 100, ``convertible-with-review`` 70, ``partial`` 40,
``manual-unsupported`` 0.

``generate_scaffold`` emits a Rust WASM plugin skeleton following the
``hello-rusty`` example (plain ``wasm32-unknown-unknown``, no WASI, JSON
in/out through the ``rustywp.host_call`` import, no external crates).

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Knowledge base: slug substring -> (classification, score, note, manual tasks)
# Order matters: manual/partial entries are checked before native ones so
# e.g. "woocommerce-memberships" or "elementor-pro" cannot slip through.
# ---------------------------------------------------------------------------

CLASS_SCORES = {
    "native-equivalent": 100,
    "convertible-with-review": 70,
    "partial": 40,
    "manual-unsupported": 0,
}

_KNOWLEDGE: list[tuple[str, str, str, list[str]]] = [
    # Manual: no RustyWP parity yet; rebuild or replace deliberately.
    ("woocommerce", "manual-unsupported",
     "WooCommerce parity is post-MVP; store data/orders need a dedicated migration.",
     ["Export products, orders and customers; plan a dedicated store migration or keep the shop on WordPress."]),
    ("elementor", "manual-unsupported",
     "Elementor page-builder parity is post-MVP; built pages need manual rebuilding.",
     ["Rebuild Elementor pages as RustyWP templates/content; export page list first."]),
    ("divi", "manual-unsupported",
     "Divi page-builder parity is post-MVP; built pages need manual rebuilding.",
     ["Rebuild Divi pages as RustyWP templates/content; export page list first."]),
    ("beaver-builder", "manual-unsupported",
     "Page-builder parity is post-MVP; built pages need manual rebuilding.",
     ["Rebuild builder pages as RustyWP templates/content."]),
    ("js_composer", "manual-unsupported",
     "WPBakery page-builder parity is post-MVP; built pages need manual rebuilding.",
     ["Rebuild WPBakery pages as RustyWP templates/content."]),
    ("bricks", "manual-unsupported",
     "Page-builder parity is post-MVP; built pages need manual rebuilding.",
     ["Rebuild builder pages as RustyWP templates/content."]),
    ("learndash", "manual-unsupported", "LMS parity is post-MVP.",
     ["Export courses/lessons/progress; choose an LMS replacement or keep courses on WordPress."]),
    ("learnpress", "manual-unsupported", "LMS parity is post-MVP.",
     ["Export courses/lessons/progress; choose an LMS replacement or keep courses on WordPress."]),
    ("lifterlms", "manual-unsupported", "LMS parity is post-MVP.",
     ["Export courses/lessons/progress; choose an LMS replacement or keep courses on WordPress."]),
    ("sensei", "manual-unsupported", "LMS parity is post-MVP.",
     ["Export courses/lessons/progress; choose an LMS replacement or keep courses on WordPress."]),
    ("tutor", "manual-unsupported", "LMS parity is post-MVP.",
     ["Export courses/lessons/progress; choose an LMS replacement or keep courses on WordPress."]),
    ("memberpress", "manual-unsupported", "Membership parity is post-MVP.",
     ["Export members/subscriptions; plan membership replacement before switching."]),
    ("paid-memberships-pro", "manual-unsupported", "Membership parity is post-MVP.",
     ["Export members/subscriptions; plan membership replacement before switching."]),
    ("restrict-content", "manual-unsupported", "Membership parity is post-MVP.",
     ["Export members/subscriptions; plan membership replacement before switching."]),
    ("ultimate-member", "manual-unsupported", "Membership/profile parity is post-MVP.",
     ["Export members/profiles; plan membership replacement before switching."]),
    ("buddypress", "manual-unsupported", "Community parity is post-MVP.",
     ["Export members/groups/activity; plan a community replacement before switching."]),
    ("bbpress", "manual-unsupported", "Forum parity is post-MVP.",
     ["Export forums/topics/replies; plan a forum replacement before switching."]),
    # Partial: some built-in cover, real gaps remain.
    ("wordfence", "partial",
     "Login rate-limiting is built in, but WAF/malware-scan parity is partial.",
     ["Review Wordfence rules/blocklists; confirm RustyWP rate-limiting and backups cover the risk."]),
    ("jetpack", "partial",
     "Some Jetpack modules have native equivalents; stats/remote services are partial.",
     ["List enabled Jetpack modules; map each to a RustyWP built-in or accept losing it."]),
    # Native-equivalent: RustyWP built-ins cover it; migrate settings/data.
    ("wordpress-seo", "native-equivalent",
     "Yoast SEO: RustyWP built-ins cover SEO meta, OpenGraph, sitemap and robots.",
     ["Check SEO titles/descriptions migrated; verify sitemap and robots after switch."]),
    ("yoast", "native-equivalent",
     "Yoast SEO: RustyWP built-ins cover SEO meta, OpenGraph, sitemap and robots.",
     ["Check SEO titles/descriptions migrated; verify sitemap and robots after switch."]),
    ("rank-math", "native-equivalent",
     "Rank Math: covered by RustyWP SEO/sitemap/redirect built-ins.",
     ["Check SEO meta and redirects migrated; verify sitemap after switch."]),
    ("akismet", "native-equivalent",
     "Akismet: covered by the RustyWP spam-protection built-in.",
     ["Confirm comment spam protection is enabled in RustyWP admin."]),
    ("wp-super-cache", "native-equivalent",
     "Page-cache plugin: not needed; RustyWP ships cache headers/page cache.",
     ["No action; verify cache headers after switch."]),
    ("w3-total-cache", "native-equivalent",
     "Cache plugin: not needed; RustyWP ships cache headers/page cache.",
     ["No action; verify cache headers after switch."]),
    ("wp-rocket", "native-equivalent",
     "Cache plugin: not needed; RustyWP ships cache headers/page cache.",
     ["No action; verify cache headers after switch."]),
    ("litespeed-cache", "native-equivalent",
     "Cache plugin: not needed; RustyWP ships cache headers/page cache.",
     ["No action; verify cache headers after switch."]),
    ("autoptimize", "native-equivalent",
     "Optimisation plugin: not needed; RustyWP serves lean pages with cache headers.",
     ["No action; spot-check page weight after switch."]),
    ("wp-fastest-cache", "native-equivalent",
     "Cache plugin: not needed; RustyWP ships cache headers/page cache.",
     ["No action; verify cache headers after switch."]),
    ("cache-enabler", "native-equivalent",
     "Cache plugin: not needed; RustyWP ships cache headers/page cache.",
     ["No action; verify cache headers after switch."]),
    ("updraftplus", "native-equivalent",
     "UpdraftPlus: covered by the RustyWP backups/export built-in.",
     ["Configure RustyWP backups and run one restore test."]),
    ("redirection", "native-equivalent",
     "Redirection: covered by the RustyWP redirects manager built-in.",
     ["Export the redirect list and import it into RustyWP; test top redirects."]),
    ("contact-form-7", "native-equivalent",
     "Contact Form 7: covered by the RustyWP contact-form built-in with spam honeypot.",
     ["Recreate each CF7 form in RustyWP (convert_cf7_form can parse the markup); test submissions."]),
    ("wpforms", "native-equivalent",
     "WPForms (simple forms): covered by the RustyWP contact-form built-in; complex forms need review.",
     ["Recreate each form in RustyWP; review payment/conditional-logic forms manually."]),
]

_STATUS_BY_CLASS = {
    "native-equivalent": "covered-by-built-in",
    "convertible-with-review": "scaffold-review",
    "partial": "partial",
    "manual-unsupported": "manual",
}

# PHP hook name -> RustyWP hook. Only these four RustyWP hooks are emitted.
HOOK_MAP = {
    "publish_post": "post_published",
    "save_post": "post_published",
    "comment_post": "comment_submitted",
    "wp_footer": "page_render",
    "the_content": "page_render",
    "wpcf7_submit": "form_submitted",
}
RUSTYWP_HOOKS = ("post_published", "comment_submitted", "page_render", "form_submitted")

_SKIP_DIRS = {"vendor", "vendor_prefixed", "node_modules", "tests", "test", ".git"}
_MAX_PHP_BYTES = 2 * 1024 * 1024
_MAX_PHP_FILES = 2000

_HOOK_RE = re.compile(r"\badd_(?:action|filter)\s*\(\s*['\"]([^'\"]+)['\"]")
_SHORTCODE_RE = re.compile(r"\badd_shortcode\s*\(\s*['\"]([^'\"]+)['\"]")
_PATTERNS: dict[str, re.Pattern[str]] = {
    "post_types": re.compile(r"\bregister_post_type\s*\(\s*['\"]([^'\"]+)['\"]"),
    "taxonomies": re.compile(r"\bregister_taxonomy\s*\(\s*['\"]([^'\"]+)['\"]"),
    "blocks": re.compile(r"\bregister_block_type\s*\(\s*['\"]([^'\"]+)['\"]"),
    "rest_routes": re.compile(r"\bregister_rest_route\s*\(\s*['\"]([^'\"]+)['\"]"),
    "settings": re.compile(r"\bregister_setting\s*\(\s*['\"]([^'\"]+)['\"]"),
    "admin_pages": re.compile(r"\badd_(?:menu|submenu|options)_page\s*\("),
    "meta_boxes": re.compile(r"\badd_meta_box\s*\("),
    "cron": re.compile(r"\bwp_schedule_(?:event|single_event)\s*\("),
    "external_api": re.compile(r"\bwp_remote_(?:get|post|head|request)\s*\("),
    "ajax": re.compile(r"\badd_action\s*\(\s*['\"]wp_ajax_"),
    "enqueues": re.compile(r"\bwp_enqueue_(?:style|script)\s*\("),
    "custom_tables": re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?([\w{}$-]+)", re.I),
    "eval": re.compile(r"\beval\s*\("),
    "shell": re.compile(r"\b(?:shell_exec|passthru|proc_open|popen)\s*\("),
}


def slugify(value: str, fallback: str = "plugin") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or fallback


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _read_text(path: Path, cap: int = _MAX_PHP_BYTES) -> str:
    try:
        return path.read_bytes()[:cap].decode("utf-8", errors="replace")
    except OSError:
        return ""


def _normalise_slug(raw: str) -> str:
    """'akismet/akismet.php' -> 'akismet'; 'hello.php' -> 'hello'."""
    raw = raw.strip().replace("\\", "/")
    if "/" in raw:
        raw = raw.split("/", 1)[0]
    if raw.lower().endswith(".php"):
        raw = raw[:-4]
    return slugify(raw)


def _parse_plugin_header(text: str) -> dict[str, str]:
    header: dict[str, str] = {}
    fields = {"plugin name": "name", "version": "version",
              "author": "author", "description": "description"}
    for line in text[:8192].splitlines():
        cleaned = re.sub(r"^\s*(?:/\*+|\*/?)\s?", "", line).strip()
        if cleaned.endswith("*/"):
            cleaned = cleaned[:-2].strip()
        match = re.match(r"([A-Za-z ]+?)\s*:\s*(.+)$", cleaned)
        if match and match.group(1).strip().lower() in fields:
            header[fields[match.group(1).strip().lower()]] = match.group(2).strip()
    return header


def _classify(slug: str, name: str) -> tuple[str, str, list[str]]:
    """Return (classification, note, manual_tasks) from the knowledge base."""
    haystack = slug.lower()
    for needle, classification, note, tasks in _KNOWLEDGE:
        if needle in haystack:
            return classification, note, list(tasks)
    # Slug unknown but the display name clearly names a manual-parity product.
    lowered_name = name.lower()
    for needle, classification, note, tasks in _KNOWLEDGE:
        if classification == "manual-unsupported" and needle.replace("-", " ") in lowered_name:
            return classification, note, list(tasks)
    return ("convertible-with-review",
            "Unknown plugin: a WASM scaffold can be generated, but behaviour "
            "needs human review before it can be trusted.",
            [])


def _scan_php_files(files: list[Path]) -> dict[str, Any]:
    hooks: set[str] = set()
    shortcodes: set[str] = set()
    found: dict[str, set[str]] = {key: set() for key in _PATTERNS}
    counts: dict[str, int] = {key: 0 for key in _PATTERNS}
    php_lines = 0
    for path in files[:_MAX_PHP_FILES]:
        text = _read_text(path)
        if not text:
            continue
        php_lines += text.count("\n") + 1
        hooks.update(_HOOK_RE.findall(text))
        shortcodes.update(_SHORTCODE_RE.findall(text))
        for key, pattern in _PATTERNS.items():
            matches = pattern.findall(text)
            counts[key] += len(matches)
            for match in matches:
                if isinstance(match, str) and match:
                    found[key].add(match)
    return {
        "hooks": sorted(hooks),
        "shortcodes": sorted(shortcodes),
        "found": {key: sorted(values) for key, values in found.items()},
        "counts": counts,
        "php_lines": php_lines,
    }


def _plugin_php_files(plugin_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(plugin_dir.rglob("*.php")):
        relative = path.relative_to(plugin_dir)
        if any(part in _SKIP_DIRS or part.startswith(".") for part in relative.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        files.append(path)
    return files


def _find_main_file(plugin_dir: Path, slug: str, php_files: list[Path]) -> Optional[Path]:
    preferred = plugin_dir / f"{slug}.php"
    if preferred.is_file() and not preferred.is_symlink():
        return preferred
    for path in php_files:
        if path.parent == plugin_dir and "Plugin Name:" in _read_text(path, 8192):
            return path
    for path in php_files:
        if "Plugin Name:" in _read_text(path, 8192):
            return path
    return php_files[0] if php_files else None


def _analyse_one(slug: str, plugin_dir: Optional[Path],
                 single_file: Optional[Path] = None) -> dict[str, Any]:
    header: dict[str, str] = {}
    scan: dict[str, Any] = {"hooks": [], "shortcodes": [], "found": {},
                            "counts": {}, "php_lines": 0}
    if single_file is not None:
        header = _parse_plugin_header(_read_text(single_file, 8192))
        scan = _scan_php_files([single_file])
    elif plugin_dir is not None and plugin_dir.is_dir():
        php_files = _plugin_php_files(plugin_dir)
        main_file = _find_main_file(plugin_dir, slug, php_files)
        if main_file is not None:
            header = _parse_plugin_header(_read_text(main_file, 8192))
        scan = _scan_php_files(php_files)

    name = header.get("name") or slug.replace("-", " ").title()
    classification, note, manual_tasks = _classify(slug, name)
    notes = [note]
    if plugin_dir is None and single_file is None:
        notes.append("Plugin files were not present on disk; classified by slug only.")

    counts: dict[str, int] = scan["counts"]
    found: dict[str, list[str]] = scan["found"]
    if scan["shortcodes"]:
        notes.append("Shortcodes: " + ", ".join(scan["shortcodes"][:10]) + ".")
    if found.get("post_types"):
        notes.append("Custom post types: " + ", ".join(found["post_types"][:10]) + ".")
    if found.get("taxonomies"):
        notes.append("Custom taxonomies: " + ", ".join(found["taxonomies"][:10]) + ".")
    if found.get("blocks"):
        notes.append("Blocks: " + ", ".join(found["blocks"][:10]) + ".")
    if found.get("rest_routes"):
        notes.append("REST routes under: " + ", ".join(found["rest_routes"][:5]) + ".")
    if counts.get("custom_tables"):
        notes.append(f"{counts['custom_tables']} custom table creation(s) found.")
        manual_tasks.append("Plan migration for custom database tables and their data.")
    if counts.get("cron"):
        notes.append("Schedules cron events.")
        manual_tasks.append("Replace WP-Cron scheduling; RustyWP plugins do not run cron jobs.")
    if counts.get("external_api"):
        notes.append(f"{counts['external_api']} external HTTP call(s); outbound hosts must be allow-listed.")
        manual_tasks.append("List external API hosts and request allow-listing/permissions.")
    if counts.get("ajax"):
        notes.append("Registers AJAX handlers.")
        manual_tasks.append("Port AJAX handlers to RustyWP routes/plugins manually.")
    if counts.get("admin_pages") or counts.get("settings") or counts.get("meta_boxes"):
        notes.append("Has admin screens/settings to port.")
        manual_tasks.append("Rebuild admin settings/screens; scaffold has no admin UI.")
    if counts.get("eval") or counts.get("shell"):
        notes.append("Uses eval/shell execution; that code must never be ported as-is.")
        manual_tasks.append("Security review: remove eval/shell usage before any port.")
    if scan["php_lines"] > 20000:
        notes.append(f"Large codebase ({scan['php_lines']} PHP lines).")
    elif scan["php_lines"] > 5000:
        notes.append(f"Medium codebase ({scan['php_lines']} PHP lines).")

    if classification == "convertible-with-review":
        manual_tasks.append("Review the generated WASM scaffold and port each "
                            "hook/shortcode's behaviour by hand.")
        if scan["hooks"]:
            manual_tasks.append("Port hooks: " + ", ".join(scan["hooks"][:15]) + ".")
        if scan["shortcodes"]:
            manual_tasks.append("Shortcodes have no direct RustyWP equivalent; "
                                "replace usages in content or render via page_render.")
    elif classification == "partial":
        manual_tasks.append("Decide which features to drop, replace, or port "
                            "as a custom WASM plugin before switching.")

    return {
        "slug": slug,
        "name": name,
        "version": header.get("version", ""),
        "classification": classification,
        "status": _STATUS_BY_CLASS[classification],
        "score": CLASS_SCORES[classification],
        "hooks": scan["hooks"],
        "shortcodes": scan["shortcodes"],
        "notes": " ".join(notes),
        "manual_tasks": manual_tasks,
    }


def analyse_plugins(plugins_dir: Optional[Path],
                    active_slugs: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Analyse WordPress plugins.

    *plugins_dir* is a wp-content/plugins directory (or None). Each
    subdirectory is a plugin; top-level PHP files with a Plugin Name header
    are single-file plugins. If *active_slugs* is given, only those plugins
    are returned (in the given order; entries may be ``slug``,
    ``slug/main.php`` or ``single.php``), including slugs with no files on
    disk, which are classified from the knowledge base alone. If it is
    None, every plugin found on disk is returned, sorted by slug.

    Each result: {slug, name, version, classification, status, score,
    hooks, shortcodes, notes, manual_tasks}.
    """
    found: dict[str, tuple[Optional[Path], Optional[Path]]] = {}
    if plugins_dir is not None:
        plugins_dir = Path(plugins_dir)
        if plugins_dir.is_dir():
            for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                if entry.is_dir():
                    found[slugify(entry.name)] = (entry, None)
                elif entry.is_file() and entry.suffix.lower() == ".php" \
                        and entry.name.lower() != "index.php":
                    if "Plugin Name:" in _read_text(entry, 8192):
                        found[_normalise_slug(entry.name)] = (None, entry)

    if active_slugs is not None:
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in active_slugs:
            slug = _normalise_slug(str(raw))
            if slug in seen:
                continue
            seen.add(slug)
            plugin_dir, single_file = found.get(slug, (None, None))
            results.append(_analyse_one(slug, plugin_dir, single_file))
        return results

    return [_analyse_one(slug, found[slug][0], found[slug][1])
            for slug in sorted(found)]


# ---------------------------------------------------------------------------
# WASM plugin scaffold
# ---------------------------------------------------------------------------

def _rust_comment_lines(items: list[str], prefix: str) -> list[str]:
    lines: list[str] = []
    for item in items:
        safe = re.sub(r"[\r\n]+", " ", str(item)).replace("*/", "* /").strip()
        if safe:
            lines.append(f"// {prefix} {safe}")
    return lines


def _rust_string_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _scaffold_lib_rs(name: str, slug: str, mapped_hooks: list[str],
                     original_hooks: list[str], shortcodes: list[str]) -> str:
    todo_lines: list[str] = []
    todo_lines += _rust_comment_lines(original_hooks, "TODO(port): original PHP hook:")
    todo_lines += _rust_comment_lines(shortcodes, "TODO(port): original PHP shortcode "
                                       "(no direct equivalent; replace in content or render via page_render):")
    if not original_hooks and not shortcodes:
        todo_lines.append("// TODO(port): no PHP hooks/shortcodes were detected; "
                          "describe the original behaviour here.")
    unmapped = [hook for hook in original_hooks if hook not in HOOK_MAP]
    if unmapped:
        todo_lines.append("// TODO(port): hooks with no RustyWP equivalent need a "
                          "manual design decision (see README.md).")

    branches: list[str] = []
    for hook in mapped_hooks:
        php_names = [php for php, rusty in HOOK_MAP.items() if rusty == hook]
        branches.append(
            f'    }} else if input.contains("\\"{hook}\\"") {{\n'
            f"        // Mapped from PHP hook(s): {', '.join(php_names)}.\n"
            f"        // TODO(port): implement the original behaviour here.\n"
            f'        log({_rust_string_literal(slug + ": " + hook + " hook fired (scaffold)")});\n'
            f"        String::new()")
    if branches:
        dispatch = "    let output: String = if false {\n        String::new()\n" \
            + "\n".join(branches) + "\n    } else {\n        String::new()\n    };"
    else:
        dispatch = ("    // No PHP hook mapped to a RustyWP hook; add hooks to\n"
                    "    // plugin.toml and handle them here once ported.\n"
                    "    let _ = &input;\n"
                    "    let output = String::new();")

    todo_block = "\n".join(todo_lines)
    return f'''//! {name} — RustyWP plugin scaffold generated by WP2Rust.
//!
//! Ported from the WordPress plugin "{slug}". This is a starting point,
//! not a working port: every TODO below marks behaviour that still needs
//! a human implementation. No WASI: plain wasm32-unknown-unknown, JSON
//! in/out via the `rustywp.host_call` import (hello-rusty pattern).
//!
{todo_block}
use std::alloc::{{alloc as sys_alloc, Layout}};

#[link(wasm_import_module = "rustywp")]
extern "C" {{
    fn host_call(ptr: *const u8, len: usize, out: *mut u8, cap: usize) -> i32;
}}

#[no_mangle]
pub extern "C" fn alloc(len: usize) -> *mut u8 {{
    if len == 0 {{
        return std::ptr::null_mut();
    }}
    unsafe {{ sys_alloc(Layout::from_size_align(len, 1).unwrap()) }}
}}

fn call(request: &str) -> String {{
    let mut buf = vec![0u8; 8192];
    let n = unsafe {{ host_call(request.as_ptr(), request.len(), buf.as_mut_ptr(), buf.len()) }};
    if n <= 0 {{
        return String::new();
    }}
    String::from_utf8_lossy(&buf[..n as usize]).to_string()
}}

fn log(msg: &str) {{
    call(&format!(
        r#"{{"method":"log","params":{{"message":{{}}}}}}"#,
        json_str(msg)
    ));
}}

/// Minimal JSON string escaping (enough for this scaffold).
fn json_str(s: &str) -> String {{
    let mut out = String::from("\\"");
    for c in s.chars() {{
        match c {{
            '"' => out.push_str("\\\\\\""),
            '\\\\' => out.push_str("\\\\\\\\"),
            '\\n' => out.push_str("\\\\n"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\\\u{{:04x}}", c as u32)),
            c => out.push(c),
        }}
    }}
    out.push('"');
    out
}}

/// Hook entry point. Input is JSON naming the hook, e.g.
/// `{{"hook":"page_render", ...}}`. Return value: bytes written to `out`,
/// 0 for no output, or a negative required capacity if `out` is too small.
/// For `page_render`, returned HTML is appended to the page (sanitized by
/// core); other hooks normally return nothing.
#[no_mangle]
pub extern "C" fn hook(ptr: *const u8, len: usize, out: *mut u8, cap: usize) -> i32 {{
    if ptr.is_null() || len == 0 {{
        return 0;
    }}
    let input = unsafe {{ std::slice::from_raw_parts(ptr, len) }};
    let input = String::from_utf8_lossy(input);
{dispatch}
    if output.is_empty() {{
        return 0;
    }}
    if output.len() > cap {{
        return -(output.len() as i32);
    }}
    unsafe {{ std::ptr::copy_nonoverlapping(output.as_ptr(), out, output.len()) }};
    output.len() as i32
}}
'''


def generate_scaffold(plugin: dict[str, Any], out_dir: Path) -> Path:
    """Generate a RustyWP WASM plugin scaffold for an analysed plugin.

    Creates ``out_dir/<slug>/`` with plugin.toml, Cargo.toml, src/lib.rs
    and README.md, and returns that directory. Only PHP hooks with a known
    RustyWP equivalent are declared (publish_post/save_post ->
    post_published, comment_post -> comment_submitted, wp_footer/
    the_content -> page_render, wpcf7_submit -> form_submitted);
    permissions start empty and must be widened deliberately.
    """
    slug = slugify(str(plugin.get("slug") or plugin.get("name") or "plugin"))
    name = str(plugin.get("name") or slug.replace("-", " ").title())
    author = str(plugin.get("author") or "WP2Rust conversion")
    description = str(plugin.get("description")
                      or f"Scaffold port of the WordPress plugin {name}.")
    original_hooks = [str(hook) for hook in plugin.get("hooks", [])]
    shortcodes = [str(code) for code in plugin.get("shortcodes", [])]
    mapped_hooks = [hook for hook in RUSTYWP_HOOKS
                    if any(HOOK_MAP.get(php) == hook for php in original_hooks)]

    plugin_dir = Path(out_dir) / slug
    # Remove only previously generated scaffold files.
    for generated in ("src",):
        stale = plugin_dir / generated
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
    (plugin_dir / "src").mkdir(parents=True, exist_ok=True)

    hooks_toml = "[" + ", ".join(_toml_string(hook) for hook in mapped_hooks) + "]"
    (plugin_dir / "plugin.toml").write_text("\n".join([
        f"name = {_toml_string(name)}",
        f"slug = {_toml_string(slug)}",
        'version = "0.1.0"',
        f"author = {_toml_string(author)}",
        f"description = {_toml_string(description)}",
        "permissions = []",
        f"hooks = {hooks_toml}",
        "",
    ]), encoding="utf-8")

    cargo_name = slug if not slug[0].isdigit() else f"plugin-{slug}"
    (plugin_dir / "Cargo.toml").write_text("\n".join([
        "[package]",
        f"name = {_toml_string(cargo_name)}",
        'version = "0.1.0"',
        'edition = "2021"',
        "",
        "[lib]",
        'crate-type = ["cdylib"]',
        "",
        "[profile.release]",
        'opt-level = "s"',
        "lto = true",
        'panic = "abort"',
        "",
    ]), encoding="utf-8")

    (plugin_dir / "src" / "lib.rs").write_text(
        _scaffold_lib_rs(name, slug, mapped_hooks, original_hooks, shortcodes),
        encoding="utf-8")

    unmapped = [hook for hook in original_hooks if hook not in HOOK_MAP]
    wasm_name = cargo_name.replace("-", "_")
    readme_lines = [
        f"# {name} (RustyWP scaffold)",
        "",
        f"Generated by WP2Rust from the WordPress plugin `{slug}`"
        + (f" version {plugin['version']}" if plugin.get("version") else "")
        + f". Classification: {plugin.get('classification', 'convertible-with-review')}"
        + f" (score {plugin.get('score', CLASS_SCORES['convertible-with-review'])}).",
        "",
        "This is a scaffold, not a working port. The hook handlers log and",
        "return nothing; implement the original behaviour at each TODO in",
        "`src/lib.rs`, then test before installing on a live site.",
        "",
        "## Hook mapping",
        "",
    ]
    if mapped_hooks:
        for hook in mapped_hooks:
            php_names = [php for php, rusty in HOOK_MAP.items() if rusty == hook]
            readme_lines.append(f"- `{hook}` (from PHP: {', '.join('`' + p + '`' for p in php_names)})")
    else:
        readme_lines.append("- No PHP hook mapped to a RustyWP hook; `hooks = []` in plugin.toml.")
    if unmapped:
        readme_lines += ["", "Unmapped PHP hooks needing a manual design decision:", ""]
        readme_lines += [f"- `{hook}`" for hook in unmapped]
    if shortcodes:
        readme_lines += ["", "Original shortcodes (no direct RustyWP equivalent; "
                         "replace usages in content or render via `page_render`):", ""]
        readme_lines += [f"- `[{code}]`" for code in shortcodes]
    manual_tasks = [str(task) for task in plugin.get("manual_tasks", [])]
    if manual_tasks:
        readme_lines += ["", "## Manual tasks", ""]
        readme_lines += [f"- {task}" for task in manual_tasks]
    if plugin.get("notes"):
        readme_lines += ["", "## Analysis notes", "", str(plugin["notes"])]
    readme_lines += [
        "",
        "## Build",
        "",
        "```sh",
        "rustup target add wasm32-unknown-unknown",
        "cargo build --release --target wasm32-unknown-unknown",
        f"cp target/wasm32-unknown-unknown/release/{wasm_name}.wasm plugin.wasm",
        "```",
        "",
        "Then zip `plugin.toml` + `plugin.wasm` and install via Admin -> Plugins.",
        "`permissions = []` in plugin.toml: declare only the minimum",
        "permissions the ported code actually needs.",
        "",
    ]
    (plugin_dir / "README.md").write_text("\n".join(readme_lines), encoding="utf-8")
    return plugin_dir


# ---------------------------------------------------------------------------
# Contact Form 7 markup parsing
# ---------------------------------------------------------------------------

_CF7_TAG_RE = re.compile(
    r"\[([A-Za-z][A-Za-z0-9_-]*)(\*?)([^\]]*)\]")
_CF7_TYPE_MAP = {
    "text": "text", "email": "email", "textarea": "textarea",
    "select": "select", "checkbox": "checkbox", "radio": "select",
    "tel": "text", "url": "text", "number": "text", "date": "text",
    "acceptance": "checkbox", "file": "file",
}
_CF7_SKIP_TYPES = {"submit", "response", "hidden", "quiz", "captchac",
                   "captchar", "honeypot", "count", "clear", "reset"}
_CF7_OPTION_TYPES = {"select", "checkbox", "radio"}


def _cf7_label_before(markup: str, tag_start: int, previous_end: int) -> Optional[str]:
    """Label text from the nearest <label> before a CF7 tag, if any."""
    segment = markup[previous_end:tag_start]
    label_match = None
    for label_match in re.finditer(r"<label\b[^>]*>(.*?)</label\s*>", segment,
                                   re.I | re.S):
        pass
    if label_match is None:
        # Unclosed label wrapping the field: <label> Your name [text* ...]
        label_match = re.search(r"<label\b[^>]*>([^<]*)$", segment, re.I | re.S)
        if label_match is None:
            return None
    text = re.sub(r"<[^>]+>", " ", label_match.group(1))
    text = re.sub(r"\s+", " ", text).strip().rstrip("*:").strip()
    return text or None


def convert_cf7_form(markup: str, title: str) -> dict[str, Any]:
    """Parse Contact Form 7 form markup into a RustyWP form definition.

    Returns {slug, name, fields: [{name, label, type, required, options}]}.
    Types map as: text/email/textarea/select/checkbox kept, radio ->
    select, tel/url/number/date -> text, acceptance -> checkbox;
    submit/response/hidden/quiz/captcha/file tags are ignored. Labels come
    from a preceding <label> when present, else from the field name.
    """
    fields: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    previous_end = 0
    for match in _CF7_TAG_RE.finditer(markup or ""):
        raw_type = match.group(1).lower()
        required = match.group(2) == "*"
        rest = match.group(3).strip()
        label = _cf7_label_before(markup, match.start(), previous_end)
        previous_end = match.end()
        if raw_type in _CF7_SKIP_TYPES or raw_type not in _CF7_TYPE_MAP:
            continue
        # First bare token is the field name; quoted strings are options
        # (for choice fields) or defaults/placeholders (ignored otherwise).
        tokens = re.findall(r'"([^"]*)"|\'([^\']*)\'|(\S+)', rest)
        name: Optional[str] = None
        options: list[str] = []
        skip_next_quoted = False
        for double_quoted, single_quoted, bare in tokens:
            quoted = double_quoted or single_quoted
            if bare:
                if name is None and re.fullmatch(r"[A-Za-z0-9_-]+", bare) \
                        and ":" not in bare:
                    name = bare
                elif bare in ("placeholder", "default"):
                    skip_next_quoted = True
                # class:/id:/include_blank/first_as_label etc. are ignored.
                continue
            if skip_next_quoted:
                skip_next_quoted = False
                continue
            if raw_type in _CF7_OPTION_TYPES:
                options.append(quoted.split("|", 1)[0].strip())
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        if raw_type == "acceptance":
            required = True
        fields.append({
            "name": re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_"),
            "label": label or name.replace("-", " ").replace("_", " ").strip().capitalize(),
            "type": _CF7_TYPE_MAP[raw_type],
            "required": required,
            "options": options,
        })
    return {"slug": slugify(title, fallback="contact-form"),
            "name": title, "fields": fields}
