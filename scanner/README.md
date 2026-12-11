# RustyWP Scanner (WP2Rust) — prototype

Compatibility scanner for migrating a WordPress site to RustyWP, per
`~/workspace/research/wordpress-rust/mvp-build-spec.md` §3 (scanner + report).

> **Language note:** the MVP spec targets Rust, but no Rust toolchain
> (`cargo`/`rustc`) was available in this environment, so this prototype is
> Python 3 (stdlib only). The CLI and report JSON schema are the contract the
> future Rust binary will implement unchanged.

Static analysis only — the scanner never executes PHP from the scanned site.

## Run

```bash
cd ~/workspace/rustywp/scanner

# Scan the bundled synthetic fixture
python3 rustywp_scanner.py fixtures/sample-site --out sample-report

# Scan a real WordPress site / backup folder
python3 rustywp_scanner.py /path/to/wordpress-backup --out rustywp-report

# JSON only
python3 rustywp_scanner.py /path/to/site --out out --format json
```

Outputs in `--out`: `report.json`, `report.md`, `report.html`.

## Tests

```bash
cd ~/workspace/rustywp/scanner
python3 -m unittest discover -s tests -v
```

## What it does

- Finds `wp-content` under the given folder (site root, backup folder, or
  `wp-content` itself).
- Inventories themes (from `style.css` headers; block vs classic) and plugins
  (from plugin headers, incl. single-file plugins) with name/version/author.
- Static analysis per item: `add_action`/`add_filter` hooks, `add_shortcode`,
  `register_block_type`, `register_rest_route`, cron scheduling
  (`wp_schedule_event`), custom tables (`CREATE TABLE`, `$wpdb->prefix`),
  external calls (`wp_remote_*`), CPTs/taxonomies, admin pages, AJAX handlers,
  and risky APIs (`eval`, shell, file writes).
- Counts posts/pages/media/authors/shortcode usage from a WXR `.xml` export
  (filename containing `wxr`, `export`, or `wordpress`) and tables/inserts
  from any `.sql` dump, when present.
- Classifies each item `native-equivalent` / `auto-convertible` /
  `convertible-with-review` / `partial` / `manual-unsupported` with reasons,
  using a small knowledge table (Yoast/Rank Math, Contact Form 7, Akismet,
  UpdraftPlus, cache/redirect plugins → native; Wordfence/Jetpack → partial;
  WooCommerce/Elementor/Divi/LMS/membership → manual, post-MVP) plus
  complexity heuristics otherwise.
- Overall migration score = mean of per-item scores (100/90/70/40/0).

## Fixture

`fixtures/sample-site/` — synthetic site: 1 classic theme, 3 plugins
(`hello-shortcodes` auto-convertible, `contact-form-7` native-equivalent,
`woocommerce` manual/post-MVP), a tiny WXR export and SQL dump.
`sample-report/` contains the generated report for it.

## Limitations / next steps

- Regex-based analysis, not a PHP AST (spec §7 wants AST); dynamic hook names
  and indirect registration are missed.
- No active/inactive plugin detection yet (needs `active_plugins` option
  parsing from SQL), no zip ingest. Usage analysis is limited to WXR
  shortcodes + page-builder meta keys, which raise a warning when a
  manual/partial plugin is actually used in content.
- `vendor/`/`vendor_prefixed/`/`node_modules/`/`tests/` code is excluded
  from size/hook counts. Custom-table detection can still list other
  plugins' tables that an importer references (e.g. Redirection/Yoast
  import sources). Headline score is a simple mean: every plugin counts
  equally, even one the homepage is built with.
- Knowledge table is small; grow it from the top-50 plugin corpus.
- Port to Rust (single binary) once the toolchain is available, keeping this
  CLI/report contract; add parity fixtures from real sites.
