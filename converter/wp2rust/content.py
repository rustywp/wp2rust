"""Content conversion: WXR / SQL dump -> RustyWP backup.json structure.

Deterministic, stdlib only. Never executes PHP or SQL from the input;
both formats are parsed as data.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import secrets
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse

NS = {
    "wp": "http://wordpress.org/export/1.2/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "excerpt": "http://wordpress.org/export/1.2/excerpt/",
    "dc": "http://purl.org/dc/elements/1.1/",
}

RESERVED_SLUGS = {
    "admin", "api", "wp-json", "wp-admin", "wp-login", "search", "feed",
    "sitemap.xml", "robots.txt", "uploads", "theme-assets", "category",
    "tag", "type", "mcp", "registry", "login", "logout",
}
SKIP_POST_TYPES = {
    "revision", "auto-draft", "customize_changeset", "oembed_cache",
    "user_request", "wp_block", "wp_template", "wp_template_part",
    "wp_global_styles", "wp_navigation", "wp_font_face", "wp_font_family",
}
SEO_TITLE_KEYS = ("_yoast_wpseo_title", "rank_math_title", "_aioseo_title")
SEO_DESC_KEYS = ("_yoast_wpseo_metadesc", "rank_math_description", "_aioseo_description")
MEDIA_EXT = {"png", "jpg", "jpeg", "gif", "webp", "svg", "pdf", "txt"}


def slugify(text: str, fallback: str = "item") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or fallback


def unique_slug(slug: str, used: set[str]) -> str:
    slug = slugify(slug)
    if slug in RESERVED_SLUGS:
        slug = f"{slug}-page"
    base, n = slug, 2
    while slug in used:
        slug = f"{base}-{n}"
        n += 1
    used.add(slug)
    return slug


def clean_seo(value: str, site_title: str = "") -> str:
    """Expand Yoast/RankMath template variables we can resolve."""
    v = value or ""
    v = v.replace("%%sep%%", "-").replace("%sep%", "-")
    v = v.replace("%%sitename%%", site_title).replace("%sitename%", site_title)
    v = re.sub(r"%%[a-z_]+%%", "", v)
    v = re.sub(r"%[a-z_]+%", "", v)
    return re.sub(r"\s+", " ", v).strip(" -|")


# ---------------------------------------------------------------- PHP serialize
def php_unserialize(data: str):
    """Parse the PHP serialize() subset used in wp_options/postmeta.

    Supports a/s/i/d/b/N. Objects (O:) and references return None.
    """
    if not data:
        return None
    pos = 0

    def parse():
        nonlocal pos
        if pos >= len(data):
            raise ValueError("eof")
        t = data[pos]
        if t == "N":
            pos += 2
            return None
        if t == "b":
            m = re.match(r"b:([01]);", data[pos:])
            pos += m.end()
            return m.group(1) == "1"
        if t == "i":
            m = re.match(r"i:(-?\d+);", data[pos:])
            pos += m.end()
            return int(m.group(1))
        if t == "d":
            m = re.match(r"d:([^;]+);", data[pos:])
            pos += m.end()
            try:
                return float(m.group(1))
            except ValueError:
                return None
        if t == "s":
            m = re.match(r's:(\d+):"', data[pos:])
            length = int(m.group(1))
            start = pos + m.end()
            raw = data[start:start + length]
            # PHP lengths are byte counts; re-slice on bytes for UTF-8 safety.
            raw = data.encode("utf-8", "ignore")[
                len(data[:start].encode("utf-8", "ignore")):
                len(data[:start].encode("utf-8", "ignore")) + length
            ].decode("utf-8", "ignore")
            end = data.find('";', start)
            pos = end + 2 if end != -1 else len(data)
            return raw
        if t == "a":
            m = re.match(r"a:(\d+):\{", data[pos:])
            count = int(m.group(1))
            pos += m.end()
            out = {}
            for _ in range(count):
                k = parse()
                v = parse()
                out[k] = v
            if pos < len(data) and data[pos] == "}":
                pos += 1
            keys = list(out.keys())
            if keys == list(range(len(keys))):
                return [out[k] for k in keys]
            return out
        raise ValueError(f"unsupported type {t}")

    try:
        return parse()
    except Exception:
        return None


# ---------------------------------------------------------------- SQL dump
def _sql_values(blob: str) -> list[list]:
    """Parse the VALUES tuples of one INSERT statement body."""
    rows, i, n = [], 0, len(blob)
    while i < n:
        while i < n and blob[i] in " \t\r\n,":
            i += 1
        if i >= n or blob[i] == ";":
            break
        if blob[i] != "(":
            break
        i += 1
        row = []
        while i < n:
            while i < n and blob[i] in " \t\r\n":
                i += 1
            if i < n and blob[i] == ")":
                i += 1
                break
            if blob.startswith("NULL", i):
                row.append(None)
                i += 4
            elif blob[i] in "'\"":
                q = blob[i]
                i += 1
                buf = []
                while i < n:
                    c = blob[i]
                    if c == "\\" and i + 1 < n:
                        esc = blob[i + 1]
                        buf.append({"n": "\n", "r": "\r", "t": "\t", "0": "\0"}.get(esc, esc))
                        i += 2
                    elif c == q:
                        if i + 1 < n and blob[i + 1] == q:
                            buf.append(q)
                            i += 2
                        else:
                            i += 1
                            break
                    else:
                        buf.append(c)
                        i += 1
                row.append("".join(buf))
            else:
                m = re.match(r"[^,)]+", blob[i:])
                token = m.group(0).strip()
                i += m.end()
                try:
                    row.append(int(token))
                except ValueError:
                    try:
                        row.append(float(token))
                    except ValueError:
                        row.append(token)
            while i < n and blob[i] in " \t\r\n":
                i += 1
            if i < n and blob[i] == ",":
                i += 1
        rows.append(row)
    return rows


# Default column order for core tables when INSERT has no column list
# (mysqldump --complete-insert lists columns; plain dumps rely on schema).
CORE_COLUMNS = {
    "posts": ["ID", "post_author", "post_date", "post_date_gmt", "post_content",
              "post_title", "post_excerpt", "post_status", "comment_status",
              "ping_status", "post_password", "post_name", "to_ping", "pinged",
              "post_modified", "post_modified_gmt", "post_content_filtered",
              "post_parent", "guid", "menu_order", "post_type", "post_mime_type",
              "comment_count"],
    "postmeta": ["meta_id", "post_id", "meta_key", "meta_value"],
    "options": ["option_id", "option_name", "option_value", "autoload"],
    "users": ["ID", "user_login", "user_pass", "user_nicename", "user_email",
              "user_url", "user_registered", "user_activation_key", "user_status",
              "display_name"],
    "usermeta": ["umeta_id", "user_id", "meta_key", "meta_value"],
    "terms": ["term_id", "name", "slug", "term_group"],
    "term_taxonomy": ["term_taxonomy_id", "term_id", "taxonomy", "description",
                      "parent", "count"],
    "term_relationships": ["object_id", "term_taxonomy_id", "term_order"],
    "comments": ["comment_ID", "comment_post_ID", "comment_author",
                 "comment_author_email", "comment_author_url", "comment_author_IP",
                 "comment_date", "comment_date_gmt", "comment_content",
                 "comment_karma", "comment_approved", "comment_agent",
                 "comment_type", "comment_parent", "user_id"],
    "redirection_items": ["id", "url", "match_url", "match_data", "regex",
                          "position", "last_count", "last_access", "group_id",
                          "status", "action_type", "action_code", "action_data",
                          "match_type", "title"],
}


def parse_sql_dump(text: str) -> dict[str, list[dict]]:
    """Return {table_suffix: [row dicts]} for wp_* INSERT statements.

    Table prefix is detected from the posts table name; non-core tables
    are kept under their suffix (redirection_items etc.).
    """
    tables: dict[str, list[dict]] = {}
    # CREATE TABLE column order (handles custom/minimal schemas).
    create_cols: dict[str, list[str]] = {}
    for m in re.finditer(r"CREATE TABLE (?:IF NOT EXISTS )?`?([\w]+)`?\s*\((.*?)\)\s*(?:ENGINE|;|DEFAULT)",
                         text, re.S | re.I):
        cols = []
        for line in re.split(r",(?![^()]*\))", m.group(2)):
            cm = re.match(r"\s*`?(\w+)`?\s+(?:bigint|int|varchar|text|longtext|datetime|tinyint|smallint|mediumint|char|double|float|decimal|date|timestamp|enum|blob|mediumtext|tinytext)",
                          line, re.I)
            if cm:
                cols.append(cm.group(1))
        if cols:
            create_cols[m.group(1)] = cols

    insert_re = re.compile(
        r"INSERT INTO `?([\w]+)`?\s*(\(([^)]*)\))?\s*VALUES\s*",
        re.S | re.I)
    raw: dict[str, list[dict]] = {}
    for m in insert_re.finditer(text):
        table, col_blob = m.group(1), m.group(3)
        # VALUES body ends at the first semicolon outside quotes
        # (serialized PHP in option_value contains semicolons).
        i, in_q, q = m.end(), False, ""
        while i < len(text):
            c = text[i]
            if in_q:
                if c == "\\":
                    i += 1
                elif c == q:
                    in_q = False
            elif c in "'\"":
                in_q, q = True, c
            elif c == ";":
                break
            i += 1
        values_blob = text[m.end():i]
        if col_blob:
            cols = [c.strip().strip("`") for c in col_blob.split(",")]
        else:
            cols = create_cols.get(table) or []
        for row in _sql_values(values_blob):
            if not cols:
                # Guess core columns by suffix + row width later.
                cols = _guess_columns(table, len(row))
            raw.setdefault(table, []).append(
                {cols[i]: row[i] for i in range(min(len(cols), len(row)))})
    # Detect prefix: table ending in 'posts' with post_title-ish rows.
    prefix = "wp_"
    for table in raw:
        if table.endswith("posts") and table != "posts":
            prefix = table[:-len("posts")]
            break
    for table, rows in raw.items():
        suffix = table[len(prefix):] if table.startswith(prefix) else table
        tables.setdefault(suffix, []).extend(rows)
    tables["_prefix"] = [{"prefix": prefix}]  # type: ignore[assignment]
    return tables


def _guess_columns(table: str, width: int) -> list[str]:
    for suffix, cols in CORE_COLUMNS.items():
        if table.endswith(suffix) and len(cols) >= width:
            return cols
    return [f"col{i}" for i in range(width)]


# ---------------------------------------------------------------- site model
class SiteData:
    """Intermediate model both WXR and SQL feed into."""

    def __init__(self):
        self.title = ""
        self.tagline = ""
        self.site_url = ""
        self.admin_email = ""
        self.active_theme = ""
        self.active_plugins: list[str] = []
        self.users: list[dict] = []          # {id, login, email, role}
        self.posts: list[dict] = []          # normalized post dicts
        self.categories: list[dict] = []     # {id, slug, name}
        self.tags: list[dict] = []
        self.menus: list[dict] = []          # {id, name, items:[{label,url,post_id,position}]}
        self.comments: list[dict] = []
        self.redirects: list[dict] = []
        self.cf7_forms: list[dict] = []      # {id, title, markup}
        self.options: dict[str, str] = {}
        self.notes: list[str] = []
        self.manual_tasks: list[str] = []


def _status_map(wp_status: str, post_date: str = "") -> tuple[str, str | None]:
    if wp_status == "publish":
        return "publish", None
    if wp_status == "future":
        return "publish", (post_date or None)
    if wp_status in ("draft", "pending", "private", "auto-draft"):
        return "draft", None
    return "draft", None


def parse_wxr(path: Path) -> SiteData:
    site = SiteData()
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    if channel is None:
        raise ValueError("WXR file has no channel")

    def text(el, tag, ns=None):
        child = el.find(tag, ns) if ns else el.find(tag)
        return (child.text or "").strip() if child is not None and child.text else ""

    site.title = text(channel, "title")
    site.tagline = text(channel, "description")
    site.site_url = text(channel, "wp:base_site_url", NS) or text(channel, "link")

    author_ids: dict[str, int] = {}
    for a in channel.findall("wp:author", NS):
        login = text(a, "wp:author_login", NS)
        if not login:
            continue
        uid = int(text(a, "wp:author_id", NS) or len(site.users) + 1)
        author_ids[login] = uid
        site.users.append({"id": uid, "login": login,
                           "email": text(a, "wp:author_email", NS), "role": "author"})
    if site.users:
        site.users[0]["role"] = "admin"

    for c in channel.findall("wp:category", NS):
        site.categories.append({
            "id": int(text(c, "wp:term_id", NS) or 0),
            "slug": text(c, "wp:category_nicename", NS),
            "name": text(c, "wp:cat_name", NS)})
    for t in channel.findall("wp:tag", NS):
        site.tags.append({
            "id": int(text(t, "wp:term_id", NS) or 0),
            "slug": text(t, "wp:tag_slug", NS),
            "name": text(t, "wp:tag_name", NS)})
    menu_terms: dict[int, dict] = {}
    for t in channel.findall("wp:term", NS):
        if text(t, "wp:term_taxonomy", NS) == "nav_menu":
            tid = int(text(t, "wp:term_id", NS) or 0)
            menu_terms[tid] = {"id": tid, "name": text(t, "wp:term_name", NS) or "Menu",
                               "slug": text(t, "wp:term_slug", NS), "items": []}

    cat_by_slug = {c["slug"]: c for c in site.categories}
    tag_by_slug = {t["slug"]: t for t in site.tags}
    menu_items_raw = []
    for item in channel.findall("item"):
        post_type = text(item, "wp:post_type", NS) or "post"
        meta = {}
        for pm in item.findall("wp:postmeta", NS):
            meta[text(pm, "wp:meta_key", NS)] = text(pm, "wp:meta_value", NS)
        if post_type == "nav_menu_item":
            menu_items_raw.append((item, meta))
            continue
        if post_type == "wpcf7_contact_form":
            site.cf7_forms.append({
                "id": int(text(item, "wp:post_id", NS) or 0),
                "title": text(item, "title"),
                "markup": meta.get("_form", "") or text(item, "content:encoded", NS)})
            continue
        if post_type in SKIP_POST_TYPES:
            continue
        cats, tags = [], []
        for cat_el in item.findall("category"):
            domain, nicename = cat_el.get("domain", ""), cat_el.get("nicename", "")
            name = (cat_el.text or nicename).strip()
            if domain == "category" and nicename:
                if nicename not in cat_by_slug:
                    entry = {"id": 0, "slug": nicename, "name": name}
                    site.categories.append(entry)
                    cat_by_slug[nicename] = entry
                cats.append(nicename)
            elif domain == "post_tag" and nicename:
                if nicename not in tag_by_slug:
                    entry = {"id": 0, "slug": nicename, "name": name}
                    site.tags.append(entry)
                    tag_by_slug[nicename] = entry
                tags.append(nicename)
        status, publish_at = _status_map(text(item, "wp:status", NS),
                                         text(item, "wp:post_date", NS))
        comments = []
        for cm in item.findall("wp:comment", NS):
            approved = text(cm, "wp:comment_approved", NS)
            comments.append({
                "author_name": text(cm, "wp:comment_author", NS) or "Anonymous",
                "author_email": text(cm, "wp:comment_author_email", NS),
                "body": text(cm, "wp:comment_content", NS),
                "status": "approved" if approved == "1" else
                          "spam" if approved == "spam" else "pending",
                "created_at": text(cm, "wp:comment_date", NS)})
        site.posts.append({
            "wp_id": int(text(item, "wp:post_id", NS) or 0),
            "title": text(item, "title"),
            "slug": text(item, "wp:post_name", NS),
            "content": text(item, "content:encoded", NS),
            "excerpt": text(item, "excerpt:encoded", NS),
            "kind": post_type,
            "status": status,
            "publish_at": publish_at,
            "author_login": text(item, "dc:creator", NS),
            "date": text(item, "wp:post_date", NS),
            "guid": text(item, "guid"),
            "link": text(item, "link"),
            "categories": cats,
            "tags": tags,
            "meta": meta,
            "comments": comments,
            "attachment_url": text(item, "wp:attachment_url", NS),
        })

    # Menus from nav_menu_item posts.
    posts_by_wp_id = {p["wp_id"]: p for p in site.posts}
    for item, meta in menu_items_raw:
        menu_id = None
        for cat_el in item.findall("category"):
            if cat_el.get("domain") == "nav_menu":
                for tid, menu in menu_terms.items():
                    if menu["slug"] == cat_el.get("nicename"):
                        menu_id = tid
        if menu_id is None:
            if not menu_terms:
                menu_terms[1] = {"id": 1, "name": "Main Menu", "slug": "main", "items": []}
            menu_id = next(iter(menu_terms))
        obj_id = int(meta.get("_menu_item_object_id") or 0)
        url = meta.get("_menu_item_url", "")
        target = posts_by_wp_id.get(obj_id)
        if not url and target:
            url = f"/{target['slug']}" if target["slug"] else "/"
        label = text(item, "title") or (target["title"] if target else url)
        menu_terms[menu_id]["items"].append({
            "label": label, "url": url or "/",
            "post_wp_id": obj_id if target else None,
            "position": int(text(item, "wp:menu_order", NS) or 0)})
    site.menus = [m for m in menu_terms.values() if m["items"]]
    for m in site.menus:
        m["items"].sort(key=lambda i: i["position"])
    return site


def parse_sql_site(path: Path) -> SiteData:
    site = SiteData()
    tables = parse_sql_dump(path.read_text("utf-8", "ignore"))
    options = {str(r.get("option_name")): str(r.get("option_value") or "")
               for r in tables.get("options", []) if r.get("option_name")}
    site.options = options
    site.title = options.get("blogname", "")
    site.tagline = options.get("blogdescription", "")
    site.site_url = options.get("siteurl") or options.get("home", "")
    site.admin_email = options.get("admin_email", "")
    site.active_theme = options.get("stylesheet") or options.get("template", "")
    active = php_unserialize(options.get("active_plugins", ""))
    if isinstance(active, list):
        site.active_plugins = [str(p).split("/")[0] for p in active]

    # Roles from usermeta capabilities.
    caps: dict[int, str] = {}
    for r in tables.get("usermeta", []):
        key = str(r.get("meta_key") or "")
        if key.endswith("capabilities"):
            val = php_unserialize(str(r.get("meta_value") or ""))
            if isinstance(val, dict):
                for role in ("administrator", "editor", "author", "contributor", "subscriber"):
                    if val.get(role):
                        caps[int(r.get("user_id") or 0)] = {
                            "administrator": "admin", "editor": "editor"}.get(role, "author")
                        break
    for r in tables.get("users", []):
        uid = int(r.get("ID") or 0)
        if not uid or not r.get("user_login"):
            continue
        site.users.append({"id": uid, "login": str(r["user_login"]),
                           "email": str(r.get("user_email") or ""),
                           "role": caps.get(uid, "author")})
    if site.users and not any(u["role"] == "admin" for u in site.users):
        site.users[0]["role"] = "admin"

    # Terms + taxonomies.
    terms = {int(r.get("term_id") or 0): r for r in tables.get("terms", [])}
    tax_by_id: dict[int, dict] = {}
    for r in tables.get("term_taxonomy", []):
        term = terms.get(int(r.get("term_id") or 0), {})
        entry = {"id": int(r.get("term_id") or 0),
                 "slug": str(term.get("slug") or slugify(str(term.get("name") or ""))),
                 "name": str(term.get("name") or ""),
                 "taxonomy": str(r.get("taxonomy") or "")}
        tax_by_id[int(r.get("term_taxonomy_id") or 0)] = entry
        if entry["taxonomy"] == "category":
            site.categories.append(entry)
        elif entry["taxonomy"] == "post_tag":
            site.tags.append(entry)
    post_terms: dict[int, dict[str, list[str]]] = {}
    for r in tables.get("term_relationships", []):
        tax = tax_by_id.get(int(r.get("term_taxonomy_id") or 0))
        if not tax:
            continue
        bucket = post_terms.setdefault(int(r.get("object_id") or 0),
                                       {"categories": [], "tags": [], "menus": []})
        if tax["taxonomy"] == "category":
            bucket["categories"].append(tax["slug"])
        elif tax["taxonomy"] == "post_tag":
            bucket["tags"].append(tax["slug"])
        elif tax["taxonomy"] == "nav_menu":
            bucket["menus"].append(tax["slug"])

    meta_by_post: dict[int, dict[str, str]] = {}
    for r in tables.get("postmeta", []):
        meta_by_post.setdefault(int(r.get("post_id") or 0), {})[
            str(r.get("meta_key") or "")] = str(r.get("meta_value") or "")

    users_by_id = {u["id"]: u for u in site.users}
    menu_items_raw = []
    for r in tables.get("posts", []):
        post_type = str(r.get("post_type") or "post")
        wp_id = int(r.get("ID") or 0)
        meta = meta_by_post.get(wp_id, {})
        if post_type == "nav_menu_item":
            menu_items_raw.append((r, meta))
            continue
        if post_type == "wpcf7_contact_form":
            site.cf7_forms.append({"id": wp_id, "title": str(r.get("post_title") or ""),
                                   "markup": meta.get("_form", "")})
            continue
        if post_type in SKIP_POST_TYPES:
            continue
        status, publish_at = _status_map(str(r.get("post_status") or "draft"),
                                         str(r.get("post_date") or ""))
        author = users_by_id.get(int(r.get("post_author") or 0), {})
        bucket = post_terms.get(wp_id, {"categories": [], "tags": []})
        site.posts.append({
            "wp_id": wp_id,
            "title": str(r.get("post_title") or ""),
            "slug": str(r.get("post_name") or ""),
            "content": str(r.get("post_content") or ""),
            "excerpt": str(r.get("post_excerpt") or ""),
            "kind": post_type,
            "status": status,
            "publish_at": publish_at,
            "author_login": author.get("login", ""),
            "date": str(r.get("post_date") or ""),
            "guid": str(r.get("guid") or ""),
            "link": "",
            "categories": bucket["categories"],
            "tags": bucket["tags"],
            "meta": meta,
            "comments": [],
            "attachment_url": str(r.get("guid") or "") if post_type == "attachment" else "",
        })

    for r in tables.get("comments", []):
        if str(r.get("comment_type") or "") in ("pingback", "trackback"):
            continue
        approved = str(r.get("comment_approved") or "0")
        site.comments.append({
            "post_wp_id": int(r.get("comment_post_ID") or 0),
            "author_name": str(r.get("comment_author") or "Anonymous"),
            "author_email": str(r.get("comment_author_email") or ""),
            "body": str(r.get("comment_content") or ""),
            "status": "approved" if approved == "1" else
                      "spam" if approved == "spam" else "pending",
            "created_at": str(r.get("comment_date") or "")})

    # Menus: nav_menu terms + items; primary from theme_mods option.
    menu_terms = {e["slug"]: {"id": e["id"], "name": e["name"], "slug": e["slug"], "items": []}
                  for e in tax_by_id.values() if e["taxonomy"] == "nav_menu"}
    posts_by_wp_id = {p["wp_id"]: p for p in site.posts}
    for r, meta in menu_items_raw:
        slugs = post_terms.get(int(r.get("ID") or 0), {}).get("menus", [])
        if not slugs:
            continue
        menu = menu_terms.get(slugs[0])
        if not menu:
            continue
        obj_id = int(meta.get("_menu_item_object_id") or 0)
        target = posts_by_wp_id.get(obj_id)
        url = meta.get("_menu_item_url", "")
        if not url and target:
            url = f"/{target['slug']}" if target["slug"] else "/"
        menu["items"].append({
            "label": str(r.get("post_title") or "") or (target["title"] if target else url),
            "url": url or "/", "post_wp_id": obj_id if target else None,
            "position": int(r.get("menu_order") or 0)})
    site.menus = [m for m in menu_terms.values() if m["items"]]
    for m in site.menus:
        m["items"].sort(key=lambda i: i["position"])

    # Redirection plugin items.
    for r in tables.get("redirection_items", []):
        source = str(r.get("url") or r.get("match_url") or "")
        target = str(r.get("action_data") or "")
        if source and target and not str(r.get("regex") or "0") == "1":
            code = int(r.get("action_code") or 301)
            site.redirects.append({"source": source, "target": target,
                                   "code": code if code in (301, 302) else 301})
    return site


# ---------------------------------------------------------------- backup build
def _random_password_hash() -> str:
    # Placeholder that can never verify (not a valid argon2 hash); the
    # operator sets real passwords / uses reset. WP phpass hashes are
    # NOT carried over.
    return "!wp2rust-reset-required-" + secrets.token_hex(8)


def build_backup(site: SiteData, media_map: dict[str, str],
                 forms: list[dict]) -> tuple[dict, dict]:
    """media_map: old upload URL/path -> new /uploads/<file>.
    Returns (backup dict, stats)."""
    stats = {"posts": 0, "pages": 0, "custom": 0, "drafts": 0, "comments": 0,
             "media": 0, "menus": 0, "redirects": 0, "forms": 0,
             "elementor_pages": 0, "shortcodes_stripped": 0}
    used_slugs: set[str] = set()
    users, user_id_by_login = [], {}
    next_id = 1
    for u in site.users:
        users.append({"id": next_id, "username": slugify(u["login"], "user"),
                      "email": u.get("email", ""), "password_hash": _random_password_hash(),
                      "role": u.get("role", "author")})
        user_id_by_login[u["login"]] = next_id
        next_id += 1
    if not users:
        users.append({"id": 1, "username": "admin", "email": site.admin_email,
                      "password_hash": _random_password_hash(), "role": "admin"})
        next_id = 2
    admin_id = next((u["id"] for u in users if u["role"] == "admin"), users[0]["id"])

    categories, cat_id = [], {}
    for i, c in enumerate(site.categories, 1):
        slug = slugify(c["slug"] or c["name"])
        if slug in cat_id:
            continue
        cat_id[slug] = len(categories) + 1
        categories.append({"id": len(categories) + 1, "slug": slug,
                           "name": c["name"] or slug})
    tags, tag_id = [], {}
    for t in site.tags:
        slug = slugify(t["slug"] or t["name"])
        if slug in tag_id:
            continue
        tag_id[slug] = len(tags) + 1
        tags.append({"id": len(tags) + 1, "slug": slug, "name": t["name"] or slug})

    post_types, type_id = [], {}
    posts, post_categories, post_tags, post_meta = [], [], [], []
    comments = []
    id_by_wp_id: dict[int, int] = {}
    attachment_files: dict[int, str] = {}
    for p in site.posts:
        if p["kind"] == "attachment":
            url = p.get("attachment_url") or ""
            new = media_map.get(url) or media_map.get(urlparse(url).path)
            if new:
                attachment_files[p["wp_id"]] = new
            continue
    form_by_cf7_id = {f.get("cf7_id"): f for f in forms}

    for p in site.posts:
        if p["kind"] == "attachment":
            continue
        kind = p["kind"]
        if kind not in ("post", "page"):
            if kind not in type_id:
                type_id[kind] = len(post_types) + 1
                post_types.append({"id": len(post_types) + 1, "slug": slugify(kind),
                                   "label": kind.replace("-", " ").replace("_", " ").title()})
            stats["custom"] += 1
        elif kind == "page":
            stats["pages"] += 1
        else:
            stats["posts"] += 1
        if p["status"] == "draft":
            stats["drafts"] += 1
        slug = unique_slug(p["slug"] or p["title"], used_slugs)
        content = p["content"] or ""
        content, n_sc = _convert_shortcodes(content, form_by_cf7_id, forms)
        stats["shortcodes_stripped"] += n_sc
        content = _rewrite_media_urls(content, media_map, site.site_url)
        if p["meta"].get("_elementor_data") or "[elementor" in (p["content"] or ""):
            stats["elementor_pages"] += 1
        seo_title = clean_seo(next((p["meta"][k] for k in SEO_TITLE_KEYS
                                    if p["meta"].get(k)), ""), site.title)
        seo_desc = clean_seo(next((p["meta"][k] for k in SEO_DESC_KEYS
                                   if p["meta"].get(k)), ""), site.title)
        pid = len(posts) + 1
        id_by_wp_id[p["wp_id"]] = pid
        posts.append({
            "id": pid, "slug": slug, "title": p["title"] or slug,
            "content": content, "kind": kind, "status": p["status"],
            "author_id": user_id_by_login.get(p.get("author_login", ""), admin_id),
            "publish_at": p.get("publish_at"),
            "seo_title": seo_title, "seo_description": seo_desc,
            "blocks_json": ""})
        for cslug in p.get("categories", []):
            if slugify(cslug) in cat_id:
                post_categories.append([pid, cat_id[slugify(cslug)]])
        for tslug in p.get("tags", []):
            if slugify(tslug) in tag_id:
                post_tags.append([pid, tag_id[slugify(tslug)]])
        for key, value in p["meta"].items():
            if key in SEO_TITLE_KEYS + SEO_DESC_KEYS:
                continue
            if key == "_thumbnail_id":
                thumb = attachment_files.get(int(value or 0))
                if thumb:
                    post_meta.append([pid, "featured_image", thumb])
                continue
            if key.startswith(("_elementor", "_wp_", "_edit_", "_oembed")):
                continue
            if value and len(str(value)) < 10000 and not str(value).startswith(("a:", "O:")):
                post_meta.append([pid, key, str(value)])
        for cm in p.get("comments", []):
            comments.append({"id": len(comments) + 1, "post_id": pid,
                             "author_name": cm["author_name"],
                             "author_email": cm["author_email"],
                             "body": cm["body"], "status": cm["status"],
                             "created_at": cm.get("created_at") or "2026-01-01 00:00:00"})
    for cm in site.comments:
        pid = id_by_wp_id.get(cm["post_wp_id"])
        if pid:
            comments.append({"id": len(comments) + 1, "post_id": pid,
                             "author_name": cm["author_name"],
                             "author_email": cm["author_email"],
                             "body": cm["body"], "status": cm["status"],
                             "created_at": cm.get("created_at") or "2026-01-01 00:00:00"})
    stats["comments"] = len(comments)

    menus, menu_items = [], []
    for i, m in enumerate(site.menus):
        mid = len(menus) + 1
        menus.append({"id": mid, "name": m["name"], "is_primary": 1 if i == 0 else 0})
        for pos, item in enumerate(m["items"]):
            url = item["url"]
            if site.site_url and url.startswith(site.site_url):
                url = url[len(site.site_url):] or "/"
            menu_items.append({
                "id": len(menu_items) + 1, "menu_id": mid,
                "label": item["label"], "url": url,
                "post_id": id_by_wp_id.get(item.get("post_wp_id") or 0),
                "position": pos})
    stats["menus"] = len(menus)

    redirects, seen_src = [], set()
    for r in site.redirects:
        source = "/" + r["source"].strip().strip("/")
        target = r["target"].strip()
        if target.startswith("/") and len(target) > 1:
            target = target.rstrip("/")
        if source in seen_src:
            continue
        seen_src.add(source)
        redirects.append({"id": len(redirects) + 1, "source": source,
                          "target": target, "code": r["code"]})
    stats["redirects"] = len(redirects)
    stats["forms"] = len(forms)

    settings = [
        ["site_title", site.title or "My Site"],
        ["tagline", site.tagline or ""],
        ["site_url", site.site_url or ""],
        ["admin_email", site.admin_email or ""],
    ]
    if site.active_theme:
        settings.append(["active_theme", slugify(site.active_theme)])
    backup = {
        "version": 1,
        "exported_at": "",
        "settings": settings,
        "users": users,
        "post_types": post_types,
        "posts": posts,
        "categories": categories,
        "tags": tags,
        "post_categories": post_categories,
        "post_tags": post_tags,
        "post_meta": post_meta,
        "media": [],  # filled by caller with copied files
        "menus": menus,
        "menu_items": menu_items,
        "comments": comments,
        "redirects": redirects,
        "forms": [{"id": i + 1, "slug": f["slug"], "name": f["name"],
                   "fields_json": json.dumps(f["fields"])}
                  for i, f in enumerate(forms)],
        "form_submissions": [],
        "plugin_state": [],
        "import_map": [[p["guid"], id_by_wp_id[p["wp_id"]]]
                       for p in site.posts
                       if p.get("guid") and p["wp_id"] in id_by_wp_id],
    }
    return backup, stats


def _convert_shortcodes(content: str, form_by_cf7_id: dict,
                        forms: list[dict]) -> tuple[str, int]:
    stripped = 0

    def cf7_repl(m):
        attrs = m.group(1) or ""
        id_m = re.search(r'id="?(\d+)', attrs)
        form = form_by_cf7_id.get(int(id_m.group(1))) if id_m else None
        if form is None and forms:
            form = forms[0]
        return f"[form {form['slug']}]" if form else ""

    content = re.sub(r"\[contact-form-7([^\]]*)\]", cf7_repl, content)
    # Known builder/plugin shortcodes: drop, count for the report.
    def drop(m):
        nonlocal stripped
        stripped += 1
        return ""
    content = re.sub(r"\[(elementor-template|vc_[a-z_]+|et_pb_[a-z_]+|gallery|embed|audio|video|playlist|caption)[^\]]*\](?:.*?\[/\1\])?",
                     drop, content, flags=re.S)
    # Gutenberg block comments: keep inner HTML.
    content = re.sub(r"<!--\s*/?wp:[^>]*-->", "", content)
    return content, stripped


def _rewrite_media_urls(content: str, media_map: dict[str, str],
                        site_url: str) -> str:
    for old, new in sorted(media_map.items(), key=lambda kv: -len(kv[0])):
        if old:
            content = content.replace(old, new)
    if site_url:
        # Remaining same-site upload URLs that were not copied: point at
        # /uploads/<basename> so the report can flag missing files.
        content = re.sub(
            re.escape(site_url.rstrip("/")) + r"/wp-content/uploads/(?:\d{4}/\d{2}/)?([\w.\-]+)",
            r"/uploads/\1", content)
        content = content.replace(site_url.rstrip("/") + "/", "/")
    return content


def collect_media(uploads_dir: Path | None, site_url: str,
                  out_media_dir: Path) -> tuple[dict[str, str], list[dict], list[str]]:
    """Copy upload files flat into out_media_dir; return url map + rows."""
    media_map: dict[str, str] = {}
    rows: list[dict] = []
    notes: list[str] = []
    if not uploads_dir or not uploads_dir.is_dir():
        return media_map, rows, notes
    used: set[str] = set()
    out_media_dir.mkdir(parents=True, exist_ok=True)
    for f in sorted(uploads_dir.rglob("*")):
        if not f.is_file() or f.is_symlink():
            continue
        ext = f.suffix.lower().lstrip(".")
        if ext not in MEDIA_EXT:
            continue
        if re.search(r"-\d+x\d+$", f.stem):  # WP thumbnail variants
            continue
        if f.stat().st_size > 10 * 1024 * 1024:
            notes.append(f"Media over 10 MB skipped: {f.name}")
            continue
        name = slugify(f.stem) + "." + ext
        base, n = name, 2
        while name in used:
            name = f"{Path(base).stem}-{n}.{ext}"
            n += 1
        used.add(name)
        data = f.read_bytes()
        (out_media_dir / name).write_bytes(data)
        rel = f.relative_to(uploads_dir).as_posix()
        new_url = f"/uploads/{name}"
        media_map[f"/wp-content/uploads/{rel}"] = new_url
        if site_url:
            media_map[f"{site_url.rstrip('/')}/wp-content/uploads/{rel}"] = new_url
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml",
                "pdf": "application/pdf", "txt": "text/plain"}[ext]
        rows.append({"id": len(rows) + 1, "filename": name,
                     "original_name": f.name, "mime": mime,
                     "size": len(data), "uploaded_by": None,
                     "sha256": hashlib.sha256(data).hexdigest()})
    return media_map, rows, notes
