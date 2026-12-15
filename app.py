#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, re, sys, json, time, random, ctypes, secrets, subprocess, datetime, urllib.parse, imaplib
import email as mail_lib
from email.header import decode_header
from email.utils import parsedate_to_datetime
import requests

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

BASE_URL = "https://panel.enzonic.com"
CLERK_URL = "https://clerk.enzonic.com"
CLERK_QS = "__clerk_api_version=2026-11-18&_clerk_js_version=6.50.1"

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL") or ""           # 邮箱必填，登录和通知使用
PASSWORD      = os.environ.get("PASSWORD") or ""        # 登录密码必填
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token
CLERK_CLIENT  = os.environ.get("CLERK_CLIENT") or ""    # Clerk __client cookie，可选；配置后免密码免验证码
GMAIL_APP_PASS = os.environ.get("GMAIL_APP_PASS") or "" # Gmail 应用专用密码，用于自动读取 Clerk 邮箱验证码
SECRETS_PAT   = os.environ.get("SECRETS_PAT") or ""     # 细粒度 PAT（Secrets 读写），用于自动回写新的 CLERK_CLIENT
ACCOUNT_SUFFIX = os.environ.get("ACCOUNT_SUFFIX") or "" # 矩阵后缀：空串或 _2，决定回写哪个 Secret

IS_PROXY     = os.environ.get("IS_PROXY", "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
HEADLESS     = os.environ.get("HEADLESS", "false").lower() == "true"

# 调试截图目录（浏览器登录每个关键步骤都会落盘一张，CI 里作为 artifact 上传）
DEBUG_DIR    = os.environ.get("DEBUG_DIR") or "debug"

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

# 通知里分隔线的长度
SEP = "-" * 39

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")


def log(msg):
    print(msg, flush=True)


def mask_email(value):
    if not value:
        return "（未配置）"
    if "@" in value:
        name, domain = value.split("@", 1)
        if len(name) > 4:
            return f"{name[:2]}****{name[-2:]}@{domain}"
        return f"{name}@{domain}"
    return value[:2] + "****"


def now_bj():
    return datetime.datetime.now(BJ_TZ)


def parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def fmt_dt(value):
    dt = parse_dt(value)
    if not dt:
        return "（未知）"
    return dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M")


def fmt_left(seconds):
    try:
        seconds = int(seconds)
    except Exception:
        return "（未知）"
    if seconds <= 0:
        return "已到期"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}天{hours}小时"
    if hours:
        return f"{hours}小时{minutes}分"
    return f"{max(1, minutes)}分"


def send_telegram(message):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={
            "chat_id": TG_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }, timeout=15)
        log("✅ Telegram 通知已发送")
    except Exception as exc:
        log(f"❌ Telegram 发送失败: {exc}")


def run_url():
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    run_id = os.environ.get("GITHUB_RUN_ID") or ""
    if repo and run_id:
        return f"https://github.com/{repo}/actions/runs/{run_id}"
    return ""


def build_message(infos, override_status=None):
    kinds = {i.get("kind") for i in infos}
    if override_status:
        status = override_status
    elif "failed" in kinds:
        status = "❌ 续期失败"
    elif "renewed" in kinds:
        status = "✅ 续期成功"
    elif kinds == {"exempt"}:
        status = "🎁 免签到，无需续期"
    else:
        status = "⏳ 未到续期时间"

    lines = ["🌵 Enzonic 续期通知", SEP, "", status, f"📮{EMAIL}"]
    for info in infos:
        lines.append(f"🖥 服务器: {info.get('name')} ({info.get('ident')})")
        lines.append(f"📝 详情: {info.get('detail')}")
    lines.append(f"🕐 执行时间: {now_bj().strftime('%Y-%m-%d %H:%M:%S')}")
    url = run_url()
    if url:
        lines.append(f"🔗 日志: {url}")
    lines += ["", SEP, "🐬Enzonic Host Auto Keep Alive~"]
    return "\n".join(lines)


def report(infos, status=None):
    text = build_message(infos, status)
    log("---------- 报告 ----------")
    log(text)
    log("--------------------------")
    send_telegram(text)


def current_ip():
    proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER} if IS_PROXY else None
    resp = requests.get("https://api.ipify.org", timeout=15, proxies=proxies)
    return resp.text.strip()


