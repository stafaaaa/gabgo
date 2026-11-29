import contextlib
import json
import sys
import zipfile
from datetime import date
from pathlib import Path

import openpyxl
import pytest
from dataclasses import replace
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import belege_core as bc  # noqa: E402
import einstellungen  # noqa: E402
import ki_anbieter  # noqa: E402
import pruef_assistent as pa  # noqa: E402
from excel_vorlage import ExcelVorlage, VorlagenFehler, Zeile  # noqa: E402
from conftest import belegblatt, belegzeilen  # noqa: E402
from verarbeitung import pruefe_ziel_frei, verarbeiten, zeilen_aus_beleg  # noqa: E402

VORLAGE = ROOT / "Tanken_neu - Kopie.xlsx"
FUSS = "\n20.01.2026 12:57\nKennzeichen GE EL 545E\nKilometerstand 11836\n"


@pytest.fixture(scope="module")
def fz():
    return ExcelVorlage(VORLAGE).fahrzeuge


def parse(text, fz):
    return bc.parse_text(text + FUSS, fz)


def liter(d):
    return [(z.liter, z.preis) for z in zeilen_aus_beleg(d, "q")]


@pytest.mark.parametrize("zeile,menge,einheit,preis", [
    ("CNG 14,25 kg 1,399 EUR/kg 19,94", 14.25, "kg", 19.94),
    ("Bio-CNG 9,80 kg 1,49 €/kg 14,60", 9.80, "kg", 14.60),
    ("Erdgas H-Gas 11,02 kg 16,42 EUR", 11.02, "kg", 16.42),
    ("LPG 38,40 l 0,999 €/l 38,36", 38.40, "l", 38.36),
    ("Autogas 41,00 Liter 40,96 EUR", 41.0, "l", 40.96),
])
def test_gas_ist_kraftstoff(fz, zeile, menge, einheit, preis):
    d = parse(f"{zeile}\nSumme {preis:.2f}".replace(".", ","), fz)
    assert (d.menge, d.einheit, d.kraftstoff_preis) == (menge, einheit, preis)
    assert liter(d) == [(menge, preis)]


def test_waesche_mit_tankung_eigene_zeile(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nWaschanlage Programm 3 14,99\nSumme 84,99", fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 14.99)]


def test_doppelt_gedruckte_waesche_zaehlt_einmal(fz):
    d = parse("Super 56,37 l 101,41\n1,799 €/l\nWash Glanzwäsche € 11,49\n0082 Glanzwäsche 11,49 EUR\n"
              "Summe 112,90", fz)
    assert liter(d) == [(56.37, 101.41), ("Wäsche", 11.49)] and d.rest() == 0


@pytest.mark.parametrize("waesche", ["Textilwäsche 0,00", "Glanzwäsche\n0,00 EUR", "Wäsche\nSumme 70,00"])
def test_keine_waesche_zeile_bei_0_euro(fz, waesche):
    d = parse(f"Diesel 40,00 l 70,00\n1,750 €/l\n{waesche}\nSumme 70,00", fz)
    assert liter(d) == [(40.0, 70.0)]
    assert not d.hat_waesche


def test_waesche_ohne_preis_aus_zeile_wird_nie_geschrieben(fz):
    d = bc.BelegDaten(fahrzeug=fz.keys["545E"], datum=date(2026, 1, 1), waesche_preis=0.0)
    assert zeilen_aus_beleg(d, "q") == []


@pytest.mark.parametrize("zeile,art,preis", [
    ("AdBlue 10,00 l 8,99", "AdBlue", 8.99),
    ("Innenreinigung 12,00", "Pflege", 12.0),
    ("Staubsauger 2,00", "Pflege", 2.0),
    ("Autopflege Cockpitspray 6,49", "Pflege", 6.49),
    ("Scheibenreiniger Sommer 5,99", "Wischwasser", 5.99),
    ("Wischwasser 3l 4,49", "Wischwasser", 4.49),
    ("Motoröl 5W-30 1l 14,90", "Motoröl", 14.90),
    ("Zubehör Eiskratzer 3,50", "Zubehör", 3.50),
])
def test_sonstige_posten_mit_tankung(fz, zeile, art, preis):
    d = parse(f"Diesel 40,00 l 70,00\n1,750 €/l\n{zeile}\nSumme {70 + preis:.2f}".replace(".", ","), fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", preis)]
    assert dict(d.posten).get(art, d.waesche_preis) == preis and d.rest() == 0


def test_nur_pflege_ohne_tankung_wird_uebernommen(fz):
    d = parse("Innenreinigung\n15,00\nSumme 15,00", fz)
    assert not d.fehlende_pflichtfelder() and liter(d) == [("Wäsche", 15.0)]


def _pdf(ordner: Path, name: str, text: str):
    import pymupdf
    ordner.mkdir(exist_ok=True)
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), text, fontsize=9)
    doc.save(ordner / name)


def test_nicht_zugeordneter_betrag_wird_gemeldet(tmp_path):
    _pdf(tmp_path / "B", "x.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nKaffee 3,20\nSumme 73,20" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "t.xlsx")
    assert [(z.liter, z.preis) for _, z in erg.zeilen] == [(40.0, 70.0), ("Wäsche", 3.2)]
    assert any("x.pdf (Seite 1)" in h and "3,20 € keiner Position zugeordnet" in h for h in erg.hinweise)


def test_unbekanntes_fahrzeug_wird_angelegt(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "neu.pdf", "Super E10 30,00 l 52,50\n1,750 €/l\n02.03.2026\nKennzeichen GE EL 4711\n"
                            "Kilometerstand 5000\nSumme 52,50")
    ziel = tmp_path / "t.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert [(z.endziffer, z.liter) for _, z in erg.zeilen] == [(4711, 30.0)]
    liste = openpyxl.load_workbook(ziel)["Liste KfZ_Fahrer"]
    letzte = max(r for r in range(1, liste.max_row + 1) if liste.cell(r, 1).value not in (None, ""))
    assert [liste.cell(letzte, c).value for c in (1, 2, 3)] == [4711, "GE EL 4711", "Neu"]
    vorher = openpyxl.load_workbook(VORLAGE)["Liste KfZ_Fahrer"]
    assert [c.value for c in liste[letzte - 1]][:3] == [c.value for c in vorher[letzte - 1]][:3]
    ws = belegblatt(ziel, "2026-03")
    bereich = int(ws["B3"].value.split("$C$")[1].split(",")[0])
    assert bereich >= letzte
    assert "neu angelegt" in erg.pruefung.read_text(encoding="utf-8-sig")
    assert "4711" in "\n".join(erg.zusammenfassung())

    # zweiter Lauf: Fahrzeug steht jetzt in der Liste, keine zweite Anlage, kein Duplikat
    _pdf(belege, "neu2.pdf", "Super E10 20,00 l 35,00\n1,750 €/l\n05.03.2026\nKennzeichen GE EL 4711\n"
                             "Kilometerstand 5300\nSumme 35,00")
    erg2 = verarbeiten(VORLAGE, belege, ziel)
    assert [z.liter for _, z in erg2.zeilen] == [20.0] and erg2.neue_fahrzeuge == []
    liste = openpyxl.load_workbook(ziel)["Liste KfZ_Fahrer"]
    assert [liste.cell(r, 1).value for r in range(1, liste.max_row + 1)].count(4711) == 1


def test_vlookup_bereich_wird_erweitert(tmp_path):
    import excel_vorlage as ev
    xml = "<f>VLOOKUP(A3,'Liste KfZ_Fahrer'!$A$2:$C$997,2,FALSE)</f>"
    assert "$C$1200" in ev._bereich_erweitern(xml, 1200)
    assert ev._bereich_erweitern(xml, 60) == xml


def test_ki_bekommt_seitenbild_openrouter(fz, monkeypatch):
    gesendet = {}

    def post(url, body, headers, timeout):
        gesendet.update(url=url, body=body, headers=headers)
        return {"choices": [{"message": {"content": "```json\n" + json.dumps({
            "kennzeichen": "GE EL 545E", "datum": "20.01.2026", "menge": 56.37, "einheit": "l",
            "kraftstoff_preis": 101.41, "waesche_preis": 0, "summe": 109.40,
            "posten": [{"art": "AdBlue", "preis": 7.99}, {"art": "Pflege", "preis": 0}]}) + "\n```"}}]}

    monkeypatch.setattr(ki_anbieter, "_post", post)
    ki = ki_anbieter.KiEinstellung("openrouter", "", "sk-test")
    d = ki_anbieter.frage_ki(ki, "OCR", Image.new("RGB", (40, 60), "white"), fz)
    assert gesendet["url"] == ki_anbieter.OPENROUTER_URL
    assert gesendet["body"]["model"] == "anthropic/claude-haiku-5.5"
    assert gesendet["headers"]["Authorization"] == "Bearer sk-test"
    teile = gesendet["body"]["messages"][0]["content"]
    assert teile[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert (d.fahrzeug.endziffer, d.menge, d.waesche_preis, d.posten) == ("545E", 56.37, None, (("AdBlue", 7.99),))


@pytest.mark.parametrize("anbieter,pruefe", [
    ("openai", lambda u, b, h: b["messages"][0]["content"][1]["type"] == "image_url" and "Bearer" in h["Authorization"]),
    ("gemini", lambda u, b, h: "gemini" in u and "inline_data" in b["contents"][0]["parts"][1] and h["x-goog-api-key"]),
    ("anthropic", lambda u, b, h: b["messages"][0]["content"][0]["type"] == "image" and h["x-api-key"]),
    ("ollama", lambda u, b, h: len(b["images"]) == 1 and b["format"] == "json"),
])
def test_direkte_anbieter_payload(fz, monkeypatch, anbieter, pruefe):
    antwort = json.dumps({"kennzeichen": "GE EL 545E", "menge": 10})
    formen = {"openai": {"choices": [{"message": {"content": antwort}}]},
              "gemini": {"candidates": [{"content": {"parts": [{"text": antwort}]}}]},
              "anthropic": {"content": [{"type": "text", "text": antwort}]},
              "ollama": {"response": antwort}}
    gesehen = []
    monkeypatch.setattr(ki_anbieter, "_post", lambda u, b, h, t: gesehen.append(bool(pruefe(u, b, h))) or formen[anbieter])
    ki = ki_anbieter.KiEinstellung(anbieter, "", "key", bild=True)
    d = ki_anbieter.frage_ki(ki, "OCR", Image.new("RGB", (20, 20)), fz)
    assert gesehen == [True] and d.menge == 10


def test_ki_ohne_api_key(fz):
    with pytest.raises(ValueError, match="API-Key"):
        ki_anbieter.frage_ki(ki_anbieter.KiEinstellung("openrouter"), "x", None, fz)


def test_ki_fehler_landet_im_protokoll(fz, monkeypatch):
    def kaputt(*a, **k):
        raise ValueError("HTTP 401 Unauthorized")
    monkeypatch.setattr(ki_anbieter, "_post", kaputt)
    seite = bc.BelegSeite(Path("x.pdf"), 1, text="Diesel 40,00 l\nKennzeichen GE EL 545E")
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", api_key="k"))
    assert any("HTTP 401" in h for h in d.hinweise)


def test_einstellungen_dauerhaft(tmp_path, monkeypatch):
    import tankbelege_app as app
    monkeypatch.setenv("TANKBELEGE_EINSTELLUNGEN", str(tmp_path / "e.json"))
    einstellungen.speichern({"ki_anbieter": "openrouter", "ziel": "Z.xlsx", "ki_anbieter_daten": {
        "openrouter": {"modell": "deepseek/deepseek-v4.1-flash", "api_key": einstellungen.verschluesseln("sk-1"),
                       "bild": True}}})
    assert "sk-1" not in (tmp_path / "e.json").read_text()
    anbieter, je = app.ki_aus_einstellungen(einstellungen.laden())
    ki = app.ki_einstellung(anbieter, je)
    assert (ki.anbieter, ki.modell, ki.api_key, ki.bild) == ("openrouter", "deepseek/deepseek-v4.1-flash", "sk-1", True)
    assert je["ollama"]["modell"] == bc.OLLAMA_MODEL and je["ollama"]["bild"] is False


def test_geoeffnete_zieldatei_wird_erkannt(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00" + FUSS)
    ziel = tmp_path / "t.xlsx"
    verarbeiten(VORLAGE, belege, ziel)
    vorher = ziel.read_bytes()
    (tmp_path / ".~lock.t.xlsx#").write_text("x")
    with pytest.raises(VorlagenFehler, match="geöffnet"):
        verarbeiten(VORLAGE, belege, ziel)
    assert ziel.read_bytes() == vorher and not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob("*.lock"))
    (tmp_path / ".~lock.t.xlsx#").unlink()
    pruefe_ziel_frei(ziel)


def test_fahrzeug_aus_fester_vorlage_beim_anhaengen(tmp_path):
    """Steht ein Fahrzeug nur in der festen Vorlage, nicht im alten Ziel, wird es mit Fahrer übernommen."""
    import excel_vorlage as ev
    ziel = tmp_path / "alt.xlsx"
    with zipfile.ZipFile(VORLAGE) as a, zipfile.ZipFile(ziel, "w") as b:
        for info in a.infolist():
            data = a.read(info.filename)
            if info.filename == ExcelVorlage(VORLAGE).liste_part:
                xml = data.decode()
                ws = openpyxl.load_workbook(VORLAGE)["Liste KfZ_Fahrer"]
                nr = next(r for r in range(2, ws.max_row + 1) if ws.cell(r, 1).value == 1800)
                weg = ws[nr]
                m = next(m for m in ev.ROW_RE.finditer(xml) if m.group(1) == str(nr))
                data = (xml[:m.start()] + xml[m.end():]).encode()
            b.writestr(info, data)
    endziffer, kz, fahrer = (c.value for c in weg[:3])
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", f"Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00\n20.01.2026\nKennzeichen {kz}\nkm 100")
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert [z.endziffer for _, z in erg.zeilen] == [endziffer]
    werte = [[c.value for c in r[:3]] for r in openpyxl.load_workbook(ziel)["Liste KfZ_Fahrer"].iter_rows()]
    assert [endziffer, kz, fahrer] in werte


def test_waesche_0_euro_nimmt_keinen_folgepreis(fz):
    d = parse("Super 30,00 l 52,50\n1,750 €/l\nWäsche 0,00\nKaffee 3,20\nSumme 55,70", fz)
    assert liter(d) == [(30.0, 52.5), ("Wäsche", 3.2)] and d.rest() == 3.2


def test_gleich_teure_verschiedene_posten_zaehlen_beide(fz):
    d = parse("Innenreinigung 5,00\nStaubsauger 5,00\nSumme 10,00", fz)
    assert sum(p for _, p in liter(d)) == 10.0 and d.rest() == 0


def test_tankmenge_nach_zusatzartikel(fz):
    d = parse("Wischwasser 4,99\n40,00 l 70,00\nSumme 74,99", fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 4.99)] and d.kraftstoff_preis == 70.0


