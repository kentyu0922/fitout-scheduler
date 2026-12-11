#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Convert a Microsoft Project .mpp to an A3-landscape executive Gantt PDF.

Visual form matches the ASC internal schedule PDF (matplotlib A3 gantt):
maroon header, left ID/name/duration/start/finish table, right month timeline,
summary brackets, task bars, milestone diamonds, Spring Festival holiday bands.

Usage:
  python tools/mpp_to_a3_gantt.py --mpp path/to/file.mpp --out path/to/out.pdf
  python tools/mpp_to_a3_gantt.py --mpp file.mpp --out out.pdf --title "…" --version V39 --date 2026-12-11
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# JVM / MPXJ (lazy)
# ---------------------------------------------------------------------------

def _ensure_mpxj():
    import jpype
    import mpxj
    jars = list(Path(mpxj.__path__[0]).rglob("*.jar"))
    if not jpype.isJVMStarted():
        jpype.startJVM(classpath=[str(j) for j in jars])
    from org.mpxj.reader import UniversalProjectReader  # noqa: WPS433
    from org.mpxj import TimeUnit  # noqa: WPS433
    return UniversalProjectReader, TimeUnit


def _java_date(value):
    """Convert MPXJ LocalDateTime / Date to datetime.date."""
    if value is None:
        return None
    # java.time.LocalDateTime
    if hasattr(value, "getYear") and hasattr(value, "getMonthValue"):
        return dt.date(int(value.getYear()), int(value.getMonthValue()), int(value.getDayOfMonth()))
    # legacy Date
    if hasattr(value, "getTime"):
        ms = int(value.getTime())
        return dt.datetime.utcfromtimestamp(ms / 1000.0).date()
    s = str(value)
    return dt.date.fromisoformat(s[:10])


def _fmt_cn_date(d: dt.date) -> str:
    return f"{d.year}年{d.month}月{d.day}日"


def _fmt_duration(task, TimeUnit) -> str:
    dur = task.getDuration()
    if dur is None:
        return "—"
    val = float(dur.getDuration())
    units = dur.getUnits()
    cal = task.getCalendar()
    cal_name = str(cal.getName()) if cal is not None else ""
    natural = ("自然日" in cal_name) or ("24" in cal_name)

    def _num(x: float) -> str:
        return str(int(x)) if abs(x - round(x)) < 1e-6 else (f"{x:.1f}".rstrip("0").rstrip("."))

    unit_key = str(units)

    if units == TimeUnit.WEEKS or unit_key in ("w", "weeks", "WEEKS"):
        return f"{_num(val)} 周"
    if units == TimeUnit.ELAPSED_DAYS or unit_key in ("ed", "e", "elapsedDays", "ELAPSED_DAYS"):
        return f"{_num(val)} 天"
    if units in (TimeUnit.MONTHS, TimeUnit.ELAPSED_MONTHS) or unit_key in ("mo", "eMo", "months", "MONTHS", "ELAPSED_MONTHS"):
        sd = _java_date(task.getStart())
        fd = _java_date(task.getFinish())
        if sd and fd:
            return f"{(fd - sd).days + 1} 个自然日"
        return f"{_num(val * 30)} 个自然日"
    if natural:
        return f"{_num(val)} 个自然日"
    return f"{_num(val)} 个工作日"


