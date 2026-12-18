# WP2Rust converter 🦀

Bring your WordPress site. Keep your site. Lose PHP.

Deterministic converter (no AI API): WordPress backup/site in,
RustyWP bundle + honest report out.

## Use

```bash
cd converter
./wp2rust-convert convert /path/to/wordpress-backup.zip --out ./converted
# or a site directory (wp-content + database.sql / export.xml):
./wp2rust-convert convert /path/to/site --out ./converted
# or a single theme/plugin zip or folder
```

Inputs accepted:

- WordPress backup `.zip` (wp-content + SQL dump and/or WXR export)
- Site directory with `wp-content/` plus `*.sql` and/or `*.xml` (WXR)
- WXR (`.xml`) or SQL dump (`.sql`) alone
- A single theme or plugin zip/folder

## Output bundle

| Path | What |
|---|---|
| `site-backup.zip` | Restore in RustyWP: Admin → Backup, or `rustywp backup restore site-backup.zip --force` |
| `backup.json` | Same content, readable |
| `media/` | Copied uploads (flat, URL-rewritten in content) |
| `themes/<slug>/` | Converted RustyWP theme (theme.toml + minijinja templates + CSS/assets) |
| `plugin-scaffolds/<slug>/` | Rust WASM plugin skeleton with TODOs from the PHP hooks |
| `report.md` / `report.html` / `report.json` | Score, per-item status, manual tasks |

## What converts

- **Content**: posts/pages/custom types, slugs/URLs preserved, categories,
  tags, comments, menus, SEO title/description (Yoast/Rank Math/AIOSEO),
  custom fields, featured images, media files with URL rewrite.
  Drafts stay drafts, future posts stay scheduled, private → draft.
- **Theme**: classic PHP templates → minijinja (common template tags,
  the Loop, menus); block themes → templates from block markup.
  CSS/assets copied as-is. Unsupported PHP is listed in the report,
  never silently executed.
- **Plugins**: known plugins map to RustyWP built-ins (Yoast/Rank Math →
  SEO, Contact Form 7 → real form definitions converted from CF7 markup,
  Redirection → redirects, Akismet/cache/UpdraftPlus → built-in).
  Unknown plugins get a compatibility report + WASM scaffold.

## Honest limits (v1)

- User passwords do not carry over (WordPress hashes are incompatible);
  set new passwords or use reset.
- Elementor/Divi/WooCommerce/LMS/membership: content imports, layouts
  and store data need manual work — flagged in the report, score shows it.
- PHP plugin logic is not transpiled yet; scaffolds are starting points.
- Serialized postmeta, widgets, customizer settings: partial.
- Media over 10 MB or non-web formats are skipped and reported.

Keep your WordPress backup until the converted site is verified.
Rollback = put the old site back. No drama. 🦀

Not affiliated with WordPress or Automattic. WordPress is a trademark
of the WordPress Foundation; names are used only to describe compatibility.
