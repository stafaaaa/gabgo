"""Texterkennung und Auswertung gescannter Tankbelege."""
from __future__ import annotations

import io
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pymupdf
from PIL import Image, ImageFilter, ImageOps

TESSERACT_WINDOWS = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3.2:latest"
BELEG_ENDUNGEN = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
MIN_TEXTLAYER_ZEICHEN = 40

AMOUNT = r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+,\d{2}|\d+[.,]\d{2})(?![\d])"
FUEL_WORDS = re.compile(
    r"super|diesel|benzin|e\s?10\b|\be\s?5\b|euro\s?95|v-?power|ultimate|excellium|"
    r"premium|kraftstoff|autogas|\blpg\b|\bcng\b|erdgas|\bhvo\b|bleifrei|bio-?\s?methan|"
    r"\bgas\b|[hl]-gas|fl[üu]e?ssiggas",
    re.I,
)
# Gas-Kraftstoffe: steht auf dem Bon auch Sprit, zählt nur die Sprit-Menge (Gas wird eine Position)
GAS_WORDS = re.compile(r"\bcng\b|erdgas|bio-?\s?methan|[hl]-gas|\bgas\b|autogas|\blpg\b|fl[üu]e?ssiggas", re.I)
ERDGAS = "Erdgas"
ADBLUE = re.compile(r"ad\s?blue|\bdef\b|harnstoff", re.I)
WASH_WORDS = re.compile(r"w[äa]e?sche|wasch|\bwash|glanz|pflegeprogramm", re.I)
WAESCHE = "Wäsche"
# Bezahlte Positionen außer Kraftstoff; Reihenfolge: spezifische Begriffe zuerst ("Scheibenwaschmittel").
POSTEN_ARTEN = [
    ("Wischwasser", re.compile(r"wisch\s*wasser|scheiben\s*-?\s*(?:reinig|klar|frost|wasch)|frostschutz|"
                               r"screen\s?wash", re.I)),
    (WAESCHE, WASH_WORDS),
    ("AdBlue", ADBLUE),
    ("Motoröl", re.compile(r"motor\s*-?\s*[öo]e?l|\b[öo]e?l\b|\b\d{1,2}w-?\d{2}\b", re.I)),
    ("Pflege", re.compile(r"pflege|reinig|staubsaug|\bsauger\b|politur|cockpit", re.I)),
    ("Zubehör", re.compile(r"zubeh[öo]r|scheibenwischer|wischerbl|enteiser|eiskratzer|gl[üu]hlampe|"
                           r"leuchtmittel", re.I)),
]
KEIN_POSTEN = re.compile(r"rabatt|gutschein|bonus|payback|punkte|storno|mwst|\bust\b|netto|steuer|pfand", re.I)
RABATT_WORDS = re.compile(r"rabatt|nachlass|gutschein|bonus|ersparnis|discount", re.I)
"""Zeilen, die den Kraftstoffbetrag gegenüber Liter x Literpreis verändern."""
PFAND_WORDS = re.compile(r"pfand", re.I)
TOTAL_WORDS = re.compile(r"\bsumme\b|gesamt|zu zahlen|\bbetrag\b|\btotal\b", re.I)
NETTO_WORDS = re.compile(r"netto|\bnet\b|^(?!.*\b(?:(?:inkl|incl)\w*\.?\s*(?:\d+(?:[.,]\d+)?\s*%\s*)?(?:mwst|ust|steuer|vat)|brutto\b))"
                         r"(?=.*(?:mwst|\bust\b|steuer|\bvat\b))", re.I)
"""Keine Endsumme: Netto- und Steuerzeilen, aber nicht „Gesamt inkl. MwSt.“ / „Brutto“."""
KM_WORDS = re.compile(r"kilometer\s*-?\s*stand|km\s*[-.]?\s*stand|kilometer|\bkm\s*[:=]", re.I)
PLATE_WORDS = re.compile(r"kennz|kfz|fahrzeug|\bkz\b", re.I)
PLATE_ANYWHERE = re.compile(
    r"\b[GC6][EF€]\s*[-.\s]\s*[EL][LEI1|][O0o]?\s*[-.\s]?\s*([1-9IlSBZ|][0-9OoIlSBZ|]{0,3}[ \t]?[A-Z€£0-9]?)\b"
)
UNIT_PRICE = re.compile(
    r"(\d[.,]\d{3})\s*(?:€|EUR|E|e|«|&|£)?\s*/\s*(?:liter|ltr|kg|l\b|[1\]|i](?![\d.,]))", re.I
)
# Literangabe mit verlesenem "l" ("33,67 i", "33,67 |") – nur in einer Zeile mit Literpreis
QTY_OCR = re.compile(r"(?<![\d.,])(\d{1,3}[.,]\d{2})\s*[il1|\]](?![\d.,])")
QTY = re.compile(r"(?<![\d.,])(\d{1,3}[.,]\d{2,3})\s*(liter|ltr|l|kg)\b", re.I)
DATE = re.compile(r"(?<!\d)(\d{1,2})\s?[./-]\s?(\d{1,2})\s?[./-]\s?(\d{4}|\d{2})(?!\d)")
# Schrägstrich als "1", "l", "|" gelesen ("17109126 10:12"): nur vor einer Uhrzeit oder nach "Datum"
_SL = "/|\\Il1"
DATE_SLASH_OCR = re.compile(r"(?<![\w/.,])([0-9/|\\Il]{6,12})(?=\s+\d{1,2}[:.]\d{2}\b)"
                            r"|datum\s*:?\s*([0-9/|\\Il]{6,12})(?![\d/|\\Il])", re.I)
TANKKARTE = re.compile(
    r"tank\s*-?\s*karte|flotten\s*-?\s*karte|fleet\s*-?\s*card|card\s*fleet|fuel\s*card|\bdkv\b|\buta\b|routex|"
    r"euroshell|shell\s*card|aral\s*(?:card|fleet)|esso\s*card|total(?:energies)?\s*card|\bbp\s*(?:plus|card)|"
    r"\bjet\s*card|star\s*card|avia\s*card|westfalen\s*card|logpay|eni\s*card|agip\s*card", re.I)
# "Wir akzeptieren DKV, UTA …" ist keine Zahlung mit Tankkarte
TANKKARTE_WERBUNG = re.compile(r"akzeptieren|akzeptierte\s+karten|(?:werden|wird)\s+(?:hier\s+)?akzeptiert|we\s+accept|accepted\s+(?:here|cards)|willkommen|"
                               r"welcome|wir\s+nehmen|zahlungsm[öo]glich|erh[äa]ltlich|beantrag", re.I)

DIGIT_MAP = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1",
                           "!": "1", "S": "5", "s": "5", "$": "5", "B": "8", "Z": "2", "z": "2",
                           "G": "6", "b": "6", "T": "7", "A": "4"})
E_LIKE = set("EeF€£6B83CGc")


def to_float(text: str) -> float:
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    return float(text)


def amounts(line: str) -> list[float]:
    return [to_float(m.group(1)) for m in re.finditer(AMOUNT, line)
            if not re.match(r"\s*(?:€|EUR|E)?\s*/", line[m.end():])]


def betraege(line: str) -> list[float]:
    """Euro-Beträge einer Zeile ohne Mengen (l/kg) und Stück-/Literpreise."""
    return [v for v, m in ((to_float(m.group(1)), m) for m in re.finditer(AMOUNT, line))
            if not re.match(r"\s*(?:€|EUR|E)?\s*/", line[m.end():])
            and not re.match(r"\s*(?:l|liter|ltr|kg)\b", line[m.end():], re.I)]


