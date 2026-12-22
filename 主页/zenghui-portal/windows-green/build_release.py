# -*- coding: utf-8 -*-
"""Build the Windows package and sync the exact archive used by the download page."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE)
DIST = os.path.join(BASE, "dist", "局域网传文件")
PACKAGE = os.path.join(BASE, "局域网传文件-绿色版.zip")
BUILD_INFO = "_构建信息.json"
SOURCE_FILES = (
    "server.py",
    "qrcode.min.js",
    "配置.txt",
    "使用说明.txt",
    "局域网传文件.spec",
    "assemble.py",
    "pack.py",
    "build_release.py",
)


def download_paths():
    with open(os.path.join(PROJECT_ROOT, "content", "lan-share.json"),
              "r", encoding="utf-8") as source:
        download = json.load(source)["download"]
    name = os.path.basename(download["href"])
    if name != download["href"] or not name.lower().endswith(".zip"):
        raise ValueError("绿色版下载链接必须是 downloads/ 内的 ZIP 文件名")
    release = os.path.join(PROJECT_ROOT, "downloads", name)
    site = os.path.join(PROJECT_ROOT, "site", "tools", "lan-share", name)
    return release, site


def source_sha256():
    digest = hashlib.sha256()
    for name in SOURCE_FILES:
        path = os.path.join(BASE, name)
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def archive_source_sha256(archive_path):
    member = "局域网传文件/" + BUILD_INFO
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            metadata = json.loads(archive.read(member).decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as error:
        raise ValueError("%s 缺少有效构建信息：%s" % (archive_path, error))
    if not isinstance(metadata, dict):
        raise ValueError("%s 的构建信息格式无效" % archive_path)
    digest = metadata.get("source_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        raise ValueError("%s 的构建信息缺少源码指纹" % archive_path)
    return digest


def verify_archive(archive_path):
    expected = source_sha256()
    actual = archive_source_sha256(archive_path)
    if actual != expected:
        raise ValueError("%s 不是当前源码构建，请重新运行 build_release.py" % archive_path)
    return actual


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_release():
    release, site = download_paths()
    verify_release_files(release, site)
    return release, site


def verify_release_files(release, site):
    for path in (release, site):
        if not os.path.isfile(path):
            raise ValueError("缺少绿色版发布文件：%s" % path)
        verify_archive(path)
    if file_sha256(release) != file_sha256(site):
        raise ValueError("站点下载 ZIP 与 downloads 发布 ZIP 不一致，请重新渲染页面")


def build():
    source_digest = source_sha256()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--clean",
            "--noconfirm",
            "局域网传文件.spec",
        ],
        cwd=BASE,
        check=True,
    )
    subprocess.run([sys.executable, "assemble.py"], cwd=BASE, check=True)
    if source_sha256() != source_digest:
        raise RuntimeError("构建期间源码发生变化，请重新构建")

    metadata = json.dumps(
        {"source_sha256": source_digest},
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    with open(os.path.join(DIST, BUILD_INFO), "w", encoding="utf-8", newline="\n") as out:
        out.write(metadata)
    subprocess.run([sys.executable, "pack.py"], cwd=BASE, check=True)
    verify_archive(PACKAGE)

    release, _ = download_paths()
    os.makedirs(os.path.dirname(release), exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".lan-share-release-", suffix=".zip", dir=os.path.dirname(release)
    )
    os.close(descriptor)
    try:
        shutil.copyfile(PACKAGE, temporary)
        os.replace(temporary, release)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    verify_archive(release)
    print("绿色版已构建并同步到：%s" % release)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify source fingerprint and that the download and rendered ZIPs match",
    )
    args = parser.parse_args(argv)
    if args.check:
        release, site = verify_release()
        print("绿色版源码指纹、下载包和站点副本一致：%s" % release)
    else:
        build()
    return 0


if __name__ == "__main__":
    sys.exit(main())
