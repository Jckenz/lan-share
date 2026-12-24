# -*- coding: utf-8 -*-
"""信令服务「临时存放」接口的冒烟测试（不经浏览器，直接打接口）。

验的是服务器中转这条路的硬规矩：
  身份（只有房间成员、且是收发双方才能碰）、顺序（只按密文字节 offset 追加；短体后能从 have 续传，不覆盖）、
  完整（close 时核对字节数）、
  额度（单个文件上限）、删除，以及重发同一条信令消息不会重复投递。

用法：
    python tools-signal/app.py --port 8768 --store <某个临时目录>
    python tools/smoke_blobs.py --base http://127.0.0.1:8768            # 本地（服务直接发正文）
    python tools/smoke_blobs.py --base http://127.0.0.1:8768 --store /opt/tools-signal/store   # 线上直连服务（只回跳转头，核对磁盘文件）
    python tools/smoke_blobs.py --base https://zenghui.online/tools/api                         # 线上经 nginx（验真实路径）
线上不能伪造成员身份，也不往线上灌大文件。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

FAILS: list = []
TOTAL = 0


def check(label: str, cond) -> None:
    global TOTAL
    TOTAL += 1
    print(("  PASS  " if cond else "  FAIL  ") + label)
    if not cond:
        FAILS.append(label)


def call(base: str, method: str, path: str, body=None, raw: bytes | None = None):
    """返回 (状态码, 应答)。JSON 应答解析成 dict；二进制应答原样返回 bytes。

    线上服务是带 --accel 启动的：下载接口只回一个 X-Accel-Redirect 头、不带正文，正文由 nginx 发。
    所以直连服务（不经 nginx）下载时拿到的是 {"_accel": 内部路径}，要用 got() 核对。"""
    data = None
    headers = {}
    if raw is not None:
        data = raw
        headers["Content-Type"] = "application/octet-stream"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            accel = resp.headers.get("X-Accel-Redirect")
            if accel:
                return resp.status, {"_accel": accel}
            return resp.status, (json.loads(payload or b"{}") if "json" in ctype else payload)
    except urllib.error.HTTPError as err:
        raw_body = err.read()
        try:
            return err.code, json.loads(raw_body or b"{}")
        except ValueError:
            return err.code, {}
    except Exception as err:                      # noqa: BLE001 测试要看得见原因
        return 0, {"error": str(err)}


def partial_call(base: str, path: str, declared_length: int, raw: bytes):
    """Local-only probe: send a short body while declaring the full PUT length."""
    parsed = urlsplit(base)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("partial upload probe is restricted to loopback HTTP")
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=30)
    try:
        conn.putrequest("PUT", parsed.path.rstrip("/") + path)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(declared_length))
        conn.putheader("Connection", "close")
        conn.endheaders()
        conn.send(raw)
        conn.sock.shutdown(socket.SHUT_WR)
        response = conn.getresponse()
        payload = response.read()
        return response.status, json.loads(payload or b"{}")
    finally:
        conn.close()


def got(body, bid: str, expected: bytes, store: str = "") -> bool:
    """下载结果对不对。经 nginx：直接比正文。直连服务：跳转目标必须是这个文件；
    给了 --store 还顺便核对磁盘上的密文——这才是"服务器上存的东西"的真身。"""
    if body == expected:
        return True
    if isinstance(body, dict) and body.get("_accel") == "/__tools_blob/" + bid:
        if not store:
            return True
        with open(os.path.join(store, bid), "rb") as fh:
            return fh.read() == expected
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8768")
    parser.add_argument("--store", default="", help="密文文件的存放目录；直连服务时用它核对磁盘上的文件")
    args = parser.parse_args()
    base = args.base.rstrip("/")
    store = args.store

    print("1) 建房 + 加入")
    code, room = call(base, "POST", "/rooms", {"mode": "share"})
    check("建房成功", code == 200 and room.get("rid"))
    rid = room.get("rid", "")
    host = room.get("pid", "")
    check("建房应答带 relay=true（服务端开了临时存放）", room.get("relay") is True)
    code, guest = call(base, "POST", "/rooms/%s/join" % rid, {})
    check("访客加入成功", code == 200 and guest.get("pid"))
    g = guest.get("pid", "")
    check("加入应答带房主的 pid（访客改走中转要用）", bool(guest.get("hostPid")) and guest.get("hostPid") == host)

    print("2) 预留：只有成员、且目标是另一个成员")
    code, _ = call(base, "POST", "/rooms/%s/blobs" % rid, {"pid": "stranger", "name": "a.bin", "size": 10, "to": g})
    check("非成员不能预留 → 403", code == 403)
    code, _ = call(base, "POST", "/rooms/%s/blobs" % rid, {"pid": host, "name": "a.bin", "size": 10, "to": "stranger"})
    check("目标不是成员 → 400", code == 400)
    code, _ = call(base, "POST", "/rooms/%s/blobs" % rid, {"pid": host, "name": "a.bin", "size": 600 * 1024 * 1024, "to": g})
    check("单个文件超过 500MB → 413 file-too-big", code == 413)
    code, res = call(base, "POST", "/rooms/%s/blobs" % rid, {"pid": host, "name": "a.bin", "size": 10, "to": g})
    check("房主给访客预留成功", code == 200 and res.get("bid"))
    bid = res.get("bid", "")
    code, res = call(base, "POST", "/rooms/%s/blobs" % rid, {"pid": g, "name": "b.bin", "size": 5, "to": "host"})
    check("to=host 会换成房主的 pid", code == 200 and res.get("bid") and res.get("bid") != bid)
    bid_host = res.get("bid", "")

    print("3) 上传分片：必须按顺序接着上一片")
    code, res = call(base, "PUT", "/blobs/%s?pid=%s&offset=0" % (bid, host), raw=b"01234")
    check("第一片 5 字节", code == 200 and res.get("size") == 5)
    code, _ = call(base, "PUT", "/blobs/%s?pid=%s&offset=2" % (bid, host), raw=b"abc")
    check("错位分片 → 409", code == 409)
    code, _ = call(base, "PUT", "/blobs/%s?pid=%s&offset=5" % (bid, host), raw=b"abcdef")
    check("超出声明长度 → 413", code == 413)
    code, _ = call(base, "PUT", "/blobs/%s?pid=%s&offset=5" % (bid, g), raw=b"56789")
    check("不是上传方不能往上写 → 403", code == 403)
    code, _ = call(base, "PUT", "/blobs/../../etc/passwd?pid=%s&offset=0" % host, raw=b"x")
    check("bid 不合法 → 404", code == 404)
    code, res = call(base, "GET", "/blobs/%s/state?pid=%s" % (bid, host))
    check("上传方可以问进度（have=5）", code == 200 and res.get("have") == 5)
    code, res = call(base, "GET", "/blobs/%s/state?pid=%s" % (bid, g))
    check("别人不能问进度 → 403", code == 403)
    code, _ = call(base, "GET", "/blobs/%s?pid=%s" % (bid, g))
    check("close 之前不能下载 → 409", code == 409)
    code, res = call(base, "POST", "/blobs/%s/close" % bid, {"from": host})
    check("字节数没传够不能 close → 400", code == 400 and res.get("have") == 5)

    print("3a) 部分密文落盘后按已落盘字节偏移续传")
    parsed = urlsplit(base)
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        code, res = partial_call(base, "/blobs/%s?pid=%s&offset=5" % (bid, host), 5, b"56")
        check("短请求返回 short body，部分数据记为 have=7", code == 400 and res.get("error") == "short body"
              and res.get("have") == 7)
        code, res = call(base, "GET", "/blobs/%s/state?pid=%s" % (bid, host))
        check("状态查询返回实际已落盘 offset=7", code == 200 and res.get("have") == 7)
        code, res = call(base, "PUT", "/blobs/%s?pid=%s&offset=7" % (bid, host), raw=b"789")
        check("只追加剩余字节，不覆盖或重复计数（size=10）",
              code == 200 and res.get("size") == 10)
    else:
        print("  SKIP  partial upload probe is loopback-only")

    print("4) 完成（close）与下载身份")
    if not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")):
        code, _ = call(base, "PUT", "/blobs/%s?pid=%s&offset=5" % (bid, host), raw=b"56789")
        check("接着上一片继续传", code == 200)
    code, _ = call(base, "POST", "/blobs/%s/close" % bid, {"from": g})
    check("不是上传方不能 close → 403", code == 403)
    code, res = call(base, "POST", "/blobs/%s/close" % bid, {"from": host})
    check("上传方 close 成功", code == 200)
    code, _ = call(base, "PUT", "/blobs/%s?pid=%s&offset=10" % (bid, host), raw=b"x")
    check("close 之后不能再写 → 409", code == 409)
    code, body = call(base, "GET", "/blobs/%s?pid=stranger" % bid)
    check("非成员不能下载 → 403", code == 403)
    code, body = call(base, "GET", "/blobs/%s?pid=%s" % (bid, g))
    check("接收方下载到完整密文", code == 200 and got(body, bid, b"0123456789", store))
    code, body = call(base, "GET", "/blobs/%s?pid=%s" % (bid, host))
    check("上传方自己也能取回（核对用）", code == 200 and got(body, bid, b"0123456789", store))
    code, third = call(base, "POST", "/rooms/%s/join" % rid, {})
    g2 = third.get("pid", "")
    code, body = call(base, "GET", "/blobs/%s?pid=%s" % (bid, g2))
    check("同房间的第三个成员也能取密文（分享场景多台设备共用一份上传）",
          code == 200 and got(body, bid, b"0123456789", store))
    code, _ = call(base, "POST", "/blobs/%s/delete" % bid, {"from": g2})
    check("第三方成员也不能删 → 403", code == 403)
    code, body = call(base, "GET", "/blobs/..%2f..%2fetc%2fpasswd?pid=" + g)
    check("借路径越界读别的文件不好使", code in (400, 403, 404) and not (isinstance(body, bytes) and b"root:" in body))

    print("5) 删除")
    code, _ = call(base, "POST", "/blobs/%s/delete" % bid, {"from": "stranger"})
    check("无关的人不能删 → 403", code == 403)
    code, _ = call(base, "POST", "/blobs/%s/delete" % bid, {"from": g})
    check("接收方可以删（收完了）", code == 200)
    code, _ = call(base, "GET", "/blobs/%s?pid=%s" % (bid, host))
    check("删了就取不到 → 404", code == 404)
    code, _ = call(base, "POST", "/blobs/%s/delete" % bid_host, {"from": g})
    check("上传方也可以删（不发了）", code == 200)

    print("6) 房间没了，文件跟着删")
    code, res = call(base, "POST", "/rooms/%s/blobs" % rid, {"pid": host, "name": "c.bin", "size": 3, "to": g})
    bid2 = res.get("bid", "")
    call(base, "PUT", "/blobs/%s?pid=%s&offset=0" % (bid2, host), raw=b"abc")
    call(base, "POST", "/blobs/%s/close" % bid2, {"from": host})
    code, _ = call(base, "POST", "/rooms/%s/close" % rid)
    check("关房间", code == 200)
    code, _ = call(base, "GET", "/blobs/%s?pid=%s" % (bid2, g))
    check("房间关了，即使文件还在磁盘上也取不到 → 404", code == 404)

    print("7) 离开的留存规则：访客走只清半成品，房主走清整屋")
    code, room = call(base, "POST", "/rooms", {"mode": "share"})
    rid2 = room.get("rid", "")
    host2 = room.get("pid", "")
    code, guest = call(base, "POST", "/rooms/%s/join" % rid2, {})
    g2 = guest.get("pid", "")
    code, res = call(base, "POST", "/rooms/%s/blobs" % rid2, {"pid": g2, "name": "half.bin", "size": 10, "to": "host"})
    half = res.get("bid", "")
    call(base, "PUT", "/blobs/%s?pid=%s&offset=0" % (half, g2), raw=b"01234")  # 只传 5/10，不 close
    code, res = call(base, "POST", "/rooms/%s/blobs" % rid2, {"pid": g2, "name": "done.bin", "size": 3, "to": "host"})
    done = res.get("bid", "")
    call(base, "PUT", "/blobs/%s?pid=%s&offset=0" % (done, g2), raw=b"abc")
    call(base, "POST", "/blobs/%s/close" % done, {"from": g2})
    code, res = call(base, "POST", "/rooms/%s/blobs" % rid2, {"pid": host2, "name": "host.bin", "size": 3, "to": g2})
    hostb = res.get("bid", "")
    call(base, "PUT", "/blobs/%s?pid=%s&offset=0" % (hostb, host2), raw=b"xyz")
    call(base, "POST", "/blobs/%s/close" % hostb, {"from": host2})

    code, _ = call(base, "POST", "/rooms/%s/leave" % rid2, {"from": g2})
    check("访客告别成功", code == 200)
    code, _ = call(base, "GET", "/blobs/%s/state?pid=%s" % (half, g2))
    check("访客没传完的上传随它离开删除（state → 404）", code == 404)
    if store:
        check("半成品的磁盘文件也被清", not os.path.exists(os.path.join(store, half)))
    code, res = call(base, "GET", "/blobs/%s/state?pid=%s" % (done, g2))
    check("访客已传完的成品离开后保留（接收方可能正在下）", code == 200 and res.get("ready") is True)
    code, res = call(base, "GET", "/blobs/%s/state?pid=%s" % (hostb, host2))
    check("别人的成品不受影响", code == 200)

    code, _ = call(base, "POST", "/rooms/%s/leave" % rid2, {"from": host2})
    check("房主告别成功", code == 200)
    code, _ = call(base, "GET", "/blobs/%s/state?pid=%s" % (done, g2))
    check("房主离开后，访客的 ready 成品也随房间清空（state → 404）", code == 404)
    code, _ = call(base, "GET", "/blobs/%s/state?pid=%s" % (hostb, host2))
    check("房主自己的成品同样被清（state → 404）", code == 404)
    code, _ = call(base, "GET", "/blobs/%s?pid=%s" % (hostb, g2))
    check("ready 密文也取不到了 → 404", code == 404)
    if store:
        check("该房间磁盘上的密文文件全部清除",
              not os.path.exists(os.path.join(store, done))
              and not os.path.exists(os.path.join(store, hostb)))

    print("8) 信令消息重发不重复投递")
    code, room = call(base, "POST", "/rooms", {"mode": "share"})
    rid = room.get("rid", "")
    host = room.get("pid", "")
    code, guest = call(base, "POST", "/rooms/%s/join" % rid, {})
    g = guest.get("pid", "")
    since = guest.get("seq", 0)
    payload = {"from": host, "to": g, "type": "app", "nonce": "app-1-abc", "data": {"t": "fetch", "id": "f1"}}
    code, first = call(base, "POST", "/rooms/%s/send" % rid, payload)
    code, again = call(base, "POST", "/rooms/%s/send" % rid, payload)
    check("第一次发成功、重发被认出来（dup=true）", first.get("ok") and again.get("dup") is True
          and again.get("seq") == first.get("seq"))
    code, waited = call(base, "GET", "/rooms/%s/wait?pid=%s&since=0" % (rid, g))
    apps = [m for m in waited.get("msgs", []) if m.get("type") == "app"]
    check("访客只收到 1 条（没被重复投递）", len(apps) == 1 and apps[0]["data"].get("t") == "fetch")
    code, third = call(base, "POST", "/rooms/%s/send" % rid, dict(payload, nonce="app-2-abc"))
    code, waited = call(base, "GET", "/rooms/%s/wait?pid=%s&since=%s" % (rid, g, waited.get("seq")))
    apps = [m for m in waited.get("msgs", []) if m.get("type") == "app"]
    check("换一个序号就是新消息，正常投递", not third.get("dup") and len(apps) == 1)
    code, res = call(base, "GET", "/health")
    check("health 带 blobs / store / relay 字段", "blobs" in res and "store" in res and res.get("relay") is True)

    print()
    print("RESULT pass=%s total=%d fail=%d" % (not FAILS, TOTAL, len(FAILS)))
    if FAILS:
        print("FAILED:")
        for item in FAILS:
            print("  - " + item)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
