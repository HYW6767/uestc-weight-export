"""UESTC Supwisdom EAMS `stdElectCourse` HTTP client, fast JS/HTML parsers, and demo simulator."""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import json5
import requests
from bs4 import BeautifulSoup

from eams_auth import AuthSession, build_requests_session, is_login_html, is_login_url, save_cached_session

WEEKDAY_MAP = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}

RATE_LIMIT_MARKERS = (
    "请不要过快点击",
    "点击过快",
    "访问过于频繁",
    "操作过于频繁",
)

DUPLICATE_LOGIN_MARKERS = (
    "重复登录",
    "已将之前的登录踢出",
)

_COUNT_ENTRY_RE = re.compile(
    r"""(?:'([^']+)'|"([^"]+)"|([A-Za-z0-9_.-]+))\s*:\s*\{([^{}]*)\}"""
)
_SC_RE = re.compile(r"""(?:'sc'|"sc"|\bsc\b)\s*:\s*(-?\d+)""")
_LC_RE = re.compile(r"""(?:'lc'|"lc"|\blc\b)\s*:\s*(-?\d+)""")
_UNQUOTED_KEY_RE = re.compile(r"""([{,]\s*)([A-Za-z_$][A-Za-z0-9_$]*)(\s*:)""")


class SessionExpiredError(RuntimeError):
    """Raised when EAMS redirects to CAS login or returns a login page."""


class RateLimitError(RuntimeError):
    """Raised when EAMS throttles requests with '请不要过快点击'."""


@dataclass
class ElectionProfile:
    id: str
    name: str
    description: str = ""


@dataclass
class CourseLesson:
    id: str
    no: str
    code: str
    name: str
    credits: float | str = ""
    teachers: str = ""
    course_type: str = ""
    campus: str = ""
    schedule: str = ""
    remark: str = ""
    elected: bool = False
    teacher_links: list[dict[str, str]] = field(default_factory=list)
    slots: list[dict[str, Any]] = field(default_factory=list)
    my_weight: int | None = None


@dataclass
class CountSnapshot:
    sc: int
    lc: int

    @property
    def remaining(self) -> int:
        return self.lc - self.sc


@dataclass
class ProfileContext:
    profile_id: str
    elected_ids: set[str] = field(default_factory=set)
    project_id: str = ""
    semester_id: str = ""
    elec_session_time: str = ""
    has_captcha: bool = False


@dataclass
class ElectResult:
    success: bool
    message: str
    elected: bool | None = None
    captcha_required: bool = False


def _check_response_health(resp: requests.Response) -> None:
    if resp.status_code >= 400:
        raise RuntimeError(f"请求失败，HTTP {resp.status_code}: {resp.url}")
    if is_login_url(resp.url or ""):
        raise SessionExpiredError("教务系统登录态已过期，已跳转至统一身份认证页面")
    text = resp.text or ""
    if len(text) < 50000:
        for marker in RATE_LIMIT_MARKERS:
            if marker in text:
                raise RateLimitError(f"触发教务系统频率限制：{marker}")
    if is_login_html(text):
        raise SessionExpiredError("教务系统登录态已过期（返回了登录页面）")


def _is_duplicate_login_page(html: str) -> bool:
    return bool(html) and len(html) < 50000 and any(marker in html for marker in DUPLICATE_LOGIN_MARKERS)


def _upgrade_scheme_if_same_host(resolved_url: str, current_url: str) -> str:
    cur = urlparse(current_url or "")
    res = urlparse(resolved_url or "")
    if cur.scheme.lower() == "https" and res.scheme.lower() == "http" and cur.hostname == res.hostname:
        return res._replace(scheme="https").geturl()
    return resolved_url


def _extract_continue_url(html: str, current_url: str) -> str | None:
    soup = BeautifulSoup(html or "", "html.parser")
    fallback_href: str | None = None
    for tag in soup.find_all("a", href=True):
        href = str(tag["href"]).strip()
        if not href or href.lower().startswith("javascript:"):
            continue
        resolved = _upgrade_scheme_if_same_host(urljoin(current_url, href), current_url)
        label = tag.get_text(" ", strip=True)
        if "点击此处" in label or "继续" in label:
            return resolved
        if fallback_href is None:
            fallback_href = resolved
    return fallback_href


def _extract_js_literal(js_text: str, var_name: str, open_ch: str, close_ch: str) -> str | None:
    """Extract the balanced JS literal assigned to `var_name` (string-aware)."""
    match = re.search(rf"\b{re.escape(var_name)}\s*=\s*\{open_ch}", js_text)
    if not match:
        return None
    start = match.end() - 1
    depth = 0
    in_quote: str | None = None
    escaped = False
    n = len(js_text)
    i = start
    while i < n:
        ch = js_text[i]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "/" and i + 1 < n and js_text[i + 1] == "/":
                # Line comment
                nl = js_text.find("\n", i + 2)
                if nl == -1:
                    break
                i = nl
            elif ch == "/" and i + 1 < n and js_text[i + 1] == "*":
                # Block comment
                end_c = js_text.find("*/", i + 2)
                if end_c == -1:
                    break
                i = end_c + 1
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return js_text[start : i + 1]
        i += 1
    return None


