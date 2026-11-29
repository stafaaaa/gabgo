"""Prüf-Assistent: Bildausschnitte der Belege und kompaktes Fenster zum Abarbeiten der gelben Zeilen."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path

import pymupdf
from PIL import Image, ImageFilter, ImageOps

from excel_vorlage import (ERSTE_DATENZEILE, LINK_TITEL, MONAT_RE, SHEET_EINTRAG, SPALTEN, ExcelVorlage, VorlagenFehler, Zeile,
                           monat, sicherung_anlegen)

VORSCHAU_ORDNER = "Belege_Vorschau"
BELEG_PDF_ORDNER = "Belege_PDF"
VORSCHAU_DPI = 200
QUELLE_RE = re.compile(r"\(([^()]*(?:\([^()]*\)[^()]*)*), Seite (\d+)\)\s*$")


# ------------------------------------------------------------------ Bildausschnitte
def _hauptbereich(profil: list[int], start: int, laenge: int) -> tuple[int, int]:
    """Bereich des Profils ohne kleine abgesetzte Flecken (Staub, Scanner-Kante): Abschnitte, die durch eine
    Lücke von mindestens 3 % getrennt, schmaler als 0,8 % der Seite sind und weniger als 2 % der dunklen
    Fläche enthalten, fallen weg. Abgesetzte Notizen wie ein handschriftlicher km-Stand sind breiter und bleiben."""
    luecke = max(len(profil) * 3 // 100, 5)
    teile, anfang, leer = [], None, 0
    for i, v in enumerate(profil + [0] * luecke):
        if v:
            if anfang is None:
                anfang = i
            leer, ende = 0, i + 1
        elif anfang is not None:
            leer += 1
            if leer >= luecke:
                teile.append((anfang, ende, sum(profil[anfang:ende])))
                anfang = None
    gesamt = sum(m for *_, m in teile) or 1
    fleck = max(laenge * 0.008, 8)
    gross = [t for t in teile if t[2] >= gesamt * 0.02 or t[1] - t[0] >= fleck] or teile
    return start + gross[0][0], start + gross[-1][1]


def zuschnitt(im: Image.Image, rand: int = 20) -> tuple[int, int, int, int]:
    """Bereich (links, oben, rechts, unten) ohne weiße Ränder, damit nur der Bon zu sehen ist."""
    grau = ImageOps.grayscale(im)
    maske = grau.point(lambda v: 255 if v < 225 else 0).filter(ImageFilter.MedianFilter(5))
    box = maske.getbbox()
    if not box:
        return 0, 0, im.width, im.height
    l, o, r, u = box
    l, r = _hauptbereich(list(maske.crop(box).resize((r - l, 1), Image.BOX).tobytes()), l, im.width)
    o, u = _hauptbereich(list(maske.crop((l, o, r, u)).resize((1, u - o), Image.BOX).tobytes()), o, im.height)
    return max(l - rand, 0), max(o - rand, 0), min(r + rand, im.width), min(u + rand, im.height)


def zuschneiden(im: Image.Image, rand: int = 20) -> Image.Image:
    """Weiße Ränder entfernen (einzelne Staubpunkte zählen nicht)."""
    return im.crop(zuschnitt(im, rand))


def seitenbild(datei: Path, seite: int, dpi: int = VORSCHAU_DPI) -> Image.Image:
    if datei.suffix.lower() == ".pdf":
        with pymupdf.open(datei) as doc:
            pix = doc[seite - 1].get_pixmap(dpi=dpi)
            return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    with Image.open(datei) as im:
        im.seek(seite - 1)
        return ImageOps.exif_transpose(im.convert("RGB"))


def vorschau_name(datei: Path, seite: int) -> str:
    stamm = re.sub(r"[^\w.-]+", "_", datei.stem).strip("_") or "Beleg"
    if stamm != datei.stem or datei.suffix.lower() != ".pdf":  # „Scan 01.pdf“ und „Scan_01.jpg“ nicht vermischen
        stamm += "_" + hashlib.sha1(datei.name.encode("utf-8")).hexdigest()[:6]
    return f"{stamm}_S{seite}.png"


def vorschau_speichern(ziel: Path, datei: Path, seite: int, bedarf=(), ki_positionen=()) -> str:
    """Speichert den zugeschnittenen Beleg neben der Ziel-Datei; gibt den relativen Link zurück.
    bedarf: unsichere Felder (bedarf()), deren Fundstellen als <Bild>.json daneben gemerkt werden."""
    ordner = Path(ziel).parent / VORSCHAU_ORDNER
    ordner.mkdir(parents=True, exist_ok=True)
    name = vorschau_name(datei, seite)
    n = 2
    while (ordner / name).exists():  # gleichnamiger Scan eines früheren Imports: dessen Bild nicht überschreiben
        name = f"{Path(vorschau_name(datei, seite)).stem}_{n}.png"
        n += 1
    seite_bild = seitenbild(datei, seite)
    box = zuschnitt(seite_bild)
    bild = seite_bild.crop(box)
    bild.save(ordner / name, optimize=True)
    marken_datei = (ordner / name).with_suffix(".json")
    marken_datei.unlink(missing_ok=True)
    if bedarf:
        try:
            woerter = _woerter_pdf(datei, seite, box) if datei.suffix.lower() == ".pdf" else []
            if not woerter:
                woerter = _woerter_ocr(bild)
            l, o, r, u = box
            ki = [(f, w, ((x0 * seite_bild.width - l) / (r - l), (y0 * seite_bild.height - o) / (u - o),
                          (x1 * seite_bild.width - l) / (r - l), (y1 * seite_bild.height - o) / (u - o)))
                  for f, w, (x0, y0, x1, y1) in ki_positionen]
            marken = markierungen_finden(woerter, bedarf, bild.size, ki)
            marken_datei.write_text(json.dumps(marken, ensure_ascii=False), "utf-8")
        except Exception:  # ohne Markierungen bleibt der Bildausschnitt trotzdem nutzbar
            pass
    return f"{VORSCHAU_ORDNER}/{name}"


# ------------------------------------------------------------------ Markierungen unsicherer Felder
# (Text im Prüfhinweis, Feld, Beschriftung des Rahmens)
_GRUENDE = [("Endziffer unsicher", "endziffer", "Endziffer?"), ("Datum unsicher", "datum", "Datum?"),
            ("Liter unsicher", "liter", "Liter?"), ("Preis unsicher", "preis", "Preis?"),
            ("Zusatzposition unsicher", "preis", "Betrag?"), ("Position unklar", "preis", "Position?"),
            ("Handschrift/km unsicher", "km", "km?"), ("Kilometerstand abweichend", "km", "km?"),
            ("Handschrift/km fehlt", "km", "km?")]
_FEHLT = [("Endziffer/Kennzeichen fehlt", "endziffer"), ("Datum fehlt", "datum"), ("Preis fehlt", "preis")]
# Beschriftung auf dem Beleg, falls der Wert selbst nicht gefunden wird (z. B. handschriftlicher km-Stand)
_BESCHRIFTUNG = {"km": re.compile(r"(?i)^(kilometer|km)"), "endziffer": re.compile(r"(?i)^(kfz|kennzeichen)")}


def fehlende_felder(hinweis: str) -> set[str]:
    return {feld for text, feld in _FEHLT if text in (hinweis or "")}


def _wert(feld: str, v) -> str | None:
    if v is None or v == "":
        return None
    if feld == "datum":
        return v.isoformat() if isinstance(v, date) else None
    if feld in ("liter", "preis"):
        return f"{float(v):.2f}" if isinstance(v, (int, float)) else None
    if feld == "km":
        return str(int(v)) if isinstance(v, (int, float)) else None
    return re.sub(r"[^0-9A-Z]", "", str(v).upper()) or None


def bedarf(endziffer, datum, liter, preis, km, hinweis: str) -> list[tuple[str, str, str | None]]:
    """(Feld, Beschriftung, gesuchter Wert) für jedes laut Prüfhinweis unsichere Feld einer Zeile."""
    werte = {"endziffer": endziffer, "datum": datum, "liter": liter, "preis": preis, "km": km}
    aus = []
    for text, feld, label in _GRUENDE:
        eintrag = (feld, label, _wert(feld, werte[feld]))
        if text in (hinweis or "") and eintrag not in aus:
            aus.append(eintrag)
    return aus


def _woerter_pdf(datei: Path, seite: int, box, dpi: int = VORSCHAU_DPI) -> list[tuple[str, tuple]]:
    """Wörter der Textschicht in Pixeln des zugeschnittenen Bildes."""
    f = dpi / 72
    with pymupdf.open(datei) as doc:
        woerter = doc[seite - 1].get_text("words")
    return [(w[4], (w[0] * f - box[0], w[1] * f - box[1], w[2] * f - box[0], w[3] * f - box[1])) for w in woerter]


def _woerter_ocr(bild: Image.Image) -> list[tuple[str, tuple]]:
    """Tesseract-Wörter mit Bounding Boxes (zwei Seitenaufteilungen, damit auch Abgesetztes gefunden wird)."""
    import belege_core as bc
    import pytesseract
    if not bc.configure_tesseract():
        return []
    grau = bc._gray(bild)
    f = 2 if max(grau.size) < 1500 else 1
    if f != 1:
        grau = bc._scale(grau, f)
    aus = []
    for psm in (4, 11):
        d = pytesseract.image_to_data(grau, lang=bc.tesseract_lang(), config=f"--psm {psm}",
                                      output_type=pytesseract.Output.DICT)
        for i, t in enumerate(d["text"]):
            if t.strip():
                x, y, w, h = (d[k][i] / f for k in ("left", "top", "width", "height"))
                aus.append((t, (x, y, x + w, y + h)))
    return aus


def _aehnlich(a: str, b: str) -> bool:
    """Gleich oder (ab 4 Zeichen, gleiche Länge) nur ein Zeichen anders – typischer OCR-Lesefehler."""
    return a == b or (len(a) == len(b) >= 4 and sum(x != y for x, y in zip(a, b)) == 1)


def _passt(feld: str, wert: str, text: str, streng: bool = False) -> bool:
    gleich = str.__eq__ if streng else _aehnlich
    if feld == "endziffer":
        return gleich(re.sub(r"[^0-9A-Z]", "", text.upper()), wert) if len(wert) >= 2 else False
    if feld == "datum":
        d = date.fromisoformat(wert)
        ziffern = re.sub(r"\D", "", text)
        return bool(re.search(r"\d[./-]\d", text)) and any(
            gleich(ziffern, d.strftime(fmt)) for fmt in ("%d%m%Y", "%d%m%y"))
    if feld == "km":
        return any(gleich(z.replace(".", ""), wert) for z in re.findall(r"\d[\d.]*\d", text))
    v = float(wert)
    ziele = [f"{v:.2f}"] + ([f"{v:.3f}"] if feld == "liter" else [])
    # Stellen vor und nach dem Komma müssen passen, sonst gilt z. B. der Literpreis 1,799 als Betrag 17,99
    return any(len(i) == len(zi) and len(n) == len(zn) and gleich(i + n, zi + zn)
               for i, n in re.findall(r"(\d+)[.,](\d{2,3})(?!\d)", text)
               for zi, zn in (z.split(".") for z in ziele))


def markierungen_finden(woerter, bedarf_liste, groesse, ki_positionen=()) -> list[dict]:
    """Rahmen (0–1 relativ zum Bild) für jedes unsichere Feld: zuerst OCR-/Text-Wörter mit dem Wert,
    sonst die Position aus der KI-Antwort, sonst die Zeile der Beschriftung (z. B. „Kilometerstand“)."""
    breite, hoehe = groesse
    aus = []
    for feld, label, wert in dict.fromkeys(bedarf_liste):
        # genaue Treffer vor solchen mit einem abweichenden Zeichen (z. B. 71,86 statt 71,96)
        boxen = [b for t, b in woerter if wert and _passt(feld, wert, t, streng=True)] or \
            [b for t, b in woerter if wert and _passt(feld, wert, t)]
        if not boxen:
            boxen = [(x0 * breite, y0 * hoehe, x1 * breite, y1 * hoehe)
                     for f, w, (x0, y0, x1, y1) in ki_positionen if f == feld and _wert(feld, w) == wert and wert]
        if not boxen and feld in _BESCHRIFTUNG:
            boxen = [(b[0], b[1] - (b[3] - b[1]) * 0.4, breite, b[3] + (b[3] - b[1]) * 0.4)
                     for t, b in woerter if _BESCHRIFTUNG[feld].match(t)][:1]
        gesehen = []
        for x0, y0, x1, y1 in boxen:
            if any(abs(x0 - g[0]) < 8 and abs(y0 - g[1]) < 8 for g in gesehen) or len(gesehen) >= 3:
                continue
            gesehen.append((x0, y0))
            box = [max(x0 - 5, 0) / breite, max(y0 - 5, 0) / hoehe,
                   min(x1 + 5, breite) / breite, min(y1 + 5, hoehe) / hoehe]
            aus.append({"feld": feld, "label": label, "wert": wert, "box": [round(v, 4) for v in box]})
    return aus


def markierungen(p: "PruefZeile", ziel: Path, bild: Image.Image | None) -> list[dict]:
    """Rahmen für die unsicheren Felder einer gelben Zeile: aus der beim Import gespeicherten <Bild>.json,
    bei älteren Prüfhinweisen per OCR auf dem Bildausschnitt."""
    gesucht = bedarf(p.endziffer, p.datum, p.liter, p.preis, p.kilometerstand, p.hinweis)
    if not gesucht:
        return []
    pfad = _vorschau_pfad(ziel, p.vorschau)
    try:
        marken = json.loads(pfad.with_suffix(".json").read_text("utf-8")) if pfad else None
    except (OSError, ValueError):
        marken = None
    if not isinstance(marken, list):
        try:
            marken = markierungen_finden(_woerter_ocr(bild), gesucht, bild.size) if bild is not None else []
        except Exception:
            marken = []
    paare = {(f, w) for f, _, w in gesucht}
    return [m for m in marken if isinstance(m, dict) and (m.get("feld"), m.get("wert")) in paare
            and isinstance(m.get("box"), list) and len(m["box"]) == 4]


def box_drehen(box, drehung: int):
    """Rahmen (0–1) passend zum im Uhrzeigersinn um drehung Grad gedrehten Bild."""
    x0, y0, x1, y1 = box
    for _ in range(drehung // 90 % 4):
        x0, y0, x1, y1 = 1 - y1, x0, 1 - y0, x1
    return x0, y0, x1, y1


# ------------------------------------------------------------------ gelbe Zeilen lesen/speichern
@dataclass
class PruefZeile:
    zeile: int
    endziffer: object
    datum: date | None
    liter: object
    preis: float | None
    kilometerstand: int | None
    hinweis: str
    vorschau: str = ""
    blatt: str = SHEET_EINTRAG
    beleg: str = ""  # Link in Spalte H auf das Einzel-PDF, z. B. "Belege_PDF/Belege_05_2026_S06.pdf"

    def ort(self) -> str:
        return ort_text((self.blatt, self.zeile))

    def quelle(self) -> tuple[str, int] | None:
        m = QUELLE_RE.search(self.hinweis)
        return (m.group(1), int(m.group(2))) if m else None


def _hinweis_aus_zelle(v) -> tuple[str, str]:
    """(Text, Link) aus "* ..." oder =HYPERLINK("Belege_Vorschau/x.png","* ...")."""
    if not isinstance(v, str):
        return "", ""
    if v.upper().startswith("=HYPERLINK("):
        teile = [t.replace('""', '"') for t in re.findall(r'"((?:[^"]|"")*)"', v)]
        args = v[len("=HYPERLINK("):]
        erster = re.match(r'\s*((?:"(?:[^"]|"")*"\s*&?\s*)+),', args)
        n = len(re.findall(r'"((?:[^"]|"")*)"', erster.group(1))) if erster else 1
        return "".join(teile[n:]), "".join(teile[:n])
    return v, ""


def ort_text(ref: tuple[str, int]) -> str:
    """("2026-01", 4) -> "Reiter 2026-01, Zeile 4"."""
    return f"Reiter {ref[0]}, Zeile {ref[1]}"


def beleg_blaetter(wb) -> list[str]:
    """Blätter mit Belegzeilen: "Eintragungen" (Zeilen ohne Datum) und die Monats-Reiter mit Belegtabelle
    (ein eigenes Blatt, das nur wie ein Monat heißt, zählt nicht)."""
    def belegtabelle(ws):
        return any([c.name for c in t.tableColumns][:len(SPALTEN)] == SPALTEN for t in ws.tables.values())
    return [n for n in wb.sheetnames if n == SHEET_EINTRAG] + sorted(
        n for n in wb.sheetnames if MONAT_RE.fullmatch(n) and belegtabelle(wb[n]))


def _zeilen_werte(ziel: Path, n: int, blatt: str = SHEET_EINTRAG) -> list:
    """Werte A, D, E, F, G der Zeile n."""
    import openpyxl
    wb = openpyxl.load_workbook(ziel)
    try:
        if blatt not in wb.sheetnames:
            return [None] * 5
        ws = wb[blatt]
        return [ws.cell(n, c).value for c in (1, 4, 5, 6, 7)]
    finally:
        wb.close()


def gelbe_zeilen(ziel: Path, fertige: bool = False) -> list[PruefZeile]:
    """Zeilen mit Prüfhinweis; fertige=True: stattdessen die fertigen (grauen) Belegzeilen ohne Prüfhinweis."""
    import openpyxl
    wb = openpyxl.load_workbook(ziel)
    try:
        aus = []
        for blatt in beleg_blaetter(wb):
            h = 8 if wb[blatt].cell(1, 8).value == LINK_TITEL else 7  # Prüfhinweis in I (ältere Dateien: H)
            for n, r in enumerate(wb[blatt].iter_rows(min_row=ERSTE_DATENZEILE, max_col=9, values_only=True),
                                  ERSTE_DATENZEILE):
                r = tuple(r) + (None,) * (9 - len(r))
                beleg = _hinweis_aus_zelle(r[7])[1] if h == 8 else ""
                text, link = _hinweis_aus_zelle(r[h])
                if text.startswith("*") == fertige:
                    continue
                if fertige:
                    if all(r[i] in (None, "") for i in (0, 3, 4, 5, 6)):
                        continue
                    text, link = "", ""
                d = r[3].date() if isinstance(r[3], datetime) else r[3] if isinstance(r[3], date) else None
                aus.append(PruefZeile(n, r[0], d, r[4], r[5], r[6], text, link, blatt, beleg))
        return aus
    finally:
        wb.close()


INDEX_DATEI = "belege_index.json"


def _index_schluessel(endziffer, datum, liter, preis) -> str:
    d = datum.date() if isinstance(datum, datetime) else datum
    teile = ("" if endziffer in (None, "") else str(endziffer).strip().upper(),
             d.isoformat() if isinstance(d, date) else "",
             liter.strip().casefold() if isinstance(liter, str) else "" if liter is None else f"{float(liter):.2f}",
             f"{float(preis):.2f}" if isinstance(preis, (int, float)) else "")
    return "|".join(teile)


def _index_pfad(ziel: Path) -> Path:
    return Path(ziel).parent / VORSCHAU_ORDNER / INDEX_DATEI


def index_laden(ziel: Path) -> dict:
    try:
        daten = json.loads(_index_pfad(ziel).read_text(encoding="utf-8"))
        return daten if isinstance(daten, dict) else {}
    except (OSError, ValueError):
        return {}


def index_merken(ziel: Path, eintraege) -> None:
    """Belegdatei und Seite je Zeile merken: eintraege = [(Zeile, Datei, Seite)]."""
    if not eintraege:
        return
    daten = index_laden(ziel)
    for z, datei, seite in eintraege:
        daten[Path(ziel).name.casefold() + "|" + _index_schluessel(z.endziffer, z.datum, z.liter, z.preis)] = \
            [str(datei), int(seite)]
    pfad = _index_pfad(ziel)
    pfad.parent.mkdir(parents=True, exist_ok=True)
    tmp = pfad.with_name(pfad.name + ".tmp")
    tmp.write_text(json.dumps(daten, ensure_ascii=False, indent=0), encoding="utf-8")
    os.replace(tmp, pfad)


def index_finden(ziel: Path, p) -> tuple[str, int]:
    daten = index_laden(ziel)
    name = Path(ziel).name.casefold()
    # Einträge ohne Dateinamen (erste Version) nur, wenn keine andere Arbeitsmappe im Ordner liegt
    allein = not any(f.name.casefold() != name and not f.name.startswith("~$")
                     for f in Path(ziel).parent.glob("*.xlsx"))
    for liter in ([p.liter, "Wäsche"] if p.liter is None else [p.liter]):  # Zusatzzeile einer Vorversion: leer
        schluessel = _index_schluessel(p.endziffer, p.datum, liter, p.preis)
        # je Ziel-Datei (mehrere im selben Ordner möglich); ohne Dateinamen: Einträge der ersten Version
        for v in (daten.get(name + "|" + schluessel), daten.get(schluessel) if allein else None):
            if isinstance(v, list) and len(v) == 2:
                return str(v[0]), int(v[1])
    return "", 0


def beleg_pdf_pfad(ziel: Path, link: str) -> Path | None:
    """Nur Links der Form Belege_PDF/<name>.pdf neben der Ziel-Datei."""
    m = re.fullmatch(rf"{BELEG_PDF_ORDNER}[/\\]([\w.-]+\.pdf)", link or "")
    return Path(ziel).parent / BELEG_PDF_ORDNER / m.group(1) if m and ".." not in m.group(1) else None


def einzel_pdf(ziel: Path, datei: Path, seite: int) -> str:
    """Seite der Belegdatei (PDF oder Bild) als eigenes PDF in Belege_PDF/ neben der Ziel-Datei; Ergebnis: Link."""
    ordner = Path(ziel).parent / BELEG_PDF_ORDNER
    ordner.mkdir(parents=True, exist_ok=True)
    src = pymupdf.open(datei)
    try:
        if not src.is_pdf:
            src = pymupdf.open("pdf", src.convert_to_pdf())
        doc = pymupdf.open()
        doc.insert_pdf(src, from_page=seite - 1, to_page=seite - 1)
        daten = doc.tobytes(garbage=3, deflate=True)
    finally:
        src.close()
    stamm = re.sub(r"[^\w-]+", "_", Path(datei).stem).strip("_") or "Beleg"
    name, n = f"{stamm}_S{seite:02d}.pdf", 1
    while (ordner / name).exists() and (ordner / name).read_bytes() != daten:  # anderer Beleg gleichen Namens
        n += 1
        name = f"{stamm}_S{seite:02d}_{n}.pdf"
    if not (ordner / name).exists():
        (ordner / name).write_bytes(daten)
    return f"{BELEG_PDF_ORDNER}/{name}"


def _vorschau_pfad(ziel: Path, link: str) -> Path | None:
    """Nur Links der Form Belege_Vorschau/<name>.png neben der Ziel-Datei (kein UNC-/absoluter Pfad)."""
    m = re.fullmatch(rf"{VORSCHAU_ORDNER}[/\\]([\w.-]+\.png)", link or "")
    return Path(ziel).parent / VORSCHAU_ORDNER / m.group(1) if m and ".." not in m.group(1) else None


OFFEN_ORDNER, FERTIG_ORDNER = "01_Offen_fuer_App", "02_Durchgelaufen"


def beleg_suchen(belege_ordner: Path | None, name: str) -> Path | None:
    """Belegdatei per Namen im Belege-Ordner finden – oder im Geschwister-Ordner „02_Durchgelaufen“,
    wohin der Import verarbeitete Dateien aus „01_Offen_fuer_App“ verschiebt."""
    # nur einfache Dateinamen, keine Netzwerk- oder absoluten Pfade aus der Arbeitsmappe
    if not belege_ordner or not name or not re.fullmatch(r"[^\\/:]+", name):
        return None
    ordner = [Path(belege_ordner)]
    if ordner[0].name.casefold() == OFFEN_ORDNER.casefold():
        ordner.append(ordner[0].parent / FERTIG_ORDNER)
    return next((o / name for o in ordner if (o / name).is_file()), None)


def bild_laden(p: PruefZeile, ziel: Path, belege_ordner: Path | None, pdf: str = "", seite: int = 0
               ) -> Image.Image | None:
    """Gespeicherter Ausschnitt, sonst die beim Import gemerkte Belegdatei bzw. die Seite aus dem Belege-Ordner
    (z. B. bei älteren Prüfhinweisen)."""
    bild = _vorschau_pfad(ziel, p.vorschau)
    if bild and bild.is_file():
        with Image.open(bild) as im:
            return im.convert("RGB")
    if pdf and seite and Path(pdf).is_file():
        try:
            return zuschneiden(seitenbild(Path(pdf), seite))
        except Exception:
            pass
    q = p.quelle()
    datei = beleg_suchen(belege_ordner, q[0]) if q else None
    if datei:
        try:
            return zuschneiden(seitenbild(datei, q[1]))
        except Exception:
            return None
    return None


def _zahl(text: str, ganz: bool = False):
    t = text.strip().replace("€", "").replace(" ", "")
    if not t:
        return None
    if ganz:
        t = t.replace(".", "")
    elif "," in t:
        t = t.replace(".", "").replace(",", ".")
    v = float(t)
    return int(round(v)) if ganz else v


def werte_lesen(endziffer: str, datum: str, liter: str, preis: str, km: str) -> Zeile:
    """Eingaben des Prüf-Fensters prüfen; ValueError mit verständlicher Meldung bei Fehlern."""
    e = endziffer.strip().upper()
    e = None if not e else int(e) if e.isdigit() else e
    d = None
    if datum.strip():
        for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y"):
            try:
                d = datetime.strptime(datum.strip(), fmt).date()
                break
            except ValueError:
                pass
        else:
            raise ValueError("Datum bitte als TT.MM.JJJJ eingeben.")
    l_text = liter.strip()
    try:
        l_wert = _zahl(l_text) if l_text and re.fullmatch(r"[\d.,\s]+", l_text) else (l_text or None)
        p_wert = _zahl(preis)
    except ValueError:
        raise ValueError("Liter und Preis bitte als Zahl eingeben, z. B. 56,37.") from None
    try:
        k_wert = _zahl(km, ganz=True)
    except ValueError:
        raise ValueError("Kilometerstand bitte als ganze Zahl eingeben.") from None
    return Zeile(e, d, l_wert, p_wert, k_wert)


def _werte_gleich(p: PruefZeile, werte) -> bool:
    """Stehen in der Zeile (A, D, E, F, G) noch die Werte von p?"""
    def norm(v):
        if isinstance(v, datetime):
            return v.date()
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return round(float(v), 2)
        if isinstance(v, str):
            t = v.strip().upper()
            return norm(float(t)) if re.fullmatch(r"\d+(\.\d+)?", t) else t or None
        return v
    soll = (p.endziffer, p.datum, p.liter, p.preis, p.kilometerstand)
    return all(norm(a) == norm(b) for a, b in zip(soll, werte))


def _in_offenem_excel_speichern(ziel: Path, n: int, z: Zeile, fz, pruefen=lambda hinweis, werte=None: None,
                                blatt: str = SHEET_EINTRAG) -> bool:
    """Ist die Ziel-Datei in Excel geöffnet (Windows), dort direkt ändern und speichern. False = nicht offen."""
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return False
    pythoncom.CoInitialize()
    try:
        try:
            xl = win32com.client.GetActiveObject("Excel.Application")
        except Exception:
            return False
        ziel_norm = os.path.normcase(str(Path(ziel).resolve()))
        wb = next((w for w in xl.Workbooks if os.path.normcase(str(w.FullName)) == ziel_norm), None)
        if wb is None:
            return False
        if (monat(z.datum) if z.datum else SHEET_EINTRAG) != blatt:
            raise VorlagenFehler(f"Mit diesem Datum gehört der Beleg in den Reiter "
                                 f"{monat(z.datum) if z.datum else SHEET_EINTRAG}. Dafür bitte "
                                 f"{Path(ziel).name} in Excel speichern und schließen, dann erneut speichern.")
        ws = wb.Worksheets(blatt)
        d = ws.Range(f"D{n}").Value
        h = "I" if ws.Range("H1").Value == LINK_TITEL else "H"
        pruefen(str(ws.Range(f"{h}{n}").Value or ""), [ws.Range(f"A{n}").Value,
                                                    datetime(d.year, d.month, d.day) if hasattr(d, "year") else d,
                                                    ws.Range(f"E{n}").Value, ws.Range(f"F{n}").Value,
                                                    ws.Range(f"G{n}").Value])
        sicherung_anlegen(ziel)
        werte = {"A": fz.endziffer if fz else z.endziffer,
                 "D": datetime(z.datum.year, z.datum.month, z.datum.day) if z.datum else None,
                 "E": z.liter, "F": z.preis, "G": z.kilometerstand}
        try:
            for col, v in werte.items():
                if v in (None, ""):
                    ws.Range(f"{col}{n}").ClearContents()
                else:
                    ws.Range(f"{col}{n}").Value = v
            ws.Range(f"{h}{n}").ClearContents()
            wb.Save()
        except Exception as exc:
            raise VorlagenFehler("Excel nimmt die Änderung gerade nicht an (z. B. weil eine Zelle bearbeitet wird). "
                                 f"Bitte in Excel die Eingabe beenden und erneut speichern. ({exc})") from None
        return True
    finally:
        pythoncom.CoUninitialize()


KORREKTUREN = "korrekturen.json"


def _korrekturen_datei(ziel: Path) -> Path:
    return Path(ziel).parent / VORSCHAU_ORDNER / KORREKTUREN


def _korrektur_merken(ziel: Path, alt: PruefZeile, endziffer=None) -> None:
    """Die ursprünglich gelesenen Werte merken, damit ein erneuter Import desselben Scans sie nicht wieder einträgt.
    Fehlte die Endziffer, zusätzlich mit der ergänzten Endziffer (der Import ordnet sie evtl. über den KM-Verlauf zu)."""
    datei = _korrekturen_datei(ziel)
    try:
        daten = json.loads(datei.read_text("utf-8"))
    except (OSError, ValueError):
        daten = {}
    liste = daten.setdefault(Path(ziel).name, [])
    endziffern = [alt.endziffer] + ([endziffer] if alt.endziffer in (None, "", 0, "0") and endziffer else [])
    neu = [e for e in ([ez, alt.datum.isoformat() if alt.datum else None, alt.liter, alt.preis] for ez in endziffern)
           if e not in liste]
    if neu:
        liste.extend(neu)
        datei.parent.mkdir(parents=True, exist_ok=True)
        datei.write_text(json.dumps(daten, ensure_ascii=False, indent=1), "utf-8")


def korrekturen_loeschen(ziel: Path) -> None:
    """Neue Ziel-Datei: einen Korrekturverlauf einer früheren Datei gleichen Namens verwerfen."""
    datei = _korrekturen_datei(ziel)
    try:
        daten = json.loads(datei.read_text("utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(daten, dict) and daten.pop(Path(ziel).name, None) is not None:
        datei.write_text(json.dumps(daten, ensure_ascii=False, indent=1), "utf-8")


def korrekturen_laden(ziel: Path) -> list[tuple]:
    """Schlüssel (Endziffer, Datum, Liter, Preis) der im Prüf-Assistenten korrigierten Original-Werte."""
    try:
        liste = json.loads(_korrekturen_datei(ziel).read_text("utf-8")).get(Path(ziel).name, [])
        return [Zeile(e, date.fromisoformat(d) if d else None, l, p).key() for e, d, l, p in liste]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def zeile_speichern(ziel: Path, n: int, z: Zeile, erwartet: PruefZeile | None = None, log=lambda m: None,
                    original: PruefZeile | None = None, blatt: str | None = None, umgezogen: dict | None = None) -> str:
    """Zeile n in der Ziel-Datei ersetzen und den Prüfhinweis (gelb) entfernen. erwartet: die geprüfte Zeile –
    steht dort inzwischen ein anderer Beleg (z. B. nach Sortieren), wird nichts geändert. original: die ursprünglich
    importierten Werte (beim erneuten Speichern nach „Zurück“), sonst erwartet.
    blatt: Reiter der Zeile (sonst der von erwartet). Passt das Datum zu einem anderen Monat, zieht die Zeile in dessen
    Reiter um; umgezogen erhält dann {(Blatt, Zeile) alt: neu} aller dabei verschobenen Zeilen.
    Gibt "excel" (im geöffneten Excel geändert) oder "datei" zurück."""
    from verarbeitung import _ziel_sperre, pruefe_ziel_frei
    ziel = Path(ziel)
    blatt = blatt or (erwartet.blatt if erwartet is not None else SHEET_EINTRAG)

    def pruefen(hinweis, werte=None):
        # schon gespeicherte Zeile (H leer, z. B. nach „Zurück“): zusätzlich die gespeicherten Werte vergleichen
        if erwartet is not None and ((hinweis or "") != erwartet.hinweis or not erwartet.hinweis and (
                werte is None or not _werte_gleich(erwartet, werte))):
            raise VorlagenFehler(f"In {ort_text((blatt, n))} steht nicht mehr der geprüfte Beleg (Tabelle sortiert oder "
                                 "geändert?). Bitte das Prüf-Fenster schließen und neu öffnen.")
    fz = ExcelVorlage(ziel).endziffer_bekannt(z.endziffer) if z.endziffer not in (None, "") else None
    if _in_offenem_excel_speichern(ziel, n, z, fz, pruefen, blatt):
        art = "excel"
    else:
        with _ziel_sperre(ziel, log):
            pruefe_ziel_frei(ziel)
            pruefen(next((p.hinweis for p in gelbe_zeilen(ziel) if (p.blatt, p.zeile) == (blatt, n)), None),
                    _zeilen_werte(ziel, n, blatt))
            excel = ExcelVorlage(ziel)  # erst unter der Sperre lesen
            excel.speichern(ziel, [], anhaengen=True, aktualisieren={(blatt, n): z})
            if umgezogen is not None:
                umgezogen.update(excel.umgezogen)
        art = "datei"
    original = original or erwartet
    if original is not None and Zeile(original.endziffer, original.datum, original.liter, original.preis).key() \
            != replace(z, endziffer=fz.endziffer if fz else z.endziffer).key():
        _korrektur_merken(ziel, original, fz.endziffer if fz else z.endziffer)
    return art


# ------------------------------------------------------------------ Fenster
# ---------------------------------------------------------------- Markieren & Zuordnen

FELD_NAMEN = {"endziffer": "Endziffer", "datum": "Datum", "liter": "Liter", "preis": "Preis / Summe",
              "km": "Kilometerstand"}


def _komma(v: float, stellen: int = 2) -> str:
    return f"{v:.{stellen}f}".replace(".", ",")


def wert_bereinigen(feld: str, text: str) -> str | None:
    """OCR-Text eines markierten Bereichs in den Wert für das Eingabefeld umwandeln (None = nichts Passendes)."""
    import belege_core as bc
    text = (text or "").strip()
    if not text:
        return None
    if feld == "datum":
        d = bc.parse_date(text)
        return d.strftime("%d.%m.%Y") if d else None
    if feld == "endziffer":
        text = re.sub(r"(?<=\d)[€£](?!\w)", "E", text.upper())  # verlesenes "E" nach der Endziffer
        m = bc.PLATE_ANYWHERE.search(text)
        roh = m.group(1) if m else text
        roh = re.sub(r"[^0-9A-Z]", "", roh)
        m = re.search(r"\d{1,4}[A-Z]?$", roh) or re.search(r"\d{1,4}[A-Z]?", roh)
        return m.group(0) if m else None
    if feld == "liter":
        m = bc.QTY.search(text)
        zahlen = [m.group(1)] if m else re.findall(r"(?<![\d.,])\d{1,3}[.,]\d{2,3}(?![\d.,]*\s*(?:€|EUR|E)?\s*/)", text)
        if not zahlen:
            return None
        roh = zahlen[0].replace(".", ",")
        return roh if len(roh.split(",")[1]) == 3 else _komma(bc.to_float(zahlen[0]))
    if feld == "preis":
        werte = bc.betraege(text) or bc.amounts(text)
        return _komma(max(werte)) if werte else None
    if feld == "km":
        kandidaten = []
        for t in re.findall(r"[0-9OoIlSB][0-9OoIlSB.\s]{1,10}[0-9OoIlSB]", text):
            if sum(c.isdigit() for c in t) < 2:
                continue
            ziffern = re.sub(r"\D", "", t.translate(bc.DIGIT_MAP))
            if 3 <= len(ziffern) <= 7:
                kandidaten.append(ziffern)
        return str(int(max(kandidaten, key=len))) if kandidaten else None
    return None


def bereich_lesen(bild: Image.Image, feld: str) -> tuple[str | None, str]:
    """Nur den markierten Bildausschnitt per OCR lesen: (bereinigter Wert, gelesener Text)."""
    import belege_core as bc
    import pytesseract
    if not bc.configure_tesseract():
        raise RuntimeError("Tesseract nicht gefunden.")
    grau = bc._gray(bild)
    f = max(1.0, min(4.0, 90 / max(grau.height, 1)))  # kleine Ausschnitte für die OCR vergrößern
    if f > 1:
        grau = bc._scale(grau, f)
    grau = ImageOps.expand(grau, border=20, fill=255)
    texte = []
    for psm in ((7, 6) if grau.width > 2.5 * grau.height else (6, 7)):
        for vorlage in (grau, grau.point(lambda v: 255 if v > 150 else 0)):
            text = pytesseract.image_to_string(vorlage, lang=bc.tesseract_lang(), config=f"--psm {psm}").strip()
            texte.append(text)
            wert = wert_bereinigen(feld, text)
            if wert:
                return wert, text
    return None, next((t for t in texte if t), "")


ARTEN = ("Kraftstoff", "Wäsche", "Gas")


def monat_von(p: PruefZeile) -> str:
    return "ohne Datum" if p.blatt == SHEET_EINTRAG else p.blatt


class PruefFenster:
    BREITE, HOEHE = 450, 750
    FELDER = [("endziffer", "Endziffer"), ("datum", "Datum (TT.MM.JJJJ)"), ("liter", "Liter"),
              ("preis", "Preis (€)"), ("km", "Kilometerstand")]

    def __init__(self, master, ziel: Path | None = None, belege_ordner: Path | None = None,
                 bei_aenderung=lambda: None, eintraege=None):
        """Gelbe Zeilen einer Ziel-Datei – oder (eintraege) die offenen Belege aus offene_liste, auch aus
        mehreren Ziel-Dateien; gespeicherte werden dort entfernt, übersprungene bleiben offen."""
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.belege_ordner, self.bei_aenderung = belege_ordner, bei_aenderung
        if eintraege is None:
            self.zeilen = gelbe_zeilen(Path(ziel))
            self.ziele, self.eintraege = [Path(ziel)] * len(self.zeilen), [None] * len(self.zeilen)
        else:
            self.zeilen = [e.pruefzeile() for e in eintraege]
            self.ziele, self.eintraege = [Path(e.ziel) for e in eintraege], list(eintraege)
        self.ziel = self.ziele[0] if self.ziele else (Path(ziel) if ziel else None)
        # alle Belege der Sitzung: [Zeile, Ziel-Datei, offener Eintrag, fertig (grau)]; angezeigt wird self._idx
        self._alle = [[p, z, e, False] for p, z, e in zip(self.zeilen, self.ziele, self.eintraege)]
        self._idx = list(range(len(self._alle)))
        self._fertig_ziele = list(dict.fromkeys(self.ziele + ([Path(ziel)] if ziel else [])))
        self._fertige_geladen = False
        self.pos = 0
        # Verlauf der Sitzung für „Zurück“: besuchte Positionen; je Position Bild/Markierungen der ersten Anzeige,
        # die ursprüngliche gelbe Zeile und der Stand "gespeichert"/"übersprungen"
        self.verlauf: list[int] = []
        self.anzeige: dict[int, tuple] = {}
        self.originale: dict[int, PruefZeile] = {}
        self.stand: dict[int, str] = {}
        self.bild: Image.Image | None = None
        self.zoom, self.drehung, self.auto_einpassen, self.auto_marke = 1.0, 0, True, False
        self._foto = None
        self.marken: list[dict] = []
        self.aktiv = -1  # Index der zuletzt angesprungenen Markierung

        w = self.win = tk.Toplevel(master)
        w.title("Gelbe Belege korrigieren")
        faktor = max(w.winfo_fpixels("1i") / 96, 1.0)  # Windows-Skalierung 125 %/150 %: Fenster mitwachsen lassen
        breite = min(round(self.BREITE * faktor), w.winfo_screenwidth())
        h = min(round(self.HOEHE * faktor), w.winfo_screenheight() - round(80 * faktor))
        x = max(w.winfo_screenwidth() - breite - 10, 0)
        w.geometry(f"{breite}x{h}+{x}+10")
        w.attributes("-topmost", True)
        w.minsize(round(360 * faktor), round(500 * faktor))
        auswahl = ttk.Frame(w)
        auswahl.pack(fill="x", padx=8, pady=(6, 0))
        ttk.Label(auswahl, text="Monat:").pack(side="left")
        self.monat = tk.StringVar(value="Alle")
        self.monat_box = ttk.Combobox(auswahl, textvariable=self.monat, values=["Alle"], state="readonly", width=11)
        self.monat_box.pack(side="left", padx=(4, 8))
        self.monat_box.bind("<<ComboboxSelected>>", lambda _e: self._filtern())
        self.fertige = tk.BooleanVar(value=False)
        ttk.Checkbutton(auswahl, text="auch fertige (graue) Belege", variable=self.fertige,
                        command=self._filtern).pack(side="left")
        self.titel = tk.StringVar()
        ttk.Label(w, textvariable=self.titel, font=("Segoe UI", 10, "bold"), wraplength=breite - 20
                  ).pack(anchor="w", padx=8, pady=(6, 0))
        self.hinweis = ttk.Label(w, wraplength=breite - 20, foreground="#8a5a00")
        self.hinweis.pack(anchor="w", padx=8)
        self.marken_info = ttk.Label(w, wraplength=breite - 20, foreground="#b00000")
        self.marken_info.pack(anchor="w", padx=8)
        w.bind("<Configure>", lambda e: e.widget is w and [
            lbl.configure(wraplength=max(e.width - 20, 100)) for lbl in (self.hinweis, self.marken_info)])
        # Felder und Knöpfe zuerst von unten packen, damit bei wenig Platz nur das Bild kleiner wird
        knoepfe = ttk.Frame(w)
        knoepfe.pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        form = ttk.Frame(w)
        form.pack(side="bottom", fill="x", padx=8, pady=6)
        werkzeug = ttk.Frame(w)
        werkzeug.pack(side="bottom", fill="x", padx=8)
        ttk.Label(w, text="Rahmen aufziehen = Wert auslesen · rechte Maustaste = Bild verschieben",
                  foreground="#555555").pack(side="bottom", anchor="w", padx=8)
        self.canvas = tk.Canvas(w, background="#d9d9d9", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=8, pady=4)
        ttk.Button(werkzeug, text="⟳ 90° drehen", command=self._drehen).pack(side="left")
        ttk.Button(werkzeug, text="Einpassen", command=self._einpassen).pack(side="left", padx=4)
        ttk.Button(werkzeug, text="+", width=3, command=lambda: self._zoomen(1.25)).pack(side="left")
        ttk.Button(werkzeug, text="−", width=3, command=lambda: self._zoomen(0.8)).pack(side="left", padx=(2, 4))
        self.marke_btn = ttk.Button(werkzeug, text="Markierte Stelle", command=lambda: self._zu_markierung())
        self.marke_btn.pack(side="left")

        form.columnconfigure(1, weight=1)
        self.felder, self.beschriftungen = {}, {}
        self.art = tk.StringVar(value=ARTEN[0])
        i = 0
        for key, label in self.FELDER:
            if key == "liter":  # Art der Position: Wäsche ohne Tippen, bei Gas nur die kg-Zahl
                ttk.Label(form, text="Art").grid(row=i, column=0, sticky="w", pady=1)
                self.art_box = ttk.Combobox(form, textvariable=self.art, values=ARTEN, state="readonly")
                self.art_box.grid(row=i, column=1, sticky="ew", padx=(6, 0), pady=1)
                self.art_box.bind("<<ComboboxSelected>>", lambda _e: self._art_gewaehlt())
                i += 1
            self.beschriftungen[key] = lbl = ttk.Label(form, text=label)
            lbl.grid(row=i, column=0, sticky="w", pady=1)
            var = tk.StringVar()
            e = ttk.Entry(form, textvariable=var)
            e.grid(row=i, column=1, sticky="ew", padx=(6, 0), pady=1)
            if key == "liter":
                self.liter_eingabe = e
            i += 1
            e.bind("<FocusIn>", lambda _e, k=key: self._zu_markierung(k, nur_feld=True))
            self.felder[key] = var
        self.speichern_btn = ttk.Button(knoepfe, text="Speichern & Nächster", command=self._speichern)
        self.speichern_btn.pack(side="left")
        ttk.Button(knoepfe, text="Überspringen", command=self._ueberspringen).pack(side="left", padx=4)
        self.zurueck_btn = ttk.Button(knoepfe, text="◀ Zurück", command=self._zurueck, state="disabled")
        self.zurueck_btn.pack(side="left")
        ttk.Button(knoepfe, text="Schließen", command=w.destroy).pack(side="right")

        # Tastatur: Enter = Speichern & Nächster, Pfeil links = Zurück (im Eingabefeld: Alt+Pfeil links), Esc = Überspringen
        w.bind("<Return>", lambda _e: self._speichern())
        w.bind("<KP_Enter>", lambda _e: self._speichern())
        w.bind("<Escape>", lambda _e: self._ueberspringen())
        w.bind("<Left>", self._links)
        w.bind("<Alt-Left>", lambda _e: self._zurueck())
        self.canvas.bind("<Configure>", lambda _e: self._anpassen())
        self.canvas.bind("<MouseWheel>", lambda e: self._zoomen(1.15 if e.delta > 0 else 1 / 1.15))
        self.canvas.bind("<Button-4>", lambda _e: self._zoomen(1.15))
        self.canvas.bind("<Button-5>", lambda _e: self._zoomen(1 / 1.15))
        self._auswahl, self.auswahl_box = None, None
        self.canvas.bind("<ButtonPress-1>", self._auswahl_start)
        self.canvas.bind("<B1-Motion>", self._auswahl_ziehen)
        self.canvas.bind("<ButtonRelease-1>", self._auswahl_ende)
        for taste in (2, 3):
            self.canvas.bind(f"<ButtonPress-{taste}>", lambda e: self.canvas.scan_mark(e.x, e.y))
            self.canvas.bind(f"<B{taste}-Motion>", lambda e: self.canvas.scan_dragto(e.x, e.y, gain=1))
        self._filtern()

    # Auswahl nach Monat / fertige Belege
    def _filtern(self):
        """Angezeigte Belege nach Monat und „auch fertige“ neu zusammenstellen; der Stand der Sitzung bleibt."""
        for k, i in enumerate(self._idx):
            self._alle[i][:3] = [self.zeilen[k], self.ziele[k], self.eintraege[k]]
            if self.stand.get(k) == "gespeichert":
                self._alle[i][3] = True
        if self.fertige.get() and not self._fertige_geladen:
            bekannt = {(str(a[1]), a[0].blatt, a[0].zeile) for a in self._alle}
            for z in self._fertig_ziele:
                try:
                    zeilen = gelbe_zeilen(z, fertige=True)
                except Exception:
                    continue
                self._alle += [[p, z, None, True] for p in zeilen if (str(z), p.blatt, p.zeile) not in bekannt]
            self._fertige_geladen = True
        zeigen = [i for i, a in enumerate(self._alle) if self.fertige.get() or not a[3]]
        monate = sorted({monat_von(self._alle[i][0]) for i in zeigen})
        self.monat_box.configure(values=["Alle"] + monate)
        if self.monat.get() not in monate:
            self.monat.set("Alle")
        m = self.monat.get()
        self._idx = [i for i in zeigen if m == "Alle" or monat_von(self._alle[i][0]) == m]
        self.zeilen = [self._alle[i][0] for i in self._idx]
        self.ziele = [self._alle[i][1] for i in self._idx]
        self.eintraege = [self._alle[i][2] for i in self._idx]
        self.pos, self.verlauf, self.anzeige, self.originale, self.stand = 0, [], {}, {}, {}
        self._laden()

    def _feld_label(self, key: str) -> str:
        return "Gas (kg)" if key == "liter" and self.art.get() == "Gas" else dict(self.FELDER)[key]

    def _art_gewaehlt(self, art: str | None = None):
        """Wäsche: Liter-Spalte „Wäsche“ (Feld gesperrt); Kraftstoff/Gas: Zahl (Liter bzw. kg)."""
        if art:
            self.art.set(art)
        var, zahl = self.felder["liter"], re.fullmatch(r"[\d.,\s]*", self.felder["liter"].get())
        if self.art.get() == "Wäsche":
            if art is None or zahl:
                var.set("Wäsche")
            self.liter_eingabe.configure(state="disabled")
        else:
            if not zahl:
                var.set("")
            self.liter_eingabe.configure(state="normal")
        lbl = self.beschriftungen["liter"]
        lbl.configure(text=self._feld_label("liter") + (" ?" if str(lbl.cget("text")).endswith(" ?") else ""))

    # Anzeige
    @property
    def uebersprungen(self) -> int:
        return sum(1 for v in self.stand.values() if v == "übersprungen")

    def _laden(self):
        self.zurueck_btn.configure(state="normal" if self.verlauf else "disabled")
        if self.pos >= len(self.zeilen):
            self.titel.set(f"Keine weiteren gelben Belege – {self.uebersprungen} übersprungen, noch offen."
                           if self.uebersprungen else "Keine gelben Belege mehr – alles geprüft.")
            self.hinweis.configure(text="")
            self.bild = None
            self.marken = []
            self.marken_info.configure(text="")
            self.canvas.delete("all")
            self.speichern_btn.configure(state="disabled")
            for var in self.felder.values():
                var.set("")
            return
        self.speichern_btn.configure(state="normal")
        p, self.ziel, eintrag = self.zeilen[self.pos], self.ziele[self.pos], self.eintraege[self.pos]
        original = self.originale.setdefault(self.pos, p)
        stand = self.stand.get(self.pos)
        datei = f"{self.ziel.name}, " if len(set(self.ziele)) > 1 else ""
        self.titel.set(f"Beleg {self.pos + 1} von {len(self.zeilen)} – {datei}{p.ort()}"
                       + (f" ({stand})" if stand else ""))
        self.hinweis.configure(text=(original.hinweis.removeprefix("* ") or "Fertiger Beleg ohne Prüfhinweis.") + (
            f"\nBereits gespeichert – erneutes Speichern ändert dieselbe Zeile ({p.ort()})."
            if stand == "gespeichert" else ""))
        def zahl(v, stellen=2):
            return "" if v is None else v if isinstance(v, str) else f"{v:.{stellen}f}".replace(".", ",")
        self.felder["endziffer"].set("" if p.endziffer is None else str(p.endziffer))
        self.felder["datum"].set(p.datum.strftime("%d.%m.%Y") if p.datum else "")
        self.felder["liter"].set(zahl(p.liter))
        self.art.set("Wäsche" if isinstance(p.liter, str) else "Kraftstoff")
        self.liter_eingabe.configure(state="disabled" if isinstance(p.liter, str) else "normal")
        self.felder["preis"].set(zahl(p.preis))
        km = p.kilometerstand  # kann in Excel auch Text oder eine Formel sein
        self.felder["km"].set("" if km is None else str(int(km)) if isinstance(km, (int, float)) else str(km))
        if self.pos not in self.anzeige:
            quelle = (eintrag.pdf, eintrag.seite) if eintrag else index_finden(self.ziel, p)
            einzel = beleg_pdf_pfad(self.ziel, p.beleg)
            if not (quelle[0] and Path(quelle[0]).is_file()) and einzel and einzel.is_file():
                quelle = (str(einzel), 1)  # Einzel-PDF aus Spalte H
            bild = bild_laden(p, self.ziel, self.belege_ordner, *quelle)
            gemerkt = [m for m in eintrag.marken if isinstance(m, dict)] if eintrag and eintrag.marken else None
            self.anzeige[self.pos] = (bild, gemerkt or markierungen(p, self.ziel, bild))
        self.bild, marken = self.anzeige[self.pos]
        self.marken, self.aktiv = [dict(m) for m in marken], -1
        self._felder_kennzeichnen(original)
        self.drehung = 0
        # bis zum ersten eigenen Zoomen der Fenstergröße folgen (auch beim ersten Anzeigen)
        self.auto_einpassen, self.auto_marke = True, bool(self.marken)
        self._anpassen()

    def _anpassen(self):
        """Ansicht an die Fenstergröße anpassen: auf die markierte Stelle zoomen bzw. ganze Seite einpassen."""
        if self.auto_marke:
            self._zu_markierung(index=max(self.aktiv, 0))
        elif self.auto_einpassen:
            self._einpassen()
        else:
            self._zeichnen()

    def _felder_kennzeichnen(self, p: PruefZeile):
        """Unsichere und fehlende Felder in der Eingabe hervorheben; Zeile über dem Bild nennt die Rahmen."""
        unsicher = {f: label for f, label, _ in bedarf(p.endziffer, p.datum, p.liter, p.preis, p.kilometerstand,
                                                        p.hinweis)}
        fehlt = fehlende_felder(p.hinweis)
        for key, _ in self.FELDER:
            markiert = key in unsicher or key in fehlt
            self.beschriftungen[key].configure(text=self._feld_label(key) + (" ?" if markiert else ""),
                                               foreground="#b00000" if markiert else "")
        gerahmt = list(dict.fromkeys(m["label"] for m in self.marken))
        ohne = [label for f, label in unsicher.items() if f not in {m["feld"] for m in self.marken}]
        ohne += [label for key, label in self.FELDER if key in fehlt and key not in unsicher]
        teile = ([f"Im Bild markiert: {', '.join(gerahmt)}"] if gerahmt else []) + \
            ([f"Ohne Position im Bild: {', '.join(ohne)}"] if ohne else [])
        self.marken_info.configure(text=" · ".join(teile), foreground="#b00000")
        self.marke_btn.configure(state="normal" if self.marken else "disabled")

    def _einpassen(self):
        if self.bild is None:
            return self._zeichnen()
        b = self._gedreht()
        cw, ch = max(self.canvas.winfo_width(), 50), max(self.canvas.winfo_height(), 50)
        self.auto_einpassen, self.auto_marke = True, False
        self.zoom = min(cw / b.width, ch / b.height)
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)
        self._zeichnen()

    def _gedreht(self) -> Image.Image:
        return self.bild.rotate(-self.drehung, expand=True) if self.drehung else self.bild

    def _zeichnen(self):
        from PIL import ImageTk
        self.canvas.delete("all")
        if self.bild is None:
            self.canvas.create_text(self.canvas.winfo_width() // 2, 40, text="Kein Bild zum Beleg gefunden")
            return
        b = self._gedreht()
        groesse = (max(int(b.width * self.zoom), 1), max(int(b.height * self.zoom), 1))
        self._foto = ImageTk.PhotoImage(b.resize(groesse, Image.LANCZOS))
        self.canvas.create_image(0, 0, anchor="nw", image=self._foto)
        self.canvas.configure(scrollregion=(0, 0) + groesse)
        for i, m in enumerate(self.marken):
            x0, y0, x1, y1 = box_drehen(m["box"], self.drehung)
            x0, x1, y0, y1 = x0 * groesse[0], x1 * groesse[0], y0 * groesse[1], y1 * groesse[1]
            farbe = "#e00000" if i == self.aktiv or self.aktiv < 0 else "#f0a000"
            self.canvas.create_rectangle(x0, y0, x1, y1, outline=farbe, width=3 if i == self.aktiv else 2,
                                         tags="markierung")
            text = self.canvas.create_text(x0 + 3, y0 - 2 if y0 > 16 else y1 + 2, anchor="sw" if y0 > 16 else "nw",
                                           text=m["label"], fill="white", font=("Segoe UI", 8, "bold"),
                                           tags="markierung")
            hinter = self.canvas.create_rectangle(self.canvas.bbox(text), fill=farbe, outline=farbe,
                                                  tags="markierung")
            self.canvas.tag_lower(hinter, text)

    def _zu_markierung(self, feld: str | None = None, nur_feld: bool = False, index: int | None = None):
        """Auf die nächste (bzw. die zum Feld gehörende) markierte Stelle zoomen."""
        if self.bild is None or not self.marken:
            return
        if index is not None:
            self.aktiv = index
        else:
            kandidaten = [i for i, m in enumerate(self.marken) if feld is None or m["feld"] == feld]
            if not kandidaten:
                if nur_feld:
                    return
                kandidaten = list(range(len(self.marken)))
            if not (nur_feld and self.aktiv in kandidaten):  # Klick ins schon gezeigte Feld: Stelle behalten
                self.aktiv = next((i for i in kandidaten if i > self.aktiv), kandidaten[0])
            self.auto_marke = True
        b = self._gedreht()
        x0, y0, x1, y1 = box_drehen(self.marken[self.aktiv]["box"], self.drehung)
        x0, x1, y0, y1 = x0 * b.width, x1 * b.width, y0 * b.height, y1 * b.height
        cw, ch = max(self.canvas.winfo_width(), 50), max(self.canvas.winfo_height(), 50)
        passend = min(cw / b.width, ch / b.height)
        self.zoom = min(max(min(cw / (x1 - x0 + 160), ch / (y1 - y0 + 160)), passend), 4.0)
        self.auto_einpassen = False
        self._zeichnen()
        gw, gh = b.width * self.zoom, b.height * self.zoom
        self.canvas.xview_moveto(max(((x0 + x1) / 2 * self.zoom - cw / 2) / gw, 0))
        self.canvas.yview_moveto(max(((y0 + y1) / 2 * self.zoom - ch / 2) / gh, 0))

    def _zoomen(self, faktor):
        if self.bild is not None:
            self.auto_einpassen = self.auto_marke = False
            self.zoom = min(max(self.zoom * faktor, 0.05), 6.0)
            self._zeichnen()

    def _drehen(self):
        if self.bild is not None:
            self.drehung = (self.drehung + 90) % 360
            if self.auto_marke:
                self._zu_markierung(index=max(self.aktiv, 0))
            else:
                self._einpassen()

    # Markieren & Zuordnen
    def _auswahl_start(self, e):
        if self.bild is None:
            return
        x, y = self.canvas.canvasx(e.x), self.canvas.canvasy(e.y)
        self._auswahl = (x, y)
        self.canvas.delete("auswahl")
        self.canvas.create_rectangle(x, y, x, y, outline="#0060d0", width=2, dash=(4, 2), tags="auswahl")

    def _auswahl_ziehen(self, e):
        if self._auswahl:
            self.canvas.coords("auswahl", *self._auswahl, self.canvas.canvasx(e.x), self.canvas.canvasy(e.y))

    def _auswahl_ende(self, e):
        """Rahmen fertig: Auswahlmenü am Rahmen, welches Feld der markierte Bereich enthält."""
        if not self._auswahl:
            return
        (x0, y0), self._auswahl = self._auswahl, None
        x1, y1 = self.canvas.canvasx(e.x), self.canvas.canvasy(e.y)
        b = self._gedreht()
        box = (max(min(x0, x1) / self.zoom, 0), max(min(y0, y1) / self.zoom, 0),
               min(max(x0, x1) / self.zoom, b.width), min(max(y0, y1) / self.zoom, b.height))
        if abs(x1 - x0) < 6 or abs(y1 - y0) < 6 or box[2] - box[0] < 3 or box[3] - box[1] < 3:
            self.canvas.delete("auswahl")
            return
        self.auswahl_box = box
        menue = self.tk.Menu(self.win, tearoff=0)
        for key, _ in self.FELDER:
            menue.add_command(label=FELD_NAMEN[key], command=lambda k=key: self.bereich_zuordnen(k))
        menue.add_separator()
        menue.add_command(label="Abbrechen", command=lambda: self.canvas.delete("auswahl"))
        try:
            menue.tk_popup(e.x_root, e.y_root)
        finally:
            menue.grab_release()

    def bereich_zuordnen(self, feld: str, box=None):
        """Markierten Bildausschnitt per OCR lesen und den bereinigten Wert ins Eingabefeld schreiben."""
        box = box or self.auswahl_box
        if self.bild is None or not box:
            return None
        ausschnitt = self._gedreht().crop(tuple(int(round(v)) for v in box))
        name = FELD_NAMEN[feld]
        try:
            wert, gelesen = bereich_lesen(ausschnitt, feld)
        except Exception as exc:
            self.marken_info.configure(text=f"Markierung nicht lesbar: {exc}", foreground="#b00000")
            return None
        if wert is None:
            self.marken_info.configure(
                text=f"Im markierten Bereich kein Wert für {name} erkannt"
                     + (f" (gelesen: „{' '.join(gelesen.split())[:40]}“)." if gelesen else "."), foreground="#b00000")
            return None
        if feld == "liter" and self.art.get() == "Wäsche":  # Zahl gelesen: Kraftstoff statt Wäsche
            self._art_gewaehlt("Kraftstoff")
        self.felder[feld].set(wert)
        self.beschriftungen[feld].configure(foreground="#006000")
        self.marken_info.configure(text=f"{name} aus Markierung übernommen: {wert}", foreground="#006000")
        self.canvas.delete("auswahl")
        return wert

    # Aktionen
    def _ueberspringen(self):
        if self.pos < len(self.zeilen):
            self.stand.setdefault(self.pos, "übersprungen")  # ein schon gespeicherter Beleg bleibt gespeichert
        self._weiter()

    def _weiter(self):
        self.verlauf.append(self.pos)
        self.pos += 1
        self._laden()

    def _links(self, e):
        """Pfeil links: Zurück – außer im Eingabefeld, dort bewegt er den Cursor."""
        if not isinstance(e.widget, (self.tk.Entry, self.tk.ttk.Entry)):
            self._zurueck()

    def _zurueck(self):
        """Den zuletzt bearbeiteten/übersprungenen Beleg der Sitzung mit Bild, Markierungen und Werten neu laden."""
        if self.verlauf:
            self.pos = self.verlauf.pop()
            self._laden()

    def _speichern(self):
        from tkinter import messagebox
        if self.pos >= len(self.zeilen):
            return
        f = {k: v.get() for k, v in self.felder.items()}
        try:
            z = werte_lesen(f["endziffer"], f["datum"], f["liter"], f["preis"], f["km"])
            alt = self.zeilen[self.pos]
            eintrag = self.eintraege[self.pos]
            quelle = (eintrag.pdf, eintrag.seite) if eintrag else index_finden(self.ziel, alt)
            umgezogen: dict = {}
            zeile_speichern(self.ziel, alt.zeile, z, erwartet=alt, original=self.originale.get(self.pos),
                            umgezogen=umgezogen)
        except (ValueError, VorlagenFehler, OSError) as exc:
            return messagebox.showerror("Nicht gespeichert", str(exc), parent=self.win)
        # gespeicherter Stand (Spalte H ist jetzt leer): „Zurück“ zeigt ihn, erneutes Speichern ändert dieselbe Zeile
        fz = ExcelVorlage(self.ziel).endziffer_bekannt(z.endziffer) if z.endziffer not in (None, "") else None
        for i, p in enumerate(self.zeilen):  # Umzug in einen Monats-Reiter verschiebt auch nachrückende Zeilen
            neu = umgezogen.get((p.blatt, p.zeile)) if self.ziele[i] == self.ziel else None
            if neu:
                self.zeilen[i] = replace(p, blatt=neu[0], zeile=neu[1])
        for a in self._alle:  # auch Belege, die die Monatsauswahl gerade ausblendet
            neu = umgezogen.get((a[0].blatt, a[0].zeile)) if a[1] == self.ziel and a[0] not in self.zeilen else None
            if neu:
                a[0] = replace(a[0], blatt=neu[0], zeile=neu[1])
        self.zeilen[self.pos] = replace(self.zeilen[self.pos], endziffer=fz.endziffer if fz else z.endziffer,
                                        datum=z.datum, liter=z.liter, preis=z.preis,
                                        kilometerstand=z.kilometerstand, hinweis="")
        self.stand[self.pos] = "gespeichert"
        if quelle[0]:
            try:
                index_merken(self.ziel, [(self.zeilen[self.pos], *quelle)])
            except OSError:
                pass
        if self.eintraege[self.pos] is not None:
            import offene_liste
            offene_liste.entfernen(self.eintraege[self.pos].id)
        self.bei_aenderung()
        self._weiter()
