"""python -m pytest tests  (needs requirements.txt; makes no network calls)"""
import asyncio
import base64
import io
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

os.environ.update(AUTH_DISABLED="1", GOOGLE_DRIVE_API_KEY="SECRETKEY", ANTHROPIC_API_KEY="x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(sys.path[0])

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import access
import gdrive
import main
import publisher


@pytest.fixture
def friend(monkeypatch):
    monkeypatch.setattr(access, "is_admin", lambda e: False)
    monkeypatch.setattr(main, "_executor", ThreadPoolExecutor(2))   # the app closes its own on exit
    access._usage.clear()
    access._pending.clear()

    async def analyze(*a):
        return {"item": "Chair"}

    async def listing(*a):
        return "# Chair"
    monkeypatch.setattr(main, "analyze_item", analyze)
    monkeypatch.setattr(main, "generate_listing", listing)
    with TestClient(main.app) as c:
        yield c


def photo(fmt="JPEG"):
    b = io.BytesIO()
    Image.new("RGB", (64, 48), "navy").save(b, fmt)
    return b.getvalue()


def run(c, *files, **data):
    r = c.post("/process", files=[("images", (f"p{i}.jpg", f)) for i, f in enumerate(files)], data=data)
    if r.status_code != 200:
        return r.status_code, r.json()
    job = main._jobs[r.json()["job_id"]]
    deadline = time.time() + 20
    while job["step"] not in ("done", "error") and time.time() < deadline:
        c.get("/healthz")   # lets the app's event loop run
        time.sleep(0.02)
    c.get("/healthz")
    return 200, job


def test_ad_is_made_and_charged_until_the_limit(friend):
    for _ in range(3):
        code, job = run(friend, photo())
        assert job["step"] == "done"
    assert run(friend, photo()) == (429, {"error": "limit"})
    assert friend.get(f"/result/{job['result_id']}").status_code == 200
    assert friend.get(f"/alive/{job['result_id']}").json() == {"ok": True}
    assert friend.get("/alive/nope").json() == {"ok": False}


def test_iphone_photo_works_and_an_unreadable_one_is_reported(friend):
    _, job = run(friend, photo("HEIF"), b"not a photo")
    assert job["step"] == "done"
    assert "1 of 2 photos could not be read" in job["drive_error"]
    assert friend.get(f"/image/{job['result_id']}/0").headers["content-type"] == "image/jpeg"


def test_photos_are_put_in_the_order_the_model_gives(friend, monkeypatch):
    def shade(level):
        b = io.BytesIO()
        Image.new("RGB", (64 + level, 48), "navy").save(b, "JPEG")   # told apart by width
        return b.getvalue()
    seen = {}

    async def analyze(images, pdfs):
        seen["analyze"] = len(images)
        return {"item": "Car", "photo_order": [8, 3, 3, 99, "1"]}   # a repeat, two bad ones, the rest missing

    async def listing(info, images, *a):
        seen["listing"] = images
        return "# Car"
    monkeypatch.setattr(main, "analyze_item", analyze)
    monkeypatch.setattr(main, "generate_listing", listing)
    files = [shade(i) for i in range(1, 9)]
    files.insert(1, b"not a photo")   # left out, and must not shift the others
    _, job = run(friend, *files)
    ad = main._results[job["result_id"]]
    def widths(images):
        return [Image.open(io.BytesIO(i)).width - 64 for i in images]
    want = [8, 3, 1, 2, 4, 5, 6, 7]
    assert seen["analyze"] == 8
    assert widths(ad["images"]) == widths(ad["raw_images"]) == widths(ad["small_images"]) == want
    assert widths(base64.b64decode(i) for i in seen["listing"]) == want
    assert "photo_order" not in ad["item_info"]
    friend.post(f"/enhance/{job['result_id']}/bold")
    assert widths(ad["images"]) == want
    friend.post(f"/regenerate/{job['result_id']}", json={})
    assert widths(base64.b64decode(i) for i in seen["listing"]) == want


@pytest.mark.parametrize("order", [None, [], "3,1", {"a": 1}, [True, 0, -1]])
def test_a_useless_photo_order_changes_nothing(order):
    assert main._display_order(order, 3) == [0, 1, 2]


def test_failed_job_gives_the_ad_back(friend, monkeypatch):
    monkeypatch.setattr(main, "resize_for_analysis", None)
    async def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(main.asyncio, "gather", boom)
    _, job = run(friend, photo())
    assert job["step"] == "error"
    assert access.remaining("dev@localhost") == 3


def test_quota_service_down(friend, monkeypatch):
    monkeypatch.setattr(access, "QUOTA_URL", "http://quota.invalid")
    def down(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(access.httpx, "post", down)
    monkeypatch.setattr(access, "time", type("T", (), {"sleep": staticmethod(lambda s: None)}))
    assert friend.get("/").status_code == 200
    code, body = run(friend, photo())
    assert code == 503 and "try again" in body["error"]


@pytest.mark.parametrize("status", [400, 403, 404, 429, 500, None])
def test_drive_errors_never_show_the_key(monkeypatch, status):
    seen = []

    def handler(req):
        seen.append(req)
        if status is None:
            raise httpx.ConnectTimeout("slow", request=req)
        return httpx.Response(status)
    real = httpx.AsyncClient
    monkeypatch.setattr(gdrive.httpx, "AsyncClient",
                        lambda **k: real(transport=httpx.MockTransport(handler), **k))
    for url in ("https://drive.google.com/drive/folders/abc", "https://drive.google.com/file/d/abc/view"):
        with pytest.raises(ValueError) as e:
            asyncio.run(gdrive.fetch_files_from_drive(url))
        assert "SECRETKEY" not in str(e.value)
    assert all("SECRETKEY" not in str(r.url) and r.headers["x-goog-api-key"] == "SECRETKEY" for r in seen)


# ── Your ads ──────────────────────────────────────────────────────────────────

class FakeGitHub:
    """Just enough of GitHub's API: commits are full copies of the files."""

    def __init__(self, files):
        self.commits = [("c0", "start", files)]
        self.conflicts, self.new_tree, self.pending, self.lost_reply = 0, None, None, False

    def at(self, sha):
        return next(f for c, _, f in self.commits if c == sha)

    @property
    def files(self):
        return self.commits[-1][2]

    def __call__(self, req):
        p, m = req.url.path.split("/forsale/")[1], req.method
        body = json.loads(req.content) if req.content else {}
        head = self.commits[-1][0]
        if p == "contents/index.html":
            return self.ok({"content": self.b64(self.at(req.url.params["ref"])["index.html"])})
        if p == "commits":
            shas = [c for c, _, _ in self.commits]
            page = int(req.url.params["page"])
            return self.ok([{"sha": c, "commit": {"message": msg}, "parents": [{"sha": shas[i - 1]}] if i else []}
                            for i, (c, msg, _) in enumerate(self.commits)][::-1][(page - 1) * 100:page * 100])
        if (m, p) == ("GET", "git/ref/heads/main"):
            return self.ok({"object": {"sha": head}})
        if m == "GET" and p.startswith("git/commits/"):
            return self.ok({"tree": {"sha": p.split("/")[-1]}})
        if m == "GET" and p.startswith("git/trees/"):   # a blob's sha here is its content
            return self.ok({"tree": [{"path": f, "type": "blob", "sha": self.b64(v)}
                                     for f, v in self.at(p.split("/")[-1]).items()]})
        if p.startswith("git/blobs/"):
            return self.ok({"content": p[len("git/blobs/"):]})
        if (m, p) == ("POST", "git/blobs"):
            return self.ok({"sha": body["content"]})
        if (m, p) == ("POST", "git/trees"):
            self.new_tree = dict(self.at(body["base_tree"]))
            for e in body["tree"]:
                if "content" in e:
                    self.new_tree[e["path"]] = e["content"]
                elif e["sha"] is None:
                    del self.new_tree[e["path"]]
                else:
                    self.new_tree[e["path"]] = base64.b64decode(e["sha"]).decode()
            return self.ok({"sha": "tree"})
        if (m, p) == ("POST", "git/commits"):
            assert body["parents"] == [head]
            self.pending = body["message"]
            return self.ok({"sha": "new"})
        if (m, p) == ("PATCH", "git/refs/heads/main"):
            assert not body.get("force")
            if self.conflicts:
                self.conflicts -= 1
                return httpx.Response(422)
            self.commits.append(("new" if self.lost_reply else f"c{len(self.commits)}", self.pending, self.new_tree))
            if self.lost_reply:
                raise httpx.ReadTimeout("slow", request=req)
            return self.ok({})
        raise AssertionError(f"unexpected {m} {p}")

    ok = staticmethod(lambda data: httpx.Response(200, json=data))
    b64 = staticmethod(lambda text: base64.b64encode(text.encode()).decode())


@pytest.fixture
def forsale(monkeypatch):
    def card(slug, title):
        return publisher._render_index_card(slug, {"price": "5"}, f"# {title}")
    gh = FakeGitHub({
        "index.html": f"<main>\n      {card('car', 'A & B')}\n\n      {card('car-2', 'Two')}\n\n"
                      f"      {publisher._INDEX_MARKER}\n</main>",
        "css/style.css": "x",
        "items/car/index.html": "page", "items/car/images/hero.jpg": "photo",
        "items/car-2/index.html": "x",
    })
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    publisher._history.clear()
    main._results.clear()
    access._owners.clear()
    real = httpx.AsyncClient
    monkeypatch.setattr(publisher.httpx, "AsyncClient",
                        lambda **k: real(transport=httpx.MockTransport(gh), **k))
    return gh


def states():
    return {a["slug"]: a["active"] for a in asyncio.run(publisher.list_ads())}


def test_take_down_and_put_back(forsale):
    c = TestClient(main.app)
    before = dict(forsale.files)
    assert states() == {"car": True, "car-2": True}

    forsale.conflicts = 1   # someone else's commit lands first: retried
    assert c.delete("/listing/car").json() == {"ok": True}
    assert len(forsale.commits) == 2
    assert set(forsale.files) == {"index.html", "css/style.css", "items/car-2/index.html"}
    assert states() == {"car": False, "car-2": True}
    assert "Put back up" in c.get("/listing/car").text
    assert c.delete("/listing/car").status_code == 404

    assert c.put("/listing/car").json() == {"ok": True}
    assert states() == {"car": True, "car-2": True}
    assert {k: v for k, v in forsale.files.items() if k != "index.html"} == \
           {k: v for k, v in before.items() if k != "index.html"}
    assert forsale.files["index.html"].count('href="items/car/"') == 1
    assert "Take down" in c.get("/listing/car").text
    assert c.put("/listing/car").status_code == 404
    assert c.put("/listing/Bad_name").status_code == 404
    assert len(forsale.commits) == 3


def test_sidebar_shows_status_and_own_drafts(forsale):
    c = TestClient(main.app)
    c.delete("/listing/car")
    draft = {"item_info": {}, "images": [], "published": False}
    main._results["mine"] = {**draft, "listing_text": "# My draft", "email": "dev@localhost"}
    main._results["theirs"] = {**draft, "listing_text": "# Not mine", "email": "x@y"}
    main._results["done"] = {**draft, "listing_text": "# Published one", "email": "dev@localhost", "published": True}
    page = c.get("/sidebar?current=car").text
    assert "My draft" in page and "Not mine" not in page and "Published one" not in page
    assert page.index("Drafts") < page.index("Active") < page.index("Two") < page.index("Inactive") < page.index("A &amp; B")
    assert "&amp;amp;" not in page
    main._results.clear()


def test_friends_cannot_see_or_change_published_ads(forsale, monkeypatch):
    monkeypatch.setattr(access, "is_admin", lambda e: False)
    c = TestClient(main.app)
    assert "car" not in c.get("/sidebar").text
    for method, path in [("GET", "/listing/car"), ("DELETE", "/listing/car"), ("PUT", "/listing/car"),
                         ("GET", f"/listing-photo/{'a' * 40}/car/160")]:
        assert c.request(method, path).status_code == 403
    assert len(forsale.commits) == 1


def draft(rid, text="# Lamp for the reading corner today", **more):
    main._results[rid] = {"item_info": {"item": "Lamp"}, "images": [b"one", b"two"], "published": False,
                          "listing_text": text, "email": "dev@localhost", **more}


def test_publish_is_one_commit_and_never_replaces_another_ad(forsale):
    c = TestClient(main.app)
    draft("a"), draft("b", images=[b"x"])
    slug = "lamp-for-the-reading-corner"
    html = "<h1>Lamp for the reading corner today</h1><p>Nice lamp</p>"
    assert c.post("/deploy/a", json={"listing_html": html}).json()["url"].endswith(f"/items/{slug}/")
    assert len(forsale.commits) == 2
    page = forsale.files[f"items/{slug}/index.html"]
    assert "Nice lamp" in page and "<h1>" not in page   # the headline is the page's title already
    assert c.post("/deploy/b", json={}).json()["url"].endswith(f"/items/{slug}-2/")
    assert forsale.files[f"items/{slug}/images/hero.jpg"] == "one"

    # Publishing the same ad again updates it, and drops a photo it no longer has.
    main._results["a"]["images"] = [b"new"]
    assert c.post("/deploy/a", json={"listing_text": "# Different words now"}).json()["url"].endswith(f"/{slug}/")
    assert {k for k in forsale.files if k.startswith(f"items/{slug}/")} == \
           {f"items/{slug}/index.html", f"items/{slug}/images/hero.jpg"}
    assert forsale.files["index.html"].count(f'href="items/{slug}/"') == 1
    assert "Different words now" in forsale.files["index.html"]

    # An ad that was taken down keeps its address, so it can be put back.
    c.delete(f"/listing/{slug}-2")
    draft("d")
    assert c.post("/deploy/d", json={}).json()["url"].endswith(f"/{slug}-3/")


def test_publish_or_put_back_with_no_place_on_the_index_changes_nothing(forsale):
    c = TestClient(main.app)
    c.delete("/listing/car")
    files = {**forsale.files, "index.html": "<main>redesigned</main>"}
    forsale.commits.append(("hand", "edited by hand", files))
    draft("a")
    assert c.put("/listing/car").status_code == 502
    assert "no place" in c.post("/deploy/a", json={}).json()["error"]
    assert forsale.files == files and not main._results["a"]["published"]


def test_publish_whose_reply_is_lost_still_counts(forsale):
    draft("a")
    forsale.lost_reply = True
    assert "url" in TestClient(main.app).post("/deploy/a", json={}).json()
    assert main._results["a"]["published"]


def test_hand_edits_are_kept(forsale):
    c = TestClient(main.app)
    draft("a")
    new = {"at": 2, "listing_text": "# Edited", "listing_html": "<h1>Edited</h1></script>"}
    assert c.put("/draft/a", json=new).status_code == 200
    c.put("/draft/a", json={"at": 1, "listing_text": "# Old", "listing_html": "old"})   # arrives late
    assert "Edited" in c.get("/sidebar").text
    page = c.get("/result/a").text
    assert "Edited" in page and "Edited</h1></script>" not in page
    assert c.put("/draft/gone", json=new).status_code == 404


def test_friends_see_and_take_down_only_their_own_ads(forsale, monkeypatch):
    monkeypatch.setattr(access, "is_admin", lambda e: False)
    c = TestClient(main.app)
    draft("a")
    c.post("/deploy/a", json={})
    slug = "lamp-for-the-reading-corner"
    page = c.get("/sidebar").text
    assert slug in page and "car-2" not in page
    assert "Take down" in c.get(f"/listing/{slug}").text
    assert c.delete("/listing/car").status_code == 403
    assert c.delete(f"/listing/{slug}").json() == {"ok": True}
    page = c.get(f"/listing/{slug}").text
    assert "Inactive" in page and "Put back up" not in page
    assert c.put(f"/listing/{slug}").status_code == 403


def test_ad_page_when_github_is_down(forsale, monkeypatch):
    async def down():
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(publisher, "list_ads", down)
    r = TestClient(main.app).get("/listing/car")
    assert r.status_code == 503 and "could not be loaded" in r.text


def test_old_inactive_ads_stay_listed(forsale):
    c = TestClient(main.app)
    c.delete("/listing/car")
    forsale.commits += [(f"x{i}", "other", forsale.files) for i in range(250)]
    assert states() == {"car": False, "car-2": True}
    assert c.put("/listing/car").json() == {"ok": True}


def test_css_and_js_addresses_change_with_each_deploy():
    page = TestClient(main.app).get("/").text
    v = main.templates.env.globals["v"]
    assert f"/static/style.css?v={v}" in page and f"/static/app.js?v={v}" in page


def test_nothing_is_named_like_an_advert():
    """Ad blockers hide elements with names such as ad-item."""
    names = " ".join(re.findall(r'(?:class|id)="([^"]*)"', "".join(
        open(f"templates/{f}").read() for f in os.listdir("templates")))).split()
    assert names and not [n for n in names if re.match(r"ads?([-_A-Z]|$)", n)]
