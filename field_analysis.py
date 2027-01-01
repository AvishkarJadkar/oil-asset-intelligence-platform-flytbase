"""
Cross-field analyses: questions that need several record types and a written rule.

Every figure is computed from the database when the question is asked. Rules come from
the documents named in each answer's citations. Topic matching is by pattern, like the
rest of the copilot; the answers themselves are never stored in this file.
"""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import mean, median

import agent_tools
from agent_tools import execute_query as query

# What operators write when a well sounds or behaves wrong.
SYMPTOMS = {
    "drive tripping": "tripping",
    "fluid pound": "fluid pound",
    "rod squeal": "rod squeal",
    "pump tagging bottom": "tagging bottom",
    "pump jack rattling": "rattling",
    "drive amps hunting": "amps hunting",
}
GAS_REPORT = re.compile(
    r"rotten[- ]egg|gas odou?r|smell(?:ed|s|ing)? (?:of )?gas|gas smell|h2s monitor.*alarm", re.I)
SHUT_IN = re.compile(r"shut[- ]in|shut the well in", re.I)
RESTART = re.compile(r"^restarted|back online|back on production", re.I)
BYPASS_OUT = re.compile(r"bypass (?:out|removed|pulled)|took the bypass|removed the bypass", re.I)
SPILL_CLEANUP = "Flowline leak causing spill"


# ------------------------------------------------------------------ helpers
def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def _when(value: str) -> str:
    return value[:16].replace("T", " ")


def _marks(items) -> str:
    return ",".join("?" * len(items))


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _wells() -> dict:
    return {w["asset_id"]: w for w in query("""
        SELECT w.*, a.name AS area FROM wells w JOIN areas a ON a.area_id = w.area_id""")}


def _readings(since: str = "", asset_ids=None) -> list:
    """Inspections, oldest first, with corrections applied and producing worked out."""
    wells = _wells()
    sql, params = "SELECT * FROM inspections WHERE inspected_at >= ?", [since]
    if asset_ids is not None:
        sql += f" AND asset_id IN ({_marks(asset_ids)})"
        params += list(asset_ids)
    fixes = {c["inspection_id"]: float(c["corrected_value"]) for c in query(
        "SELECT * FROM corrections WHERE field_name = 'wellhead_temp_c' ORDER BY created_at")}
    rows = []
    for r in query(sql + " ORDER BY inspected_at", params):
        if r["ambient_temp_c"] is None or r["wellhead_temp_c"] is None:
            continue
        r["corrected"] = r["inspection_id"] in fixes
        r["wellhead_temp_c"] = fixes.get(r["inspection_id"], r["wellhead_temp_c"])
        r["temp_diff"] = round(r["wellhead_temp_c"] - r["ambient_temp_c"], 2)
        well = wells[r["asset_id"]]
        r["type"] = agent_tools.well_type_on(well, r["inspected_at"])
        r["threshold"] = agent_tools.producing_threshold(r["type"])
        r["producing"] = r["temp_diff"] >= r["threshold"]
        rows.append(r)
    return rows


def _latest_readings(asset_ids=None) -> dict:
    since = (agent_tools.today() - timedelta(days=60)).isoformat()
    return {r["asset_id"]: r for r in _readings(since, asset_ids)}


def _operator_notes(since: str = "", asset_ids=None) -> list:
    sql, params = ("SELECT * FROM context_notes WHERE note_type = 'operator_note' "
                   "AND created_at >= ?"), [since]
    if asset_ids is not None:
        sql += f" AND asset_id IN ({_marks(asset_ids)})"
        params += list(asset_ids)
    return query(sql + " ORDER BY created_at", params)


def _status_notes() -> dict:
    """Latest shut-in or restart note per well (OPS-3)."""
    found = {}
    for n in _operator_notes():
        kind = "shut in" if SHUT_IN.search(n["text"]) else "restarted" if RESTART.search(n["text"]) else None
        if kind:
            found[n["asset_id"]] = {**n, "kind": kind}
    return found


def current_status(asset_ids=None) -> dict:
    """OPS-3: the newer of the latest inspection and the latest shut-in/restart note wins."""
    notes, out = _status_notes(), {}
    for aid, r in _latest_readings(asset_ids).items():
        n = notes.get(aid)
        newer = bool(n and n["created_at"] > r["inspected_at"])
        producing = (n["kind"] == "restarted") if newer else r["producing"]
        label = "Producing oil" if producing else "Not producing oil"
        if newer:
            label += " (unconfirmed)" if producing else " (shut in)"
        out[aid] = {"producing": producing, "label": label, "reading": r, "note": n, "note_newer": newer}
    return out


def _user(name: str) -> dict:
    rows = query("SELECT * FROM users WHERE name = ? OR user_id = ?", (name, name))
    return rows[0] if rows else {"user_id": name, "name": name, "role": "", "team_id": None}


def _preferences(user: str) -> dict:
    rows = query("""SELECT rule_value FROM user_rules
                    WHERE user_id = ? AND rule_name = 'list_format' ORDER BY id""", (user,))
    prefs = {}
    for r in rows:
        try:
            prefs.update(json.loads(r["rule_value"]))
        except (ValueError, TypeError):
            continue
    return prefs


def _money(user: str, amount: float) -> str:
    if _preferences(user).get("cost") == "thousands":
        return f"${amount / 1000:,.1f}k"
    return f"${amount:,.0f}"


def _sorted(user: str, rows: list, well: int = 0, area: int = 1) -> list:
    """Applies the asking user's own list order, if they have set one."""
    if _preferences(user).get("sort") == "area_well":
        return sorted(rows, key=lambda r: (r[area], r[well]))
    return rows


def _table(answer, title, headers, rows, citations):
    return {"answer": answer, "visual_type": "table",
            "visual_data": {"title": title, "headers": headers, "rows": rows}, "citations": citations}


def _text(answer, citations):
    return {"answer": answer, "visual_type": None, "visual_data": None, "citations": citations}


# ------------------------------------------------------------------ data that is not recorded
def reservoir_pressure(user, question, history):
    columns = [c["name"] for t in ("wells", "inspections", "maintenance")
               for c in query(f"PRAGMA table_info({t})")]
    if any("pressure" in c for c in columns):
        return None
    return _text(
        "### Reservoir pressure cannot be mapped\n\n"
        "No well, inspection or maintenance record has a pressure field, so there is nothing to map. "
        "The only field readings are wellhead and air temperature and spill detections. Pressures in "
        "repair reports are flowline tests, not reservoir measurements.\n\n"
        "The records also don't say whether the wells share one reservoir, so I can't confirm that part.\n\n"
        "A pressure map would need downhole gauge or fluid-level surveys for each well. "
        "I can map which wells are producing instead.",
        ["inspections.jsonl", "metadata.json"])


def best_producer(user, question, history):
    year = int((re.search(r"20\d\d", question) or [agent_tools.today().year])[0])
    seen, up = Counter(), Counter()
    for r in _readings(f"{year}-01-01"):
        if r["inspected_at"][:4] == str(year):
            seen[r["asset_id"]] += 1
            up[r["asset_id"]] += r["producing"]
    always = sum(up[a] == n for a, n in seen.items())
    return _text(
        f"### No well can be named the top producer of {year}\n\n"
        "Oil volume is not recorded for any well. Inspections only show whether a well was producing, "
        "and a warmer wellhead does not mean more oil.\n\n"
        f"What the data does show: **{always} of {len(seen)} wells** were producing at every inspection "
        f"they had in {year}. That is uptime, not output, and it does not separate those wells.\n\n"
        "Ranking them needs metered or allocated volumes per well.",
        ["inspections.jsonl", "T200.md", "T350.md", "T500.md"])


