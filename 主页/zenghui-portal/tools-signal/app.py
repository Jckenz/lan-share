#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""zenghui.online 工具箱 · 网页传文件的配对信令 + 临时存放

为什么需要它
------------
浏览器不能在自己电脑上开端口，所以设备之间要直连只能靠 WebRTC：
各设备连上同一个"房间"，交换 SDP / ICE 候选（几千字节文本），
之后文件走 P2P 数据通道直传，**不经过本服务**。

临时存放（服务器中转，2026-11-27 起）
------------------------------------
两台设备不在同一个网络、或所在 WiFi 禁止设备互访时，直连根本连不上。
这时文件改走本服务的磁盘"过一手"：发送方**先在浏览器里加密**，分片上传；
接收方凭房间成员身份下载、在浏览器里解密。
- 磁盘上只有密文：文件密钥用 ECDH 公钥包装后经信令转发，本服务拿不到明文密钥。
- 不进内存：上传边收边写盘，下载由 nginx 内部重定向直接发文件（不经过本进程）。
- 有上限：单个文件 500MB、每个房间 1GB、总量 5GB、每日中转 5GB；房间失效或超时即删。

多设备（一对多）
----------------
一个房间有 1 个房主（建房的那位）+ 最多 MAX_MEMBERS-1 台接收设备。
每台设备有独立 pid，消息带 from / to：to 为空是广播，否则只投给指定设备。
房主对每个 pid 各建一条 PeerConnection，互不干扰；某个设备掉线只影响它自己。

设计约束
--------
- 房间与消息不落盘：全在内存，最后一次活动后 180 秒回收。只有"临时存放"的密文文件落盘。
- 不做认证：房间号 6 位纯数字（100 万组合，够手输），过期即失效；pid 即成员凭证。
- 不记日志：只打印启动 / 异常。
- 单文件、只用标准库，Python 3.8+ 可直接跑。

接口（nginx 把 /tools/api/ 前缀剥掉再转发到这里）
-------------------------------------------------
POST /rooms                          → {"rid","pid","ttl"}      建房（pid 即房主）
POST /rooms/{rid}/join               → {"pid","size"}           加入（满员 409）
                                       另回 sameNet（和房主是否同一出口地址）、hostActive（房主页面是否还开着）
GET  /rooms/{rid}/wait?pid=&since=N  → 长轮询 25 秒
                                       {"seq","msgs":[…],"active":["pid",…],"size":n,
                                        "hostActive","hostLeft"}
POST /rooms/{rid}/send               body {"from","to"?,"type","data"} → {"seq"}
                                       type 约定：offer/answer/ice（直连）、relay（改走中转）、app（控制消息）
POST /rooms/{rid}/leave              body {"from"} → {"ok":true}  页面关闭时告别（房主告别会清掉该房间全部中转密文；访客告别只清它没传完的）
POST /rooms/{rid}/close              → {"ok":true}
--- 临时存放 ---
POST /rooms/{rid}/blobs              {"pid","name","size","to"} → {"bid"}   预留（查成员与额度；to 可为 "host"）
PUT  /blobs/{bid}?pid=&offset=N      offset 是密文字节偏移，只追加不覆盖 → {"ok","size"}
POST /blobs/{bid}/close              {"pid"} → {"ok"}            上传完成（核对字节数）
GET  /blobs/{bid}?pid=               → 密文文件（线上由 nginx 直出；只有收发双方且仍在房间内才能取）
POST /blobs/{bid}/delete             {"pid"} → {"ok"}
GET  /blobs/{bid}/state?pid=         → {"have","size","ready"}（have 是已落盘密文字节数；无 ETag）
GET  /health                         → {"ok":true,"rooms":n,"blobs":n,"store":字节数}

用法
----
python3 app.py --host 127.0.0.1 --port 8768 --store /opt/tools-signal/store --accel /__tools_blob/
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import string
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOM_TTL = 1800.0         # 房间存活（秒）：教室场景要容纳几十台设备陆续扫码，180 秒不够
MEMBER_TTL = 300.0        # 成员多久没动静算掉线（后台标签页会被节流，太短会把安静的设备清掉）
WAIT_SECONDS = 25.0       # 单次长轮询上限（nginx proxy_read_timeout 要大于它）
PEER_WINDOW = 30.0        # 判定"还在场"的时间窗
HOST_ALIVE_WINDOW = 90.0  # 房主多久没来取消息算"页面已关"（见 host_alive 的说明）
MAX_ROOMS = 500
# 房间人数不再设产品上限：直连不占服务器资源，几十台同时扫码是正常教学场景。
# 保留一个很大的安全上限只为防恶意刷爆内存，正常用不到。
MAX_MEMBERS = 256         # 房间成员安全上限（不是产品人数限制）
MAX_RELAYS = 12           # 同时走服务器中转的设备上限：占带宽和磁盘，为保体验限 12
MAX_MSGS = 2400           # 每房间消息上限（按 100 台设备 × 若干条并发估算）
MAX_BODY = 256 * 1024     # 单条消息上限（SDP 通常 <12KB）
# 配对码：6 位纯数字。手输时手机直接给数字键盘，也不用分大小写。
# 房间 1800 秒无房主活动过期、建房另有速率限制，100 万种组合在同一个有效期内的碰撞概率可忽略。
ALPHABET = string.digits
PID_ALPHABET = string.ascii_lowercase + string.digits

