#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配对信令（tools-signal/app.py）的行为冒烟：v6 新增的 sameNet / hostActive / leave。

    python tools/smoke_signal.py --base http://127.0.0.1:8768 --ips      # 直连本机服务，可以伪造出口地址
    python3 tools/smoke_signal.py --base https://zenghui.online/tools/api  # 线上经 nginx，出口地址不可伪造

线上那条只验"同一出口地址"的流程；"不同网络"和"对方关页面"的完整判定靠本地自测页
（tools/selftest-direct.html，用故障注入跑真实页面）。本脚本只打接口，不碰文件。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS: list = []


def check(label: str, ok: bool) -> None:
    RESULTS.append(ok)
    print(("PASS  " if ok else "FAIL  ") + label)


def call(base: str, method: str, path: str, body=None, ip: str | None = None, timeout: float = 40.0):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    if ip and base.startswith("http://127.0.0.1"):
        headers["X-Real-IP"] = ip          # 直连服务时这个头就是"出口地址"；线上会被 nginx 覆盖
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw or b"{}")
        except ValueError:
            return err.code, {}
    except TimeoutError:
        return 0, {"ok": False, "error": "client timeout", "msgs": []}   # 超时 = 这段时间里没有消息


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8768")
    parser.add_argument("--ips", action="store_true", help="允许伪造出口地址（仅本机直连时有效）")
    args = parser.parse_args()
    base = args.base.rstrip("/")
    fake = args.ips and base.startswith("http://127.0.0.1")
    same, other = ("198.51.100.1", "203.0.113.9") if fake else (None, None)

    # 1. 建房
    code, room = call(base, "POST", "/rooms", {"mode": "share"}, ip=same)
    check("建房 200 且带 mode=share", code == 200 and room.get("mode") == "share")
    rid, host = room.get("rid", ""), room.get("pid", "")
    if not rid or not host:
        print("RESULT FAIL（建不了房，后面没法测）")
        return 2

    # 2. 同一出口地址加入
    code, g1 = call(base, "POST", "/rooms/%s/join" % rid, {}, ip=same)
    check("同一出口地址加入：sameNet=true、hostActive=true",
          code == 200 and g1.get("sameNet") is True and g1.get("hostActive") is True)

    # 3. 不同出口地址加入（只在能伪造时测）
    g2 = {}
    if fake:
        code, g2 = call(base, "POST", "/rooms/%s/join" % rid, {}, ip=other)
        check("不同出口地址加入：sameNet=false", code == 200 and g2.get("sameNet") is False)

    # 4. 房主能拿到两台设备的 sameNet 标记
    code, res = call(base, "GET", "/rooms/%s/wait?pid=%s&since=0" % (rid, host), ip=same)
    joins = [m for m in res.get("msgs", []) if m.get("type") == "member-join"]
    flags = [m.get("data", {}).get("sameNet") for m in joins]
    check("房主收到 2 条加入通知，带 sameNet 标记 %s" % flags,
          code == 200 and len(joins) == (2 if fake else 1) and flags[0] is True and (not fake or flags[1] is False))

    # 5. 定向消息只到目标
    call(base, "POST", "/rooms/%s/send" % rid,
         {"from": host, "to": g1.get("pid"), "type": "offer", "data": {"sdp": "x"}}, ip=same)
    code, res1 = call(base, "GET", "/rooms/%s/wait?pid=%s&since=0" % (rid, g1.get("pid")), ip=same)
    got = [m for m in res1.get("msgs", []) if m.get("type") == "offer"]
    check("定向 offer 到了目标设备", code == 200 and len(got) == 1)
    check("wait 回 hostActive / hostLeft", "hostActive" in res1 and "hostLeft" in res1 and res1.get("hostLeft") is False)
    if fake:
        t0 = time.time()
        code, res2 = call(base, "GET", "/rooms/%s/wait?pid=%s&since=0" % (rid, g2.get("pid")), ip=other, timeout=6)
        leaked = [m for m in res2.get("msgs", []) if m.get("type") == "offer"]
        # g2 这时只该收到 g1 的加入通知，没有给自己的消息就会挂起到超时——两种都算"没串台"
        check("另一台设备拿不到这条 offer（没有串台）", code in (200, 0) and not leaked)

    # 6. 访客告别 → 房主立刻收到 member-leave
    since = res["seq"]
    if fake:
        call(base, "POST", "/rooms/%s/leave" % rid, {"from": g2.get("pid")}, ip=other)
        code, res = call(base, "GET", "/rooms/%s/wait?pid=%s&since=%d" % (rid, host, since), ip=same)
        left = [m for m in res.get("msgs", []) if m.get("type") == "member-leave"]
        check("访客告别：房主收到 member-leave(who=guest)", code == 200 and len(left) == 1 and left[0]["data"].get("who") == "guest")
        check("告别后成员数减一", res.get("size") == 2)
        since = res["seq"]

    # 7. 房主告别 → 访客的长轮询立刻返回（不用等 25 秒，更不用等 90 秒时间窗）
    call(base, "POST", "/rooms/%s/leave" % rid, {"from": host}, ip=same)
    t0 = time.time()
    code, res = call(base, "GET", "/rooms/%s/wait?pid=%s&since=%d" % (rid, g1.get("pid"), res1["seq"]), ip=same, timeout=30)
    elapsed = time.time() - t0
    left = [m for m in res.get("msgs", []) if m.get("type") == "member-leave" and m["data"].get("who") == "host"]
    check("房主告别：访客 %.1f 秒内收到 member-leave(who=host)，且 hostActive=false、hostLeft=true"
          % elapsed,
          code == 200 and len(left) == 1
          and res.get("hostActive") is False and res.get("hostLeft") is True and elapsed < 5)

    # 8. 房主告别后，访客再轮询不会被"秒回"成空转（服务端兜底节流：要么挂起，要么至少 2 秒）
    t0 = time.time()
    code, _ = call(base, "GET", "/rooms/%s/wait?pid=%s&since=%d" % (rid, g1.get("pid"), res["seq"]), ip=same, timeout=3)
    fast = code == 200 and time.time() - t0 < 2.5
    check("房主告别后访客再轮询不会被秒回（挂起或 ≥2 秒才返回）", not fast)

    # 9. 不存在的配对码
    code, _ = call(base, "POST", "/rooms/ZZZZZZ/join", {}, ip=same)
    check("不存在的配对码 → 404", code == 404)

    # 10. host_alive 的时间窗：后台标签页会被浏览器节流到一分钟才跑一次定时器，窗口必须容得下
    try:
        spec = importlib.util.spec_from_file_location("tools_signal_app", os.path.join(HERE, "..", "tools-signal", "app.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)      # type: ignore[union-attr]
        r = mod.Room("UNIT", "share", "1.2.3.4")
        now = time.time()
        r.members["host"] = now - 89
        alive_89 = mod.host_alive(r, now)
        r.members["host"] = now - 91
        alive_91 = mod.host_alive(r, now)
        r.host_left = True
        alive_left = mod.host_alive(r, now)
        check("host_alive：89 秒算在、91 秒算不在、明确告别算不在", alive_89 and not alive_91 and not alive_left)
    except Exception as err:              # noqa: BLE001
        check("host_alive 时间窗（模块加载失败：%s）" % err, False)

    total, passed = len(RESULTS), sum(RESULTS)
    print("RESULT %s（%d/%d）" % ("PASS" if passed == total else "FAIL", passed, total))
    return 0 if passed == total else 9


if __name__ == "__main__":
    sys.exit(main())