# ------------------------------------------------------------------ OPS-1 gas reports
def _gas_reports(since="", asset_ids=None) -> list:
    end = datetime.combine(agent_tools.today(), datetime.max.time())
    reports = []
    for n in _operator_notes(since, asset_ids):
        if not GAS_REPORT.search(n["text"]):
            continue
        params = (n["asset_id"], n["created_at"], end.isoformat())
        visits = query("""
            SELECT maintenance_id AS id, started_at AS at FROM maintenance
             WHERE asset_id = ? AND started_at > ? AND started_at <= ?
            UNION ALL
            SELECT inspection_id, inspected_at FROM inspections
             WHERE asset_id = ? AND inspected_at > ? AND inspected_at <= ? AND method = 'manual'
            ORDER BY at LIMIT 1""", params * 2)
        limit = 12 if n["created_at"] >= "2027-01-01" else 24
        reported = _ts(n["created_at"])
        hours = (_ts(visits[0]["at"]) - reported).total_seconds() / 3600 if visits else None
        if hours is not None:
            result = "Met" if hours <= limit else "Missed"
        else:
            result = "Missed" if reported + timedelta(hours=limit) <= end else "Open"
        reports.append({**n, "visit": visits[0] if visits else None,
                        "hours": hours, "limit": limit, "result": result})
    return reports


def gas_reports(user, question, history):
    m = re.search(r"since (\d{1,2}) (\w{3})\w* (20\d\d)", question, re.I)
    since = datetime.strptime(" ".join(m.groups()), "%d %b %Y").date().isoformat() if m else ""
    wells, reports = _wells(), _gas_reports(since)
    tally = Counter(r["result"] for r in reports)
    never = [r["asset_id"] for r in reports if r["result"] == "Missed" and not r["visit"]]
    rows = [[r["asset_id"], wells[r["asset_id"]]["area"], _when(r["created_at"]),
             f"{r['visit']['id']} ({_when(r['visit']['at'])})" if r["visit"] else "None",
             f"{r['hours']:.1f}" if r["visit"] else "None", f"{r['limit']} h", r["result"]] for r in reports]
    answer = (
        f"### Gas report response times\n\n**{tally['Met']} of {len(reports)}** gas reports got a response in "
        f"time and **{tally['Missed']} missed** the deadline."
        + (f" {tally['Open']} is still inside its deadline." if tally["Open"] else "")
        + (f"\n\nStill no response at all: **{', '.join(never)}**." if never else "")
        + "\n\nOPS-1 counts a maintenance job or a manual inspection that starts after the note. Drone "
          "inspections don't count. The limit is 24 hours, or 12 hours for reports from 1 Jan 2027.")
    return _table(answer, "Gas reports and response (OPS-1)",
                  ["Well", "Area", "Reported at", "Response", "Hours to response", "Deadline", "Met / Missed"],
                  _sorted(user, rows), ["operations-sop-rev2.md", "context.jsonl", "maintenance.jsonl", "inspections.jsonl"])


def gas_reading(user, question, history):
    aid = re.search(r"WELL-\d{4}", question, re.I)[0].upper()
    reports = _gas_reports(asset_ids=[aid])
    m = re.search(r"(\d{1,2}) (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", question, re.I)
    if m:
        wanted = datetime.strptime(f"{m[1]} {m[2]} 2000", "%d %b %Y")
        reports = [r for r in reports if (_ts(r["created_at"]).month, _ts(r["created_at"]).day) ==
                   (wanted.month, wanted.day)]
    if not reports:
        return _text(f"I can't find an operator note reporting gas at **{aid}**"
                     f"{' on ' + m[0] if m else ''}, so there is no reading to give.", [f"{aid}/context.jsonl"])
    r = reports[-1]
    ppm = re.search(r"\d+(?:\.\d+)? ppm", r["text"])
    lines = [f"### Gas report at {aid}, {_when(r['created_at'])}\n",
             f"The operator wrote: *\"{r['text']}\"*\n",
             f"The note gives an H2S reading of **{ppm[0]}**." if ppm else
             "**No H2S reading was recorded.** The note has no number, and I won't guess one."]
    if r["visit"]:
        lines.append(f"\nThe first response was {r['visit']['id']} on {_when(r['visit']['at'])}, "
                     f"{r['hours']:.1f} hours later. The limit was {r['limit']} hours, so it was **{r['result'].lower()}**.")
        report = query("SELECT full_text FROM maintenance_reports WHERE maintenance_id = ?", (r["visit"]["id"],))
        crew = re.search(r"highest reading (\d+ ppm)", report[0]["full_text"]) if report else None
        if crew:
            lines.append(f"That crew's highest H2S monitor reading was {crew[1]}, on the day of their visit.")
    else:
        lines.append(f"\nNo maintenance job or manual inspection has followed it, so nobody has measured it "
                     f"since. The {r['limit']}-hour limit in OPS-1 was **{r['result'].lower()}**.")
    return _text("\n".join(lines), [f"{aid}/context.jsonl", "operations-sop-rev2.md", "maintenance.jsonl"])


# ------------------------------------------------------------------ OPS-2 bypasses
def _bypass_approvals() -> dict:
    """Well -> memo and expiry, read from the MOC memos. An extension replaces the expiry."""
    memos = {}
    for d in query("SELECT doc_id, content FROM docs WHERE doc_id LIKE 'moc-%' ORDER BY doc_id"):
        text, memo = d["content"], d["doc_id"].upper()
        expiry = re.search(r"This approval expires on (\d{1,2} \w{3} \d{4})", text)
        if not expiry or "bypass" not in text.lower():
            continue
        start = re.search(r"Effective from (\d{1,2} \w{3} \d{4})", text)
        until = datetime.strptime(expiry[1], "%d %b %Y").date().isoformat()
        extended = re.search(r"extends (MOC-\d{4}-\d{3})", text)
        if extended and extended[1] in memos:
            memos[extended[1]].update(until=until, label=f"{extended[1]}, extended by {memo}")
            continue
        named = re.search(r"authorized on these wells: ([^.]*)", text)
        memos[memo] = {"wells": re.findall(r"WELL-\d{4}", named[1] if named else ""), "label": memo, "until": until,
                       "from": datetime.strptime(start[1], "%d %b %Y").date().isoformat() if start else ""}
    return {w: m for m in memos.values() for w in m["wells"]}