def update_github_secret(name, value):
    if not SECRETS_PAT:
        log("⚠️ 未配置 SECRETS_PAT，跳过回写 Secret")
        return False
    repo = os.environ.get("GITHUB_REPOSITORY") or "roci-west/enzonic-renew"
    headers = {
        "Authorization": f"Bearer {SECRETS_PAT}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        resp = requests.get(f"https://api.github.com/repos/{repo}/actions/secrets/public-key", headers=headers, timeout=20)
        if resp.status_code != 200:
            log(f"⚠️ 获取 GitHub 公钥失败 HTTP {resp.status_code}")
            return False
        info = resp.json()
        import base64
        from nacl import public
        pub = public.PublicKey(base64.b64decode(info["key"]))
        sealed = base64.b64encode(public.SealedBox(pub).encrypt(value.encode("utf-8"))).decode("ascii")
        resp = requests.put(
            f"https://api.github.com/repos/{repo}/actions/secrets/{name}",
            headers=headers,
            json={"encrypted_value": sealed, "key_id": info["key_id"]},
            timeout=20,
        )
        if resp.status_code in (200, 201, 204):
            log(f"✅ 已更新 Secret {name}")
            return True
        log(f"⚠️ 更新 Secret {name} 失败 HTTP {resp.status_code}: {resp.text[:160]}")
        return False
    except Exception as exc:
        log(f"⚠️ 更新 Secret {name} 异常: {exc}")
        return False


def _mail_text(msg):
    parts = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            parts.append(payload.decode(charset, errors="replace"))
        except Exception:
            parts.append(payload.decode("utf-8", errors="replace"))
    return "\n".join(parts)


def _mail_header(msg, name):
    raw = msg.get(name) or ""
    try:
        out = ""
        for chunk, enc in decode_header(raw):
            out += chunk.decode(enc or "utf-8", errors="replace") if isinstance(chunk, bytes) else chunk
        return out
    except Exception:
        return str(raw)


def fetch_clerk_code(since_ts, timeout=180):
    if not GMAIL_APP_PASS:
        log("❌ 未配置 GMAIL_APP_PASS，无法自动读取邮箱验证码")
        return ""
    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        try:
            box = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30)
            box.login(EMAIL, GMAIL_APP_PASS)
            box.select("INBOX", readonly=True)
            typ, data = box.search(None, "(UNSEEN)")
            ids = (data[0] or b"").split() if typ == "OK" else []
            for mid in reversed(ids[-15:]):
                typ, raw = box.fetch(mid, "(BODY.PEEK[])")
                if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                    continue
                msg = mail_lib.message_from_bytes(raw[0][1])
                try:
                    sent = parsedate_to_datetime(msg.get("Date")).timestamp()
                except Exception:
                    sent = 0
                if sent and sent < since_ts - 120:
                    continue
                subject = _mail_header(msg, "Subject")
                sender = _mail_header(msg, "From")
                body = _mail_text(msg)
                combined = f"{subject}\n{body}"
                if not re.search(r"clerk|enzonic|验证码|verification|verify|code", combined, re.I):
                    continue
                m = (re.search(r"(\d{6})\s*(?:is your verification code|为您的验证码|是您的验证码)", combined, re.I)
                     or re.search(r"(?:verification code|验证码)[^\d]{0,30}(\d{6})", combined, re.I)
                     or re.search(r"\b(\d{6})\b", combined))
                if not m:
                    continue
                try:
                    box.logout()
                except Exception:
                    pass
                log(f"📧 收到验证码邮件: from={sender[:60]} subject={subject[:60]}")
                return m.group(1)
            try:
                box.logout()
            except Exception:
                pass
            last_err = "未找到新验证码邮件"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(5)
    log(f"❌ 获取邮箱验证码超时: {last_err}")
    return ""


class PanelError(Exception):
    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


