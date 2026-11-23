#!/usr/bin/env python3
"""
Clean, Balanced Modern Web UI & Aggregator for Tennis Courts (xPrimo / Artico).
7-day column layout, readable courts, clear club tags, zero DB.
"""

import collections
import concurrent.futures
import gzip
import http.server
import json
import logging
import os
import random
import re
import socketserver
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
import zoneinfo

import requests
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
# We report scraping failures ourselves; urllib3's per-attempt lines are pure noise.
logging.getLogger("urllib3").setLevel(logging.ERROR)

ROME_TZ = zoneinfo.ZoneInfo("Europe/Rome")

CLUBS = [
    {
        "id": "ata",
        "name": "ATA Battisti",
        "short": "ATA",
        "color": "#10b981", # emerald
        "base_url": "https://www.ataprenota.it/it/prenota/",
        "groups": ["Campi all'aperto", "Campi Indoor"]
    },
    {
        "id": "trento",
        "name": "Tennis Trento",
        "short": "CTT",
        "color": "#38bdf8", # sky blue
        "base_url": "https://www.prenotatennistrento.it/it/prenota/",
        "groups": ["Tennis p.za Venezia"]
    },
    {
        "id": "cognola",
        "name": "Argentario Cognola",
        "short": "Cognola",
        "color": "#f59e0b", # amber
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola"]
    },
    {
        "id": "lavis",
        "name": "Argentario Lavis",
        "short": "Lavis",
        "color": "#a855f7", # purple
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["2. tennis Lavis"]
    },
    {
        "id": "levico",
        "name": "Tennis Levico",
        "short": "Levico",
        "color": "#f43f5e", # rose
        "base_url": "https://primo.tennislevico.it/it/prenota/",
        "groups": ["TENNIS"]
    },
    {
        "id": "pergine",
        "name": "CT Pergine",
        "short": "Pergine",
        "color": "#6366f1", # indigo
        "base_url": "https://ctpergine.prenotatennis.it/it/prenota/",
        "groups": ["Tennis"]
    }
]

# Full browser-like header set: a bare User-Agent is an easy bot fingerprint
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
}
# (connect_timeout, read_timeout) - generous because visitors are served cached data while
# scrapes run in background; a slow club (Trento can take 10s+) should succeed, not fail.
HTTP_TIMEOUT = (10, 20)
# No automatic retries: a dead host must fail once, then the circuit breaker
# below reopens it with exponential backoff instead of stalling every page load.
HTTP_RETRIES = 0

# Per-host rate limiter: avoid hammering target servers with burst requests
# Randomized gap between consecutive requests to the same host: fixed sub-second
# intervals are a clear bot signature.
HOST_MIN_DELAY = 0.5     # minimum seconds between requests to the same host
HOST_DELAY_JITTER = 1.0  # plus a random 0..JITTER seconds
_host_rate_locks = {}   # {hostname: threading.Lock()}
_host_last_request = {} # {hostname: float timestamp}
_host_rate_meta_lock = threading.Lock()  # protects the above dicts

def _rate_limited_get(session, url, **kwargs):
    """Perform a GET with per-host rate limiting to avoid triggering server-side blocks."""
    host = urllib.parse.urlparse(url).hostname
    kwargs.setdefault("timeout", HTTP_TIMEOUT)

    # Get or create per-host lock
    with _host_rate_meta_lock:
        if host not in _host_rate_locks:
            _host_rate_locks[host] = threading.Lock()
        host_lock = _host_rate_locks[host]

    with host_lock:
        # Enforce minimum delay between requests to the same host
        now = time.time()
        elapsed = now - _host_last_request.get(host, 0)
        delay = HOST_MIN_DELAY + random.uniform(0, HOST_DELAY_JITTER)
        if elapsed < delay:
            time.sleep(delay - elapsed)

        response = session.get(url, **kwargs)
        _host_last_request[host] = time.time()
        return response

# Per-club cache with metadata for delta updates and failure backoff.
# entry fields: slots, last_updated, etag, status (fresh|stale|fetching|error),
#               fetch_started, fail_count, retry_after, last_error
CLUB_CACHE = {}
CACHE_TTL = 900   # 15 minutes - fresh; older data is still served while it refreshes in background
FAILURE_BASE_DELAY = 60    # first retry after a failed scrape (seconds)
FAILURE_MAX_DELAY = 900    # cap for exponential backoff (15 min)
FETCH_STALE_AFTER = 90     # a "fetching" entry older than this is considered abandoned
CACHE_LOCK = threading.RLock()
WEEK_LAST_ACCESSED = {}  # {week_offset: timestamp}
NIGHT_PAUSE_START = (23, 0)   # (hour, minute) Europe/Rome - background refresh paused from here...
NIGHT_PAUSE_END = (8, 0)      # ...until here
# Disk copy of the cache so a restart/redeploy doesn't make the first visitor wait for a full scrape
CACHE_FILE = os.environ.get("CACHE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cache.json"))
_CACHE_FILE_LOCK = threading.Lock()
WEEK_SECONDS = 7 * 24 * 3600

def get_club_cache_key(club_id, week_offset):
    return (club_id, week_offset)

def is_cache_fresh(club_id, week_offset):
    key = get_club_cache_key(club_id, week_offset)
    with CACHE_LOCK:
        entry = CLUB_CACHE.get(key)
        if not entry or entry.get("status") in ("stale", "error"):
            return False
        age = time.time() - entry.get("last_updated", 0)
        return age < CACHE_TTL

def is_cache_usable(club_id, week_offset):
    """
    Any successfully scraped data is usable, however old: it is served immediately
    while a background refresh replaces it, so visitors never wait on a scrape
    unless the club has never been fetched.
    """
    key = get_club_cache_key(club_id, week_offset)
    with CACHE_LOCK:
        entry = CLUB_CACHE.get(key)
        return bool(entry and entry.get("last_updated"))

def claim_club_fetch(club_id, week_offset, force=False):
    """
    Atomically claim the right to fetch a club.
    Returns True only for the single caller that should hit the network.
    Prevents duplicate scrapes when many clients reload at the same time,
    and honours the failure backoff window (unless force=True).
    """
    key = get_club_cache_key(club_id, week_offset)
    now = time.time()
    with CACHE_LOCK:
        entry = CLUB_CACHE.get(key)
        if entry:
            if entry.get("status") == "fetching":
                started = entry.get("fetch_started", 0) or 0
                if now - started < FETCH_STALE_AFTER:
                    return False
            if not force and now < entry.get("retry_after", 0):
                return False
        else:
            entry = {"slots": [], "last_updated": 0, "etag": None}
            CLUB_CACHE[key] = entry
        entry["status"] = "fetching"
        entry["fetch_started"] = now
        return True

def wait_for_pending_fetches(club_ids, week_offset, timeout=6.0):
    """Wait (bounded) for fetches already in flight, so a cold first load can still show data."""
    pending = set(club_ids)
    deadline = time.time() + timeout
    while pending and time.time() < deadline:
        with CACHE_LOCK:
            still = set()
            for cid in pending:
                entry = CLUB_CACHE.get(get_club_cache_key(cid, week_offset))
                if entry and entry.get("status") == "fetching" and time.time() - (entry.get("fetch_started", 0) or 0) < FETCH_STALE_AFTER:
                    still.add(cid)
        pending = still
        if pending:
            time.sleep(0.05)
    return pending

def mark_club_failed(club_id, week_offset, error):
    """Record a failed scrape and open the circuit for an exponentially growing delay."""
    key = get_club_cache_key(club_id, week_offset)
    now = time.time()
    with CACHE_LOCK:
        entry = CLUB_CACHE.get(key)
        if entry is None:
            entry = {"slots": [], "last_updated": 0, "etag": None}
            CLUB_CACHE[key] = entry
        fail_count = entry.get("fail_count", 0) + 1
        delay = min(FAILURE_MAX_DELAY, FAILURE_BASE_DELAY * (2 ** min(fail_count - 1, 4)))
        entry["fail_count"] = fail_count
        entry["retry_after"] = now + delay
        entry["last_error"] = str(error)[:200]
        # Preserve "stale" status if there are existing slots; only set to "error" if no slots at all
        # This ensures that even during backoff, previously-cached data can be served
        if entry.get("slots"):
            entry["status"] = "stale"
        else:
            entry["status"] = "error"
    return delay, fail_count

def store_club_data(club_id, week_offset, slots, etag=None):
    key = get_club_cache_key(club_id, week_offset)
    with CACHE_LOCK:
        CLUB_CACHE[key] = {
            "slots": slots,
            "last_updated": time.time(),
            "etag": etag,
            "status": "fresh",
            "fetch_started": 0,
            "fail_count": 0,
            "retry_after": 0,
            "last_error": None,
        }
    save_cache_to_disk()