def posten_art(line: str) -> str | None:
    for art, rx in POSTEN_ARTEN:
        if rx.search(line):
            return art
    return None


PLATE_GENERIC = re.compile(r"\b([A-ZÄÖÜ]{1,3})[\s-]+([A-Z]{1,2})[\s-]*(\d{1,4}\s?[EH]?)\b")


@dataclass
class Fahrzeug:
    endziffer: object
    kennzeichen: str
    fahrer: str
    neu: bool = False  # vom Import in "Liste KfZ_Fahrer" ergänzt


class FahrzeugListe:
    def __init__(self, fahrzeuge: list[Fahrzeug], reserve: "FahrzeugListe | None" = None):
        self.fahrzeuge = fahrzeuge
        # Unbekannte Fahrzeuge anlegen statt Beleg verwerfen; reserve = Liste der festen Vorlage
        self.neu_erlaubt = False
        self.reserve = reserve
        self.neue: list[Fahrzeug] = []
        self.keys: dict[str, Fahrzeug] = {}
        for f in fahrzeuge:
            if f.endziffer not in (None, "", 0, "0"):  # leere Zeile "0" der Liste ist kein Fahrzeug
                self.keys.setdefault(self._norm(f.endziffer), f)
        for f in fahrzeuge:
            if f.endziffer in (None, "", 0, "0"):
                continue
            tail = str(f.kennzeichen or "").split()
            if tail:
                self.keys.setdefault(self._norm(tail[-1]), f)

    @staticmethod
    def _norm(value) -> str:
        return re.sub(r"\s", "", str(value)).upper()

    def eintrag_schluessel(self, key: tuple) -> tuple:
        """Duplikat-Schlüssel: Endziffern desselben Kennzeichens (z. B. 390 und 390E) gelten als ein Fahrzeug."""
        fz = self.keys.get(self._norm(key[0]))
        kz = self._norm(fz.kennzeichen) if fz and fz.kennzeichen else ""
        return (kz or self._norm(key[0]),) + tuple(key[1:])

    def _variants(self, token: str) -> list[str]:
        token = token.replace(" ", "")
        if not token:
            return []
        digits = token.translate(DIGIT_MAP).upper()
        with_e = digits[:-1] + "E" if token[-1] in E_LIKE else None
        if token[-1].isalpha() or token[-1] in "€£":
            order = [with_e, token.upper(), digits]
        else:
            order = [digits, with_e]
        out = []
        for v in order:
            if v and v not in out:
                out.append(v)
        return out

    def _neu_anlegen(self, cand: str, text: str) -> Fahrzeug | None:
        """Fahrzeug, das nicht in der Liste steht: aus der festen Vorlage übernehmen oder sauber gelesen neu anlegen."""
        vorlage, _ = self.reserve.match_token(cand, fuzzy=False) if self.reserve else (None, None)
        t = re.sub(r"\s", "", cand).upper().replace("€", "E").replace("£", "E")
        if vorlage is None and not re.fullmatch(r"\d{2,4}[EH]?", t):
            return None
        if vorlage is not None:
            fz = Fahrzeug(vorlage.endziffer, vorlage.kennzeichen, vorlage.fahrer, neu=True)
        else:
            fz = Fahrzeug(int(t) if t.isdigit() else t, _kennzeichen_zu(t, text), "Neu", neu=True)
        key = self._norm(fz.endziffer)
        if key in self.keys:
            return self.keys[key]
        self.fahrzeuge.append(fz)
        self.keys[key] = fz
        self.neue.append(fz)
        return fz

    def match_token(self, token: str, fuzzy: bool = True):
        """Liefert (Fahrzeug, Hinweis) oder (None, None)."""
        variants = self._variants(token)
        for v in variants:
            if v in self.keys:
                note = None if v == token.upper() else f"OCR-Korrektur '{token}' -> '{self.keys[v].endziffer}'"
                return self.keys[v], note
        if not fuzzy:
            return None, None
        best, best_d, tie = None, 99, False
        for v in variants:
            if len(v) < 3:
                continue
            for k, f in self.keys.items():
                d = _levenshtein(v, k)
                if d < best_d:
                    best, best_d, tie = f, d, False
                elif d == best_d and f is not best:
                    tie = True
        if best is not None and best_d == 1 and not tie:
            return best, f"unsichere Zuordnung '{token}' -> '{best.endziffer}' (ähnlichste Endziffer)"
        return None, None

    def find_in_text(self, text: str):
        """Sucht das Kennzeichen im Belegtext. Liefert (Fahrzeug, Rohwert, Hinweis)."""
        text = re.sub(r"(kennzeichen)(?=[A-Z0-9])", r"\1 ", text, flags=re.I)  # "KFZ-KennzeichenGE EL 1031"
        candidates: list[str] = []
        alternativen: dict[str, str] = {}
        for line in text.splitlines():
            m = PLATE_WORDS.search(line)
            if not m:
                continue
            rest = line[m.end():]
            rest = re.sub(r"^[\w-]*?(z?eichen|nummer|nr\.?)\b", "", rest, flags=re.I)
            tokens = re.findall(r"[A-Za-z0-9€£|$!]+", rest)
            while tokens and tokens[0].isalpha() and len(tokens[0]) <= 3 and tokens[0].upper() == tokens[0]:
                tokens.pop(0)
            if tokens:
                nach = tokens[1] if len(tokens) > 1 and len(tokens[1]) == 1 else ""
                if nach.isalpha() or nach in ("€", "£"):
                    candidates.append(tokens[0] + nach)
                elif nach in E_LIKE:  # Ziffer: verlesenes E oder z. B. Zapfsäulennummer
                    alternativen[tokens[0]] = tokens[0] + "E"
                candidates.append(tokens[0])
        candidates += [re.sub(r"\s+", " ", m.group(1)) for m in PLATE_ANYWHERE.finditer(text)]
        for fuzzy in (False, True):
            if fuzzy and self.neu_erlaubt:
                for cand in candidates:
                    fz = self._neu_anlegen(cand, text)
                    if fz:
                        return fz, cand, None
            for cand in candidates:
                fz, note = self.match_token(cand, fuzzy)
                if fz:
                    alt = self.keys.get(alternativen.get(cand, ""))
                    if alt is not None and alt is not fz:
                        note = ((note + "; ") if note else "") + (
                            f"unsicher: Kennzeichen könnte auch '{alt.endziffer}' sein (statt '{fz.endziffer}')")
                    return fz, cand, note
        return None, (candidates[0] if candidates else None), None


def _kennzeichen_zu(endziffer: str, text: str) -> str:
    for m in PLATE_ANYWHERE.finditer(text):
        if re.sub(r"\s", "", m.group(1)).upper().replace("€", "E") == endziffer:
            mitte = re.match(r"[GC6][EF€]\s*[-.\s]\s*([EL])", m.group(0)).group(1)
            return f"GE {'EL' if mitte == 'E' else 'LE'} {endziffer}"
    for m in PLATE_GENERIC.finditer(text.upper()):
        if m.group(3).replace(" ", "") == endziffer:
            return f"{m.group(1)} {m.group(2)} {endziffer}"
    return ""


def _levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


