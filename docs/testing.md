# Testen

Die Unit-Tests (`tests/`) arbeiten mit einem nachgebauten iCloud Drive. Sie
prüfen die Logik der Integration, aber nicht, ob Apple die Anfragen so
annimmt. Dafür gibt es den Test mit einer echten Home-Assistant-Instanz und
einem echten Apple Account weiter unten. Er ist nötig vor einem Release und
nach jedem Anheben der pyicloud-Version.

## Unit-Tests

Einrichtung und Aufruf stehen im README (Abschnitt „Tests“). Wichtig ist der
zweite Installationsschritt mit Home Assistants `package_constraints.txt`.
Ohne ihn brechen alle Tests schon beim Setup ab.

## pyicloud-Version anheben

Die Upload-Funktion nutzt interne Funktionen von pyicloud
(`DriveService._get_upload_contentws_url`, `_update_contentws`,
`_raise_if_error`). Deren Verhalten kann sich mit jeder Version ändern, auch
ohne dass die Tests es bemerken. Ein Beispiel: In 2026.12 hat pyicloud die
Übergabe des Upload-Tokens umgestellt, und alle Unit-Tests liefen trotzdem
grün. `manifest.json` begrenzt die Version deshalb genau auf die zuletzt
getestete.

Vor dem Anheben der Grenze:

1. Die neue Version in die `.venv` installieren, zusammen mit den Constraints:
   ```bash
   uv pip install --python .venv/bin/python \
     -c .venv/lib/python3.14/site-packages/homeassistant/package_constraints.txt \
     pyicloud==<neue Version>
   ```
2. Die Unit-Tests laufen lassen.
3. In der neuen Version `DriveService.send_file`,
   `_get_upload_contentws_url` und `_update_contentws` lesen. Dann mit
   `ICloudBackupClient._upload_streaming` in `api.py` vergleichen: Welche
   Parameter gibt `send_file` den Helfern mit, und was ändern die Helfer
   nebenbei?
4. Prüfen, ob `PyiCloudSession` weiterhin nur `request` überschreibt und keine
   eigenen Transport-Adapter einhängt (sonst greift der Standard-Timeout aus
   `api.install_default_timeout` nicht).
5. Den Test mit echtem Home Assistant unten durchführen.
6. Grenze in `manifest.json` und die Liste der getesteten Versionen im README
   anpassen.

Auch die Version, die Home Assistants offizielle Apple-iCloud-Integration
festlegt (`homeassistant/components/icloud/manifest.json`), muss im erlaubten
Bereich bleiben. Sonst lassen sich beide Integrationen nicht zusammen
installieren.

## Test mit echtem Home Assistant

Zuerst auf einer eigenen Test-Instanz testen, nicht auf dem produktiven
System. Mit Docker:

```bash
git switch <zu testender Branch>
mkdir -p ~/ha-test-config/custom_components

docker run -d --name ha-test -p 8123:8123 \
  -v ~/ha-test-config:/config \
  -v "$PWD/custom_components/icloud_backup":/config/custom_components/icloud_backup:ro \
  ghcr.io/home-assistant/home-assistant:stable
```

- Der Konfigurationsordner liegt außerhalb des Repositorys. Er enthält später
  die vertrauenswürdige iCloud-Sitzung und darf nicht ins Repository.
- `stable` durch eine feste Version ersetzen (z. B. `2026.2.3`), um genau die
  produktive Version zu testen.
- Nach einer Code-Änderung reicht `docker restart ha-test`.
- `http://localhost:8123` öffnen und das Onboarding durchklicken.
- Welche pyicloud-Version Home Assistant installiert hat:
  `docker exec ha-test pip show pyicloud`. Ohne die offizielle iCloud-Integration
  ist es die höchste erlaubte Version; mit ihr die dort festgelegte.

Debug-Logging in `~/ha-test-config/configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.icloud_backup: debug
    pyicloud: debug
```