class Panel:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA,
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
        })
        if IS_PROXY:
            self.session.proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}

    def _sync_xsrf(self):
        token = self.session.cookies.get("XSRF-TOKEN")
        if token:
            self.session.headers["X-XSRF-TOKEN"] = urllib.parse.unquote(token)
        else:
            self.session.headers.pop("X-XSRF-TOKEN", None)

    def request(self, method, path, **kwargs):
        self._sync_xsrf()
        url = path if path.startswith("http") else BASE_URL + path
        resp = self.session.request(method, url, timeout=40, **kwargs)
        self._sync_xsrf()
        return resp

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, json_body=None, **kwargs):
        return self.request("POST", path, json=json_body, **kwargs)

    def apply_cookies(self, cookies):
        count = 0
        for item in cookies or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            domain = (item.get("domain") or "panel.enzonic.com").lstrip(".")
            self.session.cookies.set(item["name"], item.get("value", ""), domain=domain, path=item.get("path") or "/")
            count += 1
        log(f"🍪 已导入浏览器 cookie {count} 个")
        return count > 0

    def check_session(self):
        try:
            resp = self.get("/api/client?page=1&type=all")
        except Exception as exc:
            log(f"⚠️ 会话检查失败: {exc}")
            return False
        if resp.status_code != 200:
            log(f"ℹ️ 会话检查: HTTP {resp.status_code}")
            return False
        try:
            data = resp.json()
        except Exception:
            return False
        return isinstance(data, dict) and data.get("object") == "list"

    def login_clerk(self):
        if CLERK_CLIENT:
            if self.login_clerk_client():
                return True
            log("⚠️ 客户端凭证登录失败，回退账号密码登录")
        return self.login_clerk_password()

    def login_clerk_client(self):
        log("🔐 使用 Clerk 客户端凭证登录")
        clerk = self._clerk_session()
        clerk.cookies.set("__client", CLERK_CLIENT, domain="clerk.enzonic.com", path="/")

        try:
            resp = clerk.get(f"{CLERK_URL}/v1/client?{CLERK_QS}")
        except Exception as exc:
            log(f"❌ 读取 Clerk client 异常: {exc}")
            return False
        try:
            client = (resp.json() or {}).get("response") or {}
        except Exception:
            log(f"❌ 读取 Clerk client 返回非 JSON (HTTP {resp.status_code}): {resp.text[:160]}")
            return False

        if resp.status_code >= 400 or client.get("object") != "client":
            log(f"❌ Clerk 客户端凭证无效 (HTTP {resp.status_code})")
            return False

        sessions = client.get("sessions") or []
        active = [item for item in sessions if item.get("status") == "active"]
        sid = client.get("last_active_session_id") or ""
        if sid and not any(item.get("id") == sid for item in active):
            sid = ""
        if not sid:
            sid = active[0].get("id") if active else ""
        if not sid:
            log("❌ Clerk 客户端下没有活跃会话，凭证已失效，请重新导出 __client")
            return False

        session = next((item for item in active if item.get("id") == sid), {})
        user = session.get("user") or {}
        log(f"✅ 复用 Clerk 会话 {sid[:14]}...")

        token = self._clerk_token(clerk, sid)
        if not token:
            return False
        return self._clerk_exchange(sid, user, token)

    def login_clerk_password(self):
        log("🔐 使用 Clerk 账号密码登录")
        clerk = self._clerk_session()

        try:
            resp = clerk.post(
                f"{CLERK_URL}/v1/client/sign_ins?{CLERK_QS}",
                data={"identifier": EMAIL, "password": PASSWORD},
            )
        except Exception as exc:
            log(f"❌ Clerk 校验请求异常: {exc}")
            return False

        try:
            data = resp.json()
        except Exception:
            log(f"❌ Clerk 校验返回非 JSON (HTTP {resp.status_code}): {resp.text[:160]}")
            return False

        attempt = data.get("response") or {}
        status = attempt.get("status")
        sid = attempt.get("created_session_id")
        trust_resolved = False
        if resp.status_code < 400 and status == "needs_client_trust":
            sid = self._resolve_client_trust(clerk, attempt)
            if sid:
                status = "complete"
                trust_resolved = True
        if resp.status_code >= 400 or status != "complete" or not sid:
            detail = attempt.get("status") or data.get("errors") or data.get("message") or ""
            log(f"❌ Clerk 校验失败 (HTTP {resp.status_code}, status={status}): {str(detail)[:160]}")
            if status in ("needs_client_trust", "needs_second_factor", "needs_new_password"):
                log("ℹ️ 当前设备未受信任，需要邮箱验证码；请配置 CLERK_CLIENT 复用已信任设备")
            return False
        log("✅ 密码校验通过")

        user = {}
        try:
            touch = clerk.post(
                f"{CLERK_URL}/v1/client/sessions/{sid}/touch?{CLERK_QS}",
                data={"active_organization_id": "", "intent": "select_session"},
            )
            user = (touch.json().get("response") or {}).get("user") or {}
        except Exception as exc:
            log(f"⚠️ Clerk 会话激活异常: {exc}")

        token = self._clerk_token(clerk, sid)
        if not token:
            return False
        ok = self._clerk_exchange(sid, user, token)
        if ok:
            new_cookie = ""
            try:
                new_cookie = clerk.cookies.get("__client", domain="clerk.enzonic.com") or clerk.cookies.get("__client") or ""
            except Exception:
                new_cookie = ""
            secret_name = f"CLERK_CLIENT{ACCOUNT_SUFFIX}"
            if new_cookie and new_cookie != CLERK_CLIENT:
                log(f"🔐 已签发新的 __client 凭证 ({len(new_cookie)} 字符)，回写 {secret_name}")
                update_github_secret(secret_name, new_cookie)
            elif not new_cookie:
                log("⚠️ 未从会话中取到新的 __client 凭证")
        return ok

    def _resolve_client_trust(self, clerk, attempt):
        sia_id = attempt.get("id")
        if not sia_id:
            log("❌ 登录尝试缺少 id，无法继续设备信任验证")
            return ""
        sent_at = time.time()
        try:
            resp = clerk.post(
                f"{CLERK_URL}/v1/client/sign_ins/{sia_id}/prepare_second_factor?{CLERK_QS}",
                data={"strategy": "email_code"},
            )
        except Exception as exc:
            log(f"❌ 请求发送验证码异常: {exc}")
            return ""
        if resp.status_code >= 400:
            log(f"❌ 请求发送验证码失败 HTTP {resp.status_code}: {resp.text[:160]}")
            return ""
        log(f"📧 已请求发送验证码到 {mask_email(EMAIL)}，等待邮件...")

        code = fetch_clerk_code(sent_at)
        if not code:
            return ""

        try:
            resp = clerk.post(
                f"{CLERK_URL}/v1/client/sign_ins/{sia_id}/attempt_second_factor?{CLERK_QS}",
                data={"strategy": "email_code", "code": code},
            )
            data = resp.json()
        except Exception as exc:
            log(f"❌ 提交验证码异常: {exc}")
            return ""
        result = data.get("response") or {}
        if resp.status_code >= 400 or result.get("status") != "complete":
            detail = result.get("status") or data.get("errors") or data.get("message") or ""
            log(f"❌ 验证码校验失败 (HTTP {resp.status_code}, status={result.get('status')}): {str(detail)[:160]}")
            return ""
        log("✅ 设备信任验证通过")

        sid = result.get("created_session_id")
        if not sid:
            client = result.get("client") or {}
            sessions = [item for item in (client.get("sessions") or []) if item.get("status") == "active"]
            if sessions:
                sid = max(sessions, key=lambda x: x.get("last_active_at") or 0).get("id") or ""
        if not sid:
            log("❌ 设备信任通过但未获得会话 id")
            return ""
        return sid

    def _clerk_session(self):
        clerk = requests.Session()
        clerk.headers.update({
            "User-Agent": UA,
            "Accept": "application/json",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
        })
        if IS_PROXY:
            clerk.proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}
        return clerk

    def _clerk_token(self, clerk, sid):
        token = ""
        for url in (f"{CLERK_URL}/v1/client/sessions/{sid}/tokens?{CLERK_QS}",
                    f"{CLERK_URL}/v1/client/sessions/{sid}/tokens"):
            try:
                resp = clerk.post(url, data={})
                body = resp.json() if resp.content else {}
            except Exception as exc:
                log(f"⚠️ 获取 Clerk token 异常: {exc}")
                continue
            token = body.get("jwt") or (body.get("response") or {}).get("jwt") or ""
            if token:
                break
        if not token:
            log("❌ 未能获取 Clerk session token")
            return ""
        log("🎫 获取 Clerk token 成功")
        return token

    def _clerk_exchange(self, sid, user, token):
        payload = {
            "userId": user.get("id") or "",
            "sessionId": sid,
            "email": EMAIL,
            "firstName": user.get("first_name") or "",
            "lastName": user.get("last_name") or "",
            "username": user.get("username") or "",
            "token": token,
        }
        try:
            self.get("/sanctum/csrf-cookie")
            resp = self.post(
                "/auth/clerk", payload,
                headers={"X-Device-Fingerprint": "fp_" + secrets.token_hex(16)},
            )
        except Exception as exc:
            log(f"❌ /auth/clerk 请求异常: {exc}")
            return False

        try:
            body = resp.json()
        except Exception:
            log(f"❌ /auth/clerk 返回非 JSON (HTTP {resp.status_code}): {resp.text[:160]}")
            return False

        ok = bool(body.get("complete") or (body.get("data") or {}).get("complete"))
        if resp.status_code >= 400 or not ok:
            detail = body.get("message") or body.get("error") or body.get("errors") or ""
            log(f"❌ /auth/clerk 换取会话失败 (HTTP {resp.status_code}): {str(detail)[:160]}")
            return False
        log("✅ Clerk 登录成功")
        return True

    def login_classic(self):
        log("🔐 使用面板账号密码登录")
        try:
            self.get("/sanctum/csrf-cookie")
            resp = self.post("/auth/login", {"user": EMAIL, "password": PASSWORD})
        except Exception as exc:
            log(f"❌ 登录请求异常: {exc}")
            return False
        try:
            data = resp.json()
        except Exception:
            log(f"❌ 登录返回非 JSON (HTTP {resp.status_code}): {resp.text[:200]}")
            return False
        if resp.status_code >= 400:
            detail = ""
            errors = data.get("errors") if isinstance(data, dict) else None
            if isinstance(errors, list) and errors:
                detail = errors[0].get("detail") or errors[0].get("code") or ""
            detail = detail or (data.get("error") or data.get("message") or "")
            log(f"❌ 账号密码登录失败 (HTTP {resp.status_code}): {detail}")
            return False
        complete = data.get("complete", data.get("data", {}).get("complete")) if isinstance(data, dict) else False
        if not complete:
            log("⚠️ 登录未完成，可能需要 2FA 或改用 Clerk 登录")
            return False
        log("✅ 账号密码登录成功")
        return True

    def servers(self):
        items, page = [], 1
        while page <= 20:
            resp = self.get(f"/api/client?page={page}&type=all")
            if resp.status_code != 200:
                raise PanelError(f"获取服务器列表失败 HTTP {resp.status_code}", resp.status_code)
            data = resp.json()
            batch = data.get("data") or []
            items.extend(batch)
            meta = (data.get("meta") or {}).get("pagination") or {}
            total_pages = int(meta.get("total_pages") or 1)
            if page >= total_pages or not batch:
                break
            page += 1
        return [item.get("attributes", {}) for item in items]

    def bot_status(self, uuid):
        resp = self.get(f"/api/client/servers/{uuid}/bot")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise PanelError(f"读取续期状态失败 HTTP {resp.status_code}", resp.status_code)
        data = resp.json()
        return data if isinstance(data, dict) and data.get("object") == "discord_bot_status" else None

    def renew(self, uuid, token):
        resp = self.post(f"/api/client/servers/{uuid}/bot/renew", {"token": token})
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code >= 400:
            raise PanelError(
                (data or {}).get("error") or (data or {}).get("message") or f"HTTP {resp.status_code}",
                resp.status_code,
                data if isinstance(data, dict) else {},
            )
        return data if isinstance(data, dict) else {}


