"""Standalone exporter for UESTC EAMS course enrollment snapshot & weights.

Exports current course selection status, counts, and submitted weights to an Excel
(`.xlsx`) workbook (or `.csv` file) with a blank final column `最后是否选中` for
post-election statistics.

Reuses `eams_auth.BrowserTabBridge` and `eams_client` without modifying `app.py` or
`templates/index.html`.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import unicodedata
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from eams_auth import DEFAULT_ENTRY_URL, BrowserTabBridge
from eams_client import CountSnapshot, CourseLesson, DemoElectClient, ElectionProfile

HEADERS: list[str] = [
    "导出时间",
    "平台",
    "选课轮次",
    "课程序号",
    "课程代码",
    "课程名称",
    "课程性质",
    "课程类别",
    "学分",
    "教师",
    "校区",
    "上课时间与地点",
    "当前已选人数",
    "容量上限",
    "余量/超员",
    "报录比",
    "当前状态",
    "已投权重",
    "备注",
    "最后是否选中",
]

SHEET_ELECTED = "已选与投权明细"
SHEET_ALL = "全部课程快照"
SHEET_SUMMARY = "平台权重与统计汇总"

DEFAULT_SERVER_URL = "http://127.0.0.1:5888"
BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
EXPORTS_DIR = BASE_DIR / "exports"

_COMPULSORY_NAME_KEYWORDS = (
    "体育",
    "习近平",
    "微积分",
    "大学物理",
    "线性代数",
    "离散数学",
    "程序设计",
)


def detect_platform(
    profile_name: str = "",
    course_code: str = "",
    course_type: str = "",
    course_name: str = "",
    course_no: str = "",
) -> str:
    """Detect true A/B/C platform label from course metadata and profile name."""
    ctype = course_type or ""
    cname = course_name or ""
    no = (course_no or "").strip().upper()
    code = (course_code or "").strip().upper()
    prof = profile_name or ""

    if (
        re.search(r"体育|素质|新生项目", ctype)
        or re.search(r"体育|健身|网球|篮球|羽毛球|游泳|跆拳道|飞盘", cname)
        or re.match(r"^B\d", no)
        or re.match(r"^B\d", code)
    ):
        return "B平台"
    if re.match(r"^C\d", no) or re.match(r"^C\d", code):
        return "C平台"
    if re.match(r"^A\d", no) or re.match(r"^A\d", code):
        return "A平台"

    combined = f"{prof} {ctype}"
    m = re.search(r"([ABC])\s*平台", combined, re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()}平台"
    m2 = re.search(r"PLATFORM\s*([ABC])", combined, re.IGNORECASE)
    if m2:
        return f"{m2.group(1).upper()}平台"
    if code and code[0] in ("A", "B", "C") and "通识" not in ctype:
        return f"{code[0]}平台"
    return prof.strip() or "未知平台"


def deduplicate_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate courses that appear in multiple election profiles (e.g. A & B).

    Keeps the best record per course id and merges missing fields (elected/weight/counts).
    """

    def _score(rec: dict[str, Any]) -> tuple[int, int, int, int]:
        row = rec["row"]
        plat = str(rec.get("platform") or "")
        prof_name = str(row[2] or "")
        plat_match = 1 if (plat in ("A平台", "B平台", "C平台") and plat in prof_name) else 0
        is_elected = 1 if rec.get("elected") else 0
        has_weight = 1 if (row[17] != "" and row[17] is not None) else 0
        has_count = 1 if (row[12] != "" and row[12] is not None) else 0
        return (plat_match, is_elected, has_weight, has_count)

    best_by_key: dict[tuple[str, ...], dict[str, Any]] = {}
    order: list[tuple[str, ...]] = []
    for rec in records:
        rid = str(rec.get("id") or "").strip()
        if rid:
            key: tuple[str, ...] = ("id", rid)
        else:
            key = ("no_name", str(rec.get("no") or ""), str(rec["row"][5] or ""))

        if key not in best_by_key:
            best_by_key[key] = {**rec, "row": list(rec["row"])}
            order.append(key)
            continue

        cur = best_by_key[key]
        if _score(rec) > _score(cur):
            winner = {**rec, "row": list(rec["row"])}
            loser = cur
        else:
            winner = cur
            loser = rec

        if not winner["elected"] and loser["elected"]:
            winner["elected"] = True
            winner["row"][16] = "已选"
        if winner["row"][17] == "" and loser["row"][17] != "":
            winner["row"][17] = loser["row"][17]
        for idx in (12, 13, 14, 15):
            if winner["row"][idx] == "" and loser["row"][idx] != "":
                winner["row"][idx] = loser["row"][idx]
        best_by_key[key] = winner

    return [best_by_key[k] for k in order]


