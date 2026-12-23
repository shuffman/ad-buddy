"""
Publish for-sale listings to the shuffman/forsale GitHub Pages repo, and take them down.
"""

import asyncio
import base64
import html
import os
import re
from datetime import datetime
from urllib.parse import quote

import httpx

GITHUB_API = "https://api.github.com"
FORSALE_REPO = "shuffman/forsale"
FORSALE_BRANCH = "main"
PAGES_BASE = "https://shuffman.github.io/forsale"
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "shuffman@gmail.com")


# ── GitHub helpers ─────────────────────────────────────────────────────────────

def _gh_headers() -> dict:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ValueError(
            "GITHUB_TOKEN is not set. "
            "In worker/, run: npx wrangler secret put GITHUB_TOKEN"
        )
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


# ── Entry point ────────────────────────────────────────────────────────────────

async def deploy_listing(
    item_info: dict,
    enhanced_images: list[bytes],
    listing_text: str,
    listing_html: str | None = None,
    slug: str | None = None,
) -> str:
    """
    Publish an ad in one commit, so it is either fully public or not at all.
    Returns its slug. Pass the slug of an ad published earlier to replace it;
    otherwise the ad gets one that no other ad has used.
    """
    wanted = make_slug(item_info, listing_text)
    taken = set() if slug else {ad["slug"] for ad in await list_ads()}   # inactive ones too
    used = slug

    async with httpx.AsyncClient(headers=_gh_headers(), timeout=120) as client:
        photos = {}
        for i, img in enumerate(enhanced_images):
            blob = await _call(client, "POST", "git/blobs", json={
                "content": base64.b64encode(img).decode(), "encoding": "base64"})
            photos["images/" + ("hero.jpg" if i == 0 else f"photo-{i}.jpg")] = blob["sha"]

        def change(files: dict, index: str) -> list[dict]:
            nonlocal used
            used = slug or _free_slug(wanted, taken | {p.split("/")[1] for p in files if p.startswith("items/")})
            folder = f"items/{used}/"
            page = _render_listing_page(used, item_info, listing_text, len(photos), listing_html)
            card = _render_index_card(used, item_info, listing_text)
            old = next((m.group(0) for m in _CARD.finditer(index) if m.group(1) == used), None)
            updated = index.replace(old.strip(), card) if old else _add_card(index, card)
            new = {f"{folder}{name}": sha for name, sha in photos.items()}
            return [_entry(p, sha=None) for p in files
                    if p.startswith(folder) and p not in new and p != f"{folder}index.html"] \
                + [_entry(p, sha=sha) for p, sha in new.items()] \
                + [_entry(f"{folder}index.html", content=page), _entry("index.html", content=updated)]

        await _commit(client, f"ad-buddy: publish {wanted}", change)
    return used


def public_url(slug: str) -> str:
    return f"{PAGES_BASE}/items/{slug}/"


def _free_slug(wanted: str, taken: set[str]) -> str:
    slug, n = wanted, 2
    while slug in taken:
        slug, n = f"{wanted}-{n}", n + 1
    return slug


# ── Your ads: list, take down, put back ───────────────────────────────────────
#
# forsale's git history is the record: an ad with a card on the index is active,
# and one removed by a "take down" commit is inactive and can be restored from
# that commit's parent.

_CARD = re.compile(r'[ \t]*<a href="items/([a-z0-9-]+)/" class="listing-card">.*?</a>[ \t]*\n*', re.S)
_INDEX_MARKER = "<!-- Copy the block above to add more listings -->"
_TAKE_DOWN = "ad-buddy: take down "

_history: dict[str, list[dict]] = {}   # commit → the ads on its index; never changes


def parse_cards(index_html: str) -> list[dict]:
    """The ads on a forsale index page, newest first."""
    ads = []
    for m in _CARD.finditer(index_html):
        def text(cls: str) -> str:
            t = re.search(rf'class="{cls}">(.*?)</', m.group(0), re.S)
            return html.unescape(t.group(1)).strip() if t else ""
        ads.append({
            "slug": m.group(1),
            "title": text("card-title") or m.group(1),
            "price": text("card-badge"),
            "subtitle": text("card-subtitle"),
            "excerpt": text("card-excerpt"),
            "url": public_url(m.group(1)),
        })
    return ads[::-1]


async def _call(client: httpx.AsyncClient, method: str, path: str, **kw):
    r = await client.request(method, f"{GITHUB_API}/repos/{FORSALE_REPO}/{path}", **kw)
    r.raise_for_status()
    return r.json()


async def _ads_at(client: httpx.AsyncClient, commit: str) -> list[dict]:
    if commit not in _history:
        data = await _call(client, "GET", "contents/index.html", params={"ref": commit})
        _history[commit] = parse_cards(base64.b64decode(data["content"]).decode("utf-8"))
    return _history[commit]