@dataclass
class BelegDaten:
    fahrzeug: Fahrzeug | None = None
    kennzeichen_roh: str | None = None
    datum: date | None = None
    menge: float | None = None
    einheit: str | None = None
    kraftstoff_preis: float | None = None
    waesche_preis: float | None = None
    kilometerstand: int | None = None
    summe: float | None = None
    gas_menge: float | None = None  # Erdgas-Menge (kg) neben Sprit auf demselben Bon
    posten: tuple = ()  # ((Art, Betrag), ...) z. B. ("AdBlue", 8.99) – alles außer Kraftstoff und Wäsche
    tankkarte: bool = False  # mit Tankkarte bezahlt: fehlende km/Endziffer sind dann normal
    hinweise: list[str] = field(default_factory=list)
    preis_abgeleitet: bool = False
    preis_berechnet: bool = False  # Kraftstoffpreis = Liter x Literpreis, nicht vom Beleg gelesen
    positionen: tuple = ()  # ((Feld, Wert, (x0, y0, x1, y1) 0–1 im Seitenbild), ...) aus der Vision-KI

    FELDER = ("fahrzeug", "datum", "menge", "einheit", "kraftstoff_preis", "waesche_preis",
              "kilometerstand", "summe", "posten")

    @property
    def hat_kraftstoff(self) -> bool:
        return self.menge is not None

    @property
    def hat_waesche(self) -> bool:
        return self.waesche_preis is not None and self.waesche_preis > 0

    def erfasst(self) -> float:
        """Summe aller als Zeile erfassten Beträge."""
        return round((self.kraftstoff_preis or 0) + (self.waesche_preis if self.hat_waesche else 0)
                     + sum(p for _, p in self.posten), 2)

    def rest(self) -> float | None:
        """Betrag laut Summe, der keiner Zeile zugeordnet ist (None = keine Summe erkannt)."""
        return None if self.summe is None else round(self.summe - self.erfasst(), 2)

    def fehlende_pflichtfelder(self) -> list[str]:
        fehlt = []
        if self.fahrzeug is None:
            fehlt.append("Endziffer/Kennzeichen")
        if self.datum is None:
            fehlt.append("Datum")
        if not self.hat_kraftstoff and not self.hat_waesche and not self.posten:
            fehlt.append("Kraftstoff, Wäsche oder sonstiger Posten")
        if self.hat_kraftstoff and self.kraftstoff_preis is None:
            fehlt.append("Kraftstoffpreis")
        return fehlt


def _slash_lesarten(roh: str) -> list[tuple[str, str, str]]:
    """Alle Zerlegungen TT<sep>MM<sep>JJ(JJ) eines Tokens mit von der OCR verlesenen Schrägstrichen."""
    out = []
    for s1 in (1, 2):
        for s2 in (1, 2):
            for jl in (2, 4):
                if 4 + s1 + s2 + jl != len(roh):
                    continue
                d, sep1, mo = roh[:2], roh[2:2 + s1], roh[2 + s1:4 + s1]
                sep2, y = roh[4 + s1:4 + s1 + s2], roh[4 + s1 + s2:]
                if (d + mo + y).isdigit() and all(c in _SL for c in (sep1 + sep2).replace("L", "l").replace("i", "I")):
                    out.append((d, mo, y))
    return out


def _gueltig(g) -> date | None:
    d, mo, y = int(g[0]), int(g[1]), int(g[2])
    if y < 100:
        y += 2000
    if not (2000 <= y <= date.today().year + 1):
        return None
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def parse_date(text: str) -> date | None:
    """Datum TT.MM.JJJJ, TT/MM/JJ, TT-MM-JJJJ usw.; auch mit von der OCR verlesenem Schrägstrich."""
    treffer = [m.groups() for m in DATE.finditer(text)]
    for m in DATE_SLASH_OCR.finditer(text):
        lesarten = _slash_lesarten(m.group(1) or m.group(2))
        if len({_gueltig(g) for g in lesarten} - {None}) == 1:  # mehrdeutige Lesarten: lieber kein Datum
            treffer += lesarten
    for g in treffer:
        if d := _gueltig(g):
            return d
    return None


def _tankkarte(lines: list[str]) -> bool:
    """Mit Tankkarte bezahlt? Auch über einen Zeilenumbruch ("Shell" / "Card"), Werbezeilen zählen nicht."""
    for i, l in enumerate(lines):
        for t in (l, " ".join(lines[i:i + 2])):
            if TANKKARTE.search(t) and not TANKKARTE_WERBUNG.search(t):
                return True
    return False


def _pfand_betrag(lines: list[str]) -> float:
    """Summe der Pfandzeilen (ohne Endsummenzeilen wie „Gesamt inkl. Pfand“); Rückgaben zählen negativ."""
    betrag = 0.0
    for l in lines:
        if not PFAND_WORDS.search(l) or TOTAL_WORDS.search(l) or not amounts(l):
            continue
        rueck = re.search(r"r[üu]ck|return|gutschrift|-\s*\d+[,.]\d{2}(?!\d)|\d[,.]\d{2}\s*-(?!\d)", l, re.I)
        betrag += -amounts(l)[-1] if rueck else amounts(l)[-1]
    return round(betrag, 2)


