import json
from dataclasses import asdict
from datetime import date
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import offene_liste as ol  # noqa: E402
import pruef_assistent as pa  # noqa: E402
from test_erweiterungen import OHNE_KZ, VORLAGE, _pdf  # noqa: E402
from verarbeitung import verarbeiten  # noqa: E402

B_TEXT = "Diesel 30,00 l 52,50\n1,750 €/l\nSumme 52,50\n21.01.2026\nKennzeichen GE EL 1800"


def _mit_marke(ziel):
    """Rahmen wie aus der OCR-Wortposition neben das Vorschaubild legen und die Liste neu aufbauen."""
    for p in pa.gelbe_zeilen(ziel):
        wert = next(w for f, _, w in pa.bedarf(p.endziffer, p.datum, p.liter, p.preis, p.kilometerstand, p.hinweis)
                    if f == "km")
        pa._vorschau_pfad(ziel, p.vorschau).with_suffix(".json").write_text(
            json.dumps([{"feld": "km", "label": "km?", "wert": wert, "box": [0.6, 0.7, 0.9, 0.75]}]), "utf-8")
    ol.leeren()
    ol.aufnehmen(ziel)


def _stapel(tmp_path, name, text, ziel):
    belege = tmp_path / name
    _pdf(belege, f"{name}.pdf", text)
    verarbeiten(VORLAGE, belege, ziel)
    return belege


def test_liste_sammelt_ueber_stapel_und_ziel_dateien(tmp_path):
    z1, z2 = tmp_path / "eins.xlsx", tmp_path / "zwei.xlsx"
    b1 = _stapel(tmp_path, "s1", OHNE_KZ, z1)
    assert ol.laden()[0].pdf
    _mit_marke(z1)
    assert ol.pfad().name == "offene_pruefungen.json" and ol.pfad().parent == tmp_path / "einstellungen"
    (e,) = ol.laden()
    assert (Path(e.ziel), e.zeile, e.pdf, e.seite) == (z1.resolve(), 3, "", 1)
    assert e.hinweis.startswith("*") and e.vorschau.startswith("Belege_Vorschau/") and e.km is None
    assert e.marken == [{"feld": "km", "label": "km?", "wert": e.marken[0]["wert"], "box": [0.6, 0.7, 0.9, 0.75]}]
    assert (e.datum, e.liter, e.preis) == ("2026-01-20", 40.0, 71.96)

    _stapel(tmp_path, "s2", B_TEXT, z1)       # neuer Stapel, gleiche Datei
    _stapel(tmp_path, "s3", B_TEXT.replace("1800", "390"), z2)  # andere Ziel-Datei
    liste = ol.laden()
    assert [(Path(x.ziel).name, x.zeile) for x in liste] == [("eins.xlsx", 3), ("eins.xlsx", 4), ("zwei.xlsx", 3)]
    assert liste[0].id == e.id  # alter Eintrag unverändert erhalten

    verarbeiten(VORLAGE, b1, z1)  # gleicher Stapel nochmal: keine Doppel, fehlender PDF-Pfad ergänzt
    assert len(ol.laden()) == 3 and ol.laden()[0].pdf == str((b1 / "s1.pdf").resolve())
    roh = json.loads(ol.pfad().read_text("utf-8"))  # „Neustart“: alles steht in der Datei
    assert [r["id"] for r in roh["offen"]] == [x.id for x in liste]


def test_korrigierte_zeilen_fallen_weg_andere_bleiben(tmp_path):
    z1, z2 = tmp_path / "eins.xlsx", tmp_path / "zwei.xlsx"
    _stapel(tmp_path, "s1", OHNE_KZ, z1)
    _stapel(tmp_path, "s2", B_TEXT, z2)
    pa.zeile_speichern(z1, 3, pa.werte_lesen("545E", "20.01.2026", "40", "71,96", "11836"), blatt="2026-01")  # z. B. in Excel
    z2_kopie = tmp_path / "weg" / "zwei.xlsx"
    z2_kopie.parent.mkdir()
    shutil.move(z2, z2_kopie)  # Datei nicht erreichbar: Eintrag bleibt
    assert [Path(x.ziel).name for x in ol.abgleichen()] == ["zwei.xlsx"]
    assert ol.leeren() == 1 and ol.laden() == [] and ol.anzahl() == 0


