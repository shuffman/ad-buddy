"""python -m pytest tests  (needs requirements.txt; makes no network calls)"""
import asyncio
import base64
import io
import json
import os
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


# ── Live ads ──────────────────────────────────────────────────────────────────

class FakeGitHub:
    """Just enough of GitHub's git API to take an ad down."""

    def __init__(self, files, conflicts=0):
        self.files, self.conflicts, self.commits, self.tree = files, conflicts, [], None

    def __call__(self, req):
        p, m = req.url.path.split("/forsale/")[1], req.method
        body = json.loads(req.content) if req.content else {}
        if p == "contents/index.html":
            return httpx.Response(200, json={"content": self.b64("index.html"), "sha": "index.html"})
        if p == "git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "head"}})
        if p == "git/commits/head":
            return httpx.Response(200, json={"tree": {"sha": "base"}})
        if p == "git/trees/base":
            return httpx.Response(200, json={"truncated": False, "tree": [
                {"path": f, "type": "blob", "sha": f} for f in self.files]})
        if p.startswith("git/blobs/"):
            return httpx.Response(200, json={"content": self.b64(p[len("git/blobs/"):])})
        if (m, p) == ("POST", "git/trees"):
            self.tree = body["tree"]
            return httpx.Response(201, json={"sha": "tree2"})
        if (m, p) == ("POST", "git/commits"):
            return httpx.Response(201, json={"sha": "commit2"})
        if (m, p) == ("PATCH", "git/refs/heads/main"):
            assert not body.get("force")
            if self.conflicts:
                self.conflicts -= 1
                return httpx.Response(422)
            self.commits.append("commit2")
            for c in self.tree:
                if "content" in c:
                    self.files[c["path"]] = c["content"]
                else:
                    del self.files[c["path"]]
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected {m} {p}")

    def b64(self, path):
        return base64.b64encode(self.files[path].encode()).decode()


@pytest.fixture
def forsale(monkeypatch):
    def card(slug, title):
        return publisher._render_index_card(slug, {"price": "5"}, f"# {title}")
    marker = "<!-- Copy the block above to add more listings -->"
    gh = FakeGitHub({
        "index.html": f"<main>\n      {card('car', 'A & B')}\n\n      {card('car-2', 'Two')}\n\n      {marker}\n</main>",
        "css/style.css": "x",
        "items/car/index.html": "x", "items/car/images/hero.jpg": "x",
        "items/car-2/index.html": "x",
    })
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    real = httpx.AsyncClient
    monkeypatch.setattr(publisher.httpx, "AsyncClient",
                        lambda **k: real(transport=httpx.MockTransport(gh), **k))
    return gh


def test_take_down_removes_only_that_ad_in_one_commit(forsale):
    c = TestClient(main.app)
    page = c.get("/ads").text
    assert "A &amp; B" in page and "&amp;amp;" not in page and page.index("Two") < page.index("A &amp; B")
    forsale.conflicts = 1   # someone else's commit lands first: retried
    assert c.delete("/ads/car").json() == {"ok": True}
    assert forsale.commits == ["commit2"]
    assert set(forsale.files) == {"index.html", "css/style.css", "items/car-2/index.html"}
    assert [a["slug"] for a in publisher.parse_cards(forsale.files["index.html"])] == ["car-2"]
    assert "Copy the block above" in forsale.files["index.html"]
    assert c.delete("/ads/car").status_code == 404
    assert c.delete("/ads/Bad_name").status_code == 400
    assert len(forsale.commits) == 1


def test_friends_cannot_see_or_take_down_ads(forsale, monkeypatch):
    monkeypatch.setattr(access, "is_admin", lambda e: False)
    c = TestClient(main.app)
    assert c.get("/ads").status_code == 403
    assert c.delete("/ads/car").status_code == 403
    assert "/ads" not in c.get("/").text
    assert not forsale.commits