def parse_text(text: str, fahrzeuge: FahrzeugListe) -> BelegDaten:
    daten = BelegDaten()
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    daten.fahrzeug, daten.kennzeichen_roh, note = fahrzeuge.find_in_text(text)
    if note:
        daten.hinweise.append(note)
    daten.datum = parse_date(text)
    daten.tankkarte = _tankkarte(lines)

    summen, benutzt = _posten(lines)
    daten.waesche_preis = summen.pop(WAESCHE, None)
    daten.posten = tuple(summen.items())

    def sonstiger_posten(zeile: str) -> bool:
        art = posten_art(zeile)
        return art is not None and art != WAESCHE and not _ist_kraftstoffzeile(zeile, art)

    fuel_lines = []
    for i, line in enumerate(lines):
        # Zeile nach Zusatzartikel: Stückpreis oder Gebindegröße ohne Betrag gehört zum Artikel
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        menge_vor_kraftstoff = FUEL_WORDS.search(nxt) and not QTY.search(nxt)
        zum_posten = (UNIT_PRICE.search(line) and not QTY.search(line)) or (
            not betraege(line) and not menge_vor_kraftstoff)
        if (i in benutzt and not WASH_WORDS.search(line)) or sonstiger_posten(line) or (
                i and sonstiger_posten(lines[i - 1]) and zum_posten and not FUEL_WORDS.search(line)):
            continue
        fuel_lines.append(line)

    gas_zeilen = _gas_zeilen(fuel_lines)
    mengen = []  # (Menge, Einheit, Gas?)
    for i, line in enumerate(fuel_lines):
        ocr_l = (UNIT_PRICE.search(line) or re.match(r"\W*Zp\b", line, re.I)) and not QTY.search(line) \
            and QTY_OCR.search(UNIT_PRICE.sub("", line))
        if WASH_WORDS.search(line) or UNIT_PRICE.search(line) and not QTY.search(line) and not ocr_l:
            continue
        if ocr_l:
            value = to_float(ocr_l.group(1))
            if 0.3 <= value <= 1500:
                mengen.append((value, "l", i in gas_zeilen))
            continue
        for m in QTY.finditer(line):
            value = to_float(m.group(1))
            if 0.3 <= value <= 1500:
                mengen.append((value, "kg" if m.group(2).lower() == "kg" else "l", i in gas_zeilen))
                break
    sprit = [m for m in mengen if not m[2]]
    if mengen:
        daten.menge, daten.einheit, _ = (sprit or mengen)[0]
    if sprit and len(sprit) < len(mengen):  # Sprit + Erdgas: Liter-Spalte nur Sprit, Erdgas als Position
        daten.gas_menge = next(m[0] for m in mengen if m[2])
        gas_texte = [fuel_lines[i] for i in sorted(gas_zeilen)]
        fuel_lines = [z for i, z in enumerate(fuel_lines) if i not in gas_zeilen]
        gas_preis = next((v for z in reversed(gas_texte) for v in reversed(betraege(z)) if v > 0), None)
        if gas_preis is None:  # Betrag allein in der Zeile unter der Erdgas-Menge
            j = max((lines.index(z) for z in gas_texte if z in lines), default=-1)
            naechste = lines[j + 1] if 0 <= j < len(lines) - 1 else ""
            endsummen = {v for z in lines if TOTAL_WORDS.search(z) and not NETTO_WORDS.search(z) for v in amounts(z)}
            if betraege(naechste) and (not endsummen or betraege(naechste)[-1] < max(endsummen)) and not re.search(
                    r"[a-zäöüß]{3,}", re.sub(r"eur|€", "", naechste, flags=re.I), re.I):
                gas_preis = betraege(naechste)[-1]
                gas_texte.append(naechste)
            elif not endsummen:  # mit Endsumme stimmt der Excel-Preis auch ohne Erdgas-Betrag
                daten.hinweise.append("OCR unsicher bei posten: Erdgas-Betrag nicht erkannt")
        if gas_preis is not None:
            daten.posten += ((ERDGAS, gas_preis),)
        lines = [z for z in lines if z not in gas_texte]

    unit_price = None
    m = UNIT_PRICE.search("\n".join(fuel_lines))
    if m:
        unit_price = to_float(m.group(1))

    for line in lines:
        if TOTAL_WORDS.search(line) and not NETTO_WORDS.search(line):
            vals = amounts(line)
            if vals:
                daten.summe = vals[-1]
                break

    rabatt = any(RABATT_WORDS.search(l) and any(amounts(l)) for l in lines)
    pfand_betrag = _pfand_betrag(lines)
    pfand = pfand_betrag != 0
    if daten.menge is not None:
        all_amounts = [a for l in lines for a in amounts(l)]
        price = None
        if unit_price:
            calc = round(daten.menge * unit_price, 2)
            price = next((a for a in all_amounts if abs(a - calc) <= 0.02), None)
        if price is None:
            for line in lines:
                if FUEL_WORDS.search(line) and not WASH_WORDS.search(line):
                    vals = [v for v in amounts(line) if v != daten.menge]
                    if vals:
                        price = vals[-1]
                        calc = round(daten.menge * unit_price, 2) if unit_price else None
                        passt_summe = daten.summe is not None and abs(
                            daten.summe - pfand_betrag - (daten.waesche_preis or 0) - sum(p for _, p in daten.posten) - price) <= 0.02
                        if calc and not rabatt and not passt_summe and _eine_ziffer_anders(price, calc):  # z. B. 56,30 statt 66,30 gelesen
                            daten.hinweise.append(f"OCR-Korrektur Kraftstoffpreis {_fmt(price)} -> {_fmt(calc)} "
                                                  f"(Liter x Literpreis)")
                            price = calc
                        break
        if price is None and daten.summe is not None:
            price = round(daten.summe - pfand_betrag - (daten.waesche_preis or 0) - sum(p for _, p in daten.posten), 2)
            daten.hinweise.append("Kraftstoffpreis aus Summe abgeleitet")
            daten.preis_abgeleitet = True
        if price is None and unit_price:
            price = round(daten.menge * unit_price, 2)
            daten.hinweise.append("Kraftstoffpreis aus Liter x Literpreis berechnet")
            daten.preis_berechnet = True
        if unit_price and price and not rabatt and abs(daten.menge * unit_price - price) > 0.02:
            q = round(price / unit_price, 2)  # Literzahl verlesen, z. B. 51,71 statt 61,71
            if abs(q * unit_price - price) <= 0.01 and (_eine_ziffer_anders(daten.menge, q)
                                                       or f"{q:.2f}".endswith(f"{daten.menge:.2f}")):
                daten.hinweise.append(f"OCR-Korrektur Liter {_fmt(daten.menge)} -> {_fmt(q)} (Betrag / Literpreis)")
                daten.menge = q
        daten.kraftstoff_preis = price

    for line in lines:
        m = KM_WORDS.search(line)
        if not m:
            continue
        km = re.search(r"(\d[\d.\s]{0,9}\d)", line[m.end():])
        if km:
            value = int(re.sub(r"\D", "", km.group(1)))
            if 1 <= value <= 3_000_000:
                daten.kilometerstand = value
                break
    if not rabatt and not pfand:
        _summe_abgleichen(daten, unit_price)
    return daten


def _eine_ziffer_anders(a: float, b: float) -> bool:
    """Typischer OCR-Lesefehler: die Beträge unterscheiden sich in genau einer Ziffer (5/6, 6/9, 3/8 …)."""
    x, y = f"{a:.2f}", f"{b:.2f}"
    return len(x) == len(y) and sum(c != d for c, d in zip(x, y)) == 1


def _summe_abgleichen(daten: BelegDaten, unit_price: float | None) -> None:
    """Passt genau ein Betrag mit einer verlesenen Nachkommaziffer nicht zur Endsumme, wird er korrigiert."""
    rest = daten.rest()
    if rest is None or not 0.005 < abs(rest) < 1 or daten.preis_abgeleitet:  # nur verlesene Cent/Zehntel
        return
    kandidaten = []
    if daten.hat_waesche:
        kandidaten.append(("waesche", WAESCHE, daten.waesche_preis))
    kandidaten += [("posten", art, p) for art, p in daten.posten]
    bestaetigt = unit_price and daten.menge and daten.kraftstoff_preis is not None and \
        abs(daten.menge * unit_price - daten.kraftstoff_preis) <= 0.02
    if daten.kraftstoff_preis is not None and not bestaetigt:
        kandidaten.append(("kraftstoff", "Kraftstoff", daten.kraftstoff_preis))
    passend = [k for k in kandidaten if round(k[2] + rest, 2) > 0 and _eine_ziffer_anders(k[2], round(k[2] + rest, 2))]
    if len(passend) != 1:
        return
    feld, art, alt = passend[0]
    neu = round(alt + rest, 2)
    if feld == "waesche":
        daten.waesche_preis = neu
    elif feld == "kraftstoff":
        daten.kraftstoff_preis = neu
    else:
        daten.posten = tuple((a, neu if a == art else p) for a, p in daten.posten)
    daten.hinweise.append(f"OCR-Korrektur {art} {_fmt(alt)} -> {_fmt(neu)} (Endsumme {_fmt(daten.summe)})")


def _gas_zeilen(fuel_lines: list[str]) -> set[int]:
    """Zeilen eines Gas-Kraftstoffs: mit Gas-Wort oder kg-Menge, auch die Mengenzeile direkt unter "Erdgas H"."""
    gas = set()
    for i, line in enumerate(fuel_lines):
        m = QTY.search(line)
        if GAS_WORDS.search(line) or (m and m.group(2).lower() == "kg"):
            gas.add(i)
        elif i - 1 in gas and m and not FUEL_WORDS.search(line) and not QTY.search(fuel_lines[i - 1]):
            gas.add(i)
    return gas


def _ist_kraftstoffzeile(line: str, art: str | None) -> bool:
    """Kraftstoffzeile mit Menge, die nur nebenbei ein Postenwort enthält ("Super E10 Pflegeformel")."""
    return art not in ("AdBlue", "Motoröl", "Wischwasser") and bool(FUEL_WORDS.search(line) and QTY.search(line))


