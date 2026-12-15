#!/usr/bin/env python3
"""Recipe to HA: RecipeTin Eats ingredients -> Home Assistant shopping list.

Flow: search a recipe by name (or paste its URL) -> pick a match -> review the
ingredients, untick what you already have, edit wording -> add the rest to a
Home Assistant to-do list.

Standard library only. Configure with environment variables:
  HA_URL          e.g. http://homeassistant.local:8123   (required)
  HA_TOKEN        long-lived access token                (required)
  HA_TODO_ENTITY  to-do entity, default todo.shopping_list
  PORT            default 8099
  DATA_DIR        where pantry.json lives, default ./data
  INCLUDE_QTY     1 to add "Mushrooms (400 g)", 0 for "Mushrooms"; default 1

As a Home Assistant add-on (app), it reads its options from /data/options.json,
talks to HA through the Supervisor with SUPERVISOR_TOKEN, and only accepts
requests from the Supervisor's ingress proxy.
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from fractions import Fraction
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE = "https://www.recipetineats.com"
ALLOWED_HOSTS = {"recipetineats.com", "www.recipetineats.com"}
USER_AGENT = "recipe-to-ha/1.0 (personal shopping list helper)"
DEFAULT_STAPLES = ["salt", "black pepper", "pepper", "water", "ice"]


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def http_get(url: str, timeout: float = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def is_recipe_url(text: str) -> bool:
    try:
        u = urllib.parse.urlparse(text.strip())
    except ValueError:
        return False
    return u.scheme in ("http", "https") and (u.hostname or "").lower() in ALLOWED_HOSTS


def search_recipes(query: str, limit: int = 6, getter=http_get) -> list[dict]:
    """Search RecipeTin Eats by name via the site's WordPress search API."""
    q = urllib.parse.urlencode({"search": query, "per_page": limit, "type": "post"})
    data = json.loads(getter(f"{SITE}/wp-json/wp/v2/search?{q}"))
    results = []
    for r in data:
        url = r.get("url", "")
        if is_recipe_url(url):
            results.append({"title": html.unescape(r.get("title", "")), "url": url})
    return results


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

@dataclass
class Ingredient:
    name: str
    amount: str = ""
    unit: str = ""
    notes: str = ""
    group: str = ""

    @property
    def qty(self) -> str:
        return " ".join(p for p in (self.amount, self.unit) if p).strip()


@dataclass
class Recipe:
    title: str
    url: str
    ingredients: list[Ingredient] = field(default_factory=list)


_FIELDS = ("amount", "unit", "name", "notes")


class _WPRMParser(HTMLParser):
    """Reads WP Recipe Maker ingredient markup (what RecipeTin Eats uses).

    <h2 class="wprm-recipe-name">Title</h2>
    <div class="wprm-recipe-ingredient-group">
      <h4 class="wprm-recipe-group-name">Sauce</h4>
      <ul class="wprm-recipe-ingredients">
        <li class="wprm-recipe-ingredient">
          <span class="wprm-recipe-ingredient-amount">400</span>
          <span class="wprm-recipe-ingredient-unit">g</span>
          <span class="wprm-recipe-ingredient-name">mushrooms</span>
          <span class="wprm-recipe-ingredient-notes">, sliced</span>
    """

    VOID = {"br", "img", "input", "meta", "link", "hr", "source", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str | None]] = []  # (tag, role)
        self.group = ""
        self.buf: dict[str, list[str]] = {}
        self.cur: dict | None = None
        self.items: list[Ingredient] = []
        self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        classes = (dict(attrs).get("class") or "").split()
        role = None
        if "wprm-recipe-name" in classes and not self.title and self.cur is None:
            role, self.buf["__title"] = "__title", []
        elif "wprm-recipe-group-name" in classes and self.cur is None:
            role, self.buf["__group"] = "__group", []
        elif tag == "li" and "wprm-recipe-ingredient" in classes:
            role = "__li"
            self.cur = {f: [] for f in _FIELDS}
            self.cur["seen"] = set()
        elif self.cur is not None:
            for f in _FIELDS:
                if f"wprm-recipe-ingredient-{f}" in classes:
                    # Only the first amount/unit span counts; later ones are conversions.
                    role = "__skip" if f in self.cur["seen"] else f
                    self.cur["seen"].add(f)
                    break
        self.stack.append((tag, role))

    def handle_endtag(self, tag):
        if tag in self.VOID or not any(t == tag for t, _ in self.stack):
            return
        while self.stack:
            t, role = self.stack.pop()
            self._close(role)
            if t == tag:
                break

    def _close(self, role):
        if role == "__title":
            self.title = " ".join("".join(self.buf.pop("__title", [])).split())
        elif role == "__group":
            self.group = " ".join("".join(self.buf.pop("__group", [])).split())
        elif role == "__li" and self.cur is not None:
            parts = {f: " ".join("".join(self.cur[f]).split()) for f in _FIELDS}
            parts["notes"] = parts["notes"].lstrip(", ").strip()
            if parts["name"]:
                self.items.append(Ingredient(group=self.group, **parts))
            self.cur = None

    def handle_data(self, data):
        roles = [r for _, r in self.stack if r]
        if "__title" in roles:
            self.buf["__title"].append(data)
        if "__group" in roles:
            self.buf["__group"].append(data)
        if self.cur is None:
            return
        for r in reversed(roles):
            if r == "__skip":
                return
            if r in _FIELDS:
                self.cur[r].append(data)
                return

    def close(self):
        super().close()
        while self.stack:
            self._close(self.stack.pop()[1])


