import sys
from datetime import date
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import belege_core as bc  # noqa: E402
import pruef_assistent as pa  # noqa: E402
import verarbeitung as v  # noqa: E402
from test_erweiterungen import VORLAGE, _pdf  # noqa: E402
from verarbeitung import verarbeiten  # noqa: E402

SCHRIFT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


@pytest.mark.parametrize("text, erwartet", [
    ("28/11/2026 10:12", date(2026, 11, 28)),
    ("28/11/26", date(2026, 11, 28)),
    ("Datum: 28 / 11 / 2026", date(2026, 11, 28)),
    ("17109126 10:12", date(2026, 9, 17)),  # Schrägstriche als "1" gelesen
    ("Datum: 17l09l26", date(2026, 9, 17)),
    ("Beleg-Nr. 17109126", None),
    ("28110126 10:12", date(2026, 10, 28)),
    ("28/101126 10:12", None),
    ("Datum: 17L09L26", date(2026, 9, 17)),  # 28.10. oder 28.01.: mehrdeutig, lieber Prüfhinweis
])
def test_datum_mit_schraegstrich(text, erwartet):
    assert bc.parse_date(text) == erwartet


@pytest.mark.parametrize("datum", ["28/11/2026", "28/11/26"])
def test_schraegstrich_datum_ohne_pruefhinweis(tmp_path, datum):
    _pdf(tmp_path / "B", "a.pdf", f"Diesel 40,00 l 71,96\n1,799 €/l\nSumme 71,96\n{datum} 10:12\n"
                                  "Kennzeichen GE EL 1800\nKilometerstand 12345")
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "z.xlsx")
    assert [(z.datum, z.pruefhinweis) for _, z in erg.zeilen] == [(date(2026, 11, 28), "")]


def test_pruef_fenster_nimmt_datum_mit_schraegstrich():
    assert pa.werte_lesen("1800", "28/11/2026", "40", "71,96", "").datum == date(2026, 11, 28)
    assert pa.werte_lesen("1800", "28/11/26", "40", "71,96", "").datum == date(2026, 11, 28)


TANKKARTE = "ARAL\nSuper E10 40,00 l 71,96\n1,799 €/l\nSumme 71,96\n20.01.2026 10:12\nZahlung: DKV Card\n"


def test_tankkarte_ohne_km_und_endziffer_ohne_pruefhinweis(tmp_path):
    _pdf(tmp_path / "B", "a.pdf", TANKKARTE)
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "z.xlsx")
    assert [(z.endziffer, z.liter, z.preis, z.kilometerstand, z.pruefhinweis) for _, z in erg.zeilen] == \
        [(None, 40.0, 71.96, None, "")]
    assert any("Tankkarten-Beleg ohne Endziffer" in h for h in erg.hinweise)


def test_ohne_tankkarte_bleibt_pruefhinweis(tmp_path):
    _pdf(tmp_path / "B", "a.pdf", TANKKARTE.replace("DKV Card", "girocard"))
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "z.xlsx")
    (z,) = [z for _, z in erg.zeilen]
    assert "Endziffer/Kennzeichen fehlt" in z.pruefhinweis and "km fehlt" in z.pruefhinweis


def test_tankkarten_werbung_ist_keine_tankkarte(tmp_path):
    _pdf(tmp_path / "B", "a.pdf", TANKKARTE.replace("DKV Card", "girocard\nWir akzeptieren DKV und UTA"))
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "z.xlsx")
    (z,) = [z for _, z in erg.zeilen]
    assert "Endziffer/Kennzeichen fehlt" in z.pruefhinweis and "km fehlt" in z.pruefhinweis


@pytest.mark.parametrize("zahlung", ["Zahlung: DKV Card - Zahlung akzeptiert", "Zahlung: Shell\nCard"])
def test_tankkarte_bestaetigt_oder_umgebrochen(zahlung):
    assert not bc._tankkarte(["Zahlung: girocard", "DKV und UTA werden akzeptiert"])
    assert bc._tankkarte([l for l in TANKKARTE.replace("Zahlung: DKV Card", zahlung).splitlines() if l])


