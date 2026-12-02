# REDCap ticket analysis

Three small tools for studying REDCap support tickets: collecting them from MyServices, adding the older RemedyForce history, and sorting them into support categories. Everything runs locally on laptop (except, of course, for the read-only MyServices API calls that `dig4me.py` makes).

| Tool | What it does |
|---|---|
| `dig4me.py` | Searches MyServices requests by keyword in the subject, form fields and notes, filtered by date, service instance, team or status. Writes JSON, CSV and a local database (`<name>_localdb.jsonl`, one ticket per line). |
| `remedyforce.py` | Turns RemedyForce ticket export (currently in Excel) into the same local database format, and can combine it with dig4me local databases (`--with-localdb`). |
| `classify.py` | Sorts the tickets in a local database into 17 support categories in 6 skill domains, using the keyword rules in `categories.json`. |

## Quick start

```sh
# 1. Collect: every ticket of REDCap DSH (service instance 4154) since MyServices went live
export XURRENT_ACCOUNT=myservices-isd
python3 dig4me.py "" --service-instance 4154 --since 2024-08-01 --subject-only

# 2. Optional: add the RemedyForce history and combine
python3 remedyforce.py "output/EMP_RemedyForce_REDCap_Tickets_2015-2024.xlsx" \
    --with-localdb output/dig4me_20261118-1500_search_since20240801_service4154_localdb.jsonl

# 3. Classify (counts by category and skill domain, broken down by a ticket field)
python3 classify.py output/dig4me_20261118-1500_search_since20240801_service4154_localdb.jsonl --by instance
```

Run any tool with `--help` for all options. The file names above are examples: use the names your own runs print.

**Token.** dig4me needs a MyServices personal access token with read access to Requests, Notes and Me. Store it in the macOS keychain (item `dig4me-xurrent2`, the default) or set `XURRENT_TOKEN`. Never put a token in a file in this folder.

**Classifier rules.** The categories, keyword rules, section weights and skill domains are in `categories.json`, which can be edited without touching the code. Each ticket is read in four parts: subject, form, requester's messages, support's replies. Each tell-tale word found earns points (3, 2, 2 and 1). The category with most points wins if it has at least 2, otherwise the ticket is "Unclassified".

## Data protection

- Tickets contain personal data. Outputs go to `output/` and the notes cache to `.cache/`. Keep them on your own machine and delete them when done. The `.gitignore` here only lets the code, rules and tests into the repository, so these folders cannot be committed by accident.
- Do not send ticket text to any cloud service or frontier LLM without IG approval. Always do a DPIA first.
- Important: Go easy on the live system, as we don't want to overload it. Start with narrow filters (dates, service instance, team), and run fuller-history collections only when you need them. dig4me respects the Xurrent API's rate limits and caches notes.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests use made-up tickets only and run offline.
