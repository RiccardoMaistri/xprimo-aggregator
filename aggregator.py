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
        "group": "Campi all'aperto"
    },
    {
        "name": "Tennis Trento (P.za Venezia)",
        "base_url": "https://www.prenotatennistrento.it/it/prenota/",
        "group": "Tennis p.za Venezia"
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

def fetch_club_free_slots(club):
    """
    Recupera gli slot liberi per il circolo e gruppo specificato.
    """
    session = requests.Session()
    session.headers.update(HEADERS)
    
    # 1. Inizializza sessione PHP
    index_url = club["base_url"] + "?_a=primopob.prenota_index"
    logging.info(f"Inizializzazione sessione per {club['name']}...")
    session.get(index_url)
    
    # 2. Ottieni la pagina del gruppo con l'header Referer richiesto da xPrimo
    group_url = club["base_url"] + "?_a=primopob.prenota_week&filter_raggruppo=" + urllib.parse.quote_plus(club["group"])
    resp = session.get(group_url, headers={"Referer": index_url})
    soup = BeautifulSoup(resp.text, "html.parser")
    
    # Scopri tutti i campi disponibili nel gruppo
    courts = []
    for a in soup.find_all("a"):
        href = a.get("href", "")
        if "filter_pcampo_id" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            cid = qs.get("filter_pcampo_id", [None])[0]
            courts.append((a.get_text(strip=True), cid))
            
    logging.info(f"[{club['name']}] Trovati {len(courts)} campi: {[c[0] for c in courts]}")
    
    free_slots = []
    # 3. Per ciascun campo, estrai gli slot liberi
    for cname, cid in courts:
        court_url = club["base_url"] + f"?_a=primopob.prenota_week&filter_pcampo_id={cid}"
        rc = session.get(court_url, headers={"Referer": index_url})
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
                
                free_slots.append({
                    "club": club["name"],
                    "court": cname,
                    "court_id": cid,
                    "day": day_text,
                    "time": time_str,
                    "epoch": epoch,
                    "booking_url": court_url
                })
                
    return free_slots

def main():
    all_slots = []
    for club in CLUBS:
        try:
            slots = fetch_club_free_slots(club)
            logging.info(f"[{club['name']}] Recuperati {len(slots)} slot liberi.")
            all_slots.extend(slots)
        except Exception as e:
            logging.error(f"Errore su {club['name']}: {e}")
            
    print(f"\n{'='*60}")
    print(f"TOTALE SLOT LIBERI AGGREGATI: {len(all_slots)}")
    print(f"{'='*60}\n")
    
    # Raggruppa per giorno
    by_day = collections.defaultdict(list)
    for slot in all_slots:
        by_day[slot["day"]].append(slot)
        
    for day, slots in by_day.items():
        print(f"\n📅 {day} ({len(slots)} disponibilità):")
        # Mostra i primi 5 slot per brevità
        for s in slots[:5]:
            print(f"   🎾 [{s['club']}] {s['court']} ore {s['time']} -> {s['booking_url']}")
        if len(slots) > 5:
            print(f"   ... e altri {len(slots) - 5} slot.")

if __name__ == "__main__":
    main()