def test_tankkarte_nur_unsichere_werte_bleiben_markiert():
    d = bc.BelegDaten(datum=date(2026, 1, 20), menge=40.0, kraftstoff_preis=70.0, tankkarte=True)
    d.hinweise.append("OCR unsicher bei menge: 40,00, 46,00 -> 40,00 gewählt")
    (z,) = v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1"))
    assert z.pruefhinweis == "* Bitte prüfen/vervollständigen: Liter unsicher (a.pdf, Seite 1)"


def test_ki_meldet_tankkarte(fz=None):
    fz = bc.FahrzeugListe([])
    assert bc._from_llm({"tankkarte": True}, fz).tankkarte
    assert not bc._from_llm({"tankkarte": "false"}, fz).tankkarte


@pytest.mark.parametrize("feld, text, erwartet", [
    ("datum", "Datum: 28/11/26", "28.11.2026"),
    ("datum", "20.01.2026 12:57", "20.01.2026"),
    ("endziffer", "Kennzeichen GE EL 545E", "545E"),
    ("endziffer", "GE-EL 1800", "1800"),
    ("endziffer", "390", "390"),
    ("liter", "Diesel 40,00 l", "40,00"),
    ("liter", "56,370 l  1,799 €/l", "56,370"),
    ("preis", "Summe EUR 101,41", "101,41"),
    ("preis", "1,799 €/l  71,96", "71,96"),
    ("km", "Kilometerstand 11836", "11836"),
    ("km", "km 118.36O", "118360"),
    ("km", "Kilometer", None),
    ("endziffer", "GE EL 545€", "545E"),
    ("preis", "Danke", None),
])
def test_wert_bereinigen(feld, text, erwartet):
    assert pa.wert_bereinigen(feld, text) == erwartet


def _bild(text, groesse=28):
    font = ImageFont.truetype(SCHRIFT, groesse)
    img = Image.new("RGB", (40 + int(font.getlength(text)), groesse + 30), "white")
    ImageDraw.Draw(img).text((20, 12), text, font=font, fill="black")
    return img


@pytest.mark.parametrize("feld, text, erwartet", [
    ("datum", "28/11/2026", "28.11.2026"),
    ("preis", "Summe 71,96", "71,96"),
    ("km", "11836", "11836"),
    ("liter", "56,37 l", "56,37"),
    ("endziffer", "GE EL 545E", "545E"),
])
def test_bereich_lesen(feld, text, erwartet):
    if not bc.configure_tesseract() or not Path(SCHRIFT).exists():
        pytest.skip("Tesseract oder Schrift fehlt")
    assert pa.bereich_lesen(_bild(text), feld)[0] == erwartet


def test_markieren_und_zuordnen_im_pruef_fenster(tmp_path):
    tk = pytest.importorskip("tkinter")
    if not bc.configure_tesseract():
        pytest.skip("Tesseract fehlt")
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 71,96\nSumme 71,96\n20.01.2026\nKennzeichen GE EL 1800\n")
    ziel = tmp_path / "z.xlsx"
    verarbeiten(VORLAGE, tmp_path / "B", ziel)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, ziel, tmp_path / "B")
        root.update()
        assert f.bild is not None
        f.bild = _bild("Kilometerstand 11836")
        f.drehung, f.zoom = 0, 1.0
        f._zeichnen()
        ereignis = type("E", (), {})
        start, ende = ereignis(), ereignis()
        start.x, start.y = 5, 3
        ende.x, ende.y, ende.x_root, ende.y_root = f.bild.width - 5, f.bild.height - 3, 0, 0
        f.canvas.xview_moveto(0)
        f.canvas.yview_moveto(0)
        f._auswahl_start(start)
        f._auswahl_ziehen(ende)
        f.tk.Menu.tk_popup = lambda *a: None  # Menü nicht wirklich öffnen
        f._auswahl_ende(ende)
        assert f.auswahl_box[2] > f.auswahl_box[0]
        assert f.bereich_zuordnen("km") == "11836"
        assert f.felder["km"].get() == "11836"
        assert "übernommen" in f.marken_info.cget("text")
    finally:
        root.destroy()
