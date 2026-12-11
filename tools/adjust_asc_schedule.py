#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Adjust ASC MPP schedule: 5-month fit-out, pull tender/permit, keep move ≤ Mar 2028.

Client red line: no procurement activity in February (calendar month). Long-lead
procurement / production / fabrication tasks are pushed entirely out of February.

Reads .mpp via MPXJ, applies duration/predecessor overrides, forward-schedules ASAP
on task calendars, writes MSPDI XML (open in MS Project → Save As .mpp) plus a
task JSON used by tools/mpp_to_a3_gantt.py.

Usage:
  python tools/adjust_asc_schedule.py \
    --mpp path/to/in.mpp \
    --out-xml path/to/out.xml \
    --out-json path/to/tasks.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict, deque
from datetime import date, timedelta
from pathlib import Path

# Duration overrides: compress tender/permit; set fit-out to 5 months.
DUR_OVERRIDES = {
    121: (5.0, "mo"),   # 现场装修 → 5 个月
    77: (3.0, "d"),     # 总包 RFP 确认
    80: (6.0, "d"),     # 第一轮回复报价
    82: (5.0, "d"),     # 第一轮商务技术分析
    83: (3.0, "d"),     # 第一轮澄清
    84: (3.0, "d"),     # 第二轮分析
    85: (2.0, "d"),     # 第二轮澄清
    88: (15.0, "d"),    # 总包合同签署 22→15
    21: (20.0, "d"),    # 施工图确认 30→20
    33: (15.0, "d"),    # 家具合同
    50: (15.0, "d"),    # 弱电合同
    67: (15.0, "d"),    # 安防合同
    102: (15.0, "d"),   # IBMS 合同
}

# Start 第三方审图 after LOA (overlap with contract signing).
PRED_OVERRIDES = {
    113: [(87, "FS", 0.0)],
}

CNY_WINDOWS = [
    (date(2027, 2, 5), date(2027, 2, 20)),
    (date(2028, 1, 25), date(2028, 2, 9)),
]

# Client red line: 采购 must not touch February. Phase root + name keywords.
PROCUREMENT_ROOT_IDS = {104}  # 3.0 长周期物资采购阶段
PROCUREMENT_NAME_KEYS = ("采购", "生产", "排产")


def _feb_range(year: int) -> tuple[date, date]:
    last = 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28
    return date(year, 2, 1), date(year, 2, last)


def _overlaps_february(start: date, finish: date) -> int | None:
    if not start or not finish:
        return None
    for y in range(start.year, finish.year + 1):
        a, b = _feb_range(y)
        if start <= b and finish >= a:
            return y
    return None


def _first_workday_on_or_after(d: date, natural: bool) -> date:
    while not _is_workday(d, natural):
        d += timedelta(days=1)
    return d


def _is_procurement_task(tid: int, tasks: dict) -> bool:
    t = tasks.get(tid)
    if not t:
        return False
    name = t.get("name") or ""
    if any(k in name for k in PROCUREMENT_NAME_KEYS):
        return True
    seen = set()
    cur = tid
    while cur and cur not in seen:
        seen.add(cur)
        if cur in PROCUREMENT_ROOT_IDS:
            return True
        cur = tasks.get(cur, {}).get("parent")
    return False


def _avoid_february(start: date, finish: date, dur: float, unit: str, natural: bool, milestone: bool):
    """Push task wholly after February if it would overlap the procurement blackout."""
    st, fi = start, finish
    for _ in range(4):
        y = _overlaps_february(st, fi)
        if y is None:
            return st, fi
        st = _first_workday_on_or_after(date(y, 3, 1), natural)
        if milestone or dur == 0:
            fi = st
        else:
            fi = _finish_from_start(st, dur, unit, natural)
    return st, fi


def _ensure_mpxj():
    import jpype
    import mpxj
    jars = list(Path(mpxj.__path__[0]).rglob("*.jar"))
    if not jpype.isJVMStarted():
        jpype.startJVM(classpath=[str(j) for j in jars])
    from org.mpxj.reader import UniversalProjectReader
    from org.mpxj.writer import UniversalProjectWriter, FileFormat
    from org.mpxj import Duration, TimeUnit, RelationType, Relation
    from java.time import LocalDateTime
    return {
        "UniversalProjectReader": UniversalProjectReader,
        "UniversalProjectWriter": UniversalProjectWriter,
        "FileFormat": FileFormat,
        "Duration": Duration,
        "TimeUnit": TimeUnit,
        "RelationType": RelationType,
        "Relation": Relation,
        "LocalDateTime": LocalDateTime,
        "jpype": jpype,
    }


