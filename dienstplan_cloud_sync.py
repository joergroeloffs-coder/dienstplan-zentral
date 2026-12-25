#!/usr/bin/env python3
"""
Dienstplan-Sync fuer GitHub Actions - Mehrpersonen-Variante.

Liest das Apache-Verzeichnislisting der Besatzungslisten auf faehre2.de EIN
EINZIGES MAL pro Lauf, sucht darin fuer jede in personen.json konfigurierte
Person nach deren Namen und schreibt fuer jede Person eigene ICS-Dateien
nach docs/<SLUG-der-Person>/:

  dienst.ics        -> Wochen mit Schiffszuordnung ("Dienst auf ..."). Bei
                       Dienstwochen mit Fahrplan-Daten ein Termin je Tag
                       statt einem Termin fuer die Woche (siehe
                       gruppiere_abfahrten_pro_tag, build_tages_vevents).
  frei.ics          -> Freie Tage / Urlaub / Abwesend
  voraussichtlich.ics -> unbestaetigte Vermutungen fuer die Folgewoche
                         (siehe build_prognosen)

Diese Dateien werden von GitHub Pages veroeffentlicht - eine Person je
Unterordner, jede Person sieht ueber ihre eigene URL nur ihre eigenen
Termine.

Unterschied zur Einzelperson-Variante (siehe dienstplan-Repo): PDFs
(Besatzungsliste wie Fahrplan) werden pro Kalenderwoche nur EIN EINZIGES
MAL heruntergeladen und fuer alle Personen wiederverwendet (siehe
pdf_bytes_cache/crew_text_cache in main()) - nicht mehr einmal pro Person
wie bei getrennten Repos.

state.json ist jetzt zweistufig: {person_key: {wochen_key: entry}}.

Zugangsdaten kommen aus den Umgebungsvariablen WDR_USER / WDR_PASS
(als GitHub Actions Secret hinterlegt), nicht aus einer lokalen Datei.

Neue Person hinzufuegen: Eintrag in personen.json ergaenzen (key,
name_fragment, ein neuer zufaelliger slug) - kein Reset von state.json
noetig, die Person startet automatisch mit einem leeren Unterzweig.
"""

import colorsys
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from html import unescape
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote

import pdfplumber
import requests

HERE = Path(__file__).resolve().parent

DOCS_DIR = HERE / "docs"
STATE_PATH = HERE / "state.json"
PERSONS_PATH = HERE / "personen.json"

BASE_URL = "https://faehre2.de/fileadmin/wdr/Schiffe/Besatzungslisten"
INDEX_URL = BASE_URL + "/"

FAHRPLAN_BASE_URL = "https://faehre2.de/fileadmin/wdr/Dienstplan-FAL"
FAHRPLAN_INDEX_URL = FAHRPLAN_BASE_URL + "/"

WEEKS_BACK = int(os.environ.get("WDR_WEEKS_BACK", "2"))
WEEKS_AHEAD = int(os.environ.get("WDR_WEEKS_AHEAD", "8"))
# Wie lange alte Wochen im Kalender stehen bleiben, bevor sie entfallen.
PRUNE_WEEKS = int(os.environ.get("WDR_PRUNE_WEEKS", "12"))

KNOWN_RANKS = {
    "NK", "NEO", "TLM", "TWB", "TWO", "GSM", "NWB", "NWB*", "AZ", "NW",
}

# Konstanter Ersatzstempel, falls das Verzeichnislisting kein Datum liefert.
# Bewusst konstant, damit die ICS nicht bei jedem Lauf neu geschrieben wird.
FALLBACK_STAMP = "20000101T000000Z"

# Eine Zeile des Apache-Listings: href zuerst, danach das Aenderungsdatum.
# Bewusst auf das href-Attribut gematcht (prozentkodiertes ASCII) statt auf
# den Linktext - so ist das Ergebnis unabhaengig von der Zeichenkodierung
# der HTML-Seite und von Apaches Namenskuerzung im Anzeigetext.
ROW_RE = re.compile(
    r'<a href="([^"?/][^"]*\.pdf)"[^>]*>[^<]*</a>'
    r'(?:\s*</td>\s*<td[^>]*>)?\s*'
    r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})?',
    re.IGNORECASE,
)

# "38KW2026.pdf" oder "38KW2026 1. Aenderung.pdf".
# Das Muster "\S*nderung" trifft absichtlich Aenderung, Änderung und eine
# eventuell falsch dekodierte Variante gleichermassen.
FILE_RE = re.compile(
    r"^(\d{1,2})KW(\d{4})(?:[ _]+(\d+)\.\s*\S*nderung)?\.pdf$",
    re.IGNORECASE,
)


# Schiffe der WDR-Flotte. Positivliste: nur diese loesen eine Vorhersage aus.
SCHIFFE = [
    "NORDERAUE",
    "SCHLESWIG - HOLSTEIN",
    "UTHLANDE",
    "NORDFRIESLAND",
    "HILLIGENLEI",
]

# "32._KW_FAL.pdf" oder "38._KW_FAL_FW.pdf" (FW = vermutlich Winterfahrplan-
# Variante). Anders als die Besatzungslisten tragen die Fahrplan-Dateien
# keine Jahreszahl im Namen - die Zuordnung zum Jahr erfolgt daher ueber das
# Aenderungsdatum aus dem Verzeichnislisting, siehe find_fahrplan_eintrag().
FAHRPLAN_FILE_RE = re.compile(
    r"^(\d{1,2})\D*KW\D*FAL\D*\.pdf$", re.IGNORECASE
)

# Schiffskuerzel in den Fahrplan-PDFs - unabhaengig von SCHIFFE_NORM, weil
# die Buchstaben nicht mit den Anfangsbuchstaben der Schiffsnamen
# uebereinstimmen (vom Nutzer bestaetigt). HILLIGENLEI kommt in den
# Fahrplaenen nicht vor.
FAHRPLAN_SCHIFF_KUERZEL = {
    "N": "NORDFRIESLAND",
    "NA": "NORDERAUE",
    "S": "SCHLESWIG - HOLSTEIN",
    "U": "UTHLANDE",
}

FAHRPLAN_ROUTEN = ["Wittdün-Wyk", "Wyk-Dagebüll", "Dagebüll-Wyk", "Wyk-Wittdün"]
FAHRPLAN_ZEIT_RE = re.compile(r"^\d{1,2}:\d{2}$")
FAHRPLAN_WOCHENTAG_DATUM_RE = re.compile(r"^([A-Za-zÄÖÜäöüß]+)(\d{2}\.\d{2}\.\d{4})$")


