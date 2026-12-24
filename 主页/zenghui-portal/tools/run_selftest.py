# -*- coding: utf-8 -*-
"""一键跑 tools/selftest-direct.html：拷进 site/、起无头 Edge、等结果、汇总。

只做"启动 + 收集"，断言全在自测页里。省得每次手敲浏览器路径（敲错过两次）。

用法：
    python tools-signal/app.py --port 8768 --store build/store     # 另开窗口
    python tools/dev_direct.py 8769                                 # 另开窗口
    python tools/run_selftest.py                 # 全跑（约 4 分钟）
    python tools/run_selftest.py --only eh       # 只跑服务器中转那几组（约 1 分半）
    python tools/dev_direct.py 8769               # 联调服务要把 /tools/api 反代到 8768
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "tools", "selftest-direct.html")
SITE_PAGE = os.path.join(ROOT, "site", "selftest-direct.html")
RESULT = os.path.join(ROOT, "tools", "_last_selftest.json")
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]


def find_browser() -> str:
    for path in EDGE_CANDIDATES:
        if os.path.isfile(path):
            return path
    raise SystemExit("找不到 Edge / Chrome，请把路径加进 EDGE_CANDIDATES")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="", help="只跑某几个阶段，如 eh")
    parser.add_argument("--timeout", type=int, default=420, help="最多等多少秒")
    parser.add_argument("--url", default="http://127.0.0.1:8769/selftest-direct.html")
    args = parser.parse_args()

    shutil.copy2(PAGE, SITE_PAGE)
    if os.path.exists(RESULT):
        os.unlink(RESULT)
    url = args.url + "?t=" + str(int(time.time())) + (("&only=" + args.only) if args.only else "")
    profile = os.path.join(tempfile.gettempdir(), "edge-selftest-" + str(os.getpid()))
    # 三个 disable-* 不能省：无头浏览器会把"后台页面"的计时器降速，自测里的事件提示、各项等待全被拉长，
    # 表现成随机超时、卡死十几分钟（踩过）。真实用户的前台页面不受这种降速影响。
    proc = subprocess.Popen([find_browser(), "--headless=new", "--disable-gpu", "--no-first-run",
                             "--no-default-browser-check", "--user-data-dir=" + profile,
                             "--disable-background-timer-throttling",
                             "--disable-backgrounding-occluded-windows",
                             "--disable-renderer-backgrounding",
                             url],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("已启动自测：%s" % url)
    try:
        deadline = time.time() + args.timeout
        while time.time() < deadline and not os.path.exists(RESULT):
            time.sleep(1)
    finally:
        proc.kill()
        shutil.rmtree(profile, ignore_errors=True)
        for extra in glob.glob(os.path.join(tempfile.gettempdir(), "edge-selftest-*")):
            shutil.rmtree(extra, ignore_errors=True)
    if not os.path.exists(RESULT):
        print("超时：自测没有交回结果（%d 秒）。多半是某一步卡死了，看联调服务的日志" % args.timeout)
        return 2

    with open(RESULT, encoding="utf-8") as fh:
        data = json.load(fh)
    checks = data.get("checks", [])
    bad = [item for item in checks if not item["ok"]]
    # 以 pass 为准：ok 只表示"流程跑完没中断"，pass 才是"每条断言都过"
    passed = bool(data.get("pass"))
    print("结果：%s  共 %d 条，失败 %d 条，用时 %.0f 秒%s" % (
        "全部通过" if passed else "未通过", len(checks), len(bad), data.get("ms", 0) / 1000.0,
        ("  吞吐 " + str(data.get("benchMbps")) + " MB/s") if data.get("benchMbps") else ""))
    if data.get("error"):
        print("中断在：" + str(data["error"]))
    for item in checks:
        print(("  PASS  " if item["ok"] else "  FAIL  ") + " ".join(item["label"].split())[:180])
    if bad or data.get("errors"):
        print("页面里的报错：")
        for line in data.get("errors", [])[-20:]:
            print("  " + line[:320])
    if not passed:
        for key in ("s_host", "s_g1"):
            if data.get(key):
                print("%s: %s" % (key, " ".join(str(data[key]).split())[:200]))
        for key in ("i_host", "i_g1", "i_g2"):
            if data.get(key):
                print("%s: %s" % (key, data[key]))
        print("最后的状态轨迹：")
        for line in data.get("trace", [])[-12:]:
            print("  " + line[:260])
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
