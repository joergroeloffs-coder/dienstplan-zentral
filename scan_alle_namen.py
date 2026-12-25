#!/usr/bin/env python3
"""
Einmaliger Diagnose-Scan: sammelt ALLE Namen aus ALLEN Spalten der
Besatzungslisten (Schiffe UND Freie Tage/Urlaub/Abwesend), nicht nur aus
den Schiffs-Besatzungen wie dienstplan_cloud_sync.py. Ergebnis als JSON
committen, danach Workflow + Skript wieder entfernen (siehe README-Hinweis
im Commit).
"""

import json
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

import pdfplumber
import requests

from dienstplan_cloud_sync import (
    BASE_URL, KNOWN_RANKS, column_pairs, headers_in_band, fetch_index,
)
import os
import re
import sys

HERE = Path(__file__).resolve().parent
PERSONS_PATH = HERE / "personen.json"
REPORT_PATH = HERE / "namens_bericht.md"

# Echte Personennamen sind "Nachname, Vorname" - nur Buchstaben/Bindestrich/
# Leerzeichen, keine Ziffern. Filtert Textreste wie "vom 11.12.-13.12.2026"
# oder "Skora, Josse ab 04.01" (Datumszusatz in derselben Zelle) heraus.
NAME_RE = re.compile(
    r"^[A-ZÄÖÜ][a-zA-ZÀ-ÿß .\-]*,\s*[A-ZÄÖÜ][a-zA-ZÀ-ÿß .\-]*$"
)


def ist_echter_name(text):
    return bool(NAME_RE.match(text)) and not any(c.isdigit() for c in text)


def find_all_names(pdf):
    ergebnisse = []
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
                    name = row[i + 1].strip() if i + 1 < ncols and row[i + 1] else ""
                    if not name:
                        continue
                    rang = (row[i] or "").strip()
                    category = headers.get(i, "UNBEKANNT")
                    ergebnisse.append((category, rang, name))
    return ergebnisse


def main():
    username = os.environ.get("WDR_USER")
    password = os.environ.get("WDR_PASS")
    if not username or not password:
        sys.exit("Fehlt: WDR_USER / WDR_PASS")

    session = requests.Session()
    session.auth = (username, password)
    session.headers["User-Agent"] = "dienstplan-sync/scan-namen"

    index = fetch_index(session)
    print(f"{len(index)} Kalenderwochen im Index")

    namen = {}  # name -> {"kategorien": set, "rang": set, "wochen": [key,...]}
    for (jahr, kw), (revision, href, filename, mtime) in sorted(index.items()):
        resp = session.get(f"{BASE_URL}/{href}", timeout=30)
        if resp.status_code != 200 or resp.content[:4] != b"%PDF":
            print(f"  KW {kw}/{jahr}: Download fehlgeschlagen, uebersprungen")
            continue
        with pdfplumber.open(BytesIO(resp.content)) as pdf:
            treffer = find_all_names(pdf)
        for kategorie, rang, name in treffer:
            eintrag = namen.setdefault(
                name, {"kategorien": set(), "raenge": set(), "wochen": set()}
            )
            eintrag["kategorien"].add(kategorie)
            eintrag["raenge"].add(rang)
            eintrag["wochen"].add(f"{jahr}-W{kw:02d}")
        print(f"  KW {kw}/{jahr} ({filename}): {len(treffer)} Namenszellen")

    ausgabe = {
        name: {
            "kategorien": sorted(v["kategorien"]),
            "raenge": sorted(v["raenge"]),
            "wochen": sorted(v["wochen"]),
        }
        for name, v in namen.items()
    }
    (HERE / "alle_namen.json").write_text(
        json.dumps(ausgabe, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    print(f"\n{len(ausgabe)} unterschiedliche Namen gefunden -> alle_namen.json")

    schreibe_bericht(ausgabe)


def schreibe_bericht(ausgabe):
    """Vergleicht den Scan gegen personen.json und schreibt nur einen
    Vorschlagsbericht (neu gefunden / nicht mehr gesehen). Aendert
    personen.json NICHT automatisch - das bleibt eine bewusste, manuelle
    Entscheidung, da dabei Personendaten angelegt/entfernt werden."""
    persons = json.load(open(PERSONS_PATH, encoding="utf-8"))
    bekannte_fragmente = [p["name_fragment"].lower() for p in persons]

    def abgedeckt(name):
        name_l = name.lower()
        return any(
            frag.split(",")[0].strip() in name_l or name_l in frag
            for frag in bekannte_fragmente
        )

    neue = sorted(
        n for n in ausgabe if ist_echter_name(n) and not abgedeckt(n)
    )
    nicht_gesehen = sorted(
        p["name_fragment"]
        for p in persons
        if not any(
            p["name_fragment"].split(",")[0].strip().lower() in n.lower()
            for n in ausgabe
        )
    )

    zeilen = [
        f"# Namens-Bericht ({date.today().isoformat()})",
        "",
        f"## Neu gefunden, nicht in personen.json ({len(neue)})",
    ]
    zeilen += [f"- {n} — Kategorien: {', '.join(ausgabe[n]['kategorien'])}" for n in neue] or ["(keine)"]
    zeilen += [
        "",
        f"## In personen.json, aber im Scan nicht mehr aufgetaucht ({len(nicht_gesehen)})",
    ]
    zeilen += [f"- {n}" for n in nicht_gesehen] or ["(keine)"]
    zeilen += [
        "",
        "Hinweis: keine automatische Aenderung. Entscheidung und Umsetzung "
        "(personen.json anpassen) erfolgt manuell.",
    ]
    REPORT_PATH.write_text("\n".join(zeilen) + "\n", encoding="utf-8")
    print(f"Bericht geschrieben: {len(neue)} neu, {len(nicht_gesehen)} nicht mehr gesehen")


if __name__ == "__main__":
    main()