def parse_tiden_zeile(texte):
    """"["HW","3:04","NW","9:31","HW","15:15","NW","22:09"] ->
    "HW 3:04 / NW 9:31 / HW 15:15 / NW 22:09". Einzelne Werte koennen in
    der PDF fehlen (z.B. "NW" ohne folgende Uhrzeit) - werden dann
    ausgelassen."""
    teile = []
    i = 0
    while i < len(texte):
        label = texte[i]
        if label in ("HW", "NW"):
            if i + 1 < len(texte) and FAHRPLAN_ZEIT_RE.match(texte[i + 1]):
                teile.append(f"{label} {texte[i + 1]}")
                i += 2
                continue
        i += 1
    return " / ".join(teile)


def norm(text):
    return "".join(c for c in (text or "").upper() if c.isalnum())


SCHIFFE_NORM = {norm(s): s for s in SCHIFFE}


def ist_schiff(kategorie):
    return norm(kategorie) in SCHIFFE_NORM


# Manche Kolleginnen und Kollegen werden in Urlaub/Freie-Tage-Bloecken mit
# der Farbe des Schiffs hinterlegt, auf dem sie voraussichtlich als
# naechstes fahren (auch als Hinweis "faehrt auf demselben Schiff weiter",
# wenn die Faerbung in der eigenen Schiffsspalte auftaucht). Der Farbton
# der Fahrplaner ist nicht pixelgenau reproduzierbar, daher Vergleich ueber
# den Hue-Winkel mit Toleranz statt exaktem RGB-Abgleich.
HUE_TOLERANCE_DEGREES = 20


def fill_rects(page):
    """Farbig gefuellte Flaechen einer Seite, ohne die duennen Rahmenlinien
    der Tabelle (die pdfplumber ebenfalls als 'rects' mit Fuellfarbe meldet)."""
    return [
        r
        for r in page.rects
        if (r["x1"] - r["x0"]) > 3
        and (r["bottom"] - r["top"]) > 3
        and r.get("non_stroking_color")
    ]


def color_at(rects, x, y):
    """Fuellfarbe am Punkt (x, y); bei Ueberlappung die kleinste (spezifischste)
    Flaeche."""
    best, best_area = None, None
    for r in rects:
        if r["x0"] <= x <= r["x1"] and r["top"] <= y <= r["bottom"]:
            area = (r["x1"] - r["x0"]) * (r["bottom"] - r["top"])
            if best_area is None or area < best_area:
                best, best_area = r, area
    return best["non_stroking_color"] if best else None


def cell_hue(color):
    """Hue-Winkel (0-360) einer Fuellfarbe, oder None bei fehlender Farbe
    oder zu geringer Saettigung (Grau/Weiss - kein auswertbarer Farbton)."""
    if not color or len(color) < 3:
        return None
    h, s, _v = colorsys.rgb_to_hsv(color[0], color[1], color[2])
    return h * 360 if s >= 0.15 else None


def hues_close(a, b, tolerance=HUE_TOLERANCE_DEGREES):
    if a is None or b is None:
        return False
    diff = abs(a - b) % 360
    return min(diff, 360 - diff) <= tolerance


def hue_distance(a, b):
    diff = abs(a - b) % 360
    return min(diff, 360 - diff)


def aenderungshinweis_hue(words, rects):
    """Farbton des Hinweiskastens oben rechts ("n. Änderung: TT.MM."), falls
    auf der Seite vorhanden - gleicher Ockerton wie bei manchen Namen in
    Freie-Tage/Urlaub-Bloecken (siehe farbe_fuer_namen)."""
    for word in words:
        if "nderung" in word["text"]:
            cx = (word["x0"] + word["x1"]) / 2
            cy = (word["top"] + word["bottom"]) / 2
            hue = cell_hue(color_at(rects, cx, cy))
            if hue is not None:
                return hue
    return None


def load_persons():
    if not PERSONS_PATH.exists():
        return []
    return json.loads(PERSONS_PATH.read_text(encoding="utf-8"))


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_PATH.write_text(
        json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )


def iso_weeks_to_check(weeks_back, weeks_ahead):
    today = date.today()
    monday_this_week = today - timedelta(days=today.weekday())
    result = []
    for offset in range(-weeks_back, weeks_ahead + 1):
        monday = monday_this_week + timedelta(weeks=offset)
        iso_year, iso_week, _ = monday.isocalendar()
        result.append((iso_year, iso_week))
    return result


