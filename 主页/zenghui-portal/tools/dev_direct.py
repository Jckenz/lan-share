# -*- coding: utf-8 -*-
"""本地联调服务：跑构建后的 site/ + 把 /assets/ 映射到源目录 + 反代 /tools/api 到信令服务。

只监听 127.0.0.1，仅用于开发自测（线上是 nginx 干这三件事）。

用法：
    python tools-signal/app.py            # 另一个窗口，8768
    python tools/dev_direct.py 8769       # 然后开 http://127.0.0.1:8769/tools/lan-share/
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(PROJECT_ROOT, "site")
ASSETS_DIR = os.path.join(PROJECT_ROOT, "assets")
UPSTREAM = "http://127.0.0.1:8768"
API_PREFIX = "/tools/api"


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=SITE_DIR, **kwargs)

    def log_message(self, fmt, *args):
        sys.stdout.write("[dev] " + (fmt % args) + "\n")
        sys.stdout.flush()

    def translate_path(self, path):
        clean = urlparse(path).path
        if clean.startswith("/assets/"):
            return os.path.join(ASSETS_DIR, clean[len("/assets/"):])
        return super().translate_path(path)

    # ---- 自测结果落点（仅在本地存在） ----
    def do_PUT(self):
        if self._api_or_test():
            return
        if urlparse(self.path).path != "/__test":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        text = self.rfile.read(length).decode("utf-8", "replace")
        sys.stdout.write("TESTRESULT " + text + "\n")
        sys.stdout.flush()
        # 同时落一份到文件：结果里带状态轨迹，很长，从控制台里捞不如直接读文件
        try:
            with open(os.path.join(PROJECT_ROOT, "tools", "_last_selftest.json"), "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- /tools/api → 8768 ----
    def _proxy(self):
        target = UPSTREAM + self.path[len(API_PREFIX):]
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else None
        headers = {"Content-Type": self.headers.get("Content-Type", "application/json"),
                   "X-Real-IP": self.headers.get("X-Real-IP", "127.0.0.1")}
        # 自测用：页面带 ?dttest=other 时冒充成另一个网络的出口地址，
        # 好在本地验证"不同网络"那条提示。线上 nginx 会用真实地址覆盖这个头，不生效。
        if self.headers.get("X-DT-Test-Net") == "other":
            headers["X-Real-IP"] = "203.0.113.7"
        req = urllib.request.Request(target, data=data, method=self.command, headers=headers)
        # 本地排查用：把每条信令消息的类型打出来（线上没有这一行）。排查"谁在什么时候发了什么"全靠它
        if self.command == "POST" and "/send" in self.path and data:
            try:
                sent = json.loads(data.decode("utf-8"))
                sys.stdout.write("[dev]   signal %s%s %s %s\n" % (
                    sent.get("type"), "" if sent.get("to") else "(broadcast)", sent.get("from", "")[:6],
                    str((sent.get("data") or {}).get("t") or "")))
                sys.stdout.flush()
            except Exception:  # noqa: BLE001 日志失败不影响转发
                pass
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                body = resp.read()
                code = resp.status
                ctype = resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as err:
            body = err.read()
            code = err.code
            ctype = err.headers.get("Content-Type", "application/json")
        except Exception as err:                      # noqa: BLE001 本地调试要看得见原因
            body = json.dumps({"ok": False, "error": str(err)}).encode("utf-8")
            code = 502
            ctype = "application/json"
            sys.stdout.write("[dev]   上游没连上：%s %s -> %r\n" % (self.command, self.path[:70], err))
            sys.stdout.flush()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith(API_PREFIX):
            self._proxy()
            return
        super().do_GET()

    def do_POST(self):
        if urlparse(self.path).path.startswith(API_PREFIX):
            self._proxy()
            return
        self.send_error(404)

    def _api_or_test(self):
        path = urlparse(self.path).path
        if path.startswith(API_PREFIX):       # 中转上传的密文分片
            self._proxy()
            return True
        return False


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8769
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print("[dev] http://127.0.0.1:%d  (site=%s, api→%s)" % (port, SITE_DIR, UPSTREAM), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
