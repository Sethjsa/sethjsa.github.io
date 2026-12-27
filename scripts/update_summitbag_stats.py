#!/usr/bin/env python3
"""Pull Strava activities and extract Summit Bag stats from their descriptions.

Summit Bag (summitbag.com) appends a line like this to each Strava activity
description it processes:

    (peak) Kusushidake Peak (3,725 m) * (peak) Joujugatake Peak (3,734 m) * ...
    (foot) 2026 = 28,693 m | (globe) summitbag.com

This script pulls recent Strava activities via the Strava API, parses those
lines out of each activity's description, and merges the results into
_data/summitbag_stats.yml, which the site reads at build time.

Strava's default rate limit (non-upload endpoints) is 100 requests / 15 min
and 1,000 requests / day. A full-history backfill can easily need more
requests than fit in a single day, so --full is resumable: it walks the
activity history oldest-to-newest, checkpoints progress after every request,
and stops cleanly (exit 0) once it hits the daily budget, picking back up
from the checkpoint on the next run. Once a full backfill finishes, later
runs (with or without --full) just process new activities incrementally.

Usage:
    python scripts/update_summitbag_stats.py            # incremental: only activities since last run
    python scripts/update_summitbag_stats.py --full      # backfill entire history (resumable across runs)

Requires environment variables:
    STRAVA_CLIENT_ID
    STRAVA_CLIENT_SECRET
    STRAVA_REFRESH_TOKEN
"""
import argparse
import collections
import csv
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = REPO_ROOT / "_data" / "summitbag_stats.yml"
ACTIVITIES_FILE = REPO_ROOT / "_data" / "summitbag_activities.json"
DOBIH_FILE = REPO_ROOT / "scripts" / "data" / "dobih_hills.csv"
GLOBAL_PEAKS_FILE = REPO_ROOT / "scripts" / "data" / "global_peaks.csv"
WORLD_MAP_DATA = REPO_ROOT / "scripts" / "data" / "world_110m.json"
COUNTRIES_MAP_SVG = REPO_ROOT / "_includes" / "frags" / "countries_map.svg"
COUNTRIES_MANUAL_FILE = REPO_ROOT / "_data" / "countries_visited.yml"

# Coordinates (lat, lng) for small islands/city-states omitted from 110m world
# polygons, rendered as small markers when visited.
SMALL_TERRITORY_COORDS = {
    "MT": (35.9, 14.4),
    "SG": (1.35, 103.82),
    "IM": (54.23, -4.55),
    "FO": (62.0, -6.8),
    "LU": (49.8, 6.13),
}

# Ordered list of British & Irish hill lists to report coverage for (codes
# match DoBIH v18.6 classification columns; "Manx" is synthetic for all DoBIH
# hills on the Isle of Man, Country == "M"). Only lists with >= 1 bagged hill
# are emitted to summitbag_stats.yml.
DOBIH_LISTS = [
    ("M", "Munros"),
    ("C", "Corbetts"),
    ("G", "Grahams"),
    ("D", "Donalds"),
    ("W", "Wainwrights"),
    ("WO", "Wainwright Outlying Fells"),
    ("B", "Birketts"),
    ("Hew", "Hewitts"),
    ("N", "Nuttalls"),
    ("Manx", "Manx Hills"),
    ("Ma", "Marilyns"),
    ("Hu", "Humps"),
    ("Sim", "Simms"),
    ("E", "Ethels"),
    ("Dew", "Deweys"),
    ("Fel", "Fellrangers"),
    ("CoH", "County Tops"),
]

# Per-country DoBIH breakdown (codes match DoBIH Country column; "ES" border
# hills count in both England and Scotland).
DOBIH_COUNTRIES = [
    ("E", "England", "🏴󠁧󠁢󠁥󠁮󠁧󠁿"),
    ("S", "Scotland", "🏴󠁧󠁢󠁳󠁣󠁴󠁿"),
    ("W", "Wales", "🏴󠁧󠁢󠁷󠁬󠁳󠁿"),
    ("M", "Isle of Man", "🇮🇲"),
]

# Global peak lists from scripts/data/global_peaks.csv (code, display name,
# canonical total if known else None to use CSV count).
GLOBAL_LISTS = [
    ("JP100", "Japan 100 Famous", 100),
    ("CO14", "Colorado 14ers", 58),
    ("CHP", "Country Highpoints", None),
]
GLOBAL_MATCH_RADIUS_M = 250.0

# Outdoor human-powered/land activity types eligible for hill-bagging matches
# (excludes indoor/virtual activities and lift-served downhill skiing).
DOBIH_ACTIVITY_TYPES = {
    "Run", "TrailRun",
    "Hike", "Walk", "Snowshoe",
    "Ride", "MountainBikeRide", "GravelRide", "EBikeRide",
    "NordicSki", "BackcountrySki",
}
DOBIH_MATCH_RADIUS_M = 120.0

# Country name (as Strava's geocoder returns it) -> ISO 3166-1 alpha-2, for
# building a flag emoji. Not exhaustive - extend as new countries show up.
COUNTRY_TO_ISO2 = {
    "Japan": "JP", "United Kingdom": "GB", "Isle of Man": "IM", "Ireland": "IE",
    "United States": "US", "United States of America": "US", "Iceland": "IS",
    "Faroe Islands": "FO", "Denmark": "DK", "France": "FR", "Germany": "DE",
    "Netherlands": "NL", "Belgium": "BE", "Czechia": "CZ", "Czech Republic": "CZ",
    "Finland": "FI", "Sweden": "SE", "Norway": "NO", "Singapore": "SG",
    "Indonesia": "ID", "Malta": "MT", "Spain": "ES", "Italy": "IT",
    "Portugal": "PT", "Switzerland": "CH", "Austria": "AT", "Poland": "PL",
    "South Korea": "KR", "Korea": "KR", "Canada": "CA", "Mexico": "MX",
    "Luxembourg": "LU", "China": "CN", "Slovenia": "SI", "Croatia": "HR",
    "Greece": "GR", "New Zealand": "NZ", "Australia": "AU", "Estonia": "EE",
    "Hungary": "HU", "Morocco": "MA", "Latvia": "LV", "Lithuania": "LT",
    "Slovakia": "SK", "Romania": "RO", "Bulgaria": "BG", "Turkey": "TR",
    "Thailand": "TH", "Vietnam": "VN", "Malaysia": "MY", "Taiwan": "TW",
    "India": "IN", "Nepal": "NP", "South Africa": "ZA", "Brazil": "BR",
    "Argentina": "AR", "Chile": "CL", "Peru": "PE", "Montenegro": "ME",
    "Qatar": "QA",
}