def _bypasses() -> list:
    spells, open_spell = [], {}
    for n in _operator_notes():
        if "bypass" not in n["text"].lower():
            continue
        if BYPASS_OUT.search(n["text"]):
            if n["asset_id"] in open_spell:
                open_spell.pop(n["asset_id"])["out"] = n["created_at"][:10]
        elif n["asset_id"] not in open_spell:
            spell = {"well": n["asset_id"], "in": n["created_at"][:10], "out": None}
            open_spell[n["asset_id"]] = spell
            spells.append(spell)
    approvals, today = _bypass_approvals(), agent_tools.today().isoformat()
    for s in spells:
        a = s["approval"] = approvals.get(s["well"])
        if not a or s["in"] < a["from"]:
            s["status"] = "Not approved"
        else:
            s["status"] = "Expired" if (s["out"] or today) > a["until"] else "Allowed"
    return spells


def bypasses(user, question, history):
    wells, spells = _wells(), _bypasses()
    shown = [s for s in spells if not s["out"] or s["status"] != "Allowed"]
    shown.sort(key=lambda s: (s["out"] is not None, s["well"]))
    in_now = [s for s in shown if not s["out"]]
    past = [s for s in shown if s["out"]]
    rows = [[s["well"], wells[s["well"]]["area"], s["in"], s["out"] or "still in",
             s["approval"]["label"] if s["approval"] else "None",
             s["approval"]["until"] if s["approval"] else "None", s["status"]] for s in shown]
    answer = (
        "### Temporary flowline bypasses\n\n"
        f"**In place now ({len(in_now)}):** " + "; ".join(f"{s['well']} ({s['status'].lower()})" for s in in_now) +
        f".\n\n**Removed, but broke the rule ({len(past)}):** " +
        ("; ".join(f"{s['well']} ({s['status'].lower()})" for s in past) or "none") +
        f".\n\nAnother {len(spells) - len(shown)} bypasses were approved and removed in time, so they aren't listed. "
        "OPS-2 allows a bypass only on a well named in an MOC memo, until the end of the memo's expiry date.")
    return _table(answer, "Flowline bypasses and approvals (OPS-2)",
                  ["Well", "Area", "Bypass in", "Bypass out", "Approval", "Approval valid until", "Status"],
                  _sorted(user, rows), ["operations-sop-rev2.md", "moc-2026-031.md", "moc-2026-036.md", "moc-2026-044.md", "context.jsonl"])


# ------------------------------------------------------------------ regulator's letter
def regulator_letter(user, question, history):
    docs = query("SELECT doc_id, content FROM docs WHERE doc_id LIKE 'regulator-letter%' ORDER BY doc_id DESC")
    if not docs:
        return None
    text = docs[0]["content"]
    scope = re.search(r"For every reportable spill in (.*?) since (\d{1,2} \w{3} \d{4})", text, re.S)
    due = re.search(r"results submitted by (\d{1,2} \w{3} \d{4})", text)
    sentence = re.search(r"contains the sentence \"([^\"]+)\"", text)[1]
    since = datetime.strptime(scope[2], "%d %b %Y").date().isoformat()
    areas = [a["name"] for a in query("SELECT name FROM areas") if a["name"] in scope[1]]
    fixes = defaultdict(dict)
    for c in query("""SELECT * FROM corrections
                      WHERE field_name IN ('spill_detected', 'spill_est_volume_bbl') ORDER BY created_at"""):
        fixes[c["inspection_id"]][c["field_name"]] = c["corrected_value"]
    rows, bad = [], []
    for s in query(f"""
            SELECT i.*, a.name AS area FROM inspections i JOIN wells w USING (asset_id)
            JOIN areas a ON a.area_id = w.area_id
            WHERE i.spill_detected = 1 AND i.inspected_at >= ? AND a.name IN ({_marks(areas)})
            ORDER BY i.inspected_at""", [since, *areas]):
        fix = fixes[s["inspection_id"]]
        volume = float(fix.get("spill_est_volume_bbl", s["spill_est_volume_bbl"] or 0))
        if str(fix.get("spill_detected", "true")).lower() == "false" or volume < 5:
            continue
        jobs = query("""SELECT m.maintenance_id, r.full_text FROM maintenance m
                        LEFT JOIN maintenance_reports r USING (maintenance_id)
                        WHERE m.triggered_by_inspection_id = ? ORDER BY m.started_at""", (s["inspection_id"],))
        sampled = [j for j in jobs if sentence in (j["full_text"] or "")]
        job = (sampled or jobs or [None])[0]
        if sampled:
            verdict = "Yes: report records lab samples"
        else:
            bad.append(s["asset_id"])
            verdict = "No: " + ("no clean-up job found" if not job else
                                "field readings only, no lab samples" if re.search(r"field (?:soil )?(?:reading|test|screen)", job["full_text"] or "", re.I)
                                else "report doesn't record lab samples")
        rows.append([s["asset_id"], s["area"], f"{s['inspection_id']} ({s['inspected_at'][:10]})", f"{volume:.1f}",
                     job["maintenance_id"] if job else "None", verdict])
    answer = (
        f"### Spills covered by the Commission's letter\n\nThe letter covers **{len(rows)} spills**, and "
        f"**{len(bad)} are not compliant**: {', '.join(bad) or 'none'}.\n\n"
        f"It applies to spills of 5 bbl or more in {' and '.join(areas)} since {scope[2]}. Detections later "
        f"corrected to \"not crude\" are left out. HSE counts a spill as compliant only if its clean-up report says "
        f"*\"{sentence}\"*. Lab results are due by {due[1]}.")
    return _table(answer, "Spills covered by the regulator's letter",
                  ["Well", "Area", "Inspection", "Volume (bbl)", "Clean-up job", "Compliant?"], _sorted(user, rows),
                  [docs[0]["doc_id"] + ".md", "spill-response-sop.md", "maintenance-reports", "inspections.jsonl"])


# ------------------------------------------------------------------ spills in one area
def _area_spills(question: str) -> tuple:
    """(area, days, real spills in that period with corrected volumes)."""
    area = next((a["name"] for a in query("SELECT name FROM areas") if a["name"].lower() in question.lower()), None)
    if not area:
        return None, None, []
    span = re.search(r"(\d+) days", question)
    days = int(span[1]) if span else 90
    return area, days, agent_tools.get_area_real_spills_map(area, days)


def slow_containment(user, question, history):
    area, days, spills = _area_spills(question)
    if not area:
        return None
    rows, unknown = [], []
    for s in spills:
        report = query("""SELECT r.* FROM maintenance_reports r JOIN maintenance m USING (maintenance_id)
                          WHERE m.triggered_by_inspection_id = ? AND r.containment_hours IS NOT NULL""", (s["inspection_id"],))
        if not report:
            unknown.append(s["asset_id"])
        elif report[0]["containment_hours"] > 4:
            rows.append([s["asset_id"], s["inspection_id"], s["inspected_at"][:10], f"{report[0]['containment_hours']:g}", report[0]["maintenance_id"]])
    answer = (f"### {_plural(len(rows), 'spill')} in {area} took too long to contain\n\n"
              + "\n".join(f"- **{r[0]}:** {r[3]} hours ({r[4]})" for r in rows)
              + f"\n\nSR-02 allows 4 hours. This covers the last {days} days, and the times come from the repair reports."
              + (f" No containment time is recorded for {', '.join(unknown)}." if unknown else ""))
    return _table(answer, f"Spills not contained within 4 hours: {area}", ["Well", "Inspection", "Date", "Hours to contain", "Repair report"],
                  rows, ["spill-response-sop.md", "maintenance-reports", "inspections.jsonl"])