def _js_to_strict_json(js_literal: str) -> str:
    """Convert common JS object/array syntax into strict JSON in one string-aware pass.

    Handles single-quoted strings, escaped apostrophes, unquoted identifier keys,
    line/block comments, and trailing commas. Falls back to `json5.loads` if needed.
    """
    out: list[str] = []
    n = len(js_literal)
    i = 0
    while i < n:
        ch = js_literal[i]
        if ch == "'":
            # Convert single-quoted JS string -> double-quoted JSON string
            out.append('"')
            i += 1
            while i < n:
                sc = js_literal[i]
                if sc == "\\":
                    if i + 1 < n:
                        nxt = js_literal[i + 1]
                        if nxt == "'":
                            out.append("'")
                            i += 2
                            continue
                        out.append("\\")
                        out.append(nxt)
                        i += 2
                        continue
                    out.append("\\\\")
                    i += 1
                elif sc == '"':
                    out.append('\\"')
                    i += 1
                elif sc == "\n":
                    out.append("\\n")
                    i += 1
                elif sc == "\r":
                    out.append("\\r")
                    i += 1
                elif sc == "\t":
                    out.append("\\t")
                    i += 1
                elif sc == "'":
                    out.append('"')
                    i += 1
                    break
                else:
                    out.append(sc)
                    i += 1
        elif ch == '"':
            # Copy double-quoted string verbatim
            out.append('"')
            i += 1
            while i < n:
                sc = js_literal[i]
                if sc == "\\" and i + 1 < n:
                    out.append(sc)
                    out.append(js_literal[i + 1])
                    i += 2
                elif sc == '"':
                    out.append('"')
                    i += 1
                    break
                else:
                    out.append(sc)
                    i += 1
        elif ch == "/" and i + 1 < n and js_literal[i + 1] == "/":
            nl = js_literal.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
        elif ch == "/" and i + 1 < n and js_literal[i + 1] == "*":
            end_c = js_literal.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
        elif ch in "{,":
            out.append(ch)
            i += 1
            # Peek whitespace + optional unquoted identifier key + colon
            ws_start = i
            while i < n and js_literal[i] in " \t\r\n":
                i += 1
            if i < n and (js_literal[i].isalpha() or js_literal[i] in "_$"):
                key_start = i
                while i < n and (js_literal[i].isalnum() or js_literal[i] in "_$"):
                    i += 1
                key_end = i
                after_ws_start = i
                while i < n and js_literal[i] in " \t\r\n":
                    i += 1
                if i < n and js_literal[i] == ":":
                    key = js_literal[key_start:key_end]
                    out.append(js_literal[ws_start:key_start])
                    out.append('"')
                    out.append(key)
                    out.append('"')
                    out.append(js_literal[after_ws_start:i])
                    out.append(":")
                    i += 1
                else:
                    out.append(js_literal[ws_start:i])
            else:
                out.append(js_literal[ws_start:i])
        else:
            out.append(ch)
            i += 1

    text = "".join(out)
    # Remove trailing commas before } or ] (safe outside strings if rare, handled by fallback otherwise).
    return re.sub(r",\s*([}\]])", r"\1", text)


def _loads_js_data(js_literal: str) -> Any:
    try:
        return json.loads(_js_to_strict_json(js_literal))
    except json.JSONDecodeError:
        return json5.loads(js_literal)


def parse_profiles_html(html: str) -> tuple[list[ElectionProfile], str]:
    """Extract available election profiles (`electionProfile.id`) and page notice text."""
    soup = BeautifulSoup(html or "", "html.parser")
    profiles: list[ElectionProfile] = []
    seen_ids: set[str] = set()

    def _add_profile(pid: str, name: str, desc: str = "") -> None:
        if pid in seen_ids:
            return
        seen_ids.add(pid)
        clean_name = re.sub(r"\s+", " ", name).strip() or f"选课轮次 {pid}"
        clean_desc = re.sub(r"\s+", " ", desc).strip()
        profiles.append(ElectionProfile(id=pid, name=clean_name, description=clean_desc))

    # 1. Links pointing to defaultPage / stdElectCourse with electionProfile.id or profileId
    for tag in soup.find_all("a", href=True):
        href = str(tag["href"])
        match = re.search(r"(?:electionProfile\.id|profileId)=(\d+)", href)
        if not match:
            continue
        pid = match.group(1)
        row = tag.find_parent("tr") or tag.parent
        raw_link_text = tag.get_text(" ", strip=True)
        is_generic = not raw_link_text or bool(
            re.match(r"^(?:进入选课|选课|点击进入)[>\s»]*$", raw_link_text)
        )
        title = raw_link_text
        desc = ""
        if row is not None:
            row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True)).strip()
            row_text = re.sub(r"(?:进入选课|点击缴费)[>\s»]*", "", row_text).strip()
            if is_generic:
                split_m = re.split(r"\s*(?:选课开放时间|开放时间|退课开放时间|将于)", row_text, maxsplit=1)
                candidate = split_m[0].strip(" -—:：")
                if len(candidate) > 60:
                    candidate = candidate[:60].rstrip() + "..."
                title = candidate or f"选课轮次 {pid}"
                if len(split_m) > 1:
                    desc = split_m[1].strip(" :：")[:120]
            else:
                desc = row_text.replace(raw_link_text, "").strip()[:120]
        _add_profile(pid, title, desc)

    # 2. Hidden inputs / forms
    for inp in soup.find_all("input", attrs={"name": re.compile(r"electionProfile\.id|profileId")}):
        val = str(inp.get("value") or "").strip()
        if not val.isdigit():
            continue
        form = inp.find_parent("form") or inp.parent
        text = form.get_text(" ", strip=True) if form else ""
        _add_profile(val, text or f"选课轮次 {val}")

    # 3. Fallback regex across inline JS / raw HTML
    for match in re.finditer(r"(?:electionProfile\.id|profileId)\s*[:=]\s*['\"]?(\d+)", html or ""):
        _add_profile(match.group(1), f"选课轮次 {match.group(1)}")

    # Extract concise notice text for empty-round diagnostics
    for script in soup(["script", "style"]):
        script.decompose()
    notice = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    if len(notice) > 280:
        notice = notice[:280] + "..."
    return profiles, notice


