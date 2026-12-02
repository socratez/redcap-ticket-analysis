#!/usr/bin/env python3
"""dig4me: find Xurrent (4me) requests whose subject, form fields or notes contain a search term.

The Xurrent REST API has no "contains" filter on the subject and no full-text
search over notes, so dig4me:

  1. lists candidate requests server-side (date window, service instances, team, status),
  2. fetches every candidate's notes (the original description and all updates); requests made
     through a MyServices form keep their original content in form fields (custom_fields) instead,
  3. matches the search term locally and reports where it was found.

It only ever reads (HTTP GET). See dig4me_Technical_Document.docx for set-up and design.

Usage (see --help for all options):
  export XURRENT_ACCOUNT=<account id>
  export XURRENT_TOKEN=<personal access token>     # or store it in the macOS keychain
  python3 dig4me.py "external module" --since 2025-11-01 --service-instance 4153,4154
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

__version__ = "0.6.0"

DEFAULT_API = "https://api.uk.xurrent.com/v1"   # UK region (developer.xurrent.com/v1, service URLs)
KEYCHAIN_SERVICE = "dig4me-xurrent2"            # macOS keychain item that may hold the token
REQUEST_FIELDS = ("subject,status,created_at,updated_at,team,service_instance,requested_by,requested_for,"
                  "category,custom_fields")
PER_PAGE = 100                                  # documented maximum
HERE = Path(__file__).resolve().parent

LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="([^"]+)"')


class ApiError(Exception):
    """An API call failed and was not worth retrying."""


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------

def urllib_transport(url: str, headers: dict[str, str], timeout: float = 60):
    """Do one GET. Returns (status, headers, body bytes); never raises for HTTP errors."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()) if e.headers else {}, e.read() or b""


def header(headers: dict[str, str], name: str) -> str | None:
    """Case-insensitive header lookup (Xurrent sends lower-case names since October 2024)."""
    name = name.lower()
    for k, v in headers.items():
        if k.lower() == name:
            return v
    return None


def next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for url, rel in LINK_RE.findall(link_header):
        if rel == "next":
            return url
    return None


class XurrentClient:
    """Minimal read-only client: GET with retries, rate-limit handling and Link pagination."""

    def __init__(self, base_url: str, token: str, account: str, transport=urllib_transport,
                 sleep=time.sleep, max_retries: int = 6, log=lambda msg: None):
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "X-Xurrent-Account": account,
            "Accept": "application/json",
            "User-Agent": f"dig4me/{__version__}",
        }
        self.transport = transport
        self.sleep = sleep
        self.max_retries = max_retries
        self.log = log
        self.calls = 0

    def get(self, url: str):
        """GET a full URL; returns (parsed JSON, headers)."""
        for attempt in range(self.max_retries + 1):
            self.calls += 1
            status, headers, body = self.transport(url, self.headers)
            if status == 429 or status in (502, 503, 504):
                retry_after = header(headers, "retry-after")
                wait = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else 2 ** attempt
                self.log(f"HTTP {status}; waiting {wait:.0f}s before retrying")
                self.sleep(wait)
                continue
            if status >= 400:
                try:
                    message = json.loads(body).get("message", "")
                except (ValueError, AttributeError):
                    message = body[:200].decode("utf-8", "replace")
                hint = {401: " (check XURRENT_TOKEN)", 403: " (token lacks access to this record type)",
                        404: " (check the API URL and account id)"}.get(status, "")
                raise ApiError(f"HTTP {status} for {url}: {message}{hint}")
            self._pace(headers)
            return (json.loads(body) if body else None), headers
        raise ApiError(f"giving up on {url} after {self.max_retries} retries")

    def _pace(self, headers):
        """If the rate-limit window is almost used up, wait until it resets."""
        remaining, reset = header(headers, "x-ratelimit-remaining"), header(headers, "x-ratelimit-reset")
        if remaining is not None and reset is not None and remaining.isdigit() and int(remaining) < 5:
            wait = max(0.0, float(reset) - time.time()) + 1
            self.log(f"rate limit nearly reached; waiting {wait:.0f}s")
            self.sleep(wait)

    def paginate(self, path: str, params: dict[str, str]):
        """Yield every record of a collection, following the Link rel="next" header."""
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        while url:
            data, headers = self.get(url)
            yield from data or []
            url = next_link(header(headers, "link"))