class _JSONLDParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._in = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type", "").lower() == "application/ld+json":
            self._in, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "script" and self._in:
            self.blocks.append("".join(self._buf))
            self._in = False

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def _find_recipe_node(node):
    if isinstance(node, list):
        for n in node:
            r = _find_recipe_node(n)
            if r:
                return r
    elif isinstance(node, dict):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        if "Recipe" in types:
            return node
        for key in ("@graph", "mainEntity"):
            if key in node:
                r = _find_recipe_node(node[key])
                if r:
                    return r
    return None


_QTY_RE = re.compile(
    r"^\s*(?:about\s+)?[\d¼½¾⅓⅔⅛\s./-]+\s*"
    r"(?:(?:g|kg|ml|l|tsp|tbsp|cups?|oz|lb|cm|cloves?|pinch|handful)\b\.?\s*)?"
    r"(?:/\s*[\d¼½¾⅓⅔⅛\s./-]+\s*(?:g|kg|ml|l|oz|lb|cups?|tbsp|tsp)\b\.?\s*)?",
    re.IGNORECASE,
)


def _ingredient_from_text(text: str) -> Ingredient:
    text = " ".join(html.unescape(text).split())
    m = _QTY_RE.match(text)
    qty = m.group(0).strip() if m and m.group(0).strip() else ""
    rest = text[m.end():] if qty else text
    name, _, notes = rest.partition(",")
    return Ingredient(name=name.strip(), amount=qty, notes=notes.strip())


def parse_recipe(page_html: str, url: str = "") -> Recipe:
    wp = _WPRMParser()
    wp.feed(page_html)
    wp.close()
    title = wp.title
    items = wp.items
    if not items or not title:
        jp = _JSONLDParser()
        jp.feed(page_html)
        for block in jp.blocks:
            try:
                node = _find_recipe_node(json.loads(block))
            except json.JSONDecodeError:
                continue
            if node:
                title = title or html.unescape(str(node.get("name", "")))
                if not items:
                    items = [_ingredient_from_text(s) for s in node.get("recipeIngredient", []) if s]
                break
    return Recipe(title=title or url, url=url, ingredients=[i for i in items if i.name])


def fetch_recipe(url: str, getter=http_get) -> Recipe:
    if not is_recipe_url(url):
        raise ValueError("Only recipetineats.com links are supported")
    return parse_recipe(getter(url), url)


# --------------------------------------------------------------------------
# Shopping list items
# --------------------------------------------------------------------------

_DROP_WORDS = {"fresh", "large", "small", "medium", "finely", "chopped"}