def parse_default_page_html(html: str, profile_id: str) -> ProfileContext:
    """Parse `stdElectCourse!defaultPage.action` for elected IDs and optional fallback params."""
    elected_ids: set[str] = set()
    for match in re.finditer(
        r"""electedIds\s*\[\s*['"]l?(\d+)['"]\s*\]\s*=\s*true""",
        html or "",
    ):
        elected_ids.add(match.group(1))
    for match in re.finditer(r"""\blessonIds\.push\s*\(\s*['"]?(\d+)['"]?\s*\)""", html or ""):
        elected_ids.add(match.group(1))

    project_id = ""
    semester_id = ""
    elec_session_time = ""
    proj_m = re.search(r"""projectId\s*[:=]\s*['"]?(\d+)""", html or "")
    if proj_m:
        project_id = proj_m.group(1)
    sem_m = re.search(r"""semesterId\s*[:=]\s*['"]?(\d+)""", html or "")
    if sem_m:
        semester_id = sem_m.group(1)

    est_m = re.search(
        r"""<input[^>]*name=['"]elecSessionTime['"][^>]*value=['"]([^'"]+)['"]""",
        html or "",
        re.IGNORECASE,
    )
    if est_m:
        elec_session_time = est_m.group(1).strip()
    else:
        est_js = re.search(r"""elecSessionTime\s*[:=]\s*['"]([^'"]+)['"]""", html or "")
        if est_js:
            elec_session_time = est_js.group(1).strip()

    lower_html = (html or "").lower()
    has_captcha = any(
        marker in lower_html
        for marker in ("captcha_response", "jcaptcha", "captcharesponse")
    ) or ("验证码" in (html or "") and "batchoperator" in lower_html)

    return ProfileContext(
        profile_id=str(profile_id),
        elected_ids=elected_ids,
        project_id=project_id,
        semester_id=semester_id,
        elec_session_time=elec_session_time,
        has_captcha=has_captcha,
    )


def parse_batch_operator_html(html: str, elect: bool) -> ElectResult:
    """Parse response HTML/text from `stdElectCourse!batchOperator.action`."""
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    clean_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    lower_text = clean_text.lower()

    if "验证码" in clean_text or "captcha" in lower_text:
        return ElectResult(
            success=False,
            message="该选课轮次开启了选课提交验证码，程序无法自动绕过，请直接在原教务网页提交。",
            elected=None,
            captcha_required=True,
        )

    failure_markers = ("失败", "错误", "未成功", "已满", "冲突", "超出", "不能", "不允许", "不在选课")
    if "成功" in clean_text and not any(m in clean_text for m in failure_markers):
        return ElectResult(
            success=True,
            message=clean_text,
            elected=elect,
        )

    return ElectResult(
        success=False,
        message=clean_text or ("选课失败" if elect else "退课失败"),
        elected=None,
    )


def _strip_html(text: str) -> str:
    """Strip HTML tags from a field value and normalize whitespace/commas."""
    raw = str(text or "")
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        for br in soup.find_all("br"):
            br.replace_with(" ")
        raw = soup.get_text(" ", strip=True)
    cleaned = re.sub(r"\s+", " ", raw).strip()
    cleaned = re.sub(r"\s*,\s*", ", ", cleaned)
    return cleaned


def _parse_teachers(raw: Any) -> tuple[str, list[dict[str, str]]]:
    """Parse EAMS `teachers` field (plain text, HTML `<a>` links, or list) into clean text and links."""
    if raw is None:
        return "", []

    links: list[dict[str, str]] = []
    names: list[str] = []

    if isinstance(raw, str):
        if "<" in raw and ">" in raw:
            soup = BeautifulSoup(raw, "html.parser")
            for node in soup.contents:
                if getattr(node, "name", None) == "a":
                    t_name = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
                    href = str(node.get("href") or "").strip()
                    if href and not re.match(r"^https?://", href, re.IGNORECASE):
                        href = ""
                    if t_name:
                        names.append(t_name)
                        links.append({"name": t_name, "url": href})
                else:
                    text = str(node.get_text(" ", strip=True) if hasattr(node, "get_text") else node)
                    for part in text.split(","):
                        clean = re.sub(r"\s+", " ", part).strip()
                        if clean:
                            names.append(clean)
                            links.append({"name": clean, "url": ""})
            return ", ".join(names), links
        clean = _strip_html(raw)
        return clean, []

    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                t_name = _strip_html(str(item.get("name") or item.get("personName") or ""))
                if t_name:
                    names.append(t_name)
            else:
                t_name = _strip_html(str(item))
                if t_name:
                    names.append(t_name)
        return ", ".join(names), []

    return _strip_html(str(raw)), []


_WEEKDAY_NAME_TO_INT = {v: k for k, v in WEEKDAY_MAP.items()}


