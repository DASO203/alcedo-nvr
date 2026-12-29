<div align="center">

<img src="alcedo_nvr/icon.png" width="96" alt="">

# Alcedo NVR

**Schlanker, lokaler NVR für Home Assistant – mit lokaler KI, die jeden Alarm prüft.**

[🇬🇧 English](README.md) · 🇩🇪 Deutsch

</div>

Alcedo (lat. Eisvogel) nimmt deine **Reolink-**, **INSTAR-**, **Ring-** (über RTSP) und sonstigen **RTSP-Kameras** auf. Ein **lokales Vision-Sprachmodell** prüft jeden Alarm, und bestätigte Alarme landen automatisch **lokal**, per **SFTP/FTPS/FTP** oder über [pCloud Sync](https://github.com/DASO203/pcloud-sync-unofficial) in **pCloud**.

Alcedo läuft als **App** (früher Add-on) auf deinem Home-Assistant-Rechner. Eine extra VM ist nicht nötig.

## Aufbau

```mermaid
flowchart LR
    R[Reolink<br/>KI + Bewegung] --> A
    I[INSTAR<br/>Alarmserver] --> A
    G[Ring über ring-mqtt<br/>RTSP bei Bedarf] --> A
    X[Andere RTSP-Kameras<br/>eigene Bewegungserkennung] --> A
    subgraph A[Alcedo NVR App]
      REC[Aufnahme ohne Neu-Encodieren] --> EV[Ereignis]
      EV --> AI[Lokale KI<br/>Ollama / OpenAI-kompatibel]
      AI --> EX[Export lokal / SFTP / FTPS / FTP]
      UI[Web-Oberfläche<br/>Zeitverlauf aller Kameras]
    end
    A <--> INT[Alcedo NVR Integration<br/>Kameras · Alarme · Medien-Browser]
    INT --> PC[pCloud Sync → pCloud]
```

| Repo | Inhalt | Installation |
|---|---|---|
| **alcedo-nvr** (dieses) | die App: Aufnahme, Erkennung, KI, Export, Weboberfläche | Einstellungen → Apps → Repository hinzufügen |
| [alcedo-nvr-integration](https://github.com/DASO203/alcedo-nvr-integration) | die Integration: Entitäten, Events, Medien, pCloud-Übergabe | Marketplace |

## Screenshots

<p align="center"><img src="docs/images/live.jpg" alt="Live-Ansicht"><br>Live-Ansicht</p>

<table>
<tr><td width="50%" align="center" valign="top"><img src="docs/images/event.jpg" alt="Alarm mit Video und KI-Beschreibung"><br>Alarm mit Video und KI-Beschreibung</td><td width="50%" align="center" valign="top"><img src="docs/images/events.jpg" alt="Alle Alarme"><br>Alle Alarme</td></tr>
<tr><td width="50%" align="center" valign="top"><img src="docs/images/camera-settings.jpg" alt="Einstellungen pro Kamera"><br>Einstellungen pro Kamera</td><td width="50%" align="center" valign="top"><img src="docs/images/privacy-zones.jpg" alt="Privatzonen"><br>Privatzonen</td></tr>
<tr><td width="50%" align="center" valign="top"><img src="docs/images/storage-export.jpg" alt="Speicher und Export"><br>Speicher und Export</td><td width="50%" align="center" valign="top"><img src="docs/images/latest-events.jpg" alt="Auswahl, was die Live-Seite zeigt"><br>Auswahl, was die Live-Seite zeigt</td></tr>
</table>

<p align="center"><img src="docs/images/timeline.jpg" alt="Zeitverlauf aller Kameras"><br>Zeitverlauf aller Kameras</p>

<p align="center"><img src="docs/images/mobile.jpg" width="260" alt="Auf dem Handy"><br>Auf dem Handy</p>

Weitere Bilder von Dashboard, Zeitverlauf-Karte und Medien-Browser: [alcedo-nvr-integration](https://github.com/DASO203/alcedo-nvr-integration#screenshots).

<sub>Die Oberfläche ist echt (App 0.9.28, Integration 0.9.7), gezeigt mit Demo-Daten und [gemeinfreien Fotos](docs/images/CREDITS.md) als Kamerabildern.</sub>

## Funktionen

- 📷 **Übernimmt Kameras, die schon in Home Assistant sind** (Reolink-Integration, Generische Kamera/RTSP, ring-mqtt), ohne sie neu einzutragen.
- 🎥 **Aufnahme 1:1** (`-c copy`), keine CPU-Last durch Neu-Encodieren. Modi: nur Ereignisse (mit Vorlauf), dauerhaft, **bei Bedarf** (Ring/Akku-Kameras) oder aus.
- 🚨 **Alarmquellen:** Reolink-Kamera-KI (Person/Fahrzeug/Tier) und Bewegung, INSTAR-Alarmserver, eigene schlanke Bewegungserkennung, jeder Home-Assistant-Sensor über `alcedo_nvr.trigger`.
- 🧠 **Lokale KI-Prüfung:** Du beschreibst in Alltagssprache, was ein Alarm ist. Das Modell bewertet die Bilder und liefert einen kurzen Satz („Eine Person steht am Gartentor“).
- 🕒 **Zeitverlauf aller Kameras:** in der App und als **Dashboard-Karte** (24 h / 3 T / 7 T). Ein Klick spielt ab.
- ⏩ **Zeitraffer** aller Alarme eines Zeitraums, mit Kamera, Uhrzeit und KI-Beschreibung, auch automatisch nach pCloud.
- 📤 **Export:** lokal (z. B. als Sync-Ordner für pCloud Sync), SFTP (Hostschlüssel-Prüfung), FTPS, FTP.
- 🧹 **Speicherverwaltung:** Aufbewahrung in Tagen **und** maximale Plattenbelegung.
- 🔐 **Sicher:** API nur mit Zufallsschlüssel, Oberfläche nur über die Anmeldung von Home Assistant, Passwörter werden aus Logs entfernt, keine Cloud, keine Telemetrie.

## Installation

1. **Einstellungen → Apps → App-Store → ⋮ → Repositories** → `https://github.com/DASO203/alcedo-nvr` hinzufügen
2. **Alcedo NVR** installieren. Der erste Start baut das Image lokal und dauert ein paar Minuten.
3. Tab **Konfiguration**: Kameras eintragen (siehe unten) → **Starten**
4. Die **Integration** [Alcedo NVR](https://github.com/DASO203/alcedo-nvr-integration) über den Marketplace installieren. Home Assistant findet die App automatisch („Neues Gerät gefunden“).

### Speicher

Aufnahmen gehören auf eine große Platte bzw. ein NAS. In Home Assistant: **Einstellungen → System → Speicher → Netzwerkspeicher hinzufügen**, Verwendung **Medien**, z. B. Name `nvr` → `storage_path: /media/nvr/alcedo`. Den Ordner aus den Backups ausschließen.

## Kameras

**Kameras, die schon in Home Assistant sind** (Reolink-Integration, Generische Kamera/RTSP, ring-mqtt …), musst du nicht neu eintragen. Die Integration bietet sie beim Einrichten und später unter *Einstellungen → Geräte & Dienste → Entdeckt* an: „Neue Kamera Einfahrt gefunden, in Alcedo aufnehmen?“ → **Hinzufügen**.

Alternativ trägst du Kameras direkt in der App-Konfiguration ein:

```yaml
- name: Einfahrt
  host: 192.168.1.20
  username: admin
  password: geheim
  objects: person, vehicle
- name: Garten
  host: 192.168.1.21
  username: admin
  password: geheim
  detect: both
- name: Haustür Ring
  rtsp_main: rtsp://03cabcc9-ring-mqtt:8554/0123456789ab_live
```

**Reolink:** In der Kamera HTTPS (oder HTTP mit `use_https: false`) und RTSP aktivieren. Am besten einen eigenen Benutzer anlegen.

**INSTAR:** In der Kamera unter *Alarm → Alarmserver* eintragen:
- Server: IP von Home Assistant, Port `8765`
- Pfad: `/api/hook/instar/garten`
- Parameter `token`: API-Key (steht in der Alcedo-Oberfläche unter „Verbindung für die Integration“)
- „Alarmauslöser an Anfrage anhängen“ aktivieren

**Ring:** Ring bietet kein lokales RTSP. Die App **ring-mqtt** stellt pro Kamera einen RTSP-Stream bereit: `rtsp://<ring-mqtt-host>:8554/<geräte-id>_live`, genau abzulesen im Attribut *Stream Source* des *Info*-Sensors.

Laut ring-mqtt-Doku sollte man Ring nicht dauerhaft streamen. Ein laufender Stream **schaltet Rings eigene Bewegungserkennung ab**, und Ring beendet Streams nach etwa 10 Minuten. Alcedo öffnet den Ring-Stream deshalb **nur während eines Ereignisses**: Es nimmt nur dann auf, holt nur dann Bilder für die KI und zeigt sonst das letzte Bild. Es gibt dafür keinen Vorlauf. Ausgelöst wird über Home Assistant:

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.haustuer_motion
    to: "on"
actions:
  - action: alcedo_nvr.trigger
    data:
      entity_id: camera.haustuer_ring
      label: person
```

Alle Felder und Optionen stehen in der [DOCS.md](alcedo_nvr/DOCS.md). Die erscheint auch im App-Tab **Dokumentation**.

## Lokale KI

1. Einen Ollama-Server bereitstellen, z. B. als App aus einem Community-Repository oder Ollama auf einem anderen Rechner im Netz.
2. Ein **kleines Vision-Modell** laden, z. B. `qwen3.5:4b` (mit 16 GB RAM: `qwen3.5:9b`) oder `gemma4:e4b`.
3. In Alcedo:
   ```yaml
   llm_enabled: true
   llm_url: http://172.30.32.1:11434
   llm_model: qwen3.5:4b
   llm_prompt: "Alarm nur bei Personen oder fremden Fahrzeugen. Katzen, Vögel, Schatten, Regen und Scheinwerfer ignorieren."
   ```

Auf einem Mini-PC der N100-Klasse dauert eine Prüfung auf der CPU grob einige zehn Sekunden (Schätzung, abhängig von Modell, Bildanzahl und RAM). Der Alarm selbst kommt sofort, das KI-Urteil folgt. Antwortet die KI nicht, gilt der Alarm als **bestätigt** (sicherer Ausfallmodus). Neben Home Assistant und einem LLM sind **16 GB RAM** empfehlenswert.

## Zeitstrahl & Zeitraffer im Dashboard

Die Integration bringt die Karte **`custom:alcedo-timeline-card`** mit. Sie wird automatisch registriert, du musst keine Ressource hinzufügen:

```yaml
type: custom:alcedo-timeline-card
title: Kameras
hours: 24              # Startzeitraum
periods: [24, 72, 168] # Knöpfe: 24 h / 3 T / 7 T
show_rejected: true    # von der KI verworfene Ereignisse grau anzeigen
timelapse_speed: 4
```

- Eine Zeile pro Kamera: Aufnahmebalken, rote Alarme, graue verworfene, orange in Prüfung
- Klick auf einen Marker spielt den Clip ab, Klick auf den Balken spielt die Aufnahme ab dieser Zeit ab
- **Zeitraffer** erstellt ein Video aller Alarme im gewählten Zeitraum. Jeder Clip wird beschleunigt und mit Kamera, Uhrzeit und KI-Beschreibung beschriftet.

Wöchentlicher Zeitraffer nach pCloud:

```yaml
triggers:
  - trigger: time
    at: "06:00:00"
conditions:
  - condition: time
    weekday: mon
actions:
  - action: alcedo_nvr.create_timelapse
    data:
      hours: 168
    response_variable: tl
  - if: "{{ tl.path is not none }}"
    then:
      - action: pcloud_sync.upload_file
        data:
          path: "{{ tl.path }}"
          subfolder: alcedo/zeitraffer
```

## pCloud

Zwei Wege, beide mit [pCloud Sync](https://github.com/DASO203/pcloud-sync-unofficial):

1. **Direkt (empfohlen):** In der Alcedo-Integration unter **Konfigurieren** → „Nach pCloud hochladen: nur bestätigte Alarme“ wählen. Clip und Snapshot landen in `…/alcedo/<kamera>/`.
2. **Über den Export-Ordner:** `export_local_path` (Standard `/media/alcedo/export`) in pCloud Sync als überwachten Ordner eintragen, optional mit „lokal nach Upload löschen“.

## Lizenz

MIT – kein offizielles Produkt von Reolink, INSTAR, Ring, Ollama oder pCloud.
