"""UESTC EAMS browser-based authentication (CDP), session cache, and cookie fallback."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    websocket = None  # type: ignore[assignment]

DEFAULT_ENTRY_URL = "https://eams.uestc.edu.cn/eams/stdElectCourse.action"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

PROJECT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
SESSION_CACHE_PATH = PROJECT_DIR / ".session_cache.json"
BROWSER_PROFILE_DIR = PROJECT_DIR / ".browser_profile"

CAS_LOGIN_URL_MARKERS = (
    "idas.uestc.edu.cn",
    "/authserver/login",
    "/cas/login",
)

CAS_LOGIN_HTML_MARKERS = (
    "casLoginForm",
    "authserver/login",
    "统一身份认证",
    "pwdFromId",
    "casLogin",
)


@dataclass
class AuthSession:
    """Serialized authenticated EAMS session."""

    base_eams_url: str
    cookies: list[dict[str, Any]]
    user_agent: str = DEFAULT_USER_AGENT
    saved_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuthSession":
        return cls(
            base_eams_url=str(data["base_eams_url"]).rstrip("/"),
            cookies=list(data.get("cookies", [])),
            user_agent=str(data.get("user_agent") or DEFAULT_USER_AGENT),
            saved_at=float(data.get("saved_at") or 0.0),
        )


def extract_base_eams_url(url: str) -> str:
    """Extract base URL up to and including `/eams` (supports WebVPN URLs)."""
    match = re.match(r"^(https?://.+?/eams)(?:[/?#!]|$)", url.strip(), re.IGNORECASE)
    if match:
        return match.group(1).rstrip("/")
    parsed = urlparse(url.strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/eams"
    return "https://eams.uestc.edu.cn/eams"


def is_login_url(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in CAS_LOGIN_URL_MARKERS)


def is_login_html(html: str) -> bool:
    if not html:
        return False
    # Check both common DOM/form markers and Chinese title markers.
    head = html[:20000]
    if "stdElectCourse" in head and "lessonJSONs" in head:
        return False
    if "stdElectCourse" in head and "electionProfile" in head and "casLoginForm" not in head:
        return False
    hits = sum(1 for marker in CAS_LOGIN_HTML_MARKERS if marker in head)
    return hits >= 1 and ("password" in head.lower() or "统一身份认证" in head or "casLoginForm" in head)


def build_requests_session(auth: AuthSession) -> requests.Session:
    """Build a `requests.Session` populated with cached/captured browser cookies."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": auth.user_agent or DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/javascript,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    default_domain = urlparse(auth.base_eams_url).hostname or "eams.uestc.edu.cn"
    for item in auth.cookies:
        name = item.get("name")
        value = item.get("value")
        if not name or value is None:
            continue
        domain = item.get("domain") or default_domain
        path = item.get("path") or "/"
        secure = bool(item.get("secure", False))
        session.cookies.set(
            name=str(name),
            value=str(value),
            domain=str(domain),
            path=str(path),
            secure=secure,
        )
    return session


