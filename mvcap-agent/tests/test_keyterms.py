from agent import STT_KEYTERM_LIMIT, stt_keyterms
from store import load_snapshot


def test_keyterms_include_the_acronyms_callers_say():
    terms = {t.lower() for t in stt_keyterms(load_snapshot())}
    assert {"liheap", "pipp", "heap", "vash voucher", "csbg", "epp"} <= terms


def test_keyterms_stay_within_the_limit_without_duplicates():
    terms = stt_keyterms(load_snapshot())
    assert len(terms) <= STT_KEYTERM_LIMIT
    assert len({t.lower() for t in terms}) == len(terms)


def test_staff_names_still_get_a_share():
    ds = load_snapshot()
    terms = {t.lower() for t in stt_keyterms(ds)}
    assert any(p["last_name"].lower() in terms for p in ds.directory)


def test_acronyms_come_before_staff_names():
    ds = load_snapshot()
    terms = stt_keyterms(ds)
    last_names = {p["last_name"] for p in ds.directory} - set(terms[:7])
    first_name = min(terms.index(n) for n in last_names if n in terms)
    assert terms.index("LIHEAP") < first_name
