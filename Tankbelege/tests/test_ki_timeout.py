import time

import belege_core as bc
import ki_anbieter


def _ki():
    return ki_anbieter.KiEinstellung("openrouter", "", "k")


def test_wiederholung_und_fallback_ohne_bild(monkeypatch):
    aufrufe = []

    def antwort(ki, prompt, b64, timeout):
        aufrufe.append(b64 is not None)
        if b64:
            raise TimeoutError("timed out")
        return '{"kilometerstand": 1234}'
    monkeypatch.setattr(ki_anbieter, "_antwort_text", antwort)
    monkeypatch.setattr(ki_anbieter, "_bild_b64", lambda b: "x")
    d = ki_anbieter.frage_ki(_ki(), "Text", object(), bc.FahrzeugListe([]), pause=0)
    assert aufrufe == [True, True, False] and d.kilometerstand == 1234


def test_haengende_antwort_bricht_nach_frist_ab(monkeypatch):
    monkeypatch.setattr(ki_anbieter, "_antwort_text", lambda *a: time.sleep(5) or "{}")
    start = time.monotonic()
    try:
        ki_anbieter.frage_ki(_ki(), "Text", None, bc.FahrzeugListe([]), timeout=0.2, pause=0)
    except TimeoutError:
        pass
    else:
        raise AssertionError("kein Timeout")
    assert time.monotonic() - start < 3


def test_falscher_key_wird_nicht_wiederholt(monkeypatch):
    aufrufe = []

    def antwort(*a):
        aufrufe.append(1)
        raise ValueError("HTTP 401 Unauthorized")
    monkeypatch.setattr(ki_anbieter, "_antwort_text", antwort)
    try:
        ki_anbieter.frage_ki(_ki(), "Text", None, bc.FahrzeugListe([]), pause=0)
    except ValueError:
        pass
    assert aufrufe == [1]
