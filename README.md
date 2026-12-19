# xPrimo Aggregator (xPrimo / Artico)

Questo repository raccoglie l'analisi tecnica, l'architettura e il codice per aggregare in un'unica interfaccia la disponibilità dei campi da tennis, padel, squash e altri sport dai circoli che utilizzano la piattaforma di prenotazione **Artico / xPrimo** (come ATA Battisti Trento, Tennis Club Trento Piazza Venezia, GS Argentario Cognola/Lavis e molti altri).

---

## 1. Analisi Tecnica della Piattaforma (xPrimo / Artico)

Tutti i siti in esame (es. `https://www.ataprenota.it/it/prenota/`, `https://www.prenotatennistrento.it/it/prenota/`, `https://primo.gsargentario.it/it/prenota/`) utilizzano il medesimo software per la gestione delle prenotazioni sportive: **Artico 8.6.x / xPrimo 9.8.x** (sviluppato da Webtonic).

### Endpoint Chiave

| URL / Parametro | Funzione | Autenticazione | Note Tecniche |
| :--- | :--- | :--- | :--- |
| `?_a=primopob.prenota_index` | Pagina iniziale prenotazioni | **Nessuna** | Inizializza il cookie di sessione PHP (`PHPSESSID`). Mostra le categorie/raggruppamenti del circolo (es. *Campi all'aperto*, *Campi indoor*, *Padel*, *Squash*). |
| `?_a=primopob.prenota_week` | **Disponibilità settimanale (Pubblica)** | **Nessuna** | Mostra la griglia degli slot liberi e occupati per la settimana corrente o successiva. <br/>**Vincolo fondamentale:** Il server richiede un cookie di sessione valido e l'header HTTP `Referer: ...?_a=primopob.prenota_index`. Se chiamato senza Referer, risponde con `OK` vuoto. |
| `?_a=primopob.info_calendar3` | Calendario completo soci | **Richiede PIN + Password** | Mostra il calendario generale con nomi dei prenotanti e dettagli. Se non loggati, reindirizza al form di login con PIN a 6 cifre e password. |

---

## 2. Struttura dei Dati HTML

Nell'endpoint `_a=primopob.prenota_week`:

1. **Selezione del Campo**:
   I link di navigazione tra i campi contengono il parametro `filter_pcampo_id`:
   ```html
   <a href="https://www.ataprenota.it/it/prenota/?_a=primopob.prenota_week&filter_pcampo_id=2355&filter_epoch=1792401699">Campo 01</a>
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

## 3. Circoli Supportati e Configurazione

| Circolo | Base URL | Gruppi di Campi | Campi Noti |
| :--- | :--- | :--- | :--- |
| **ATA Battisti Trento** | `https://www.ataprenota.it/it/prenota/` | `Campi all'aperto`, `Campi Indoor`, `Pickleball all'aperto`, `Padel indoor` | 2355 (C01), 2357 (C02), 2359 (C03), 2365 (C09), 2366 (C10)... |
| **Tennis Club Trento** | `https://www.prenotatennistrento.it/it/prenota/` | `Tennis p.za Venezia` | 2014 (C1), 2016 (C2), 2017 (C3), 2018 (C4) |
| **Argentario - Cognola** | `https://primo.gsargentario.it/it/prenota/` | `1. tennis Cognola` | 1 (C1), 2 (C2), 3 (C3 Scoperto), 20 (C4) |
| **Argentario - Lavis** | `https://primo.gsargentario.it/it/prenota/` | `2. tennis Lavis` | 474278 (C5 Coperto), 474279 (C6 Coperto) |
| **Tennis Levico** | `https://primo.tennislevico.it/it/prenota/` | `TENNIS` |  |
| **CT Pergine** | `https://ctpergine.prenotatennis.it/it/prenota/` | `Tennis` | 1 (Tennis 1), 2 (Tennis 2), 3 (Tennis 3), 4 (Tennis 4) |

Per ATA vengono scaricati entrambi i raggruppamenti (`Campi all'aperto` e `Campi Indoor`).
Poiché i nomi dei campi sono soltanto "Campo 01", "Campo 08", ecc., ogni slot riceve
un campo `surface` (`outdoor` / `indoor`) dedotto dal raggruppamento. La UI mostra
il badge azzurro "Coperto" solo per i campi indoor; i campi all'aperto non hanno badge.

---

## 4. Architettura dell'Aggregatore

```text
  [ Utente / Web Browser / Kiosk ]
                │
                ▼ (Richiesta disponibilità)
  [ Backend Aggregator (API FastAPI / Go) ]
        │                       │                       │
        ▼                       ▼                       ▼
 [ Circolo 1: ATA ]    [ Circolo 2: Tennis Trento ]   [ Circolo 3: GS Argentario ]
 (con Sessione+Referer) (con Sessione+Referer)        (con Sessione+Referer)
        │                       │                       │
        └───────────────────────┼───────────────────────┘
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
# xprimo-aggregator
# xprimo-aggregator

## Proxy di uscita per ATA (NAS)

`ataprenota.it` blocca l'IP pubblico del server. Le richieste ATA passano quindi da un
tinyproxy sul NAS di casa, raggiungibile via Tailscale. Gli altri circoli restano in diretta.

Sul NAS (Docker + Tailscale):

```bash
git clone <repo> && cd xprimo-aggregator/nas-proxy
./deploy.sh up      # rileva l'IP Tailscale, avvia il proxy e lo testa
```

Il proxy accetta solo client della tailnet e inoltra solo verso gli host in `nas-proxy/filter`.

Sul server (anch'esso in Tailscale), nel `.env` di xprimo-aggregator:

```bash
ATA_PROXY=http://<ip-tailscale-nas>:8888
```

Senza `ATA_PROXY` lo scraping è diretto come prima. Lo stesso vale per ogni circolo: `<ID>_PROXY`.

The same proxy also serves InCampo (score-keeper): the FITP API answers the server's IP with
empty data (`[]`), so the FITP hosts are in `nas-proxy/filter`. In score-keeper's `.env`:

```bash
FITP_PROXY=http://<ip-tailscale-nas>:8888
```

After changing `filter`, on the NAS: `./deploy.sh restart`.