def read_mpp_tasks(mpp_path: str):
    UniversalProjectReader, TimeUnit = _ensure_mpxj()
    project = UniversalProjectReader().read(os.path.abspath(mpp_path))
    props = project.getProjectProperties()
    title = str(props.getProjectTitle() or "").strip()

    holidays = []
    for cal in project.getCalendars():
        try:
            for ex in cal.getCalendarExceptions():
                name = str(ex.getName() or "")
                if "春节" not in name:
                    continue
                fr = _java_date(ex.getFromDate())
                to = _java_date(ex.getToDate())
                if fr and to:
                    holidays.append((fr, to, name))
        except Exception:
            continue
    # Prefer the construction "至元宵停工" windows; one band per year.
    preferred = [h for h in holidays if "至元宵" in h[2]]
    pool = preferred or holidays
    by_year = {}
    for fr, to, name in pool:
        prev = by_year.get(fr.year)
        if prev is None or (to - fr).days > (prev[1] - prev[0]).days:
            by_year[fr.year] = (fr, to, f"{fr.year}春节")
    holidays = [by_year[y] for y in sorted(by_year)]

    tasks = []
    for t in project.getTasks():
        if t is None or t.getName() is None:
            continue
        level = int(t.getOutlineLevel())
        if level < 1:
            continue
        sd = _java_date(t.getStart())
        fd = _java_date(t.getFinish())
        if not sd or not fd:
            continue
        is_sum = bool(t.getSummary())
        dur_val = float(t.getDuration().getDuration()) if t.getDuration() else 0.0
        # Milestone diamond only for genuine zero-duration leaves (MSP sometimes
        # leaves Milestone=True on timed tasks; those still render as bars).
        is_ms = (not is_sum) and dur_val == 0.0
        tasks.append({
            "id": int(t.getID()),
            "level": level,
            "name": str(t.getName()).strip(),
            "dur_text": _fmt_duration(t, TimeUnit),
            "start": sd,
            "finish": fd,
            "summary": is_sum,
            "milestone": is_ms,
        })
    return title, tasks, holidays


# ---------------------------------------------------------------------------
# Matplotlib A3 Gantt
# ---------------------------------------------------------------------------

MAROON = "#91003C"
RED = "#C8102E"
PINK_ROW = "#FBF0F2"
HOLIDAY = "#F3ECDF"
HOLIDAY_EDGE = "#C46A85"
TEXT = "#1F1F1F"
MUTED = "#555555"
GRID = "#E6E6E6"
YEAR_LINE = "#C46A85"


