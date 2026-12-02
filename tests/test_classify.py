"""Offline tests for classify.py, on made-up tickets.

Run from the dig4me folder:  python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import classify  # noqa: E402

SPEC, CATS = classify.load_rules(classify.HERE / "categories.json")


def ticket(subject, requester="", support="", fields=None, label=""):
    notes = []
    if requester:
        notes.append({"role": "requester", "text": requester})
    if support:
        notes.append({"role": "support", "text": support})
    return {"id": abs(hash(subject)) % 10**7, "subject": subject, "fields": fields or {}, "notes": notes,
            "category": "rfc", "created_at": "2026-10-01", "label": label}


def predict(t):
    return classify.score_ticket(t, CATS, SPEC)


class RulesTests(unittest.TestCase):
    def test_rules_file_is_valid(self):
        ids = [c.id for c in CATS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("access_request", ids)
        self.assertTrue(all(c.rules or c.field_signals for c in CATS))

    def test_examples(self):
        cases = {
            "login_account": ticket("Forgot my password", "I cannot log in to REDCap any more."),
            "external_module": ticket("Install the reCAPTCHA external module", "Please enable it for our survey."),
            "user_rights": ticket("Add a colleague to my project", "Please add a new user with full access."),
            "project_setup": ticket("New REDCap project", "Please create a new project for study 01462."),
            "project_delete": ticket("Delete REDCap project", "Please delete the project, the study has ended."),
            "project_status": ticket("Move to production", "We are ready to move the project to production."),
            "instrument_design": ticket("Branching logic question", "My branching logic on the instrument fails."),
            "data_export_import": ticket("Exporting data", "How do I export my data as CSV?"),
            "instance_transfer": ticket("Move project from Standard to DSH", "We built it on REDCap Standard."),
        }
        for expected, t in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(predict(t)["predicted"], expected, predict(t)["scores"])

    def test_access_form_signal(self):
        t = ticket("REDCap (Data Safe Haven Version) - Request access",
                   fields={"full_access_users": "x", "name_for_redcap_project": "y", "caseref_number_after_ig_": "1"})
        r = predict(t)
        self.assertEqual(r["predicted"], "access_request")
        self.assertIn("field:full_access_users", r["evidence"])

    def test_support_text_counts_less_than_requester_text(self):
        t = ticket("Question", "Our survey invitations are not being sent.", "Have you tried to reset your password?")
        self.assertEqual(predict(t)["predicted"], "survey_distribution")

    def test_field_names_are_not_keywords(self):
        t = ticket("Hello", fields={"caseref_number_after_ig_": "12345"})
        r = predict(t)
        self.assertNotIn("governance", r["scores"])
        self.assertEqual(r["predicted"], "unclassified")

    def test_verification_and_logged_in_mean_login(self):
        self.assertEqual(predict(ticket("Verification code", "I never got the code."))["predicted"], "login_account")
        self.assertEqual(predict(ticket("Help", "I keep getting logged out of the system."))["predicted"], "login_account")

    def test_rules_0_4_0_fixes(self):
        em_alert = ticket("REDCap External Module Error", "REDCap: An error occurred in an external module. "
                          "See the Recent Errors page for details. Error emails will be limited.")
        self.assertEqual(predict(em_alert)["predicted"], "system_alert")
        ban = ticket("REDCap IP banned", "The IP address was permanently banned from REDCap due to suspected abuse. "
                     "To un-ban it, run the SQL query below: delete from redcap_ip_banned")
        self.assertEqual(predict(ban)["predicted"], "system_alert")
        mycap = ticket("[REDCap] Request to enable MyCap", "A user requested that MyCap be enabled in the following project.")
        self.assertEqual(predict(mycap)["predicted"], "mobile_app")
        # the service name is not a Standard-to-DSH move, and an email disclaimer is not a fault
        form = ticket("REDCap (Standard Version) - Request access", "If you received this email in error, delete it.",
                      fields={"full_access_users": "x", "name_for_redcap_project": "y"})
        r = predict(form)
        self.assertEqual(r["predicted"], "access_request")
        self.assertNotIn("instance_transfer", r["scores"])
        self.assertNotIn("technical_fault", r["scores"])
        self.assertEqual(predict(ticket("Install an external module", "Please install the module."))["predicted"],
                         "external_module")

    def test_unclassified_below_min_score(self):
        self.assertEqual(predict(ticket("Hello", "Thanks a lot."))["predicted"], "unclassified")


class CliTests(unittest.TestCase):
    def test_run_writes_files_and_reports_agreement(self):
        tmp = Path(tempfile.mkdtemp())
        localdb = tmp / "dig4me_test_localdb.jsonl"
        rows = [ticket("Forgot my password", "cannot log in", label="login_account"),
                ticket("Delete REDCap project", "please delete the project", label="project_status"),
                ticket("Hello", "Thanks")]
        localdb.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = classify.main([str(localdb), "--terms", "5"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Hand labels: 2; rules agree on 1 (50%)", text)
        self.assertIn("labelled 'project_status' but predicted 'project_delete': 1", text)
        self.assertTrue((tmp / "dig4me_test_classified.jsonl").exists())
        self.assertTrue((tmp / "dig4me_test_classified.csv").exists())


    def test_show_accepts_any_case_and_rejects_unknown(self):
        tmp = Path(tempfile.mkdtemp())
        localdb = tmp / "dig4me_test_localdb.jsonl"
        localdb.write_text(json.dumps(ticket("Hello", "Thanks")) + "\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(classify.main([str(localdb), "--show", "Unclassified", "--no-files"]), 0)
        self.assertIn("Tickets classified as unclassified:", out.getvalue())
        self.assertIn("Hello", out.getvalue())
        with redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                classify.main([str(localdb), "--show", "no_such_category"])
        self.assertIn("Use one of:", err.getvalue())

    def test_missing_localdb_file_is_a_clear_error(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                classify.main(["no_such_localdb.jsonl"])
        self.assertIn("no such local database file", err.getvalue())

    def test_domains(self):
        domains = {d["id"] for d in SPEC["domains"]}
        self.assertEqual(len(domains), 6)
        self.assertTrue(all(c.domain in domains for c in CATS), "every category has a known domain")
        groups = classify.layout(SPEC, CATS)
        self.assertEqual([g[0] for g in groups][:2], ["misc", "user_management"])
        self.assertEqual(groups[-1], ("", "", ["unclassified"]))
        tmp = Path(tempfile.mkdtemp())
        localdb = tmp / "dig4me_dom_localdb.jsonl"
        rows = [dict(ticket("Forgot my password", "cannot log in"), instance="DSH"),
                dict(ticket("Add a colleague to my project", "Please add a new user with full access."), instance="Standard"),
                dict(ticket("Hello", "Thanks"), instance="DSH")]
        localdb.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            classify.main([str(localdb), "--by", "instance"])
        self.assertIn("[User Management]", out.getvalue())
        cls = [json.loads(l) for l in (tmp / "dig4me_dom_classified.jsonl").read_text().splitlines()]
        self.assertEqual([c["domain"] for c in cls], ["user_management", "user_management", ""])
        by = (tmp / "dig4me_dom_classified_by_instance.csv").read_text().splitlines()
        self.assertTrue(by[0].startswith("level,domain,domain_name,category,category_name"))
        dom_rows = [l for l in by if l.startswith("domain,user_management")]
        self.assertEqual(len(dom_rows), 1)
        self.assertIn("User Management total", dom_rows[0])

if __name__ == "__main__":
    unittest.main()
