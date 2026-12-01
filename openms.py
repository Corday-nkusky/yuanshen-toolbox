"""开源扫雷网（openms.top）上传客户端。

纯逻辑模块：不 import tkinter，可单独测试。

站点是 MIT 开源（github.com/eee555/saolei_website），接口经源码 + 实测双向确认：

    取验证码   GET  /userprofile/refresh_captcha/      -> {"hashkey": ...}
    验证码图   GET  /userprofile/captcha/image/<key>/  -> 100x30 PNG
    登录       POST /userprofile/login/                -> Set-Cookie: session_id
    登录态     GET  /api/common/loginauto              -> {"user": {...} | null}
    我的录像   GET  /api/userprofile/videolist?user_id=N
                -> 只有 id / player / upload_time / state / ongoing_tournament
    录像明细   GET  /api/video/staticdetailbatch?ids=...  -> timems / bv / file_size / identifier
    我的标识   GET  /api/userprofile/identifier?user_id=N
    我的 PB    GET  /api/speedranking/pb/player/N      -> 全PB / NF PB 一次取回
    我的 Top5  GET  /api/speedranking/top/player/N     -> 18 个前端 Top5 小榜
    上传       POST /api/common/uploadvideo            （**没有尾斜杠**）

2026-11 站点把上传从 Django 视图（`POST /common/uploadvideo/`）迁到 django-ninja
（`POST /api/common/uploadvideo`），旧路径已 404。连带三个变化：

- 表单只剩 `file`；`skipTournamentCheck` 服务端用 `data={}` 组表单，等于不读了。
- 未登录不再返回 403，而是 **500 + HTML**（`login_required_error` 本身返 403，
  说明 500 来自更外层的 `banned_blocked` 访问 AnonymousUser.is_banned）。所以
  5xx 不能一律当「临时故障」重试，必须先用 `loginauto` 确认登录态还在不在。
- 新增准入闸门：实名 **或** 玩家认证满足其一才解析文件，否则
  `{"object":"userprofile","category":"identity_access_required"}`。
- 解析失败不再一律走 200：解析子进程超时、退出码非零、结果文件坏了，现在都是
  **500**（body 仍是 JSON `{"object":"rust","category":"panic"}`）。所以看到 5xx
  得先看 body 再决定是「这条录像坏了」还是「站点挂了」。

2026-10 站点改版：`videolist` 原本每条录像都带 timems / bv / file_size（去重三元组），
改版后收窄成纯元信息，明细字段拆到 `staticdetailbatch`（单次最多 100 个 ID，5 次/秒）。
所以「判断网站是否已有这条录像」现在要两步：先取 ID 列表，再批量取明细。

登录只在「登录那一刻」需要验证码；之后靠 session_id Cookie 维持，站点支持
最长 90 天且每次请求续期（SESSION_SAVE_EVERY_REQUEST）。所以长期免登录的正解是
**保存 Cookie**，密码只用于自动填表（存 DPAPI 密文）。
"""

import base64
import ctypes
import hashlib
import http.cookiejar
import json
import logging
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import lru_cache

BASE = "https://openms.top"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) yuanshen-toolbox/0.11 Safari/537.36")
# 和 diag.setup() 用的是同一个 logger，所以换路这类事会直接进 app.log
_LOG = logging.getLogger("ms_pb")

# /api/video/staticdetailbatch 的硬限制：实测传 101 个 ID 直接返回
# 400 {"detail": "Expected 1 to 100 positive video IDs."}，所以必须自己切片。
DETAIL_MAX_IDS = 100
DETAIL_GAP = 0.25            # 站点限流 5 次/秒，串行留 0.25 s 间隔

import paths


def store_path():
    """凭据文件位置：默认在 exe 旁边的数据目录，方便用户一键删除。"""
    return paths.store_path()

# 站点 state 码
STATE_CN = {
    "c": "已通过",
    "a": "待审核",
    "b": "已冻结",
    "d": "标识不符",
    "e": "外部审核",
}

# 上传失败原因（object/obj + category 组合）
REASON_CN = {
    ("file", "collision"): "网站已有同一录像",
    ("file", "incomplete"): "未完成局",
    ("file", "type"): "格式不支持",
    ("file", "level"): "级别异常",
    ("file", "review"): "审核码异常",
    ("file", "size"): "文件过大",
    ("identifier", "verify"): "标识含违规词",
    ("rust", "panic"): "录像解析崩溃",
    ("baidu", "unknown"): "标识审查服务异常",
    ("baidu", "fileNotFound"): "标识审查服务异常",
    ("baidu", "jsonDecode"): "标识审查服务异常",
    ("userprofile", "realname_required"): "账号未实名",
    ("userprofile", "identity_access_required"): "未满足上传准入（需实名或玩家认证）",
    ("userprofile", "banned"): "账号被封禁",
}


