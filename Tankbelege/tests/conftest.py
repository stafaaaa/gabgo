import pytest


@pytest.fixture(autouse=True)
def _eigene_einstellungen(tmp_path, monkeypatch):
    """Einstellungen und offene_pruefungen.json je Test im tmp-Ordner, nie im Benutzerprofil."""
    monkeypatch.setenv("TANKBELEGE_EINSTELLUNGEN", str(tmp_path / "einstellungen" / "einstellungen.json"))