def item_key(name: str) -> str:
    """Normalised name for de-duplicating and pantry matching."""
    s = name.lower()
    s = re.sub(r"\([^)]*\)", " ", s)          # drop "(cooking or kosher)"
    s = re.sub(r"\s*\(.*$", " ", s)           # unclosed paren
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    words = [w for w in s.split() if w not in _DROP_WORDS]
    words = [w[:-2] if w.endswith("oes") else
             w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]
    return " ".join(words)


_UNICODE_FRAC = {"¼": "1/4", "½": "1/2", "¾": "3/4", "⅓": "1/3", "⅔": "2/3", "⅛": "1/8"}


def _to_fraction(amount: str) -> Fraction | None:
    s = amount.strip()
    for k, v in _UNICODE_FRAC.items():
        s = s.replace(k, " " + v)
    try:
        return sum((Fraction(p) for p in s.split()), Fraction(0)) if s else None
    except (ValueError, ZeroDivisionError):
        return None


def _fmt_fraction(f: Fraction) -> str:
    whole, rem = divmod(f.numerator, f.denominator)
    if rem == 0:
        return str(whole)
    frac = f"{rem}/{f.denominator}"
    return f"{whole} {frac}" if whole else frac


def combine_qty(lines: list["Ingredient"]) -> str:
    """Sum quantities when every line shares a unit; otherwise list them."""
    qtys = [l for l in lines if l.qty]
    if not qtys:
        return ""
    units = {l.unit.lower() for l in qtys}
    nums = [_to_fraction(l.amount) for l in qtys]
    if len(qtys) > 1 and len(units) == 1 and all(n is not None for n in nums):
        return " ".join(p for p in (_fmt_fraction(sum(nums, Fraction(0))), qtys[0].unit) if p)
    return " + ".join(l.qty for l in qtys)


def shopping_name(name: str) -> str:
    s = re.sub(r"\([^)]*\)", "", name)
    s = re.sub(r"\s*\(.*$", "", s)
    s = " ".join(s.split()).strip(" ,")
    return s[:1].upper() + s[1:] if s else name


@dataclass
class ListItem:
    key: str
    text: str                    # what will be added
    lines: list[Ingredient]      # source lines (for display)
    have: bool = False           # pre-unticked
    reason: str = ""


def build_items(recipe: Recipe, pantry: set[str], on_list: set[str], include_qty=True) -> list[ListItem]:
    merged: dict[str, ListItem] = {}
    for ing in recipe.ingredients:
        key = item_key(ing.name) or ing.name.lower()
        if key in merged:
            merged[key].lines.append(ing)
        else:
            merged[key] = ListItem(key=key, text="", lines=[ing])
    for it in merged.values():
        name = shopping_name(it.lines[0].name)
        qty = combine_qty(it.lines)
        it.text = f"{name} ({qty})" if include_qty and qty else name
        if it.key in on_list:
            it.have, it.reason = True, "already on your list"
        elif it.key in pantry:
            it.have, it.reason = True, "you usually have this"
    return list(merged.values())


# --------------------------------------------------------------------------
# Home Assistant
# --------------------------------------------------------------------------

class HA:
    def __init__(self, base: str, token: str, entity: str):
        self.base, self.token, self.entity = base.rstrip("/"), token, entity

    def _post(self, path: str, body: dict, timeout=15):
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None

    def open_items(self) -> list[str]:
        data = self._post("/api/services/todo/get_items?return_response",
                          {"entity_id": self.entity, "status": "needs_action"})
        resp = (data or {}).get("service_response", {}).get(self.entity, {})
        return [i.get("summary", "") for i in resp.get("items", [])]

    def add_item(self, text: str):
        self._post("/api/services/todo/add_item", {"entity_id": self.entity, "item": text})


# --------------------------------------------------------------------------
# Pantry memory
# --------------------------------------------------------------------------

class Pantry:
    def __init__(self, path: str):
        self.path = path

    def load(self) -> set[str]:
        try:
            with open(self.path) as f:
                return set(json.load(f).get("staples", []))
        except FileNotFoundError:
            return {item_key(s) for s in DEFAULT_STAPLES}
        except (OSError, json.JSONDecodeError):
            return set()

    def save(self, keys: set[str]):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"staples": sorted(keys)}, f, indent=1)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# Web UI
