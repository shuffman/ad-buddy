"""python -m pytest tests  (needs requirements.txt; makes no network calls)"""
import asyncio
import io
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
