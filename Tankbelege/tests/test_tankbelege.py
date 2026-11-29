import sys
import zipfile
from datetime import date
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import belege_core as bc  # noqa: E402
from excel_vorlage import ExcelVorlage, VorlagenFehler, Zeile  # noqa: E402
from verarbeitung import verarbeiten  # noqa: E402

VORLAGE = ROOT / "Tanken_neu - Kopie.xlsx"

BELEG_TEXT = """TotalEnergies Tankstelle
* 56,37 Liter * 02 *
Super € 101,41
1,799 € / Liter
Wash Glanzwäsche € 11,49
Summe € 112,90
20/01/2026 12:57:00
0094 Super E5
56,37 L 1,799 E/L
Kilometerstand 11836
KFZ-Kennzeichen GE EL 5456
"""


@pytest.fixture(scope="module")
def vorlage():
    return ExcelVorlage(VORLAGE)


@pytest.mark.parametrize("raw,expected", [
    ("Kennzeichen GE EL 5456", "545E"),
    ("KFZ-Kennzeichen GF FL 170", 170),
    ("Kfz: GE EL 545E", "545E"),
    ("KFZ-Kennzeichen GE LE 1026", "102E"),
    ("Kennzeichen GE EL 1O03", 1003),
    ("Fahrzeug GE-EL 390", 390),
])
def test_endziffer_ocr_toleranz(vorlage, raw, expected):
    fz, _, _ = vorlage.fahrzeuge.find_in_text(raw)
    assert fz is not None and fz.endziffer == expected


def test_unbekanntes_kennzeichen(vorlage):
    assert vorlage.fahrzeuge.find_in_text("Kennzeichen GE EL 9999")[0] is None


def test_parse_kraftstoff_und_waesche(vorlage):
    d = bc.parse_text(BELEG_TEXT, vorlage.fahrzeuge)
    assert (d.fahrzeug.endziffer, d.datum, d.menge, d.kraftstoff_preis, d.waesche_preis,
            d.kilometerstand, d.summe) == ("545E", date(2026, 1, 20), 56.37, 101.41, 11.49, 11836, 112.90)


def test_parse_kg_ohne_waesche(vorlage):
    d = bc.parse_text("Erdgas CNG 12,40 kg 1,499 EUR/kg 18,59 EUR\nDatum 03.09.26\n"
                      "Km-Stand: 45.120\nKennzeichen GE EL 170", vorlage.fahrzeuge)
    assert (d.menge, d.einheit, d.kraftstoff_preis, d.waesche_preis, d.kilometerstand, d.datum) == \
        (12.40, "kg", 18.59, None, 45120, date(2026, 9, 3))


def test_speichern_laesst_vorlage_unveraendert(vorlage, tmp_path):
    original = VORLAGE.read_bytes()
    ziel = tmp_path / "out.xlsx"
    zeilen = [Zeile("545E", date(2026, 1, 20), 56.37, 101.41, 11836),
              Zeile("545E", date(2026, 1, 20), "Wäsche", 11.49, None),
              Zeile(170, date(2026, 1, 21), 30.5, 52.1, 9000)]
    assert vorlage.speichern(ziel, zeilen) == [("2026-01", 3), ("2026-01", 4), ("2026-01", 5)]
    assert VORLAGE.read_bytes() == original

    wb = openpyxl.load_workbook(ziel)
    assert wb.sheetnames == ["Liste KfZ_Fahrer", "Eintragungen", "2026-01"]
    assert wb["Eintragungen"].tables["Tabelle6"].ref == "A1:I2"
    ws = wb["2026-01"]
    assert ws.tables["Tankbelege_2026_01"].ref == "A1:I5"
    assert ws.max_column == 9
    row2 = [c.value for c in ws[2]]
    assert row2[0] == 0 and row2[3:] == [None] * 6
    for r in (3, 4, 5):
        assert ws.cell(r, 2).value == row2[1] and ws.cell(r, 3).value == row2[2]
    assert [ws.cell(4, c).value for c in (1, 5, 6, 7)] == ["545E", "Wäsche", 11.49, None]
    assert ws.cell(5, 1).value == 170 and ws.cell(3, 4).value.date() == date(2026, 1, 20)

    with zipfile.ZipFile(VORLAGE) as a, zipfile.ZipFile(ziel) as b:
        neu = set(b.namelist()) - set(a.namelist())
        assert set(a.namelist()) - set(b.namelist()) == {"xl/calcChain.xml"}  # Excel baut sie neu auf
        changed = {n for n in a.namelist() if n in b.namelist() and a.read(n) != b.read(n)}
    assert neu == {"xl/worksheets/sheet3.xml", "xl/tables/table2.xml", "xl/worksheets/_rels/sheet3.xml.rels"}
    assert changed <= {"xl/worksheets/sheet2.xml", "xl/tables/table1.xml", "xl/sharedStrings.xml", "xl/styles.xml",
                       "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml"}


