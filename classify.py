#!/usr/bin/env python3
"""classify: sort dig4me tickets into support categories with keyword rules, entirely offline.

Reads a dig4me local database file (<name>_localdb.jsonl), scores each ticket against the categories
and regular-expression rules in categories.json, and writes <name>_classified.jsonl and
<name>_classified.csv next to it. Nothing leaves the machine.

How a ticket is scored:
  - the text is split into sections: subject, form-field values, the requester's notes, support's notes
    (field names are left out, so e.g. caseref_number_after_ig_ does not count as a governance keyword);
  - every rule that matches a section adds that section's weight (from categories.json) to its
    category, once per rule and section; form-field signals (e.g. the DSH access form's
    full_access_users field) add their own weight when the field is present and not empty;
  - the highest-scoring category wins if it reaches min_score, otherwise "unclassified";
  - a runner-up scoring at least secondary_ratio of the winner is reported as the secondary category.

If tickets carry a hand-made "label", it is kept and the run reports how often the rules agree.

Each category belongs to a skill domain (categories.json "domains"): reports group the categories by domain,
with a subtotal per domain, and each ticket gets the domain of its predicted category.

Usage:
  python3 classify.py output/dig4me_REDCap_<date>_localdb.jsonl
  python3 classify.py LOCALDB --terms 30              # frequent words in unclassified tickets, to refine rules
  python3 classify.py LOCALDB --show login_account     # print subjects of one category, for your own review
  python3 classify.py LOCALDB --by instance --by source  # also break the counts down by a ticket field
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import sys
from pathlib import Path

__version__ = "0.5.0"
HERE = Path(__file__).resolve().parent
SECTIONS = ("subject", "fields", "requester_notes", "support_notes")
STOPWORDS = set("""
a about above after again against all also am an and any are as at be because been before being below between both
but by can could did do does doing down during each few for from further had has have having he her here hers him
his how i if in into is it its itself just me more most my no nor not now of off on once only or other our ours out
over own same she should so some such than that the their them then there these they this those through to too under
until up very was we were what when where which while who whom why will with would you your yours hi hello dear
regards thanks thank many kind best please could would also ok yes us let know get got see sent send need needs
requester support email redcap dsh ucl
""".split())


class Category:
    def __init__(self, spec: dict):
        self.id = spec["id"]
        self.name = spec.get("name", self.id)
        self.rules = []
        for i, pattern in enumerate(spec.get("patterns", []), start=1):
            try:
                self.rules.append((f"{self.id}#{i}", re.compile(pattern, re.IGNORECASE)))
            except re.error as e:
                raise SystemExit(f"classify: bad pattern {i} in category '{self.id}': {e}")
        self.field_signals = spec.get("field_signals", {})
        self.domain = spec.get("domain", "")


def load_rules(path: Path):
    spec = json.loads(path.read_text(encoding="utf-8"))
    cats = [Category(c) for c in spec["categories"]]
    ids = [c.id for c in cats]
    if len(ids) != len(set(ids)):
        raise SystemExit("classify: category ids in the rules file must be unique")
    known = {d["id"] for d in spec.get("domains", [])}
    for c in cats:
        if c.domain and c.domain not in known:
            raise SystemExit(f"classify: category '{c.id}' has unknown domain '{c.domain}'")
    return spec, cats


def layout(spec: dict, cats: list) -> list[tuple[str, str, list[str]]]:
    """(domain id, domain name, category ids) in display order: domains as listed, categories in priority order
    within each; categories without a domain, then 'unclassified', come last with an empty domain."""
    out = [(d["id"], d.get("name", d["id"]), [c.id for c in cats if c.domain == d["id"]]) for d in spec.get("domains", [])]
    rest = [c.id for c in cats if not c.domain]
    out.append(("", "", rest + ["unclassified"]))
    return [o for o in out if o[2]]


def sections_of(ticket: dict) -> dict[str, str]:
    notes = ticket.get("notes") or []
    fields = ticket.get("fields") or {}
    return {
        "subject": ticket.get("subject") or "",
        "fields": "\n".join(str(v) for v in fields.values() if v),   # values only: field names are not evidence
        "requester_notes": "\n".join(n.get("text", "") for n in notes if n.get("role") == "requester"),
        "support_notes": "\n".join(n.get("text", "") for n in notes if n.get("role") != "requester"),
    }


def score_ticket(ticket: dict, cats: list[Category], spec: dict) -> dict:
    weights = spec.get("weights", {})
    secs = sections_of(ticket)
    fields = ticket.get("fields") or {}
    scores, evidence = collections.OrderedDict(), collections.defaultdict(list)
    for cat in cats:
        total = 0
        for section in SECTIONS:
            text = secs[section]
            if not text:
                continue
            for rule_id, rx in cat.rules:
                if rx.search(text):
                    total += weights.get(section, 1)
                    evidence[cat.id].append(f"{rule_id}@{section}")
        for field_id, w in cat.field_signals.items():
            if fields.get(field_id) not in (None, "", "false", False):
                total += w
                evidence[cat.id].append(f"field:{field_id}")
        scores[cat.id] = total

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])        # stable: ties keep priority order
    top_id, top = ranked[0] if ranked else ("unclassified", 0)
    if top < spec.get("min_score", 1):
        primary, secondary = "unclassified", ""
    else:
        primary = top_id
        runner = next(((cid, s) for cid, s in ranked[1:] if s > 0), None)
        secondary = runner[0] if runner and runner[1] >= spec.get("secondary_ratio", 0.5) * top else ""
    return {"predicted": primary, "secondary": secondary, "score": top,
            "scores": {k: v for k, v in scores.items() if v}, "evidence": evidence.get(primary, [])}


def frequent_terms(tickets, n: int) -> list[tuple[str, int]]:
    """Words that appear in many tickets (document frequency), lower-case only, stop words removed."""
    df = collections.Counter()
    for t in tickets:
        words = set(re.findall(r"\b[a-z][a-z'-]{2,}\b", " ".join(sections_of(t).values())))
        df.update(w for w in words if w not in STOPWORDS)
    return [(w, c) for w, c in df.most_common(n * 3) if c >= 3][:n]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="classify", description="Keyword-rule classifier for dig4me local database files (offline).")
    p.add_argument("localdb", help="a dig4me <name>_localdb.jsonl file (local database of tickets)")
    p.add_argument("--rules", default=str(HERE / "categories.json"), help="categories and rules (default dig4me/categories.json)")
    p.add_argument("--terms", type=int, metavar="N", help="also list the N most frequent words in unclassified tickets")
    p.add_argument("--show", metavar="CATEGORY", help="print id and subject of the tickets in one category (for your own review)")
    p.add_argument("--by", action="append", default=[], metavar="FIELD",
                   help="also count categories per value of this ticket field, e.g. instance or source (repeatable); "
                        "writes <name>_by_<FIELD>.csv")
    p.add_argument("--no-files", action="store_true", help="print the summary only")
    p.add_argument("--version", action="version", version=f"classify {__version__}")
    args = p.parse_args(argv)

    localdb = Path(args.localdb)
    if not localdb.is_file():
        p.error(f"no such local database file: {localdb}  (give the path of a dig4me ..._localdb.jsonl file, "
                "e.g. output/dig4me_20261118-1500_search_since20240801_service4154_localdb.jsonl)")
    spec, cats = load_rules(Path(args.rules))
    if args.show:                                       # accept an id or a name, in any case
        wanted = args.show.strip().casefold()
        known = {c.id.casefold(): c.id for c in cats} | {c.name.casefold(): c.id for c in cats} | {"unclassified": "unclassified"}
        if wanted not in known:
            p.error(f"--show: unknown category '{args.show}'. Use one of: "
                    + ", ".join([c.id for c in cats] + ["unclassified"]))
        args.show = known[wanted]
    tickets = [json.loads(line) for line in localdb.read_text(encoding="utf-8").splitlines() if line.strip()]
    for t in tickets:
        t.update(score_ticket(t, cats, spec))

    names = {c.id: c.name for c in cats} | {"unclassified": "Unclassified"}
    dom_of = {c.id: c.domain for c in cats}
    dom_name = {d["id"]: d.get("name", d["id"]) for d in spec.get("domains", [])}
    for t in tickets:
        t["domain"] = dom_of.get(t["predicted"], "")
    groups_layout = layout(spec, cats)
    counts = collections.Counter(t["predicted"] for t in tickets)
    total = max(len(tickets), 1)
    print(f"{len(tickets)} tickets, rules {spec.get('version', '?')} ({Path(args.rules).name})\n")
    print(f"{'Category':40} {'Tickets':>7} {'%':>6}  {'+secondary':>10}")
    for did, dname, cids in groups_layout:
        if did:
            n = sum(counts.get(c, 0) for c in cids)
            print(f"{('[' + dname + ']')[:40]:40} {n:7d} {100 * n / total:5.1f}%")
        for cid in cids:
            n = counts.get(cid, 0)
            sec = sum(1 for t in tickets if t["secondary"] == cid)
            if n or sec:
                print(f"{('  ' + names[cid])[:40]:40} {n:7d} {100 * n / total:5.1f}%  {sec:10d}")

    labelled = [t for t in tickets if t.get("label")]
    if labelled:
        agree = sum(1 for t in labelled if t["label"] == t["predicted"])
        print(f"\nHand labels: {len(labelled)}; rules agree on {agree} ({100 * agree / len(labelled):.0f}%).")
        confusion = collections.Counter((t["label"], t["predicted"]) for t in labelled if t["label"] != t["predicted"])
        for (lab, pred), n in confusion.most_common(10):
            print(f"  labelled {lab!r} but predicted {pred!r}: {n}")

    by_tables = {}
    for field in args.by:
        groups = collections.defaultdict(collections.Counter)
        for t in tickets:
            groups[str(t.get(field) or "(none)")][t["predicted"]] += 1
        keys = sorted(groups, key=lambda g: -sum(groups[g].values()))
        by_tables[field] = (keys, groups)
        print(f"\nBy {field}:")
        print(f"{'Category':40}" + "".join(f" {k[:14]:>14} {'%':>5}" for k in keys))
        cell = lambda n, k: f" {n:14d} {100 * n / max(sum(groups[k].values()), 1):5.1f}"
        for did, dname, cids in groups_layout:
            if did:
                print(f"{('[' + dname + ']')[:40]:40}" + "".join(cell(sum(groups[k][c] for c in cids), k) for k in keys))
            for cid in cids:
                if any(groups[k][cid] for k in keys):
                    print(f"{('  ' + names[cid])[:40]:40}" + "".join(cell(groups[k][cid], k) for k in keys))
        print(f"{'Total':40}" + "".join(f" {sum(groups[k].values()):14d} {'':5}" for k in keys))

    if args.terms:
        uncl = [t for t in tickets if t["predicted"] == "unclassified"]
        print(f"\nMost frequent words in the {len(uncl)} unclassified tickets (number of tickets):")
        terms = frequent_terms(uncl, args.terms)
        print("  " + ", ".join(f"{w} ({c})" for w, c in terms) if terms
              else "  (no word appears in 3 or more of them)")

    if args.show:
        print(f"\nTickets classified as {args.show}:")
        for t in tickets:
            if t["predicted"] == args.show:
                print(f"  {t['id']}  {(t.get('subject') or '')[:100]}")

    if not args.no_files:
        stem = localdb.with_name(localdb.name.replace("_localdb.jsonl", "") + "_classified")
        with stem.with_suffix(".jsonl").open("w", encoding="utf-8") as f:
            for t in tickets:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
        with stem.with_suffix(".csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id", "created_at", "source", "instance", "xurrent_category", "predicted", "predicted_name",
                        "domain", "domain_name", "secondary", "score", "label", "evidence", "subject"])
            for t in tickets:
                w.writerow([t["id"], t.get("created_at", ""), t.get("source", ""), t.get("instance", ""),
                            t.get("category", ""), t["predicted"], names.get(t["predicted"], t["predicted"]),
                            t["domain"], dom_name.get(t["domain"], ""), t["secondary"], t["score"], t.get("label", ""),
                            " ".join(t["evidence"]), t.get("subject", "")])
        written = [stem.with_suffix(".jsonl").name, stem.with_suffix(".csv").name]
        for field, (keys, groups) in by_tables.items():
            by_path = stem.with_name(f"{stem.name}_by_{re.sub(r'[^A-Za-z0-9]+', '-', field)}.csv")
            with by_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["level", "domain", "domain_name", "category", "category_name"] + [x for k in keys for x in (k, f"{k} %")])
                pct = lambda n, k: round(100 * n / max(sum(groups[k].values()), 1), 1)
                for did, dname, cids in groups_layout:
                    for cid in cids:
                        w.writerow(["category", did, dname, cid, names[cid]] + [x for k in keys for x in (groups[k][cid], pct(groups[k][cid], k))])
                    if did:
                        w.writerow(["domain", did, dname, "", f"{dname} total"] + [x for k in keys for x in (
                            sum(groups[k][c] for c in cids), pct(sum(groups[k][c] for c in cids), k))])
                w.writerow(["total", "", "", "", "Total"] + [x for k in keys for x in (sum(groups[k].values()), 100.0)])
            written.append(by_path.name)
        print(f"\nWrote {', '.join(written)} in {stem.parent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