def _posten(lines: list[str]) -> tuple[dict[str, float], set[int]]:
    """Bezahlte Positionen außer Kraftstoff: {Art: Betrag} und die dafür gelesenen Zeilen."""
    gesehen: dict[str, list[tuple[float, set[str]]]] = {}
    benutzt: set[int] = set()
    for i, line in enumerate(lines):
        art = posten_art(line)
        if not art or i in benutzt or KEIN_POSTEN.search(line) or TOTAL_WORDS.search(line):
            continue
        if (art == WAESCHE and QTY.search(line)) or _ist_kraftstoffzeile(line, art):
            continue
        alle = betraege(line)
        vals = [v for v in alle if v > 0]
        zeilen = {i}
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if (not alle and nxt and not posten_art(nxt) and not TOTAL_WORDS.search(nxt)
                and not FUEL_WORDS.search(nxt) and not KEIN_POSTEN.search(nxt)):
            # Werbung ("Autowäsche geöffnet", "Wäsche ab 9,99 €/St") ist keine gekaufte Wäsche
            if art != WAESCHE or not (re.search(r"/\s*st", nxt, re.I) or QTY.search(nxt) or UNIT_PRICE.search(nxt)):
                vals = [v for v in betraege(nxt) if v > 0]
                zeilen.add(i + 1)
        if vals:
            # Viele Bons listen eine Position zweimal (Kopf + Artikelzeile): gleicher Betrag zählt einmal
            # gleicher Betrag zählt nur einmal, wenn auch das Produktwort gleich ist
            # ("Wash Glanzwäsche € 11,49" / "0082 Glanzwäsche 11,49"), nicht bei Innenreinigung + Staubsauger
            woerter = set()
            for z in zeilen:
                for text in (lines[z].lower(), lines[z].lower().replace("-", "")):  # "5W-30" = "5W30"
                    ws = [w for w in re.findall(r"[^\W_]+", text) if not w.isdigit()]
                    woerter |= {w for w in ws if len(w) >= 4} | {a + b for a, b in zip(ws, ws[1:])}  # "Ad Blue"
            liste = gesehen.setdefault(art, [])
            if not any(v == vals[-1] and w & woerter for v, w in liste):
                liste.append((vals[-1], woerter))
            benutzt |= zeilen
    return {art: round(sum(v for v, _ in werte), 2) for art, werte in gesehen.items()}, benutzt


def combine(results: list[BelegDaten]) -> BelegDaten:
    """Mehrheitsentscheid pro Feld über mehrere OCR-Durchläufe."""
    out = BelegDaten()
    for name in BelegDaten.FELDER:
        values = [getattr(r, name) for r in results if getattr(r, name) is not None]
        if not values:
            continue
        keyed = [id(v) if isinstance(v, Fahrzeug) else v for v in values]
        counts = Counter(keyed)
        best_key = max(counts, key=lambda k: (counts[k], -keyed.index(k)))
        setattr(out, name, values[keyed.index(best_key)])
        if len(counts) > 1 and name not in ("einheit",):
            shown = ", ".join(sorted({_fmt(v) for v in values}))
            out.hinweise.append(f"OCR unsicher bei {name}: gelesen {shown} -> {_fmt(getattr(out, name))} gewählt")
    gas = [r.gas_menge for r in results if r.gas_menge is not None]
    out.gas_menge = max(gas, key=lambda v: (gas.count(v), -gas.index(v))) if gas else None
    out.tankkarte = any(r.tankkarte for r in results)
    gleich = [r for r in results if r.kraftstoff_preis is not None and r.kraftstoff_preis == out.kraftstoff_preis]
    out.preis_abgeleitet = bool(gleich) and all(r.preis_abgeleitet for r in gleich)
    out.preis_berechnet = bool(gleich) and all(r.preis_berechnet for r in gleich)
    roh = [r.kennzeichen_roh for r in results if r.kennzeichen_roh]
    out.kennzeichen_roh = roh[0] if roh else None
    for r in results:
        if r.fahrzeug is out.fahrzeug:
            for h in r.hinweise:
                if h not in out.hinweise and not h.startswith("Kraftstoffpreis"):
                    out.hinweise.append(h)
            break
    return out


def _fmt(v) -> str:
    if isinstance(v, Fahrzeug):
        return str(v.endziffer)
    if isinstance(v, date):
        return v.strftime("%d.%m.%Y")
    if isinstance(v, tuple):
        return " + ".join(f"{a} {p:.2f}" for a, p in v) or "keine"
    return str(v)


# ---------------------------------------------------------------- OCR

def configure_tesseract() -> str | None:
    import pytesseract
    mitgeliefert = Path(sys.executable).parent / "tesseract" / "tesseract.exe" if getattr(sys, "frozen", False) else None
    for cand in (os.environ.get("TESSERACT_CMD"), mitgeliefert, TESSERACT_WINDOWS, shutil.which("tesseract")):
        if cand and Path(cand).exists():
            pytesseract.pytesseract.tesseract_cmd = cand
            return cand
    return None


def tesseract_lang() -> str:
    import pytesseract
    try:
        langs = set(pytesseract.get_languages(config=""))
    except Exception:
        return "eng"
    return "deu" if "deu" in langs else "eng"


def _gray(img: Image.Image) -> Image.Image:
    return ImageOps.autocontrast(ImageOps.grayscale(img))


def _scale(img: Image.Image, factor: float) -> Image.Image:
    return img.resize((int(img.width * factor), int(img.height * factor)), Image.LANCZOS)


def ocr_varianten(img: Image.Image):
    """Vorverarbeitungen für schwache Thermopapier-Scans und normale Fotos."""
    g = _gray(img)
    if max(g.size) < 1500:
        g = _scale(g, 2)
    yield "kontrast", lambda: g.filter(ImageFilter.MinFilter(3))
    yield "schwelle", lambda: g.point(lambda p: 255 if p > 190 else 0)
    yield "vergroessert", lambda: _scale(g, 2).point(lambda p: 255 if p > 180 else 0)
    yield "original", lambda: g
    yield "vergroessert_weich", lambda: _scale(g, 2)


def _osd_rotation(img: Image.Image) -> int:
    import pytesseract
    try:
        osd = pytesseract.image_to_osd(_gray(img), config="--psm 0")
    except Exception:
        return 0
    angle = int(re.search(r"Rotate: (\d+)", osd).group(1))
    conf = float(re.search(r"Orientation confidence: ([\d.]+)", osd).group(1))
    return angle if conf >= 3 else 0


def ocr_image(img: Image.Image, fahrzeuge: FahrzeugListe, lang: str, max_runs: int = 5):
    import pytesseract
    img = ImageOps.exif_transpose(img).convert("RGB")
    results, texts = [], []
    variants = list(ocr_varianten(img))
    first = pytesseract.image_to_string(variants[0][1](), lang=lang, config="--psm 4")
    first_result = parse_text(first, fahrzeuge)
    if len(first_result.fehlende_pflichtfelder()) >= 3:
        angle = _osd_rotation(img)
        if angle:
            img = img.rotate(-angle, expand=True)
            variants = list(ocr_varianten(img))
            first = pytesseract.image_to_string(variants[0][1](), lang=lang, config="--psm 4")
            first_result = parse_text(first, fahrzeuge)
    texts.append(first)
    results.append(first_result)
    for _, make in variants[1:max_runs]:
        if _consistent(results):
            break
        text = pytesseract.image_to_string(make(), lang=lang, config="--psm 4")
        texts.append(text)
        results.append(parse_text(text, fahrzeuge))
    return results, texts


