"""Ablauf: Belege lesen -> Zeilen bilden -> neue .xlsx + *_pruefung.txt schreiben."""
from __future__ import annotations

import os
import shutil
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path

import belege_core as bc
import ki_anbieter
import pruef_assistent
from excel_vorlage import SHEET_EINTRAG, SHEET_LISTE, WAESCHE, ExcelVorlage, VorlagenFehler, Zeile, monat
from pruef_assistent import ort_text


@dataclass
class Ergebnis:
    ziel: Path
    pruefung: Path
    zeilen: list[tuple[tuple[str, int], Zeile]] = field(default_factory=list)  # ((Reiter, Zeile), Zeile)
    hinweise: list[str] = field(default_factory=list)
    belege: int = 0
    duplikate: int = 0
    uebersprungen: int = 0
    angehaengt: bool = False
    seiten_je_datei: dict[Path, int] = field(default_factory=dict)
    neue_fahrzeuge: list = field(default_factory=list)
    ergaenzt: list[tuple[tuple[str, int], Zeile]] = field(default_factory=list)
    verschoben: dict[Path, Path] = field(default_factory=dict)

    def zaehlung(self, pdf: bool) -> tuple[int, int]:
        """(Dateien, Seiten) für PDFs bzw. Bilddateien."""
        d = [n for f, n in self.seiten_je_datei.items() if (f.suffix.lower() == ".pdf") == pdf]
        return len(d), sum(d)

    def zusammenfassung(self) -> list[str]:
        pdf, pdf_s = self.zaehlung(True)
        bild, bild_s = self.zaehlung(False)
        nummern = [n for n, _ in self.zeilen]
        anzahl = f"{len(nummern)} Zeile" if len(nummern) == 1 else f"{len(nummern)} Zeilen"
        je_blatt: dict[str, list[int]] = {}
        for b, n in nummern:
            je_blatt.setdefault(b, []).append(n)
        bereich = ", ".join(f"{b}: Zeile{'n' if len(ns) > 1 else ''} {min(ns)}{f'–{max(ns)}' if len(ns) > 1 else ''}"
                            for b, ns in je_blatt.items())
        bereich = f" ({bereich})" if bereich else ""
        def seiten(n):
            return f"{n} Seite" if n == 1 else f"{n} Seiten"
        zeilen = [f"PDF-Dateien verarbeitet:   {pdf} ({seiten(pdf_s)})"]
        if bild:
            zeilen.append(f"Bilddateien verarbeitet:   {bild} ({seiten(bild_s)})")
        return zeilen + [
            f"Seiten insgesamt:          {pdf_s + bild_s}",
            f"Neu in Ziel-Excel:         {anzahl}{bereich}",
            f"Duplikate übersprungen:    {self.duplikate}",
            f"Nicht übernommen:          {self.uebersprungen}",
            f"Mit Prüfhinweis (gelb):    {sum(1 for _, z in self.zeilen if z.pruefhinweis)} Zeilen",
        ] + ([f"In Zeilen ohne Endziffer ergänzt: {'; '.join(ort_text(n) for n, _ in self.ergaenzt)}"]
             if self.ergaenzt else []) + ([f"Neue Fahrzeuge angelegt:   {', '.join(str(f.endziffer) for f in self.neue_fahrzeuge)}"]
             if self.neue_fahrzeuge else []) + ([f"Nach {pruef_assistent.FERTIG_ORDNER} verschoben: "
                                                 f"{len(self.verschoben)} Dateien"] if self.verschoben else [])


def pruefung_pfad(ziel: Path) -> Path:
    return ziel.with_name(ziel.stem + "_pruefung.txt")


SPERRE_VERALTET = 10 * 60  # Sekunden ohne Lebenszeichen, danach gilt eine Sperre als liegen geblieben


def sperr_pfad(ziel: Path) -> Path:
    return ziel.with_name(ziel.name + ".lock")


