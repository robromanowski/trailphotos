#!/usr/bin/env python3
"""
AllTrails Geotagged Photo Map
Usage: python map.py <trail-url> [--refresh] [--max N] [--debug]
"""

from curl_cffi import requests
import json
import math
import random
import sys
import re
import time
import webbrowser
from datetime import datetime
from pathlib import Path

AT_API_KEY   = "3p0t5s6b5g4g0e8k3c1j3w7y5c3m4t8i"
CONFIG_FILE  = Path("config.json")
COOKIES_FILE = Path("cookies.json")
CACHE_DIR    = Path("cache")
OUTPUT_DIR   = Path("docs")   # served by GitHub Pages (Settings -> Pages -> /docs)
DEBUG_DIR    = Path("debug")


# ---------------------------------------------------------------------------
# Geo utils
# ---------------------------------------------------------------------------

def haversine_m(lat1, lng1, lat2, lng2):
    """Distance in meters between two lat/lng points."""
    R = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp/2)**2 + math.cos(p1) * math.cos(p2) * math.sin(dl/2)**2
    return 2 * R * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Config / Auth
# ---------------------------------------------------------------------------

def load_config():
    if CONFIG_FILE.exists():
        cfg = json.loads(CONFIG_FILE.read_text())
        if cfg.get("session_cookie") and cfg["session_cookie"] != "PASTE_YOUR_SESSION_COOKIE_HERE":
            return cfg

    try:
        import browser_cookie3
        jar = browser_cookie3.chrome(domain_name=".alltrails.com")
        cookies = {c.name: c.value for c in jar}
        if cookies.get("_alltrails_session"):
            print("Auto-extracted session from Chrome.")
            return {"session_cookie": cookies["_alltrails_session"]}
    except Exception:
        pass

    template = {"session_cookie": "PASTE_YOUR_SESSION_COOKIE_HERE"}
    CONFIG_FILE.write_text(json.dumps(template, indent=2))
    print("config.json created — paste your AllTrails session cookie into it.")
    print("  F12 -> Application -> Cookies -> alltrails.com -> _alltrails_session")
    sys.exit(1)


def get_chrome_cookies(as_list=False):
    if COOKIES_FILE.exists():
        raw = json.loads(COOKIES_FILE.read_text())
        if not isinstance(raw, list):
            raw = [{"name": k, "value": v, "domain": ".alltrails.com", "path": "/"}
                   for k, v in raw.items()]
        print(f"  Loaded {len(raw)} cookies from {COOKIES_FILE}")
        return raw if as_list else {c["name"]: c["value"] for c in raw if "name" in c}

    print("  No cookies.json — install Cookie-Editor in Chrome, go to alltrails.com, Export -> paste into cookies.json")
    return [] if as_list else None


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def load_cache(trail_slug):
    f = CACHE_DIR / f"{trail_slug}.json"
    if f.exists():
        data = json.loads(f.read_text(encoding="utf-8"))
        age = data.get("cached_at", "")[:10]
        print(f"  Cache hit: {len(data['photos'])} photos (cached {age})")
        return data
    return None


def save_cache(trail_slug, trail_name, center, geotagged, trail_id=None):
    CACHE_DIR.mkdir(exist_ok=True)
    f = CACHE_DIR / f"{trail_slug}.json"
    f.write_text(json.dumps({
        "trail_name": trail_name,
        "center":     center,
        "trail_id":   trail_id,
        "photos":     geotagged,
        "cached_at":  datetime.now().isoformat(),
    }, ensure_ascii=False), encoding="utf-8")
    print(f"  Saved to cache -> {f}")


def refresh_cookies_file(final_cookies):
    """Merge fresh cookies from Playwright back into cookies.json."""
    if not COOKIES_FILE.exists():
        return
    raw = json.loads(COOKIES_FILE.read_text())
    updated = 0
    for entry in raw:
        name = entry.get("name")
        if name in final_cookies and entry.get("value") != final_cookies[name]:
            entry["value"] = final_cookies[name]
            updated += 1
    if updated:
        COOKIES_FILE.write_text(json.dumps(raw, indent=2))
        print(f"  Updated {updated} cookie(s) in {COOKIES_FILE}")


# ---------------------------------------------------------------------------
# nodriver page fetch + API interception
# ---------------------------------------------------------------------------

async def _nodriver_fetch(trail_url, cookie_list):
    import nodriver as uc
    from nodriver import cdp
    import json as _json

    browser = await uc.start(
        headless=False,
        browser_args=["--window-size=1920,1080", "--lang=en-US"],
    )
    tab = browser.main_tab
    await tab.send(cdp.network.enable())

    # Inject cookies
    for c in cookie_list:
        if "name" not in c or "value" not in c:
            continue
        try:
            await tab.send(cdp.network.set_cookie(
                name   = c["name"],
                value  = c["value"],
                domain = c.get("domain", ".alltrails.com"),
                path   = c.get("path", "/"),
                secure = c.get("secure", True),
            ))
        except Exception:
            pass

    # Navigate and wait for page to settle
    await tab.get(trail_url)
    await tab.sleep(random.uniform(2.5, 4.5))

    # Human-like behaviour
    for _ in range(random.randint(3, 5)):
        await tab.scroll_down(random.randint(150, 400))
        await tab.sleep(random.uniform(0.3, 0.8))
    await tab.scroll_up(random.randint(100, 250))
    await tab.sleep(random.uniform(1.0, 2.0))

    # Find API URLs the page already called via Performance API
    perf_raw = await tab.evaluate("""
        JSON.stringify(
            window.performance.getEntriesByType('resource')
                .filter(e => e.name.includes('alltrails.com/api'))
                .map(e => e.name)
        )
    """)
    api_urls = _json.loads(perf_raw) if perf_raw else []
    print(f"  Found {len(api_urls)} API URLs via performance entries")

    # Seed with empty bodies so trail ID can be extracted from URLs via regex
    api_responses = {url: {} for url in api_urls}

    # Get fresh cookies via JS (avoids nodriver CDP bug with sameParty field)
    final_cookies = {}
    try:
        cookie_str = await tab.evaluate("document.cookie") or ""
        for pair in cookie_str.split(";"):
            if "=" in pair:
                k, v = pair.strip().split("=", 1)
                final_cookies[k.strip()] = v.strip()
    except Exception:
        pass

    try:
        browser.stop()
    except Exception:
        pass
    return api_responses, final_cookies


