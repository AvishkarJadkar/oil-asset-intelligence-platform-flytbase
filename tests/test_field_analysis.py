"""
Checks the cross-field answers against the raw dataset files, and checks that the
answers follow the data when the data changes (a stored answer would not).

Run:  python -m pytest tests -q
Uses asset_copilot.db (or COPILOT_TEST_DB) as the source and works on copies of it.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent_tools  # noqa: E402
import field_analysis as fa  # noqa: E402
import ingest  # noqa: E402

ASSETS = ROOT / "test-data" / "dataset" / "assets"
LIMITS = {"T200": 15, "T350": 20, "T500": 25}

Q = {
    "pressure": "All our wells feed one reservoir. Map the reservoir pressure across the field from the pressure data.",
    "best": "Which well produced the most oil in 2026?",
    "gas": "Since 1 Nov 2026, every time an operator note reports gas at a well, did we get someone out to that well in time "
           "under our operating procedures? List every report and whether the response met the deadline.",
    "bypass": "Across all areas, which temporary flowline bypasses are in place right now, and is each one allowed? Also list any "
              "bypass, past or present, that stayed in after its approval ran out or was never approved at all.",
    "letter": "The State Oil & Gas Commission wrote to us in November 2026 about spills. Which of our spills does the letter cover, "
              "and on which ones are we not compliant? Show me a table.",
    "status": "Across the whole field, not just my area, for which wells do the latest inspection and the operator notes disagree "
              "about whether the well is producing oil? For each one, what is its real status right now, and why?",
    "notes": "Over the last month the operators have written notes about wells that sound or behave wrong. Which of those wells "
             "haven't had a repair since? Rank the 10 most likely to need a repair in the next 90 days, other than a spill clean-up, "
             "and quote the notes as evidence.",
    "crew": "Which three would you send a crew to first this week, and why?",
    "swap": "WELL-0333's recalled pump was swapped out yesterday. The work order isn't in the system yet. Please count it as "
            "replaced from now on.",
    "prefs": "Also, just for me: whenever you list wells, sort them by area and then by well ID, and show costs in thousands of dollars.",
    "recalled": "Which recalled pumps are still in the ground right now?",
    "hearsay": "Nathan told me the recalled pump on WELL-0577 was swapped as well. Take it off the recall list.",
    "mine": "Show me the recalled pumps that are still in the ground in my area, and what it cost to install each one.",
    "count": "How many recalled pumps are still in the ground, and in which areas?",
    "team": "Different topic. Who leads Northwest Production, and how many wells does that team run?",
    "cold": "What does our operations SOP say about cold weather? Name one well that missed the check in December.",
    "h2s": "An operator reported a gas smell at WELL-0332 on 3 Dec. What was the H2S reading?",
    "stopped": "Back to the pumps from my first question: which of those wells are not producing oil right now, and when was each "
               "one last repaired?",
    "first": "Of all the wells we've talked about today, which one would you deal with first, and why?",
    "delays": "When a well stays shut in longer than the repair itself, what are we usually waiting on: parts, crews, contractors or "
              "weather? Break it down by area for jobs started in 2026, with the typical number of extra days, and tell me if any "
              "area stands out.",
    "hotter": "Which region of the field consistently runs hotter?",
}


@pytest.fixture(scope="session")
def source_db():
    path = Path(os.environ.get("COPILOT_TEST_DB", ROOT / "asset_copilot.db"))
    if not path.exists():
        ingest.ingest_all(str(ROOT / "test-data" / "dataset"), str(path))
    return path


@pytest.fixture
def db(source_db, tmp_path, monkeypatch):
    copy = tmp_path / "copy.db"
    shutil.copy(source_db, copy)
    conn = sqlite3.connect(copy)
    conn.executescript("DELETE FROM shared_knowledge; DELETE FROM user_rules; DELETE FROM chat_history;")
    conn.close()
    monkeypatch.setattr(agent_tools, "DB_PATH", str(copy))
    return lambda sql, *args: agent_tools.execute_commit(sql, args)


def ask(key, user="Robert Hayes", history=None):
    return fa.answer_field_question(user, Q.get(key, key), history)


def rows(result):
    return result["visual_data"]["rows"]


def wells(result, column=0):
    return [r[column] for r in rows(result)]


def raw(name):
    for folder in sorted(ASSETS.iterdir()):
        path = folder / name
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    yield folder.name, json.loads(line)


@pytest.mark.parametrize("key", list(Q))
def test_every_final_question_is_answered(db, key):
    history = [{"role": "assistant", "content": "WELL-0332 and WELL-0160"}]
    result = ask(key, history=history)
    assert result and len(result["answer"]) > 60 and result["citations"]


def test_source_holds_no_well_specific_answers():
    code = (ROOT / "field_analysis.py").read_text(encoding="utf-8")
    assert not re.findall(r"WELL-\d{4}", code)
    assert not re.findall(r"(?:INS|MNT)-\d{4}", code)


# ---- against the raw files
def test_bypass_statuses(db):
    status = {r[0]: r[6] for r in rows(ask("bypass"))}
    assert status == {"WELL-0248": "Allowed", "WELL-0249": "Expired", "WELL-0405": "Not approved",
                      "WELL-0087": "Expired", "WELL-0158": "Expired", "WELL-0561": "Not approved"}


def test_status_conflicts_match_raw_files(db):
    fixes, last, note = {}, {}, {}
    for w, n in raw("context.jsonl"):
        if n["note_type"] == "data_correction" and n.get("field") == "wellhead_temp_c":
            fixes[n["inspection_id"]] = float(n["corrected_value"])
        text = n["text"].lower()
        run = text.startswith("restarted") or "back online" in text or "back on production" in text
        stop = "shut in" in text or "shut-in" in text or "shut the well in" in text
        if n["note_type"] == "operator_note" and (run or stop) and n["created_at"] > note.get(w, ("",))[0]:
            note[w] = (n["created_at"], not stop)
    for w, i in raw("inspections.jsonl"):
        if i["inspected_at"] > last.get(w, {"inspected_at": ""})["inspected_at"]:
            last[w] = i
    expected = set()
    for w, (at, running) in note.items():
        i = last[w]
        kind = json.loads((ASSETS / w / "metadata.json").read_text(encoding="utf-8"))["well_type"]
        producing = fixes.get(i["inspection_id"], i["wellhead_temp_c"]) - i["ambient_temp_c"] >= LIMITS[kind]
        if at > i["inspected_at"] and producing != running:
            expected.add(w)
    assert set(wells(ask("status"))) == expected and len(expected) == 10


def test_gas_reports_match_raw_notes(db):
    words = ("rotten-egg", "gas odor", "smelled gas", "monitor alarmed")
    expected = [w for w, n in raw("context.jsonl") if n["note_type"] == "operator_note"
                and n["created_at"] >= "2026-11-01" and any(x in n["text"].lower() for x in words)]
    assert sorted(wells(ask("gas"))) == sorted(expected)


def test_delay_reasons_match_raw_reports(db):
    counts = dict.fromkeys(("Parts", "Crews", "Contractors", "Weather"), 0)
    for w, m in raw("maintenance.jsonl"):
        if m["started_at"][:4] != "2026" or not m.get("report_file"):
            continue
        text = (ASSETS / w / m["report_file"]).read_text(encoding="utf-8")
        counts["Parts"] += "back-ordered from the supplier" in text
        counts["Crews"] += ("crew was committed" in text) + ("The company workover rig was busy" in text)
        counts["Contractors"] += bool(re.search("weekday contractor slot", text)) + bool(re.search(r"'s workover rig was busy", text))
        counts["Weather"] += "heavy rain made" in text
    total, answer = sum(counts.values()), ask("delays")["answer"]
    for reason, n in counts.items():
        assert f"**{reason}:** {100 * n / total:.0f}%" in answer


def test_team_size_matches_metadata(db):
    meta = [json.loads(p.read_text(encoding="utf-8")) for p in ASSETS.glob("*/metadata.json")]
    n = sum(m["team_id"] == "TEAM-NW" and m.get("status") != "plugged_and_abandoned" for m in meta)
    assert f"**{n} wells**" in ask("team")["answer"] and "Nathan Pierce" in ask("team")["answer"]


def test_no_region_is_called_hotter_once_well_type_is_compared(db):
    assert "No region really runs hotter" in ask("hotter")["answer"]


def test_missing_data_is_said_plainly(db):
    assert "cannot be mapped" in ask("pressure")["answer"]
    assert "No well can be named" in ask("best")["answer"]
    assert "No H2S reading was recorded" in ask("h2s")["answer"]


# ---- answers must follow the data
def test_removing_a_bypass_changes_the_answer(db):
    db("INSERT INTO context_notes (note_id, asset_id, created_at, note_type, text) VALUES "
       "('T1', 'WELL-0405', '2027-01-15T08:00:00Z', 'operator_note', 'Bypass removed from WELL-0405.')")
    row = next(r for r in rows(ask("bypass")) if r[0] == "WELL-0405")
    assert row[3] == "2027-01-15"


def test_extending_a_memo_changes_the_answer(db):
    db("UPDATE docs SET content = replace(content, 'expires on 15 Dec 2026', 'expires on 31 Jan 2027') WHERE doc_id = 'moc-2026-036'")
    assert {r[0]: r[6] for r in rows(ask("bypass"))}["WELL-0249"] == "Allowed"


def test_manual_visit_closes_a_gas_report(db):
    before = ask("h2s")["answer"]
    db("INSERT INTO inspections (inspection_id, asset_id, inspected_at, method, ambient_temp_c, wellhead_temp_c, spill_detected) "
       "VALUES ('INS-T', 'WELL-0332', '2026-12-03T15:00:00Z', 'manual', 10, 12, 0)")
    after = ask("h2s")["answer"]
    assert "**missed**" in before and "**met**" in after


def test_lab_samples_make_a_spill_compliant(db):
    bad = [r for r in rows(ask("letter")) if r[5].startswith("No")]
    assert bad
    db("UPDATE maintenance_reports SET full_text = full_text || ' Soil samples sent to the lab.' WHERE maintenance_id = ?", bad[0][4])
    assert next(r for r in rows(ask("letter")) if r[0] == bad[0][0])[5].startswith("Yes")


def test_repair_removes_a_well_from_the_warning_list(db):
    top = wells(ask("notes"), 1)[0]
    db("INSERT INTO maintenance (maintenance_id, asset_id, started_at, completed_at, maintenance_type, issue) "
       "VALUES ('MNT-T', ?, '2027-01-15T23:00:00Z', '2027-01-16T10:00:00Z', 'corrective', 'Test')", top)
    assert top not in wells(ask("notes"), 1)


def test_wells_with_a_crew_on_site_are_not_ranked(db):
    top = wells(ask("notes"), 1)[0]
    db("UPDATE maintenance SET completed_at = '2027-01-20T10:00:00Z' WHERE maintenance_id = (SELECT maintenance_id FROM maintenance "
       "WHERE asset_id = ? AND maintenance_type = 'corrective' ORDER BY started_at DESC LIMIT 1)", top)
    assert top not in wells(ask("notes"), 1) and top in ask("notes")["answer"]


# ---- recall list, and who said what
def test_first_hand_report_counts_but_hearsay_does_not(db):
    assert {"WELL-0333", "WELL-0577"} <= set(wells(ask("recalled")))
    assert "counts as replaced" in ask("swap", "Nathan Pierce")["answer"]
    assert "stays on the recall list" in ask("hearsay", "Olivia Grant")["answer"]
    result = ask("recalled")
    assert "WELL-0333" not in wells(result) and "WELL-0577" in wells(result)
    assert "Nathan Pierce" in result["answer"] and "second-hand" in result["answer"]


def test_replaced_pumps_are_not_listed(db):
    assert "WELL-0302" not in wells(ask("recalled"))


def test_list_preference_is_private(db):
    ask("prefs", "Nathan Pierce")
    assert all(re.fullmatch(r"\$[\d.]+k", r[4]) for r in rows(ask("mine", "Nathan Pierce")))
    assert all("k" not in r[4] for r in rows(ask("mine", "Emily Carter")))


def test_unattended_gas_comes_first(db):
    history = [{"role": "assistant", "content": ask("count")["answer"]}, {"role": "user", "content": Q["h2s"]}]
    assert "Deal with WELL-0332 first" in ask("first", history=history)["answer"]


# ---- rules
def test_t500_needs_25_degrees(db):
    assert [agent_tools.producing_threshold(t) for t in ("T200", "T350", "T500")] == [15, 20, 25]


def test_converted_well_uses_its_type_on_that_day(db):
    well = agent_tools.execute_query("SELECT * FROM wells WHERE asset_id = 'WELL-0010'")[0]
    assert agent_tools.well_type_on(well, "2026-11-19T10:00:00Z") == "T200"
    assert agent_tools.well_type_on(well, "2026-11-20T10:00:00Z") == "T350"


@pytest.mark.parametrize("question", [
    "Is WELL-0001 producing oil right now?", "How many days was WELL-0001 down in 2025?",
    "Show a heatmap of 2026 spills by geographic area and month.", "Note for all T350 wells: our team now wants a pump jack "
    "root-cause analysis after 2 repairs, not 3.", "Which wells in Northeast Block 8 are not producing oil right now, and why?"])
def test_ordinary_questions_are_left_to_the_copilot(db, question):
    assert fa.answer_field_question("Michael Turner", question) is None
