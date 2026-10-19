#!/usr/bin/env python3
"""
Clean, Balanced Modern Web UI & Aggregator for Tennis Courts (xPrimo / Artico).
7-day column layout, readable courts, clear club tags, zero DB.
"""

import collections
import http.server
import json
import logging
import re
import socketserver
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
import zoneinfo

import requests
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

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
        "id": "argentario",
        "name": "GS Argentario",
        "short": "ARG",
        "color": "#f59e0b", # amber
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola", "2. tennis Lavis"]
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

# Per-club cache with metadata for delta updates
CLUB_CACHE = {}  # {(club_id, week_offset): {"slots": [...], "last_updated": ts, "etag": str, "status": "fresh|stale|fetching"}}
CACHE_TTL = 180  # 3 minutes - fresh
STALE_TTL = 600  # 10 minutes - serve stale while background refresh

def get_club_cache_key(club_id, week_offset):
    return (club_id, week_offset)

def is_cache_fresh(club_id, week_offset):
    key = get_club_cache_key(club_id, week_offset)
    entry = CLUB_CACHE.get(key)
    if not entry:
        return False
    age = time.time() - entry["last_updated"]
    return age < CACHE_TTL

def is_cache_usable(club_id, week_offset):
    """Cache is usable if fresh or within stale window."""
    key = get_club_cache_key(club_id, week_offset)
    entry = CLUB_CACHE.get(key)
    if not entry:
        return False
    age = time.time() - entry["last_updated"]
    return age < STALE_TTL

def mark_club_fetching(club_id, week_offset):
    """Mark a club as being fetched to prevent duplicate requests."""
    key = get_club_cache_key(club_id, week_offset)
    if key in CLUB_CACHE:
        CLUB_CACHE[key]["status"] = "fetching"
    else:
        CLUB_CACHE[key] = {"status": "fetching", "last_updated": 0}

def store_club_data(club_id, week_offset, slots, etag=None):
    key = get_club_cache_key(club_id, week_offset)
    CLUB_CACHE[key] = {
        "slots": slots,
        "last_updated": time.time(),
        "etag": etag,
        "status": "fresh"
    }

def get_cached_club_slots(club_id, week_offset):
    key = get_club_cache_key(club_id, week_offset)
    entry = CLUB_CACHE.get(key)
    if entry and entry.get("slots"):
        return entry["slots"]
    return None