# 临时存放的额度。带宽是包死的 3Mbps，中转注定不快；这些上限是为了别人不把它当免费网盘、
# 把整台服务器挤满（磁盘只剩 30GB，和网站、工作台共用）。
BLOB_MAX = 500 * 1024 * 1024          # 单个文件
ROOM_BLOB_MAX = 1024 * 1024 * 1024    # 每个房间
STORE_MAX = 5 * 1024 * 1024 * 1024    # 磁盘上同时存放的总量
DAILY_MAX = 5 * 1024 * 1024 * 1024    # 每天经手中转的总量
PUT_MAX = 8 * 1024 * 1024             # 单次上传分片上限（nginx client_max_body_size 要略大于它）
# 存放承诺（页面上对用户就是这么说的）：
#   分享方关闭页面（leave）→ 该房间全部密文立即删除；
#   访客离开 → 只删它没传完的半成品，已传完的成品保留（接收方可能正在下）；
#   房间消亡（房主 ROOM_TTL 没动静，或房间被清）→ blob_sweep 连带清掉；
#   任何情况下密文最长放 24 小时，传一半的放 10 分钟。
BLOB_TTL = 24 * 3600.0                # 密文文件最长存放时间
BLOB_OPEN_TTL = 600.0                # 传了一半没下文的，多久算放弃
IO_CHUNK = 256 * 1024

STORE_DIR = ""             # --store：密文文件目录（空 = 不开临时存放）
ACCEL_PREFIX = ""          # --accel：给了就由 nginx 直出文件（X-Accel-Redirect），本进程只做鉴权

# 每 IP 滑动窗口限流（防"开放中继"被刷爆房间表）。教室场景几十台设备常共用出口 IP，
# 所以 join 放宽到 60/分钟，只把"疯狂建房"卡死。
# send 给到 600：走服务器中转后控制消息都走它，进度回执每台每秒最多 1 条，11 台同时在收也够。
RATE_WINDOW = 60.0
RATE_LIMITS = {"rooms": 10, "join": 60, "send": 600}

ALLOW_ORIGIN_PREFIX = (
    "https://zenghui.online",
    "https://www.zenghui.online",
    "http://127.0.0.1:",
    "http://localhost:",
)


class Room:
    __slots__ = ("rid", "created", "last", "seq", "msgs", "members", "mode", "cond",
                 "host_ip", "host_left", "nonces", "relays", "next_no")

    def __init__(self, rid: str, mode: str = "share", host_ip: str = "") -> None:
        self.rid = rid
        self.created = time.time()
        self.last = self.created
        self.seq = 0
        self.msgs: list = []
        self.members: dict = {}     # pid -> last_seen（插入顺序 = 加入顺序，第一个是房主）
        self.mode = mode            # share = 房主分享文件 / receive = 房主接收文件
        self.host_ip = host_ip      # 房主的公网出口地址，只用来和加入者比对"是否同一网络"，不记录不落盘
        self.host_left = False      # 房主明确告别（关页面/刷新）——区别于"长时间没动静"
        self.nonces: set = set()    # 发送方给消息编的号，用来识别重发
        self.relays: set = set()    # 实际走中转的连接（pair key），按连接占名额，不是按房间人数
        self.next_no = 1            # 设备编号发号器：1 = 房主，之后按加入顺序递增
        self.cond = threading.Condition()


ROOMS: dict = {}
ROOMS_LOCK = threading.Lock()

RATE_BUCKETS: dict = {}
RATE_LOCK = threading.Lock()


def rate_ok(ip: str, bucket: str) -> bool:
    """滑动窗口：每个 IP 每分钟每类请求各自的额度。超了返回 False（调用方回 429）。"""
    limit = RATE_LIMITS.get(bucket)
    if not limit:
        return True
    now = time.time()
    key = (ip, bucket)
    with RATE_LOCK:
        stamps = RATE_BUCKETS.setdefault(key, [])
        if stamps and now - stamps[0] > RATE_WINDOW:
            stamps[:] = [t for t in stamps if now - t < RATE_WINDOW]
        if len(stamps) >= limit:
            return False
        stamps.append(now)
        if len(RATE_BUCKETS) > 4000:      # 兜底：清掉空桶，避免表无限涨
            for item in [k for k, v in RATE_BUCKETS.items() if not v]:
                RATE_BUCKETS.pop(item, None)
        return True