@contextmanager
def _ziel_sperre(ziel: Path, log):
    """Verhindert, dass zwei Importe gleichzeitig in dieselbe Ziel-Datei schreiben."""
    sperre = sperr_pfad(ziel)
    ziel.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(sperre, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                alter = time.time() - sperre.stat().st_mtime
            except FileNotFoundError:
                continue
            if alter < SPERRE_VERALTET:
                raise VorlagenFehler(
                    f"In {ziel.name} schreibt gerade ein anderer Import (Sperrdatei {sperre.name}). "
                    "Bitte warten, bis er fertig ist, und dann erneut starten.")
            log(f"Alte Sperrdatei {sperre.name} von einem abgebrochenen Import wird entfernt.")
            sperre.unlink(missing_ok=True)
    else:
        raise VorlagenFehler(f"Sperrdatei {sperre.name} konnte nicht angelegt werden.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"Import gestartet {datetime.now():%d.%m.%Y %H:%M:%S}, Prozess {os.getpid()}\n")
    try:
        yield lambda: os.utime(sperre)
    finally:
        sperre.unlink(missing_ok=True)


def pruefe_ziel_frei(ziel: Path):
    """Bricht ab, wenn die Ziel-Datei gerade in Excel/LibreOffice geöffnet ist."""
    if not ziel.exists():
        return
    meldung = (f"{ziel.name} ist gerade in Excel (oder einem anderen Programm) geöffnet. "
               "Bitte die Datei schließen und den Import erneut starten – es wurde nichts geschrieben.")
    try:
        with open(ziel, "r+b"):
            pass
    except PermissionError:
        raise VorlagenFehler(meldung) from None
    besitzer = [ziel.with_name(".~lock." + ziel.name + "#")]  # LibreOffice
    if os.name != "nt":  # unter Windows sperrt Excel die Datei selbst, ~$-Reste nach Absturz sind harmlos
        besitzer += [ziel.with_name("~$" + ziel.name), ziel.with_name("~$" + ziel.name[2:])]
    if any(b.exists() for b in besitzer):
        raise VorlagenFehler(meldung)


def gesamtbetrag(daten: bc.BelegDaten) -> float | None:
    """Komplette Endsumme des Belegs (inkl. Wäsche, Erdgas, Shop usw.); ohne gelesene Summe die Summe der
    Positionen. Ist die gelesene Summe nur eine Teilsumme der Positionen (z. B. nur Kraftstoff), die Positionen."""
    erfasst = daten.erfasst() or None
    if daten.summe is None:
        return erfasst
    if erfasst is not None and daten.summe < erfasst - 0.02 and _summe_ist_teilsumme(daten):
        return erfasst
    return daten.summe


def _einzelpositionen(daten: bc.BelegDaten) -> list[Zeile]:
    """Positionen wie frühere Versionen sie je eine Zeile eingetragen haben (Kraftstoff, Wäsche, Zusatzposten)."""
    endziffer = daten.fahrzeug.endziffer if daten.fahrzeug else None
    aus = [Zeile(endziffer, daten.datum, daten.menge, daten.kraftstoff_preis, daten.kilometerstand)] \
        if daten.hat_kraftstoff and daten.kraftstoff_preis else []
    aus += [Zeile(endziffer, daten.datum, WAESCHE, daten.waesche_preis)] if daten.hat_waesche else []
    return aus + [Zeile(endziffer, daten.datum, art, preis) for art, preis in daten.posten if preis and preis > 0]


def zeilen_aus_beleg(daten: bc.BelegDaten, quelle: str) -> list[Zeile]:
    """Hauptzeile (Kraftstoffmenge mit Kraftstoffbetrag, ohne Tankung die erste Position) und darunter je
    Zusatzposition eine Zeile mit gleicher Endziffer, Datum und km: Gas mit der Menge in kg, alles andere (Wäsche,
    Pflege, AdBlue, Shop …) mit "Wäsche"; Preis ist jeweils der Einzelbetrag."""
    endziffer = daten.fahrzeug.endziffer if daten.fahrzeug else None
    km = daten.kilometerstand
    zusatz = [(WAESCHE, WAESCHE, daten.waesche_preis)] if daten.hat_waesche else []
    zusatz += [(art, daten.gas_menge if art == bc.ERDGAS else WAESCHE, preis)
               for art, preis in daten.posten if preis and preis > 0]
    if daten.hat_kraftstoff:
        preis = daten.kraftstoff_preis
        if preis is None and daten.summe is not None:
            rest = round(daten.summe - sum(p for _, _, p in zusatz), 2)
            preis = rest if rest > 0 else None
        if not zusatz:
            preis = gesamtbetrag(daten) if preis is None else preis
        haupt = Zeile(endziffer, daten.datum, daten.menge, preis, km, quelle)
    elif zusatz:
        _, liter, preis = zusatz.pop(0)
        haupt = Zeile(endziffer, daten.datum, liter if liter is not None else WAESCHE,
                      gesamtbetrag(daten) if not zusatz else preis, km, quelle)
    else:
        return []
    rest = round((gesamtbetrag(daten) or 0) - (haupt.preis or 0) - sum(p for _, _, p in zusatz), 2)
    if haupt.preis is not None and rest > 0.02:  # nicht zugeordnete Posten (z. B. Shop, Gas ohne Betrag)
        gas = daten.gas_menge if all(art != bc.ERDGAS for art, _, _ in zusatz) else None
        zusatz.append((None, gas if gas is not None else WAESCHE, rest))
    return [haupt] + [Zeile(endziffer, daten.datum, liter, preis, km, quelle, zusatz=True)
                      for _, liter, preis in zusatz]


def _gesamtzeile(daten: bc.BelegDaten) -> Zeile | None:
    """Eine Zeile mit der kompletten Endsumme, wie sie die Vorversion je Beleg eingetragen hat."""
    endziffer = daten.fahrzeug.endziffer if daten.fahrzeug else None
    posten = [art for art, preis in daten.posten if preis and preis > 0]
    art = daten.menge if daten.hat_kraftstoff else WAESCHE if daten.hat_waesche else posten[0] if posten else None
    return None if art is None else Zeile(endziffer, daten.datum, art, gesamtbetrag(daten))


def verarbeiten(vorlage: Path, belege_ordner: Path, ziel: Path, ki=None,
                fortschritt=lambda aktuell, gesamt, text: None, log=lambda msg: None) -> Ergebnis:
    vorlage, belege_ordner, ziel = Path(vorlage), Path(belege_ordner), Path(ziel)
    if ziel.suffix.lower() != ".xlsx":
        ziel = ziel.with_suffix(".xlsx")
    if ziel.resolve() == vorlage.resolve():
        raise VorlagenFehler("Ziel-Datei darf nicht die Originalvorlage sein.")
    if not belege_ordner.is_dir():
        raise VorlagenFehler(f"Belege-Ordner nicht gefunden: {belege_ordner}")
    ki = ki_anbieter.KiEinstellung.aus_wert(ki)

    with _ziel_sperre(ziel, log) as lebenszeichen:
        pruefe_ziel_frei(ziel)
        def melden(aktuell, gesamt, text):
            lebenszeichen()
            fortschritt(aktuell, gesamt, text)
        return _verarbeiten(vorlage, belege_ordner, ziel, ki, melden, log)


def _verarbeiten(vorlage: Path, belege_ordner: Path, ziel: Path, ki: ki_anbieter.KiEinstellung,
                 fortschritt, log) -> Ergebnis:
    anhaengen = ziel.exists()
    if anhaengen:
        try:
            excel = ExcelVorlage(ziel)
        except (VorlagenFehler, KeyError, zipfile.BadZipFile) as exc:
            raise VorlagenFehler(f"Bestehende Ziel-Datei {ziel.name} passt nicht zur Vorlage: {exc}") from exc
        log(f"{ziel.name} existiert – neue Einträge werden unten angehängt.")
        try:  # Fahrzeuge, die nur in der (neueren) festen Vorlage stehen, mit Kennzeichen/Fahrer übernehmen
            excel.fahrzeuge.reserve = ExcelVorlage(vorlage).fahrzeuge
        except Exception:
            pass
    else:
        excel = ExcelVorlage(vorlage)
    excel.fahrzeuge.neu_erlaubt = True
    ergebnis = Ergebnis(ziel=ziel, pruefung=pruefung_pfad(ziel), angehaengt=anhaengen)
    hinweise = ergebnis.hinweise

    tesseract = bc.configure_tesseract()
    lang = bc.tesseract_lang() if tesseract else "eng"
    if not tesseract:
        hinweise.append(f"Tesseract nicht gefunden ({bc.TESSERACT_WINDOWS}) – Bild-Scans können nicht gelesen werden.")

    gesamt = bc.count_belege(belege_ordner)
    schluessel = excel.fahrzeuge.eintrag_schluessel
    gesehen = {schluessel(k) for k in excel.vorhandene}
    vorher = set(gesehen)  # nur Zeilen, die schon vor diesem Lauf in der Datei standen
    fundort = {schluessel(k): r for r, k, _ in excel.eintrag_zeilen}
    # Einträge, deren Preis in Excel ergänzt wurde, sollen ohne erkannten Preis nicht erneut erscheinen.
    nachgetragen = {schluessel(k)[:3] for k in excel.vorhandene if k[3] is not None}
    eintraege = [schluessel(k) for k in excel.eintraege]
    if not anhaengen:
        pruef_assistent.korrekturen_loeschen(ziel)
    korrigiert = [schluessel(k) for k in pruef_assistent.korrekturen_laden(ziel)]
    neue: list[Zeile] = []
    ergaenzen: dict[int, Zeile] = {}
    gelesen: list[tuple] = []
    quellen: dict[str, tuple] = {}
    ki_positionen: dict[str, tuple] = {}
    nicht_gelesen: set[Path] = set()  # Dateien mit nicht übernommenen Seiten bleiben in 01 liegen
    fortschritt(0, gesamt, "Starte ...")
    for nr, seite in enumerate(bc.iter_belege(belege_ordner), 1):
        fortschritt(nr - 1, gesamt, f"Lese {seite.name}")
        ergebnis.belege += 1
        ergebnis.seiten_je_datei[seite.datei] = ergebnis.seiten_je_datei.get(seite.datei, 0) + 1
        if seite.fehler:
            hinweise.append(f"{seite.name}: Datei nicht lesbar – {seite.fehler}")
            nicht_gelesen.add(seite.datei)
            ergebnis.uebersprungen += 1
            continue
        if seite.image is not None and not tesseract:
            hinweise.append(f"{seite.name}: übersprungen – kein Textlayer und kein Tesseract.")
            nicht_gelesen.add(seite.datei)
            ergebnis.uebersprungen += 1
            continue
        try:
            daten = bc.auswerten(seite, excel.fahrzeuge, lang, ki, log)
        except Exception as exc:  # einzelner defekter Beleg darf den Lauf nicht abbrechen
            hinweise.append(f"{seite.name}: Fehler beim Lesen – {exc}")
            nicht_gelesen.add(seite.datei)
            ergebnis.uebersprungen += 1
            continue
        finally:
            seite.image = None  # Seitenbilder nicht bis zum Speichern im Arbeitsspeicher halten
        for h in daten.hinweise:
            hinweise.append(f"{seite.name}: {h}")
        if not _zeilen(daten, seite.quelle):
            fehlt = daten.fehlende_pflichtfelder()
            roh = f" (gelesen: '{daten.kennzeichen_roh}')" if daten.kennzeichen_roh and daten.fahrzeug is None else ""
            betrag = f" Bezahlter Betrag laut Beleg: {_eur(daten.summe)} – bitte von Hand eintragen." \
                if daten.summe else ""
            hinweise.append(f"{seite.name}: NICHT übernommen – fehlt: {', '.join(fehlt) or 'eindeutige Position'}"
                            f"{roh}. Erkannt: {_kurz(daten)}.{betrag}")
            nicht_gelesen.add(seite.datei)
            ergebnis.uebersprungen += 1
            continue
        gelesen.append((seite, daten))
        quellen[seite.quelle] = (seite.datei, seite.seite)
        ki_positionen[seite.quelle] = daten.positionen
        log(f"{seite.name}: {_kurz(daten)}")

    km_ergaenzt = _km_zuordnung(excel, [d for _, d in gelesen])
    for seite, daten in gelesen:
        if id(daten) in km_ergaenzt:
            hinweise.append(f"{seite.name}: Endziffer {daten.fahrzeug.endziffer} über KM-Verlauf ergänzt "
                            f"(Kilometerstand {daten.kilometerstand}).")
        zeilen = _zeilen(daten, seite.quelle)
        fehlt = daten.fehlende_pflichtfelder()
        if daten.tankkarte and daten.fahrzeug is None:
            fehlt.remove("Endziffer/Kennzeichen")
            hinweise.append(f"{seite.name}: Tankkarten-Beleg ohne Endziffer/Kennzeichen – kein Prüfhinweis.")
        if fehlt:
            roh = f" (gelesen: '{daten.kennzeichen_roh}')" if daten.kennzeichen_roh and daten.fahrzeug is None else ""
            hinweise.append(f"{seite.name}: übernommen mit Prüfhinweis – fehlt: {', '.join(fehlt)}{roh}")
        if daten.hat_kraftstoff and daten.kilometerstand is None:
            hinweise.append(f"{seite.name}: Kilometerstand nicht erkannt"
                            + (" (Tankkarten-Beleg, kein Prüfhinweis)." if daten.tankkarte else "."))
        rest = daten.rest()
        if rest is not None and rest > 0.02:
            if literpreis_bestaetigt(daten):
                hinweise.append(f"{seite.name}: {_eur(rest)} Shop-/Restbetrag ohne Art als eigene Zeile "
                                f"eingetragen (Kraftstoff rechnerisch bestätigt).")
            else:
                hinweise.append(f"{seite.name}: Summe {_eur(daten.summe)}, erfasst {_eur(daten.erfasst())} – "
                                f"{_eur(rest)} keiner Position zugeordnet, bitte prüfen.")
        elif rest is not None and rest < -0.02:
            if _summe_ist_teilsumme(daten):
                hinweise.append(f"{seite.name}: gelesene Summe {_eur(daten.summe)} ist eine Teilsumme der "
                                f"Positionen ({_eur(daten.erfasst())}) – keine Abweichung.")
            else:
                hinweise.append(f"{seite.name}: erfasste Positionen ({_eur(daten.erfasst())}) übersteigen die Summe "
                                f"{_eur(daten.summe)} – bitte prüfen.")
        neu_angelegt = daten.fahrzeug is not None and daten.fahrzeug.neu and daten.fahrzeug not in ergebnis.neue_fahrzeuge
        uebernommen = False
        pz = _mit_pruefhinweis(daten, zeilen, id(daten) in km_ergaenzt)
        alt = [schluessel(z.key()) for z in _einzelpositionen(daten)]
        if alt and all(k in vorher for k in alt) and any(schluessel(z.key()) not in alt for z in pz):
            ergebnis.duplikate += 1
            hinweise.append(f"{seite.name}: steht schon mit einzelnen Positionen in der Datei (früherer Import) – "
                            f"übersprungen ({', '.join(_zeile_text(z) for z in _einzelpositionen(daten))})")
            continue
        gesamt = _gesamtzeile(daten)
        gk = schluessel(gesamt.key()) if gesamt else None
        ohne_ez = gesamt is not None and any(_ohne_endziffer_gleich(k, gesamt.key()) for n, k, _ in excel.eintrag_zeilen)
        if (gk in vorher or ohne_ez) and any(schluessel(z.key()) != gk for z in pz):
            ergebnis.duplikate += 1
            hinweise.append(f"{seite.name}: steht schon als eine Zeile mit der Gesamtsumme in der Datei (früherer "
                            f"Import) – übersprungen ({_zeile_text(gesamt)})")
            continue
        ziele, haupt_ziel = {}, (None, None)
        for z in pz:
            if _unvollstaendig(z):
                continue
            belegt = set(ziele.values())  # zwei gleich teure Posten eines Belegs: je eine eigene Zeile
            hn, hi = haupt_ziel  # Zusatzzeilen nur direkt unter der gefundenen Hauptzeile desselben Belegs

            def nahe_n(n):
                return not z.zusatz or hn is not None and n[0] == hn[0] and 0 < n[1] - hn[1] <= len(pz)

            def nahe_i(i):
                return not z.zusatz or hi is not None and 0 < i - hi <= len(pz)
            n = next((n for n, k, _ in excel.eintrag_zeilen if n not in ergaenzen and (n, None) not in belegt
                      and nahe_n(n) and _ohne_endziffer_gleich(k, z.key(), z.zusatz)), None)
            i = None if n is not None else \
                next((i for i, alt in enumerate(neue) if (None, i) not in belegt
                      and nahe_i(i) and _ohne_endziffer_gleich(alt.key(), z.key(), z.zusatz)), None)
            if n is not None or i is not None:
                ziele[id(z)] = (n, i)
                if not z.zusatz and haupt_ziel == (None, None):
                    haupt_ziel = (n, i)
        offen = [z for z in pz if not z.zusatz and not _unvollstaendig(z) and schluessel(z.key()) not in gesehen
                 and not _korrigiert(schluessel(z.key()), korrigiert)]  # schon vorhandene Positionen zählen als Treffer
        if any(id(z) not in ziele for z in offen):
            ziele = {}  # derselbe Beleg nur, wenn die Hauptzeile übereinstimmt (z. B. nicht nur die Wäsche)
        haupt = None  # Hauptzeile "neu" oder "dup": Zusatzzeilen desselben Belegs folgen ihr
        for z in pz:
            if z.zusatz and haupt == "dup":
                ergebnis.duplikate += 1
                continue
            if z.zusatz and haupt == "neu":  # gleiche Wäsche o. Ä. auf einem anderen Beleg ist kein Duplikat
                eintraege.append(schluessel(z.key()))  # nicht in "gesehen": ein eigener Waschbeleg bleibt möglich
                neue.append(z)
                continue
            if z.zusatz and haupt == "anders" and id(z) not in ziele and z.kilometerstand is not None and any(
                    n not in ergaenzen and km == z.kilometerstand and _ohne_endziffer_gleich(k, z.key(), True)
                    for n, k, km in excel.eintrag_zeilen):  # gleicher km-Stand: derselbe Beleg
                ergebnis.duplikate += 1  # z. B. nach Sortieren nicht mehr direkt unter der Hauptzeile: nicht doppelt buchen
                hinweise.append(f"{seite.name}: Zusatzposition steht schon ohne Endziffer in der Datei, aber nicht direkt "
                                f"unter dem Beleg – nicht doppelt eingetragen, Endziffer dort bitte prüfen "
                                f"({_zeile_text(z)})")
                continue
            if not z.zusatz:
                haupt = "dup"
            if _korrigiert(schluessel(z.key()), korrigiert):
                ergebnis.duplikate += 1
                hinweise.append(f"{seite.name}: im Prüf-Assistenten schon korrigiert – übersprungen ({_zeile_text(z)})")
                continue
            if _unvollstaendig(z) and any(_teil_gleich(schluessel(z.key()), k) for k in eintraege):
                ergebnis.duplikate += 1
                hinweise.append(f"{seite.name}: unvollständiger Eintrag steht schon in der Datei – "
                                f"übersprungen ({_zeile_text(z)})")
                continue
            if z.preis is None and schluessel(z.key())[:3] in nachgetragen:
                ergebnis.duplikate += 1
                hinweise.append(f"{seite.name}: Preis nicht erkannt, gleicher Eintrag mit Preis steht schon in "
                                f"der Datei – als Duplikat übersprungen, bitte prüfen ({_zeile_text(z)})")
                continue
            if schluessel(z.key()) in gesehen and not (z.zusatz and id(z) in ziele):
                ergebnis.duplikate += 1
                wo = fundort.get(schluessel(z.key()))
                wo = "in diesem Stapel" if not wo else f"in {ort_text(wo)}" if wo[0] != SHEET_EINTRAG or not z.datum \
                    else f"im Reiter {monat(z.datum)} (zieht aus „{SHEET_EINTRAG}“ um)"
                hinweise.append(f"{seite.name}: Duplikat übersprungen – gleiches Datum, gleicher Betrag und gleiche "
                                f"Endziffer/Menge stehen schon {wo} ({_zeile_text(z)})")
                continue
            gesehen.add(schluessel(z.key()))
            eintraege.append(schluessel(z.key()))
            uebernommen = True
            n, i = ziele.get(id(z), (None, None))
            if n is not None:
                km_alt = next((km for m, _, km in excel.eintrag_zeilen if m == n), None)
                if km_alt is not None and z.kilometerstand is not None and km_alt != z.kilometerstand:
                    grund = f"Kilometerstand abweichend (Excel {km_alt}, Beleg {z.kilometerstand})"
                    ref = f" ({z.quelle.replace(' | ', ', ')})"
                    z = replace(z, pruefhinweis=z.pruefhinweis.replace(ref, f", {grund}{ref}") if z.pruefhinweis
                                else f"* Bitte prüfen/vervollständigen: {grund}{ref}")
                    hinweise.append(f"{seite.name}: {ort_text(n)}: {grund}.")
                ergaenzen[n] = z
                ergebnis.ergaenzt.append((n, z))
                haupt = "anders" if not z.zusatz else haupt
                hinweise.append(f"{seite.name}: {ort_text(n)} ohne Endziffer ist derselbe Beleg – "
                                f"Endziffer {z.endziffer} dort ergänzt statt doppelt eingetragen.")
                continue
            if i is not None:
                hinweise.append(f"{seite.name}: gleicher Beleg ohne Endziffer ({neue[i].quelle}) "
                                f"durch diesen vollständigeren ersetzt.")
                ergebnis.duplikate += 1
                neue[i] = z if z.kilometerstand is not None else replace(z, kilometerstand=neue[i].kilometerstand)
                haupt = "anders" if not z.zusatz else haupt
                continue
            neue.append(z)
            haupt = "neu" if not z.zusatz else haupt
        if neu_angelegt and uebernommen:
            fz = daten.fahrzeug
            ergebnis.neue_fahrzeuge.append(fz)
            hinweise.append(f"{seite.name}: Fahrzeug {fz.endziffer} ({fz.kennzeichen or 'Kennzeichen unbekannt'}) "
                            f"stand nicht in '{SHEET_LISTE}' – neu angelegt, Fahrer: {fz.fahrer or 'leer'}.")
    fortschritt(gesamt, gesamt, "Schreibe Excel ...")
    vorschau: dict[str, str] = {}
    bedarf: dict[str, list] = {}  # unsichere Felder je Seite, für die Rahmen im Bildausschnitt
    for z in neue + list(ergaenzen.values()):
        if z.pruefhinweis:
            bedarf.setdefault(z.quelle, []).extend(pruef_assistent.bedarf(
                z.endziffer, z.datum, z.liter, z.preis, z.kilometerstand, z.pruefhinweis))

    def mit_vorschau(z: Zeile) -> Zeile:
        if not z.pruefhinweis or z.quelle not in quellen:
            return z
        if z.quelle not in vorschau:
            try:
                vorschau[z.quelle] = pruef_assistent.vorschau_speichern(
                    ziel, *quellen[z.quelle], bedarf.get(z.quelle, ()), ki_positionen.get(z.quelle, ()))
            except Exception as exc:
                vorschau[z.quelle] = ""
                hinweise.append(f"Bildausschnitt für {z.quelle} nicht erstellt: {exc}")
        return replace(z, vorschau=vorschau[z.quelle])
    einzel: dict[str, str] = {}

    def mit_pdf(z: Zeile) -> Zeile:
        """Spalte H: Link auf das Einzel-PDF der Belegseite in Belege_PDF/ – für jede Zeile, auch ohne Prüfhinweis."""
        if z.quelle not in quellen:
            return z
        datei, nr = quellen[z.quelle]
        if z.quelle not in einzel:
            try:
                einzel[z.quelle] = pruef_assistent.einzel_pdf(ziel, datei, nr)
            except Exception as exc:
                einzel[z.quelle] = ""
                hinweise.append(f"Einzel-PDF für {z.quelle} nicht erstellt: {exc}")
        monat_text = f"{z.datum:%m.%Y}" if z.datum else Path(datei).stem
        return replace(z, pdf=einzel[z.quelle], pdf_text=f"{monat_text} – Seite {nr}") if einzel[z.quelle] else z
    neue = [mit_pdf(mit_vorschau(z)) for z in neue]
    ergaenzen = {n: mit_pdf(mit_vorschau(z)) for n, z in ergaenzen.items()}
    ergebnis.ergaenzt = list(ergaenzen.items())

    pruefe_ziel_frei(ziel)
    nummern = excel.speichern(ziel, neue, anhaengen=anhaengen, neue_fahrzeuge=ergebnis.neue_fahrzeuge,
                              ergaenzen=ergaenzen)
    ergebnis.zeilen = list(zip(nummern, neue))
    for blatt in excel.umzug_gesperrt:
        hinweise.append(f"Reiter „{blatt}“ enthält Excel-Kommentare – Zeilen daraus werden nicht in andere Reiter "
                        f"verschoben, damit die Kommentare bei ihrem Beleg bleiben.")
    migriert = sum(1 for (a, _), (b, _) in excel.umgezogen.items() if a == SHEET_EINTRAG and b != SHEET_EINTRAG)
    if migriert:
        hinweise.append(f"{migriert} vorhandene Zeile{'n' if migriert > 1 else ''} mit Datum aus „{SHEET_EINTRAG}“ "
                        f"in die Monats-Reiter verschoben.")
    ergebnis.verschoben = verarbeitete_verschieben(belege_ordner, ergebnis.seiten_je_datei, nicht_gelesen, hinweise)
    try:  # Belegdatei und Seite jeder Zeile, damit das Prüf-Fenster auch fertige Belege zeigen kann
        neu = ergebnis.verschoben
        pruef_assistent.index_merken(ziel, [(z, neu.get(quellen[z.quelle][0], quellen[z.quelle][0]),
                                             quellen[z.quelle][1])
                                            for z in neue + list(ergaenzen.values()) if z.quelle in quellen])
    except Exception as exc:
        hinweise.append(f"Belegverzeichnis für die PDF-Ansicht nicht gespeichert: {exc}")
    try:  # gelbe Zeilen für „Gelbe Belege korrigieren“ merken, auch über spätere Stapel und Ziel-Dateien hinweg
        import offene_liste
        neu = ergebnis.verschoben
        offene_liste.aufnehmen(ziel, belege_ordner, {(d.name, s): neu.get(d, d) for d, s in quellen.values()},
                               warten=120, verschoben={str(a.resolve()): str(n) for a, n in neu.items()})
    except Exception as exc:
        hinweise.append(f"Offene Prüfungen nicht gespeichert: {exc}")
    _schreibe_pruefung(ergebnis, vorlage, belege_ordner, ki)
    fortschritt(gesamt, gesamt, "Fertig")
    return ergebnis


def fertig_pfad(datei: Path, jetzt: datetime | None = None) -> Path:
    """Platz in „02_Durchgelaufen“ neben dem Belege-Ordner; vorhandene Dateien werden nie überschrieben."""
    ordner = datei.parent.parent / pruef_assistent.FERTIG_ORDNER
    neu = ordner / datei.name
    stempel = (jetzt or datetime.now()).strftime("_%Y%m%d_%H%M")
    n = 1
    while neu.exists():
        neu = ordner / f"{datei.stem}{stempel}{f'_{n}' if n > 1 else ''}{datei.suffix}"
        n += 1
    return neu


def verarbeitete_verschieben(belege_ordner: Path, dateien, nicht_gelesen: set, hinweise: list) -> dict[Path, Path]:
    """Gelesene Belegdateien aus „01_Offen_fuer_App“ nach „02_Durchgelaufen“ verschieben (erst nach dem Speichern
    der Excel-Datei). Andere Belege-Ordner bleiben unverändert. Ergebnis: {alter Pfad: neuer Pfad}."""
    if Path(belege_ordner).name.casefold() != pruef_assistent.OFFEN_ORDNER.casefold():
        return {}
    aus = {}
    for datei in dateien:
        if datei in nicht_gelesen:
            hinweise.append(f"{datei.name}: bleibt in {pruef_assistent.OFFEN_ORDNER} (nicht alle Seiten übernommen).")
            continue
        try:
            neu = fertig_pfad(datei)
            neu.parent.mkdir(exist_ok=True)
            if neu.exists():
                raise FileExistsError(neu.name)
            shutil.move(str(datei), str(neu))
        except OSError as exc:  # z. B. im PDF-Betrachter geöffnet
            hinweise.append(f"{datei.name}: nicht nach {pruef_assistent.FERTIG_ORDNER} verschoben – {exc}")
            continue
        aus[datei] = neu.resolve()
        hinweise.append(f"{datei.name}: nach {pruef_assistent.FERTIG_ORDNER} verschoben"
                        + (f" als {neu.name}." if neu.name != datei.name else "."))
    return aus


def _zeilen(daten: bc.BelegDaten, quelle: str) -> list[Zeile]:
    """Zeilen eines Belegs; ist keine Position erkennbar, eine Ersatzzeile mit der Belegsumme."""
    zeilen = zeilen_aus_beleg(daten, quelle)
    if not zeilen and (daten.fahrzeug is not None or daten.summe):
        zeilen = [Zeile(daten.fahrzeug.endziffer if daten.fahrzeug else None, daten.datum, None,
                        daten.summe, daten.kilometerstand, quelle)]
    return zeilen


def literpreis_bestaetigt(daten: bc.BelegDaten) -> bool:
    """Liter und Preis passen rechnerisch zu einem typischen Literpreis 1,35–2,55 € mit 9 als dritter Nachkommastelle
    (z. B. 1,799). Ein aus Liter x Literpreis berechneter Preis bestätigt nichts."""
    liter, preis = daten.menge, daten.kraftstoff_preis
    if not liter or not preis or liter <= 0 or daten.preis_berechnet:
        return False
    basis = int(preis / liter * 100)
    for cent in (basis - 1, basis, basis + 1):
        lp = (cent * 10 + 9) / 1000
        if 1.35 <= lp <= 2.55 and abs(round(liter * lp, 2) - preis) <= 0.006:
            return True
    return False


def _summe_ist_teilsumme(daten: bc.BelegDaten) -> bool:
    """Gelesene Summe entspricht einer Teilmenge der Positionen (z. B. nur Kraftstoff) – kein Fehlbetrag."""
    betraege = [b for b in [daten.kraftstoff_preis, daten.waesche_preis if daten.hat_waesche else None]
                + [p for _, p in daten.posten] if b]
    if daten.summe is None or len(betraege) < 2:
        return False
    return any(abs(sum(b for i, b in enumerate(betraege) if maske >> i & 1) - daten.summe) <= 0.01
               for maske in range(1, 2 ** len(betraege) - 1))


KM_TOLERANZ = 1500


def _ohne_endziffer(endziffer) -> bool:
    return endziffer in (None, "", 0, "0")


def _korrigiert(k: tuple, korrigiert: list[tuple]) -> bool:
    """Exakt dieselben Werte wie die ursprünglich gelesene, im Prüf-Assistenten korrigierte Zeile."""
    return k in korrigiert


def _ohne_endziffer_gleich(alt: tuple, neu: tuple, liter_leer: bool = False) -> bool:
    """alt hat keine Endziffer, stimmt aber in Datum, Liter und Preis exakt mit neu überein
    (leere Liter-Spalte nur bei Zusatzzeilen)."""
    if liter_leer and alt[2] is None and neu[2] == WAESCHE:  # Zusatzzeile einer Vorversion mit leerer Liter-Spalte
        neu = neu[:2] + (None,) + neu[3:]
    return _ohne_endziffer(alt[0]) and alt[1] is not None and (alt[2] is not None or liter_leer) and \
        alt[1:] == neu[1:]


def _km_zuordnung(excel: ExcelVorlage, belege: list[bc.BelegDaten]) -> set[int]:
    """Belege ohne (bekannte) Endziffer, deren Kilometerstand eindeutig in den KM-Verlauf genau eines
    Fahrzeugs passt, diesem Fahrzeug zuordnen. Gibt die ids der zugeordneten Belege zurück."""
    def bekannt(fz):
        return fz is not None and not _ohne_endziffer(fz.endziffer) and not (fz.neu and fz.fahrer == "Neu")
    verlauf: dict[str, list] = {}
    fahrzeug: dict[str, bc.Fahrzeug] = {}
    def merken(fz, datum, km, sicher=True):
        k = excel.fahrzeuge.eintrag_schluessel((fz.endziffer,))[0]
        fahrzeug.setdefault(k, fz)
        verlauf.setdefault(k, []).append((datum, km, sicher))
    for _, key, km in excel.eintrag_zeilen:
        fz = None if _ohne_endziffer(key[0]) else excel.endziffer_bekannt(key[0])
        if km is not None and bekannt(fz):
            merken(fz, key[1], km)
    for d in belege:
        if d.kilometerstand is not None and bekannt(d.fahrzeug):
            merken(d.fahrzeug, d.datum, d.kilometerstand)

    def passt(punkte, datum, km):
        kms = [k for _, k, sicher in punkte if sicher]  # nur bestätigte Punkte bilden den Korridor
        if not min(kms) - KM_TOLERANZ <= km <= max(kms) + KM_TOLERANZ:
            return False
        return datum is None or all(not (d and ((d < datum and k > km) or (d > datum and k < km)))
                                    for d, k, _ in punkte)
    zugeordnet = set()
    offen = [d for d in belege if d.kilometerstand is not None and not bekannt(d.fahrzeug)]
    for d in sorted(offen, key=lambda d: (d.datum is None, d.datum or date.min)):
        treffer = [k for k, punkte in verlauf.items() if passt(punkte, d.datum, d.kilometerstand)]
        if len(treffer) == 1:
            d.fahrzeug = fahrzeug[treffer[0]]
            zugeordnet.add(id(d))
            merken(d.fahrzeug, d.datum, d.kilometerstand, sicher=False)  # folgende Belege müssen zeitlich dazu passen
    return zugeordnet


def _unvollstaendig(z: Zeile) -> bool:
    return z.endziffer in (None, "") or z.datum is None or (z.liter is None and not z.zusatz)


def _teil_gleich(neu: tuple, alt: tuple) -> bool:
    """Unvollständiger Eintrag gilt als vorhanden, wenn ein Eintrag in allen erkannten Feldern übereinstimmt
    (z. B. nachdem die fehlende Endziffer von Hand ergänzt wurde). Ohne Datum zählt nur ein gleicher
    unvollständiger Eintrag, sonst würden gleich teure Belege anderer Tage verschluckt."""
    if neu[1] is None:
        return neu == alt
    return all(n in (None, "") or n == a for n, a in zip(neu, alt))


def _mit_pruefhinweis(daten: bc.BelegDaten, zeilen: list[Zeile], km_ergaenzt: bool = False) -> list[Zeile]:
    """Spalte H: fehlende oder unsicher gelesene Felder je Zeile, mit Verweis auf Datei und Seite."""
    unsicher = {h.split(":")[0].removeprefix("OCR unsicher bei ").strip()
                for h in daten.hinweise if h.startswith("OCR unsicher bei ")}
    beleg = []
    if daten.fahrzeug is None:
        if not daten.tankkarte:  # Tankkarten-Bons tragen oft kein Kennzeichen
            beleg.append("Endziffer/Kennzeichen fehlt")
    elif not km_ergaenzt and ("fahrzeug" in unsicher or any(h.startswith(("unsichere Zuordnung", "unsicher: Kennzeichen"))
                                       for h in daten.hinweise)):
        beleg.append("Endziffer unsicher")
    if daten.datum is None:
        beleg.append("Datum fehlt")
    elif "datum" in unsicher:
        beleg.append("Datum unsicher")
    rest = daten.rest()
    if rest is not None and abs(rest) <= 0.02:  # Summe bestätigt die gewählten Beträge
        unsicher -= {"kraftstoff_preis", "waesche_preis", "posten", "summe"}
    bestaetigt = literpreis_bestaetigt(daten)
    if bestaetigt:
        unsicher -= {"menge", "kraftstoff_preis"}
    if rest is not None and ((rest > 0.02 and bestaetigt) or (rest < -0.02 and _summe_ist_teilsumme(daten))):
        rest = None  # Shop-Rest bzw. Teilsumme: nur im Prüfprotokoll
    # Preis = Endsumme vom Beleg: unsicher, wenn die Summe unsicher ist; ohne Summe, wenn eine Position unsicher ist
    preis_unsicher = "summe" in unsicher if daten.summe is not None and gesamtbetrag(daten) == daten.summe \
        else bool(unsicher & {"kraftstoff_preis", "waesche_preis"})
    aus = []
    for i, z in enumerate(zeilen):
        gruende = list(beleg)
        if z.zusatz:  # Zusatzzeile: nur Gründe, die den ganzen Beleg betreffen (Endziffer, Datum)
            pass
        elif z.liter is None:
            gruende.append("Position unklar, nur Summe erkannt" if z.preis else "Position und Betrag fehlen")
        else:
            if not isinstance(z.liter, str) and "menge" in unsicher:
                gruende.append("Liter unsicher")
            if z.preis is None:
                gruende.append("Preis fehlt")
            elif preis_unsicher:
                gruende.append("Preis unsicher")
            if "posten" in unsicher:
                gruende.append("Zusatzposition unsicher")
            if isinstance(z.liter, str):
                pass
            elif z.kilometerstand is None:
                if not daten.tankkarte:
                    gruende.append("Handschrift/km fehlt oder unleserlich")
            elif "kilometerstand" in unsicher:
                gruende.append("Handschrift/km unsicher")
        if i == 0 and z.liter is not None and not z.zusatz and rest is not None and abs(rest) > 0.02:
            gruende.append(f"{_eur(rest)} keiner Position zugeordnet" if rest > 0
                           else "Positionen übersteigen die Summe")
        if gruende and km_ergaenzt:
            gruende.append("Endziffer über KM-Verlauf ergänzt")
        if gruende:
            ref = z.quelle.replace(" | ", ", ")
            z = replace(z, pruefhinweis=f"* Bitte prüfen/vervollständigen: {', '.join(gruende)} ({ref})")
        aus.append(z)
    return aus


def _kurz(d: bc.BelegDaten) -> str:
    teile = [f"Endziffer {d.fahrzeug.endziffer if d.fahrzeug else '?'}",
             f"Datum {d.datum.strftime('%d.%m.%Y') if d.datum else '?'}"]
    if d.menge is not None:
        teile.append(f"{d.menge:.2f} {'kg' if d.einheit == 'kg' else 'l'} / {_eur(d.kraftstoff_preis)}")
    if d.hat_waesche:
        teile.append(f"Wäsche {_eur(d.waesche_preis)}")
    teile += [f"{art} {_eur(preis)}" for art, preis in d.posten]
    if d.summe is not None:
        teile.append(f"Summe {_eur(d.summe)}")
    teile.append(f"km {d.kilometerstand if d.kilometerstand is not None else '-'}")
    return ", ".join(teile)


def _eur(v) -> str:
    return "?" if v is None else f"{v:.2f} €".replace(".", ",")


def _zeile_text(z: Zeile, hinweis: bool = False) -> str:
    liter = "?" if z.liter is None else z.liter if isinstance(z.liter, str) else f"{z.liter:.2f}".replace(".", ",")
    text = (f"{'?' if z.endziffer in (None, '') else z.endziffer} | "
            f"{z.datum.strftime('%d.%m.%Y') if z.datum else '?'} | {liter} | {_eur(z.preis)} | "
            f"{z.kilometerstand if z.kilometerstand is not None else ''}")
    return text + (f" | {z.pruefhinweis}" if hinweis and z.pruefhinweis else "")


def _schreibe_pruefung(e: Ergebnis, vorlage: Path, ordner: Path, ki: ki_anbieter.KiEinstellung):
    lines = [
        f"Prüfprotokoll Tankbelege – {datetime.now():%d.%m.%Y %H:%M}",
        f"Vorlage:      {vorlage}",
        f"Belege:       {ordner}",
        f"Ergebnis:     {e.ziel}" + ("  (an bestehende Datei angehängt)" if e.angehaengt else ""),
        f"KI:           {ki.beschreibung()}",
        "",
        "Zusammenfassung:",
        *[f"  {z}" for z in e.zusammenfassung()],
        "",
        "Neue Zeilen (Reiter, Zeile | Endziffer | Datum | Liter | Preis | Kilometerstand | Quelle):",
    ]
    lines += [f"  {ort_text(n)} | {_zeile_text(z)} | {z.quelle}" + (f" | {z.pruefhinweis}" if z.pruefhinweis else "")
              for n, z in e.zeilen] or ["  (keine)"]
    lines += ["", "Hinweise und Fehler:"]
    lines += [f"  - {h}" for h in e.hinweise] or ["  (keine)"]
    text = "\n".join(lines) + "\n"
    if e.angehaengt and e.pruefung.exists():
        with e.pruefung.open("a", encoding="utf-8") as f:
            f.write("\n" + "=" * 60 + "\n" + text)
    else:
        e.pruefung.write_text(text, encoding="utf-8-sig")