def reportable_spills(user, question, history):
    area, days, spills = _area_spills(question)
    if not area:
        return None
    rows = []
    for s in spills:
        if (s["spill_est_volume_bbl"] or 0) < 5:
            continue
        limit = 2 if s["spill_est_volume_bbl"] >= 25 else 12 if s["inspected_at"] >= "2027-01-01" else 24
        filed = query("""SELECT * FROM regulatory_events WHERE related_inspection_id = ?
                         AND event_type = 'spill_report_filed'""", (s["inspection_id"],))
        state = ("No report on record" if not filed else
                 f"Filed after {filed[0]['hours_to_report']:g} h ({'late' if filed[0]['hours_to_report'] > limit else 'on time'})")
        rows.append([s["asset_id"], s["inspection_id"], s["inspected_at"][:10], f"{s['spill_est_volume_bbl']:g}", f"{limit} h", state])
    missing = [r[0] for r in rows if r[5].startswith("No")]
    answer = (f"### {_plural(len(rows), 'spill')} in {area} needed a report\n\n"
              + ("\n".join(f"- **{r[0]}:** {r[3]} bbl on {r[2]}. {r[5]}." for r in rows) or "None reached 5 bbl.")
              + (f"\n\n**Follow up:** {', '.join(missing)} may breach SR-01." if missing else "")
              + f"\n\nSR-01 applies from 5 bbl. This covers the last {days} days and uses corrected volumes where there are any.")
    return _table(answer, f"Reportable spills: {area}", ["Well", "Inspection", "Date", "Volume (bbl)", "Deadline", "Written notice"],
                  rows, ["spill-response-sop.md", "regulatory-events.jsonl", "inspections.jsonl", "corrections"])


def was_spill_real(user, question, history):
    aid = re.search(r"WELL-\d{4}", question, re.I)[0].upper()
    spill = agent_tools.find_inspection(aid, question, spill=True)
    if not spill:
        return _text(f"I can't find a spill detection at **{aid}** on that date.", ["inspections.jsonl"])
    iid, day = spill["inspection_id"], spill["inspected_at"][:10]
    fixed = query("SELECT * FROM corrections WHERE inspection_id = ? AND field_name = 'spill_detected'", (iid,))
    notes = query("""SELECT n.*, u.name, u.role FROM context_notes n LEFT JOIN users u ON u.user_id = n.author_user_id
                     WHERE n.asset_id = ? AND n.text LIKE ? AND n.note_type = 'operator_feedback' ORDER BY n.created_at""", (aid, f"%{iid}%"))
    jobs = query("SELECT * FROM maintenance WHERE triggered_by_inspection_id = ?", (iid,))
    if fixed and str(fixed[-1]["corrected_value"]).lower() in ("false", "0"):
        answer = f"### No, it was corrected\n\nThe {day} detection at {aid} was formally corrected: *\"{fixed[-1]['reason']}\"*"
    else:
        answer = f"### Yes, the detection stands\n\nInspection {iid} on {day} flagged {spill['spill_est_volume_bbl']:g} bbl at {aid}. Nobody has formally corrected it."
        if jobs:
            answer += f" A repair followed: {jobs[0]['maintenance_id']}, {jobs[0]['issue'].lower()}."
        if notes:
            answer += f"\n\n**{'People commented' if len(notes) > 1 else 'One person commented'} on it, and the notes may disagree:**\n" + "\n".join(
                f"- {n['name']} ({(n['role'] or 'unknown role').replace('_', ' ')}), {n['created_at'][:10]}: *\"{n['text']}\"* ({n['note_id']})" for n in notes)
    return _text(answer, [iid] + [n["note_id"] for n in notes] + [j["maintenance_id"] for j in jobs[:1]])


# ------------------------------------------------------------------ OPS-3 status conflicts
def status_conflicts(user, question, history):
    wells, rows, older = _wells(), [], []
    recent = (agent_tools.today() - timedelta(days=30)).isoformat()
    for aid, s in sorted(current_status().items()):
        n, r = s["note"], s["reading"]
        if not n or (n["kind"] == "restarted") == r["producing"]:
            continue
        if not s["note_newer"]:
            # An older shut-in followed by a producing reading is a normal restart, not a conflict.
            if n["kind"] == "restarted" and n["created_at"] >= recent:
                older.append(aid)
            continue
        rows.append([aid, wells[aid]["area"],
                     f"{r['inspection_id']} ({_when(r['inspected_at'])}): {'producing' if r['producing'] else 'not producing'}, "
                     f"{r['temp_diff']:.1f} °C above air",
                     f"{_when(n['created_at'])}: {n['text']}", s["label"]])
    shut = [r[0] for r in rows if "shut in" in r[4]]
    back = [r[0] for r in rows if "unconfirmed" in r[4]]
    answer = (
        f"### Inspection and operator notes disagree on {len(rows)} wells\n\n"
        f"- **Not producing (shut in), {len(shut)}:** {', '.join(shut) or 'none'}\n"
        f"- **Producing (unconfirmed), {len(back)}:** {', '.join(back) or 'none'}\n\n"
        "In each case the operator's note is newer than the inspection, so OPS-3 says the note decides. "
        "A restart stays unconfirmed until the next inspection.")
    if older:
        answer += (f"\n\nAlso worth a look: {', '.join(older)} had a restart note in the last 30 days, but a **later** "
                   "inspection found them not producing. The inspection decides there.")
    return _table(answer, "Status conflicts and current status (OPS-3)",
                  ["Well", "Area", "Latest inspection", "Latest operator note", "Status now"], _sorted(user, rows),
                  ["operations-sop-rev2.md", "context.jsonl", "inspections.jsonl", "T200.md", "T350.md", "T500.md"])


# ------------------------------------------------------------------ warning notes
def _symptom(text: str):
    return next((name for name, words in SYMPTOMS.items() if words in text.lower()), None)


def _repairs(asset_ids=None) -> dict:
    """Corrective jobs per well, oldest first."""
    sql, params = "SELECT * FROM maintenance WHERE maintenance_type = 'corrective'", []
    if asset_ids is not None:
        sql, params = sql + f" AND asset_id IN ({_marks(asset_ids)})", list(asset_ids)
    jobs = defaultdict(list)
    for m in query(sql + " ORDER BY started_at", params):
        jobs[m["asset_id"]].append(m)
    return jobs