def new_rid() -> str:
    while True:
        rid = "".join(secrets.choice(ALPHABET) for _ in range(6))
        with ROOMS_LOCK:
            if rid not in ROOMS:
                return rid


def new_pid() -> str:
    return "p" + "".join(secrets.choice(PID_ALPHABET) for _ in range(9))


def relay_key(a: str, b: str) -> str:
    """一条中转连接的键（两端 pid 排序后拼接，双方算出来一样）。"""
    return a + "|" + b if a <= b else b + "|" + a


def room_get(rid: str, create: bool = False, mode: str = "share", host_ip: str = "") -> Room | None:
    with ROOMS_LOCK:
        room = ROOMS.get(rid)
        if room is None and create:
            if len(ROOMS) >= MAX_ROOMS:
                oldest = min(ROOMS.values(), key=lambda item: item.last)
                ROOMS.pop(oldest.rid, None)
            room = Room(rid, mode if mode in ("share", "receive") else "share", host_ip)
            ROOMS[rid] = room
        return room


def host_pid(room: Room) -> str | None:
    return next(iter(room.members), None)


def host_alive(room: Room, now: float) -> bool:
    """房主页面是否还开着。

    判据是房主最近一次来取过消息的时间。浏览器会把后台标签页的定时器压到一分钟才跑一次，
    所以窗口必须大于"长轮询 25 秒 + 后台节流 60 秒"，否则老师切到别的窗口就会被误报成"页面已关闭"。
    正常关页面走的是 leave（明确告别），那条路是即时的；这里是崩掉、断网、锁屏被杀时的兜底。
    """
    if room.host_left:
        return False
    host = host_pid(room)
    return host is not None and now - room.members[host] < HOST_ALIVE_WINDOW


def prune_members(room: Room, now: float) -> None:
    """清掉长时间没动静的成员，房主永不清理（房主没了房间就没意义）。"""
    host = next(iter(room.members), None)
    dead = [pid for pid, seen in room.members.items()
            if pid != host and now - seen > MEMBER_TTL]
    for pid in dead:
        room.members.pop(pid, None)
    if dead:
        alive = set(room.members)
        room.relays = {k for k in room.relays if all(p in alive for p in k.split("|"))}


BLOBS: dict = {}                      # bid -> Blob（只记元数据；内容在磁盘）
BLOBS_LOCK = threading.Lock()
DAILY = {"day": "", "bytes": 0}       # 当日经手中转的字节数（进程内存，重启清零）


class Blob:
    __slots__ = ("bid", "rid", "frm", "to", "name", "size", "have", "ready",
                 "created", "last", "lock")

    def __init__(self, bid: str, rid: str, frm: str, to: str, name: str, size: int) -> None:
        self.bid = bid
        self.rid = rid
        self.frm = frm          # 上传方 pid
        self.to = to            # 接收方 pid
        self.name = name
        self.size = size        # 声明的密文长度
        self.have = 0           # 已收到的字节数
        self.ready = False      # close 之后才允许下载
        self.created = time.time()
        self.last = self.created
        self.lock = threading.Lock()


def blob_path(bid: str) -> str:
    return os.path.join(STORE_DIR, bid)


def blob_remove(bid: str) -> None:
    """删元数据与磁盘文件。调用方持有 BLOBS_LOCK。"""
    BLOBS.pop(bid, None)
    try:
        os.unlink(blob_path(bid))
    except OSError:
        pass


def blob_reserve(room: Room, pid: str, name: str, size: int, to: str) -> tuple:
    """预留一个密文文件。返回 (bid, None) 或 (None, 错误码)。额度的检查与占用在同一把锁里完成。"""
    if size > BLOB_MAX:
        return None, "file-too-big"
    today = time.strftime("%Y-%m-%d")
    with BLOBS_LOCK:
        if DAILY["day"] != today:
            DAILY["day"], DAILY["bytes"] = today, 0
        used = sum(item.size for item in BLOBS.values())
        if used + size > STORE_MAX:
            return None, "store-full"
        if sum(item.size for item in BLOBS.values() if item.rid == room.rid) + size > ROOM_BLOB_MAX:
            return None, "room-quota"
        if DAILY["bytes"] + size > DAILY_MAX:
            return None, "daily-quota"
        bid = secrets.token_hex(12)
        try:
            with open(blob_path(bid), "wb"):
                pass
        except OSError:
            return None, "store-unavailable"
        blob = Blob(bid, room.rid, pid, to, name[:255], size)
        BLOBS[bid] = blob
        DAILY["bytes"] += size
        return bid, None


