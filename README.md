# Tennis & Sport Courts Aggregator (xPrimo / Artico)

Questo repository raccoglie l'analisi tecnica, l'architettura e il codice per aggregare in un'unica interfaccia la disponibilità dei campi da tennis, padel e altri sport dai circoli che utilizzano la piattaforma di prenotazione **Artico / xPrimo** (come ATA Battisti Trento, Tennis Club Trento Piazza Venezia e molti altri).

---

## 1. Analisi Tecnica della Piattaforma (xPrimo / Artico)

Tutti i siti in esame (es. `https://www.ataprenota.it/it/prenota/`, `https://www.prenotatennistrento.it/it/prenota/`) utilizzano il medesimo software per la gestione delle prenotazioni sportive: **Artico 8.6.x / xPrimo 9.8.x** (sviluppato da Webtonic).

### Endpoint Chiave

| URL / Parametro | Funzione | Autenticazione | Note Tecniche |
| :--- | :--- | :--- | :--- |
| `?_a=primopob.prenota_index` | Pagina iniziale prenotazioni | **Nessuna** | Inizializza il cookie di sessione PHP (`PHPSESSID`). Mostra le categorie/raggruppamenti del circolo (es. *Campi all'aperto*, *Campi indoor*, *Padel*). |
| `?_a=primopob.prenota_week` | **Disponibilità settimanale (Pubblica)** | **Nessuna** | Mostra la griglia degli slot liberi e occupati per la settimana corrente o successiva. <br/>**Vincolo fondamentale:** Il server richiede un cookie di sessione valido e l'header HTTP `Referer: ...?_a=primopob.prenota_index`. Se chiamato senza Referer, risponde con `OK` vuoto. |
| `?_a=primopob.info_calendar3` | Calendario completo soci | **Richiede PIN + Password** | Mostra il calendario generale con nomi dei prenotanti e dettagli. Se non loggati, reindirizza al form di login con PIN a 6 cifre e password. |

---

## 2. Struttura dei Dati HTML

Nell'endpoint `_a=primopob.prenota_week`:

1. **Selezione del Campo**:
   I link di navigazione tra i campi contengono il parametro `filter_pcampo_id`:
   ```html
   <a href="https://www.ataprenota.it/it/prenota/?_a=primopob.prenota_week&filter_pcampo_id=2355&filter_epoch=1792401699">Campo 01</a>
   <a href="https://www.ataprenota.it/it/prenota/?_a=primopob.prenota_week&filter_pcampo_id=2357&filter_epoch=1792401699">Campo 02</a>
   ```

2. **Colonne dei Giorni**:
   Ogni giorno è racchiuso in `<td class="cal_td">`:
   ```html
   <div class="cal_dow"><small>Martedì</small> 20<div style="font-size: 60%;">Ottobre</div></div>
   ```

3. **Slot Orari**:
   Ogni slot orario è rappresentato da un `div` con classi CSS specifiche:
   - **Slot Libero**: `class="slot_item slot_ready"`
   - **Slot Occupato**: `class="slot_item slot_busy"`

   Attributi utili:
   - `data-filter_epoch="1792706400"`: Timestamp Unix (secondi) della mezzanotte del giorno in formato UTC.
   - `data-cws_beg="1080"`: Orario di inizio espresso in minuti da mezzanotte (es. `1080 / 60 = 18:00`).
   - `<div class="slot_ora">18:00</div>`: Testo visibile dell'orario di inizio.

---

## 3. Architettura dell'Aggregatore

```text
  [ Utente / Web Browser / Kiosk ]
                │
                ▼ (Richiesta disponibilità)
  [ Backend Aggregator (API FastAPI / Go) ]
        │                       │
        ▼                       ▼
 [ Circolo 1: ATA ]    [ Circolo 2: Tennis Trento ]  ... [ Altri Circoli xPrimo ]
 (con Sessione+Referer) (con Sessione+Referer)
        │                       │
        └───────────┬───────────┘
                    ▼
     [ Parsing nodi .slot_ready ]
                    ▼
     [ JSON Normalizzato & Cache ]
```

### Flusso di Scraping
1. **Init Sessione**: Effettuare una `GET` su `?_a=primopob.prenota_index` per memorizzare `PHPSESSID`.
2. **Discovery Campi**: Effettuare una `GET` su `?_a=primopob.prenota_week&filter_raggruppo=<RAGGRUPPO>` con header `Referer` impostato all'index. Estrarre tutti i link con `filter_pcampo_id`.
3. **Estrazione Slot**: Per ciascun `filter_pcampo_id`, scaricare il calendario ed estrarre i nodi `.slot_ready`.
4. **Caching**: Mantenere i risultati in cache per 2-5 minuti per garantire risposte istantanee alla UI e non sovraccaricare i server dei circoli.

---

## 4. Circoli Configurai di Esempio

| Circolo | Base URL | Gruppo Esempio | ID Campi Noti |
| :--- | :--- | :--- | :--- |
| **ATA Battisti Trento** | `https://www.ataprenota.it/it/prenota/` | `Campi all'aperto` | 2355 (C01), 2357 (C02), 2359 (C03), 2365 (C09), 2366 (C10) |
| **ATA Battisti Trento** | `https://www.ataprenota.it/it/prenota/` | `Campi Indoor` | Campi coperti |
| **Tennis Club Trento** | `https://www.prenotatennistrento.it/it/prenota/` | `Tennis p.za Venezia` | 2014 (C1), 2016 (C2), 2017 (C3), 2018 (C4) |

---

## 5. Come Avviare il Prototipo

Nel repository è presente lo script [`aggregator.py`](./aggregator.py) che raccoglie in tempo reale tutti gli slot liberi e li raggruppa per giorno e orario.

### Requisiti
```bash
pip install requests beautifulsoup4
```

### Esecuzione
```bash
python3 aggregator.py
```