def _consistent(results: list[BelegDaten]) -> bool:
    complete = [r for r in results if not r.fehlende_pflichtfelder()]
    if len(complete) < 2:
        return False
    a, b = complete[:2]
    return all(getattr(a, n) == getattr(b, n) for n in BelegDaten.FELDER)


@dataclass
class BelegSeite:
    datei: Path
    seite: int
    image: Image.Image | None = None
    text: str | None = None
    fehler: str | None = None

    @property
    def name(self) -> str:
        return f"{self.datei.name} (Seite {self.seite})"

    @property
    def quelle(self) -> str:
        return f"{self.datei.name} | Seite {self.seite}"


def iter_belege(ordner: Path):
    files = sorted(p for p in Path(ordner).iterdir()
                   if p.is_file() and p.suffix.lower() in BELEG_ENDUNGEN)
    for path in files:
        seite = 0
        try:
            for beleg in _seiten(path):
                seite = beleg.seite
                yield beleg
        except Exception as exc:  # defekte Datei darf den Lauf nicht abbrechen
            yield BelegSeite(path, seite + 1, fehler=str(exc) or type(exc).__name__)


def _seiten(path: Path):
    if path.suffix.lower() == ".pdf":
        with pymupdf.open(path) as doc:
            for i in range(1, doc.page_count + 1):
                try:
                    page = doc[i - 1]
                    text = page.get_text()
                    if len(re.sub(r"\s", "", text)) >= MIN_TEXTLAYER_ZEICHEN:
                        beleg = BelegSeite(path, i, text=text)
                    else:
                        beleg = BelegSeite(path, i, image=_page_image(doc, page))
                except Exception as exc:  # defekte Seite: übrige Seiten trotzdem lesen
                    beleg = BelegSeite(path, i, fehler=str(exc) or type(exc).__name__)
                yield beleg
    else:
        with Image.open(path) as im:
            for i in range(getattr(im, "n_frames", 1)):
                try:
                    im.seek(i)
                    beleg = BelegSeite(path, i + 1, image=im.copy())
                except Exception as exc:
                    beleg = BelegSeite(path, i + 1, fehler=str(exc) or type(exc).__name__)
                yield beleg


def count_belege(ordner: Path) -> int:
    n = 0
    for path in Path(ordner).iterdir():
        if not path.is_file() or path.suffix.lower() not in BELEG_ENDUNGEN:
            continue
        try:
            if path.suffix.lower() == ".pdf":
                with pymupdf.open(path) as doc:
                    n += doc.page_count
            else:
                with Image.open(path) as im:
                    n += getattr(im, "n_frames", 1)
        except Exception:
            n += 1
    return n


def _page_image(doc, page) -> Image.Image:
    images = page.get_images(full=True)
    if len(images) == 1:
        info = doc.extract_image(images[0][0])
        img = Image.open(io.BytesIO(info["image"]))
        if img.width >= 1000 or img.height >= 1000:
            return img
    pix = page.get_pixmap(dpi=300)
    return Image.open(io.BytesIO(pix.tobytes("png")))


# ---------------------------------------------------------------- KI (Ollama, OpenRouter, ...)

POSTEN_NAMEN = [a for a, _ in POSTEN_ARTEN if a != WAESCHE] + [ERDGAS]


def ki_prompt(text: str | None, fahrzeuge: FahrzeugListe, mit_bild: bool) -> str:
    endziffern = ", ".join(str(f.endziffer) for f in fahrzeuge.fahrzeuge if f.endziffer not in (0, None))
    quelle = "das Bild eines deutschen Tankbelegs" if mit_bild else "den OCR-Text eines deutschen Tankbelegs"
    prompt = (
        f"Du liest {quelle}. Antworte NUR mit JSON mit den Schlüsseln "
        '"kennzeichen" (z. B. "GE EL 545E"), "datum" (TT.MM.JJJJ), "menge" (getankte Liter oder kg als Zahl, '
        'auch Gas wie CNG/LPG; stehen Sprit und Erdgas auf dem Beleg, nur die Sprit-Menge und Erdgas als posten), "einheit" ("l" oder "kg"), '
        '"kraftstoff_preis" (Einzelbetrag der Kraftstoff-Position in Euro, nie die Endsumme), '
        '"waesche_preis" (Einzelbetrag für Autowäsche/Pflege, sonst null), '
        f'"posten" (Liste weiterer bezahlter Fahrzeug-Positionen als {{"art": eine von {", ".join(POSTEN_NAMEN)}, '
        '"preis": Einzelbetrag in Euro, bei Erdgas zusätzlich "menge": kg als Zahl}, sonst []), '
        '"summe" (Gesamtbetrag), "kilometerstand" (ganze Zahl ohne führende Nullen oder null), '
        '"tankkarte" (true, wenn mit einer Tankkarte wie DKV, UTA, Shell Card, Aral Card bezahlt wurde, sonst false). '
        "Unbekannte Werte als null, keine 0-Beträge erfinden. "
        f"Bekannte Kennzeichen-Endziffern: {endziffern}."
    )
    if mit_bild:
        prompt += (' Zusätzlich "positionen": Objekt mit der Fundstelle jedes gelesenen Werts im Bild, Schlüssel '
                   'wie oben (kennzeichen, datum, menge, kraftstoff_preis, waesche_preis, kilometerstand), Wert '
                   '[x0, y0, x1, y1] als Anteil 0 bis 1 von Bildbreite und -höhe; unbekannte weglassen.')
    if mit_bild:
        prompt += (" Lies jeden Wert direkt aus dem Bild. Jede Position hat ihren eigenen Betrag in ihrer Zeile; "
                   "Mengen, Literpreise und Beträge nicht vertauschen und nichts aus anderen Zeilen berechnen.")
    if text:
        prompt += (f"\n\nOCR-Text (nur Hilfe, kann Fehler und vertauschte Zeilen enthalten):\n{text}" if mit_bild
                   else f"\n\nOCR-Text (kann Fehler enthalten):\n{text}")
    return prompt


def ollama_extract(text: str, fahrzeuge: FahrzeugListe, url: str = OLLAMA_URL,
                   model: str = OLLAMA_MODEL, timeout: int = 180) -> BelegDaten:
    import ki_anbieter
    return ki_anbieter.frage_ki(ki_anbieter.KiEinstellung("ollama", model, url=url, bild=False),
                                text, None, fahrzeuge, timeout)


def _num(value):
    if value in (None, "", "null"):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"\d+(?:[.,]\d+)?", str(value))
    return to_float(m.group(0)) if m else None


