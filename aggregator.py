#!/usr/bin/env python3
"""
Tennis & Sport Courts Aggregator for Artico / xPrimo booking systems.
"""

import collections
import concurrent.futures
import json
import logging
import urllib.parse
from datetime import datetime
import requests
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

CLUBS = [
    {
        "name": "ATA Battisti",
        "base_url": "https://www.ataprenota.it/it/prenota/",
        "groups": ["Campi all'aperto", "Campi Indoor"]
    },
    {
        "name": "Tennis Trento (P.za Venezia)",
        "base_url": "https://www.prenotatennistrento.it/it/prenota/",
        "groups": ["Tennis p.za Venezia"]
    },
    {
        "name": "Argentario (Cognola)",
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola"]
    },
    {
        "name": "Argentario (Lavis)",
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["2. tennis Lavis"]
    },
    {
        "name": "Tennis Levico",
        "base_url": "https://primo.tennislevico.it/it/prenota/",
        "groups": ["TENNIS"]
    },
    {
        "name": "CT Pergine",
        "base_url": "https://ctpergine.prenotatennis.it/it/prenota/",
        "groups": ["Tennis"]
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

def surface_from_group(group_name):
    """Distingue i campi all'aperto da quelli indoor in base al raggruppamento ATA."""
    if not group_name:
        return None
    g = group_name.lower()
    if "indoor" in g or "copert" in g:
        return "indoor"
    if "aperto" in g or "scopert" in g or "outdoor" in g:
        return "outdoor"
    return None

def parse_slots_from_soup(soup, club, group_name, cname, cid, court_url):
    slots = []
    for col in soup.find_all("td", class_="cal_td"):
        dow = col.find("div", class_="cal_dow")
        day_text = dow.get_text(separator=" ", strip=True) if dow else ""
        
        for slot in col.find_all("div", class_="slot_ready"):
            ora_el = slot.find("div", class_="slot_ora")
            if not ora_el:
                continue
            time_str = ora_el.get_text(strip=True)
            epoch = slot.get("data-filter_epoch", "")
            
            slots.append({
                "club": club["name"],
                "group": group_name,
                "surface": surface_from_group(group_name),
                "court": cname,
                "court_id": cid,
                "day": day_text,
                "time": time_str,
                "epoch": epoch,
                "booking_url": court_url
            })
    return slots

def fetch_group_free_slots(club, group_name, index_url):
    """Recupera gli slot liberi per uno specifico raggruppamento di campi usando richieste concorrenti con session pooling."""
    group_url = club["base_url"] + "?_a=primopob.prenota_week&filter_raggruppo=" + urllib.parse.quote_plus(group_name)
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=2)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(HEADERS)
    session.get(index_url, timeout=10)
    resp = session.get(group_url, headers={"Referer": index_url}, timeout=10)
    soup = BeautifulSoup(resp.text, "html.parser")
    
    # Scopri tutti i campi disponibili nel gruppo e campo attivo
    courts = []
    active_cid = None
    for a in soup.find_all("a"):
        href = a.get("href", "")
        if "filter_pcampo_id" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            cid = qs.get("filter_pcampo_id", [None])[0]
            cname = a.get_text(strip=True)
            if cid:
                courts.append((cname, cid))
                if "selected" in a.get("class", []):
                    active_cid = cid
                
    logging.info(f"[{club['name']} | {group_name}] Trovati {len(courts)} campi: {[c[0] for c in courts]}")

    all_slots = []
    courts_to_fetch = []
    for cname, cid in courts:
        court_url = club["base_url"] + f"?_a=primopob.prenota_week&filter_pcampo_id={cid}"
        if cid == active_cid:
            all_slots.extend(parse_slots_from_soup(soup, club, group_name, cname, cid, court_url))
        else:
            courts_to_fetch.append((cname, cid, court_url))

    def fetch_single(item):
        cname, cid, court_url = item
        try:
            rc = session.get(court_url, headers={"Referer": index_url}, timeout=10)
            sc = BeautifulSoup(rc.text, "html.parser")
            return parse_slots_from_soup(sc, club, group_name, cname, cid, court_url)
        except Exception as e:
            logging.error(f"Errore su {club['name']} - {group_name} - {cname} ({cid}): {e}")
            return []

    if courts_to_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(courts_to_fetch), 6)) as executor:
            for court_slots in executor.map(fetch_single, courts_to_fetch):
                all_slots.extend(court_slots)
    
    return all_slots

def fetch_club_free_slots(club):
    """Inizializza la sessione ed estrae gli slot per tutti i gruppi configurati."""
    session = requests.Session()
    session.headers.update(HEADERS)
    
    index_url = club["base_url"] + "?_a=primopob.prenota_index"
    logging.info(f"Inizializzazione sessione per {club['name']}...")
    session.get(index_url)
    
    all_club_slots = []
    for group_name in club.get("groups", []):
        try:
            group_slots = fetch_group_free_slots(club, group_name, index_url)
            all_club_slots.extend(group_slots)
        except Exception as e:
            logging.error(f"Errore su {club['name']} - {group_name}: {e}")
            
    return all_club_slots

def main():
    all_slots = []
    for club in CLUBS:
        try:
            slots = fetch_club_free_slots(club)
            logging.info(f"[{club['name']}] Totale slot liberi: {len(slots)}.")
            all_slots.extend(slots)
        except Exception as e:
            logging.error(f"Errore su {club['name']}: {e}")
            
    print(f"\n{'='*70}")
    print(f"TOTALE SLOT LIBERI AGGREGATI TRA TUTTI I CIRCOLI: {len(all_slots)}")
    print(f"{'='*70}\n")
    
    # Raggruppa per giorno
    by_day = collections.defaultdict(list)
    for slot in all_slots:
        by_day[slot["day"]].append(slot)
        
    for day, slots in by_day.items():
        print(f"\n📅 {day} ({len(slots)} disponibilità totali):")
        # Mostra i primi 6 slot a titolo di esempio
        for s in slots[:6]:
            print(f"   🎾 [{s['club']}] {s['court']} ({s['group']}) ore {s['time']} -> {s['booking_url']}")
        if len(slots) > 6:
            print(f"   ... e altri {len(slots) - 6} slot liberi.")

if __name__ == "__main__":
    main()
