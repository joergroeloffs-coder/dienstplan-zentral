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
import sys

HERE = Path(__file__).resolve().parent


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


if __name__ == "__main__":
    main()