def clean_court_name(raw_name):
    """
    Rende il nome del campo pulito e leggibile senza abbreviazioni criptiche:
    'Campo 01' -> 'Campo 1'
    'Campo 2 tennis' -> 'Campo 2'
    'Campo 3 tennis Scoperto' -> 'Campo 3 (Est)'
    'Campo 5 tennis Coperto' -> 'Campo 5 (Cop)'
    """
    m = re.search(r"(\d+)", raw_name)
    num = m.group(1).lstrip("0") if m else ""
    base = f"Campo {num}" if num else raw_name
    
    extra = ""
    lower = raw_name.lower()
    if "scopert" in lower:
        extra = " • All'aperto"
    elif "copert" in lower or "indoor" in lower:
        extra = " • Coperto"
    return base, extra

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
    """Scrape a single club for a given week. Returns (slots, etag)."""
    monday_epoch, target_monday, _ = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"{target_monday.strftime('%d %b')} – {sunday_midnight.strftime('%d %b %Y')}"
    
    all_slots = []
    try:
        session = requests.Session()
        session.headers.update(HEADERS)
        index_url = club["base_url"] + "?_a=primopob.prenota_index"
        session.get(index_url, timeout=10)

        for group_name in club["groups"]:
            group_url = (
                club["base_url"]
                + "?_a=primopob.prenota_week"
                + "&filter_raggruppo=" + urllib.parse.quote_plus(group_name)
                + f"&filter_epoch={monday_epoch}"
            )
            resp = session.get(group_url, headers={"Referer": index_url}, timeout=10)
            soup = BeautifulSoup(resp.text, "html.parser")

            # Discover courts from navigation links (for court_id and clean names)
            court_map = {}  # court_id -> (clean_name, court_badge, court_full)
            for a in soup.find_all("a"):
                href = a.get("href", "")
                if "filter_pcampo_id" in href:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    cid = qs.get("filter_pcampo_id", [None])[0]
                    cname = a.get_text(strip=True)
                    if cid and cid not in court_map:
                        clean_name, court_badge = clean_court_name(cname)
                        court_map[cid] = (clean_name, court_badge, cname)

            # Parse ALL slots directly from the group page (no per-court requests!)
            # The group page already contains all courts' availability
            for col in soup.find_all("td", class_="cal_td"):
                dow = col.find("div", class_="cal_dow")
                day_text = dow.get_text(separator=" ", strip=True) if dow else ""

                for slot in col.find_all("div", class_="slot_ready"):
                    ora_el = slot.find("div", class_="slot_ora")
                    if not ora_el:
                        continue
                    time_str = ora_el.get_text(strip=True)
                    epoch = slot.get("data-filter_epoch", "")
                    
                    # Determine which court this slot belongs to
                    # The slot is inside a column structure; find the court context
                    # xPrimo puts court identifier in the slot or parent elements
                    court_id = None
                    court_clean = "Campo"
                    court_badge = ""
                    court_full = ""
                    
                    # Try to find court_id from slot attributes or parent elements
                    # Check slot's data attributes first
                    if slot.get("data-pcampo_id"):
                        court_id = slot.get("data-pcampo_id")
                    elif slot.get("data-campo_id"):
                        court_id = slot.get("data-campo_id")
                    else:
                        # Fallback: find nearest court header/link in the column
                        # The column may have court context; check parent structure
                        pass
                    
                    # If we can't determine court_id from slot, use the first court as fallback
                    # (This shouldn't happen with proper xPrimo HTML, but safety net)
                    if not court_id and court_map:
                        court_id = list(court_map.keys())[0]
                    
                    if court_id and court_id in court_map:
                        court_clean, court_badge, court_full = court_map[court_id]
                    elif court_map:
                        # Use first available court
                        court_id, (court_clean, court_badge, court_full) = list(court_map.items())[0]
                    
                    # Build booking URL for this specific court
                    booking_url = (
                        club["base_url"]
                        + f"?_a=primopob.prenota_week&filter_pcampo_id={court_id}&filter_epoch={monday_epoch}"
                    ) if court_id else group_url

                    all_slots.append({
                        "club_id": club["id"],
                        "club": club["short"],
                        "club_full": club["name"],
                        "club_color": club["color"],
                        "group": group_name,
                        "court": court_clean,
                        "court_detail": court_badge,
                        "court_full": court_full,
                        "court_id": court_id or "",
                        "day": day_text,
                        "time": time_str,
                        "epoch": int(epoch) if epoch.isdigit() else 0,
                        "booking_url": booking_url
                    })
    except Exception as e:
        logging.error(f"Errore scraping {club['name']} (week_offset={week_offset}): {e}")
        raise
    
    return all_slots, None  # etag not available from these sites

def scrape_all_clubs(week_offset=0):
    """Scrape all clubs, using cache where fresh. Returns combined result."""
    monday_epoch, target_monday, today_label = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"{target_monday.strftime('%d %b')} – {sunday_midnight.strftime('%d %b %Y')}"
    
    all_slots = []
    stale_clubs = []
    
    # First pass: collect fresh cached data, identify stale clubs
    for club in CLUBS:
        if is_cache_fresh(club["id"], week_offset):
            cached = get_cached_club_slots(club["id"], week_offset)
            if cached:
                all_slots.extend(cached)
                continue
        stale_clubs.append(club)
    
    # Second pass: fetch stale clubs
    for club in stale_clubs:
        try:
            mark_club_fetching(club["id"], week_offset)
            slots, etag = scrape_club(club, week_offset)
            store_club_data(club["id"], week_offset, slots, etag)
            all_slots.extend(slots)
        except Exception as e:
            logging.error(f"Errore scraping {club['name']}: {e}")
            # Try to serve stale data if available
            if is_cache_usable(club["id"], week_offset):
                cached = get_cached_club_slots(club["id"], week_offset)
                if cached:
                    all_slots.extend(cached)
    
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

    return {
        "week_offset": week_offset,
        "week_label": week_label,
        "today_day": today_label if week_offset == 0 else "",
        "days": sorted_days,
        "total_slots": len(all_slots),
        "clubs": [{"id": c["id"], "name": c["name"], "short": c["short"], "color": c["color"]} for c in CLUBS],
        "updated_at": datetime.now().strftime("%H:%M:%S"),
        "current_epoch": int(now.timestamp()),
        "_meta": {
            "stale_clubs": [c["id"] for c in stale_clubs],
            "cache_hits": len(CLUBS) - len(stale_clubs)
        }
    }