# --------------------------------------------------------------------------

CSS = """
*{box-sizing:border-box}body{font:16px/1.4 system-ui,sans-serif;margin:0;padding:16px;max-width:640px;margin:auto;
color:#222;background:#fafafa}@media(prefers-color-scheme:dark){body{color:#eee;background:#111}
.card{background:#1c1c1c!important;border-color:#333!important}input[type=text]{background:#222;color:#eee;border-color:#444}}
h1{font-size:1.3em}h2{font-size:1em;margin:18px 0 6px;opacity:.7;text-transform:uppercase;letter-spacing:.04em}
form.search{display:flex;gap:8px}input[type=text]{flex:1;padding:10px;font-size:16px;border:1px solid #ccc;border-radius:8px}
button{padding:10px 16px;font-size:16px;border:0;border-radius:8px;background:#03a9f4;color:#fff}
.card{background:#fff;border:1px solid #e5e5e5;border-radius:10px;padding:10px 12px;margin:8px 0;display:block;color:inherit;text-decoration:none}
.row{display:flex;gap:10px;align-items:flex-start}.row input[type=checkbox]{width:22px;height:22px;margin-top:8px}
.row input[type=text]{padding:6px 8px}.src{font-size:.85em;opacity:.65;margin-top:2px}.why{font-size:.8em;color:#e67e22}
.bar{position:sticky;bottom:0;padding:12px 0;background:inherit;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.err{color:#c0392b}.ok{color:#27ae60}a{color:#03a9f4}
"""


def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>{body}</body></html>").encode()


def search_form(q: str = "") -> str:
    return (f"<form class=search action=search><input type=text name=q value='{html.escape(q, True)}' "
            f"placeholder='Recipe name, or a RecipeTin Eats link' autofocus><button>Find</button></form>")