def test_verschobene_zeile_wird_wiedergefunden():
    p = pa.PruefZeile(7, 1800, None, 30.0, 52.5, None, "* Bitte prüfen: km")
    e = ol.OffenerBeleg.aus_zeile(Path("x.xlsx"), pa.PruefZeile(3, 1800, None, 30.0, 52.5, None, p.hinweis))
    assert ol._zuordnen([e], [p]) == {e.id: p}
    anders = pa.PruefZeile(3, 1800, None, 30.0, 52.0, None, p.hinweis)
    assert ol._zuordnen([e], [anders]) == {}


def test_kaputte_liste_wird_ignoriert(tmp_path):
    ol.pfad().parent.mkdir(parents=True)
    ol.pfad().write_text("{kaputt", "utf-8")
    assert ol.laden() == []
    ol.pfad().write_text(json.dumps([{"ziel": "a.xlsx", "zeile": 3, "hinweis": "*", "neu": 1}, {"x": 1}]), "utf-8")
    assert [x.ziel for x in ol.laden()] == ["a.xlsx"]


def test_gemeinsames_pruef_fenster(tmp_path):
    tk = pytest.importorskip("tkinter")
    z1, z2 = tmp_path / "eins.xlsx", tmp_path / "zwei.xlsx"
    _stapel(tmp_path, "s1", OHNE_KZ, z1)
    _mit_marke(z1)
    ol.leeren()
    verarbeiten(VORLAGE, tmp_path / "s1", z1)  # Liste mit PDF-Pfad; Marke steht schon in der JSON
    _stapel(tmp_path, "s2", B_TEXT, z2)
    _stapel(tmp_path, "s3", B_TEXT.replace("21.01", "22.01"), z1)
    for v in (z1, z2):  # Vorschaubilder weg: Seite kommt aus der gemerkten PDF
        shutil.rmtree(v.parent / "Belege_Vorschau", ignore_errors=True)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, eintraege=ol.laden())
        root.update()
        assert f.titel.get() == "Beleg 1 von 3 – eins.xlsx, Reiter 2026-01, Zeile 3" and f.bild is not None
        assert f.marken  # Markierungen aus der Liste, obwohl die JSON neben dem Bild fehlt
        f._ueberspringen()
        assert f.titel.get() == "Beleg 2 von 3 – zwei.xlsx, Reiter 2026-01, Zeile 3" and f.bild is not None
        f.felder["km"].set("5000")
        f._speichern()
        assert f.titel.get() == "Beleg 3 von 3 – eins.xlsx, Reiter 2026-01, Zeile 4"
        f._ueberspringen()
        assert f.titel.get() == "Keine weiteren gelben Belege – 2 übersprungen, noch offen."
    finally:
        root.destroy()
    assert pa.gelbe_zeilen(z2) == []
    assert [(Path(x.ziel).name, x.zeile) for x in ol.abgleichen()] == [("eins.xlsx", 3), ("eins.xlsx", 4)]
    pa.zeile_speichern(z1, 4, pa.werte_lesen("1800", "22.01.2026", "30", "52,50", "5000"), blatt="2026-01")
    ol.aufnehmen(z1, neue=False)
    assert [(Path(x.ziel).name, x.zeile) for x in ol.laden()] == [("eins.xlsx", 3)]
    ol.leeren()
    ol.abgleichen()
    assert ol.laden() == []  # geleerte kommen nicht von selbst wieder