def refresh_club_async(club_id, week_offset):
    """Background refresh for a single club. Called without blocking."""
    club = next((c for c in CLUBS if c["id"] == club_id), None)
    if not club:
        return
    try:
        slots, etag = scrape_club(club, week_offset)
        store_club_data(club_id, week_offset, slots, etag)
    except Exception as e:
        logging.error(f"Background refresh failed for {club_id}: {e}")

def get_cached_data(week_offset=0, force=False):
    """Get data for a week, using cache. If force=True, mark all as stale."""
    if force:
        # Mark all clubs for this week as needing refresh
        for club in CLUBS:
            key = get_club_cache_key(club["id"], week_offset)
            if key in CLUB_CACHE:
                CLUB_CACHE[key]["status"] = "stale"
    
    # This will fetch stale clubs synchronously
    data = scrape_all_clubs(week_offset)
    
    # Kick off background refresh for any still-stale clubs
    for club in CLUBS:
        key = get_club_cache_key(club["id"], week_offset)
        entry = CLUB_CACHE.get(key)
        if entry and entry.get("status") == "stale":
            threading.Thread(target=refresh_club_async, args=(club["id"], week_offset), daemon=True).start()
    
    return data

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

            /* Stacked days, no horizontal scrolling.
               Day-of-week chips stay as a compact selector strip. */
            .days-header {
                display: flex;
                gap: 0.4rem;
                margin-top: 0.55rem;
                overflow-x: auto;
                -webkit-overflow-scrolling: touch;
            }
            .day-head-cell {
                flex: 0 0 auto;
                gap: 0.45rem;
                padding: 0.4rem 0.75rem;
                border-radius: 16px;
            }
            .day-head-cell.active {
                background: #2563eb;
                border-color: #3b82f6;
            }
            .days-grid {
                grid-template-columns: 1fr;
                gap: 0.8rem;
                overflow-x: visible;
            }
            .day-col {
                min-height: auto;
                scroll-margin-top: calc(var(--hdr-h, 0px) + 6px);
            }
            .day-col-head {
                display: flex;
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
                padding: 1.5rem 0.5rem;
            }
        }
    </style>
</head>
<body>

<!-- Single Header Component: week selection, circolo filters, day-of-week row -->
<div class="app-header">
    <div class="topbar">
        <div class="brand">🎾 Campi Liberi</div>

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

<script>
let state = {
    weekOffset: 0,
    data: null,
    selectedClub: 'all',
    timeFilter: 'all',
    currentEpoch: 0,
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
            prefetchWeek(state.weekOffset - 1);
            prefetchWeek(state.weekOffset + 1);
        }
    } catch (err) {
        document.getElementById('columns-container').innerHTML = '<div class="loading-box" style="color:#ef4444;">Errore di caricamento. Riprova.</div>';
    } finally {
        btn.disabled = false;
        btn.innerText = '🔄';
    }
}

async function prefetchWeek(weekOffset) {
    // Skip if already cached, in flight, or too far (limit to ±2 weeks)
    if (Math.abs(weekOffset) > 2) return;
    if (state.prefetchCache[weekOffset] || state.prefetchInFlight.has(weekOffset)) return;
    
    state.prefetchInFlight.add(weekOffset);
    try {
        const resp = await fetch(`/api/slots?week=${weekOffset}`, { priority: 'low' });
        const json = await resp.json();
        state.prefetchCache[weekOffset] = json;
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
        // Hide past slots for current day (weekOffset === 0)
        if (state.weekOffset === 0 && dayEpoch && state.currentEpoch) {
            if (s.epoch < state.currentEpoch) return false;
        }
        return true;
    });
}

