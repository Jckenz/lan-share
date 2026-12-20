# -*- coding: utf-8 -*-
"""把绿色成品目录打包成 zip（文件名使用 UTF-8 标志，Windows 资源管理器解压不乱码）。"""
import os
import sys
import zipfile

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist", "局域网传文件")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "局域网传文件-绿色版.zip")

SKIP_DIRS = {"__pycache__"}


def main():
    if os.path.exists(OUT):
        os.remove(OUT)
    base = os.path.basename(SRC)
    count = 0
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for root, dirs, files in os.walk(SRC):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            rel = os.path.relpath(root, SRC)
            parts = [] if rel == "." else rel.split(os.sep)
            # 保留空的共享/收到的文件目录
            if not files and not dirs and parts:
                info = zipfile.ZipInfo("/".join([base] + parts) + "/")
                info.external_attr = 0o40775 << 16 | 0x10
                z.writestr(info, b"")
            for name in files:
                full = os.path.join(root, name)
                arc = "/".join([base] + parts + [name])
                z.write(full, arc)
                count += 1
    size = os.path.getsize(OUT) / 1024 / 1024
    print("已打包：%s" % OUT)
    print("文件数 %d，压缩包 %.1f MB" % (count, size))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
