"""Hängt Zeilen an "Tabelle6" an, ohne Aufbau oder Design der Vorlage zu verändern.

Die .xlsx wird auf XML-Ebene bearbeitet: Alle Teile der Vorlage werden unverändert
übernommen, nur Zeilen, Tabellenbereich und die zugehörigen Verweise werden ergänzt.
"""
from __future__ import annotations

import posixpath
import re
import shutil
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import openpyxl

from belege_core import Fahrzeug, FahrzeugListe

SHEET_LISTE = "Liste KfZ_Fahrer"
SHEET_EINTRAG = "Eintragungen"
TABELLE = "Tabelle6"
SPALTEN = ["Endziffer", "Kfz", "Fahrer", "Datum", "Liter", "Preis", "Kilometerstand"]
WAESCHE = "Wäsche"
ERSTE_DATENZEILE = 3
PRUEF_TITEL = "Prüfhinweis"
LINK_TITEL = "Beleg (PDF öffnen)"  # Spalte H: Link auf das Einzel-PDF der Belegseite; Prüfhinweis in I
PRUEF_FORMEL = 'LEFT($I3,1)="*"'
PRUEF_FORMEL_ALT = 'LEFT($H3,1)="*"'
PRUEF_FARBE = "FFFFF2CC"  # hellgelb
# Elemente, die im Arbeitsblatt-XML nach <conditionalFormatting> stehen müssen
NACH_BEDINGT = ("dataValidations", "hyperlinks", "printOptions", "pageMargins", "pageSetup", "headerFooter",
                "rowBreaks", "colBreaks", "customProperties", "cellWatches", "ignoredErrors", "smartTags",
                "drawing", "legacyDrawing", "legacyDrawingHF", "picture", "oleObjects", "controls",
                "webPublishItems", "tableParts", "extLst")

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}
MONAT_RE = re.compile(r"\d{4}-\d{2}")
REL_TYP = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT_SHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
CT_TABLE = "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml"
ROW_RE = re.compile(r'<row r="(\d+)"[^>]*?(?:/>|>.*?</row>)', re.S)
CELL_RE = re.compile(r'<c r="([A-Z]+)(\d+)"([^>]*?)(?:/>|>(.*?)</c>)', re.S)


class VorlagenFehler(Exception):
    pass


BACKUP_ORDNER, BACKUP_ANZAHL = "04_Backup", 10


def sicherung_anlegen(ziel: Path, anzahl: int = BACKUP_ANZAHL) -> Path | None:
    """Vor dem Schreiben: Kopie von ziel mit Zeitstempel in „04_Backup“ neben der Datei; je Datei bleiben die
    letzten `anzahl` Sicherungen. Fehlt ziel noch, gibt es nichts zu sichern."""
    ziel = Path(ziel)
    if not ziel.is_file():
        return None
    ordner = ziel.parent / BACKUP_ORDNER
    try:
        ordner.mkdir(exist_ok=True)
        stempel = datetime.now().strftime("%Y%m%d_%H%M%S")
        kopie, i = ordner / f"{ziel.stem}_{stempel}{ziel.suffix}", 2
        while kopie.exists():
            kopie, i = ordner / f"{ziel.stem}_{stempel}_{i}{ziel.suffix}", i + 1
        shutil.copy2(ziel, kopie)
        muster = re.compile(re.escape(ziel.stem) + r"_\d{8}_\d{6}(_\d+)?" + re.escape(ziel.suffix) + "$", re.I)
        alte = sorted((p for p in ordner.iterdir() if muster.match(p.name)), key=lambda p: p.name)
        for p in alte[:-anzahl] if anzahl > 0 else alte:
            p.unlink(missing_ok=True)
        return kopie
    except OSError as exc:
        raise VorlagenFehler(f"Sicherungskopie in {ordner} nicht möglich: {exc} – nichts geändert.") from None


@dataclass
class Zeile:
    endziffer: object  # None = nicht erkannt
    datum: date | None
    liter: object  # float, "Wäsche" o. Ä. oder None (nicht erkannt)
    preis: float | None
    kilometerstand: int | None = None
    quelle: str = ""
    pruefhinweis: str = ""  # Spalte I, z. B. "* Bitte prüfen/vervollständigen: ..."
    vorschau: str = ""  # relativer Link auf den Bildausschnitt, z. B. "Belege_Vorschau/Scan_S1.png"
    zusatz: bool = False  # Zusatzposition (Wäsche, Gas, …) unter der Hauptzeile desselben Belegs
    pdf: str = ""  # relativer Link auf das Einzel-PDF der Seite, z. B. "Belege_PDF/Belege_05_2026_S06.pdf"
    pdf_text: str = ""  # angezeigter Text des Links, z. B. "05.2026 – Seite 6"

    def key(self):
        liter = self.liter if self.liter is None or isinstance(self.liter, str) else round(float(self.liter), 2)
        preis = None if self.preis is None else round(float(self.preis), 2)
        return ("" if self.endziffer is None else str(self.endziffer).upper(), self.datum, liter, preis)


@dataclass
class Blatt:
    name: str
    sheet_part: str
    table_part: str
    sheet_id: str
    tabelle: str


@dataclass
class _Umzug:
    """Vorhandene Zeile, die in einen anderen Reiter umzieht (Formeln bekommen dessen Tabellennamen)."""
    xml: str
    alt_tab: str
    neu_tab: str

    def zeile(self, n: int) -> str:
        return re.sub(rf"(?<![\w.]){re.escape(self.alt_tab)}\[", f"{self.neu_tab}[", _nummer(self.xml, n))


