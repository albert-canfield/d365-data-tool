from __future__ import annotations

import gzip
import zipfile
from email import message_from_bytes

import pytest

from d365tool.config import DataConnection, save_data_connections
from d365tool.connectors import archive, email
from d365tool.connectors.xmlfile import XmlFileError, read_xml, write_xml

ORDERS = """<?xml version="1.0" encoding="utf-8"?>
<c:Orders xmlns:c="urn:contoso:orders">
  <c:Order id="1" status="open">
    <c:Customer>Contoso</c:Customer>
    <c:Address><c:City>Leeds</c:City><c:Zip>LS1</c:Zip></c:Address>
    <c:Tag>a</c:Tag><c:Tag>b</c:Tag>
  </c:Order>
  <c:Order id="2">
    <c:Customer>Fabrikam</c:Customer>
  </c:Order>
</c:Orders>
"""


def test_read_xml_flattens_attributes_children_and_repeats(tmp_path):
    p = tmp_path / "orders.xml"
    p.write_text(ORDERS, encoding="utf-8")
    cols, rows = read_xml(
        p, records_path="c:Orders/c:Order", namespaces={"c": "urn:contoso:orders"}
    )
    assert cols == ["id", "status", "Customer", "Address_City", "Address_Zip", "Tag"]
    assert rows[0] == {
        "id": "1",
        "status": "open",
        "Customer": "Contoso",
        "Address_City": "Leeds",
        "Address_Zip": "LS1",
        "Tag": '["a", "b"]',
    }
    assert rows[1]["Customer"] == "Fabrikam" and rows[1]["status"] is None
    same = read_xml(p, records_path=".//{urn:contoso:orders}Order")
    assert len(same[1]) == 2
    assert read_xml(p)[1][0]["id"] == "1"  # default: the root's children
    keep = read_xml(p, columns=["customer", "id"])
    assert keep[0] == ["Customer", "id"]


def test_read_xml_refuses_entities(tmp_path):
    p = tmp_path / "bomb.xml"
    p.write_text(
        '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><r>&b;</r>'
    )
    with pytest.raises(XmlFileError, match="entity declarations"):
        read_xml(p)
    bad = tmp_path / "bad.xml"
    bad.write_text("<r><x></r>")
    with pytest.raises(XmlFileError, match="not well-formed"):
        read_xml(bad)


def test_write_xml_attributes_elements_and_names(tmp_path):
    p = tmp_path / "out.xml"
    warnings = write_xml(
        p,
        ["id", "name", "unit price", "active"],
        [[1, "Contoso", 2.0, True], [2, None, 3.5, False]],
        root="Customers",
        record="Customer",
        attributes=["id"],
    )
    text = p.read_text(encoding="utf-8")
    assert text.startswith("<?xml version='1.0' encoding='utf-8'?>")
    assert '<Customer id="1">' in text and "<unit_price>2</unit_price>" in text
    assert "<active>true</active>" in text and "<name />" not in text
    assert "unit price -> unit_price" in warnings[0]
    cols, rows = read_xml(p)
    assert rows[1] == {"id": "2", "name": None, "unit_price": "3.5", "active": "false"}


def test_zip_and_gzip_roundtrip(tmp_path):
    src = tmp_path / "a.csv"
    src.write_text("id\n1\n")
    z = archive.compress(src, "zip", tmp_path / "a.zip", "inner.csv")
    with zipfile.ZipFile(z) as zf:
        assert zf.namelist() == ["inner.csv"]
    got = archive.extract(z, "zip", tmp_path / "x", "*.csv")
    assert got[0][0] == "inner.csv" and got[0][1].read_text() == "id\n1\n"
    assert archive.extract(z, "zip", tmp_path / "y", "*.json") == []
    g = archive.compress(src, "gzip", tmp_path / "a.csv.gz")
    assert gzip.decompress(g.read_bytes()) == b"id\n1\n"
    assert archive.extract(g, "gzip", tmp_path / "z")[0][0] == "a.csv"
    assert archive.compression_of("x.CSV.GZ", None) == "gzip"
    assert archive.compression_of("x.zip", "none") is None
    assert archive.inner_name("out/x.csv.zip", "zip") == "x.csv"
    with pytest.raises(archive.ArchiveError, match="not a zip"):
        archive.extract(src, "zip", tmp_path / "q")