def save_cache_to_disk():
    """Write scraped data keyed by week start (offsets are relative to 'now' and shift every Monday)."""
    with CACHE_LOCK:
        snapshot = {}
        for (club_id, week_offset), entry in CLUB_CACHE.items():
            if week_offset < 0 or not entry.get("last_updated"):
                continue
            monday_epoch = get_week_monday_epoch(week_offset)[0]
            snapshot[f"{club_id}:{monday_epoch}"] = {
                "slots": entry["slots"],
                "last_updated": entry["last_updated"],
            }
    with _CACHE_FILE_LOCK:
        try:
            os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
            tmp_file = CACHE_FILE + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False)
            os.replace(tmp_file, CACHE_FILE)
        except Exception as e:
            logging.error(f"Errore scrittura {CACHE_FILE}: {e}")

def load_cache_from_disk():
    """Restore the last scraped data at startup; it is served as-is and refreshed in background."""
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            snapshot = json.load(f)
    except FileNotFoundError:
        return
    except Exception as e:
        logging.error(f"Errore lettura {CACHE_FILE}: {e}")
        return
    current_monday = get_week_monday_epoch(0)[0]
    restored = 0
    with CACHE_LOCK:
        for key, data in snapshot.items():
            club_id, monday_epoch = key.rsplit(":", 1)
            # round() absorbs the 1h DST shift between week starts
            week_offset = round((int(monday_epoch) - current_monday) / WEEK_SECONDS)
            if week_offset < 0:
                continue
            # Cache scritta prima che esistesse il campo "surface" (o con il vecchio
            # badge "All'aperto"): la normalizziamo qui, senza attendere un refresh.
            for slot in data["slots"]:
                surface = slot.get("surface") or surface_from_group(slot.get("group"))
                slot["surface"] = surface
                detail = slot.get("court_detail") or ""
                if any(w in detail.lower() for w in ("aperto", "scopert", "indoor")):
                    detail = ""
                if not detail:
                    detail = surface_badge(surface)
                slot["court_detail"] = detail
            CLUB_CACHE[get_club_cache_key(club_id, week_offset)] = {
                "slots": data["slots"],
                "last_updated": data["last_updated"],
                "etag": None,
                "status": "fresh",
                "fetch_started": 0,
                "fail_count": 0,
                "retry_after": 0,
                "last_error": None,
            }
            restored += 1
    logging.info(f"💾 Cache ripristinata da disco: {restored} voci")

def get_cached_club_slots(club_id, week_offset):
    key = get_club_cache_key(club_id, week_offset)
    with CACHE_LOCK:
        entry = CLUB_CACHE.get(key)
        # last_updated, not slots: a fully booked club (0 slots) is still valid data
        if entry and entry.get("last_updated"):
            return entry["slots"]
        return None

def get_cache_health(week_offset=0, now=None):
    """Lightweight per-club status for the API payload / UI diagnostics."""
    now = time.time() if now is None else now
    out = []
    with CACHE_LOCK:
        for club in CLUBS:
            entry = CLUB_CACHE.get(get_club_cache_key(club["id"], week_offset))
            if not entry:
                out.append({"id": club["id"], "status": "missing", "retry_in": 0, "error": None})
                continue
            out.append({
                "id": club["id"],
                "status": entry.get("status", "missing"),
                "retry_in": max(0, int(entry.get("retry_after", 0) - now)),
                "error": entry.get("last_error"),
            })
    return out

# Superficie dei campi, dedotta dal raggruppamento ATA (es. "Campi all'aperto"
# vs "Campi Indoor") quando il nome del campo da solo non è sufficiente.
SURFACE_LABELS = {"outdoor": "", "indoor": "Coperto"}

def surface_badge(surface):
    """Solo i campi coperti mostrano un badge; all'aperto non mostra nulla."""
    label = SURFACE_LABELS.get(surface)
    return f" • {label}" if label else ""

def surface_from_group(group_name):
    if not group_name:
        return None
    g = group_name.lower()
    if "indoor" in g or "copert" in g:
        return "indoor"
    if "aperto" in g or "scopert" in g or "outdoor" in g:
        return "outdoor"
    return None

def clean_court_name(raw_name, group_name=None):
    """
    Rende il nome del campo pulito e leggibile senza abbreviazioni criptiche:
    'Campo 01' -> 'Campo 1'
    'Campo 2 tennis' -> 'Campo 2'
    'Campo 3 tennis Scoperto' -> 'Campo 3' (nessun badge)
    'Campo 5 tennis Coperto' -> 'Campo 5' + badge Coperto

    Restituisce (nome, badge, superficie) dove superficie è 'outdoor',
    'indoor' o None. Solo 'indoor' produce un badge visibile ("Coperto").
    Per ATA i nomi sono solo 'Campo 01': la superficie arriva quindi dal
    raggruppamento (filter_raggruppo).
    """
    m = re.search(r"(\d+)", raw_name)
    num = m.group(1).lstrip("0") if m else ""
    base = f"Campo {num}" if num else raw_name

    surface = None
    lower = raw_name.lower()
    if "scopert" in lower or "aperto" in lower:
        surface = "outdoor"
    elif "copert" in lower or "indoor" in lower:
        surface = "indoor"

    if surface is None:
        surface = surface_from_group(group_name)
    return base, surface_badge(surface), surface

def get_week_monday_epoch(week_offset=0):
    now = datetime.now(tz=ROME_TZ)
    monday = now - timedelta(days=now.weekday())
    monday_midnight = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    target_monday = monday_midnight + timedelta(weeks=week_offset)
    today_label = now.strftime("%A").replace("Monday", "Lunedì").replace("Tuesday", "Martedì") \
        .replace("Wednesday", "Mercoledì").replace("Thursday", "Giovedì") \
        .replace("Friday", "Venerdì").replace("Saturday", "Sabato").replace("Sunday", "Domenica")
    return int(target_monday.timestamp()), target_monday, today_label

def scrape_club(club, week_offset):
    """Scrape a single club for a given week using persistent session pooling & concurrent per-court requests. Returns (slots, etag)."""
    monday_epoch, target_monday, _ = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"{target_monday.strftime('%d %b')} – {sunday_midnight.strftime('%d %b %Y')}"
    
    all_slots = []
    try:
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=HTTP_RETRIES)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(HEADERS)
        # Optional per-club egress proxy (e.g. ATA_PROXY=http://user:pass@host:port) for
        # sites that block the server's public IP.
        proxy = os.environ.get(f"{club['id'].upper()}_PROXY")
        if proxy:
            session.proxies = {"http": proxy, "https": proxy}

        index_url = club["base_url"] + "?_a=primopob.prenota_index"
        _rate_limited_get(session, index_url)

        for group_name in club["groups"]:
            group_url = (
                club["base_url"]
                + "?_a=primopob.prenota_week"
                + "&filter_raggruppo=" + urllib.parse.quote_plus(group_name)
                + f"&filter_epoch={monday_epoch}"
            )
            resp = _rate_limited_get(session, group_url, headers={"Referer": index_url})
            soup = BeautifulSoup(resp.text, "html.parser")

            # Discover courts and active selected court from navigation links
            courts = []  # list of (cname, cid, clean_name, court_badge, surface)
            active_cid = None
            for a in soup.find_all("a"):
                href = a.get("href", "")
                if "filter_pcampo_id" in href:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    cid = qs.get("filter_pcampo_id", [None])[0]
                    cname = a.get_text(strip=True)
                    if cid:
                        clean_name, court_badge, surface = clean_court_name(cname, group_name)
                        courts.append((cname, cid, clean_name, court_badge, surface))
                        if "selected" in a.get("class", []):
                            active_cid = cid

            if not courts:
                continue

            def parse_slots_from_soup(sc, cname, cid, clean_name, court_badge, surface, court_url):
                court_slots = []
                for col in sc.find_all("td", class_="cal_td"):
                    dow = col.find("div", class_="cal_dow")
                    day_text = dow.get_text(separator=" ", strip=True) if dow else ""

                    for slot in col.find_all("div", class_="slot_ready"):
                        ora_el = slot.find("div", class_="slot_ora")
                        if not ora_el:
                            continue
                        time_str = ora_el.get_text(strip=True)
                        epoch = slot.get("data-filter_epoch", "")

                        court_slots.append({
                            "club_id": club["id"],
                            "club": club["short"],
                            "club_full": club["name"],
                            "club_color": club["color"],
                            "group": group_name,
                            "court": clean_name,
                            "court_detail": court_badge,
                            "surface": surface,
                            "court_full": cname,
                            "court_id": cid,
                            "day": day_text,
                            "time": time_str,
                            "epoch": int(epoch) if epoch.isdigit() else 0,
                            "booking_url": court_url
                        })
                return court_slots

            # If the group response already rendered the active court's calendar, parse it directly (saves 1 HTTP call)
            courts_to_fetch = []
            for cname, cid, clean_name, court_badge, surface in courts:
                court_url = (
                    club["base_url"]
                    + f"?_a=primopob.prenota_week&filter_pcampo_id={cid}&filter_epoch={monday_epoch}"
                )
                if cid == active_cid:
                    all_slots.extend(parse_slots_from_soup(soup, cname, cid, clean_name, court_badge, surface, court_url))
                else:
                    courts_to_fetch.append((cname, cid, clean_name, court_badge, surface, court_url))

            # Fetch remaining courts one at a time, like a person clicking through them
            for cname, cid, clean_name, court_badge, surface, court_url in courts_to_fetch:
                rc = _rate_limited_get(session, court_url, headers={"Referer": group_url})
                sc = BeautifulSoup(rc.text, "html.parser")
                all_slots.extend(parse_slots_from_soup(sc, cname, cid, clean_name, court_badge, surface, court_url))
    except Exception as e:
        raise
    
    return all_slots, None  # etag not available from these sites