# ---------------- 浏览器兜底登录 (Clerk) ----------------

TURNSTILE_TOKEN_JS = """
try { if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

TS_COORDS_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    var el = document.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
var hit = findWidget(document) || boxFromTokenInput();
if (!hit) return null;
var hr = hit.getBoundingClientRect();
return {cx: Math.round(hr.x + 30), cy: Math.round(hr.y + hr.height / 2)};
"""


def js(sb, script, default=None, errors=None):
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as exc:
        if errors is not None:
            errors.append(f"execute_script: {type(exc).__name__}: {exc}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as exc2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(exc2).__name__}: {exc2}")
            return default


def turnstile_token(sb):
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def wait_turnstile_present(sb, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(sb, TURNSTILE_EXISTS_JS, False):
            return True
        time.sleep(1)
    return False


def shot(sb, tag):
    """保存调试截图；失败不影响主流程。"""
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        path = os.path.abspath(os.path.join(DEBUG_DIR, f"{tag}.png"))
        sb.driver.save_screenshot(path)
        log(f"📸 {tag}")
        return path
    except Exception as exc:
        log(f"⚠️ 截图失败({tag}): {type(exc).__name__}: {str(exc)[:120]}")
        return ""


def _activate_window():
    if os.name == "nt":
        return
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            result = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                                    capture_output=True, text=True, timeout=3)
            wids = [w for w in result.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]], timeout=3,
                               stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"], timeout=3,
                       stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _windows_mouse_click(x, y):
    try:
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.08)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
    except Exception:
        pass