async def _index_log(client: httpx.AsyncClient) -> list[dict]:
    """Every commit that touched the index, newest first."""
    log, page = [], 1
    while True:
        batch = await _call(client, "GET", "commits", params={
            "sha": FORSALE_BRANCH, "path": "index.html", "per_page": 100, "page": page})
        log += batch
        if len(batch) < 100:
            return log
        page += 1


async def list_ads() -> list[dict]:
    """Active ads, then inactive ones, each with the commit that holds its files."""
    async with httpx.AsyncClient(headers=_gh_headers(), timeout=30) as client:
        ref, log = await asyncio.gather(
            _call(client, "GET", f"git/ref/heads/{FORSALE_BRANCH}"),
            _index_log(client),
        )
        head = ref["object"]["sha"]
        ads = [{**ad, "active": True, "commit": head} for ad in await _ads_at(client, head)]
        seen = {ad["slug"] for ad in ads}
        for c in log:   # newest first
            subject = c["commit"]["message"].split("\n")[0]
            slug = subject.removeprefix(_TAKE_DOWN)
            if slug == subject or slug in seen or not c["parents"]:
                continue
            parent = c["parents"][0]["sha"]
            ad = next((a for a in await _ads_at(client, parent) if a["slug"] == slug), None)
            if ad:
                seen.add(slug)
                ads.append({**ad, "active": False, "commit": parent})
    return ads


async def fetch_photo(commit: str, slug: str) -> bytes | None:
    """An ad's main photo as of a commit, or None if it has none."""
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(
            f"https://raw.githubusercontent.com/{FORSALE_REPO}/{commit}/items/{slug}/images/hero.jpg")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


async def take_down(slug: str) -> bool:
    """
    Remove an ad's card and its folder in one commit, so the site never shows
    one without the other. Returns False if there was nothing to remove.
    """
    def change(files: dict, index: str) -> list[dict]:
        out = [_entry(p, sha=None) for p in files if p.startswith(f"items/{slug}/")]
        updated = _CARD.sub(lambda m: "" if m.group(1) == slug else m.group(0), index)
        if updated != index:
            out.append(_entry("index.html", content=updated))
        return out

    async with httpx.AsyncClient(headers=_gh_headers(), timeout=60) as client:
        return await _commit(client, f"{_TAKE_DOWN}{slug}", change)


async def put_back(slug: str) -> bool:
    """Restore an ad that was taken down. Returns False if there is none to restore."""
    ad = next((a for a in await list_ads() if a["slug"] == slug and not a["active"]), None)
    if not ad:
        return False
    async with httpx.AsyncClient(headers=_gh_headers(), timeout=60) as client:
        old_files, old_index = await _snapshot(client, ad["commit"])
        card = next(m.group(0) for m in _CARD.finditer(old_index) if m.group(1) == slug).strip()

        def change(files: dict, index: str) -> list[dict]:
            if f'href="items/{slug}/"' in index:
                return []
            return [_entry(p, sha=sha) for p, sha in old_files.items() if p.startswith(f"items/{slug}/")] \
                + [_entry("index.html", content=_add_card(index, card))]

        return await _commit(client, f"ad-buddy: put back {slug}", change)


def _entry(path: str, **what) -> dict:
    return {"path": path, "mode": "100644", "type": "blob", **what}


async def _snapshot(client: httpx.AsyncClient, commit: str) -> tuple[dict, str]:
    """A commit's files ({path: blob sha}) and the text of its index page."""
    tree = await _call(client, "GET", f"git/trees/{commit}", params={"recursive": "1"})
    if tree.get("truncated"):
        raise RuntimeError("the forsale repo is too large to list")
    files = {f["path"]: f["sha"] for f in tree["tree"] if f["type"] == "blob"}
    blob = await _call(client, "GET", f"git/blobs/{files['index.html']}")
    return files, base64.b64decode(blob["content"]).decode("utf-8")


async def _commit(client: httpx.AsyncClient, message: str, change) -> bool:
    """Commit change(files, index) on top of the branch; False if it had nothing to do."""
    for _ in range(3):
        head = (await _call(client, "GET", f"git/ref/heads/{FORSALE_BRANCH}"))["object"]["sha"]
        entries = change(*await _snapshot(client, head))
        if not entries:
            return False
        base = (await _call(client, "GET", f"git/commits/{head}"))["tree"]["sha"]
        tree = await _call(client, "POST", "git/trees", json={"base_tree": base, "tree": entries})
        new = await _call(client, "POST", "git/commits",
                          json={"message": message, "tree": tree["sha"], "parents": [head]})
        try:
            await _call(client, "PATCH", f"git/refs/heads/{FORSALE_BRANCH}", json={"sha": new["sha"]})
            return True
        except httpx.TransportError:   # no answer, but the commit may have landed
            now = await _call(client, "GET", f"git/ref/heads/{FORSALE_BRANCH}")
            if now["object"]["sha"] == new["sha"]:
                return True
            raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code not in (409, 422):   # another commit landed first: try again
                raise
    raise RuntimeError("the forsale repo kept changing; try again")


