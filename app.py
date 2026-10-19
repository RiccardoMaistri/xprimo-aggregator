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
        "short": "Trento",
        "color": "#38bdf8", # sky blue
        "base_url": "https://www.prenotatennistrento.it/it/prenota/",
        "groups": ["Tennis p.za Venezia"]
    },
    {
        "id": "argentario",
        "name": "GS Argentario",
        "short": "Argentario",
        "color": "#f59e0b", # amber
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola", "2. tennis Lavis"]
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

CACHE = {}
CACHE_TTL = 600  # 10 minutes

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
    return int(target_monday.timestamp()), target_monday

def scrape_all_clubs(week_offset=0):
    monday_epoch, target_monday = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"{target_monday.strftime('%d %b')} – {sunday_midnight.strftime('%d %b %Y')}"
    
    all_slots = []
    for club in CLUBS:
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

                courts = []
                for a in soup.find_all("a"):
                    href = a.get("href", "")
                    if "filter_pcampo_id" in href:
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                        cid = qs.get("filter_pcampo_id", [None])[0]
                        courts.append((a.get_text(strip=True), cid))

                for cname, cid in courts:
                    court_url = (
                        club["base_url"]
                        + f"?_a=primopob.prenota_week&filter_pcampo_id={cid}&filter_epoch={monday_epoch}"
                    )
                    rc = session.get(court_url, headers={"Referer": index_url}, timeout=10)
                    sc = BeautifulSoup(rc.text, "html.parser")

                    clean_name, court_badge = clean_court_name(cname)

                    for col in sc.find_all("td", class_="cal_td"):
                        dow = col.find("div", class_="cal_dow")
                        day_text = dow.get_text(separator=" ", strip=True) if dow else ""

                        for slot in col.find_all("div", class_="slot_ready"):
                            ora_el = slot.find("div", class_="slot_ora")
                            if not ora_el:
                                continue
                            time_str = ora_el.get_text(strip=True)
                            epoch = slot.get("data-filter_epoch", "")

                            all_slots.append({
                                "club_id": club["id"],
                                "club": club["short"],
                                "club_full": club["name"],
                                "club_color": club["color"],
                                "group": group_name,
                                "court": clean_name,
                                "court_detail": court_badge,
                                "court_full": cname,
                                "court_id": cid,
                                "day": day_text,
                                "time": time_str,
                                "epoch": int(epoch) if epoch.isdigit() else 0,
                                "booking_url": court_url
                            })
        except Exception as e:
            logging.error(f"Errore scraping {club['name']} (week_offset={week_offset}): {e}")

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

    return {
        "week_offset": week_offset,
        "week_label": week_label,
        "days": sorted_days,
        "total_slots": len(all_slots),
        "clubs": [{"id": c["id"], "name": c["name"], "short": c["short"], "color": c["color"]} for c in CLUBS],
        "updated_at": datetime.now().strftime("%H:%M:%S"),
        "current_epoch": int(datetime.now(tz=ROME_TZ).timestamp())
    }

def get_cached_data(week_offset=0, force=False):
    now = time.time()
    cached = CACHE.get(week_offset)
    if force or cached is None or (now - cached["last_updated"] > CACHE_TTL):
        data = scrape_all_clubs(week_offset)
        CACHE[week_offset] = {
            "data": data,
            "last_updated": now
        }
    return CACHE[week_offset]["data"]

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

        /* Top Navigation Bar */
        .topbar {
            position: sticky;
            top: 0;
            z-index: 10;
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

        .day-col {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 10px;
            display: flex;
            flex-direction: column;
            overflow: hidden;
            min-height: calc(100vh - 85px);
        }
        .day-header {
            background: #182234;
            padding: 0.55rem 0.65rem;
            border-bottom: 1px solid var(--border);
            position: sticky;
            top: 0;
            z-index: 2;
            display: flex;
            justify-content: space-between;
            align-items: center;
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
        }

        .day-slots {
            padding: 0.45rem;
            display: flex;
            flex-direction: column;
            gap: 0.4rem;
            flex: 1;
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
    </style>
</head>
<body>

<div class="topbar">
    <div class="brand">🎾 Campi Liberi</div>

    <div class="week-nav">
        <button class="nav-btn" onclick="changeWeek(-1)" title="Settimana precedente">◀</button>
        <div class="week-label">
            <span id="week-label">Caricamento...</span>
            <span class="week-tag" id="week-tag" style="display:none;">Oggi</span>
        </div>
        <button class="nav-btn" onclick="changeWeek(1)" title="Settimana successiva">▶</button>
    </div>

    <!-- Filters -->
    <div class="controls">
        <div style="display:flex; gap:0.3rem;" id="club-filters"></div>
        <div style="height:14px; width:1px; background:var(--border); margin:0 0.2rem;"></div>
        <div style="display:flex; gap:0.3rem;">
            <div class="filter-pill active" onclick="setTimeFilter('all', this)">Tutti</div>
            <div class="filter-pill" onclick="setTimeFilter('lunch', this)">12-14:30</div>
            <div class="filter-pill" onclick="setTimeFilter('evening', this)">Dalle 18:00</div>
        </div>
        <button class="nav-btn" id="refresh-btn" onclick="loadData(true)" title="Ricarica disponibilità">🔄</button>
    </div>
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
    currentEpoch: 0
};

async function loadData(force = false) {
    const btn = document.getElementById('refresh-btn');
    btn.disabled = true;
    btn.innerText = '⏳';

    try {
        const resp = await fetch(`/api/slots?week=${state.weekOffset}` + (force ? '&force=1' : ''));
        const json = await resp.json();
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

        // Pre-load next week in background for instant navigation
        preloadNextWeek();
    } catch (err) {
        document.getElementById('columns-container').innerHTML = '<div class="loading-box" style="color:#ef4444;">Errore di caricamento. Riprova.</div>';
    } finally {
        btn.disabled = false;
        btn.innerText = '🔄';
    }
}

function preloadNextWeek() {
    const nextWeek = state.weekOffset + 1;
    // Only preload if not already cached (avoid redundant requests)
    if (!window.preloadedWeeks) window.preloadedWeeks = new Set();
    if (window.preloadedWeeks.has(nextWeek)) return;
    
    window.preloadedWeeks.add(nextWeek);
    fetch(`/api/slots?week=${nextWeek}`, { priority: 'low' }).catch(() => {
        window.preloadedWeeks.delete(nextWeek);
    });
}

function changeWeek(delta) {
    state.weekOffset += delta;
    loadData(false);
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

function renderColumns() {
    const cont = document.getElementById('columns-container');
    if (!state.data || !state.data.days.length) {
        cont.innerHTML = '<div class="loading-box">Nessuna disponibilità.</div>';
        return;
    }

    let html = '';
    for (const d of state.data.days) {
        const slots = getFilteredSlots(d.slots, d.epoch);
        
        let shortDay = d.day.replace('Lunedì', 'Lun').replace('Martedì', 'Mar')
                            .replace('Mercoledì', 'Mer').replace('Giovedì', 'Gio')
                            .replace('Venerdì', 'Ven').replace('Sabato', 'Sab')
                            .replace('Domenica', 'Dom');

        html += `
        <div class="day-col">
            <div class="day-header">
                <span class="day-name">${shortDay}</span>
                <span class="day-count">${slots.length} liberi</span>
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
    }

    cont.innerHTML = html;
}

document.addEventListener('DOMContentLoaded', () => loadData(false));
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
