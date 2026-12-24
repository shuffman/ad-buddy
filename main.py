import asyncio
import base64
import io
import json
import os
import re
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import List, Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

load_dotenv()

import access
from gdrive import fetch_files_from_drive
from image_processor import PRESETS, enhance_image, resize_for_analysis, thumbnail
import publisher
from publisher import deploy_listing, make_slug
from text_generator import analyze_item, generate_listing, refine_listing

_executor = ThreadPoolExecutor(max_workers=4)
_results: dict = {}
_jobs: dict = {}   # job_id → {step, detail, progress, result_id, error, drive_error}


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    _executor.shutdown(wait=False)


app = FastAPI(title="adbuddy", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")
# In every CSS and JS address, so a browser never uses a file from an older deploy.
templates.env.globals["v"] = os.environ.get("COMMIT") or str(int(time.time()))


# ── Auth: every route except /healthz needs a valid Cloudflare Access token ────

@app.middleware("http")
async def require_access(request: Request, call_next):
    if request.url.path == "/healthz":
        return await call_next(request)
    try:
        request.state.email = access.identify(request.headers.get("Cf-Access-Jwt-Assertion"))
    except access.AccessDenied as e:
        return PlainTextResponse(f"Forbidden: {e}", status_code=403)
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "commit": os.environ.get("COMMIT", "")}


# ── Pages ──────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    error = request.query_params.get("error", "")
    try:
        remaining = await asyncio.to_thread(access.remaining, request.state.email)
    except httpx.HTTPError:
        remaining = None   # show the page without the count; /process still checks it
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "error": error,
            "remaining": remaining,
            "daily_limit": access.FRIEND_DAILY_LIMIT,
        },
    )


@app.get("/result/{result_id}", response_class=HTMLResponse)
async def result_page(request: Request, result_id: str):
    data = _results.get(result_id)
    if not data:
        raise HTTPException(status_code=404, detail="Result not found or expired.")
    return templates.TemplateResponse(
        "result.html",
        {
            "request": request,
            "result_id": result_id,
            "image_count": len(data["images"]),
            "listing_text": data["listing_text"],
            "listing_html": data.get("listing_html"),
            "enhance_preset": data.get("enhance_preset", "standard"),
            "drive_error": data.get("drive_error"),
        },
    )


@app.get("/alive/{result_id}")
async def alive(result_id: str):
    """Asked by an open result page: keeps the container awake, and says when the ad is gone."""
    return JSONResponse({"ok": result_id in _results}, headers={"Cache-Control": "no-store"})


# ── Process: read uploads, start background job, return job_id ─────────────────

@app.post("/process")
async def process(
    request: Request,
    images: List[UploadFile] = File(default=[]),
    gdrive_url: str = Form(""),
    extra_info: str = Form(""),
):
    raw_images: list[bytes] = []
    raw_pdfs: list[bytes] = []

    for upload in images:
        if not upload.filename:
            continue
        raw = await upload.read()
        if not raw:
            continue
        if raw[:4] == b"%PDF" or upload.filename.lower().endswith(".pdf"):
            raw_pdfs.append(raw)
        else:
            raw_images.append(raw)

    # Need at least something to work with (uploaded files or a Drive URL)
    if not raw_images and not raw_pdfs and not gdrive_url.strip():
        return JSONResponse({"error": "no_files"}, status_code=400)

    email = request.state.email
    charge = access.new_charge()
    try:
        allowed = await asyncio.to_thread(access.try_consume, email, charge)
    except httpx.HTTPError:
        await asyncio.to_thread(access.refund, email, charge)   # it may have been counted
        return JSONResponse(
            {"error": "Could not check today's limit. Please try again in a minute."}, status_code=503)
    if not allowed:
        return JSONResponse({"error": "limit"}, status_code=429)

    job_id = str(uuid.uuid4())
    _jobs[job_id] = {
        "step": "queued",
        "detail": "Starting…",
        "progress": 0,
        "result_id": None,
        "error": None,
        "drive_error": None,
    }

    asyncio.create_task(
        _run_job(job_id, email, charge, raw_images, raw_pdfs, gdrive_url.strip(), extra_info.strip())
    )

    return JSONResponse({"job_id": job_id})


def _display_order(order, n: int) -> list[int]:
    """The model's 1-based photo order as indexes. Any photo it left out goes last, so none is lost."""
    picked = [i - 1 for i in order if type(i) is int and 1 <= i <= n] if isinstance(order, list) else []
    return list(dict.fromkeys(picked + list(range(n))))


# ── Background job ─────────────────────────────────────────────────────────────