# ── Index page ─────────────────────────────────────────────────────────────────

def _add_card(index: str, card: str) -> str:
    if _INDEX_MARKER in index:
        return index.replace(_INDEX_MARKER, f"{card}\n\n      {_INDEX_MARKER}", 1)
    updated = index.replace("</div>\n  </main>", f"      {card}\n\n    </div>\n  </main>", 1)
    if updated == index:
        raise RuntimeError("the public index page has changed and has no place for a new ad; nothing was published")
    return updated


def _render_index_card(slug: str, item_info: dict, listing_text: str) -> str:
    title = _title(item_info, listing_text)
    price = f"${item_info['price']}" if item_info.get("price") else ""
    badge = f'<span class="card-badge">{price}</span>' if price else ""

    sub_parts = [_esc(s["value"]) for s in item_info.get("specs", [])[:3]]
    subtitle = " &middot; ".join(sub_parts)
    excerpt = _first_paragraph(listing_text)

    return (
        f'<a href="items/{slug}/" class="listing-card">\n'
        f'        <div class="card-image">\n'
        f'          <img src="items/{slug}/images/hero.jpg" alt="{_esc(title)}">\n'
        f'          {badge}\n'
        f'        </div>\n'
        f'        <div class="card-body">\n'
        f'          <h2 class="card-title">{_esc(title)}</h2>\n'
        f'          <p class="card-subtitle">{subtitle}</p>\n'
        f'          <p class="card-excerpt">{_esc(excerpt)}</p>\n'
        f'        </div>\n'
        f'      </a>'
    )


# ── Listing page HTML ──────────────────────────────────────────────────────────