def _to_date(ldt):
    if ldt is None:
        return None
    return date(int(ldt.getYear()), int(ldt.getMonthValue()), int(ldt.getDayOfMonth()))


def _is_cny(d: date) -> bool:
    return any(a <= d <= b for a, b in CNY_WINDOWS)


def _is_workday(d: date, natural: bool) -> bool:
    if natural:
        return not _is_cny(d)
    if d.weekday() >= 5:
        return False
    return not _is_cny(d)


def _add_workdays(start: date, n: int, natural: bool) -> date:
    """Inclusive duration: n=1 → same day (if working)."""
    if n <= 0:
        return start
    d = start
    while not _is_workday(d, natural):
        d += timedelta(days=1)
    left = n
    while left > 1:
        d += timedelta(days=1)
        if _is_workday(d, natural):
            left -= 1
    return d


def _shift_workdays(start: date, n: int, natural: bool) -> date:
    """Move n working days after start (not counting start). n may be negative."""
    if n == 0:
        return start
    step = 1 if n > 0 else -1
    left = abs(n)
    d = start
    while left > 0:
        d += timedelta(days=step)
        if _is_workday(d, natural):
            left -= 1
    return d


def _finish_from_start(start: date, dur: float, unit: str, natural: bool) -> date:
    u = unit.lower()
    if u in ("mo", "months"):
        days = int(round(dur * 30))
        return _add_workdays(start, max(days, 1), natural=True if natural else natural)
    if u in ("w", "weeks"):
        return _add_workdays(start, max(int(round(dur * 5)), 1), natural)
    if u in ("ed", "e", "elapsed_days", "elapseddays"):
        return start + timedelta(days=max(int(round(dur)), 1) - 1)
    return _add_workdays(start, max(int(round(dur)), 1), natural)


def _unit_key(units) -> str:
    return str(units)