def safe_decode_href(href):
    text = unescape(href)
    try:
        return unquote(text, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        return unquote(text, encoding="latin-1", errors="replace")


def fetch_index(session):
    """
    Liest das Verzeichnislisting einmalig.

    Rueckgabe: {(jahr, kw): (revision, href, dateiname, mtime)}
    mit jeweils der hoechsten gefundenen Revision.
    """
    resp = session.get(INDEX_URL, timeout=30)
    if resp.status_code == 401:
        sys.exit("HTTP 401: WDR_USER / WDR_PASS falsch oder abgelaufen.")
    if resp.status_code == 403:
        sys.exit("HTTP 403: Zugriff auf das Verzeichnis verweigert.")
    resp.raise_for_status()

    best = {}
    rows = ROW_RE.findall(resp.text)
    if not rows:
        sys.exit(
            "Verzeichnislisting enthaelt keine PDF-Zeilen - "
            "HTML-Struktur oder Adresse pruefen."
        )

    for href, mtime in rows:
        name = safe_decode_href(href)
        m = FILE_RE.match(name)
        if not m:
            print(f"  Hinweis: unbekanntes Dateimuster '{name}'")
            continue
        week = int(m.group(1))
        year = int(m.group(2))
        revision = int(m.group(3) or 0)
        key = (year, week)
        if key not in best or revision > best[key][0]:
            best[key] = (revision, href, name, mtime or "")

    if not best:
        sys.exit("Keine auswertbaren Dateinamen im Verzeichnislisting gefunden.")
    return best


def fetch_fahrplan_index(session):
    """
    Liest das Verzeichnislisting der Fahrplan-PDFs.

    Rueckgabe: Liste von (kw, mtime, href, dateiname).
    """
    resp = session.get(FAHRPLAN_INDEX_URL, timeout=30)
    if resp.status_code == 401:
        sys.exit("HTTP 401: WDR_USER / WDR_PASS falsch oder abgelaufen (Fahrplan).")
    if resp.status_code == 403:
        sys.exit("HTTP 403: Zugriff auf das Fahrplan-Verzeichnis verweigert.")
    resp.raise_for_status()

    entries = []
    for href, mtime in ROW_RE.findall(resp.text):
        name = safe_decode_href(href)
        m = re.search(r"^(\d{1,2})\D*KW", name, re.IGNORECASE) if name.lower().endswith(".pdf") else None
        if not m:
            continue
        entries.append((int(m.group(1)), mtime or "", href, name))
    return entries


def find_fahrplan_eintrag(entries, jahr, kw):
    """Der Eintrag mit passender KW, dessen Aenderungsdatum am naechsten am
    Montag der gesuchten Kalenderwoche liegt."""
    kandidaten = [e for e in entries if e[0] == kw and FAHRPLAN_FILE_RE.match(e[3])]
    if not kandidaten:
        return None
    ziel = date.fromisocalendar(jahr, kw, 1)

    def distanz(eintrag):
        try:
            mtime_datum = datetime.strptime(eintrag[1], "%Y-%m-%d %H:%M").date()
        except (ValueError, TypeError):
            return timedelta(days=9999)
        return abs(mtime_datum - ziel)

    return min(kandidaten, key=distanz)


def fahrplan_tage(pdf):
    """Geltungstage aus Kopfzeilen, auch bei komplett entfallenen Abfahrten."""
    tage = set()
    for page in pdf.pages:
        for row in fahrplan_rows_from_words(page.extract_words()):
            text = "".join(w["text"] for w in row)
            if not re.search(r"KW\d{1,2}(?!\d)", text, re.IGNORECASE):
                continue
            m = re.search(r"\d{1,2}\.\d{1,2}\.\d{4}", text)
            if m:
                tage.add(datetime.strptime(m.group(), "%d.%m.%Y").strftime("%d.%m.%Y"))
    return tage


def lade_fahrplan_woche(session, entries, jahr, kw, cache):
    """Neuere PDFs ersetzen nur die darin ausdruecklich genannten Tage.

    Bei gleichem Uploadzeitpunkt wird ein engerer Tagesplan zuletzt angewandt.
    Alte Jahrgaenge werden anhand des Uploadjahrs ausgeschlossen; die
    Kopfzeilendaten werden ausserdem gegen die Dienstwoche geprueft.
    """
    montag = date.fromisocalendar(jahr, kw, 1)
    kandidaten = []
    for e in entries:
        if e[0] != kw:
            continue
        if e[1]:
            uploaded = datetime.strptime(e[1], "%Y-%m-%d %H:%M").date()
            if abs((uploaded - montag).days) > 180:
                continue
        kandidaten.append(e)
    dokumente = []
    for e in kandidaten:
        _, mtime, href, name = e
        if href not in cache:
            resp = session.get(f"{FAHRPLAN_BASE_URL}/{href}", timeout=30)
            resp.raise_for_status()
            if not resp.content.startswith(b"%PDF"):
                raise ValueError(f"Fahrplan {name}: keine PDF-Datei")
            with pdfplumber.open(BytesIO(resp.content)) as pdf:
                tage = fahrplan_tage(pdf)
                rows = parse_fahrplan_pdf(pdf)
            if not tage:
                raise ValueError(f"Fahrplan {name}: keine lesbaren Tageskopfzeilen")
            cache[href] = (tage, rows)
        tage, rows = cache[href]
        tage = {t for t in tage if montag - timedelta(days=3) <= datetime.strptime(t, "%d.%m.%Y").date() <= montag + timedelta(days=7)}
        if tage:
            revision = re.search(r"(\d+)\.\s*(?:Dienstplan)?(?:Ä|Ae|A)nderung", name, re.IGNORECASE)
            dokumente.append((mtime, int(revision.group(1)) if revision else 0, -len(tage), name, e, tage, rows))
    pro_tag = {}
    quellen = []
    for _, _, _, _, e, tage, rows in sorted(dokumente):
        for tag in tage:
            pro_tag[tag] = [r for r in rows if r["datum"] == tag]
        quellen.append(e)
    return [r for rows in pro_tag.values() for r in rows], quellen


def fahrplan_rows_from_words(words, toleranz=2.5):
    """Gruppiert Woerter einer Fahrplan-Seite zu Zeilen anhand der y-Position."""
    zeilen = []
    for wort in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if zeilen and abs(zeilen[-1][0]["top"] - wort["top"]) <= toleranz:
            zeilen[-1].append(wort)
        else:
            zeilen.append([wort])
    for zeile in zeilen:
        zeile.sort(key=lambda w: w["x0"])
    return zeilen


def fahrplan_spalte_fuer(x0, spalten_x):
    """Route, deren Spaltenanfang am naechsten an x0 liegt."""
    return min(range(len(spalten_x)), key=lambda i: abs(x0 - spalten_x[i]))


def parse_fahrplan_pdf(pdf):
    """
    Liest alle Abfahrten aus einem Fahrplan-PDF.

    Rueckgabe: Liste von Dicts mit kw, datum (DD.MM.YYYY), zeit (HH:MM),
    schiff, route, direkt (bool), vorlaeufig (bool, aus Klammer-Notation),
    tide (Hoch-/Niedrigwasser des Tages als Text, oder None).
    """
    ergebnisse = []
    for seite_nr, page in enumerate(pdf.pages):
        zeilen = fahrplan_rows_from_words(page.extract_words())
        kw = None
        datum = None
        spalten_x = None
        tide = None
        for zeile in zeilen:
            texte = [w["text"] for w in zeile]
            kopf = "".join(texte)
            wochen_match = re.search(r"KW(\d{1,2})(?!\d)", kopf, re.IGNORECASE)
            datums_match = re.search(r"(\d{1,2}\.\d{1,2}\.\d{4})", kopf)
            if wochen_match and datums_match:
                kw = wochen_match.group(1)
                datum = datetime.strptime(datums_match.group(1), "%d.%m.%Y").strftime("%d.%m.%Y")
                tide = None
                spalten_x = None
                continue
            if texte and "Wittd" in texte[0] and len(texte) >= 4:
                spalten_x = [w["x0"] for w in zeile[:4]]
                continue
            if texte and (texte[0] == "HW" or texte[0].startswith(("HW", "NW"))):
                tide = parse_tiden_zeile(texte) or None
                continue
            if not (spalten_x and kw and datum):
                continue

            k = 0
            while k < len(zeile):
                wort = zeile[k]
                vorlaeufig = False
                if wort["text"] == "(":
                    if k + 1 >= len(zeile):
                        break
                    zeit_text = zeile[k + 1]["text"]
                    zeit_x0 = wort["x0"]
                    k += 3  # "(" Uhrzeit ")"
                    vorlaeufig = True
                elif FAHRPLAN_ZEIT_RE.match(wort["text"]):
                    zeit_text = wort["text"]
                    zeit_x0 = wort["x0"]
                    k += 1
                else:
                    k += 1
                    continue
                direkt = False
                if k < len(zeile) and zeile[k]["text"] == "dir":
                    direkt = True
                    k += 1
                if k < len(zeile) and zeile[k]["text"] in FAHRPLAN_SCHIFF_KUERZEL:
                    schiff_wort = zeile[k]
                    schiff = FAHRPLAN_SCHIFF_KUERZEL[schiff_wort["text"]]
                    spalte = fahrplan_spalte_fuer(zeit_x0, spalten_x)
                    ergebnisse.append({
                        "kw": kw,
                        "datum": datum,
                        "zeit": zeit_text,
                        "schiff": schiff,
                        "route": FAHRPLAN_ROUTEN[spalte],
                        "direkt": direkt,
                        "vorlaeufig": vorlaeufig,
                        "seite": seite_nr,
                        "bbox": (
                            wort["x0"], wort["top"],
                            schiff_wort["x1"], schiff_wort["bottom"],
                        ),
                        "tide": tide,
                    })
                    k += 1
    return ergebnisse


def gruppiere_abfahrten_pro_tag(abfahrten, schiff):
    """Abfahrten des eigenen Schiffs als reiner Text (chronologisch),
    gruppiert nach Kalendertag (Schluessel "DD.MM.YYYY")."""
    eigene = [a for a in abfahrten if norm(a["schiff"]) == norm(schiff)]

    def sortierschluessel(a):
        stunde, minute = a["zeit"].split(":")
        return (int(stunde), int(minute))

    pro_tag = {}
    for a in eigene:
        pro_tag.setdefault(a["datum"], []).append(a)

    ergebnis = {}
    for tag_str, eintraege in pro_tag.items():
        eintraege.sort(key=sortierschluessel)
        zeilen = []
        tide_text = eintraege[0].get("tide")
        if tide_text:
            zeilen.append(tide_text)
        for a in eintraege:
            zusaetze = []
            if a["direkt"]:
                zusaetze.append("direkt")
            if a["vorlaeufig"]:
                zusaetze.append("vorl.")
            zusatz_text = f" ({', '.join(zusaetze)})" if zusaetze else ""
            zeilen.append(f"{a['zeit']} {a['route']}{zusatz_text}")
        ergebnis[tag_str] = "\n".join(zeilen)
    return ergebnis


def parse_date_range(pdf):
    text = pdf.pages[0].extract_text() or ""
    m = re.search(
        r"vom\s+(\d{2}\.\d{2}\.\d{4})\s+bis\s+(\d{2}\.\d{2}\.\d{4})", text
    )
    if not m:
        return None, None
    d_from = date(*reversed([int(p) for p in m.group(1).split(".")]))
    d_to = date(*reversed([int(p) for p in m.group(2).split(".")]))
    return d_from, d_to


def column_pairs(table):
    """(x0, x1) je Spaltenpaar (Rang + Name), abgeleitet aus der Zeile mit
    den meisten Zellen."""
    widest = max(table.rows, key=lambda r: sum(1 for c in r.cells if c))
    cells = widest.cells
    pairs = {}
    for i in range(0, len(cells), 2):
        left = cells[i]
        right = cells[i + 1] if i + 1 < len(cells) else None
        if left and right:
            pairs[i] = (left[0], right[2])
        elif left:
            pairs[i] = (left[0], left[2])
    return pairs


def headers_in_band(page, table, top, bottom, pairs):
    """Ueberschriften einer Kopfzeile ueber die x-Position der Woerter
    zuordnen statt ueber die Zellen."""
    x0, x1 = table.bbox[0], table.bbox[2]
    band = page.crop((x0, max(top - 1, 0), x1, min(bottom + 1, page.height)))
    found = {}
    for word in sorted(band.extract_words(), key=lambda w: w["x0"]):
        center = (word["x0"] + word["x1"]) / 2
        for index, (left, right) in pairs.items():
            if left <= center <= right:
                found[index] = (found.get(index, "") + " " + word["text"]).strip()
                break
    return found


def farbe_fuer_namen(words, rects, ship_hue, xrange, row_bbox, fragment, aenderung_hue=None):
    """Schiff, dessen Kopf-Farbton zur Fuellfarbe der Namenszelle passt, oder
    None."""
    if not xrange or not ship_hue:
        return None
    x0, x1 = xrange
    row_top, row_bottom = row_bbox[1], row_bbox[3]
    nachname = fragment.split(",")[0].strip().lower()
    own_hue = None
    for word in words:
        if (
            nachname in word["text"].lower()
            and x0 <= word["x0"] <= x1
            and row_top - 1 <= word["top"] <= row_bottom + 1
        ):
            cx = (word["x0"] + word["x1"]) / 2
            cy = (word["top"] + word["bottom"]) / 2
            own_hue = cell_hue(color_at(rects, cx, cy))
            break
    if own_hue is None:
        return None
    best_schiff, best_diff = None, None
    for schiff, hue in ship_hue.items():
        if hues_close(own_hue, hue):
            diff = hue_distance(own_hue, hue)
            if best_diff is None or diff < best_diff:
                best_schiff, best_diff = schiff, diff
    if best_schiff is None:
        return None
    if aenderung_hue is not None and hue_distance(own_hue, aenderung_hue) <= best_diff:
        return None
    return best_schiff


def find_status_for_name(pdf, target_name_fragment):
    hits = []
    headers = {}
    for page in pdf.pages:
        rects = fill_rects(page)
        words = page.extract_words()
        ship_hue = {}
        aenderung_hue = aenderungshinweis_hue(words, rects)
        row_bands = []
        for table in page.find_tables():
            rows = table.extract()
            pairs = column_pairs(table)
            for row, meta in zip(rows, table.rows):
                ncols = len(row)
                is_header = True
                any_text = False
                for i in range(0, ncols, 2):
                    even = (row[i] or "").strip()
                    odd = row[i + 1].strip() if i + 1 < ncols and row[i + 1] else ""
                    if even:
                        any_text = True
                        if odd or even.upper() in KNOWN_RANKS:
                            is_header = False
                if not any_text:
                    continue
                if is_header:
                    headers = headers_in_band(
                        page, table, meta.bbox[1], meta.bbox[3], pairs
                    )
                    for idx, header_text in headers.items():
                        if idx not in pairs or not ist_schiff(header_text):
                            continue
                        x0, x1 = pairs[idx]
                        cx = (x0 + x1) / 2
                        cy = (meta.bbox[1] + meta.bbox[3]) / 2
                        hue = cell_hue(color_at(rects, cx, cy))
                        if hue is not None:
                            ship_hue[SCHIFFE_NORM[norm(header_text)]] = hue
                    continue
                row_bands.append((row, meta, pairs, headers))

        for row, meta, pairs, headers in row_bands:
            ncols = len(row)
            for i in range(0, ncols, 2):
                name_cell = row[i + 1].strip() if i + 1 < ncols and row[i + 1] else ""
                if target_name_fragment.lower() in name_cell.lower():
                    rank_cell = (row[i] or "").strip()
                    category = headers.get(i, "UNBEKANNT")
                    links = headers.get(i - 2) if i >= 2 else None
                    farbe = farbe_fuer_namen(
                        words, rects, ship_hue, pairs.get(i), meta.bbox,
                        target_name_fragment, aenderung_hue,
                    )
                    hits.append((category, rank_cell, name_cell, links, farbe))
    return hits


def find_crew_for_kategorie(pdf, kategorie):
    """Alle Besatzungsmitglieder (Rang, Name) der Spalte, deren Kopfzeile
    zu `kategorie` passt."""
    ziel_norm = norm(kategorie)
    besatzung = []
    headers = {}
    for page in pdf.pages:
        for table in page.find_tables():
            rows = table.extract()
            pairs = column_pairs(table)
            for row, meta in zip(rows, table.rows):
                ncols = len(row)
                is_header = True
                any_text = False
                for i in range(0, ncols, 2):
                    even = (row[i] or "").strip()
                    odd = row[i + 1].strip() if i + 1 < ncols and row[i + 1] else ""
                    if even:
                        any_text = True
                        if odd or even.upper() in KNOWN_RANKS:
                            is_header = False
                if not any_text:
                    continue
                if is_header:
                    headers = headers_in_band(
                        page, table, meta.bbox[1], meta.bbox[3], pairs
                    )
                    continue
                for i in range(0, ncols, 2):
                    if norm(headers.get(i, "")) != ziel_norm:
                        continue
                    rang = (row[i] or "").strip()
                    name = row[i + 1].strip() if i + 1 < ncols and row[i + 1] else ""
                    if name:
                        besatzung.append((rang, name))
    return besatzung


def format_besatzung_text(besatzung):
    return "\n".join(f"{rang} {name}".strip() for rang, name in besatzung)


def ics_escape(text):
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("\n", "\\n")
    )