async def _run_job(
    job_id: str,
    email: str,
    charge: str,
    raw_images: list[bytes],
    raw_pdfs: list[bytes],
    gdrive_url: str,
    extra_info: str,
) -> None:
    job = _jobs[job_id]
    loop = asyncio.get_event_loop()

    def status(step: str, detail: str, progress: int) -> None:
        job.update({"step": step, "detail": detail, "progress": progress})

    try:
        # ── 1. Download from Drive ──────────────────────────────────────────
        if gdrive_url:
            status("downloading", "Connecting to Google Drive…", 2)

            def on_progress(current: int, total: int) -> None:
                pct = int(current / total * 38)
                status(
                    "downloading",
                    f"Downloading {current} of {total} from Google Drive…",
                    2 + pct,
                )

            try:
                drive_imgs, drive_docs, _ = await fetch_files_from_drive(
                    gdrive_url, on_progress=on_progress
                )
                raw_images.extend(drive_imgs)
                raw_pdfs.extend(drive_docs)
            except ValueError as e:
                job["drive_error"] = str(e)

        if not raw_images and not raw_pdfs:
            job.update({
                "step": "error",
                "error": "No images or documents found. Check your Drive link or upload files directly.",
                "progress": 0,
            })
            await asyncio.to_thread(access.refund, email, charge)
            return

        # ── 2. Enhance images ───────────────────────────────────────────────
        n = len(raw_images)
        status("enhancing", f"Enhancing {n} photo{'s' if n != 1 else ''}…", 42)

        enhanced_results, resized_results = await asyncio.gather(
            asyncio.gather(
                *[loop.run_in_executor(_executor, enhance_image, r) for r in raw_images],
                return_exceptions=True,
            ),
            asyncio.gather(
                *[loop.run_in_executor(_executor, resize_for_analysis, r) for r in raw_images],
                return_exceptions=True,
            ),
        )

        photos = [p for p in zip(raw_images, enhanced_results, resized_results)
                  if isinstance(p[1], bytes) and isinstance(p[2], bytes)]
        unread = n - len(photos)
        if unread:
            note = f"{unread} of {n} photos could not be read and were left out."
            job["drive_error"] = " ".join(filter(None, [job["drive_error"], note]))

        # ── 3. Analyze ──────────────────────────────────────────────────────
        status("analyzing", "Analyzing item…", 62)

        img_b64_small = [base64.b64encode(small).decode() for _, _, small in photos]
        pdf_b64 = [base64.b64encode(r).decode() for r in raw_pdfs[:5]]

        try:
            item_info = await analyze_item(img_b64_small, pdf_b64 or None)
        except Exception:
            item_info = {}

        photos = [photos[i] for i in _display_order(item_info.pop("photo_order", None), len(photos))]
        raw_images, enhanced_images, small_images = ([p[k] for p in photos] for k in range(3))

        # ── 4. Generate listing ─────────────────────────────────────────────
        status("generating", "Writing your listing…", 78)

        img_b64_small = [base64.b64encode(r).decode() for r in small_images]
        try:
            listing_text = await generate_listing(
                item_info, img_b64_small, pdf_b64 or None, extra_info or None
            )
        except Exception as e:
            listing_text = f"*(Could not generate listing: {e})*"

        # ── 5. Store & finish ───────────────────────────────────────────────
        result_id = str(uuid.uuid4())
        _results[result_id] = {
            "item_info": item_info,
            "extra_info": extra_info,
            "raw_images": raw_images,
            "images": enhanced_images,
            "small_images": small_images,
            "pdfs": raw_pdfs,
            "listing_text": listing_text,
            "enhance_preset": "standard",
            "drive_error": job.get("drive_error"),
            "email": email,
            "published": False,
        }

        job.update({"step": "done", "detail": "Done!", "progress": 100, "result_id": result_id})
        await asyncio.to_thread(access.settle, email, charge)

    except Exception as e:
        job.update({"step": "error", "error": str(e), "progress": 0})
        await asyncio.to_thread(access.refund, email, charge)


# ── SSE progress stream ────────────────────────────────────────────────────────

@app.get("/progress/{job_id}")
async def progress_stream(job_id: str):
    async def generate():
        while True:
            job = _jobs.get(job_id)
            if not job:
                yield f"data: {json.dumps({'step': 'error', 'error': 'Job not found'})}\n\n"
                return
            yield f"data: {json.dumps(job)}\n\n"
            if job["step"] in ("done", "error"):
                return
            await asyncio.sleep(0.35)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ── Regenerate listing text ────────────────────────────────────────────────────