def scrape_all_clubs(week_offset=0, force=False, allow_blocking=True):
    """
    Scrape all clubs, using cache where fresh. Returns combined result.

    allow_blocking=False is used for client prefetches: the request thread never
    hits the network, it only returns what is cached and refreshes in background.
    """
    monday_epoch, target_monday, today_label = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"{target_monday.strftime('%d %b')} – {sunday_midnight.strftime('%d %b %Y')}"
    
    with CACHE_LOCK:
        WEEK_LAST_ACCESSED[week_offset] = time.time()
    
    all_slots = []
    stale_clubs = []
    partial = False
    
    # First pass: collect fresh cached data, identify stale clubs
    for club in CLUBS:
        if not force and is_cache_fresh(club["id"], week_offset):
            cached = get_cached_club_slots(club["id"], week_offset)
            if cached is not None:
                all_slots.extend(cached)
                continue
        stale_clubs.append(club)
    
    # Second pass: for stale clubs with a usable cache (also on force), serve it
    # immediately and refresh in background (single fetch, thanks to claim_club_fetch).
    # The client re-polls every 5s while a refresh is in flight.
    clubs_to_fetch = []
    for club in stale_clubs:
        if is_cache_usable(club["id"], week_offset):
            cached = get_cached_club_slots(club["id"], week_offset)
            if cached is not None:
                all_slots.extend(cached)
                if claim_club_fetch(club["id"], week_offset, force=force):
                    threading.Thread(target=refresh_club_async, args=(club["id"], week_offset), daemon=True).start()
                continue
        clubs_to_fetch.append(club)
    
    # Third pass: clubs without usable data
    def fetch_sync_club(club_item):
        try:
            slots, etag = scrape_club(club_item, week_offset)
            store_club_data(club_item["id"], week_offset, slots, etag)
            return slots
        except Exception as e:
            delay, attempts = mark_club_failed(club_item["id"], week_offset, e)
            cached = get_cached_club_slots(club_item["id"], week_offset) or []
            # Log the first couple of failures loudly, then go quiet until backoff expires
            log_fn = logging.warning if attempts <= 2 else logging.info
            reason = f"{type(e).__name__}: {str(e).splitlines()[0][:140]}"
            log_fn(f"⚠️ {club_item['name']}: scrape failed ({reason}) — retry in {delay}s (fail #{attempts}), serving {len(cached)} cached slots")
            return cached

    if clubs_to_fetch:
        if allow_blocking:
            claimed = [c for c in clubs_to_fetch if claim_club_fetch(c["id"], week_offset, force=force)]
            if claimed:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(claimed), 4)) as ex:
                    for club_slots in ex.map(fetch_sync_club, claimed):
                        all_slots.extend(club_slots)
            # Clubs already being fetched elsewhere (or in backoff): give an
            # in-flight fetch a short chance to finish, then serve cached data if any
            skipped = [c for c in clubs_to_fetch if c not in claimed]
            if skipped:
                wait_for_pending_fetches([c["id"] for c in skipped], week_offset, timeout=6.0)
            for club in skipped:
                if is_cache_usable(club["id"], week_offset):
                    cached = get_cached_club_slots(club["id"], week_offset)
                    if cached is not None:
                        all_slots.extend(cached)
        else:
            # Prefetch path: never block a page load on cold clubs
            for club in clubs_to_fetch:
                if is_cache_usable(club["id"], week_offset):
                    cached = get_cached_club_slots(club["id"], week_offset)
                    if cached is not None:
                        all_slots.extend(cached)
                else:
                    partial = True
                if claim_club_fetch(club["id"], week_offset, force=force):
                    threading.Thread(target=refresh_club_async, args=(club["id"], week_offset), daemon=True).start()
    
    # Organize by day
    days_map = collections.OrderedDict()
    for s in all_slots:
        day_key = s["day"]
        if day_key not in days_map:
            days_map[day_key] = {
                "day": day_key,
                "epoch": s["epoch"],
                "slots": []
            }
        days_map[day_key]["slots"].append(s)

    sorted_days = sorted(days_map.values(), key=lambda d: d["epoch"])
    for d in sorted_days:
        d["slots"].sort(key=lambda x: (x["time"], x["club"], x["court"]))

    now = datetime.now(tz=ROME_TZ)
    today = now.date()
    for d in sorted_days:
        if d["epoch"]:
            day_date = datetime.fromtimestamp(d["epoch"], tz=ROME_TZ).date()
            d["is_past"] = day_date < today
        else:
            d["is_past"] = False

    now_ts = time.time()
    with CACHE_LOCK:
        ages = []
        retry_waits = []
        for c in CLUBS:
            entry = CLUB_CACHE.get(get_club_cache_key(c["id"], week_offset))
            if not entry:
                continue
            if entry.get("retry_after", 0) > now_ts:
                # Its data can't change before the retry: don't let its age force polling
                retry_waits.append(entry["retry_after"] - now_ts)
            elif entry.get("last_updated"):
                ages.append(now_ts - entry["last_updated"])
    if ages:
        expires_in = max(0, int(CACHE_TTL - max(ages)))
    else:
        # Nothing successfully fetched yet: avoid a 5s client polling loop
        expires_in = int(min(retry_waits)) if retry_waits else 60
    if retry_waits:
        # Wake the UI when the circuit breaker reopens, not later
        expires_in = min(expires_in, int(min(retry_waits)))

    health = get_cache_health(week_offset, now_ts)
    if any(h["status"] == "fetching" for h in health):
        # Stale data was served while a refresh runs: come back for the fresh copy
        expires_in = min(expires_in, 5)

    return {
        "week_offset": week_offset,
        "week_label": week_label,
        "today_day": today_label if week_offset == 0 else "",
        "days": sorted_days,
        "total_slots": len(all_slots),
        "clubs": [{"id": c["id"], "name": c["name"], "short": c["short"], "color": c["color"]} for c in CLUBS],
        "updated_at": now.strftime("%H:%M:%S"),
        "current_epoch": int(now.timestamp()),
        "cache_ttl": CACHE_TTL,
        "expires_in": expires_in,
        "_meta": {
            "stale_clubs": [c["id"] for c in stale_clubs],
            "cache_hits": len(CLUBS) - len(stale_clubs),
            "failed_clubs": [h["id"] for h in health if h["status"] == "error" or h["retry_in"] > 0],
            "refreshing": [h["id"] for h in health if h["status"] == "fetching"],
            "partial": partial,
            "health": health,
        }
    }

def refresh_club_async(club_id, week_offset):
    """Background refresh for a single club. Caller has already claimed the fetch."""
    club = next((c for c in CLUBS if c["id"] == club_id), None)
    if not club:
        return
    try:
        slots, etag = scrape_club(club, week_offset)
        store_club_data(club_id, week_offset, slots, etag)
        logging.info(f"✅ [Auto-Refresh] Aggiornato {club['name']} (week {week_offset}) con {len(slots)} slot")
    except Exception as e:
        delay, attempts = mark_club_failed(club_id, week_offset, e)
        log_fn = logging.warning if attempts <= 2 else logging.info
        reason = f"{type(e).__name__}: {str(e).splitlines()[0][:140]}" if str(e) else type(e).__name__
        log_fn(f"⚠️ [Auto-Refresh] {club['name']} (week {week_offset}) failed: {reason} — retry in {delay}s (fail #{attempts})")

def get_cached_data(week_offset=0, force=False, allow_blocking=True):
    """Get data for a week, using cache. If force=True, re-scrape."""
    if force:
        with CACHE_LOCK:
            for club in CLUBS:
                key = get_club_cache_key(club["id"], week_offset)
                if key in CLUB_CACHE:
                    CLUB_CACHE[key]["status"] = "stale"
                    CLUB_CACHE[key]["retry_after"] = 0  # user explicitly asked to retry

    return scrape_all_clubs(week_offset, force=force, allow_blocking=allow_blocking)

ANALYTICS_FILE = os.path.join(os.path.dirname(__file__), "analytics.json")
ANALYTICS_LOCK = threading.RLock()
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "xprimo-admin-secret-2026")

def load_analytics():
    with ANALYTICS_LOCK:
        if not os.path.exists(ANALYTICS_FILE):
            return {"version": 1, "visitors": {}, "sessions": [], "daily_stats": {}}
        try:
            with open(ANALYTICS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("Formato JSON non valido")
                data.setdefault("version", 1)
                data.setdefault("visitors", {})
                data.setdefault("sessions", [])
                data.setdefault("daily_stats", {})
                return data
        except Exception as e:
            logging.error(f"Errore lettura {ANALYTICS_FILE}: {e}")
            return {"version": 1, "visitors": {}, "sessions": [], "daily_stats": {}}

def save_analytics(data):
    with ANALYTICS_LOCK:
        try:
            tmp_file = ANALYTICS_FILE + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp_file, ANALYTICS_FILE)
        except Exception as e:
            logging.error(f"Errore scrittura {ANALYTICS_FILE}: {e}")