def load_and_schedule(mpp_path: str):
    api = _ensure_mpxj()
    project = api["UniversalProjectReader"]().read(os.path.abspath(mpp_path))
    TimeUnit = api["TimeUnit"]
    RelationType = api["RelationType"]
    Duration = api["Duration"]
    jpype = api["jpype"]

    unit_from_str = {
        "d": TimeUnit.DAYS,
        "w": TimeUnit.WEEKS,
        "mo": TimeUnit.MONTHS,
        "ed": TimeUnit.ELAPSED_DAYS,
    }

    tasks = {}
    java_tasks = {}
    for t in project.getTasks():
        if t is None or t.getName() is None:
            continue
        tid = int(t.getID())
        if int(t.getOutlineLevel()) < 1:
            continue
        java_tasks[tid] = t
        d = t.getDuration()
        val = float(d.getDuration()) if d else 0.0
        unit = _unit_key(d.getUnits()) if d else "d"
        if unit in ("days", "DAYS"):
            unit = "d"
        if unit in ("weeks", "WEEKS"):
            unit = "w"
        if unit in ("months", "MONTHS"):
            unit = "mo"
        if unit in ("elapsedDays", "ELAPSED_DAYS"):
            unit = "ed"
        if tid in DUR_OVERRIDES:
            val, unit = DUR_OVERRIDES[tid]

        if tid in PRED_OVERRIDES:
            preds = list(PRED_OVERRIDES[tid])
        else:
            preds = []
            for r in (t.getPredecessors() or []):
                p = r.getPredecessorTask()
                lag = r.getLag()
                lag_d = float(lag.getDuration()) if lag else 0.0
                lag_u = _unit_key(lag.getUnits()) if lag else "d"
                if lag_u in ("w", "weeks", "WEEKS"):
                    lag_d *= 5
                elif lag_u in ("mo", "months", "MONTHS"):
                    lag_d *= 30
                preds.append((int(p.getID()), str(r.getType()), lag_d))

        cal = t.getCalendar()
        cal_name = str(cal.getName()) if cal else None
        tasks[tid] = {
            "id": tid,
            "name": str(t.getName()),
            "level": int(t.getOutlineLevel()),
            "summary": bool(t.getSummary()),
            "dur": val,
            "unit": unit,
            "preds": preds,
            "cal_name": cal_name,
            "orig_start": _to_date(t.getStart()),
            "orig_finish": _to_date(t.getFinish()),
            "parent": int(t.getParentTask().getID()) if t.getParentTask() else None,
        }

    # topo
    indeg = defaultdict(int)
    succ = defaultdict(list)
    for tid, t in tasks.items():
        indeg.setdefault(tid, 0)
        for p, _, _ in t["preds"]:
            if p in tasks:
                succ[p].append(tid)
                indeg[tid] += 1
    q = deque([i for i in tasks if indeg[i] == 0])
    order = []
    while q:
        u = q.popleft()
        order.append(u)
        for v in succ[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)

    scheduled = {}
    for tid in order:
        t = tasks[tid]
        natural = bool(t["cal_name"] and "自然日" in t["cal_name"])
        if t["summary"]:
            scheduled[tid] = {**t, "start": None, "finish": None, "milestone": False}
            continue

        earliest = None
        for pid, rtype, lag in t["preds"]:
            if pid not in scheduled:
                continue
            ps, pf = scheduled[pid]["start"], scheduled[pid]["finish"]
            if ps is None or pf is None:
                continue
            if rtype == "FS":
                base = pf
                if lag:
                    base = _shift_workdays(pf, int(lag), natural)
                cand = base + timedelta(days=1)
                while not _is_workday(cand, natural):
                    cand += timedelta(days=1)
                earliest = cand if earliest is None else max(earliest, cand)
            elif rtype == "SS":
                cand = ps
                if lag:
                    cand = _shift_workdays(ps, int(lag), natural)
                while not _is_workday(cand, natural):
                    cand += timedelta(days=1)
                earliest = cand if earliest is None else max(earliest, cand)
            elif rtype == "FF":
                # keep original relative finish; approximate start later if needed
                pass

        if earliest is None:
            earliest = t["orig_start"]

        # Client red line: procurement cannot sit in February.
        if _is_procurement_task(tid, tasks) and earliest and earliest.month == 2:
            earliest = _first_workday_on_or_after(date(earliest.year, 3, 1), natural)

        milestone = (not t["summary"]) and float(t["dur"]) == 0.0
        if milestone:
            st = fi = earliest
        else:
            st = earliest
            fi = _finish_from_start(st, t["dur"], t["unit"], natural)
        if _is_procurement_task(tid, tasks) and st and fi:
            st, fi = _avoid_february(st, fi, t["dur"], t["unit"], natural, milestone)
        scheduled[tid] = {
            **t,
            "start": st,
            "finish": fi,
            "milestone": milestone,
            "procurement": _is_procurement_task(tid, tasks),
        }

    # Roll up summaries from children
    children = defaultdict(list)
    for tid, t in scheduled.items():
        parent = t.get("parent")
        if parent in scheduled:
            children[parent].append(tid)

    def rollup(tid):
        t = scheduled[tid]
        if not t["summary"]:
            return
        for c in children.get(tid, []):
            rollup(c)
        kids = [scheduled[c] for c in children.get(tid, []) if scheduled[c]["start"] and scheduled[c]["finish"]]
        if kids:
            t["start"] = min(k["start"] for k in kids)
            t["finish"] = max(k["finish"] for k in kids)
            t["dur"] = (t["finish"] - t["start"]).days + 1
            t["unit"] = "d"

    for tid, t in scheduled.items():
        if t["summary"] and t.get("parent") in (0, None, 1) or (t["summary"] and t["level"] == 1):
            rollup(tid)
    for tid in scheduled:
        if scheduled[tid]["summary"] and scheduled[tid]["start"] is None:
            rollup(tid)

    # Apply back onto Java project for MSPDI export
    LocalDateTime = api["LocalDateTime"]

    def to_ldt(d: date, end=False):
        h, mi = (17, 0) if end else (8, 0)
        return LocalDateTime.of(d.year, d.month, d.day, h, mi)

    # Update predecessors for overrides
    for tid, pred_list in PRED_OVERRIDES.items():
        jt = java_tasks[tid]
        existing = list(jt.getPredecessors() or [])
        for r in existing:
            jt.removePredecessor(
                r.getPredecessorTask(),
                r.getType(),
                r.getLag() or Duration.getInstance(0, TimeUnit.DAYS),
            )
        Relation = api["Relation"]
        for pid, rtype, lag in pred_list:
            rel = RelationType.FINISH_START if rtype == "FS" else RelationType.START_START
            lag_dur = Duration.getInstance(float(lag), TimeUnit.DAYS)
            builder = (
                Relation.Builder()
                .predecessorTask(java_tasks[pid])
                .successorTask(jt)
                .type(rel)
                .lag(lag_dur)
            )
            jt.addPredecessor(builder)

    for tid, s in scheduled.items():
        jt = java_tasks[tid]
        if s["unit"] == "mo":
            jt.setDuration(Duration.getInstance(float(DUR_OVERRIDES.get(tid, (s["dur"],))[0]) if tid in DUR_OVERRIDES else float(s["dur"]), TimeUnit.MONTHS))
        elif s["unit"] == "w":
            jt.setDuration(Duration.getInstance(float(s["dur"]), TimeUnit.WEEKS))
        elif s["unit"] == "ed":
            jt.setDuration(Duration.getInstance(float(s["dur"]), TimeUnit.ELAPSED_DAYS))
        else:
            # summaries rolled up in calendar days — keep working-day overrides where set
            if tid in DUR_OVERRIDES:
                v, u = DUR_OVERRIDES[tid]
                jt.setDuration(Duration.getInstance(float(v), unit_from_str[u]))
            elif not s["summary"]:
                jt.setDuration(Duration.getInstance(float(s["dur"]), TimeUnit.DAYS))
        if s["start"] and s["finish"]:
            jt.setStart(to_ldt(s["start"], end=False))
            jt.setFinish(to_ldt(s["finish"], end=True))

    # Title / notes
    props = project.getProjectProperties()
    title = str(props.getProjectTitle() or "")
    props.setProjectTitle("爱德万测试ASC项目装修总进度表 (Advantest ASC Project Fit-out Master Schedule) V41")

    return project, scheduled, api


