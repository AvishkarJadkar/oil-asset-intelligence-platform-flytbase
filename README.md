# Asset Intelligence Copilot

A chat copilot for oil field operators. It answers plain-English questions from inspections, repair
records, free-text repair reports, operator notes, manuals and SOPs, and shows the evidence behind
each answer. I built it for the FlytBase Hack Day (October 2026).

The dataset is synthetic: 600 wells, 125,198 inspections, 17,415 maintenance jobs and 4,437 repair
reports. The original brief is in [CHALLENGE.md](CHALLENGE.md).

## What it handles

- **Rules from documents.** Response deadlines, bypass approvals, recall lots and regulator
  requirements are applied to the records, with the source named.
- **Evidence that disagrees.** When an inspection and an operator's note conflict, the copilot follows
  the SOP's precedence rule and labels the result "unconfirmed" where needed.
- **Who said what.** A supervisor's first-hand report about their own well is used and attributed.
  Second-hand claims are saved but don't change the facts.
- **Private preferences.** One person's sorting or currency format never changes anyone else's answers.
- **Missing data.** Asked for reservoir pressure or oil volume, it says neither is recorded instead of
  estimating.

## Run it

Needs Python 3.12 or later.

```bash
pip install fastapi uvicorn pytest
python ingest.py test-data/dataset   # builds asset_copilot.db, takes a few minutes
python server.py                     # http://localhost:8000
```

To use the smaller sample dataset, run `python ingest.py` with no path. Set `COPILOT_DB` to use a
different database file.

## Test it

```bash
python -m pytest tests -q
```

- `tests/test_example_questions.py` checks the sample dataset against answers the organisers published
  in [03-evaluation-queries.md](03-evaluation-queries.md).
- `tests/test_field_analysis.py` compares answers to the final questions with the raw dataset files. It
  also edits the data, for example adding a visit or extending an approval, and checks that the answer
  changes. The organisers have not published an answer key for these questions.

## How it works

```
Browser UI  ->  FastAPI (server.py)  ->  CopilotEngine (copilot_agent.py)
                                            |- field_analysis.py  questions spanning records and rules
                                            |- agent_tools.py     single-well and single-area lookups
                                            `- SQLite             records, documents, memory, corrections
```

`ingest.py` loads the dataset. `a2ui_builder.py` turns results into cards, tables, charts and maps.

A well counts as producing when its wellhead is warmer than the air by at least 15 °C (T200), 20 °C
(T350) or 25 °C (T500). Wells that changed type use the limit for their type on that date.

## Known limits

- **Questions are matched by pattern, not by a language model.** Figures are computed each time, but
  unusual wording may miss the right analysis.
- **The repair ranking is a judgement.** It uses stated criteria and has not been validated as a
  forecast, because warning notes only cover about 11 weeks.
- **There is no login.** The user is picked from a list, so the privacy rules are a demonstration.

## Changes since the Hack Day

The version submitted on 17 October 2026 used prewritten text for most of the 11 final questions, and
some of it was wrong. `field_analysis.py` replaces it with computed answers. The main corrections:

| Question | Submitted | Computed |
|---|---|---|
| Wells where inspection and notes conflict | 5 | 10 |
| Main causes of long shut-ins | Weather and parts; crews and contractors under 3% | Contractors 33%, crews 27%, weather 22%, parts 18% |
| Hotter region | Southeast, because of geology | None, once wells of the same type are compared |
| T500 producing limit | 15 °C | 25 °C, as the manual says |

The example questions also had faults. "Today" was fixed at 16 October 2026, corrections were saved
against the newest inspection instead of the date given, and several questions were routed to the wrong
answer.

[FINAL_QUESTIONS_ANSWERS.md](FINAL_QUESTIONS_ANSWERS.md) is kept as the original submission.

## License

[MIT](LICENSE)