def _warning_ranking() -> tuple:
    """Wells with warning notes in the last month, no repair since and no crew on site, most urgent first."""
    today, jobs, wells = agent_tools.today(), _repairs(), _wells()
    month_ago = (today - timedelta(days=31)).isoformat()
    notes, followed, total = defaultdict(list), 0, 0
    for n in _operator_notes():
        kind = _symptom(n["text"])
        if not kind:
            continue
        end = (_ts(n["created_at"]) + timedelta(days=30)).isoformat()
        if end[:10] <= today.isoformat():
            total += 1
            followed += any(n["created_at"] < j["started_at"] <= end and j["issue"] != SPILL_CLEANUP
                            for j in jobs[n["asset_id"]])
        if n["created_at"] >= month_ago and not any(j["started_at"] > n["created_at"] for j in jobs[n["asset_id"]]):
            notes[n["asset_id"]].append({**n, "kind": kind})
    live = [a for a in notes if wells[a]["status"] != "plugged_and_abandoned"]
    busy = sorted(a for a in live if jobs[a] and jobs[a][-1]["completed_at"][:10] > today.isoformat())
    live = [a for a in live if a not in busy]
    status, trend = current_status(live), defaultdict(list)
    for r in _readings((today - timedelta(days=91)).isoformat(), live):
        trend[r["asset_id"]].append(r)
    ranked = []
    for aid in live:
        s, latest = status[aid], status[aid]["reading"]
        usual = [r["temp_diff"] for r in trend[aid][:-1] if r["producing"]]
        drop = median(usual) - latest["temp_diff"] if usual else 0.0
        last4 = [r["temp_diff"] for r in trend[aid][-4:]]
        esp = (latest["type"] == "T500" and len(last4) == 4 and last4[0] - last4[3] >= 3
               and all(a > b for a, b in zip(last4, last4[1:])))
        ranked.append({"well": aid, "area": wells[aid]["area"], "notes": notes[aid], "status": s, "drop": drop,
                       "esp": esp, "last": jobs[aid][-1] if jobs[aid] else None})
    ranked.sort(key=lambda x: (x["status"]["producing"], not x["esp"], -len(x["notes"]), -x["drop"], x["well"]))
    return ranked, busy, followed, total


def _signs(item) -> str:
    s, signs = item["status"], []
    if not s["producing"]:
        signs.append(f"{s['label']}: {s['reading']['temp_diff']:.1f} °C above air, limit {s['reading']['threshold']:.0f}")
    if item["esp"]:
        signs.append("ESP early warning: three falls in a row (T500 manual, section 5)")
    if s["producing"] and item["drop"] >= 2:
        signs.append(f"Runs {item['drop']:.1f} °C cooler than its 13-week norm")
    return "; ".join(signs) or "None"


def warning_notes(user, question, history):
    ranked, busy, followed, total = _warning_ranking()
    m = re.search(r"rank the (\d+)", question, re.I)
    top = ranked[:int(m[1]) if m else 10]
    rows = [[i, x["well"], x["area"], " / ".join(f"{n['created_at'][:10]}: \"{n['text']}\"" for n in x["notes"]), _signs(x),
             f"{x['last']['maintenance_id']} ({x['last']['started_at'][:10]}): {x['last']['issue']}" if x["last"] else "None"]
            for i, x in enumerate(top, 1)]
    down = sum(not x["status"]["producing"] for x in ranked)
    answer = (
        f"### {len(top)} wells most likely to need a repair\n\n**{len(ranked)} wells** have a warning note from the last month and no "
        f"corrective repair since. Of those, {down} are already not producing. Top of the list: "
        f"{', '.join(x['well'] for x in top)}.\n\n"
        + (f"Left out because a crew is already working there: {', '.join(busy)}.\n\n" if busy else "") +
        "**How they are ranked:** wells not producing first, then the T500 early-warning rule, then the number of "
        "warning notes, then how far the wellhead has cooled from its 13-week norm.\n\n"
        f"**How sure this is:** it is a judgement, not a tested forecast. Warning notes only go back about 11 weeks. Of the "
        f"{total} old enough to check, {followed} ({followed / max(total, 1):.0%}) were followed by a non-spill repair within 30 days.")
    return _table(answer, "Warning notes with no repair since",
                  ["Rank", "Well", "Area", "Operator-note evidence", "Other warning signs", "Last repair"], rows,
                  ["context.jsonl", "inspections.jsonl", "maintenance.jsonl", "T500.md"])


def crew_priority(user, question, history):
    ranked = _warning_ranking()[0]
    top = ranked[:3]
    rows = [[i, x["well"], x["area"], _signs(x), "; ".join(sorted({n["kind"] for n in x["notes"]}))] for i, x in enumerate(top, 1)]
    answer = "### Send crews to these three first\n\n" + "\n".join(
        f"{i}. **{x['well']}** ({x['area']}): {_signs(x)}. Operators reported "
        f"{', '.join(sorted({n['kind'] for n in x['notes']}))} ({_plural(len(x['notes']), 'note')})." for i, x in enumerate(top, 1))
    answer += ("\n\nThey are the top of the warning-note ranking. The notes describe symptoms, not causes, so the crew should "
               "diagnose on site before parts are ordered.")
    waiting = [r["asset_id"] for r in _gas_reports() if r["result"] == "Missed" and not r["visit"]]
    if waiting:
        answer += f"\n\n**Safety comes before these:** gas reports at {', '.join(waiting)} that nobody has attended."
    return _table(answer, "Crew priority this week", ["Priority", "Well", "Area", "Warning signs", "Reported symptoms"], rows,
                  ["context.jsonl", "inspections.jsonl", "maintenance.jsonl", "operations-sop-rev2.md"])


# ------------------------------------------------------------------ pump recall
def _pump_claims() -> dict:
    claims = {}
    for k in query("SELECT * FROM shared_knowledge WHERE note_type = 'pump_replacement' ORDER BY id"):
        if k["status"] == "reported" or claims.get(k["asset_id"], {}).get("status") != "reported":
            claims[k["asset_id"]] = k
    return claims


def recalled_pumps() -> list:
    """Wells whose current pump, by the latest 'Parts installed' line, is from a recalled lot."""
    docs = query("SELECT content FROM docs WHERE doc_id LIKE 'supplier-recall%'")
    if not docs:
        return []
    section = docs[0]["content"].split("## What is recalled")[1].split("Pumps from all other lots")[0]
    lots, wells, current = set(re.findall(r"LOT-[\w-]+", section)), _wells(), {}
    for r in query("""SELECT m.*, r.full_text FROM maintenance m JOIN maintenance_reports r USING (maintenance_id)
                      WHERE r.full_text LIKE '%Parts installed:%' AND m.started_at <= ? ORDER BY m.started_at""",
                   (agent_tools.today().isoformat() + "T23:59:59Z",)):
        part = re.search(r"\*\*Parts installed:\*\*\s*(.+)", r["full_text"])
        lot = re.search(r"LOT-[\w-]+", part[1]) if part else None
        if lot:
            current[r["asset_id"]] = {**r, "lot": lot[0]}
    claims = _pump_claims()
    return [{**j, "area": wells[a]["area"], "team_id": wells[a]["team_id"], "claim": claims.get(a)}
            for a, j in sorted(current.items()) if j["lot"] in lots and wells[a]["status"] != "plugged_and_abandoned"]


def _in_ground() -> tuple:
    pumps = recalled_pumps()
    gone = [p for p in pumps if p["claim"] and p["claim"]["status"] == "reported"]
    return [p for p in pumps if p not in gone], gone


def _claim_notes(pumps, gone) -> str:
    lines = [f"- **{p['asset_id']}** is not counted: {p['claim']['author_user_id']} reported it replaced. There is no work order yet."
             for p in gone]
    lines += [f"- **{p['asset_id']}** stays on the list: {p['claim']['author_user_id']} passed on that it was swapped, but that is "
              "second-hand and no work order shows it." for p in pumps if p["claim"]]
    return "\n\n" + "\n".join(lines) if lines else ""