def track_visit(visitor_id, session_id):
    if not visitor_id or not session_id or not isinstance(visitor_id, str) or not isinstance(session_id, str):
        return False
    if len(visitor_id) > 128 or len(session_id) > 128:
        return False

    with ANALYTICS_LOCK:
        data = load_analytics()
        now = datetime.now(tz=ROME_TZ)
        now_iso = now.isoformat()
        today_str = now.strftime("%Y-%m-%d")

        visitors = data["visitors"]
        if visitor_id not in visitors:
            visitors[visitor_id] = {"first_seen": now_iso, "last_seen": now_iso}
        else:
            visitors[visitor_id]["last_seen"] = now_iso

        sessions = data["sessions"]
        session_entry = next((s for s in sessions if s.get("session_id") == session_id), None)

        if session_entry:
            session_entry["last_seen"] = now_iso
        else:
            sessions.append({
                "session_id": session_id,
                "visitor_id": visitor_id,
                "started_at": now_iso,
                "last_seen": now_iso
            })
            daily = data["daily_stats"].setdefault(today_str, {"visits": 0, "unique_visitors": []})
            daily["visits"] += 1
            if visitor_id not in daily["unique_visitors"]:
                daily["unique_visitors"].append(visitor_id)

        save_analytics(data)
        return True

def get_analytics_stats(period_str="7"):
    with ANALYTICS_LOCK:
        data = load_analytics()
        now = datetime.now(tz=ROME_TZ)
        daily_stats = data.get("daily_stats", {})

        all_unique_set = set()
        all_visits = 0
        for date_key, d in daily_stats.items():
            all_visits += d.get("visits", 0)
            all_unique_set.update(d.get("unique_visitors", []))

        def stats_for_days(days_count):
            cutoff_date = (now - timedelta(days=days_count - 1)).date()
            range_visits = 0
            range_unique = set()
            for date_key, d in daily_stats.items():
                try:
                    dt = datetime.strptime(date_key, "%Y-%m-%d").date()
                    if dt >= cutoff_date:
                        range_visits += d.get("visits", 0)
                        range_unique.update(d.get("unique_visitors", []))
                except ValueError:
                    continue
            return {"visits": range_visits, "unique_visitors": len(range_unique)}

        stats_7d = stats_for_days(7)
        stats_30d = stats_for_days(30)
        stats_all = {"visits": all_visits, "unique_visitors": len(all_unique_set)}

        sorted_dates = sorted(daily_stats.keys())
        if period_str == "7":
            cutoff = (now - timedelta(days=6)).date()
            sorted_dates = [k for k in sorted_dates if datetime.strptime(k, "%Y-%m-%d").date() >= cutoff]
        elif period_str == "30":
            cutoff = (now - timedelta(days=29)).date()
            sorted_dates = [k for k in sorted_dates if datetime.strptime(k, "%Y-%m-%d").date() >= cutoff]

        daily_series = []
        for d_str in sorted_dates:
            entry = daily_stats[d_str]
            daily_series.append({
                "date": d_str,
                "visits": entry.get("visits", 0),
                "unique_visitors": len(entry.get("unique_visitors", []))
            })

        selected_summary = stats_7d if period_str == "7" else (stats_30d if period_str == "30" else stats_all)

        return {
            "period": period_str,
            "total_unique_visitors": selected_summary["unique_visitors"],
            "total_visits": selected_summary["visits"],
            "stats_7d": stats_7d,
            "stats_30d": stats_30d,
            "stats_all": stats_all,
            "daily": daily_series,
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S")
        }

def background_refresh_loop():
    """
    Background worker that runs continuously in the backend.
    Checks active/cached weeks every 10 seconds and automatically
    refreshes data in the background when TTL has expired.
    """
    logging.info("🚀 Background cache refresher worker started")
    while True:
        try:
            # Nobody books at night: skip auto-refresh to keep request volume low
            # and avoid getting banned. On-demand loads still scrape if stale.
            now_rome = datetime.now(tz=ROME_TZ)
            if (now_rome.hour, now_rome.minute) >= NIGHT_PAUSE_START or (now_rome.hour, now_rome.minute) < NIGHT_PAUSE_END:
                time.sleep(60)
                continue

            now_ts = time.time()
            with CACHE_LOCK:
                active_weeks = {0}
                for week_offset, last_access in list(WEEK_LAST_ACCESSED.items()):
                    # Past weeks are never auto-refreshed: their slots can't be booked.
                    if week_offset >= 0 and now_ts - last_access < 3600:  # accessed within the last hour
                        active_weeks.add(week_offset)
            
            for week_offset in active_weeks:
                for club in CLUBS:
                    key = get_club_cache_key(club["id"], week_offset)
                    with CACHE_LOCK:
                        entry = CLUB_CACHE.get(key)
                        is_expired = (
                            not entry
                            or (now_ts - entry.get("last_updated", 0) >= CACHE_TTL)
                            or entry.get("status") == "stale"
                        )
                    # claim_club_fetch() skips clubs already fetching or in backoff,
                    # so a down host is retried with exponential backoff, not every 10s.
                    if is_expired and claim_club_fetch(club["id"], week_offset):
                        logging.info(f"🔄 [Backend Auto-Refresh] TTL scaduto per {club['name']} (week {week_offset}). Aggiornamento in background...")
                        threading.Thread(
                            target=refresh_club_async, 
                            args=(club["id"], week_offset), 
                            daemon=True
                        ).start()
        except Exception as e:
            logging.error(f"Errore in background_refresh_loop: {e}")
        
        time.sleep(10)