def _xdotool_click(x, y):
    if os.name == "nt":
        _windows_mouse_click(x, y)
        return
    _activate_window()
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)], timeout=3,
                       stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        subprocess.run(["xdotool", "click", "1"], timeout=2, stderr=subprocess.DEVNULL)
    except Exception:
        os.system(f"xdotool mousemove {x} {y} click 1 2>/dev/null")


def click_turnstile(sb):
    coords = None
    deadline = time.time() + 8
    while time.time() < deadline:
        coords = js(sb, TS_COORDS_JS)
        if coords:
            break
        time.sleep(1)
    if coords:
        try:
            wi = js(sb, "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
                        " window.outerHeight + '|' + window.innerHeight;", "")
            parts = str(wi).split("|")
            sx, sy = int(parts[0] or 0), int(parts[1] or 0)
            bar = int(parts[2] or 800) - int(parts[3] or 768)
            ax, ay = int(coords["cx"]) + sx, int(coords["cy"]) + sy + bar
            log(f"🖱️ 底层点击 Turnstile ({ax}, {ay})")
            _xdotool_click(ax, ay)
            time.sleep(3)
            return True
        except Exception as exc:
            log(f"⚠️ 底层点击失败: {exc}")
    try:
        if hasattr(sb, "cdp") and hasattr(sb.cdp, "click_captcha"):
            log("🖱️ 兜底调用 cdp.click_captcha")
            sb.cdp.click_captcha()
            return True
    except Exception as exc:
        log(f"⚠️ click_captcha 出错: {exc}")
    return False