class OmsError(Exception):
    def __init__(self, msg, status=None, payload=None, kind=None):
        super().__init__(msg)
        self.status = status
        self.payload = payload or {}
        # 网络层失败的性质（HTTP 状态错误不带）：
        #   "conn"    根本没连上（拒绝连接 / DNS 失败）—— 请求确定没发出去，换路重试安全
        #   "timeout" 连上了但没等到回应 —— 站点可能已经收到，POST 不能盲目重发
        #   "other"   其它 OSError
        self.kind = kind


# ---------------------------------------------------------------- DPAPI
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob_in(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))), buf


def dpapi_encrypt(text):
    """用 Windows DPAPI 加密（绑定当前用户 + 本机，换机器解不开）。"""
    raw = text.encode("utf-8")
    blob, _keep = _blob_in(raw)
    out = _Blob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob), "ms-pb-viewer", None, None, None, 0x1, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI 加密失败")
    try:
        return base64.b64encode(ctypes.string_at(out.pbData, out.cbData)).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def dpapi_decrypt(b64):
    raw = base64.b64decode(b64)
    blob, _keep = _blob_in(raw)
    out = _Blob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob), None, None, None, None, 0x1, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI 解密失败")
    try:
        return ctypes.string_at(out.pbData, out.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


# ---------------------------------------------------------------- 本地存储
class Store:
    """<数据目录>\\openms.json（默认在 exe 旁边的 YuanshenToolbox-data\\）

    只落三样东西：用户名、DPAPI 密文密码、DPAPI 密文 session_id。
    没有明文凭据；密文拷到别的电脑也解不开。
    """

    def __init__(self, path=None):
        self.path = path or store_path()
        self.data = self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def save(self):
        # 先写临时文件再原子替换：直接截断原文件的话，写一半断电 / 抛错
        # 会把凭据毁成半截 json，load 得 {} 后再 save 就永久丢了。
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as exc:
            _LOG.warning("登录态写盘失败 %s：%s", self.path, exc)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # --- 字段访问 ---
    def username(self):
        return self.data.get("username") or ""

    def password(self):
        enc = self.data.get("pass_enc")
        if not enc:
            return ""
        try:
            return dpapi_decrypt(enc)
        except Exception:
            return ""

    def session(self):
        enc = self.data.get("session_enc")
        if not enc:
            return ""
        try:
            return dpapi_decrypt(enc)
        except Exception:
            return ""

    def set_credentials(self, username, password):
        self.data["username"] = username or ""
        if password:
            try:
                self.data["pass_enc"] = dpapi_encrypt(password)
            except Exception:
                self.data.pop("pass_enc", None)
        self.save()

    def set_session(self, session_id, days=90):
        if session_id:
            try:
                self.data["session_enc"] = dpapi_encrypt(session_id)
            except Exception:
                self.data.pop("session_enc", None)
        else:
            self.data.pop("session_enc", None)
        self.data["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.data["expiry_days"] = days
        self.save()

    def clear_session(self):
        self.data.pop("session_enc", None)
        self.save()

    def clear_all(self):
        self.data = {}
        self.save()


# ---------------------------------------------------------------- 工具
def _ca_bundles():
    """按优先级找 CA 包：随程序打包的 → 程序目录 → 解释器自带 certifi。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [
        os.path.join(getattr(sys, "_MEIPASS", here), "cacert.pem"),
        os.path.join(os.path.dirname(sys.executable), "cacert.pem"),
        os.path.join(here, "cacert.pem"),
    ]
    try:
        import certifi
        cands.append(certifi.where())
    except Exception:
        pass
    return [p for p in cands if p and os.path.isfile(p)]


def make_ssl_context():
    """内置 CA 包优先。

    本机实测踩坑：Windows 根证书库里有一张已过期的交叉签证书，OpenSSL 会选中它，
    导致连 openms.top 报 "certificate has expired"（而系统浏览器/curl 都正常）。
    带一份 certifi 的 cacert.pem 就把这个问题绕开了，且不依赖用户机器的信任库状态。
    """
    for path in _ca_bundles():
        try:
            return ssl.create_default_context(cafile=path), path
        except Exception:
            continue
    return ssl.create_default_context(), "system"


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None


def _multipart(fields, files):
    """手搓 multipart：不引入 requests，只依赖标准库。"""
    boundary = "----msPbViewer" + uuid.uuid4().hex
    out = bytearray()
    for k, v in (fields or {}).items():
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode()
        out += str(v).encode() + b"\r\n"
    for k, (fname, content) in (files or {}).items():
        safe = str(fname).replace('"', "").replace("\r", "").replace("\n", "")
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                % (k, safe)).encode("utf-8")
        out += b"Content-Type: application/octet-stream\r\n\r\n"
        out += content + b"\r\n"
    out += ("--%s--\r\n" % boundary).encode()
    return bytes(out), "multipart/form-data; boundary=%s" % boundary


def video_key(timems, bv, file_size):
    """仅用于筛选可能相同的录像。确认同一文件需要其内容摘要。"""
    try:
        return (int(timems), int(bv), int(file_size))
    except (TypeError, ValueError):
        return None


def game_key(game):
    """本地完成局 -> 去重键。"""
    try:
        size = os.path.getsize(game["path"])
    except OSError:
        return None
    # 优先用录像里读出的整数毫秒；退回 round(秒×1000) 会和站点差 ±1 ms
    tms = game.get("timems")
    if tms is None:
        tms = round(float(game["time"]) * 1000)
    return video_key(tms, game["bv"], size)


def server_key(video):
    return video_key(video.get("timems"), video.get("bv"), video.get("file_size"))


# ---------------------------------------------------------------- 客户端
@lru_cache(maxsize=32768)
def _file_hash(path, size, mtime_ns):
    with open(path, "rb") as fh:
        digest = hashlib.sha256()
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
        return digest.hexdigest()[:24]


def file_hash(path):
    try:
        st = os.stat(path)
        return _file_hash(path, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


class UploadIndex:
    """元数据用于挑候选，内容摘要和当前账号仍可见的录像 ID 用于确认。"""

    def __init__(self, videos, receipts, synced):
        self.candidates = {}
        self.confirmed = {}
        self.local = {}
        self.keys = set()
        by_id = {}
        for v in videos:
            key = server_key(v)
            if key:
                self.candidates.setdefault(key, []).append(v)
            if v.get("id"):
                by_id[v["id"]] = v
            if v.get("original_hash"):
                self.confirmed[v["original_hash"]] = v
                self.keys.add(key)
        for digest, receipt in receipts.items():
            if not isinstance(receipt, dict):
                continue
            metadata = receipt.get("metadata")
            if not isinstance(metadata, (list, tuple)) or len(metadata) != 3:
                continue
            v = by_id.get(receipt.get("vid"))
            if v is not None:
                self.confirmed[digest] = v
            elif not synced:
                self.local[digest] = receipt
            else:
                continue
            self.keys.add(video_key(*metadata))

    def lookup(self, game):
        key = game_key(game)
        if key not in self.keys:
            return None, None, key in self.candidates
        digest = file_hash(game["path"])
        return self.confirmed.get(digest), self.local.get(digest), key in self.candidates


class Client:
    def __init__(self, base=BASE, timeout=30, store=None, proxy="auto"):
        """proxy 决定走不走系统代理（注册表 / 环境变量里那个）：

        "auto"（默认）  先直连，连不上再走系统代理，并记住哪条通 —— 本机实测
                        代理开着时直连 0.15 s、走代理 0.21 s，何况 Clash 这类软件
                        关掉或重启时空有代理配置，请求会直接 WinError 10061。
        None / True     只用系统代理（老行为）
        False           只直连
        """
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.store = store if store is not None else Store()
        self.jar = http.cookiejar.CookieJar()
        self.ssl_ctx, self.ca_source = make_ssl_context()
        self.proxy_mode = proxy
        self.route = None               # 最近一次成功的路线："direct" / "system"
        self.route_note = ""            # 换路过一次就记一句，供日志
        self._openers = {}
        self.opener = self._opener(self._routes()[0])
        self.user = None
        sid = self.store.session()
        if sid:
            self.set_session_cookie(sid)

    # --- 路线（直连 / 系统代理） ---
    def _routes(self):
        mode = self.proxy_mode
        if mode == "auto":
            return ("system", "direct") if self.route == "system" \
                else ("direct", "system")
        if mode is False:
            return ("direct",)
        return ("system",)

    def _opener(self, route):
        op = self._openers.get(route)
        if op is not None:
            return op
        handlers = [urllib.request.HTTPCookieProcessor(self.jar),
                    urllib.request.HTTPSHandler(context=self.ssl_ctx)]
        if route == "direct":
            handlers.insert(0, urllib.request.ProxyHandler({}))
        op = urllib.request.build_opener(*handlers)
        self._openers[route] = op
        return op

    # --- Cookie ---
    def set_session_cookie(self, value):
        c = http.cookiejar.Cookie(
            version=0, name="session_id", value=value, port=None, port_specified=False,
            domain="openms.top", domain_specified=True, domain_initial_dot=False,
            path="/", path_specified=True, secure=True, expires=None, discard=False,
            comment=None, comment_url=None, rest={}, rfc2109=False)
        self.jar.set_cookie(c)

    def session_id(self):
        for c in self.jar:
            if c.name == "session_id":
                return c.value
        return ""

    def has_session(self):
        return bool(self.session_id())

    # --- 底层请求 ---
    @staticmethod
    def _classify(reason):
        """给网络层失败分个性质，决定能不能换条路重来。"""
        if isinstance(reason, urllib.error.URLError):
            reason = getattr(reason, "reason", reason)
        if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
            return "conn"
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(reason, OSError):
            # 10061 连接被拒（Windows 上代理没开就是这个）、
            # 10051 网络不可达 / 10065 主机不可达：请求确定没发出，可以换路
            if getattr(reason, "errno", None) in (10061, 10051, 10065):
                return "conn"
            if "积极拒绝" in str(reason):
                return "conn"
            return "other"
        return "other"

    def _open(self, route, req, timeout):
        """按指定路线发一次；HTTP 错误照常返回，网络层失败抛 OmsError。"""
        op = self._opener(route)
        try:
            with op.open(req, timeout=timeout or self.timeout) as r:
                self._adopt(route)
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            # 站点答了话就说明这条路是通的，照样记下来
            self._adopt(route)
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, dict(e.headers or {}), body
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise OmsError("网络错误：%s" % (reason,),
                           kind=self._classify(reason)) from e

    def _adopt(self, route):
        """记住这条路通：下次从它开始，省掉每次先撞一遍死路。"""
        self.route = route
        self.opener = self._opener(route)

    def _notice(self, route):
        self.route_note = "网站请求改走%s" % (
            "系统代理" if route == "system" else "直连")
        _LOG.info("%s（另一条连不上）", self.route_note)

    def request(self, path, data=None, method=None, ctype=None, timeout=None):
        url = path if path.startswith("http") else self.base + path
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("User-Agent", UA)
        req.add_header("Referer", self.base + "/")
        req.add_header("Accept", "*/*")
        if ctype:
            req.add_header("Content-Type", ctype)
        routes = self._routes()
        for i, route in enumerate(routes):
            try:
                got = self._open(route, req, timeout)
            except OmsError as e:
                next_route = routes[i + 1] if i + 1 < len(routes) else None
                # 换路只在「请求确定没发出去」时安全；POST 超时可能站点已经收下了，
                # 换条路重发就是重复上传，宁可直接报错（上传自己有退避重试）
                retriable = e.kind == "conn" or (
                    e.kind == "timeout" and (method or "GET") == "GET")
                if next_route is None or not retriable:
                    raise
                _LOG.info("网站请求走%s失败：%s，改试%s", route, e,
                          "系统代理" if next_route == "system" else "直连")
                continue
            if i:
                self._notice(route)     # 第一条路不通才有 i > 0
            return got
        raise OmsError("网络错误：没有可用的连接方式", kind="conn")

    def get_json(self, path, timeout=None):
        status, _h, raw = self.request(path, timeout=timeout)
        return status, _json(raw)

    # --- 登录链 ---
    CAPTCHA_TRIES = 3

    def refresh_captcha(self):
        """返回 {"hashkey": str, "png": bytes}。

        站点后端偶尔会在几秒内抽风（网关 502 / 上游超时），这类错多半自己会好，
        重取一次就正常。以前只发一次请求，赶上这一下就把登录窗卡在「加载失败」，
        所以这里按 0.6s、1.2s 退避重取三次；还是不行才算真的连不上。
        """
        for attempt in range(1, self.CAPTCHA_TRIES + 1):
            try:
                return self._fetch_captcha()
            except OmsError as e:
                _LOG.info("取验证码第 %d 次失败（HTTP %s）：%s",
                          attempt, e.status, e)
                # 只有「站点一时没答上来」值得重试：网络层失败、5xx、429。
                # 4xx 是请求本身不对，重发也是同样的结果。
                transient = e.kind is not None or (e.status or 0) >= 500 \
                    or e.status == 429
                if not transient or attempt == self.CAPTCHA_TRIES:
                    raise
                time.sleep(0.6 * attempt)
        raise OmsError("网站暂时没能响应")

    def _fetch_captcha(self):
        status, p = self.get_json("/userprofile/refresh_captcha/")
        hk = p.get("hashkey") if isinstance(p, dict) and status == 200 else None
        if not hk:
            _LOG.info("取验证码：HTTP %s，返回 %r", status, p)
            raise OmsError("网站暂时没能响应", status, p)
        status, _h, png = self.request("/userprofile/captcha/image/%s/" % hk)
        if not png:
            _LOG.info("验证码图片为空：HTTP %s", status)
            raise OmsError("网站暂时没能响应", status)
        return {"hashkey": hk, "png": png}

    def login(self, username, password, captcha, hashkey, days=90):
        """返回 (ok, payload)。失败时验证码已被消费，须重新取。"""
        body = urllib.parse.urlencode({
            "username": (username or "").strip(),
            "password": password or "",
            "captcha": (captcha or "").strip(),
            "hashkey": hashkey,
            "set_expiry": int(days),
        }).encode()
        status, hdrs, raw = self.request(
            "/userprofile/login/", data=body, method="POST",
            ctype="application/x-www-form-urlencoded")
        p = _json(raw) or {}
        if p.get("type") == "success":
            self.user = p.get("user") or {}
            self.store.set_session(self.session_id(), days)
            self.store.set_credentials(username, password)
            return True, p
        if not p:
            p = {"type": "error", "object": "login",
                 "category": "http_%s" % status}
        return False, p

    def whoami(self):
        """登录态校验。匿名时返回 None（站点返回 {"user": null}）。

        网络失败**不再**吞成 None：那样一次抖动就会被当成「未登录」，界面把网站
        记录清空、还提示去登录。现在抛给调用方，让它报「连不上」而不是「没登录」。
        """
        status, p = self.get_json("/api/common/loginauto")
        if (status != 200 or not isinstance(p, dict) or "user" not in p
                or (p["user"] is not None and not isinstance(p["user"], dict))):
            raise OmsError("读取登录状态失败（HTTP %s）" % status, status, p)
        self.user = p["user"]
        return self.user

    def logout(self):
        try:
            self.request("/userprofile/logout/")
        except Exception:
            pass
        self.jar.clear()
        self.user = None
        self.store.clear_session()

    # --- 数据 ---
    def videos(self, user_id, progress=None, cache=None):
        """我的录像，每条都补齐去重三元组（timems / bv / file_size）。

        站点改版（2026-10）前，`videolist` 一次就能拿到完整明细；现在它只返回
        id / player / upload_time / state / ongoing_tournament，去重字段必须再走
        `staticdetailbatch` 批量取。少了这一步，「网站是否已有这条录像」永远判否。

        `progress(done, total)` 逐批回调，供界面显示读取进度；列表本身没到之前
        报不出总数，所以只在明细阶段回调。`cache` 见 `static_details`。
        """
        status, p = self.get_json_retry(
            "/api/userprofile/videolist?user_id=%d" % int(user_id))
        if status == 200 and isinstance(p, list):
            return self.attach_static_details(p, progress=progress, cache=cache)
        raise OmsError("读取网站录像失败（HTTP %s）" % status, status, p)

    def get_json_retry(self, path, retries=3, timeout=None):
        """429 / 5xx / 网络错误重试；400、403 这类语义错误不重试。"""
        attempt = 0
        while True:
            attempt += 1
            try:
                status, p = self.get_json(path, timeout=timeout)
            except OmsError:
                if attempt > retries:
                    raise
                time.sleep(1.0 * attempt)
                continue
            if status in (429, 500, 502, 503, 504) and attempt <= retries:
                time.sleep(1.0 * attempt)      # 限流按秒计，退避 1s / 2s / 3s
                continue
            return status, p

    def static_details(self, ids, progress=None, cache=None):
        """按录像 ID 批量取解析字段，返回 {id: {...}}。

        读不到的 ID 不会出现在结果里（未公开、已删除、无权限），调用方按
        「没有解析数据」处理即可，不能当成空记录写入。

        `progress(done, total)` 每批回调一次，参数是「已知明细的 ID 数 / 总 ID 数」
        （命中缓存的先算已读，界面上一开始就不会是 0）。回调只做通知，异常吞掉 ——
        界面出错不能把数据读取拖死。

        `cache` 传 cache 模块（或同接口对象）时按 ID 复用明细：一条录像的解析字段
        上传后不再变化，所以只对没见过的 ID 发请求。2100 条实测 21 批 11 秒，
        第二次起是 0 批。**「有哪些录像」始终来自每次重拉的 videolist**，缓存里
        多出来的 ID 不会被当成「网站上还留着这条」。
        """
        uniq, seen = [], set()
        for i in ids or []:
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if i > 0 and i not in seen:
                seen.add(i)
                uniq.append(i)

        total = len(uniq)
        out, miss = {}, list(uniq)
        if cache is not None:
            try:
                out = cache.site_detail_get(uniq) or {}
                miss = [i for i in uniq if i not in out]
            except Exception:                        # noqa: BLE001
                out, miss = {}, list(uniq)

        def _tick(done):
            if progress is None:
                return
            try:
                progress(done, total)
            except Exception:                        # noqa: BLE001
                pass

        _tick(total - len(miss))
        done = total - len(miss)
        for start in range(0, len(miss), DETAIL_MAX_IDS):
            chunk = miss[start:start + DETAIL_MAX_IDS]
            if start:
                time.sleep(DETAIL_GAP)
            status, p = self.get_json_retry(
                "/api/video/staticdetailbatch?ids=%s"
                % ",".join(str(i) for i in chunk))
            if status != 200 or not isinstance(p, list):
                raise OmsError("读取网站录像明细失败（HTTP %s）" % status, status, p)
            got = {}
            for row in p:
                if isinstance(row, dict) and row.get("id") is not None:
                    got[int(row["id"])] = row
            out.update(got)
            if cache is not None and got:
                try:
                    cache.site_detail_put(got)
                except Exception:                    # noqa: BLE001
                    pass
            done += len(chunk)
            _tick(min(done, total))
        return out

    def attach_static_details(self, rows, progress=None, cache=None):
        """给 videolist 的元信息补上解析字段，返回新的列表。

        `state` 一律以 videolist 为准（staticdetailbatch 不返回 state）；
        解析字段只补不覆盖空值，可空指标保持 None，不替站点改成 0。
        """
        rows = [dict(r) for r in (rows or []) if isinstance(r, dict)]
        ids = [r.get("id") for r in rows if r.get("id")]
        if not ids:
            return rows
        det = self.static_details(ids, progress=progress, cache=cache)
        fields = ("timems", "bv", "file_size", "level", "software", "mode",
                  "identifier", "end_time", "original_hash")
        for r in rows:
            d = det.get(r.get("id"))
            if not d:
                continue
            for k in fields:
                if d.get(k) is not None:
                    r[k] = d[k]
        return rows

    def identifiers(self, user_id):
        status, p = self.get_json_retry(
            "/api/userprofile/identifier?user_id=%d" % int(user_id))
        if status == 200 and isinstance(p, list):
            return p
        raise OmsError("读取标识失败（HTTP %s）" % status, status, p)

    def pb_records(self, user_id):
        """读该账号在站点的 PB：一次返回全PB 与 NF PB 的全部小榜纪录。

        返回 ``[{level, bv, nf, timems, video_id, rank}]``。接口公开、限流
        5 次/秒，所以整张表只需要一个请求；``rank`` 在榜单缓存重建期间可能
        是 null。
        """
        status, p = self.get_json_retry(
            "/api/speedranking/pb/player/%d" % int(user_id))
        if status == 200 and isinstance(p, list):
            return p
        raise OmsError("读取网站 PB 失败（HTTP %s）" % status, status, p)

    def pb_counts(self):
        """每个小榜的人数，也就是 ``pb_records`` 里 rank 的分母。

        返回 ``{"std:b:17": 132, "nf:b:17": 41, ...}``，字段格式
        ``(std|nf):(级别):(BV)``。全部小榜一次给全，接口公开、限流 5 次/秒。
        """
        status, p = self.get_json_retry("/api/speedranking/pb/counts")
        if status == 200 and isinstance(p, dict):
            return p
        raise OmsError("读取小榜人数失败（HTTP %s）" % status, status, p)

    def top_records(self, user_id):
        """读该账号在站点的前端 Top5：18 个小榜的录像明细。

        返回 ``{"std:bt": {"videos": [{"video_id", "value"}, ...]}, ...}``。
        字段为 ``(std|nf):(b|i|e)(t|b|s)``；t 的值是毫秒，b 是 3BV/s，
        s 是 iqg（显示 stnb 时乘级别常数）。每个小榜最多五条，字段不存在
        表示该榜没有成绩。接口公开、限流 5 次/秒。
        """
        status, p = self.get_json_retry(
            "/api/speedranking/top/player/%d" % int(user_id))
        if status == 200 and isinstance(p, dict):
            return p
        raise OmsError("读取网站 Top5 失败（HTTP %s）" % status, status, p)

    def ng_records(self, user_id):
        """读该账号在站点的强无猜榜（mode=6）：普通 / NF 两个大榜的个人纪录。

        返回 ``{"strict_ng": {bt, bb, it, ib, et, eb, sumt, sumb, ranks, ...},
        "strict_ng_nf": {...}}``。六个单项 bt/it/et 是毫秒、bb/ib/eb 是 3BV/s，
        没有成绩为 None。接口公开、限流 5 次/秒，一个请求拿全两榜。
        """
        status, p = self.get_json_retry(
            "/api/speedranking/strict_ng/player/%d" % int(user_id))
        if status == 200 and isinstance(p, dict):
            return p
        raise OmsError("读取强无猜榜失败（HTTP %s）" % status, status, p)

    def top_anchors(self):
        """读 18 个锚点：每个小榜前二十名 top5 均值的平均。

        返回 ``{"std:bt": {"value": 毫秒, "sample_count": 20}, ...}``。
        公开接口，不需要登录，限流 20 次/秒 —— 拉到一次就够算全部分数。
        """
        status, p = self.get_json_retry("/api/speedranking/top/anchors")
        if status == 200 and isinstance(p, dict):
            return p
        raise OmsError("读取全站水平失败（HTTP %s）" % status, status, p)

    # --- 上传 ---
    def _login_state(self):
        """问一次 ``loginauto``：True=已登录，False=匿名，None=问不出来。

        专给上传失败后的判别用。站点在登录态失效时给的是 500/HTML（不是 403），
        光看状态码分不清「Cookie 过期」和「服务端真出错」，只能回头问这一句。
        问不出来（断网、限流 429）返回 None，调用方按保守策略处理。
        """
        try:
            status, p = self.get_json("/api/common/loginauto", timeout=20)
        except OmsError:
            return None
        if status != 200 or not isinstance(p, dict) or "user" not in p:
            return None
        return p["user"] is not None

    def _confirmed_candidate(self, digest, candidates, size):
        for row in candidates:
            vid = row.get("id")
            if not vid:
                continue
            known = row.get("original_hash")
            if not known:
                if time.monotonic() < getattr(self, "_download_backoff", 0):
                    continue
                try:
                    status, _, raw = self.request("/api/video/download/%d" % vid)
                except OmsError:
                    break
                if status == 429:        # 下载接口 5 次/分钟；上传接口独立判重
                    self._download_backoff = time.monotonic() + 60
                    break
                if status != 200 or len(raw) != size:
                    continue
                known = hashlib.sha256(raw).hexdigest()[:24]
            if known == digest:
                return row
        return None

    def upload(self, path, retries=3, candidates=()):
        """上传单个录像，返回归一化结果字典。

        归一化字段：
            ok      bool      是否成功（collision 也算成功）
            state   str|None  站点审核状态（c/a/b/d/e）
            vid     int|None  站点录像 id
            reason  str       失败原因（中文）
            fatal   str|None  auth / quota / banned / realname
                              命中这些是账号级问题，应停止整批
            transient bool    网络/服务端临时失败（重试后仍失败）；单条问题，不影响整批

        网络异常在重试耗尽后仍会抛 OmsError —— 由调用方决定是继续还是整批停。
        """
        try:
            with open(path, "rb") as fh:
                content = fh.read()
        except OSError as e:
            return {"ok": False, "reason": "读取失败：%s" % e, "fatal": None}

        digest = hashlib.sha256(content).hexdigest()[:24]
        existing = self._confirmed_candidate(digest, candidates, len(content))
        if existing:
            return {"ok": True, "collision": True, "state": existing.get("state"),
                    "vid": existing["id"], "original_hash": digest, "fatal": None, "reason": ""}
        body, ctype = _multipart(None, {"file": (os.path.basename(path), content)})
        # 单条上传内部重试：断网/超时按 1s、2s、4s 退避；503/429 听 Retry-After。
        # 重试只针对「可能自己好起来」的错误，403/402 这类直接交给上层判定。
        attempt = 0
        while True:
            attempt += 1
            try:
                status, hdrs, raw = self.request("/api/common/uploadvideo", data=body,
                                                 method="POST", ctype=ctype, timeout=90)
            except OmsError:
                if attempt > retries:
                    raise
                time.sleep(min(2.0 ** (attempt - 1), 8.0))
                continue
            if status in (502, 503, 504, 429) and attempt <= retries:
                wait = 1.0
                try:
                    wait = max(0.5, float(hdrs.get("Retry-After") or 1))
                except (TypeError, ValueError):
                    pass
                time.sleep(min(wait, 8.0))
                continue
            break

        p = _json(raw) or {}

        # 5xx 里也可能藏着正经的 JSON 错误：录像解析崩了（`rust/panic`）以及解析
        # 子进程超时/退出码非零，服务端现在都返回 **500**。先认这个，否则「这条
        # 录像坏了」会被当成「站点挂了」——重试三次白等，连续三条还会停掉整批。
        if status >= 500 and isinstance(p, dict) and p.get("type") == "error":
            obj = p.get("object") or p.get("obj") or ""
            cat = p.get("category") or ""
            reason = (REASON_CN.get((obj, cat))
                      or ("%s/%s" % (obj, cat) if obj or cat else "服务器错误（%d）" % status))
            return {"ok": False, "reason": reason, "fatal": None, "payload": p}

        if status == 403:
            # 403 现在是 banned_blocked 的专属信号（登录态失效走 500，见文件头）。
            # 当站点暂时无法确认登录态时保留本地会话，稍后重试。
            if isinstance(p, dict) and p.get("category") == "not_login":
                return {"ok": False, "reason": "登录已失效（403）", "fatal": "auth"}
            alive = self._login_state()
            if alive is False:
                return {"ok": False, "reason": "登录已失效（403）", "fatal": "auth"}
            if alive is True:
                return {"ok": False, "reason": "账号被封禁（403）", "fatal": "banned"}
            return {"ok": False, "reason": "网站拒绝上传（403），暂时无法确认登录态",
                    "fatal": None, "transient": True}
        if status == 402:
            return {"ok": False, "reason": "录像额度已满（402）", "fatal": "quota"}
        if status == 429:
            return {"ok": False, "reason": "请求过快被限流（429）", "fatal": None,
                    "transient": True}
        if status >= 500:
            # 站点在登录态失效时返回 500 + HTML，不先确认就重试只会白等三次，
            # 还会把「该重新登录」盖成「服务器错误」。
            if self._login_state() is False:
                return {"ok": False, "reason": "登录已失效（%d）" % status,
                        "fatal": "auth"}
            return {"ok": False, "reason": "服务器错误（%d）" % status, "fatal": None,
                    "transient": True}
        if status == 413:
            # 实测：nginx 对这条路径的请求体上限是 1 MB（仓库配置里没有全局
            # client_max_body_size，走的是默认 1m），比站点自己声明的 5 MB 早生效。
            return {"ok": False, "reason": "文件过大（413，站点上限 1 MB）", "fatal": None}

        if not p:
            return {"ok": False, "reason": "HTTP %s，响应无法解析" % status,
                    "fatal": "auth" if status in (401,) else None, "status": status}

        if p.get("type") == "success":
            data = p.get("data") or {}
            return {"ok": True, "state": data.get("state"), "vid": data.get("id"),
                    "original_hash": digest,
                    "reason": "", "fatal": None, "payload": p}

        obj = p.get("object") or p.get("obj") or ""
        cat = p.get("category") or ""
        reason = REASON_CN.get((obj, cat)) or ("%s/%s" % (obj, cat) if obj or cat else "未知错误")
        if (obj, cat) == ("file", "collision"):
            return {"ok": True, "state": None, "vid": None, "reason": reason,
                    "fatal": None, "payload": p, "collision": True, "original_hash": digest}
        # 账号级拒绝：这几条后面每一条都会同样失败，上层据此停整批
        fatal = {"realname_required": "realname",
                 "identity_access_required": "identity",
                 "banned": "banned"}.get(cat)
        return {"ok": False, "reason": reason, "fatal": fatal, "payload": p}


# ---------------------------------------------------------------- 选范围
SCOPES = [
    ("pb", "PB·全PB"),
    ("pb_nf", "PB·NF PB"),
    ("top", "前端 Top5·全PB"),
    ("top_nf", "前端·NF PB"),
    ("all", "全部完成局"),
]


def scope_paths(games, scope, bvmin=None, site_pb=None, site_top=None,
                skipped=None):
    """某范围对应的录像路径集合。bvmin=None 时用官方门槛。

    只有两张 PB 榜：全PB 和 NF PB。FL 不是独立榜，所以没有 pb_fl / top_fl。

    给出 ``site_pb`` 时，两个 PB 范围只保留不比网站 PB 慢的本地局：
    同一（级别 × BV × 榜）里网站更快的那条会从范围中排除，``skipped``
    （集合）记下被排除的路径。同速仍保留。

    给出 ``site_top`` 时，两个前端 Top5 范围按网站各小榜的第五名过滤：
    网站已有五条更好的录像时，本地局挤不进前五，就被排除；不足五条
    或本地更好仍保留。同值不算更好（站点同分不替换末项）。
    「全部完成局」不参与任何对照。
    """
    import core

    if scope.startswith("pb"):
        style = {"pb": None, "pb_nf": "nf"}[scope]
        cat = "nf" if scope == "pb_nf" else "all"
        best = core.site_pb_best(site_pb) if site_pb else {}
        out = set()
        for r in core.build_pb(games, style=style):
            site_ms = best.get((r["level"], r["bv"], cat))
            if site_ms is not None:
                ms = r.get("timems")
                if ms is None:
                    ms = int(round(float(r.get("time") or 0) * 1000))
                if ms > site_ms:
                    if skipped is not None:
                        skipped.add(r["path"])
                    continue
            out.add(r["path"])
        return out

    if scope.startswith("top"):
        style = {"top": None, "top_nf": "nf"}[scope]
        cat = "nf" if scope == "top_nf" else "all"
        cutoffs = core.site_top_cutoffs(site_top) if site_top else {}
        out = set()
        for lv in core.LEVELS:
            floor = core.BV_MIN_DEFAULT[lv] if bvmin is None else bvmin
            for metric in ("time", "bvs", "stnb"):
                cutoff = cutoffs.get((cat, lv, metric))
                for g in core.top5(games, lv, metric, floor, style=style):
                    if not core.top_beats(g, metric, cutoff):
                        if skipped is not None:
                            skipped.add(g["path"])
                        continue
                    out.add(g["path"])
        return out

    return {g["path"] for g in games}