def room_expired(room: Room, now: float) -> bool:
    """房间是否该清了：看的是房主本人最后一次活动时间，不是房间整体。

    访客的每次长轮询都会刷新 room.last——房主手机锁屏/断电之后，
    只要还有访客在轮询，房间和里面的密文文件就永远不会死。
    房主都没了，房间里的文件也就没有存在意义。
    """
    host = host_pid(room)
    if host is None:
        return now - room.last > ROOM_TTL
    return now - room.members.get(host, 0.0) > ROOM_TTL


def room_blobs_remove(rid: str, frm: str = "", only_unfinished: bool = False) -> int:
    """删除某房间（可限定某成员名下）的密文文件，返回删除数。

    锁序约定：只能在 BLOBS_LOCK 层级取锁——绝不能在持有 room.cond 时调用本函数
    （blob 上传路径的锁序是 blob.lock → BLOBS_LOCK，房间锁嵌进去就成环）。
    """
    removed = 0
    with BLOBS_LOCK:
        for bid in list(BLOBS):
            item = BLOBS[bid]
            if item.rid != rid:
                continue
            if frm and item.frm != frm:
                continue
            if only_unfinished and item.ready:
                continue
            blob_remove(bid)
            removed += 1
    return removed


def blob_sweep(live_rids) -> int:
    """清掉该删的密文文件：房间没了的、传一半没下文的、放太久的、磁盘上没登记的；再兜底一次总量。
    返回删掉的个数。"""
    now = time.time()
    removed = 0
    with BLOBS_LOCK:
        for bid in list(BLOBS):
            item = BLOBS[bid]
            stale = (item.rid not in live_rids
                     or (not item.ready and now - item.last > BLOB_OPEN_TTL)
                     or now - item.created > BLOB_TTL)
            if stale:
                blob_remove(bid)
                removed += 1
        # 磁盘上有、内存里没登记的：服务重启过（登记只在内存），这些文件谁也用不了，照删
        try:
            for name in os.listdir(STORE_DIR):
                if name not in BLOBS:
                    blob_remove(name)
                    removed += 1
        except OSError:
            pass
        # 兜底：总量仍超限（比如额度改小了），从最旧的开始清
        while sum(item.size for item in BLOBS.values()) > STORE_MAX and BLOBS:
            oldest = min(BLOBS.values(), key=lambda item: item.created)
            blob_remove(oldest.bid)
            removed += 1
    return removed