HTML_PAGE = """<!DOCTYPE html>
<html lang="it">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Disponibilità xPrimo Aggregator & Padel</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg: #0f172a;
            --surface: #1e293b;
            --surface-card: #24344d;
            --surface-hover: #2f4363;
            --border: #334155;
            --border-card: #3b4c68;
            --text-main: #f8fafc;
            --text-muted: #94a3b8;
            --text-dim: #64748b;
            --accent: #38bdf8;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
            background-color: var(--bg);
            color: var(--text-main);
            padding: 0.85rem 1rem 2rem;
            min-height: 100vh;
        }

        /* Top Navigation Bar (inside the sticky app-header) */
        .topbar {
            background: var(--bg);
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 1rem;
            flex-wrap: wrap;
            padding-bottom: 0.85rem;
            margin-bottom: 0.85rem;
            border-bottom: 1px solid var(--border);
        }
        .brand {
            font-size: 1.05rem;
            font-weight: 700;
            color: #fff;
            display: flex;
            align-items: center;
            gap: 0.45rem;
        }
        .week-nav {
            display: flex;
            align-items: center;
            gap: 0.4rem;
        }
        .week-btn {
            background: var(--surface);
            border: 1px solid var(--border);
            color: var(--text-main);
            padding: 0.35rem 0.65rem;
            border-radius: 6px;
            cursor: pointer;
            font-size: 0.78rem;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 0.35rem;
            transition: all 0.15s;
            min-width: 72px;
            justify-content: center;
        }
        .week-btn:hover { background: var(--surface-hover); border-color: #64748b; }
        .week-btn:active { transform: scale(0.98); }
        .week-btn-text { display: none; }
        .week-btn-icon { font-size: 0.85rem; }
        
        @media (min-width: 480px) {
            .week-btn-text { display: inline; }
        }
        @media (max-width: 479px) {
            .week-btn { min-width: 56px; padding: 0.35rem 0.5rem; }
        }
        .nav-btn {
            background: var(--surface);
            border: 1px solid var(--border);
            color: var(--text-main);
            padding: 0.35rem 0.65rem;
            border-radius: 6px;
            cursor: pointer;
            font-size: 0.82rem;
            font-weight: 600;
            transition: all 0.15s;
        }
        .nav-btn:hover { background: var(--surface-hover); border-color: #64748b; }
        .week-label {
            font-weight: 600;
            color: #fff;
            padding: 0.3rem 0.75rem;
            background: var(--surface);
            border-radius: 6px;
            border: 1px solid var(--border);
            font-size: 0.84rem;
            display: inline-flex;
            align-items: center;
            gap: 0.4rem;
        }
        .week-tag {
            font-size: 0.7rem;
            background: rgba(56, 189, 248, 0.15);
            color: #38bdf8;
            padding: 0.1rem 0.35rem;
            border-radius: 4px;
        }

        .controls {
            display: flex;
            align-items: center;
            gap: 0.6rem;
            margin-left: auto;
        }
        .filter-pill {
            background: var(--surface);
            border: 1px solid var(--border);
            color: var(--text-muted);
            padding: 0.28rem 0.65rem;
            border-radius: 14px;
            font-size: 0.78rem;
            cursor: pointer;
            user-select: none;
            display: inline-flex;
            align-items: center;
            gap: 0.35rem;
            transition: all 0.15s;
        }
        .filter-pill:hover { color: #fff; border-color: #64748b; }
        .filter-pill.active {
            background: #2563eb;
            color: #fff;
            border-color: #3b82f6;
            font-weight: 600;
        }
        .club-dot {
            width: 7px;
            height: 7px;
            border-radius: 50%;
            display: inline-block;
        }

        /* Single sticky header: week nav + filters + day-of-week row */
        .app-header {
            position: sticky;
            top: 0;
            z-index: 20;
            background: var(--bg);
            padding-bottom: 0.65rem;
            margin-bottom: 0.65rem;
            border-bottom: 1px solid var(--border);
        }

        /* Per-column day head: used only in the mobile stacked layout */
        .day-col-head {
            display: none;
            background: #182234;
            border-bottom: 1px solid var(--border);
            border-radius: 10px 10px 0 0;
            padding: 0.5rem 0.65rem;
            position: sticky;
            top: var(--hdr-h, 0px);
            z-index: 5;
            justify-content: space-between;
            align-items: center;
        }
        .day-col-head.today {
            border-bottom-color: var(--accent);
        }

        /* 7 Columns Layout */
        .days-grid {
            display: grid;
            grid-template-columns: repeat(7, minmax(145px, 1fr));
            gap: 0.65rem;
            overflow-x: auto;
            align-items: start;
        }
        @media (max-width: 1150px) {
            .days-grid {
                grid-template-columns: repeat(7, 160px);
            }
        }

        /* Day-of-week cells, aligned with the 7 columns */
        .days-header {
            display: grid;
            grid-template-columns: repeat(7, minmax(145px, 1fr));
            gap: 0.65rem;
            margin-top: 0.65rem;
            overflow: hidden;
            scrollbar-width: none;
        }
        @media (max-width: 1150px) {
            .days-header {
                grid-template-columns: repeat(7, 160px);
            }
        }
        .day-head-cell {
            background: #182234;
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 0.5rem 0.65rem;
            display: flex;
            justify-content: space-between;
            align-items: center;
            cursor: pointer;
            transition: all 0.15s;
        }
        .day-head-cell:hover { background: var(--surface-hover); }
        .day-head-cell.today {
            border-color: var(--accent);
            box-shadow: inset 0 0 0 1px var(--accent);
        }
        .day-name {
            font-size: 0.84rem;
            font-weight: 700;
            color: #fff;
        }
        .day-count {
            font-size: 0.72rem;
            color: #38bdf8;
            font-weight: 600;
            background: rgba(56, 189, 248, 0.12);
            padding: 0.1rem 0.4rem;
            border-radius: 10px;
            white-space: nowrap;
        }

        .day-col {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 10px;

            min-height: calc(100vh - 140px);
            scroll-margin-top: calc(var(--hdr-h, 0px) + 6px);
        }

        .day-slots {
            padding: 0.45rem;
            display: flex;
            flex-direction: column;
            gap: 0.4rem;
            flex: 1;
        }
        /* Highlight today's column like its header cell */
        .day-col.today {
            border-color: var(--accent);
        }
        /* Past days of the current week: faded, no interaction emphasis */
        .day-head-cell.past {
            opacity: 0.45;
        }
        .day-col.past {
            opacity: 0.35;
        }
        .day-col.past .slot-card:hover {
            transform: none;
        }

        /* Balanced Clean Slot Card */
        .slot-card {
            background: var(--surface-card);
            border: 1px solid var(--border-card);
            border-radius: 7px;
            padding: 0.45rem 0.55rem;
            text-decoration: none;
            color: inherit;
            display: flex;
            flex-direction: column;
            gap: 0.25rem;
            transition: all 0.15s ease;
        }
        .slot-card:hover {
            background: var(--surface-hover);
            border-color: #64748b;
            transform: translateY(-1px);
        }
        .slot-top {
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .slot-time {
            font-size: 0.95rem;
            font-weight: 700;
            color: #fff;
            letter-spacing: -0.01em;
        }
        .slot-club-badge {
            font-size: 0.68rem;
            font-weight: 700;
            padding: 0.12rem 0.38rem;
            border-radius: 4px;
            text-transform: uppercase;
            letter-spacing: 0.02em;
        }
        .slot-bottom {
            display: flex;
            align-items: center;
            justify-content: space-between;
            font-size: 0.75rem;
            color: var(--text-muted);
        }
        .slot-court-name {
            font-weight: 500;
            color: #e2e8f0;
        }
        .slot-court-detail {
            font-size: 0.68rem;
            color: var(--text-dim);
        }
        /* Solo i campi coperti hanno un badge, in azzurro */
        .slot-court-detail.surface-indoor {
            color: #7dd3fc;
        }

        .empty-day {
            text-align: center;
            font-size: 0.76rem;
            color: var(--text-dim);
            padding: 2.5rem 0.5rem;
        }
        .loading-box {
            text-align: center;
            padding: 4rem 1rem;
            color: var(--text-muted);
            font-size: 0.9rem;
            grid-column: 1 / -1;
        }

        /* Hidden Analytics Modal Dashboard */
        .analytics-modal {
            display: none;
            position: fixed;
            top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(15, 23, 42, 0.96);
            backdrop-filter: blur(8px);
            z-index: 1000;
            overflow-y: auto;
            padding: 1rem;
        }
        .analytics-container {
            max-width: 850px;
            margin: 1rem auto;
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 1.25rem;
            color: var(--text-main);
        }
        .analytics-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid var(--border);
            padding-bottom: 0.85rem;
            margin-bottom: 1rem;
        }
        .analytics-title {
            font-size: 1.15rem;
            font-weight: 700;
            display: flex;
            align-items: center;
            gap: 0.5rem;
        }
        .analytics-close {
            background: var(--surface-card);
            border: 1px solid var(--border);
            color: var(--text-muted);
            padding: 0.35rem 0.75rem;
            border-radius: 8px;
            cursor: pointer;
            font-weight: 600;
            transition: all 0.15s;
        }
        .analytics-close:hover {
            color: #fff;
            border-color: #64748b;
        }
        .analytics-cards {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 0.85rem;
            margin-bottom: 1.2rem;
        }
        .analytics-card {
            background: var(--surface-card);
            border: 1px solid var(--border-card);
            border-radius: 10px;
            padding: 0.9rem;
            display: flex;
            flex-direction: column;
            gap: 0.3rem;
        }
        .analytics-card-label {
            font-size: 0.75rem;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.03em;
        }
        .analytics-card-val {
            font-size: 1.75rem;
            font-weight: 700;
            color: #fff;
        }
        .analytics-card-sub {
            font-size: 0.72rem;
            color: var(--accent);
        }
        .analytics-chart-container {
            background: var(--surface-card);
            border: 1px solid var(--border-card);
            border-radius: 10px;
            padding: 1rem;
        }
        .analytics-chart-title {
            font-size: 0.88rem;
            font-weight: 600;
            margin-bottom: 0.85rem;
            color: var(--text-muted);
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .chart-bars {
            display: flex;
            align-items: flex-end;
            gap: 0.4rem;
            height: 150px;
            padding-top: 0.8rem;
            border-bottom: 1px solid var(--border);
            overflow-x: auto;
        }
        .chart-col {
            flex: 1;
            min-width: 28px;
            display: flex;
            flex-direction: column;
            align-items: center;
            height: 100%;
            justify-content: flex-end;
        }
        .chart-bar-group {
            display: flex;
            gap: 2px;
            align-items: flex-end;
            width: 100%;
            height: 100%;
            justify-content: center;
        }
        .chart-bar {
            width: 45%;
            border-radius: 3px 3px 0 0;
            transition: height 0.3s ease;
            min-height: 2px;
        }
        .chart-bar.visits { background: #38bdf8; }
        .chart-bar.uniques { background: #10b981; }
        .chart-label {
            font-size: 0.65rem;
            color: var(--text-dim);
            margin-top: 0.35rem;
            text-align: center;
            white-space: nowrap;
        }
        .chart-legend {
            display: flex;
            gap: 0.8rem;
            font-size: 0.75rem;
            color: var(--text-muted);
        }
        .legend-dot {
            width: 9px; height: 9px; border-radius: 2px; display: inline-block; margin-right: 0.25rem;
        }

        /* ===== Mobile: stacked day sections instead of horizontal strip ===== */
        @media (max-width: 768px) {
            body {
                padding: 0.6rem 0.65rem 1.5rem;
            }
            .brand {
                font-size: 0.98rem;
            }
            .topbar {
                gap: 0.55rem;
            }
            .week-label {
                font-size: 0.78rem;
            }
            .nav-btn {
                padding: 0.45rem 0.8rem;
                font-size: 0.9rem;
            }
            .controls {
                flex-wrap: wrap;
                margin-left: 0;
                width: 100%;
                row-gap: 0.4rem;
            }
            #club-filters, .controls > div:last-of-type {
                flex-wrap: wrap;
                row-gap: 0.4rem;
            }
            .filters-divider {
                display: none;
            }
            .filter-pill {
                padding: 0.35rem 0.75rem;
                font-size: 0.82rem;
            }

            /* Day-of-week chips selector strip on mobile */
            .days-header {
                display: flex;
                gap: 0.4rem;
                margin-top: 0.55rem;
                overflow-x: auto;
                -webkit-overflow-scrolling: touch;
                padding-bottom: 2px;
            }
            .day-head-cell {
                flex: 0 0 auto;
                gap: 0.45rem;
                padding: 0.45rem 0.75rem;
                border-radius: 12px;
            }
            .day-head-cell.active {
                background: #2563eb;
                border-color: #3b82f6;
                box-shadow: 0 2px 8px rgba(37, 99, 235, 0.4);
            }
            .day-head-cell.active .day-name {
                color: #ffffff;
            }
            .day-head-cell.active .day-count {
                background: rgba(255, 255, 255, 0.25);
                color: #ffffff;
            }
            .days-grid {
                grid-template-columns: 1fr;
                gap: 0.8rem;
                overflow-x: visible;
            }
            /* Show ONLY active day column on mobile */
            .day-col {
                display: none;
                min-height: auto;
                scroll-margin-top: calc(var(--hdr-h, 0px) + 6px);
            }
            .day-col.active {
                display: block;
            }
            .day-col-head {
                display: none;
            }

            /* Touch-friendly slot cards */
            .slot-card {
                padding: 0.6rem 0.7rem;
                gap: 0.35rem;
            }
            .slot-time {
                font-size: 1.05rem;
            }
            .slot-bottom {
                font-size: 0.82rem;
            }
            .empty-day {
                padding: 2.5rem 0.5rem;
                font-size: 0.88rem;
                color: var(--text-muted);
            }
        }
    </style>
</head>
<body>

<!-- Single Header Component: week selection, circolo filters, day-of-week row -->
<div class="app-header">
    <div class="topbar">
        <div class="brand"><span id="racket-icon" style="cursor:pointer; user-select:none;" onclick="openAnalyticsDashboard()" title="🎾 Campi Liberi">🎾</span> Campi Liberi</div>

        <div class="week-nav">
            <button class="nav-btn week-btn" onclick="changeWeek(-1)" title="Settimana precedente">
                <span class="week-btn-icon">◀</span>
                <span class="week-btn-text">Prec.</span>
            </button>
            <div class="week-label">
                <span id="week-label">Caricamento...</span>
                <span class="week-tag" id="week-tag" style="display:none;">Questa sett.</span>
            </div>
            <button class="nav-btn week-btn" onclick="changeWeek(1)" title="Settimana successiva">
                <span class="week-btn-text">Succ.</span>
                <span class="week-btn-icon">▶</span>
            </button>
        </div>

        <!-- Filters -->
        <div class="controls">
            <div style="display:flex; gap:0.3rem;" id="club-filters"></div>
            <div class="filters-divider" style="height:14px; width:1px; background:var(--border); margin:0 0.2rem;"></div>
            <div style="display:flex; gap:0.3rem;">
                <div class="filter-pill active" onclick="setTimeFilter('all', this)">Tutti</div>
                <div class="filter-pill" onclick="setTimeFilter('lunch', this)">12-14:30</div>
                <div class="filter-pill" onclick="setTimeFilter('evening', this)">Dalle 18:00</div>
            </div>
            <button class="nav-btn" id="refresh-btn" onclick="loadData(true)" title="Ricarica disponibilità">🔄</button>
        </div>
    </div>

    <!-- Day of week row, aligned with the 7 columns -->
    <div class="days-header" id="days-header"></div>
</div>

<!-- 7 Day Columns -->
<div class="days-grid" id="columns-container">
    <div class="loading-box">Caricamento disponibilità dai circoli...</div>
</div>

<!-- Hidden Analytics Dashboard Modal -->
<div class="analytics-modal" id="analytics-modal">
    <div class="analytics-container">
        <div class="analytics-header">
            <div class="analytics-title">📊 Analytics & Statistiche</div>
            <button class="analytics-close" onclick="closeAnalyticsDashboard()">✕ Chiudi</button>
        </div>

        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:1.2rem; flex-wrap:wrap; gap:0.5rem;">
            <div style="display:flex; gap:0.4rem;">
                <button class="filter-pill analytics-period-pill active" data-period="7" onclick="setAnalyticsPeriod('7')">Ultimi 7 gg</button>
                <button class="filter-pill analytics-period-pill" data-period="30" onclick="setAnalyticsPeriod('30')">Ultimi 30 gg</button>
                <button class="filter-pill analytics-period-pill" data-period="all" onclick="setAnalyticsPeriod('all')">Tutto</button>
            </div>
            <div style="font-size:0.75rem; color:var(--text-dim);">
                Aggiornato: <span id="stat-updated">-</span>
            </div>
        </div>

        <div class="analytics-cards">
            <div class="analytics-card">
                <span class="analytics-card-label">Visitatori Unici</span>
                <span class="analytics-card-val" id="stat-unique">0</span>
                <span class="analytics-card-sub">Nel periodo selezionato</span>
            </div>
            <div class="analytics-card">
                <span class="analytics-card-label">Visite Totali</span>
                <span class="analytics-card-val" id="stat-visits">0</span>
                <span class="analytics-card-sub">Nel periodo selezionato</span>
            </div>
            <div class="analytics-card">
                <span class="analytics-card-label">Riepilogo Periodi</span>
                <div style="font-size:0.78rem; color:var(--text-muted); display:flex; flex-direction:column; gap:0.2rem; margin-top:0.2rem;">
                    <div>7 giorni: <strong id="stat-7d" style="color:#fff;">-</strong></div>
                    <div>30 giorni: <strong id="stat-30d" style="color:#fff;">-</strong></div>
                    <div>Sempre: <strong id="stat-all" style="color:#fff;">-</strong></div>
                </div>
            </div>
        </div>

        <div class="analytics-chart-container">
            <div class="analytics-chart-title">
                <span>Andamento Giornaliero</span>
                <div class="chart-legend">
                    <span><span class="legend-dot" style="background:#38bdf8;"></span>Visite</span>
                    <span><span class="legend-dot" style="background:#10b981;"></span>Unici</span>
                </div>
            </div>
            <div class="chart-bars" id="chart-bars-container"></div>
        </div>
    </div>
</div>

<script>
let state = {
    weekOffset: 0,
    data: null,
    selectedClub: 'all',
    timeFilter: 'all',
    currentEpoch: 0,
    selectedDayIndex: undefined,
    prefetchCache: {}, // {weekOffset: data}
    prefetchInFlight: new Set()
};

async function loadData(force = false, usePrefetch = true) {
    const btn = document.getElementById('refresh-btn');
    btn.disabled = true;
    btn.innerText = '⏳';

    try {
        let json;
        
        // Use prefetched data if available and not forcing refresh
        if (usePrefetch && !force && state.prefetchCache[state.weekOffset]) {
            json = state.prefetchCache[state.weekOffset];
            delete state.prefetchCache[state.weekOffset]; // consume it
        } else {
            const resp = await fetch(`/api/slots?week=${state.weekOffset}` + (force ? '&force=1' : ''));
            json = await resp.json();
        }
        
        state.data = json;
        state.currentEpoch = json.current_epoch || 0;
        
        document.getElementById('week-label').innerText = json.week_label;
        const tag = document.getElementById('week-tag');
        if (state.weekOffset === 0) {
            tag.innerText = 'Questa sett.';
            tag.style.display = 'inline';
        } else {
            tag.style.display = 'none';
        }

        renderClubFilters();
        renderColumns();
        setHeaderVar();
        
        // Prefetch adjacent weeks in background
        if (!force) {
            // Past weeks are not prefetched: they would keep the backend refreshing them
            if (state.weekOffset > 0) prefetchWeek(state.weekOffset - 1);
            prefetchWeek(state.weekOffset + 1);
        }

        // Schedule auto-refresh when TTL expires
        const remainingTtl = (json.expires_in != null) ? json.expires_in : (json.cache_ttl || 900);
        scheduleAutoRefresh(remainingTtl);
    } catch (err) {
        document.getElementById('columns-container').innerHTML = '<div class="loading-box" style="color:#ef4444;">Errore di caricamento. Riprova.</div>';
    } finally {
        btn.disabled = false;
        // Hourglass while the backend replaces the data shown with a fresh scrape
        const refreshing = state.data && state.data._meta && state.data._meta.refreshing && state.data._meta.refreshing.length;
        btn.innerText = refreshing ? '⏳' : '🔄';
        if (state.data && state.data.updated_at) {
            btn.title = `Ultimo aggiornamento: ${state.data.updated_at} (aggiornamento automatico attivo)`;
        }
    }
}

function scheduleAutoRefresh(seconds) {
    if (state.refreshTimer) clearTimeout(state.refreshTimer);
    // Refresh 1 second after expiration or at least in 5s
    const delay = Math.max(5, seconds) * 1000;
    state.expiresAt = Date.now() + delay;
    state.refreshTimer = setTimeout(() => {
        if (!document.hidden) {
            // Backend auto-refreshes in background; load fresh data
            loadData(false, false);
        }
    }, delay);
}

document.addEventListener('visibilitychange', () => {
    if (!document.hidden && state.expiresAt && Date.now() >= state.expiresAt) {
        loadData(false, false);
    }
});

async function prefetchWeek(weekOffset) {
    // Skip if already cached, in flight, or too far (limit to ±2 weeks)
    if (Math.abs(weekOffset) > 2) return;
    if (state.prefetchCache[weekOffset] || state.prefetchInFlight.has(weekOffset)) return;
    
    state.prefetchInFlight.add(weekOffset);
    try {
        const resp = await fetch(`/api/slots?week=${weekOffset}&prefetch=1`, { priority: 'low' });
        const json = await resp.json();
        // A cold prefetch is partial (empty) - do not cache it, so that switching
        // to that week triggers a real load instead of showing an empty grid.
        if (!json._meta || !json._meta.partial) {
            state.prefetchCache[weekOffset] = json;
        }
    } catch (e) {
        // Silent fail for prefetch
    } finally {
        state.prefetchInFlight.delete(weekOffset);
    }
}

function changeWeek(delta) {
    const newOffset = state.weekOffset + delta;
    // If prefetched, instant switch; otherwise load normally
    const hasPrefetch = state.prefetchCache[newOffset];
    state.weekOffset = newOffset;
    state.selectedDayIndex = undefined;
    loadData(false, hasPrefetch);
}

function renderClubFilters() {
    const cont = document.getElementById('club-filters');
    let html = `<div class="filter-pill ${state.selectedClub === 'all' ? 'active' : ''}" onclick="setClubFilter('all', this)">Tutti</div>`;
    for (const c of state.data.clubs) {
        html += `<div class="filter-pill ${state.selectedClub === c.id ? 'active' : ''}" onclick="setClubFilter('${c.id}', this)">
            <span class="club-dot" style="background:${c.color};"></span>${c.short}
        </div>`;
    }
    cont.innerHTML = html;
}

function setClubFilter(clubId, el) {
    state.selectedClub = clubId;
    document.querySelectorAll('#club-filters .filter-pill').forEach(p => p.classList.remove('active'));
    el.classList.add('active');
    renderColumns();
}

function setTimeFilter(filter, el) {
    state.timeFilter = filter;
    el.parentElement.querySelectorAll('.filter-pill').forEach(p => p.classList.remove('active'));
    el.classList.add('active');
    renderColumns();
}

function shortDayName(fullDay) {
    return fullDay.replace('Lunedì', 'Lun').replace('Martedì', 'Mar')
                  .replace('Mercoledì', 'Mer').replace('Giovedì', 'Gio')
                  .replace('Venerdì', 'Ven').replace('Sabato', 'Sab')
                  .replace('Domenica', 'Dom');
}

function getFilteredSlots(daySlots, dayEpoch) {
    return daySlots.filter(s => {
        if (state.selectedClub !== 'all' && s.club_id !== state.selectedClub) return false;
        if (state.timeFilter === 'evening') {
            const h = parseInt(s.time.split(':')[0], 10);
            if (h < 18) return false;
        } else if (state.timeFilter === 'lunch') {
            const h = parseInt(s.time.split(':')[0], 10);
            if (h < 12 || h > 14) return false;
        }
        // Hide past slots for today (weekOffset === 0)
        // s.epoch is the day's midnight epoch, so combine with slot time
        if (state.weekOffset === 0 && dayEpoch && state.currentEpoch) {
            const parts = s.time.split(':');
            const slotH = parseInt(parts[0], 10) || 0;
            const slotM = parseInt(parts[1], 10) || 0;
            const slotEpoch = dayEpoch + slotH * 3600 + slotM * 60;
            if (slotEpoch < state.currentEpoch) return false;
        }
        return true;
    });
}

function initSelectedDay() {
    if (!state.data || !state.data.days || !state.data.days.length) {
        state.selectedDayIndex = 0;
        return;
    }
    // Keep current selection if valid
    if (state.selectedDayIndex !== undefined && state.selectedDayIndex >= 0 && state.selectedDayIndex < state.data.days.length) {
        return;
    }
    // Otherwise select today's index if present
    if (state.data.today_day) {
        const todayIdx = state.data.days.findIndex(d => d.day === state.data.today_day);
        if (todayIdx !== -1) {
            state.selectedDayIndex = todayIdx;
            return;
        }
    }
    // Default to the first day of the week
    state.selectedDayIndex = 0;
}

/* Single header component for the day-of-week row */
function renderDayHeaders() {
    const cont = document.getElementById('days-header');
    if (!state.data || !state.data.days.length) {
        cont.innerHTML = '';
        return;
    }

    initSelectedDay();

    let html = '';
    state.data.days.forEach((d, i) => {
        const slots = getFilteredSlots(d.slots, d.epoch);
        const isToday = state.data.today_day === d.day;
        const isPast = d.is_past ? ' past' : '';
        const isActive = (i === state.selectedDayIndex) ? ' active' : '';
        const countBadge = slots.length > 0 ? `<span class="day-count">${slots.length}</span>` : '';

        html += `
        <div class="day-head-cell${isToday ? ' today' : ''}${isPast}${isActive}" id="day-chip-${i}" onclick="selectDay(${i})">
            <span class="day-name">${shortDayName(d.day)}</span>
            ${countBadge}
        </div>`;
    });

    cont.innerHTML = html;
}

function renderColumns() {
    const cont = document.getElementById('columns-container');
    renderDayHeaders();
    if (!state.data || !state.data.days.length) {
        cont.innerHTML = '<div class="loading-box">Nessuna disponibilità.</div>';
        return;
    }

    let html = '';
    state.data.days.forEach((d, i) => {
        const slots = getFilteredSlots(d.slots, d.epoch);
        const isActive = (i === state.selectedDayIndex) ? ' active' : '';

        html += `
        <div class="day-col${state.data.today_day === d.day ? ' today' : ''}${d.is_past ? ' past' : ''}${isActive}" id="day-col-${i}">
            <div class="day-col-head${state.data.today_day === d.day ? ' today' : ''}">
                <span class="day-name">${shortDayName(d.day)}</span>
            </div>
            <div class="day-slots">`;

        if (!slots.length) {
            html += `<div class="empty-day">Nessun campo libero per questo giorno</div>`;
        } else {
            for (const s of slots) {
                html += `
                <a class="slot-card" href="${s.booking_url}" target="_blank" rel="noopener" title="${s.club_full} • ${s.court_full} (${s.group})">
                    <div class="slot-top">
                        <span class="slot-time">${s.time}</span>
                        <span class="slot-club-badge" style="background:${s.club_color}22; color:${s.club_color}; border:1px solid ${s.club_color}55;">
                            ${s.club}
                        </span>
                    </div>
                    <div class="slot-bottom">
                        <span class="slot-court-name">${s.court}</span>
                        <span class="slot-court-detail${s.surface && s.court_detail ? ' surface-' + s.surface : ''}">${s.court_detail}</span>
                    </div>
                </a>`;
            }
        }

        html += `
            </div>
        </div>`;
    });

    cont.innerHTML = html;
    scrollChipIntoView(state.selectedDayIndex);
}

/* Select active day */
function selectDay(idx) {
    if (!state.data || !state.data.days || idx < 0 || idx >= state.data.days.length) return;
    state.selectedDayIndex = idx;

    // Update day header chips active state
    const chips = document.querySelectorAll('#days-header .day-head-cell');
    chips.forEach((chip, i) => {
        chip.classList.toggle('active', i === idx);
    });

    // Update day columns active state
    const cols = document.querySelectorAll('#columns-container .day-col');
    cols.forEach((col, i) => {
        col.classList.toggle('active', i === idx);
    });

    scrollChipIntoView(idx);

    if (window.innerWidth > 768) {
        const board = document.getElementById('columns-container');
        const targetCol = document.getElementById('day-col-' + idx);
        if (board && targetCol) {
            board.scrollTo({ left: targetCol.offsetLeft - board.offsetLeft, behavior: 'smooth' });
        }
    }
}

function scrollChipIntoView(idx) {
    const head = document.getElementById('days-header');
    if (!head) return;
    const chip = document.getElementById(`day-chip-${idx}`);
    if (chip) {
        const chipLeft = chip.offsetLeft;
        const chipRight = chipLeft + chip.offsetWidth;
        const containerLeft = head.scrollLeft;
        const containerRight = containerLeft + head.clientWidth;

        if (chipLeft < containerLeft) {
            head.scrollTo({ left: chipLeft - 12, behavior: 'smooth' });
        } else if (chipRight > containerRight) {
            head.scrollTo({ left: chipRight - head.clientWidth + 12, behavior: 'smooth' });
        }
    }
}

/* Keep the sticky app-header height available to layered sticky elements */
function setHeaderVar() {
    const h = document.querySelector('.app-header');
    if (h) document.documentElement.style.setProperty('--hdr-h', h.offsetHeight + 'px');
}
window.addEventListener('resize', setHeaderVar);

/* Sync the day-name row when the 7-column strip scrolls horizontally (tablet) */
function setupScrollSync() {
    const board = document.getElementById('columns-container');
    const dayHead = document.getElementById('days-header');
    board.addEventListener('scroll', () => {
        if (dayHead) dayHead.scrollLeft = board.scrollLeft;
    }, { passive: true });
}

function getUUID() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return 'v-' + Math.random().toString(36).substring(2, 11) + '-' + Date.now().toString(36);
}

function initAnalyticsTracking() {
    let vid = localStorage.getItem('xprimo_vid');
    if (!vid) {
        vid = getUUID();
        localStorage.setItem('xprimo_vid', vid);
    }

    const lastActive = parseInt(localStorage.getItem('xprimo_last_active') || '0', 10);
    const now = Date.now();
    let sid = sessionStorage.getItem('xprimo_sid');

    // 30-minute session inactivity rule
    if (!sid || (now - lastActive > 30 * 60 * 1000)) {
        sid = getUUID();
        sessionStorage.setItem('xprimo_sid', sid);
    }
    localStorage.setItem('xprimo_last_active', now.toString());

    if (!window.hasTrackedSession) {
        window.hasTrackedSession = true;
        fetch('/api/analytics/track', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ visitor_id: vid, session_id: sid })
        }).catch(() => {});
    }
}

let analyticsPeriod = '7';

async function openAnalyticsDashboard() {
    let token = localStorage.getItem('xprimo_admin_token');
    if (!token) {
        token = prompt("Inserisci il token di amministrazione per le analytics:");
        if (!token) return;
        localStorage.setItem('xprimo_admin_token', token);
    }

    try {
        const resp = await fetch(`/api/analytics/stats?period=${analyticsPeriod}`, {
            headers: { 'X-Admin-Token': token }
        });
        if (resp.status === 401 || resp.status === 403) {
            alert("Token non autorizzato.");
            localStorage.removeItem('xprimo_admin_token');
            return;
        }
        const data = await resp.json();
        renderAnalyticsDashboard(data);
        document.getElementById('analytics-modal').style.display = 'block';
    } catch (err) {
        alert("Errore nel caricamento delle statistiche.");
    }
}

function closeAnalyticsDashboard() {
    document.getElementById('analytics-modal').style.display = 'none';
}

function setAnalyticsPeriod(p) {
    analyticsPeriod = p;
    openAnalyticsDashboard();
}

function renderAnalyticsDashboard(data) {
    document.getElementById('stat-unique').innerText = data.total_unique_visitors;
    document.getElementById('stat-visits').innerText = data.total_visits;
    document.getElementById('stat-7d').innerText = `${data.stats_7d.visits} visite (${data.stats_7d.unique_visitors} unici)`;
    document.getElementById('stat-30d').innerText = `${data.stats_30d.visits} visite (${data.stats_30d.unique_visitors} unici)`;
    document.getElementById('stat-all').innerText = `${data.stats_all.visits} visite (${data.stats_all.unique_visitors} unici)`;
    document.getElementById('stat-updated').innerText = data.updated_at;

    document.querySelectorAll('.analytics-period-pill').forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-period') === analyticsPeriod);
    });

    const container = document.getElementById('chart-bars-container');
    if (!data.daily || !data.daily.length) {
        container.innerHTML = '<div style="margin:auto; color:var(--text-dim); font-size:0.85rem;">Nessun dato per il periodo selezionato</div>';
        return;
    }

    const maxVal = Math.max(...data.daily.map(d => Math.max(d.visits, d.unique_visitors)), 1);
    let chartHtml = '';
    data.daily.forEach(d => {
        const vPct = Math.round((d.visits / maxVal) * 100);
        const uPct = Math.round((d.unique_visitors / maxVal) * 100);
        const shortDate = d.date.substring(5); // MM-DD
        chartHtml += `
        <div class="chart-col">
            <div class="chart-bar-group" title="${d.date}: ${d.visits} visite, ${d.unique_visitors} unici">
                <div class="chart-bar visits" style="height:${vPct}%;"></div>
                <div class="chart-bar uniques" style="height:${uPct}%;"></div>
            </div>
            <span class="chart-label">${shortDate}</span>
        </div>`;
    });
    container.innerHTML = chartHtml;
}

document.addEventListener('DOMContentLoaded', () => {
    initAnalyticsTracking();
    setupScrollSync();
    setupSwipeNav();
    loadData(false);
});

/* Touch swipe to change selected day or week (mobile) */
function setupSwipeNav() {
    let startX = 0;
    let startY = 0;
    const grid = document.getElementById('columns-container');
    if (!grid) return;
    
    grid.addEventListener('touchstart', (e) => {
        startX = e.touches[0].clientX;
        startY = e.touches[0].clientY;
    }, { passive: true });
    
    grid.addEventListener('touchend', (e) => {
        if (!startX) return;
        const dx = e.changedTouches[0].clientX - startX;
        const dy = e.changedTouches[0].clientY - startY;
        startX = 0;
        
        // Horizontal swipe > 50px, more horizontal than vertical
        if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) {
            if (window.innerWidth <= 768 && state.data && state.data.days) {
                if (dx < 0 && state.selectedDayIndex < state.data.days.length - 1) {
                    selectDay(state.selectedDayIndex + 1); // swipe left -> next day
                } else if (dx > 0 && state.selectedDayIndex > 0) {
                    selectDay(state.selectedDayIndex - 1); // swipe right -> prev day
                } else if (dx < 0 && state.selectedDayIndex === state.data.days.length - 1) {
                    changeWeek(1); // end of week -> next week
                } else if (dx > 0 && state.selectedDayIndex === 0) {
                    changeWeek(-1); // start of week -> prev week
                }
            } else {
                if (dx < 0) changeWeek(1);
                else changeWeek(-1);
            }
        }
    }, { passive: true });
}
</script>
</body>
</html>
"""

