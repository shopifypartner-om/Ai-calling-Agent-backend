# Phone normalization → E.164. Guards the "0-prefixed / cc-prefixed / bare" cases
# that caused wrong-number dials before normalization was added.
import pg_database as pg


def test_normalize_valid_formats():
    assert pg.normalize_phone("+917719937909") == "+917719937909"
    assert pg.normalize_phone("917719937909")  == "+917719937909"   # cc, no plus
    assert pg.normalize_phone("09129741072")   == "+919129741072"   # leading 0
    assert pg.normalize_phone("7719937909")    == "+917719937909"   # bare 10-digit
    assert pg.normalize_phone("07544085308")   == "+917544085308"


def test_normalize_strips_formatting():
    assert pg.normalize_phone("(771) 993-7909") == "+917719937909"
    assert pg.normalize_phone(" 7719937909 ")   == "+917719937909"


def test_normalize_invalid():
    assert pg.normalize_phone(None) is None
    assert pg.normalize_phone("")   is None
    assert pg.normalize_phone("123") is None      # too short
