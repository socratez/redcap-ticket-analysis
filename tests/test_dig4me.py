"""Offline tests for dig4me: a fake Xurrent API stands in for the real one, so nothing leaves the machine.

Run from the dig4me folder:  python3 -m unittest discover -s tests -v
"""
import io
import json
import re
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dig4me  # noqa: E402

API = "https://api.example.test/v1"


class FakeApi:
    """Serves /requests and /requests/:id/notes from in-memory data, in pages of `page_size`."""

    TEAMS = [{"id": 518, "name": "ISD Endpoint Management Platforms Infrastructure"},
             {"id": 777, "name": "ARC Research Data Stewards"}]

    def __init__(self, requests, notes, page_size=2, fail_first=None, teams_allowed=True):
        self.requests, self.notes, self.page_size = requests, notes, page_size
        self.fail_first = list(fail_first or [])   # statuses to return before succeeding, e.g. [429]
        self.teams_allowed = teams_allowed         # False: /teams answers 401, like a token without Teams scope
        self.seen = []

    def __call__(self, url, headers):
        self.seen.append((url, dict(headers)))
        if self.fail_first:
            return self.fail_first.pop(0), {"Retry-After": "3"}, b'{"message": "Too Many Requests"}'
        parsed = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path[len("/v1"):]
        if path == "/requests":
            records = self.requests
            if ">=" in query.get("created_at", ""):
                since = query["created_at"][2:12]
                records = [r for r in records if r["created_at"][:10] >= since]
            if "service_instance" in query:
                wanted = set(query["service_instance"].split(","))
                records = [r for r in records if str(r["service_instance"]["id"]) in wanted]
            if "team" in query:
                wanted = set(query["team"].split(","))
                records = [r for r in records if str(r["team"]["id"]) in wanted]
        elif path == "/teams":
            if not self.teams_allowed:
                return 401, {}, b'{"message": "Unauthorized"}'
            records = [t for t in self.TEAMS if t["name"] == query.get("name")]
        elif path.startswith("/requests/") and "/notes" in path:
            rid = int(path.split("/")[2])
            records = self.notes.get(rid, [])
            if path.endswith("/public"):
                records = [n for n in records if not n.get("internal")]
        else:
            return 404, {}, b'{"message": "Not Found"}'
        page = int(query.get("page", "1"))
        chunk = records[(page - 1) * self.page_size: page * self.page_size]
        headers = {"x-ratelimit-remaining": "3000", "x-ratelimit-reset": "0"}
        if page * self.page_size < len(records):
            next_q = dict(query, page=str(page + 1))
            headers["link"] = f'<{API}{path}?{urllib.parse.urlencode(next_q)}>; rel="next"'
        return 200, headers, json.dumps(chunk).encode()


def req(rid, subject, created="2026-10-01T09:00:00Z", si=4154, custom_fields=None, team=None):
    return {"id": rid, "subject": subject, "status": "completed", "created_at": created, "custom_fields": custom_fields or [],
            "updated_at": created, "team": team or {"id": 518, "name": "ISD Endpoint Management Platforms Infrastructure"},
            "service_instance": {"id": si, "name": "REDCap (Data Safe Haven Version)"},
            "requested_by": {"id": 9, "name": "A Researcher"}}


def note(nid, text, internal=False, person="Support Person", created="2026-10-02T10:00:00Z"):
    return {"id": nid, "text": text, "created_at": created, "medium": "default",
            "person": {"id": 2, "name": person}, "internal": internal}


