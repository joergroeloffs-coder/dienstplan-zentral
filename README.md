# Dienstplan Sync (zentral)

Ein zentraler Abruf der WDR-Besatzungslisten (faehre2.de) fuer mehrere
Personen gleichzeitig. Jede Person bekommt eigene ICS-Kalender-URLs unter
GitHub Pages, sieht aber nur ihren eigenen Dienstplan.

## Funktionsweise

- `personen.json`: Liste der Personen (`key`, `name_fragment`, `slug`).
- `dienstplan_cloud_sync.py`: laedt jede Besatzungslisten-PDF pro
  Kalenderwoche nur EINMAL herunter, durchsucht sie fuer alle Personen aus
  `personen.json` und schreibt pro Person eigene Dateien nach
  `docs/<slug>/{dienst,frei,voraussichtlich}.ics`.
- `state.json`: `{person_key: {wochen_key: entry}}` - ein kombinierter
  Cache fuer alle Personen.

## Neue Person hinzufuegen

1. In `personen.json` einen neuen Eintrag ergaenzen:
   ```json
   {
     "key": "nachname",
     "name_fragment": "Nachname wie in der Besatzungsliste",
     "slug": "kal-<neuer zufaelliger Hex-String>"
   }
   ```
   Neuen Slug erzeugen: `python3 -c "import secrets; print('kal-' + secrets.token_hex(16))"`
2. Commit + Push auf `main`.
3. Kein Reset von `state.json` noetig - die Person startet automatisch mit
   einem leeren Unterzweig (eigener `person_key`, noch nicht vorhanden).
4. Workflow einmal manuell anstossen (oder auf den naechsten Zeitplan-Lauf
   warten) und pruefen, dass `changed=true` und keine Zeile
   "nicht gefunden" fuer die neue Person erscheint.

## ICS-URLs

```
https://<github-user>.github.io/dienstplan-zentral/<slug>/dienst.ics
https://<github-user>.github.io/dienstplan-zentral/<slug>/frei.ics
https://<github-user>.github.io/dienstplan-zentral/<slug>/voraussichtlich.ics
```

## Secrets

Nur einmal zentral hinterlegen (Settings -> Secrets and variables -> Actions):

- `WDR_USER`
- `WDR_PASS`

## GitHub Pages

Settings -> Pages -> Branch `main`, Ordner `/docs`. Das Repo muss dafuer
auf dem kostenlosen Plan public sein (private Repos brauchen GitHub Pro/
Team/Enterprise fuer Pages).