def ics_stamp(mtime):
    """'2026-08-26 05:23' -> '20260826T052300Z'."""
    try:
        return datetime.strptime(mtime, "%Y-%m-%d %H:%M").strftime(
            "%Y%m%dT%H%M%SZ"
        )
    except (ValueError, TypeError):
        return FALLBACK_STAMP


def build_vevent(iso_year, iso_week, entry):
    d_from = date.fromisoformat(entry["date_from"])
    d_to = date.fromisoformat(entry["date_to"])
    dtstart = d_from.strftime("%Y%m%d")
    dtend = (d_to + timedelta(days=1)).strftime("%Y%m%d")
    uid = f"dienstplan-{iso_year}-W{iso_week:02d}@wdr-besatzungsliste"
    stamp = ics_stamp(max(entry.get("mtime") or "", entry.get("fahrplan_mtime") or ""))
    stand = entry.get("mtime") or "unbekannt"
    beschreibung = (
        f"KW {iso_week}/{iso_year}\\, Stand: {ics_escape(stand)}\\, "
        f"Datei: {ics_escape(entry.get('file', '?'))}"
    )
    besatzung_text = entry.get("besatzung_text")
    if besatzung_text:
        beschreibung += "\\n\\nBesatzung:\\n" + ics_escape(besatzung_text)
    vorgaenger_text = entry.get("vorgaenger_text")
    if vorgaenger_text:
        beschreibung += "\\n\\nVorwoche (steigt aus):\\n" + ics_escape(vorgaenger_text)
    return (
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"DTSTAMP:{stamp}\r\n"
        f"LAST-MODIFIED:{stamp}\r\n"
        f"SEQUENCE:{entry.get('sequence', 0)}\r\n"
        f"DTSTART;VALUE=DATE:{dtstart}\r\n"
        f"DTEND;VALUE=DATE:{dtend}\r\n"
        f"SUMMARY:{ics_escape(entry['summary'])}\r\n"
        f"DESCRIPTION:{beschreibung}\r\n"
        "END:VEVENT\r\n"
    )


