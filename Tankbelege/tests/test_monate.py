import sys
import zipfile
from xml.etree import ElementTree
from datetime import date
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import offene_liste as ol  # noqa: E402
import pruef_assistent as pa  # noqa: E402
from conftest import belegzeilen  # noqa: E402
from excel_vorlage import ExcelVorlage, VorlagenFehler, Zeile  # noqa: E402
from test_erweiterungen import FUSS, VORLAGE, _pdf  # noqa: E402
from verarbeitung import verarbeiten  # noqa: E402

OHNE_DATUM = "Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00\nKennzeichen GE EL 1800\nKilometerstand 5000"


def _beleg(datum, endziffer="1800", liter="40,00", preis="70,00"):
    return (f"Diesel {liter} l {preis}\n1,750 €/l\nSumme {preis}\n{datum}\nKennzeichen GE EL {endziffer}\n"
            "Kilometerstand 5000")


def test_belege_kommen_in_monats_reiter(tmp_path):
    belege, ziel = tmp_path / "B", tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", _beleg("03.03.2026"))
    _pdf(belege, "b.pdf", _beleg("20.01.2026", "390", "30,00", "52,50"))
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert sorted(n for n, _ in erg.zeilen) == [("2026-01", 3), ("2026-03", 3)]
    wb = openpyxl.load_workbook(ziel)
    assert wb.sheetnames == ["Liste KfZ_Fahrer", "Eintragungen", "2026-01", "2026-03"]
    ws = wb["2026-03"]
    assert [c.value for c in ws[1]] == ["Endziffer", "Kfz", "Fahrer", "Datum", "Liter", "Preis", "Kilometerstand",
                                        "Beleg (PDF öffnen)", "Prüfhinweis"]
    assert ws["B3"].value.startswith("=VLOOKUP(Tankbelege_2026_03[[#This Row],[Endziffer]]")
    assert ws["D3"].number_format == wb["2026-01"]["D3"].number_format and ws["D3"].is_date
    assert ws.tables["Tankbelege_2026_03"].ref == "A1:I3"
    assert [r.formula for cf in ws.conditional_formatting for r in cf.rules] == [['LEFT($I3,1)="*"']]
    # späterer Stapel: Februar kommt sortiert dazwischen, Januar wird unten fortgeschrieben
    _pdf(belege, "c.pdf", _beleg("10.02.2026"))
    _pdf(belege, "d.pdf", _beleg("25.01.2026", "1800", "41,00", "71,75"))
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert sorted(n for n, _ in erg.zeilen) == [("2026-01", 4), ("2026-02", 3)] and erg.duplikate == 2
    wb = openpyxl.load_workbook(ziel)
    assert wb.sheetnames == ["Liste KfZ_Fahrer", "Eintragungen", "2026-01", "2026-02", "2026-03"]
    assert [r[3].date() for r in wb["2026-01"].iter_rows(min_row=3, values_only=True)] == \
        [date(2026, 1, 20), date(2026, 1, 25)]
    with zipfile.ZipFile(ziel) as z:
        tabellen = [n for n in z.namelist() if n.startswith("xl/tables/")]
        assert len(tabellen) == 4 and "xl/calcChain.xml" not in z.namelist()


def test_duplikat_mit_reiter_im_protokoll(tmp_path):
    belege, ziel = tmp_path / "B", tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", _beleg("03.03.2026"))
    verarbeiten(VORLAGE, belege, ziel)
    _pdf(tmp_path / "C", "a2.pdf", _beleg("03.03.2026"))
    erg = verarbeiten(VORLAGE, tmp_path / "C", ziel)
    assert erg.zeilen == [] and erg.duplikate == 1
    assert any("Duplikat übersprungen" in h and "Reiter 2026-03, Zeile 3" in h for h in erg.hinweise)