def test_zip_member_paths_cannot_escape(tmp_path):
    z = tmp_path / "evil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../../escape.csv", "x")
    got = archive.extract(z, "zip", tmp_path / "out")
    assert got[0][1].parent == tmp_path / "out"
    assert not (tmp_path.parent / "escape.csv").exists()


class FakeSMTP:
    instances: list[FakeSMTP] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port
        self.log: list[tuple] = []
        self.sent: list[tuple] = []
        FakeSMTP.instances.append(self)

    def ehlo(self):
        self.log.append(("ehlo",))

    def starttls(self, context=None):
        self.log.append(("starttls",))

    def login(self, user, pwd):
        self.log.append(("login", user, pwd))

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if "bounce@" in ",".join(to_addrs):
            import smtplib

            raise smtplib.SMTPRecipientsRefused({"bounce@contoso.com": (550, b"no")})
        self.sent.append((from_addr, to_addrs, msg.as_bytes()))

    def quit(self):
        self.log.append(("quit",))


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(email.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(email.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("SMTP_PW", "pw-mail")
    save_data_connections(
        {
            "mail": DataConnection.model_validate(
                {
                    "type": "smtp",
                    "host": "smtp.contoso.com",
                    "user": "robot@contoso.com",
                    "password": "env:SMTP_PW",
                    "from_address": "robot@contoso.com",
                }
            )
        }
    )
    return FakeSMTP


def test_smtp_test_does_ehlo_starttls_login_and_sends_nothing(smtp):
    msg = email.test_connection(email.smtp_settings("mail"))
    s = smtp.instances[0]
    assert (s.host, s.port) == ("smtp.contoso.com", 587)
    assert s.log == [
        ("ehlo",),
        ("starttls",),
        ("ehlo",),
        ("login", "robot@contoso.com", "pw-mail"),
        ("quit",),
    ]
    assert s.sent == [] and "STARTTLS" in msg


def test_send_messages_with_attachment_and_errors(smtp):
    st = email.smtp_settings("mail")
    good = email.Message(
        to=["ops@contoso.com"], cc=["lead@contoso.com"], bcc=["audit@contoso.com"],
        subject="Daily", body="2 rows", attachments=[("rows.csv", b"id\n1\n", "text/csv")],
    )  # fmt: skip
    bad = email.Message(to=["bounce@contoso.com"], subject="x", body="y")
    res = email.send(st, "robot@contoso.com", [good, bad, good], stop_on_error=False)
    assert res[0] is None and res[1] and res[2] is None
    sender, rcpts, raw = smtp.instances[0].sent[0]
    assert rcpts == ["ops@contoso.com", "lead@contoso.com", "audit@contoso.com"]
    m = message_from_bytes(raw)
    assert m["Cc"] == "lead@contoso.com" and m["Bcc"] is None
    att = [p for p in m.walk() if p.get_filename() == "rows.csv"]
    assert att and att[0].get_payload(decode=True) == b"id\n1\n"
    res = email.send(st, "robot@contoso.com", [bad, good])
    assert res[1] == "not sent (an earlier message failed)"


def test_templates_are_case_insensitive_and_strict():
    assert email.render("Hi {FirstName} ({id})", {"firstname": "Ann", "id": 3}) == "Hi Ann (3)"
    assert email.placeholders("{a} and {b}") == ["a", "b"]
    with pytest.raises(email.EmailError, match="placeholder"):
        email.render("{missing}", {})
