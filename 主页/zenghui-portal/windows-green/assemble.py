# -*- coding: utf-8 -*-
"""打包后组装绿色成品目录：补齐 PyInstaller 不会生成的可改文件。"""
import os
import shutil
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(BASE, "dist", "局域网传文件")

# 目标相对路径 -> 来源相对路径
COPY = [
    ("配置.txt", "配置.txt"),
    ("使用说明.txt", "使用说明.txt"),
]
DIRS = ["共享文件", "收到的文件"]
SHARE_PLACEHOLDER = "暂存文件请放入「_暂存区（不分享）」；需要分享的文件放在此目录。\n"


def main():
    if not os.path.isdir(DIST):
        print("找不到打包产物目录：%s" % DIST)
        return 1
    for d in DIRS:
        os.makedirs(os.path.join(DIST, d), exist_ok=True)
    for dst_rel, src_rel in COPY:
        src = os.path.join(BASE, src_rel)
        dst = os.path.join(DIST, dst_rel)
        if not os.path.exists(src):
            print("缺少源文件：%s" % src_rel)
            return 1
        shutil.copy2(src, dst)
    placeholder = os.path.join(DIST, "共享文件", "_把要发的文件放这里.txt")
    with open(placeholder, "w", encoding="utf-8", newline="\n") as f:
        f.write(SHARE_PLACEHOLDER)
    print("已组装：%s" % DIST)
    for root, dirs, files in os.walk(DIST):
        if "_internal" in root:
            continue
        rel = os.path.relpath(root, DIST)
        print("  %s/  %s" % ("." if rel == "." else rel, " ".join(sorted(files))))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