def solve_turnstile(sb, timeout=90, first_wait=8):
    if turnstile_token(sb):
        return True
    deadline = time.time() + timeout
    next_click = time.time() + first_wait
    clicks = 0
    while time.time() < deadline:
        if turnstile_token(sb):
            log("✅ Turnstile 已通过")
            return True
        if time.time() >= next_click:
            clicks += 1
            log(f"🖱️ 第 {clicks} 次点击 Turnstile")
            click_turnstile(sb)
            next_click = time.time() + 10 + random.uniform(0, 3)
        time.sleep(2)
    return bool(turnstile_token(sb))


FILL_PASS_JS = """
var el = document.querySelector('#password-field');
if (!el) return false;
var setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
setter.call(el, arguments[0]);
el.dispatchEvent(new Event('input', {bubbles: true}));
el.dispatchEvent(new Event('change', {bubbles: true}));
el.focus();
return el.value.length;
"""

BLUR_IDENTIFIER_JS = """
var el = document.querySelector('#identifier-field');
if (!el) return false;
el.blur();
return true;
"""

CLICK_CONTINUE_JS = """
var bs = document.querySelectorAll('button');
for (var i = 0; i < bs.length; i++) {
    var t = (bs[i].innerText || '').replace(/\\s+/g, ' ').trim();
    if (t === 'Continue') { bs[i].click(); return true; }
}
return false;
"""