class SimpleAggregatorHandler(http.server.BaseHTTPRequestHandler):
    def _send_compressed_response(self, content_bytes, content_type="text/html; charset=utf-8", extra_headers=None):
        extra_headers = extra_headers or {}
        accept_encoding = self.headers.get("Accept-Encoding", "")
        try:
            if "gzip" in accept_encoding:
                compressed = gzip.compress(content_bytes)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(compressed)))
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(compressed)
            else:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content_bytes)))
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(content_bytes)
        except (BrokenPipeError, ConnectionResetError):
            # Client closed connection prematurely; ignore gracefully
            pass

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
        elif parsed.path == "/api/slots":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path in ("/", "/index.html"):
            self._send_compressed_response(HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif parsed.path == "/api/slots":
            try:
                week_offset = int(qs.get("week", ["0"])[0])
            except ValueError:
                week_offset = 0
            force = "force" in qs
            prefetch = "prefetch" in qs
            data = get_cached_data(week_offset=week_offset, force=force, allow_blocking=not prefetch)

            # Optional query filters to make payload lightweight if requested by caller
            club_filter = qs.get("club", [None])[0]
            day_filter = qs.get("day", [None])[0]
            if club_filter or day_filter:
                filtered_days = []
                total_filtered = 0
                for d in data.get("days", []):
                    if day_filter and day_filter.lower() not in d.get("day", "").lower():
                        continue
                    d_copy = dict(d)
                    d_slots = [s for s in d.get("slots", []) if not club_filter or s.get("club_id") == club_filter]
                    d_copy["slots"] = d_slots
                    total_filtered += len(d_slots)
                    filtered_days.append(d_copy)
                data = dict(data)
                data["days"] = filtered_days
                data["total_slots"] = total_filtered

            body = json.dumps(data).encode("utf-8")
            self._send_compressed_response(body, "application/json; charset=utf-8", {"Access-Control-Allow-Origin": "*"})
        elif parsed.path == "/api/analytics/stats":
            token = self.headers.get("X-Admin-Token") or qs.get("token", [""])[0]
            if token != ADMIN_TOKEN:
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Non autorizzato"}).encode("utf-8"))
                return
            period = qs.get("period", ["7"])[0]
            stats_data = get_analytics_stats(period)
            body = json.dumps(stats_data).encode("utf-8")
            self._send_compressed_response(body, "application/json; charset=utf-8", {"Access-Control-Allow-Origin": "*"})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/analytics/track":
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length > 4096:
                self.send_response(400)
                self.end_headers()
                return
            body = self.rfile.read(content_length)
            try:
                payload = json.loads(body.decode("utf-8"))
                visitor_id = payload.get("visitor_id")
                session_id = payload.get("session_id")
                success = track_visit(visitor_id, session_id)
                if success:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"status": "ok"}).encode("utf-8"))
                else:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Payload non valido"}).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"error": f"Errore parsing: {e}"}).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return

class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        _, err, _ = sys.exc_info()
        if isinstance(err, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

def run_server(port=8080):
    load_cache_from_disk()
    # Launch backend auto-refresh daemon loop
    refresher_thread = threading.Thread(target=background_refresh_loop, daemon=True, name="BackgroundRefresher")
    refresher_thread.start()
    
    server_address = ("", port)
    with ThreadedTCPServer(server_address, SimpleAggregatorHandler) as httpd:
        logging.info(f"🎾 xPrimo Aggregator avviato su http://localhost:{port}")
        httpd.serve_forever()

if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port)