def monat(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _zeilen_datum(row_xml: str) -> date | None:
    """Datum in Spalte D (Excel-Seriennummer); Text oder leer: None."""
    m = next((m for m in CELL_RE.finditer(row_xml) if m.group(1) == "D"), None)
    if m is None or re.search(r'\st="(?!n")', m.group(3)):
        return None
    v = re.search(r"<v>([\d.]+)</v>", m.group(4) or "")
    try:
        return date(1899, 12, 30) + timedelta(days=int(float(v.group(1)))) if v else None
    except (ValueError, OverflowError):
        return None


def _datum_leer(row_xml: str) -> bool:
    m = next((m for m in CELL_RE.finditer(row_xml) if m.group(1) == "D"), None)
    return m is None or not re.search(r"<v>|<is>", m.group(4) or "")


def _zeilen_entfernen(sheet: str, raus: list) -> tuple[str, dict[int, int]]:
    """Zeilen entfernen und die folgenden Datenzeilen lückenlos nachrücken lassen. Ergebnis: (XML, {alt: neu})."""
    weg = {m.start() for m in raus}
    neu_nr, versatz = {}, 0
    teile, pos = [], 0
    for m in ROW_RE.finditer(sheet):
        n = int(m.group(1))
        teile.append(sheet[pos:m.start()])
        pos = m.end()
        if m.start() in weg:
            versatz += 1
            continue
        if n >= ERSTE_DATENZEILE and versatz:
            neu_nr[n] = n - versatz
            teile.append(_nummer(m.group(0), n - versatz))
        else:
            teile.append(m.group(0))
    teile.append(sheet[pos:])
    return "".join(teile), neu_nr


def _nummer(row_xml: str, n: int) -> str:
    x = re.sub(r'^<row r="\d+"', f'<row r="{n}"', row_xml)
    return re.sub(r'(<c r="[A-Z]+)\d+"', rf'\g<1>{n}"', x)


def _excel_serial(d: date) -> int:
    return (d - date(1899, 12, 30)).days


def _num(v) -> str:
    if isinstance(v, int) or (isinstance(v, float) and v.is_integer() and abs(v) > 1000):
        return str(int(v))
    return repr(round(float(v), 2))


class ExcelVorlage:
    def __init__(self, path: Path):
        self.path = Path(path)
        with zipfile.ZipFile(self.path) as z:
            self.infos = z.infolist()
            self.parts = {i.filename: z.read(i.filename) for i in self.infos}
        self._locate()
        self._spalte_h_einfuegen()
        self._read_values()

    def _spalte_h_einfuegen(self):
        """Ältere Dateien mit dem Prüfhinweis in H: ab H eine Spalte einfügen, H wird „Beleg (PDF öffnen)“."""
        for b in getattr(self, "blaetter", {}).values():
            table = self.parts[b.table_part].decode("utf-8")
            cols = re.findall(r'<tableColumn\b[^>]*?\sname="([^"]*)"', table)
            if cols != SPALTEN + [PRUEF_TITEL]:
                continue
            ids = [int(i) for i in re.findall(r'<tableColumn\b[^>]*?\sid="(\d+)"', table)]
            link = f'<tableColumn id="{max(ids) + 1}" name="{LINK_TITEL}"/>'
            table = re.sub(r'(<tableColumn\b[^>]*?\sname="' + PRUEF_TITEL + '")', link + r"\1", table, 1)
            table = re.sub(r'(<tableColumns\b[^>]*?count=")(\d+)"', lambda m: f'{m.group(1)}{int(m.group(2)) + 1}"',
                           table, 1)
            table = re.sub(r'(<filterColumn\b[^>]*?\scolId=")(\d+)"',  # Filter auf dem Prüfhinweis (0-basiert)
                           lambda m: f'{m.group(1)}{int(m.group(2)) + (int(m.group(2)) >= 7)}"', table)
            table = _spalten_verschieben(table, 8)  # Bereich der Tabelle, des Filters und der Sortierung
            self.parts[b.table_part] = table.encode("utf-8")
            sheet = self.parts[b.sheet_part].decode("utf-8")
            sheet = _spalten_verschieben(sheet, 8)
            kopf = ROW_RE.search(sheet)
            if kopf and kopf.group(1) == "1":
                i1 = next((m for m in CELL_RE.finditer(kopf.group(0)) if m.group(1) == "I"), None)
                stil = (re.search(r'\ss="\d+"', i1.group(3)) or [""])[0] if i1 else ""
                h1 = f'<c r="H1"{stil} t="inlineStr"><is><t>{escape(LINK_TITEL)}</t></is></c>'
                zeile = kopf.group(0).replace(i1.group(0), h1 + i1.group(0), 1) if i1 else kopf.group(0)
                sheet = sheet[:kopf.start()] + zeile + sheet[kopf.end():]
            self.parts[b.sheet_part] = sheet.encode("utf-8")

    # ---------------------------------------------------------- Struktur
    def _rels(self, part: str, parts: dict | None = None) -> dict[str, str]:
        parts = self.parts if parts is None else parts
        rels_name = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        if rels_name not in parts:
            return {}
        root = ET.fromstring(parts[rels_name])
        base = posixpath.dirname(part)
        def ziel(t: str) -> str:  # absolute Ziele ("/xl/...") z. B. nach Speichern mit openpyxl
            return t.lstrip("/") if t.startswith("/") else posixpath.normpath(posixpath.join(base, t))
        return {r.get("Id"): ziel(r.get("Target")) for r in root.findall("pr:Relationship", NS)}

    def _tabelle(self, sheet_part: str, name: str) -> tuple[str, str] | None:
        """(Tabellen-Teil, Tabellenname) der Belegtabelle eines Blatts (Eintragungen: Tabelle6, Monat: Spalten A–G/H)."""
        for target in self._rels(sheet_part).values():
            if "/tables/" not in target or target not in self.parts:
                continue
            t = ET.fromstring(self.parts[target])
            tname = t.get("displayName") or t.get("name")
            cols = [c.get("name") for c in t.find("m:tableColumns", NS)]
            if name == SHEET_EINTRAG and TABELLE not in (t.get("name"), t.get("displayName")):
                continue
            if cols not in (SPALTEN, SPALTEN + [PRUEF_TITEL], SPALTEN + [LINK_TITEL, PRUEF_TITEL]):
                if name == SHEET_EINTRAG:
                    raise VorlagenFehler(f"Spalten von {TABELLE} weichen ab: {cols}")
                continue
            if int(t.get("totalsRowCount", "0") or 0) > 0:
                raise VorlagenFehler(f"{tname} hat eine Ergebniszeile – bitte in Excel ausschalten "
                                     "(Tabellenentwurf → Ergebniszeile), dann erneut starten.")
            return target, tname
        return None

    def _locate(self):
        wb = ET.fromstring(self.parts["xl/workbook.xml"])
        rels = self._rels("xl/workbook.xml")
        sheets = [(s.get("name"), rels[s.get(f"{{{NS['r']}}}id")], s.get("sheetId")) for s in wb.find("m:sheets", NS)]
        self.blattnamen = [n for n, _, _ in sheets]
        for needed in (SHEET_LISTE, SHEET_EINTRAG):
            if needed not in self.blattnamen:
                raise VorlagenFehler(f"Blatt '{needed}' fehlt in der Vorlage.")
        self.liste_part = next(p for n, p, _ in sheets if n == SHEET_LISTE)
        self.blaetter: dict[str, Blatt] = {}
        for name, part, sid in sheets:
            if name != SHEET_EINTRAG and not MONAT_RE.fullmatch(name):
                continue
            t = self._tabelle(part, name)
            if t is None:
                if name == SHEET_EINTRAG:
                    raise VorlagenFehler(f"Tabelle '{TABELLE}' nicht im Blatt '{SHEET_EINTRAG}' gefunden.")
                continue  # eigenes Blatt mit Monatsnamen, aber ohne Belegtabelle: nicht anfassen
            self.blaetter[name] = Blatt(name, part, t[0], sid, t[1])
        e = self.blaetter[SHEET_EINTRAG]
        self.sheet_part, self.table_part = e.sheet_part, e.table_part
        wb_rels = rels.values()
        self.shared_part = next((p for p in wb_rels if p.endswith("sharedStrings.xml")), None)
        self.styles_part = next((p for p in wb_rels if p.endswith("styles.xml")), None)
        self.calc_part = next((p for p in wb_rels if p.endswith("calcChain.xml")), None)

    def _read_values(self):
        wb = openpyxl.load_workbook(self.path, read_only=True, data_only=False)
        self.fahrzeuge = FahrzeugListe([
            Fahrzeug(r[0], r[1], r[2])
            for r in wb[SHEET_LISTE].iter_rows(min_row=2, max_col=3, values_only=True)
            if r and r[0] not in (None, "")
        ])
        self.vorhandene: set = set()  # vollständige Einträge (Endziffer und Datum)
        self.eintraege: list[tuple] = []  # alle Einträge, auch unvollständige
        self.eintrag_zeilen: list[tuple] = []  # ((Blatt, Excel-Zeile), Schlüssel, Kilometerstand)
        for blatt in self.blaetter:
            rows = wb[blatt].iter_rows(min_row=ERSTE_DATENZEILE, max_col=7, values_only=True)
            for n, r in enumerate(rows, ERSTE_DATENZEILE):
                if not r:
                    continue
                r = tuple(r) + (None,) * (7 - len(r))
                d = r[3].date() if isinstance(r[3], datetime) else r[3]
                if not isinstance(d, date):
                    d = None
                if all(v in (None, "") for v in (r[0], d, r[4], r[5], r[6])):
                    continue
                liter = r[4] if r[4] is None or isinstance(r[4], str) else float(r[4])
                preis = None if r[5] in (None, "") else float(r[5])
                key = Zeile(None if r[0] in (None, "") else r[0], d, liter, preis).key()
                self.eintraege.append(key)
                km = r[6] if isinstance(r[6], (int, float)) and not isinstance(r[6], bool) else None
                self.eintrag_zeilen.append(((blatt, n), key, km))
                if r[0] not in (None, "") and d is not None:
                    self.vorhandene.add(key)
        wb.close()

    def endziffer_bekannt(self, value) -> Fahrzeug | None:
        return self.fahrzeuge.keys.get(FahrzeugListe._norm(value))

    # ---------------------------------------------------------- Schreiben
    def speichern(self, ziel: Path, zeilen: list[Zeile], anhaengen: bool = False,
                  neue_fahrzeuge: list[Fahrzeug] = (), ergaenzen: dict | None = None,
                  aktualisieren: dict | None = None) -> list[tuple[str, int]]:
        """Neue Zeilen kommen in den Monats-Reiter ihres Datums ("2026-01", fehlt er, wird er angelegt), Zeilen ohne
        Datum nach "Eintragungen". Datierte Zeilen aus "Eintragungen" (und Zeilen, deren Datum nicht mehr zum Reiter
        passt) ziehen dabei in den passenden Monats-Reiter um; self.umgezogen: {(Blatt, Zeile) alt: neu}.
        anhaengen=True: self.path ist eine bereits erzeugte Ausgabe und wird fortgeschrieben.
        neue_fahrzeuge werden am Ende von "Liste KfZ_Fahrer" ergänzt.
        ergaenzen: {(Blatt, Zeile): Zeile} – vorhandene Einträge ohne Endziffer um Endziffer, km und Prüfhinweis ergänzen.
        aktualisieren: {(Blatt, Zeile): Zeile} – A, D–H einer vorhandenen Zeile ersetzen (Prüf-Assistent).
        Eine bloße Zeilennummer meint "Eintragungen". Ergebnis: (Blatt, Zeile) je neuer Zeile."""
        ziel = Path(ziel)
        if ziel.suffix.lower() != ".xlsx":
            raise VorlagenFehler("Ziel muss eine .xlsx-Datei sein.")
        if ziel.resolve() == self.path.resolve() and not anhaengen:
            raise VorlagenFehler("Die Originalvorlage darf nicht überschrieben werden.")
        parts = dict(self.parts)
        neue_parts: list[str] = []
        blaetter = dict(self.blaetter)
        strings = _SharedStrings(parts.get(self.shared_part)) if self.shared_part else None
        liste_ende = self._liste_erweitern(parts, list(neue_fahrzeuge), strings) if neue_fahrzeuge else 0
        sheets = {name: parts[b.sheet_part].decode("utf-8") for name, b in blaetter.items()}
        geaendert = {SHEET_EINTRAG}

        date_style = self._date_style(parts)
        def ref(r):
            return (SHEET_EINTRAG, r) if isinstance(r, int) else tuple(r)
        aenderungen = [(ref(r), z, False) for r, z in (ergaenzen or {}).items()]
        aenderungen += [(ref(r), z, True) for r, z in (aktualisieren or {}).items()]
        for (blatt, n), z, voll in sorted(aenderungen, key=lambda a: a[0], reverse=True):
            sheet = sheets.get(blatt)
            m = next((m for m in ROW_RE.finditer(sheet or "") if int(m.group(1)) == n), None)
            if m is None:
                raise VorlagenFehler(f"Zeile {n} gibt es in '{blatt}' nicht.")
            sheets[blatt] = (sheet[:m.start()] + self._zeile_ergaenzen(m.group(0), n, z, strings, date_style, voll)
                             + sheet[m.end():])
            geaendert.add(blatt)

        # Umzug: datierte Zeilen aus "Eintragungen", Zeilen mit fremdem Monat aus Monats-Reitern
        self.umgezogen: dict[tuple, tuple] = {}
        umzug: dict[str, list] = {}  # Ziel-Reiter -> [(alte Ref, Zeilen-XML, Datum)]
        self.umzug_gesperrt: list[str] = []
        for blatt in list(sheets):
            if any("comments" in t.lower() for t in self._rels(blaetter[blatt].sheet_part).values()):
                self.umzug_gesperrt.append(blatt)  # Excel-Kommentare hängen an Zellen und zögen nicht mit
                continue
            ende = re.search(r'<table\b[^>]*?\sref="[A-Z]+\d+:[A-Z]+(\d+)"',
                             parts[blaetter[blatt].table_part].decode("utf-8"))
            ende = int(ende.group(1)) if ende else 0
            sheet, raus, rest = sheets[blatt], [], []
            for m in ROW_RE.finditer(sheet):
                n = int(m.group(1))
                if n > ende:  # nur Zeilen der Belegtabelle, nicht z. B. Notizen darunter
                    break
                d = _zeilen_datum(m.group(0)) if n >= ERSTE_DATENZEILE else None
                # Datum gelöscht: zurück nach "Eintragungen" (Text-Datum bleibt, wo es steht)
                ohne = n >= ERSTE_DATENZEILE and blatt != SHEET_EINTRAG and _has_values(m.group(0)) and \
                    _datum_leer(m.group(0))
                (raus if (d is not None and monat(d) != blatt) or ohne else rest).append((n, m, d))
            if not raus:
                continue
            for n, m, d in raus:
                umzug.setdefault(monat(d) if d else SHEET_EINTRAG, []).append(((blatt, n), m.group(0), d))
            sheet, neu_nr = _zeilen_entfernen(sheet, [m for _, m, _ in raus])
            self.umgezogen.update({(blatt, a): (blatt, b) for a, b in neu_nr.items() if a != b})
            sheets[blatt] = sheet
            geaendert.add(blatt)

        ziele: dict[str, list] = {}
        for i, z in enumerate(zeilen):
            ziele.setdefault(monat(z.datum) if z.datum else SHEET_EINTRAG, []).append((i, z))
        for name in umzug:
            ziele.setdefault(name, [])
        ergebnis: list = [None] * len(zeilen)
        letzte: dict[str, int] = {}
        entfernt: dict[str, list] = {}
        nummern: dict[str, list] = {}
        for name in sorted(ziele, key=lambda n: (n != SHEET_EINTRAG, n)):
            if name not in blaetter:
                blaetter[name] = self._monat_anlegen(parts, sheets, blaetter, name, neue_parts)
            b = blaetter[name]
            alt = sorted(umzug.get(name, []), key=lambda u: u[2] or date.min)
            eintraege = [_Umzug(x, blaetter[r[0]].tabelle, b.tabelle) for r, x, _ in alt] + [z for _, z in ziele[name]]
            sheets[name], nums, entfernt[name], letzte[name] = self._anhaengen(sheets[name], eintraege, strings, date_style)
            nummern[name] = nums
            for (r, _, _), n in zip(alt, nums):
                self.umgezogen[r] = (name, n)
            for (i, _), n in zip(ziele[name], nums[len(alt):]):
                ergebnis[i] = (name, n)
            geaendert.add(name)
        for name in geaendert - set(letzte):
            sheets[name], _, entfernt[name], letzte[name] = self._anhaengen(sheets[name], [], strings, date_style)

        for name, b in blaetter.items():
            sheet = sheets[name]
            table = parts[b.table_part].decode("utf-8")
            if name in geaendert:
                sheet = self._pruefspalte(sheet, parts, strings)
                sheet = re.sub(r'(<dimension ref=")[^"]*(")',
                               lambda m: m.group(1) + _dimension(m.group(0), letzte[name], "I") + m.group(2), sheet, 1)
                table = _pruefspalte_in_tabelle(table)
                new_ref = f"A1:I{letzte[name]}"
                table = re.sub(r'(<table\b[^>]*?\sref=")[^"]*(")', rf"\g<1>{new_ref}\g<2>", table, 1)
                table = re.sub(r'(<autoFilter\b[^>]*?\sref=")[^"]*(")', rf"\g<1>{new_ref}\g<2>", table, 1)
            parts[b.sheet_part] = _bereich_erweitern(sheet, liste_ende).encode("utf-8")
            parts[b.table_part] = _bereich_erweitern(table, liste_ende).encode("utf-8")

        if strings:
            parts[self.shared_part] = strings.xml()
        if self.calc_part:
            if neue_parts or umzug:  # Zeilen haben Blatt oder Nummer gewechselt: Excel baut die Kette neu auf
                self._teil_entfernen(parts, self.calc_part)
            else:
                xml = parts[self.calc_part].decode("utf-8")
                for name in geaendert:
                    xml = _update_calc_chain(xml, blaetter[name].sheet_id, entfernt[name], nummern.get(name, []))
                parts[self.calc_part] = xml.encode("utf-8")
        wb = parts["xl/workbook.xml"].decode("utf-8")
        if "fullCalcOnLoad" not in wb:
            wb = re.sub(r"<calcPr\b", '<calcPr fullCalcOnLoad="1"', wb, 1)
            parts["xl/workbook.xml"] = wb.encode("utf-8")

        ziel.parent.mkdir(parents=True, exist_ok=True)
        sicherung_anlegen(ziel)
        tmp = ziel.with_name(ziel.name + ".tmp")
        try:
            with zipfile.ZipFile(tmp, "w") as z:
                for info in self.infos:
                    if info.filename in parts:
                        z.writestr(info, parts[info.filename], compress_type=info.compress_type)
                for name in neue_parts:
                    z.writestr(name, parts[name], compress_type=zipfile.ZIP_DEFLATED)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        try:
            tmp.replace(ziel)
        except PermissionError:
            tmp.unlink(missing_ok=True)
            raise VorlagenFehler(f"{ziel.name} ist gesperrt (in Excel geöffnet?) – bitte schließen und erneut starten.")
        return ergebnis

    def _anhaengen(self, sheet: str, eintraege: list, strings, date_style: int) -> tuple[str, list[int], list[int], int]:
        """Zeilen (Zeile oder umziehende Zeile) unter die letzte belegte Zeile des Blatts schreiben.
        Ergebnis: (Blatt-XML, neue Zeilennummern, entfernte leere Zeilen, letzte Tabellenzeile)."""
        rows = {int(m.group(1)): m for m in ROW_RE.finditer(sheet)}
        if 2 not in rows:
            raise VorlagenFehler("Vorlagezeile 2 fehlt im Belegblatt.")
        tmpl_row = rows[2].group(0)
        formulas = {}
        for m in CELL_RE.finditer(tmpl_row):
            f = re.search(r"<f>(.*?)</f>", m.group(4) or "", re.S)
            if m.group(1) in ("B", "C") and f:
                style = re.search(r'\ss="\d+"', m.group(3))
                formulas[m.group(1)] = (f.group(1), style.group(0) if style else "")
        if set(formulas) != {"B", "C"}:
            raise VorlagenFehler("VLOOKUP-Formeln in B2/C2 fehlen.")
        row_attrs = re.match(r"<row ([^>]*?)/?>", tmpl_row).group(1)
        row_attrs = " ".join(a for a in re.findall(r'[\w:]+="[^"]*"', row_attrs)
                             if a.split("=")[0] in ("spans", "x14ac:dyDescent"))

        filled = [n for n, m in rows.items() if n >= 2 and _has_values(m.group(0))]
        start = max(filled + [2]) + 1
        # Zeilen unterhalb der Daten: Inhalte außerhalb A:G (z. B. Notizen) bleiben erhalten.
        later = {n: rows[n].group(0) for n in rows if n >= start}
        removable = [n for n, xml in later.items() if not _fremde_zellen(xml)]
        for n in sorted(later, reverse=True):
            m = rows[n]
            sheet = sheet[:m.start()] + sheet[m.end():]

        def spalten_von(zellen):
            return {re.match(r'<c r="([A-Z]+)', c).group(1) for c in zellen}
        new_xml, numbers = [], []
        n = start - 1
        for z in eintraege:
            n += 1
            if isinstance(z, _Umzug):  # Notizen rechts der Tabelle ziehen mit; belegte Notizzeilen werden übersprungen
                eigene = spalten_von(_fremde_zellen(z.xml))
                while n in later and eigene & spalten_von(_fremde_zellen(later[n])):
                    n += 1
            numbers.append(n)
            if isinstance(z, _Umzug):
                cells = [c.group(0) for c in CELL_RE.finditer(z.zeile(n))]
                spalten = {c.group(1) for c in CELL_RE.finditer(z.zeile(n))}
                kopf = re.sub(r'\shidden="[^"]*"', "", re.match(r"<row [^>]*?(?=/?>)", z.zeile(n)).group(0))
                if n in later:
                    cells += [c for c in _fremde_zellen(later.pop(n)) if re.match(r'<c r="([A-Z]+)', c).group(1)
                              not in spalten]
                new_xml.append((n, _spans_bis_h(kopf) + ">" + "".join(sorted(
                    cells, key=lambda c: _col_nr(re.match(r'<c r="([A-Z]+)', c).group(1)))) + "</row>"))
                continue
            fz = self.endziffer_bekannt(z.endziffer) if z.endziffer not in (None, "") else None
            cells = []
            if fz or z.endziffer not in (None, ""):
                cells.append(self._value_cell(f"A{n}", fz.endziffer if fz else z.endziffer, strings))
            for col, idx in (("B", 1), ("C", 2)):
                f, style = formulas[col]
                if fz:
                    cached = fz.kennzeichen if idx == 1 else fz.fahrer
                    cells.append(f'<c r="{col}{n}"{style} t="str"><f>{f}</f><v>{escape(str(cached))}</v></c>')
                else:
                    cells.append(f'<c r="{col}{n}"{style} t="e"><f>{f}</f><v>#N/A</v></c>')
            if z.datum is not None:
                cells.append(f'<c r="D{n}" s="{date_style}"><v>{_excel_serial(z.datum)}</v></c>')
            if z.liter is not None:
                cells.append(self._value_cell(f"E{n}", z.liter, strings))
            if z.preis is not None:
                cells.append(self._value_cell(f"F{n}", z.preis, strings))
            if z.kilometerstand is not None:
                cells.append(self._value_cell(f"G{n}", z.kilometerstand, strings))
            if z.pdf:
                cells.append(self._link_cell(f"H{n}", z.pdf, z.pdf_text or z.pdf, strings))
            if z.pruefhinweis:
                cells.append(self._pruef_cell(f"I{n}", z, strings))
            if n in later:
                eigene = ({"H"} if z.pdf else set()) | ({"I"} if z.pruefhinweis else set())
                fremd = [c for c in _fremde_zellen(later.pop(n)) if re.match(r'<c r="([A-Z]+)', c).group(1) not in eigene]
                attrs = re.match(r"<row ([^>]*?)/?>", rows[n].group(0)).group(1)
                attrs = " ".join(a for a in re.findall(r'[\w:]+="[^"]*"', attrs)
                                 if a.split("=")[0] not in ("r", "spans", "hidden"))
                new_xml.append((n, f'<row r="{n}" {attrs}>' + "".join(cells + fremd) + "</row>"))
            else:
                attrs = _spans_bis_h(row_attrs)
                new_xml.append((n, f'<row r="{n}" {attrs}>' + "".join(cells) + "</row>"))
        new_xml += [(n, xml) for n, xml in later.items() if n not in removable]
        new_xml = [xml for _, xml in sorted(new_xml)]
        last = (numbers[-1] if numbers else max(start - 1, 2))

        if "</sheetData>" in sheet:
            sheet = sheet.replace("</sheetData>", "".join(new_xml) + "</sheetData>", 1)
        else:
            sheet = sheet.replace("<sheetData/>", "<sheetData>" + "".join(new_xml) + "</sheetData>", 1)
        return sheet, numbers, removable, last

    def _monat_anlegen(self, parts, sheets: dict, blaetter: dict, name: str, neue_parts: list) -> "Blatt":
        """Neuer Monats-Reiter als Kopie von "Eintragungen" (Kopf, Vorlagezeile 2, Spaltenbreiten, Formate)
        mit eigener Tabelle; wird sortiert hinter die übrigen Reiter eingereiht."""
        if name in self.blattnamen:
            raise VorlagenFehler(f"Blatt '{name}' gibt es schon, aber ohne Belegtabelle (Spalten Endziffer … "
                                 "Kilometerstand) – bitte umbenennen, dann erneut starten.")
        quelle = blaetter[SHEET_EINTRAG]
        tabname = f"Tankbelege_{name.replace('-', '_')}"
        alt_tab = re.compile(rf"(?<![\w.]){re.escape(quelle.tabelle)}\[")
        def frei(muster: str) -> str:
            k = 1
            while muster.format(k) in parts:
                k += 1
            return muster.format(k)
        sheet_part, table_part = frei("xl/worksheets/sheet{}.xml"), frei("xl/tables/table{}.xml")

        xml = sheets[SHEET_EINTRAG]
        xml = ROW_RE.sub(lambda m: m.group(0) if int(m.group(1)) < ERSTE_DATENZEILE else "", xml)
        xml = re.sub(r'\stabSelected="[^"]*"', "", xml)
        xml = re.sub(r"<selection\b[^>]*/>", "", xml)
        xml = re.sub(r"<(hyperlinks|oleObjects|controls)\b.*?</\1>", "", xml, flags=re.S)
        xml = re.sub(r"<(?:drawing|legacyDrawing|legacyDrawingHF|picture)\b[^>]*/>", "", xml)
        xml = re.sub(r'\sxr\d?:uid="[^"]*"', "", xml)
        xml = re.sub(r"<tableParts\b.*?</tableParts>|<tableParts\b[^>]*/>",
                     f'<tableParts count="1"><tablePart xmlns:r="{NS["r"]}" r:id="rId1"/></tableParts>', xml, flags=re.S)
        xml = alt_tab.sub(f"{tabname}[", xml)
        xml = re.sub(r'(<dimension ref=")[^"]*(")', r"\g<1>A1:H2\g<2>", xml, 1)
        sheets[name] = xml

        ids = [int(i) for p, d in parts.items() if p.startswith("xl/tables/")
               for i in re.findall(rb'<table\b[^>]*?\sid="(\d+)"', d)]
        t = parts[quelle.table_part].decode("utf-8")
        t = re.sub(r'(<table\b[^>]*?\s)id="\d+"', rf'\g<1>id="{max(ids + [0]) + 1}"', t, 1)
        t = re.sub(r'(<table\b[^>]*?\s)name="[^"]*"', rf'\g<1>name="{tabname}"', t, 1)
        t = re.sub(r'(<table\b[^>]*?\s)displayName="[^"]*"', rf'\g<1>displayName="{tabname}"', t, 1)
        t = re.sub(r'\sxr\d?:uid="[^"]*"', "", t)
        t = re.sub(r"<sortState\b.*?</sortState>", "", t, flags=re.S)
        t = alt_tab.sub(f"{tabname}[", t)
        parts[table_part] = t.encode("utf-8")
        parts[sheet_part] = xml.encode("utf-8")
        rels = posixpath.join(posixpath.dirname(sheet_part), "_rels", posixpath.basename(sheet_part) + ".rels")
        parts[rels] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="'
                       f'{NS["pr"]}"><Relationship Id="rId1" Type="{REL_TYP}/table" '
                       f'Target="../tables/{posixpath.basename(table_part)}"/></Relationships>').encode("utf-8")
        neue_parts += [sheet_part, table_part, rels]

        ct = parts["[Content_Types].xml"].decode("utf-8")
        ct = ct.replace("</Types>", f'<Override PartName="/{sheet_part}" ContentType="{CT_SHEET}"/>'
                                    f'<Override PartName="/{table_part}" ContentType="{CT_TABLE}"/></Types>', 1)
        parts["[Content_Types].xml"] = ct.encode("utf-8")
        wr = parts["xl/_rels/workbook.xml.rels"].decode("utf-8")
        rid = "rId" + str(max([int(i) for i in re.findall(r'Id="rId(\d+)"', wr)] + [0]) + 1)
        wr = wr.replace("</Relationships>", f'<Relationship Id="{rid}" Type="{REL_TYP}/worksheet" '
                                            f'Target="{posixpath.relpath(sheet_part, "xl")}"/></Relationships>', 1)
        parts["xl/_rels/workbook.xml.rels"] = wr.encode("utf-8")

        wb = parts["xl/workbook.xml"].decode("utf-8")
        eintraege = list(re.finditer(r'<sheet\b[^>]*?name="([^"]*)"[^>]*/>', wb))
        sid = max(int(re.search(r'sheetId="(\d+)"', m.group(0)).group(1)) for m in eintraege) + 1
        pos = next((i for i, m in enumerate(eintraege) if MONAT_RE.fullmatch(m.group(1)) and m.group(1) > name),
                   len(eintraege))
        tag = f'<sheet name="{name}" sheetId="{sid}" r:id="{rid}"/>'
        stelle = eintraege[pos].start() if pos < len(eintraege) else eintraege[-1].end()
        wb = wb[:stelle] + tag + wb[stelle:]
        def verschieben(m):
            return f'{m.group(1)}"{int(m.group(2)) + 1 if int(m.group(2)) >= pos else m.group(2)}"'
        wb = re.sub(r'(localSheetId=)"(\d+)"', verschieben, wb)
        wb = re.sub(r'(activeTab=)"(\d+)"', verschieben, wb)
        wb = re.sub(r'(firstSheet=)"(\d+)"', verschieben, wb)
        parts["xl/workbook.xml"] = wb.encode("utf-8")
        self.blattnamen = self.blattnamen + [name]
        return Blatt(name, sheet_part, table_part, str(sid), tabname)

    def _teil_entfernen(self, parts, part: str) -> None:
        parts.pop(part, None)
        ct = parts["[Content_Types].xml"].decode("utf-8")
        parts["[Content_Types].xml"] = re.sub(rf'<Override PartName="/{re.escape(part)}"[^>]*/>', "", ct).encode("utf-8")
        wr = parts["xl/_rels/workbook.xml.rels"].decode("utf-8")
        name = posixpath.relpath(part, "xl")
        parts["xl/_rels/workbook.xml.rels"] = re.sub(
            rf'<Relationship\b[^>]*?Target="/?(?:xl/)?{re.escape(name)}"[^>]*/>', "", wr).encode("utf-8")

    def _liste_erweitern(self, parts, fahrzeuge: list[Fahrzeug], strings) -> int:
        """Neue Fahrzeuge unter die letzte belegte Zeile von "Liste KfZ_Fahrer" schreiben; gibt letzte Zeile zurück."""
        xml = parts[self.liste_part].decode("utf-8")
        rows = {int(m.group(1)): m for m in ROW_RE.finditer(xml)}
        belegt = [n for n, m in rows.items() if re.search(r"<v>|<is>", m.group(0))]
        letzte = max(belegt + [1])
        muster = rows[letzte].group(0) if letzte in rows and letzte > 1 else ""
        stile = {m.group(1): (re.search(r'\ss="\d+"', m.group(3)) or [""])[0] for m in CELL_RE.finditer(muster)}
        attrs = ""
        if muster:
            attrs = " ".join(a for a in re.findall(r'[\w:]+="[^"]*"', re.match(r"<row ([^>]*?)/?>", muster).group(1))
                             if a.split("=")[0] in ("spans", "x14ac:dyDescent", "ht", "customHeight"))
        ende = letzte + len(fahrzeuge)
        for n in sorted((n for n in rows if letzte < n <= ende), reverse=True):  # leere, nur formatierte Zeilen
            xml = xml[:rows[n].start()] + xml[rows[n].end():]
        neu = []
        for i, fz in enumerate(fahrzeuge, 1):
            n = letzte + i
            zellen = [self._value_cell(f"A{n}", fz.endziffer, strings, stile.get("A", ""))]
            if fz.kennzeichen:
                zellen.append(self._value_cell(f"B{n}", fz.kennzeichen, strings, stile.get("B", "")))
            if fz.fahrer:
                zellen.append(self._value_cell(f"C{n}", fz.fahrer, strings, stile.get("C", "")))
            neu.append(f'<row r="{n}"{" " + attrs if attrs else ""}>' + "".join(zellen) + "</row>")
        danach = next((m for m in ROW_RE.finditer(xml) if int(m.group(1)) > ende), None)
        if danach:
            xml = xml[:danach.start()] + "".join(neu) + xml[danach.start():]
        elif "</sheetData>" in xml:
            xml = xml.replace("</sheetData>", "".join(neu) + "</sheetData>", 1)
        else:
            xml = xml.replace("<sheetData/>", "<sheetData>" + "".join(neu) + "</sheetData>", 1)

        def dim(m):
            z = re.search(r"([A-Z]+)(\d+)$", m.group(2))
            if not z:
                return m.group(0)
            return f'{m.group(1)}{m.group(2)[:z.start()]}{z.group(1)}{max(int(z.group(2)), ende)}"'
        xml = re.sub(r'(<dimension ref=")([^"]*)"', dim, xml, 1)
        parts[self.liste_part] = xml.encode("utf-8")
        for target in self._rels(self.liste_part).values():
            if "/tables/" in target and target in parts:
                t = parts[target].decode("utf-8")
                for tag in ("table", "autoFilter"):
                    t = re.sub(rf'(<{tag}\b[^>]*?\sref=")([^"]*)"', dim, t, 1)
                parts[target] = t.encode("utf-8")
        return ende

    def _pruefspalte(self, sheet: str, parts, strings) -> str:
        """Spalte H "Prüfhinweis" als letzte Spalte von Tabelle6: Überschrift, Breite und hellgelbe Markierung
        (bedingte Formatierung, verschwindet, sobald der Hinweis gelöscht wird)."""
        kopf = ROW_RE.search(sheet)
        if kopf and kopf.group(1) == "1" and kopf.group(0).endswith("</row>"):
            g1 = next((m for m in CELL_RE.finditer(kopf.group(0)) if m.group(1) == "G"), None)
            stil = (re.search(r'\ss="\d+"', g1.group(3)) or [""])[0] if g1 else ""
            neu = "".join(self._value_cell(f"{c}1", titel, strings, stil)
                          for c, titel in (("H", LINK_TITEL), ("I", PRUEF_TITEL)) if f'r="{c}1"' not in kopf.group(0))
            if neu:
                zellen = [m.group(0) for m in CELL_RE.finditer(kopf.group(0))] + [
                    m.group(0) for m in CELL_RE.finditer(neu)]
                start = re.match(r"<row [^>]*>", kopf.group(0)).group(0)
                zeile = _spans_bis_h(start) + "".join(sorted(zellen, key=lambda c: _col_nr(
                    re.match(r'<c r="([A-Z]+)', c).group(1)))) + "</row>"
                sheet = sheet[:kopf.start()] + zeile + sheet[kopf.end():]
        for nr, breite in ((8, 22), (9, 70)):
            spalte = f'<col min="{nr}" max="{nr}" width="{breite}" customWidth="1"/>'
            cols = re.search(r"<cols>(.*?)</cols>", sheet, re.S)
            if cols is None:
                sheet = sheet.replace("<sheetData", f"<cols>{spalte}</cols><sheetData", 1)
                continue
            bereiche = [(int(a), int(b)) for a, b in re.findall(r'<col\b[^>]*?min="(\d+)"[^>]*?max="(\d+)"', cols.group(1))]
            if not any(a <= nr <= b for a, b in bereiche):
                danach = next((m for m in re.finditer(r'<col\b[^>]*?min="(\d+)"[^>]*/>', cols.group(1))
                               if int(m.group(1)) > nr), None)
                innen = cols.group(1)
                innen = innen[:danach.start()] + spalte + innen[danach.start():] if danach else innen + spalte
                sheet = sheet[:cols.start()] + f"<cols>{innen}</cols>" + sheet[cols.end():]
        if PRUEF_FORMEL.replace('"', "&quot;") in sheet or PRUEF_FORMEL in sheet:
            return sheet
        dxf = self._gelb_dxf(parts)
        prio = max([int(p) for p in re.findall(r'<cfRule\b[^>]*?priority="(\d+)"', sheet)] + [0]) + 1
        regel = (f'<conditionalFormatting sqref="A{ERSTE_DATENZEILE}:I1048576"><cfRule type="expression" '
                 f'dxfId="{dxf}" priority="{prio}"><formula>{escape(PRUEF_FORMEL)}</formula></cfRule>'
                 "</conditionalFormatting>")
        letzte = list(re.finditer(r"</conditionalFormatting>", sheet))
        if letzte:
            pos = letzte[-1].end()
        else:
            treffer = [m.start() for t in NACH_BEDINGT for m in [re.search(rf"<{t}\b", sheet)] if m]
            pos = min(treffer) if treffer else sheet.rindex("</worksheet>")
        return sheet[:pos] + regel + sheet[pos:]

    def _gelb_dxf(self, parts) -> int:
        if not self.styles_part:
            raise VorlagenFehler("styles.xml fehlt.")
        styles = parts[self.styles_part].decode("utf-8")
        dxf = f'<dxf><fill><patternFill patternType="solid"><bgColor rgb="{PRUEF_FARBE}"/></patternFill></fill></dxf>'
        m = re.search(r'<dxfs\b[^>]*?(?:/>|>(.*?)</dxfs>)', styles, re.S)
        if m:
            vorhanden = re.findall(r"<dxf\b.*?</dxf>|<dxf/>", m.group(1) or "", re.S)
            neu = f'<dxfs count="{len(vorhanden) + 1}">' + (m.group(1) or "") + dxf + "</dxfs>"
            styles = styles[:m.start()] + neu + styles[m.end():]
            idx = len(vorhanden)
        else:
            anker = re.search(r"</cellStyles>|<cellStyles\b[^>]*/>", styles)
            pos = anker.end() if anker else styles.index("</cellXfs>") + len("</cellXfs>")
            styles = styles[:pos] + f'<dxfs count="1">{dxf}</dxfs>' + styles[pos:]
            idx = 0
        parts[self.styles_part] = styles.encode("utf-8")
        return idx

    def _zeile_ergaenzen(self, row_xml: str, n: int, z: Zeile, strings, date_style: int, voll: bool = False) -> str:
        """voll=False: Endziffer, fehlenden km und Prüfhinweis ergänzen; voll=True: A und D–I ersetzen
        (H nur, wenn ein Beleg-PDF bekannt ist)."""
        zellen = {m.group(1): m for m in CELL_RE.finditer(row_xml)}
        def stil(col):
            return (re.search(r'\ss="\d+"', zellen[col].group(3)) or [""])[0] if col in zellen else ""
        def wert(col, v):
            return None if v in (None, "") else self._value_cell(f"{col}{n}", v, strings, stil(col))
        fz = self.endziffer_bekannt(z.endziffer) if z.endziffer not in (None, "") else None
        neu = {"A": wert("A", fz.endziffer if fz else z.endziffer),
               "I": self._pruef_cell(f"I{n}", z, strings, stil("I")) if z.pruefhinweis else None}
        if z.pdf:
            neu["H"] = self._link_cell(f"H{n}", z.pdf, z.pdf_text or z.pdf, strings, stil("H"))
        for col, idx in (("B", 1), ("C", 2)):
            f = re.search(r"<f>(.*?)</f>", (zellen[col].group(4) or "") if col in zellen else "", re.S)
            if f:
                neu[col] = (f'<c r="{col}{n}"{stil(col)} t="str"><f>{f.group(1)}</f>'
                            f'<v>{escape(str((fz.kennzeichen, fz.fahrer)[idx - 1] or ""))}</v></c>' if fz else
                            f'<c r="{col}{n}"{stil(col)} t="e"><f>{f.group(1)}</f><v>#N/A</v></c>')
        g = zellen.get("G")
        if voll:
            d_stil = stil("D") or f' s="{date_style}"'
            neu["D"] = f'<c r="D{n}"{d_stil}><v>{_excel_serial(z.datum)}</v></c>' if z.datum is not None else None
            neu["E"], neu["F"], neu["G"] = wert("E", z.liter), wert("F", z.preis), wert("G", z.kilometerstand)
        elif z.kilometerstand is not None and not (g and re.search(r"<v>|<is>", g.group(4) or "")):
            neu["G"] = self._value_cell(f"G{n}", z.kilometerstand, strings, stil("G"))
        alle = {c: m.group(0) for c, m in zellen.items()}
        for c, x in neu.items():
            if x is None:
                alle.pop(c, None)
            else:
                alle[c] = x
        kopf = _spans_bis_h(re.match(r"<row [^>]*?(?=/?>)", row_xml).group(0)) + ">"
        return kopf + "".join(alle[c] for c in sorted(alle, key=_col_nr)) + "</row>"

    def _link_cell(self, ref: str, ziel: str, text: str, strings, style: str = "") -> str:
        """=HYPERLINK("Belege_PDF/…pdf";"05.2026 – Seite 6") – relativ zur Excel-Datei."""
        formel = f'HYPERLINK("{ziel.replace(chr(34), "")}","{text.replace(chr(34), "")}")'
        return f'<c r="{ref}"{style} t="str"><f>{escape(formel)}</f><v>{escape(text)}</v></c>'

    def _pruef_cell(self, ref: str, z: Zeile, strings, style: str = "") -> str:
        """Prüfhinweis; mit Bildausschnitt als HYPERLINK-Formel, damit ein Klick nur das kleine Bild öffnet."""
        if not z.vorschau:
            return self._value_cell(ref, z.pruefhinweis, strings, style)
        def literal(t):
            t = t.replace('"', '""')
            return "&".join(f'"{t[i:i + 250]}"' for i in range(0, len(t), 250)) or '""'
        formel = f"HYPERLINK({literal(z.vorschau)},{literal(z.pruefhinweis)})"
        return f'<c r="{ref}"{style} t="str"><f>{escape(formel)}</f><v>{escape(z.pruefhinweis)}</v></c>'

    def _value_cell(self, ref: str, value, strings, style: str = "") -> str:
        if isinstance(value, str):
            if strings is None:
                return f'<c r="{ref}"{style} t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            return f'<c r="{ref}"{style} t="s"><v>{strings.index(value)}</v></c>'
        return f'<c r="{ref}"{style}><v>{_num(value)}</v></c>'

    def _date_style(self, parts) -> int:
        if not self.styles_part:
            raise VorlagenFehler("styles.xml fehlt.")
        styles = parts[self.styles_part].decode("utf-8")
        m = re.search(r'<cellXfs count="(\d+)">(.*?)</cellXfs>', styles, re.S)
        xfs = re.findall(r"<xf\b[^>]*?(?:/>|>.*?</xf>)", m.group(2), re.S)
        for i, xf in enumerate(xfs):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', xf.split(">")[0]))
            if (attrs.get("numFmtId") == "14" and attrs.get("borderId", "0") == "0"
                    and attrs.get("fillId", "0") == "0" and attrs.get("fontId", "0") == "0"
                    and "<alignment" not in xf):
                return i
        new_xf = '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        styles = (styles[:m.start()] + f'<cellXfs count="{len(xfs) + 1}">' + m.group(2) + new_xf
                  + "</cellXfs>" + styles[m.end():])
        parts[self.styles_part] = styles.encode("utf-8")
        return len(xfs)