class App:
    def __init__(self, ha: HA | None, pantry: Pantry, include_qty=True, getter=http_get):
        self.ha, self.pantry, self.include_qty, self.getter = ha, pantry, include_qty, getter

    # each handler returns (status, html_bytes)
    def home(self, _):
        return 200, page("Recipe to shopping list", "<h1>Recipe → shopping list</h1>" + search_form())

    def search(self, qs):
        q = (qs.get("q") or [""])[0].strip()
        if not q:
            return self.home(qs)
        if q.startswith("http"):
            if not is_recipe_url(q):
                return 400, page("Not supported", "<h1>Recipe → shopping list</h1>" + search_form(q) +
                                 "<p class=err>Only recipetineats.com links work.</p>")
            return self.recipe({"url": [q]})
        try:
            results = search_recipes(q, getter=self.getter)
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
            return 502, page("Search failed", search_form(q) + f"<p class=err>Search failed: {html.escape(str(e))}</p>")
        body = "<h1>Pick a recipe</h1>" + search_form(q)
        if not results:
            body += "<p>No matches. Try fewer words, or paste the recipe's link.</p>"
        for r in results:
            link = "recipe?" + urllib.parse.urlencode({"url": r["url"]})
            body += f"<a class=card href='{html.escape(link, True)}'><b>{html.escape(r['title'])}</b><div class=src>{html.escape(r['url'])}</div></a>"
        return 200, page("Pick a recipe", body)

    def recipe(self, qs):
        url = (qs.get("url") or [""])[0]
        try:
            rec = fetch_recipe(url, getter=self.getter)
        except ValueError as e:
            return 400, page("Error", search_form() + f"<p class=err>{html.escape(str(e))}</p>")
        except (urllib.error.URLError, OSError) as e:
            return 502, page("Error", search_form() + f"<p class=err>Couldn't load the recipe: {html.escape(str(e))}</p>")
        if not rec.ingredients:
            return 200, page("No ingredients", search_form() + "<p class=err>I couldn't find an ingredient list on that page.</p>")
        on_list, warn = set(), ""
        if self.ha:
            try:
                on_list = {item_key(shopping_name(s)) for s in self.ha.open_items()}
            except Exception as e:  # list check is a nicety, never a blocker
                warn = f"<p class=why>Couldn't read your current list ({html.escape(str(e))}), so items already on it aren't flagged.</p>"
        items = build_items(rec, self.pantry.load(), on_list, self.include_qty)
        body = [f"<h1>{html.escape(rec.title)}</h1>",
                "<p>Untick what you already have. You can edit any line before adding.</p>", warn,
                "<form method=post action=add>"]
        group = None
        for n, it in enumerate(items):
            g = it.lines[0].group
            if g != group:
                group = g
                body.append(f"<h2>{html.escape(g or 'Ingredients')}</h2>")
            src = "; ".join(" ".join(p for p in (l.qty, l.name) if p) + (f", {l.notes}" if l.notes else "") for l in it.lines)
            why = f"<div class=why>Unticked: {html.escape(it.reason)}</div>" if it.reason else ""
            body.append(
                f"<div class='card row'><input type=checkbox name=pick value={n} {'' if it.have else 'checked'}>"
                f"<div style='flex:1'><input type=text name=text{n} value='{html.escape(it.text, True)}' style='width:100%'>"
                f"<input type=hidden name=key{n} value='{html.escape(it.key, True)}'>"
                f"<div class=src>{html.escape(src)}</div>{why}</div></div>")
        body.append(f"<input type=hidden name=count value={len(items)}><input type=hidden name=title value='{html.escape(rec.title, True)}'>"
                    "<div class=bar><button>Add ticked to shopping list</button>"
                    "<label><input type=checkbox name=remember value=1> Remember unticked items as pantry staples</label></div></form>"
                    "<p><a href=./>Start again</a></p>")
        return 200, page(rec.title, "".join(body))

    def add(self, form):
        count = int((form.get("count") or ["0"])[0] or 0)
        picks = {int(p) for p in form.get("pick", []) if p.isdigit()}
        to_add, skipped = [], set()
        for n in range(count):
            text = (form.get(f"text{n}") or [""])[0].strip()
            key = (form.get(f"key{n}") or [""])[0]
            if n in picks and text:
                to_add.append(text)
            elif key:
                skipped.add(key)
        msg = []
        if (form.get("remember") or [""])[0] == "1" and skipped:
            self.pantry.save(self.pantry.load() | skipped)
            msg.append(f"<p>Remembered {len(skipped)} pantry item(s).</p>")
        if not self.ha:
            return 500, page("Not configured", "<p class=err>HA_URL and HA_TOKEN aren't set.</p>")
        added, failed = [], []
        for t in to_add:
            try:
                self.ha.add_item(t)
                added.append(t)
            except Exception as e:
                failed.append(f"{t} ({e})")
        out = [f"<h1>Added {len(added)} item(s)</h1>"]
        out += [f"<div class='card ok'>{html.escape(t)}</div>" for t in added]
        if failed:
            out.append("<p class=err>These didn't go through:</p>" + "".join(f"<div class=card>{html.escape(t)}</div>" for t in failed))
        out += msg
        out.append("<p><a href=./>Add another recipe</a></p>")
        return (200 if not failed else 502), page("Added", "".join(out))