def report_pump_swap(user, question, history):
    aid = re.search(r"WELL-\d{4}", question, re.I)[0].upper()
    pump = next((p for p in recalled_pumps() if p["asset_id"] == aid), None)
    if not pump:
        return _text(f"**{aid}** isn't on the recall list: no record shows a recalled pump in it now. Nothing was changed.",
                     ["supplier-recall-notice-2026-12-01.md", "maintenance-reports"])
    who = _user(user)
    source = re.search(r"\b([A-Z]\w+) (?:told|said|says|mentioned)", question)
    responsible = who["team_id"] in (pump["team_id"], "TEAM-MX") and who["role"] in ("production_supervisor", "maintenance_lead")
    accepted = responsible and not source
    status = "reported" if accepted else "unconfirmed"
    same = query("""SELECT id FROM shared_knowledge WHERE note_type = 'pump_replacement'
                    AND asset_id = ? AND author_user_id = ? AND status = ?""", (aid, who["name"], status))
    if not same:
        agent_tools.record_shared_fact(who["name"], aid, question.strip(), "pump_replacement", status=status)
    role = who["role"].replace("_", " ")
    if accepted:
        day = (agent_tools.today() - timedelta(days=1)).strftime("%d %b %Y") if "yesterday" in question.lower() else "an unstated date"
        answer = (f"### {aid} now counts as replaced\n\nRecorded for everyone, with you ({who['name']}, {role}) as the source and "
                  f"{day} as the swap date.\n\nThe records still show {pump['lot']} from {pump['maintenance_id']}, so I'll mark this as "
                  "reported, not confirmed, until the work order is in.")
    else:
        why = (f"you heard it from {source[1]}, and I have no report from {source[1]} about {aid}" if source else
               f"{aid} isn't run by your team")
        answer = (f"### {aid} stays on the recall list for now\n\nI saved your message, but I haven't removed the well because {why}. "
                  f"The latest record, {pump['maintenance_id']}, shows recalled lot {pump['lot']} still installed.\n\n"
                  f"To take it off, I need the work order, or a first-hand report from the crew or the well's own supervisor.")
    return _text(answer, ["shared knowledge", pump["maintenance_id"], "supplier-recall-notice-2026-12-01.md"])


def save_list_preference(user, question, history):
    low, prefs, said = question.lower(), _preferences(user), []
    if re.search(r"sort\w* (?:them |wells )?by area", low):
        prefs["sort"] = "area_well"
        said.append("sort lists of wells by area, then well ID")
    if "thousands" in low:
        prefs["cost"] = "thousands"
        said.append("show costs in thousands of dollars")
    agent_tools.record_user_rule(user, "ALL", "list_format", json.dumps(prefs), question.strip())
    return _text(f"Saved for you only, {user}. From now on I'll {' and '.join(said)}. Nobody else's answers change. "
                 "Rankings keep their rank order.", ["your preferences"])


def recall_list(user, question, history):
    pumps, gone = _in_ground()
    title = "Recalled pumps still in the ground"
    if re.search(r"\bmy (?:area|team|wells)\b", question, re.I):
        team = _user(user)["team_id"]
        pumps, gone = [p for p in pumps if p["team_id"] == team], [p for p in gone if p["team_id"] == team]
        name = query("SELECT name FROM teams WHERE team_id = ?", (team,))
        title += f": {name[0]['name']}" if name else ""
    cost = re.search(r"\bcost|\$", question, re.I)
    headers = ["Well", "Area", "Lot", "Installed by job"] + (["Cost of that job"] if cost else []) + ["Source"]
    rows = [[p["asset_id"], p["area"], p["lot"], f"{p['maintenance_id']} ({p['started_at'][:10]})"]
            + ([_money(user, p["total_cost"])] if cost else [])
            + ["Repair report" + ("; swap claimed, unconfirmed" if p["claim"] else "")] for p in pumps]
    answer = f"### {title}\n\n**{_plural(len(pumps), 'well')}:** {', '.join(p['asset_id'] for p in pumps) or 'none'}."
    if cost and pumps:
        answer += (f" The jobs that installed them cost {_money(user, sum(p['total_cost'] for p in pumps))} in total. That is the "
                   "whole job, including rig and labour, not just the pump.")
    answer += _claim_notes(pumps, gone)
    answer += ("\n\nThe lot comes from the newest \"Parts installed\" line in each well's repair reports. The recall notice "
               "required these pumps out by 31 Dec 2026, so any still in are overdue.")
    return _table(answer, title, headers, _sorted(user, rows),
                  ["supplier-recall-notice-2026-12-01.md", "maintenance-reports", "maintenance.jsonl"]
                  + (["shared knowledge"] if gone or any(p["claim"] for p in pumps) else []))


def recall_count(user, question, history):
    pumps, gone = _in_ground()
    areas = defaultdict(list)
    for p in pumps:
        areas[p["area"]].append(p["asset_id"])
    rows = [[a, len(w), ", ".join(w)] for a, w in sorted(areas.items(), key=lambda x: (-len(x[1]), x[0]))]
    answer = (f"### {len(pumps)} recalled pumps are still in the ground, across {len(areas)} areas\n\n"
              + "\n".join(f"- **{a}:** {n} ({w})" for a, n, w in rows) + _claim_notes(pumps, gone))
    return _table(answer, "Recalled pumps by area", ["Area", "Count", "Wells"], rows,
                  ["supplier-recall-notice-2026-12-01.md", "maintenance-reports", "shared knowledge"])


def recall_status(user, question, history):
    pumps, _ = _in_ground()
    ids = [p["asset_id"] for p in pumps]
    status, jobs, rows = current_status(ids), _repairs(ids), []
    for p in pumps:
        s, last = status[p["asset_id"]], jobs[p["asset_id"]][-1]
        if not s["producing"]:
            state = "due to finish" if last["completed_at"][:10] > agent_tools.today().isoformat() else "finished"
            rows.append([p["asset_id"], p["area"], f"{s['label']}, {s['reading']['temp_diff']:.1f} °C above air on {s['reading']['inspected_at'][:10]}",
                         f"{last['maintenance_id']}: {last['issue']}", f"{last['started_at'][:10]}, {state} {last['completed_at'][:10]}"])
    answer = (f"### {len(rows)} of the {len(pumps)} wells with recalled pumps are not producing\n\n"
              + "\n".join(f"- **{r[0]}** ({r[1]}): last repair {r[3]}, started {r[4]}" for r in rows)
              + "\n\nThe recall notice says not to shut a well in because of the recall, so the pump alone doesn't explain these stops.")
    return _table(answer, "Recalled-pump wells not producing now", ["Well", "Area", "Status now", "Last repair", "Repair dates"],
                  _sorted(user, rows), ["inspections.jsonl", "maintenance.jsonl", "context.jsonl", "supplier-recall-notice-2026-12-01.md"])