def validate_eams_session(auth: AuthSession, timeout: float = 10.0) -> tuple[bool, str]:
    """Check whether `auth` can access `stdElectCourse.action` without redirecting to login."""
    session = build_requests_session(auth)
    url = f"{auth.base_eams_url.rstrip('/')}/stdElectCourse.action"
    try:
        resp = session.get(url, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        return False, f"网络请求失败（若在校外请先连接校内 VPN / WebVPN）：{exc}"

    if resp.status_code >= 400:
        return False, f"HTTP 状态异常：{resp.status_code}"

    final_url = resp.url or ""
    if is_login_url(final_url):
        return False, "会话已跳转至统一身份认证登录页"

    if is_login_html(resp.text):
        return False, "响应内容为登录页面，会话可能已过期"

    if "/eams/" not in final_url.lower() and not final_url.lower().endswith("/eams"):
        return False, f"重定向至非教务系统页面：{final_url}"

    return True, "ok"


def load_cached_session(cache_path: Path = SESSION_CACHE_PATH) -> AuthSession | None:
    if not cache_path.exists():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return AuthSession.from_dict(raw)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_cached_session(auth: AuthSession, cache_path: Path = SESSION_CACHE_PATH) -> None:
    auth.saved_at = time.time()
    cache_path.write_text(
        json.dumps(auth.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def session_from_cookie_string(
    cookie_str: str,
    entry_url: str = DEFAULT_ENTRY_URL,
) -> AuthSession:
    """Parse a raw Cookie header string (`k1=v1; k2=v2`) into an AuthSession."""
    cleaned = cookie_str.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned[7:].strip()

    base_eams_url = extract_base_eams_url(entry_url)
    host = urlparse(base_eams_url).hostname or "eams.uestc.edu.cn"
    cookies: list[dict[str, Any]] = []
    for part in cleaned.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": host,
                "path": "/",
                "secure": base_eams_url.startswith("https://"),
            }
        )

    if not cookies:
        raise ValueError("未从 --cookie 参数中解析出有效 Cookie 键值对")

    return AuthSession(
        base_eams_url=base_eams_url,
        cookies=cookies,
        user_agent=DEFAULT_USER_AGENT,
        saved_at=time.time(),
    )


_NON_CHROMIUM_EXES = {
    "firefox.exe",
    "iexplore.exe",
    "waterfox.exe",
    "librewolf.exe",
}


def find_default_browser_executable() -> str | None:
    """Detect the Windows system default HTTPS/HTTP browser executable (Chromium-based)."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        shlwapi = ctypes.windll.shlwapi
        assoc_str_executable = 2
        for proto in ("https", "http"):
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint(len(buf))
            hr = shlwapi.AssocQueryStringW(
                0, assoc_str_executable, proto, "open", buf, ctypes.byref(size)
            )
            exe = buf.value.strip().strip('"')
            if hr == 0 and exe and os.path.isfile(exe):
                if Path(exe).name.lower() in _NON_CHROMIUM_EXES:
                    return None
                return exe
    except Exception:
        return None
    return None


def find_browser_executable(prefer: str = "default") -> str:
    """Locate the system default browser (or Edge/Chrome fallback) executable on Windows."""
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app_data = os.environ.get("LOCALAPPDATA", "")

    edge_candidates = [
        os.path.join(program_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(program_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(local_app_data, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    chrome_candidates = [
        os.path.join(program_files, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(program_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local_app_data, "Google", "Chrome", "Application", "chrome.exe"),
    ]

    prefer_norm = (prefer or "default").lower()
    if prefer_norm in ("default", "auto"):
        default_exe = find_default_browser_executable()
        if default_exe:
            return default_exe
        ordered = edge_candidates + chrome_candidates
    elif prefer_norm == "edge":
        ordered = edge_candidates + chrome_candidates
    elif prefer_norm == "chrome":
        ordered = chrome_candidates + edge_candidates
    else:
        ordered = edge_candidates + chrome_candidates

    for path in ordered:
        if path and os.path.isfile(path):
            return path

    raise RuntimeError(
        "未在本机找到可用的 Chromium 内核浏览器（默认浏览器 / Edge / Chrome）。请安装其中之一。"
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _local_get(url: str, timeout: float = 2.0) -> requests.Response:
    """GET a localhost CDP endpoint while bypassing Windows/env HTTP proxies."""
    with requests.Session() as sess:
        sess.trust_env = False
        return sess.get(url, timeout=timeout)


def _get_cdp_profile_dir(executable: str, fresh: bool = False) -> Path:
    """Return an ASCII-safe Chromium `--user-data-dir` path to avoid Chinese path / lock issues."""
    if fresh:
        return Path(tempfile.mkdtemp(prefix="uestc_eams_cdp_"))
    base_root = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    exe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(executable).stem.lower()) or "browser"
    candidates = [
        Path(base_root) / "uestc_eams_cdp" / f"profile_{exe_stem}",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "uestc_eams_cdp" / f"profile_{exe_stem}",
        Path(tempfile.gettempdir()) / "uestc_eams_cdp" / f"profile_{exe_stem}",
    ]
    for prof in candidates:
        try:
            str(prof).encode("ascii")
            prof.mkdir(parents=True, exist_ok=True)
            return prof
        except Exception:
            continue
    fallback = candidates[-1]
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _launch_cdp_browser(
    executable: str,
    port: int,
    profile_dir: Path,
    entry_url: str,
) -> subprocess.Popen[Any]:
    args = [
        executable,
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        entry_url,
    ]
    creation_flags = 0
    if os.name == "nt":
        creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
    )


class _CdpClient:
    """Minimal synchronous Chrome DevTools Protocol client over WebSocket."""

    def __init__(self, ws_url: str, timeout: float = 6.0) -> None:
        if websocket is None:
            raise RuntimeError("缺少 websocket-client 依赖，请执行: pip install websocket-client")
        self._ws = websocket.create_connection(
            ws_url,
            timeout=timeout,
            suppress_origin=True,
            http_proxy_host=None,
        )
        self._next_id = 1

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        msg_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.send(json.dumps(payload))
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            raw = self._ws.recv()
            data = json.loads(raw)
            if data.get("id") == msg_id:
                if "error" in data:
                    raise RuntimeError(f"CDP {method} error: {data['error']}")
                return data.get("result", {})
        raise TimeoutError(f"CDP command timed out: {method}")

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass


def _inspect_candidate_tab(ws_url: str, tab_url: str) -> AuthSession | None:
    """Inspect a logged-in EAMS tab via CDP and extract cookies + user agent."""
    cdp = _CdpClient(ws_url)
    try:
        ready_res = cdp.call(
            "Runtime.evaluate",
            {
                "expression": (
                    "document.readyState === 'complete' "
                    "&& !document.querySelector('#casLoginForm, form[action*=\"authserver\"]')"
                ),
                "returnByValue": True,
            },
        )
        is_ready = bool(ready_res.get("result", {}).get("value", False))
        if not is_ready:
            return None

        ua_res = cdp.call(
            "Runtime.evaluate",
            {"expression": "navigator.userAgent", "returnByValue": True},
        )
        user_agent = str(ua_res.get("result", {}).get("value") or DEFAULT_USER_AGENT)

        cookies: list[dict[str, Any]] = []
        try:
            cookie_res = cdp.call("Network.getAllCookies")
            cookies = list(cookie_res.get("cookies", []))
        except Exception:
            cookie_res = cdp.call("Storage.getCookies")
            cookies = list(cookie_res.get("cookies", []))

        if not cookies:
            return None

        base_eams_url = extract_base_eams_url(tab_url)
        return AuthSession(
            base_eams_url=base_eams_url,
            cookies=cookies,
            user_agent=user_agent,
            saved_at=time.time(),
        )
    finally:
        cdp.close()


def _close_browser_process(proc: subprocess.Popen[Any], port: int) -> None:
    try:
        ver_resp = _local_get(f"http://127.0.0.1:{port}/json/version", timeout=2)
        ws_url = ver_resp.json().get("webSocketDebuggerUrl")
        if ws_url:
            cdp = _CdpClient(ws_url, timeout=3.0)
            try:
                cdp.call("Browser.close")
            finally:
                cdp.close()
    except Exception:
        pass

    try:
        proc.wait(timeout=3.0)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass


def login_via_browser(
    entry_url: str = DEFAULT_ENTRY_URL,
    browser_prefer: str = "default",
    timeout_sec: int = 300,
    keep_browser: bool = False,
    on_status: Any = None,
) -> AuthSession:
    """Launch the default browser (or specified Chromium browser) for manual login and capture cookies via CDP."""
    executable = find_browser_executable(browser_prefer)
    port = _find_free_port()
    profile_dir = _get_cdp_profile_dir(executable, fresh=False)
    temp_profile_dir: Path | None = None

    if callable(on_status):
        on_status(f"正在启动浏览器：{Path(executable).name} ...")

    proc = _launch_cdp_browser(executable, port, profile_dir, entry_url)

    deadline = time.monotonic() + timeout_sec
    launch_ts = time.monotonic()
    cdp_ready = False
    cdp_fail_streak = 0
    retried_fresh = False
    last_validate_note = ""
    try:
        while time.monotonic() < deadline:
            try:
                resp = _local_get(f"http://127.0.0.1:{port}/json/list", timeout=2)
                targets = resp.json() if resp.status_code == 200 else []
                cdp_ready = True
                cdp_fail_streak = 0
            except Exception:
                targets = None
                cdp_fail_streak += 1

            if targets is None:
                if proc.poll() is not None:
                    if not cdp_ready and not retried_fresh and (time.monotonic() - launch_ts) >= 2.0:
                        retried_fresh = True
                        port = _find_free_port()
                        temp_profile_dir = _get_cdp_profile_dir(executable, fresh=True)
                        proc = _launch_cdp_browser(executable, port, temp_profile_dir, entry_url)
                        launch_ts = time.monotonic()
                        cdp_fail_streak = 0
                        time.sleep(0.8)
                        continue
                    if (cdp_ready and cdp_fail_streak >= 3) or (not cdp_ready and (time.monotonic() - launch_ts) >= 6.0):
                        raise RuntimeError("浏览器窗口已关闭，未完成登录。")
                time.sleep(0.8)
                continue

            if cdp_ready and proc.poll() is not None and not any(t.get("type") == "page" for t in targets):
                raise RuntimeError("浏览器窗口已关闭，未完成登录。")

            for target in targets:
                if target.get("type") != "page":
                    continue
                tab_url = str(target.get("url") or "")
                ws_url = str(target.get("webSocketDebuggerUrl") or "")
                if not ws_url or not tab_url:
                    continue
                if "/eams/" not in tab_url.lower() and not tab_url.lower().endswith("/eams"):
                    continue
                if is_login_url(tab_url):
                    continue

                try:
                    candidate = _inspect_candidate_tab(ws_url, tab_url)
                except Exception:
                    continue
                if candidate is None:
                    continue

                ok, reason = validate_eams_session(candidate)
                if ok:
                    save_cached_session(candidate)
                    if callable(on_status):
                        on_status("登录成功，已接管会话并缓存 Cookie。")
                    if not keep_browser:
                        _close_browser_process(proc, port)
                    return candidate
                if reason != last_validate_note:
                    last_validate_note = reason
                    if callable(on_status):
                        on_status(f"检测到教务标签页，等待会话就绪：{reason}")

            time.sleep(1.0)

        raise TimeoutError(f"等待浏览器登录超时（{timeout_sec} 秒），请重试。")
    except Exception:
        if not keep_browser and proc.poll() is None:
            _close_browser_process(proc, port)
        if temp_profile_dir is not None and not keep_browser:
            shutil.rmtree(temp_profile_dir, ignore_errors=True)
        raise


def _short_endpoint(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    leaf = parsed.path.rsplit("/", 1)[-1] or parsed.path
    return f"{leaf}?{parsed.query}" if parsed.query else leaf


class BrowserTabBridge:
    """Keep the user's real Chrome/Edge tab alive via CDP to read `lessonJSONs` and poll `queryStdCount`/`queryCountstd` natively."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[Any] | None = None
        self.port: int = 0
        self.base_eams_url: str = "https://eams.uestc.edu.cn/eams"
        self.query_count_url: str = ""
        self.count_source_label: str = ""
        self.batch_operator_url: str = ""
        self.elec_session_time: str = ""
        self.has_captcha: bool = False
        self.uses_weight: bool = False
        self.remaining_weight: int | None = None
        self.platform_cashes: dict[str, int] = {}
        self.weight_hints: dict[str, Any] = {}
        self._temp_profile_dir: Path | None = None

    def start_and_wait_login(
        self,
        entry_url: str = DEFAULT_ENTRY_URL,
        browser_prefer: str = "default",
        timeout_sec: int = 300,
    ) -> str:
        """Launch default browser (reusing an ASCII-safe profile) and wait until an `/eams/` page is ready."""
        self.close()
        executable = find_browser_executable(browser_prefer)
        port = _find_free_port()
        profile_dir = _get_cdp_profile_dir(executable, fresh=False)

        self.proc = _launch_cdp_browser(executable, port, profile_dir, entry_url)
        self.port = port

        deadline = time.monotonic() + timeout_sec
        launch_ts = time.monotonic()
        cdp_ready = False
        cdp_fail_streak = 0
        retried_fresh = False
        try:
            while time.monotonic() < deadline:
                try:
                    resp = _local_get(f"http://127.0.0.1:{port}/json/list", timeout=2)
                    targets = resp.json() if resp.status_code == 200 else []
                    cdp_ready = True
                    cdp_fail_streak = 0
                except Exception:
                    targets = None
                    cdp_fail_streak += 1

                if targets is None:
                    if self.proc.poll() is not None:
                        # Windows Edge/Chrome launcher may hand off to an existing process holding the profile
                        if not cdp_ready and not retried_fresh and (time.monotonic() - launch_ts) >= 2.0:
                            retried_fresh = True
                            port = _find_free_port()
                            self._temp_profile_dir = _get_cdp_profile_dir(executable, fresh=True)
                            self.proc = _launch_cdp_browser(executable, port, self._temp_profile_dir, entry_url)
                            self.port = port
                            launch_ts = time.monotonic()
                            cdp_fail_streak = 0
                            time.sleep(0.8)
                            continue
                        if (cdp_ready and cdp_fail_streak >= 3) or (not cdp_ready and (time.monotonic() - launch_ts) >= 6.0):
                            raise RuntimeError("浏览器窗口已关闭，未完成登录。")
                    time.sleep(0.8)
                    continue

                if cdp_ready and self.proc.poll() is not None and not any(t.get("type") == "page" for t in targets):
                    raise RuntimeError("浏览器窗口已关闭，未完成登录。")

                for target in targets:
                    if target.get("type") != "page":
                        continue
                    tab_url = str(target.get("url") or "")
                    ws_url = str(target.get("webSocketDebuggerUrl") or "")
                    if not ws_url or not tab_url:
                        continue
                    if "/eams/" not in tab_url.lower() and not tab_url.lower().endswith("/eams"):
                        continue
                    if is_login_url(tab_url):
                        continue
                    try:
                        ready = self._eval_on_ws(
                            ws_url,
                            "document.readyState === 'complete' "
                            "&& document.body && document.body.innerText.trim().length > 20 "
                            "&& !document.querySelector('#casLoginForm, form[action*=\"authserver\"]')",
                        )
                    except Exception:
                        continue
                    if ready:
                        self.base_eams_url = extract_base_eams_url(tab_url)
                        return self.base_eams_url
                time.sleep(1.0)
            raise TimeoutError(f"等待浏览器登录超时（{timeout_sec} 秒），请重试。")
        except Exception:
            self.close()
            raise

    def _eval_on_ws(self, ws_url: str, expression: str, await_promise: bool = False) -> Any:
        cdp = _CdpClient(ws_url, timeout=12.0)
        try:
            res = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "returnByValue": True,
                    "awaitPromise": await_promise,
                },
            )
            if "exceptionDetails" in res:
                raise RuntimeError(f"浏览器脚本执行失败：{res['exceptionDetails'].get('text', '')}")
            return res.get("result", {}).get("value")
        finally:
            cdp.close()

    def _get_eams_target(self) -> tuple[str, str]:
        if self.proc is None or self.proc.poll() is not None:
            raise RuntimeError("登录浏览器窗口已关闭，请重新点击打开浏览器登录。")
        resp = _local_get(f"http://127.0.0.1:{self.port}/json/list", timeout=3)
        targets = resp.json() if resp.status_code == 200 else []
        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        for t in pages:
            url = str(t.get("url") or "")
            if ("/eams/" in url.lower() or url.lower().endswith("/eams")) and not is_login_url(url):
                return str(t["webSocketDebuggerUrl"]), url
        for t in pages:
            url = str(t.get("url") or "")
            if is_login_url(url):
                from eams_client import SessionExpiredError
                raise SessionExpiredError("浏览器页面已回到统一身份认证登录页，请在浏览器窗口重新登录。")
        if pages:
            return str(pages[0]["webSocketDebuggerUrl"]), str(pages[0].get("url") or "")
        raise RuntimeError("未找到可用的浏览器标签页。")

    def eval_js(self, expression: str, await_promise: bool = False) -> Any:
        ws_url, _ = self._get_eams_target()
        return self._eval_on_ws(ws_url, expression, await_promise=await_promise)

    def _wait_for_non_empty_html(self, timeout_sec: float = 10.0) -> tuple[str, str]:
        deadline = time.monotonic() + timeout_sec
        last_html = ""
        last_url = ""
        while time.monotonic() < deadline:
            ws_url, tab_url = self._get_eams_target()
            last_url = tab_url
            try:
                res = self._eval_on_ws(
                    ws_url,
                    "(document.readyState === 'complete' && document.body && document.body.innerText.trim().length > 20) "
                    "? document.documentElement.outerHTML : null",
                )
                if res:
                    return str(res), tab_url
            except Exception:
                pass
            time.sleep(0.4)
        ws_url, tab_url = self._get_eams_target()
        try:
            last_html = str(self._eval_on_ws(ws_url, "document.documentElement.outerHTML") or "")
            last_url = tab_url
        except Exception:
            pass
        return last_html, last_url

    def list_profiles(self) -> tuple[list[Any], str]:
        from eams_client import ElectionProfile, _is_duplicate_login_page, parse_profiles_html

        _, tab_url = self._get_eams_target()
        # If the user is already inside a specific round, extract it and return it.
        cur_match = re.search(r"(?:electionProfile\.id|profileId)=(\d+)", tab_url)
        if "stdelectcourse!defaultpage.action" in tab_url.lower() and cur_match:
            pid = cur_match.group(1)
            return [ElectionProfile(id=pid, name=f"当前打开的选课轮次 (ID: {pid})")], ""

        html, tab_url = self._wait_for_non_empty_html()

        if "stdelectcourse" not in tab_url.lower():
            ws_url, _ = self._get_eams_target()
            self._eval_on_ws(
                ws_url,
                f"window.location.href = {json.dumps(self.base_eams_url + '/stdElectCourse.action')};",
            )
            time.sleep(1.0)
            html, tab_url = self._wait_for_non_empty_html()

        if _is_duplicate_login_page(html):
            ws_url, _ = self._get_eams_target()
            self._eval_on_ws(
                ws_url,
                f"window.location.href = {json.dumps(self.base_eams_url + '/stdElectCourse.action')};",
            )
            time.sleep(1.0)
            html, _ = self._wait_for_non_empty_html()

        return parse_profiles_html(html)

    def enter_profile_and_fetch_lessons(
        self,
        profile_id: str,
        profile_name: str = "",
    ) -> tuple[list[Any], dict[str, Any], str, list[dict[str, Any]]]:
        from eams_client import (
            merge_timetable_blocks,
            parse_course_table_js,
            parse_lesson_jsons,
            parse_std_counts,
        )

        ws_url, tab_url = self._get_eams_target()
        target_url = f"{self.base_eams_url}/stdElectCourse!defaultPage.action?electionProfile.id={profile_id}"
        if f"electionProfile.id={profile_id}" not in tab_url and f"profileId={profile_id}" not in tab_url:
            self._eval_on_ws(ws_url, f"window.location.href = {json.dumps(target_url)};")
            time.sleep(1.2)

        raw_lessons_json: str | None = None
        for attempt in range(40):
            ws_url, _ = self._get_eams_target()
            try:
                res = self._eval_on_ws(
                    ws_url,
                    "(Array.isArray(window.lessonJSONs) && window.lessonJSONs.length > 0) "
                    "? JSON.stringify(window.lessonJSONs) : null",
                )
                if res:
                    raw_lessons_json = str(res)
                    break
                # Handle duplicate-login interstitial inside tab
                is_dup = self._eval_on_ws(
                    ws_url,
                    "Boolean(document.body && (document.body.innerText.includes('重复登录') || document.body.innerText.includes('已将之前的登录踢出')))",
                )
                if is_dup:
                    self._eval_on_ws(ws_url, f"window.location.href = {json.dumps(target_url)};")
                    time.sleep(1.2)
                    continue
                if attempt == 14:
                    # Fallback: fetch stdElectCourse!data.action inside the real browser tab
                    fetched = self._eval_on_ws(
                        ws_url,
                        f"""fetch({json.dumps(self.base_eams_url + '/stdElectCourse!data.action?profileId=' + str(profile_id))}, {{credentials:'include'}})
                              .then(r => r.ok ? r.text() : '')""",
                        await_promise=True,
                    )
                    if fetched and "lessonJSONs" in str(fetched):
                        raw_lessons_json = str(fetched)
                        break
            except Exception:
                pass
            time.sleep(0.35)

        lessons = parse_lesson_jsons(raw_lessons_json) if raw_lessons_json else []

        # Collect elected course IDs & current semester timetable from the live EAMS tab
        elected_ids: set[str] = set()
        timetable_items: list[dict[str, Any]] = []
        try:
            extract_js = """
            (() => {
              const elected = new Set();
              if (window.electedIds && typeof window.electedIds === 'object') {
                for (const [k, v] of Object.entries(window.electedIds)) {
                  if (v) elected.add(String(k).replace(/^l/i, ''));
                }
              }
              for (const sc of document.scripts) {
                const txt = sc.textContent || '';
                for (const m of txt.matchAll(/electedIds\\s*\\[\\s*['"]l?(\\d+)['"]\\s*\\]\\s*=\\s*true/gi)) {
                  elected.add(m[1]);
                }
                for (const m of txt.matchAll(/\\blessonIds\\.push\\s*\\(\\s*['"]?(\\d+)['"]?\\s*\\)/g)) {
                  elected.add(m[1]);
                }
              }
              document.querySelectorAll('#electedLessonTable tr[id], tr[id^="elected"]').forEach((tr) => {
                const m = String(tr.id).match(/(\\d+)/);
                if (m) elected.add(m[1]);
              });

              const strip = (s) => String(s || '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
              const blocks = [];
              const seenKeys = new Set();

              const pushBlock = (b) => {
                if (!b.course_name || b.week_day < 1 || b.week_day > 7 || b.start_unit < 1) return;
                const key = `${b.course_name}|${b.week_day}|${b.start_unit}|${b.end_unit}`;
                if (seenKeys.has(key)) return;
                seenKeys.add(key);
                blocks.push(b);
              };

              // 1. Supwisdom window.table0.activities
              if (window.table0 && Array.isArray(window.table0.activities)) {
                const acts = window.table0.activities;
                const units = Number(window.table0.unitCount || 12) || 12;
                const totalDays = Math.min(7, Math.floor(acts.length / units));
                for (let d = 0; d < totalDays; d++) {
                  const perUnit = [];
                  for (let u = 0; u < units; u++) {
                    const cell = acts[d * units + u];
                    if (Array.isArray(cell) && cell.length > 0) {
                      perUnit.push(cell.map((a) => ({
                        course_name: strip(a.courseName || a.name || ''),
                        teachers: strip(a.teacherName || a.teachers || ''),
                        room: strip(a.roomName || a.room || ''),
                        weeks: strip(a.vaildWeeks || a.validWeeks || a.weekStateDigest || ''),
                      })).filter((x) => x.course_name));
                    } else {
                      perUnit.push([]);
                    }
                  }
                  const active = new Map();
                  for (let u = 0; u < units; u++) {
                    const curKeys = new Set();
                    for (const item of perUnit[u]) {
                      const k = `${item.course_name}|${item.room}|${item.teachers}`;
                      curKeys.add(k);
                      if (active.has(k)) {
                        active.get(k).end_unit = u + 1;
                      } else {
                        active.set(k, {
                          course_name: item.course_name,
                          teachers: item.teachers,
                          room: item.room,
                          weeks: item.weeks,
                          week_day: d + 1,
                          start_unit: u + 1,
                          end_unit: u + 1,
                          source: 'eams',
                        });
                      }
                    }
                    for (const [k, blk] of active.entries()) {
                      if (!curKeys.has(k)) {
                        pushBlock(blk);
                        active.delete(k);
                      }
                    }
                  }
                  for (const blk of active.values()) pushBlock(blk);
                }
              }

              // 2. Fallback: DOM TD{idx}_{unit} cells if table0 was empty
              if (blocks.length === 0) {
                document.querySelectorAll('td[id^="TD"]').forEach((td) => {
                  const m = td.id.match(/^TD(\\d+)_\\d+$/);
                  if (!m) return;
                  const txt = strip(td.innerText || td.textContent || '');
                  if (!txt || txt.length < 2) return;
                  const idx = parseInt(m[1], 10);
                  const units = 12;
                  const wd = Math.floor(idx / units) + 1;
                  const su = (idx % units) + 1;
                  const rs = Math.max(1, parseInt(td.getAttribute('rowspan') || '1', 10));
                  pushBlock({
                    course_name: txt.slice(0, 40),
                    teachers: '',
                    room: '',
                    weeks: '',
                    week_day: wd,
                    start_unit: su,
                    end_unit: su + rs - 1,
                    source: 'eams',
                  });
                });
              }

              return { elected: [...elected], blocks };
            })()
            """
            extracted = self.eval_js(extract_js)
            if isinstance(extracted, dict):
                elected_ids = {str(x) for x in extracted.get("elected", [])}
                timetable_items = list(extracted.get("blocks", []))
        except Exception:
            pass

        seen_tt: set[tuple[str, int, int, int]] = {
            (str(b.get("course_name", "")), int(b.get("week_day", 0)), int(b.get("start_unit", 0)), int(b.get("end_unit", 0)))
            for b in timetable_items
        }
        for lesson in lessons:
            if lesson.id in elected_ids:
                lesson.elected = True
                for slot in lesson.slots:
                    key = (lesson.name, int(slot["week_day"]), int(slot["start_unit"]), int(slot["end_unit"]))
                    if key not in seen_tt:
                        seen_tt.add(key)
                        timetable_items.append(
                            {
                                "course_name": lesson.name,
                                "teachers": lesson.teachers,
                                "room": slot.get("room", ""),
                                "weeks": slot.get("weeks", ""),
                                "week_day": slot["week_day"],
                                "start_unit": slot["start_unit"],
                                "end_unit": slot["end_unit"],
                                "source": "elected",
                            }
                        )

        # Also fetch the student's complete semester timetable ONLY for the matching target semester
        # (never fall back to document.cookie's semester.id, which may point to last semester!)
        target_year = ""
        target_term = ""
        ym = re.search(r"(\d{4}-\d{4})\s*(?:学年|-)\s*([12])", profile_name or "")
        if ym:
            target_year, target_term = ym.group(1), ym.group(2)

        try:
            ct_fetch_js = f"""
            (async () => {{
              const base = {json.dumps(self.base_eams_url)};
              const targetYear = {json.dumps(target_year)};
              const targetTerm = {json.dumps(target_term)};
              const r1 = await fetch(base + '/courseTableForStd.action', {{ credentials: 'include' }});
              const h1 = await r1.text();
              const idMatch = h1.match(/bg\\.form\\.addInput\\(\\s*form\\s*,\\s*["']ids["']\\s*,\\s*["'](\\d+)["']/i);
              const ids = idMatch ? idMatch[1] : '';
              if (!ids) return '';

              let sem = '';
              // 1. Prefer semesterId directly declared on the active defaultPage.action
              for (const sc of document.scripts) {{
                const sm = (sc.textContent || '').match(/semesterId\\s*[:=]\\s*['"]?(\\d+)/);
                if (sm) {{ sem = sm[1]; break; }}
              }}

              // 2. If target year/term known, resolve exact semester.id via dataQuery.action?dataType=semesterCalendar
              if (targetYear && targetTerm) {{
                try {{
                  const rc = await fetch(base + '/dataQuery.action', {{
                    method: 'POST',
                    credentials: 'include',
                    headers: {{ 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' }},
                    body: 'dataType=semesterCalendar',
                  }});
                  const calText = await rc.text();
                  const reObj = /\\{{[^{{}}]*id\\s*:\\s*(\\d+)[^{{}}]*schoolYear\\s*:\\s*['"]([^'"]+)['"][^{{}}]*name\\s*:\\s*['"]([^'"]+)['"][^{{}}]*\\}}/g;
                  let m;
                  let resolved = '';
                  while ((m = reObj.exec(calText)) !== null) {{
                    if (m[2] === targetYear && String(m[3]) === targetTerm) {{
                      resolved = m[1];
                      break;
                    }}
                  }}
                  if (!resolved) {{
                    const reObj2 = /\\{{[^{{}}]*schoolYear\\s*:\\s*['"]([^'"]+)['"][^{{}}]*name\\s*:\\s*['"]([^'"]+)['"][^{{}}]*id\\s*:\\s*(\\d+)[^{{}}]*\\}}/g;
                    while ((m = reObj2.exec(calText)) !== null) {{
                      if (m[1] === targetYear && String(m[2]) === targetTerm) {{
                        resolved = m[3];
                        break;
                      }}
                    }}
                  }}
                  if (resolved) sem = resolved;
                  else if (!sem) return ''; // Do NOT fall back to cookie semester.id when target semester is known!
                }} catch {{
                  if (!sem) return '';
                }}
              }}

              if (!sem) return '';
              const body = new URLSearchParams({{
                ignoreHead: '1',
                'setting.kind': 'std',
                startWeek: '',
                'semester.id': sem,
                ids: ids,
              }});
              const r2 = await fetch(base + '/courseTableForStd!courseTable.action', {{
                method: 'POST',
                credentials: 'include',
                headers: {{ 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' }},
                body: body.toString(),
              }});
              return r2.ok ? await r2.text() : '';
            }})()
            """
            ct_html = str(self.eval_js(ct_fetch_js, await_promise=True) or "")
            if ct_html and "TaskActivity" in ct_html:
                ct_blocks = parse_course_table_js(ct_html)
                timetable_items.extend(ct_blocks)
        except Exception:
            pass

        timetable_items = merge_timetable_blocks(timetable_items)

        # Read initial window.lessonId2Counts if already populated on the page
        init_counts: dict[str, Any] = {}
        try:
            raw_counts = self.eval_js(
                "(window.lessonId2Counts && typeof window.lessonId2Counts === 'object') "
                "? JSON.stringify(window.lessonId2Counts) : null"
            )
            if raw_counts:
                init_counts = parse_std_counts(str(raw_counts))
        except Exception:
            pass

        # Discover exact queryStdCount / queryCountstd JS URL from the live page
        discover_js = f"""
        (() => {{
          const re = /query(?:Std)?Count|queryCount(?:Std)?/i;
          const clean = (u) => {{
            try {{
              const url = new URL(u, window.location.href);
              url.searchParams.delete('_');
              return url.toString();
            }} catch {{
              return u;
            }}
          }};
          try {{
            const entries = performance.getEntriesByType('resource') || [];
            for (let i = entries.length - 1; i >= 0; i--) {{
              const name = entries[i].name || '';
              if (re.test(name)) return clean(name);
            }}
          }} catch {{}}
          let projectId = '';
          let semesterId = '';
          for (const sc of document.scripts) {{
            if (sc.src && re.test(sc.src)) return clean(sc.src);
            const txt = sc.textContent || '';
            const m = txt.match(/[^\\s'"()]*(?:query(?:Std)?Count|queryCount(?:Std)?)[^\\s'"()]*/i);
            if (m && m[0] && (m[0].includes('.action') || m[0].includes('.js') || m[0].includes('?'))) {{
              return clean(m[0]);
            }}
            if (!projectId) {{
              const pm = txt.match(/projectId\\s*[:=]\\s*['"]?(\\d+)/);
              if (pm) projectId = pm[1];
            }}
            if (!semesterId) {{
              const sm = txt.match(/semesterId\\s*[:=]\\s*['"]?(\\d+)/);
              if (sm) semesterId = sm[1];
            }}
          }}
          if (projectId && semesterId) {{
            return {json.dumps(self.base_eams_url)} + '/stdElectCourse!queryStdCount.action?projectId=' + encodeURIComponent(projectId) + '&semesterId=' + encodeURIComponent(semesterId);
          }}
          return {json.dumps(self.base_eams_url)} + '/stdElectCourse!queryStdCount.action?profileId=' + encodeURIComponent({json.dumps(str(profile_id))});
        }})()
        """
        discovered = str(self.eval_js(discover_js) or "")
        self.query_count_url = discovered
        self.count_source_label = _short_endpoint(discovered)

        # Capture elecSessionTime, submission CAPTCHA presence, and weight (virtualCash) metadata
        try:
            elect_meta_js = f"""
            (async () => {{
              const base = {json.dumps(self.base_eams_url)};
              const profileId = {json.dumps(str(profile_id))};
              const profileName = {json.dumps(profile_name or "")};
              let est = '';
              const inp = document.querySelector('input[name="elecSessionTime"]');
              if (inp && inp.value) est = inp.value.trim();
              let allScriptText = '';
              for (const sc of document.scripts) {{
                const txt = sc.textContent || '';
                allScriptText += '\\n' + txt;
                if (!est) {{
                  const m = txt.match(/elecSessionTime\\s*[:=]\\s*['"]([^'"]+)['"]/);
                  if (m) est = m[1].trim();
                }}
              }}
              const hasCaptcha = Boolean(
                document.querySelector('input[name*="captcha" i], img[src*="captcha" i]')
              );
              const bodyText = (document.body && document.body.innerText) || '';
              const usesWeight = (
                profileName.includes('权重') ||
                /virtualCash|virtualCashCost|virtualCashEnabled\\s*=\\s*true|权重/i.test(allScriptText) ||
                /virtualCashCost|剩余权重|可用权重|花费权重值/i.test(bodyText)
              );

              // 1. Fetch exact per-platform remaining weights (A/B/C) from stdVirtualCashElect!getCurrentCash.action
              // Note: UESTC returns JS object syntax (single quotes + unquoted keys), NOT strict JSON.
              let remainingWeight = null;
              let cashResponse = null;
              const platformCashes = {{}};
              const parseCashText = (raw) => {{
                if (!raw) return;
                const entryRe = /\\{{([^{{}}]*)\\}}/g;
                let em;
                while ((em = entryRe.exec(raw)) !== null) {{
                  const seg = em[1];
                  const tm = seg.match(/type\\s*:\\s*['"]PLATFORM([ABC])['"]/i);
                  const cm = seg.match(/coins\\s*:\\s*['"]?(\\d+)['"]?/i);
                  if (tm && cm) {{
                    platformCashes[tm[1].toUpperCase()] = parseInt(cm[1], 10);
                  }}
                }}
              }};
              if (usesWeight) {{
                try {{
                  const rc = await fetch(base + '/stdVirtualCashElect!getCurrentCash.action', {{
                    method: 'POST',
                    credentials: 'include',
                    headers: {{ 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' }},
                    body: new URLSearchParams({{ profileId }}).toString(),
                  }});
                  if (rc.ok) {{
                    const rawCash = await rc.text();
                    cashResponse = rawCash.slice(0, 300);
                    parseCashText(rawCash);
                  }}
                }} catch {{}}
              }}
              for (const p of ['A', 'B', 'C']) {{
                if (platformCashes[p] === undefined) {{
                  const spanEl = document.getElementById('virtualCashSpan_PLATFORM' + p);
                  if (spanEl) {{
                    const sm = String(spanEl.innerText || spanEl.textContent || '').match(/(\\d+)/);
                    if (sm) platformCashes[p] = parseInt(sm[1], 10);
                  }}
                }}
              }}
              const activePlat = profileName.includes('B平台') ? 'B' : (profileName.includes('C平台') ? 'C' : 'A');
              if (platformCashes[activePlat] !== undefined) {{
                remainingWeight = platformCashes[activePlat];
              }} else if (Object.keys(platformCashes).length > 0) {{
                remainingWeight = Object.values(platformCashes)[0];
              }}

              // 2. Extract per-course allocated weights row-by-row from tables (fixes 2-row thead offset!)
              const courseWeights = {{}};
              const setW = (key, val) => {{
                const k = String(key || '').replace(/^l/i, '').trim();
                const n = parseInt(String(val ?? '').trim(), 10);
                if (k && !Number.isNaN(n) && n >= 0) {{
                  courseWeights[k] = n;
                }}
              }};

              // Check input[name^="virtualCashCost"] with non-empty values first
              document.querySelectorAll('input[name^="virtualCashCost"]').forEach((el) => {{
                const m = String(el.name || '').match(/(\\d+)/);
                const val = String(el.value || '').trim();
                if (m && /^\\d+$/.test(val)) setW(m[1], val);
              }});

              const tableHeaders = [];
              document.querySelectorAll('table').forEach((tbl) => {{
                const headerRows = Array.from(tbl.querySelectorAll('thead tr'));
                if (headerRows.length === 0) {{
                  const firstTr = tbl.querySelector('tr');
                  if (firstTr) headerRows.push(firstTr);
                }}
                let chosenRow = null;
                let hTexts = [];
                let wIdx = -1;
                let noIdx = -1;
                let nameIdx = -1;
                for (const hr of headerRows) {{
                  const cells = Array.from(hr.children).filter((c) => c.tagName === 'TH' || c.tagName === 'TD');
                  const texts = cells.map((c) => (c.innerText || c.textContent || '').replace(/\\s+/g, ' ').trim());
                  const wi = texts.findIndex((t) => /权重|花费权重值|虚拟币|投入/.test(t));
                  if (wi !== -1) {{
                    chosenRow = hr;
                    hTexts = texts;
                    wIdx = wi;
                    noIdx = texts.findIndex((t) => /课程序号|序号/.test(t));
                    nameIdx = texts.findIndex((t) => /课程名称|名称/.test(t));
                    break;
                  }}
                }}
                if (wIdx === -1) return;
                tableHeaders.push({{ id: tbl.id || '', wIdx, noIdx, nameIdx, headers: hTexts }});

                // Prefer tables that are electedLessonList or explicitly have "花费权重值"
                const isElectedTable = (tbl.id === 'electedLessonList' || hTexts.some((t) => t.includes('花费权重值')));
                if (tbl.id === 'electableLessonList') return;

                const bodyRows = Array.from(tbl.querySelectorAll('tbody tr'));
                const rowsToScan = bodyRows.length > 0 ? bodyRows : Array.from(tbl.querySelectorAll('tr')).filter((r) => r !== chosenRow);
                for (const tr of rowsToScan) {{
                  const tds = Array.from(tr.children).filter((c) => c.tagName === 'TD');
                  if (tds.length <= wIdx) continue;
                  const cell = tds[wIdx];
                  const inpCell = cell.querySelector('input');
                  const rawVal = inpCell ? inpCell.value : (cell.innerText || cell.textContent || '');
                  const nm = String(rawVal || '').match(/(\\d+)/);
                  if (!nm) continue;
                  const wVal = nm[1];
                  if (isElectedTable || inpCell) {{
                    const idAttr = tr.id || tr.getAttribute('data-id') || '';
                    const idMatch = idAttr.match(/(\\d+)/);
                    if (idMatch) setW(idMatch[1], wVal);
                    if (noIdx >= 0 && tds[noIdx]) {{
                      const noText = (tds[noIdx].innerText || tds[noIdx].textContent || '').trim();
                      if (noText) setW(noText, wVal);
                    }}
                    if (nameIdx >= 0 && tds[nameIdx]) {{
                      const nameText = (tds[nameIdx].innerText || tds[nameIdx].textContent || '').replace(/\\s+/g, ' ').trim();
                      if (nameText) setW(nameText, wVal);
                    }}
                  }}
                }}
              }});

              // 3. Auto-discover exact batchOperator.action URL and drop format hints
              let batchOpUrl = '';
              const batchOpSnippets = [];
              const urlMatch = allScriptText.match(/[^\\s'"()]*batchOperator\\.action[^\\s'"()]*/i);
              if (urlMatch) {{
                const rawOp = urlMatch[0].split('?')[0];
                batchOpUrl = rawOp.startsWith('http')
                  ? rawOp
                  : (rawOp.startsWith('/') ? (window.location.origin + rawOp) : (base + '/' + rawOp.replace(/^\\/?eams\\/?/, '')));
              }}
              for (const m of allScriptText.matchAll(/.{{0,50}}(?:batchOperator|:false|:true).{{0,70}}/gi)) {{
                batchOpSnippets.push(m[0].replace(/\\s+/g, ' ').trim());
                if (batchOpSnippets.length >= 6) break;
              }}
              const dropBtn = document.querySelector('#electedLessonList tbody tr a, #electedLessonList tbody tr button');
              const electedOnclickSample = dropBtn ? String(dropBtn.getAttribute('onclick') || dropBtn.outerHTML.slice(0, 140)) : '';

              const hints = {{
                table_headers: tableHeaders,
                cash_response: cashResponse,
                platform_cashes: platformCashes,
                remaining_weight: remainingWeight,
                found_count: Object.keys(courseWeights).length,
                sample_weights: Object.entries(courseWeights).slice(0, 12),
                batch_operator_url: batchOpUrl,
                elected_onclick_sample: electedOnclickSample,
                batch_op_snippets: batchOpSnippets,
              }};

              return {{ est, hasCaptcha, usesWeight, remainingWeight, platformCashes, courseWeights, batchOpUrl, hints }};
            }})()
            """
            meta = self.eval_js(elect_meta_js, await_promise=True)
            if isinstance(meta, dict):
                self.elec_session_time = str(meta.get("est") or "")
                self.has_captcha = bool(meta.get("hasCaptcha", False))
                self.uses_weight = bool(meta.get("usesWeight", False))
                self.batch_operator_url = str(meta.get("batchOpUrl") or "")
                rw = meta.get("remainingWeight")
                self.remaining_weight = int(rw) if isinstance(rw, (int, float)) else None
                pc = meta.get("platformCashes")
                if isinstance(pc, dict):
                    self.platform_cashes = {
                        str(k).upper(): int(v)
                        for k, v in pc.items()
                        if isinstance(v, (int, float))
                    }
                self.weight_hints = dict(meta.get("hints") or {})
                cw = meta.get("courseWeights")
                if isinstance(cw, dict) and cw:
                    assigned_total = 0
                    found_any = False
                    for lesson in lessons:
                        w = cw.get(lesson.id)
                        if w is None and lesson.no:
                            w = cw.get(lesson.no)
                        if w is None and lesson.name:
                            w = cw.get(lesson.name)
                        if w is not None:
                            lesson.my_weight = int(w)
                            assigned_total += int(w)
                            found_any = True
                    if self.remaining_weight is None and self.uses_weight and found_any:
                        self.remaining_weight = max(0, 100 - assigned_total)
        except Exception as exc:
            self.weight_hints = {"error": str(exc)}

        # Fetch counts once right away to verify/populate initial numbers
        try:
            fresh = self.fetch_counts()
            if fresh:
                init_counts = fresh
        except Exception:
            pass

        return lessons, init_counts, self.count_source_label, timetable_items

    def fetch_counts(self) -> dict[str, Any]:
        from eams_client import RateLimitError, SessionExpiredError, parse_std_counts

        if not self.query_count_url:
            return {}
        sep = "&" if "?" in self.query_count_url else "?"
        url = f"{self.query_count_url}{sep}_={int(time.time() * 1000)}"
        js = f"""
        fetch({json.dumps(url)}, {{
          credentials: 'include',
          headers: {{ 'X-Requested-With': 'XMLHttpRequest' }}
        }}).then(async r => ({{ status: r.status, url: r.url || '', text: await r.text() }}))
        """
        res = self.eval_js(js, await_promise=True)
        if not isinstance(res, dict):
            raise RuntimeError("浏览器未能返回人数数据")
        status = int(res.get("status") or 0)
        final_url = str(res.get("url") or "")
        text = str(res.get("text") or "")

        if is_login_url(final_url) or is_login_html(text):
            raise SessionExpiredError("教务系统登录态已过期，请在浏览器窗口重新登录")
        if "请不要过快点击" in text or "点击过快" in text:
            raise RateLimitError("触发教务系统频率限制：请不要过快点击")
        if status >= 400:
            raise RuntimeError(f"拉取人数失败：HTTP {status}（{self.count_source_label}）")

        return parse_std_counts(text)

    def elect_course(
        self,
        profile_id: str,
        lesson_id: str,
        elect: bool = True,
        weight: int = 0,
    ) -> Any:
        from urllib.parse import urlencode
        from eams_client import RateLimitError, SessionExpiredError, parse_batch_operator_html

        query: dict[str, str] = {"profileId": str(profile_id)}
        if self.elec_session_time:
            query["elecSessionTime"] = self.elec_session_time
        op_base = self.batch_operator_url or f"{self.base_eams_url}/stdElectCourse!batchOperator.action"
        url = f"{op_base}?{urlencode(query)}"
        safe_weight = max(0, int(weight or 0))

        def _do_post(op_val: str) -> tuple[int, str, str, dict[str, str]]:
            form_data: dict[str, str] = {"operator0": op_val}
            if elect and (self.uses_weight or safe_weight > 0):
                form_data[f"virtualCashCost{lesson_id}"] = str(safe_weight)

            js = f"""
            fetch({json.dumps(url)}, {{
              method: 'POST',
              credentials: 'include',
              headers: {{
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'X-Requested-With': 'XMLHttpRequest'
              }},
              body: new URLSearchParams({json.dumps(form_data)}).toString()
            }}).then(async r => ({{ status: r.status, url: r.url || '', text: await r.text() }}))
            """
            res = self.eval_js(js, await_promise=True)
            if not isinstance(res, dict):
                raise RuntimeError("浏览器未能返回选课结果")
            return int(res.get("status") or 0), str(res.get("url") or ""), str(res.get("text") or ""), form_data

        if elect:
            op_val = f"{lesson_id}:true:0"
            status, final_url, text, form_data = _do_post(op_val)
        else:
            op_val = f"{lesson_id}:false"
            status, final_url, text, form_data = _do_post(op_val)
            # Some Supwisdom EAMS variants require `lessonId:false:0` for drop
            if (status >= 500 or "响应失败" in text or "异常" in text) and "成功" not in text:
                status, final_url, text, form_data = _do_post(f"{lesson_id}:false:0")

        self.weight_hints["last_elect_debug"] = {
            "url": url,
            "form_data": form_data,
            "status": status,
            "response_snippet": text[:400],
        }

        if is_login_url(final_url) or is_login_html(text):
            raise SessionExpiredError("教务系统登录态已过期，请在浏览器窗口重新登录")
        if "请不要过快点击" in text or "点击过快" in text:
            raise RateLimitError("操作过于频繁，请稍后重试")
        if status >= 400:
            raise RuntimeError(f"请求失败：HTTP {status}")

        parsed = parse_batch_operator_html(text, elect=elect)
        if parsed.success and self.uses_weight:
            try:
                rc_js = f"""
                fetch({json.dumps(self.base_eams_url + '/stdVirtualCashElect!getCurrentCash.action')}, {{
                  method: 'POST',
                  credentials: 'include',
                  headers: {{ 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' }},
                  body: new URLSearchParams({{ profileId: {json.dumps(str(profile_id))} }}).toString(),
                }}).then(r => r.ok ? r.text() : '')
                """
                raw_cash = str(self.eval_js(rc_js, await_promise=True) or "")
                if raw_cash:
                    for seg_m in re.finditer(r"\{([^{}]*)\}", raw_cash):
                        seg = seg_m.group(1)
                        tm = re.search(r"""type\s*:\s*['"]PLATFORM([ABC])['"]""", seg, re.I)
                        cm = re.search(r"""coins\s*:\s*['"]?(\d+)['"]?""", seg, re.I)
                        if tm and cm:
                            self.platform_cashes[tm.group(1).upper()] = int(cm.group(1))
                    if self.platform_cashes:
                        first_val = next(iter(self.platform_cashes.values()))
                        self.remaining_weight = self.platform_cashes.get("A", first_val)
            except Exception:
                if elect and safe_weight > 0 and self.remaining_weight is not None:
                    self.remaining_weight = max(0, self.remaining_weight - safe_weight)
        return parsed

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            _close_browser_process(self.proc, self.port)
        self.proc = None
        self.port = 0
        if self._temp_profile_dir is not None:
            shutil.rmtree(self._temp_profile_dir, ignore_errors=True)
            self._temp_profile_dir = None
        self.query_count_url = ""
        self.count_source_label = ""
        self.batch_operator_url = ""
        self.elec_session_time = ""
        self.has_captcha = False
        self.uses_weight = False
        self.remaining_weight = None
        self.platform_cashes = {}
        self.weight_hints = {}