def write_outputs(project, scheduled, api, out_xml: str, out_json: str):
    Path(out_xml).parent.mkdir(parents=True, exist_ok=True)
    Path(out_json).parent.mkdir(parents=True, exist_ok=True)
    api["UniversalProjectWriter"](api["FileFormat"].MSPDI).write(project, out_xml)

    rows = []
    for tid in sorted(scheduled):
        s = scheduled[tid]
        rows.append({
            "id": s["id"],
            "name": s["name"],
            "level": s["level"],
            "summary": s["summary"],
            "milestone": s.get("milestone", False),
            "dur": s["dur"],
            "unit": s["unit"],
            "start": s["start"].isoformat() if s["start"] else None,
            "finish": s["finish"].isoformat() if s["finish"] else None,
            "cal_name": s.get("cal_name"),
            "preds": [{"id": p, "type": t, "lag": l} for p, t, l in s.get("preds", [])],
        })
    meta = {
        "version": "V41",
        "title": "爱德万测试ASC项目装修总进度计划 (对内版)",
        "adjustments": {
            "fitout_months": 5,
            "tender_compress": True,
            "permit_overlap_loa": True,
            "no_procurement_in_february": True,
            "move_deadline": "2028-03-31",
        },
        "key_dates": {
            "fitout_start": scheduled[121]["start"].isoformat(),
            "fitout_finish": scheduled[121]["finish"].isoformat(),
            "permit": scheduled[116]["finish"].isoformat(),
            "handover": scheduled[145]["finish"].isoformat(),
            "move_finish": scheduled[150]["finish"].isoformat(),
        },
        "tasks": rows,
    }
    Path(out_json).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--mpp", required=True)
    p.add_argument("--out-xml", required=True)
    p.add_argument("--out-json", required=True)
    args = p.parse_args(argv)
    project, scheduled, api = load_and_schedule(args.mpp)
    meta = write_outputs(project, scheduled, api, args.out_xml, args.out_json)
    print("XML:", args.out_xml)
    print("JSON:", args.out_json)
    print("Fit-out:", meta["key_dates"]["fitout_start"], "→", meta["key_dates"]["fitout_finish"])
    print("Permit:", meta["key_dates"]["permit"])
    print("Handover:", meta["key_dates"]["handover"])
    print("Move finish:", meta["key_dates"]["move_finish"])
    move = date.fromisoformat(meta["key_dates"]["move_finish"])
    if move > date(2028, 3, 31):
        print("WARNING: move exceeds 2028-03", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