def browser_login():
    from seleniumbase import SB

    log("🚀 启动浏览器...")
    kwargs = {"uc": True, "headless": HEADLESS, "locale_code": "en-US"}
    if IS_PROXY:
        kwargs["proxy"] = PROXY_SERVER

    with SB(**kwargs) as sb:
        try:
            log(f"🌐 访问 {BASE_URL}/auth/login")
            sb.open(f"{BASE_URL}/auth/login")
            sb.wait_for_ready_state_complete()
            sb.sleep(4)
            shot(sb, "01-login")

            if sb.is_element_present("#identifier-field"):
                log("📧 填写邮箱...")
                sb.type("#identifier-field", EMAIL)
                sb.sleep(1)
                shot(sb, "02-email")
                js(sb, BLUR_IDENTIFIER_JS, False)
                deadline = time.time() + 10
                while time.time() < deadline and not sb.is_element_present("#password-field"):
                    sb.sleep(1)
                if sb.is_element_present("#password-field"):
                    log("🔑 填写密码...")
                    shot(sb, "03-before-password")
                    if sb.is_element_visible("#password-field"):
                        sb.type("#password-field", PASSWORD)
                    else:
                        log("⚠️ 密码框不可见，改用 JS 注入")
                        try:
                            filled = sb.execute_script(FILL_PASS_JS, PASSWORD)
                            log(f"🖊️ JS 注入密码 {filled} 字符")
                        except Exception as exc:
                            log(f"⚠️ JS 注入密码失败: {exc}")
                    sb.sleep(1)
                    shot(sb, "03-password")
                else:
                    shot(sb, "03-no-password-field")
                sb.sleep(1)
                if wait_turnstile_present(sb, timeout=6):
                    if not solve_turnstile(sb):
                        log("⚠️ Turnstile 未通过，继续尝试提交")
                if not js(sb, CLICK_CONTINUE_JS, False):
                    try:
                        sb.click('button[type="submit"]', timeout=8)
                    except Exception:
                        sb.click('button:contains("Continue")', timeout=8)
                shot(sb, "04-submit")
            else:
                log("↪️ 切换到面板账号密码表单")
                sb.click('button:contains("panel username")', timeout=8)
                sb.sleep(2)
                shot(sb, "01-classic-form")
                sb.type("#user", EMAIL)
                sb.type("#password", PASSWORD)
                sb.click('button:contains("Sign in")', timeout=8)
                shot(sb, "04-classic-submit")

            deadline = time.time() + 120
            next_shot = time.time() + 15
            shots = 0
            while time.time() < deadline:
                if wait_turnstile_present(sb, timeout=2):
                    solve_turnstile(sb, timeout=45)
                url = sb.get_current_url() or ""
                if "/auth/" not in url and "panel.enzonic.com" in url:
                    break
                if sb.is_element_present("text:Invalid") or sb.is_element_present("text:incorrect"):
                    break
                if shots < 6 and time.time() >= next_shot:
                    shots += 1
                    shot(sb, f"05-wait-{shots}")
                    next_shot = time.time() + 15
                sb.sleep(3)

            sb.sleep(2)
            shot(sb, "06-final")
            cookies = sb.driver.get_cookies() or []
            log(f"🍪 浏览器登录结束，URL: {sb.get_current_url()}")
            return cookies
        except Exception as exc:
            log(f"❌ 浏览器登录异常: {type(exc).__name__}: {str(exc)[:200]}")
            shot(sb, "99-error")
            return []


# ---------------- 主流程 ----------------