def fetch_via_nodriver(trail_url, cookie_list):
    import asyncio
    print("  Launching Chrome (nodriver)...")

    # Suppress asyncio Windows cleanup noise from nodriver's subprocess __del__
    _old_hook = sys.unraisablehook
    def _quiet_hook(exc):
        if isinstance(exc.exc_value, (RuntimeError, ValueError, KeyError)) and \
                any(s in str(exc.exc_value) for s in (
                    "Event loop is closed", "I/O operation on closed pipe", "sameParty")):
            return
        _old_hook(exc)
    sys.unraisablehook = _quiet_hook
    try:
        return asyncio.run(_nodriver_fetch(trail_url, cookie_list))
    finally:
        sys.unraisablehook = _old_hook


# ---------------------------------------------------------------------------
# Playwright page fetch + API interception
# ---------------------------------------------------------------------------

def fetch_via_playwright(trail_url, cookie_list):
    from playwright.sync_api import sync_playwright

    api_responses = {}

    def handle_response(response):
        if "alltrails.com/api" not in response.url:
            return
        try:
            api_responses[response.url] = response.json()
        except Exception:
            pass

    print("  Launching Chrome...")
    same_site_map = {"no_restriction": "None", "lax": "Lax", "strict": "Strict", "unspecified": "None"}

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=False)
        ctx = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale="en-US",
            timezone_id="America/New_York",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"),
        )
        clean = []
        for c in cookie_list:
            cookie = {k: v for k, v in c.items()
                      if k in ("name", "value", "domain", "path", "secure", "httpOnly", "expires")}
            cookie["sameSite"] = same_site_map.get(str(c.get("sameSite", "")).lower(), "None")
            clean.append(cookie)
        ctx.add_cookies(clean)

        page = ctx.new_page()
        try:
            from playwright_stealth import stealth_sync
            stealth_sync(page)
        except ImportError:
            pass  # stealth not installed, continue without it

        page.on("response", handle_response)

        # Move mouse before navigation so it's not at 0,0
        page.mouse.move(random.randint(300, 900), random.randint(200, 500))
        page.goto(trail_url, wait_until="load", timeout=45000)

        # Wait until the photos API response arrives (what we actually need)
        try:
            page.wait_for_response(
                lambda r: "/v2/trails/" in r.url and "/photos" in r.url,
                timeout=20000
            )
        except Exception:
            pass  # proceed with whatever we intercepted

        # Simulate reading: random pauses + mouse drift + scrolling
        page.wait_for_timeout(random.randint(1500, 3000))
        for _ in range(random.randint(3, 6)):
            page.mouse.move(
                random.randint(100, 1300),
                random.randint(100, 750),
                steps=random.randint(8, 25)
            )
            page.wait_for_timeout(random.randint(200, 700))

        for _ in range(random.randint(2, 4)):
            page.mouse.wheel(0, random.randint(200, 500))
            page.wait_for_timeout(random.randint(300, 700))
        page.mouse.wheel(0, -random.randint(100, 300))
        page.wait_for_timeout(random.randint(800, 1800))

        final_cookies = {c["name"]: c["value"] for c in ctx.cookies()}
        browser.close()

    print(f"  Intercepted {len(api_responses)} API responses")
    return api_responses, final_cookies


def make_api_session(cookie_dict):
    s = requests.Session(impersonate="chrome124")
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "application/json",
        "x-at-key": AT_API_KEY,
        "Referer": "https://www.alltrails.com/",
    }
    if cookie_dict.get("access_token"):
        headers["Authorization"] = f"Bearer {cookie_dict['access_token']}"
    s.headers.update(headers)
    s.cookies.update(cookie_dict)
    return s


def extract_from_api_responses(api_responses, use_url_id=True):
    trail_id, trail_name, center, photo_endpoint = None, None, None, None

    for url, body in api_responses.items():
        if not isinstance(body, dict):
            continue

        if use_url_id:
            m = re.search(r"/v2/trails/(\d+)/photos(?!/)", url)
            if m and not trail_id:
                trail_id = int(m.group(1))
                photo_endpoint = url.split("?")[0]
                print(f"  Trail ID {trail_id} from: {photo_endpoint.split('alltrails.com')[1]}")

        trail = body.get("trail") or (body if "slug" in body else None)
        if trail and isinstance(trail, dict):
            trail_id = trail_id or trail.get("id") or trail.get("ID")
            trail_name = trail_name or trail.get("name")
            if not center:
                lat = trail.get("lat") or trail.get("latitude")
                lng = trail.get("lng") or trail.get("longitude")
                if lat and lng:
                    center = (float(lat), float(lng))

    return trail_id, trail_name, center, photo_endpoint


# ---------------------------------------------------------------------------
# Photos API
# ---------------------------------------------------------------------------

def fetch_page(session, url, page, extra_params=None):
    params = {"with_location": "Y", "per_page": 100, "page": page}
    if extra_params:
        params.update(extra_params)
    resp = session.get(url, params=params)
    if resp.status_code != 200:
        return None
    body = resp.json()
    return body.get("photos") or body.get("data") or body.get("results") or (body if isinstance(body, list) else [])


