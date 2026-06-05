# AllTrails Geotagged Photo Map

A local tool that pulls all geotagged photos from any AllTrails trail and shows them on an interactive map — across all users at once. Great for scouting fishing spots, waterfalls, creek crossings, etc.

---

## Setup (first time only)

### 1. Install dependencies

```bash
pip install curl_cffi folium playwright browser_cookie3
python -m playwright install chrome
```

### 2. Get your AllTrails session cookie

1. Open [alltrails.com](https://www.alltrails.com) in Chrome and log in
2. Press `F12` → **Application** → **Cookies** → `https://www.alltrails.com`
3. Find `_alltrails_session` and copy its value
4. Open `config.json` and paste it in:

```json
{
  "session_cookie": "PASTE_YOUR_VALUE_HERE"
}
```

### 3. Export all cookies (required to bypass bot detection)

AllTrails uses DataDome bot protection. You need to export your full cookie set:

1. Install the **[Cookie-Editor](https://chrome.google.com/webstore/detail/cookie-editor/hlkenndednhfkekhgcdicdfddnkalmdm)** Chrome extension (free)
2. Go to [alltrails.com](https://www.alltrails.com) while logged in
3. Click the Cookie-Editor icon → click **Export** (copies JSON to clipboard)
4. Create a file called `cookies.json` in this folder and paste the contents

> **Note:** If AllTrails shows you a slider/captcha challenge in your browser, solve it, then re-export `cookies.json`. The cookies expire after a few weeks so you may need to redo this step occasionally.

---

## Usage

```bash
python map.py <alltrails-trail-url>
```

**Example:**
```bash
python map.py https://www.alltrails.com/trail/us/colorado/bear-lake-trail
```

It will:
1. Open Chrome briefly to load the trail page and find the photo API endpoint
2. Ask how many photos you want (hit Enter for 2000, or type a number or `all`)
3. Fetch the photos and build the map
4. Open the map automatically in your browser
5. Cache the results so the next run on the same trail is instant

### Flags

| Flag | Description |
|------|-------------|
| `--refresh` | Re-fetch photos from AllTrails instead of using the cache |
| `--max 5000` | Skip the prompt and fetch exactly N photos |
| `--trail-only` | Show only photos tagged to this specific trail (excludes photos from nearby connecting trails) |
| `--debug` | Save raw API responses to `debug/` folder for troubleshooting |

**Examples:**
```bash
# Use cached data (instant)
python map.py https://www.alltrails.com/trail/us/colorado/bear-lake-trail

# Force re-fetch
python map.py https://www.alltrails.com/trail/us/colorado/bear-lake-trail --refresh

# Fetch 5000 photos, no prompt
python map.py https://www.alltrails.com/trail/us/colorado/bear-lake-trail --max 5000
```

---

## Using the Map

### Map controls
- **Scroll** to zoom in/out
- **Click a cluster** (numbered circle) to fan out the photos at that spot
- **Click a camera icon** to open the photo popup
- **Click the expand icon** (⤢) in the popup to view the photo full-screen
- **Press Esc** to close the full-screen photo, or again to close the popup

### Tile layers (top of sidebar)
| Button | Best for |
|--------|----------|
| Street | General overview |
| Satellite | Seeing actual terrain and water |
| Topo | Elevation contours |
| USGS | Streams, trail names, contours — best for fishing/scouting |

### Sidebar
- Shows thumbnails for all photos **in the current map view**
- Updates automatically as you pan and zoom
- **Click any thumbnail** to fly to that photo's location and open its popup
- Toggle between **3-column** (grid icon) and **1-column** (square icon) for larger thumbnails

### Tips
- The photo count covers the **full trail network** in the area, not just the one trail — so you'll see photos from connecting trails nearby too
- For dense clusters, zoom in first to break them into smaller groups, then click to spiderfy
- The USGS layer clearly labels creek/stream names — useful for identifying fishing spots

---

## Files

| File | Purpose |
|------|---------|
| `map.py` | Main script |
| `config.json` | Your AllTrails session cookie |
| `cookies.json` | Full cookie export from Cookie-Editor |
| `cache/` | Cached photo data per trail (JSON) |
| `output/` | Generated map HTML files, one per trail |
| `debug/` | Raw API responses saved with `--debug` |
| `streamlit/app.py` | Streamlit web app version |

---

## Re-doing the cookie setup

If the script stops working (usually because cookies expired):

1. Go to [alltrails.com](https://www.alltrails.com) in Chrome
2. If you see a slider challenge, solve it
3. Click Cookie-Editor → **Export** → paste into `cookies.json`
4. Optionally update `_alltrails_session` in `config.json` too
5. Run with `--refresh` to force a fresh fetch