@app.post("/regenerate/{result_id}")
async def regenerate(result_id: str, request: Request):
    data = _results.get(result_id)
    if not data:
        return JSONResponse({"error": "Result not found."}, status_code=404)

    body: dict = {}
    try:
        body = await request.json()
    except Exception:
        pass

    # Prefer notes sent from the client (latest from the textarea),
    # fall back to what was submitted with the original form.
    extra_info = body.get("extra_info", "").strip() or data.get("extra_info") or None

    img_b64 = [base64.b64encode(img).decode() for img in data["small_images"]]
    pdf_b64 = [base64.b64encode(d).decode() for d in data.get("pdfs", [])[:5]]

    try:
        listing_text = await generate_listing(
            data["item_info"], img_b64, pdf_b64 or None, extra_info,
        )
        data["listing_text"] = listing_text
        data["listing_html"] = None
        return JSONResponse({"listing_text": listing_text})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Save hand edits ───────────────────────────────────────────────────────────

@app.put("/draft/{result_id}")
async def save_draft(result_id: str, request: Request):
    """Keep what was typed in the editor. `at` is the browser's clock: an older save never wins."""
    data = _results.get(result_id)
    if not data:
        return JSONResponse({"error": "This ad has expired."}, status_code=404)
    body = await request.json()
    if body["at"] > data.get("saved_at", 0):
        data.update(listing_text=body["listing_text"], listing_html=body["listing_html"], saved_at=body["at"])
    return JSONResponse({"ok": True})


# ── Refine listing with corrections ───────────────────────────────────────────

@app.post("/refine/{result_id}")
async def refine(result_id: str, request: Request):
    data = _results.get(result_id)
    if not data:
        return JSONResponse({"error": "Result not found."}, status_code=404)

    body: dict = {}
    try:
        body = await request.json()
    except Exception:
        pass

    correction = body.get("correction", "").strip()
    current_text = body.get("current_text", "").strip() or data["listing_text"]

    if not correction:
        return JSONResponse({"error": "No correction provided."}, status_code=400)

    try:
        refined = await refine_listing(current_text, correction)
        data["listing_text"] = refined
        data["listing_html"] = None
        return JSONResponse({"listing_text": refined})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Re-enhance with preset ─────────────────────────────────────────────────────

@app.post("/enhance/{result_id}/{preset}")
async def enhance_preset(result_id: str, preset: str):
    data = _results.get(result_id)
    if not data:
        return JSONResponse({"error": "Result not found."}, status_code=404)
    if preset not in PRESETS:
        return JSONResponse({"error": "Unknown preset."}, status_code=400)

    raw_images = data.get("raw_images", [])
    if not raw_images:
        return JSONResponse({"error": "Original images unavailable."}, status_code=400)

    loop = asyncio.get_event_loop()
    results = await asyncio.gather(
        *[loop.run_in_executor(_executor, enhance_image, r, preset) for r in raw_images],
        return_exceptions=True,
    )
    data["images"] = [r for r in results if isinstance(r, bytes)]
    data["enhance_preset"] = preset
    return JSONResponse({"ok": True})


# ── Serve images ───────────────────────────────────────────────────────────────

