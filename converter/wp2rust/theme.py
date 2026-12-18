"""Convert a WordPress theme (classic PHP or block) to a RustyWP child theme.

Static conversion only: no PHP is executed. The output is always a child of
the built-in ``rusty`` theme (``parent = "rusty"`` in theme.toml), so any
template this module does not generate falls back to the parent. The
parent's ``header.html`` is a full document head + site header and its
``footer.html`` closes ``<main>``/``<body>``/``<html>``; converted page
templates therefore ``{% include %}`` those instead of overriding them
(block themes with header/footer template parts are the one exception: a
full-document header/footer override is generated around the converted
part so the design is kept without duplicating the parent header).

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_ASSET_BYTES = 10 * 1024 * 1024          # per-file cap
MAX_ASSETS_TOTAL_BYTES = 50 * 1024 * 1024   # whole-theme cap
MAX_TEMPLATE_BYTES = 2 * 1024 * 1024

ASSET_EXTENSIONS = {
    ".css", ".js", ".mjs",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".webm", ".mp3", ".ogg",
}
SKIP_DIRS = {"node_modules", "vendor", ".git", "__pycache__"}

# Page templates a converted theme overrides, in report order.
TARGETS = ("home", "index", "single", "page", "archive", "search", "404")

CLASSIC_SOURCES: dict[str, tuple[str, ...]] = {
    "home": ("front-page.php", "home.php", "index.php"),
    "index": ("index.php", "home.php", "front-page.php"),
    "single": ("single.php", "singular.php"),
    "page": ("page.php", "singular.php"),
    "archive": ("archive.php", "category.php", "tag.php", "author.php", "date.php"),
    "search": ("search.php",),
    "404": ("404.php",),
}
BLOCK_SOURCES: dict[str, tuple[str, ...]] = {
    "home": ("front-page.html", "home.html", "index.html"),
    "index": ("index.html", "home.html", "front-page.html"),
    "single": ("single.html", "singular.html"),
    "page": ("page.html", "singular.html"),
    "archive": ("archive.html", "category.html", "tag.html", "author.html", "date.html"),
    "search": ("search.html",),
    "404": ("404.html",),
}

MENU_HTML = (
    '<nav class="wp2rust-nav" aria-label="Primary"><ul>'
    '{% for item in menu %}<li><a href="{{ item.url }}">{{ item.label }}</a></li>{% endfor %}'
    "</ul></nav>"
)
SEARCH_FORM_HTML = (
    '<form class="wp2rust-search" method="get" action="/search" role="search">'
    '<label>Search <input type="search" name="q" value="{{ query | default(\'\') }}"></label>'
    '<button type="submit">Search</button></form>'
)
CATEGORY_LINKS_HTML = (
    "{% if post.category_links %}{% for c in post.category_links %}"
    '<a href="{{ c.url }}">{{ c.name }}</a>{% if not loop.last %}, {% endif %}'
    "{% endfor %}{% endif %}"
)
TAG_LINKS_HTML = (
    "{% if post.tag_links %}{% for c in post.tag_links %}"
    '<a href="{{ c.url }}">{{ c.name }}</a>{% if not loop.last %}, {% endif %}'
    "{% endfor %}{% endif %}"
)
FEATURED_IMAGE_HTML = (
    "{% if post.featured_image %}"
    '<img class="wp2rust-featured" src="{{ post.featured_image }}" alt="">'
    "{% endif %}"
)

_POST_CARD = """<article class="wp2rust-card">
  {% if post.featured_image %}<a href="/{{ post.slug }}"><img src="{{ post.featured_image }}" alt="" loading="lazy"></a>{% endif %}
  <h2><a href="/{{ post.slug }}">{{ post.title }}</a></h2>
  <p class="wp2rust-meta">{% if post.date %}<time datetime="{{ post.date }}">{{ post.date }}</time>{% endif %}{% if post.author %} by {{ post.author }}{% endif %}{% if post.category_links %} in {% for c in post.category_links %}<a href="{{ c.url }}">{{ c.name }}</a>{% if not loop.last %}, {% endif %}{% endfor %}{% endif %}</p>
  <p>{{ post.excerpt }}</p>
  <p><a href="/{{ post.slug }}">Read more</a></p>
