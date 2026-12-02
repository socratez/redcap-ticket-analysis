"""Offline tests for remedyforce.py, on a small made-up workbook written in the test.

Run from the dig4me folder:  python3 -m unittest discover -s tests -v
"""
import io
import json
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import classify  # noqa: E402
import remedyforce  # noqa: E402

HEADER = ["Number", "Summary", "Description", "Client ID~", "Client ID: Full Name", "Staff: Full Name",
          "Service: BMC_BaseElement Name", "Service Offering: BMC_BaseElement Name", "Category~", "Created Date",
          "Closed Date", "Resolution", "Incident History ID", "Description", "Created Date", "Note"]


def col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def make_xlsx(path, rows, sheet="Incident history"):
    """A minimal workbook: inline strings and numbers, as Excel or openpyxl would store them."""
    xml_rows = []
    for ri, row in enumerate(rows, start=1):
        cells = []
        for ci, v in enumerate(row):
            ref = f"{col(ci)}{ri}"
            if v is None:
                continue
            if isinstance(v, (int, float)):
                cells.append(f'<c r="{ref}"><v>{v}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(v)}</t></is></c>')
        xml_rows.append(f'<row r="{ri}">{"".join(cells)}</row>')
    m = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{m}" xmlns:r="{r}"><sheets>'
                                      f'<sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml" '
                   'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{m}"><sheetData>{"".join(xml_rows)}</sheetData></worksheet>')


def row(num, summary, service, offering, hist_id, hist_desc, note, created=46000.5, desc="Please help", resolution=""):
    return [num, summary, desc, "", "", "", service, offering, "Request", created, created + 2, resolution,
            hist_id, hist_desc, created + 1, note]


ROWS = [HEADER,
        row("1001", "Forgot my REDCap password", "REDcap (DSH)", "REDcap (DSH)", "h1", "Email received from user", "I cannot log in", resolution="Reset done"),
        row("1001", "Forgot my REDCap password", "REDcap (DSH)", "REDcap (DSH)", "h2", "Email sent to user", "Password reset", resolution="Reset done"),
        row("1002", "New project", "Data Safe Haven", "REDcap (SLMS)", "h3", "Note", "Created"),
        [None] * 16,
        row("1003", "DSH access", "Data Safe Haven", "Data Safe Haven Offering", "h4", "Email received", "Need REDCap access"),
        row("1004", "Printer", "Managed Desktop", "Desktop@UCL", "h5", "Note", "Toner")]


class RemedyForceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.xlsx = self.tmp / "export.xlsx"
        make_xlsx(self.xlsx, ROWS)

    def test_tickets_from_raw_export(self):
        cols, data = remedyforce.load_rows(self.xlsx)
        self.assertEqual(len(data), 5, "empty row dropped")
        tickets = {t["id"]: t for t in remedyforce.to_tickets(cols, data)}
        self.assertEqual(sorted(tickets), ["RF-1001", "RF-1002", "RF-1003"], "printer ticket is not about REDCap")
        t = tickets["RF-1001"]
        self.assertEqual((t["instance"], t["instance_basis"], t["source"]), ("DSH", "label", "remedyforce"))
        self.assertEqual([n["role"] for n in t["notes"]], ["requester", "requester", "support", "support"])
        self.assertEqual(t["notes"][-1]["text"], "Reset done")
        self.assertTrue(t["created_at"].startswith("2025-12-09"))
        self.assertEqual(tickets["RF-1002"]["instance"], "Standard")
        self.assertEqual((tickets["RF-1003"]["instance"], tickets["RF-1003"]["instance_basis"]), ("DSH", "inferred from service"))
        self.assertEqual(tickets["RF-1003"]["redcap_match"], "Text only")
        self.assertTrue(all(n["author"] == "" for t in tickets.values() for n in t["notes"]), "no names copied")

    def test_cli_combines_and_classify_groups(self):
        ms = self.tmp / "dig4me_x_localdb.jsonl"
        ms.write_text(json.dumps({"id": 7, "created_at": "2026-10-01T09:00:00Z", "subject": "Move to production",
                                  "service_instance": "REDCap (Standard Version)", "fields": {}, "notes": [],
                                  "category": "rfc", "label": ""}) + "\n", encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(remedyforce.main([str(self.xlsx), "--with-localdb", str(ms), "--out-dir", str(self.tmp)]), 0)
        combined = next(self.tmp.glob("dig4me_*_REDCap_myservices-remedyforce_since*_localdb.jsonl"))
        self.assertTrue(next(self.tmp.glob("dig4me_*_REDCap_remedyforce_since20251209_until20251209_localdb.jsonl")))
        recs = [json.loads(line) for line in combined.read_text().splitlines()]
        self.assertEqual(len(recs), 4)
        self.assertEqual({r["source"] for r in recs}, {"remedyforce", "myservices"})
        self.assertEqual([r["instance"] for r in recs if r["source"] == "myservices"], ["Standard"])
        out = io.StringIO()
        with redirect_stdout(out):
            classify.main([str(combined), "--by", "instance"])
        self.assertIn("By instance:", out.getvalue())
        by = Path(str(combined).replace("_localdb.jsonl", "_classified_by_instance.csv"))
        self.assertTrue(by.exists())
        header = by.read_text().splitlines()[0]
        self.assertIn("DSH", header)
        self.assertIn("Standard", header)


if __name__ == "__main__":
    unittest.main()