def _find_font():
    candidates = [
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def build_a3_gantt_pdf(
    tasks,
    out_path: str,
    title: str,
    version: str | None = None,
    compile_date: dt.date | None = None,
    holidays: list | None = None,
):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager, patches
    from matplotlib.backends.backend_pdf import PdfPages

    font_path = _find_font()
    if not font_path:
        raise RuntimeError("No CJK font found for A3 Gantt PDF")
    font_manager.fontManager.addfont(font_path)
    prop = font_manager.FontProperties(fname=font_path)
    plt.rcParams["font.family"] = prop.get_name()
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["pdf.fonttype"] = 42
    plt.rcParams["ps.fonttype"] = 42

    compile_date = compile_date or dt.date.today()
    holidays = holidays or []

    # Timeline: whole months covering all tasks
    min_d = min(t["start"] for t in tasks)
    max_d = max(t["finish"] for t in tasks)
    ruler_start = dt.date(min_d.year, min_d.month, 1)
    if max_d.month == 12:
        ruler_end = dt.date(max_d.year + 1, 1, 1) - dt.timedelta(days=1)
    else:
        ruler_end = dt.date(max_d.year, max_d.month + 1, 1) - dt.timedelta(days=1)
    # pad one month after last if needed for holiday labels
    if max_d.month == 12:
        pad_end = dt.date(max_d.year + 1, 2, 1) - dt.timedelta(days=1)
    else:
        pad_end = dt.date(max_d.year, max_d.month + 2, 1) - dt.timedelta(days=1) if max_d.month < 11 else dt.date(max_d.year + 1, (max_d.month + 2 - 12), 1) - dt.timedelta(days=1)
    # Keep timeline through Jan of year after last finish when holiday exists
    for fr, to, _ in holidays:
        if to > ruler_end:
            ruler_end = dt.date(to.year, to.month, 1)
            if to.month == 12:
                ruler_end = dt.date(to.year + 1, 1, 1) - dt.timedelta(days=1)
            else:
                ruler_end = dt.date(to.year, to.month + 1, 1) - dt.timedelta(days=1)

    total_days = (ruler_end - ruler_start).days + 1

    # Page geometry (points) — A3 landscape (matched to reference ASC PDF)
    W, H = 1190.55, 841.89
    margin_l, margin_r = 28.3, 28.3
    left_w = 523.0
    header_h = 31.2
    row_h = 14.5
    # Title ~28pt from top; header bar starts ~85pt from top (PDF coords)
    axis_y1 = H - 85.0
    axis_y0 = axis_y1 - header_h
    data_top = axis_y0
    data_bot = 42.0  # leave room for legend/footer
    usable_h = data_top - data_bot

    # Prefer a 3-page pack like the reference when the schedule is dense
    if len(tasks) > 90:
        target_pages = 3
        chunk_size = int(math.ceil(len(tasks) / float(target_pages)))
        row_h = usable_h / float(chunk_size)
    else:
        chunk_size = max(1, int(usable_h / row_h))
        row_h = usable_h / float(chunk_size)
    pages = [tasks[i:i + chunk_size] for i in range(0, len(tasks), chunk_size)]
    n_pages = max(len(pages), 1)

    chart_x0 = margin_l + left_w + 4.3
    chart_x1 = W - margin_r
    chart_w = chart_x1 - chart_x0

    def x_at(d: dt.date) -> float:
        return chart_x0 + ((d - ruler_start).days / total_days) * chart_w

    # months list
    months = []
    cur = ruler_start
    while cur <= ruler_end:
        if cur.month == 12:
            nxt = dt.date(cur.year + 1, 1, 1)
        else:
            nxt = dt.date(cur.year, cur.month + 1, 1)
        months.append((cur, nxt - dt.timedelta(days=1), nxt))
        cur = nxt

    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    with PdfPages(out_path) as pdf:
        for pi, chunk in enumerate(pages, 1):
            fig = plt.figure(figsize=(W / 72.0, H / 72.0), dpi=72)
            ax = fig.add_axes([0, 0, 1, 1])
            ax.set_xlim(0, W)
            ax.set_ylim(0, H)
            ax.axis("off")

            # Title
            display_title = title
            if "对内版" not in display_title:
                # Prefer the client-facing ASC naming used on the reference PDF
                if "ASC" in display_title or "爱德万" in display_title:
                    display_title = "爱德万测试ASC项目装修总进度计划 (对内版)"
            ax.text(
                W / 2, H - 28, display_title,
                ha="center", va="center", fontsize=14, fontweight="bold",
                color=TEXT, fontproperties=prop,
            )
            ver = version or ""
            meta = f"版本：{ver}　　编制日期：{compile_date.year}年{compile_date.month}月{compile_date.day}日" if ver else f"编制日期：{compile_date.year}年{compile_date.month}月{compile_date.day}日"
            ax.text(
                W - margin_r, H - 28, meta,
                ha="right", va="center", fontsize=8, color=MUTED, fontproperties=prop,
            )

            # Header bar (maroon)
            ax.add_patch(patches.FancyBboxPatch(
                (margin_l, axis_y0), chart_x1 - margin_l, header_h,
                boxstyle="square,pad=0", linewidth=0, facecolor=MAROON,
            ))

            # Left column headers
            headers = [
                (margin_l + 14, "标识号"),
                (margin_l + 160, "任务名称"),
                (margin_l + 350, "工期"),
                (margin_l + 420, "开始时间"),
                (margin_l + 495, "完成时间"),
            ]
            for x, lab in headers:
                ax.text(
                    x, axis_y0 + header_h * 0.55, lab,
                    ha="center", va="center", fontsize=8, color="white",
                    fontproperties=prop, fontweight="bold",
                )

            # Year / month headers on chart
            # Year separators
            year_spans = {}
            for m0, m1, nxt in months:
                year_spans.setdefault(m0.year, [m0, m1])
                year_spans[m0.year][1] = m1
            for year, (ys, ye) in year_spans.items():
                cx = (x_at(ys) + x_at(ye + dt.timedelta(days=1))) / 2
                ax.text(
                    cx, axis_y0 + header_h * 0.72, str(year),
                    ha="center", va="center", fontsize=7, color="white",
                    fontproperties=prop, fontweight="bold",
                )
                # year divider
                ax.plot([x_at(ys), x_at(ys)], [axis_y0, axis_y0 + header_h],
                        color=YEAR_LINE, lw=0.8)

            for m0, m1, nxt in months:
                mx0, mx1 = x_at(m0), x_at(nxt)
                ax.plot([mx0, mx0], [axis_y0, axis_y0 + header_h * 0.5],
                        color=YEAR_LINE, lw=0.6)
                ax.text(
                    (mx0 + mx1) / 2, axis_y0 + header_h * 0.28, str(m0.month),
                    ha="center", va="center", fontsize=6.5, color="white",
                    fontproperties=prop,
                )

            # Divider between table and chart
            ax.plot([chart_x0, chart_x0], [data_bot, axis_y0 + header_h],
                    color=YEAR_LINE, lw=0.8)

            page_bottom = data_top - len(chunk) * row_h

            # Holiday bands
            for fr, to, name in holidays:
                if to < ruler_start or fr > ruler_end:
                    continue
                hx0 = x_at(max(fr, ruler_start))
                hx1 = x_at(min(to, ruler_end) + dt.timedelta(days=1))
                ax.add_patch(patches.Rectangle(
                    (hx0, page_bottom), max(hx1 - hx0, 1.0), data_top - page_bottom,
                    linewidth=0, facecolor=HOLIDAY, alpha=0.95, zorder=0,
                ))
                label = f"{fr.year}春节"
                ax.text(
                    (hx0 + hx1) / 2, page_bottom - 8, label,
                    ha="center", va="top", fontsize=6, color="#8A6D3B",
                    fontproperties=prop, zorder=5,
                )

            # Month gridlines
            for m0, m1, nxt in months:
                ax.plot([x_at(m0), x_at(m0)], [page_bottom, data_top],
                        color=GRID, lw=0.5, zorder=1)

            # Rows
            for ri, t in enumerate(chunk):
                y1 = data_top - ri * row_h
                y0 = y1 - row_h
                cy = (y0 + y1) / 2
                is_sum = t["summary"]
                is_ms = t["milestone"]

                if is_sum:
                    ax.add_patch(patches.Rectangle(
                        (margin_l, y0), left_w, row_h,
                        linewidth=0, facecolor=PINK_ROW, zorder=1,
                    ))
                elif ri % 2 == 1:
                    ax.add_patch(patches.Rectangle(
                        (margin_l, y0), left_w, row_h,
                        linewidth=0, facecolor="#FAFAFA", zorder=1,
                    ))

                ax.plot([margin_l, chart_x1], [y0, y0], color=GRID, lw=0.4, zorder=2)

                # ID
                ax.text(
                    margin_l + 14, cy, str(t["id"]),
                    ha="center", va="center", fontsize=7.2, color=TEXT,
                    fontproperties=prop, fontweight="bold" if is_sum else "normal",
                    zorder=3,
                )
                # Name with indent
                indent = 8 + max(0, t["level"] - 1) * 9
                name = t["name"]
                max_chars = 28 if t["level"] <= 2 else 26
                if len(name) > max_chars:
                    name = name[: max_chars - 1] + "…"
                ax.text(
                    margin_l + 36 + indent, cy, name,
                    ha="left", va="center", fontsize=7.6 if not is_sum else 7.4,
                    color=TEXT, fontproperties=prop,
                    fontweight="bold" if is_sum else "normal", zorder=3,
                )
                # Duration / dates
                ax.text(margin_l + 350, cy, t["dur_text"], ha="center", va="center",
                        fontsize=7.2, color=TEXT, fontproperties=prop, zorder=3)
                ax.text(margin_l + 420, cy, _fmt_cn_date(t["start"]), ha="center", va="center",
                        fontsize=7.2, color=TEXT, fontproperties=prop, zorder=3)
                ax.text(margin_l + 495, cy, _fmt_cn_date(t["finish"]), ha="center", va="center",
                        fontsize=7.2, color=TEXT, fontproperties=prop, zorder=3)

                # Gantt glyphs
                sx = x_at(t["start"])
                ex = x_at(t["finish"] + dt.timedelta(days=1))
                if is_ms:
                    dd = 4.2
                    mx = sx
                    diamond = patches.Polygon(
                        [[mx, cy - dd], [mx + dd, cy], [mx, cy + dd], [mx - dd, cy]],
                        closed=True, facecolor=TEXT, edgecolor=TEXT, lw=0.4, zorder=4,
                    )
                    ax.add_patch(diamond)
                    label = f"{t['start'].month}/{t['start'].day}"
                    ax.text(mx + 7, cy, label, ha="left", va="center", fontsize=5.6,
                            color=MUTED, fontproperties=prop, zorder=4)
                elif is_sum:
                    bw = max(ex - sx, 3)
                    bh = 5.0
                    ax.add_patch(patches.Rectangle(
                        (sx, cy - bh / 2), bw, bh,
                        linewidth=0, facecolor=MAROON, zorder=4,
                    ))
                    # hooks
                    hook = 4.0
                    ax.plot([sx, sx], [cy - bh / 2, cy - bh / 2 - hook], color=MAROON, lw=1.3, zorder=4)
                    ax.plot([sx + bw, sx + bw], [cy - bh / 2, cy - bh / 2 - hook], color=MAROON, lw=1.3, zorder=4)
                    ax.plot([sx - 1.5, sx + 1.5], [cy - bh / 2 - hook, cy - bh / 2 - hook], color=MAROON, lw=1.3, zorder=4)
                    ax.plot([sx + bw - 1.5, sx + bw + 1.5], [cy - bh / 2 - hook, cy - bh / 2 - hook], color=MAROON, lw=1.3, zorder=4)
                else:
                    bw = max(ex - sx, 2.2)
                    bh = 8.0
                    ax.add_patch(patches.Rectangle(
                        (sx, cy - bh / 2), bw, bh,
                        linewidth=0, facecolor=RED, zorder=4,
                    ))
                    # end date label when useful
                    if bw >= 8:
                        label = f"{t['finish'].month}/{t['finish'].day}"
                        ax.text(min(ex + 2, chart_x1 - 2), cy, label,
                                ha="left", va="center", fontsize=5.6,
                                color=MUTED, fontproperties=prop, zorder=4)

            # Footer legend
            ly = 24
            # task
            ax.add_patch(patches.Rectangle((margin_l, ly - 3.5), 22, 7.5, linewidth=0, facecolor=RED))
            ax.text(margin_l + 28, ly, "任务", ha="left", va="center", fontsize=7, color=TEXT, fontproperties=prop)
            # summary
            ax.add_patch(patches.Rectangle((margin_l + 70, ly - 2), 22, 4.5, linewidth=0, facecolor=MAROON))
            ax.plot([margin_l + 70, margin_l + 70], [ly - 2, ly - 6], color=MAROON, lw=1.2)
            ax.plot([margin_l + 92, margin_l + 92], [ly - 2, ly - 6], color=MAROON, lw=1.2)
            ax.text(margin_l + 98, ly, "汇总", ha="left", va="center", fontsize=7, color=TEXT, fontproperties=prop)
            # milestone
            dd = 3.5
            mx = margin_l + 150
            ax.add_patch(patches.Polygon(
                [[mx, ly - dd], [mx + dd, ly], [mx, ly + dd], [mx - dd, ly]],
                closed=True, facecolor=TEXT, edgecolor=TEXT, lw=0.3,
            ))
            ax.text(mx + 10, ly, "里程碑", ha="left", va="center", fontsize=7, color=TEXT, fontproperties=prop)
            # holiday
            ax.add_patch(patches.Rectangle((margin_l + 210, ly - 3.5), 22, 7.5, linewidth=0, facecolor=HOLIDAY))
            ax.text(margin_l + 238, ly, "春节假期", ha="left", va="center", fontsize=7, color=TEXT, fontproperties=prop)

            note = ("工期单位：个工作日、周按标准日历计（周一至周五，扣除法定节假日，1周为5个工作日）；"
                    "个自然日、月按连续日历计（1个月按30天），施工阶段仅春节至元宵停工")
            ax.text(margin_l + 310, ly, note, ha="left", va="center", fontsize=6.5,
                    color=MUTED, fontproperties=prop)
            ax.text(
                W - margin_r, ly, f"第 {pi} 页　共 {n_pages} 页",
                ha="right", va="center", fontsize=7.5, color=MUTED, fontproperties=prop,
            )

            pdf.savefig(fig)
            plt.close(fig)

    return out_path


def _infer_version(mpp_path: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    m = re.search(r"[Vv](\d+)", os.path.basename(mpp_path))
    return f"V{m.group(1)}" if m else ""


def _infer_out(mpp_path: str, out: str | None, version: str) -> str:
    if out:
        return out
    stem = Path(mpp_path).stem
    today = dt.date.today()
    stamp = today.strftime("%y%m%d")
    ver = version or "V0"
    return str(Path(mpp_path).with_name(f"{stamp}_ASC_____{ver}_____A3.pdf"))


def read_tasks_json(json_path: str):
    """Load tasks produced by tools/adjust_asc_schedule.py."""
    import json
    data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    title = data.get("title") or "项目总进度计划 (对内版)"
    version = data.get("version")
    holidays = list(CNY_DEFAULT)
    tasks = []
    for row in data.get("tasks", []):
        sd = dt.date.fromisoformat(row["start"]) if row.get("start") else None
        fd = dt.date.fromisoformat(row["finish"]) if row.get("finish") else None
        if not sd or not fd:
            continue
        unit = row.get("unit") or "d"
        dur = row.get("dur") or 0
        cal = row.get("cal_name") or ""
        # format duration text consistent with MPP reader
        if row.get("milestone") or (not row.get("summary") and float(dur) == 0):
            dur_text = f"{int(dur)} 个工作日"
        elif unit in ("w", "weeks"):
            dur_text = f"{_num(dur)} 周"
        elif unit in ("ed", "e"):
            dur_text = f"{_num(dur)} 天"
        elif unit in ("mo", "months"):
            dur_text = f"{(fd - sd).days + 1} 个自然日"
        elif "自然日" in cal:
            dur_text = f"{_num(dur)} 个自然日"
        elif row.get("summary"):
            dur_text = f"{_num(dur)} 个工作日"
        else:
            dur_text = f"{_num(dur)} 个工作日"
        tasks.append({
            "id": int(row["id"]),
            "level": int(row.get("level") or 1),
            "name": str(row.get("name") or ""),
            "dur_text": dur_text,
            "start": sd,
            "finish": fd,
            "summary": bool(row.get("summary")),
            "milestone": bool(row.get("milestone")),
        })
    return title, tasks, holidays, version


def _num(x) -> str:
    x = float(x)
    return str(int(x)) if abs(x - round(x)) < 1e-6 else (f"{x:.1f}".rstrip("0").rstrip("."))


CNY_DEFAULT = [
    (dt.date(2027, 2, 5), dt.date(2027, 2, 20), "2027春节"),
    (dt.date(2028, 1, 25), dt.date(2028, 2, 9), "2028春节"),
]


def main(argv=None):
    p = argparse.ArgumentParser(description="Export .mpp to ASC-style A3 Gantt PDF")
    p.add_argument("--mpp", default=None, help="Input .mpp path")
    p.add_argument("--json", default=None, help="Adjusted tasks JSON from adjust_asc_schedule.py")
    p.add_argument("--out", default=None, help="Output PDF path")
    p.add_argument("--title", default=None, help="Override chart title")
    p.add_argument("--version", default=None, help="Version label, e.g. V39")
    p.add_argument("--date", default=None, help="Compile date YYYY-MM-DD (default: today)")
    args = p.parse_args(argv)

    if not args.mpp and not args.json:
        print("Provide --mpp or --json", file=sys.stderr)
        return 2

    compile_date = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
    version = args.version
    if args.json:
        print(f"Reading JSON: {args.json}")
        title, tasks, holidays, json_ver = read_tasks_json(args.json)
        version = version or json_ver or ""
        out_path = args.out or str(Path(args.json).with_suffix(".pdf"))
    else:
        if not os.path.exists(args.mpp):
            print(f"MPP not found: {args.mpp}", file=sys.stderr)
            return 2
        version = _infer_version(args.mpp, version)
        out_path = _infer_out(args.mpp, args.out, version)
        print(f"Reading MPP: {args.mpp}")
        title, tasks, holidays = read_mpp_tasks(args.mpp)

    if args.title:
        title = args.title
    print(f"Title: {title}")
    print(f"Tasks: {len(tasks)} | holidays: {holidays}")

    build_a3_gantt_pdf(
        tasks,
        out_path,
        title=title or "项目总进度计划 (对内版)",
        version=version,
        compile_date=compile_date,
        holidays=holidays,
    )
    print(f"PDF written: {out_path} ({os.path.getsize(out_path)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