/* Single header component for the day-of-week row */
function renderDayHeaders() {
    const cont = document.getElementById('days-header');
    if (!state.data || !state.data.days.length) {
        cont.innerHTML = '';
        return;
    }

    let html = '';
    state.data.days.forEach((d, i) => {
        const slots = getFilteredSlots(d.slots, d.epoch);
        const isToday = state.data.today_day === d.day;
        const isPast = d.is_past ? ' past' : '';

        html += `
        <div class="day-head-cell${isToday ? ' today' : ''}${isPast}" onclick="jumpToDay(${i})">
            <span class="day-name">${shortDayName(d.day)}</span>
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

        html += `
        <div class="day-col${state.data.today_day === d.day ? ' today' : ''}${d.is_past ? ' past' : ''}" id="day-col-${i}">
            <div class="day-col-head${state.data.today_day === d.day ? ' today' : ''}">
                <span class="day-name">${shortDayName(d.day)}</span>
            </div>
            <div class="day-slots">`;

        if (!slots.length) {
            html += `<div class="empty-day">Nessun campo libero</div>`;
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
                        <span class="slot-court-detail">${s.court_detail}</span>
                    </div>
                </a>`;
            }
        }

        html += `
            </div>
        </div>`;
    });

    cont.innerHTML = html;
}

/* Tap a day chip: scroll that day into view (stacked on mobile, horizontal on desktop) */
function jumpToDay(idx) {
    const col = document.getElementById('day-col-' + idx);
    if (!col) return;
    if (window.innerWidth <= 768) {
        col.scrollIntoView({ behavior: 'smooth', block: 'start' });
    } else {
        const board = document.getElementById('columns-container');
        board.scrollTo({ left: col.offsetLeft - board.offsetLeft, behavior: 'smooth' });
    }
}

/* Scrollspy: highlight the chip of the day currently in view (mobile) */
function updateActiveDay() {
    if (window.innerWidth > 768 || !state.data || !state.data.days.length) return;
    const head = document.getElementById('days-header');
    if (!head) return;
    const hdrH = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--hdr-h')) || 0;
    const cells = Array.from(head.children);
    let active = -1;
    document.querySelectorAll('.days-grid .day-col').forEach((col, i) => {
        if (col.getBoundingClientRect().top - (hdrH + 60) <= 0) active = i;
    });
    cells.forEach((c, i) => c.classList.toggle('active', active !== -1 && i === active));
    if (active !== -1) {
        const chip = cells[active];
        const visible = chip.offsetLeft >= head.scrollLeft && chip.offsetLeft + chip.offsetWidth <= head.scrollLeft + head.clientWidth;
        if (!visible) head.scrollTo({ left: chip.offsetLeft - 12, behavior: 'smooth' });
    }
}
window.addEventListener('scroll', updateActiveDay, { passive: true });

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

document.addEventListener('DOMContentLoaded', () => {
    setupScrollSync();
    setupSwipeNav();
    loadData(false);
});

/* Touch swipe to change week (mobile) */
function setupSwipeNav() {
    let startX = 0;
    let startY = 0;
    const grid = document.getElementById('columns-container');
    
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
            if (dx < 0) changeWeek(1);   // swipe left -> next week
            else changeWeek(-1);         // swipe right -> prev week
        }
    }, { passive: true });
}
</script>
</body>
</html>
"""

class SimpleAggregatorHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))
        elif parsed.path == "/api/slots":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                week_offset = int(qs.get("week", ["0"])[0])
            except ValueError:
                week_offset = 0
            force = "force" in qs
            data = get_cached_data(week_offset=week_offset, force=force)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return

def run_server(port=8080):
    threading.Thread(target=get_cached_data, args=(0,), daemon=True).start()
    server_address = ("", port)
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(server_address, SimpleAggregatorHandler) as httpd:
        logging.info(f"🎾 xPrimo Aggregator avviato su http://localhost:{port}")
        httpd.serve_forever()

if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port)
