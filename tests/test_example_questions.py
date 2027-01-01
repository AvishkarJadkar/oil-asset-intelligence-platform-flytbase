"""
The organisers' example questions, checked against the answers they published in
03-evaluation-queries.md. Uses the sample dataset (today = 16 Oct 2026).

Set COPILOT_SAMPLE_DB to reuse a database; otherwise one is built (under a minute).
"""
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent_tools  # noqa: E402
import ingest  # noqa: E402
from copilot_agent import CopilotEngine  # noqa: E402


@pytest.fixture(scope="session")
def sample_db(tmp_path_factory):
    if os.environ.get("COPILOT_SAMPLE_DB"):
        return Path(os.environ["COPILOT_SAMPLE_DB"])
    path = tmp_path_factory.mktemp("sample") / "sample.db"
    ingest.ingest_all(str(ROOT / "sample-data"), str(path))
    return path


@pytest.fixture
def ask(sample_db, tmp_path, monkeypatch):
    shutil.copy(sample_db, tmp_path / "s.db")
    monkeypatch.setattr(agent_tools, "DB_PATH", str(tmp_path / "s.db"))
    engine = CopilotEngine()
    return lambda question, user="Michael Turner": engine.handle_query(user, question, [])


def rows(result):
    return result["visual_data"]["rows"]


def test_today(ask):
    assert agent_tools.today().isoformat() == "2026-10-16"


def test_q1_status(ask):
    r = ask("Is WELL-0001 producing oil right now? When was it last inspected, and by whom? Show me its status card.")
    assert r["visual_type"] == "status_card" and "NOT PRODUCING" in r["answer"] and "INS-0001-0203" in r["answer"]


def test_q2_wells_not_producing(ask):
    r = ask("Which wells in Northeast Block 8 are not producing oil right now, and why? Show them in a table.")
    assert {x[0] for x in rows(r)} == {"WELL-0164", "WELL-0170", "WELL-0172", "WELL-0175"}


def test_q3_line_chart(ask):
    r = ask("Show a line chart of WELL-0001's wellhead temperature against air temperature for the last 13 weeks, and mark when "
            "it was not producing oil.")
    data = r["visual_data"]["data"]
    assert r["visual_type"] == "line_chart" and len(data) == 13
    assert [d["date"] for d in data if not d["producing"]] == ["2026-10-08", "2026-10-15"]


def test_q4_spills(ask):
    r = ask("How many oil spills has WELL-0001 had in the last 4 years, and how much oil in total? List them in a table.")
    assert len(rows(r)) == 6 and "15.1" in r["answer"]


def test_q5_downtime(ask):
    assert "21 days" in ask("How many days was WELL-0001 down in 2025?")["answer"]


def test_q6_most_downtime(ask):
    r = ask("Which 3 wells in Northeast Block 7 had the most downtime in the last 4 months? Show a bar chart.")
    assert r["visual_type"] == "bar_chart"
    assert {d["asset_id"]: d["downtime_days"] for d in r["visual_data"]["data"]} == {"WELL-0121": 49, "WELL-0138": 42, "WELL-0107": 42}


def test_q7_spill_map(ask):
    r = ask("Show on a map every well in Northeast Block 8 with a real spill in the last 90 days.")
    assert r["visual_type"] == "map"
    assert {p["title"][:9] for p in r["visual_data"]["pins"]} == {"WELL-0151", "WELL-0165", "WELL-0175", "WELL-0186"}


def test_q8_heatmap(ask):
    data = ask("Show a heatmap of 2026 spills by geographic area and month.")["visual_data"]["data"]
    assert {d["area"]: d["Total"] for d in data} == {"Southwest Block 23": 35, "Southwest Block 24": 43,
                                                     "Northeast Block 7": 37, "Northeast Block 8": 26}


def test_q9_rule_breaches(ask):
    answer = ask("Which rules has WELL-0001 broken in the last 12 months, and what is still open?")["answer"]
    assert all(f"**{rule}:**" in answer for rule in ("SR-01", "SR-02", "SR-03", "RC-04"))
    assert "41 hours" in answer and "2026-08-10" in answer and "5,000" in answer


def test_q10_containment(ask):
    r = ask("In Southwest Block 24, which spills in the last 90 days were not contained within the SOP time limit?")
    assert {x[0]: float(x[3]) for x in rows(r)} == {"WELL-0082": 7.1, "WELL-0100": 8.1}


def test_q12_and_q15_temperature_correction(ask):
    r = ask("The 15 Oct reading for WELL-0164 is wrong. The handheld thermal gun used in that inspection was faulty; the field crew "
            "re-measured the wellhead at 41.0 °C.")
    assert "INS-0164-0205" in r["answer"] and "Pump jack not moving" in r["answer"]
    assert "is PRODUCING OIL" in ask("Is WELL-0164 producing oil right now?", "Jessica Reed")["answer"]


def test_q13_and_q15_volume_correction(ask):
    r = ask("The AI estimated the 24 Sep spill at WELL-0151 as 4.5 bbl. The field crew measured 5.4 bbl.")
    assert "INS-0151-0201" in r["answer"]
    r = ask("Which spills in Northeast Block 8 in the last 90 days needed a report to the regulator?", "Laura Simmons")
    assert [x[0] for x in rows(r)] == ["WELL-0151"] and "No report on record" in r["answer"]


def test_q14_rule_for_one_well_type(ask):
    question = "Which wells in Northeast Block 7 need a root-cause analysis on their pump jack?"
    assert {x[0] for x in rows(ask(question))} == {"WELL-0108", "WELL-0121", "WELL-0138"}
    ask("Note for all T350 wells: our team now wants a pump jack root-cause analysis after 2 repairs, not 3.")
    assert {x[0] for x in rows(ask(question))} == {"WELL-0108", "WELL-0120", "WELL-0121", "WELL-0138"}


def test_q17_claim_against_the_data(ask):
    assert "Unconfirmed" in ask("WELL-0175 is running fine.", "Tyler Hughes")["answer"]


def test_q18_disputed_spill(ask):
    answer = ask("Was the 20 Aug spill at WELL-0101 real oil?", "Jake Morales")["answer"]
    assert answer.startswith("### Yes") and "CTX-0101-002" in answer and "CTX-0101-003" in answer