def test_vorlage_nicht_ueberschreiben(vorlage):
    with pytest.raises(VorlagenFehler):
        vorlage.speichern(VORLAGE, [])


def test_textlayer_pdf_und_duplikate(tmp_path):
    import pymupdf
    belege = tmp_path / "Belege"
    belege.mkdir()
    for name in ("a.pdf", "b.pdf"):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((40, 60), BELEG_TEXT, fontsize=9)
        doc.save(belege / name)
    ziel = tmp_path / "Tanken_test.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert [(n, z.liter, z.preis, z.kilometerstand) for n, z in erg.zeilen] == \
        [(("2026-01", 3), 56.37, 101.41, 11836), (("2026-01", 4), "Wäsche", 11.49, 11836)]
    assert erg.duplikate == 2
    protokoll = (tmp_path / "Tanken_test_pruefung.txt").read_text(encoding="utf-8-sig")
    assert "PDF-Dateien verarbeitet:   2 (2 Seiten)" in protokoll
    assert "Seiten insgesamt:          2" in protokoll
    assert "Neu in Ziel-Excel:         2 Zeilen (2026-01: Zeilen 3–4)" in protokoll
    assert "| a.pdf | Seite 1" in protokoll

    erg2 = verarbeiten(ziel, belege, tmp_path / "zweiter_lauf.xlsx")
    assert erg2.zeilen == [] and erg2.duplikate == 4


def test_ollama_antwort_wird_ausgewertet(vorlage, monkeypatch):
    import io
    import json

    antwort = {"kennzeichen": "GE EL 545E", "datum": "20.01.2026", "menge": "56,37", "einheit": "l",
               "kraftstoff_preis": 101.41, "waesche_preis": 11.49, "kilometerstand": "11836"}
    body = json.dumps({"response": json.dumps(antwort)}).encode()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(bc.urllib.request, "urlopen", lambda req, timeout: Resp(body))
    d = bc.ollama_extract("...", vorlage.fahrzeuge)
    assert (d.fahrzeug.endziffer, d.datum, d.menge, d.kraftstoff_preis, d.waesche_preis, d.kilometerstand) == \
        ("545E", date(2026, 1, 20), 56.37, 101.41, 11.49, 11836)


def test_getrennter_buchstabe_im_kennzeichen(vorlage):
    fz, _, _ = vorlage.fahrzeuge.find_in_text("KFZ-Kennzeichen GE LE 102 E")
    assert fz.endziffer == "102E"
    fz, _, _ = vorlage.fahrzeuge.find_in_text("KFZ-Kennzeichen GE LE 102")
    assert fz.endziffer == 102


def test_waschwerbung_ist_keine_waesche(vorlage):
    d = bc.parse_text("Autowäsche geöffnet\nDiesel 40,00 l 70,00\n1,750 €/l\n01.02.2026\n"
                      "Summe 70,00\nKennzeichen GE EL 545E", vorlage.fahrzeuge)
    assert (d.menge, d.kraftstoff_preis, d.waesche_preis) == (40.0, 70.0, None)


def test_adblue_ist_kein_kraftstoff(vorlage):
    d = bc.parse_text("AdBlue 10,00 l 8,99\n0,899 €/l\nDiesel 40,00 l 70,00\n1,750 €/l\n"
                      "01.02.2026\nSumme 78,99\nKennzeichen GE EL 545E", vorlage.fahrzeuge)
    assert (d.menge, d.kraftstoff_preis) == (40.0, 70.0)


def test_defekter_beleg_bricht_lauf_nicht_ab(tmp_path):
    import pymupdf
    belege = tmp_path / "Belege"
    belege.mkdir()
    (belege / "a_defekt.pdf").write_bytes(b"kein pdf")
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), BELEG_TEXT, fontsize=9)
    doc.save(belege / "b.pdf")
    erg = verarbeiten(VORLAGE, belege, tmp_path / "t.xlsx")
    assert len(erg.zeilen) == 2 and erg.uebersprungen == 1
    assert "a_defekt.pdf (Seite 1): Datei nicht lesbar" in (tmp_path / "t_pruefung.txt").read_text(encoding="utf-8")