def test_vorhandene_eintragungen_ziehen_einmalig_um(tmp_path):
    ziel = tmp_path / "Tanken_2026.xlsx"
    # ältere Datei: Belege mit Datum in „Eintragungen“ (früherer Import mit getrennter Wäschezeile)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", None, 56.37, 101.41, 11836), Zeile("545E", None, "Wäsche", 11.49)])
    wb = openpyxl.load_workbook(ziel)
    for r in (3, 4):
        wb["Eintragungen"].cell(r, 4).value = date(2026, 1, 20)
    wb.save(ziel)
    assert len(belegzeilen(ziel)) == 2 and openpyxl.load_workbook(ziel).sheetnames[-1] == "Eintragungen"
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and erg.duplikate == 2  # derselbe Beleg aus dem früheren Import
    assert any("2 vorhandene Zeilen" in h and "Monats-Reiter verschoben" in h for h in erg.hinweise)
    wb = openpyxl.load_workbook(ziel)
    assert wb["Eintragungen"].max_row == 2 and wb["Eintragungen"].tables["Tabelle6"].ref == "A1:I2"
    ws = wb["2026-01"]
    assert [(r[0], r[4], r[5]) for r in ws.iter_rows(min_row=3, values_only=True)] == \
        [("545E", 56.37, 101.41), ("545E", "Wäsche", 11.49)]
    assert ws["B4"].value.startswith("=VLOOKUP(Tankbelege_2026_01[") and ws.tables["Tankbelege_2026_01"].ref == "A1:I4"
    with zipfile.ZipFile(ziel) as z:  # alle Teile wohlgeformt, auch nach Speichern mit anderen Programmen
        for name in z.namelist():
            if name.endswith((".xml", ".rels")):
                ElementTree.fromstring(z.read(name))
    assert verarbeiten(VORLAGE, tmp_path / "B", ziel).zeilen == []


def test_ohne_datum_bleibt_in_eintragungen_und_zieht_nach_korrektur_um(tmp_path):
    belege, ziel = tmp_path / "B", tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", OHNE_DATUM)
    _pdf(belege, "b.pdf", OHNE_DATUM.replace("40,00 l 70,00", "30,00 l 52,50").replace("Summe 70,00", "Summe 52,50"))
    _pdf(belege, "c.pdf", _beleg("20.01.2026"))
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert sorted(n for n, _ in erg.zeilen) == [("2026-01", 3), ("Eintragungen", 3), ("Eintragungen", 4)]
    erste, zweite = [e for e in ol.laden() if e.blatt == "Eintragungen"]
    assert (erste.zeile, zweite.zeile) == (3, 4)

    umgezogen = {}
    p = erste.pruefzeile()
    pa.zeile_speichern(ziel, p.zeile, pa.werte_lesen("1800", "05.02.2026", "40", "70,00", "5000"), erwartet=p,
                       umgezogen=umgezogen)
    assert umgezogen == {("Eintragungen", 3): ("2026-02", 3), ("Eintragungen", 4): ("Eintragungen", 3)}
    wb = openpyxl.load_workbook(ziel)
    assert wb["2026-02"]["D3"].value.date() == date(2026, 2, 5) and wb["2026-02"]["I3"].value is None
    assert wb["Eintragungen"]["F3"].value == 52.5 and wb["Eintragungen"]["A4"].value is None
    (rest,) = ol.abgleichen()  # die nachgerückte Zeile wird in der Prüf-Liste nachgeführt
    assert (rest.blatt, rest.zeile, rest.id) == ("Eintragungen", 3, zweite.id)
    p = rest.pruefzeile()
    pa.zeile_speichern(ziel, p.zeile, pa.werte_lesen("1800", "06.02.2026", "30", "52,50", "5100"), erwartet=p)
    assert ol.abgleichen() == [] and [r[5] for r in belegzeilen(ziel)] == \
        [70.0, 70.0, 52.5]
    assert openpyxl.load_workbook(ziel)["Eintragungen"].tables["Tabelle6"].ref == "A1:I2"


