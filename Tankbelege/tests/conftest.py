import pytest


@pytest.fixture(autouse=True)
def _eigene_einstellungen(tmp_path, monkeypatch):
    """Einstellungen und offene_pruefungen.json je Test im tmp-Ordner, nie im Benutzerprofil."""
    monkeypatch.setenv("TANKBELEGE_EINSTELLUNGEN", str(tmp_path / "einstellungen" / "einstellungen.json"))


def belegzeilen(ziel):
    """Zeilen ab Zeile 3 aller Belegblätter ("Eintragungen", dann die Monats-Reiter): A–G, Prüfhinweis (Index 7)
    und Beleg-Link aus H (Index 8)."""
    import re

    import openpyxl
    wb = openpyxl.load_workbook(ziel)
    namen = ["Eintragungen"] + sorted(n for n in wb.sheetnames if re.fullmatch(r"\d{4}-\d{2}", n))
    aus = []
    for n in namen:
        h = wb[n].cell(1, 8).value == "Beleg (PDF öffnen)"
        for r in wb[n].iter_rows(min_row=3, max_col=9, values_only=True):
            r = tuple(r) + (None,) * (9 - len(r))
            aus.append(r[:7] + ((r[8], r[7]) if h else (r[7], None)))
    return aus


def belegblatt(ziel, name="2026-01"):
    import openpyxl
    return openpyxl.load_workbook(ziel)[name]
