#!/usr/bin/env python3
"""
Tennis & Sport Courts Aggregator for Artico / xPrimo booking systems.
"""

import collections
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
        "name": "GS Argentario",
        "base_url": "https://primo.gsargentario.it/it/prenota/",
        "groups": ["1. tennis Cognola", "2. tennis Lavis"]
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

def fetch_group_free_slots(session, club, group_name, index_url):
    """Recupera gli slot liberi per uno specifico raggruppamento di campi."""
    group_url = club["base_url"] + "?_a=primopob.prenota_week&filter_raggruppo=" + urllib.parse.quote_plus(group_name)
    resp = session.get(group_url, headers={"Referer": index_url})
    soup = BeautifulSoup(resp.text, "html.parser")
    
    # Scopri tutti i campi disponibili nel gruppo
    court_map = {}  # court_id -> (clean_name, court_full)
    for a in soup.find_all("a"):
        href = a.get("href", "")
        if "filter_pcampo_id" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            cid = qs.get("filter_pcampo_id", [None])[0]
            cname = a.get_text(strip=True)
            if cid and cid not in court_map:
                court_map[cid] = cname
                
    logging.info(f"[{club['name']} | {group_name}] Trovati {len(court_map)} campi: {list(court_map.values())}")

    # Parse ALL slots directly from the group page (no per-court requests!)
    # The group page already contains all courts' availability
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
            
            # Determine court_id from slot or fallback
            court_id = slot.get("data-pcampo_id") or slot.get("data-campo_id")
            if not court_id and court_map:
                court_id = list(court_map.keys())[0]
            
            court_full = court_map.get(court_id, "")
            
            slots.append({
                "club": club["name"],
                "group": group_name,
                "court": court_full,
                "court_id": court_id or "",
                "day": day_text,
                "time": time_str,
                "epoch": epoch,
                "booking_url": club["base_url"] + f"?_a=primopob.prenota_week&filter_pcampo_id={court_id}" if court_id else group_url
            })
    return slots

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
            group_slots = fetch_group_free_slots(session, club, group_name, index_url)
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