def test_datum_in_anderen_monat_korrigiert(tmp_path):
    ziel = tmp_path / "z.xlsx"
    excel = ExcelVorlage(VORLAGE)
    excel.speichern(ziel, [Zeile(1800, date(2026, 1, 20), 40.0, 70.0, 5000, pruefhinweis="* Datum prüfen"),
                           Zeile(390, date(2026, 1, 21), 30.0, 52.5, 6000)])
    (p,) = pa.gelbe_zeilen(ziel)
    assert (p.blatt, p.zeile) == ("2026-01", 3)
    umgezogen = {}
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("1800", "20.02.2026", "40", "70", "5000"), erwartet=p,
                       umgezogen=umgezogen)
    assert umgezogen == {("2026-01", 3): ("2026-02", 3), ("2026-01", 4): ("2026-01", 3)}
    wb = openpyxl.load_workbook(ziel)
    assert wb["2026-01"]["A3"].value == 390 and wb["2026-01"].tables["Tankbelege_2026_01"].ref == "A1:I3"
    assert wb["2026-02"]["A3"].value == 1800


def test_geoeffnetes_excel_kann_nicht_umziehen(tmp_path, monkeypatch):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(1800, None, 40.0, 70.0, pruefhinweis="* Datum fehlt")])
    (p,) = pa.gelbe_zeilen(ziel)
    import types
    mappe = types.SimpleNamespace(FullName=str(ziel.resolve()), Worksheets=lambda n: None)
    client = types.ModuleType("win32com.client")
    client.GetActiveObject = lambda name: types.SimpleNamespace(Workbooks=[mappe])
    win32com = types.ModuleType("win32com")
    win32com.client = client
    pythoncom = types.ModuleType("pythoncom")
    pythoncom.CoInitialize = pythoncom.CoUninitialize = lambda: None
    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    monkeypatch.setitem(sys.modules, "pythoncom", pythoncom)
    vorher = ziel.read_bytes()
    with pytest.raises(VorlagenFehler, match="Reiter 2026-01"):
        pa.zeile_speichern(ziel, p.zeile, pa.werte_lesen("1800", "20.01.2026", "40", "70", ""), erwartet=p)
    assert ziel.read_bytes() == vorher


def test_fremdes_blatt_mit_monatsnamen(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [])
    wb = openpyxl.load_workbook(ziel)
    wb.create_sheet("2026-01")["A1"] = "eigene Notizen"
    wb.save(ziel)
    with pytest.raises(VorlagenFehler, match="umbenennen"):
        ExcelVorlage(ziel).speichern(ziel, [Zeile(1800, date(2026, 1, 3), 40.0, 70.0)], anhaengen=True)
    assert openpyxl.load_workbook(ziel)["2026-01"]["A1"].value == "eigene Notizen"


def test_pruef_fenster_zurueck_nach_umzug(tmp_path):
    tk = pytest.importorskip("tkinter")
    belege, ziel = tmp_path / "B", tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", OHNE_DATUM)
    verarbeiten(VORLAGE, belege, ziel)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, ziel, belege)
        root.update()
        assert f.titel.get() == "Beleg 1 von 1 – Reiter Eintragungen, Zeile 3"
        f.felder["datum"].set("05.02.2026")
        f._speichern()
        f._zurueck()
        assert f.titel.get() == "Beleg 1 von 1 – Reiter 2026-02, Zeile 3 (gespeichert)"
        f.felder["preis"].set("71,00")
        f._speichern()  # dieselbe Zeile im Monats-Reiter, keine zweite
    finally:
        root.destroy()
    assert [(r[3].date(), r[5]) for r in belegzeilen(ziel)] == [(date(2026, 2, 5), 71.0)]
    assert openpyxl.load_workbook(ziel)["Eintragungen"].max_row == 2


def test_umzug_ausgefilterte_zeile_wird_sichtbar(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(1800, None, 40.0, 70.0, pruefhinweis="* Datum fehlt")])
    wb = openpyxl.load_workbook(ziel)
    wb["Eintragungen"].row_dimensions[3].hidden = True  # in Excel ausgefiltert
    wb["Eintragungen"]["D3"] = date(2026, 1, 20)
    wb.save(ziel)
    ExcelVorlage(ziel).speichern(ziel, [], anhaengen=True)
    assert not openpyxl.load_workbook(ziel)["2026-01"].row_dimensions[3].hidden


