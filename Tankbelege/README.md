# Tankbelege → Excel

Lokale Windows-Desktop-App (Python/Tkinter), die gescannte Tankbelege aus `Belege/` liest und als neue
Zeilen in eine Kopie der Excel-Vorlage einträgt, je Monat in einen eigenen Reiter.

## Monats-Reiter

Jeder Beleg kommt in den Reiter seines Monats (`2026-01`, `2026-02`, …). Fehlt der Reiter, legt die App ihn als
Kopie von „Eintragungen“ an (Kopfzeile, Spaltenbreiten, Formate, Formeln für Kfz/Fahrer, Spalte H „Beleg (PDF öffnen)“, Spalte I mit gelber
Markierung) mit eigener Tabelle `Tankbelege_2026_01`; die Reiter stehen nach Monat sortiert. Gibt es den Reiter
schon, werden neue Belege unten angehängt. „Eintragungen“ enthält nur noch Belege ohne erkanntes Datum; sie stehen
gelb in der offenen Prüf-Liste. Sobald ein Datum eingetragen ist (im Prüf-Fenster oder direkt in Excel), zieht die
Zeile beim nächsten Speichern in den passenden Reiter um, ebenso eine Zeile, deren Datum auf einen anderen Monat
geändert wurde. Beim ersten Import in eine ältere Datei ziehen so alle vorhandenen Zeilen mit Datum aus
„Eintragungen“ in die Monats-Reiter. Vor jedem Eintrag prüft die App alle Reiter auf denselben Beleg (Datum, Betrag
und Endziffer bzw. Menge); Duplikate werden nicht eingetragen, das Prüfprotokoll nennt Reiter und Zeile des
vorhandenen Eintrags. Ist die Datei in Excel geöffnet, kann das Prüf-Fenster eine Zeile nicht in einen anderen
Reiter verschieben und bittet darum, Excel zu schließen. Hat ein Reiter Excel-Kommentare, bleiben seine Zeilen
stehen (Hinweis im Prüfprotokoll), damit die Kommentare nicht an einem anderen Beleg landen.

## Start

* **EXE:** `Tankbelege.exe` (aus `build_exe.bat` oder dem GitHub-Actions-Artefakt *Tankbelege-Windows*)
  neben den Ordner `Belege` legen und starten.
* **Python:** `start.bat` doppelklicken – legt beim ersten Start `.venv` an und installiert die Pakete
  aus `requirements.txt` (Python 3.10+ nötig).
* **Kommandozeile:** `python tankbelege_app.py --cli --vorlage "Tanken_neu - Kopie.xlsx" --belege Belege --ziel Tanken_2026_11.xlsx [--ki openrouter --modell ... --api-key ...]`
  (ohne `--ki` gilt der in der Oberfläche gespeicherte Anbieter; Key alternativ über `TANKBELEGE_API_KEY`)

Voraussetzung für Bild-Scans: Tesseract unter `C:\Program Files\Tesseract-OCR\tesseract.exe`
(am besten mit Sprachpaket *Deutsch*; anderer Pfad über Umgebungsvariable `TESSERACT_CMD`).

Die Excel-Vorlage `Tanken_neu - Kopie.xlsx` ist fest hinterlegt und wird in der Oberfläche nicht mehr
ausgewählt. Die App nimmt zuerst die Vorlage im Programmordner (beim Setup `C:\Program Files\Tankbelege`)
und sonst die in die EXE eingebettete Kopie. Eine andere Vorlage geht nur noch per Kommandozeile mit
`--vorlage`.

## Ordner

Neben der Ziel-Datei legt die App beim Start und bei jeder Auswahl einer Ziel-Datei die Ordner
`01_Offen_fuer_App` und `02_Durchgelaufen` an. Der Belege-Ordner steht dann auf `01_Offen_fuer_App`, und der
Auswahldialog öffnet dort. Nach einem Import aus `01_Offen_fuer_App` verschiebt die App jede gelesene Belegdatei
(PDF oder Bild) nach `02_Durchgelaufen`, erst nachdem die Excel-Datei gespeichert ist. Gibt es dort schon eine Datei
mit demselben Namen, bekommt die neue einen Zeitstempel (`Beleg_20261129_1055.pdf`). Dateien mit Lesefehlern oder
einer nicht übernommenen Seite bleiben
liegen. Die offene Prüf-Liste merkt sich den neuen Pfad. Aus anderen Belege-Ordnern wird nichts verschoben.
**„Alle Dateien in 01_Offen_fuer_App verarbeiten“** verarbeitet mit einem Klick alle PDFs und Bildscans aus
`01_Offen_fuer_App` neben der Ziel-Datei und verschiebt sie danach wie oben nach `02_Durchgelaufen`.