# --------------------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------------------

@dataclass
class NoteHit:
    note_id: int
    created_at: str
    person: str
    internal: bool
    snippet: str


@dataclass
class Result:
    id: int
    subject: str
    status: str
    created_at: str
    updated_at: str
    team: str
    service_instance: str
    requested_by: str
    requested_for: str = ""
    category: str = ""                                     # Xurrent category: rfi, rfc, incident, other...
    subject_match: bool = False
    field_hits: list[dict] = field(default_factory=list)   # {"field": id, "snippet": ...}
    note_hits: list[NoteHit] = field(default_factory=list)
    fields: dict = field(default_factory=dict)             # every form field: id -> value
    notes: list[dict] = field(default_factory=list)        # every note, oldest first (full text)
    full_text: str = ""                                    # subject + form fields + all notes, for offline use

    @property
    def where(self) -> str:
        parts = ((["subject"] if self.subject_match else [])
                 + ([f"{len(self.field_hits)} field(s)"] if self.field_hits else [])
                 + ([f"{len(self.note_hits)} note(s)"] if self.note_hits else []))
        return ", ".join(parts)


def name_of(ref) -> str:
    return (ref or {}).get("name", "") if isinstance(ref, dict) else str(ref or "")


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class Redactor:
    """Replaces email addresses and the names of the people on a request with placeholders.

    The requester and requested-for person become [requester]; everyone else who wrote a note
    becomes [support]. Only full names as Xurrent stores them are replaced, so nicknames, first
    names on their own and names of people not on the request stay in the text.
    """

    def __init__(self, enabled: bool, requesters=(), others=()):
        self.enabled = enabled
        pairs = [(n, "[requester]") for n in requesters if n] + [(n, "[support]") for n in others if n]
        pairs = [(n, tag) for n, tag in pairs if len(n) > 3]
        pairs.sort(key=lambda p: -len(p[0]))                 # longest names first
        self.rules = [(re.compile(re.escape(n), re.IGNORECASE), tag) for n, tag in pairs]

    def __call__(self, text: str) -> str:
        if not self.enabled or not text:
            return text
        text = EMAIL_RE.sub("[email]", text)
        for pattern, tag in self.rules:
            text = pattern.sub(tag, text)
        return text


def field_text(value) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False) if value not in (None, "", [], {}) else ""


def build_full_text(result: "Result") -> str:
    """One readable block per request: subject, form fields, then every note in order."""
    lines = [f"Subject: {result.subject}"]
    filled = {k: v for k, v in result.fields.items() if v}
    if filled:
        lines.append("Form fields:")
        lines += [f"  {k}: {v}" for k, v in filled.items()]
    for i, n in enumerate(result.notes, start=1):
        who = n.get("author") or n.get("role", "")
        flags = ", internal" if n.get("internal") else ""
        lines.append(f"--- Note {i} ({n.get('created_at', '')[:16]}, {who}{flags}) ---")
        lines.append(n.get("text", ""))
    return "\n".join(lines)


def make_pattern(term: str, regex: bool, case_sensitive: bool) -> re.Pattern:
    return re.compile(term if regex else re.escape(term), 0 if case_sensitive else re.IGNORECASE)


def snippet(text: str, m: re.Match, width: int = 80) -> str:
    start, end = max(0, m.start() - width), min(len(text), m.end() + width)
    s = " ".join(text[start:end].split())
    return ("…" if start else "") + s + ("…" if end < len(text) else "")


class NotesCache:
    """Caches each request's notes on disk, keyed by the request's updated_at."""

    def __init__(self, directory: Path | None):
        self.dir = directory
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    def get(self, request_id: int, updated_at: str):
        if not self.dir:
            return None
        f = self.dir / f"{request_id}.json"
        if f.exists():
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("updated_at") == updated_at:
                return data["notes"]
        return None

    def put(self, request_id: int, updated_at: str, notes):
        if self.dir:
            (self.dir / f"{request_id}.json").write_text(
                json.dumps({"updated_at": updated_at, "notes": notes}), encoding="utf-8")