def _render_listing_page(
    slug: str,
    item_info: dict,
    listing_text: str,
    n_images: int,
    listing_html: str | None = None,
) -> str:
    title = _title(item_info, listing_text)
    price_str = f"${item_info['price']}" if item_info.get("price") else "Contact for price"
    month_year = datetime.now().strftime("%B %Y")

    # Gallery
    gallery_main = f'<img id="gallery-hero" src="images/hero.jpg" alt="{_esc(title)}">'
    thumbs_html = ""
    for i in range(n_images):
        fname = "hero.jpg" if i == 0 else f"photo-{i}.jpg"
        active = " active" if i == 0 else ""
        thumbs_html += (
            f'      <button class="thumb{active}" onclick="setHero(this, \'images/{fname}\')">\n'
            f'        <img src="images/{fname}" alt="">\n'
            f'      </button>\n'
        )

    # Specs
    spec_rows = [
        ("Brand",     item_info.get("brand")),
        ("Model",     item_info.get("model")),
        ("Year",      item_info.get("year")),
        *((s["label"], s["value"]) for s in item_info.get("specs", [])),
        ("Condition", item_info.get("condition")),
    ]
    specs_html = ""
    for label, val in spec_rows:
        if val:
            specs_html += (
                f'            <div class="spec-item">\n'
                f'              <dt>{_esc(label)}</dt>\n'
                f'              <dd>{_esc(str(val))}</dd>\n'
                f'            </div>\n'
            )

    # The headline is already the page's title.
    desc_html = re.sub(r"<h1[^>]*>.*?</h1>", "", listing_html, count=1, flags=re.S) if listing_html \
        else _md_to_html(listing_text)
    subject = quote(f"Inquiry: {title}")

    inquiry_details = ""
    if item_info.get("condition"):
        inquiry_details += (
            f'            <div class="inquiry-detail">'
            f'<span>Condition</span><span>{_esc(item_info["condition"])}</span></div>\n'
        )
    if item_info.get("category"):
        inquiry_details += (
            f'            <div class="inquiry-detail">'
            f'<span>Category</span><span>{_esc(item_info["category"])}</span></div>\n'
        )
    inquiry_details += (
        f'            <div class="inquiry-detail">'
        f'<span>Listed</span><span>{month_year}</span></div>\n'
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{_esc(title)} &mdash; For Sale</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cormorant+Garant:wght@400;500;600&family=Inter:wght@300;400;500&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="../../css/style.css">
  <link rel="stylesheet" href="../../css/listing.css">
  <style>
    .listing-description h3 {{
      font-family: var(--font-serif);
      font-size: 1.2rem;
      font-weight: 500;
      margin: 1.75rem 0 0.5rem;
      color: var(--text);
    }}
    .listing-description ul {{
      padding-left: 1.4rem;
      margin: 0.6rem 0 1rem;
    }}
    .listing-description li {{
      margin-bottom: 0.4rem;
      font-size: 1.02rem;
      line-height: 1.7;
    }}
    .listing-description .cta {{
      font-style: italic;
      color: var(--accent);
      margin-top: 1.75rem;
    }}
  </style>
</head>
<body>

  <header class="listing-header">
    <div class="container">
      <a href="../../" class="back-link">&#8592; All Listings</a>
    </div>
  </header>

  <div class="gallery">
    <div class="gallery-main">
      {gallery_main}
    </div>
    <div class="gallery-thumbs">
{thumbs_html}    </div>
  </div>

  <main>
    <div class="container listing-content">

      <div class="listing-main">

        <div class="listing-meta">
          <span class="listing-category">Automobile</span>
        </div>

        <h1 class="listing-title">{_esc(title)}</h1>

        <div class="listing-price">{price_str}</div>

        <div class="listing-description">
          {desc_html}
        </div>

        <div class="listing-specs">
          <h2>Specifications</h2>
          <dl class="specs-grid">
{specs_html}          </dl>
        </div>

      </div>

      <aside class="listing-sidebar">
        <div class="inquiry-card">
          <div class="inquiry-price">{price_str}</div>
          <p class="inquiry-note">Inspection welcome by appointment. Serious inquiries only.</p>
          <a href="mailto:{CONTACT_EMAIL}?subject={subject}" class="inquiry-btn">
            Send Inquiry
          </a>
          <div class="inquiry-details">
{inquiry_details}          </div>
        </div>
      </aside>

    </div>
  </main>

  <footer class="site-footer">
    <div class="container">
      <p>All items sold as-is. Serious inquiries only.</p>
    </div>
  </footer>

  <script>
    function setHero(btn, src) {{
      const hero = document.getElementById('gallery-hero');
      hero.style.opacity = '0';
      setTimeout(() => {{
        hero.src = src;
        hero.style.opacity = '1';
      }}, 150);
      document.querySelectorAll('.thumb').forEach(t => t.classList.remove('active'));
      btn.classList.add('active');
    }}
  </script>

</body>
</html>"""


# ── Helpers ────────────────────────────────────────────────────────────────────

def _headline_from_listing(listing_text: str) -> str:
    """Extract the # headline from a markdown listing, stripped of markup."""
    for line in listing_text.split("\n"):
        line = line.strip()
        if line.startswith("# "):
            return re.sub(r"[*_`]", "", line[2:]).strip()
    return ""


def _title(item_info: dict, listing_text: str = "") -> str:
    # Prefer the listing headline — it reflects any corrections the user applied.
    if listing_text:
        headline = _headline_from_listing(listing_text)
        if headline:
            return headline
    return item_info.get("item", "").strip() or "For Sale"


def make_slug(item_info: dict, listing_text: str = "") -> str:
    # Derive from listing headline so corrections to the item name are reflected.
    if listing_text:
        headline = _headline_from_listing(listing_text)
        if headline:
            words = headline.split()[:5]
            slug = "-".join(re.sub(r"[^a-z0-9]", "", w.lower()) for w in words)
            slug = re.sub(r"-+", "-", slug).strip("-")
            if len(slug) > 3:
                return slug
    raw = item_info.get("item", "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    return slug or "listing"


def _first_paragraph(text: str) -> str:
    """Return the first substantive non-heading paragraph from markdown."""
    for line in text.split("\n"):
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("-"):
            line = re.sub(r"\*\*(.*?)\*\*", r"\1", line)
            line = re.sub(r"\*(.*?)\*", r"\1", line)
            if len(line) > 20:
                return line[:220] + ("…" if len(line) > 220 else "")
    return ""


def _md_to_html(text: str) -> str:
    """Convert Claude's structured markdown listing to HTML."""
    lines = text.strip().split("\n")
    out: list[str] = []
    in_ul = False

    def close_ul():
        nonlocal in_ul
        if in_ul:
            out.append("</ul>")
            in_ul = False

    def inline(s: str) -> str:
        s = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"\*(.*?)\*", r"<em>\1</em>", s)
        return s

    for raw in lines:
        line = raw.strip()
        if not line:
            close_ul()
            continue

        if line.startswith("# "):
            # Skip the headline — used as page title already
            continue

        if line.startswith("## "):
            close_ul()
            out.append(f"<h3>{_esc(line[3:])}</h3>")
            continue

        if line.startswith("- ") or line.startswith("* "):
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{inline(_esc(line[2:]))}</li>")
            continue

        # Bold-only line = call to action
        close_ul()
        if re.fullmatch(r"\*\*.+\*\*", line):
            out.append(f'<p class="cta">{inline(_esc(line))}</p>')
        else:
            out.append(f"<p>{inline(_esc(line))}</p>")

    close_ul()
    return "\n          ".join(out)


def _esc(s: str) -> str:
    """Minimal HTML entity escaping."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