Log verfolgen: `docker logs -f ha-test 2>&1 | grep -i icloud`. Das Log
enthält die Apple-ID und mit `pyicloud: debug` eventuell Tokens. Nicht
weitergeben und nicht einchecken.

### Testfälle

Den iCloud-Ordner (Standard: „Home Assistant Backups“) dabei in Finder oder
auf icloud.com offen haben.

| # | Test | So geht's | Erwartet |
|---|---|---|---|
| 1 | Einrichtung mit 2FA | Integration „iCloud Drive Backup“ hinzufügen, Apple-ID, Passwort und Code eingeben | Eintrag „iCloud Drive (…)“; Ordner in iCloud angelegt |
| 2 | Backup hochladen | Einstellungen → System → Backups: Speicherort „iCloud Drive“ aktivieren, Backup erstellen | Fortschritt bis 100 %; in iCloud genau eine `….tar` und eine `….metadata.json` |
| 3 | Liste | Backup-Übersicht neu laden | Backup erscheint beim Speicherort iCloud |
| 4 | Download | Backup herunterladen, Quelle iCloud | Datei vollständig, gleich groß wie in iCloud |
| 5 | Gleiches Backup erneut | Dasselbe Backup noch einmal an iCloud schicken, wenn die Oberfläche das anbietet | Log: „already in iCloud Drive, not uploading it again“; keine Datei „… 2“ in iCloud |
| 6 | Abbruch | Großes Backup starten, während des Uploads `docker restart ha-test` | Höchstens ein Archiv ohne Metadaten in iCloud, nicht in der Liste; das nächste Backup läuft normal |
| 7 | Löschen | Backup in Home Assistant löschen oder per Aufbewahrungsregel | Beide Dateien in iCloud weg (unter „Zuletzt gelöscht“ nachsehen) |
| 8 | Neu anmelden | `docker stop ha-test`, `~/ha-test-config/.storage/icloud_backup/` löschen, `docker start ha-test` | Reparatur-Meldung „Erneut anmelden“; mit Passwort und neuem Code geht es wieder |
| 9 | Wiederherstellen (optional) | In einer zweiten, frischen Test-Instanz das iCloud-Backup wiederherstellen | Die Instanz kommt mit ihren Einstellungen zurück |

Zu Test 5: Ob die Oberfläche einen erneuten Upload an denselben Speicherort
anbietet, hängt von der Home-Assistant-Version ab. Gibt es keinen Weg, den Test
auslassen. Die Unit-Tests decken diesen Fall ab.

Worauf außerdem achten:

- `ReadTimeout` oder `ConnectTimeout` im Log: Dann sind die Timeouts in
  `api.py` (`DEFAULT_TIMEOUT`, `UPLOAD_TIMEOUT`) zu knapp. Sie sind geschätzt,
  nicht gemessen.
- Einmal auch mit installierter offizieller iCloud-Integration testen. Dann
  läuft die dort festgelegte, ältere pyicloud-Version.
- Mit erweitertem Datenschutz (Advanced Data Protection) muss auf dem iPhone
  „Auf iCloud-Daten im Web zugreifen“ eingeschaltet sein. Sonst endet die
  Einrichtung mit „iCloud Drive ist nicht erreichbar“.

### Aufräumen

```bash
docker rm -f ha-test
rm -rf ~/ha-test-config
```

Die Testdateien in iCloud von Hand löschen (und aus „Zuletzt gelöscht“).

## Auf dem produktiven System

Erst wenn die Test-Instanz sauber läuft:

- Manuell: `custom_components/icloud_backup` vom getesteten Stand nach
  `/config/custom_components/` kopieren (Samba- oder SSH-Add-on) und Home
  Assistant neu starten.
- Über HACS nach Merge und Push. Welchen Stand HACS installiert, hängt davon ab,
  ob es Releases gibt. Für eine definierte Version ein Git-Tag bzw. ein
  GitHub-Release anlegen.