**Sicherung:** Vor jedem Schreiben in eine bestehende Excel-Datei (Import und Prüf-Fenster) legt die App eine Kopie
mit Zeitstempel in `04_Backup` neben der Datei ab (`Tanken_2026_20261129_141502.xlsx`). Je Excel-Datei bleiben die
letzten 10 Sicherungen, ältere werden gelöscht. Ist keine Sicherung möglich, wird nichts geändert.

## Ablauf

1. Jede PDF-Seite bzw. jedes Bild (PDF/PNG/JPG/TIF) ist ein Beleg. Text kommt aus dem PDF-Textlayer
   (PyMuPDF), sonst per Tesseract mit mehreren Bildaufbereitungen; je Feld entscheidet die Mehrheit.
2. Das Kennzeichen wird gegen „Liste KfZ_Fahrer“ abgeglichen, mit OCR-Toleranz
   (`GE EL 5456` → `545E`, `GF FL 170` → `170`, `1O03` → `1003`).
   Steht ein Fahrzeug noch nicht in der Liste, wird es am Ende von „Liste KfZ_Fahrer“ angelegt
   (Endziffer, Kennzeichen falls erkannt, Fahrer „Neu“; beim Anhängen mit Kennzeichen/Fahrer aus der festen
   Vorlage, falls es dort steht). Die SVERWEIS-Bereiche in B/C werden bei Bedarf erweitert; das
   Prüfprotokoll vermerkt die Neuanlage.
3. Jede Position eines Belegs bekommt ihre eigene Zeile `Endziffer | Datum | Liter-Spalte | Preis | km` mit
   ihrem Einzelpreis – nie die Gesamtsumme. Oben steht die Hauptzeile (Kraftstoff mit Liter bzw. kg, auch
   CNG/LPG/Autogas, und dem Kraftstoffbetrag), direkt darunter je Zusatzposition eine Zeile mit derselben
   Endziffer, demselben Datum und Kilometerstand:
   - Gas neben Sprit: nur die Mengenzahl in kg (z. B. `3`); nur Gas getankt: Gas ist die Hauptzeile;
   - alles andere (Wäsche, Pflege, AdBlue, Öl, Shop, ein keiner Art zuordenbarer Restbetrag …): `Wäsche`.
   Ohne Tankung steht auch in der Hauptzeile `Wäsche`. Wäsche mit 0,00 € zählt nicht. Alle Zeilen eines Belegs landen zusammen im Monats-Reiter.
   Ob ein Beleg schon in der Datei steht, entscheidet die Hauptzeile; eine gleich teure Wäsche auf einem
   anderen Beleg gilt nicht als Duplikat. Belege, die eine Vorversion als eine Zeile mit der Gesamtsumme
   eingetragen hat, werden nicht noch einmal gebucht. Zusatzzeilen sind nur gelb, wenn Endziffer oder Datum
   des ganzen Belegs fehlen.
4. Optional ergänzt eine KI fehlende oder unsichere Felder. Auswahl in der Oberfläche: Aus (nur OCR),
   Ollama (lokal), OpenRouter (Standard `anthropic/claude-haiku-5.5`), OpenAI, Gemini oder Anthropic direkt.
   Mit „Seitenbild senden“ bekommt ein Vision-Modell das Belegbild, der OCR-Text geht als Hilfe mit.
   Anbieter, Modell und API-Key werden in `%APPDATA%\Tankbelege\einstellungen.json` gespeichert,
   der Key per Windows-DPAPI an das Benutzerkonto gebunden verschlüsselt.
5. Bereits vorhandene Einträge (Endziffer, Datum, Liter, Preis) werden übersprungen.

## Excel-Regeln