def _from_llm(data: dict, fahrzeuge: FahrzeugListe) -> BelegDaten:
    out = BelegDaten()
    kz = data.get("kennzeichen")
    if kz:
        out.fahrzeug, out.kennzeichen_roh, _ = fahrzeuge.find_in_text(f"Kennzeichen {kz}")
        if out.fahrzeug is None:
            out.fahrzeug, _ = fahrzeuge.match_token(str(kz).split()[-1])
    if data.get("datum"):
        out.datum = parse_date(str(data["datum"]))
    out.menge = _num(data.get("menge")) or None
    if out.menge is not None:
        out.einheit = "kg" if str(data.get("einheit", "")).lower().startswith("k") else "l"
    out.kraftstoff_preis = _num(data.get("kraftstoff_preis"))
    out.waesche_preis = _num(data.get("waesche_preis")) or None
    out.summe = _num(data.get("summe")) or None
    out.tankkarte = data.get("tankkarte") is True or str(data.get("tankkarte")).strip().lower() == "true"
    summen: dict[str, float] = {}
    for p in data.get("posten") or []:
        if not isinstance(p, dict):
            continue
        preis = _num(p.get("preis"))
        art = posten_art(str(p.get("art", ""))) or next(
            (a for a in POSTEN_NAMEN if a.lower() == str(p.get("art", "")).strip().lower()), None)
        if not preis or preis <= 0 or art is None:
            continue
        if art == ERDGAS and _num(p.get("menge")):
            out.gas_menge = round((out.gas_menge or 0) + _num(p.get("menge")), 3)
        if art == WAESCHE:
            out.waesche_preis = round((out.waesche_preis or 0) + preis, 2)
        else:
            summen[art] = round(summen.get(art, 0) + preis, 2)
    out.posten = tuple(summen.items())
    km = _num(data.get("kilometerstand"))
    out.kilometerstand = int(km) if km else None
    out.positionen = _ki_positionen(data.get("positionen"), out)
    return out


def _ki_positionen(pos, d: BelegDaten) -> tuple:
    """Fundstellen aus der KI-Antwort; nur gültige Rahmen, 0–1000-Angaben werden auf 0–1 umgerechnet."""
    if not isinstance(pos, dict):
        return ()
    felder = {"kennzeichen": ("endziffer", d.fahrzeug.endziffer if d.fahrzeug else None), "datum": ("datum", d.datum),
              "menge": ("liter", d.menge), "kraftstoff_preis": ("preis", d.kraftstoff_preis),
              "waesche_preis": ("preis", d.waesche_preis), "kilometerstand": ("km", d.kilometerstand)}
    aus = []
    for name, box in pos.items():
        if name not in felder or felder[name][1] is None or not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            box = [float(v) for v in box]
        except (TypeError, ValueError):
            continue
        if max(box) > 1 and max(box) <= 1000:
            box = [v / 1000 for v in box]
        x0, y0, x1, y1 = box
        if 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1:
            aus.append((*felder[name], (x0, y0, x1, y1)))
    return tuple(aus)


# ---------------------------------------------------------------- Ablauf je Beleg

def seitenbild(seite: BelegSeite) -> Image.Image | None:
    """Seitenbild für Vision-Modelle, bei PDFs mit Textschicht frisch gerendert."""
    if seite.image is not None or seite.datei.suffix.lower() != ".pdf":
        return seite.image
    try:
        with pymupdf.open(seite.datei) as doc:
            pix = doc[seite.seite - 1].get_pixmap(dpi=150)  # ganze Seite, nicht nur eingebettete Grafik
            return Image.open(io.BytesIO(pix.tobytes("png")))
    except Exception:
        return None


def _sicher(d: BelegDaten) -> bool:
    rest = d.rest()
    return (not d.fehlende_pflichtfelder() and (d.kilometerstand is not None or d.tankkarte)
            and rest is not None and abs(rest) <= 0.02 and not d.preis_berechnet
            and not any(h.startswith(("OCR unsicher", "unsichere Zuordnung")) for h in d.hinweise))


def _scan_bild(seite: BelegSeite) -> Image.Image | None:
    """Bild einer PDF-Seite mit Textschicht, wenn die Seite ein Scan ist (eingebettetes Bild)."""
    if seite.datei.suffix.lower() != ".pdf":
        return None
    try:
        with pymupdf.open(seite.datei) as doc:
            page = doc[seite.seite - 1]
            return _page_image(doc, page) if page.get_images() else None
    except Exception:
        return None


def _liter_passt(liter, preis) -> bool:
    """Liter x typischer Literpreis (1,35–2,55 €, dritte Nachkommastelle 9) ergibt den Preis."""
    if not liter or not preis or liter <= 0:
        return False
    basis = int(preis / liter * 100)
    return any(1.35 <= (c * 10 + 9) / 1000 <= 2.55 and abs(round(liter * (c * 10 + 9) / 1000, 2) - preis) <= 0.006
               for c in (basis - 1, basis, basis + 1))


GELD_FELDER = ("menge", "einheit", "kraftstoff_preis", "waesche_preis", "posten", "summe", "gas_menge")


def _mit_textschicht(schicht: BelegDaten, results: list[BelegDaten]) -> BelegDaten:
    """Textschicht und Tesseract zusammenführen: Beträge aus einem Durchlauf, dessen Positionen die Endsumme
    ergeben; Kennzeichen, Datum und km bevorzugt aus der Textschicht."""
    alle = [schicht] + results
    daten = combine(alle)
    stimmig = [r for r in alle if r.summe is not None and abs(r.rest() or 0) <= 0.02 and not r.preis_berechnet
               and (r.menge is not None or r.hat_waesche or r.posten)]
    if stimmig and abs(daten.rest() if daten.rest() is not None else 1) > 0.02:
        r = stimmig[0]
        for n in GELD_FELDER:
            setattr(daten, n, getattr(r, n))
        daten.preis_abgeleitet, daten.preis_berechnet = r.preis_abgeleitet, r.preis_berechnet
        daten.hinweise = [h for h in daten.hinweise if not h.startswith(("Kraftstoffpreis", *(
            f"OCR unsicher bei {n}:" for n in GELD_FELDER)))]
        daten.hinweise += [h for h in r.hinweise if h.startswith("OCR-Korrektur") and h not in daten.hinweise]
    if not _liter_passt(daten.menge, daten.kraftstoff_preis):
        r = next((r for r in alle if _liter_passt(r.menge, r.kraftstoff_preis) and r.kraftstoff_preis is not None
                  and not r.preis_berechnet), None)
        if r is not None and (daten.kraftstoff_preis is None or r.kraftstoff_preis == daten.kraftstoff_preis):
            daten.menge, daten.einheit, daten.kraftstoff_preis = r.menge, r.einheit, r.kraftstoff_preis
            daten.hinweise = [h for h in daten.hinweise if not h.startswith("OCR unsicher bei menge:")]
    for n in ("fahrzeug", "datum", "kilometerstand"):
        if getattr(schicht, n) is not None:
            setattr(daten, n, getattr(schicht, n))
            daten.hinweise = [h for h in daten.hinweise if not h.startswith(f"OCR unsicher bei {n}:")]
    if schicht.fahrzeug is not None and any(
            r.fahrzeug is schicht.fahrzeug and not any(h.startswith("unsichere Zuordnung") for h in r.hinweise)
            for r in results):
        daten.hinweise = [h for h in daten.hinweise if not h.startswith("unsichere Zuordnung")]
    return daten


def _ocr_auswerten(seite: BelegSeite, fahrzeuge: FahrzeugListe, lang: str) -> tuple[BelegDaten, list[str]]:
    if seite.text is None:
        results, texts = ocr_image(seite.image, fahrzeuge, lang)
        return combine(results), texts
    daten = parse_text(seite.text, fahrzeuge)
    if _sicher(daten):
        return daten, [seite.text]
    scan = _scan_bild(seite)  # Textschicht des Scanners unvollständig: Seitenbild zusätzlich mit Tesseract lesen
    if scan is None:
        return daten, [seite.text]
    try:
        results, texts = ocr_image(scan, fahrzeuge, lang)
    except Exception:
        return daten, [seite.text]
    return _mit_textschicht(daten, results), [seite.text] + texts