@app.get("/image/{result_id}/{index}")
async def serve_image(result_id: str, index: int, small: bool = False):
    data = _results.get(result_id)
    if not data or index < 0 or index >= len(data["images"]):
        raise HTTPException(status_code=404)
    if small:
        return Response(await asyncio.to_thread(thumbnail, data["images"][index], 160),
                        media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    return StreamingResponse(
        io.BytesIO(data["images"][index]),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/{result_id}/{index}")
async def download_image(result_id: str, index: int):
    data = _results.get(result_id)
    if not data or index < 0 or index >= len(data["images"]):
        raise HTTPException(status_code=404)
    return StreamingResponse(
        io.BytesIO(data["images"][index]),
        media_type="image/jpeg",
        headers={"Content-Disposition": f'attachment; filename="photo-{index + 1}.jpg"'},
    )


# ── Download zip ──────────────────────────────────────────────────────────────

@app.post("/download-zip/{result_id}")
async def download_zip(result_id: str, request: Request):
    data = _results.get(result_id)
    if not data:
        raise HTTPException(status_code=404)

    body: dict = {}
    try:
        body = await request.json()
    except Exception:
        pass

    listing_text = body.get("listing_text") or data["listing_text"]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, img_bytes in enumerate(data["images"]):
            zf.writestr(f"photos/photo-{i + 1}.jpg", img_bytes)
        zf.writestr("listing.txt", listing_text)
    buf.seek(0)

    filename = make_slug(data.get("item_info", {}), listing_text) + ".zip"

    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Deploy to forsale ──────────────────────────────────────────────────────────

@app.post("/deploy/{result_id}")
async def deploy(result_id: str, request: Request):
    data = _results.get(result_id)
    if not data:
        return JSONResponse({"error": "Result not found or expired."}, status_code=404)

    body: dict = {}
    try:
        body = await request.json()
    except Exception:
        pass

    listing_html = body.get("listing_html")
    listing_text = body.get("listing_text") or data["listing_text"]

    try:
        # One at a time per ad: a second click updates the ad instead of adding another.
        async with data.setdefault("publishing", asyncio.Lock()):
            slug = await deploy_listing(
                item_info=data["item_info"],
                enhanced_images=data["images"],
                listing_text=listing_text,
                listing_html=listing_html,
                slug=data.get("slug"),
            )
            first = not data.get("published")
            data.update(slug=slug, published=True)
        if first:
            await asyncio.to_thread(access.claim, slug, request.state.email)
        return JSONResponse({"url": publisher.public_url(slug)})
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": f"Deploy failed: {e}"}, status_code=500)


# ── Your ads: the sidebar, one ad's page, take down and put back ──────────────
#
# Admins see and change every published ad. Friends see the ones they published
# and can take those down; only an admin can put an ad back.

_photos: dict[tuple[str, str, int], bytes] = {}   # (commit, slug, width) → JPEG
_PHOTO_WIDTHS = (160, 1200)


async def _require_own(request: Request, slug: str) -> None:
    email = request.state.email
    if access.is_admin(email):
        return
    try:
        mine = await asyncio.to_thread(access.owned, email)
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="Your ads could not be checked. Try again in a minute.")
    if slug not in mine:
        raise HTTPException(status_code=403, detail="Only the person who published this ad can manage it.")


def _check_slug(slug: str) -> None:
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        raise HTTPException(status_code=404)


@app.get("/sidebar", response_class=HTMLResponse)
async def sidebar(request: Request, current: str = ""):
    email = request.state.email
    drafts = [
        {"id": rid, "title": publisher._title(d["item_info"], d["listing_text"]), "photo": bool(d["images"])}
        for rid, d in reversed(_results.items())
        if d.get("email") == email and not d.get("published")
    ]
    ads, error = [], False
    try:
        mine = None if access.is_admin(email) else await asyncio.to_thread(access.owned, email)
        if mine is None or mine:
            ads = [a for a in await publisher.list_ads() if mine is None or a["slug"] in mine]
    except (httpx.HTTPError, ValueError):
        error = True
    return templates.TemplateResponse(
        "_sidebar.html",
        {"request": request, "drafts": drafts, "ads": ads, "error": error, "current": current},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/ads")
async def ads_index():
    return RedirectResponse("/")


@app.get("/listing/{slug}", response_class=HTMLResponse)
async def ad_page(request: Request, slug: str):
    _check_slug(slug)
    await _require_own(request, slug)
    try:
        ads = await publisher.list_ads()
    except (httpx.HTTPError, ValueError):
        ads = None
    ad = next((a for a in ads or [] if a["slug"] == slug), None)
    if ads is not None and not ad:
        raise HTTPException(status_code=404, detail="There is no ad with that name.")
    return templates.TemplateResponse(
        "listing.html",
        {"request": request, "ad": ad, "current": slug, "admin": access.is_admin(request.state.email)},
        status_code=200 if ad else 503, headers={"Cache-Control": "no-store"})


@app.get("/listing-photo/{commit}/{slug}/{width}")
async def ad_photo(request: Request, commit: str, slug: str, width: int):
    _check_slug(slug)
    await _require_own(request, slug)
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or width not in _PHOTO_WIDTHS:
        raise HTTPException(status_code=404)
    key = (commit, slug, width)
    if key not in _photos:
        try:
            raw = await publisher.fetch_photo(commit, slug)
        except httpx.HTTPError:
            raise HTTPException(status_code=502)
        if raw is None:
            raise HTTPException(status_code=404)
        if len(_photos) >= 200:
            _photos.pop(next(iter(_photos)))
        _photos[key] = await asyncio.to_thread(thumbnail, raw, width)
    return Response(_photos[key], media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


# DELETE and PUT, not POST: a browser will not send them from another site.
@app.delete("/listing/{slug}")
async def delete_ad(request: Request, slug: str):
    return await _change_ad(request, slug, publisher.take_down, "That ad is already down.")


@app.put("/listing/{slug}")
async def restore_ad(request: Request, slug: str):
    if not access.is_admin(request.state.email):
        raise HTTPException(status_code=403, detail="Only the site owner can put an ad back up.")
    return await _change_ad(request, slug, publisher.put_back, "That ad is already up, or no longer exists.")


async def _change_ad(request: Request, slug: str, change, nothing: str):
    _check_slug(slug)
    await _require_own(request, slug)
    try:
        done = await change(slug)
    except Exception as e:
        return JSONResponse({"error": f"GitHub did not accept the change: {e}"}, status_code=502)
    if not done:
        return JSONResponse({"error": nothing}, status_code=404)
    return JSONResponse({"ok": True})


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