def extract_arrange_slots(arrange_info: Any) -> list[dict[str, Any]]:
    """Extract deduplicated structured schedule slots from EAMS `arrangeInfo` list or formatted string."""
    slots: list[dict[str, Any]] = []
    seen: set[tuple[int, int, int, str, str]] = set()

    def _add(wd: int, su: int, eu: int, weeks: str, room: str) -> None:
        if wd < 1 or wd > 7 or su < 1 or eu < su:
            return
        key = (wd, su, eu, weeks, room)
        if key in seen:
            return
        seen.add(key)
        slots.append(
            {
                "week_day": wd,
                "start_unit": su,
                "end_unit": eu,
                "weeks": weeks,
                "room": room,
            }
        )

    if isinstance(arrange_info, list):
        for slot in arrange_info:
            if not isinstance(slot, dict):
                continue
            try:
                wd = int(slot.get("weekDay") or 0)
                su = int(slot.get("startUnit") or 0)
                eu = int(slot.get("endUnit") or su)
            except (TypeError, ValueError):
                continue
            week_digest = str(slot.get("weekStateDigest") or slot.get("weekState") or "").strip()
            if week_digest and re.fullmatch(r"[01]+", week_digest):
                week_digest = ""
            elif week_digest and "周" not in week_digest:
                week_digest = f"{week_digest}周"
            rooms = slot.get("rooms") or slot.get("roomName") or ""
            if isinstance(rooms, list):
                rooms = ",".join(str(r.get("name", r) if isinstance(r, dict) else r) for r in rooms)
            room_str = _strip_html(str(rooms))
            _add(wd, su, eu, week_digest, room_str)
        return slots

    if isinstance(arrange_info, str):
        for seg in arrange_info.split(";"):
            seg = seg.strip()
            if not seg:
                continue
            wd_m = re.search(r"(周[一二三四五六日])", seg)
            unit_m = re.search(r"(\d+)(?:\s*-\s*(\d+))?\s*节", seg)
            if not wd_m or not unit_m:
                continue
            wd = _WEEKDAY_NAME_TO_INT.get(wd_m.group(1), 0)
            su = int(unit_m.group(1))
            eu = int(unit_m.group(2) or su)
            wk_m = re.search(r"\[([^\]]+)\]", seg)
            weeks = wk_m.group(1).strip() if wk_m else ""
            room = re.sub(r"周[一二三四五六日]|\d+(?:\s*-\s*\d+)?\s*节|\[[^\]]+\]", "", seg)
            room = _strip_html(room)
            _add(wd, su, eu, weeks, room)

    return slots


def _format_week_bitmask(bits: str) -> str:
    """Convert Supwisdom week bitmask (index 1 = week 1) into compact ranges like '1-16周'."""
    if not bits or not re.fullmatch(r"[01]+", bits):
        return ""
    weeks = [i for i, ch in enumerate(bits) if i > 0 and ch == "1"]
    if not weeks:
        return ""
    ranges: list[str] = []
    start = prev = weeks[0]
    for w in weeks[1:]:
        if w == prev + 1:
            prev = w
        else:
            ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = w
    ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
    return f"{','.join(ranges)}周"


def _normalize_course_name(name: str) -> str:
    cleaned = _strip_html(name or "")
    # Strip trailing course code in parentheses like "微积分Ⅱ(H0100120.01)"
    cleaned = re.sub(r"\([A-Za-z0-9._-]+\)\s*$", "", cleaned).strip()
    return cleaned


