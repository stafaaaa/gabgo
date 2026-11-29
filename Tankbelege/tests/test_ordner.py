import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import offene_liste as ol  # noqa: E402
import pruef_assistent as pa  # noqa: E402
from tankbelege_app import ordner_anlegen  # noqa: E402
from test_erweiterungen import OHNE_KZ, VORLAGE, _pdf  # noqa: E402
from verarbeitung import fertig_pfad, verarbeiten  # noqa: E402


def _offen(tmp_path, name="a.pdf", text=OHNE_KZ):
    offen = tmp_path / "01_Offen_fuer_App"
    _pdf(offen, name, text)
    return offen


def test_verarbeitete_pdf_wandert_nach_durchgelaufen_mit_neuem_pfad_in_liste(tmp_path):
    offen = _offen(tmp_path)
    erg = verarbeiten(VORLAGE, offen, tmp_path / "z.xlsx")
    neu = tmp_path / "02_Durchgelaufen" / "a.pdf"
    assert not (offen / "a.pdf").exists() and neu.is_file()
    assert erg.verschoben == {offen / "a.pdf": neu.resolve()}
    assert any("Nach 02_Durchgelaufen verschoben: 1 Dateien" in z for z in erg.zusammenfassung())
    (e,) = ol.laden()
    assert (e.pdf, e.seite) == (str(neu.resolve()), 1)
    (p,) = pa.gelbe_zeilen(tmp_path / "z.xlsx")
    (tmp_path / "Belege_Vorschau" / p.vorschau.split("/")[-1]).unlink()  # Bild kommt aus der verschobenen PDF
    assert pa.bild_laden(p, tmp_path / "z.xlsx", offen, e.pdf, e.seite) is not None
    assert pa.bild_laden(p, tmp_path / "z.xlsx", offen) is not None  # auch ohne gemerkten Pfad über den Namen


def test_gleicher_name_bekommt_zeitstempel(tmp_path):
    fertig = tmp_path / "02_Durchgelaufen"
    fertig.mkdir()
    (fertig / "a.pdf").write_bytes(b"alt")
    jetzt = datetime(2026, 11, 29, 10, 55)
    assert fertig_pfad(tmp_path / "01_Offen_fuer_App" / "a.pdf", jetzt) == fertig / "a_20261129_1055.pdf"
    (fertig / "a_20261129_1055.pdf").write_bytes(b"alt")
    assert fertig_pfad(tmp_path / "01_Offen_fuer_App" / "a.pdf", jetzt) == fertig / "a_20261129_1055_2.pdf"

    offen = _offen(tmp_path)
    erg = verarbeiten(VORLAGE, offen, tmp_path / "z.xlsx")
    (neu,) = erg.verschoben.values()
    assert neu.name.startswith("a_") and neu.read_bytes()[:4] == b"%PDF"
    assert (fertig / "a.pdf").read_bytes() == b"alt"  # nichts überschrieben
    assert ol.laden()[0].pdf == str(neu)


def test_andere_ordner_und_unlesbare_dateien_bleiben(tmp_path):
    belege = tmp_path / "Belege"
    _pdf(belege, "a.pdf", OHNE_KZ)
    assert verarbeiten(VORLAGE, belege, tmp_path / "z.xlsx").verschoben == {}
    assert (belege / "a.pdf").is_file() and not (tmp_path / "02_Durchgelaufen").exists()

    (tmp_path / "x").mkdir()
    offen = _offen(tmp_path / "x")
    (offen / "kaputt.pdf").write_bytes(b"kein pdf")
    erg = verarbeiten(VORLAGE, offen, tmp_path / "x" / "z.xlsx")
    assert (offen / "kaputt.pdf").is_file() and list(erg.verschoben) == [offen / "a.pdf"]
    assert any("kaputt.pdf: bleibt in 01_Offen_fuer_App" in h for h in erg.hinweise)

    _pdf(offen, "leer.pdf", "Quittung ohne Tankdaten")  # Seite nicht übernommen: bleibt zum Nachtragen liegen
    erg = verarbeiten(VORLAGE, offen, tmp_path / "x" / "z.xlsx")
    assert (offen / "leer.pdf").is_file() and erg.verschoben == {}


def test_gleichnamiger_scan_ueberschreibt_vorschau_nicht(tmp_path):
    ziel = tmp_path / "z.xlsx"
    verarbeiten(VORLAGE, _offen(tmp_path), ziel)
    verarbeiten(VORLAGE, _offen(tmp_path, text=OHNE_KZ.replace("20.01", "23.01")), ziel)
    vorschau = [p.vorschau for p in pa.gelbe_zeilen(ziel)]
    assert len(vorschau) == 2 and len(set(vorschau)) == 2
    assert all((tmp_path / v).is_file() for v in vorschau)


def test_alte_eintraege_bekommen_den_neuen_pfad(tmp_path):
    belege = tmp_path / "Belege"
    _pdf(belege, "a.pdf", OHNE_KZ)
    verarbeiten(VORLAGE, belege, tmp_path / "alt.xlsx")  # Eintrag zeigt noch auf den alten Ort
    offen = tmp_path / "01_Offen_fuer_App"
    offen.mkdir()
    (belege / "a.pdf").rename(offen / "a.pdf")
    roh = json.loads(ol.pfad().read_text("utf-8"))
    roh["offen"][0]["pdf"] = str((offen / "a.pdf").resolve())
    ol.pfad().write_text(json.dumps(roh), "utf-8")
    verarbeiten(VORLAGE, offen, tmp_path / "neu.xlsx")
    assert {x.pdf for x in ol.laden()} == {str((tmp_path / "02_Durchgelaufen" / "a.pdf").resolve())}


def test_ordner_neben_ziel_datei_anlegen(tmp_path):
    assert ordner_anlegen(tmp_path / "z.xlsx") == tmp_path / "01_Offen_fuer_App"
    assert (tmp_path / "01_Offen_fuer_App").is_dir() and (tmp_path / "02_Durchgelaufen").is_dir()
    assert ordner_anlegen(tmp_path / "z.xlsx") == tmp_path / "01_Offen_fuer_App"  # schon vorhanden: kein Fehler
    assert ordner_anlegen(tmp_path / "fehlt" / "z.xlsx") is None and not (tmp_path / "fehlt").exists()