def build_tages_vevents(iso_year, iso_week, entry):
    """Ein Termin je Kalendertag statt einem Termin fuer die ganze Woche -
    nur wenn Abfahrten-Daten vorliegen (entry['abfahrten_pro_tag'])."""
    d_from = date.fromisoformat(entry["date_from"])
    d_to = date.fromisoformat(entry["date_to"])
    stamp = ics_stamp(max(entry.get("mtime") or "", entry.get("fahrplan_mtime") or ""))
    stand = entry.get("mtime") or "unbekannt"
    pro_tag = entry.get("abfahrten_pro_tag") or {}
    events = []
    tag = d_from
    while tag <= d_to:
        uid = (
            f"dienstplan-{iso_year}-W{iso_week:02d}-{tag.strftime('%Y%m%d')}"
            "@wdr-besatzungsliste"
        )
        beschreibung = (
            f"KW {iso_week}/{iso_year}\\, Stand: {ics_escape(stand)}\\, "
            f"Datei: {ics_escape(entry.get('file', '?'))}"
        )
        if entry.get("fahrplan_dateien"):
            beschreibung += "\\nFahrplan: " + ics_escape(entry["fahrplan_dateien"])
        tages_abfahrten = pro_tag.get(tag.strftime("%d.%m.%Y"))
        if tages_abfahrten:
            beschreibung += "\\n\\nAbfahrten:\\n" + ics_escape(tages_abfahrten)
        besatzung_text = entry.get("besatzung_text")
        if besatzung_text:
            beschreibung += "\\n\\nBesatzung:\\n" + ics_escape(besatzung_text)
        vorgaenger_text = entry.get("vorgaenger_text")
        if vorgaenger_text:
            beschreibung += (
                "\\n\\nVorwoche (steigt aus):\\n" + ics_escape(vorgaenger_text)
            )
        events.append(
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:{stamp}\r\n"
            f"LAST-MODIFIED:{stamp}\r\n"
            f"SEQUENCE:{entry.get('sequence', 0)}\r\n"
            f"DTSTART;VALUE=DATE:{tag.strftime('%Y%m%d')}\r\n"
            f"DTEND;VALUE=DATE:{(tag + timedelta(days=1)).strftime('%Y%m%d')}\r\n"
            f"SUMMARY:{ics_escape(entry['summary'])}\r\n"
            f"DESCRIPTION:{beschreibung}\r\n"
            "END:VEVENT\r\n"
        )
        tag += timedelta(days=1)
    return events