</article>"""

FALLBACK_TEMPLATES: dict[str, str] = {
    "home": (
        "{% include \"header.html\" %}\n"
        "<h1>{{ site.title }}</h1>\n"
        "{% if site.tagline %}<p>{{ site.tagline }}</p>{% endif %}\n"
        "{% if posts %}{% for post in posts %}\n" + _POST_CARD + "\n{% endfor %}"
        "{% else %}<p>No posts yet.</p>{% endif %}\n"
        "{% include \"footer.html\" %}\n"
    ),
    "index": (
        "{% include \"header.html\" %}\n"
        "{% if posts %}{% for post in posts %}\n" + _POST_CARD + "\n{% endfor %}"
        "{% else %}<p>No posts yet.</p>{% endif %}\n"
        "{% include \"footer.html\" %}\n"
    ),
    "single": (
        "{% include \"header.html\" %}\n"
        "<article>\n<h1>{{ post.title }}</h1>\n"
        "<p class=\"wp2rust-meta\">{% if post.date %}<time datetime=\"{{ post.date }}\">{{ post.date }}</time>{% endif %}"
        "{% if post.author %} by {{ post.author }}{% endif %}"
        "{% if post.category_links %} in {% for c in post.category_links %}<a href=\"{{ c.url }}\">{{ c.name }}</a>"
        "{% if not loop.last %}, {% endif %}{% endfor %}{% endif %}</p>\n"
        + FEATURED_IMAGE_HTML + "\n"
        "<div>{{ post.content }}</div>\n</article>\n"
        "{% if post.comments_open %}{% include \"comments.html\" %}{% endif %}\n"
        "{% include \"footer.html\" %}\n"
    ),
    "page": (
        "{% include \"header.html\" %}\n"
        "<article>\n<h1>{{ post.title }}</h1>\n<div>{{ post.content }}</div>\n</article>\n"
        "{% include \"footer.html\" %}\n"
    ),
    "archive": (
        "{% include \"header.html\" %}\n"
        "<h1>{{ archive_label }}</h1>\n"
        "{% if posts %}{% for post in posts %}\n" + _POST_CARD + "\n{% endfor %}"
        "{% else %}<p>Nothing here yet.</p>{% endif %}\n"
        "{% include \"footer.html\" %}\n"
    ),
    "search": (
        "{% include \"header.html\" %}\n"
        "<h1>Search results for {{ query }}</h1>\n" + SEARCH_FORM_HTML + "\n"
        "{% if posts %}{% for post in posts %}\n" + _POST_CARD + "\n{% endfor %}"
        "{% else %}<p>No results found.</p>{% endif %}\n"
        "{% include \"footer.html\" %}\n"
    ),
    "404": (
        "{% include \"header.html\" %}\n"
        "<h1>Page not found</h1>\n"
        "<p>The page you are looking for does not exist. <a href=\"/\">Go to {{ site.title }}</a>.</p>\n"
        + SEARCH_FORM_HTML + "\n"
        "{% include \"footer.html\" %}\n"
    ),
}

BASIC_CSS = """/* Generated by WP2Rust: no usable style.css / theme.json colours found. */
:root { --wp2rust-accent: #e4572e; }
body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; line-height: 1.6; margin: 0; color: #1a1a1a; }
a { color: var(--wp2rust-accent); }
img { max-width: 100%; height: auto; }
.wp2rust-card { margin: 0 0 2rem; }
.wp2rust-meta { color: #666; font-size: 0.9em; }
.wp2rust-nav ul { display: flex; gap: 1rem; list-style: none; padding: 0; }
"""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def slugify(value: str, fallback: str = "converted-theme") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or fallback


def _toml_string(value: str) -> str:
    """Quote a string for TOML (JSON string syntax is a valid subset here)."""
    return json.dumps(value, ensure_ascii=False)


def _read_text(path: Path, cap: int = MAX_TEMPLATE_BYTES) -> str:
    try:
        data = path.read_bytes()[:cap]
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


def _is_safe_child(base: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base.resolve())
        return True
    except (ValueError, OSError):
        return False


def parse_style_header(style_css: str) -> dict[str, str]:
    """Parse the WordPress theme header comment from style.css."""
    header: dict[str, str] = {}
    comment = re.search(r"/\*(.*?)\*/", style_css, re.S)
    text = comment.group(1) if comment else style_css[:4096]
    fields = {
        "Theme Name": "name", "Version": "version", "Author": "author",
        "Description": "description", "Template": "template",
    }
    for label, key in fields.items():
        match = re.search(rf"^\s*\*?\s*{re.escape(label)}\s*:\s*(.+?)\s*$",
                          text, re.M | re.I)
        if match:
            header[key] = match.group(1).strip()
    return header


def _protect_minijinja(content: str) -> str:
    """Escape pre-existing {{ }} / {% %} / {# #} (e.g. JS frameworks)."""
    return (content.replace("{{", "&#123;&#123;")
                   .replace("{%", "&#123;%")
                   .replace("{#", "&#123;#"))


def _escape_literal(text: str) -> str:
    return text.replace("{{", "&#123;&#123;").replace("{%", "&#123;%")


def _strip_document_shell(content: str) -> str:
    """Drop doctype/html/head/body wrappers; the parent header/footer own them."""
    content = re.sub(r"<!doctype[^>]*>", "", content, flags=re.I)
    content = re.sub(r"<head\b[^>]*>.*?</head\s*>", "", content, flags=re.I | re.S)
    content = re.sub(r"</?(?:html|body)\b[^>]*>", "", content, flags=re.I)
    return content.strip()


def _wrap_template(content: str) -> str:
    content = _strip_document_shell(content)
    has_header = '{% include "header.html" %}' in content
    has_footer = '{% include "footer.html" %}' in content
    if not has_header:
        content = '{% include "header.html" %}\n' + content
    if not has_footer:
        content = content.rstrip() + '\n{% include "footer.html" %}'
    return content.strip() + "\n"


def _balance_minijinja(content: str) -> str:
    """Append missing closers / drop stray closers so minijinja can parse."""
    for opener, closer in (("for", "endfor"), ("if", "endif")):
        opens = len(re.findall(r"{%\s*" + opener + r"\b", content))
        closes = len(re.findall(r"{%\s*" + closer + r"\b", content))
        if opens > closes:
            content = content.rstrip() + ("\n{%% %s %%}" % closer) * (opens - closes) + "\n"
        elif closes > opens:
            for _ in range(closes - opens):
                content = re.sub(r"{%\s*" + closer + r"\s*%}", "", content, count=1)
    return content


_ASSET_ATTR_RE = re.compile(r'\b(src|href)=(["\'])([^"\']+)\2', re.I)


def _rewrite_asset_urls(content: str, manual: set[str]) -> str:
    """Point relative theme-asset URLs at the copied assets/ location."""
    def replace(match: re.Match[str]) -> str:
        attr, quote, url = match.group(1), match.group(2), match.group(3).strip()
        if "wp-content/uploads" in url:
            manual.add("Template references wp-content/uploads media; "
                       "migrate media files and update their URLs.")
            return match.group(0)
        if re.match(r"(?:[a-z][a-z0-9+.-]*:|//|#|{{|{%|data:)", url, re.I):
            return match.group(0)
        path = url.split("?", 1)[0].split("#", 1)[0]
        suffix = url[len(path):]
        # wp-content/themes/<slug>/css/main.css -> css/main.css
        theme_match = re.search(r"wp-content/themes/[^/]+/(.+)$", path)
        if theme_match:
            path = theme_match.group(1)
        path = path.lstrip("./").lstrip("/")
        if Path(path).suffix.lower() not in ASSET_EXTENSIONS:
            return match.group(0)
        if path == "style.css":
            return f'{attr}={quote}/theme-assets/style.css{suffix}{quote}'
        if path.startswith("assets/"):
            path = path[len("assets/"):]
        return f'{attr}={quote}/theme-assets/assets/{path}{suffix}{quote}'
    return _ASSET_ATTR_RE.sub(replace, content)


# ---------------------------------------------------------------------------
# Classic (PHP) template conversion
# ---------------------------------------------------------------------------

_PHP_BLOCK_RE = re.compile(
    r"<\?(?:(?P<kind>php)(?=\s|$)|(?P<echo>=)|(?P<short>\s))(?P<code>.*?)(?:\?>|\Z)",
    re.S)
_CALL_NAME_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_LANGUAGE_CONSTRUCTS = {
    "if", "elseif", "while", "foreach", "for", "switch", "isset", "empty",
    "array", "list", "echo", "print", "include", "include_once", "require",
    "require_once", "new", "function", "return", "unset", "eval", "exit",
    "die", "catch", "match", "fn",
}

# Calls converted (or deliberately dropped) by _PhpConverter._convert_call.
KNOWN_CALLS = {
    "the_title", "get_the_title", "the_title_attribute", "single_post_title",
    "the_content", "get_the_content", "the_excerpt", "get_the_excerpt",
    "bloginfo", "get_bloginfo", "home_url", "site_url", "get_home_url",
    "get_site_url", "network_home_url", "the_permalink", "get_permalink",
    "get_the_permalink", "get_post_permalink", "the_date", "get_the_date",
    "the_time", "get_the_time", "get_post_time", "the_modified_date",
    "the_author", "get_the_author", "the_author_meta", "get_the_author_meta",
    "the_category", "get_the_category_list", "the_tags", "get_the_tag_list",
    "the_post_thumbnail", "get_the_post_thumbnail", "the_post_thumbnail_url",
    "get_the_post_thumbnail_url", "has_post_thumbnail", "wp_nav_menu",
    "wp_page_menu", "get_header", "get_footer", "get_sidebar",
    "comments_template", "wp_head", "wp_footer", "wp_body_open",
    "get_search_form", "the_custom_logo", "get_custom_logo", "has_custom_logo",
    "post_class", "body_class", "language_attributes", "the_archive_title",
    "get_the_archive_title", "the_archive_description",
    "get_the_archive_description", "get_search_query", "the_search_query",
    "wp_title", "get_template_directory_uri", "get_stylesheet_directory_uri",
    "get_theme_file_uri", "get_template_part", "esc_html", "esc_attr",
    "esc_url", "esc_textarea", "esc_js", "wp_kses_post", "wp_kses",
    "__", "_e", "_x", "_ex", "_n", "esc_html__", "esc_html_e", "esc_html_x",
    "esc_attr__", "esc_attr_e", "esc_attr_x", "printf", "sprintf",
    "the_post", "setup_postdata", "wp_reset_postdata", "wp_reset_query",
    "rewind_posts", "have_posts", "comments_open", "apply_filters",
    "get_header_image", "header_image",
}
# Known calls with no RustyWP equivalent: dropped, recorded as unsupported.
DROPPED_CALLS = {
    "dynamic_sidebar", "the_widget", "edit_post_link", "next_posts_link",
    "previous_posts_link", "the_posts_pagination", "the_posts_navigation",
    "posts_nav_link", "paginate_links", "wp_enqueue_style", "wp_enqueue_script",
    "add_action", "add_filter", "register_sidebar", "register_nav_menus",
    "do_shortcode", "wp_nonce_field", "the_id", "get_the_id",
}


def _split_top_level(text: str, separator: str) -> list[str]:
    """Split on a separator that is not inside quotes/brackets."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: Optional[str] = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth -= 1
            buf.append(ch)
        elif ch == separator and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _php_string_literal(expr: str) -> Optional[str]:
    """Return the value of a PHP string literal, or None if not a literal."""
    expr = expr.strip()
    if len(expr) >= 2 and expr[0] == expr[-1] == "'":
        return expr[1:-1].replace("\\'", "'").replace("\\\\", "\\")
    if len(expr) >= 2 and expr[0] == expr[-1] == '"':
        body = expr[1:-1]
        if "$" in body:  # variable interpolation: not a plain literal
            return None
        return (body.replace('\\"', '"').replace("\\n", "\n")
                    .replace("\\t", "\t").replace("\\\\", "\\"))
    return None


class _PhpConverter:
    """Convert one classic PHP template to minijinja, collecting gaps."""

    def __init__(self, theme_dir: Path, target: str,
                 unsupported: set[str], manual: set[str], depth: int = 0) -> None:
        self.theme_dir = theme_dir
        self.target = target
        self.unsupported = unsupported
        self.manual = manual
        self.depth = depth
        # Stack frames: {"kind": if/for/while/foreach/switch/block, "converted": bool}
        self.stack: list[dict[str, Any]] = []
        self.last_popped: Optional[dict[str, Any]] = None
        self.var_exprs: dict[str, str] = {}   # $title = get_the_title(); echo $title
        self.posts_vars: set[str] = set()     # $q = get_posts(); foreach ($q as $post)

    # -- entry point -------------------------------------------------------
    def convert(self, content: str) -> str:
        content = _protect_minijinja(content)

        def replace_block(match: re.Match[str]) -> str:
            code = match.group("code")
            if match.group("echo"):  # <?= expr ?>
                code = "echo " + code.strip().rstrip(";") + ";"
            return self._convert_php(code)

        result = _PHP_BLOCK_RE.sub(replace_block, content)
        # Close any converted frames the PHP left open (truncated template).
        while self.stack:
            frame = self.stack.pop()
            if frame["converted"]:
                result += "\n{% endif %}" if frame["kind"] == "if" else "\n{% endfor %}"
                self.manual.add("A PHP control structure was not closed in the "
                                "source template; check the converted nesting.")
        return result

    def _record_unsupported(self, code: str) -> None:
        for name in _CALL_NAME_RE.findall(code):
            lowered = name.lower()
            if lowered not in _LANGUAGE_CONSTRUCTS and lowered not in KNOWN_CALLS:
                self.unsupported.add(lowered)

    # -- statement splitting ------------------------------------------------
    def _split_statements(self, code: str) -> list[tuple[str, str]]:
        """Split PHP code into (statement, delimiter) pairs.

        Delimiters are ';', '{', '}' or ':' (alternative syntax). Comments
        are stripped; strings are preserved verbatim.
        """
        statements: list[tuple[str, str]] = []
        buf: list[str] = []
        depth = 0
        quote: Optional[str] = None
        i = 0

        def emit(delimiter: str) -> None:
            text = "".join(buf).strip()
            buf.clear()
            if text or delimiter == "}":
                statements.append((text, delimiter))

        while i < len(code):
            ch = code[i]
            nxt = code[i + 1] if i + 1 < len(code) else ""
            if quote:
                buf.append(ch)
                if ch == "\\" and nxt:
                    buf.append(nxt)
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if (ch == "/" and nxt == "/") or ch == "#":
                while i < len(code) and code[i] != "\n":
                    i += 1
                buf.append(" ")
                continue
            if ch == "/" and nxt == "*":
                end = code.find("*/", i + 2)
                i = len(code) if end == -1 else end + 2
                buf.append(" ")
                continue
            if ch in "([{":
                if ch == "{" and depth == 0:
                    emit("{")
                    i += 1
                    continue
                depth += 1
            elif ch in ")]}":
                if ch == "}" and depth == 0:
                    emit(";")
                    statements.append(("}", "}"))
                    i += 1
                    continue
                depth = max(0, depth - 1)
            elif ch == ";" and depth == 0:
                emit(";")
                i += 1
                continue
            elif ch == ":" and depth == 0:
                head = "".join(buf).strip()
                if re.match(r"(if|elseif|while|foreach|for|switch)\b.*\)$", head, re.S) \
                        or head == "else" or re.match(r"(case\b.*|default)$", head, re.S):
                    emit(":")
                    i += 1
                    continue
            buf.append(ch)
            i += 1
        emit(";")
        return statements

    def _convert_php(self, code: str) -> str:
        out: list[str] = []
        statements = self._split_statements(code)
        for index, (statement, delimiter) in enumerate(statements):
            if delimiter == "}" and index + 1 < len(statements) and re.match(
                    r"(else\b|elseif\b|catch\b|finally\b)", statements[index + 1][0]):
                # "} else {" / "} elseif (...) {": pop the frame without
                # emitting {% endif %}; the else/elseif branch continues it.
                out.append(self._close_frame(suppress=True))
                continue
            out.append(self._convert_statement(statement, delimiter))
        return "".join(out)

    # -- statements ----------------------------------------------------------
    def _close_frame(self, suppress: bool = False) -> str:
        if not self.stack:
            return ""
        frame = self.stack.pop()
        self.last_popped = frame
        if suppress or not frame["converted"]:
            return ""
        return "{% endif %}" if frame["kind"] == "if" else "{% endfor %}"

    def _convert_statement(self, code: str, delimiter: str) -> str:
        code = code.strip()
        if delimiter == "}" or code == "}":
            return self._close_frame()
        if not code:
            if delimiter == "{":
                self.stack.append({"kind": "block", "converted": False})
            return ""

        control = re.match(r"(if|elseif|while|foreach|for|switch)\s*\((.*)\)$",
                           code, re.S)
        if control:
            return self._convert_control(control.group(1), control.group(2).strip(),
                                         delimiter)
        if code == "else":
            return self._convert_else(delimiter)
        if re.match(r"(case\b|default$)", code):
            return ""
        end_match = re.match(r"end(while|if|foreach|for|switch)$", code)
        if end_match:
            return self._convert_end(end_match.group(1))
        if re.match(r"(function|class|interface|trait|abstract|final)\b", code):
            self.unsupported.add("function/class definition in template")
            if delimiter == "{":
                self.stack.append({"kind": "block", "converted": False})
            return ""
        if re.match(r"(try|catch|finally)\b", code):
            if delimiter == "{":
                self.stack.append({"kind": "block", "converted": False})
            return ""
        if delimiter == "{":
            # Plain block or an unrecognised construct opening a block.
            self._record_unsupported(code)
            self.stack.append({"kind": "block", "converted": False})
            return ""

        if re.match(r"global\s+\$", code) or re.match(r"static\s+\$", code):
            return ""
        assignment = re.match(r"(\$[A-Za-z_]\w*)\s*(?:\[[^\]]*\]|->\w+)?\s*(\.=|=|\+=)(.+)$",
                              code, re.S)
        if assignment:
            var, operator, rhs = assignment.groups()
            if re.search(r"\b(get_posts|query_posts)\s*\(|new\s+WP_Query\b", rhs):
                self.posts_vars.add(var)
                self.var_exprs.pop(var, None)
            else:
                converted = self._convert_expr(rhs) if operator == "=" else None
                if converted is not None and "{{" in converted:
                    self.var_exprs[var] = converted
                else:
                    self.var_exprs.pop(var, None)
                    self._record_unsupported(rhs)
            return ""
        if re.match(r"(include|include_once|require|require_once)\b", code):
            return self._convert_include(code)
        if re.match(r"(return|break|continue)\b", code):
            self.unsupported.add(code.split()[0] + " statement")
            return ""

        converted = self._convert_expr(code)
        if converted is not None:
            return converted
        self._record_unsupported(code)
        var = re.search(r"echo\s+(\$[A-Za-z_]\w*)", code)
        if var:
            self.unsupported.add(var.group(1))
        return ""

    def _convert_control(self, kind: str, inner: str, delimiter: str = ";") -> str:
        if kind == "if":
            condition = self._convert_condition(inner)
            if condition is not None:
                self.stack.append({"kind": "if", "converted": True})
                return "{%% if %s %%}" % condition
            self._record_unsupported(inner)
            self.manual.add("A PHP condition could not be converted; both "
                            "branches may render. Review the template logic.")
            self.stack.append({"kind": "if", "converted": False})
            return ""
        if kind == "elseif":
            if delimiter == "{":
                # "} elseif (...) {" — the brace already popped the if frame;
                # push a replacement so the matching "}" closes this branch.
                popped = self.last_popped or {"kind": "if", "converted": False}
                converted_frame = bool(popped["converted"])
                self.stack.append({"kind": "if", "converted": converted_frame,
                                   "else_emitted": bool(popped.get("else_emitted"))})
                if not converted_frame:
                    self._record_unsupported(inner)
                    return ""
                condition = self._convert_condition(inner)
                if condition is not None and not popped.get("else_emitted"):
                    return "{%% elif %s %%}" % condition
                self._record_unsupported(inner)
                if popped.get("else_emitted"):
                    return ""
                self.stack[-1]["else_emitted"] = True
                return "{% else %}"
            frame = self.stack[-1] if self.stack else None
            if frame and frame["kind"] == "if" and frame["converted"]:
                condition = self._convert_condition(inner)
                if condition is not None and not frame.get("else_emitted"):
                    return "{%% elif %s %%}" % condition
                self._record_unsupported(inner)
                if frame.get("else_emitted"):
                    return ""
                frame["else_emitted"] = True
                return "{% else %}"
            self._record_unsupported(inner)
            return ""
        if kind == "while":
            if re.fullmatch(r"have_posts\s*\(\s*\)", inner):
                if self.target in ("single", "page"):
                    # RustyWP single/page context carries one `post`, not a
                    # `posts` list; the loop body renders once against it.
                    self.stack.append({"kind": "for", "converted": False})
                    return ""
                self.stack.append({"kind": "for", "converted": True})
                return "{% for post in posts %}"
            self._record_unsupported(inner)
            self.stack.append({"kind": "while", "converted": False})
            return ""
        if kind == "foreach":
            source = inner.split(" as ")[0].strip() if " as " in inner else ""
            if source in self.posts_vars or source in ("$posts", "$query->posts") \
                    or re.match(r"get_posts\s*\(", source):
                self.stack.append({"kind": "for", "converted": True})
                return "{% for post in posts %}"
            self._record_unsupported(inner)
            self.manual.add("A PHP foreach loop could not be converted; its "
                            "body renders once. Port it manually.")
            self.stack.append({"kind": "foreach", "converted": False})
            return ""
        # for / switch
        self._record_unsupported(inner)
        self.stack.append({"kind": kind, "converted": False})
        return ""

    def _convert_else(self, delimiter: str) -> str:
        if delimiter == "{":
            # "} else {" — the closing brace already popped the if frame.
            popped = self.last_popped or {"kind": "if", "converted": False}
            self.stack.append({"kind": "if", "converted": bool(popped["converted"]),
                               "else_emitted": True})
            return "{% else %}" if popped["converted"] \
                and not popped.get("else_emitted") else ""
        frame = self.stack[-1] if self.stack else None
        if frame and frame["kind"] == "if" and frame["converted"] \
                and not frame.get("else_emitted"):
            frame["else_emitted"] = True
            return "{% else %}"
        return ""

    def _convert_end(self, kind: str) -> str:
        wanted = {"while": ("for", "while"), "if": ("if",),
                  "foreach": ("for", "foreach"), "for": ("for",),
                  "switch": ("switch",)}[kind]
        out: list[str] = []
        while self.stack:
            frame = self.stack[-1]
            out.append(self._close_frame())
            if frame["kind"] in wanted:
                break
        return "".join(out)

    def _convert_include(self, code: str) -> str:
        literal = re.search(r"['\"]([^'\"]+\.php)['\"]", code)
        if literal and self.depth < 5:
            candidate = self.theme_dir / Path(literal.group(1)).name
            if candidate.is_file() and not candidate.is_symlink() \
                    and _is_safe_child(self.theme_dir, candidate):
                child = _PhpConverter(self.theme_dir, self.target,
                                      self.unsupported, self.manual, self.depth + 1)
                return child.convert(_read_text(candidate))
        self.unsupported.add("include/require")
        self.manual.add("A PHP include could not be inlined; port that file manually.")
        return ""

    # -- conditions ------------------------------------------------------------
    def _convert_condition(self, condition: str) -> Optional[str]:
        condition = condition.strip()
        while condition.startswith("(") and condition.endswith(")") \
                and self._parens_wrap(condition):
            condition = condition[1:-1].strip()
        for operator, jinja in (("&&", "and"), ("||", "or")):
            parts = self._split_operator(condition, operator)
            if len(parts) > 1:
                converted = [self._convert_condition(part) for part in parts]
                if all(part is not None for part in converted):
                    return (" %s " % jinja).join("(%s)" % part for part in converted)
                return None
        negated = condition.startswith("!")
        if negated:
            inner = self._convert_condition(condition[1:])
            return ("not (%s)" % inner) if inner is not None else None
        call = re.fullmatch(r"([A-Za-z_]\w*)\s*\(\s*\)", condition)
        if not call:
            return None
        name = call.group(1).lower()
        simple = {
            "have_posts": "post.title" if self.target in ("single", "page") else "posts",
            "has_post_thumbnail": "post.featured_image",
            "comments_open": "post.comments_open",
            "has_custom_logo": "site.logo",
            "get_the_title": "post.title",
        }
        if name in simple:
            return simple[name]
        context = {
            "is_home": self.target in ("home", "index"),
            "is_front_page": self.target == "home",
            "is_single": self.target == "single",
            "is_page": self.target == "page",
            "is_singular": self.target in ("single", "page"),
            "is_archive": self.target == "archive",
            "is_search": self.target == "search",
            "is_404": self.target == "404",
        }
        if name in context:
            return "true" if context[name] else "false"
        return None

    @staticmethod
    def _parens_wrap(text: str) -> bool:
        depth = 0
        for index, ch in enumerate(text):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return index == len(text) - 1
        return False

    @staticmethod
    def _split_operator(text: str, operator: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        quote: Optional[str] = None
        start = 0
        i = 0
        while i < len(text):
            ch = text[i]
            if quote:
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif depth == 0 and text.startswith(operator, i):
                parts.append(text[start:i])
                i += len(operator)
                start = i
                continue
            i += 1
        parts.append(text[start:])
        return parts

    # -- expressions -----------------------------------------------------------
    def _convert_expr(self, expr: str) -> Optional[str]:
        expr = expr.strip().rstrip(";").strip()
        echo = re.match(r"(?:echo|print)\s+(.+)$", expr, re.S)
        if echo:
            expr = echo.group(1).strip()
        while expr.startswith("(") and expr.endswith(")") and self._parens_wrap(expr):
            expr = expr[1:-1].strip()
        parts = _split_top_level(expr, ".")
        if len(parts) > 1:
            converted = [self._convert_expr(part) for part in parts]
            if all(part is not None for part in converted):
                joined = "".join(part for part in converted if part is not None)
                # get_template_directory_uri() . '/assets/x.png' would
                # otherwise double the assets/ segment.
                return joined.replace("/theme-assets/assets/assets/",
                                      "/theme-assets/assets/")
            return None
        literal = _php_string_literal(expr)
        if literal is not None:
            return _escape_literal(literal)
        if re.fullmatch(r"-?\d+(?:\.\d+)?", expr):
            return expr
        if re.fullmatch(r"\$[A-Za-z_]\w*", expr):
            return self.var_exprs.get(expr)
        call = re.match(r"([A-Za-z_\\][\w\\]*)\s*\(", expr)
        if call and expr.endswith(")") and self._parens_wrap(expr[call.end() - 1:]):
            name = call.group(1).split("\\")[-1].lower()
            args = expr[call.end():-1]
            return self._convert_call(name, args)
        return None

    def _arg_literal(self, args: list[str], index: int) -> Optional[str]:
        if index >= len(args):
            return None
        return _php_string_literal(args[index])

    def _convert_call(self, name: str, args_text: str) -> Optional[str]:
        args = [a.strip() for a in _split_top_level(args_text, ",")] if args_text.strip() else []

        if name in DROPPED_CALLS:
            self.unsupported.add(name)
            if name in ("dynamic_sidebar", "the_widget"):
                self.manual.add("Widget areas/sidebars have no RustyWP equivalent; "
                                "rebuild that content in the template.")
            if name in ("wp_enqueue_style", "wp_enqueue_script"):
                self.manual.add("Enqueued CSS/JS is copied to assets/ but not "
                                "auto-loaded; link it from the template if needed.")
            if "posts_" in name or name in ("paginate_links", "next_posts_link",
                                            "previous_posts_link"):
                self.manual.add("Pagination links were dropped; check listing "
                                "pages with many posts.")
            return ""
        if name in ("the_post", "setup_postdata", "wp_reset_postdata",
                    "wp_reset_query", "rewind_posts", "wp_head", "wp_footer",
                    "wp_body_open", "have_posts"):
            return ""
        if name in ("the_title", "get_the_title", "the_title_attribute",
                    "single_post_title"):
            before = self._arg_literal(args, 0) or ""
            after = self._arg_literal(args, 1) or ""
            if name == "the_title" and args and self._arg_literal(args, 0) is None:
                before = after = ""
            return _escape_literal(before) + "{{ post.title }}" + _escape_literal(after)
        if name in ("the_content", "get_the_content"):
            return "{{ post.content }}"
        if name in ("the_excerpt", "get_the_excerpt"):
            return "{{ post.excerpt }}"
        if name in ("bloginfo", "get_bloginfo"):
            key = (self._arg_literal(args, 0) or "name").lower()
            mapping = {
                "name": "{{ site.title }}", "description": "{{ site.tagline }}",
                "url": "/", "home": "/", "wpurl": "/", "charset": "utf-8",
                "language": "{{ page_lang | default('en') }}",
                "stylesheet_url": "/theme-assets/style.css",
            }
            return mapping.get(key)
        if name in ("home_url", "site_url", "get_home_url", "get_site_url",
                    "network_home_url"):
            if not args:
                return "/"
            path = self._arg_literal(args, 0)
            if path is None:
                return None
            return "/" + path.strip("/") if path.strip("/") else "/"
        if name in ("get_template_directory_uri", "get_stylesheet_directory_uri",
                    "get_theme_file_uri", "get_parent_theme_file_uri"):
            path = self._arg_literal(args, 0) or ""
            path = path.lstrip("/")
            if path.startswith("assets/"):
                path = path[len("assets/"):]
            return "/theme-assets/assets" + ("/" + path if path else "")
        if name in ("the_permalink", "get_permalink", "get_the_permalink",
                    "get_post_permalink"):
            return "/{{ post.slug }}"
        if name in ("the_date", "get_the_date", "the_time", "get_the_time",
                    "get_post_time", "the_modified_date", "get_the_modified_date"):
            return "{{ post.date }}"
        if name in ("the_author", "get_the_author"):
            return "{{ post.author }}"
        if name in ("the_author_meta", "get_the_author_meta"):
            field = (self._arg_literal(args, 0) or "").lower()
            return "{{ post.author }}" if field in ("display_name", "nickname", "") else None
        if name in ("the_category", "get_the_category_list"):
            return CATEGORY_LINKS_HTML
        if name in ("the_tags", "get_the_tag_list"):
            return TAG_LINKS_HTML
        if name in ("the_post_thumbnail", "get_the_post_thumbnail"):
            return FEATURED_IMAGE_HTML
        if name in ("the_post_thumbnail_url", "get_the_post_thumbnail_url",
                    "has_post_thumbnail"):
            return "{{ post.featured_image }}"
        if name in ("the_custom_logo", "get_custom_logo"):
            return ('{% if site.logo %}<a href="/"><img src="{{ site.logo }}" '
                    'alt="{{ site.title }}"></a>{% endif %}')
        if name == "has_custom_logo":
            return "{{ site.logo }}"
        if name in ("get_header_image", "header_image"):
            return "{{ site.logo }}"
        if name in ("wp_nav_menu", "wp_page_menu"):
            return MENU_HTML
        if name == "get_header":
            if args and self._arg_literal(args, 0):
                self.manual.add("A named header variant (get_header('%s')) was "
                                "replaced with the parent header; check the design."
                                % self._arg_literal(args, 0))
            return '{% include "header.html" %}'
        if name == "get_footer":
            return '{% include "footer.html" %}'
        if name == "get_sidebar":
            self.unsupported.add(name)
            self.manual.add("get_sidebar() was dropped; rebuild sidebar content "
                            "in the template if it matters.")
            return ""
        if name == "comments_template":
            return "{% if post.comments_open %}{% include \"comments.html\" %}{% endif %}"
        if name == "get_search_form":
            return SEARCH_FORM_HTML
        if name == "post_class":
            extra = self._arg_literal(args, 0) or ""
            return 'class="post %s"' % _escape_literal(extra).strip() if extra else 'class="post"'
        if name == "body_class":
            extra = self._arg_literal(args, 0) or ""
            return 'class="%s"' % _escape_literal(extra) if extra else ""
        if name == "language_attributes":
            return 'lang="{{ page_lang | default(\'en\') }}"'
        if name in ("the_archive_title", "get_the_archive_title"):
            return "{{ archive_label }}"
        if name in ("the_archive_description", "get_the_archive_description"):
            return ""
        if name in ("get_search_query", "the_search_query"):
            return "{{ query }}"
        if name == "wp_title":
            return "{{ page_title }}"
        if name == "get_template_part":
            return self._convert_template_part(args)
        if name in ("esc_html", "esc_attr", "esc_url", "esc_textarea",
                    "esc_js", "wp_kses_post"):
            return self._convert_expr(args[0]) if args else ""
        if name == "wp_kses":
            return self._convert_expr(args[0]) if args else ""
        if name in ("__", "_e", "_x", "_ex", "_n", "esc_html__", "esc_html_e",
                    "esc_html_x", "esc_attr__", "esc_attr_e", "esc_attr_x"):
            text = self._arg_literal(args, 0)
            return _escape_literal(text) if text is not None else None
        if name in ("printf", "sprintf"):
            return self._convert_printf(args)
        if name == "apply_filters":
            hook = self._arg_literal(args, 0)
            if hook in ("the_content", "the_title", "the_excerpt") and len(args) > 1:
                return self._convert_expr(args[1])
            self.unsupported.add(name)
            return None
        return None

    def _convert_printf(self, args: list[str]) -> Optional[str]:
        if not args:
            return None
        # printf( esc_html__( 'Posted on %s', 'theme' ), get_the_date() )
        format_text = self._arg_literal(args, 0)
        if format_text is None:
            inner = self._convert_expr(args[0])
            format_text = inner if inner is not None and "{{" not in inner else None
        if format_text is None:
            return None
        values: list[str] = []
        for arg in args[1:]:
            converted = self._convert_expr(arg)
            if converted is None:
                return None
            values.append(converted)
        result = format_text.replace("%%", "\x00")
        index = 0

        def substitute(match: re.Match[str]) -> str:
            nonlocal index
            position = match.group(1)
            if position:
                chosen = int(position) - 1
            else:
                chosen = index
                index += 1
            return values[chosen] if 0 <= chosen < len(values) else ""

        result = re.sub(r"%(?:(\d+)\$)?[sd]", substitute, result)
        return _escape_literal(result.replace("\x00", "%")) \
            if "{{" not in result else result.replace("\x00", "%")

    def _convert_template_part(self, args: list[str]) -> str:
        slug = self._arg_literal(args, 0)
        if not slug or self.depth >= 5:
            self.unsupported.add("get_template_part")
            return ""
        name = self._arg_literal(args, 1)
        candidates = []
        if name:
            candidates.append(f"{slug}-{name}.php")
        candidates.append(f"{slug}.php")
        for relative in candidates:
            candidate = self.theme_dir / relative
            if candidate.is_file() and not candidate.is_symlink() \
                    and _is_safe_child(self.theme_dir, candidate):
                child = _PhpConverter(self.theme_dir, self.target,
                                      self.unsupported, self.manual, self.depth + 1)
                return child.convert(_read_text(candidate))
        self.unsupported.add("get_template_part")
        self.manual.add(f"Template part '{slug}' was not found in the theme; "
                        "that section is missing from the converted template.")
        return ""


# ---------------------------------------------------------------------------
# Block theme conversion
# ---------------------------------------------------------------------------

# Blocks whose comments are stripped keeping inner HTML (layout/content).
_STRIP_BLOCKS = {
    "group", "columns", "column", "cover", "buttons", "button", "heading",
    "paragraph", "list", "list-item", "image", "gallery", "media-text",
    "quote", "pullquote", "table", "verse", "preformatted", "code",
    "details", "footnotes", "html", "query", "row", "stack", "grid",
    "post-author", "avatar", "comment-template", "comments-pagination",
    "term-description", "query-title",
}
# Paired blocks replaced wholesale (inner markup discarded or regenerated).
_PAIRED_BLOCKS = (
    "navigation", "post-title", "post-content", "post-excerpt", "site-title",
    "site-tagline", "post-date", "post-author-name", "post-featured-image",
    "search", "latest-posts", "comments", "post-comments-form",
    "query-pagination", "query-pagination-next", "query-pagination-previous",
    "query-pagination-numbers", "post-terms", "read-more", "shortcode",
    "pattern", "categories", "archives", "tag-cloud", "calendar",
    "loginout", "rss", "query-no-results", "site-logo", "post-navigation-link",
)
_BLOCK_COMMENT_RE = re.compile(
    r"<!--\s*(/?)wp:([a-z0-9/_-]+)(\s+\{.*?\})?\s*(/?)-->", re.S)


def _block_attrs(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.strip())
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _attr_class(attrs: dict[str, Any], default: str = "") -> str:
    classes = [default] if default else []
    if isinstance(attrs.get("className"), str):
        classes.append(re.sub(r"[^A-Za-z0-9 _-]", "", attrs["className"]))
    return ' class="%s"' % " ".join(c for c in classes if c) if classes else ""


def _block_replacement(name: str, attrs: dict[str, Any], inner: str,
                       unsupported: set[str], manual: set[str]) -> str:
    """HTML/minijinja for a special block; inner is its original inner HTML."""
    level = attrs.get("level")
    level = level if isinstance(level, int) and 1 <= level <= 6 else None
    if name == "post-title":
        tag = f"h{level or 1}"
        title = "{{ post.title }}"
        if attrs.get("isLink"):
            title = f'<a href="/{{{{ post.slug }}}}">{title}</a>'
        return f"<{tag}{_attr_class(attrs)}>{title}</{tag}>"
    if name == "post-content":
        return f"<div{_attr_class(attrs, 'wp2rust-content')}>{{{{ post.content }}}}</div>"
    if name == "post-excerpt":
        return f"<div{_attr_class(attrs, 'wp2rust-excerpt')}>{{{{ post.excerpt }}}}</div>"
    if name == "site-title":
        tag = f"h{level}" if level else "p"
        return (f"<{tag}{_attr_class(attrs, 'wp2rust-site-title')}>"
                f'<a href="/">{{{{ site.title }}}}</a></{tag}>')
    if name == "site-tagline":
        return f"<p{_attr_class(attrs, 'wp2rust-tagline')}>{{{{ site.tagline }}}}</p>"
    if name == "site-logo":
        return ('{% if site.logo %}<a href="/"><img src="{{ site.logo }}" '
                'alt="{{ site.title }}"></a>{% endif %}')
    if name == "navigation":
        return MENU_HTML
    if name == "post-date":
        return f"<time{_attr_class(attrs)}>{{{{ post.date }}}}</time>"
    if name in ("post-author-name", "post-author"):
        return f"<span{_attr_class(attrs)}>{{{{ post.author }}}}</span>"
    if name == "post-featured-image":
        return FEATURED_IMAGE_HTML
    if name == "search":
        return SEARCH_FORM_HTML
    if name == "latest-posts":
        return ("<ul>{% for post in posts %}"
                '<li><a href="/{{ post.slug }}">{{ post.title }}</a></li>'
                "{% endfor %}</ul>")
    if name in ("comments", "post-comments-form"):
        return "{% if post.comments_open %}{% include \"comments.html\" %}{% endif %}"
    if name == "post-terms":
        taxonomy = str(attrs.get("term", attrs.get("taxonomy", "category")))
        return TAG_LINKS_HTML if "tag" in taxonomy else CATEGORY_LINKS_HTML
    if name == "read-more":
        label = re.sub(r"<[^>]+>", "", inner).strip() or "Read more"
        return f'<a href="/{{{{ post.slug }}}}">{_escape_literal(label)}</a>'
    if name == "separator":
        return "<hr>"
    if name == "spacer":
        height = re.sub(r"[^0-9a-z% .]", "", str(attrs.get("height", "2rem")))
        return f'<div style="height:{height}" aria-hidden="true"></div>'
    if name == "social-link":
        url = re.sub(r'["<>]', "", str(attrs.get("url", "#")))
        service = re.sub(r"[^A-Za-z0-9 -]", "", str(attrs.get("service", "link")))
        return f'<a href="{url}">{service}</a>'
    if name == "navigation-link":
        url = re.sub(r'["<>]', "", str(attrs.get("url", "#")))
        label = _escape_literal(str(attrs.get("label", "Link")))
        return f'<a href="{url}">{label}</a>'
    if name == "shortcode":
        tags = re.findall(r"\[([A-Za-z0-9_-]+)", inner)
        for tag in tags:
            unsupported.add(f"shortcode:{tag}")
        manual.add("Shortcode block content was dropped; rebuild it with a "
                   "RustyWP plugin or static HTML.")
        return ""
    if name == "query-no-results":
        manual.add("The query 'no results' block was dropped; empty listings "
                   "show no message until you add one.")
        return ""
    if name.startswith("query-pagination") or name == "post-navigation-link":
        unsupported.add(f"wp:{name}")
        manual.add("Pagination blocks were dropped; check listings with many posts.")
        return ""
    # pattern / categories / archives / tag-cloud / calendar / loginout / rss
    unsupported.add(f"wp:{name}")
    manual.add(f"The wp:{name} block has no RustyWP equivalent yet and was dropped.")
    return ""


def _convert_block_markup(content: str, theme_dir: Path, target: str,
                          unsupported: set[str], manual: set[str],
                          depth: int = 0) -> str:
    content = _protect_minijinja(content)

    # 1. Template parts: header/footer become parent includes (the caller
    #    may generate overrides); other parts are inlined.
    def replace_part(match: re.Match[str]) -> str:
        attrs = _block_attrs(match.group(1))
        slug = slugify(str(attrs.get("slug", "")), fallback="")
        if slug in ("header", "footer"):
            return '{%% include "%s.html" %%}' % slug
        if depth < 5:
            for folder in ("parts", "template-parts"):
                candidate = theme_dir / folder / f"{slug}.html"
                if slug and candidate.is_file() and not candidate.is_symlink() \
                        and _is_safe_child(theme_dir, candidate):
                    return _convert_block_markup(
                        _read_text(candidate), theme_dir, target,
                        unsupported, manual, depth + 1)
        unsupported.add(f"wp:template-part:{slug or 'unknown'}")
        manual.add(f"Template part '{slug}' was not found and was dropped.")
        return ""

    content = re.sub(
        r"<!--\s*wp:template-part(\s+\{.*?\})?\s*/-->", replace_part, content, flags=re.S)
    content = re.sub(
        r"<!--\s*wp:template-part(\s+\{.*?\})?\s*-->.*?<!--\s*/wp:template-part\s*-->",
        replace_part, content, flags=re.S)

    # 2. Paired special blocks, replaced wholesale.
    for name in _PAIRED_BLOCKS:
        pattern = re.compile(
            r"<!--\s*wp:" + re.escape(name) + r"(\s+\{.*?\})?\s*-->"
            r"(.*?)<!--\s*/wp:" + re.escape(name) + r"\s*-->", re.S)

        def replace_paired(match: re.Match[str], block_name: str = name) -> str:
            return _block_replacement(block_name, _block_attrs(match.group(1)),
                                      match.group(2), unsupported, manual)
        content = pattern.sub(replace_paired, content)

    # 3. Self-closing blocks.
    def replace_self_closing(match: re.Match[str]) -> str:
        name = match.group(2).removeprefix("core/")
        attrs = _block_attrs(match.group(3))
        if name in _STRIP_BLOCKS:
            return ""
        if name == "post-template":
            return "{% for post in posts %}{% endfor %}"
        return _block_replacement(name, attrs, "", unsupported, manual)

    content = re.sub(
        r"<!--\s*wp:([a-z0-9/_-]+)(\s+\{.*?\})?\s*/-->",
        lambda m: replace_self_closing(
            _SelfClosingMatch(m)), content, flags=re.S)

    # 4. Query loop: post-template wraps the per-post markup.
    content = re.sub(r"<!--\s*wp:post-template(\s+\{.*?\})?\s*-->",
                     "{% for post in posts %}", content, flags=re.S)
    content = re.sub(r"<!--\s*/wp:post-template\s*-->", "{% endfor %}", content)

    # 5. Strip remaining block comments, keeping inner HTML.
    def strip_comment(match: re.Match[str]) -> str:
        closing, raw_name = match.group(1), match.group(2)
        name = raw_name.removeprefix("core/")
        if not closing and name not in _STRIP_BLOCKS and name != "post-template":
            unsupported.add(f"wp:{raw_name}")
        return ""

    content = _BLOCK_COMMENT_RE.sub(strip_comment, content)

    # Block templates occasionally embed PHP (hybrid themes).
    if "<?php" in content or "<?=" in content:
        content = _PhpConverter(theme_dir, target, unsupported, manual).convert(content)
    return _balance_minijinja(content)


class _SelfClosingMatch:
    """Adapt a self-closing block regex match to _BLOCK_COMMENT_RE groups."""

    def __init__(self, match: re.Match[str]) -> None:
        self._match = match

    def group(self, index: int) -> Optional[str]:
        if index == 1:
            return ""
        if index == 2:
            return self._match.group(1)
        if index == 3:
            return self._match.group(2)
        return "/"


# ---------------------------------------------------------------------------
# style.css generation for block themes
# ---------------------------------------------------------------------------

def _css_from_theme_json(theme_dir: Path, manual: set[str]) -> Optional[str]:
    path = theme_dir / "theme.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(_read_text(path, cap=1024 * 1024))
    except ValueError:
        manual.add("theme.json could not be parsed; basic CSS was generated instead.")
        return None
    settings = data.get("settings", {}) if isinstance(data, dict) else {}
    lines = ["/* Generated by WP2Rust from theme.json. */", ":root {"]
    palette = settings.get("color", {}).get("palette", [])
    colours: dict[str, str] = {}
    if isinstance(palette, list):
        for entry in palette:
            if isinstance(entry, dict) and entry.get("slug") and entry.get("color"):
                slug = slugify(str(entry["slug"]))
                colour = re.sub(r"[^#A-Za-z0-9(),. %/-]", "", str(entry["color"]))
                colours[slug] = colour
                lines.append(f"  --wp--preset--color--{slug}: {colour};")
    font_families = settings.get("typography", {}).get("fontFamilies", [])
    font = ""
    if isinstance(font_families, list) and font_families:
        first = font_families[0]
        if isinstance(first, dict) and first.get("fontFamily"):
            font = re.sub(r"[;{}<>]", "", str(first["fontFamily"]))
            lines.append(f"  --wp--preset--font-family--{slugify(str(first.get('slug', 'body')))}: {font};")
    layout = settings.get("layout", {})
    content_size = re.sub(r"[^0-9a-z% .]", "", str(layout.get("contentSize", ""))) \
        if isinstance(layout, dict) else ""
    if content_size:
        lines.append(f"  --wp--style--global--content-size: {content_size};")
    lines.append("}")
    background = colours.get("background", colours.get("base", ""))
    text = colours.get("foreground", colours.get("contrast", colours.get("text", "")))
    accent = colours.get("primary", colours.get("accent", ""))
    body = ["body {", "  line-height: 1.6;", "  margin: 0;"]
    if font:
        body.append(f"  font-family: {font};")
    if background:
        body.append(f"  background: {background};")
    if text:
        body.append(f"  color: {text};")
    body.append("}")
    lines.extend(body)
    if accent:
        lines.append(f"a {{ color: {accent}; }}")
    if content_size:
        lines.append(f"main {{ max-width: {content_size}; margin: 0 auto; padding: 0 1rem; }}")
    lines.append("img { max-width: 100%; height: auto; }")
    lines.append(".wp-block-button__link, .wp-element-button { display: inline-block; "
                 "padding: 0.6em 1.2em; border-radius: 0.4em; text-decoration: none; }")
    lines.append(".wp2rust-nav ul { display: flex; gap: 1rem; list-style: none; padding: 0; }")
    manual.add("Block theme styles were approximated from theme.json colours; "
               "compare against the original and refine style.css.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------------

def _copy_assets(theme_dir: Path, out_theme: Path,
                 manual: set[str]) -> int:
    copied = 0
    total_bytes = 0
    used_destinations: set[Path] = set()
    for source in sorted(theme_dir.rglob("*")):
        relative = source.relative_to(theme_dir)
        if any(part in SKIP_DIRS or part.startswith(".") for part in relative.parts):
            continue
        if source.is_symlink() or not source.is_file():
            continue
        if source.suffix.lower() not in ASSET_EXTENSIONS:
            continue
        if relative == Path("style.css"):
            continue  # written separately at the theme root
        try:
            size = source.stat().st_size
        except OSError:
            continue
        if size > MAX_ASSET_BYTES:
            manual.add(f"Asset {relative.as_posix()} exceeds the "
                       f"{MAX_ASSET_BYTES // (1024 * 1024)} MB cap and was not copied.")
            continue
        if total_bytes + size > MAX_ASSETS_TOTAL_BYTES:
            manual.add("Asset size cap reached; remaining assets were not copied.")
            break
        dest_relative = relative
        if dest_relative.parts and dest_relative.parts[0] == "assets":
            dest_relative = Path(*dest_relative.parts[1:])
        if not dest_relative.parts:
            continue
        destination = out_theme / "assets" / dest_relative
        if destination in used_destinations:
            destination = destination.with_name(
                f"{relative.parent.name}-{destination.name}")
            manual.add(f"Asset name collision for {relative.as_posix()}; "
                       f"copied as {destination.name}.")
        if not _is_safe_child(out_theme, destination):
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(source, destination)
        except OSError:
            manual.add(f"Asset {relative.as_posix()} could not be copied.")
            continue
        used_destinations.add(destination)
        copied += 1
        total_bytes += size
    return copied


def _scan_functions_php(theme_dir: Path, manual: set[str]) -> None:
    functions = theme_dir / "functions.php"
    if not functions.is_file() or functions.is_symlink():
        return
    code = _read_text(functions)
    hooks = sorted(set(re.findall(
        r"\badd_(?:action|filter)\s*\(\s*['\"]([^'\"]+)['\"]", code)))
    enqueues = sorted(set(re.findall(
        r"\bwp_enqueue_(?:style|script)\s*\(\s*['\"]([^'\"]+)['\"]", code)))
    manual.add("functions.php logic is not converted automatically; review it "
               "and port anything still needed (hooks: "
               + (", ".join(hooks[:12]) if hooks else "none found") + ").")
    if enqueues:
        manual.add("Enqueued assets (" + ", ".join(enqueues[:12]) + ") are "
                   "copied to assets/ but not auto-loaded; link them from a "
                   "template or fold them into style.css.")
    if re.search(r"\bregister_sidebar\s*\(", code):
        manual.add("Widget areas registered in functions.php have no RustyWP "
                   "equivalent; rebuild that content in templates.")
    if re.search(r"\badd_theme_support\s*\(\s*['\"]custom-logo", code):
        manual.add("Set the site logo in RustyWP admin to replace the "
                   "WordPress custom-logo setting.")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def convert_theme(theme_dir: Path, out_dir: Path) -> dict[str, Any]:
    """Convert the WordPress theme at *theme_dir* into *out_dir*/<slug>/.

    Returns a report dict: {name, slug, type (classic|block), status,
    score (0-100), templates [{source, target, status, notes}],
    unsupported [str], assets_copied, manual_tasks [str]}.
    """
    theme_dir = Path(theme_dir)
    out_dir = Path(out_dir)
    if not theme_dir.is_dir():
        raise ValueError(f"theme directory does not exist: {theme_dir}")

    style_css = _read_text(theme_dir / "style.css") \
        if (theme_dir / "style.css").is_file() else ""
    header = parse_style_header(style_css)
    name = header.get("name") or theme_dir.name.replace("-", " ").title()
    slug = slugify(theme_dir.name)
    if slug in ("theme", "themes", "wp-content"):
        slug = slugify(name)
    if slug == "rusty":
        slug = "rusty-converted"

    block_template_dir = next(
        (theme_dir / folder for folder in ("templates", "block-templates")
         if (theme_dir / folder).is_dir()
         and any((theme_dir / folder).glob("*.html"))), None)
    theme_type = "block" if block_template_dir is not None else "classic"

    unsupported: set[str] = set()
    manual: set[str] = set()
    out_theme = out_dir / slug
    # Remove only previously generated output, never arbitrary user files.
    for generated in ("templates", "assets"):
        stale = out_theme / generated
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
    (out_theme / "templates").mkdir(parents=True, exist_ok=True)
    (out_theme / "assets").mkdir(parents=True, exist_ok=True)

    if header.get("template"):
        manual.add(f"This is a child theme of '{header['template']}'; the parent "
                   "theme's templates are not available, so missing templates "
                   "fall back to the RustyWP 'rusty' parent instead.")
    _scan_functions_php(theme_dir, manual)

    # -- style.css ---------------------------------------------------------
    css_body = re.sub(r"/\*.*?\*/", "", style_css, count=1, flags=re.S).strip()
    if theme_type == "block" and len(css_body) < 40:
        generated_css = _css_from_theme_json(theme_dir, manual) or BASIC_CSS
        final_css = (style_css.rstrip() + "\n\n" + generated_css) if style_css \
            else generated_css
    elif style_css:
        final_css = style_css if style_css.endswith("\n") else style_css + "\n"
        if "url(" in style_css:
            manual.add("style.css contains url() references; check they still "
                       "resolve (copied assets live under assets/).")
    else:
        final_css = BASIC_CSS
        manual.add("No style.css found in the source theme; basic CSS was generated.")
    (out_theme / "style.css").write_text(final_css, encoding="utf-8")

    # -- theme.toml ----------------------------------------------------------
    theme_toml = "\n".join([
        f"name = {_toml_string(name)}",
        f"version = {_toml_string(header.get('version') or '1.0.0')}",
        f"author = {_toml_string(header.get('author') or 'Unknown')}",
        f"description = {_toml_string(header.get('description') or f'Converted from the WordPress theme {name}.')}",
        'parent = "rusty"',
        "",
    ])
    (out_theme / "theme.toml").write_text(theme_toml, encoding="utf-8")

    # -- assets ---------------------------------------------------------------
    assets_copied = _copy_assets(theme_dir, out_theme, manual)

    # -- templates --------------------------------------------------------------
    templates_report: list[dict[str, str]] = []
    fallback_count = 0

    if theme_type == "block":
        assert block_template_dir is not None
        _convert_block_parts(theme_dir, block_template_dir, out_theme,
                             unsupported, manual, templates_report)
        sources = BLOCK_SOURCES
        source_root = block_template_dir
    else:
        sources = CLASSIC_SOURCES
        source_root = theme_dir

    for target in TARGETS:
        source_path: Optional[Path] = None
        for candidate_name in sources[target]:
            candidate = source_root / candidate_name
            if candidate.is_file() and not candidate.is_symlink():
                source_path = candidate
                break
        target_relative = f"templates/{target}.html"
        if source_path is None:
            (out_theme / target_relative).write_text(
                FALLBACK_TEMPLATES[target], encoding="utf-8")
            fallback_count += 1
            templates_report.append({
                "source": "", "target": target_relative, "status": "fallback",
                "notes": "No source template; generated fallback using RustyWP context.",
            })
            continue
        raw = _read_text(source_path)
        if theme_type == "block":
            converted = _convert_block_markup(raw, theme_dir, target,
                                              unsupported, manual)
        else:
            converted = _PhpConverter(theme_dir, target, unsupported, manual).convert(raw)
        converted = _rewrite_asset_urls(converted, manual)
        body = _strip_document_shell(converted)
        body = re.sub(r"{%\s*include\s+\"(?:header|footer)\.html\"\s*%}", "", body).strip()
        if not body:
            (out_theme / target_relative).write_text(
                FALLBACK_TEMPLATES[target], encoding="utf-8")
            fallback_count += 1
            templates_report.append({
                "source": source_path.relative_to(theme_dir).as_posix(),
                "target": target_relative, "status": "fallback",
                "notes": "Source produced no usable markup; generated fallback.",
            })
            continue
        (out_theme / target_relative).write_text(
            _balance_minijinja(_wrap_template(converted)), encoding="utf-8")
        templates_report.append({
            "source": source_path.relative_to(theme_dir).as_posix(),
            "target": target_relative, "status": "converted",
            "notes": "Converted from " + ("block markup." if theme_type == "block"
                                          else "PHP template tags."),
        })

    if theme_type == "classic" and (theme_dir / "header.php").is_file():
        manual.add("header.php/footer.php were not turned into header/footer "
                   "overrides; the parent 'rusty' header/footer render instead. "
                   "Compare the design and restyle via style.css or a custom "
                   "header.html if needed.")
    manual.add("Install the converted theme and visually check home, single, "
               "page, archive, search and 404 before switching the live site.")
    if unsupported:
        manual.add("Review unsupported items (" + ", ".join(sorted(unsupported)[:15])
                   + ") and port or drop each one deliberately.")

    score = 100
    score -= min(40, 3 * len(unsupported))
    score -= 5 * fallback_count
    if header.get("template"):
        score -= 10
    if not style_css:
        score -= 10
    score = max(0, min(100, score))
    status = "converted" if score >= 80 else \
        "converted-with-review" if score >= 50 else "manual-review"

    return {
        "name": name,
        "slug": slug,
        "type": theme_type,
        "status": status,
        "score": int(score),
        "templates": templates_report,
        "unsupported": sorted(unsupported),
        "assets_copied": assets_copied,
        "manual_tasks": sorted(manual),
    }


def _convert_block_parts(theme_dir: Path, block_template_dir: Path,
                         out_theme: Path, unsupported: set[str],
                         manual: set[str],
                         templates_report: list[dict[str, str]]) -> None:
    """Generate full-document header/footer overrides from block parts.

    The parent header is a complete document head; a bare part fragment
    cannot replace it, so the converted part is wrapped in a minimal head
    (title/meta/stylesheet) and <main> open/close to match the parent
    contract.
    """
    parts_dir = next((theme_dir / folder for folder in ("parts", "template-parts")
                      if (theme_dir / folder).is_dir()), None)
    if parts_dir is None:
        return
    header_part = parts_dir / "header.html"
    if header_part.is_file() and not header_part.is_symlink():
        converted = _convert_block_markup(_read_text(header_part), theme_dir,
                                          "home", unsupported, manual)
        converted = _rewrite_asset_urls(_strip_document_shell(converted), manual)
        document = (
            "<!doctype html>\n"
            '<html lang="{{ page_lang | default(\'en\') }}">\n<head>\n'
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>{% if seo and seo.title %}{{ seo.title }}{% else %}"
            "{{ page_title }} · {{ site.title }}{% endif %}</title>\n"
            '{% if seo and seo.description %}<meta name="description" '
            'content="{{ seo.description }}">{% elif site.tagline %}'
            '<meta name="description" content="{{ site.tagline }}">{% endif %}\n'
            '<link rel="alternate" type="application/rss+xml" '
            'title="{{ site.title }} RSS" href="/feed">\n'
            '<link rel="stylesheet" href="/theme-assets/style.css">\n'
            "<style>:root{--accent:{{ site.accent }}}</style>\n"
            "</head>\n<body>\n"
            + converted.strip() + "\n<main id=\"main\">\n"
        )
        (out_theme / "templates" / "header.html").write_text(document, encoding="utf-8")
        templates_report.append({
            "source": header_part.relative_to(theme_dir).as_posix(),
            "target": "templates/header.html", "status": "converted",
            "notes": "Block header part wrapped in a full document head.",
        })
    footer_part = parts_dir / "footer.html"
    if footer_part.is_file() and not footer_part.is_symlink():
        converted = _convert_block_markup(_read_text(footer_part), theme_dir,
                                          "home", unsupported, manual)
        converted = _rewrite_asset_urls(_strip_document_shell(converted), manual)
        document = ("</main>\n" + converted.strip() + "\n</body>\n</html>\n")
        (out_theme / "templates" / "footer.html").write_text(document, encoding="utf-8")
        templates_report.append({
            "source": footer_part.relative_to(theme_dir).as_posix(),
            "target": "templates/footer.html", "status": "converted",
            "notes": "Block footer part wrapped to close main/body/html.",
        })