def _ki_mit_ocr_ergaenzen(llm: BelegDaten, seite: BelegSeite, fahrzeuge: FahrzeugListe, lang: str) -> BelegDaten:
    """KI-Ergebnis aus dem Seitenbild gilt; nur Felder, die die KI nicht gelesen hat, kommen aus der OCR."""
    fehlt = [n for n in ("fahrzeug", "datum", "kilometerstand", "summe") if getattr(llm, n) is None]
    kraftstoff_fehlt = llm.menge is None
    rest = llm.rest()
    posten_fehlen = rest is not None and rest > 0.02
    if not fehlt and not kraftstoff_fehlt and not posten_fehlen:
        return llm
    try:
        ocr = parse_text(seite.text, fahrzeuge) if seite.text is not None else \
            _ocr_auswerten(seite, fahrzeuge, lang)[0]
    except Exception:
        return llm
    ergaenzt = [n for n in fehlt if getattr(ocr, n) is not None]
    for n in ergaenzt:
        setattr(llm, n, getattr(ocr, n))
    llm.tankkarte = llm.tankkarte or ocr.tankkarte
    if kraftstoff_fehlt and ocr.menge is not None:
        llm.menge, llm.einheit = ocr.menge, ocr.einheit
        if llm.kraftstoff_preis is None:
            llm.kraftstoff_preis = ocr.kraftstoff_preis
            llm.preis_abgeleitet, llm.preis_berechnet = ocr.preis_abgeleitet, ocr.preis_berechnet
        ergaenzt.append("menge")
        rest = llm.rest()
        if rest is not None and rest < -0.02 and llm.preis_abgeleitet and llm.kraftstoff_preis is not None \
                and llm.kraftstoff_preis + rest > 0:  # aus der Summe abgeleitet, enthielt die KI-Posten noch
            llm.kraftstoff_preis = round(llm.kraftstoff_preis + rest, 2)
    _fehlende_posten_ergaenzen(llm, ocr, ergaenzt)
    if ergaenzt:
        llm.hinweise.append("KI (Seitenbild), aus OCR ergänzt: " + ", ".join(ergaenzt))
    return llm


def _fehlende_posten_ergaenzen(llm: BelegDaten, ocr: BelegDaten, ergaenzt: list[str]) -> None:
    """Bleibt nach den KI-Positionen ein Restbetrag, kommen OCR-Positionen dazu, die die KI nicht hat und
    die zusammen genau diesen Rest ergeben (z. B. übersehenes Erdgas)."""
    rest = llm.rest()
    if rest is None or rest <= 0.02:
        return
    arten = {a for a, _ in llm.posten}
    neu = [(a, p) for a, p in ocr.posten if a not in arten]
    waesche = ocr.waesche_preis if ocr.hat_waesche and not llm.hat_waesche else None
    if abs(sum(p for _, p in neu) + (waesche or 0) - rest) > 0.005:
        return
    if neu:
        llm.posten = tuple(llm.posten) + tuple(neu)
        if any(a == ERDGAS for a, _ in neu) and llm.gas_menge is None:
            llm.gas_menge = ocr.gas_menge
        ergaenzt.append("Posten " + ", ".join(a for a, _ in neu))
    if waesche is not None:
        llm.waesche_preis = waesche
        ergaenzt.append(WAESCHE)


def auswerten(seite: BelegSeite, fahrzeuge: FahrzeugListe, lang: str, ki=None,
              log=lambda msg: None) -> BelegDaten:
    """ki: None/False = nur OCR, True = Ollama (Standard), sonst ki_anbieter.KiEinstellung."""
    import ki_anbieter
    ki = ki_anbieter.KiEinstellung.aus_wert(ki)
    bild = seitenbild(seite) if ki.aktiv and ki.bild else None
    if bild is not None:  # Seitenbild ist Hauptinput, OCR nur Zusatz/Fallback
        log(f"{seite.name}: frage {ki.beschreibung()} mit Seitenbild ...")
        try:
            llm = ki_anbieter.frage_ki(ki, seite.text, bild, fahrzeuge)
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            log(f"{seite.name}: KI mit Seitenbild fehlgeschlagen ({exc}) – werte OCR aus")
            if seite.text is not None or not re.match(r"HTTP 4(?!0[13]|08|29)\d\d", str(exc)):
                daten, _ = _ocr_auswerten(seite, fahrzeuge, lang)
                daten.hinweise.append(f"KI ({ki.beschreibung()}) nicht erreichbar/fehlerhaft: {exc}")
                return daten
            llm = None  # Bild abgelehnt, Scan ohne Textschicht: KI unten mit dem OCR-Text fragen
        if llm is not None and (llm.menge is not None or llm.hat_waesche or llm.posten):
            return _ki_mit_ocr_ergaenzen(llm, seite, fahrzeuge, lang)
        if llm is not None:
            log(f"{seite.name}: KI hat keine Position erkannt – werte OCR aus")
        bild = None
    daten, texts = _ocr_auswerten(seite, fahrzeuge, lang)
    rest = daten.rest()
    unklar = (daten.fehlende_pflichtfelder() or (daten.kilometerstand is None and not daten.tankkarte)
              or (rest is not None and abs(rest) > 0.02)
              or any(h.startswith("OCR unsicher") for h in daten.hinweise))
    if ki.aktiv and unklar:
        log(f"{seite.name}: frage {ki.beschreibung()}{' mit Seitenbild' if bild is not None else ''} ...")
        try:
            llm = ki_anbieter.frage_ki(ki, max(texts, key=len), bild, fahrzeuge)
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            daten.hinweise.append(f"KI ({ki.beschreibung()}) nicht erreichbar/fehlerhaft: {exc}")
            return daten
        ergaenzt, korrigiert = [], []
        daten.tankkarte = daten.tankkarte or llm.tankkarte
        for name in ("fahrzeug", "datum", "menge", "einheit", "kraftstoff_preis", "waesche_preis",
                     "kilometerstand", "summe"):
            alt, neu = getattr(daten, name), getattr(llm, name)
            if neu is None:
                continue
            if alt is None:
                setattr(daten, name, neu)
                ergaenzt.append(name)
            elif neu != alt and any(h.startswith(f"OCR unsicher bei {name}:") for h in daten.hinweise):
                setattr(daten, name, neu)
                korrigiert.append(f"{name} {_fmt(alt)} -> {_fmt(neu)}")
        vorhanden = {a for a, _ in daten.posten}
        dazu = tuple(p for p in llm.posten if p[0] not in vorhanden)
        if dazu:
            daten.posten += dazu
            ergaenzt.append("posten " + _fmt(dazu))
            rest = daten.rest()
            if (rest is not None and rest < -0.02 and daten.kraftstoff_preis is not None
                    and daten.preis_abgeleitet):
                # Kraftstoffpreis war aus der Summe abgeleitet und enthielt die neuen Posten schon
                neu = llm.kraftstoff_preis or round(daten.kraftstoff_preis + rest, 2)
                if neu > 0:
                    korrigiert.append(f"kraftstoff_preis {_fmt(daten.kraftstoff_preis)} -> {_fmt(neu)}")
                    daten.kraftstoff_preis = neu
        if bild is not None:
            daten.positionen = llm.positionen
        if ergaenzt:
            daten.hinweise.append("KI ergänzt: " + ", ".join(ergaenzt))
        if korrigiert:
            daten.hinweise.append("KI korrigiert unsichere OCR: " + ", ".join(korrigiert))
    return daten