def next_week_key(key):
    """'2026-W39' -> '2026-W40', ueber den Jahreswechsel hinweg."""
    year, week = key.split("-W")
    try:
        monday = date.fromisocalendar(int(year), int(week), 1) + timedelta(days=7)
    except ValueError:
        return None
    y, w, _ = monday.isocalendar()
    return f"{y}-W{w:02d}"


def prev_week_key(key):
    """'2026-W39' -> '2026-W38', ueber den Jahreswechsel hinweg."""
    year, week = key.split("-W")
    try:
        monday = date.fromisocalendar(int(year), int(week), 1) - timedelta(days=7)
    except ValueError:
        return None
    y, w, _ = monday.isocalendar()
    return f"{y}-W{w:02d}"


def build_prognose_vevent(key, entry, schiff, grund):
    d_from = date.fromisoformat(entry["date_to"])
    d_to = d_from + timedelta(days=7)
    folge = next_week_key(key)
    uid = f"prognose-{folge}@wdr-besatzungsliste"
    stamp = ics_stamp(max(entry.get("mtime") or "", entry.get("fahrplan_mtime") or ""))
    quelle = key.replace("-W", "/KW ")
    if grund == "farbe":
        hinweis = (
            f"Eigener Name in {ics_escape(quelle)} farblich wie "
            f"{ics_escape(schiff)} hinterlegt."
        )
    else:
        hinweis = (
            f"In {ics_escape(quelle)} stand {ics_escape(schiff)} links "
            "neben der eigenen Spalte."
        )
    return (
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"DTSTAMP:{stamp}\r\n"
        f"LAST-MODIFIED:{stamp}\r\n"
        f"SEQUENCE:{entry.get('sequence', 0)}\r\n"
        f"DTSTART;VALUE=DATE:{d_from.strftime('%Y%m%d')}\r\n"
        f"DTEND;VALUE=DATE:{(d_to + timedelta(days=1)).strftime('%Y%m%d')}\r\n"
        f"SUMMARY:{ics_escape('Voraussichtlich Dienst auf ' + schiff)}\r\n"
        "STATUS:TENTATIVE\r\n"
        "TRANSP:OPAQUE\r\n"
        f"DESCRIPTION:Unbestaetigte Vermutung. {hinweis}\r\n"
        "END:VEVENT\r\n"
    )


def build_prognose_frei_vevent(key, entry, grund="abgeloest"):
    d_from = date.fromisoformat(entry["date_to"])
    d_to = d_from + timedelta(days=7)
    folge = next_week_key(key)
    uid = f"prognose-frei-{folge}@wdr-besatzungsliste"
    stamp = ics_stamp(max(entry.get("mtime") or "", entry.get("fahrplan_mtime") or ""))
    quelle = key.replace("-W", "/KW ")
    kategorie = entry.get("category", "") or "?"
    if grund == "frei_fortsetzung":
        return (
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:{stamp}\r\n"
            f"LAST-MODIFIED:{stamp}\r\n"
            f"SEQUENCE:{entry.get('sequence', 0)}\r\n"
            f"DTSTART;VALUE=DATE:{d_from.strftime('%Y%m%d')}\r\n"
            f"DTEND;VALUE=DATE:{(d_to + timedelta(days=1)).strftime('%Y%m%d')}\r\n"
            f"SUMMARY:{ics_escape('Voraussichtlich frei')}\r\n"
            "STATUS:TENTATIVE\r\n"
            "TRANSP:TRANSPARENT\r\n"
            f"DESCRIPTION:Unbestaetigte Vermutung. In {ics_escape(quelle)} "
            "bereits Freie Tage ohne Schiffsbezug (eigene Spalte, nicht "
            "neben einem Schiff) - erfahrungsgemaess auch die Folgewoche "
            "frei.\r\n"
            "END:VEVENT\r\n"
        )
    return (
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"DTSTAMP:{stamp}\r\n"
        f"LAST-MODIFIED:{stamp}\r\n"
        f"SEQUENCE:{entry.get('sequence', 0)}\r\n"
        f"DTSTART;VALUE=DATE:{d_from.strftime('%Y%m%d')}\r\n"
        f"DTEND;VALUE=DATE:{(d_to + timedelta(days=1)).strftime('%Y%m%d')}\r\n"
        f"SUMMARY:{ics_escape('Voraussichtlich frei')}\r\n"
        "STATUS:TENTATIVE\r\n"
        "TRANSP:TRANSPARENT\r\n"
        f"DESCRIPTION:Unbestaetigte Vermutung. In {ics_escape(quelle)} Dienst "
        f"auf {ics_escape(kategorie)} ohne Farbmarkierung des eigenen Namens "
        "- voraussichtlich abgeloest.\r\n"
        "END:VEVENT\r\n"
    )


def build_prognosen(state):
    events = []
    for key, entry in sorted(state.items()):
        if not entry.get("date_to"):
            continue
        folge = next_week_key(key)
        if not folge:
            continue
        folge_entry = state.get(folge, {})
        if folge_entry.get("date_from"):
            continue  # echte Liste vorhanden

        farbe = entry.get("farbe_schiff")
        if ist_schiff(farbe or ""):
            schiff = SCHIFFE_NORM[norm(farbe)]
            events.append(build_prognose_vevent(key, entry, schiff, "farbe"))
            continue

        kategorie = entry.get("category", "") or ""
        if ist_schiff(kategorie):
            if (entry.get("rang") or "").upper() != "AZ":
                events.append(build_prognose_frei_vevent(key, entry))
            continue

        links = entry.get("nachbar_links")
        if ist_schiff(links or ""):
            schiff = SCHIFFE_NORM[norm(links)]
            events.append(build_prognose_vevent(key, entry, schiff, "nachbar"))
            continue

        if "FREIE TAGE" in kategorie.upper():
            events.append(build_prognose_frei_vevent(key, entry, "frei_fortsetzung"))
    return events