def test_motoroel_diesel_ist_keine_tankung(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nMotoröl Diesel 1,00 l 14,90\nSumme 84,90", fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 14.9)] and d.posten == (("Motoröl", 14.9),)


def test_neues_kennzeichen_anderer_ort(tmp_path):
    _pdf(tmp_path / "B", "n.pdf", "Super E10 30,00 l 52,50\n02.03.2026\nKennzeichen B AB 1234\n"
                                  "Kilometerstand 5000\nSumme 52,50")
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "t.xlsx")
    assert [(z.endziffer, z.liter) for _, z in erg.zeilen] == [(1234, 30.0)]


def test_ki_bekommt_bild_bei_text_pdf_und_bucht_posten_einmal(tmp_path, fz, monkeypatch):
    _pdf(tmp_path, "t.pdf", "Diesel 40,00 l\nSumme 77,99\n20.01.2026 12:57\nKennzeichen GE EL 545E\n")
    seite = next(bc.iter_belege(tmp_path))
    assert seite.text and seite.image is None
    erhalten = {}

    def frage(ki, text, bild, fahrzeuge, timeout=180):
        erhalten["bild"] = bild
        return bc.BelegDaten(kilometerstand=11836, posten=(("AdBlue", 7.99),))

    monkeypatch.setattr(ki_anbieter, "frage_ki", frage)
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert erhalten["bild"] is not None
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 7.99)] and d.posten == (("AdBlue", 7.99),) and d.rest() == 0


def test_einstellungsdatei_nur_fuer_eigenen_benutzer(tmp_path, monkeypatch):
    import os
    import stat
    monkeypatch.setenv("TANKBELEGE_EINSTELLUNGEN", str(tmp_path / "e.json"))
    einstellungen.speichern({"a": 1})
    einstellungen.speichern({"a": 2})
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / "e.json").stat().st_mode) == 0o600
    assert einstellungen.laden() == {"a": 2}


def test_gebindegroesse_nach_zusatzartikel(fz):
    d = parse("Wischwasser 4,99\n5,00 l\nDiesel 40,00 l 70,00\nSumme 74,99", fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 4.99)] and d.kraftstoff_preis == 70.0