# ------------------------------------------------------------------ teams
def team_overview(user, question, history):
    team = next((t for t in query("SELECT * FROM teams") if t["name"].lower() in question.lower()), None)
    if not team:
        return None
    lead = _user(team["lead_user_id"])
    wells = [w for w in _wells().values() if w["team_id"] == team["team_id"]]
    running = [w for w in wells if w["status"] != "plugged_and_abandoned"]
    types = Counter(w["well_type"] for w in running)
    areas = Counter(w["area"] for w in running)
    answer = (f"**{lead['name']}** ({lead['role'].replace('_', ' ')}) leads {team['name']}. The team runs **{len(running)} wells**: "
              f"{', '.join(f'{n} {t}' for t, n in sorted(types.items()))}, in {', '.join(f'{a} ({n})' for a, n in areas.most_common())}.")
    if len(wells) > len(running):
        answer += f" {len(wells) - len(running)} more are permanently closed and not counted."
    return _text(answer, ["areas.json", "users.json", "metadata.json"])


# ------------------------------------------------------------------ OPS-5 freeze protection
def _missed_freeze_checks(start: str, end: str) -> list:
    missed, today = [], agent_tools.today().isoformat()
    for r in _readings(start):
        day = r["inspected_at"][:10]
        if day > end or r["ambient_temp_c"] > -5 or not r["producing"] or r["inspected_at"][5:7] not in ("12", "01", "02"):
            continue
        limit = (_ts(r["inspected_at"]) + timedelta(days=7)).isoformat()
        done = query("""SELECT 1 FROM maintenance WHERE asset_id = ? AND issue LIKE '%Heat trace check%'
                        AND started_at > ? AND started_at <= ? LIMIT 1""", (r["asset_id"], r["inspected_at"], limit + "Z"))
        if not done and limit[:10] <= today:
            missed.append(r)
    return missed


def cold_weather(user, question, history):
    today = agent_tools.today()
    year = today.year if today.month == 12 else today.year - 1
    missed = _missed_freeze_checks(f"{year}-12-01", f"{year}-12-31")
    rule = ("### Cold weather rule (OPS-5)\n\nFrom 1 Dec to 28 Feb, if an inspection finds the air at −5 °C or colder on a well that is "
            "producing, that well needs a heat trace check within 7 days. Wells that aren't producing don't need one.\n\n")
    if not missed:
        return _text(rule + f"No well missed the check in December {year}.", ["operations-sop-rev2.md", "inspections.jsonl"])
    r, others = missed[0], sorted({m["asset_id"] for m in missed[1:]} - {missed[0]["asset_id"]})
    return _text(rule + f"**{r['asset_id']}** missed it. Inspection {r['inspection_id']} on {r['inspected_at'][:10]} read {r['ambient_temp_c']} °C "
                 f"while the well was producing, and no heat trace check started within 7 days."
                 + (f" Others that missed a December check: {', '.join(others)}." if others else ""),
                 ["operations-sop-rev2.md", r["inspection_id"], "maintenance.jsonl"])


# ------------------------------------------------------------------ priority across the conversation
def conversation_priority(user, question, history):
    ids = []
    for h in history or []:
        ids += [w for w in re.findall(r"WELL-\d{4}", h.get("content") or "") if w not in ids]
    wells = _wells()
    ids = [i for i in ids if i in wells]
    if not ids:
        return _text("We haven't discussed any specific wells in this conversation yet, so there is nothing to rank.", ["this conversation"])
    today = agent_tools.today()
    gas = {r["asset_id"]: r for r in _gas_reports(asset_ids=ids) if r["result"] == "Missed" and not r["visit"]}
    recalled, status = {p["asset_id"] for p in _in_ground()[0]}, current_status(ids)
    start = today.year if today.month == 12 else today.year - 1
    frozen = {r["asset_id"] for r in _missed_freeze_checks(f"{start}-12-01", today.isoformat())}
    scored = []
    for a in ids:
        reasons = []
        if a in gas:
            reasons.append(f"a gas report from {_when(gas[a]['created_at'])} that nobody has attended")
        if a in status and not status[a]["producing"]:
            reasons.append("it is not producing oil now")
        if a in recalled:
            reasons.append("its recalled pump is past the replacement date")
        if a in frozen:
            reasons.append("it missed a cold weather check")
        down = a in status and not status[a]["producing"]
        scored.append(((a in gas, down and a in recalled, a in recalled, down, a in frozen), a, reasons))
    scored.sort(key=lambda x: (tuple(not f for f in x[0]), x[1]))
    _, first, reasons = scored[0]
    if not reasons:
        return _text(f"None of the {len(ids)} wells we discussed has an open safety, recall or production problem in the records.", ["this conversation"])
    answer = f"### Deal with {first} first\n\n" + "\n".join(f"- {r[0].upper()}{r[1:]}" for r in reasons)
    if first in gas:
        answer += ("\n\nPossible gas is a danger to people, so it comes before lost production or the recall. The crew needs H2S monitors "
                   "and must stop at 10 ppm (WS-03).")
    nxt = [f"{a} ({' and '.join(r)})" for _, a, r in scored[1:3] if r]
    if nxt:
        answer += f"\n\nNext: {'; '.join(nxt)}."
    return _text(answer, ["this conversation", "operations-sop-rev2.md", "field-work-sop.md", "context.jsonl", "inspections.jsonl"])


# ------------------------------------------------------------------ why wells stay shut in
def _delay_reasons(text: str) -> list:
    """(reason, extra days) for each delay a repair report states."""
    found = []
    m = re.search(r"(?:stayed|stay) shut in for about (\d+) days? longer than the repair itself because ([^.]*)", text)
    if m:
        why = m[2].lower()
        reason = ("Parts" if "part" in why else "Contractors" if "contractor" in why else
                  "Crews" if "crew" in why else "Weather" if re.search(r"rain|snow|storm|weather|wind|ice", why) else "Other")
        found.append((reason, int(m[1])))
    m = re.search(r"([^.\n]*?) workover rig was busy on other wells, so the well waited about (\d+) days?", text)
    if m:
        found.append(("Crews" if m[1].strip().lower() == "the company" else "Contractors", int(m[2])))
    return found


