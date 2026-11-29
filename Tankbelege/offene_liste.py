"""Dauerhafte Liste der noch offenen gelben Belege über alle Stapel und Ziel-Dateien hinweg.

Ablage: offene_pruefungen.json neben den Einstellungen (%APPDATA%\\Tankbelege bzw. ~/.config/tankbelege).
Maßgeblich bleibt die Ziel-Datei: Ein Eintrag ist offen, solange dort eine Zeile mit genau diesem Prüfhinweis
und diesen Werten steht. Wurde sie (auch direkt in Excel) korrigiert, fällt der Eintrag beim Abgleich weg.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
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

    @classmethod
    def aus_zeile(cls, ziel: Path, p: pa.PruefZeile, pdf: str = "", seite: int = 0, marken=()) -> "OffenerBeleg":
        return cls(str(Path(ziel).resolve()), p.zeile, p.hinweis, p.endziffer,
                   p.datum.isoformat() if p.datum else None, p.liter, p.preis, p.kilometerstand,
                   p.vorschau, pdf, seite, list(marken))

    def pruefzeile(self) -> pa.PruefZeile:
        return pa.PruefZeile(self.zeile, self.endziffer, date.fromisoformat(self.datum) if self.datum else None,
                             self.liter, self.preis, self.km, self.hinweis, self.vorschau)

    def schluessel(self) -> tuple:
        return _schluessel(self.pruefzeile())


def _schluessel(p: pa.PruefZeile) -> tuple:
    def norm(v):
        return f"{v:.3f}" if isinstance(v, float) else "" if v is None else str(v)
    return (p.hinweis, norm(p.endziffer), p.datum.isoformat() if p.datum else "", norm(p.liter), norm(p.preis))


def laden() -> list[OffenerBeleg]:
    try:
        roh = json.loads(pfad().read_text("utf-8"))
    except (OSError, ValueError):
        return []
    felder = set(OffenerBeleg.__dataclass_fields__)
    aus = []
    for e in roh if isinstance(roh, list) else []:
        try:
            aus.append(OffenerBeleg(**{k: v for k, v in e.items() if k in felder}))
        except TypeError:
            continue
    return aus


def speichern(liste: list[OffenerBeleg]) -> None:
    p = pfad()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps([asdict(e) for e in liste], ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(p)


def leeren() -> int:
    """Alle Einträge verwerfen (z. B. alte Test-Einträge); die Prüfhinweise in Excel bleiben stehen."""
    with _SPERRE:
        n = len(laden())
        speichern([])
        return n


def entfernen(eintrag_id: str) -> None:
    with _SPERRE:
        speichern([e for e in laden() if e.id != eintrag_id])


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
            p = next((p for p in frei if _schluessel(p) == k and (not genau or p.zeile == e.zeile)), None)
            if p is not None:
                treffer[e.id] = p
                frei.remove(p)
    return treffer


def _pdf_suchen(p: pa.PruefZeile, belege_ordner: Path | None, pdfs: dict | None) -> tuple[str, int]:
    name, seite = p.quelle() or ("", 0)
    pdf = (pdfs or {}).get((name, seite))
    if pdf is None and name and belege_ordner and "/" not in name and "\\" not in name \
            and (Path(belege_ordner) / name).is_file():
        pdf = Path(belege_ordner) / name
    return (str(Path(pdf).resolve()) if pdf else "", seite)


def aufnehmen(ziel: Path, belege_ordner: Path | None = None, pdfs: dict | None = None, neue: bool = True) -> None:
    """Gelbe Zeilen der Ziel-Datei in die Liste übernehmen und Einträge dieser Datei abgleichen
    (korrigierte fallen weg, verschobene bekommen die neue Zeilennummer). Andere Ziel-Dateien bleiben unberührt.
    pdfs: {(Dateiname, Seite): Pfad} aus dem gerade gelaufenen Import; neue=False: nur abgleichen."""
    ziel = Path(ziel).resolve()
    zeilen = pa.gelbe_zeilen(ziel)
    with _SPERRE:
        liste = laden()
        eigene = [e for e in liste if Path(e.ziel) == ziel]
        treffer = _zuordnen(eigene, zeilen)
        behalten = []
        for e in liste:
            if Path(e.ziel) != ziel:
                behalten.append(e)
            elif e.id in treffer:
                e.zeile = treffer[e.id].zeile
                e.vorschau = treffer[e.id].vorschau or e.vorschau
                if not e.pdf:
                    e.pdf, e.seite = _pdf_suchen(treffer[e.id], belege_ordner, pdfs)
                behalten.append(e)
        vergeben = {p.zeile for p in treffer.values()}
        for p in zeilen if neue else ():
            if p.zeile in vergeben:
                continue
            behalten.append(OffenerBeleg.aus_zeile(ziel, p, *_pdf_suchen(p, belege_ordner, pdfs),
                                                   pa.markierungen(p, ziel, None)))
        speichern(behalten)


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