def merge_timetable_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge duplicate or overlapping intervals for the same (course_name, week_day, room)."""
    grouped: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    for raw in blocks:
        cname = _normalize_course_name(str(raw.get("course_name") or ""))
        try:
            wd = int(raw.get("week_day") or 0)
            su = int(raw.get("start_unit") or 0)
            eu = int(raw.get("end_unit") or su)
        except (TypeError, ValueError):
            continue
        if not cname or wd < 1 or wd > 7 or su < 1 or eu < su:
            continue
        room = _strip_html(str(raw.get("room") or ""))
        key = (cname, wd, room)
        grouped.setdefault(key, []).append(
            {
                "course_name": cname,
                "teachers": _strip_html(str(raw.get("teachers") or "")),
                "room": room,
                "weeks": str(raw.get("weeks") or "").strip(),
                "week_day": wd,
                "start_unit": su,
                "end_unit": eu,
                "source": str(raw.get("source") or "eams"),
            }
        )

    merged: list[dict[str, Any]] = []
    for items in grouped.values():
        items.sort(key=lambda b: (b["start_unit"], b["end_unit"]))
        cur = dict(items[0])
        for nxt in items[1:]:
            if nxt["start_unit"] <= cur["end_unit"] + 1:
                cur["end_unit"] = max(cur["end_unit"], nxt["end_unit"])
                if not cur["teachers"] and nxt["teachers"]:
                    cur["teachers"] = nxt["teachers"]
                if not cur["weeks"] and nxt["weeks"]:
                    cur["weeks"] = nxt["weeks"]
            else:
                merged.append(cur)
                cur = dict(nxt)
        merged.append(cur)

    merged.sort(key=lambda b: (b["week_day"], b["start_unit"], b["course_name"]))
    return merged


def parse_course_table_js(html: str) -> list[dict[str, Any]]:
    """Parse Supwisdom `courseTableForStd!courseTable.action` TaskActivity JS blocks."""
    if not html or "TaskActivity" not in html:
        return []

    raw_blocks: list[dict[str, Any]] = []
    teacher_decl_re = re.compile(
        r"(?:var\s+)?(?:teachers|actTeachers)\s*=\s*(\[[^\]]*\])",
        re.S,
    )
    teacher_name_re = re.compile(r"""name\s*:\s*['"]([^'"]+)['"]""")
    activity_re = re.compile(
        r"""new\s+TaskActivity\s*\((.*?)\)\s*;""",
        re.S,
    )
    index_re = re.compile(r"""index\s*=\s*(\d+)\s*\*\s*unitCount\s*\+\s*(\d+)""")

    matches = list(activity_re.finditer(html))
    for i, act_m in enumerate(matches):
        seg_start = matches[i - 1].end() if i > 0 else 0
        preceding = html[max(seg_start, act_m.start() - 1200) : act_m.start()]
        teacher_names: list[str] = []
        t_matches = list(teacher_decl_re.finditer(preceding))
        if t_matches:
            teacher_names = teacher_name_re.findall(t_matches[-1].group(1))
        teachers = ", ".join(dict.fromkeys(n.strip() for n in teacher_names if n.strip()))

        args_raw = act_m.group(1)
        str_args = re.findall(r"""['"]([^'"]*)['"]""", args_raw)
        # Supwisdom TaskActivity signature usually has:
        # (teacherId, teacherName, courseId, courseName, roomId, roomName, validWeeks, ...)
        course_name = ""
        room = ""
        weeks = ""
        if len(str_args) >= 6:
            if not teachers:
                teachers = _strip_html(str_args[1])
            course_name = _normalize_course_name(str_args[3])
            room = _strip_html(str_args[5])
            if len(str_args) >= 7:
                weeks = _format_week_bitmask(str_args[6])
        else:
            # Fallback: find first bitmask string
            for s in str_args:
                if len(s) >= 10 and re.fullmatch(r"[01]+", s):
                    weeks = _format_week_bitmask(s)
                    break

        if not course_name:
            continue

        seg_end = matches[i + 1].start() if i + 1 < len(matches) else min(len(html), act_m.end() + 2000)
        following = html[act_m.end() : seg_end]
        for idx_m in index_re.finditer(following):
            day = int(idx_m.group(1))
            unit = int(idx_m.group(2))
            raw_blocks.append(
                {
                    "course_name": course_name,
                    "teachers": teachers,
                    "room": room,
                    "weeks": weeks,
                    "week_day": day + 1,
                    "start_unit": unit + 1,
                    "end_unit": unit + 1,
                    "source": "courseTable",
                }
            )

    return merge_timetable_blocks(raw_blocks)


def format_arrange_info(arrange_info: Any) -> str:
    """Format EAMS `arrangeInfo` list or string into compact deduplicated schedule text."""
    if arrange_info is None:
        return ""
    if isinstance(arrange_info, str):
        parts_str = [_strip_html(p) for p in arrange_info.split(";")]
        dedup = list(dict.fromkeys(p for p in parts_str if p))
        return "; ".join(dedup)
    if not isinstance(arrange_info, list):
        return _strip_html(str(arrange_info))

    parts: list[str] = []
    seen_parts: set[str] = set()
    for slot in arrange_info:
        if not isinstance(slot, dict):
            seg = _strip_html(str(slot))
            if seg and seg not in seen_parts:
                seen_parts.add(seg)
                parts.append(seg)
            continue
        week_day_raw = slot.get("weekDay")
        try:
            week_day = WEEKDAY_MAP.get(int(week_day_raw), f"周{week_day_raw}") if week_day_raw else ""
        except (TypeError, ValueError):
            week_day = str(week_day_raw)
        start_u = slot.get("startUnit")
        end_u = slot.get("endUnit")
        units = ""
        if start_u is not None and end_u is not None:
            units = f"{start_u}-{end_u}节" if str(start_u) != str(end_u) else f"{start_u}节"
        elif start_u is not None:
            units = f"{start_u}节"
        week_digest = str(slot.get("weekStateDigest") or slot.get("weekState") or "").strip()
        if week_digest and re.fullmatch(r"[01]+", week_digest):
            week_digest = ""
        elif week_digest:
            week_digest = f"[{week_digest}周]" if "周" not in week_digest else f"[{week_digest}]"
        rooms = slot.get("rooms") or slot.get("roomName") or ""
        if isinstance(rooms, list):
            rooms = ",".join(str(r.get("name", r) if isinstance(r, dict) else r) for r in rooms)
        room_str = _strip_html(str(rooms))
        seg = " ".join(x for x in (week_day, units, week_digest, room_str) if x)
        if seg and seg not in seen_parts:
            seen_parts.add(seg)
            parts.append(seg)
    return "; ".join(parts)


def parse_lesson_jsons(
    js_text: str,
    elected_ids: set[str] | None = None,
) -> list[CourseLesson]:
    """Parse `var lessonJSONs = [...]` returned by `stdElectCourse!data.action`."""
    literal = _extract_js_literal(js_text or "", "lessonJSONs", "[", "]")
    if literal is None:
        stripped = (js_text or "").strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            literal = stripped
        else:
            return []

    raw_items = _loads_js_data(literal)
    if not isinstance(raw_items, list):
        return []

    elected = elected_ids or set()
    lessons: list[CourseLesson] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        lid = str(item.get("id") or "").strip()
        if not lid:
            continue
        no = _strip_html(str(item.get("no") or item.get("lessonNo") or ""))
        code = _strip_html(str(item.get("code") or item.get("courseCode") or ""))
        name = _strip_html(str(item.get("name") or item.get("courseName") or ""))
        credits = item.get("credits", "")
        if credits is None:
            credits = ""
        teachers, teacher_links = _parse_teachers(item.get("teachers") or item.get("teacherNames"))
        course_type = _strip_html(str(item.get("courseTypeName") or item.get("courseType") or ""))
        campus = _strip_html(str(item.get("campusName") or item.get("campus") or ""))
        schedule = format_arrange_info(item.get("arrangeInfo"))
        slots = extract_arrange_slots(item.get("arrangeInfo"))
        remark = _strip_html(str(item.get("remark") or ""))
        lessons.append(
            CourseLesson(
                id=lid,
                no=no,
                code=code,
                name=name,
                credits=credits,
                teachers=teachers,
                course_type=course_type,
                campus=campus,
                schedule=schedule,
                remark=remark,
                elected=lid in elected,
                teacher_links=teacher_links,
                slots=slots,
            )
        )
    return lessons


def parse_std_counts(js_text: str) -> dict[str, CountSnapshot]:
    """Parse `var lessonId2Counts = {...}` from `stdElectCourse!queryStdCount.action`."""
    literal = _extract_js_literal(js_text or "", "lessonId2Counts", "{", "}")
    if literal is None:
        stripped = (js_text or "").strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            literal = stripped
        else:
            return {}

    counts: dict[str, CountSnapshot] = {}
    # Fast regex path: handles 3,000+ entries in a few milliseconds.
    for match in _COUNT_ENTRY_RE.finditer(literal):
        lid = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        body = match.group(4)
        sc_m = _SC_RE.search(body)
        lc_m = _LC_RE.search(body)
        if lid and sc_m and lc_m:
            counts[lid] = CountSnapshot(sc=int(sc_m.group(1)), lc=int(lc_m.group(1)))

    if counts or not literal.strip("{} \t\r\n"):
        return counts

    # Fallback to json5 for unexpected shapes
    parsed = _loads_js_data(literal)
    if isinstance(parsed, dict):
        for k, v in parsed.items():
            if isinstance(v, dict) and "sc" in v and "lc" in v:
                try:
                    counts[str(k)] = CountSnapshot(sc=int(v["sc"]), lc=int(v["lc"]))
                except (TypeError, ValueError):
                    continue
    return counts


class EamsElectClient:
    """HTTP client for UESTC Supwisdom EAMS `stdElectCourse` endpoints."""

    def __init__(self, auth: AuthSession, timeout: float = 15.0) -> None:
        self.auth = auth
        self.base_url = auth.base_eams_url.rstrip("/")
        self.timeout = timeout
        self.session = build_requests_session(auth)

    def _get_with_rate_retry(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        referer: str | None = None,
        retries: int = 1,
    ) -> requests.Response:
        headers: dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        handled_duplicate_login = False
        target_path = urlparse(url).path
        for attempt in range(retries + 1):
            resp = self.session.get(
                url,
                params=params,
                headers=headers or None,
                timeout=self.timeout,
                allow_redirects=True,
            )
            try:
                _check_response_health(resp)
            except RateLimitError:
                if attempt < retries:
                    time.sleep(2.5)
                    continue
                raise

            if not handled_duplicate_login and _is_duplicate_login_page(resp.text):
                handled_duplicate_login = True
                continue_url = _extract_continue_url(resp.text, resp.url or url)
                if continue_url:
                    cont_resp = self.session.get(
                        continue_url,
                        headers=headers or None,
                        timeout=self.timeout,
                        allow_redirects=True,
                    )
                    _check_response_health(cont_resp)
                    if (
                        not _is_duplicate_login_page(cont_resp.text)
                        and urlparse(cont_resp.url or "").path == target_path
                    ):
                        return cont_resp
                # Re-request the original URL once the duplicate-login prompt is cleared.
                retry_resp = self.session.get(
                    url,
                    params=params,
                    headers=headers or None,
                    timeout=self.timeout,
                    allow_redirects=True,
                )
                _check_response_health(retry_resp)
                return retry_resp

            return resp
        raise RuntimeError("unreachable")

    def sync_auth_cookies(self) -> None:
        """Persist current `requests.Session` cookies back into `AuthSession` cache."""
        updated: list[dict[str, Any]] = []
        for cookie in self.session.cookies:
            updated.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                    "secure": bool(cookie.secure),
                }
            )
        if updated:
            self.auth.cookies = updated
            try:
                save_cached_session(self.auth)
            except OSError:
                pass

    def list_profiles(self) -> tuple[list[ElectionProfile], str]:
        url = f"{self.base_url}/stdElectCourse.action"
        resp = self._get_with_rate_retry(url, retries=1)
        if getattr(resp, "history", None) or _is_duplicate_login_page(resp.text):
            self.sync_auth_cookies()
        elif self.session.cookies:
            self.sync_auth_cookies()
        return parse_profiles_html(resp.text)

    def enter_profile(self, profile_id: str) -> ProfileContext:
        url = f"{self.base_url}/stdElectCourse!defaultPage.action"
        referer = f"{self.base_url}/stdElectCourse.action"
        resp = self._get_with_rate_retry(
            url,
            params={"electionProfile.id": profile_id},
            referer=referer,
            retries=1,
        )
        return parse_default_page_html(resp.text, profile_id)

    def fetch_lessons(
        self,
        profile_id: str,
        elected_ids: set[str] | None = None,
    ) -> list[CourseLesson]:
        url = f"{self.base_url}/stdElectCourse!data.action"
        referer = f"{self.base_url}/stdElectCourse!defaultPage.action?electionProfile.id={profile_id}"
        resp = self._get_with_rate_retry(
            url,
            params={"profileId": profile_id},
            referer=referer,
            retries=1,
        )
        return parse_lesson_jsons(resp.text, elected_ids=elected_ids)

    def fetch_counts(
        self,
        profile_id: str,
        context: ProfileContext | None = None,
    ) -> dict[str, CountSnapshot]:
        url = f"{self.base_url}/stdElectCourse!queryStdCount.action"
        referer = f"{self.base_url}/stdElectCourse!defaultPage.action?electionProfile.id={profile_id}"
        ts = int(time.time() * 1000)
        resp = self._get_with_rate_retry(
            url,
            params={"profileId": profile_id, "_": ts},
            referer=referer,
            retries=0,
        )
        counts = parse_std_counts(resp.text)
        if not counts and context and context.project_id and context.semester_id:
            resp2 = self._get_with_rate_retry(
                url,
                params={
                    "projectId": context.project_id,
                    "semesterId": context.semester_id,
                    "_": int(time.time() * 1000),
                },
                referer=referer,
                retries=0,
            )
            counts = parse_std_counts(resp2.text)
        return counts

    def elect_course(
        self,
        profile_id: str,
        lesson_id: str,
        elect: bool = True,
        context: ProfileContext | None = None,
    ) -> ElectResult:
        """Submit a single course select/drop request via `batchOperator.action`."""
        url = f"{self.base_url}/stdElectCourse!batchOperator.action"
        params: dict[str, Any] = {"profileId": profile_id}
        if context and context.elec_session_time:
            params["elecSessionTime"] = context.elec_session_time
        referer = f"{self.base_url}/stdElectCourse!defaultPage.action?electionProfile.id={profile_id}"
        headers = {
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        }
        operator_val = f"{lesson_id}:true:0" if elect else f"{lesson_id}:false"
        resp = self.session.post(
            url,
            params=params,
            data={"operator0": operator_val},
            headers=headers,
            timeout=self.timeout,
            allow_redirects=True,
        )
        _check_response_health(resp)
        return parse_batch_operator_html(resp.text, elect=elect)


class DemoElectClient:
    """Offline demo simulator with realistic UESTC courses and dynamic drop/enroll events."""

    def __init__(self, seed: int = 2026) -> None:
        self._rng = random.Random(seed)
        self._poll_num = 0
        self.uses_weight = True
        self.remaining_weight = 77
        self.course_weights: dict[str, int] = {"1002": 23}
        self._lessons = [
            CourseLesson("1001", "H0100120.01", "H0100120", "微积分I", 5.0, "张伟", "公共基础", "清水河校区", "周一 1-2节 [1-16周] 品学楼A101; 周三 3-4节 [1-16周] 品学楼A101"),
            CourseLesson("1002", "H0100120.02", "H0100120", "微积分I", 5.0, "李敏", "公共基础", "清水河校区", "周二 1-2节 [1-16周] 品学楼A205; 周四 3-4节 [1-16周] 品学楼A205", elected=True),
            CourseLesson("1003", "H0100150.01", "H0100150", "线性代数与空间解析几何", 3.5, "王强", "公共基础", "清水河校区", "周一 3-4节 [1-16周] 品学楼B108"),
            CourseLesson("1004", "H0200310.01", "H0200310", "大学物理I", 3.5, "陈刚", "公共基础", "清水河校区", "周二 5-6节 [1-16周] 立人楼B202"),
            CourseLesson("1005", "H0800110.01", "H0800110", "计算机系统基础", 4.0, "刘洋", "专业核心", "清水河校区", "周三 1-2节 [1-16周] 科研楼C201; 周五 3-4节 [1-16周] 科研楼C201"),
            CourseLesson("1006", "H0800220.01", "H0800220", "人工智能导论", 2.0, "赵磊", "专业选修", "清水河校区", "周四 5-6节 [1-12周] 品学楼C305", remark="建议具备Python基础"),
            CourseLesson("1007", "H0800220.02", "H0800220", "人工智能导论", 2.0, "孙芳", "专业选修", "沙河校区", "周五 5-6节 [1-12周] 主楼中201"),
            CourseLesson("1008", "H0901010.01", "H0901010", "人类文明经典赏析", 2.0, "周婷", "通识核心", "清水河校区", "周二 9-10节 [1-16周] 品学楼A302"),
            CourseLesson("1009", "H0901020.01", "H0901020", "中国近现代史纲要", 3.0, "吴军", "公共必修", "清水河校区", "周一 5-6节 [1-16周] 立人楼A109"),
            CourseLesson("1010", "H0902050.01", "H0902050", "科技论文写作与学术规范", 1.5, "徐明", "通识选修", "清水河校区", "周三 7-8节 [1-8周] 品学楼B306"),
            CourseLesson("1011", "H1200010.01", "H1200010", "体育(羽毛球)", 1.0, "何教练", "公共体育", "清水河校区", "周二 3-4节 [1-16周] 综合体育馆"),
            CourseLesson("1012", "H1200010.02", "H1200010", "体育(羽毛球)", 1.0, "唐教练", "公共体育", "清水河校区", "周四 7-8节 [1-16周] 综合体育馆"),
            CourseLesson("1013", "H1200020.01", "H1200020", "体育(网球)", 1.0, "马教练", "公共体育", "清水河校区", "周三 5-6节 [1-16周] 网球场"),
            CourseLesson("1014", "H1200030.01", "H1200030", "体育(游泳)", 1.0, "郑教练", "公共体育", "清水河校区", "周五 1-2节 [1-16周] 游泳馆"),
            CourseLesson("1015", "H0600110.01", "H0600110", "大学英语(读写)", 2.0, "林娜", "公共必修", "清水河校区", "周四 1-2节 [1-16周] 品学楼A210"),
            CourseLesson("1016", "H0800410.01", "H0800410", "数据结构与算法", 4.0, "黄杰", "专业核心", "清水河校区", "周一 7-8节 [1-16周] 品学楼C101; 周三 9-10节 [1-16周] 科研楼A102"),
            CourseLesson("1017", "H0800520.01", "H0800520", "操作系统", 3.5, "宋涛", "专业核心", "清水河校区", "周二 7-8节 [1-16周] 科研楼B204"),
            CourseLesson("1018", "H0800630.01", "H0800630", "计算机网络", 3.0, "邓凯", "专业核心", "沙河校区", "周四 3-4节 [1-16周] 通信楼305"),
            CourseLesson("1019", "H0903010.01", "H0903010", "音乐鉴赏", 1.5, "韩雪", "美育通识", "清水河校区", "周五 9-10节 [1-12周] 学生活动中心"),
            CourseLesson("1020", "H0903040.01", "H0903040", "心理学与生活", 2.0, "冯静", "通识选修", "清水河校区", "周一 9-10节 [1-16周] 立人楼B112"),
            CourseLesson("1021", "H0700110.01", "H0700110", "工程经济学", 2.0, "程博", "跨学科选修", "沙河校区", "周三 3-4节 [1-16周] 逸夫楼202"),
            CourseLesson("1022", "H0500120.01", "H0500120", "数字逻辑设计", 3.0, "曹晖", "专业基础", "清水河校区", "周五 7-8节 [1-16周] 品学楼B215"),
            CourseLesson("1023", "H0400210.01", "H0400210", "信号与系统", 4.0, "彭程", "专业核心", "清水河校区", "周二 3-4节 [1-16周] 品学楼C208; 周四 1-2节 [1-16周] 品学楼C208"),
            CourseLesson("1024", "H0800880.01", "H0800880", "大语言模型应用开发", 2.0, "谢斌", "前沿选修", "清水河校区", "周三 9-10节 [1-12周] 科研楼C305", remark="限大二及以上"),
        ]
        self._counts: dict[str, CountSnapshot] = {
            "1001": CountSnapshot(118, 120),
            "1002": CountSnapshot(120, 120),
            "1003": CountSnapshot(110, 120),
            "1004": CountSnapshot(95, 100),
            "1005": CountSnapshot(80, 80),
            "1006": CountSnapshot(60, 60),
            "1007": CountSnapshot(45, 60),
            "1008": CountSnapshot(148, 150),
            "1009": CountSnapshot(130, 140),
            "1010": CountSnapshot(59, 60),
            "1011": CountSnapshot(36, 36),
            "1012": CountSnapshot(35, 36),
            "1013": CountSnapshot(24, 24),
            "1014": CountSnapshot(27, 30),
            "1015": CountSnapshot(42, 45),
            "1016": CountSnapshot(90, 90),
            "1017": CountSnapshot(76, 80),
            "1018": CountSnapshot(52, 65),
            "1019": CountSnapshot(100, 100),
            "1020": CountSnapshot(88, 90),
            "1021": CountSnapshot(33, 50),
            "1022": CountSnapshot(64, 70),
            "1023": CountSnapshot(105, 110),
            "1024": CountSnapshot(60, 60),
        }

    def list_profiles(self) -> tuple[list[ElectionProfile], str]:
        return [
            ElectionProfile("9901", "2026-2027学年第一学期 本科选课（演示）", "退补选阶段"),
            ElectionProfile("9902", "2026-2027学年第一学期 体育专选（演示）", "开放中"),
        ], "演示模式数据（非真实教务连接）"

    def enter_profile(self, profile_id: str) -> ProfileContext:
        elected = {l.id for l in self._lessons if l.elected}
        return ProfileContext(profile_id=str(profile_id), elected_ids=elected)

    def fetch_lessons(
        self,
        profile_id: str,
        elected_ids: set[str] | None = None,
    ) -> list[CourseLesson]:
        for lesson in self._lessons:
            if not lesson.slots and lesson.schedule:
                lesson.slots = extract_arrange_slots(lesson.schedule)
            lesson.my_weight = self.course_weights.get(lesson.id) if lesson.elected else None
        return list(self._lessons)

    def fetch_counts(
        self,
        profile_id: str,
        context: ProfileContext | None = None,
    ) -> dict[str, CountSnapshot]:
        self._poll_num += 1
        if self._poll_num > 1:
            # Mutate 2-3 courses each poll to simulate live enrollment & drop events.
            sample_ids = self._rng.sample(list(self._counts.keys()), k=3)
            for lid in sample_ids:
                snap = self._counts[lid]
                if snap.sc >= snap.lc:
                    # Drop event
                    delta = -self._rng.choice([1, 1, 2])
                elif snap.sc <= max(0, snap.lc - 15):
                    delta = self._rng.choice([1, 1, 2])
                else:
                    delta = self._rng.choice([-2, -1, -1, 1, 1])
                new_sc = max(0, min(snap.lc, snap.sc + delta))
                self._counts[lid] = CountSnapshot(new_sc, snap.lc)
            # Periodically guarantee a drop on 羽毛球 (1011) for demo visibility
            if self._poll_num % 3 == 0:
                s = self._counts["1011"]
                self._counts["1011"] = CountSnapshot(max(0, s.lc - 1), s.lc)

        return {k: CountSnapshot(v.sc, v.lc) for k, v in self._counts.items()}

    def elect_course(
        self,
        profile_id: str,
        lesson_id: str,
        elect: bool = True,
        context: ProfileContext | None = None,
        weight: int = 0,
    ) -> ElectResult:
        lesson = next((item for item in self._lessons if item.id == str(lesson_id)), None)
        if lesson is None:
            return ElectResult(success=False, message=f"未找到课程 ID：{lesson_id}")
        snap = self._counts.get(lesson.id)
        if snap is None:
            return ElectResult(success=False, message="未找到该课程人数信息")

        safe_weight = max(0, int(weight or 0))
        if elect:
            if lesson.elected:
                return ElectResult(success=False, message=f"已经选过《{lesson.name}》", elected=True)
            if snap.sc >= snap.lc:
                return ElectResult(success=False, message=f"《{lesson.name}》人数已满，选课失败（演示）")
            if safe_weight > self.remaining_weight:
                return ElectResult(success=False, message=f"剩余权重不足（当前剩余 {self.remaining_weight}，尝试投入 {safe_weight}）")
            lesson.elected = True
            lesson.my_weight = safe_weight
            self.remaining_weight -= safe_weight
            self.course_weights[lesson.id] = safe_weight
            self._counts[lesson.id] = CountSnapshot(snap.sc + 1, snap.lc)
            msg = f"《{lesson.name}》选课成功（投入权重 {safe_weight}，演示）" if safe_weight > 0 else f"《{lesson.name}》选课成功（演示）"
            return ElectResult(success=True, message=msg, elected=True)

        if not lesson.elected:
            return ElectResult(success=False, message=f"尚未选择《{lesson.name}》", elected=False)
        lesson.elected = False
        lesson.my_weight = None
        refund = self.course_weights.pop(lesson.id, 0)
        self.remaining_weight += refund
        self._counts[lesson.id] = CountSnapshot(max(0, snap.sc - 1), snap.lc)
        msg = f"《{lesson.name}》退课成功（退回权重 {refund}，演示）" if refund > 0 else f"《{lesson.name}》退课成功（演示）"
        return ElectResult(success=True, message=msg, elected=False)
