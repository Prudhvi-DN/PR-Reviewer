from pr_reviewer.gitio import decode_text

SQL = "CREATE PROCEDURE dbo.usp_Test AS SELECT * FROM dbo.Orders"


def test_utf8_plain():
    assert decode_text(SQL.encode("utf-8")) == SQL


def test_utf8_bom_dropped():
    assert decode_text(b"\xef\xbb\xbf" + SQL.encode("utf-8")) == SQL


def test_utf16_with_bom():
    assert decode_text(SQL.encode("utf-16")) == SQL  # little endian with mark
    assert decode_text(b"\xfe\xff" + SQL.encode("utf-16-be")) == SQL


def test_utf16_without_bom():
    assert decode_text(SQL.encode("utf-16-le")) == SQL
    assert decode_text(SQL.encode("utf-16-be")) == SQL


def test_empty_and_plain_bytes():
    assert decode_text(b"") == ""
    assert decode_text(b"x") == "x"