def add_placeholder_weeks(state, weeks_to_check):
    for jahr, kw in weeks_to_check:
        key = f"{jahr}-W{kw:02d}"
        if key not in state:
            state[key] = {
                "category": None,
                "summary": None,
                "date_from": None,
                "date_to": None,
                "file": None,
                "mtime": None,
                "nachbar_links": None,
                "farbe_schiff": None,
                "rang": None,
                "sequence": 0,
            }
    return state


def wrap_calendar(vevents, name):
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Dienstplan Sync//DE\r\n"
        "CALSCALE:GREGORIAN\r\n"
        "METHOD:PUBLISH\r\n"
        f"X-WR-CALNAME:{ics_escape(name)}\r\n"
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H\r\n"
        "X-PUBLISHED-TTL:PT6H\r\n"
        + "".join(vevents)
        + "END:VCALENDAR\r\n"
    )


def category_to_summary(category):
    upper = category.upper()
    if "FREIE TAGE" in upper:
        return "Freie Tage"
    if "URLAUB" in upper:
        return "Urlaub"
    if "ABWESEND" in upper:
        return "Abwesend"
    if upper == "UNBEKANNT":
        return "Besatzungsliste: Spalte unklar (bitte PDF pruefen)"
    return f"Dienst auf {category}"


def is_dienst(summary):
    """Unklare Faelle bewusst zum Dienst zaehlen - dort fallen sie auf."""
    return summary.startswith("Dienst auf ") or summary.startswith("Besatzungsliste:")


def prune_state(state, weeks):
    """Entfernt Eintraege, deren Woche laenger als `weeks` zurueckliegt."""
    cutoff = date.today() - timedelta(weeks=weeks)
    for key in list(state):
        date_to = state[key].get("date_to")
        if date_to and date.fromisoformat(date_to) < cutoff:
            del state[key]
            print(f"  {key}: aus dem Kalender entfernt (aelter als {weeks} Wochen)")


def get_pdf_bytes(session, base_url, href, cache):
    """Laedt eine Besatzungslisten-PDF nur beim ersten Mal; danach aus dem
    Cache - zentraler Baustein, damit jede PDF im gesamten Lauf (ueber alle
    Personen hinweg) hoechstens einmal heruntergeladen wird."""
    if href in cache:
        return cache[href]
    resp = session.get(f"{base_url}/{href}", timeout=30)
    content = resp.content if resp.status_code == 200 and resp.content[:4] == b"%PDF" else None
    cache[href] = content
    return content


def get_crew_text(session, href, kategorie, pdf_bytes_cache, crew_text_cache):
    """Besatzungstext fuer eine Kategorie (Schiff) einer bestimmten PDF -
    gecacht je (href, Kategorie), damit mehrere Personen auf demselben
    Schiff sich die Tabellen-Auswertung teilen."""
    cache_key = (href, norm(kategorie))
    if cache_key in crew_text_cache:
        return crew_text_cache[cache_key]
    content = get_pdf_bytes(session, BASE_URL, href, pdf_bytes_cache)
    if not content:
        crew_text_cache[cache_key] = None
        return None
    with pdfplumber.open(BytesIO(content)) as pdf:
        besatzung = find_crew_for_kategorie(pdf, kategorie)
    text = format_besatzung_text(besatzung) or None
    crew_text_cache[cache_key] = text
    return text


