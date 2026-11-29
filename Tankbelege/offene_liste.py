"""Dauerhafte Liste der noch offenen gelben Belege über alle Stapel und Ziel-Dateien hinweg.

Ablage: offene_pruefungen.json neben den Einstellungen (%APPDATA%\\Tankbelege bzw. ~/.config/tankbelege).
Maßgeblich bleibt die Ziel-Datei: Ein Eintrag ist offen, solange dort eine Zeile mit genau diesem Prüfhinweis
und diesen Werten steht. Wurde sie (auch direkt in Excel) korrigiert, fällt der Eintrag beim Abgleich weg.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

import einstellungen
import pruef_assistent as pa

_SPERRE = threading.Lock()


def pfad() -> Path:
    return einstellungen.pfad().parent / "offene_pruefungen.json"


@dataclass
class OffenerBeleg:
    ziel: str
    zeile: int
    hinweis: str
    endziffer: object = None
    datum: str | None = None
    liter: object = None
    preis: float | None = None
    km: int | None = None
    vorschau: str = ""
    pdf: str = ""
    seite: int = 0
    marken: list = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    angelegt: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    blatt: str = pa.SHEET_EINTRAG
    beleg: str = ""  # Link auf das Einzel-PDF (Spalte H)

    @classmethod
    def aus_zeile(cls, ziel: Path, p: pa.PruefZeile, pdf: str = "", seite: int = 0, marken=()) -> "OffenerBeleg":
        return cls(str(Path(ziel).resolve()), p.zeile, p.hinweis, p.endziffer,
                   p.datum.isoformat() if p.datum else None, p.liter, p.preis, p.kilometerstand,
                   p.vorschau, pdf, seite, list(marken), blatt=p.blatt, beleg=p.beleg)

    def pruefzeile(self) -> pa.PruefZeile:
        return pa.PruefZeile(self.zeile, self.endziffer, date.fromisoformat(self.datum) if self.datum else None,
                             self.liter, self.preis, self.km, self.hinweis, self.vorschau, self.blatt, self.beleg)

    def schluessel(self) -> tuple:
        return _schluessel(self.pruefzeile())


def _schluessel(p: pa.PruefZeile) -> tuple:
    def norm(v):  # Excel speichert 40,0 als 40
        return f"{float(v):.3f}" if isinstance(v, (int, float)) and not isinstance(v, bool) else \
            "" if v is None else str(v)
    return (p.hinweis, "" if p.endziffer is None else str(p.endziffer), p.datum.isoformat() if p.datum else "", norm(p.liter), norm(p.preis))


@contextmanager
def _gesperrt(warten: float = 15.0):
    """Liste exklusiv lesen und schreiben – auch gegenüber einer zweiten App-Instanz (Sperrdatei)."""
    with _SPERRE:
        sperre = pfad().with_name(pfad().name + ".lock")
        sperre.parent.mkdir(parents=True, exist_ok=True)
        ende = time.monotonic() + warten
        while True:
            try:
                os.close(os.open(sperre, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
                break
            except FileExistsError:
                try:
                    if time.time() - sperre.stat().st_mtime > 120:  # Rest einer abgestürzten Instanz
                        sperre.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() > ende:
                    raise OSError(f"{pfad().name} ist gerade gesperrt – bitte gleich noch einmal versuchen.")
                time.sleep(0.05)
        try:
            yield
        finally:
            sperre.unlink(missing_ok=True)


def _lesen() -> tuple[list[OffenerBeleg], list[str]]:
    try:
        roh = json.loads(pfad().read_text("utf-8"))
    except (OSError, ValueError):
        return [], []
    if isinstance(roh, list):
        roh = {"offen": roh}
    if not isinstance(roh, dict):
        return [], []
    felder = set(OffenerBeleg.__dataclass_fields__)
    aus = []
    for e in roh.get("offen") or []:
        try:
            aus.append(OffenerBeleg(**{k: v for k, v in e.items() if k in felder}))
        except (TypeError, AttributeError):
            continue
    ziele = [z for z in roh.get("ziele") or [] if isinstance(z, str)]
    return aus, list(dict.fromkeys(ziele + [e.ziel for e in aus]))  # Dateien mit Einträgen gelten als erfasst


def laden() -> list[OffenerBeleg]:
    return _lesen()[0]


def erfasst(ziel: Path) -> bool:
    """Wurden die gelben Zeilen dieser Ziel-Datei schon einmal in die Liste übernommen?"""
    return str(Path(ziel).resolve()) in _lesen()[1]


def _schreiben(liste: list[OffenerBeleg], ziele: list[str]) -> None:
    p = pfad()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"offen": [asdict(e) for e in liste], "ziele": ziele}, ensure_ascii=False, indent=1),
                   "utf-8")
    tmp.replace(p)


def leeren() -> int:
    """Alle Einträge verwerfen (z. B. alte Test-Einträge); die Prüfhinweise in Excel bleiben stehen."""
    with _gesperrt():
        liste, ziele = _lesen()
        _schreiben([], ziele)
        return len(liste)


def entfernen(eintrag_id: str) -> None:
    with _gesperrt():
        liste, ziele = _lesen()
        _schreiben([e for e in liste if e.id != eintrag_id], ziele)


def _zuordnen(eintraege: list[OffenerBeleg], zeilen: list[pa.PruefZeile]) -> dict[str, pa.PruefZeile]:
    """Eintrag -> aktuelle gelbe Zeile mit gleichem Hinweis und gleichen Werten (bevorzugt dieselbe Zeilennummer,
    sonst z. B. nach Sortieren eine andere)."""
    frei = list(zeilen)
    treffer = {}
    for genau in (True, False):
        for e in eintraege:
            if e.id in treffer:
                continue
            k = e.schluessel()
            p = next((p for p in frei if _schluessel(p) == k and (not genau or (p.blatt, p.zeile) == (e.blatt, e.zeile))), None)
            if p is not None:
                treffer[e.id] = p
                frei.remove(p)
    return treffer


def _pdf_suchen(p: pa.PruefZeile, belege_ordner: Path | None, pdfs: dict | None) -> tuple[str, int]:
    name, seite = p.quelle() or ("", 0)
    pdf = (pdfs or {}).get((name, seite))
    if pdf is None:
        pdf = pa.beleg_suchen(belege_ordner, name)
    return (str(Path(pdf).resolve()) if pdf else "", seite)


def aufnehmen(ziel: Path, belege_ordner: Path | None = None, pdfs: dict | None = None, neue: bool = True,
              warten: float = 15.0, verschoben: dict | None = None) -> None:
    """Gelbe Zeilen der Ziel-Datei in die Liste übernehmen und Einträge dieser Datei abgleichen
    (korrigierte fallen weg, verschobene bekommen die neue Zeilennummer). Andere Ziel-Dateien bleiben unberührt.
    pdfs: {(Dateiname, Seite): Pfad} aus dem gerade gelaufenen Import; neue=False: nur abgleichen.
    verschoben: {alter Pfad: neuer Pfad} verschobener Belegdateien – gilt für Einträge aller Ziel-Dateien."""
    ziel = Path(ziel).resolve()
    with _gesperrt(warten):  # Excel erst unter der Sperre lesen, sonst fehlen Zeilen eines gerade fertigen Imports
        zeilen = pa.gelbe_zeilen(ziel)
        liste, ziele = _lesen()
        for e in liste:
            e.pdf = str((verschoben or {}).get(e.pdf, e.pdf))
        eigene = [e for e in liste if Path(e.ziel) == ziel]
        treffer = _zuordnen(eigene, zeilen)
        behalten = []
        for e in liste:
            if Path(e.ziel) != ziel:
                behalten.append(e)
            elif e.id in treffer:
                t = treffer[e.id]  # Werte außerhalb des Abgleichs (km) können in Excel geändert worden sein
                e.blatt, e.zeile, e.km, e.vorschau = t.blatt, t.zeile, t.kilometerstand, t.vorschau or e.vorschau
                e.endziffer, e.liter, e.preis, e.beleg = t.endziffer, t.liter, t.preis, t.beleg or e.beleg
                if not e.pdf:
                    e.pdf, e.seite = _pdf_suchen(treffer[e.id], belege_ordner, pdfs)
                behalten.append(e)
        vergeben = {(p.blatt, p.zeile) for p in treffer.values()}
        for p in zeilen if neue else ():
            if (p.blatt, p.zeile) in vergeben:
                continue
            behalten.append(OffenerBeleg.aus_zeile(ziel, p, *_pdf_suchen(p, belege_ordner, pdfs),
                                                   pa.markierungen(p, ziel, None)))
        if neue and str(ziel) not in ziele:
            ziele.append(str(ziel))
        _schreiben(behalten, ziele)


def abgleichen() -> list[OffenerBeleg]:
    """Alle Einträge mit ihren Ziel-Dateien abgleichen (korrigierte entfernen, verschobene nachführen).
    Nicht erreichbare Dateien (z. B. Netzlaufwerk) behalten ihre Einträge."""
    for ziel in dict.fromkeys(Path(e.ziel) for e in laden()):
        if ziel.is_file():
            try:
                aufnehmen(ziel, neue=False)
            except Exception:
                continue
    return laden()


def anzahl() -> int:
    return len(laden())