def test_adblue_getrennt_geschrieben_zaehlt_einmal(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nAdBlue 7,99\nAd Blue 7,99\nSumme 77,99", fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 7.99)] and d.posten == (("AdBlue", 7.99),)


def test_gelesener_kraftstoffpreis_bleibt_bei_ki_posten(tmp_path, fz, monkeypatch):
    _pdf(tmp_path, "r.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nRabatt -2,00\nSumme 75,00\n"
                            "20.01.2026 12:57\nKennzeichen GE EL 545E\n")
    seite = next(bc.iter_belege(tmp_path))
    monkeypatch.setattr(ki_anbieter, "frage_ki", lambda *a, **k: bc.BelegDaten(posten=(("AdBlue", 7.0),)))
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert d.kraftstoff_preis == 70.0


def test_literzahl_vor_kraftstoffzeile_nach_zusatzartikel(fz):
    d = parse("Wischwasser 4,99\n40,00 l\nDiesel 70,00\nSumme 74,99", fz)
    assert liter(d) == [(40.0, 70.0), ("Wäsche", 4.99)] and d.kraftstoff_preis == 70.0


def test_zwei_motoroele_gleicher_preis(fz):
    d = parse("Öl 5W-30 12,90\nÖl 10W-40 12,90\nSumme 25,80", fz)
    assert liter(d) == [("Wäsche", 25.8)] and d.rest() == 0


def test_abgeleiteter_preis_ueberlebt_mehrheitsentscheid(fz):
    a = parse("Diesel 40,00 l\nAdBlue\nSumme 77,99", fz)
    assert a.preis_abgeleitet
    assert bc.combine([a, a]).preis_abgeleitet


def test_motoroel_schreibweisen_zaehlen_einmal(fz):
    d = parse("Öl 5W-30 12,90\nÖl 5W30 12,90\nSumme 12,90", fz)
    assert liter(d) == [("Wäsche", 12.9)]


def test_direkt_gelesener_preis_gewinnt_beim_mehrheitsentscheid(fz):
    abgeleitet = parse("Diesel 40,00 l\nSumme 70,00", fz)
    gelesen = parse("Diesel 40,00 l 70,00\nSumme 70,00", fz)
    assert abgeleitet.preis_abgeleitet and not gelesen.preis_abgeleitet
    assert not bc.combine([abgeleitet, gelesen]).preis_abgeleitet


def test_waesche_mit_bindestrich_zaehlt_einmal(fz):
    d = parse("Super 56,37 l 101,41\n1,799 €/l\nWash-Glanzwäsche 11,49\n0082 Glanzwäsche 11,49\nSumme 112,90", fz)
    assert liter(d) == [(56.37, 101.41), ("Wäsche", 11.49)] and d.waesche_preis == 11.49


def test_feste_vorlage_enthaelt_becke_und_boediger(fz):
    assert {(f.endziffer, f.kennzeichen, f.fahrer) for f in fz.fahrzeuge} >= {
        (1800, "GE EL 1800", "Becke"), (390, "GE EL 390", "Bödiger")}


def test_390_und_390e_sind_dasselbe_fahrzeug_fuer_duplikate(tmp_path):
    """GE EL 390 steht als 390 und 390E in der Vorlage; derselbe Beleg zählt nur einmal."""
    belege = tmp_path / "B"
    text = "Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00\n20.01.2026\nKennzeichen GE EL {}\nkm 100"
    _pdf(belege, "a.pdf", text.format("390"))
    _pdf(belege, "b.pdf", text.format("390E"))
    erg = verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx")
    assert len(erg.zeilen) == 1 and erg.duplikate == 1


def _eintragungen(ziel):
    return belegzeilen(ziel)


def test_pdf_link_in_h_pruefhinweis_in_i_und_gelb(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00\n20.01.2026\nKennzeichen GE EL 1800")
    ziel = tmp_path / "z.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    (zeile,) = _eintragungen(ziel)
    assert zeile[0] == 1800 and zeile[4] == 40.0 and zeile[5] == 70.0 and zeile[6] is None
    assert pa._hinweis_aus_zelle(zeile[7]) == (
        "* Bitte prüfen/vervollständigen: Handschrift/km fehlt oder unleserlich (a.pdf, Seite 1)",
        "Belege_Vorschau/a_S1.png")
    ws = belegblatt(ziel)
    assert (ws["H1"].value, ws["I1"].value) == ("Beleg (PDF öffnen)", "Prüfhinweis")
    assert ws.tables["Tankbelege_2026_01"].ref == "A1:I3"
    assert ws["H3"].value == '=HYPERLINK("Belege_PDF/a_S01.pdf","01.2026 – Seite 1")'
    assert (tmp_path / "Belege_PDF" / "a_S01.pdf").is_file() and zeile[8] == ws["H3"].value
    regeln = [r for cf in ws.conditional_formatting for r in cf.rules]
    assert [r.formula for r in regeln] == [['LEFT($I3,1)="*"']]
    assert regeln[0].dxf.fill.bgColor.rgb == "FFFFF2CC"
    assert "Mit Prüfhinweis (gelb):    1 Zeilen" in erg.zusammenfassung()
    _pdf(belege, "b.pdf", "Super 30,00 l 52,50\n1,750 €/l\nSumme 52,50\n21.01.2026\nKennzeichen GE EL 1800")
    verarbeiten(VORLAGE, belege, ziel)
    ws = belegblatt(ziel)
    assert len([r for cf in ws.conditional_formatting for r in cf.rules]) == 1 and ws.max_row == 4


def test_vollstaendiger_beleg_ohne_pruefhinweis(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00\n20.01.2026\nKennzeichen GE EL 1800\nKilometerstand 5000")
    ziel = tmp_path / "z.xlsx"
    verarbeiten(VORLAGE, belege, ziel)
    assert _eintragungen(ziel)[0][7] is None
    ws = belegblatt(ziel)
    assert ws["I1"].value == "Prüfhinweis" and len(list(ws.conditional_formatting)) == 1
    t = ws.tables["Tankbelege_2026_01"]
    assert t.ref == "A1:I3" and [c.name for c in t.tableColumns][-2:] == ["Beleg (PDF öffnen)", "Prüfhinweis"]
    assert ws["B3"].value.startswith("=VLOOKUP")
    verarbeiten(VORLAGE, belege, ziel)  # Zieldatei mit 9 Spalten wird weitergeführt
    t = belegblatt(ziel).tables["Tankbelege_2026_01"]
    assert len(t.tableColumns) == 9 and t.tableColumns[-1].id == 9


def test_fehlende_endziffer_wird_mit_hinweis_eingetragen(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nSumme 70,00\n20.01.2026\nKilometerstand 5000")
    ziel = tmp_path / "z.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    (zeile,) = _eintragungen(ziel)
    assert zeile[0] is None and zeile[3].date() == date(2026, 1, 20) and zeile[5] == 70.0
    assert "Endziffer/Kennzeichen fehlt" in zeile[7] and erg.uebersprungen == 0
    # zweiter Lauf: nicht doppelt, auch nachdem die Endziffer von Hand ergänzt wurde
    assert verarbeiten(VORLAGE, belege, ziel).zeilen == []
    wb = openpyxl.load_workbook(ziel)
    wb["2026-01"]["A3"] = 1800
    wb.save(ziel)
    assert verarbeiten(VORLAGE, belege, ziel).zeilen == []


def test_nur_summe_erkannt_wird_mit_hinweis_eingetragen(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Shop\nSumme 23,40\n20.01.2026\nKennzeichen GE EL 1800")
    ziel = tmp_path / "z.xlsx"
    verarbeiten(VORLAGE, belege, ziel)
    (zeile,) = _eintragungen(ziel)
    assert zeile[0] == 1800 and zeile[4] is None and zeile[5] == 23.4
    assert "Position unklar, nur Summe erkannt" in zeile[7]


def test_ohne_datum_kein_teilabgleich_mit_anderem_tag(tmp_path):
    import verarbeitung as v
    assert not v._teil_gleich(("1800", None, "Wäsche", 11.49), ("1800", date(2026, 1, 5), "Wäsche", 11.49))
    assert v._teil_gleich(("1800", None, None, None), ("1800", None, None, None))
    assert v._teil_gleich(("", date(2026, 1, 5), "Wäsche", 11.49), ("1800", date(2026, 1, 5), "Wäsche", 11.49))


def test_ohne_datum_und_preis_kein_erneuter_eintrag(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Diesel 40,00 l\nKennzeichen GE EL 1800\nKilometerstand 5000")
    ziel = tmp_path / "z.xlsx"
    assert len(verarbeiten(VORLAGE, belege, ziel).zeilen) == 1
    assert verarbeiten(VORLAGE, belege, ziel).zeilen == []


def test_ersatzzeile_behaelt_kilometerstand(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Shop\nSumme 23,40\n20.01.2026\nKennzeichen GE EL 1800\nKilometerstand 5000")
    ziel = tmp_path / "z.xlsx"
    verarbeiten(VORLAGE, belege, ziel)
    assert _eintragungen(ziel)[0][6] == 5000


def test_unsichere_zusatzposition_bekommt_pruefhinweis():
    import verarbeitung as v
    d = bc.BelegDaten(datum=date(2026, 1, 20), posten=(("AdBlue", 7.99),))
    d.fahrzeug = bc.Fahrzeug("1800", "GE EL 1800", "Becke")
    d.hinweise.append("OCR unsicher bei posten: gelesen ... gewählt")
    (z,) = v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1"))
    assert z.pruefhinweis == "* Bitte prüfen/vervollständigen: Zusatzposition unsicher (a.pdf, Seite 1)"


@pytest.mark.parametrize("menge, preis, ok", [
    (56.37, 101.41, True),   # 1,799
    (40.0, 64.76, True),     # 1,619
    (30.0, 62.97, True),     # 2,099
    (20.0, 44.78, True),     # 2,239
    (10.0, 13.59, True),     # 1,359 – untere Grenze
    (10.0, 25.49, True),     # 2,549 – obere Grenze
    (10.0, 13.39, False),    # 1,339 < 1,35
    (10.0, 25.59, False),    # 2,559 > 2,55
    (40.0, 70.00, False),    # 1,750
    (40.0, 71.94, False),    # 1,7985
])
def test_literpreis_rechnerisch_bestaetigt(menge, preis, ok):
    import verarbeitung as v
    assert v.literpreis_bestaetigt(bc.BelegDaten(menge=menge, kraftstoff_preis=preis)) is ok


def test_berechneter_preis_bestaetigt_nichts():
    import verarbeitung as v
    assert not v.literpreis_bestaetigt(bc.BelegDaten(menge=40.0, kraftstoff_preis=71.96, preis_berechnet=True))


def _beleg(**kw):
    d = bc.BelegDaten(datum=date(2026, 1, 20), kilometerstand=5000, **kw)
    d.fahrzeug = bc.Fahrzeug("1800", "GE EL 1800", "Becke")
    return d


def test_plausibler_literpreis_unterdrueckt_ocr_warnung():
    import verarbeitung as v
    for preis, erwartet in [(71.96, None), (70.00, "Liter unsicher, Preis unsicher")]:
        d = _beleg(menge=40.0, kraftstoff_preis=preis)
        d.hinweise += ["OCR unsicher bei menge: ...", "OCR unsicher bei kraftstoff_preis: ...",
                       "OCR unsicher bei kilometerstand: ..."]
        (z,) = v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1"))
        gruende = z.pruefhinweis.split(": ", 1)[1]
        assert gruende.startswith(erwartet + ", " if erwartet else "Handschrift/km unsicher")


def test_shop_rest_nur_im_protokoll(tmp_path):
    _pdf(tmp_path / "B", "x.pdf", "Diesel 40,00 l 71,96\n1,799 €/l\nKaffee 3,20\nSumme 75,16" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "t.xlsx")
    assert [(z.liter, z.preis, z.pruefhinweis or None) for _, z in erg.zeilen] == [(40.0, 71.96, None), ("Wäsche", 3.2, None)]
    assert any("3,20 € Shop-/Restbetrag ohne Art als eigene Zeile" in h for h in erg.hinweise)
    assert "3,20 € Shop-/Restbetrag ohne Art als eigene Zeile" in erg.pruefung.read_text(encoding="utf-8-sig")


def test_kombibon_summe_gleich_einzelposition_kein_fehlalarm():
    import verarbeitung as v
    d = _beleg(menge=40.0, kraftstoff_preis=70.0, waesche_preis=11.49, summe=70.0)
    assert all(not z.pruefhinweis for z in v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1")))
    d = _beleg(menge=40.0, kraftstoff_preis=70.0, waesche_preis=11.49, summe=60.0)
    assert "Positionen übersteigen die Summe" in v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "q"))[0].pruefhinweis


def _km_excel(*eintraege):
    excel = ExcelVorlage(VORLAGE)
    excel.eintrag_zeilen = [(3 + i, (e, d, 40.0, 70.0), km) for i, (e, d, km) in enumerate(eintraege)]
    return excel


@pytest.mark.parametrize("km, datum, erwartet", [
    (4000, date(2026, 1, 5), "1800"),    # nur im Korridor von 1800 (± 1.500 km), vor dessen 5000 km am 10.01.
    (6400, date(2026, 1, 25), None),     # passt zu 1800 und 545E – mehrdeutig
    (7200, date(2026, 1, 25), "545E"),
    (20000, date(2026, 1, 25), None),    # passt zu keinem
    (4000, date(2026, 1, 25), None),     # 1800 hatte am 10.01. schon 5000 km – zeitlich unplausibel
    (5500, None, None),                  # ohne Datum mehrdeutig
])
def test_endziffer_ueber_km_verlauf(km, datum, erwartet):
    import verarbeitung as v
    excel = _km_excel((1800, date(2026, 1, 10), 5000), ("545E", date(2026, 1, 10), 6000))
    d = bc.BelegDaten(datum=datum, menge=40.0, kraftstoff_preis=71.96, kilometerstand=km)
    gefunden = v._km_zuordnung(excel, [d])
    assert (str(d.fahrzeug.endziffer) if d.fahrzeug else None) == erwartet
    assert gefunden == ({id(d)} if erwartet else set())


def test_km_verlauf_aus_neuen_belegen_und_unbekanntem_fahrzeug():
    import verarbeitung as v
    excel = _km_excel()
    bekannt = _beleg(menge=40.0, kraftstoff_preis=71.96)
    neu = bc.BelegDaten(datum=date(2026, 1, 22), kilometerstand=5400, menge=30.0, kraftstoff_preis=53.97)
    neu.fahrzeug = bc.Fahrzeug("4711", "GE EL 4711", "Neu", neu=True)
    assert v._km_zuordnung(excel, [bekannt, neu]) == {id(neu)} and neu.fahrzeug is bekannt.fahrzeug


def test_km_ergaenzte_endziffer_ohne_gelb(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Diesel 40,00 l 71,96\nSumme 71,96\n10.01.2026\nKennzeichen GE EL 1800\nKilometerstand 5000")
    _pdf(belege, "b.pdf", "Diesel 30,00 l 53,97\nSumme 53,97\n25.01.2026\nKilometerstand 5600")
    erg = verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx")
    assert [(z.endziffer, z.kilometerstand, z.pruefhinweis or None) for _, z in erg.zeilen] == \
        [(1800, 5000, None), (1800, 5600, None)]
    assert any("über KM-Verlauf ergänzt" in h for h in erg.hinweise)


def test_km_ergaenzt_steht_im_pruefhinweis_wenn_markiert():
    import verarbeitung as v
    d = _beleg(menge=40.0, kraftstoff_preis=70.0)
    d.hinweise.append("OCR unsicher bei menge: ...")
    (z,) = v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1"), km_ergaenzt=True)
    assert "Liter unsicher, Endziffer über KM-Verlauf ergänzt" in z.pruefhinweis


OHNE_KZ = "Tankstelle Musterstadt, Hauptstraße 1\nDiesel 40,00 l 71,96\nSumme 71,96\n20.01.2026\n"
MIT_KZ = OHNE_KZ + "Kennzeichen GE EL 1800\nKilometerstand 5000"


@pytest.mark.parametrize("erst, dann", [(OHNE_KZ, MIT_KZ), (MIT_KZ, OHNE_KZ)])
def test_duplikat_ohne_endziffer_behaelt_vollstaendigen(tmp_path, erst, dann):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", erst)
    _pdf(belege, "b.pdf", dann)
    erg = verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx")
    assert [(z.endziffer, z.kilometerstand, z.pruefhinweis or None) for _, z in erg.zeilen] == [(1800, 5000, None)]
    assert erg.duplikate == 1


def test_gleiche_werte_verschiedene_endziffern_bleiben(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", MIT_KZ)
    _pdf(belege, "b.pdf", OHNE_KZ + "Kennzeichen GE EL 545E\nKilometerstand 11836")
    erg = verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx")
    assert sorted(str(z.endziffer) for _, z in erg.zeilen) == ["1800", "545E"]


def test_vorhandene_zeile_ohne_endziffer_wird_ergaenzt(tmp_path):
    belege = tmp_path / "B"
    ziel = tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", OHNE_KZ)
    verarbeiten(VORLAGE, belege, ziel)
    (zeile,) = _eintragungen(ziel)
    assert zeile[0] is None and pa._hinweis_aus_zelle(zeile[7])[0].startswith("* ")
    _pdf(belege, "b.pdf", MIT_KZ)
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert erg.zeilen == [] and [n for n, _ in erg.ergaenzt] == [("2026-01", 3)]
    (zeile,) = _eintragungen(ziel)
    assert (zeile[0], zeile[4], zeile[5], zeile[6], zeile[7] or None) == (1800, 40.0, 71.96, 5000, None)
    ws = belegblatt(ziel)
    assert ws["B3"].value.startswith("=VLOOKUP") and ws.tables["Tankbelege_2026_01"].ref == "A1:I3"
    assert "In Zeilen ohne Endziffer ergänzt: Reiter 2026-01, Zeile 3" in erg.zusammenfassung()
    assert verarbeiten(VORLAGE, belege, ziel).zeilen == []


def test_bildausschnitt_und_link_in_spalte_h(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "Scan März.pdf", OHNE_KZ)
    ziel = tmp_path / "Ziel" / "z.xlsx"
    verarbeiten(VORLAGE, belege, ziel)
    name = pa.vorschau_name(belege / "Scan März.pdf", 1)
    assert name.startswith("Scan_März_") and name.endswith("_S1.png")
    bild = ziel.parent / "Belege_Vorschau" / name
    with Image.open(bild) as im:
        assert im.width < 900 and im.height < 600  # A4 bei 200 dpi wäre 1654 x 2339, zugeschnitten auf den Text
    ws = belegblatt(ziel)
    assert ws["I3"].value.startswith(f'=HYPERLINK("Belege_Vorschau/{name}","* Bitte prüfen')
    regeln = [r for cf in ws.conditional_formatting for r in cf.rules]
    assert [r.formula for r in regeln] == [['LEFT($I3,1)="*"']]
    (p,) = pa.gelbe_zeilen(ziel)
    assert p.zeile == 3 and p.vorschau == f"Belege_Vorschau/{name}" and p.quelle() == ("Scan März.pdf", 1)
    assert pa.bild_laden(p, ziel, None).size == Image.open(bild).size
    bild.unlink()  # ohne gespeichertes Bild: Seite aus dem Belege-Ordner
    assert pa.bild_laden(p, ziel, belege) is not None


def test_zuschneiden_entfernt_weissen_rand():
    im = Image.new("RGB", (1000, 1400), "white")
    im.paste((0, 0, 0), (300, 200, 600, 900))
    im.putpixel((50, 50), (0, 0, 0))  # Staubkorn
    assert pa.zuschneiden(im, rand=10).size == (320, 720)


def test_langer_pruefhinweis_als_hyperlink():
    z = Zeile(1800, date(2026, 1, 20), 40.0, 70.0, pruefhinweis="* " + 'x"y' * 120, vorschau="Belege_Vorschau/a.png")
    zelle = ExcelVorlage(VORLAGE)._pruef_cell("H3", z, None)
    text, link = pa._hinweis_aus_zelle("=" + zelle.split("<f>")[1].split("</f>")[0].replace("&amp;", "&")
                                       .replace("&quot;", '"'))
    assert (text, link) == (z.pruefhinweis, z.vorschau)


@pytest.mark.parametrize("eingabe, erwartet", [
    (("1800", "20.01.2026", "56,37", "101,41", "11836"), (1800, date(2026, 1, 20), 56.37, 101.41, 11836)),
    (("545e", "20.01.26", "Wäsche", "11,49 €", ""), ("545E", date(2026, 1, 20), "Wäsche", 11.49, None)),
    (("", "", "", "", "12.345"), (None, None, None, None, 12345)),
])
def test_werte_lesen(eingabe, erwartet):
    z = pa.werte_lesen(*eingabe)
    assert (z.endziffer, z.datum, z.liter, z.preis, z.kilometerstand) == erwartet


@pytest.mark.parametrize("eingabe", [("1", "32.01.2026", "", "", ""), ("1", "", "", "abc", ""),
                                     ("1", "", "", "", "12,5x")])
def test_werte_lesen_fehler(eingabe):
    with pytest.raises(ValueError):
        pa.werte_lesen(*eingabe)


def _gelbe_datei(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", OHNE_KZ)
    _pdf(belege, "b.pdf", "Diesel 30,00 l 52,50\n1,750 €/l\nSumme 52,50\n21.01.2026\nKennzeichen GE EL 1800")
    ziel = tmp_path / "z.xlsx"
    verarbeiten(VORLAGE, belege, ziel)
    return belege, ziel


def test_pruef_assistent_speichert_zeile_und_entfernt_gelb(tmp_path):
    belege, ziel = _gelbe_datei(tmp_path)
    assert [p.zeile for p in pa.gelbe_zeilen(ziel)] == [3, 4]
    assert pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40,00", "71,96", "11900"),
                              blatt="2026-01") == "datei"
    zeilen = _eintragungen(ziel)
    assert (zeilen[0][0], zeilen[0][3].date(), zeilen[0][4], zeilen[0][5], zeilen[0][6], zeilen[0][7]) == \
        ("545E", date(2026, 1, 20), 40.0, 71.96, 11900, None)
    assert [p.zeile for p in pa.gelbe_zeilen(ziel)] == [4]
    ws = belegblatt(ziel)
    assert ws["B3"].value.startswith("=VLOOKUP") and ws.tables["Tankbelege_2026_01"].ref == "A1:I4"
    assert ws["D3"].number_format == ws["D4"].number_format
    wb = openpyxl.load_workbook(ziel, data_only=True)
    assert wb["2026-01"]["B3"].value == "GE EL 545E"
    pa.zeile_speichern(ziel, 4, pa.werte_lesen("1800", "21.01.2026", "30", "52,50", ""), blatt="2026-01")
    assert pa.gelbe_zeilen(ziel) == [] and len(_eintragungen(ziel)) == 2
    assert verarbeiten(VORLAGE, belege, ziel).zeilen == []  # erneuter Import: nichts doppelt


def test_pruef_assistent_nutzt_geoeffnetes_excel(tmp_path, monkeypatch):
    import types
    _, ziel = _gelbe_datei(tmp_path)
    zellen, gespeichert = {}, []

    class Bereich:
        def __init__(self, ref):
            self.ref = ref

        def ClearContents(self):
            zellen[self.ref] = None

        @property
        def Value(self):
            return zellen.get(self.ref)

        @Value.setter
        def Value(self, v):
            zellen[self.ref] = v

    blatt = types.SimpleNamespace(Range=Bereich)
    mappe = types.SimpleNamespace(FullName=str(ziel.resolve()), Worksheets=lambda name: blatt,
                                  Save=lambda: gespeichert.append(1))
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
    assert pa.zeile_speichern(ziel, 3, pa.werte_lesen("1800", "20.01.2026", "40", "71,96", ""),
                              blatt="2026-01") == "excel"
    assert zellen["A3"] == 1800 and zellen["E3"] == 40.0 and zellen["G3"] is None and zellen["H3"] is None
    assert gespeichert == [1] and ziel.read_bytes() == vorher


def test_pruef_fenster(tmp_path):
    tk = pytest.importorskip("tkinter")
    belege, ziel = _gelbe_datei(tmp_path)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, ziel, belege)
        root.update()
        assert f.win.attributes("-topmost") and f.bild is not None
        assert f.titel.get() == "Beleg 1 von 2 – Reiter 2026-01, Zeile 3"
        f._zoomen(1.15)
        f._drehen()
        f.felder["endziffer"].set("1800")
        f._speichern()
        assert f.titel.get() == "Beleg 2 von 2 – Reiter 2026-01, Zeile 4"
        f._ueberspringen()
        assert f.titel.get() == "Keine weiteren gelben Belege – 1 übersprungen, noch offen."
        assert [p.zeile for p in pa.gelbe_zeilen(ziel)] == [4]
    finally:
        root.destroy()


def test_pruef_fenster_zurueck(tmp_path):
    tk = pytest.importorskip("tkinter")
    belege, ziel = _gelbe_datei(tmp_path)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, ziel, belege)
        root.update()
        assert str(f.zurueck_btn["state"]) == "disabled"
        bild1, marken1 = f.bild, list(f.marken)
        f.felder["endziffer"].set("1800")
        f.felder["km"].set("11900")
        f._speichern()
        assert f.titel.get() == "Beleg 2 von 2 – Reiter 2026-01, Zeile 4" and str(f.zurueck_btn["state"]) == "normal"
        f._ueberspringen()
        assert f.uebersprungen == 1
        f._zurueck()  # zurück zum übersprungenen Beleg
        assert f.titel.get() == "Beleg 2 von 2 – Reiter 2026-01, Zeile 4 (übersprungen)" and f.bild is not None
        f._zurueck()  # zweiter Schritt: der gespeicherte Beleg mit den gespeicherten Werten
        assert f.titel.get() == "Beleg 1 von 2 – Reiter 2026-01, Zeile 3 (gespeichert)"
        assert str(f.zurueck_btn["state"]) == "disabled"
        assert (f.felder["endziffer"].get(), f.felder["km"].get()) == ("1800", "11900")
        assert f.bild is bild1 and f.marken == marken1
        f.felder["preis"].set("72,96")
        f._speichern()  # erneut speichern: dieselbe Zeile
        assert f.titel.get() == "Beleg 2 von 2 – Reiter 2026-01, Zeile 4 (übersprungen)"
        zeilen = _eintragungen(ziel)
        assert len(zeilen) == 2 and (zeilen[0][0], zeilen[0][5], zeilen[0][6]) == (1800, 72.96, 11900)
        assert [p.zeile for p in pa.gelbe_zeilen(ziel)] == [4]
        f._speichern()
        assert f.titel.get() == "Keine gelben Belege mehr – alles geprüft."
    finally:
        root.destroy()
    # der erneute Import desselben Scans trägt den korrigierten Beleg nicht noch einmal ein
    assert verarbeiten(VORLAGE, belege, ziel).zeilen == [] and len(_eintragungen(ziel)) == 2


def test_km_zuordnung_ruecklaeufig_zwischen_neuen_belegen():
    import verarbeitung as v
    excel = ExcelVorlage(VORLAGE)
    fz = excel.endziffer_bekannt(1800)
    basis = bc.BelegDaten(fahrzeug=fz, datum=date(2026, 1, 1), kilometerstand=10000)
    a = bc.BelegDaten(datum=date(2026, 1, 3), kilometerstand=11200)
    b = bc.BelegDaten(datum=date(2026, 1, 5), kilometerstand=10900)
    assert v._km_zuordnung(excel, [basis, b, a]) == {id(a)}
    assert b.fahrzeug is None


def test_kombibelege_mit_gleicher_waesche_bleiben_getrennt(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", "Tankstelle Musterstadt\nDiesel 40,00 l 71,96\nGlanzwäsche 11,49\nSumme 83,45\n20.01.2026\n")
    _pdf(belege, "b.pdf", "Tankstelle Musterstadt\nDiesel 30,00 l 53,97\nGlanzwäsche 11,49\nSumme 65,46\n20.01.2026\n"
                          "Kennzeichen GE EL 1800\nKilometerstand 5000")
    erg = verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx")
    assert sorted((str(z.endziffer), str(z.liter)) for _, z in erg.zeilen) == \
        [("1800", "30.0"), ("1800", "Wäsche"), ("None", "40.0"), ("None", "Wäsche")]
    assert sorted(z.preis for _, z in erg.zeilen) == [11.49, 11.49, 53.97, 71.96]


def test_kombibeleg_doppelt_gescannt_wird_zusammengefuehrt(tmp_path):
    belege = tmp_path / "B"
    text = "Tankstelle Musterstadt\nDiesel 40,00 l 71,96\nGlanzwäsche 11,49\nSumme 83,45\n20.01.2026\n"
    _pdf(belege, "a.pdf", text)
    _pdf(belege, "b.pdf", text + "Kennzeichen GE EL 1800\nKilometerstand 5000")
    erg = verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx")
    assert sorted((str(z.endziffer), str(z.liter)) for _, z in erg.zeilen) == [("1800", "40.0"), ("1800", "Wäsche")]


def test_neues_fahrzeug_ersetzt_zeile_ohne_endziffer(tmp_path):
    belege = tmp_path / "B"
    _pdf(belege, "a.pdf", OHNE_KZ)
    _pdf(belege, "b.pdf", OHNE_KZ + "Kennzeichen GE EL 4711\nKilometerstand 5000")
    ziel = tmp_path / "z.xlsx"
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert [str(z.endziffer) for _, z in erg.zeilen] == ["4711"]
    assert [f.endziffer for f in erg.neue_fahrzeuge] == [4711]
    assert ExcelVorlage(ziel).endziffer_bekannt(4711) is not None


def test_ergaenzen_mit_abweichendem_km_bleibt_gelb(tmp_path):
    belege = tmp_path / "B"
    ziel = tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", OHNE_KZ + "Kilometerstand 4000")
    verarbeiten(VORLAGE, belege, ziel)
    _pdf(tmp_path / "B2", "b.pdf", MIT_KZ)
    erg = verarbeiten(VORLAGE, tmp_path / "B2", ziel)
    assert [n for n, _ in erg.ergaenzt] == [("2026-01", 3)]
    (zeile,) = _eintragungen(ziel)
    assert zeile[0] == 1800 and zeile[6] == 4000
    assert "Kilometerstand abweichend (Excel 4000, Beleg 5000)" in pa._hinweis_aus_zelle(zeile[7])[0]


@pytest.mark.parametrize("link", ["\\\\server\\share\\x.png", "//server/share/x.png", "C:/x.png",
                                  "Belege_Vorschau/../x.png", "../Belege_Vorschau/x.png"])
def test_vorschau_link_nur_im_vorschau_ordner(tmp_path, link):
    assert pa._vorschau_pfad(tmp_path / "z.xlsx", link) is None
    p = pa.PruefZeile(3, None, None, None, None, None, "* x (\\\\server\\a.pdf, Seite 1)", link)
    assert pa.bild_laden(p, tmp_path / "z.xlsx", tmp_path) is None


def test_vorschau_link_gueltig(tmp_path):
    assert pa._vorschau_pfad(tmp_path / "z.xlsx", "Belege_Vorschau/a_S1.png") == tmp_path / "Belege_Vorschau" / "a_S1.png"


def test_vorschau_namen_eindeutig():
    namen = {pa.vorschau_name(Path(n), 1) for n in ["Scan 01.pdf", "Scan_01.pdf", "Scan_01.jpg", "Scan_01.png"]}
    assert len(namen) == 4 and "Scan_01_S1.png" in namen
    assert pa.vorschau_name(Path("2026-03_12-38.pdf"), 14) == "2026-03_12-38_S14.png"


def test_pruef_assistent_zeile_verschoben(tmp_path):
    _, ziel = _gelbe_datei(tmp_path)
    erste, zweite = pa.gelbe_zeilen(ziel)
    vorher = ziel.read_bytes()
    with pytest.raises(VorlagenFehler, match="nicht mehr der geprüfte Beleg"):
        pa.zeile_speichern(ziel, 3, pa.werte_lesen("1800", "21.01.2026", "30", "52,50", ""), erwartet=zweite)
    assert ziel.read_bytes() == vorher
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40", "71,96", ""), erwartet=erste)
    assert [p.zeile for p in pa.gelbe_zeilen(ziel)] == [4]


def test_pruef_assistent_liest_erst_unter_der_sperre(tmp_path, monkeypatch):
    belege, ziel = _gelbe_datei(tmp_path)
    import verarbeitung as v
    echte_sperre = v._ziel_sperre

    @contextlib.contextmanager
    def sperre_mit_import(z, log):
        monkeypatch.setattr(v, "_ziel_sperre", echte_sperre)
        _pdf(tmp_path / "B3", "c.pdf", "Diesel 20,00 l 35,98\nSumme 35,98\n22.01.2026\nKennzeichen GE EL 545E\n"
                                       "Kilometerstand 12000\nTankstelle")
        verarbeiten(VORLAGE, tmp_path / "B3", ziel)  # Import endet kurz bevor der Assistent die Sperre bekommt
        with echte_sperre(z, log):
            yield
    monkeypatch.setattr(v, "_ziel_sperre", sperre_mit_import)
    erste = pa.gelbe_zeilen(ziel)[0]
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40", "71,96", ""), erwartet=erste)
    assert len(_eintragungen(ziel)) == 3


def test_korrigierter_beleg_wird_nicht_erneut_gebucht(tmp_path):
    belege, ziel = _gelbe_datei(tmp_path)
    erste, zweite = pa.gelbe_zeilen(ziel)
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40", "72,96", "11900"), erwartet=erste)
    pa.zeile_speichern(ziel, 4, pa.werte_lesen("1800", "21.01.2026", "30", "52,50", "6000"), erwartet=zweite)
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert erg.zeilen == [] and erg.ergaenzt == []
    assert len(_eintragungen(ziel)) == 2


def test_gepruefter_kombibeleg_wird_nicht_erneut_gebucht(tmp_path):
    text = "Tankstelle Musterstadt\nDiesel 40,00 l 71,96\nGlanzwäsche 11,49\nSumme 83,45\n20.01.2026\n"
    ziel = tmp_path / "z.xlsx"
    _pdf(tmp_path / "B", "a.pdf", text)
    verarbeiten(VORLAGE, tmp_path / "B", ziel)
    gelb, waesche = pa.gelbe_zeilen(ziel)  # Endziffer fehlt: auch die Wäschezeile ist gelb
    assert [(g.liter, g.preis) for g in (gelb, waesche)] == [(40.0, 71.96), ("Wäsche", 11.49)]
    pa.zeile_speichern(ziel, gelb.zeile, pa.werte_lesen("1800", "20.01.2026", "40", "71,96", "5000"), erwartet=gelb,
                       blatt=gelb.blatt)
    pa.zeile_speichern(ziel, waesche.zeile, pa.werte_lesen("1800", "20.01.2026", "Wäsche", "11,49", "5000"),
                       erwartet=waesche, blatt=waesche.blatt)
    _pdf(tmp_path / "B2", "b.pdf", text + "Kennzeichen GE EL 1800\nKilometerstand 5000")
    erg = verarbeiten(VORLAGE, tmp_path / "B2", ziel)
    assert erg.zeilen == []
    assert [(r[0], r[4], r[5]) for r in _eintragungen(ziel)] == [(1800, 40, 71.96), (1800, "Wäsche", 11.49)]


@pytest.mark.parametrize("text", [
    "Super E10 30,00 l 52,50\n1,750 €/l\nErdgas H 10,00 kg 14,90\nSumme 67,40",
    "Erdgas H\n10,00 kg 14,90\nSuper E10 30,00 l 52,50\n1,750 €/l\nSumme 67,40",
    "CNG 10,00 kg 1,490 €/kg 14,90\nDiesel 30,00 l 52,50\nSumme 67,40",
])
def test_erdgas_und_sprit_nur_sprit_menge(fz, text):
    d = parse(text, fz)
    assert (d.menge, d.einheit) == (30.0, "l")
    assert liter(d) == [(30.0, 52.5), (10.0, 14.9)] and d.rest() == 0


def test_nur_erdgas_nimmt_erdgas_menge(fz):
    d = parse("Erdgas H\n12,50 kg 1,399 €/kg 17,49\nWäsche 9,99\nSumme 27,48", fz)
    assert (d.menge, d.einheit) == (12.5, "kg") and liter(d) == [(12.5, 17.49), ("Wäsche", 9.99)]


def test_kombibeleg_zusatzzeilen_unter_hauptzeile(tmp_path):
    _pdf(tmp_path / "B", "k.pdf", "Super 56,37 l 101,41\n1,799 €/l\nAdBlue 7,99\nGlanzwäsche 11,49\n"
                                  "Summe 120,89" + FUSS)
    ziel = tmp_path / "t.xlsx"
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [(z.liter, z.preis, z.pruefhinweis or None) for _, z in erg.zeilen] == \
        [(56.37, 101.41, None), ("Wäsche", 11.49, None), ("Wäsche", 7.99, None)]
    assert [(r[0], r[3].date(), r[4], r[5], r[6]) for r in _eintragungen(ziel)] == \
        [("545E", date(2026, 1, 20), 56.37, 101.41, 11836), ("545E", date(2026, 1, 20), "Wäsche", 11.49, 11836),
         ("545E", date(2026, 1, 20), "Wäsche", 7.99, 11836)]
    assert verarbeiten(VORLAGE, tmp_path / "B", ziel).zeilen == []


def test_km_vermutete_zuordnung_erweitert_korridor_nicht():
    import verarbeitung as v
    excel = ExcelVorlage(VORLAGE)
    fz = excel.endziffer_bekannt(1800)
    basis = bc.BelegDaten(fahrzeug=fz, datum=date(2026, 1, 1), kilometerstand=10000)
    a = bc.BelegDaten(datum=date(2026, 1, 3), kilometerstand=11400)
    b = bc.BelegDaten(datum=date(2026, 1, 5), kilometerstand=12800)
    b.fahrzeug = bc.Fahrzeug("4711", "GE EL 4711", "Neu", neu=True)
    assert v._km_zuordnung(excel, [basis, a, b]) == {id(a)}
    assert b.fahrzeug.endziffer == "4711"


def test_zuschneiden_ignoriert_kleinen_fleck_am_rand():
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (1400, 1800), "white")
    d = ImageDraw.Draw(im)
    for y in range(100, 1700, 40):
        d.rectangle((100, y, 480, y + 15), fill="black")
    d.rectangle((1380, 740, 1386, 748), fill="black")
    aus = pa.zuschneiden(im)
    assert aus.width < 450 and aus.height > 1500


def test_zuschneiden_behaelt_abgesetzte_notiz():
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (1400, 2400), "white")
    d = ImageDraw.Draw(im)
    for y in range(100, 1500, 40):
        d.rectangle((100, y, 480, y + 15), fill="black")
    d.rectangle((150, 1800, 260, 1830), fill="black")  # handschriftlicher km-Stand mit Abstand darunter
    assert pa.zuschneiden(im).height > 1700


def test_korrektur_ohne_endziffer_unterdrueckt_andere_fahrzeuge_nicht(tmp_path):
    import verarbeitung as v
    alt = Zeile(None, date(2026, 1, 20), "Wäsche", 11.49).key()
    assert v._korrigiert(alt, [alt])
    assert not v._korrigiert(Zeile("545E", date(2026, 1, 20), "Wäsche", 11.49).key(), [alt])


def test_neue_ziel_datei_verwirft_alten_korrekturverlauf(tmp_path):
    belege, ziel = _gelbe_datei(tmp_path)
    erste, _ = pa.gelbe_zeilen(ziel)
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40", "72,96", "11900"), erwartet=erste)
    assert pa.korrekturen_laden(ziel)
    ziel.rename(tmp_path / "archiv.xlsx")
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert len(erg.zeilen) == 2 and not pa.korrekturen_laden(ziel)


def test_korrektur_mit_ergaenzter_endziffer_wird_auch_nach_km_zuordnung_erkannt(tmp_path):
    ohne = "Diesel 40,00 l 71,96\nSumme 71,96\n20.01.2026\nKilometerstand 5400"
    mit = "Diesel 30,00 l 53,97\nSumme 53,97\n10.01.2026\nKennzeichen GE EL 1800\nKilometerstand 5000"
    ziel = tmp_path / "z.xlsx"
    _pdf(tmp_path / "B1", "b.pdf", ohne)
    verarbeiten(VORLAGE, tmp_path / "B1", ziel)
    (p,) = pa.gelbe_zeilen(ziel)
    assert p.endziffer in (None, "")
    pa.zeile_speichern(ziel, p.zeile, pa.werte_lesen("1800", "20.01.2026", "40", "72,96", "5400"), erwartet=p)
    _pdf(tmp_path / "B2", "a.pdf", mit)
    _pdf(tmp_path / "B2", "b.pdf", ohne)
    erg = verarbeiten(VORLAGE, tmp_path / "B2", ziel)
    assert [str(z.liter) for _, z in erg.zeilen] == ["30.0"]
    assert len(_eintragungen(ziel)) == 2


def test_bedarf_aus_pruefhinweis():
    h = "* Bitte prüfen/vervollständigen: Datum fehlt, Liter unsicher, Preis unsicher, Handschrift/km unsicher (a.pdf, Seite 2)"
    assert pa.bedarf("545E", None, 56.37, 101.41, 11836, h) == [
        ("liter", "Liter?", "56.37"), ("preis", "Preis?", "101.41"), ("km", "km?", "11836")]
    assert pa.fehlende_felder(h) == {"datum"}


def test_markierungen_aus_textschicht_und_beschriftung(tmp_path):
    _pdf(tmp_path, "a.pdf", "Diesel 40,00 l 71,96\nSumme 71,96\n20.01.2026\nKilometerstand")
    ziel = tmp_path / "z.xlsx"
    link = pa.vorschau_speichern(ziel, tmp_path / "a.pdf", 1, [("preis", "Preis?", "71.96"), ("datum", "Datum?", "2026-01-20"),
                                                               ("km", "km?", None)])
    marken = json.loads((tmp_path / link).with_suffix(".json").read_text("utf-8"))
    assert [m["feld"] for m in marken] == ["preis", "preis", "datum", "km"]
    preis, summe, datum, km = (m["box"] for m in marken)
    assert preis[1] < summe[1] < datum[1] < km[1] and preis[0] > 0.3  # „71,96“ steht rechts in der Zeile
    assert km[2] == 1.0  # ohne Wert: Zeile der Beschriftung bis zum rechten Rand


def test_ocr_lesefehler_und_ki_positionen():
    woerter = [("20/01/2020", (10, 10, 60, 20)), ("5456", (10, 30, 40, 40)), ("56,370", (10, 50, 40, 60))]
    marken = pa.markierungen_finden(woerter, [("datum", "Datum?", "2026-01-20"), ("endziffer", "Endziffer?", "545E"),
                                              ("liter", "Liter?", "56.37"), ("km", "km?", "11836")], (100, 100),
                                    [("km", 11836, (0.5, 0.8, 0.9, 0.85))])
    assert [m["feld"] for m in marken] == ["datum", "endziffer", "liter", "km"]
    assert marken[3]["box"] == [0.45, 0.75, 0.95, 0.9]
    assert pa.markierungen_finden([("1,799", (0, 0, 9, 9)), ("17,99", (0, 50, 9, 59))], [("preis", "Preis?", "17.99")],
                                  (100, 100))[0]["box"][1] == 0.45
    assert [m["box"][1] for m in pa.markierungen_finden([("71,86", (0, 0, 9, 9)), ("71,96", (0, 50, 9, 59))],
                                                          [("preis", "Preis?", "71.96")], (100, 100))] == [0.45]
    d = bc._from_llm({"kennzeichen": "GE EL 1800", "kilometerstand": 5000, "datum": "20.01.2026",
                      "positionen": {"kilometerstand": [100, 800, 400, 850], "datum": [0.5, 0.2, 0.1, 0.3],
                                     "summe": [0, 0, 1, 1]}}, bc.FahrzeugListe(ExcelVorlage(VORLAGE).fahrzeuge.fahrzeuge))
    assert d.positionen == (("km", 5000, (0.1, 0.8, 0.4, 0.85)),)
    assert "positionen" in bc.ki_prompt(None, bc.FahrzeugListe([]), True)
    assert "positionen" not in bc.ki_prompt("x", bc.FahrzeugListe([]), False)


def test_box_drehen():
    box = (0.1, 0.2, 0.3, 0.5)
    assert pa.box_drehen(box, 90) == (0.5, 0.1, 0.8, 0.3)
    assert pa.box_drehen(box, 360) == box


def test_pruef_fenster_zeigt_und_zoomt_markierung(tmp_path):
    tk = pytest.importorskip("tkinter")
    belege, ziel = _gelbe_datei(tmp_path)
    p = pa.gelbe_zeilen(ziel)[0]
    (feld, label, wert), *_ = pa.bedarf(p.endziffer, p.datum, p.liter, p.preis, p.kilometerstand, p.hinweis) or [
        (None, None, None)]
    assert feld == "km"
    pfad = pa._vorschau_pfad(ziel, p.vorschau).with_suffix(".json")
    pfad.write_text(json.dumps([{"feld": "km", "label": "km?", "wert": wert, "box": [0.6, 0.7, 0.9, 0.75]}]), "utf-8")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("kein Display")
    root.withdraw()
    try:
        f = pa.PruefFenster(root, ziel, belege)
        root.update()
        assert len(f.marken) == 1 and f.canvas.find_withtag("markierung")
        assert "Im Bild markiert: km?" in f.marken_info.cget("text")
        assert f.beschriftungen["km"].cget("text") == "Kilometerstand ?"
        assert f.aktiv == 0 and f.auto_marke and not f.auto_einpassen  # beim Öffnen auf die Stelle gezoomt
        gezoomt = f.zoom
        f._einpassen()
        assert f.zoom < gezoomt and not f.auto_marke
        f._zu_markierung("km", nur_feld=True)
        assert f.aktiv == 0 and f.zoom == gezoomt
        f._zoomen(1.15)
        assert not f.auto_marke
        f._drehen()
        assert f.drehung == 90 and f.auto_einpassen
    finally:
        root.destroy()


def test_zurueck_speichern_nach_sortieren_wird_abgewiesen(tmp_path):
    from dataclasses import replace
    _, ziel = _gelbe_datei(tmp_path)
    erste, zweite = pa.gelbe_zeilen(ziel)
    z1 = pa.werte_lesen("545E", "20.01.2026", "40", "71,96", "11900")
    pa.zeile_speichern(ziel, 3, z1, erwartet=erste)
    pa.zeile_speichern(ziel, 4, pa.werte_lesen("1800", "21.01.2026", "30", "52,50", "6000"), erwartet=zweite)
    gespeichert = replace(erste, endziffer=z1.endziffer, datum=z1.datum, liter=z1.liter, preis=z1.preis,
                          kilometerstand=z1.kilometerstand, hinweis="")
    vorher = ziel.read_bytes()
    with pytest.raises(VorlagenFehler, match="nicht mehr der geprüfte Beleg"):  # z. B. Zeile 4 nach Sortieren
        pa.zeile_speichern(ziel, 4, pa.werte_lesen("545E", "20.01.2026", "40", "72,96", "11900"), erwartet=gespeichert)
    assert ziel.read_bytes() == vorher
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40", "72,96", "11900"),
                       erwartet=gespeichert, original=erste)
    assert _eintragungen(ziel)[0][5] == 72.96


def test_alter_import_mit_einzelpositionen_wird_nicht_doppelt_gebucht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    excel = ExcelVorlage(VORLAGE)
    excel.speichern(ziel, [Zeile("545E", date(2026, 1, 20), 56.37, 101.41, 11836),
                           Zeile("545E", date(2026, 1, 20), "Wäsche", 11.49)])
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and erg.duplikate == 2 and len(_eintragungen(ziel)) == 2


def test_netto_summe_ist_keine_endsumme(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nWäsche 11,49\nGesamt netto 68,49\nMwSt 19% 13,00\n"
              "Gesamtbetrag 81,49", fz)
    assert d.summe == 81.49 and liter(d) == [(40.0, 70.0), ("Wäsche", 11.49)]


def test_erdgas_betrag_in_eigener_zeile(fz):
    d = parse("Super E10 30,00 l 52,50\n1,750 €/l\nErdgas H\n10,00 kg\n14,90 EUR", fz)
    assert d.menge == 30.0 and ("Erdgas", 14.9) in d.posten and liter(d) == [(30.0, 52.5), (10.0, 14.9)]


def test_bruttosumme_inkl_mwst_ist_endsumme(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nKaffee 3,20\nGesamt inkl. MwSt. 73,20", fz)
    assert d.summe == 73.2 and liter(d) == [(40.0, 70.0), ("Wäsche", 3.2)]


def test_zahlbetrag_unter_erdgas_ist_kein_erdgaspreis(fz):
    d = parse("Super E10 30,00 l 52,50\n1,750 €/l\nErdgas H\n10,00 kg\n67,40\nSumme 67,40", fz)
    assert ("Erdgas", 67.4) not in d.posten and liter(d) == [(30.0, 52.5), (10.0, 14.9)]


def test_zurueck_speichern_nach_normalisierter_endziffer(tmp_path):
    from dataclasses import replace
    _, ziel = _gelbe_datei(tmp_path)
    erste = pa.gelbe_zeilen(ziel)[0]
    z = pa.werte_lesen("545 e", "20.01.2026", "40", "71,96", "11900")
    pa.zeile_speichern(ziel, 3, z, erwartet=erste)
    fz = ExcelVorlage(ziel).endziffer_bekannt(z.endziffer)
    gespeichert = replace(erste, endziffer=fz.endziffer, datum=z.datum, liter=z.liter, preis=z.preis,
                          kilometerstand=z.kilometerstand, hinweis="")
    pa.zeile_speichern(ziel, 3, pa.werte_lesen("545E", "20.01.2026", "40", "72,96", "11900"), erwartet=gespeichert)
    assert _eintragungen(ziel)[0][5] == 72.96


def test_sicherung_vor_jedem_schreiben_letzte_zehn(tmp_path):
    from excel_vorlage import BACKUP_ORDNER, sicherung_anlegen
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", date(2026, 1, 20), 40.0, 70.0, 11836)])
    assert not (tmp_path / BACKUP_ORDNER).exists()  # neue Datei: nichts zu sichern
    ExcelVorlage(ziel).speichern(ziel, [Zeile("545E", date(2026, 1, 21), 30.0, 52.5)], anhaengen=True)
    kopien = list((tmp_path / BACKUP_ORDNER).glob("z_*.xlsx"))
    assert len(kopien) == 1 and len(_eintragungen(kopien[0])) == 1
    for _ in range(12):
        sicherung_anlegen(ziel)
    assert len(list((tmp_path / BACKUP_ORDNER).glob("z_*.xlsx"))) == 10


def test_pruef_fenster_tastatur_kuerzel(tmp_path):
    from types import SimpleNamespace
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("keine Anzeige")
    try:
        belege, ziel = _gelbe_datei(tmp_path)
        f = pa.PruefFenster(root, ziel, belege)
        root.update()
        assert all(f.win.bind(k) for k in ("<Return>", "<KP_Enter>", "<Escape>", "<Left>", "<Alt-Left>"))
        assert not any(e.bind("<Return>") for e in f.win.winfo_children() if isinstance(e, tk.ttk.Entry))
        f._ueberspringen()
        assert f.pos == 1
        eingabe = next(w for w in _alle_widgets(f.win) if isinstance(w, tk.ttk.Entry))
        f._links(SimpleNamespace(widget=eingabe))
        assert f.pos == 1  # im Eingabefeld bewegt Pfeil links nur den Cursor
        f._links(SimpleNamespace(widget=f.canvas))
        assert f.pos == 0
    finally:
        root.destroy()


def _alle_widgets(w):
    for c in w.winfo_children():
        yield c
        yield from _alle_widgets(c)


def test_mwst_betrag_im_bruttobetrag_ist_keine_endsumme(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nMwSt.-Betrag (im Bruttobetrag enthalten) 11,18\nZu zahlen 70,00", fz)
    assert d.summe == 70.0


def test_erdgas_betrag_gleich_teilsumme_wird_gezaehlt(fz):
    d = parse("Super E10 30,00 l 52,50\n1,750 €/l\nErdgas H\n10,00 kg\n52,50\nGesamtbetrag 105,00\n"
              "Betrag Super E10 52,50", fz)
    assert ("Erdgas", 52.5) in d.posten and d.summe == 105.0


def test_frueher_nur_kraftstoffbetrag_wird_nicht_doppelt_gebucht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", date(2026, 1, 20), 56.37, 101.41, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and erg.duplikate == 2 and len(_eintragungen(ziel)) == 1


def test_gesamt_inklusive_mwst_ist_endsumme(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nKaffee 3,20\nGesamt inklusive MwSt. 73,20", fz)
    assert d.summe == 73.2


def test_gleiche_waesche_unterdrueckt_tankbeleg_ohne_kraftstoffpreis_nicht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", date(2026, 1, 20), "Wäsche", 11.49)])
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [z.liter for _, z in erg.zeilen] == [56.37, "Wäsche"] and len(_eintragungen(ziel)) == 3


def test_mwst_betrag_inkludiert_ist_keine_endsumme(fz):
    d = parse("Diesel 40,00 l 70,00\n1,750 €/l\nMwSt.-Betrag (inkludiert) 11,18\nZu zahlen 70,00", fz)
    assert d.summe == 70.0


def test_gleiche_waesche_zweier_belege_ist_kein_duplikat(tmp_path):
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    _pdf(tmp_path / "B", "b.pdf", "Super 20,00 l 35,98\n1,799 €/l\nGlanzwäsche 11,49\nSumme 47,47" + FUSS)
    ziel = tmp_path / "z.xlsx"
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [(z.liter, z.preis) for _, z in erg.zeilen] == \
        [(56.37, 101.41), ("Wäsche", 11.49), (20.0, 35.98), ("Wäsche", 11.49)]
    assert [n for n, _ in erg.zeilen] == [("2026-01", r) for r in range(3, 7)]
    assert verarbeiten(VORLAGE, tmp_path / "B", ziel).zeilen == [] and len(_eintragungen(ziel)) == 4


def test_zusatzzeile_nur_mit_hinweisen_zum_ganzen_beleg(fz):
    import verarbeitung as v
    d = bc.BelegDaten(fahrzeug=fz.keys["545E"], datum=date(2026, 1, 20), menge=56.37, einheit="l",
                      kraftstoff_preis=101.41, waesche_preis=11.49, summe=112.90)
    haupt, waesche = v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1"))
    assert "km" in haupt.pruefhinweis and not waesche.pruefhinweis
    assert (waesche.endziffer, waesche.datum, waesche.zusatz) == (haupt.endziffer, haupt.datum, True)
    d = replace(d, fahrzeug=None, kilometerstand=11836)
    haupt, waesche = v._mit_pruefhinweis(d, v.zeilen_aus_beleg(d, "a.pdf | Seite 1"))
    assert all("Endziffer/Kennzeichen fehlt" in z.pruefhinweis for z in (haupt, waesche))


def test_frueherer_import_mit_gesamtsumme_wird_nicht_doppelt_gebucht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", date(2026, 1, 20), 56.37, 112.9, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and erg.duplikate == 1 and len(_eintragungen(ziel)) == 1
    assert any("eine Zeile mit der Gesamtsumme" in h for h in erg.hinweise)


def test_eigener_waschbeleg_neben_kombibeleg_im_stapel(tmp_path):
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    _pdf(tmp_path / "B", "b.pdf", "Glanzwäsche 11,49\nSumme 11,49" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", tmp_path / "z.xlsx")
    assert [(z.liter, z.zusatz) for _, z in erg.zeilen] == [(56.37, False), ("Wäsche", True), ("Wäsche", False)]


def test_frueherer_gesamtsummen_import_ohne_endziffer_wird_nicht_doppelt_gebucht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, date(2026, 1, 20), 56.37, 112.9, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and len(_eintragungen(ziel)) == 1


def test_endziffer_ergaenzt_auch_in_zusatzzeile_ohne_liter(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, 40.0, 70.0, 11836), Zeile(None, d, "Wäsche", 7.99, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nAdBlue 7,99\nSumme 77,99" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [z for _, z in erg.zeilen] == [] and len(erg.ergaenzt) == 2
    assert [(r[0], r[4], r[5]) for r in _eintragungen(ziel)] == [("545E", 40, 70), ("545E", "Wäsche", 7.99)]


def test_zwei_gleich_teure_zusatzposten_bekommen_beide_die_endziffer(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, 40.0, 70.0, 11836), Zeile(None, d, "Wäsche", 5.0, 11836),
                                           Zeile(None, d, "Wäsche", 5.0, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nInnenreinigung 5,00\nWischwasser 5,00\n"
                                  "Summe 80,00" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and len(erg.ergaenzt) == 3
    assert [r[0] for r in _eintragungen(ziel)] == ["545E"] * 3


def test_vollstaendigerer_scan_mit_weiterem_zusatzposten_bucht_kraftstoff_nicht_doppelt(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, 40.0, 70.0, 11836), Zeile(None, d, "Wäsche", 5.0, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nInnenreinigung 5,00\nWischwasser 5,00\n"
                                  "Summe 80,00" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert len(erg.ergaenzt) == 2 and erg.zeilen == []  # zweiter gleicher Posten: wie gleiche Position, kein Neueintrag
    assert [(r[0], r[4], r[5]) for r in _eintragungen(ziel)] == [("545E", 40, 70), ("545E", "Wäsche", 5)]


def test_fertige_belege_mit_pdf_ansicht_monat_und_art(tmp_path):
    tk = pytest.importorskip("tkinter")
    belege, ziel = tmp_path / "B", tmp_path / "z.xlsx"
    _pdf(belege, "a.pdf", "Super 56,37 l 101,41\n1,799 €/l\nGlanzwäsche 11,49\nSumme 112,90" + FUSS)
    _pdf(belege, "b.pdf", "Diesel 30,00 l 53,97\n1,799 €/l\nSumme 53,97\n03.02.2026\nKennzeichen GE EL 545E\n"
                          "Kilometerstand 12500")
    erg = verarbeiten(VORLAGE, belege, ziel)
    assert not any(z.pruefhinweis for _, z in erg.zeilen)
    fertig = pa.gelbe_zeilen(ziel, fertige=True)
    assert [(p.blatt, p.liter) for p in fertig] == [("2026-01", 56.37), ("2026-01", "Wäsche"), ("2026-02", 30.0)]
    assert pa.index_finden(ziel, fertig[1]) == (str(belege / "a.pdf"), 1)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("keine Anzeige")
    try:
        f = pa.PruefFenster(root, ziel, belege)
        assert f.zeilen == [] and f.monat_box.cget("values") == ("Alle",)
        f.fertige.set(True)
        f._filtern()
        assert len(f.zeilen) == 3 and f.bild is not None and "Fertiger Beleg" in f.hinweis.cget("text")
        assert f.monat_box.cget("values") == ("Alle", "2026-01", "2026-02")
        f.monat.set("2026-02")
        f._filtern()
        assert [p.liter for p in f.zeilen] == [30.0] and f.art.get() == "Kraftstoff"
        f.monat.set("2026-01")
        f._filtern()
        f._weiter()
        assert f.art.get() == "Wäsche" and str(f.liter_eingabe.cget("state")) == "disabled"
        f._art_gewaehlt("Gas")
        assert f.felder["liter"].get() == "" and f.beschriftungen["liter"].cget("text").startswith("Gas (kg)")
        f.felder["liter"].set("3")
        f.felder["preis"].set("11,49")
        f._speichern()
        assert [(r[4], r[5]) for r in _eintragungen(ziel)][:2] == [(56.37, 101.41), (3, 11.49)]
        f._zurueck()
        f._art_gewaehlt("Wäsche")
        assert f.felder["liter"].get() == "Wäsche"
    finally:
        root.destroy()


def test_zusatzzeile_mit_leerer_liter_spalte_der_vorversion_wird_ergaenzt(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, 40.0, 70.0, 11836), Zeile(None, d, None, 7.99, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nAdBlue 7,99\nSumme 77,99" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and len(erg.ergaenzt) == 2 and len(_eintragungen(ziel)) == 2


def test_belegverzeichnis_je_ziel_datei(tmp_path):
    z = Zeile("545E", date(2026, 1, 20), "Wäsche", 11.49)
    pa.index_merken(tmp_path / "a.xlsx", [(z, tmp_path / "x.pdf", 1)])
    pa.index_merken(tmp_path / "b.xlsx", [(z, tmp_path / "y.pdf", 2)])
    assert pa.index_finden(tmp_path / "a.xlsx", z) == (str(tmp_path / "x.pdf"), 1)
    assert pa.index_finden(tmp_path / "b.xlsx", z) == (str(tmp_path / "y.pdf"), 2)


def test_zusatzzeile_eines_anderen_belegs_bekommt_keine_endziffer(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, 30.0, 52.5, 9000), Zeile(None, d, "Wäsche", 7.99, 9000),
                                           Zeile(None, d, 40.0, 70.0, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nAdBlue 7,99\nSumme 77,99" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [n[1] for n, _ in erg.ergaenzt] == [5]
    assert [(r[0], r[4]) for r in _eintragungen(ziel)][:3] == [(None, 30), (None, "Wäsche"), ("545E", 40)]


def test_belegverzeichnis_findet_leere_liter_und_alte_schluessel(tmp_path):
    ziel = tmp_path / "a.xlsx"
    pa.index_merken(ziel, [(Zeile("545E", date(2026, 1, 20), "Wäsche", 7.99), tmp_path / "x.pdf", 1)])
    assert pa.index_finden(ziel, Zeile("545E", date(2026, 1, 20), None, 7.99)) == (str(tmp_path / "x.pdf"), 1)
    alt = {pa._index_schluessel("1800", date(2026, 1, 21), 30.0, 52.5): [str(tmp_path / "y.pdf"), 2]}
    (tmp_path / pa.VORSCHAU_ORDNER / pa.INDEX_DATEI).write_text(json.dumps(alt), encoding="utf-8")
    assert pa.index_finden(ziel, Zeile(1800, date(2026, 1, 21), 30.0, 52.5)) == (str(tmp_path / "y.pdf"), 2)


def test_zusatzzeile_nach_sortieren_wird_nicht_doppelt_gebucht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, "Wäsche", 7.99, 11836), Zeile(None, d, 40.0, 70.0, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nAdBlue 7,99\nSumme 77,99" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert erg.zeilen == [] and len(erg.ergaenzt) == 1 and len(_eintragungen(ziel)) == 2
    assert any("nicht direkt unter dem Beleg" in h for h in erg.hinweise)


def test_alter_verzeichniseintrag_nicht_bei_mehreren_arbeitsmappen(tmp_path):
    ziel = tmp_path / "a.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [])
    (tmp_path / pa.VORSCHAU_ORDNER).mkdir()
    z = Zeile(1800, date(2026, 1, 21), 30.0, 52.5)
    alt = {pa._index_schluessel(z.endziffer, z.datum, z.liter, z.preis): [str(tmp_path / "y.pdf"), 2]}
    (tmp_path / pa.VORSCHAU_ORDNER / pa.INDEX_DATEI).write_text(json.dumps(alt), encoding="utf-8")
    assert pa.index_finden(ziel, z) == (str(tmp_path / "y.pdf"), 2)
    ExcelVorlage(VORLAGE).speichern(tmp_path / "b.xlsx", [])
    assert pa.index_finden(ziel, z) == ("", 0)


def test_gleich_teure_zusatzposition_eines_anderen_belegs_bleibt_erhalten(tmp_path):
    ziel = tmp_path / "z.xlsx"
    d = date(2026, 1, 20)
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile(None, d, 30.0, 52.5, 9000), Zeile(None, d, "Wäsche", 7.99, 9000),
                                           Zeile(None, d, 40.0, 70.0, 11836)])
    _pdf(tmp_path / "B", "a.pdf", "Diesel 40,00 l 70,00\n1,750 €/l\nAdBlue 7,99\nSumme 77,99" + FUSS)
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [(z.endziffer, z.liter, z.preis) for _, z in erg.zeilen] == [("545E", "Wäsche", 7.99)]


def test_alte_datei_mit_pruefhinweis_in_h_bekommt_link_spalte(tmp_path):
    import shutil
    ziel = tmp_path / "alt.xlsx"
    shutil.copy(Path(__file__).parent / "daten" / "alte_datei_pruefhinweis_in_h.xlsx", ziel)
    _pdf(tmp_path / "B", "c.pdf", "Diesel 20,00 l 35,98\n1,799 €/l\nSumme 35,98\n22.01.2026\nKennzeichen GE EL 1800\n"
                                  "Kilometerstand 7000")
    erg = verarbeiten(VORLAGE, tmp_path / "B", ziel)
    assert [n for n, _ in erg.zeilen] == [("2026-01", 5)]
    ws = belegblatt(ziel)
    assert [c.value for c in ws[1]][7:9] == ["Beleg (PDF öffnen)", "Prüfhinweis"]
    assert ws.tables["Tankbelege_2026_01"].ref == "A1:I5"
    assert ws["H4"].value is None and ws["I4"].value.startswith("* Bitte prüfen")
    assert ws["H5"].value == '=HYPERLINK("Belege_PDF/c_S01.pdf","01.2026 – Seite 1")' and ws["I5"].value is None
    assert [r.formula for cf in ws.conditional_formatting for r in cf.rules] == [['LEFT($I3,1)="*"']]
    (gelb,) = pa.gelbe_zeilen(ziel)
    assert (gelb.blatt, gelb.zeile, gelb.liter) == ("2026-01", 4, 30.0) and gelb.hinweis.startswith("* Bitte")


def test_notizen_in_h_und_i_unter_der_tabelle_bleiben(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", date(2026, 1, 20), 40.0, 70.0, 11836)])
    wb = openpyxl.load_workbook(ziel)
    wb["2026-01"]["H8"] = "Notiz H"
    wb["2026-01"]["I9"] = "Notiz I"
    wb.save(ziel)
    ExcelVorlage(ziel).speichern(ziel, [Zeile("545E", date(2026, 1, 21), 30.0, 52.5, 11900)], anhaengen=True)
    ws = belegblatt(ziel)
    assert ws["H8"].value == "Notiz H" and ws["I9"].value == "Notiz I" and ws["F4"].value == 52.5


def test_migration_verschiebt_filter_auf_den_pruefhinweis(tmp_path):
    import shutil
    import zipfile
    ziel = tmp_path / "alt.xlsx"
    shutil.copy(Path(__file__).parent / "daten" / "alte_datei_pruefhinweis_in_h.xlsx", ziel)
    ev = ExcelVorlage(ziel)
    teil = ev.blaetter["2026-01"].table_part
    with zipfile.ZipFile(ziel) as a:
        roh = a.read(teil).decode("utf-8")
    assert '<autoFilter ref="A1:H4"/>' in roh
    t = roh.replace('<autoFilter ref="A1:H4"/>', '<autoFilter ref="A1:H4"><filterColumn colId="7"><customFilters>'
                    '<customFilter val="*"/></customFilters></filterColumn></autoFilter>')
    with zipfile.ZipFile(ziel) as a, zipfile.ZipFile(tmp_path / "f.xlsx", "w") as b:
        for i in a.infolist():
            b.writestr(i, t.encode("utf-8") if i.filename == teil else a.read(i.filename))
    neu = ExcelVorlage(tmp_path / "f.xlsx").parts[teil].decode("utf-8")
    assert 'ref="A1:I4"' in neu and 'colId="8"' in neu and 'name="Beleg (PDF öffnen)"' in neu


def test_ki_bild_abgelehnt_fragt_nur_mit_text(monkeypatch):
    import belege_core as bc
    aufrufe = []

    def antwort(ki, prompt, b64, timeout):
        aufrufe.append(b64 is not None)
        if b64:
            raise ValueError("HTTP 400 Bad Request image not supported")
        return '{"kilometerstand": 4321}'
    monkeypatch.setattr(ki_anbieter, "_antwort_text", antwort)
    monkeypatch.setattr(ki_anbieter, "_bild_b64", lambda b: "x")
    d = ki_anbieter.frage_ki(ki_anbieter.KiEinstellung("openrouter", "", "k"), "T", object(), bc.FahrzeugListe([]),
                             pause=0)
    assert aufrufe == [True, False] and d.kilometerstand == 4321


def test_migration_verschiebt_formelbezuege(tmp_path):
    import shutil
    ziel = tmp_path / "alt.xlsx"
    shutil.copy(Path(__file__).parent / "daten" / "alte_datei_pruefhinweis_in_h.xlsx", ziel)
    wb = openpyxl.load_workbook(ziel)
    wb["2026-01"]["K3"] = '=IF(LEFT(H3,1)="*","prüfen","")&COUNTIF(H:H,"H1")'
    wb.save(ziel)
    ExcelVorlage(ziel).speichern(ziel, [Zeile("545E", date(2026, 1, 21), 30.0, 52.5, 11900)], anhaengen=True)
    ws = openpyxl.load_workbook(ziel)["2026-01"]
    assert ws["L3"].value == '=IF(LEFT(I3,1)="*","prüfen","")&COUNTIF(I:I,"H1")'
    assert ws["B3"].value.endswith("'Liste KfZ_Fahrer'!$A$2:$C$997,2,FALSE)")


def test_notiz_in_der_naechsten_zeile_bleibt(tmp_path):
    ziel = tmp_path / "z.xlsx"
    ExcelVorlage(VORLAGE).speichern(ziel, [Zeile("545E", date(2026, 1, 20), 40.0, 70.0, 11836)])
    wb = openpyxl.load_workbook(ziel)
    wb["2026-01"]["J4"] = "Notiz J"
    wb["2026-01"]["I4"] = "Notiz I"
    wb.save(ziel)
    ExcelVorlage(ziel).speichern(ziel, [Zeile("545E", date(2026, 1, 21), 30.0, 52.5, 11900, pdf="Belege_PDF/x.pdf",
                                              pdf_text="x")], anhaengen=True)
    ws = belegblatt(ziel)
    assert ws["F4"].value == 52.5 and ws["J4"].value == "Notiz J" and ws["I4"].value == "Notiz I"
    assert "HYPERLINK" in str(ws["H4"].value)


def test_formelverschiebung_nur_eigenes_blatt_und_nur_formeln():
    from excel_vorlage import _formel_verschieben, _spalten_verschieben
    assert _formel_verschieben("SUM(Tab!A1:H9)+SUM(H3:J9)+Tab!H:H", 8) == "SUM(Tab!A1:H9)+SUM(I3:K9)+Tab!H:H"
    assert _formel_verschieben("COUNTA(INDEX(H:H,3):H5)+SUM(Tab!A:H)", 8) == "COUNTA(INDEX(I:I,3):I5)+SUM(Tab!A:H)"
    xml = _spalten_verschieben('<c r="B3"><f t="shared" si="0"/><v>1</v></c>'
                               '<c r="J3" t="inlineStr"><is><t>H3</t></is></c><c r="K3"><f>H3</f></c>', 8)
    assert "<t>H3</t>" in xml and "<f>I3</f>" in xml


def test_kennzeichen_mit_ocr_rest_und_ohne_null_fahrzeug(fz):
    d = bc.parse_text("KFZ-Kennzeichen\nGE ELO\n1245\n22/05/2026\nSuper 4,06 Liter 1,979 €/Liter 8,03\nSumme 8,03", fz)
    assert d.fahrzeug.endziffer == 1245 and not any(h.startswith("unsichere") for h in d.hinweise)


def test_verlesene_ziffern_mit_literpreis_und_endsumme_korrigiert(fz):
    d = bc.parse_text("Kennzeichen GE EL 654E\n08.05.2026\n*000004 Super FuslSave 35 56,30 EUR # *\n"
              "*/p 05 33,67 | 1,969 EUR/] Rx\n330161 Premium Wäsche 16,96 EUR +\nBetrag = 83,29 EUR\n"
              "Kilometerstand 00006800", fz)
    assert liter(d) == [(33.67, 66.30), ("Wäsche", 16.99)] and d.kilometerstand == 6800 and d.rest() == 0


def test_gasmenge_bleibt_bei_mehreren_ocr_laeufen():
    a, b = bc.BelegDaten(menge=4.06, gas_menge=21.61), bc.BelegDaten(menge=4.06, gas_menge=21.61)
    assert bc.combine([a, b, bc.BelegDaten(menge=4.06, gas_menge=21.01)]).gas_menge == 21.61


def test_seitenbild_ist_hauptinput_der_ki(tmp_path, fz, monkeypatch):
    _pdf(tmp_path, "s.pdf", "Super 4,06 L 6,57\nErdgas 8,03\nKennzeichen GE EL 1245\n22.05.2026\n")
    seite = next(bc.iter_belege(tmp_path))
    monkeypatch.setattr(ki_anbieter, "frage_ki", lambda ki, text, bild, f, **k: bc._from_llm({
        "kennzeichen": "GE EL 1245", "datum": "22.05.2026", "menge": 4.06, "einheit": "l", "kraftstoff_preis": 8.03,
        "posten": [{"art": "Erdgas", "preis": 34.99, "menge": 21.61}], "summe": 43.02, "kilometerstand": 53909}, f)
        if bild is not None else None)
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert liter(d) == [(4.06, 8.03), (21.61, 34.99)] and d.kilometerstand == 53909


def test_literzahl_aus_betrag_und_literpreis_korrigiert(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n51,71 Liter SÄULENNUMMER 4 *\nA 116,57 EUR*\nTOTAL 116,57 EUR", fz)
    assert liter(d) == [(61.71, 116.57)]


def test_kennzeichen_direkt_hinter_dem_wort_und_zapfpunkt_liter(fz):
    d = bc.parse_text("*000003 Diesel\n*Zp 03 75,65 1\nKFZ-KennzeichenGE EL 1031\n29.05.2026", fz)
    assert d.fahrzeug.endziffer == 1031 and d.menge == 75.65


def test_rabattierter_kraftstoffbetrag_passend_zur_endsumme_bleibt(fz):
    d = parse("*SUPER\n1,849 EUR/Liter\n40,00 Liter\nSuper 72,96\nTOTAL 72,96 EUR", fz)
    assert liter(d) == [(40.0, 72.96)]


def test_rabatt_aendert_literzahl_nicht(fz):
    d = parse("*SUPER\n1,800 EUR/Liter\n45,00 Liter\nSuper 72,00\nRabatt 9,00\nTOTAL 72,00 EUR", fz)
    assert d.menge == 45.0 and d.kraftstoff_preis == 72.0


def test_pfand_wird_nicht_dem_waschpreis_zugeschlagen(fz):
    d = parse("*SUPER\n1,800 EUR/Liter\n10,00 Liter\nSuper 18,00\nWäsche 16,90\nPfand 0,08\nTOTAL 34,98 EUR", fz)
    assert d.waesche_preis == 16.90


def test_kennzeichen_mit_tabulator_vor_dem_buchstaben(fz):
    d = bc.parse_text("Kennzeichen\nGE EL 654\tE\n08.05.2026", fz)
    assert str(d.fahrzeug.endziffer) == "654E" and "".join(d.kennzeichen_roh.split()) == "654E"


def _ki_seite(tmp_path, text, antwort, monkeypatch):
    _pdf(tmp_path, "s.pdf", text)
    seite = next(bc.iter_belege(tmp_path))
    monkeypatch.setattr(ki_anbieter, "frage_ki", lambda ki, t, bild, f, **k: bc._from_llm(antwort, f))
    return seite


def test_ki_uebersieht_erdgas_ocr_ergaenzt_position(tmp_path, fz, monkeypatch):
    seite = _ki_seite(tmp_path, "Super 4,06 L 8,03\nErdgas 21,61 kg 34,99\nSumme 43,02\nKennzeichen GE EL 1245\n"
                      "22.05.2026\nKilometerstand 53909", {
                          "kennzeichen": "GE EL 1245", "datum": "22.05.2026", "menge": 4.06, "einheit": "l",
                          "kraftstoff_preis": 8.03, "summe": 43.02, "kilometerstand": 53909}, monkeypatch)
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert liter(d) == [(4.06, 8.03), (21.61, 34.99)]


def test_ocr_menge_ueberschreibt_ki_kraftstoffpreis_nicht(tmp_path, fz, monkeypatch):
    seite = _ki_seite(tmp_path, "Super 4,06 L 43,02\nSumme 43,02\nKennzeichen GE EL 1245\n22.05.2026", {
        "kennzeichen": "GE EL 1245", "datum": "22.05.2026", "kraftstoff_preis": 8.03, "summe": 43.02,
        "posten": [{"art": "Erdgas", "preis": 34.99, "menge": 21.61}], "kilometerstand": 53909}, monkeypatch)
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert d.menge == 4.06 and d.kraftstoff_preis == 8.03


def test_bild_abgelehnt_scan_ohne_textschicht_fragt_ki_mit_ocr_text(fz, monkeypatch):
    from PIL import Image
    seite = bc.BelegSeite(Path("scan.png"), 1, image=Image.new("RGB", (50, 50), "white"))
    gefragt = []

    def frage(ki, text, bild, f, **k):
        gefragt.append((text, bild is not None))
        if bild is not None:
            raise ValueError("HTTP 400: image not supported")
        return bc._from_llm({"kennzeichen": "GE EL 1245", "datum": "22.05.2026", "menge": 4.06, "einheit": "l",
                             "kraftstoff_preis": 8.03, "summe": 8.03, "kilometerstand": 53909}, f)
    monkeypatch.setattr(ki_anbieter, "frage_ki", frage)
    monkeypatch.setattr(bc, "_ocr_auswerten", lambda s, f, l: (bc.BelegDaten(), ["Super 4,06 L 8,03"]))
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert gefragt == [(None, True), ("Super 4,06 L 8,03", False)] and d.kraftstoff_preis == 8.03


def test_pfand_oder_nullbonus_blockiert_literkorrektur_nicht(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n51,71 Liter\nDiesel 116,57 EUR\nBonus 0,00\nPfand 0,25\nTOTAL 116,82 EUR", fz)
    assert d.menge == 61.71


def test_kennzeichen_mit_tabulator_findet_vorlagenfahrzeug(fz):
    fahrzeug, roh, _ = fz.find_in_text("GE EL 654\tE")
    assert str(fahrzeug.endziffer) == "654E" and "\t" not in roh


def test_ocr_position_mit_cent_abweichung_wird_nicht_ergaenzt(tmp_path, fz, monkeypatch):
    seite = _ki_seite(tmp_path, "Super 4,06 L 8,03\nErdgas 21,61 kg 34,98\nSumme 43,02\nKennzeichen GE EL 1245\n"
                      "22.05.2026\nKilometerstand 53909", {
                          "kennzeichen": "GE EL 1245", "datum": "22.05.2026", "menge": 4.06, "einheit": "l",
                          "kraftstoff_preis": 8.03, "summe": 43.02, "kilometerstand": 53909}, monkeypatch)
    d = bc.auswerten(seite, fz, "deu", ki_anbieter.KiEinstellung("openrouter", "", "k"))
    assert (21.61, 34.98) not in liter(d)


def test_pfand_zaehlt_nicht_zum_aus_summe_abgeleiteten_kraftstoffbetrag(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n51,71 Liter\nPfand 0,25\nTOTAL 116,82 EUR", fz)
    assert d.kraftstoff_preis == 116.57 and d.menge == 61.71


def test_pfand_macht_richtigen_kraftstoffbetrag_nicht_widerspruechlich(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n29,52 Liter\nDiesel 65,76 EUR\nPfand 0,25\nTOTAL 66,01 EUR", fz)
    assert d.kraftstoff_preis == 65.76


def test_gesamt_inkl_pfand_ist_kein_pfandbetrag(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n51,71 Liter\nGesamt inkl. Pfand 116,57 EUR", fz)
    assert d.kraftstoff_preis == 116.57


def test_pfandrueckgabe_erhoeht_abgeleiteten_kraftstoffbetrag(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n61,71 Liter\nPfandrückgabe -0,25\nTOTAL 116,32 EUR", fz)
    assert d.kraftstoff_preis == 116.57


def test_bindestrich_im_pfandartikel_ist_keine_rueckgabe(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n51,71 Liter\n1-Weg-Pfand 0,25\nTOTAL 116,82 EUR", fz)
    assert d.kraftstoff_preis == 116.57


def test_pfandrueckgabe_mit_waehrung_direkt_dahinter(fz):
    d = parse("*DIESEL\n1,889 EUR/Liter\n51,71 Liter\nPfand -0,25EUR\nTOTAL 116,32 EUR", fz)
    assert d.kraftstoff_preis == 116.57