def main():
    username = os.environ.get("WDR_USER")
    password = os.environ.get("WDR_PASS")
    if not username or not password:
        sys.exit("Fehlt: Umgebungsvariablen WDR_USER / WDR_PASS (GitHub Secrets).")

    persons = load_persons()
    if not persons:
        sys.exit("Keine Personen in personen.json konfiguriert.")

    all_state = load_state()
    for p in persons:
        all_state.setdefault(p["key"], {})

    session = requests.Session()
    session.auth = (username, password)
    session.headers["User-Agent"] = "dienstplan-sync/3.0-multi"

    index = fetch_index(session)
    print(f"Verzeichnislisting: {len(index)} Kalenderwochen gefunden")
    print(f"Personen: {', '.join(p['key'] for p in persons)}\n")

    weeks_to_check = list(iso_weeks_to_check(WEEKS_BACK, WEEKS_AHEAD))

    pdf_bytes_cache = {}
    crew_text_cache = {}
    changed = False

    for iso_year, iso_week in weeks_to_check:
        key = f"{iso_year}-W{iso_week:02d}"
        found = index.get((iso_year, iso_week))
        if not found:
            print(f"KW {iso_week}/{iso_year}: noch nicht verfuegbar")
            continue

        revision, href, filename, mtime = found

        need = [
            p for p in persons
            if not (
                all_state[p["key"]].get(key, {}).get("file") == filename
                and all_state[p["key"]].get(key, {}).get("mtime") == mtime
            )
        ]
        if not need:
            print(f"KW {iso_week}/{iso_year}: unveraendert (alle Personen aktuell)")
            continue

        content = get_pdf_bytes(session, BASE_URL, href, pdf_bytes_cache)
        if not content:
            print(f"  Warnung: {filename} -> Download fehlgeschlagen, uebersprungen")
            continue

        with pdfplumber.open(BytesIO(content)) as pdf:
            d_from, d_to = parse_date_range(pdf)
            if not d_from or not d_to:
                print(
                    f"  Warnung: KW {iso_week}/{iso_year} ({filename}) - "
                    "Datumszeile im PDF nicht gefunden, kein Kalendereintrag"
                )

            for p in need:
                hits = find_status_for_name(pdf, p["name_fragment"])
                if not hits:
                    print(
                        f"  KW {iso_week}/{iso_year} ({filename}) "
                        f"[{p['key']}]: '{p['name_fragment']}' nicht gefunden"
                    )
                    continue
                if len(hits) > 1:
                    other = ", ".join(h[0] for h in hits[1:])
                    print(f"  [{p['key']}] Hinweis: mehrere Treffer, weitere Kategorien: {other}")

                category, rank, name_cell, links, farbe = hits[0]

                besatzung_text = None
                vorgaenger_text = None
                if ist_schiff(category):
                    besatzung_text = get_crew_text(
                        session, href, category, pdf_bytes_cache, crew_text_cache
                    )
                    vorwoche = prev_week_key(key)
                    vorwoche_gefunden = index.get(
                        tuple(int(x) for x in vorwoche.split("-W"))
                    ) if vorwoche else None
                    if vorwoche_gefunden:
                        _, vw_href, _, _ = vorwoche_gefunden
                        vorgaenger_text = get_crew_text(
                            session, vw_href, category, pdf_bytes_cache, crew_text_cache
                        )

                prev_entry = all_state[p["key"]].get(key)
                entry = {
                    "date_from": d_from.isoformat() if d_from else None,
                    "date_to": d_to.isoformat() if d_to else None,
                    "category": category,
                    "summary": category_to_summary(category),
                    "file": filename,
                    "mtime": mtime,
                    "revision": revision,
                    "nachbar_links": links,
                    "farbe_schiff": farbe,
                    "rang": rank,
                    "besatzung_text": besatzung_text,
                    "vorgaenger_text": vorgaenger_text,
                    "sequence": (prev_entry.get("sequence", 0) + 1) if prev_entry else 0,
                }
                all_state[p["key"]][key] = entry
                changed = True
                rev_text = "Erstfassung" if revision == 0 else f"{revision}. Aenderung"
                print(
                    f"  KW {iso_week}/{iso_year} [{p['key']}]: {entry['summary']} "
                    f"({rev_text}, Stand {mtime or 'unbekannt'})"
                )

    # Backfill: eigene Besatzung je Person/Woche, die noch keine hat.
    for p in persons:
        pstate = all_state[p["key"]]
        for key, entry in pstate.items():
            if not ist_schiff(entry.get("category", "") or ""):
                continue
            if entry.get("besatzung_text"):
                continue
            eigene_woche = index.get(tuple(int(x) for x in key.split("-W")))
            if not eigene_woche:
                continue
            _, eigene_href, _, _ = eigene_woche
            text = get_crew_text(
                session, eigene_href, entry["category"], pdf_bytes_cache, crew_text_cache
            )
            if text:
                entry["besatzung_text"] = text
                entry["sequence"] = entry.get("sequence", 0) + 1
                changed = True
                print(f"  KW {key} [{p['key']}]: eigene Besatzung nachgetragen (Backfill)")

    # Backfill: Vorwoche-Besatzung je Person/Woche, die noch keine hat.
    for p in persons:
        pstate = all_state[p["key"]]
        for key, entry in pstate.items():
            if not ist_schiff(entry.get("category", "") or ""):
                continue
            if entry.get("vorgaenger_text"):
                continue
            vorwoche = prev_week_key(key)
            vorwoche_gefunden = index.get(
                tuple(int(x) for x in vorwoche.split("-W"))
            ) if vorwoche else None
            if not vorwoche_gefunden:
                continue
            _, vw_href, _, _ = vorwoche_gefunden
            text = get_crew_text(
                session, vw_href, entry["category"], pdf_bytes_cache, crew_text_cache
            )
            if text:
                entry["vorgaenger_text"] = text
                entry["sequence"] = entry.get("sequence", 0) + 1
                changed = True
                print(f"  KW {key} [{p['key']}]: Vorwoche-Besatzung nachgetragen (Backfill)")

    for p in persons:
        prune_state(all_state[p["key"]], PRUNE_WEEKS)

    # Fahrplan (Abfahrten) - Download/Parsing ueber fahrplan_cache ueber alle
    # Personen hinweg geteilt (keyed by Dateiname, nicht von aussen sichtbar
    # beeinflusst, welche Person zuerst drankommt).
    alle_dienst_wochen = []
    for p in persons:
        pstate = all_state[p["key"]]
        for key, entry in pstate.items():
            if not ist_schiff(entry.get("category", "") or ""):
                continue
            iso_year, iso_week = int(key.split("-W")[0]), int(key.split("-W")[1])
            if (iso_year, iso_week) not in weeks_to_check:
                continue
            alle_dienst_wochen.append((iso_year, iso_week, entry))

    if alle_dienst_wochen:
        fahrplan_index = fetch_fahrplan_index(session)
        print(f"\nFahrplan-Verzeichnislisting: {len(fahrplan_index)} Dateien gefunden")
        fahrplan_cache = {}
        for iso_year, iso_week, entry in alle_dienst_wochen:
            abfahrten, quellen = lade_fahrplan_woche(
                session, fahrplan_index, iso_year, iso_week, fahrplan_cache
            )
            if not quellen:
                print(f"  KW {iso_week}/{iso_year}: kein Fahrplan gefunden")
                continue
            filename = ", ".join(q[3] for q in quellen)
            pro_tag = gruppiere_abfahrten_pro_tag(abfahrten, entry["category"])
            if pro_tag != entry.get("abfahrten_pro_tag"):
                entry["sequence"] = entry.get("sequence", 0) + 1
                changed = True
            entry["abfahrten_pro_tag"] = pro_tag
            entry["fahrplan_mtime"] = max(q[1] for q in quellen)
            entry["fahrplan_dateien"] = filename

    # Pro Person: ICS schreiben.
    for p in persons:
        pstate = all_state[p["key"]]
        output_dir = DOCS_DIR / p["slug"]
        output_dir.mkdir(parents=True, exist_ok=True)

        dienst_events, frei_events = [], []
        for key, entry in sorted(pstate.items()):
            if not entry.get("date_from") or not entry.get("date_to"):
                continue
            iso_year, iso_week = key.split("-W")
            if entry.get("abfahrten_pro_tag"):
                vevents = build_tages_vevents(int(iso_year), int(iso_week), entry)
            else:
                vevents = [build_vevent(int(iso_year), int(iso_week), entry)]
            target = dienst_events if is_dienst(entry["summary"]) else frei_events
            target.extend(vevents)

        (output_dir / "dienst.ics").write_text(
            wrap_calendar(dienst_events, "Dienst"), encoding="utf-8", newline=""
        )
        (output_dir / "frei.ics").write_text(
            wrap_calendar(frei_events, "Frei"), encoding="utf-8", newline=""
        )
        pstate = add_placeholder_weeks(pstate, weeks_to_check)
        all_state[p["key"]] = pstate
        prognose_events = build_prognosen(pstate)
        (output_dir / "voraussichtlich.ics").write_text(
            wrap_calendar(prognose_events, "Voraussichtlich"), encoding="utf-8", newline=""
        )
        print(
            f"[{p['key']}] Dienst-Termine: {len(dienst_events)}, "
            f"Frei-Termine: {len(frei_events)}, Vermutungen: {len(prognose_events)}"
        )

    save_state(all_state)
    print(f"\nchanged={str(changed).lower()}")


if __name__ == "__main__":
    main()
