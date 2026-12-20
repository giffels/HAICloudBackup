<p align="center">
  <img src="assets/logo.png" alt="HAICloud Backup logo: a shark jumping through a cloud with a backup arrow" width="200">
</p>

# iCloud Drive Backup für Home Assistant

Custom Integration, die **iCloud Drive als Backup-Speicherort** in Home Assistant bereitstellt. Sie funktioniert wie die offiziellen Integrationen für Google Drive, OneDrive oder WebDAV: Nach der Einrichtung erscheint „iCloud Drive“ unter *Einstellungen → System → Backups → Speicherorte* und kann für automatische Backups aktiviert werden.

> **Inoffiziell.** Apple bietet keine öffentliche iCloud-Drive-Schnittstelle. Die Integration nutzt die Bibliothek [pyicloud](https://github.com/picklepete/pyicloud), die die Web-Schnittstelle von icloud.com verwendet. Das ist dieselbe Bibliothek, die auch die offizielle „Apple iCloud“-Integration nutzt. Wenn Apple etwas ändert, kann sie vorübergehend nicht mehr funktionieren. Verlass dich daher nicht ausschließlich auf iCloud als einzigen Backup-Ort.

## Voraussetzungen

- Home Assistant 2025.3 oder neuer, getestet mit 2026.2 (jede Installationsart)
- Apple Account mit Zwei-Faktor-Authentifizierung und aktiviertem iCloud Drive
- Wenn **Erweiterter Datenschutz** (Advanced Data Protection) aktiv ist, muss auf dem iPhone *Einstellungen → [Name] → iCloud → Auf iCloud-Daten im Web zugreifen* eingeschaltet sein. Sonst ist iCloud Drive für die Integration nicht erreichbar.
- Genug freier iCloud-Speicher (Backups sind oft mehrere hundert MB groß)

## Installation

### Über HACS (benutzerdefiniertes Repository)
1. HACS → ⋮ → *Benutzerdefinierte Repositories* → `https://github.com/giffels/HAICloudBackup` eintragen, Typ *Integration*.
2. „iCloud Drive Backup“ installieren und Home Assistant neu starten.

### Manuell
1. Den Ordner `custom_components/icloud_backup` nach `/config/custom_components/icloud_backup` kopieren (z. B. mit dem Add-on „File editor“, „Samba share“ oder „Advanced SSH“).
2. Home Assistant neu starten.

## Einrichtung

1. *Einstellungen → Geräte & Dienste → Integration hinzufügen → „iCloud Drive Backup“*.
2. Apple-Account-E-Mail, Passwort und den Ordnernamen eingeben (Standard: `Home Assistant Backups`).
3. Den 6-stelligen Code eingeben, den Apple auf deinem iPhone, iPad oder Mac anzeigt.
4. *Einstellungen → System → Backups → Backup-Einstellungen*: unter *Speicherorte* „iCloud Drive (…)“ einschalten.

Die Backups landen als `…tar` plus eine kleine `…metadata.json` im gewählten Ordner. Die Metadaten-Datei braucht Home Assistant, um die Backups aufzulisten und wiederherzustellen. Lösch sie also nicht.

## Gut zu wissen

- **Neuer Code nötig:** Apple lässt vertrauenswürdige Web-Sitzungen nach einigen Wochen bis Monaten ablaufen. Dann erscheint in Home Assistant eine Reparatur-Meldung „Erneut anmelden“. Passwort und neuen Code eingeben, fertig. Bis dahin schlagen Uploads nach iCloud fehl, lokale Backups laufen aber weiter.
- **Zwischenspeicher:** Vor dem Upload schreibt die Integration das Backup in eine temporäre Datei, weil Apple die genaue Größe vorab braucht. Kurzzeitig wird also zusätzlicher Speicherplatz in Größe eines Backups benötigt, und zwar in `/config/tmp_backups` (derselbe Ordner, den Home Assistant für seine eigenen temporären Backups nutzt, nicht `/tmp`). Reste nach einem Absturz werden beim nächsten Start nach 24 Stunden entfernt.
- **Speicherbedarf beim Upload:** Die Datei wird gestreamt und nicht komplett in den Arbeitsspeicher geladen. Damit geht das auch auf einem Raspberry Pi.
- **Verschlüsselung:** Home Assistant verschlüsselt Backups standardmäßig. Bewahre den Notfall-Schlüssel (Emergency Kit) gut auf.
- **Gelöschte Backups:** Was Home Assistant wegen der Aufbewahrungsregel löscht, wird auch in iCloud Drive gelöscht. Schau beim ersten Mal unter „Zuletzt gelöscht“ nach, ob es dort noch Speicher belegt.
- Die Sitzungsdaten liegen in `/config/.storage/icloud_backup/`.

## Fehlersuche

Debug-Logging in `configuration.yaml` einschalten:

```yaml
logger:
  logs:
    custom_components.icloud_backup: debug
    pyicloud: debug
```

## Tests

Den vollständigen Testplan, auch mit echtem Home Assistant und Apple Account, und die Schritte zum Anheben der pyicloud-Version beschreibt [docs/testing.md](docs/testing.md).

Die Integration ist mit pyicloud 2.7.0 (die Version, die die offizielle Apple-iCloud-Integration festlegt), 2026.10.1 und 2026.12.4 getestet. Die Upload-Funktion nutzt interne Funktionen von pyicloud, deren Verhalten sich auch ohne neue Hauptversion ändert (2026.12 hat etwa die Übergabe des Upload-Tokens umgestellt). pyicloud erscheint fast monatlich und mit Datum als Versionsnummer; deshalb begrenzt `manifest.json` die Version genau auf die zuletzt getestete. Vor dem Anheben der Grenze mit der neuen Version die Tests laufen lassen und die Signaturen von `DriveService._get_upload_contentws_url`, `_update_contentws` und `send_file` mit `api.py` vergleichen. Die Tests allein reichen dafür nicht, weil sie mit einem nachgebauten iCloud Drive arbeiten.

```bash
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python pytest-homeassistant-custom-component pyicloud
# Mit den von Home Assistant festgelegten Versionen neu installieren:
uv pip install --python .venv/bin/python \
  -c .venv/lib/python3.14/site-packages/homeassistant/package_constraints.txt \
  pytest-homeassistant-custom-component pyicloud
.venv/bin/pytest tests
```

Der zweite Installationsschritt ist nötig: `pytest-homeassistant-custom-component` legt eine Home-Assistant-Version fest, aber nicht deren übrige Abhängigkeiten. Ohne die Constraints aus `package_constraints.txt` landen zu neue Pakete in der Umgebung (z. B. `habluetooth`), und alle Tests brechen schon beim Setup ab.

Home Assistant gibt die Python-Version vor; nimm die, die die installierte Home-Assistant-Version verlangt (derzeit 3.14).