def test_umzug_ueberschreibt_keine_notiz_im_ziel(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(390, date(2026, 1, 5), 30.0, 50.0),
                                           Zeile(1800, None, 40.0, 70.0, pruefhinweis="* Datum fehlt")])
    wb = openpyxl.load_workbook(ziel)
    wb["2026-01"]["J4"] = "Notiz Januar"
    wb["Eintragungen"]["J3"] = "Notiz zum Beleg"
    wb["Eintragungen"]["D3"] = date(2026, 1, 20)
    wb.save(ziel)
    excel = ExcelVorlage(ziel)
    excel.speichern(ziel, [], anhaengen=True)
    ws = openpyxl.load_workbook(ziel)["2026-01"]
    assert excel.umgezogen == {("Eintragungen", 3): ("2026-01", 5)}
    assert (ws["J4"].value, ws["A5"].value, ws["J5"].value) == ("Notiz Januar", 1800, "Notiz zum Beleg")


def test_geloeschtes_datum_zieht_nach_eintragungen(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(1800, date(2026, 1, 20), 40.0, 70.0, pruefhinweis="* Datum?")])
    (p,) = pa.gelbe_zeilen(ziel)
    umgezogen = {}
    pa.zeile_speichern(ziel, p.zeile, pa.werte_lesen("1800", "", "40", "70", ""), erwartet=p, umgezogen=umgezogen)
    assert umgezogen == {("2026-01", 3): ("Eintragungen", 3)}
    wb = openpyxl.load_workbook(ziel)
    assert wb["Eintragungen"]["A3"].value == 1800 and wb["2026-01"].tables["Tankbelege_2026_01"].ref == "A1:I2"


def test_fremdes_monatsblatt_nicht_in_pruefliste(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(1800, date(2026, 1, 20), 40.0, 70.0, pruefhinweis="* Datum?")])
    wb = openpyxl.load_workbook(ziel)
    wb.create_sheet("2025-12")["H3"] = "* eigene Notiz"
    wb.save(ziel)
    assert [(p.blatt, p.zeile) for p in pa.gelbe_zeilen(ziel)] == [("2026-01", 3)]


def test_notiz_unter_monatstabelle_bleibt(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(1800, date(2026, 1, 20), 40.0, 70.0)])
    wb = openpyxl.load_workbook(ziel)
    wb["2026-01"]["A10"] = "Summe Januar"
    wb.save(ziel)
    ExcelVorlage(ziel).speichern(ziel, [Zeile(390, date(2026, 1, 21), 30.0, 52.5)], anhaengen=True)
    wb = openpyxl.load_workbook(ziel)
    assert wb["2026-01"]["A10"].value == "Summe Januar" and wb["Eintragungen"].max_row == 2
    assert 390 in [r[0] for r in wb["2026-01"].iter_rows(min_row=3, values_only=True)]


def test_reiter_mit_kommentaren_wird_nicht_umsortiert(tmp_path):
    from openpyxl.comments import Comment
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(1800, None, 40.0, 70.0, pruefhinweis="* Datum fehlt"),
                                           Zeile(390, None, 30.0, 52.5, pruefhinweis="* Datum fehlt")])
    wb = openpyxl.load_workbook(ziel)
    wb["Eintragungen"]["F4"].comment = Comment("Tankkarte", "Mos")
    wb["Eintragungen"]["D3"] = date(2026, 1, 20)
    wb.save(ziel)
    excel = ExcelVorlage(ziel)
    excel.speichern(ziel, [], anhaengen=True)
    assert excel.umzug_gesperrt == ["Eintragungen"] and excel.umgezogen == {}
    ws = openpyxl.load_workbook(ziel)["Eintragungen"]
    assert ws["A4"].value == 390 and ws["F4"].comment.text == "Tankkarte"
