"""Run: python3 -m unittest discover -s tests   (from the recipe-to-ha folder)"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import app  # noqa: E402

FIX = os.path.join(HERE, "fixtures")
CHASSEUR_URL = "https://www.recipetineats.com/chicken-chasseur/"


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


def fake_getter(url):
    if "/wp-json/wp/v2/search" in url:
        return fixture("search_chicken_chasseur.json")
    if url == CHASSEUR_URL:
        return fixture("wprm_sample.html")
    if url.endswith("/beef-ragu/"):
        return fixture("jsonld_only.html")
    raise AssertionError("unexpected fetch " + url)


class FakeHA:
    """Stand-in for Home Assistant's REST API."""

    def __init__(self, existing=(), token="test-token", fail_get=False):
        self.calls, self.items = [], list(existing)
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append((self.path, body, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != f"Bearer {token}":
                    self.send_response(401); self.end_headers(); return
                if self.path.startswith("/api/services/todo/get_items"):
                    if fail_get:
                        self.send_response(500); self.end_headers(); return
                    resp = {"changed_states": [], "service_response": {body["entity_id"]: {
                        "items": [{"summary": s, "uid": str(i), "status": "needs_action"} for i, s in enumerate(outer.items)]}}}
                elif self.path == "/api/services/todo/add_item":
                    outer.items.append(body["item"])
                    resp = []
                else:
                    self.send_response(404); self.end_headers(); return
                data = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()


class ParseTests(unittest.TestCase):
    def test_wprm_card_groups_and_fields(self):
        r = app.parse_recipe(fixture("wprm_sample.html"), CHASSEUR_URL)
        self.assertEqual(r.title, "Chicken Chasseur")
        names = [i.name for i in r.ingredients]
        self.assertIn("white mushrooms", names)
        self.assertNotIn("noise", names)
        mush = next(i for i in r.ingredients if i.name == "white mushrooms")
        self.assertEqual((mush.amount, mush.unit, mush.notes, mush.group), ("400", "g", "sliced", "Sauce Chasseur"))
        butter = r.ingredients[5]
        self.assertEqual((butter.amount, butter.unit), ("30", "g"))  # second unit system ignored
        self.assertEqual(r.ingredients[-1].group, "For serving")

    def test_jsonld_fallback(self):
        r = app.parse_recipe(fixture("jsonld_only.html"), "u")
        self.assertEqual(r.title, "Beef Ragu & Pappardelle")
        texts = [it.text for it in app.build_items(r, set(), set())]
        self.assertIn("Beef chuck (1.5 kg / 3 lb)", texts)
        self.assertIn("Carrot (1)", texts)
        self.assertIn("Red wine (1 cup)", texts)

    def test_merging_and_pretick(self):
        r = app.parse_recipe(fixture("wprm_sample.html"), CHASSEUR_URL)
        items = app.build_items(r, {app.item_key("salt")}, {app.item_key("Plain flour")})
        by = {it.key: it for it in items}
        self.assertEqual(by["salt"].text, "Salt (1 1/2 tsp)")
        self.assertTrue(by["salt"].have)
        self.assertEqual(by["unsalted butter"].text, "Unsalted butter (60 g)")
        self.assertTrue(by["plain flour"].have)
        self.assertEqual(by["plain flour"].reason, "already on your list")
        self.assertFalse(by["white mushroom"].have)
        self.assertEqual(by["creamy mashed potato"].text, "Creamy mashed potato")
        self.assertEqual(by["bone in skin on chicken thigh"].text, "Bone-in, skin-on chicken thighs (4)")

    def test_without_quantities(self):
        r = app.parse_recipe(fixture("wprm_sample.html"), CHASSEUR_URL)
        self.assertIn("White mushrooms", [i.text for i in app.build_items(r, set(), set(), include_qty=False)])

    def test_search_filters_and_unescapes(self):
        res = app.search_recipes("chicken chasseur", getter=fake_getter)
        self.assertEqual(res[0]["title"], "Chicken Chasseur – JB’s debut recipe!")
        self.assertEqual(len(res), 3)  # off-site result dropped

    def test_only_recipetineats_urls(self):
        with self.assertRaises(ValueError):
            app.fetch_recipe("https://evil.example.com/x", getter=fake_getter)
        self.assertTrue(app.is_recipe_url("https://recipetineats.com/x/"))


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.ha = FakeHA(existing=["Plain flour"])
        self.tmp = tempfile.TemporaryDirectory()
        self.pantry = app.Pantry(os.path.join(self.tmp.name, "pantry.json"))
        a = app.App(app.HA(self.ha.url, "test-token", "todo.shopping_list"), self.pantry, getter=fake_getter)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(a))
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.ha.stop(); self.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return r.read().decode()

    def post(self, form):
        data = urllib.parse.urlencode(form, doseq=True).encode()
        with urllib.request.urlopen(urllib.request.Request(self.base + "/add", data=data)) as r:
            return r.read().decode()

    def test_name_search_pick_review_add(self):
        page = self.get("/search?q=chicken+chasseur")
        self.assertIn("Pick a recipe", page)
        self.assertIn("href='recipe?url=https%3A%2F%2Fwww.recipetineats.com%2Fchicken-chasseur%2F'", page)

        page = self.get("/recipe?url=" + urllib.parse.quote(CHASSEUR_URL, safe=""))
        self.assertIn("Untick what you already have", page)
        self.assertIn("Unticked: already on your list", page)   # plain flour
        self.assertIn("Unticked: you usually have this", page)  # salt (default staple)
        self.assertEqual(self.ha.calls[0][0], "/api/services/todo/get_items?return_response")
        self.assertEqual(self.ha.calls[0][2], "Bearer test-token")

        # Simulate the review: keep mushrooms (edited) and onions, untick the rest.
        r = app.parse_recipe(fixture("wprm_sample.html"), CHASSEUR_URL)
        items = app.build_items(r, set(), set())
        form = {"count": str(len(items)), "remember": "1"}
        for n, it in enumerate(items):
            form[f"text{n}"] = it.text
            form[f"key{n}"] = it.key
        m = next(n for n, it in enumerate(items) if it.key == "white mushroom")
        o = next(n for n, it in enumerate(items) if it.key == "brown onion")
        form[f"text{m}"] = "Mushrooms, 400 g"
        form["pick"] = [str(m), str(o)]
        out = self.post(form)
        self.assertIn("Added 2 item(s)", out)
        self.assertEqual(self.ha.items, ["Plain flour", "Mushrooms, 400 g", "Brown onions (2)"])
        self.assertIn("unsalted butter", self.pantry.load())   # remembered as staple

        # Next time butter starts unticked.
        page = self.get("/recipe?url=" + urllib.parse.quote(CHASSEUR_URL, safe=""))
        self.assertGreaterEqual(page.count("you usually have this"), 2)

    def test_pasted_url_goes_straight_to_review(self):
        page = self.get("/search?q=" + urllib.parse.quote(CHASSEUR_URL, safe=""))
        self.assertIn("Untick what you already have", page)

    def test_nothing_added_without_submit(self):
        self.get("/recipe?url=" + urllib.parse.quote(CHASSEUR_URL, safe=""))
        self.assertFalse(any(c[0].endswith("add_item") for c in self.ha.calls))

    def test_list_check_failure_does_not_block(self):
        self.ha.stop()
        bad = FakeHA(fail_get=True)
        a = app.App(app.HA(bad.url, "test-token", "todo.shopping_list"), self.pantry, getter=fake_getter)
        status, body = a.recipe({"url": [CHASSEUR_URL]})
        self.assertEqual(status, 200)
        self.assertIn(b"Couldn't read your current list", body)
        bad.stop()
        self.ha = FakeHA()  # so tearDown can stop something

    def test_wrong_token_reports_failure(self):
        a = app.App(app.HA(self.ha.url, "wrong", "todo.shopping_list"), self.pantry, getter=fake_getter)
        status, body = a.add({"count": ["1"], "text0": ["Eggs"], "key0": ["egg"], "pick": ["0"]})
        self.assertEqual(status, 502)
        self.assertIn(b"didn't go through", body)


class AddonTests(unittest.TestCase):
    """Behaviour when running as a Home Assistant add-on behind ingress."""

    def test_pages_use_only_relative_links(self):
        import re
        a = app.App(None, app.Pantry(os.devnull + "/none.json"), getter=fake_getter)
        pages = [a.home({})[1], a.search({"q": ["chicken chasseur"]})[1], a.recipe({"url": [CHASSEUR_URL]})[1],
                 a.add({"count": ["0"]})[1]]
        for body in pages:
            links = re.findall(r"(?:href|action|src)=['\"]?([^'\" >]+)", body.decode())
            for link in links:
                self.assertFalse(link.startswith("/"), f"absolute link {link} breaks under ingress")

    def test_options_and_supervisor_api(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "options.json")
            with open(p, "w") as f:
                json.dump({"todo_entity": "todo.groceries", "include_quantities": False}, f)
            os.environ["SUPERVISOR_TOKEN"] = "sup-token"
            try:
                self.assertEqual(app.addon_options(p)["todo_entity"], "todo.groceries")
                real = app.addon_options
                app.addon_options = lambda path=p: real(path)
                a = app.app_from_env()
            finally:
                app.addon_options = real
                del os.environ["SUPERVISOR_TOKEN"]
            self.assertEqual(a.ha.base, "http://supervisor/core")
            self.assertEqual(a.ha.token, "sup-token")
            self.assertEqual(a.ha.entity, "todo.groceries")
            self.assertFalse(a.include_qty)
        self.assertIsNone(app.addon_options("/nonexistent"))  # no SUPERVISOR_TOKEN -> not an add-on

    def test_rejects_requests_not_from_ingress(self):
        a = app.App(None, app.Pantry(os.devnull + "/none.json"), getter=fake_getter)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(a, only_from="172.30.32.2"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/")
            self.assertEqual(cm.exception.code, 403)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