def make_handler(app: App, only_from: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        def _allowed(self) -> bool:
            if only_from and self.client_address[0] != only_from:
                self._send(403, page("Forbidden", "<p>Open this from Home Assistant's sidebar.</p>"))
                return False
            return True

        def _send(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._allowed():
                return
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            route = {"/": app.home, "/search": app.search, "/recipe": app.recipe}.get(u.path)
            if u.path == "/health":
                return self._send(200, b"ok")
            self._send(*route(qs)) if route else self._send(404, page("Not found", "<p>Not found</p>"))

        def do_POST(self):
            if not self._allowed():
                return
            if urllib.parse.urlparse(self.path).path != "/add":
                return self._send(404, page("Not found", "<p>Not found</p>"))
            n = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True)
            self._send(*app.add(form))

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    return Handler


INGRESS_PROXY = "172.30.32.2"


def addon_options(path: str = "/data/options.json") -> dict | None:
    """Options set in the add-on's Configuration tab, or None outside HA."""
    if not os.environ.get("SUPERVISOR_TOKEN"):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def app_from_env() -> App:
    opts = addon_options()
    if opts is not None:  # running as a Home Assistant add-on
        ha = HA("http://supervisor/core", os.environ["SUPERVISOR_TOKEN"],
                opts.get("todo_entity") or "todo.shopping_list")
        return App(ha, Pantry("/data/pantry.json"), include_qty=bool(opts.get("include_quantities", True)))
    url, token = os.environ.get("HA_URL", ""), os.environ.get("HA_TOKEN", "")
    ha = HA(url, token, os.environ.get("HA_TODO_ENTITY", "todo.shopping_list")) if url and token else None
    pantry = Pantry(os.path.join(os.environ.get("DATA_DIR", "data"), "pantry.json"))
    return App(ha, pantry, include_qty=os.environ.get("INCLUDE_QTY", "1") != "0")


def check_ha() -> int:
    """`python app.py check-ha`: test the HA connection, token and list. Adds nothing."""
    url = os.environ.get("HA_URL", "").rstrip("/")
    token = os.environ.get("HA_TOKEN", "")
    entity = os.environ.get("HA_TODO_ENTITY", "todo.shopping_list")
    if not url or not token:
        print("HA_URL or HA_TOKEN isn't set. Load .env first:  set -a; . ./.env; set +a")
        return 1
    print(f"HA_URL={url}  entity={entity}")

    def get(path):
        req = urllib.request.Request(url + path, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or b"null")

    try:
        msg = get("/api/")
        print(f"1. Reached Home Assistant: {msg.get('message')}")
    except urllib.error.HTTPError as e:
        print(f"1. HA answered {e.code}." + (" The token was rejected: make a new long-lived token." if e.code == 401 else ""))
        return 1
    except (urllib.error.URLError, OSError) as e:
        print(f"1. Couldn't reach {url}: {getattr(e, 'reason', e)}")
        if ".local" in url:
            print("   .local names often don't resolve inside an LXC. Use HA's IP instead, e.g. http://192.168.1.50:8123")
        return 1
    try:
        st = get(f"/api/states/{entity}")
        print(f"2. Found {entity} ({st.get('attributes', {}).get('friendly_name', '')}), {st.get('state')} open item(s)")
    except urllib.error.HTTPError as e:
        print(f"2. {entity} wasn't found ({e.code}). To-do lists in your HA:")
        for s_ in get("/api/states"):
            if s_.get("entity_id", "").startswith("todo."):
                print(f"   {s_['entity_id']}  ({s_.get('attributes', {}).get('friendly_name', '')})")
        print("   Set HA_TODO_ENTITY in .env to one of these, then restart the service.")
        return 1
    try:
        items = HA(url, token, entity).open_items()
        print(f"3. Read the list: {len(items)} open item(s). Everything looks right.")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        print(f"3. Reading the list failed with {e.code}: {body}")
        if e.code == 400:
            print("   Your HA may be too old for todo.get_items over REST (needs 2024.8 or later).")
        return 1
    return 0


def cli(argv: list[str]) -> int:
    """`python app.py check <name or url>`: print what would be added, adds nothing."""
    target = " ".join(argv)
    if not is_recipe_url(target):
        results = search_recipes(target)
        for i, r in enumerate(results, 1):
            print(f"{i}. {r['title']}  {r['url']}")
        if not results:
            print("No matches")
            return 1
        target = results[0]["url"]
        print(f"\nUsing #1: {target}\n")
    rec = fetch_recipe(target)
    print(rec.title)
    for it in build_items(rec, {item_key(s) for s in DEFAULT_STAPLES}, set()):
        print(f"  [{' ' if it.have else 'x'}] {it.text}" + (f"   ({it.reason})" if it.reason else ""))
    return 0 if rec.ingredients else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check-ha":
        sys.exit(check_ha())
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        sys.exit(cli(sys.argv[2:]))
    port = int(os.environ.get("PORT", "8099"))
    app = app_from_env()
    if not app.ha:
        print("Warning: HA_URL / HA_TOKEN not set; adding to the list will fail.", file=sys.stderr)
    print(f"Listening on :{port}", file=sys.stderr)
    only_from = INGRESS_PROXY if os.environ.get("SUPERVISOR_TOKEN") else None
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(app, only_from)).serve_forever()