def classify_course_kind(course_type: str = "", course_name: str = "") -> str:
    """Classify course as '必修' or '选修', matching dashboard heuristics."""
    ctype = course_type or ""
    cname = course_name or ""
    if "必修" in ctype:
        return "必修"
    if ("选修" in ctype) or ("通识" in ctype):
        return "选修"
    if any(kw in cname for kw in _COMPULSORY_NAME_KEYWORDS):
        return "必修"
    return "选修"


def _to_number_or_blank(val: Any) -> float | int | str:
    if val is None or val == "":
        return ""
    if isinstance(val, bool):
        return ""
    if isinstance(val, (int, float)):
        return val
    s = str(val).strip()
    if not s:
        return ""
    try:
        num = float(s)
        return int(num) if num.is_integer() else num
    except ValueError:
        return s


def _display_width(text: Any) -> int:
    s = "" if text is None else str(text)
    if "\n" in s:
        s = max(s.splitlines(), key=len, default="")
    w = 0
    for ch in s:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def build_course_row(
    course: dict[str, Any],
    profile_name: str,
    exported_at: str,
) -> list[Any]:
    """Convert a normalized course dict into the 20-column export row."""
    code = str(course.get("code") or "")
    no = str(course.get("no") or "")
    name = str(course.get("name") or "")
    course_type = str(course.get("course_type") or "")
    platform = detect_platform(profile_name, code, course_type, course_name=name, course_no=no)
    kind = classify_course_kind(course_type, name)

    sc = course.get("sc")
    lc = course.get("lc")
    remaining = course.get("remaining")
    if remaining is None and isinstance(sc, (int, float)) and isinstance(lc, (int, float)):
        remaining = int(lc) - int(sc)

    ratio: float | str = ""
    if isinstance(sc, (int, float)) and isinstance(lc, (int, float)) and lc > 0:
        ratio = round(float(sc) / float(lc), 4)

    elected = bool(course.get("elected", False))
    status_text = "已选" if elected else "未选"
    my_weight = course.get("my_weight")
    weight_val: int | str = int(my_weight) if isinstance(my_weight, (int, float)) else ""

    return [
        exported_at,
        platform,
        profile_name,
        str(course.get("no") or ""),
        code,
        name,
        kind,
        course_type,
        _to_number_or_blank(course.get("credits")),
        str(course.get("teachers") or ""),
        str(course.get("campus") or ""),
        str(course.get("schedule") or ""),
        "" if sc is None else int(sc),
        "" if lc is None else int(lc),
        "" if remaining is None else int(remaining),
        ratio,
        status_text,
        weight_val,
        str(course.get("remark") or ""),
        "",  # 最后是否选中 (留空供后续统计填写)
    ]


def _lesson_to_dict(lesson: CourseLesson, snap: CountSnapshot | None) -> dict[str, Any]:
    return {
        "id": lesson.id,
        "no": lesson.no,
        "code": lesson.code,
        "name": lesson.name,
        "credits": lesson.credits,
        "teachers": lesson.teachers,
        "course_type": lesson.course_type,
        "campus": lesson.campus,
        "schedule": lesson.schedule,
        "remark": lesson.remark,
        "elected": lesson.elected,
        "my_weight": lesson.my_weight,
        "sc": snap.sc if snap is not None else None,
        "lc": snap.lc if snap is not None else None,
        "remaining": snap.remaining if snap is not None else None,
    }


