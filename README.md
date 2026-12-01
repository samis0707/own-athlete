# own-athlete

Selbst gehosteter **Garmin Connect MCP-Server** für Claude – die eigene Variante von
athletedata.health, nur für Garmin, ohne Abo, auf Railway.

Claude bekommt damit Zugriff auf Schlaf, HRV, Ruhepuls, Body Battery, Stress, Training
Readiness, Trainingsstatus/-belastung, VO2max, Wettkampfprognosen, Aktivitäten (inkl. Splits,
HF-/Power-Zonen, Zeitreihen), Körperzusammensetzung, Bestleistungen und den Trainingskalender.

## Architektur

```
Claude ──(MCP Streamable HTTP + OAuth 2.1/PKCE)──▶ own-athlete (Railway) ──▶ Garmin Connect
                                                       │
                                                 /data (Volume): garmin_tokens.json,
                                                                  oauth_clients.json
```

* **Garmin-Login**: über die Bibliothek [`garminconnect`](https://github.com/cyberjunky/python-garminconnect)
  (inoffiziell, gleicher Login-Flow wie die Garmin-App; MFA wird unterstützt). Es werden nur
  Tokens gespeichert, nie dein Garmin-Passwort. Tokens erneuern sich automatisch.
* **Claude-Zugriff**: eingebauter Mini-OAuth-Server. Beim Verbinden fragt eine Seite nach deinem
  `ADMIN_PASSWORD`. Nur wer das Passwort kennt, kommt an deine Daten.
* Alle Tools sind **read-only**.

## Tools

| Tool | Inhalt |
| --- | --- |
| `get_daily_overview` | Tagesüberblick: Schritte, Kalorien, Ruhepuls, Stress, Body Battery, Schlaf, HRV, Readiness, Trainingsstatus |
| `get_sleep` | Schlaf-Score, Phasen, Zeiten, HRV, Atmung, SpO2 (optional Zeitverlauf) |
| `get_hrv` | HRV einer Nacht oder Verlauf (bis 180 Tage) |
| `get_heart_rate` | Herzfrequenz eines Tages |
| `get_stress_and_body_battery` | Stress und Body-Battery-Ereignisse eines Tages |
| `get_training_readiness` | Training Readiness inkl. Faktoren |
| `get_training_status` | Trainingsstatus, akute/chronische Last, Load-Fokus |
| `get_training_load_history` | Wochenweise Belastungshistorie |
| `get_performance_metrics` | VO2max, Wettkampfprognosen, Laktatschwelle, FTP, Endurance/Hill Score, Fitnessalter |
| `get_personal_records` | Bestleistungen |
| `list_activities` | Aktivitäten im Zeitraum (kompakt, filterbar nach Sportart) |
| `get_activity` | Details einer Aktivität (+ Splits, Runden, Zonen, Wetter, Kraftsätze, Zeitreihen) |
| `get_wellness_trends` | Tagesverläufe (Schlaf, HRV, Ruhepuls, Body Battery, Stress, Schritte, Readiness, …) |
| `get_body_composition` | Gewicht & Körperzusammensetzung |
| `get_training_calendar` | Geplante Workouts, anstehende Wettkämpfe, aktive Trainingspläne |
| `get_athlete_profile` | Profil, Zonen, Geräte |
| `list_garmin_methods` / `call_garmin_method` | Zugriff auf ~200 weitere Garmin-Lesemethoden |

Datumsangaben: `YYYY-MM-DD`, `today`/`heute`, `yesterday`/`gestern` oder `-N` (vor N Tagen).

## Deployment auf Railway

1. Railway-Projekt aus diesem GitHub-Repo erstellen (Dockerfile wird automatisch erkannt).
2. **Volume** mit Mount-Pfad `/data` an den Service hängen (sonst gehen Tokens bei jedem Deploy verloren).
3. Variablen setzen:
   * `ADMIN_PASSWORD` – langes Zufallspasswort (mind. 12 Zeichen)
   * optional `SECRET_KEY` – separater Signierschlüssel für OAuth-Tokens
4. Unter *Settings → Networking* eine Domain generieren.
5. `https://<deine-domain>/setup` öffnen → `ADMIN_PASSWORD` + Garmin-Login (+ ggf. MFA-Code).

### In Claude verbinden

*Einstellungen → Konnektoren → Benutzerdefinierten Konnektor hinzufügen*
URL: `https://<deine-domain>/mcp` → Verbinden → `ADMIN_PASSWORD` eingeben → Erlauben.

Claude Code: `claude mcp add --transport http garmin https://<deine-domain>/mcp`, danach `/mcp`.

### Falls der Garmin-Login auf Railway scheitert

Garmin blockiert manchmal Logins aus Rechenzentren. Dann lokal ausführen:

```bash
pip install garminconnect curl_cffi
python scripts/garmin_login.py
```

und die ausgegebene JSON-Zeile als Railway-Variable `GARMIN_TOKENS` setzen.

## Sicherheit

* Zugriff entziehen: `ADMIN_PASSWORD` (bzw. `SECRET_KEY`) ändern → alle Claude-Tokens ungültig.
* Garmin-Tokens löschen: `/setup` → „Garmin-Tokens löschen“.
* Nach 5 falschen Passworteingaben wird das Formular 15 Minuten gesperrt.

## Lokal entwickeln

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
ADMIN_PASSWORD=dev-password-123 DATA_DIR=./data python -m own_athlete.server
python -m pytest
```

Hinweis: Garmin bietet für Privatpersonen keine offizielle API. Dieses Projekt nutzt die
inoffiziellen Endpunkte der Garmin-Connect-Web-App und kann brechen, wenn Garmin etwas ändert –
dann hilft meist ein Update von `garminconnect` in `requirements.txt`.