Die Vorlage wird nie überschrieben. Gibt es die Ziel-Datei noch nicht, entsteht eine neue `.xlsx` aus der
Vorlage; Blätter, Spalten, Design und Zeile 2 bleiben unverändert, B/C erhalten die VLOOKUP-Formeln aus
Zeile 2, neue Zeilen beginnen ab Zeile 3. Existiert die Ziel-Datei bereits, werden neue Einträge unter der
letzten belegten Zeile angehängt; Einträge, die dort schon stehen, werden übersprungen.
Hinweise und Fehler stehen in `<Ziel>_pruefung.txt` (beim Anhängen wird das Protokoll ergänzt).
Fehlt bei einem Beleg ein Feld oder ist es unsicher gelesen (Endziffer, Datum, Liter, Preis, Kilometerstand),
wird die Zeile mit allem Erkannten trotzdem eingetragen. In der letzten Spalte I („Prüfhinweis“) steht dann
(„Prüfhinweis“) z. B. `* Bitte prüfen/vervollständigen: Handschrift/km unsicher (Beleg.pdf, Seite 1)`, und die
Zeile ist hellgelb markiert. Die Markierung verschwindet, sobald der Hinweis in Spalte I gelöscht wird.
**Beleg (PDF öffnen):** Jede Belegseite wird als eigenes PDF in `Belege_PDF\` neben der Ziel-Datei abgelegt
(z. B. `Belege_05_2026_S06.pdf`). Spalte H jeder Zeile – auch ohne Prüfhinweis – enthält
`=HYPERLINK("Belege_PDF/Belege_05_2026_S06.pdf";"05.2026 – Seite 6")`. Der Link ist relativ: Excel-Datei und
`Belege_PDF` müssen im selben Ordner liegen (aus einer Mail oder einem Temp-Ordner geöffnet funktioniert er nicht).
Ältere Dateien mit dem Prüfhinweis in H bekommen beim nächsten Speichern die neue Spalte H, der Prüfhinweis rückt
nach I.
**KI-Anfragen** (OpenRouter, OpenAI, Gemini, Anthropic) haben je Versuch 60 s Frist (lokales Ollama 180 s). Nach
einem Fehler oder Timeout fragt die App einmal erneut und zuletzt nur mit dem OCR-Text ohne Seitenbild; bei
falschem API-Key wird nicht wiederholt. Danach geht der Lauf ohne KI weiter.
Unnötige gelbe Markierungen vermeidet die App so:
- **Literpreis-Probe:** Ergibt `Preis / Liter` einen Literpreis von 1,35–2,55 € mit einer 9 an der dritten
  Nachkommastelle (z. B. 1,799), gelten Liter und Preis als bestätigt; „Liter/Preis unsicher“ entfällt.
- **KM-Verlauf:** Fehlt die Endziffer (oder ist sie unbekannt), passt der Kilometerstand aber eindeutig
  (± 1.500 km, zeitlich plausibel) zum Verlauf genau eines Fahrzeugs aus Ziel-Datei und Import, wird dessen
  Endziffer eingetragen. Das steht im Prüfprotokoll; gelb wird die Zeile nur, wenn noch etwas anderes unsicher ist.
- **Shop-Rest:** Geht der Kraftstoff rechnerisch auf, steht ein übriger Betrag (Kaffee, Snacks …) als
  „X,XX € Shop-/Restbetrag nicht zugeordnet“ nur im Prüfprotokoll. Ist die gelesene Summe nur eine Teilsumme
  der Positionen (z. B. Kraftstoff ohne Wäsche), gibt es kein „Positionen übersteigen die Summe“.
- **Datum mit Schrägstrich:** `28/11/2026` oder `28/11/26` wird als 28.11.2026 eingetragen, ohne Prüfhinweis;
  auch wenn die OCR die Schrägstriche als „1“ oder „l“ liest (`28111126 10:12`).
- **Tankkarte:** Ist der Beleg mit einer Tankkarte bezahlt (DKV, UTA, Shell Card, Aral Card, Routex …), sind
  fehlender Kilometerstand und fehlende Endziffer normal und ergeben keinen Prüfhinweis (nur Prüfprotokoll).
- **Duplikat ohne Endziffer:** Stimmen Datum, Liter und Preis exakt überein und fehlt bei einem Eintrag die
  Endziffer, bleibt der vollständigere: In einer vorhandenen Zeile ohne Endziffer werden Endziffer und km ergänzt
  und der Prüfhinweis entfernt, statt eine zweite Zeile anzuhängen.
**Prüfen ohne PDF-Fenster:** Zu jeder gelben Zeile speichert die App die Belegseite als zugeschnittenes Bild
(200 dpi, ohne weiße Ränder) in `Belege_Vorschau\` neben der Ziel-Datei. Der Prüfhinweis in Spalte I ist ein
Link darauf (`=HYPERLINK("Belege_Vorschau/<Datei>_S<Seite>.png"; "* Bitte prüfen …")`); ein Klick öffnet nur das
kleine Bild. Der Knopf **„Gelbe Belege korrigieren (N offen)“** öffnet ein schmales Fenster (immer im Vordergrund, rechts am
Bildschirmrand) mit dem Beleg (Mausrad: Zoom, rechte Maustaste: verschieben, „90° drehen“ für quer liegende Scans) und den Feldern Endziffer, Datum,
Liter, Preis und Kilometerstand. Unsichere Felder sind im Beleg farbig umrahmt und beschriftet (z. B. „Preis?“);
die Position stammt aus den OCR-Wortkoordinaten bzw. aus den Koordinaten, die eine Vision-KI mitliefert, und
liegt als `.json` neben dem Bild. Beim Öffnen und beim Klick in ein unsicheres Feld zoomt das Fenster auf diese
Stelle; dazu gibt es „+“, „−“ und „Markierte Stelle“. Fehlt ein Feld ganz, steht nur oben ein Hinweis ohne Rahmen.
**Markieren & Zuordnen:** Mit der linken Maustaste einen Rahmen um einen Wert im Beleg ziehen; beim Loslassen
erscheint am Rahmen ein Menü (Endziffer, Datum, Liter, Preis / Summe, Kilometerstand). Die App liest dann nur diesen
Ausschnitt per OCR, bereinigt den Wert passend zum Feld (z. B. `28/11/26` → `28.11.2026`, `GE EL 545E` → `545E`)
und trägt ihn in das Eingabefeld ein.
**Art, Monat, fertige Belege:** Unter „Art“ wählst du Kraftstoff, Wäsche (Liter-Spalte wird `Wäsche`) oder Gas
(das Feld heißt dann „Gas (kg)“, einzutragen ist nur die Zahl). Oben wählst du einen Monat (`YYYY-MM`, „ohne
Datum“ oder „Alle“). Mit „auch fertige (graue) Belege“ zeigt das Fenster auch Belege ohne Prüfhinweis samt
Original-PDF; die App merkt sich dafür Datei und Seite jeder Zeile in `Belege_Vorschau\belege_index.json`
(für Belege ab dieser Version). Der Knopf ist aktiv, sobald die Ziel-Datei existiert; ebenso „Ergebnis öffnen“.
**„Speichern & Nächster“** schreibt die Werte in die Zeile, löscht den
Prüfhinweis (damit verschwindet die gelbe Markierung) und lädt den nächsten gelben Beleg. Ist die Ziel-Datei
dabei in Excel geöffnet, ändert die App die Zeile direkt im offenen Excel und speichert dort (Windows); sonst
schreibt sie in die Datei.
**„◀ Zurück“** geht einen oder mehrere Schritte zu den in dieser Sitzung gespeicherten oder übersprungenen Belegen
zurück, mit Bild, Markierungen und den zuletzt gespeicherten Werten. Erneutes Speichern ändert dieselbe Excel-Zeile,
es entsteht keine zweite. Beim ersten Beleg der Sitzung ist der Knopf ausgegraut.
**Tastatur:** `Enter` = Speichern & Nächster, `Pfeil links` = Zurück (in einem Eingabefeld bewegt er den Cursor,
dort `Alt`+`Pfeil links`), `Esc` = Überspringen. Markieren & Zuordnen funktioniert auch im gedrehten Bild.
**Offene Liste über alle Stapel:** Jeder Import ergänzt die Datei `offene_pruefungen.json` im Einstellungsordner
(`%APPDATA%\Tankbelege\`) um seine gelben Belege – mit Ziel-Datei und Zeile, PDF-Pfad und Seite, erkannten Werten,
Prüfhinweis und Markierungen. Ältere Einträge bleiben erhalten, auch aus anderen Ziel-Dateien und nach einem Neustart.
Der Knopf zeigt die Gesamtzahl und öffnet alle offenen Belege nacheinander; jeder wird in seine eigene Ziel-Datei
und Zeile gespeichert und danach aus der Liste entfernt. „Überspringen“ lässt ihn in der Liste. Hat man eine
Zeile direkt in Excel korrigiert oder die Tabelle sortiert, gleicht die App das beim Öffnen ab. „Liste leeren“
verwirft alle Einträge (z. B. alte Tests); die Prüfhinweise in Excel bleiben dabei stehen. Gelbe Zeilen aus
Importen vor dieser Version übernimmt die App einmalig, sobald die Ziel-Datei eingestellt ist.
Während eines Imports liegt neben der Ziel-Datei eine Sperrdatei `<Ziel>.xlsx.lock`. Ein zweiter Import in
dieselbe Datei bricht dann mit einem Hinweis ab, statt Einträge zu überschreiben. Eine von einem abgestürzten
Import liegen gebliebene Sperre wird nach 10 Minuten ohne Lebenszeichen automatisch entfernt.
Ist die Ziel-Datei in Excel oder LibreOffice geöffnet, bricht der Import vor dem Lesen und noch einmal vor dem
Schreiben mit einem Hinweis ab; die Datei wird über eine temporäre Kopie ersetzt und nie halb geschrieben.

## Tests

`python -m pytest tests`

## Windows-Installer (Inno Setup)

`build_setup.bat` baut die App und daraus mit [Inno Setup 6](https://jrsoftware.org/isdl.php) `Output\Tankbelege-Setup.exe`
(Skript: `installer.iss`). Liegt Tesseract unter `C:\Program Files\Tesseract-OCR`, wird es inklusive Sprachdaten mitgeliefert.
Das Setup installiert nach `C:\Program Files\Tankbelege` und legt Startmenü- sowie optional eine Desktop-Verknüpfung an.
Die installierte App nutzt `Dokumente\Tankbelege` für Belege (Unterordner `Belege`) und Ergebnisse; die Vorlage bleibt
schreibgeschützt im Programmordner. GitHub Actions baut das Setup als Download `Tankbelege-Setup`.