COUNTRY_NAME_NORMALIZE = {
    "United States of America": "United States",
    "Czechia": "Czech Republic",
}

COUNTRIES_GEOJSON_URL = "https://raw.githubusercontent.com/datasets/geo-countries/main/data/countries.geojson"
COUNTRIES_LOCAL_CACHE = Path("/tmp/countries.geojson")


def _pip_ring(x, y, ring):
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _pip_poly(x, y, poly):
    if not _pip_ring(x, y, poly[0]):
        return False
    for hole in poly[1:]:
        if _pip_ring(x, y, hole):
            return False
    return True


def fetch_country_polygons():
    """Load country polygons (from local /tmp cache if present, else from
    datasets/geo-countries) for pure-Python point-in-polygon reverse geocoding."""
    if COUNTRIES_LOCAL_CACHE.exists():
        with open(COUNTRIES_LOCAL_CACHE, encoding="utf-8") as f:
            gj = json.load(f)
    else:
        req = urllib.request.Request(COUNTRIES_GEOJSON_URL, headers={"User-Agent": "sethjsa.github.io stats script"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            gj = json.loads(resp.read().decode("utf-8"))
    countries = []
    for feat in gj["features"]:
        name = feat["properties"].get("name") or feat["properties"].get("ADMIN")
        if not name:
            continue
        name = COUNTRY_NAME_NORMALIZE.get(name, name)
        g = feat["geometry"]
        polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        xs = [pt[0] for poly in polys for pt in poly[0]]
        ys = [pt[1] for poly in polys for pt in poly[0]]
        countries.append((name, min(xs), max(xs), min(ys), max(ys), polys))
    return countries


def country_for_latlng(lat, lng, countries):
    if lat is None or lng is None:
        return None
    # Small island archipelago fallback where coastal start points fall slightly
    # outside coarse land polygons.
    if 61.3 <= lat <= 62.5 and -7.8 <= lng <= -6.2:
        return "Faroe Islands"
    if not countries:
        return None
    for name, minx, maxx, miny, maxy, polys in countries:
        if minx <= lng <= maxx and miny <= lat <= maxy:
            for poly in polys:
                if _pip_poly(lng, lat, poly):
                    return name
    return None


def flag_for_country(country_name):
    iso2 = COUNTRY_TO_ISO2.get(country_name)
    if not iso2:
        return None
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in iso2)


GEONAMES_CITIES_URL = "https://download.geonames.org/export/dump/cities15000.zip"


def fetch_cities_gazetteer():
    """Strava's location_city often comes back null, but start_latlng is
    still populated - so reverse-geocode ourselves against a public
    gazetteer (GeoNames, cities with population > 15,000) rather than
    depending on Strava's field."""
    req = urllib.request.Request(GEONAMES_CITIES_URL, headers={"User-Agent": "sethjsa.github.io stats script"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        zip_bytes = resp.read()
    cities = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        with zf.open("cities15000.txt") as f:
            reader = csv.reader(io.TextIOWrapper(f, encoding="utf-8"), delimiter="\t")
            for row in reader:
                # GeoNames dump columns: geonameid, name, asciiname, ...,
                # latitude(4), longitude(5), ...
                name, lat, lng = row[1], float(row[4]), float(row[5])
                cities.append((name, lat, lng))
    return cities


def nearest_city(lat, lng, cities):
    if lat is None or lng is None or not cities:
        return None
    lat_scale = math.cos(math.radians(lat))
    best_name, best_dist = None, None
    for name, city_lat, city_lng in cities:
        d = (city_lat - lat) ** 2 + ((city_lng - lng) * lat_scale) ** 2
        if best_dist is None or d < best_dist:
            best_name, best_dist = name, d
    return best_name

TOKEN_URL = "https://www.strava.com/oauth/token"
API_BASE = "https://www.strava.com/api/v3"

PEAK_RE = re.compile(r"⛰️\s*([^•\n]+?)\s*\(\s*([\d,]+)\s*m\s*\)")

# Summit Bag's peak database doesn't cover Mt Rinjani (Lombok, Indonesia) -
# no "⛰️" segment was ever appended to these activities' descriptions, even
# though the GPS elevation (elev_high on the summit-day activity) matches
# Rinjani's real 3,726m summit almost exactly. Filled in manually rather
# than left as a permanent gap. Keyed by Strava activity_id, not name, so
# it applies only to that specific ascent.
MANUAL_PEAK_OVERRIDES = {
    14351074800: [("Mt Rinjani", 3726)],  # "Mt Rinjani Day 2" - Crater Rim - Summit - Crater Lake
    17791096135: [("Kaunispää", 438)],   # "225' XC Skate - Day out in Saariselkä" - elev_high 450m
}

RUN_TYPES = {"Run", "TrailRun", "VirtualRun"}
RIDE_TYPES = {"Ride", "MountainBikeRide", "GravelRide", "EBikeRide", "VirtualRide", "Velomobile", "Handcycle"}
HIKE_TYPES = {"Hike", "Walk", "Snowshoe"}
XC_SKI_TYPES = {"NordicSki", "BackcountrySki"}
SKI_TYPES = {"AlpineSki", "BackcountrySki", "NordicSki", "Snowboard"}

# Strava's actual default limits (non-upload endpoints): 100 req / 15 min,
# 1,000 req / day. Stay just under both.
MAX_REQUESTS_PER_WINDOW = 95
WINDOW_SECONDS = 900
DAILY_REQUEST_BUDGET = 950

_request_times = collections.deque()
_request_count = 0


class BudgetExceeded(Exception):
    pass


def _throttle():
    global _request_count
    if _request_count >= DAILY_REQUEST_BUDGET:
        raise BudgetExceeded()
    now = time.monotonic()
    while _request_times and now - _request_times[0] > WINDOW_SECONDS:
        _request_times.popleft()
    if len(_request_times) >= MAX_REQUESTS_PER_WINDOW:
        sleep_for = WINDOW_SECONDS - (now - _request_times[0]) + 1
        print(f"  rate limit pacing: sleeping {sleep_for:.0f}s", file=sys.stderr)
        time.sleep(max(sleep_for, 0))
    _request_times.append(time.monotonic())
    _request_count += 1


_token_cache = {"token": None, "obtained_at": 0.0}
# Refresh well before Strava's stated 6h expiry - long runs (rate-limit
# pacing can stretch this to 1-2+ hours) shouldn't get caught out by a
# stale token, whatever the exact cause of any individual expiry.
TOKEN_REFRESH_INTERVAL = 2700  # 45 minutes


def _valid_access_token(force=False):
    now = time.monotonic()
    if force or _token_cache["token"] is None or now - _token_cache["obtained_at"] > TOKEN_REFRESH_INTERVAL:
        _token_cache["token"] = _fetch_access_token()
        _token_cache["obtained_at"] = now
    return _token_cache["token"]


def _fetch_access_token():
    client_id = os.environ["STRAVA_CLIENT_ID"]
    client_secret = os.environ["STRAVA_CLIENT_SECRET"]
    refresh_token = os.environ["STRAVA_REFRESH_TOKEN"]
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload["access_token"]


def _get(url, params=None):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    _throttle()
    for attempt in range(3):
        token = _valid_access_token(force=(attempt > 0))
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                # Token expired/invalid earlier than expected - force a fresh
                # one and retry once before giving up.
                print("  401 unauthorized - refreshing token and retrying", file=sys.stderr)
                continue
            if e.code == 429:
                # We already pace to stay under the 15-min window limit, so a 429
                # here means we've hit Strava's daily cap. Retrying won't help for
                # hours - stop cleanly now instead of burning the job timeout.
                print("  429 rate limited despite pacing - daily quota hit, stopping run", file=sys.stderr)
                raise BudgetExceeded()
            if e.code >= 500 and attempt < 2:
                wait = 10 * (attempt + 1)
                print(f"  {e.code} error, retrying in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"Failed to fetch {url} after retries")


def list_activity_summaries(after_epoch=None):
    """Return activity summaries (id, sport_type, start_date), oldest first."""
    page = 1
    out = []
    while True:
        params = {"per_page": 100, "page": page}
        if after_epoch is not None:
            params["after"] = after_epoch
        batch = _get(f"{API_BASE}/athlete/activities", params)
        if not batch:
            break
        out.extend(batch)
        page += 1
    out.sort(key=lambda a: a["start_date"])
    return out


def get_activity_detail(activity_id):
    return _get(f"{API_BASE}/activities/{activity_id}")


def bucket_for(sport_type):
    if sport_type in RUN_TYPES:
        return "Run"
    if sport_type in RIDE_TYPES:
        return "Ride"
    if sport_type in HIKE_TYPES:
        return "Hike"
    if sport_type in SKI_TYPES:
        return "Ski"
    return "Other"


def elevation_bucket_for(sport_type):
    """Bucket for elevation gain stats. Excludes lift-served downhill
    (AlpineSki, Snowboard) and non-uphill/water sports; keeps human-powered
    XC/backcountry skiing as its own 'XC Ski' category."""
    if sport_type in RUN_TYPES:
        return "Run"
    if sport_type in RIDE_TYPES:
        return "Ride"
    if sport_type in HIKE_TYPES:
        return "Hike"
    if sport_type in XC_SKI_TYPES:
        return "XC Ski"
    return None


def parse_description(description):
    """Return list of (name, height_m) peaks parsed from a Summit Bag description."""
    if not description:
        return []
    return [(name.strip(), int(height.replace(",", ""))) for name, height in PEAK_RE.findall(description)]


def peak_key(activity_id, name, date):
    # Peak NAMES are not unique ascents - the same hill gets climbed on
    # different days, and each ascent should be kept, not overwrite the
    # last one. Key by (activity, name) so repeats are distinct entries;
    # fall back to (date, name) only for legacy entries with no activity_id.
    if activity_id:
        return f"{activity_id}:{name}"
    return f"{date}:{name}"


def load_state():
    state = {
        "last_processed_epoch": 0,
        "backfill_cursor_epoch": 0,
        "full_backfill_complete": False,
        "peaks": {},
        "activities": {},
        "cached_cities": {},
        "cached_countries": [],
    }
    if DATA_FILE.exists():
        with open(DATA_FILE) as f:
            raw = yaml.safe_load(f) or {}
        state["last_processed_epoch"] = raw.get("last_processed_epoch", 0)
        state["backfill_cursor_epoch"] = raw.get("backfill_cursor_epoch", 0)
        state["full_backfill_complete"] = raw.get("full_backfill_complete", False)
        state["peaks"] = {
            peak_key(p.get("activity_id"), p["name"], p["date"]): p
            for p in raw.get("peaks", [])
        }
        state["cached_cities"] = {
            a["id"]: a["location_city"]
            for a in raw.get("recent_public_activities", [])
            if a.get("id") and a.get("location_city")
        }
        state["cached_countries"] = [
            c["name"] for c in (raw.get("countries_visited") or {}).get("countries", [])
            if c.get("name")
        ]
    if ACTIVITIES_FILE.exists():
        with open(ACTIVITIES_FILE) as f:
            raw_activities = json.load(f)
        state["activities"] = {a["id"]: a for a in raw_activities}
    return state


def _decode_polyline(encoded):
    points = []
    index = lat = lng = 0
    length = len(encoded)
    while index < length:
        result, shift = 1, 0
        while True:
            b = ord(encoded[index]) - 63 - 1
            index += 1
            result += b << shift
            shift += 5
            if b < 0x1f:
                break
        lat += ~(result >> 1) if (result & 1) else (result >> 1)

        result, shift = 1, 0
        while True:
            b = ord(encoded[index]) - 63 - 1
            index += 1
            result += b << shift
            shift += 5
            if b < 0x1f:
                break
        lng += ~(result >> 1) if (result & 1) else (result >> 1)

        points.append((lat * 1e-5, lng * 1e-5))
    return points


def _point_to_segment_m(plat, plng, lat1, lng1, lat2, lng2):
    """Approximate distance in metres from point P to segment AB using a local
    equirectangular projection (accurate to <0.5% at hill-matching distances)."""
    m_per_deg_lat = 111320.0
    m_per_deg_lng = 111320.0 * math.cos(math.radians(plat))
    ax, ay = (lng1 - plng) * m_per_deg_lng, (lat1 - plat) * m_per_deg_lat
    bx, by = (lng2 - plng) * m_per_deg_lng, (lat2 - plat) * m_per_deg_lat
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq == 0.0:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg_len_sq))
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(cx, cy)


def _match_activities_to_hills(activities, grid, radius_m, bbox=None):
    """Return (counts, latest_activity) where counts maps hill_id -> number of
    distinct outdoor activities passing within `radius_m`, and latest_activity
    maps hill_id -> most recent matching Strava activity_id."""
    counts = collections.Counter()
    latest_act = {}
    latest_date = {}
    lat_pad = radius_m / 111320.0 + 0.001
    lng_pad = lat_pad * 2.0
    for a in activities:
        st = a.get("sport_type") or a.get("type")
        if st not in DOBIH_ACTIVITY_TYPES:
            continue
        poly = a.get("map_summary_polyline")
        if not poly:
            continue
        pts = _decode_polyline(poly)
        if not pts:
            continue
        if bbox is not None:
            min_lat, max_lat, min_lng, max_lng = bbox
            lats = [p[0] for p in pts]
            lngs = [p[1] for p in pts]
            if max(lats) < min_lat or min(lats) > max_lat or max(lngs) < min_lng or min(lngs) > max_lng:
                continue
        cells = set()
        for lat, lng in pts:
            gx, gy = int(math.floor(lat / 0.05)), int(math.floor(lng / 0.05))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    cells.add((gx + dx, gy + dy))
        matched_this_activity = set()
        for cell in cells:
            for hill in grid.get(cell, ()):
                hid = hill["id"]
                if hid in matched_this_activity:
                    continue
                hlat, hlng = hill["lat"], hill["lng"]
                for i in range(len(pts)):
                    lat1, lng1 = pts[i]
                    if i + 1 < len(pts):
                        lat2, lng2 = pts[i + 1]
                        if (
                            min(lat1, lat2) - lat_pad <= hlat <= max(lat1, lat2) + lat_pad
                            and min(lng1, lng2) - lng_pad <= hlng <= max(lng1, lng2) + lng_pad
                        ):
                            if _point_to_segment_m(hlat, hlng, lat1, lng1, lat2, lng2) <= radius_m:
                                matched_this_activity.add(hid)
                                break
                    else:
                        if abs(lat1 - hlat) < lat_pad and abs(lng1 - hlng) < lng_pad:
                            if _point_to_segment_m(hlat, hlng, lat1, lng1, lat1, lng1) <= radius_m:
                                matched_this_activity.add(hid)
                                break
        adate = a.get("start_date", "")
        aid = a.get("id")
        for hid in matched_this_activity:
            counts[hid] += 1
            if aid and adate >= latest_date.get(hid, ""):
                latest_date[hid] = adate
                latest_act[hid] = aid
    return counts, latest_act


def compute_dobih_coverage(activities):
    """Match outdoor activity polylines against the compact DoBIH hill CSV and
    return (hill_lists, country_hills) with bagged summit names, heights, and
    repeat climb counts."""
    if not DOBIH_FILE.exists():
        return [], []

    hills = []
    list_totals = collections.Counter()
    country_totals = collections.Counter()
    grid = collections.defaultdict(list)
    with open(DOBIH_FILE, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            lat = float(row["lat"])
            lng = float(row["lng"])
            height_m = round(float(row["metres"])) if row.get("metres") else 0
            country = row.get("country", "")
            codes = [c for c in row["lists"].split(",") if c]
            if country == "M":
                codes.append("Manx")
            countries = ["E", "S"] if country == "ES" else ([country] if country else [])
            hill = {
                "id": row["id"],
                "name": row["name"],
                "height_m": height_m,
                "lat": lat,
                "lng": lng,
                "codes": codes,
                "countries": countries,
            }
            hills.append(hill)
            for c in codes:
                list_totals[c] += 1
            for c in countries:
                country_totals[c] += 1
            grid[(int(math.floor(lat / 0.05)), int(math.floor(lng / 0.05)))].append(hill)

    climb_counts, latest_acts = _match_activities_to_hills(
        activities, grid, DOBIH_MATCH_RADIUS_M, bbox=(49.0, 61.5, -11.0, 2.5)
    )

    bagged_by_list = collections.defaultdict(list)
    bagged_by_country = collections.defaultdict(list)
    for hill in hills:
        cnt = climb_counts.get(hill["id"], 0)
        if cnt > 0:
            entry = {
                "name": hill["name"],
                "height_m": hill["height_m"],
                "count": cnt,
                "activity_id": latest_acts.get(hill["id"]),
            }
            for c in hill["codes"]:
                bagged_by_list[c].append(entry)
            for c in hill["countries"]:
                bagged_by_country[c].append(entry)

    def build_groups(spec, totals, bagged_map):
        groups = []
        for item in spec:
            code, label = item[0], item[1]
            flag = item[2] if len(item) > 2 else None
            summits = sorted(bagged_map.get(code, []), key=lambda s: (-s["height_m"], s["name"]))
            total = totals.get(code, 0)
            if summits and total > 0:
                entry = {
                    "code": code,
                    "name": label,
                    "bagged": len(summits),
                    "total": total,
                    "pct": round(len(summits) / total * 100, 1),
                    "summits": summits,
                }
                if flag:
                    entry["flag"] = flag
                groups.append(entry)
        groups.sort(key=lambda r: (r["pct"], r["bagged"]), reverse=True)
        return groups

    return (
        build_groups(DOBIH_LISTS, list_totals, bagged_by_list),
        build_groups(DOBIH_COUNTRIES, country_totals, bagged_by_country),
    )


def _is_lift_ski_peak(peak, activities_by_id):
    if peak.get("type") != "Ski":
        return False
    a = activities_by_id.get(peak.get("activity_id"))
    if a and (a.get("sport_type") or a.get("type")) in XC_SKI_TYPES:
        return False
    return True


def _norm_peak_name(s):
    """Normalize peak names for cross-source matching (strip diacritics,
    prefixes like Mt./Mount, parentheticals, and punctuation)."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\b(mount|mt\.?|peak|san|dake|yama)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def compute_global_coverage(activities, peaks_sorted):
    """Match outdoor activity polylines AND bagged Summit Bag peaks against
    scripts/data/global_peaks.csv for curated global lists (Hyakumeizan,
    Colorado 14ers, Country Highpoints), and group all non-UK bagged peaks by
    reverse-geocoded country."""
    global_lists = []
    if GLOBAL_PEAKS_FILE.exists():
        peaks = []
        list_totals = collections.Counter()
        grid = collections.defaultdict(list)
        with open(GLOBAL_PEAKS_FILE, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                lat = float(row["lat"])
                lng = float(row["lng"])
                height_m = round(float(row["metres"])) if row.get("metres") else 0
                country = row.get("country", "")
                codes = [c for c in row["lists"].split(",") if c]
                pk = {
                    "id": row["id"],
                    "name": row["name"],
                    "norm": _norm_peak_name(row["name"]),
                    "height_m": height_m,
                    "lat": lat,
                    "lng": lng,
                    "country": country,
                    "codes": codes,
                }
                peaks.append(pk)
                for c in codes:
                    list_totals[c] += 1
                grid[(int(math.floor(lat / 0.05)), int(math.floor(lng / 0.05)))].append(pk)

        climb_counts, latest_acts = _match_activities_to_hills(activities, grid, GLOBAL_MATCH_RADIUS_M)

        # Also match bagged peaks by normalized name + country so peaks whose
        # short summit spur was simplified away in Strava's summary_polyline
        # (e.g. Mt. Washiba) are still counted, and fill in missing elevations.
        act_by_id = {a["id"]: a for a in activities}
        peak_heights = {}
        peak_name_counts = collections.Counter()
        peak_name_act = {}
        for p in peaks_sorted:
            if p.get("type") == "Ski":
                continue
            p_country = p.get("location_country")
            p_norm = _norm_peak_name(p["name"])
            if not p_norm:
                continue
            a = act_by_id.get(p.get("activity_id"))
            a_ll = a.get("start_latlng") if a else None
            for pk in peaks:
                if p_country and pk["country"] and p_country != pk["country"]:
                    continue
                # Guard against same-name peaks in different regions (e.g.
                # Mount Tsurugi in Toyama vs Tokushima, or Mount Kita in
                # Southern Alps vs Kita-Hotaka in Northern Alps).
                if a_ll and (abs(a_ll[0] - pk["lat"]) > 0.35 or abs(a_ll[1] - pk["lng"]) > 0.35):
                    continue
                # Match exact normalized name, or explicit summit-subpeak
                # forms (e.g. "kengamine fuji" -> "fuji", "okuhotaka" -> "hotaka")
                # without matching generic directional prefixes like "kita".
                matched = (
                    p_norm == pk["norm"]
                    or (pk["norm"] == "fuji" and "fuji" in p_norm.split())
                    or (pk["norm"] == "hotaka" and p_norm == "okuhotaka")
                )
                if matched:
                    peak_name_counts[pk["id"]] += 1
                    if p.get("activity_id"):
                        peak_name_act[pk["id"]] = p["activity_id"]
                    if p.get("height_m", 0) > peak_heights.get(pk["id"], 0):
                        peak_heights[pk["id"]] = p["height_m"]

        bagged_by_list = collections.defaultdict(list)
        for pk in peaks:
            cnt = max(climb_counts.get(pk["id"], 0), peak_name_counts.get(pk["id"], 0))
            if cnt > 0:
                h = pk["height_m"] or peak_heights.get(pk["id"], 0)
                aid = latest_acts.get(pk["id"]) or peak_name_act.get(pk["id"])
                entry = {"name": pk["name"], "height_m": h, "count": cnt, "activity_id": aid}
                for c in pk["codes"]:
                    bagged_by_list[c].append(entry)

        for code, label, canonical_total in GLOBAL_LISTS:
            summits = sorted(bagged_by_list.get(code, []), key=lambda s: (-s["height_m"], s["name"]))
            total = canonical_total or list_totals.get(code, 0)
            if summits and total > 0:
                global_lists.append({
                    "code": code,
                    "name": label,
                    "bagged": len(summits),
                    "total": total,
                    "pct": round(len(summits) / total * 100, 1),
                    "summits": summits,
                })
        global_lists.sort(key=lambda r: (r["pct"], r["bagged"]), reverse=True)

    # Worldwide by country: aggregate all non-UK/Isle-of-Man bagged peaks from
    # Summit Bag (excluding lift-served downhill Ski), grouped by reverse-geocoded
    # country, with repeat climb counts.
    act_by_id = {a["id"]: a for a in activities}
    by_country_tally = collections.defaultdict(collections.Counter)
    by_country_act = collections.defaultdict(dict)
    for p in peaks_sorted:
        if _is_lift_ski_peak(p, act_by_id):
            continue
        country = p.get("location_country")
        if not country or country in ("United Kingdom", "Isle of Man"):
            continue
        key = (p["name"], p["height_m"])
        by_country_tally[country][key] += 1
        if p.get("activity_id"):
            by_country_act[country][key] = p["activity_id"]

    global_countries = []
    for country, tally in by_country_tally.items():
        summits_sorted = sorted(
            [
                {
                    "name": n,
                    "height_m": h,
                    "count": cnt,
                    "activity_id": by_country_act[country].get((n, h)),
                }
                for (n, h), cnt in tally.items()
            ],
            key=lambda s: (-s["height_m"], s["name"]),
        )
        global_countries.append({
            "name": country,
            "flag": flag_for_country(country),
            "bagged": len(summits_sorted),
            "summits": summits_sorted,
        })
    global_countries.sort(key=lambda r: (-r["bagged"], r["name"]))
    return global_lists, global_countries


def render_countries_map_svg(visited_country_names):
    """Render a lightweight inline SVG world map highlighting visited countries
    (plus small markers for visited islands/micro-states omitted from 110m)."""
    if not WORLD_MAP_DATA.exists():
        return
    with open(WORLD_MAP_DATA, encoding="utf-8") as f:
        world = json.load(f)

    visited_iso = {COUNTRY_TO_ISO2[c] for c in visited_country_names if c in COUNTRY_TO_ISO2}
    W, H = 720.0, 340.0
    LAT_MAX, LAT_MIN = 84.0, -58.0

    def proj(lng, lat):
        x = (lng + 180.0) / 360.0 * W
        y = (LAT_MAX - lat) / (LAT_MAX - LAT_MIN) * H
        return x, y

    rendered_iso = set()
    parts = [
        f'<svg class="countries-map-svg" viewBox="0 0 {int(W)} {int(H)}" role="img" aria-label="World map of visited countries" xmlns="http://www.w3.org/2000/svg">'
    ]
    for feat in world:
        iso2 = feat.get("iso2") or ""
        name = feat.get("name") or ""
        is_visited = iso2 in visited_iso
        if is_visited:
            rendered_iso.add(iso2)
        d_segs = []
        for ring in feat["polys"]:
            if len(ring) < 3:
                continue
            coords = []
            for lng, lat in ring:
                x, y = proj(lng, lat)
                coords.append(f"{x:.1f},{y:.1f}")
            d_segs.append("M" + "L".join(coords) + "Z")
        if not d_segs:
            continue
        cls = "cm-country cm-visited" if is_visited else "cm-country"
        safe_name = name.replace("&", "&amp;").replace("<", "&lt;")
        parts.append(f'<path class="{cls}" d="{" ".join(d_segs)}"><title>{safe_name}</title></path>')

    # Add small markers for visited micro-states / islands absent from 110m
    iso_to_name = {COUNTRY_TO_ISO2[c]: c for c in visited_country_names if c in COUNTRY_TO_ISO2}
    for iso2 in sorted(visited_iso - rendered_iso):
        if iso2 in SMALL_TERRITORY_COORDS:
            lat, lng = SMALL_TERRITORY_COORDS[iso2]
            x, y = proj(lng, lat)
            safe_name = iso_to_name.get(iso2, iso2).replace("&", "&amp;")
            parts.append(f'<circle class="cm-visited cm-dot" cx="{x:.1f}" cy="{y:.1f}" r="2.8"><title>{safe_name}</title></circle>')

    parts.append("</svg>\n")
    COUNTRIES_MAP_SVG.write_text("\n".join(parts), encoding="utf-8")


def save_state(state):
    peaks_sorted = sorted(state["peaks"].values(), key=lambda p: p["date"])

    # Backfill location_country and flag on peaks from their activity's
    # start_latlng (Strava frequently returns location_country=null).
    country_polys = None
    try:
        country_polys = fetch_country_polygons()
    except Exception as e:
        print(f"Failed to load country polygons ({e!r}) - using cached countries", file=sys.stderr)

    if country_polys:
        for p in peaks_sorted:
            if not p.get("location_country"):
                a = state["activities"].get(p.get("activity_id"))
                ll = a.get("start_latlng") if a else None
                if ll and len(ll) == 2:
                    c = country_for_latlng(ll[0], ll[1], country_polys)
                    if c:
                        p["location_country"] = c
                        p["flag"] = flag_for_country(c)
            elif not p.get("flag"):
                p["flag"] = flag_for_country(p["location_country"])

    latest_peaks = [dict(p) for p in reversed(peaks_sorted[-5:])]
    # A single day out often bags several peaks along one route (e.g. a
    # ridge walk) - only the highest of those should be a top-peaks
    # candidate, so one big day doesn't crowd out other days' ascents.
    highest_per_day = {}
    for p in peaks_sorted:
        if p["date"] not in highest_per_day or p["height_m"] > highest_per_day[p["date"]]["height_m"]:
            highest_per_day[p["date"]] = p

    top_peaks = []
    seen_names = set()
    for p in sorted(highest_per_day.values(), key=lambda p: p["height_m"], reverse=True):
        # Downhill skiing gets you to the top by lift, not by climbing it -
        # doesn't belong alongside hike/run/ride ascents in the highlight list.
        if p["type"] == "Ski":
            continue
        if p["name"] in seen_names:
            continue
        seen_names.add(p["name"])
        top_peaks.append(dict(p))
        if len(top_peaks) == 5:
            break
    public_activities = [
        # private defaults to unset on activity records captured before this
        # field existed - treat "unknown" as NOT public rather than assuming
        # it's safe to show, so a stale record is never accidentally exposed.
        a for a in state["activities"].values()
        if a.get("private") is False and a.get("start_date")
    ]
    public_activities.sort(key=lambda a: a["start_date"], reverse=True)
    recent5 = public_activities[:5]

    # Strava's own location_city often comes back null - reverse-geocode
    # from start_latlng instead, but only for the handful of activities
    # actually shown, not the whole archive.
    cities = None
    if any(a.get("location_city") is None and a.get("start_latlng") for a in recent5):
        try:
            cities = fetch_cities_gazetteer()
        except Exception as e:
            print(f"Failed to fetch city gazetteer ({e!r}) - city names will be omitted", file=sys.stderr)

    def city_for(a):
        if a.get("location_city"):
            return a["location_city"]
        latlng = a.get("start_latlng")
        if cities and latlng and len(latlng) == 2:
            return nearest_city(latlng[0], latlng[1], cities)
        return state.get("cached_cities", {}).get(a["id"])

    recent_public_activities = [
        {
            "id": a["id"],
            "name": a["name"],
            "sport_type": a.get("sport_type") or a.get("type"),
            "bucket": bucket_for(a.get("sport_type") or a.get("type")),
            "start_date_local": a.get("start_date_local"),
            "distance": a.get("distance"),
            "total_elevation_gain": a.get("total_elevation_gain"),
            "moving_time": a.get("moving_time"),
            "location_city": city_for(a),
            "map_summary_polyline": a.get("map_summary_polyline"),
        }
        for a in recent5
    ]

    # Compute yearly elevation gain directly from each activity's Strava
    # total_elevation_gain rather than parsing Summit Bag's "🦶⬆️ YYYY" line:
    # Summit Bag combines Hike, Walk, Run, and TrailRun into a single on-foot
    # counter, so storing that per-bucket double-counted Run and Hike.
    elevation_raw = {b: {} for b in ("Hike", "Run", "Ride", "XC Ski")}
    distance_raw = {b: {} for b in ("Hike", "Run", "Ride", "XC Ski")}
    for a in state["activities"].values():
        ebucket = elevation_bucket_for(a.get("sport_type") or a.get("type"))
        date_str = a.get("start_date_local") or a.get("start_date")
        if ebucket and date_str:
            year = int(date_str[:4])
            gain = a.get("total_elevation_gain") or 0
            if gain > 0:
                elevation_raw[ebucket][year] = elevation_raw[ebucket].get(year, 0.0) + gain
            dist_km = (a.get("distance") or 0) / 1000.0
            if dist_km > 0:
                distance_raw[ebucket][year] = distance_raw[ebucket].get(year, 0.0) + dist_km
    elevation = {
        b: {yr: round(v) for yr, v in sorted(by_year.items()) if round(v) > 0}
        for b, by_year in elevation_raw.items()
        if any(round(v) > 0 for v in by_year.values())
    }
    distance_by_year = {
        b: {yr: round(v) for yr, v in sorted(by_year.items()) if round(v) > 0}
        for b, by_year in distance_raw.items()
        if any(round(v) > 0 for v in by_year.values())
    }
    total_elevation_m = sum(
        m for by_year in elevation.values() for m in by_year.values()
    )

    distance_totals_km = {"Run": 0.0, "Ride": 0.0, "Hike": 0.0}
    daily_km = {k: collections.defaultdict(float) for k in ("Run", "Ride", "Hike")}
    outdoor_bucket_types = {
        "Run": {"Run", "TrailRun"},
        "Ride": {"Ride", "MountainBikeRide", "GravelRide", "EBikeRide"},
        "Hike": {"Hike", "Walk", "Snowshoe"},
    }
    for a in state["activities"].values():
        st = a.get("sport_type") or a.get("type")
        bucket = bucket_for(st)
        if bucket in distance_totals_km and a.get("distance"):
            km = a["distance"] / 1000.0
            distance_totals_km[bucket] += km
            if st in outdoor_bucket_types[bucket]:
                day = (a.get("start_date_local") or a.get("start_date") or "")[:10]
                if day:
                    daily_km[bucket][day] += km
    distance_totals_km = {k: round(v) for k, v in distance_totals_km.items()}

    def _eddington(day_map):
        vals = sorted(day_map.values(), reverse=True)
        e = 0
        for i, v in enumerate(vals, 1):
            if v >= i:
                e = i
            else:
                break
        return e

    outdoor_moving_secs = sum(
        (a.get("moving_time") or 0)
        for a in state["activities"].values()
        if (a.get("sport_type") or a.get("type")) in DOBIH_ACTIVITY_TYPES
    )
    outdoor_moving_hours = round(outdoor_moving_secs / 3600)
    outdoor_moving_days = round(outdoor_moving_secs / 86400)

    eddington_km = {k: _eddington(daily_km[k]) for k in ("Run", "Ride", "Hike")}

    # Biggest single-activity days (outdoor activities only)
    acts_list = list(state["activities"].values())
    act_by_id = {a["id"]: a for a in acts_list}
    biggest_days = []
    for label, types, field, div, unit in (
        ("Longest run", {"Run", "TrailRun"}, "distance", 1000.0, "km"),
        ("Longest ride", {"Ride", "MountainBikeRide", "GravelRide", "EBikeRide"}, "distance", 1000.0, "km"),
        ("Longest hike", {"Hike", "Walk", "Snowshoe"}, "distance", 1000.0, "km"),
        ("Biggest climb", DOBIH_ACTIVITY_TYPES, "total_elevation_gain", 1.0, "m"),
    ):
        cands = [a for a in acts_list if (a.get("sport_type") or a.get("type")) in types and (a.get(field) or 0) > 0]
        if cands:
            best = max(cands, key=lambda a: a.get(field) or 0)
            val = best[field] / div
            val_str = f"{round(val):,} {unit}" if unit == "m" else f"{val:.1f} {unit}"
            biggest_days.append({
                "label": label,
                "value": val_str,
                "name": best["name"],
                "date": best["start_date"][:10],
                "activity_id": best["id"],
            })
    summit_act_counts = collections.Counter(
        p["activity_id"] for p in peaks_sorted
        if p.get("activity_id") and not _is_lift_ski_peak(p, act_by_id)
    )
    if summit_act_counts:
        top_aid, top_cnt = summit_act_counts.most_common(1)[0]
        best_a = act_by_id.get(top_aid, {})
        biggest_days.append({
            "label": "Most summits",
            "value": f"{top_cnt} peaks",
            "name": best_a.get("name", ""),
            "date": (best_a.get("start_date") or "")[:10],
            "activity_id": top_aid,
        })

    # Countries visited: auto-detected from real outdoor GPS activities +
    # merged with manual additions in _data/countries_visited.yml.
    visited_country_names = set()
    if country_polys:
        for a in acts_list:
            st = a.get("sport_type") or a.get("type")
            if st not in DOBIH_ACTIVITY_TYPES:
                continue
            ll = a.get("start_latlng")
            if ll and len(ll) == 2:
                c = country_for_latlng(ll[0], ll[1], country_polys)
                if c:
                    visited_country_names.add(c)
    else:
        visited_country_names.update(state.get("cached_countries", []))
        for p in peaks_sorted:
            if p.get("location_country"):
                visited_country_names.add(p["location_country"])
    if COUNTRIES_MANUAL_FILE.exists():
        with open(COUNTRIES_MANUAL_FILE, encoding="utf-8") as f:
            manual = yaml.safe_load(f) or {}
        for c in manual.get("extra_countries", []) or []:
            visited_country_names.add(COUNTRY_NAME_NORMALIZE.get(c, c))
    # Exclude non-sovereign territories from the /195 UN denominator while
    # still showing their flags in the grid.
    NON_UN_TERRITORIES = {"Isle of Man", "Faroe Islands"}
    un_visited = [c for c in visited_country_names if c not in NON_UN_TERRITORIES]
    countries_visited = {
        "count": len(un_visited),
        "total": 195,
        "pct": round(len(un_visited) / 195 * 100, 1),
        "countries": [
            {"name": c, "flag": flag_for_country(c)}
            for c in sorted(visited_country_names)
            if flag_for_country(c)
        ],
    }

    hill_lists, country_hills = compute_dobih_coverage(state["activities"].values())
    global_lists, global_countries = compute_global_coverage(state["activities"].values(), peaks_sorted)
    all_countries = sorted(
        country_hills + global_countries,
        key=lambda r: (-r["bagged"], r["name"]),
    )

    # Most-climbed peaks across all non-lift-assisted ascents
    climb_tally = collections.Counter()
    peak_meta = {}
    for p in peaks_sorted:
        if _is_lift_ski_peak(p, act_by_id):
            continue
        key = (p["name"], p["height_m"])
        climb_tally[key] += 1
        peak_meta[key] = p
    most_climbed = [
        {
            "name": name,
            "height_m": height_m,
            "count": cnt,
            "flag": peak_meta[(name, height_m)].get("flag"),
            "activity_id": peak_meta[(name, height_m)].get("activity_id"),
        }
        for (name, height_m), cnt in climb_tally.most_common()
        if cnt > 1
    ][:5]

    out = {
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "last_processed_epoch": state["last_processed_epoch"],
        "backfill_cursor_epoch": state["backfill_cursor_epoch"],
        "full_backfill_complete": state["full_backfill_complete"],
        "peak_count": len(peaks_sorted),
        "latest_peaks": latest_peaks,
        "top_peaks": top_peaks,
        "most_climbed": most_climbed,
        "biggest_days": biggest_days,
        "hill_lists": hill_lists,
        "global_lists": global_lists,
        "summits_by_country": all_countries,
        "countries_visited": countries_visited,
        "peaks": peaks_sorted,
        "elevation": elevation,
        "distance": distance_by_year,
        "total_elevation_m": round(total_elevation_m),
        "distance_totals_km": distance_totals_km,
        "outdoor_moving_hours": outdoor_moving_hours,
        "outdoor_moving_days": outdoor_moving_days,
        "eddington_km": eddington_km,
        "recent_public_activities": recent_public_activities,
    }
    with open(DATA_FILE, "w") as f:
        f.write("# Auto-generated by scripts/update_summitbag_stats.py - do not hand-edit.\n")
        yaml.dump(out, f, sort_keys=False, allow_unicode=True)

    render_countries_map_svg(visited_country_names)

    activities_sorted = sorted(state["activities"].values(), key=lambda a: a["start_date"])
    with open(ACTIVITIES_FILE, "w") as f:
        json.dump(activities_sorted, f, indent=0, ensure_ascii=False)


def epoch_of(summary):
    return int(datetime.fromisoformat(summary["start_date"].replace("Z", "+00:00")).timestamp())


ACTIVITY_FIELDS = (
    "id", "name", "sport_type", "type", "start_date", "start_date_local", "timezone",
    "distance", "moving_time", "elapsed_time", "total_elevation_gain", "elev_high",
    "elev_low", "location_city", "location_state", "location_country", "start_latlng",
    "end_latlng", "average_speed", "max_speed", "kudos_count", "achievement_count",
    "comment_count", "photo_count", "athlete_count", "description", "private",
)


def process_activity(state, summary):
    detail = get_activity_detail(summary["id"])
    peaks = parse_description(detail.get("description"))
    peaks = peaks + MANUAL_PEAK_OVERRIDES.get(detail.get("id"), [])
    sport_type = summary.get("sport_type") or summary.get("type", "Other")
    bucket = bucket_for(sport_type)
    date = summary["start_date"][:10]
    country = detail.get("location_country")
    city = detail.get("location_city")
    flag = flag_for_country(country) if country else None

    for name, height_m in peaks:
        # Keyed per-ascent (activity + name), not just name - the same peak
        # gets climbed on different days and each ascent must be kept.
        # Overwrite (not insert-if-missing) so re-running over an
        # already-seen activity - e.g. after adding a new field - fills in
        # the gap instead of skipping it.
        key = peak_key(detail.get("id"), name, date)
        # If this peak was previously recorded before activity_id capture
        # existed (or before this activity had its detail fetched), it'll be
        # sitting under the legacy date:name key. Now that we have the real
        # activity, drop the legacy record so it doesn't linger as a duplicate.
        if detail.get("id"):
            legacy_key = peak_key(None, name, date)
            if legacy_key != key:
                state["peaks"].pop(legacy_key, None)
        state["peaks"][key] = {
            "name": name,
            "height_m": height_m,
            "type": bucket,
            "date": date,
            "location_city": city,
            "location_country": country,
            "flag": flag,
            "activity_id": detail.get("id"),
            "activity_name": detail.get("name"),
        }

    activity_record = {field: detail.get(field) for field in ACTIVITY_FIELDS}
    activity_record["peak_names"] = [name for name, _ in peaks]
    # Only the summary polyline (a coarse, already-simplified route) - the
    # full-resolution polyline is a much larger blob and unnecessary for a
    # small thumbnail map.
    activity_record["map_summary_polyline"] = (detail.get("map") or {}).get("summary_polyline")
    state["activities"][detail["id"]] = activity_record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--full", action="store_true", help="backfill entire activity history (resumable)")
    parser.add_argument(
        "--rebuild", action="store_true",
        help="recompute _data/summitbag_stats.yml from local _data/summitbag_activities.json without calling Strava",
    )
    parser.add_argument(
        "--refresh-recent-days", type=int, default=None,
        help="reprocess activities from the last N days even if already seen "
             "(cheap way to backfill newly-added fields onto recent activities "
             "without a full history re-scan)",
    )
    args = parser.parse_args()

    state = load_state()
    if args.rebuild:
        # Re-extract peaks from cached activity descriptions + manual overrides
        # (preserving any previously reverse-geocoded country/flag).
        for a in state["activities"].values():
            peaks = parse_description(a.get("description")) + MANUAL_PEAK_OVERRIDES.get(a.get("id"), [])
            if not peaks:
                continue
            sport_type = a.get("sport_type") or a.get("type", "Other")
            bucket = bucket_for(sport_type)
            date = a["start_date"][:10]
            for name, height_m in peaks:
                key = peak_key(a.get("id"), name, date)
                prev = state["peaks"].get(key, {})
                country = a.get("location_country") or prev.get("location_country")
                if not country and a.get("id") == 17791096135:
                    country = "Finland"
                elif not country and a.get("id") == 9524453258:
                    country = "Isle of Man"
                flag = flag_for_country(country) if country else prev.get("flag")
                state["peaks"][key] = {
                    "name": name,
                    "height_m": height_m,
                    "type": bucket,
                    "date": date,
                    "location_city": a.get("location_city") or prev.get("location_city"),
                    "location_country": country,
                    "flag": flag,
                    "activity_id": a.get("id"),
                    "activity_name": a.get("name"),
                }
        save_state(state)
        print(f"Rebuilt {DATA_FILE} from {len(state['activities'])} cached activities", file=sys.stderr)
        return
    exhausted = False
    unexpected_error = None

    try:
        if args.refresh_recent_days is not None:
            cutoff = int(time.time()) - args.refresh_recent_days * 86400
            summaries = list_activity_summaries(cutoff)
            print(f"Refreshing {len(summaries)} activities from the last {args.refresh_recent_days} days", file=sys.stderr)
            for summary in summaries:
                process_activity(state, summary)
        elif args.full and not state["full_backfill_complete"]:
            summaries = list_activity_summaries(None)
            todo = [s for s in summaries if epoch_of(s) > state["backfill_cursor_epoch"]]
            print(f"Full backfill: {len(todo)} activities remaining (of {len(summaries)} total)", file=sys.stderr)
            for summary in todo:
                process_activity(state, summary)
                epoch = epoch_of(summary)
                state["backfill_cursor_epoch"] = epoch
                state["last_processed_epoch"] = max(state["last_processed_epoch"], epoch)
            state["full_backfill_complete"] = True
            print("Full backfill complete", file=sys.stderr)
        else:
            summaries = list_activity_summaries(state["last_processed_epoch"])
            print(f"Found {len(summaries)} new activities to check", file=sys.stderr)
            for summary in summaries:
                process_activity(state, summary)
                state["last_processed_epoch"] = max(state["last_processed_epoch"], epoch_of(summary))
    except BudgetExceeded:
        exhausted = True
        print(f"Hit daily request budget ({DAILY_REQUEST_BUDGET}) - saving progress, will resume next run", file=sys.stderr)
    except Exception as e:
        # Whatever went wrong, don't throw away the progress made so far -
        # save it, then still surface the failure so CI shows it clearly.
        unexpected_error = e
        print(f"Unexpected error ({e!r}) - saving progress made so far before failing", file=sys.stderr)

    save_state(state)
    print(f"Wrote {DATA_FILE} ({len(state['peaks'])} peaks so far)", file=sys.stderr)
    if unexpected_error is not None:
        raise unexpected_error
    if exhausted:
        sys.exit(0)


if __name__ == "__main__":
    main()