def resolve_teams(client: XurrentClient, team_arg: str | None, log=lambda msg: None):
    """Turn --team (ids and/or names, comma-separated) into server-side ids plus local name filters.

    Names are looked up with GET /teams?name=...; if the token may not read teams (401/403),
    the names are matched locally against each request's team instead (slower, same result).
    """
    if not team_arg:
        return [], []
    ids, local_names = [], []
    for item in (t.strip() for t in team_arg.split(",")):
        if not item:
            continue
        if item.lstrip("!").isdigit():
            ids.append(item)
            continue
        try:
            found = [t for t in client.paginate("/teams", {"name": item, "fields": "name"})]
        except ApiError as e:
            if " 401 " in f" {e} " or " 403 " in f" {e} ":
                log(f"cannot look up team names with this token; matching '{item}' locally instead")
                local_names.append(item)
                continue
            raise
        if not found:
            raise ApiError(f"no team named '{item}' in this account")
        ids.extend(str(t["id"]) for t in found)
        log(f"team '{item}' is id {', '.join(str(t['id']) for t in found)}")
    return ids, local_names


def finish(result: Result, notes: list[dict], redact: bool, with_text: bool = True):
    """Attach every note and the combined text to a matching result; redact if asked."""
    requesters = {result.requested_by, result.requested_for} - {""}
    authors = {name_of(n.get("person")) for n in notes} - requesters - {""}
    red = Redactor(redact, requesters=requesters, others=authors)
    if with_text:
        result.notes = []
        for n in sorted(notes, key=lambda n: (n.get("created_at") or "", n.get("id") or 0)):
            author = name_of(n.get("person"))
            result.notes.append({
                "id": n.get("id"), "created_at": n.get("created_at", ""),
                "author": "" if redact else author,
                "role": "requester" if author in requesters else "support",
                "internal": bool(n.get("internal")), "medium": n.get("medium", ""),
                "text": red(n.get("text") or ""),
            })
    if redact:
        result.subject = red(result.subject)
        result.fields = {k: red(field_text(v)) for k, v in result.fields.items()}
        result.field_hits = [dict(h, snippet=red(h["snippet"])) for h in result.field_hits]
        for h in result.note_hits:
            h.snippet = red(h.snippet)
            h.person = "[requester]" if h.person in requesters else "[support]"
        result.requested_by = "[requester]" if result.requested_by else ""
        result.requested_for = "[requester]" if result.requested_for else ""
    else:
        result.fields = {k: field_text(v) for k, v in result.fields.items()}
    if with_text:
        result.full_text = build_full_text(result)


def request_filters(args, team_ids=()) -> tuple[str, dict[str, str]]:
    path = "/requests" + (f"/{args.state}" if args.state else "")
    params = {"per_page": str(PER_PAGE), "fields": REQUEST_FIELDS, "sort": "id"}
    if args.since:
        params[args.date_field] = f">={args.since}T00:00:00Z"
    # --until is applied locally in search(): the query string takes one condition per field.
    for name in ("service_instance", "status"):
        value = getattr(args, name)
        if value:
            params[name] = value
    if team_ids:
        params["team"] = ",".join(team_ids)
    return path, params


