"""Headless-safe Bilibili QR code login & Netscape cookie persistence.

Allows remote users (via Web/PWA over Tailscale) to sign into Bilibili by scanning
an official Passport QR code, storing cookies cleanly in Netscape format under
``credentials_dir/bilibili_cookies.txt`` (chmod 0600) so yt-dlp and the enricher
never depend on desktop browser Keychain prompts.
"""

from __future__ import annotations

import gzip
import http.cookiejar
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import segno
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger("bili.auth")

# Bilibili official fixed RSA-2048 public key for Web Cookie CorrespondPath generation
BILIBILI_REFRESH_PUBLIC_KEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg
Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71
nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40
JNrRuoEUXpabUzGB8QIDAQAB
-----END PUBLIC KEY-----
"""

CORRESPOND_CSRF_RE = re.compile(r'<div\s+id="1-name"\s*>\s*([0-9a-zA-Z_-]+)\s*</div>')

_QR_WATCH_LOCK = threading.Lock()
_QR_WATCH_STATE: dict[str, Any] = {
    "qrcode_key": "",
    "status": None,
    "stop_event": None,
}

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

BILIBILI_COOKIE_FILENAME = "bilibili_cookies.txt"
BILIBILI_AUTH_META_FILENAME = "bilibili_auth.json"


def get_cookie_file_path(credentials_dir: Path) -> Path:
    return credentials_dir / BILIBILI_COOKIE_FILENAME


def get_auth_meta_path(credentials_dir: Path) -> Path:
    return credentials_dir / BILIBILI_AUTH_META_FILENAME


def _base_headers(cookie_header: str = "") -> dict[str, str]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


def _write_private_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            try:
                os.fchmod(fh.fileno(), 0o600)
            except OSError:
                pass
            fh.write(content)
            fh.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _sanitize_cookie_token(value: str) -> str:
    return value.replace("\t", "").replace("\r", "").replace("\n", "")


def _save_netscape_cookies(cookies: dict[str, str], path: Path, expires_days: int = 180) -> None:
    expires_ts = int(time.time()) + expires_days * 86400
    lines = [
        "# Netscape HTTP Cookie File",
        "# Managed by media-insight Bilibili QR login",
        "",
    ]
    for name, value in sorted(cookies.items()):
        if not name or value is None:
            continue
        clean_name = _sanitize_cookie_token(str(name))
        clean_val = _sanitize_cookie_token(str(value))
        if not clean_name:
            continue
        lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t{expires_ts}\t{clean_name}\t{clean_val}")
    _write_private_file(path, "\n".join(lines) + "\n")


def _load_cookies_from_netscape(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    jar = http.cookiejar.MozillaCookieJar()
    try:
        jar.load(str(path), ignore_discard=True, ignore_expires=True)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    for c in jar:
        if "bilibili.com" in (c.domain or ""):
            out[c.name] = c.value
    return out


def generate_qr_login(timeout: float = 10.0) -> dict[str, str]:
    """Request a fresh Bilibili Web QR login session and render an offline SVG data URI."""
    url = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
    req = urllib.request.Request(url, headers=_base_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    if payload.get("code") != 0:
        raise RuntimeError(f"生成二维码失败: code={payload.get('code')} msg={payload.get('message')}")
    data = payload.get("data") or {}
    qr_url = str(data.get("url") or "").strip()
    qrcode_key = str(data.get("qrcode_key") or "").strip()
    if not qr_url or not qrcode_key:
        raise RuntimeError("B 站未返回有效的二维码 URL 或 qrcode_key")

    qr = segno.make(qr_url, error="m")
    qr_svg = qr.svg_data_uri(scale=6, border=2, dark="#0f172a", light="#ffffff")
    return {
        "qrcode_key": qrcode_key,
        "url": qr_url,
        "qr_svg": qr_svg,
    }


def _fetch_nav_info(cookies: dict[str, str], timeout: float = 8.0) -> dict[str, Any]:
    if not cookies:
        return {"is_login": False}
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    req = urllib.request.Request(
        "https://api.bilibili.com/x/web-interface/nav",
        headers=_base_headers(cookie_header),
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    data = payload.get("data") or {}
    if payload.get("code") != 0 or not data.get("isLogin"):
        return {"is_login": False}
    vip_label = ((data.get("vip") or {}).get("label") or {}).get("text") or ""
    return {
        "is_login": True,
        "uname": str(data.get("uname") or "").strip(),
        "mid": str(data.get("mid") or "").strip(),
        "vip_status": int(data.get("vipStatus") or 0),
        "vip_label": str(vip_label).strip(),
    }


def poll_qr_login(
    qrcode_key: str,
    credentials_dir: Path,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Poll QR login status and persist Netscape cookies upon confirmation."""
    key = qrcode_key.strip()
    if not key:
        raise ValueError("qrcode_key 不能为空")

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    poll_url = (
        "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?"
        + urllib.parse.urlencode({"qrcode_key": key})
    )
    req = urllib.request.Request(poll_url, headers=_base_headers())
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))

    if payload.get("code") != 0:
        raise RuntimeError(f"轮询扫码状态失败: code={payload.get('code')} msg={payload.get('message')}")

    data = payload.get("data") or {}
    raw_code = data.get("code")
    status_code = int(raw_code) if raw_code is not None else -1
    msg = str(data.get("message") or "").strip()

    if status_code == 86101:
        return {"state": "waiting", "code": status_code, "message": "请使用手机 B 站 App 扫描二维码"}
    if status_code == 86090:
        return {"state": "scanned", "code": status_code, "message": "已扫码，请在手机端点击确认登录"}
    if status_code == 86038:
        return {"state": "expired", "code": status_code, "message": "二维码已失效，请点击刷新"}
    if status_code != 0:
        return {"state": "error", "code": status_code, "message": msg or f"未知状态 ({status_code})"}

    # Confirmed! Extract cookies from CookieJar + fallback query params in returned URL
    cookies: dict[str, str] = {}
    for c in jar:
        cookies[c.name] = c.value

    redirect_url = str(data.get("url") or "").strip()
    if redirect_url:
        parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_url).query)
        for key_name in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
            if key_name not in cookies and key_name in parsed_qs and parsed_qs[key_name]:
                cookies[key_name] = parsed_qs[key_name][0]

    if "SESSDATA" not in cookies:
        raise RuntimeError("登录成功但未提取到 SESSDATA Cookie，请重试。")

    # Also fetch anonymous buvid3/buvid4 so yt-dlp and APIs have complete fingerprint cookies
    try:
        spi_req = urllib.request.Request(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers=_base_headers(),
        )
        with urllib.request.urlopen(spi_req, timeout=6.0) as spi_resp:
            spi_data = (json.loads(spi_resp.read().decode("utf-8"))).get("data") or {}
            if spi_data.get("b_3") and "buvid3" not in cookies:
                cookies["buvid3"] = str(spi_data["b_3"])
            if spi_data.get("b_4") and "buvid4" not in cookies:
                cookies["buvid4"] = str(spi_data["b_4"])
    except Exception:  # noqa: BLE001
        pass

    cookie_path = get_cookie_file_path(credentials_dir)
    _save_netscape_cookies(cookies, cookie_path)

    meta_path = get_auth_meta_path(credentials_dir)
    updated_at = datetime.now().isoformat(timespec="seconds")
    meta = {
        "refresh_token": str(data.get("refresh_token") or ""),
        "updated_at": updated_at,
        "source": "qr_login",
    }
    _write_private_file(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    account: dict[str, Any] = {}
    try:
        account = _fetch_nav_info(cookies, timeout=8.0)
    except Exception:  # noqa: BLE001
        account = {"is_login": True, "mid": cookies.get("DedeUserID", "")}

    return {
        "state": "confirmed",
        "code": 0,
        "message": f"登录成功：{account.get('uname') or account.get('mid') or 'B站账号'}",
        "account": account,
        "updated_at": updated_at,
    }


def get_bilibili_auth_status(
    credentials_dir: Path,
    explicit_cookies_file: Optional[str] = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Inspect active Bilibili credential file and verify whether SESSDATA is valid."""
    managed_path = get_cookie_file_path(credentials_dir)
    meta_path = get_auth_meta_path(credentials_dir)

    active_path: Optional[Path] = None
    source = "none"
    if explicit_cookies_file and Path(explicit_cookies_file).expanduser().is_file():
        active_path = Path(explicit_cookies_file).expanduser().resolve()
        source = "env_cookies_file"
    elif managed_path.is_file():
        active_path = managed_path.resolve()
        source = "qr_login"

    updated_at = ""
    last_checked_at = ""
    last_refreshed_at = ""
    if meta_path.is_file():
        try:
            meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
            updated_at = str(meta_obj.get("updated_at") or "")
            last_checked_at = str(meta_obj.get("last_checked_at") or "")
            last_refreshed_at = str(meta_obj.get("last_refreshed_at") or "")
        except Exception:  # noqa: BLE001
            pass

    if active_path is None:
        return {
            "logged_in": False,
            "source": source,
            "cookie_file_exists": False,
            "updated_at": updated_at,
            "last_checked_at": last_checked_at,
            "last_refreshed_at": last_refreshed_at,
        }

    cookies = _load_cookies_from_netscape(active_path)
    try:
        nav = _fetch_nav_info(cookies, timeout=timeout)
        return {
            "logged_in": bool(nav.get("is_login")),
            "uname": nav.get("uname") or "",
            "mid": nav.get("mid") or "",
            "vip_status": nav.get("vip_status") or 0,
            "vip_label": nav.get("vip_label") or "",
            "source": source,
            "cookie_file_exists": True,
            "updated_at": updated_at,
            "last_checked_at": last_checked_at,
            "last_refreshed_at": last_refreshed_at,
        }
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        return {
            "logged_in": False,
            "source": source,
            "cookie_file_exists": True,
            "updated_at": updated_at,
            "last_checked_at": last_checked_at,
            "last_refreshed_at": last_refreshed_at,
            "error": str(exc),
        }


def clear_bilibili_auth(credentials_dir: Path) -> bool:
    stop_qr_background_watcher()
    removed = False
    for path in (get_cookie_file_path(credentials_dir), get_auth_meta_path(credentials_dir)):
        if path.is_file():
            path.unlink(missing_ok=True)
            removed = True
    return removed


def stop_qr_background_watcher() -> None:
    with _QR_WATCH_LOCK:
        ev = _QR_WATCH_STATE.get("stop_event")
        if ev is not None:
            ev.set()
        _QR_WATCH_STATE["stop_event"] = None
        _QR_WATCH_STATE["qrcode_key"] = ""
        _QR_WATCH_STATE["status"] = None


def start_qr_background_watcher(
    qrcode_key: str,
    credentials_dir: Path,
    max_seconds: int = 190,
    interval: float = 2.0,
) -> None:
    """Keep polling qrcode_key on the server side so mobile PWA backgrounding never drops a login."""
    stop_event = threading.Event()
    with _QR_WATCH_LOCK:
        prev_ev = _QR_WATCH_STATE.get("stop_event")
        if prev_ev is not None:
            prev_ev.set()
        _QR_WATCH_STATE["qrcode_key"] = qrcode_key
        _QR_WATCH_STATE["stop_event"] = stop_event
        _QR_WATCH_STATE["status"] = {
            "state": "waiting",
            "code": 86101,
            "message": "请使用手机 B 站 App 扫描二维码",
        }

    def _watch() -> None:
        deadline = time.monotonic() + max_seconds
        while not stop_event.is_set() and time.monotonic() < deadline:
            try:
                res = poll_qr_login(qrcode_key=qrcode_key, credentials_dir=credentials_dir)
                with _QR_WATCH_LOCK:
                    if _QR_WATCH_STATE.get("qrcode_key") != qrcode_key:
                        return
                    _QR_WATCH_STATE["status"] = res
                st = res.get("state")
                if st == "confirmed":
                    acct = res.get("account") or {}
                    logger.info(
                        "bilibili QR login confirmed in background uname=%s mid=%s",
                        acct.get("uname") or "-",
                        acct.get("mid") or "-",
                    )
                    return
                if st in {"expired", "error"}:
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning("bilibili QR background poll error: %s", exc)
            stop_event.wait(interval)

    t = threading.Thread(target=_watch, name="bili-qr-watch", daemon=True)
    t.start()


def get_cached_qr_poll(qrcode_key: str, credentials_dir: Path) -> dict[str, Any]:
    """Return latest server-watched poll state (avoids duplicate upstream polls & race conditions)."""
    with _QR_WATCH_LOCK:
        if _QR_WATCH_STATE.get("qrcode_key") == qrcode_key and _QR_WATCH_STATE.get("status"):
            return dict(_QR_WATCH_STATE["status"])
    return poll_qr_login(qrcode_key=qrcode_key, credentials_dir=credentials_dir)


# ---------- Official Web Cookie Auto-Refresh (Daily 00:00 Inspection) ----------


def _build_correspond_path(timestamp_ms: int) -> str:
    pub_key = serialization.load_pem_public_key(BILIBILI_REFRESH_PUBLIC_KEY_PEM)
    plaintext = f"refresh_{timestamp_ms}".encode("utf-8")
    encrypted = pub_key.encrypt(
        plaintext,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return encrypted.hex()


def check_cookie_needs_refresh(
    cookies: dict[str, str],
    timeout: float = 10.0,
) -> tuple[bool, int]:
    """Ask Bilibili whether the current web cookie needs refresh."""
    csrf = cookies.get("bili_jct", "")
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    url = "https://passport.bilibili.com/x/passport-login/web/cookie/info?" + urllib.parse.urlencode(
        {"csrf": csrf}
    )
    req = urllib.request.Request(url, headers=_base_headers(cookie_header))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    if payload.get("code") != 0:
        raise RuntimeError(
            f"cookie/info 检查失败: code={payload.get('code')} msg={payload.get('message')}"
        )
    data = payload.get("data") or {}
    needs = bool(data.get("refresh"))
    ts = int(data.get("timestamp") or int(time.time() * 1000))
    return needs, ts


def _fetch_refresh_csrf(
    correspond_path: str,
    cookies: dict[str, str],
    timeout: float = 10.0,
) -> str:
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    url = f"https://www.bilibili.com/correspond/1/{correspond_path}"
    headers = _base_headers(cookie_header)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    headers["Accept-Encoding"] = "gzip, identity"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        html = raw.decode("utf-8", errors="replace")
    m = CORRESPOND_CSRF_RE.search(html)
    if not m:
        raise RuntimeError("未能从 B 站 correspond 页面解析出 refresh_csrf")
    return m.group(1).strip()


_ON_DEMAND_REFRESH_LOCK = threading.RLock()


def refresh_bilibili_cookies_if_needed(
    credentials_dir: Path,
    force: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Check managed QR cookie and perform official 4-step refresh when required."""
    with _ON_DEMAND_REFRESH_LOCK:
        return _refresh_bilibili_cookies_locked(
            credentials_dir=credentials_dir,
            force=force,
            timeout=timeout,
        )


def _refresh_bilibili_cookies_locked(
    credentials_dir: Path,
    force: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    cookie_path = get_cookie_file_path(credentials_dir)
    meta_path = get_auth_meta_path(credentials_dir)
    now_str = datetime.now().isoformat(timespec="seconds")

    if not cookie_path.is_file():
        return {"checked": False, "refreshed": False, "reason": "no_managed_cookie"}

    cookies = _load_cookies_from_netscape(cookie_path)
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        return {"checked": False, "refreshed": False, "reason": "incomplete_cookie"}

    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            meta = {}

    old_refresh_token = str(meta.get("refresh_token") or "").strip()

    needs_refresh, ts_ms = check_cookie_needs_refresh(cookies, timeout=timeout)
    meta["last_checked_at"] = now_str

    if not needs_refresh and not force:
        _write_private_file(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        return {
            "checked": True,
            "refreshed": False,
            "reason": "not_needed",
            "last_checked_at": now_str,
        }

    if not old_refresh_token:
        _write_private_file(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        return {
            "checked": True,
            "refreshed": False,
            "reason": "missing_refresh_token",
            "last_checked_at": now_str,
        }

    # Step 2: Generate CorrespondPath & fetch refresh_csrf
    correspond_path = _build_correspond_path(ts_ms)
    refresh_csrf = _fetch_refresh_csrf(correspond_path, cookies, timeout=timeout)

    # Step 3: POST /x/passport-login/web/cookie/refresh
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    old_cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    form_data = urllib.parse.urlencode(
        {
            "csrf": cookies["bili_jct"],
            "refresh_csrf": refresh_csrf,
            "source": "main_web",
            "refresh_token": old_refresh_token,
        }
    ).encode("utf-8")
    headers = _base_headers(old_cookie_hdr)
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(
        "https://passport.bilibili.com/x/passport-login/web/cookie/refresh",
        data=form_data,
        headers=headers,
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))

    if payload.get("code") != 0:
        raise RuntimeError(
            f"cookie/refresh 失败: code={payload.get('code')} msg={payload.get('message')}"
        )

    new_refresh_token = str((payload.get("data") or {}).get("refresh_token") or "").strip()
    fresh_cookies: dict[str, str] = {}
    for c in jar:
        if c.name and c.value is not None:
            fresh_cookies[c.name] = c.value

    if not fresh_cookies.get("SESSDATA") or not fresh_cookies.get("bili_jct"):
        raise RuntimeError("cookie/refresh 成功但响应未返回新 SESSDATA / bili_jct，已保留旧凭证避免会话失效")

    updated_cookies = dict(cookies)
    updated_cookies.update(fresh_cookies)

    _save_netscape_cookies(updated_cookies, cookie_path)
    meta["refresh_token"] = new_refresh_token or old_refresh_token
    meta["updated_at"] = now_str
    meta["last_refreshed_at"] = now_str
    _write_private_file(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    # Step 4: Confirm refresh so old refresh_token is invalidated cleanly
    try:
        new_cookie_hdr = "; ".join(f"{k}={v}" for k, v in updated_cookies.items() if k and v)
        confirm_data = urllib.parse.urlencode(
            {
                "csrf": updated_cookies["bili_jct"],
                "refresh_token": old_refresh_token,
            }
        ).encode("utf-8")
        confirm_headers = _base_headers(new_cookie_hdr)
        confirm_headers["Content-Type"] = "application/x-www-form-urlencoded"
        confirm_req = urllib.request.Request(
            "https://passport.bilibili.com/x/passport-login/web/confirm/refresh",
            data=confirm_data,
            headers=confirm_headers,
            method="POST",
        )
        with urllib.request.urlopen(confirm_req, timeout=timeout) as c_resp:
            c_payload = json.loads(c_resp.read().decode("utf-8", errors="replace"))
            if c_payload.get("code") != 0:
                logger.warning("confirm/refresh returned non-zero: %s", c_payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirm/refresh warning (new cookies already saved): %s", exc)

    return {
        "checked": True,
        "refreshed": True,
        "reason": "refreshed",
        "updated_at": now_str,
        "last_checked_at": now_str,
    }


def ensure_fresh_bilibili_cookies(
    credentials_dir: Path,
    min_interval_seconds: int = 86400,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """On-demand lazy refresh triggered only when the user actually runs a task.

    Checks Bilibili at most once per ``min_interval_seconds`` (default 24h).
    If the service sits idle, no background requests are made and cookies expire naturally.
    """
    cookie_path = get_cookie_file_path(credentials_dir)
    if not cookie_path.is_file():
        return {"checked": False, "refreshed": False, "reason": "no_managed_cookie"}

    with _ON_DEMAND_REFRESH_LOCK:
        meta_path = get_auth_meta_path(credentials_dir)
        if meta_path.is_file() and min_interval_seconds > 0:
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                last_checked = str(meta.get("last_checked_at") or "").strip()
                if last_checked:
                    elapsed = (datetime.now() - datetime.fromisoformat(last_checked)).total_seconds()
                    if 0 <= elapsed < min_interval_seconds:
                        return {
                            "checked": False,
                            "refreshed": False,
                            "reason": "throttled",
                            "last_checked_at": last_checked,
                        }
            except Exception:  # noqa: BLE001
                pass

        return refresh_bilibili_cookies_if_needed(credentials_dir=credentials_dir, timeout=timeout)