@pytest.mark.parametrize("hinweis, quelle", [
    ("* Bitte prüfen: km unsicher (Scan_20261127 (2).pdf, Seite 1)", ("Scan_20261127 (2).pdf", 1)),
    ("* Bitte prüfen (Handschrift): km (s1.pdf, Seite 12)", ("s1.pdf", 12)),
    ("* Bitte prüfen: km", None),
])
def test_quelle_auch_mit_klammern_im_dateinamen(hinweis, quelle):
    assert pa.PruefZeile(3, None, None, None, None, None, hinweis).quelle() == quelle


def test_abgleich_mit_excel_werten(tmp_path):
    z1 = tmp_path / "eins.xlsx"
    _stapel(tmp_path, "s1", OHNE_KZ, z1)
    (e,) = ol.laden()
    p = pa.PruefZeile(e.zeile, None, pa.date(2026, 1, 20), 40, 71.96, 12000, e.hinweis)  # 40,0 als 40, km neu
    assert ol._schluessel(p) == e.schluessel()
    with ol._gesperrt():
        pass
    import openpyxl
    wb = openpyxl.load_workbook(z1)
    wb["2026-01"]["G3"] = 12000  # km in Excel korrigiert, Prüfhinweis noch stehen gelassen
    wb.save(z1)
    (e,) = ol.abgleichen()
    assert e.km == 12000 and e.pruefzeile().kilometerstand == 12000


def test_neue_ziel_datei_nur_einmal_erfasst(tmp_path):
    z1 = tmp_path / "eins.xlsx"
    _stapel(tmp_path, "s1", OHNE_KZ, z1)
    assert ol.erfasst(z1) and not ol.erfasst(tmp_path / "alt.xlsx")
    ol.leeren()
    assert ol.erfasst(z1)  # nach „Liste leeren“ nicht von selbst wieder aufnehmen


def test_sperre_gegen_zweite_instanz(tmp_path):
    sperre = ol.pfad().with_name(ol.pfad().name + ".lock")
    sperre.parent.mkdir(parents=True)
    sperre.touch()
    with pytest.raises(OSError, match="gesperrt"):
        with ol._gesperrt(warten=0.2):
            pass
    import os
    os.utime(sperre, (0, 0))  # verwaiste Sperre
    with ol._gesperrt(warten=0.2):
        assert sperre.exists()
    assert not sperre.exists()


def test_alte_liste_ohne_ziele_wird_nach_leeren_nicht_wieder_aufgenommen(tmp_path):
    z1 = tmp_path / "eins.xlsx"
    _stapel(tmp_path, "s1", OHNE_KZ, z1)
    roh = json.loads(ol.pfad().read_text("utf-8"))
    ol.pfad().write_text(json.dumps(roh["offen"]), "utf-8")  # Format vor „ziele“
    assert ol.erfasst(z1)
    ol.leeren()
    assert ol.erfasst(z1) and ol.laden() == []


def test_pruef_fenster_km_als_formel(tmp_path):
    tk = pytest.importorskip("tkinter")
    z1 = tmp_path / "eins.xlsx"
    _stapel(tmp_path, "s1", OHNE_KZ, z1)
    (e,) = ol.laden()
    e.km = "=G2+100"
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, eintraege=[e])
        root.update()
        assert f.felder["km"].get() == "=G2+100"
    finally:
        root.destroy()


def test_offene_liste_behaelt_beleg_link(tmp_path):
    p = pa.PruefZeile(3, None, date(2026, 5, 22), 4.06, 8.03, 53909, "* Endziffer fehlt", "", "2026-05",
                      "Belege_PDF/Belege_05_2026_S06.pdf")
    e = ol.OffenerBeleg.aus_zeile(tmp_path / "z.xlsx", p)
    neu = ol.OffenerBeleg(**json.loads(json.dumps(asdict(e))))
    assert neu.pruefzeile().beleg == "Belege_PDF/Belege_05_2026_S06.pdf"
