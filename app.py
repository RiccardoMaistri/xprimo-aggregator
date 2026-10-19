#!/usr/bin/env python3
"""
Lightweight Ultra-Minimal Web UI & Aggregator for Tennis Courts (xPrimo / Artico).
Single-line hyper-compact slot cards, 7 day columns, compact headers, zero DB.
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
        "color": "#10b981",
        "base_url": "https://www.ataprenota.it/it/prenota/",
        "groups": ["Campi all'aperto", "Campi Indoor"]
    },
    {
        "id": "trento",
        "name": "Tennis Trento",
        "short": "TN",
        "color": "#38bdf8",
        "base_url": "https://www.prenotatennistrento.it/it/prenota/",
        "groups": ["Tennis p.za Venezia"]
    },
    {
        "id": "argentario",
        "name": "GS Argentario",
        "short": "ARG",
        "color": "#f59e0b",
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola", "2. tennis Lavis"]
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

CACHE = {}
CACHE_TTL = 180  # 3 minutes

def simplify_court_name(raw_name):
    """
    Rende il nome del campo ultra-essenziale:
    'Campo 01' -> 'C1'
    'Campo 2 tennis' -> 'C2'
    'Campo 3 tennis Scoperto' -> 'C3 (Scop)'
    'Campo 5 tennis Coperto' -> 'C5 (Cop)'
    """
    m = re.search(r"(\d+)", raw_name)
    num = m.group(1).lstrip("0") if m else raw_name
    res = f"C{num}"
    if "scopert" in raw_name.lower():
        res += " Ext"
    elif "copert" in raw_name.lower() or "indoor" in raw_name.lower():
        res += " In"
    return res

def get_week_monday_epoch(week_offset=0):
    now = datetime.now(tz=ROME_TZ)
    monday = now - timedelta(days=now.weekday())
    monday_midnight = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    target_monday = monday_midnight + timedelta(weeks=week_offset)
    return int(target_monday.timestamp()), target_monday

def scrape_all_clubs(week_offset=0):
    monday_epoch, target_monday = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"{target_monday.strftime('%d/%m')} - {sunday_midnight.strftime('%d/%m/%Y')}"
    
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

                    short_court = simplify_court_name(cname)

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
                                "court": short_court,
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
        "updated_at": datetime.now().strftime("%H:%M:%S")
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
    <title>Campi Tennis</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg: #0b0f19;
            --surface: #111827;
            --surface-slot: #1a2234;
            --surface-hover: #243048;
            --border: #1f293d;
            --border-subtle: #2b3852;
            --text-main: #f3f4f6;
            --text-muted: #94a3b8;
            --text-dim: #64748b;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: 'Inter', -apple-system, sans-serif;
            background-color: var(--bg);
            color: var(--text-main);
            padding: 0.4rem 0.5rem;
            min-height: 100vh;
        }

        /* Minimal Header */
        .topbar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.5rem;
            flex-wrap: wrap;
            padding-bottom: 0.4rem;
            margin-bottom: 0.4rem;
            border-bottom: 1px solid var(--border);
            font-size: 0.78rem;
        }
        .week-nav {
            display: flex;
            align-items: center;
            gap: 0.3rem;
        }
        .nav-btn {
            background: var(--surface);
            border: 1px solid var(--border-subtle);
            color: var(--text-main);
            padding: 0.2rem 0.5rem;
            border-radius: 4px;
            cursor: pointer;
            font-size: 0.75rem;
            font-weight: 600;
        }
        .nav-btn:hover { background: var(--surface-hover); }
        .week-label {
            font-weight: 700;
            color: #fff;
            padding: 0.15rem 0.45rem;
            background: var(--surface);
            border-radius: 4px;
            border: 1px solid var(--border);
            font-size: 0.78rem;
        }

        .controls {
            display: flex;
            align-items: center;
            gap: 0.35rem;
            margin-left: auto;
        }
        .filter-pill {
            background: var(--surface);
            border: 1px solid var(--border-subtle);
            color: var(--text-muted);
            padding: 0.15rem 0.45rem;
            border-radius: 10px;
            font-size: 0.72rem;
            cursor: pointer;
            user-select: none;
            display: inline-flex;
            align-items: center;
            gap: 0.25rem;
        }
        .filter-pill.active {
            background: #2563eb;
            color: #fff;
            border-color: #3b82f6;
            font-weight: 600;
        }
        .club-dot {
            width: 6px;
            height: 6px;
            border-radius: 50%;
            display: inline-block;
        }

        /* 7 Columns Layout */
        .days-grid {
            display: grid;
            grid-template-columns: repeat(7, minmax(115px, 1fr));
            gap: 0.35rem;
            overflow-x: auto;
            align-items: start;
        }
        @media (max-width: 950px) {
            .days-grid {
                grid-template-columns: repeat(7, 130px);
            }
        }

        .day-col {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 6px;
            display: flex;
            flex-direction: column;
            overflow: hidden;
            min-height: calc(100vh - 60px);
        }
        .day-header {
            background: #141c2c;
            padding: 0.3rem 0.4rem;
            border-bottom: 1px solid var(--border);
            display: flex;
            justify-content: space-between;
            align-items: baseline;
            position: sticky;
            top: 0;
            z-index: 2;
        }
        .day-name {
            font-size: 0.75rem;
            font-weight: 700;
            color: #fff;
        }
        .day-count {
            font-size: 0.65rem;
            color: var(--text-dim);
            font-family: 'JetBrains Mono', monospace;
        }

        .day-slots {
            padding: 0.25rem;
            display: flex;
            flex-direction: column;
            gap: 0.2rem;
            flex: 1;
        }

        /* Ultra-minimal Single-line Slot */
        .slot-item {
            background: var(--surface-slot);
            border: 1px solid var(--border-subtle);
            border-radius: 4px;
            padding: 0.25rem 0.35rem;
            text-decoration: none;
            color: inherit;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.25rem;
            transition: all 0.1s ease;
            font-size: 0.73rem;
            line-height: 1;
        }
        .slot-item:hover {
            background: var(--surface-hover);
            border-color: #64748b;
        }
        .slot-time {
            font-family: 'JetBrains Mono', monospace;
            font-weight: 700;
            color: #fff;
            font-size: 0.78rem;
        }
        .slot-info {
            display: flex;
            align-items: center;
            gap: 0.3rem;
        }
        .slot-court {
            color: var(--text-muted);
            font-size: 0.68rem;
            font-weight: 500;
        }
        .slot-badge {
            font-size: 0.62rem;
            font-weight: 700;
            padding: 0.08rem 0.25rem;
            border-radius: 3px;
            text-transform: uppercase;
            letter-spacing: -0.02em;
        }

        .empty-day {
            text-align: center;
            font-size: 0.68rem;
            color: var(--text-dim);
            padding: 1.5rem 0.2rem;
        }
        .loading-box {
            text-align: center;
            padding: 3rem 1rem;
            color: var(--text-muted);
            font-size: 0.85rem;
            grid-column: 1 / -1;
        }
    </style>
</head>
<body>

<div class="topbar">
    <div class="week-nav">
        <button class="nav-btn" onclick="changeWeek(-1)">◀</button>
        <div class="week-label" id="week-label">...</div>
        <button class="nav-btn" onclick="changeWeek(1)">▶</button>
    </div>

    <!-- Filters -->
    <div class="controls">
        <div style="display:flex; gap:0.2rem;" id="club-filters"></div>
        <div style="height:12px; width:1px; background:var(--border-subtle); margin:0 0.15rem;"></div>
        <div style="display:flex; gap:0.2rem;">
            <div class="filter-pill active" onclick="setTimeFilter('all', this)">Tutti</div>
            <div class="filter-pill" onclick="setTimeFilter('lunch', this)">12-14</div>
            <div class="filter-pill" onclick="setTimeFilter('evening', this)">18+</div>
        </div>
        <button class="nav-btn" id="refresh-btn" onclick="loadData(true)" title="Forza ricarica">🔄</button>
    </div>
</div>

<!-- 7 Day Columns -->
<div class="days-grid" id="columns-container">
    <div class="loading-box">Caricamento disponibilità...</div>
</div>

<script>
let state = {
    weekOffset: 0,
    data: null,
    selectedClub: 'all',
    timeFilter: 'all'
};

async function loadData(force = false) {
    const btn = document.getElementById('refresh-btn');
    btn.disabled = true;
    btn.innerText = '⏳';

    try {
        const resp = await fetch(`/api/slots?week=${state.weekOffset}` + (force ? '&force=1' : ''));
        const json = await resp.json();
        state.data = json;
        
        document.getElementById('week-label').innerText = json.week_label + (state.weekOffset === 0 ? ' (Oggi)' : '');
        renderClubFilters();
        renderColumns();
    } catch (err) {
        document.getElementById('columns-container').innerHTML = '<div class="loading-box" style="color:#ef4444;">Errore di caricamento. Riprova.</div>';
    } finally {
        btn.disabled = false;
        btn.innerText = '🔄';
    }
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

function getFilteredSlots(daySlots) {
    return daySlots.filter(s => {
        if (state.selectedClub !== 'all' && s.club_id !== state.selectedClub) return false;
        if (state.timeFilter === 'evening') {
            const h = parseInt(s.time.split(':')[0], 10);
            if (h < 18) return false;
        } else if (state.timeFilter === 'lunch') {
            const h = parseInt(s.time.split(':')[0], 10);
            if (h < 12 || h > 14) return false;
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
        const slots = getFilteredSlots(d.slots);
        
        let shortDay = d.day.replace('Lunedì', 'Lun').replace('Martedì', 'Mar')
                            .replace('Mercoledì', 'Mer').replace('Giovedì', 'Gio')
                            .replace('Venerdì', 'Ven').replace('Sabato', 'Sab')
                            .replace('Domenica', 'Dom').replace(' Ottobre', '').replace(' Novembre', ' Nov');

        html += `
        <div class="day-col">
            <div class="day-header">
                <span class="day-name">${shortDay}</span>
                <span class="day-count">${slots.length}</span>
            </div>
            <div class="day-slots">`;

        if (!slots.length) {
            html += `<div class="empty-day">-</div>`;
        } else {
            for (const s of slots) {
                html += `
                <a class="slot-item" href="${s.booking_url}" target="_blank" rel="noopener" title="${s.club_full} - ${s.court_full} (${s.group})">
                    <span class="slot-time">${s.time}</span>
                    <div class="slot-info">
                        <span class="slot-court">${s.court}</span>
                        <span class="slot-badge" style="background:${s.club_color}22; color:${s.club_color}; border:1px solid ${s.club_color}55;">
                            ${s.club}
                        </span>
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
        logging.info(f"🎾 Tennis Aggregator Ultra-Minimal avviato su http://localhost:{port}")
        httpd.serve_forever()

if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port)