def test_notiz_unterhalb_der_tabelle_bleibt(tmp_path):
    src = tmp_path / "mit_notiz.xlsx"
    with zipfile.ZipFile(VORLAGE) as zin, zipfile.ZipFile(src, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info)
            if info.filename == "xl/worksheets/sheet2.xml":
                data = data.decode().replace(
                    "</sheetData>",
                    '<row r="3" hidden="1"><c r="J3" t="inlineStr"><is><t>Notiz A</t></is></c></row>'
                    '<row r="10"><c r="J10" t="inlineStr"><is><t>Notiz B</t></is></c></row></sheetData>').encode()
            zout.writestr(info, data)
    ziel = tmp_path / "out.xlsx"
    ExcelVorlage(src).speichern(ziel, [Zeile("545E", date(2026, 1, 20), 56.37, 101.41, 11836)])
    wb = openpyxl.load_workbook(ziel)
    ws = wb["Eintragungen"]  # Notizen bleiben, wo sie waren; der Beleg kommt in den Monats-Reiter
    assert (ws["A3"].value, ws["J3"].value, ws["J10"].value) == (None, "Notiz A", "Notiz B")
    assert ws.tables["Tabelle6"].ref == "A1:I2"
    assert wb["2026-01"]["A3"].value == "545E" and wb["2026-01"].tables["Tankbelege_2026_01"].ref == "A1:I3"


def test_zapfsaeule_hinter_kennzeichen(vorlage):
    fz, _, _ = vorlage.fahrzeuge.find_in_text("KFZ-Kennzeichen GE EL 100 3")
    assert fz.endziffer == 100


def test_defekte_tiff_seite_ueberspringt_nur_diese_seite(tmp_path, monkeypatch):
    from PIL import Image

    class FakeTiff:
        n_frames = 3

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def seek(self, i):
            if i == 1:
                raise OSError("Seite defekt")

        def copy(self):
            return Image.new("L", (10, 10))

    (tmp_path / "scan.tif").write_bytes(b"x")
    monkeypatch.setattr(bc.Image, "open", lambda p: FakeTiff())
    seiten = list(bc.iter_belege(tmp_path))
    assert [(s.seite, s.fehler is None) for s in seiten] == [(1, True), (2, False), (3, True)]


@pytest.mark.parametrize("zeile,erwartet,warnung", [
    ("KFZ-Kennzeichen GE LE 102 €", "102E", False),
    ("KFZ-Kennzeichen GE LE 102 6", 102, True),
    ("KFZ-Kennzeichen GE EL 100 3", 100, False),
])
def test_abgetrenntes_e_oder_ziffer(vorlage, zeile, erwartet, warnung):
    fz, _, note = vorlage.fahrzeuge.find_in_text(zeile)
    assert fz.endziffer == erwartet
    assert bool(note and "unsicher" in note) == warnung


def test_bestehendes_ziel_wird_fortgeschrieben(tmp_path):
    import pymupdf
    belege = tmp_path / "Belege"
    belege.mkdir()

    def beleg(name, text):
        doc = pymupdf.open()
        doc.new_page().insert_text((40, 60), text, fontsize=9)
        doc.save(belege / name)

    beleg("a.pdf", BELEG_TEXT)
    ziel = tmp_path / "Tanken.xlsx"
    original = VORLAGE.read_bytes()
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert [n for n, _ in erg.zeilen] == [("2026-01", 3), ("2026-01", 4)] and not erg.angehaengt

    beleg("b.pdf", BELEG_TEXT.replace("20/01/2026", "22/01/2026"))
    erg2 = verarbeiten(VORLAGE, belege, ziel)
    assert erg2.angehaengt and erg2.duplikate == 2
    assert [(n, z.datum) for n, z in erg2.zeilen] == [(("2026-01", 5), date(2026, 1, 22)),
                                                      (("2026-01", 6), date(2026, 1, 22))]
    assert VORLAGE.read_bytes() == original

    ws = openpyxl.load_workbook(ziel)["2026-01"]
    assert ws.tables["Tankbelege_2026_01"].ref == "A1:I6"
    assert [ws.cell(r, 4).value.date() for r in range(3, 7)] == [date(2026, 1, 20)] * 2 + [date(2026, 1, 22)] * 2
    assert ws.cell(6, 2).value == ws.cell(2, 2).value
    protokoll = (tmp_path / "Tanken_pruefung.txt").read_text(encoding="utf-8-sig")
    assert protokoll.count("Prüfprotokoll Tankbelege") == 2 and "angehängt" in protokoll

    erg3 = verarbeiten(VORLAGE, belege, ziel)
    assert erg3.zeilen == [] and erg3.duplikate == 4


def test_fremde_datei_als_ziel_wird_abgelehnt(tmp_path):
    ziel = tmp_path / "fremd.xlsx"
    openpyxl.Workbook().save(ziel)
    (tmp_path / "Belege").mkdir()
    with pytest.raises(VorlagenFehler):
        verarbeiten(VORLAGE, tmp_path / "Belege", ziel)