def _col_nr(col: str) -> int:
    n = 0
    for ch in col:
        n = n * 26 + ord(ch) - 64
    return n


def _fremde_zellen(row_xml: str) -> list[str]:
    """Zellen ab Spalte H: Notizen rechts der Tabelle – und (ab der Link-Spalte) die Tabellenspalten H/I."""
    return [m.group(0) for m in CELL_RE.finditer(row_xml) if _col_nr(m.group(1)) > 7]


def _col_name(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _spalten_verschieben(sheet: str, ab: int) -> str:
    """Spalte einfügen: Zellen, Spaltenbreiten, Bezüge der bedingten Formatierung u. Ä. ab Spalte ab eins nach rechts."""
    def ref(m):
        nr = _col_nr(m.group(2))
        return m.group(1) + (_col_name(nr + 1) if nr >= ab else m.group(2)) + m.group(3)
    sheet = re.sub(r'(<c r=")([A-Z]+)(\d+")', ref, sheet)
    sheet = re.sub(r'(<col\b[^>]*?)min="(\d+)"([^>]*?)max="(\d+)"',
                   lambda m: f'{m.group(1)}min="{int(m.group(2)) + (int(m.group(2)) >= ab)}"{m.group(3)}'
                             f'max="{int(m.group(4)) + (int(m.group(4)) >= ab)}"', sheet)
    def bereich(m):
        return re.sub(r"(\$?)([A-Z]{1,3})(\$?\d+)", lambda r: r.group(1) + (
            _col_name(_col_nr(r.group(2)) + 1) if _col_nr(r.group(2)) >= ab else r.group(2)) + r.group(3), m.group(0))
    sheet = re.sub(r'(?:sqref|ref)="[^"]*"', bereich, sheet)
    sheet = re.sub(r"(<(f|calculatedColumnFormula)\b[^>]*(?<!/)>)(.*?)(</\2>)",
                   lambda m: m.group(1) + _formel_verschieben(m.group(3), ab) + m.group(4), sheet, flags=re.S)
    sheet = sheet.replace(escape(PRUEF_FORMEL_ALT), escape(PRUEF_FORMEL)).replace(PRUEF_FORMEL_ALT, PRUEF_FORMEL)
    return re.sub(r'spans="(\d+):(\d+)"', lambda m: f'spans="{m.group(1)}:{int(m.group(2)) + (int(m.group(2)) >= ab)}"',
                  sheet)


FORMEL_BEZUG = re.compile(r"(?<![\w.!$'\]])(?<![\w$]:)(\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?|\$?[A-Z]{1,3}:\$?[A-Z]{1,3})"
                          r"(?![\w(!])")


def _formel_verschieben(formel: str, ab: int) -> str:
    """Bezüge auf dasselbe Blatt (ohne "Blatt!") ab Spalte ab eins nach rechts; Texte in Anführungszeichen bleiben."""
    def bezug(m):
        return re.sub(r"(\$?)([A-Z]{1,3})(?=\$?\d|:|$)", lambda r: r.group(1) + (
            _col_name(_col_nr(r.group(2)) + 1) if _col_nr(r.group(2)) >= ab else r.group(2)), m.group(0))
    teile = re.split(r'((?:"|&quot;).*?(?:"|&quot;))', formel)
    return "".join(t if i % 2 else FORMEL_BEZUG.sub(bezug, t) for i, t in enumerate(teile))


LISTE_BEREICH = re.compile(r"((?:'|&apos;)?Liste KfZ_Fahrer(?:'|&apos;)?!\$?A\$?2:\$?C\$?)(\d+)")


def _bereich_erweitern(xml: str, letzte_zeile: int) -> str:
    """SVERWEIS-Bereiche auf "Liste KfZ_Fahrer" mindestens bis letzte_zeile reichen lassen."""
    if not letzte_zeile:
        return xml
    return LISTE_BEREICH.sub(lambda m: m.group(1) + str(max(int(m.group(2)), letzte_zeile)), xml)


def _pruefspalte_in_tabelle(table: str) -> str:
    """Belegtabelle um „Beleg (PDF öffnen)“ (H) und „Prüfhinweis“ (I) erweitern, damit Sortieren/Filtern sie mitnehmen."""
    for titel in (LINK_TITEL, PRUEF_TITEL):
        if f'name="{titel}"' in table:
            continue
        ids = [int(i) for i in re.findall(r'<tableColumn\b[^>]*?\sid="(\d+)"', table)]
        spalte = f'<tableColumn id="{max(ids + [0]) + 1}" name="{titel}"/>'
        table = re.sub(r'(<tableColumns\b[^>]*?count=")(\d+)"', lambda m: f'{m.group(1)}{int(m.group(2)) + 1}"',
                       table, 1)
        table = table.replace("</tableColumns>", spalte + "</tableColumns>", 1)
    return table


def _spans_bis_h(attrs: str) -> str:
    return re.sub(r'spans="(\d+):(\d+)"', lambda m: f'spans="{m.group(1)}:{max(int(m.group(2)), 9)}"', attrs)


def _dimension(tag: str, last_row: int, min_col: str = "G") -> str:
    m = re.search(r':([A-Z]+)(\d+)"', tag)
    col, row = (min_col, last_row) if not m else (m.group(1), int(m.group(2)))
    if _col_nr(col) < _col_nr(min_col):
        col = min_col
    return f"A1:{col}{max(row, last_row)}"


def _has_values(row_xml: str) -> bool:
    for m in CELL_RE.finditer(row_xml):
        if m.group(1) in ("A", "D", "E", "F", "G") and re.search(r"<v>|<is>", m.group(4) or ""):
            return True
    return False


class _SharedStrings:
    def __init__(self, data: bytes | None):
        self.text = data.decode("utf-8") if data else (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="0" uniqueCount="0"></sst>')
        items = re.findall(r"<si>(.*?)</si>|<si/>", self.text, re.S)
        self.lookup = {}
        for i, item in enumerate(items):
            m = re.fullmatch(r'<t(?: xml:space="preserve")?>(.*?)</t>', item or "", re.S)
            if m:
                self.lookup.setdefault(_unescape(m.group(1)), i)
        self.unique = len(items)
        self.added: list[str] = []
        self.refs = 0

    def index(self, value: str) -> int:
        self.refs += 1
        if value not in self.lookup:
            self.lookup[value] = self.unique
            self.unique += 1
            self.added.append(value)
        return self.lookup[value]

    def xml(self) -> bytes:
        text = self.text
        preserve = ' xml:space="preserve"'
        extra = "".join(f"<si><t{preserve if v != v.strip() else ''}>{escape(v)}</t></si>" for v in self.added)
        text = re.sub(r"</sst>\s*$", extra + "</sst>", text)
        count = re.search(r'\scount="(\d+)"', text)
        if count:
            text = text.replace(count.group(0), f' count="{int(count.group(1)) + self.refs}"', 1)
        text = re.sub(r'uniqueCount="\d+"', f'uniqueCount="{self.unique}"', text, 1)
        return text.encode("utf-8")


def _unescape(s: str) -> str:
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")


def _update_calc_chain(xml: str, sheet_index: int, removed_rows, new_rows) -> str:
    entries, current = [], None
    for m in re.finditer(r"<c\b([^>]*?)/>", xml):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        current = attrs.get("i", current) or "1"
        attrs["i"] = current
        entries.append(attrs)
    removed = set(removed_rows)
    kept = [a for a in entries
            if not (a["i"] == str(sheet_index) and int(re.search(r"\d+", a["r"]).group(0)) in removed)]
    vorhanden = {(a["i"], a["r"]) for a in kept}
    for n in new_rows:
        kept += [{"r": f"{c}{n}", "i": str(sheet_index)} for c in "BC"
                 if (str(sheet_index), f"{c}{n}") not in vorhanden]
    body = "".join("<c " + " ".join(f'{k}="{v}"' for k, v in a.items()) + "/>" for a in kept)
    head = xml[:xml.index("<calcChain")]
    open_tag = re.search(r"<calcChain\b[^>]*>", xml).group(0)
    return head + open_tag + body + "</calcChain>"
