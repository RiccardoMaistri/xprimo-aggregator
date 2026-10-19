#!/usr/bin/env python3
"""
Lightweight Web UI & Aggregator for Tennis Courts (xPrimo / Artico).
Zero DB: in-memory cache, week navigation (prev/next week), standard library http.server.
"""

import collections
import http.server
import json
import logging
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
        "color": "#10b981", # emerald
        "base_url": "https://www.ataprenota.it/it/prenota/",
        "groups": ["Campi all'aperto", "Campi Indoor"]
    },
    {
        "id": "trento",
        "name": "Tennis Trento (P.za Venezia)",
        "color": "#3b82f6", # blue
        "base_url": "https://www.prenotatennistrento.it/it/prenota/",
        "groups": ["Tennis p.za Venezia"]
    },
    {
        "id": "argentario",
        "name": "GS Argentario",
        "color": "#f59e0b", # amber
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola", "2. tennis Lavis"]
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

# Cache structure: CACHE[week_offset] = {"data": ..., "last_updated": ...}
CACHE = {}
CACHE_TTL = 180  # 3 minutes

def get_week_monday_epoch(week_offset=0):
    """Calcola il timestamp Unix (secondi) del Lunedì a mezzanotte (Europe/Rome) con offset settimanale."""
    now = datetime.now(tz=ROME_TZ)
    # lunedì della settimana corrente
    monday = now - timedelta(days=now.weekday())
    monday_midnight = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    target_monday = monday_midnight + timedelta(weeks=week_offset)
    return int(target_monday.timestamp()), target_monday

def scrape_all_clubs(week_offset=0):
    monday_epoch, target_monday = get_week_monday_epoch(week_offset)
    sunday_midnight = target_monday + timedelta(days=6)
    week_label = f"Settimana {target_monday.strftime('%d/%m/%Y')} - {sunday_midnight.strftime('%d/%m/%Y')}"
    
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
                                "club": club["name"],
                                "club_color": club["color"],
                                "group": group_name,
                                "court": cname,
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
        "clubs": [{"id": c["id"], "name": c["name"], "color": c["color"]} for c in CLUBS],
        "updated_at": datetime.now().strftime("%H:%M:%S (%d/%m/%Y)")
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
    <title>Disponibilità Campi Tennis & Padel</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg: #0f172a;
            --surface: #1e293b;
            --surface-hover: #334155;
            --border: #334155;
            --text-main: #f8fafc;
            --text-muted: #94a3b8;
            --primary: #38bdf8;
            --accent: #22c55e;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
            background-color: var(--bg);
            color: var(--text-main);
            padding: 1.5rem 1rem 3rem;
            min-height: 100vh;
        }
        .container { max-width: 1200px; margin: 0 auto; }
        
        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 1rem;
            margin-bottom: 1.2rem;
            padding-bottom: 1rem;
            border-bottom: 1px solid var(--border);
        }
        h1 { font-size: 1.45rem; font-weight: 700; color: #fff; display: flex; align-items: center; gap: 0.5rem; }
        .meta { font-size: 0.85rem; color: var(--text-muted); }
        .btn {
            background: #2563eb;
            color: #fff;
            border: none;
            padding: 0.45rem 0.9rem;
            border-radius: 8px;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.2s;
            font-size: 0.85rem;
            display: inline-flex;
            align-items: center;
            gap: 0.4rem;
        }
        .btn:hover { background: #1d4ed8; }
        .btn:disabled { opacity: 0.6; cursor: not-allowed; }

        /* Week Navigation Bar */
        .week-nav {
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 0.65rem 1rem;
            margin-bottom: 1rem;
        }
        .week-title {
            font-size: 1rem;
            font-weight: 700;
            color: #fff;
            display: flex;
            align-items: center;
            gap: 0.5rem;
        }
        .week-badge {
            font-size: 0.75rem;
            background: rgba(56, 189, 248, 0.2);
            color: #38bdf8;
            padding: 0.15rem 0.5rem;
            border-radius: 6px;
            font-weight: 600;
        }
        .nav-btn {
            background: #0f172a;
            border: 1px solid var(--border);
            color: var(--text-main);
            padding: 0.45rem 0.85rem;
            border-radius: 8px;
            cursor: pointer;
            font-size: 0.85rem;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 0.35rem;
            transition: all 0.15s;
        }
        .nav-btn:hover { background: var(--surface-hover); border-color: #64748b; }
        .nav-btn:disabled { opacity: 0.4; cursor: not-allowed; }

        /* Filters */
        .filters {
            background: var(--surface);
            border-radius: 12px;
            padding: 0.85rem 1rem;
            margin-bottom: 1.2rem;
            display: flex;
            flex-wrap: wrap;
            gap: 1rem;
            align-items: center;
            border: 1px solid var(--border);
        }
        .filter-group { display: flex; align-items: center; gap: 0.5rem; }
        .filter-label { font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); }
        .filter-pill {
            background: #0f172a;
            border: 1px solid var(--border);
            color: var(--text-muted);
            padding: 0.35rem 0.75rem;
            border-radius: 20px;
            font-size: 0.8rem;
            cursor: pointer;
            transition: all 0.2s;
            user-select: none;
        }
        .filter-pill.active {
            background: #38bdf8;
            color: #0f172a;
            font-weight: 600;
            border-color: #38bdf8;
        }

        /* Day Tabs */
        .day-tabs {
            display: flex;
            gap: 0.5rem;
            overflow-x: auto;
            padding-bottom: 0.5rem;
            margin-bottom: 1.2rem;
            scrollbar-width: thin;
        }
        .day-tab {
            background: var(--surface);
            border: 1px solid var(--border);
            color: var(--text-muted);
            padding: 0.6rem 1.1rem;
            border-radius: 10px;
            cursor: pointer;
            font-weight: 500;
            font-size: 0.9rem;
            white-space: nowrap;
            transition: all 0.2s;
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 0.2rem;
        }
        .day-tab:hover { background: var(--surface-hover); color: #fff; }
        .day-tab.active {
            background: #2563eb;
            color: #fff;
            border-color: #3b82f6;
            font-weight: 600;
        }
        .day-tab .count {
            font-size: 0.75rem;
            opacity: 0.85;
            background: rgba(0,0,0,0.25);
            padding: 0.1rem 0.4rem;
            border-radius: 10px;
        }

        /* Slots Grid */
        .slots-grid {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
            gap: 0.85rem;
        }
        .slot-card {
            background: var(--surface);
            border-radius: 10px;
            border: 1px solid var(--border);
            padding: 0.85rem 1rem;
            display: flex;
            justify-content: space-between;
            align-items: center;
            transition: transform 0.15s, border-color 0.15s;
            text-decoration: none;
            color: inherit;
        }
        .slot-card:hover {
            transform: translateY(-2px);
            border-color: #64748b;
            background: var(--surface-hover);
        }
        .slot-time {
            font-size: 1.2rem;
            font-weight: 700;
            color: #fff;
            display: flex;
            align-items: center;
            gap: 0.35rem;
        }
        .club-tag {
            display: inline-flex;
            align-items: center;
            gap: 0.35rem;
            font-size: 0.75rem;
            font-weight: 600;
            margin-top: 0.25rem;
        }
        .club-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            display: inline-block;
        }
        .court-title {
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-top: 0.15rem;
        }
        .book-badge {
            background: rgba(34, 197, 94, 0.15);
            color: #4ade80;
            border: 1px solid rgba(34, 197, 94, 0.3);
            padding: 0.35rem 0.65rem;
            border-radius: 6px;
            font-size: 0.75rem;
            font-weight: 600;
            white-space: nowrap;
        }

        /* Empty state & Loading */
        .state-box {
            text-align: center;
            padding: 3rem 1rem;
            background: var(--surface);
            border-radius: 12px;
            border: 1px dashed var(--border);
            color: var(--text-muted);
        }
        .spinner {
            border: 3px solid rgba(255,255,255,0.1);
            border-top: 3px solid #38bdf8;
            border-radius: 50%;
            width: 20px;
            height: 20px;
            animation: spin 0.8s linear infinite;
            display: inline-block;
            vertical-align: middle;
            margin-right: 0.5rem;
        }
        @keyframes spin { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }
    </style>
</head>
<body>
<div class="container">
    <header>
        <div>
            <h1>🎾 Campi Liberi Aggregati</h1>
            <div class="meta" id="update-time">Caricamento in corso...</div>
        </div>
        <button class="btn" id="refresh-btn" onclick="loadData(true)">🔄 Aggiorna Ora</button>
    </header>

    <!-- Week Navigation -->
    <div class="week-nav">
        <button class="nav-btn" id="prev-week-btn" onclick="changeWeek(-1)">
            ⬅️ Settimana precedente
        </button>
        <div class="week-title">
            <span id="week-label">Caricamento...</span>
            <span class="week-badge" id="week-badge"></span>
        </div>
        <button class="nav-btn" id="next-week-btn" onclick="changeWeek(1)">
            Settimana successiva ➡️
        </button>
    </div>

    <!-- Filters -->
    <div class="filters">
        <div class="filter-group">
            <span class="filter-label">Circolo:</span>
            <div id="club-filters" style="display:flex; gap:0.4rem; flex-wrap:wrap;"></div>
        </div>
        <div class="filter-group" style="margin-left:auto;">
            <span class="filter-label">Fascia:</span>
            <div class="filter-pill active" onclick="setTimeFilter('all', this)">Tutti</div>
            <div class="filter-pill" onclick="setTimeFilter('lunch', this)">12:00 - 14:30</div>
            <div class="filter-pill" onclick="setTimeFilter('evening', this)">Dalle 18:00</div>
        </div>
    </div>

    <!-- Day Selector Tabs -->
    <div class="day-tabs" id="day-tabs"></div>

    <!-- Free Slots Grid -->
    <div id="slots-container">
        <div class="state-box">
            <div class="spinner"></div> Recupero disponibilità dai circoli...
        </div>
    </div>
</div>

<script>
let state = {
    weekOffset: 0,
    data: null,
    selectedDayIndex: 0,
    selectedClub: 'all',
    timeFilter: 'all'
};

async function loadData(force = false) {
    const btn = document.getElementById('refresh-btn');
    const container = document.getElementById('slots-container');
    btn.disabled = true;
    container.innerHTML = '<div class="state-box"><div class="spinner"></div> Scansione settimana dai circoli in corso...</div>';

    try {
        const resp = await fetch(`/api/slots?week=${state.weekOffset}` + (force ? '&force=1' : ''));
        const json = await resp.json();
        state.data = json;
        
        // Update week navigation labels
        document.getElementById('week-label').innerText = json.week_label;
        const badge = document.getElementById('week-badge');
        if (state.weekOffset === 0) {
            badge.innerText = 'Settimana Corrente';
            badge.style.display = 'inline-block';
        } else if (state.weekOffset > 0) {
            badge.innerText = `+${state.weekOffset} sett.`;
            badge.style.display = 'inline-block';
        } else {
            badge.innerText = `${state.weekOffset} sett.`;
            badge.style.display = 'inline-block';
        }

        document.getElementById('update-time').innerText = `Aggiornato alle ${json.updated_at} • ${json.total_slots} slot liberi totali`;
        renderClubFilters();
        renderDays();
        renderSlots();
    } catch (err) {
        container.innerHTML = '<div class="state-box" style="color:#ef4444;">Errore nel caricamento. Riprova.</div>';
    } finally {
        btn.disabled = false;
    }
}

function changeWeek(delta) {
    state.weekOffset += delta;
    state.selectedDayIndex = 0; // reset to Monday
    loadData(false);
}

function renderClubFilters() {
    const cont = document.getElementById('club-filters');
    let html = `<div class="filter-pill ${state.selectedClub === 'all' ? 'active' : ''}" onclick="setClubFilter('all', this)">Tutti</div>`;
    for (const c of state.data.clubs) {
        html += `<div class="filter-pill ${state.selectedClub === c.id ? 'active' : ''}" onclick="setClubFilter('${c.id}', this)">
            <span class="club-dot" style="background:${c.color};"></span> ${c.name}
        </div>`;
    }
    cont.innerHTML = html;
}

function setClubFilter(clubId, el) {
    state.selectedClub = clubId;
    document.querySelectorAll('#club-filters .filter-pill').forEach(p => p.classList.remove('active'));
    el.classList.add('active');
    renderDays();
    renderSlots();
}

function setTimeFilter(filter, el) {
    state.timeFilter = filter;
    el.parentElement.querySelectorAll('.filter-pill').forEach(p => p.classList.remove('active'));
    el.classList.add('active');
    renderDays();
    renderSlots();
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

function renderDays() {
    const cont = document.getElementById('day-tabs');
    if (!state.data.days.length) { cont.innerHTML = ''; return; }

    let html = '';
    state.data.days.forEach((d, idx) => {
        const filteredCount = getFilteredSlots(d.slots).length;
        const isActive = idx === state.selectedDayIndex;
        html += `
        <div class="day-tab ${isActive ? 'active' : ''}" onclick="selectDay(${idx})">
            <span>${d.day}</span>
            <span class="count">${filteredCount} liberi</span>
        </div>`;
    });
    cont.innerHTML = html;
}

function selectDay(idx) {
    state.selectedDayIndex = idx;
    renderDays();
    renderSlots();
}

function renderSlots() {
    const cont = document.getElementById('slots-container');
    if (!state.data.days.length || !state.data.days[state.selectedDayIndex]) {
        cont.innerHTML = '<div class="state-box">Nessuna disponibilità trovata per questa settimana.</div>';
        return;
    }

    const currentDay = state.data.days[state.selectedDayIndex];
    const slots = getFilteredSlots(currentDay.slots);

    if (!slots.length) {
        cont.innerHTML = `<div class="state-box">Nessun campo libero trovato per <strong>${currentDay.day}</strong> con i filtri selezionati.</div>`;
        return;
    }

    let html = '<div class="slots-grid">';
    for (const s of slots) {
        html += `
        <a class="slot-card" href="${s.booking_url}" target="_blank" rel="noopener">
            <div>
                <div class="slot-time">⏰ ${s.time}</div>
                <div class="club-tag" style="color: ${s.club_color};">
                    <span class="club-dot" style="background: ${s.club_color};"></span>
                    ${s.club}
                </div>
                <div class="court-title">${s.court} • <small>${s.group}</small></div>
            </div>
            <div class="book-badge">Libero ↗</div>
        </a>`;
    }
    html += '</div>';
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
        logging.info(f"🎾 Tennis Aggregator UI avviato su http://localhost:{port}")
        httpd.serve_forever()

if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port)