REQUESTS = [
    req(101, "Please install the CAPTCHA external module"),
    req(102, "Forgot my password"),
    req(103, "New project for study 01462"),
    req(104, "Old ticket", created="2024-01-01T00:00:00Z"),
    req(105, "Standard instance question", si=4153),
    req(107, "REDCap question for the data stewards", team={"id": 777, "name": "ARC Research Data Stewards"}),
    req(106, "REDCap (Data Safe Haven Version) - Request access",
        custom_fields=[{"id": "name_for_redcap_project", "value": "Hearing Aid Trial survey"},
                       {"id": "full_access_users", "value": None}]),
]
NOTES = {
    101: [note(1, "Original description: we need Google reCAPTCHA on our survey. "
                  "Contact me at a.researcher@ucl.ac.uk. Thanks, A Researcher",
               person="A Researcher", created="2026-10-01T09:00:00Z"),
          note(9, "Dear A Researcher, CAPTCHA is switched off in the DSH. Regards, Support Person")],
    102: [note(2, "Hello, I cannot log in."), note(3, "Reset done.")],
    103: [note(4, "Need an External Module for date validation."), note(5, "internal: check module code", internal=True)],
    104: [note(6, "external module mention in an old ticket")],
    105: [note(7, "Nothing relevant here")],
    106: [note(8, "Access granted.")],
}


def run(argv, api, tmp):
    out = io.StringIO()
    with redirect_stdout(out):
        code = dig4me.main(argv + ["--api", API, "--account", "test", "--out-dir", str(tmp / "out"),
                                   "--cache-dir", str(tmp / "cache"), "-q"],
                           transport=api, sleep=lambda s: None)
    return code, out.getvalue()