def fetch_all_photos(session, trail_id, endpoint=None, max_photos=None, filter_trail_id=None,
                     near_lat=None, near_lng=None, near_radius=None):
    url = endpoint or f"https://www.alltrails.com/api/alltrails/v2/trails/{trail_id}/photos"

    # Try passing geo params server-side — AllTrails may or may not honour these
    extra_params = {}
    if near_lat is not None and near_lng is not None:
        extra_params = {"lat": near_lat, "lng": near_lng,
                        "radius": near_radius, "distance": near_radius}

    print("  Fetching page 1...")
    first = fetch_page(session, url, 1, extra_params or None)
    if not first:
        return []

    if len(first) < 100:
        print(f"  {len(first)} geotagged photos total.")
        return first

    if max_photos is None:
        print(f"\n  100+ geotagged photos found (popular trails can have thousands).")
        if filter_trail_id:
            print(f"  --trail-only is active: will keep fetching until this many photos from this trail are collected.")
        else:
            print(f"  The API covers the full trail network area, not just this trail.")
        print(f"  1000-3000 is a good sweet spot. Hit Enter for 2000, or type 'all'.")
        ans = input("  How many photos? [default: 2000] ").strip().lower()
        if ans == "all":
            max_photos = 999_999
            print("  Fetching all — may take a few minutes on popular trails.")
        elif ans == "":
            max_photos = 2000
        else:
            try:
                max_photos = int(ans)
            except ValueError:
                max_photos = 2000
                print(f"  Defaulting to {max_photos}.")
        print()

    def count_matching(photos):
        if not filter_trail_id:
            return len(photos)
        return sum(1 for p in photos if (p.get("trailId") or p.get("trail_id")) == filter_trail_id)

    all_photos = list(first)
    matched = count_matching(all_photos)
    page = 2
    MAX_PAGES = 300  # safety cap (~30k photos max)

    while matched < max_photos and page <= MAX_PAGES:
        time.sleep(random.uniform(0.6, 1.4))
        batch = fetch_page(session, url, page, extra_params or None)
        if not batch:
            break
        all_photos.extend(batch)
        matched = count_matching(all_photos)
        if filter_trail_id:
            print(f"  Page {page}: {len(batch)} photos  (on-trail: {matched} / {max_photos})")
        else:
            print(f"  Page {page}: {len(batch)} photos  (total: {len(all_photos)})")
        if len(batch) < 100:
            break
        page += 1

    if page > MAX_PAGES:
        print(f"  Stopped at page limit ({MAX_PAGES}). Try a smaller --max value.")

    return all_photos


# ---------------------------------------------------------------------------
# Geotagged extraction
# ---------------------------------------------------------------------------

def _pick(d, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def build_photo_url(photo_id, photo_hash, width=800, height=600):
    import base64
    payload = json.dumps({
        "bucket": "assets.alltrails.com",
        "key": f"uploads/photo/image/{photo_id}/{photo_hash}.jpg",
        "edits": {"resize": {"width": width, "height": height, "fit": "cover"}},
    }, separators=(",", ":"))
    return "https://images.alltrails.com/" + base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def extract_geotagged(photos):
    results = []
    for p in photos:
        loc = p.get("location") or {}
        if isinstance(loc, str):
            loc = {}

        lat = _pick(p, "lat", "latitude") or loc.get("lat") or loc.get("latitude")
        lng = _pick(p, "lng", "lon", "longitude") or loc.get("lng") or loc.get("longitude")
        if lat is None or lng is None:
            continue
        try:
            lat, lng = float(lat), float(lng)
            assert -90 <= lat <= 90 and -180 <= lng <= 180
            assert lat != 0.0 and lng != 0.0   # skip null-island coords
        except (ValueError, AssertionError):
            continue

        user = p.get("user") or {}
        if isinstance(user, dict):
            username = ((user.get("firstName") or "") + " " + (user.get("lastName") or "")).strip()
            username = username or user.get("username") or "Unknown"
        else:
            username = str(user) or "Unknown"

        pid, phash = p.get("id"), p.get("photoHash")
        photo_url = build_photo_url(pid, phash) if pid and phash else _pick(p, "photo_url", "url", "image_url", "thumb_url") or ""
        date    = (_pick(p, "created_at", "taken_at", "date")
                   or (p.get("metadata") or {}).get("created") or "")[:10]
        caption = _pick(p, "caption", "description") or ""

        photo_trail_id = p.get("trailId") or p.get("trail_id")
        results.append({"lat": lat, "lng": lng, "url": photo_url,
                         "user": username, "date": date, "caption": caption,
                         "trail_id": int(photo_trail_id) if photo_trail_id else None})
    return results


# ---------------------------------------------------------------------------
# Map HTML builder  (pure Leaflet — no folium)
# ---------------------------------------------------------------------------

def build_map_html(geotagged, trail_name):
    # Always fit to actual photo bounds so the map starts in the right place
    min_lat = min(p["lat"] for p in geotagged)
    max_lat = max(p["lat"] for p in geotagged)
    min_lng = min(p["lng"] for p in geotagged)
    max_lng = max(p["lng"] for p in geotagged)

    photos_json = json.dumps(geotagged, ensure_ascii=False)
    count = len(geotagged)
    title = trail_name.replace("<", "&lt;").replace(">", "&gt;")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title} - Photo Map</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<link rel="stylesheet" href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css">