def search(client: XurrentClient, args, log=lambda msg: None) -> list[Result]:
    pattern = make_pattern(args.term, args.regex, args.case_sensitive)
    cache = NotesCache(None if args.no_cache else Path(args.cache_dir))
    notes_suffix = "/public" if args.public_only else ""
    team_ids, team_names = resolve_teams(client, args.team, log)
    args.team_ids = list(team_ids)                     # for the output file names; names learnt below
    wanted_teams = {n.casefold() for n in team_names}
    path, params = request_filters(args, team_ids)
    results, scanned = [], 0

    def get_notes(rid, updated_at):
        key = f"{rid}{notes_suffix.replace('/', '-')}"          # public-only notes are cached separately
        notes = cache.get(key, updated_at)
        if notes is None:
            notes = list(client.paginate(f"/requests/{rid}/notes{notes_suffix}", {"per_page": str(PER_PAGE)}))
            cache.put(key, updated_at, notes)
        return notes

    def candidates():
        """All requests to scan. With team names matched locally, switch to the server-side team
        filter as soon as every named team has been seen once (its id comes with the request)."""
        if not wanted_teams:
            yield from client.paginate(path, params)
            return
        found_ids, seen = {}, set()
        for req in client.paginate(path, params):
            team = req.get("team") or {}
            name = name_of(team).casefold()
            if name in wanted_teams:
                found_ids[name] = str(team.get("id"))
                seen.add(req["id"])
                yield req
                if set(found_ids) == wanted_teams:
                    ids = ",".join(sorted(set(found_ids.values())))
                    args.team_ids = sorted(set(args.team_ids) | set(found_ids.values()))
                    log(f"learnt team id(s) {ids} from the requests; filtering on the server from here")
                    for later in client.paginate(path, dict(params, team=ids)):
                        if later["id"] not in seen:
                            yield later
                    return

    for req in candidates():
        if args.until and str(req.get(args.date_field, ""))[:10] > args.until:
            continue
        if wanted_teams and name_of(req.get("team")).casefold() not in wanted_teams:
            continue
        if args.max_requests and scanned >= args.max_requests:
            log(f"stopping at --max-requests {args.max_requests}")
            break
        scanned += 1
        rid, subject, updated_at = req["id"], req.get("subject") or "", req.get("updated_at", "")
        fields = {cf.get("id"): cf.get("value") for cf in req.get("custom_fields") or []}
        result = Result(
            id=rid, subject=subject, status=req.get("status", ""), created_at=req.get("created_at", ""),
            updated_at=updated_at, team=name_of(req.get("team")), service_instance=name_of(req.get("service_instance")),
            requested_by=name_of(req.get("requested_by")), requested_for=name_of(req.get("requested_for")),
            category=req.get("category") or "", fields=fields,
            subject_match="subject" in args.search_in and bool(pattern.search(subject)),
        )
        for fid, value in fields.items() if "fields" in args.search_in else []:
            text = field_text(value)
            m = pattern.search(text)
            if m:
                result.field_hits.append({"field": fid, "snippet": snippet(text, m)})
        notes = None
        if "notes" in args.search_in:
            notes = get_notes(rid, updated_at)
            for note in notes:
                text = note.get("text") or ""
                m = pattern.search(text)
                if m:
                    result.note_hits.append(NoteHit(
                        note_id=note.get("id"), created_at=note.get("created_at", ""), person=name_of(note.get("person")),
                        internal=bool(note.get("internal")), snippet=snippet(text, m)))
        if result.subject_match or result.field_hits or result.note_hits:
            if not args.no_full_text and notes is None:
                notes = get_notes(rid, updated_at)      # matched on subject or fields: fetch the notes for the export
            finish(result, notes or [], args.redact, with_text=not args.no_full_text)
            results.append(result)
        if scanned % 50 == 0:
            log(f"scanned {scanned} requests, {len(results)} match so far ({client.calls} API calls)")

    log(f"done: scanned {scanned} requests, {len(results)} match ({client.calls} API calls)")
    return results


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------

def print_table(results: list[Result], out=None):
    out = out or sys.stdout   # resolved at call time, so redirected output is honoured
    if not results:
        print("No matching requests.", file=out)
        return
    print(f"{'ID':>9}  {'Created':10}  {'Status':20}  {'Found in':18}  Subject", file=out)
    for r in results:
        print(f"{r.id:>9}  {r.created_at[:10]:10}  {r.status[:20]:20}  {r.where[:18]:18}  {r.subject[:70]}", file=out)
    print(f"\n{len(results)} matching request(s).", file=out)


def filter_tags(args) -> str:
    """The scan filters as file-name parts, e.g. "_since20150101_service4154_team518"."""
    def tag(prefix, values):
        parts = [re.sub(r"[^A-Za-z0-9]+", "-", v.strip().replace("!", "not")).strip("-")
                 for v in str(values).split(",") if v.strip()]
        return f"_{prefix}{'-'.join(parts)[:40]}" if parts else ""
    tags = tag("since", (args.since or "").replace("-", "")) + tag("until", (args.until or "").replace("-", ""))
    tags += tag("service", args.service_instance or "")
    if args.team:                                      # ids where known, else the names as given
        tags += tag("team", ",".join(getattr(args, "team_ids", None) or []) or args.team)
    return tags