def renew_one(panel, server):
    uuid = server.get("uuid")
    name = server.get("name") or server.get("identifier") or uuid
    ident = server.get("identifier") or (uuid or "")[:8]
    info = {"name": name, "ident": ident, "kind": "skipped", "detail": ""}

    status = panel.bot_status(uuid)
    if status is None:
        info["detail"] = "非免费应用，跳过"
        return info, False

    renewal = status.get("renewal") or {}
    state = renewal.get("state")
    before = renewal.get("expires_at")

    if state == "exempt":
        log(f"♾ {name}: 免签，无需续期")
        info.update(kind="exempt", detail="该服务器为免签到状态，无需续期")
        return info, False

    if not renewal.get("can_renew"):
        log(f"⏳ {name}: 冷却中，下次 {fmt_dt(renewal.get('next_renew_at'))}")
        detail = f"到期 {fmt_dt(before)}"
        left = renewal.get("seconds_left")
        if left is not None:
            detail += f"（剩余 {fmt_left(left)}）"
        detail += f"，下次可续期 {fmt_dt(renewal.get('next_renew_at'))}"
        info.update(kind="skipped", detail=detail)
        return info, False

    token = renewal.get("renew_token")
    if not token:
        for _ in range(3):
            time.sleep(3)
            status = panel.bot_status(uuid) or {}
            renewal = status.get("renewal") or {}
            token = renewal.get("renew_token")
            if token:
                break
    if not token:
        log(f"❌ {name}: 未拿到 renew_token")
        info.update(kind="failed", detail="可续期但未拿到 renew_token")
        return info, True

    dwell = int(renewal.get("min_dwell_seconds") or 3) + 2
    log(f"⏳ {name}: 等待 {dwell}s 后提交续期")
    time.sleep(dwell)

    try:
        result = panel.renew(uuid, token)
    except PanelError as exc:
        reason = exc.payload.get("reason")
        if reason == "cooldown":
            detail = f"到期 {fmt_dt(before)}，下次可续期 {fmt_dt(exc.payload.get('next_renew_at'))}"
            info.update(kind="skipped", detail=detail)
            return info, False
        if reason == "api_key_not_allowed":
            info.update(kind="failed", detail="该会话不允许 API 续期，请用浏览器登录")
            return info, True
        info.update(kind="failed", detail=f"续期失败 - {exc}")
        return info, True

    after = result.get("expires_at")
    next_at = result.get("next_renew_at")
    try:
        fresh = panel.bot_status(uuid) or {}
        fresh_renewal = fresh.get("renewal") or {}
        after = fresh_renewal.get("expires_at") or after
        next_at = fresh_renewal.get("next_renew_at") or next_at
        left = fresh_renewal.get("seconds_left")
    except Exception:
        left = None

    log(f"✅ {name}: 续期成功 {fmt_dt(before)} → {fmt_dt(after)}")
    detail = f"已延长 7 天，到期 {fmt_dt(after)}"
    if left is not None:
        detail += f"（剩余 {fmt_left(left)}）"
    info.update(kind="renewed", detail=detail)
    return info, False


def main():
    log("#" * 25)
    log("   Enzonic 自动续期")
    log("#" * 25)

    if not EMAIL:
        log("ℹ️ 未配置 EMAIL, 脚本终止。")
        sys.exit(1)

    if not (PASSWORD or CLERK_CLIENT):
        log("ℹ️ 未配置 PASSWORD 或 CLERK_CLIENT, 脚本终止。")
        sys.exit(1)

    if IS_PROXY:
        log(f"🔗 挂载代理: {PROXY_SERVER}")
    else:
        log("🍭 未使用代理，直连访问")

    try:
        log(f"📍 当前出口IP: {current_ip()}")
    except Exception as exc:
        log(f"⚠️ 获取出口 IP 失败: {exc}")

    panel = Panel()

    logged_in = panel.check_session()

    if not logged_in:
        if panel.login_clerk():
            logged_in = panel.check_session()

    if not logged_in:
        if panel.login_classic():
            logged_in = panel.check_session()

    if not logged_in:
        cookies = browser_login()
        if cookies:
            panel.apply_cookies(cookies)
            logged_in = panel.check_session()

    if not logged_in:
        log("❌ 登录失败")
        report([{"name": "-", "ident": "-", "kind": "failed", "detail": "登录失败，请检查账号密码"}], "❌ 续期失败")
        sys.exit(1)

    log("✅ 已登录 Enzonic 面板")

    try:
        servers = panel.servers()
    except Exception as exc:
        log(f"❌ 获取服务器列表失败: {exc}")
        report([{"name": "-", "ident": "-", "kind": "failed", "detail": f"获取服务器列表失败: {exc}"}], "❌ 续期失败")
        sys.exit(1)

    targets = []
    for server in servers:
        bot = server.get("discord_bot") or {}
        if not bot.get("renewal"):
            continue
        targets.append(server)

    log(f"🔎 共 {len(servers)} 台服务器，其中 {len(targets)} 台需要续期检查")

    if not targets:
        report([{"name": "-", "ident": "-", "kind": "skipped", "detail": "未找到可续期的免费应用"}], "⏳ 未到续期时间")
        return

    infos, failed = [], False
    for server in targets:
        try:
            info, is_fail = renew_one(panel, server)
        except Exception as exc:
            name = server.get("name") or server.get("uuid")
            info, is_fail = {
                "name": name,
                "ident": server.get("identifier") or "",
                "kind": "failed",
                "detail": f"{type(exc).__name__}: {str(exc)[:150]}",
            }, True
        infos.append(info)
        failed = failed or is_fail

    report(infos)
    log("🏁 脚本执行完毕")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