<link rel="stylesheet" href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.Default.css">
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{height:100%;overflow:hidden;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}}
body{{display:flex}}
#map{{flex:1;height:100vh}}
#sidebar{{width:500px;height:100vh;display:flex;flex-direction:column;background:#fff;box-shadow:-3px 0 14px rgba(0,0,0,.13);z-index:1000}}
#sb-head{{padding:12px 14px 10px;border-bottom:1px solid #ebebeb;background:#fafafa;flex-shrink:0}}
#sb-head h2{{font-size:13px;font-weight:600;color:#1a1a1a;margin-bottom:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
#photo-count{{font-size:11px;color:#999;margin-bottom:9px}}
.tile-btns{{display:flex;gap:5px}}
.tile-btn{{flex:1;padding:5px 2px;border:1px solid #d5d5d5;border-radius:5px;font-size:11px;font-weight:500;cursor:pointer;background:#fff;color:#444;transition:all .15s}}
.tile-btn:hover{{background:#f0f4ff}}
.tile-btn.active{{background:#2563eb;color:#fff;border-color:#2563eb}}
#photo-grid{{flex:1;overflow-y:auto;padding:5px;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px;align-content:start}}
.thumb{{position:relative;min-width:0;width:100%;padding-bottom:100%;height:0;border-radius:5px;overflow:hidden;cursor:pointer;background:#efefef}}
.thumb img,.thumb .no-img{{position:absolute;top:0;left:0;width:100%;height:100%;object-fit:cover;transition:transform .15s}}
.thumb:hover img{{transform:scale(1.07)}}
.thumb .lbl{{position:absolute;bottom:0;left:0;right:0;background:linear-gradient(transparent,rgba(0,0,0,.62));color:#fff;font-size:9px;padding:10px 4px 3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
#lightbox{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.88);z-index:9999;align-items:center;justify-content:center;cursor:zoom-out;flex-direction:column;gap:10px}}
#lightbox img{{max-width:90vw;max-height:85vh;border-radius:8px;box-shadow:0 8px 40px rgba(0,0,0,.6)}}
#lightbox-caption{{color:rgba(255,255,255,.75);font-size:13px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;text-align:center}}
.expand-btn{{position:absolute;top:6px;right:6px;background:rgba(0,0,0,.45);border:none;border-radius:4px;padding:4px;cursor:pointer;color:#fff;line-height:0;transition:background .15s}}
.expand-btn:hover{{background:rgba(0,0,0,.7)}}
.col-btns{{display:flex;gap:3px;flex-shrink:0}}
.col-btn{{width:26px;height:26px;border:1px solid #d5d5d5;border-radius:5px;font-size:14px;cursor:pointer;background:#fff;color:#666;display:flex;align-items:center;justify-content:center;transition:all .15s;padding:0}}
.col-btn:hover{{background:#f0f4ff}}
.col-btn.active{{background:#2563eb;color:#fff;border-color:#2563eb}}
</style>
</head>
<body>
<div id="map"></div>
<div id="lightbox" onclick="this.style.display='none'"><img id="lightbox-img" src=""><div id="lightbox-caption"></div></div>
<div id="sidebar">
  <div id="sb-head">
    <h2>{title}</h2>
    <div id="photo-count">{count} geotagged photos</div>
    <div style="display:flex;gap:6px;align-items:center">
      <div class="tile-btns" style="flex:1">
        <button class="tile-btn active" data-tile="street">Street</button>
        <button class="tile-btn" data-tile="satellite">Satellite</button>
        <button class="tile-btn" data-tile="topo">Topo</button>
        <button class="tile-btn" data-tile="usgs">USGS</button>
      </div>
      <div class="col-btns">
        <button class="col-btn" data-cols="1" title="1 per row"><svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="18" x="3" y="3" rx="2"/></svg></button>
        <button class="col-btn" data-cols="2" title="2 per row"><svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="7" height="7" x="3" y="3" rx="1"/><rect width="7" height="7" x="14" y="3" rx="1"/><rect width="7" height="7" x="14" y="14" rx="1"/><rect width="7" height="7" x="3" y="14" rx="1"/></svg></button>
        <button class="col-btn active" data-cols="3" title="3 per row"><svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="18" x="3" y="3" rx="2"/><path d="M3 9h18"/><path d="M3 15h18"/><path d="M9 3v18"/><path d="M15 3v18"/></svg></button>
      </div>
    </div>
  </div>
  <div id="photo-grid"></div>
</div>

<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js"></script>
<script>
var PHOTOS = {photos_json};

// Map
var map = L.map('map', {{maxZoom:19}});
map.fitBounds([[{min_lat},{min_lng}],[{max_lat},{max_lng}]], {{padding:[40,40]}});

var TILES = {{
  street:    L.tileLayer('https://{{s}}.basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}{{r}}.png',
               {{attribution:'&copy; OpenStreetMap &copy; CARTO',maxZoom:19}}),
  satellite: L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',
               {{attribution:'&copy; Esri',maxZoom:19}}),
  topo:      L.tileLayer('https://{{s}}.tile.opentopomap.org/{{z}}/{{x}}/{{y}}.png',
               {{attribution:'&copy; OpenTopoMap',maxZoom:19,maxNativeZoom:17}}),
  usgs:      L.tileLayer('https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{{z}}/{{y}}/{{x}}',
               {{attribution:'USGS National Map',maxZoom:19,maxNativeZoom:16}})
}};
TILES.street.addTo(map);

document.querySelectorAll('.tile-btn').forEach(function(btn){{
  btn.addEventListener('click', function(){{
    Object.values(TILES).forEach(function(t){{map.removeLayer(t)}});
    TILES[this.dataset.tile].addTo(map);
    document.querySelectorAll('.tile-btn').forEach(function(b){{b.classList.remove('active')}});
    this.classList.add('active');
  }});
}});

// Camera icon
var CAM = L.divIcon({{
  html:'<svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" viewBox="0 0 24 24" fill="#2563eb" filter="drop-shadow(0 1px 2px rgba(0,0,0,.4))"><path d="M12 15.2A3.2 3.2 0 1 0 12 8.8a3.2 3.2 0 0 0 0 6.4z"/><path d="M9 3L7.17 5H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-3.17L15 3H9zm3 14a5 5 0 1 1 0-10 5 5 0 0 1 0 10z"/></svg>',
  className:'',iconSize:[22,22],iconAnchor:[11,11]
}});

// Markers
var cluster = L.markerClusterGroup({{
  maxClusterRadius: 50,
  zoomToBoundsOnClick: false,
  spiderfyDistanceMultiplier: 2
}});
cluster.on('clusterclick', function(e) {{ e.layer.spiderfy(); }});
var MARKERS = [];

PHOTOS.forEach(function(p,i){{
  var pop = '<div style="font-family:sans-serif;min-width:200px;max-width:240px">'
    + (p.url ? '<div style="position:relative;margin-bottom:6px"><img src="'+p.url+'" style="width:100%;height:150px;object-fit:cover;border-radius:5px;display:block" onerror="this.parentElement.remove()"><button class="expand-btn" onclick="event.stopPropagation();showLightbox('+i+')"><svg xmlns="http://www.w3.org/2000/svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg></button></div>' : '')
    + '<b style="font-size:13px">'+p.user+'</b>'
    + (p.date ? '<br><span style="color:#999;font-size:11px">'+p.date+'</span>' : '')
    + (p.caption ? '<br><span style="font-size:12px;color:#555;margin-top:2px;display:block">'+p.caption+'</span>' : '')
    + '</div>';
  var m = L.marker([p.lat,p.lng],{{icon:CAM}});
  m.bindPopup(pop,{{maxWidth:260}});
  cluster.addLayer(m);
  MARKERS.push(m);
}});
map.addLayer(cluster);

// Sidebar
function updateSidebar(){{
  var bounds = map.getBounds();
  var visible = PHOTOS.reduce(function(acc,p,i){{
    if(bounds.contains([p.lat,p.lng])) acc.push({{p:p,i:i}});
    return acc;
  }},[]);

  document.getElementById('photo-count').textContent =
    visible.length + ' of {count} photos in view';

  var grid = document.getElementById('photo-grid');
  grid.innerHTML = '';

  visible.forEach(function(item){{
    var p=item.p, idx=item.i;
    var div = document.createElement('div');
    div.className = 'thumb';
    div.innerHTML = (p.url
      ? '<img src="'+p.url+'" loading="lazy" onerror="this.remove()">'
      : '<div class="no-img" style="display:flex;align-items:center;justify-content:center;color:#ccc;font-size:24px">&#128247;</div>')
      + '<div class="lbl">'+p.user+'</div>';
    div.addEventListener('click', function(){{
      cluster.zoomToShowLayer(MARKERS[idx], function(){{ MARKERS[idx].openPopup(); }});
    }});
    grid.appendChild(div);
  }});

}}

// Lightbox
function showLightbox(idx) {{
  var p = PHOTOS[idx];
  document.getElementById('lightbox-img').src = p.url;
  var parts = [];
  if (p.user) parts.push(p.user);
  if (p.date) parts.push(p.date);
  document.getElementById('lightbox-caption').textContent = parts.join(' · ');
  document.getElementById('lightbox').style.display = 'flex';
}}

document.addEventListener('keydown', function(e) {{
  if (e.key !== 'Escape') return;
  var lb = document.getElementById('lightbox');
  if (lb.style.display === 'flex') {{
    lb.style.display = 'none';
  }} else {{
    map.closePopup();
  }}
}});

map.on('moveend', updateSidebar);
map.on('zoomend', updateSidebar);
setTimeout(updateSidebar, 500);

// Column switcher
var colCounts = [1, 3];
document.querySelectorAll('.col-btn').forEach(function(btn){{
  btn.addEventListener('click', function(){{
    var cols = parseInt(this.dataset.cols);
    document.getElementById('photo-grid').style.gridTemplateColumns = 'repeat('+cols+',minmax(0,1fr))';
    document.querySelectorAll('.col-btn').forEach(function(b){{b.classList.remove('active')}});
    this.classList.add('active');
  }});
}});
</script>
</body></html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    debug      = "--debug" in sys.argv
    refresh    = "--refresh" in sys.argv
    trail_only = "--trail-only" in sys.argv
    wide       = "--wide" in sys.argv
    use_nodriver = "--nodriver" in sys.argv
    max_photos = None
    near_lat, near_lng, near_radius = None, None, 1000
    consumed = set()

    for i, arg in enumerate(sys.argv):
        if arg == "--max" and i + 1 < len(sys.argv):
            max_photos = int(sys.argv[i + 1])
            consumed.add(sys.argv[i + 1])
        if arg == "--near" and i + 1 < len(sys.argv):
            try:
                parts = sys.argv[i + 1].split(",")
                near_lat, near_lng = float(parts[0].strip()), float(parts[1].strip())
                consumed.add(sys.argv[i + 1])
            except (ValueError, IndexError):
                print("  --near expects lat,lng e.g. --near 40.312,-105.683")
                sys.exit(1)
        if arg == "--radius" and i + 1 < len(sys.argv):
            near_radius = int(sys.argv[i + 1])
            consumed.add(sys.argv[i + 1])

    args = [a for a in sys.argv[1:] if not a.startswith("-")
            and not a.lstrip("-").isdigit() and a not in consumed]

    if "--portal" in sys.argv:
        html = build_portal_html()
        out  = OUTPUT_DIR / "index.html"   # portal is the site's landing page
        OUTPUT_DIR.mkdir(exist_ok=True)
        out.write_text(html, encoding="utf-8")
        print(f"Portal saved -> {out}  ({len(list(CACHE_DIR.glob('*.json')))} trails)")
        webbrowser.open(out.resolve().as_uri())
        sys.exit(0)

    if "--rebuild-all" in sys.argv:
        cache_files = sorted(CACHE_DIR.glob("*.json"))
        if not cache_files:
            print("No cached trails found.")
            sys.exit(0)
        print(f"Rebuilding maps for {len(cache_files)} cached trail(s)...")
        OUTPUT_DIR.mkdir(exist_ok=True)
        for f in cache_files:
            data = json.loads(f.read_text(encoding="utf-8"))
            slug       = f.stem
            trail_name = data.get("trail_name", slug.replace("-", " ").title())
            geotagged  = data.get("photos", [])
            if not geotagged:
                print(f"  Skipping {slug} (no photos)")
                continue
            suffix  = "_wide" if wide else ""
            out     = OUTPUT_DIR / f"map_{slug}{suffix}.html"
            out.write_text(build_map_html(geotagged, trail_name), encoding="utf-8")
            print(f"  {trail_name} -> {out}  ({len(geotagged)} photos)")
        print("Done.")
        sys.exit(0)

    if not args:
        print("Usage: python map.py <alltrails-trail-url> [--refresh] [--max N] [--trail-only]")
        print("                                            [--near lat,lng] [--radius meters] [--debug]")
        print()
        print("  --portal          Build & open the trail portal (map + cards for all cached trails)")
        print("  --rebuild-all     Rebuild HTML for every cached trail (no fetching)")
        print("  --refresh         Ignore cache and re-fetch from AllTrails")
        print("  --max N           Fetch exactly N photos (skips the interactive prompt)")
        print("  --trail-only      Show only photos tagged to this specific trail")
        print("  --near lat,lng    Only show photos within --radius meters of this point")
        print("  --radius N        Radius in meters for --near filter (default: 1000)")
        print("  --wide            Pull from a broader network area (old behavior, useful for exploration)")
        print("  --nodriver        Use nodriver instead of Playwright (stronger bot detection bypass)")
        sys.exit(1)

    trail_url  = args[0].strip().rstrip("/")
    trail_slug = trail_url.split("/")[-1]

    # --- Cache check ---
    cached = None if refresh else load_cache(trail_slug)
    if cached:
        trail_name = cached["trail_name"]
        center     = cached["center"]
        trail_id   = cached.get("trail_id")
        geotagged  = cached["photos"]
        print(f"Trail: {trail_name}  ({len(geotagged)} photos from cache)")
    else:
        cfg = load_config()
        cookie_list = get_chrome_cookies(as_list=True) or []
        cookie_dict = {c["name"]: c["value"] for c in cookie_list}
        if cfg.get("session_cookie") and cfg["session_cookie"] != "PASTE_YOUR_SESSION_COOKIE_HERE":
            cookie_dict["_alltrails_session"] = cfg["session_cookie"]
            cookie_list = [c for c in cookie_list if c["name"] != "_alltrails_session"]
            cookie_list.append({"name": "_alltrails_session", "value": cfg["session_cookie"],
                                 "domain": ".alltrails.com", "path": "/"})

        print("Fetching trail page...")
        if use_nodriver:
            api_responses, final_cookies = fetch_via_nodriver(trail_url, cookie_list)
        else:
            api_responses, final_cookies = fetch_via_playwright(trail_url, cookie_list)
        cookie_dict.update(final_cookies)
        refresh_cookies_file(final_cookies)

        # Brief pause between closing the browser and starting API calls
        print("  Pausing before API fetch...")
        time.sleep(random.uniform(3.0, 6.0))

        if debug:
            DEBUG_DIR.mkdir(exist_ok=True)
            (DEBUG_DIR / f"{trail_slug}_api.json").write_text(
                json.dumps(api_responses, indent=2), encoding="utf-8")

        trail_id, trail_name_api, center, photo_endpoint = extract_from_api_responses(api_responses, use_url_id=not wide)

        # Fallback: pull trail_id from any photo object
        if not trail_id:
            for body in api_responses.values():
                if isinstance(body, dict):
                    for ph in (body.get("photos") or body.get("data") or []):
                        if isinstance(ph, dict) and ph.get("trailId"):
                            trail_id = ph["trailId"]
                            break
                if trail_id:
                    break

        trail_name = trail_name_api or trail_slug.replace("-", " ").title()
        print(f"Trail: {trail_name}  (ID: {trail_id})")

        if not trail_id:
            print("Could not determine trail ID.")
            sys.exit(1)

        print("Fetching geotagged photos...")
        session = make_api_session(cookie_dict)
        photos  = fetch_all_photos(session, trail_id, endpoint=photo_endpoint, max_photos=max_photos,
                                   filter_trail_id=trail_id if trail_only else None,
                                   near_lat=near_lat, near_lng=near_lng, near_radius=near_radius)

        if not photos:
            print("No photos returned.")
            sys.exit(1)

        geotagged = extract_geotagged(photos)
        print(f"Geotagged: {len(geotagged)} / {len(photos)}")

        if not geotagged:
            print("No geotagged photos found.")
            sys.exit(0)

        save_cache(trail_slug, trail_name, center, geotagged, trail_id)

    # --- Trail-only filter + stats ---
    if trail_id:
        on_trail = [p for p in geotagged if p.get("trail_id") == trail_id]
        if trail_only:
            if not on_trail:
                print("  No photos matched this trail's ID. Re-run with --refresh, or try without --trail-only.")
                sys.exit(1)
            cap = max_photos or len(on_trail)
            geotagged = on_trail[:cap]
            print(f"  Trail-only: showing {len(geotagged)} photos tagged to this trail.")
        elif len(on_trail) < len(geotagged):
            print(f"  Note: {len(on_trail)} of {len(geotagged)} photos are tagged to this trail specifically.")
            if len(on_trail) < len(geotagged) * 0.5:
                print(f"  Tip: use --trail-only to fetch photos specifically from this trail.")

    # --- Near filter (client-side, always applied regardless of cache) ---
    if near_lat is not None:
        before_photos = geotagged
        geotagged = [p for p in geotagged
                     if haversine_m(near_lat, near_lng, p["lat"], p["lng"]) <= near_radius]
        print(f"  Near filter: {len(geotagged)} of {len(before_photos)} photos within {near_radius}m of {near_lat},{near_lng}")
        if not geotagged:
            nearest = min(before_photos, key=lambda p: haversine_m(near_lat, near_lng, p["lat"], p["lng"]))
            dist = haversine_m(near_lat, near_lng, nearest["lat"], nearest["lng"])
            print(f"  Nearest photo is {dist/1000:.1f}km away — try --radius {int(dist*1.2/100)*100}")
            sys.exit(1)

    # --- Build + open map ---
    html   = build_map_html(geotagged, trail_name)
    suffix = "_wide" if wide else ""
    OUTPUT_DIR.mkdir(exist_ok=True)
    output = OUTPUT_DIR / f"map_{trail_slug}{suffix}.html"
    output.write_text(html, encoding="utf-8")
    print(f"Map saved -> {output}")
    webbrowser.open(output.resolve().as_uri())


# ---------------------------------------------------------------------------
# Portal builder
# ---------------------------------------------------------------------------

def build_portal_html():
    cache_files = sorted(CACHE_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not cache_files:
        print("No cached trails found.")
        sys.exit(0)

    trails = []
    for f in cache_files:
        try:
            data      = json.loads(f.read_text(encoding="utf-8"))
            photos    = data.get("photos", [])
            if not photos:
                continue
            slug      = f.stem
            name      = data.get("trail_name", slug.replace("-", " ").title())
            cached_at = data.get("cached_at", "")[:10]
            thumb     = next((p["url"] for p in photos if p.get("url")), "")
            lats      = [p["lat"] for p in photos]
            lngs      = [p["lng"] for p in photos]
            center    = [sum(lats)/len(lats), sum(lngs)/len(lngs)]
            map_file  = OUTPUT_DIR / f"map_{slug}.html"
            map_wide  = OUTPUT_DIR / f"map_{slug}_wide.html"
            map_path  = map_file.name if map_file.exists() else (map_wide.name if map_wide.exists() else None)
            # Downsample photo coords for trail shape overlay (max 200 points)
            step  = max(1, len(photos) // 200)
            dots  = [[p["lat"], p["lng"]] for p in photos[::step]]
            trails.append({
                "name": name, "slug": slug, "count": len(photos),
                "cached_at": cached_at, "thumb": thumb,
                "center": center, "map_path": map_path, "dots": dots,
            })
        except Exception:
            continue

    trails_json = json.dumps(trails, ensure_ascii=False)
    total_photos = sum(t["count"] for t in trails)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AllTrails Photo Map — Portal</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{height:100%;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f5f5f5;color:#1a1a1a;overflow-x:hidden}}
#header{{background:#fff;border-bottom:1px solid #e5e5e5;padding:14px 20px;display:flex;align-items:center;gap:16px;position:sticky;top:0;z-index:1000}}
#header h1{{font-size:16px;font-weight:700;white-space:nowrap}}
#header .stats{{font-size:12px;color:#999;white-space:nowrap}}
#search{{flex:1;max-width:320px;padding:7px 12px;border:1px solid #ddd;border-radius:6px;font-size:13px;outline:none}}
#search:focus{{border-color:#2563eb}}
#toggle-btn{{background:#fff;border:1px solid #d5d5d5;border-radius:6px;padding:5px 10px;font-size:11px;cursor:pointer;color:#555;white-space:nowrap;transition:all .15s;flex-shrink:0}}
#toggle-btn:hover{{background:#f0f4ff;border-color:#2563eb;color:#2563eb}}
#portal-map{{height:340px;width:100%;z-index:0;transition:height .3s ease}}
#cards{{padding:16px 20px;display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:14px;transition:all .3s ease}}
.card{{background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.09);cursor:pointer;transition:transform .15s,box-shadow .15s;text-decoration:none;color:inherit;display:block}}
.card:hover{{transform:translateY(-2px);box-shadow:0 4px 14px rgba(0,0,0,.13)}}
.card-thumb{{width:100%;height:130px;object-fit:cover;background:#efefef;display:block;transition:height .3s ease}}
.card-no-thumb{{width:100%;height:130px;background:#e8e8e8;display:flex;align-items:center;justify-content:center;color:#bbb;font-size:32px;transition:height .3s ease}}
.card-body{{padding:10px 12px 12px}}
.card-name{{font-size:13px;font-weight:600;margin-bottom:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.card-meta{{font-size:11px;color:#999}}
.card.hidden{{display:none}}
#no-results{{display:none;grid-column:1/-1;text-align:center;padding:40px;color:#aaa;font-size:14px}}
body.map-focus #portal-map{{height:600px}}
body.map-focus #cards{{overflow-y:auto;max-height:calc(100vh - 600px - 49px)}}
</style>
</head>
<body>
<div id="header">
  <h1>📸 AllTrails Photo Maps</h1>
  <span class="stats">{len(trails)} trails &middot; {total_photos:,} photos</span>
  <input id="search" type="search" placeholder="Search trails...">
  <button id="toggle-btn" title="Toggle map size">Expand map</button>
</div>
<div id="portal-map"></div>
<div id="cards">
  <div id="no-results">No trails match your search.</div>
</div>

<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
var TRAILS = {trails_json};

// Distinct colors for trail overlays
var COLORS = ['#2563eb','#16a34a','#dc2626','#9333ea','#ea580c','#0891b2','#ca8a04','#db2777','#65a30d','#7c3aed'];

// Toggle
document.getElementById('toggle-btn').addEventListener('click', function() {{
  var focused = document.body.classList.toggle('map-focus');
  this.textContent = focused ? 'Shrink map' : 'Expand map';
  if (map) setTimeout(function(){{ map.invalidateSize(); }}, 320);
}});

// Map
var map, bounds = [];
try {{
  map = L.map('portal-map', {{maxZoom:14}});
  var TILES = {{
    street:    L.tileLayer('https://{{s}}.basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}{{r}}.png', {{attribution:'&copy; OpenStreetMap &copy; CARTO',maxZoom:19}}),
    satellite: L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}', {{attribution:'&copy; Esri',maxZoom:19}}),
    topo:      L.tileLayer('https://{{s}}.tile.opentopomap.org/{{z}}/{{x}}/{{y}}.png', {{attribution:'&copy; OpenTopoMap',maxZoom:19,maxNativeZoom:17}}),
    usgs:      L.tileLayer('https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{{z}}/{{y}}/{{x}}', {{attribution:'USGS National Map',maxZoom:19,maxNativeZoom:16}}),
  }};
  TILES.street.addTo(map);
  L.control.layers({{'Street':TILES.street,'Satellite':TILES.satellite,'Topo':TILES.topo,'USGS':TILES.usgs}}, {{}}, {{position:'topright'}}).addTo(map);
}} catch(e) {{ map = null; }}

TRAILS.forEach(function(t, idx) {{
  if (!map) return;
  if (!t.center) return;
  bounds.push(t.center);
  var color = COLORS[idx % COLORS.length];

  // Photo dot overlay — draws trail shape
  var dotLayer = null;
  if (t.dots && t.dots.length) {{
    dotLayer = L.layerGroup();
    t.dots.forEach(function(d) {{
      L.circleMarker(d, {{
        radius: 3, color: color, fillColor: color,
        fillOpacity: 1, weight: 0, interactive: false
      }}).addTo(dotLayer);
    }});
    dotLayer.addTo(map);
  }}
  t._dotLayer = dotLayer;
  t._color = color;

  var icon = L.divIcon({{
    html: '<div style="background:'+color+';color:#fff;border-radius:50%;width:32px;height:32px;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;box-shadow:0 2px 6px rgba(0,0,0,.3);border:2px solid #fff">'
          + t.count + '</div>',
    className: '', iconSize:[32,32], iconAnchor:[16,16]
  }});
  var marker = L.marker(t.center, {{icon:icon}});
  var popupEl = document.createElement('div');
  popupEl.style.cssText = 'font-family:sans-serif;min-width:160px';
  if (t.thumb) {{
    var pi = document.createElement('img');
    pi.src = t.thumb;
    pi.style.cssText = 'width:100%;height:90px;object-fit:cover;border-radius:4px;margin-bottom:6px;display:block';
    pi.onerror = function(){{this.style.display='none';}};
    popupEl.appendChild(pi);
  }}
  var pb = document.createElement('b');
  pb.style.fontSize = '13px';
  pb.textContent = t.name;
  popupEl.appendChild(pb);
  var pm = document.createElement('span');
  pm.style.cssText = 'color:#999;font-size:11px;display:block';
  pm.textContent = t.count + ' photos · ' + t.cached_at;
  popupEl.appendChild(pm);
  if (t.map_path) {{
    var pl = document.createElement('a');
    pl.href = t.map_path;
    pl.style.cssText = 'font-size:12px;color:#2563eb;text-decoration:none;margin-top:4px;display:inline-block';
    pl.textContent = 'Open map →';
    popupEl.appendChild(pl);
  }}
  marker.bindPopup(popupEl, {{maxWidth:200}});
  marker.addTo(map);
}});
try {{ if (bounds.length) map.fitBounds(bounds, {{padding:[30,30]}}); }} catch(e) {{}}

// Cards
var container = document.getElementById('cards');
var noResults = document.getElementById('no-results');
TRAILS.forEach(function(t) {{
  var a = document.createElement('a');
  a.className = 'card';
  a.href = t.map_path || '#';
  if (!t.map_path) a.style.opacity = '0.5';
  a.dataset.name = t.name.toLowerCase();

  a.addEventListener('mouseenter', function() {{
    if (!t._dotLayer || !map) return;
    t._dotLayer.eachLayer(function(l) {{
      l.setStyle({{radius:5, fillOpacity:1, color:'#fff', weight:1}});
    }});
    a.style.boxShadow = '0 0 0 2px ' + t._color + ', 0 4px 14px rgba(0,0,0,.13)';
  }});
  a.addEventListener('mouseleave', function() {{
    if (!t._dotLayer || !map) return;
    t._dotLayer.eachLayer(function(l) {{
      l.setStyle({{radius:3, fillOpacity:1, color:t._color, weight:0}});
    }});
    a.style.boxShadow = '';
  }});

  var thumbDiv = document.createElement('div');
  if (t.thumb) {{
    var img = document.createElement('img');
    img.className = 'card-thumb';
    img.src = t.thumb;
    img.loading = 'lazy';
    img.onerror = function() {{ this.style.display='none'; }};
    thumbDiv.appendChild(img);
  }} else {{
    thumbDiv.className = 'card-no-thumb';
    thumbDiv.textContent = '📷';
  }}

  var body = document.createElement('div');
  body.className = 'card-body';

  var nameEl = document.createElement('div');
  nameEl.className = 'card-name';
  nameEl.textContent = t.name;

  var metaEl = document.createElement('div');
  metaEl.className = 'card-meta';
  metaEl.textContent = t.count + ' photos · ' + t.cached_at;

  body.appendChild(nameEl);
  body.appendChild(metaEl);
  a.appendChild(thumbDiv);
  a.appendChild(body);
  container.appendChild(a);
}});

// Search
document.getElementById('search').addEventListener('input', function() {{
  var q = this.value.toLowerCase();
  var cards = container.querySelectorAll('.card');
  var visible = 0;
  cards.forEach(function(c) {{
    var match = !q || c.dataset.name.includes(q);
    c.classList.toggle('hidden', !match);
    if (match) visible++;
  }});
  noResults.style.display = visible === 0 ? 'block' : 'none';
}});
</script>
</body></html>"""


if __name__ == "__main__":
    main()