def _collect_from_state_dict(
    state: dict[str, Any],
    exported_at: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    profile_name = str(state.get("active_profile_name") or state.get("active_profile_id") or "")
    rows: list[dict[str, Any]] = []
    for c in state.get("courses") or []:
        rows.append(
            {
                "platform": detect_platform(
                    profile_name,
                    str(c.get("code") or ""),
                    str(c.get("course_type") or ""),
                    course_name=str(c.get("name") or ""),
                    course_no=str(c.get("no") or ""),
                ),
                "elected": bool(c.get("elected", False)),
                "no": str(c.get("no") or ""),
                "id": str(c.get("id") or ""),
                "row": build_course_row(c, profile_name, exported_at),
            }
        )
    cashes: dict[str, int] = {}
    pc = state.get("platform_cashes")
    if isinstance(pc, dict):
        for k, v in pc.items():
            if isinstance(v, (int, float)):
                cashes[f"{str(k).upper().replace('平台', '')}平台"] = int(v)
    return rows, cashes


def fetch_snapshot_from_server(
    server_url: str = DEFAULT_SERVER_URL,
    profile_id: str | None = None,
    current_only: bool = False,
    exported_at: str | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fetch snapshot from the running local Flask dashboard without opening a second browser."""
    base = server_url.rstrip("/")
    ts = exported_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if progress_cb:
        progress_cb(f"正在连接本地看板：{base}/api/state ...")
    resp = requests.get(f"{base}/api/state", timeout=10)
    resp.raise_for_status()
    state = resp.json()
    mode = state.get("mode", "unauthenticated")
    if mode not in ("live", "demo"):
        raise RuntimeError("本地看板尚未登录教务系统（也未处于演示模式）。")

    profiles = state.get("profiles") or []
    orig_pid = str(state.get("active_profile_id") or "")

    target_pids: list[str]
    if profile_id:
        target_pids = [str(profile_id)]
    elif current_only or not profiles:
        target_pids = [orig_pid] if orig_pid else []
    else:
        target_pids = [str(p["id"]) for p in profiles if p.get("id")]

    all_rows: list[dict[str, Any]] = []
    cashes: dict[str, int] = {}

    if not target_pids:
        return _collect_from_state_dict(state, ts)

    switched = False
    try:
        for pid in target_pids:
            if pid == orig_pid:
                cur_state = state
                if progress_cb:
                    progress_cb(f"正在读取当前轮次 ({pid}) ...")
            else:
                if progress_cb:
                    progress_cb(f"正在切换并读取轮次 ({pid}) ...")
                r = requests.post(f"{base}/api/profile", json={"profile_id": pid}, timeout=90)
                r.raise_for_status()
                payload = r.json()
                cur_state = payload.get("state") or payload
                switched = True
            rows, p_cashes = _collect_from_state_dict(cur_state, ts)
            all_rows.extend(rows)
            cashes.update(p_cashes)
    finally:
        if switched and orig_pid:
            try:
                if progress_cb:
                    progress_cb("正在恢复本地看板原选课轮次 ...")
                requests.post(f"{base}/api/profile", json={"profile_id": orig_pid}, timeout=60)
            except Exception:
                pass

    return deduplicate_records(all_rows), cashes


def fetch_snapshot_from_browser(
    entry_url: str = DEFAULT_ENTRY_URL,
    browser_prefer: str = "default",
    profile_id: str | None = None,
    exported_at: str | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Open BrowserTabBridge directly, pull all profiles (or one), and close cleanly."""
    ts = exported_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    bridge = BrowserTabBridge()
    all_rows: list[dict[str, Any]] = []
    cashes: dict[str, int] = {}
    try:
        if progress_cb:
            progress_cb("正在打开浏览器，请在弹出的窗口中完成教务系统登录 ...")
        bridge.start_and_wait_login(entry_url=entry_url, browser_prefer=browser_prefer)
        if progress_cb:
            progress_cb("登录成功，正在读取开放的选课轮次 ...")
        profiles, notice = bridge.list_profiles()
        if not profiles:
            raise RuntimeError(f"未检测到开放的选课轮次。页面提示：{notice or '（无）'}")

        if profile_id:
            target_profiles = [p for p in profiles if p.id == str(profile_id)]
            if not target_profiles:
                target_profiles = [ElectionProfile(id=str(profile_id), name=f"选课轮次 {profile_id}")]
        else:
            target_profiles = profiles

        for idx, prof in enumerate(target_profiles, start=1):
            if progress_cb:
                progress_cb(f"[{idx}/{len(target_profiles)}] 正在抓取：{prof.name} ...")
            lessons, counts, _src, _tt = bridge.enter_profile_and_fetch_lessons(prof.id, profile_name=prof.name)
            for lesson in lessons:
                cdict = _lesson_to_dict(lesson, counts.get(lesson.id))
                all_rows.append(
                    {
                        "platform": detect_platform(prof.name, lesson.code, lesson.course_type, course_name=lesson.name, course_no=lesson.no),
                        "elected": bool(lesson.elected),
                        "no": lesson.no,
                        "id": lesson.id,
                        "row": build_course_row(cdict, prof.name, ts),
                    }
                )
            for k, v in (bridge.platform_cashes or {}).items():
                if isinstance(v, (int, float)):
                    cashes[f"{str(k).upper().replace('平台', '')}平台"] = int(v)
    finally:
        bridge.close()

    return deduplicate_records(all_rows), cashes


def fetch_snapshot_from_demo(
    profile_id: str | None = None,
    exported_at: str | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Collect simulated enrollment data from DemoElectClient."""
    ts = exported_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if progress_cb:
        progress_cb("正在生成演示选课数据 ...")
    client = DemoElectClient()
    profiles, _ = client.list_profiles()
    if profile_id:
        profiles = [p for p in profiles if p.id == str(profile_id)] or profiles[:1]

    all_rows: list[dict[str, Any]] = []
    for prof in profiles:
        lessons = client.fetch_lessons(prof.id)
        counts = client.fetch_counts(prof.id)
        for lesson in lessons:
            cdict = _lesson_to_dict(lesson, counts.get(lesson.id))
            all_rows.append(
                {
                    "platform": detect_platform(prof.name, lesson.code, lesson.course_type, course_name=lesson.name, course_no=lesson.no),
                    "elected": bool(lesson.elected),
                    "no": lesson.no,
                    "id": lesson.id,
                    "row": build_course_row(cdict, prof.name, ts),
                }
            )
    cashes = {"A平台": int(client.remaining_weight), "B平台": 100, "C平台": 100}
    return deduplicate_records(all_rows), cashes


def _style_data_sheet(
    ws: Any,
    rows: list[list[Any]],
    header_fill: PatternFill,
    result_header_fill: PatternFill,
    result_cell_fill: PatternFill,
) -> None:
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="0F172A")
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_align = Alignment(horizontal="left", vertical="center", wrap_text=True)

    last_col_idx = len(HEADERS)
    for col_idx, text in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=text)
        cell.font = header_font
        cell.fill = result_header_fill if col_idx == last_col_idx else header_fill
        cell.alignment = center_align
        cell.border = border
    ws.row_dimensions[1].height = 28

    center_cols = {2, 7, 9, 11, 13, 14, 15, 16, 17, 18, 20}
    for row_idx, rdata in enumerate(rows, start=2):
        for col_idx, val in enumerate(rdata, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = body_font
            cell.border = border
            cell.alignment = center_align if col_idx in center_cols else left_align
            if col_idx == 16 and isinstance(val, (int, float)):
                cell.number_format = "0.00"
            elif col_idx in (13, 14, 15, 18) and isinstance(val, (int, float)):
                cell.number_format = "0"
            elif col_idx == 9 and isinstance(val, (int, float)):
                cell.number_format = "0.#"
            if col_idx == last_col_idx:
                cell.fill = result_cell_fill

    # Add Excel dropdown validation for `最后是否选中`
    last_col_letter = get_column_letter(last_col_idx)
    max_dv_row = max(len(rows) + 50, 200)
    dv = DataValidation(type="list", formula1='"是,否"', allow_blank=True)
    dv.error = "请填写：是 或 否"
    dv.errorTitle = "输入提示"
    dv.prompt = "选择：是 / 否"
    dv.promptTitle = "最后是否选中"
    ws.add_data_validation(dv)
    dv.add(f"{last_col_letter}2:{last_col_letter}{max_dv_row}")

    # Auto-fit column widths (CJK-aware)
    for col_idx, title in enumerate(HEADERS, start=1):
        max_w = _display_width(title) + 4
        for rdata in rows[:500]:
            if col_idx - 1 < len(rdata):
                w = _display_width(rdata[col_idx - 1]) + 2
                if w > max_w:
                    max_w = w
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_w, 10), 42)

    ws.freeze_panes = "A2"
    end_row = max(len(rows) + 1, 2)
    ws.auto_filter.ref = f"A1:{last_col_letter}{end_row}"


def export_to_xlsx(
    records: list[dict[str, Any]],
    platform_cashes: dict[str, int],
    output_path: Path,
) -> Path:
    """Write snapshot workbook with 3 sheets and auto-updating statistics formulas."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    records = deduplicate_records(records)

    elected_records = sorted(
        [r for r in records if r["elected"]],
        key=lambda r: (r["platform"], r["no"], r["id"]),
    )
    all_records = sorted(
        records,
        key=lambda r: (r["platform"], 0 if r["elected"] else 1, r["no"], r["id"]),
    )

    elected_rows = [r["row"] for r in elected_records]
    all_rows = [r["row"] for r in all_records]

    wb = Workbook()
    header_fill = PatternFill(fill_type="solid", start_color="1E3A8A", end_color="1E3A8A")
    result_header_fill = PatternFill(fill_type="solid", start_color="B45309", end_color="B45309")
    result_cell_fill = PatternFill(fill_type="solid", start_color="FFFBEB", end_color="FFFBEB")

    ws_elected = wb.active
    ws_elected.title = SHEET_ELECTED
    _style_data_sheet(ws_elected, elected_rows, header_fill, result_header_fill, result_cell_fill)

    ws_all = wb.create_sheet(title=SHEET_ALL)
    _style_data_sheet(ws_all, all_rows, header_fill, result_header_fill, result_cell_fill)

    # Sheet 3: Platform weight summary + formula-driven statistics
    ws_sum = wb.create_sheet(title=SHEET_SUMMARY)
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    title_font = Font(name="Microsoft YaHei", size=12, bold=True, color="0F172A")
    hdr_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="0F172A")
    bold_font = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")

    ws_sum["A1"] = "平台权重汇总"
    ws_sum["A1"].font = title_font
    plat_headers = ["平台", "已选门数", "已投权重合计", "系统剩余权重", "已投+剩余"]
    for idx, h in enumerate(plat_headers, start=1):
        c = ws_sum.cell(row=2, column=idx, value=h)
        c.font = hdr_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    platforms_seen: list[str] = ["A平台", "B平台", "C平台"]
    for r in records:
        if r["platform"] not in platforms_seen:
            platforms_seen.append(r["platform"])
    for p in platform_cashes:
        if p not in platforms_seen:
            platforms_seen.append(p)

    sheet1_ref = f"'{SHEET_ELECTED}'"
    max_r = max(len(elected_rows) + 1, 2)
    plat_col = f"{sheet1_ref}!$B$2:$B${max_r}"
    weight_col = f"{sheet1_ref}!$R$2:$R${max_r}"
    credit_col = f"{sheet1_ref}!$I$2:$I${max_r}"
    result_col = f"{sheet1_ref}!$T$2:$T${max_r}"

    cur_row = 3
    for plat in platforms_seen:
        ws_sum.cell(row=cur_row, column=1, value=plat).font = bold_font
        ws_sum.cell(row=cur_row, column=2, value=f'=COUNTIF({plat_col},A{cur_row})')
        ws_sum.cell(row=cur_row, column=3, value=f'=SUMIF({plat_col},A{cur_row},{weight_col})')
        rem = platform_cashes.get(plat)
        ws_sum.cell(row=cur_row, column=4, value=rem if rem is not None else "")
        ws_sum.cell(row=cur_row, column=5, value=f'=IF(D{cur_row}="","",C{cur_row}+D{cur_row})')
        for cidx in range(1, 6):
            cell = ws_sum.cell(row=cur_row, column=cidx)
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center")
            if cidx > 1:
                cell.font = body_font
                cell.number_format = "0"
        cur_row += 1

    # Section B: Auto-updating final result statistics
    stat_title_row = cur_row + 1
    ws_sum.cell(row=stat_title_row, column=1, value=f"最终结果统计（在「{SHEET_ELECTED}」第 T 列填写“是/否”后自动更新）").font = title_font
    stat_hdr_row = stat_title_row + 1
    for idx, h in enumerate(["统计指标", "数值", "说明"], start=1):
        c = ws_sum.cell(row=stat_hdr_row, column=idx, value=h)
        c.font = hdr_font
        c.fill = result_header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    stats_spec = [
        ("已选课程总数", f"=COUNTA({sheet1_ref}!$F$2:$F${max_r})", "当前快照已选/已投门数", "0"),
        ("已填写结果数", f'=COUNTIF({result_col},"是")+COUNTIF({result_col},"否")', "已填入“是”或“否”的门数", "0"),
        ("最终选中数", f'=COUNTIF({result_col},"是")', "最后成功选中的门数", "0"),
        ("最终未中数", f'=COUNTIF({result_col},"否")', "最后落选/未选中的门数", "0"),
        ("整体中签率", f'=IF(B{stat_hdr_row + 2}=0,"",B{stat_hdr_row + 3}/B{stat_hdr_row + 2})', "最终选中数 ÷ 已填写结果数", "0.0%"),
        ("选中课程平均权重", f'=IFERROR(AVERAGEIF({result_col},"是",{weight_col}),"")', "仅统计填写“是”的课程", "0.0"),
        ("未中课程平均权重", f'=IFERROR(AVERAGEIF({result_col},"否",{weight_col}),"")', "仅统计填写“否”的课程", "0.0"),
        ("最终选中总学分", f'=SUMIF({result_col},"是",{credit_col})', "已中签课程学分之和", "0.0"),
    ]

    for offset, (label, formula, note, num_fmt) in enumerate(stats_spec, start=1):
        r = stat_hdr_row + offset
        c1 = ws_sum.cell(row=r, column=1, value=label)
        c2 = ws_sum.cell(row=r, column=2, value=formula)
        c3 = ws_sum.cell(row=r, column=3, value=note)
        c1.font = bold_font
        c2.font = bold_font
        c3.font = body_font
        c1.alignment = Alignment(horizontal="left", vertical="center")
        c2.alignment = Alignment(horizontal="center", vertical="center")
        c3.alignment = Alignment(horizontal="left", vertical="center")
        c2.number_format = num_fmt
        for c in (c1, c2, c3):
            c.border = border

    ws_sum.column_dimensions["A"].width = 24
    ws_sum.column_dimensions["B"].width = 16
    ws_sum.column_dimensions["C"].width = 30
    ws_sum.column_dimensions["D"].width = 16
    ws_sum.column_dimensions["E"].width = 16

    wb.save(str(output_path))
    return output_path


def export_to_csv(
    records: list[dict[str, Any]],
    output_path: Path,
    only_elected: bool = False,
) -> Path:
    """Write snapshot rows to a UTF-8 with BOM CSV file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    records = deduplicate_records(records)
    filtered = [r for r in records if (not only_elected or r["elected"])]
    filtered.sort(key=lambda r: (r["platform"], 0 if r["elected"] else 1, r["no"], r["id"]))
    with output_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
        for rec in filtered:
            writer.writerow(rec["row"])
    return output_path


def _resolve_output_path(output: str | None, fmt: str) -> tuple[Path, str]:
    actual_fmt = fmt.lower()
    if output:
        p = Path(output)
        if p.suffix.lower() == ".csv":
            actual_fmt = "csv"
        elif p.suffix.lower() == ".xlsx":
            actual_fmt = "xlsx"
        elif not p.suffix:
            p = p.with_suffix(f".{actual_fmt}")
        return p.resolve(), actual_fmt
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return (EXPORTS_DIR / f"选课快照_{stamp}.{actual_fmt}").resolve(), actual_fmt


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="导出电子科大教务系统当前选课情况与已投权重，并在末尾预留「最后是否选中」列用于统计。"
    )
    parser.add_argument("-o", "--output", default=None, help="输出文件路径（默认 exports/选课快照_时间戳.xlsx）")
    parser.add_argument("--format", choices=["xlsx", "csv"], default="xlsx", help="导出格式：xlsx（默认）或 csv")
    parser.add_argument(
        "--source",
        choices=["auto", "server", "browser", "demo"],
        default="auto",
        help="数据来源：auto（优先读取本地看板，否则打开浏览器）、server、browser 或 demo",
    )
    parser.add_argument("--server-url", default=DEFAULT_SERVER_URL, help=f"本地看板地址（默认 {DEFAULT_SERVER_URL}）")
    parser.add_argument("--url", default=DEFAULT_ENTRY_URL, help="教务系统选课入口 URL")
    parser.add_argument("--browser", choices=["default", "auto", "edge", "chrome"], default="default", help="直接登录时使用的浏览器（默认跟随系统默认浏览器）")
    parser.add_argument("--profile-id", default=None, help="仅导出指定轮次 profile_id（默认导出全部开放轮次）")
    parser.add_argument("--current-only", action="store_true", help="从本地看板导出时，仅导出当前激活轮次而不切换平台")
    parser.add_argument("--only-elected", action="store_true", help="导出 CSV 时仅包含已选课程")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_path, fmt = _resolve_output_path(args.output, args.format)
    exported_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    source = args.source
    records: list[dict[str, Any]] = []
    cashes: dict[str, int] = {}

    if source == "auto":
        try:
            records, cashes = fetch_snapshot_from_server(
                server_url=args.server_url,
                profile_id=args.profile_id,
                current_only=args.current_only,
                exported_at=exported_at,
            )
            source = "server"
        except Exception as exc:
            print(f"[提示] 未能从本地看板读取（{exc}），将改用浏览器登录方式抓取……", file=sys.stderr)
            source = "browser"

    if source == "server" and not records:
        records, cashes = fetch_snapshot_from_server(
            server_url=args.server_url,
            profile_id=args.profile_id,
            current_only=args.current_only,
            exported_at=exported_at,
        )
    elif source == "browser":
        records, cashes = fetch_snapshot_from_browser(
            entry_url=args.url,
            browser_prefer=args.browser,
            profile_id=args.profile_id,
            exported_at=exported_at,
        )
    elif source == "demo":
        records, cashes = fetch_snapshot_from_demo(
            profile_id=args.profile_id,
            exported_at=exported_at,
        )

    if fmt == "csv":
        export_to_csv(records, out_path, only_elected=args.only_elected)
    else:
        export_to_xlsx(records, cashes, out_path)

    elected_cnt = sum(1 for r in records if r["elected"])
    print(f"[完成] 数据来源：{source}")
    print(f"[完成] 共导出 {len(records)} 门课程（其中已选 {elected_cnt} 门）")
    print(f"[完成] 已保存至：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
