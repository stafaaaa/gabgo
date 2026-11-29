import pytest


@pytest.fixture(autouse=True)
def _eigene_einstellungen(tmp_path, monkeypatch):
    """Einstellungen und offene_pruefungen.json je Test im tmp-Ordner, nie im Benutzerprofil."""
    monkeypatch.setenv("TANKBELEGE_EINSTELLUNGEN", str(tmp_path / "einstellungen" / "einstellungen.json"))


def belegzeilen(ziel):
    """Zeilen A–H ab Zeile 3 aller Belegblätter: "Eintragungen" (ohne Datum), dann die Monats-Reiter."""
    import re

    import openpyxl
    wb = openpyxl.load_workbook(ziel)
    namen = ["Eintragungen"] + sorted(n for n in wb.sheetnames if re.fullmatch(r"\d{4}-\d{2}", n))
    return [r for n in namen for r in wb[n].iter_rows(min_row=3, max_col=8, values_only=True)]


def belegblatt(ziel, name="2026-01"):
    import openpyxl
    return openpyxl.load_workbook(ziel)[name]