class Dig4meTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = dict(dig4me.os.environ)
        dig4me.os.environ["XURRENT_TOKEN"] = "dummy-token"

    def tearDown(self):
        dig4me.os.environ.clear()
        dig4me.os.environ.update(self.env)

    def test_matches_subject_and_notes_case_insensitively(self):
        api = FakeApi(REQUESTS, NOTES)
        code, out = run(["external module", "--since", "2026-01-01"], api, self.tmp)
        self.assertEqual(code, 0)
        self.assertIn("101", out)          # subject
        self.assertIn("103", out)          # note, different case
        self.assertNotIn("  104  ", out)   # outside the date window
        self.assertNotIn("102", out)

    def test_headers_and_pagination(self):
        api = FakeApi(REQUESTS, NOTES, page_size=1)
        run(["password", "--since", "2026-01-01", "--no-files"], api, self.tmp)
        urls = [u for u, _ in api.seen]
        self.assertTrue(any("page=2" in u for u in urls), "followed the Link rel=next header")
        _, headers = api.seen[0]
        self.assertEqual(headers["Authorization"], "Bearer dummy-token")
        self.assertEqual(headers["X-Xurrent-Account"], "test")

    def test_service_instance_filter_and_internal_notes(self):
        api = FakeApi(REQUESTS, NOTES)
        _, out = run(["module", "--since", "2026-01-01", "--service-instance", "4154", "--public-only", "--no-files"],
                     api, self.tmp)
        self.assertIn("103", out)
        self.assertNotIn("105", out)
        self.assertTrue(any(u.split("?")[0].endswith("/notes/public") for u, _ in api.seen))

    def test_regex_and_subject_only(self):
        api = FakeApi(REQUESTS, NOTES)
        _, out = run([r"(re)?captcha", "--regex", "--since", "2026-01-01", "--subject-only", "--no-files",
                      "--no-full-text"],
                     api, self.tmp)
        self.assertIn("101", out)
        self.assertFalse(any("/notes" in u for u, _ in api.seen), "no notes fetched with --subject-only")

    def test_retries_after_429(self):
        api = FakeApi(REQUESTS, NOTES, fail_first=[429, 503])
        waits = []
        out = io.StringIO()
        with redirect_stdout(out):
            code = dig4me.main(["captcha", "--since", "2026-01-01", "--api", API, "--account", "t", "--no-files",
                                "--no-cache", "-q"], transport=api, sleep=waits.append)
        self.assertEqual(code, 0)
        self.assertEqual(waits[:2], [3.0, 3.0])
        self.assertIn("101", out.getvalue())

    def test_auth_error_is_reported(self):
        def denied(url, headers):
            return 401, {}, b'{"message": "Unauthorized"}'
        code, _ = run(["x", "--no-files"], denied, self.tmp)
        self.assertEqual(code, 1)

    def test_cache_avoids_refetching_notes(self):
        api = FakeApi(REQUESTS, NOTES)
        run(["module", "--since", "2026-01-01", "--no-files"], api, self.tmp)
        first = sum("/notes" in u for u, _ in api.seen)
        api.seen.clear()
        run(["module", "--since", "2026-01-01", "--no-files"], api, self.tmp)
        self.assertGreater(first, 0)
        self.assertEqual(sum("/notes" in u for u, _ in api.seen), 0)

    def _outputs(self):
        files = {f.name.split("_")[-1] if f.name.endswith(".jsonl") else f.suffix: f
                 for f in (self.tmp / "out").iterdir()}
        return files

    def test_output_files_carry_full_text(self):
        api = FakeApi(REQUESTS, NOTES)
        run(["external module", "--since", "2026-01-01"], api, self.tmp)
        files = self._outputs()
        self.assertEqual(sorted(files), [".csv", ".json", "localdb.jsonl"])
        data = json.loads(files[".json"].read_text())
        self.assertEqual(data["search"]["term"], "external module")
        r103 = next(r for r in data["results"] if r["id"] == 103)
        self.assertEqual(len(r103["notes"]), 2, "all notes, not only the matching one")
        self.assertIn("internal: check module code", r103["full_text"])
        self.assertNotIn("url", r103)
        header = files[".csv"].read_text().splitlines()[0].split(",")
        self.assertIn("full_text", header)
        self.assertNotIn("url", header)
        localdb = [json.loads(l) for l in files["localdb.jsonl"].read_text().splitlines()]
        self.assertEqual({c["id"] for c in localdb}, {101, 103})
        self.assertTrue(all(c["label"] == "" and c["text"].startswith("Subject: ") for c in localdb))

    def test_subject_match_still_exports_notes(self):
        api = FakeApi(REQUESTS, NOTES)
        run(["captcha", "--since", "2026-01-01", "--subject-only"], api, self.tmp)
        notes_calls = [u for u, _ in api.seen if "/notes" in u]
        self.assertEqual(len(notes_calls), 1, "notes fetched only for the one matching request")
        localdb = json.loads(self._outputs()["localdb.jsonl"].read_text().splitlines()[0])
        self.assertEqual(localdb["notes"][0]["role"], "requester")
        self.assertEqual(localdb["notes"][1]["role"], "support")

    def test_no_full_text_skips_notes(self):
        api = FakeApi(REQUESTS, NOTES)
        run(["captcha", "--since", "2026-01-01", "--subject-only", "--no-full-text"], api, self.tmp)
        self.assertFalse(any("/notes" in u for u, _ in api.seen))
        self.assertNotIn("localdb.jsonl", self._outputs())

    def test_redact(self):
        api = FakeApi(REQUESTS, NOTES)
        run(["captcha", "--since", "2026-01-01", "--redact"], api, self.tmp)
        text = self._outputs()["localdb.jsonl"].read_text()
        for leaked in ("a.researcher@ucl.ac.uk", "A Researcher", "Support Person"):
            self.assertNotIn(leaked, text)
        self.assertIn("[email]", text)
        self.assertIn("Dear [requester]", text)
        self.assertIn("Regards, [support]", text)
        data = json.loads(self._outputs()[".json"].read_text())
        self.assertTrue(data["search"]["redacted"])
        self.assertTrue(all(n["author"] == "" for r in data["results"] for n in r["notes"]))

    def test_public_only_notes_cached_separately(self):
        api = FakeApi(REQUESTS, NOTES)
        run(["module", "--since", "2026-01-01", "--public-only", "--no-files"], api, self.tmp)
        api.seen.clear()
        _, out = run(["internal: check", "--since", "2026-01-01", "--no-files"], api, self.tmp)
        self.assertIn("103", out, "internal note found: the public-only cache was not reused")

    def test_form_fields_are_searched(self):
        api = FakeApi(REQUESTS, NOTES)
        _, out = run(["hearing aid", "--since", "2026-01-01", "--no-notes", "--no-files"], api, self.tmp)
        self.assertIn("106", out)
        self.assertIn("1 field(s)", out)

    def test_subject_only_ignores_fields_and_notes(self):
        api = FakeApi(REQUESTS, NOTES)
        _, out = run(["hearing aid", "--since", "2026-01-01", "--subject-only", "--no-files"], api, self.tmp)
        self.assertIn("No matching requests", out)          # only in a form field
        _, out = run(["redcap", "--since", "2026-01-01", "--subject-only", "--no-files", "--no-full-text"],
                     api, self.tmp)
        self.assertIn("106", out)
        self.assertFalse(any("/notes" in u for u, _ in api.seen))

    def test_team_name_resolved_on_server(self):
        api = FakeApi(REQUESTS, NOTES)
        _, out = run(["redcap", "--since", "2026-01-01", "--subject-only", "--no-files",
                      "--team", "ISD Endpoint Management Platforms Infrastructure"], api, self.tmp)
        self.assertIn("106", out)
        self.assertNotIn("107", out)                         # other team
        self.assertTrue(any("team=518" in u for u, _ in api.seen))

    def test_team_name_falls_back_to_local_match(self):
        api = FakeApi(REQUESTS, NOTES, teams_allowed=False)
        code, out = run(["redcap", "--since", "2026-01-01", "--subject-only", "--no-files",
                         "--team", "ISD Endpoint Management Platforms Infrastructure"], api, self.tmp)
        self.assertEqual(code, 0)
        self.assertIn("106", out)
        self.assertNotIn("107", out)
        # the team's id is learnt from the first matching request, then filtered on the server
        self.assertTrue(any("team=518" in u for u, _ in api.seen))
        self.assertEqual(out.count("  106  "), 1, "no request reported twice after the switch")

    def test_unknown_team_name_is_an_error(self):
        code, _ = run(["x", "--team", "No Such Team", "--no-files"], FakeApi(REQUESTS, NOTES), self.tmp)
        self.assertEqual(code, 1)

    def test_file_names_carry_the_filters(self):
        def names(argv, **kw):
            tmp = Path(tempfile.mkdtemp())
            run(argv, FakeApi(REQUESTS, NOTES, **kw), tmp)
            return sorted(f.name for f in (tmp / "out").iterdir())
        files = names(["", "--subject-only", "--since", "2015-01-01", "--service-instance", "4153,4154"])
        self.assertEqual(len(files), 3)
        self.assertTrue(all(re.match(r"dig4me_\d{8}-\d{4}_search_since20150101_service4153-4154[._]", f) for f in files), files)
        self.assertTrue(any(f.endswith("_localdb.jsonl") for f in files))
        # a team given by name is named by its id, whether looked up or learnt from the tickets
        for allowed in (True, False):
            files = names(["REDCap", "--subject-only", "--since", "2026-01-01", "--until", "2026-12-31",
                           "--team", "ISD Endpoint Management Platforms Infrastructure"], teams_allowed=allowed)
            self.assertTrue(all(re.match(r"dig4me_\d{8}-\d{4}_REDCap_since20260101_until20261231_team518[._]", f) for f in files),
                            files)

    def test_months_ago(self):
        from datetime import date
        self.assertEqual(dig4me.months_ago(3, date(2026, 11, 17)), "2026-08-17")
        self.assertEqual(dig4me.months_ago(3, date(2026, 5, 31)), "2026-02-28")
        self.assertEqual(dig4me.months_ago(12, date(2026, 1, 15)), "2025-01-15")
        api = FakeApi(REQUESTS, NOTES)
        run(["x", "--months", "3", "--subject-only", "--no-files"], api, self.tmp)
        self.assertIn("created_at=%3E%3D" + dig4me.months_ago(3), api.seen[0][0])

    def test_missing_token(self):
        dig4me.os.environ.pop("XURRENT_TOKEN", None)
        dig4me.token_from_keychain = lambda item=None: None
        code, _ = run(["x"], FakeApi([], {}), self.tmp)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