def reaper() -> None:
    while True:
        time.sleep(15)
        now = time.time()
        with ROOMS_LOCK:
            dead = [rid for rid, room in ROOMS.items() if room_expired(room, now)]
            for rid in dead:
                ROOMS.pop(rid, None)
            live = set(ROOMS)
        if STORE_DIR and blob_sweep(live):
            print("[tools-signal] 清理了一批过期的中转文件", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "tools-signal/3.0"
    protocol_version = "HTTP/1.1"
    # 单个连接上读/写的空等上限（秒）。没有它，有人连上来"报了长度却迟迟不发数据"就能把一个线程一直占着
    timeout = 120

    def log_message(self, fmt: str, *args) -> None:   # 不记访问日志
        return

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return any(origin.startswith(prefix) for prefix in ALLOW_ORIGIN_PREFIX)

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = self.headers.get("Origin")
        if origin and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 对方恰好在这时关了页面（长轮询挂着的时候很常见）：不是故障，关掉连接就行，别刷一屏堆栈
            self.close_connection = True

    def do_OPTIONS(self) -> None:
        if not self._origin_ok():
            self._send(403, {"ok": False, "error": "origin"})
            return
        self.send_response(204)
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def _route(self) -> list:
        return [part for part in urlparse(self.path).path.split("/") if part]

    # ---- 路由 -------------------------------------------------------------
    def do_GET(self) -> None:
        if not self._origin_ok():
            self._send(403, {"ok": False, "error": "origin"})
            return
        parts = self._route()
        query = parse_qs(urlparse(self.path).query)

        if parts == ["health"]:
            with ROOMS_LOCK, BLOBS_LOCK:
                self._send(200, {"ok": True, "rooms": len(ROOMS), "blobs": len(BLOBS),
                                 "store": sum(item.size for item in BLOBS.values()),
                                 "relay": bool(STORE_DIR)})
            return

        if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "wait":
            self._wait(parts[1], query)
            return

        if len(parts) == 2 and parts[0] == "blobs":
            self._blob_download(parts[1], (query.get("pid") or [""])[0])
            return

        if len(parts) == 3 and parts[0] == "blobs" and parts[2] == "state":
            blob = self._blob_lookup(parts[1])
            who = (query.get("pid") or [""])[0][:16]
            if blob is None or blob.frm != who:
                self._send(blob is None and 404 or 403, {"ok": False, "error": "not allowed"})
                return
            self._blob_state(blob)
            return

        self._send(404, {"ok": False, "error": "not found"})

    def _client_ip(self) -> str:
        real = self.headers.get("X-Real-IP") or self.headers.get("X-Forwarded-For") or ""
        if real:
            return real.split(",")[0].strip()
        return self.client_address[0] if self.client_address else ""

    def _rate_blocked(self, bucket: str) -> bool:
        if rate_ok(self._client_ip(), bucket):
            return False
        self._send(429, {"ok": False, "error": "rate limited", "bucket": bucket})
        return True

    def do_POST(self) -> None:
        if not self._origin_ok():
            self._send(403, {"ok": False, "error": "origin"})
            return
        parts = self._route()

        if parts == ["rooms"]:
            if self._rate_blocked("rooms"):
                return
            body = self._body() or {}
            mode = str(body.get("mode") or "share")[:8]
            rid = new_rid()
            room = room_get(rid, create=True, mode=mode, host_ip=self._client_ip())
            pid = new_pid()
            with room.cond:
                room.members[pid] = time.time()
                no = room.next_no
                room.next_no += 1
            self._send(200, {"ok": True, "rid": rid, "pid": pid, "no": no,
                             "mode": room.mode, "ttl": int(ROOM_TTL), "relay": bool(STORE_DIR)})
            return

        if len(parts) == 3 and parts[0] == "rooms":
            rid, action = parts[1], parts[2]
            room = room_get(rid)
            if room is None:
                self._send(404, {"ok": False, "error": "room gone"})
                return
            if action == "join":
                if self._rate_blocked("join"):
                    return
                self._join(room)
                return
            if action == "leave":
                self._leave(room)
                return
            if action == "send":
                if self._rate_blocked("send"):
                    return
                self._append(room)
                return
            if action == "relay":
                self._claim_relay(room)
                return
            if action == "close":
                with ROOMS_LOCK:
                    ROOMS.pop(rid, None)
                with room.cond:
                    room.cond.notify_all()
                self._send(200, {"ok": True})
                return
            if action == "blobs":
                self._blob_reserve(room)
                return

        if len(parts) == 3 and parts[0] == "blobs" and parts[2] in ("close", "delete"):
            self._blob_finish(parts[1], parts[2])
            return

        self._send(404, {"ok": False, "error": "not found"})

    def do_PUT(self) -> None:
        if not self._origin_ok():
            self._send(403, {"ok": False, "error": "origin"})
            return
        parts = self._route()
        if len(parts) == 2 and parts[0] == "blobs":
            self._blob_upload(parts[1], parse_qs(urlparse(self.path).query))
            return
        self._send(404, {"ok": False, "error": "not found"})

    # ---- 业务 -------------------------------------------------------------
    def _join(self, room: Room) -> None:
        now = time.time()
        same = bool(room.host_ip) and room.host_ip == self._client_ip()
        with room.cond:
            prune_members(room, now)
            if len(room.members) >= MAX_MEMBERS:
                self._send(409, {"ok": False, "error": "room full", "size": len(room.members),
                                 "max": MAX_MEMBERS})
                return
            pid = new_pid()
            room.members[pid] = now
            no = room.next_no
            room.next_no += 1
            room.last = now
            room.seq += 1
            # sameNet 只是启发式：出口地址相同 ≠ 一定在同一局域网（校园网多出口会误判成"不同"），
            # 不同 ≠ 一定不能直连。所以只拿它来决定"先说什么、失败后怎么解释"，不拿它拦截。
            room.msgs.append({"seq": room.seq, "type": "member-join", "from": pid,
                              "to": None, "data": {"pid": pid, "sameNet": same, "no": no}})
            room.msgs = room.msgs[-MAX_MSGS:]
            room.cond.notify_all()
            size = len(room.members)
            mode = room.mode
            host_on = host_alive(room, now)
            host = host_pid(room) or ""
            host_no = 1
        self._send(200, {"ok": True, "pid": pid, "size": size, "mode": mode, "no": no,
                         "hostNo": host_no, "sameNet": same, "hostActive": host_on,
                         "hostPid": host,        # 访客改走服务器中转时要告诉房主，得知道房主是谁
                         "relay": bool(STORE_DIR)})

    def _claim_relay(self, room: Room) -> None:
        """登记一条连接要走服务器中转，占一个名额。

        名额按"实际切到中转的连接"算，不按房间人数。双方都可能来登记（各自超时改道），
        用两端 pid 排序后的连接键去重：同一条连接反复登记只占一个名额。
        满员时回 409 + relay-full，让前端留在直连诊断上，并给出"开热点"的出路。
        """
        body = self._body() or {}
        sender = str(body.get("from") or "")[:16]
        peer = str(body.get("to") or "")[:16]
        now = time.time()
        with room.cond:
            prune_members(room, now)
            if sender not in room.members or (peer and peer not in room.members):
                self._send(403, {"ok": False, "error": "not a member"})
                return
            if not peer:
                peer = host_pid(room) or ""
                if not peer:
                    self._send(403, {"ok": False, "error": "no host"})
                    return
            key = relay_key(sender, peer)
            full = len(room.relays) >= MAX_RELAYS and key not in room.relays
            if full:
                self._send(409, {"ok": False, "error": "relay-full", "max": MAX_RELAYS})
                return
            room.relays.add(key)
            room.last = now
            self._send(200, {"ok": True, "relay": True, "used": len(room.relays), "max": MAX_RELAYS})

    def _leave(self, room: Room) -> None:
        """页面关闭/刷新时由浏览器补发（sendBeacon）。房主只做标记不移除：成员表的第一个永远是房主。"""
        body = self._body()
        if body is None:
            self._send(400, {"ok": False, "error": "bad body"})
            return
        who = str(body.get("from") or "")[:16]
        with room.cond:
            if who not in room.members:
                self._send(403, {"ok": False, "error": "not a member"})
                return
            if who == host_pid(room):
                room.host_left = True
                who_left = "host"
            else:
                room.members.pop(who, None)
                room.relays = {k for k in room.relays if who not in k.split("|")}
                who_left = "guest"
            room.seq += 1
            room.msgs.append({"seq": room.seq, "type": "member-leave", "from": who,
                              "to": None, "data": {"pid": who, "who": who_left}})
            room.msgs = room.msgs[-MAX_MSGS:]
            room.cond.notify_all()
        # 存文件删除放在房间锁外面：room.cond 与 BLOBS_LOCK 不嵌套（见 room_blobs_remove 的锁序约定）
        if who_left == "host":
            # 房主页面关了 = 房间实质结束：名下的中转密文没有继续存放的意义
            room_blobs_remove(room.rid)
        else:
            # 访客离开：它没传完的半成品删掉；已 ready 的成品保留——接收方可能正在下载
            room_blobs_remove(room.rid, frm=who, only_unfinished=True)
        self._send(200, {"ok": True})

    def _append(self, room: Room) -> None:
        body = self._body()
        if body is None:
            self._send(400, {"ok": False, "error": "bad body"})
            return
        sender = str(body.get("from") or "")[:16]
        target = body.get("to")
        target = str(target)[:16] if target else None
        msg_type = str(body.get("type") or "")[:24]
        nonce = str(body.get("nonce") or "")[:48]
        now = time.time()
        with room.cond:
            if sender not in room.members:
                self._send(403, {"ok": False, "error": "not a member"})
                return
            if not msg_type:
                self._send(400, {"ok": False, "error": "missing type"})
                return
            if nonce and nonce in room.nonces:
                # 发送方没收到上一次的应答、重发了同一条（带同一个序号）：不重复投递
                self._send(200, {"ok": True, "seq": room.seq, "dup": True})
                return
            room.members[sender] = now
            room.last = now
            room.seq += 1
            if nonce:
                room.nonces.add(nonce)
                if len(room.nonces) > MAX_MSGS:
                    room.nonces = set(list(room.nonces)[MAX_MSGS // 2:])
            room.msgs.append({"seq": room.seq, "type": msg_type, "from": sender,
                              "to": target, "data": body.get("data")})
            room.msgs = room.msgs[-MAX_MSGS:]
            room.cond.notify_all()
            seq = room.seq
        self._send(200, {"ok": True, "seq": seq})

    # ---- 临时存放 ---------------------------------------------------------
    # 这些接口里凡是"没读完请求体就要回错误"的，都必须关连接：否则剩下的请求体会被当成下一条请求。
    def _reject_upload(self, code: int, payload: dict) -> None:
        self.close_connection = True
        self._send(code, payload)

    def _blob_reserve(self, room: Room) -> None:
        if not STORE_DIR:
            self._send(503, {"ok": False, "error": "relay off"})
            return
        body = self._body()
        if body is None:
            self._send(400, {"ok": False, "error": "bad body"})
            return
        pid = str(body.get("pid") or "")[:16]
        target = str(body.get("to") or "")[:16]
        name = str(body.get("name") or "")
        try:
            size = int(body.get("size"))
        except (TypeError, ValueError):
            size = -1
        if size < 0:
            self._send(400, {"ok": False, "error": "bad size"})
            return
        now = time.time()
        with room.cond:
            if pid not in room.members:
                self._send(403, {"ok": False, "error": "not a member"})
                return
            if target == "host":
                target = host_pid(room) or ""
            if not target or target not in room.members or target == pid:
                self._send(400, {"ok": False, "error": "bad target"})
                return
            room.last = now
        bid, err = blob_reserve(room, pid, name, size, target)
        if err:
            status = {"file-too-big": 413, "store-full": 507, "room-quota": 429,
                      "daily-quota": 429, "store-unavailable": 503}.get(err, 500)
            self._send(status, {"ok": False, "error": err, "max": BLOB_MAX})
            return
        self._send(200, {"ok": True, "bid": bid, "max": BLOB_MAX})

    def _blob_lookup(self, bid: str) -> Blob | None:
        if len(bid) != 24 or any(ch not in "0123456789abcdef" for ch in bid):
            return None
        with BLOBS_LOCK:
            return BLOBS.get(bid)

    def _blob_upload(self, bid: str, query: dict) -> None:
        pid = (query.get("pid") or [""])[0][:16]
        try:
            offset = int((query.get("offset") or ["-1"])[0])
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            offset, length = -1, 0
        blob = self._blob_lookup(bid)
        if blob is None:
            self._reject_upload(404, {"ok": False, "error": "blob gone"})
            return
        if blob.frm != pid:
            self._reject_upload(403, {"ok": False, "error": "not the uploader"})
            return
        with blob.lock:
            if blob.ready or offset != blob.have:
                self._reject_upload(409, {"ok": False, "error": "bad offset", "have": blob.have})
                return
            if length <= 0 or length > PUT_MAX or blob.have + length > blob.size:
                self._reject_upload(413, {"ok": False, "error": "bad length", "have": blob.have})
                return
            remaining = length
            try:
                with open(blob_path(bid), "ab") as fh:
                    while remaining > 0:
                        piece = self.rfile.read(min(IO_CHUNK, remaining))
                        if not piece:
                            break
                        fh.write(piece)
                        remaining -= len(piece)
            except OSError:
                remaining = -1          # 对方断了 / 空等超时：以磁盘上的实际长度为准
            # "已收到多少"一律按磁盘上的实际长度记：中途断掉时内存里的计数不可信，而续传要靠它对得上
            try:
                blob.have = os.path.getsize(blob_path(bid))
            except OSError:
                blob.have = 0
            blob.last = time.time()
            with ROOMS_LOCK:
                room = ROOMS.get(blob.rid)
            if room is not None:
                with room.cond:
                    room.last = blob.last
        if remaining != 0:               # 连接中途断了或空等超时：已写进多少记在 have 里，调用方可以按 have 续传
            self._reject_upload(408 if remaining < 0 else 400,
                                {"ok": False, "error": "short body", "have": blob.have})
            return
        self._send(200, {"ok": True, "size": blob.have})

    def _blob_state(self, blob: Blob) -> None:
        # Wait for an in-flight append so have is a stable byte offset, not a mid-write snapshot.
        with blob.lock:
            self._send(200, {"ok": True, "size": blob.size, "have": blob.have, "ready": blob.ready})

    def _blob_finish(self, bid: str, action: str) -> None:
        blob = self._blob_lookup(bid)
        if blob is None:
            self._send(404, {"ok": False, "error": "blob gone"})
            return
        body = self._body() or {}
        pid = str(body.get("from") or body.get("pid") or "")[:16]
        if action == "close":
            if pid != blob.frm:
                self._send(403, {"ok": False, "error": "not the uploader"})
                return
            if blob.have != blob.size:
                self._send(400, {"ok": False, "error": "size mismatch", "have": blob.have})
                return
            blob.ready = True
            blob.last = time.time()
            with ROOMS_LOCK:
                room = ROOMS.get(blob.rid)
            if room is not None:
                with room.cond:
                    room.last = blob.last
                    room.cond.notify_all()
            self._send(200, {"ok": True, "size": blob.size})
            return
        # delete：收发双方都能删（收完了、取消了、不要了）
        if pid not in (blob.frm, blob.to):
            self._send(403, {"ok": False, "error": "not allowed"})
            return
        with blob.lock, BLOBS_LOCK:
            if BLOBS.get(bid) is blob:
                blob_remove(bid)
        self._send(200, {"ok": True})

    def _blob_download(self, bid: str, pid: str) -> None:
        blob = self._blob_lookup(bid)
        if blob is None:
            self._send(404, {"ok": False, "error": "blob gone"})
            return
        room = room_get(blob.rid)
        if room is None:
            self._send(404, {"ok": False, "error": "room gone"})
            return
        with room.cond:
            member = pid in room.members
            if member:
                room.last = time.time()
        if not member:
            self._send(403, {"ok": False, "error": "not allowed"})
            return
        # 下载只要求"还在这个房间里"，不限于当初指定的接收方：
        # 分享场景下同一个文件的密文是大家共用的（只上传一次），后面的设备来取时文件是给第一台预留的。
        # 这样做是安全的——文件密钥是分别包装给各台设备的，别的成员就算拿到密文也解不开。
        if not blob.ready:
            self._send(409, {"ok": False, "error": "not ready"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        if ACCEL_PREFIX:
            # 线上：只做上面的鉴权，文件由 nginx 直接发给浏览器，不经过本进程。
            # 正文长度必须写 0：这里不发正文，写了文件大小对方（nginx）会一直等那一段不存在的数据。
            # nginx 收到跳转头后改去发文件，长度以文件为准。
            self.send_header("Content-Length", "0")
            self.send_header("X-Accel-Redirect", ACCEL_PREFIX + bid)
            self.end_headers()
            return
        self.send_header("Content-Length", str(blob.size))
        self.end_headers()                # 本地联调（没有 nginx）：本进程直接发
        try:
            with open(blob_path(bid), "rb") as fh:
                while True:
                    piece = fh.read(IO_CHUNK)
                    if not piece:
                        break
                    self.wfile.write(piece)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _wait(self, rid: str, query: dict) -> None:
        room = room_get(rid)
        if room is None:
            self._send(404, {"ok": False, "error": "room gone"})
            return
        pid = (query.get("pid") or [""])[0]
        try:
            since = int((query.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        deadline = time.time() + WAIT_SECONDS

        with room.cond:
            if pid not in room.members:
                self._send(403, {"ok": False, "error": "not a member"})
                return
            is_host = pid == host_pid(room)
            room.last = time.time()
            room.members[pid] = room.last
            while True:
                now = time.time()
                pending = [msg for msg in room.msgs
                           if msg["seq"] > since and msg["from"] != pid
                           and (msg["to"] is None or msg["to"] == pid)]
                if pending or time.time() >= deadline:
                    break
                # 访客的长轮询在"房主页面关了"时提前返回：别让对方干等到超时才发现没人。
                # 房主明确告别的情形例外：那时访客会立刻收到 member-leave 消息（上面 pending 非空），
                # 这里不再提前返回，免得一个不守规矩的访客在这儿空转刷接口。
                if not is_host and not host_alive(room, now) and not room.host_left:
                    room.cond.wait(2.0)      # 兜底节流：访客若不停重试，也最多 2 秒一次
                    break
                # 最多睡 3 秒就回来看一眼房主在不在（房主没有显式告别时靠时间窗兜底）
                room.cond.wait(timeout=max(0.05, min(3.0, deadline - time.time())))

            now = time.time()
            host_on = host_alive(room, now)
            active = [item for item, seen in room.members.items()
                      if now - seen < PEER_WINDOW]
            self._send(200, {"ok": True, "seq": room.seq, "msgs": pending,
                             "active": active, "size": len(room.members), "mode": room.mode,
                             "hostActive": host_on, "hostLeft": room.host_left,
                             "relayUsed": len(room.relays), "relayMax": MAX_RELAYS})


def main() -> int:
    parser = argparse.ArgumentParser(description="tools signal relay")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument("--store", default="", help="密文文件的存放目录；不给 = 不开服务器中转")
    parser.add_argument("--accel", default="", help="nginx 内部重定向前缀，如 /__tools_blob/；不给 = 本进程直接发文件")
    args = parser.parse_args()
    global STORE_DIR, ACCEL_PREFIX
    if args.store:
        os.makedirs(args.store, exist_ok=True)
        STORE_DIR = args.store
        # 登记只在内存里：上次运行留下的密文文件谁也用不了（没有登记就取不到、也不会被清理），开机即清
        stale = 0
        try:
            for name in os.listdir(STORE_DIR):
                path = os.path.join(STORE_DIR, name)
                if os.path.isfile(path):
                    os.unlink(path)
                    stale += 1
        except OSError:
            pass
        if stale:
            print("[tools-signal] 清掉了上次运行留下的 %d 个中转文件" % stale, flush=True)
    ACCEL_PREFIX = args.accel

    threading.Thread(target=reaper, daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print("[tools-signal] listening on %s:%d (max %d members/room)"
          % (args.host, args.port, MAX_MEMBERS), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