def test_ergebniszeile_im_ziel_wird_abgelehnt(tmp_path):
    import shutil
    ziel = tmp_path / "Tanken.xlsx"
    shutil.copy(VORLAGE, ziel)
    with zipfile.ZipFile(VORLAGE) as zin, zipfile.ZipFile(ziel, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if "/tables/" in info.filename and b"Tabelle6" in data:
                data = data.replace(b"<table ", b'<table totalsRowCount="1" ', 1)
            zout.writestr(info, data)
    (tmp_path / "Belege").mkdir()
    with pytest.raises(VorlagenFehler, match="Ergebniszeile"):
        verarbeiten(VORLAGE, tmp_path / "Belege", ziel)


def test_nachgetragener_preis_kein_neues_duplikat(tmp_path, monkeypatch):
    import pymupdf
    import verarbeitung
    original = verarbeitung.zeilen_aus_beleg

    def ohne_kraftstoffpreis(daten, quelle):
        zeilen = original(daten, quelle)
        for z in zeilen:
            if z.liter != "Wäsche":
                z.preis = None
        return zeilen

    monkeypatch.setattr(verarbeitung, "zeilen_aus_beleg", ohne_kraftstoffpreis)
    belege = tmp_path / "Belege"
    belege.mkdir()
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), BELEG_TEXT, fontsize=9)
    doc.save(belege / "a.pdf")
    ziel = tmp_path / "Tanken.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    kraftstoff = [(n, z) for n, z in erg.zeilen if z.liter != "Wäsche"]
    assert kraftstoff and kraftstoff[0][1].preis is None
    wb = openpyxl.load_workbook(ziel)
    (blatt, n), _ = kraftstoff[0]
    wb[blatt].cell(n, 6).value = 101.41
    wb.save(ziel)
    erg2 = verarbeiten(VORLAGE, belege, ziel)
    assert erg2.zeilen == []


def test_paralleler_import_wird_abgewiesen(tmp_path):
    import os
    import time
    import pymupdf
    import verarbeitung
    belege = tmp_path / "Belege"
    belege.mkdir()
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), BELEG_TEXT, fontsize=9)
    doc.save(belege / "a.pdf")
    ziel = tmp_path / "Tanken_test.xlsx"
    sperre = verarbeitung.sperr_pfad(ziel)
    sperre.write_text("anderer Import")
    with pytest.raises(VorlagenFehler, match="anderer Import"):
        verarbeiten(VORLAGE, belege, ziel)
    assert not ziel.exists() and sperre.exists()

    alt = time.time() - verarbeitung.SPERRE_VERALTET - 5
    os.utime(sperre, (alt, alt))
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert len(erg.zeilen) == 2 and not sperre.exists()


def test_neuer_zielordner_wird_angelegt(tmp_path):
    import pymupdf
    belege = tmp_path / "Belege"
    belege.mkdir()
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), BELEG_TEXT, fontsize=9)
    doc.save(belege / "a.pdf")
    ziel = tmp_path / "neu" / "unter" / "Tanken_test.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert ziel.exists() and len(erg.zeilen) == 2


def test_fest_hinterlegte_vorlage_mit_fallback(tmp_path):
    import shutil
    import tankbelege_app as app
    programm, eingebettet = tmp_path / "programm", tmp_path / "eingebettet"
    programm.mkdir()
    eingebettet.mkdir()
    assert app.finde_vorlage(programm, eingebettet) is None
    shutil.copy(VORLAGE, eingebettet / app.VORLAGE_NAME)
    assert app.finde_vorlage(programm, eingebettet) == eingebettet / app.VORLAGE_NAME
    shutil.copy(VORLAGE, programm / app.VORLAGE_NAME)
    assert app.finde_vorlage(programm, eingebettet) == programm / app.VORLAGE_NAME
    assert app.standard_ziel().parent == app.DATEN_DIR
    assert app.standard_ziel(app.APP_DIR / "andere.xlsx").parent == app.DATEN_DIR
    assert app.standard_ziel(tmp_path / "andere.xlsx").parent == tmp_path


def test_icon_enthaelt_alle_windows_groessen():
    from PIL import Image
    import tankbelege_app
    ico = tankbelege_app.ICON_DIR / "anna.ico"
    assert ico.is_file() and (tankbelege_app.ICON_DIR / "anna.png").is_file()
    groessen = Image.open(ico).info["sizes"]
    assert {(g, g) for g in (16, 24, 32, 48, 64, 128, 256)} <= groessen
