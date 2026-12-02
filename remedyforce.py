#!/usr/bin/env python3
"""remedyforce: turn the EMP team's RemedyForce ticket export (Excel) into a dig4me local database file, offline.

Before MyServices (Xurrent) went live on 05/08/2024, EMP used RemedyForce. Its report export has one row
per incident-history entry, with the ticket's own fields repeated on each row. This script groups the rows
into tickets and writes them in the same <name>_localdb.jsonl format that dig4me writes, so classify.py can
read both sources. Standard library only; nothing leaves the machine.

Each ticket becomes one record:
  - id "RF-<Number>", subject = Summary, category = Category~, service_instance = the REDCap label
    (Service Offering, else Service);
  - notes: the ticket Description (requester), then each history entry in date order, then the Resolution
    (support). A history entry whose Description starts "Email received" is the requester's; all others
    (email sent, resolution update, three-strike reminders, notes, automation runs) are support's.
    Names are not copied into the notes' author field;
  - extra fields: source "remedyforce", instance "DSH" / "Standard" / "unknown", instance_basis, redcap_match.

Which tickets: if the workbook has a "REDCap match" column (the filtered workbook), all its tickets; otherwise
(the raw export) tickets whose Service or Service Offering names REDCap, or whose text mentions it.

Instance: from the label "REDcap (DSH)" / "REDcap (SLMS)"; for text-only tickets, DSH if the ticket's service is
the Data Safe Haven, else unknown.

Usage:
  python3 remedyforce.py "output/EMP_RemedyForce_REDCap_Tickets_2015-2024.xlsx"
  python3 remedyforce.py WORKBOOK --with-localdb output/<myservices>_localdb.jsonl [--with-localdb ...]
      also writes one combined local database (RemedyForce plus the given dig4me local databases), each record tagged with
      source and instance, for classify.py --by instance --by source
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

__version__ = "0.2.0"
HERE = Path(__file__).resolve().parent
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}
REDCAP = re.compile(r"red\s?-?cap", re.IGNORECASE)
DSH_SERVICES = ("data safe haven", "dsh ")


# ---------- reading .xlsx with the standard library ----------

def _col_index(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(path: Path, sheet: str | None = None):
    """Yield each row of one worksheet as a list of strings (or None), header row first."""
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for _, el in ET.iterparse(z.open("xl/sharedStrings.xml")):
                if el.tag == f"{{{NS['m']}}}si":
                    shared.append("".join(t.text or "" for t in el.iter(f"{{{NS['m']}}}t")))
                    el.clear()
        wb = ET.parse(z.open("xl/workbook.xml")).getroot()
        rels = ET.parse(z.open("xl/_rels/workbook.xml.rels")).getroot()
        targets = {r.get("Id"): r.get("Target") for r in rels.findall("rel:Relationship", NS)}
        sheets = [(s.get("name"), targets[s.get(f"{{{NS['r']}}}id")]) for s in wb.find("m:sheets", NS)]
        name, target = next(((n, t) for n, t in sheets if n == sheet), sheets[0])
        target = target.lstrip("/")
        member = target if target.startswith("xl/") else "xl/" + target
        for _, el in ET.iterparse(z.open(member)):
            if el.tag != f"{{{NS['m']}}}row":
                continue
            row = []
            for c in el.findall("m:c", NS):
                i = _col_index(c.get("r"))
                while len(row) < i:
                    row.append(None)
                kind, v = c.get("t"), c.find("m:v", NS)
                if kind == "s":
                    val = shared[int(v.text)] if v is not None else None
                elif kind == "inlineStr":
                    val = "".join(t.text or "" for t in c.iter(f"{{{NS['m']}}}t"))
                else:
                    val = v.text if v is not None else None
                row.append(val)
            el.clear()
            yield row


def excel_date(value) -> str:
    """Excel serial number or text date to ISO 'YYYY-MM-DDTHH:MM:SS' ('' if not a date)."""
    if value in (None, ""):
        return ""
    try:
        return (datetime(1899, 12, 30) + timedelta(days=float(value))).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
            try:
                return datetime.strptime(str(value).strip(), fmt).strftime("%Y-%m-%dT%H:%M:%S")
            except ValueError:
                pass
    return ""


# ---------- grouping rows into tickets ----------

def load_rows(path: Path):
    rows = read_xlsx(path, sheet="Incident history")
    header = [h or "" for h in next(rows)]
    # the export repeats two names: the second Description / Created Date belong to the history entry
    cols, seen = {}, set()
    for i, h in enumerate(header):
        key = h if h not in seen else f"History {h}"
        seen.add(h)
        cols.setdefault(key, i)
    width = len(header)
    data = []
    for r in rows:
        r = (r + [None] * width)[:width]
        if any(v not in (None, "") for v in r):
            data.append(r)
    return cols, data


def instance_of(label: str, service: str, offering: str) -> tuple[str, str]:
    lab = (label or "").upper()
    if "SLMS" in lab:
        return "Standard", "label"
    if "DSH" in lab:
        return "DSH", "label"
    s = f"{service or ''} {offering or ''}".lower()
    if any(k in s for k in DSH_SERVICES):
        return "DSH", "inferred from service"
    return "unknown", "none"


def to_tickets(cols: dict, data: list) -> list[dict]:
    g = lambda r, name: r[cols[name]] if name in cols else None
    by_num = OrderedDict()
    for r in data:
        num = g(r, "Number")
        if num:
            by_num.setdefault(num, []).append(r)
    filtered = "REDCap match" in cols
    out = []
    for num, rs in by_num.items():
        first = rs[0]
        service, offering = g(first, "Service: BMC_BaseElement Name"), g(first, "Service Offering: BMC_BaseElement Name")
        label = next((v for v in (offering, service) if v and REDCAP.search(v)), "")
        if filtered:
            match = g(first, "REDCap match") or ""
        elif label:
            match = f"label: {label}"
        elif any(isinstance(v, str) and REDCAP.search(v) for r in rs for v in r):
            match = "Text only"
        else:
            continue
        instance, basis = instance_of(label, service, offering)
        notes = []
        if g(first, "Description"):
            notes.append({"id": f"{num}-0", "created_at": excel_date(g(first, "Created Date")), "author": "",
                          "role": "requester", "internal": False, "medium": "remedyforce",
                          "text": str(g(first, "Description"))})
        hist = sorted(rs, key=lambda r: excel_date(g(r, "History Created Date")))
        for r in hist:
            title, body = g(r, "History Description") or "", g(r, "Note") or ""
            if not (title or body):
                continue
            role = "requester" if str(title).strip().lower().startswith("email received") else "support"
            notes.append({"id": g(r, "Incident History ID") or "", "created_at": excel_date(g(r, "History Created Date")),
                          "author": "", "role": role, "internal": False, "medium": "remedyforce",
                          "text": "\n".join(str(x) for x in (title, body) if x)})
        if g(first, "Resolution"):
            notes.append({"id": f"{num}-resolution", "created_at": excel_date(g(first, "Closed Date")), "author": "",
                          "role": "support", "internal": False, "medium": "remedyforce",
                          "text": str(g(first, "Resolution"))})
        rec = {"id": f"RF-{num}", "created_at": excel_date(g(first, "Created Date")),
               "status": "closed" if g(first, "Closed Date") else "", "category": g(first, "Category~") or "",
               "service_instance": label or offering or service or "", "team": "EMP (RemedyForce)",
               "subject": g(first, "Summary") or "", "fields": {}, "notes": notes,
               "source": "remedyforce", "instance": instance, "instance_basis": basis, "redcap_match": match,
               "label": ""}
        rec["text"] = full_text(rec)
        out.append(rec)
    return out


def full_text(rec: dict) -> str:
    lines = [f"Subject: {rec['subject']}"]
    for i, n in enumerate(rec["notes"], start=1):
        lines.append(f"--- Note {i} ({n['created_at'][:16]}, {n['role']}) ---")
        lines.append(n["text"])
    return "\n".join(lines)


def tag_myservices(rec: dict) -> dict:
    """Add source and instance to a dig4me (MyServices) local database record."""
    si = (rec.get("service_instance") or "").lower()
    inst = "DSH" if "safe haven" in si or "dsh" in si else "Standard" if "standard" in si or "slms" in si else "unknown"
    return {**rec, "source": rec.get("source", "myservices"), "instance": rec.get("instance", inst),
            "instance_basis": rec.get("instance_basis", "service instance")}


def date_tag(records) -> str:
    days = sorted(r["created_at"][:10] for r in records if r.get("created_at"))
    return f"since{days[0].replace('-', '')}_until{days[-1].replace('-', '')}" if days else "nodates"


def write_jsonl(path: Path, records):
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="remedyforce", description="RemedyForce ticket export to a dig4me local database (offline).")
    p.add_argument("workbook", help="RemedyForce export (.xlsx), raw or filtered to REDCap")
    p.add_argument("--with-localdb", action="append", default=[], metavar="LOCALDB",
                   help="also write a combined local database with this dig4me _localdb.jsonl file (repeatable)")
    p.add_argument("--out-dir", default=str(HERE / "output"), help="where to write (default dig4me/output)")
    p.add_argument("--version", action="version", version=f"remedyforce {__version__}")
    args = p.parse_args(argv)

    wb = Path(args.workbook)
    if not wb.is_file():
        p.error(f"no such workbook: {wb}")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")

    cols, data = load_rows(wb)
    tickets = to_tickets(cols, data)
    rf_path = out_dir / f"dig4me_{stamp}_REDCap_remedyforce_{date_tag(tickets)}_localdb.jsonl"
    write_jsonl(rf_path, tickets)
    counts = {}
    for t in tickets:
        counts[t["instance"]] = counts.get(t["instance"], 0) + 1
    print(f"{len(tickets)} RemedyForce tickets ({', '.join(f'{k} {v}' for k, v in sorted(counts.items()))}) -> {rf_path.name}")

    if args.with_localdb:
        combined = list(tickets)
        for c in args.with_localdb:
            cp = Path(c)
            if not cp.is_file():
                p.error(f"no such local database file: {cp}")
            recs = [tag_myservices(json.loads(line)) for line in cp.read_text(encoding="utf-8").splitlines() if line.strip()]
            combined += recs
            print(f"  + {len(recs)} records from {cp.name}")
        comb_path = out_dir / f"dig4me_{stamp}_REDCap_myservices-remedyforce_{date_tag(combined)}_localdb.jsonl"
        write_jsonl(comb_path, combined)
        print(f"{len(combined)} records in all -> {comb_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