def write_files(results: list[Result], args) -> list[Path]:
    """Write JSON (everything), CSV (one row per ticket, with the full text) and a JSONL local database.

    The local database (<name>_localdb.jsonl) has one ticket per line with a combined "text" field and an empty "label",
    ready for annotation and for training or testing a classifier offline.
    """
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", args.term).strip("-")[:40] or "search"
    stem = out_dir / f"dig4me_{datetime.now().strftime('%Y%m%d-%H%M')}_{slug}{filter_tags(args)}"

    as_dicts = [{**r.__dict__, "note_hits": [h.__dict__ for h in r.note_hits], "where": r.where} for r in results]
    meta = {"term": args.term, "regex": args.regex, "case_sensitive": args.case_sensitive, "since": args.since,
            "until": args.until, "date_field": args.date_field, "service_instance": args.service_instance,
            "team": args.team, "status": args.status, "state": args.state, "search_in": sorted(args.search_in),
            "full_text": not args.no_full_text, "redacted": args.redact, "account": args.account,
            "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "version": __version__}
    paths = []

    json_path = stem.with_suffix(".json")
    json_path.write_text(json.dumps({"search": meta, "results": as_dicts}, indent=2, ensure_ascii=False), encoding="utf-8")
    paths.append(json_path)

    csv_path = stem.with_suffix(".csv")
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "created_at", "status", "category", "service_instance", "team", "found_in", "subject",
                    "first_snippet", "note_count", "full_text"])
        for r in results:
            w.writerow([r.id, r.created_at, r.status, r.category, r.service_instance, r.team, r.where, r.subject,
                        (r.field_hits[0]["snippet"] if r.field_hits else r.note_hits[0].snippet if r.note_hits else ""),
                        len(r.notes), r.full_text])
    paths.append(csv_path)

    if not args.no_full_text:
        localdb_path = stem.parent / f"{stem.name}_localdb.jsonl"
        with localdb_path.open("w", encoding="utf-8") as f:
            for r in results:
                f.write(json.dumps({
                    "id": r.id, "created_at": r.created_at, "status": r.status, "category": r.category,
                    "service_instance": r.service_instance, "team": r.team, "subject": r.subject,
                    "fields": {k: v for k, v in r.fields.items() if v}, "notes": r.notes,
                    "text": r.full_text, "label": "",
                }, ensure_ascii=False) + "\n")
        paths.append(localdb_path)
    return paths


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def token_from_keychain(item: str = KEYCHAIN_SERVICE) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["security", "find-generic-password", "-s", item, "-w"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def months_ago(n: int, today=None) -> str:
    """The calendar date n months before today (day clamped to the month's length), as YYYY-MM-DD."""
    today = today or datetime.now().date()
    y, m = divmod(today.year * 12 + (today.month - 1) - n, 12)
    m += 1
    days_in_month = (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return f"{y:04d}-{m:02d}-{min(today.day, days_in_month):02d}"


SEARCH_PARTS = ("subject", "fields", "notes")


def parse_search_in(value: str) -> set[str]:
    parts = {p.strip() for p in value.split(",") if p.strip()}
    bad = parts - set(SEARCH_PARTS)
    if bad or not parts:
        raise argparse.ArgumentTypeError(f"choose from {', '.join(SEARCH_PARTS)} (comma-separated)")
    return parts


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="dig4me", description="Find Xurrent (4me) requests whose subject, form fields or notes contain a search term.")
    p.add_argument("term", help="text to look for (case-insensitive substring unless --regex/--case-sensitive)")
    p.add_argument("--regex", action="store_true", help="treat TERM as a Python regular expression")
    p.add_argument("--case-sensitive", action="store_true", help="match case exactly")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--search-in", type=parse_search_in, default=set(SEARCH_PARTS),
                       help="where to look: any of subject,fields,notes, comma-separated (default: all three)")
    where.add_argument("--subject-only", dest="search_in", action="store_const", const={"subject"},
                       help="only search the subject line (one call per 100 requests)")
    where.add_argument("--no-notes", dest="search_in", action="store_const", const={"subject", "fields"},
                       help="search subject and form fields, not notes (one call per 100 requests)")
    p.add_argument("--public-only", action="store_true", help="only search public notes, skip internal ones")

    g = p.add_argument_group("which requests to scan (filtered by the API)")
    when = g.add_mutually_exclusive_group()
    when.add_argument("--since", help="start date YYYY-MM-DD (default: one year ago)")
    when.add_argument("--months", type=int, help="only the last N calendar months (instead of --since)")
    g.add_argument("--until", help="end date YYYY-MM-DD, inclusive (applied locally)")
    g.add_argument("--date-field", choices=["created_at", "updated_at"], default="created_at",
                   help="date the window applies to (default: created_at)")
    g.add_argument("--service-instance", dest="service_instance",
                   help="service instance id(s), comma-separated, e.g. 4153,4154 for REDCap Standard and DSH")
    g.add_argument("--team", help="team id(s) or exact team name(s), comma-separated, "
                                  "e.g. 518 or \"ISD Endpoint Management Platforms Infrastructure\"")
    g.add_argument("--status", help="status value(s), comma-separated, e.g. completed or !completed")
    g.add_argument("--state", choices=["open", "completed", "assigned_to_me", "assigned_to_my_team",
                                       "requested_by_or_for_me", "waiting_for_me"],
                   help="Xurrent predefined filter")
    g.add_argument("--max-requests", type=int, help="stop after scanning this many requests (for trial runs)")

    c = p.add_argument_group("connection")
    c.add_argument("--api", default=os.environ.get("XURRENT_API", DEFAULT_API), help=f"API base URL (default {DEFAULT_API})")
    c.add_argument("--account", default=os.environ.get("XURRENT_ACCOUNT"), help="Xurrent account id (or XURRENT_ACCOUNT)")
    c.add_argument("--keychain-item", default=os.environ.get("DIG4ME_KEYCHAIN", KEYCHAIN_SERVICE),
                   help=f"macOS keychain item holding the token (default {KEYCHAIN_SERVICE}, or DIG4ME_KEYCHAIN)")

    o = p.add_argument_group("output")
    o.add_argument("--out-dir", default=str(HERE / "output"), help="where JSON and CSV results go (default dig4me/output)")
    o.add_argument("--no-files", action="store_true", help="print the table only; write no files")
    o.add_argument("--no-full-text", action="store_true",
                   help="do not fetch and export every note of the matching requests (cheaper; snippets only)")
    o.add_argument("--redact", action="store_true",
                   help="replace email addresses and the names of the people on each request with placeholders")
    o.add_argument("--cache-dir", default=str(HERE / ".cache" / "notes"), help="notes cache (default dig4me/.cache/notes)")
    o.add_argument("--no-cache", action="store_true", help="always fetch notes from the API")
    o.add_argument("-q", "--quiet", action="store_true", help="no progress messages")
    p.add_argument("--version", action="version", version=f"dig4me {__version__}")

    args = p.parse_args(argv)
    if args.months is not None:
        if args.months < 1:
            p.error("--months must be 1 or more")
        args.since = months_ago(args.months)
    elif not args.since:
        args.since = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
    for name in ("since", "until"):
        value = getattr(args, name)
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                p.error(f"--{name} must be YYYY-MM-DD")
    if args.regex:
        try:
            re.compile(args.term)
        except re.error as e:
            p.error(f"invalid regular expression: {e}")
    return args


def main(argv=None, transport=urllib_transport, sleep=time.sleep) -> int:
    args = parse_args(argv)
    log = (lambda msg: None) if args.quiet else (lambda msg: print(f"[dig4me] {msg}", file=sys.stderr))
    token = os.environ.get("XURRENT_TOKEN") or token_from_keychain(args.keychain_item)
    if not token:
        print(f"dig4me: no token. Set XURRENT_TOKEN, or store it in the keychain item '{args.keychain_item}' "
              "(see dig4me_Technical_Document.docx).", file=sys.stderr)
        return 2
    if not args.account:
        print("dig4me: no account id. Set XURRENT_ACCOUNT or pass --account.", file=sys.stderr)
        return 2

    client = XurrentClient(args.api, token, args.account, transport=transport, sleep=sleep, log=log)
    try:
        results = search(client, args, log=log)
    except ApiError as e:
        print(f"dig4me: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ndig4me: interrupted", file=sys.stderr)
        return 130

    print_table(results)
    if results and not args.no_files:
        for path in write_files(results, args):
            log(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