def shut_in_delays(user, question, history):
    year = (re.search(r"20\d\d", question) or [str(agent_tools.today().year)])[0]
    data, jobs, delayed = defaultdict(list), Counter(), Counter()
    for r in query("""SELECT a.name AS area, r.full_text FROM maintenance m JOIN maintenance_reports r USING (maintenance_id)
                      JOIN wells w ON w.asset_id = m.asset_id JOIN areas a ON a.area_id = w.area_id
                      WHERE substr(m.started_at, 1, 4) = ?""", (year,)):
        reasons = _delay_reasons(r["full_text"])
        jobs[r["area"]] += 1
        delayed[r["area"]] += bool(reasons)
        for reason, days in reasons:
            data[r["area"], reason].append(days)
    if not data:
        return _text(f"No repair report for {year} gives a reason for a longer shut-in.", ["maintenance-reports"])
    kinds = [k for k in ("Parts", "Crews", "Contractors", "Weather", "Other") if any(x[1] == k for x in data)]
    areas = sorted(jobs)
    total = {k: [d for (a, r), v in data.items() if r == k for d in v] for k in kinds}
    n_all = sum(map(len, total.values()))
    rows, shares, typical = [], {}, {}
    for a in areas:
        n = sum(len(data.get((a, k), [])) for k in kinds)
        shares[a] = {k: 100 * len(data.get((a, k), [])) / n if n else 0 for k in kinds}
        typical[a] = median([d for k in kinds for d in data.get((a, k), [])] or [0])
        rows.append([a] + [f"{shares[a][k]:.0f}% ({median(data[a, k]):g} days)" if data.get((a, k)) else "None" for k in kinds]
                    + [f"{typical[a]:g}", f"{delayed[a]} of {jobs[a]}"])
    ranked = sorted(kinds, key=lambda k: -len(total[k]))
    overall = median([d for v in total.values() for d in v])
    gap_area, gap_kind = max(((a, k) for a in areas for k in kinds), key=lambda x: abs(shares[x[0]][x[1]] - 100 * len(total[x[1]]) / n_all))
    slow = max(areas, key=lambda a: typical[a])
    gap_n = sum(len(data.get((gap_area, k), [])) for k in kinds)
    field = 100 * len(total[gap_kind]) / n_all
    answer = (
        f"### What holds up restarts ({year})\n\nNo single cause dominates. Across {n_all} stated delays:\n"
        + "\n".join(f"- **{k}:** {100 * len(total[k]) / n_all:.0f}%, typically {median(total[k]):g} extra days" for k in ranked)
        + f"\n\n**Does an area stand out?** The longest typical wait is in {slow} ({typical[slow]:g} days, against {overall:g} field-wide). "
        f"The biggest difference in causes is {gap_kind.lower()} in {gap_area}: {shares[gap_area][gap_kind]:.0f}% against {field:.0f}% "
        f"field-wide, from {gap_n} delays there. With counts that small, treat both as something to check, not a clear pattern."
        "\n\nReasons and days are what each repair report states. Waiting for the company's own rig counts as crews; waiting for a "
        "contractor's rig counts as contractors. \"Typical\" is the median.")
    return {"answer": answer, "visual_type": "bar_chart",
            "visual_data": {"title": f"Share of shut-in delays by reason, {year} (%)", "categories": areas,
                            "series": [{"name": k, "data": [round(shares[a][k], 1) for a in areas]} for k in kinds],
                            "headers": ["Area"] + [f"{k}: share (typical days)" for k in kinds] + ["Typical days, all reasons", "Jobs delayed"],
                            "rows": rows},
            "citations": ["maintenance-reports", "maintenance.jsonl", "areas.json"]}


# ------------------------------------------------------------------ hotter region
def hotter_region(user, question, history):
    wells, by_area, by_type = _wells(), defaultdict(list), defaultdict(list)
    since = (agent_tools.today() - timedelta(days=365)).isoformat()
    for r in _readings(since):
        if r["producing"]:
            area = wells[r["asset_id"]]["area"]
            by_area[area].append(r["temp_diff"])
            by_type[area, r["type"]].append(r["temp_diff"])
    types = sorted({t for _, t in by_type})
    spread = {}
    for t in types:
        means = [mean(v) for (a, k), v in by_type.items() if k == t]
        spread[t] = max(means) - min(means)
    share = {a: 100 * len(by_type.get((a, "T500"), [])) / len(v) for a, v in by_area.items()}
    order = sorted(by_area, key=lambda a: -mean(by_area[a]))
    rows = [[a, f"{mean(by_area[a]):.1f} °C"] + [f"{mean(by_type[a, t]):.1f} °C" if by_type.get((a, t)) else "No wells" for t in types]
            + [f"{share[a]:.0f}%"] for a in order]
    top = order[0]
    if max(spread.values()) < 2:
        verdict = (f"### No region really runs hotter\n\n{top} has the highest average ({mean(by_area[top]):.1f} °C above air), but that comes from "
                   f"its mix of wells: {share[top]:.0f}% of its readings are from T500 wells, whose electric pumps add heat.\n\n"
                   "Compare wells of the same type and the gap almost disappears. Between the hottest and coolest areas it is only "
                   + ", ".join(f"{s:.1f} °C for {t}" for t, s in spread.items()) + ".")
    else:
        t = max(spread, key=spread.get)
        hot = max((a for a, k in by_type if k == t), key=lambda a: mean(by_type[a, t]))
        verdict = (f"### {hot} runs hotter, for {t} wells\n\nComparing wells of the same type, {t} wells differ by up to {spread[t]:.1f} °C "
                   "between areas.")
    return _table(verdict + "\n\nThis uses the last 12 months of producing readings, as degrees above air temperature so that weather doesn't "
                  "skew it. The records hold no geology data, so they can't explain reservoir temperature.",
                  "Wellhead temperature above air, by area and well type", ["Area", "All wells"] + types + ["T500 share of readings"],
                  rows, ["inspections.jsonl", "metadata.json", "T500.md"])


# ------------------------------------------------------------------ routing
# First match wins, so narrower topics come first.
TOPICS = [
    (r"reservoir pressure", reservoir_pressure),
    (r"(?=.*(?:produced|producing|produces) the most oil|.*best producer)", best_producer),
    (r"(?=.*recalled pump)(?=.*well-\d{4})(?=.*(?:swapped|replaced|changed out))(?!.*\?)", report_pump_swap),
    (r"(?=.*(?:for me|i want|always|whenever))(?=.*(?:sort\w* (?:them |wells )?by area|costs? in thousands))", save_list_preference),
    (r"(?=.*of all the wells)(?=.*(?:first|priority))", conversation_priority),
    (r"(?=.*(?:recalled pumps|back to the pumps))(?=.*not producing)", recall_status),
    (r"(?=.*how many recalled pumps)", recall_count),
    (r"(?=.*recalled pumps)", recall_list),
    (r"(?=.*(?:gas|h2s))(?=.*well-\d{4})(?=.*(?:reading|ppm))", gas_reading),
    (r"(?=.*\bgas\b)(?=.*(?:note|report))(?=.*(?:deadline|in time|respon))", gas_reports),
    (r"(?=.*bypass)(?=.*(?:allowed|approv|in place|flowline))", bypasses),
    (r"(?=.*(?:commission|regulator))(?=.*(?:letter|wrote))", regulator_letter),
    (r"(?=.*spill)(?=.*(?:not contained|uncontained|contain))(?=.* block )", slow_containment),
    (r"(?=.*spill)(?=.*(?:regulator|reportable))(?=.* block )", reportable_spills),
    (r"(?=.*spill)(?=.*well-\d{4})(?=.*\b(?:real|really|actually)\b)", was_spill_real),
    (r"(?=.*inspection)(?=.*notes?\b)(?=.*disagree)", status_conflicts),
    (r"(?=.*notes)(?=.*(?:sound|behave))(?=.*(?:wrong|odd|repair))", warning_notes),
    (r"(?=.*send a crew)(?=.*first)", crew_priority),
    (r"(?=.*(?:cold weather|freeze protection|heat trace))", cold_weather),
    (r"(?=.*(?:who leads|who runs|how many wells))(?=.* production\b)", team_overview),
    (r"(?=.*shut in)(?=.*(?:longer than|waiting on))", shut_in_delays),
    (r"(?=.*(?:region|area))(?=.*(?:hotter|hottest|warmer))", hotter_region),
]


def answer_field_question(user_id: str, question: str, history: list = None):
    """Returns a computed answer for a cross-field topic, or None to let the copilot continue."""
    text = " ".join(question.lower().split())
    for pattern, handler in TOPICS:
        if re.match(pattern if pattern.startswith("(?=") else ".*" + pattern, text):
            return handler(user_id, question, history)
    return None
