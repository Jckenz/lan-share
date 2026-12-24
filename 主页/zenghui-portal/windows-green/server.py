# -*- coding: utf-8 -*-
"""局域网传文件：发布文件下载 + 反向上传（收件箱仅本机可见）。

借鉴 dufs 的做法：隐藏规则、多选打包下载；并保留个性需求：
中文二维码卡片、仅本机可见的收件箱、上传自动加前缀/日期。

用法：
    python server.py [要分享的文件夹]
不带参数时分享脚本旁的「共享文件」目录。
也可以直接把某个文件夹拖到 START.bat 上。
"""
import fnmatch
import functools
import html
import http.server
import json
import mimetypes
import os
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
import zipfile
from datetime import datetime
from email.parser import BytesParser
from email.message import Message
from email.policy import default as email_policy

IS_FROZEN = getattr(sys, "frozen", False)
if IS_FROZEN:
    USER_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", USER_DIR)
else:
    USER_DIR = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = USER_DIR
BASE = USER_DIR
PORT = 8000
CONFIG = os.path.join(USER_DIR, "配置.txt")
MAX_UPLOAD = 500 * 1024 * 1024  # 单次请求上限 500 MB
UPLOAD_CHUNK_SIZE = 64 * 1024
MAX_UPLOAD_HEADER_BYTES = 64 * 1024
UPLOAD_SEMAPHORE = threading.BoundedSemaphore(8)

# 无控制台运行时（绿色版）stdout/stderr 是 None，统一重定向到日志文件，避免打印时报错
if sys.stdout is None or sys.stderr is None:
    _log = open(os.path.join(BASE, "运行日志.txt"), "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

# 两个目录在 main() 里确定：配置里写死 / 拖拽文件夹进来
SHARE = ""
INBOX = ""
STAGING_DIR_NAME = "_暂存区（不分享）"
SERVER = None  # 启动后在 main() 里赋值，供「停止服务」使用
QRJS = ""     # 二维码库，启动时从资源目录读入并内联到控制台页面


def load_config():
    cfg = {"隐藏": [], "上传前缀": "", "上传带日期": True, "日期格式": "%Y%m%d_%H%M%S",
           "共享目录": "", "接收目录": "",
           "共享开关": True, "接收开关": True}
    if not os.path.isfile(CONFIG):
        return cfg
    try:
        with open(CONFIG, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip()
                if key == "隐藏":
                    # 逗号（中英文）、分号、空格都当分隔符，避免中文输入法打出全角逗号时规则失效
                    cfg["隐藏"] = [x.strip() for x in re.split(r"[,，;；\s]+", value) if x.strip()]
                elif key == "上传前缀":
                    cfg["上传前缀"] = value
                elif key == "上传带日期":
                    cfg["上传带日期"] = value in ("是", "yes", "true", "1", "True")
                elif key == "日期格式" and value:
                    cfg["日期格式"] = value
                elif key == "共享目录":
                    cfg["共享目录"] = value
                elif key == "接收目录":
                    cfg["接收目录"] = value
                elif key == "共享开关":
                    cfg["共享开关"] = value not in ("否", "no", "false", "0", "False", "")
                elif key == "接收开关":
                    cfg["接收开关"] = value not in ("否", "no", "false", "0", "False", "")
    except Exception as e:
        sys.stderr.write("读取配置失败（用默认值）：%s\n" % e)
    return cfg


CFG = load_config()
CFG_MTIME = [os.path.getmtime(CONFIG) if os.path.isfile(CONFIG) else 0.0]


def refresh_config():
    """配置改动后无需重启：请求进来时检查文件修改时间，变了就重读。"""
    global CFG
    try:
        mtime = os.path.getmtime(CONFIG) if os.path.isfile(CONFIG) else 0.0
    except OSError:
        return
    if mtime != CFG_MTIME[0]:
        CFG_MTIME[0] = mtime
        CFG = load_config()
        sys.stderr.write("[配置] 检测到 配置.txt 改动，已重新加载。隐藏=%s\n"
                         % (", ".join(CFG["隐藏"]) or "无"))


def save_config_value(key, value):
    """把某个配置项写回 配置.txt，保留原有注释和其他行。"""
    try:
        lines = []
        if os.path.isfile(CONFIG):
            with open(CONFIG, "r", encoding="utf-8-sig") as f:
                lines = f.read().splitlines()
        found = False
        for i, line in enumerate(lines):
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            if s.split("=", 1)[0].strip() == key:
                lines[i] = "%s=%s" % (key, value)
                found = True
        if not found:
            lines.append("%s=%s" % (key, value))
        with open(CONFIG, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return True
    except OSError as e:
        sys.stderr.write("写入配置失败：%s\n" % e)
        return False


def browse_api():
    """准备好 SHBrowseForFolderW 的 ctypes 声明，返回 (shell32, ole32, 结构体类, 标志位)。"""
    import ctypes
    from ctypes import wintypes

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", wintypes.HWND),
            ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", wintypes.LPWSTR),
            ("lpszTitle", wintypes.LPCWSTR),
            ("ulFlags", ctypes.c_uint),
            ("lpfn", ctypes.c_void_p),
            ("lParam", ctypes.c_void_p),
            ("iImage", ctypes.c_int),
        ]

    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32
    # 必须显式声明指针返回类型：ctypes 默认按 32 位 int 解析，64 位系统上指针会被截断
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
    shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    ole32.CoTaskMemFree.restype = None
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoInitialize(None)
    flags = 0x0001 | 0x0010 | 0x0040  # RETURNONLYFSDIRS | EDITBOX | NEWDIALOGSTYLE
    return shell32, ole32, BROWSEINFOW, flags


def pick_folder(title):
    """弹出系统「选择文件夹」窗口：优先现代版（IFileDialog），失败回退旧版。取消返回 None。"""
    if not sys.platform.startswith("win"):
        return None
    try:
        return pick_folder_modern(title)
    except Exception as e:
        sys.stderr.write("现代选择框不可用（%s），回退到旧版。\n" % e)
    return pick_folder_legacy(title)


def pick_folder_modern(title):
    """现代版选择文件夹（IFileDialog）：带地址栏/搜索/新建文件夹，置顶显示。

    取消返回 None；接口失败抛异常（由 pick_folder 回退旧版）。
    """
    import ctypes
    from ctypes import wintypes
    from uuid import UUID

    def _guid(s):
        u = UUID(s)
        return (ctypes.c_ubyte * 16)(*u.bytes_le)

    ole32 = ctypes.windll.ole32
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = ctypes.c_void_p

    CLSID_FileOpenDialog = _guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")
    IID_IFileDialog = _guid("42F85136-DB7E-439C-85F1-E4075D135FC8")

    FOS_PICKFOLDERS = 0x00000020
    FOS_FORCEFILESYSTEM = 0x00000040
    SIGDN_FILESYSPATH = 0x80058000
    ERROR_CANCELLED = 0x800704C7
    CLSCTX_INPROC_SERVER = 1

    ole32.CoInitialize(None)

    pfd = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(CLSID_FileOpenDialog), None, CLSCTX_INPROC_SERVER,
        ctypes.byref(IID_IFileDialog), ctypes.byref(pfd))
    if hr < 0 or not pfd:
        raise OSError("CoCreateInstance 失败 0x%08X" % (hr & 0xFFFFFFFF))

    vt = ctypes.cast(pfd, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents

    def _m(idx, *argtypes, restype=ctypes.c_long):
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vt[idx])

    Release = _m(2, restype=ctypes.c_ulong)
    Show = _m(3, wintypes.HWND)
    SetOptions = _m(9, ctypes.c_uint)
    SetTitle = _m(17, wintypes.LPCWSTR)
    GetResult = _m(20, ctypes.POINTER(ctypes.c_void_p))

    try:
        SetOptions(pfd, FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM)
        if title:
            SetTitle(pfd, title)
        hwnd = user32.GetForegroundWindow()
        hr = Show(pfd, hwnd)
        if (hr & 0xFFFFFFFF) == ERROR_CANCELLED:
            return None
        if hr < 0:
            raise OSError("Show 失败 0x%08X" % (hr & 0xFFFFFFFF))

        pitem = ctypes.c_void_p()
        if GetResult(pfd, ctypes.byref(pitem)) < 0 or not pitem:
            raise OSError("GetResult 失败")
        ivt = ctypes.cast(pitem, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ItemRelease = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(ivt[2])
        GetDisplayName = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_uint,
            ctypes.POINTER(wintypes.LPWSTR))(ivt[5])
        try:
            pwsz = wintypes.LPWSTR()
            if GetDisplayName(pitem, SIGDN_FILESYSPATH, ctypes.byref(pwsz)) >= 0 and pwsz.value:
                return pwsz.value
            return None
        finally:
            if pwsz.value:
                ole32.CoTaskMemFree(ctypes.cast(pwsz, ctypes.c_void_p))
            ItemRelease(pitem)
    finally:
        Release(pfd)


def pick_folder_legacy(title):
    """旧版「浏览文件夹」树形框（SHBrowseForFolderW），作为回退。"""
    try:
        import ctypes
        from ctypes import wintypes

        shell32, ole32, BROWSEINFOW, flags = browse_api()

        buf = ctypes.create_unicode_buffer(1024)
        bi = BROWSEINFOW()
        bi.hwndOwner = None
        bi.pidlRoot = None
        bi.pszDisplayName = ctypes.cast(buf, wintypes.LPWSTR)
        bi.lpszTitle = title
        bi.ulFlags = flags

        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return None
        out = ctypes.create_unicode_buffer(1024)
        shell32.SHGetPathFromIDListW(pidl, out)
        ole32.CoTaskMemFree(pidl)
        return out.value or None
    except Exception as e:
        sys.stderr.write("打开选择窗口失败（%s），请直接输入路径。\n" % e)
        return None


def normalize_dir(raw):
    """把用户输入的路径规范成绝对目录路径；成功返回 (path, None)，失败返回 (None, 原因)。"""
    raw = (raw or "").strip().strip('"').strip("'").strip()
    if not raw:
        return None, "路径为空"
    path = raw if os.path.isabs(raw) else os.path.join(USER_DIR, raw)
    path = os.path.abspath(os.path.expanduser(path))
    if os.path.isfile(path):
        return None, "这是个文件，不是文件夹"
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return None, "这个路径用不了（%s）" % e
    if not os.path.isdir(path):
        return None, "文件夹不存在"
    return path, None


def ensure_staging_dir(share_dir):
    """确保共享目录中存在默认隐藏的暂存文件夹。"""
    os.makedirs(os.path.join(share_dir, STAGING_DIR_NAME), exist_ok=True)


def ask_dir(label, current):
    """询问目录：回车保持不变；输入 s 弹出选择窗口；也可直接输入/拖入路径。"""
    while True:
        try:
            raw = input("  %s\n    现在：%s\n    回车=保持不变   s=打开选择窗口   也可直接输入或拖入路径： "
                        % (label, current))
        except (EOFError, KeyboardInterrupt):
            print("")
            return current, False
        raw = raw.strip().strip('"').strip("'").strip()
        if not raw:
            return current, False
        if raw.lower() in ("s", "选", "浏览"):
            picked = pick_folder("选择%s" % label)
            if not picked:
                print("    没有选择，仍用原来的。")
                return current, False
            return os.path.abspath(picked), True
        path, err = normalize_dir(raw)
        if err:
            print("    %s。请重新输入，或按 s 打开选择窗口。" % err)
            continue
        return path, True


def resolve_paths():
    """确定共享目录和接收目录：拖拽（argv）> 配置文件 > 默认。不再弹黑屏问答。"""
    global SHARE, INBOX
    share = CFG["共享目录"] or os.path.join(USER_DIR, "共享文件")
    inbox = CFG["接收目录"] or os.path.join(USER_DIR, "收到的文件")

    if len(sys.argv) > 1:
        p = os.path.abspath(sys.argv[1])
        share = p if os.path.isdir(p) else os.path.dirname(p)

    SHARE = os.path.abspath(share)
    INBOX = os.path.abspath(inbox)
    if not os.path.isdir(SHARE):
        print("共享目录不存在：" + SHARE)
        sys.exit(1)
    try:
        ensure_staging_dir(SHARE)
    except OSError as e:
        print("共享目录中的暂存文件夹无法创建：%s（%s）" % (SHARE, e))
        sys.exit(1)
    try:
        os.makedirs(INBOX, exist_ok=True)
    except OSError as e:
        print("接收目录无法创建：%s（%s）" % (INBOX, e))
        sys.exit(1)


def is_hidden(name):
    """以 . 或 _ 开头的文件/文件夹自动隐藏；配置里的规则再额外叠加。"""
    if name.startswith((".", "_")):
        return True
    for rule in CFG["隐藏"]:
        if fnmatch.fnmatch(name, rule):
            return True
    return False


def path_is_hidden(url_path):
    decoded = urllib.parse.unquote(url_path)
    for seg in decoded.split("/"):
        if seg and is_hidden(seg):
            return True
    return False


def path_is_within_directory(path, directory):
    resolved_directory = os.path.normcase(os.path.realpath(directory))
    resolved_path = os.path.normcase(os.path.realpath(path))
    try:
        return os.path.commonpath((resolved_directory, resolved_path)) == resolved_directory
    except ValueError:
        return False


def parse_byte_range(value, size):
    """Parse one bytes range and return inclusive (start, end) offsets."""
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value.strip(), re.IGNORECASE)
    if not match or size <= 0:
        raise ValueError("Invalid byte range")
    first, last = match.groups()
    if not first and not last:
        raise ValueError("Invalid byte range")
    if not first:
        suffix_length = int(last)
        if suffix_length <= 0:
            raise ValueError("Invalid byte range")
        return max(0, size - suffix_length), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or start > end:
        raise ValueError("Invalid byte range")
    return start, min(end, size - 1)


def get_range_header(headers):
    get_all = getattr(headers, "get_all", None)
    values = get_all("Range", []) if get_all else []
    return ",".join(values) if values else headers.get("Range")


def lan_ips():
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.append(ip)
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        if ip not in ips and not ip.startswith("127.") and not ip.startswith("169.254."):
            ips.insert(0, ip)
    except OSError:
        pass
    finally:
        s.close()
    return ips


def fmt_size(n):
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    if n < 1024 * 1024 * 1024:
        return "%.1f MB" % (n / 1024.0 / 1024.0)
    return "%.2f GB" % (n / 1024.0 / 1024.0 / 1024.0)


def sanitize(name):
    name = os.path.basename(name.replace("\\", "/"))
    name = "".join(c for c in name if ord(c) >= 32 and c not in '/\\:*?"<>|')
    name = name.strip(" .")
    return name[:180]


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    candidate = os.path.join(folder, name)
    i = 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, "%s_%d%s" % (base, i, ext))
        i += 1
    return candidate


def uploaded_name(original):
    name = sanitize(original)
    base, ext = os.path.splitext(name)
    parts = []
    if CFG["上传前缀"]:
        parts.append(CFG["上传前缀"])
    parts.append(base)
    if CFG["上传带日期"]:
        try:
            stamp = datetime.now().strftime(CFG["日期格式"])
        except Exception:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        sep = "" if parts[-1].endswith(("_", "-", " ")) else "_"
        parts.append(sep + stamp)
    return "".join(parts) + ext


class _LimitedBodyReader:
    def __init__(self, source, length):
        self.source = source
        self.remaining = length

    def read(self, size):
        size = min(size, UPLOAD_CHUNK_SIZE, self.remaining)
        chunks = []
        while size:
            chunk = self.source.read(size)
            if not chunk:
                raise EOFError("请求内容不完整")
            chunks.append(chunk)
            size -= len(chunk)
            self.remaining -= len(chunk)
        return b"".join(chunks)


class _MultipartStream:
    def __init__(self, source, length, boundary):
        self.reader = _LimitedBodyReader(source, length)
        self.boundary = boundary
        self.delimiter = b"\r\n--" + boundary
        self.buffer = bytearray()

    def _fill(self):
        if not self.reader.remaining:
            return False
        self.buffer.extend(self.reader.read(UPLOAD_CHUNK_SIZE))
        return True

    def _ensure(self, size):
        while len(self.buffer) < size and self._fill():
            pass

    def readline(self, limit=8192):
        while True:
            index = self.buffer.find(b"\r\n")
            if index >= 0:
                if index > limit:
                    raise ValueError("multipart 头部过长")
                line = bytes(self.buffer[:index])
                del self.buffer[:index + 2]
                return line
            if len(self.buffer) > limit:
                raise ValueError("multipart 头部过长")
            if not self._fill():
                raise EOFError("multipart 头部不完整")

    def copy_part(self, output):
        while True:
            index = self.buffer.find(self.delimiter)
            if index >= 0:
                suffix_at = index + len(self.delimiter)
                self._ensure(suffix_at + 2)
                suffix = bytes(self.buffer[suffix_at:suffix_at + 2])
                if suffix in (b"\r\n", b"--"):
                    if output is not None and index:
                        output.write(bytes(self.buffer[:index]))
                    del self.buffer[:suffix_at + 2]
                    return suffix == b"--"
                if output is not None:
                    output.write(bytes(self.buffer[:index + 1]))
                del self.buffer[:index + 1]
                continue

            safe_size = len(self.buffer) - len(self.delimiter) + 1
            if safe_size > 0:
                if output is not None:
                    output.write(bytes(self.buffer[:safe_size]))
                del self.buffer[:safe_size]
            if not self._fill():
                raise EOFError("请求内容不完整")

    def drain(self):
        self.buffer.clear()
        while self.reader.remaining:
            self.reader.read(UPLOAD_CHUNK_SIZE)


def _multipart_boundary(content_type):
    header = Message()
    header["Content-Type"] = content_type
    boundary = header.get_param("boundary", header="content-type")
    if not boundary:
        raise ValueError("multipart boundary 缺失")
    try:
        encoded = boundary.encode("ascii")
    except (AttributeError, UnicodeEncodeError):
        raise ValueError("multipart boundary 无效")
    if len(encoded) > 200 or b"\r" in encoded or b"\n" in encoded:
        raise ValueError("multipart boundary 无效")
    return encoded


def _open_unique_upload(folder, name):
    while True:
        target = unique_path(folder, name)
        try:
            return target, open(target, "xb")
        except FileExistsError:
            continue


def _save_multipart_upload(source, length, content_type, folder):
    boundary = _multipart_boundary(content_type)
    stream = _MultipartStream(source, length, boundary)
    if stream.readline() != b"--" + boundary:
        raise ValueError("multipart 起始分隔符缺失")

    saved = []
    while True:
        headers = []
        header_size = 0
        while True:
            line = stream.readline()
            header_size += len(line) + 2
            if header_size > MAX_UPLOAD_HEADER_BYTES:
                raise ValueError("multipart 头部过长")
            if not line:
                break
            headers.append(line)
        part = BytesParser(policy=email_policy).parsebytes(
            b"\r\n".join(headers) + b"\r\n\r\n"
        )
        original = part.get_filename()
        target = None
        if original and sanitize(original):
            target, output = _open_unique_upload(folder, uploaded_name(original))
            try:
                with output:
                    closing = stream.copy_part(output)
            except Exception as error:
                try:
                    os.remove(target)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    raise OSError(
                        "%s; 无法清理未完成文件：%s" % (error, cleanup_error)
                    )
                raise
            saved.append(os.path.basename(target))
        else:
            closing = stream.copy_part(None)

        if closing:
            stream.drain()
            return saved


PAGE_CSS = """*{box-sizing:border-box}
body{margin:0;background:#f5f6f8;color:#1f2329;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:700px;margin:0 auto;padding:28px 18px 48px}
h1{font-size:22px;margin:0 0 4px}
.sub{color:#646a73;font-size:13px;margin-bottom:20px}
.card{background:#fff;border:1px solid #e5e6eb;border-radius:12px;padding:20px 22px;margin-bottom:16px}
h2{font-size:15px;margin:0 0 14px}
.files{list-style:none;margin:0;padding:0}
.files li{display:flex;align-items:center;gap:10px;border-bottom:1px solid #f0f1f3;padding:10px 2px}
.files li:last-child{border-bottom:0}
.files input[type=checkbox]{width:16px;height:16px;flex:none}
.files a{color:#1a5fb4;text-decoration:none;font-size:14px;word-break:break-all;flex:1}
.files .meta{color:#8f959e;font-size:12px;white-space:nowrap}
.hint{color:#8f959e;font-size:12px;line-height:1.7;margin:10px 0 12px}
.staging-note{margin:12px 0 0;padding:10px 12px;border-left:4px solid #d97706;
background:#fff7e6;color:#7a4b00;font-size:14px;font-weight:700}
input[type=file]{width:100%;font-size:13px;padding:8px;border:1px solid #d9dce1;border-radius:6px;background:#fff;margin-bottom:8px}
#uploadProgress{display:block;width:100%;height:8px;margin:12px 0 4px;accent-color:#1a5fb4}
#uploadProgress[hidden]{display:none}
#uploadDetails{font-size:12px;color:#646a73;min-height:1.7em}
button{font:inherit;font-size:13px;padding:8px 16px;margin:6px 6px 0 0;border:1px solid #1a5fb4;
background:#1a5fb4;color:#fff;border-radius:6px;cursor:pointer}
button.ghost{background:#fff;color:#1a5fb4}
button:disabled{background:#a8bccf;border-color:#a8bccf;cursor:default}
#status{font-size:13px;margin-top:12px;color:#1f2329;line-height:1.6}
.bar{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.prow{margin-top:14px}
.prow label{display:block;font-size:13px;margin-bottom:6px}
.prow label em{font-style:normal;color:#8f959e;font-size:12px}
.prow input[type=text]{width:100%;font-size:13px;padding:8px 10px;border:1px solid #d9dce1;border-radius:6px;background:#fff;color:#1f2329}
.prow input[type=text]:focus{outline:none;border-color:#1a5fb4}
.prow input[type=checkbox]{width:16px;height:16px;flex:none}
#qr{display:inline-block;padding:10px;background:#fff;border:1px solid #e5e6eb;border-radius:8px;
cursor:zoom-in;transition:transform .15s,box-shadow .15s}
#qr:hover{transform:scale(1.03);box-shadow:0 4px 16px rgba(31,35,41,.12)}
#qr img,#qr canvas{display:block}
button.primary{background:#1a5fb4;color:#fff}
#pathMsg.ok{color:#1a7f42}
#pathMsg.err{color:#c0362c}
/* 二维码放大浮层 */
#qrMask{position:fixed;inset:0;background:rgba(15,18,22,.72);display:none;
align-items:center;justify-content:center;padding:24px;z-index:50}
#qrMask.on{display:flex}
#qrBox{background:#fff;border-radius:16px;padding:20px;text-align:center;max-width:94vw}
#qrBig{display:inline-block}
#qrBig img,#qrBig canvas{display:block}
#qrBigUrl{font-family:Consolas,Menlo,monospace;color:#1a5fb4;font-size:13px;
margin-top:12px;word-break:break-all;max-width:76vw}
#qrBigHint{color:#8f959e;font-size:12px;margin-top:6px}
.urlrow{display:flex;align-items:center;gap:8px;justify-content:center;flex-wrap:wrap;margin:12px 0 4px}
.urlrow .url{font-family:Consolas,Menlo,monospace;color:#1a5fb4;font-size:15px;word-break:break-all}
.urlrow button{margin:0}
@media (max-width:520px){
  .wrap{padding:20px 14px 40px}
  h1{font-size:20px}
  .card{padding:16px}
  .files li{padding:13px 2px}
  .files a{font-size:15px}
  .files input[type=checkbox]{width:20px;height:20px}
  button{padding:10px 16px;font-size:14px}
  .urlrow .url{font-size:13px}
}
"""

SHARE_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title><style>__CSS__</style></head><body><div class="wrap">
<h1>__TITLE__</h1>
__BODY__
</div>
<script>
function checkedNames(){
  var boxes=document.querySelectorAll('.files input[type=checkbox]:checked');
  var a=[];for(var i=0;i<boxes.length;i++)a.push(boxes[i].value);return a;
}
var zipBtn=document.getElementById('zipBtn');
if(zipBtn){
function zipLabel(){
  var n=checkedNames().length;
  zipBtn.textContent=n?('打包下载（'+n+'）'):'全部打包下载';
}
zipBtn.onclick=function(){
  var names=checkedNames();
  var q=names.map(function(n){return 'name='+encodeURIComponent(n)}).join('&');
  window.location.href='/zip'+(q?('?'+q):'');
};
document.querySelectorAll('.files input[type=checkbox]').forEach(function(b){
  b.addEventListener('change',zipLabel);
});
zipLabel();
}
var send=document.getElementById('send');
if(send){
var input=document.getElementById('file');
var status=document.getElementById('status');
var details=document.getElementById('uploadDetails');
var progress=document.getElementById('uploadProgress');
var cancel=document.getElementById('cancelUpload');
var MAX_UPLOAD_SIZE=500*1024*1024;
var request=null,queue=[],current=0,doneCount=0,failed=[],cancelled=false;
function formatBytes(bytes){
  if(bytes<1024)return bytes+' B';
  if(bytes<1048576)return (bytes/1024).toFixed(1)+' KB';
  return (bytes/1048576).toFixed(1)+' MB';
}
function finish(){
  request=null;send.disabled=false;input.disabled=false;cancel.hidden=true;
  progress.hidden=true;details.textContent='';
  var parts=[];
  if(doneCount)parts.push('已上传 '+doneCount+' 个文件');
  if(cancelled)parts.push('已取消');
  if(failed.length)parts.push('失败：'+failed.join('；'));
  status.textContent=parts.join('，')||'没有可上传的文件';
}
function next(){
  if(cancelled||current>=queue.length){finish();return;}
  var f=queue[current];current++;
  var fd=new FormData();
  fd.append('file',f);
  request=new XMLHttpRequest();
  var started=Date.now();
  progress.hidden=false;progress.value=0;
  request.upload.onprogress=function(event){
    if(!event.lengthComputable)return;
    var elapsed=Math.max((Date.now()-started)/1000,0.001);
    var percent=event.total?Math.floor(event.loaded/event.total*100):0;
    progress.value=percent;
    details.textContent=current+'/'+queue.length+' · '+f.name+' · '+percent+'% · '+
      formatBytes(Math.round(event.loaded/elapsed))+'/秒';
  };
  request.onload=function(){
    var result,code=request.status;
    try{result=JSON.parse(request.responseText);}catch(error){result=null;}
    request=null;
    if(code>=200&&code<300&&result&&result.ok){doneCount++;}
    else{failed.push(f.name+'（'+(result&&result.msg?result.msg:'HTTP '+code)+'）');}
    next();
  };
  request.onerror=function(){
    request=null;
    failed.push(f.name+'（网络连接中断）');
    next();
  };
  request.onabort=function(){request=null;finish();};
  request.open('POST','/upload');
  request.send(fd);
}
send.onclick=function(){input.value='';input.click();};
input.onchange=function(){
  if(!input.files||!input.files.length)return;
  queue=[];failed=[];doneCount=0;current=0;cancelled=false;
  for(var i=0;i<input.files.length;i++){
    var f=input.files[i];
    if(f.size>MAX_UPLOAD_SIZE){failed.push('「'+f.name+'」超过 500 MB，传不了');}
    else queue.push(f);
  }
  if(!queue.length){status.textContent=failed.join('；');return;}
  send.disabled=true;input.disabled=true;cancel.hidden=false;
  status.textContent='';
  next();
};
cancel.onclick=function(){cancelled=true;if(request)request.abort();else finish();};
}
</script></body></html>"""

DOWNLOAD_CARD = """<div class="card">
<div class="bar"><h2 style="margin:0">下载文件</h2>__ZIPBTN__</div>
<ul class="files">__FILES__</ul>
</div>"""

UPLOAD_CARD = """<div class="card">
<h2>上传文件给发布方</h2>
<input type="file" id="file" multiple hidden>
<button id="send" type="button">选择文件上传</button>
<button id="cancelUpload" class="ghost" type="button" hidden>取消</button>
<div id="status" role="status" aria-live="polite"></div>
<progress id="uploadProgress" max="100" value="0" hidden aria-label="上传进度"></progress>
<div id="uploadDetails"></div>
</div>"""

CONTROL_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>局域网传文件 · 发布方</title><style>__CSS__</style></head><body><div class="wrap">
<h1>局域网传文件</h1>
<div class="sub">只有这台电脑能打开本页</div>

<div class="card" style="text-align:center">
<div id="netArea">
<div id="qr" title="点击放大" tabindex="0" role="button" aria-label="放大二维码"></div>
<div class="urlrow"><span class="url" id="url">—</span><button id="copy" type="button" class="ghost">复制</button><span class="hint" id="copyMsg" style="margin:0"></span></div>
<div id="lanBtns" style="margin:0 0 6px"></div>
<div class="hint" style="margin:2px 0 0">对方扫码即可下载、上传</div>
</div>
<div id="noNet" hidden style="padding:24px 0;color:#646a73;font-size:14px">
电脑没有连接网络，连上 WiFi 后自动出现二维码</div>
</div>

<div class="card" style="text-align:left">
<h2>文件夹</h2>
<div class="prow">
<label>共享目录 <em>— 对方下载</em></label>
<div style="display:flex;gap:8px">
<input type="text" id="sharePath" spellcheck="false" style="flex:1">
<button type="button" id="pickShare">选择文件夹</button>
</div>
<div class="staging-note">暂存区：__STAGING_DIR_NAME__</div>
<span class="hint" id="shareMsg"></span>
</div>
<div class="prow">
<label>接收目录 <em>— 对方上传到这里</em></label>
<div style="display:flex;gap:8px">
<input type="text" id="inboxPath" spellcheck="false" style="flex:1">
<button type="button" id="pickInbox">选择文件夹</button>
</div>
<span class="hint" id="inboxMsg"></span>
</div>
<div class="prow" style="display:flex;gap:20px;flex-wrap:wrap;align-items:center">
<label style="font-size:13px;display:flex;align-items:center;gap:6px;margin:0"><input type="checkbox" id="shareOn"> 开放下载</label>
<label style="font-size:13px;display:flex;align-items:center;gap:6px;margin:0"><input type="checkbox" id="inboxOn"> 开放上传</label>
<span class="hint" id="switchMsg"></span>
</div>
</div>

<div class="card" style="text-align:left">
<div class="bar"><h2 style="margin:0">收到的文件（__INBOX_COUNT__）</h2>
<span>
<button id="viewInbox" type="button" class="ghost">查看</button>
<button id="openInbox" type="button" class="ghost">打开文件夹</button>
<span class="hint" id="inboxCardMsg" style="margin-left:4px"></span>
</span></div>
</div>

<div class="card" style="text-align:left">
<button id="stop" type="button" class="ghost" style="color:#a32d2d;border-color:#e5e6eb">停止服务</button>
</div>

<div class="foot" style="margin-top:16px;color:#8f959e;font-size:12px;line-height:1.8">
对方打不开：防火墙弹窗选「允许访问」；校园、酒店 WiFi 请改用手机热点。</div>
</div>
<div id="qrMask"><div id="qrBox"><div id="qrBig"></div><div id="qrBigUrl"></div>
<div id="qrBigHint">点击空白处关闭</div></div></div>
<script>__QRJS__</script>
<script>
var LAN_URLS = __LAN_URLS__;
var cur = 0;
var shareEl = document.getElementById('sharePath');
var inboxEl = document.getElementById('inboxPath');
var shareOnEl = document.getElementById('shareOn');
var inboxOnEl = document.getElementById('inboxOn');
var shareMsgEl = document.getElementById('shareMsg');
var inboxMsgEl = document.getElementById('inboxMsg');
var switchMsgEl = document.getElementById('switchMsg');
var applied = null;

function setApplied(d) {
  applied = { share: d.share, inbox: d.inbox, shareOn: d.shareOn, inboxOn: d.inboxOn };
  shareEl.value = d.share;
  inboxEl.value = d.inbox;
  shareOnEl.checked = d.shareOn;
  inboxOnEl.checked = d.inboxOn;
}
function say(el, t, cls) { el.textContent = t; el.className = 'hint' + (cls ? ' ' + cls : ''); }
function apply(patch, el, revert) {
  fetch('/settings/paths', { method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch)
  }).then(function(r){return r.json();}).then(function(d){
    if (d && d.ok) {
      setApplied(d);
      say(el, '已生效', 'ok');
    } else {
      say(el, (d && d.msg) || '没有生效', 'err');
      if (revert) revert();
    }
  }).catch(function(e){
    say(el, '没有生效：' + e, 'err');
    if (revert) revert();
  });
}

function draw(i) {
  cur = i;
  document.getElementById('netArea').hidden = false;
  document.getElementById('noNet').hidden = true;
  var box = document.getElementById('qr'); box.innerHTML = '';
  new QRCode(box, { text: LAN_URLS[i], width: 240, height: 240,
    colorDark: '#1f2329', colorLight: '#ffffff', correctLevel: QRCode.CorrectLevel.M });
  document.getElementById('url').textContent = LAN_URLS[i];
  var bs = document.getElementById('lanBtns'), h = '';
  if (LAN_URLS.length > 1) {
    h = '<span class="hint" style="margin-right:4px">手机打不开？换一个地址：</span>';
    LAN_URLS.forEach(function(u, j) {
      var host = new URL(u).host;
      h += '<button type="button" style="' + (j === i ? 'background:#1a5fb4;color:#fff;' : '') + '" onclick="draw(' + j + ')">' + host + '</button>';
    });
  }
  bs.innerHTML = h;
}
function showNoNet() {
  document.getElementById('netArea').hidden = true;
  document.getElementById('noNet').hidden = false;
}

function pick(field) {
  var el = field === 'share' ? shareMsgEl : inboxMsgEl;
  say(el, '请在弹出的窗口里选择文件夹…', '');
  fetch('/settings/pick', { method: 'POST',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ field: field })
  }).then(function(r){return r.json();}).then(function(d){
    if (d && d.ok && d.path) {
      if (!applied) {
        applied = { share: d.share, inbox: d.inbox,
                    shareOn: d.shareOn, inboxOn: d.inboxOn };
      }
      applied[field] = d.path;
      if (field === 'share') shareEl.value = d.path; else inboxEl.value = d.path;
      say(el, '已生效', 'ok');
    } else say(el, (d && d.msg) || '未选择', '');
  }).catch(function(e){ say(el, '选择失败：' + e, 'err'); });
}
shareEl.addEventListener('change', function(){
  if (!applied) return;
  apply({ share: shareEl.value }, shareMsgEl, function(){ shareEl.value = applied.share; });
});
inboxEl.addEventListener('change', function(){
  if (!applied) return;
  apply({ inbox: inboxEl.value }, inboxMsgEl, function(){ inboxEl.value = applied.inbox; });
});
shareEl.addEventListener('keydown', function(e){ if (e.key === 'Enter') { e.preventDefault(); shareEl.blur(); } });
inboxEl.addEventListener('keydown', function(e){ if (e.key === 'Enter') { e.preventDefault(); inboxEl.blur(); } });
shareOnEl.addEventListener('change', function(){
  if (!applied) return;
  apply({ shareOn: shareOnEl.checked }, switchMsgEl, function(){ shareOnEl.checked = applied.shareOn; });
});
inboxOnEl.addEventListener('change', function(){
  if (!applied) return;
  apply({ inboxOn: inboxOnEl.checked }, switchMsgEl, function(){ inboxOnEl.checked = applied.inboxOn; });
});
document.getElementById('pickShare').onclick = function(){ pick('share'); };
document.getElementById('pickInbox').onclick = function(){ pick('inbox'); };
var copyMsgEl = document.getElementById('copyMsg');
document.getElementById('copy').onclick = function(){
  var t = LAN_URLS[cur];
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(t).then(function(){ say(copyMsgEl, '已复制', 'ok'); });
  } else prompt('手动复制：', t);
};
document.getElementById('viewInbox').onclick = function(){ window.location.href = '/inbox'; };
document.getElementById('openInbox').onclick = function(){
  fetch('/inbox/open', { method: 'POST' }).then(function(r){return r.json();}).then(function(d){
    say(document.getElementById('inboxCardMsg'), (d && d.ok) ? '已打开' : ((d && d.msg) || '打不开'), d && d.ok ? 'ok' : 'err');
  }).catch(function(e){ say(document.getElementById('inboxCardMsg'), '打不开：' + e, 'err'); });
};
document.getElementById('stop').onclick = function(){
  if (!confirm('确定停止服务吗？停止后需要重新双击程序才能再次使用。')) return;
  fetch('/shutdown', { method: 'POST' }).then(function(){ document.body.innerHTML = '<div class="wrap"><h1>已停止</h1><div class="sub">可以关掉这个页面了。</div></div>'; });
};

var mask = document.getElementById('qrMask');
function openBig() {
  var box = document.getElementById('qrBig');
  box.innerHTML = '';
  mask.className = 'on';
  var side = Math.min(Math.round(Math.min(window.innerWidth, window.innerHeight) * 0.62), 520);
  if (side < 220) side = 220;
  new QRCode(box, { text: LAN_URLS[cur], width: side, height: side,
    colorDark: '#1f2329', colorLight: '#ffffff', correctLevel: QRCode.CorrectLevel.M });
  document.getElementById('qrBigUrl').textContent = LAN_URLS[cur];
}
function closeBig() { mask.className = ''; }
var qrEl = document.getElementById('qr');
qrEl.onclick = openBig;
qrEl.onkeydown = function(e) {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openBig(); }
};
mask.onclick = function(e) { if (e.target === mask || e.target.id === 'qrBox') closeBig(); };
document.addEventListener('keydown', function(e) { if (e.key === 'Escape') closeBig(); });

fetch('/settings/paths').then(function(r){return r.json();}).then(function(d){
  if (d && d.ok) {
    setApplied(d);
  }
});
if (LAN_URLS.length) {
  draw(0);
} else {
  showNoNet();
  var lanTimer = setInterval(function(){
    fetch('/lan').then(function(r){return r.json();}).then(function(d){
      // 地址一到就停：再轮下去每 5 秒重画一次，把已选的地址又弹回第一个
      if (d && d.ok && d.urls && d.urls.length) { LAN_URLS = d.urls; draw(0); clearInterval(lanTimer); }
    }).catch(function(){});
  }, 5000);
}
</script></body></html>"""


INBOX_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>收到的文件（仅本机）</title><style>__CSS__</style></head><body><div class="wrap">
<h1>收到的文件</h1>
<div class="sub">只有这台电脑能看到此页面 · 接收方看不到，也删不掉</div>
<div class="card"><ul class="files">__ROWS__</ul></div>
<div class="foot" style="color:#8f959e;font-size:12px;line-height:1.8;margin-top:16px">
文件实际存放位置：<code>__INBOX__</code><br>也可以直接在资源管理器里打开这个文件夹取文件。同名文件会自动加序号，不会覆盖。</div>
</div></body></html>"""


class Handler(http.server.SimpleHTTPRequestHandler):
    def translate_path(self, path):
        translated = super().translate_path(path)
        if path_is_within_directory(translated, SHARE):
            return translated
        return os.path.join(SHARE, ".invalid-share-path-" + uuid.uuid4().hex)

    def end_headers(self):
        path = urllib.parse.urlsplit(self.path).path
        is_download = ((not path.endswith("/") and not path.startswith("/inbox"))
                       or path.startswith("/inbox/download") or path == "/zip")
        if is_download and not getattr(self, "_error_page", False):
            self.send_header("Content-Disposition", "attachment")
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        """错误页：中文小页面 + 返回链接，不让浏览器把错误页当附件下载。"""
        if code == 403:
            text = ("发布方暂时关闭了下载" if message == "Sharing disabled"
                    else "只能在发布方的电脑上打开")
        elif code == 404:
            text = "文件不存在或已移走"
        else:
            text = "出错了，请重试"
        payload = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
                   '<meta name="viewport" content="width=device-width,initial-scale=1">'
                   '<title>%d</title><style>%s</style></head><body><div class="wrap">'
                   '<div class="card" style="margin-top:40px;text-align:center">'
                   '<div style="font-size:15px;margin-bottom:14px">%s</div>'
                   '<a href="/" style="color:#1a5fb4">返回</a>'
                   '</div></div></body></html>'
                   % (code, PAGE_CSS, html.escape(text))).encode("utf-8")
        self.close_connection = True
        self._error_page = True
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            self._error_page = False

    def log_message(self, fmt, *args):
        sys.stderr.write("[访问] %s - %s\n" % (self.address_string(), fmt % args))

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def send_html(self, text, status=200):
        payload = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def list_directory(self, path):
        """子文件夹的浏览页：同样遵守隐藏规则（父类原始实现会把隐藏文件列出来）。"""
        try:
            entries = sorted(os.listdir(path), key=str.lower)
        except OSError:
            self.send_error(404, "No permission to list directory")
            return None
        rows = []
        for name in entries:
            if is_hidden(name):
                continue
            full = os.path.join(path, name)
            is_dir = os.path.isdir(full)
            href = urllib.parse.quote(name) + ("/" if is_dir else "")
            meta = "文件夹" if is_dir else fmt_size(os.path.getsize(full))
            rows.append('<li><a href="%s">%s</a><span class="meta">%s</span></li>'
                        % (href, html.escape(name + ("/" if is_dir else "")), meta))
        if not rows:
            rows.append('<li><span style="color:#8f959e;font-size:13px">'
                        '这个文件夹里没有可下载的文件</span></li>')
        title = os.path.basename(os.path.normpath(path)) or "文件列表"
        page = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>%s</title><style>%s</style></head><body><div class="wrap">'
                '<h1>%s</h1><div class="sub">'
                '<a href="../" style="color:#1a5fb4;text-decoration:none">← 返回上一级</a>'
                '</div><div class="card"><ul class="files">%s</ul></div>'
                '</div></body></html>'
                % (html.escape(title), PAGE_CSS, html.escape(title), "".join(rows)))
        self.send_html(page)
        return None

    def json_resp(self, ok, msg):
        payload = json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def json_cors(self, ok, msg, extra=None, status=200):
        """带跨域头的 JSON 响应：二维码卡片是 file:// 页面，需要这个才能读结果。"""
        data = {"ok": ok, "msg": msg}
        if extra:
            data.update(extra)
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def origin_ok(self):
        """只接受本机页面（控制台是同源 http://127.0.0.1:port，卡片页是 file:// → Origin null）
        或没有 Origin 的请求；别的网页想偷偷改会被挡掉。"""
        origin = self.headers.get("Origin")
        if origin in (None, "null", ""):
            return True
        host = self.headers.get("Host") or ""
        return origin in ("http://" + host, "https://" + host)

    def do_OPTIONS(self):
        if urllib.parse.urlsplit(self.path).path.startswith("/settings"):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    def serve_settings(self):
        if not self.is_local():
            return self.json_cors(False, "只有本机可以修改", status=403)
        return self.json_cors(True, "", {"share": SHARE, "inbox": INBOX,
                                         "shareOn": CFG["共享开关"],
                                         "inboxOn": CFG["接收开关"]})

    def settings_page(self, msg="", ok=True):
        """备用页面：浏览器不让卡片页跨域请求时，改用这个同源页面改目录。"""
        if not self.is_local():
            return self.send_error(403, "Forbidden")
        tip = ""
        if msg:
            tip = ('<div class="hint" style="color:%s;margin-bottom:12px">%s</div>'
                   % ("#1a7f42" if ok else "#c0362c", html.escape(msg)))
        page = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>文件夹设置</title><style>%s</style></head><body><div class="wrap">'
                '<h1>文件夹设置</h1>'
                '<div class="sub">改完点保存，立即生效，不用重启程序。</div>'
                '%s'
                '<form class="card" method="post" action="/settings/save">'
                '<h2>共享目录</h2><div class="hint">接收方下载这里面的文件</div>'
                '<div class="staging-note">暂存区：__STAGING_DIR_NAME__</div>'
                '<input type="text" name="share" value="%s" style="width:100%%;font-size:13px;'
                'padding:8px 10px;border:1px solid #d9dce1;border-radius:6px;margin-bottom:16px">'
                '<h2>接收目录</h2><div class="hint">接收方上传的文件存到这里</div>'
                '<input type="text" name="inbox" value="%s" style="width:100%%;font-size:13px;'
                'padding:8px 10px;border:1px solid #d9dce1;border-radius:6px;margin-bottom:16px">'
                '<div style="display:flex;gap:20px;flex-wrap:wrap;font-size:13px;margin-bottom:16px">'
                '<label><input type="checkbox" name="shareOn"%s> 开放下载</label>'
                '<label><input type="checkbox" name="inboxOn"%s> 开放上传</label>'
                '<span style="color:#8f959e;font-size:12px">不勾选 = 对方页面上不出现这一栏</span>'
                '</div>'
                '<button type="submit" hidden>保存并生效</button>'
                '</form></div><script>(function(){'
                'var form=document.querySelector("form"),button=form.querySelector("button");'
                'var fields=Array.prototype.slice.call(form.querySelectorAll("input"));'
                'var initial=fields.map(function(field){return field.type==="checkbox"?field.checked:field.value;});'
                'function update(){button.hidden=fields.every(function(field,i){'
                'return (field.type==="checkbox"?field.checked:field.value)===initial[i];'
                '});}'
                'fields.forEach(function(field){field.addEventListener("input",update);'
                'field.addEventListener("change",update);});update();})();</script>'
                '</body></html>'
                % (PAGE_CSS, tip, html.escape(SHARE, quote=True),
                   html.escape(INBOX, quote=True),
                   " checked" if CFG["共享开关"] else "",
                   " checked" if CFG["接收开关"] else ""))
        self.send_html(page.replace("__STAGING_DIR_NAME__", STAGING_DIR_NAME))

    def handle_settings_save(self):
        global SHARE, INBOX
        if not self.is_local():
            return self.send_error(403, "Forbidden")
        origin = self.headers.get("Origin")
        host = self.headers.get("Host") or ""
        allowed = (None, "null", "", "http://" + host, "https://" + host)
        if origin not in allowed:
            return self.send_error(403, "Forbidden")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 65536:
            return self.settings_page("请求内容为空", False)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        form = urllib.parse.parse_qs(raw)

        new_share, new_inbox = SHARE, INBOX
        errors = []
        share_raw = (form.get("share") or [""])[0].strip()
        inbox_raw = (form.get("inbox") or [""])[0].strip()
        if share_raw:
            path, err = normalize_dir(share_raw)
            if err:
                errors.append("共享目录：" + err)
            else:
                new_share = path
        if inbox_raw:
            path, err = normalize_dir(inbox_raw)
            if err:
                errors.append("接收目录：" + err)
            else:
                new_inbox = path
        if errors:
            return self.settings_page("；".join(errors), False)
        try:
            ensure_staging_dir(new_share)
        except OSError as e:
            return self.settings_page("共享目录中的暂存文件夹无法创建：%s" % e, False)
        SHARE, INBOX = new_share, new_inbox
        if share_raw:
            save_config_value("共享目录", SHARE)
        if inbox_raw:
            save_config_value("接收目录", INBOX)
        CFG["共享开关"] = "shareOn" in form
        CFG["接收开关"] = "inboxOn" in form
        save_config_value("共享开关", "是" if CFG["共享开关"] else "否")
        save_config_value("接收开关", "是" if CFG["接收开关"] else "否")
        sys.stderr.write("[设置] 共享目录 -> %s\n[设置] 接收目录 -> %s\n" % (SHARE, INBOX))
        return self.settings_page("已保存并生效，回到卡片页刷新即可看到新路径。", True)

    def handle_settings_paths(self):
        global SHARE, INBOX
        if not self.is_local():
            return self.json_cors(False, "只有本机可以修改", status=403)
        if not self.origin_ok():
            return self.json_cors(False, "来源不被允许", status=403)
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" not in ctype:
            return self.json_cors(False, "请求格式不正确", status=400)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 65536:
            return self.json_cors(False, "请求内容为空", status=400)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except Exception:
            return self.json_cors(False, "请求内容解析失败", status=400)
        if not isinstance(body, dict):
            return self.json_cors(False, "请求内容格式不正确", status=400)

        new_share, new_inbox = SHARE, INBOX
        errors = []
        share_raw = (body.get("share") or "").strip() if isinstance(body.get("share"), str) else ""
        inbox_raw = (body.get("inbox") or "").strip() if isinstance(body.get("inbox"), str) else ""
        if share_raw:
            path, err = normalize_dir(share_raw)
            if err:
                errors.append("共享目录：" + err)
            else:
                new_share = path
        if inbox_raw:
            path, err = normalize_dir(inbox_raw)
            if err:
                errors.append("接收目录：" + err)
            else:
                new_inbox = path
        if errors:
            return self.json_cors(False, "；".join(errors))
        try:
            ensure_staging_dir(new_share)
        except OSError as e:
            return self.json_cors(False, "共享目录中的暂存文件夹无法创建：%s" % e)

        SHARE, INBOX = new_share, new_inbox
        # 只在真正改了路径时才写回，避免把默认目录以绝对路径固化（否则文件夹搬走后会失效）
        if share_raw:
            save_config_value("共享目录", SHARE)
        if inbox_raw:
            save_config_value("接收目录", INBOX)
        for key, cfg_key in (("shareOn", "共享开关"), ("inboxOn", "接收开关")):
            if key in body:
                val = body[key]
                if isinstance(val, str):
                    on = val.strip() not in ("否", "no", "false", "0", "False", "")
                else:
                    on = bool(val)
                CFG[cfg_key] = on
                save_config_value(cfg_key, "是" if on else "否")
        sys.stderr.write("[设置] 共享目录 -> %s\n[设置] 接收目录 -> %s\n" % (SHARE, INBOX))
        return self.json_cors(True, "已生效", {"share": SHARE, "inbox": INBOX,
                                               "shareOn": CFG["共享开关"],
                                               "inboxOn": CFG["接收开关"]})

    def handle_settings_pick(self):
        """网页点「选择文件夹」→ 在本机弹出系统原生选择框，选完返回路径。"""
        global SHARE, INBOX
        if not self.is_local():
            return self.json_cors(False, "只有本机可以修改", status=403)
        if not self.origin_ok():
            return self.json_cors(False, "来源不被允许", status=403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace")) if length > 0 else {}
        except Exception:
            body = {}
        field = body.get("field") if isinstance(body, dict) else ""
        if field not in ("share", "inbox"):
            return self.json_cors(False, "参数错误")
        label = "共享目录" if field == "share" else "接收目录"
        picked = pick_folder("选择%s" % label)
        if not picked:
            return self.json_cors(False, "未选择")
        picked = os.path.abspath(picked)
        if field == "share":
            try:
                ensure_staging_dir(picked)
            except OSError as e:
                return self.json_cors(False, "共享目录中的暂存文件夹无法创建：%s" % e)
            SHARE = picked
            save_config_value("共享目录", SHARE)
        else:
            INBOX = picked
            save_config_value("接收目录", INBOX)
        sys.stderr.write("[设置] %s -> %s\n" % (label, picked))
        return self.json_cors(True, "已选好", {"path": picked,
                                               "share": SHARE, "inbox": INBOX})

    def handle_shutdown(self):
        if not self.is_local():
            return self.json_cors(False, "只有本机可以停止", status=403)
        self.json_cors(True, "正在停止…")
        def _stop():
            time.sleep(0.4)
            if SERVER is not None:
                SERVER.shutdown()
            os._exit(0)
        threading.Thread(target=_stop, daemon=True).start()

    def do_GET(self):
        refresh_config()
        self.directory = SHARE  # 目录可能被网页端改过，每次请求都用最新的
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == "/":
            # 发布方在本机打开的是控制台，其他人打开的是下载/上传页
            return self.serve_control() if self.is_local() else self.serve_share()
        if path == "/inbox":
            return self.serve_inbox()
        if path == "/inbox/download":
            return self.serve_inbox_download(parts.query)
        if path == "/zip":
            return self.serve_zip(parts.query)
        if path == "/settings/paths":
            return self.serve_settings()
        if path == "/settings":
            return self.settings_page()
        if path == "/lan":
            return self.serve_lan()
        if path_is_hidden(path):
            self.send_error(404, "Not found")
            return
        if not CFG["共享开关"]:
            self.send_error(403, "Sharing disabled")
            return
        range_header = get_range_header(self.headers)
        if range_header is not None:
            full = self.translate_path(self.path)
            if os.path.isfile(full):
                return self.serve_range_file(
                    full, range_header, self.guess_type(full)
                )
        return super().do_GET()

    def do_POST(self):
        refresh_config()
        self.directory = SHARE
        path = urllib.parse.urlsplit(self.path).path
        if path == "/upload":
            return self.handle_upload()
        if path == "/inbox/delete":
            return self.handle_delete()
        if path == "/inbox/open":
            return self.handle_inbox_open()
        if path == "/settings/paths":
            return self.handle_settings_paths()
        if path == "/settings/save":
            return self.handle_settings_save()
        if path == "/settings/pick":
            return self.handle_settings_pick()
        if path == "/shutdown":
            return self.handle_shutdown()
        self.send_error(404)

    def serve_share(self):
        share_on = CFG["共享开关"]
        inbox_on = CFG["接收开关"]
        body = ""
        if share_on:
            rows = []
            has_files = False
            try:
                names = sorted(os.listdir(SHARE))
            except OSError:
                names = []
            for name in names:
                if is_hidden(name):
                    continue
                full = os.path.join(SHARE, name)
                if not os.path.isdir(full) and not os.path.isfile(full):
                    continue
                q = urllib.parse.quote(name)
                is_dir = os.path.isdir(full)
                meta = "目录" if is_dir else fmt_size(os.path.getsize(full))
                box = "" if is_dir else ('<input type="checkbox" value="%s">' % html.escape(name, quote=True))
                if not is_dir:
                    has_files = True
                rows.append('<li>%s<a href="%s">%s</a><span class="meta">%s</span></li>'
                            % (box, q, html.escape(name), meta))
            if not rows:
                rows.append('<li style="color:#8f959e;font-size:13px">（发布方还没有放文件）</li>')
            zipbtn = ('<button class="ghost" id="zipBtn" type="button">全部打包下载</button>'
                      if has_files else "")
            body += (DOWNLOAD_CARD.replace("__FILES__", "".join(rows))
                                  .replace("__ZIPBTN__", zipbtn))
        else:
            body += ('<div class="card" style="color:#646a73;font-size:14px">'
                     '发布方暂时关闭了下载。</div>')
        if inbox_on:
            body += UPLOAD_CARD
        else:
            body += ('<div class="card" style="color:#646a73;font-size:14px">'
                     '发布方暂时关闭了上传。</div>')
        if share_on and inbox_on:
            title = "文件下载与上传"
        elif share_on:
            title = "文件下载"
        elif inbox_on:
            title = "文件上传"
        else:
            title = "局域网传文件"
        page = (SHARE_PAGE.replace("__CSS__", PAGE_CSS)
                          .replace("__TITLE__", title)
                          .replace("__BODY__", body))
        self.send_html(page)

    def serve_control(self):
        urls = ["http://%s:%d/" % (ip, self.server.server_port) for ip in lan_ips()]
        try:
            inbox_n = len([n for n in os.listdir(INBOX)
                           if os.path.isfile(os.path.join(INBOX, n))])
        except OSError:
            inbox_n = 0
        page = (CONTROL_PAGE.replace("__CSS__", PAGE_CSS)
                            .replace("__STAGING_DIR_NAME__", STAGING_DIR_NAME)
                            .replace("__QRJS__", QRJS)
                            .replace("__INBOX_COUNT__", str(inbox_n))
                            .replace("__LAN_URLS__", json.dumps(urls, ensure_ascii=False))
                            .replace("__PORT__", str(self.server.server_port)))
        self.send_html(page)

    def serve_lan(self):
        """控制台页断网时的自动重查：返回当前的局域网地址列表（只给本机）。"""
        if not self.is_local():
            return self.json_cors(False, "只有本机可以查看", status=403)
        urls = ["http://%s:%d/" % (ip, self.server.server_port) for ip in lan_ips()]
        return self.json_cors(True, "", {"urls": urls})

    def serve_zip(self, query):
        if not CFG["共享开关"]:
            self.send_error(403, "Sharing disabled")
            return
        names = urllib.parse.parse_qs(query).get("name", [])
        if not names:
            # 「全部打包下载」不带参数：把共享目录下的文件都打进去
            try:
                names = [n for n in sorted(os.listdir(SHARE))
                         if not is_hidden(n) and os.path.isfile(os.path.join(SHARE, n))]
            except OSError:
                names = []
        response_started = False
        try:
            with tempfile.TemporaryFile(mode="w+b") as archive:
                count = 0
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                    for name in names:
                        safe = sanitize(name)
                        full = os.path.join(SHARE, safe)
                        if (
                            not path_is_within_directory(full, SHARE)
                            or not os.path.isfile(full)
                            or is_hidden(safe)
                        ):
                            continue
                        zf.write(full, arcname=safe)
                        count += 1
                if not count:
                    self.send_error(404, "Not found")
                    return

                archive.seek(0, os.SEEK_END)
                size = archive.tell()
                archive.seek(0)
                response_started = True
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                while True:
                    chunk = archive.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as e:
            sys.stderr.write("[ZIP] 创建或发送压缩包失败：%s\n" % e)
            if not response_started:
                self.send_error(500, "Unable to create ZIP archive")

    def serve_inbox(self):
        if not self.is_local():
            self.send_error(403, "Local only")
            return
        rows = []
        try:
            names = sorted(os.listdir(INBOX))
        except OSError:
            names = []
        for name in names:
            full = os.path.join(INBOX, name)
            if not os.path.isfile(full):
                continue
            q = urllib.parse.quote(name)
            size = fmt_size(os.path.getsize(full))
            rows.append(
                '<li><a href="/inbox/download?name=%s">%s</a><span class="meta">%s</span>'
                '<form method="post" action="/inbox/delete" '
                'onsubmit="return confirm(\'删除这个文件？\')">'
                '<input type="hidden" name="name" value="%s">'
                '<button type="submit" style="color:#a32d2d">删除</button></form></li>'
                % (q, html.escape(name), size, html.escape(name, quote=True)))
        body = "".join(rows) if rows else '<li style="color:#8f959e;font-size:13px">（还没有收到文件）</li>'
        page = (INBOX_PAGE.replace("__CSS__", PAGE_CSS)
                          .replace("__ROWS__", body)
                          .replace("__INBOX__", html.escape(INBOX)))
        self.send_html(page)

    def serve_inbox_download(self, query):
        if not self.is_local():
            self.send_error(403, "Local only")
            return
        name = urllib.parse.parse_qs(query).get("name", [""])[0]
        full = os.path.join(INBOX, sanitize(name))
        if not os.path.isfile(full):
            self.send_error(404, "Not found")
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        range_header = get_range_header(self.headers)
        if range_header is not None:
            return self.serve_range_file(full, range_header, ctype, INBOX)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(os.path.getsize(full)))
        self.end_headers()
        with open(full, "rb") as f:
            try:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def serve_range_file(self, full, range_header, content_type, root=None):
        if root is None:
            root = SHARE
        if not path_is_within_directory(full, root):
            self.send_error(404, "Not found")
            return
        try:
            stream = open(full, "rb")
        except OSError:
            self.send_error(404, "Not found")
            return
        with stream:
            size = os.fstat(stream.fileno()).st_size
            try:
                start, end = parse_byte_range(range_header, size)
            except ValueError:
                self.send_response(416)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Content-Length", str(length))
            self.end_headers()
            try:
                stream.seek(start)
                remaining = length
                while remaining:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def handle_upload(self):
        if not CFG["接收开关"]:
            return self.json_resp(False, "发布方已关闭上传")
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return self.json_resp(False, "请求长度错误")
        if length <= 0:
            return self.json_resp(False, "空请求")
        if length > MAX_UPLOAD:
            return self.json_resp(False, "文件太大（单次上限 500 MB），请分批传")
        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("multipart/form-data"):
            return self.json_resp(False, "上传格式错误")
        if not UPLOAD_SEMAPHORE.acquire(timeout=120):
            self.close_connection = True
            return self.json_resp(False, "当前上传较多，请稍后重试")
        try:
            saved = _save_multipart_upload(self.rfile, length, ctype, INBOX)
        except EOFError:
            self.close_connection = True
            return
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            return
        except Exception as e:
            self.close_connection = True
            return self.json_resp(False, "上传失败：%s" % e)
        finally:
            UPLOAD_SEMAPHORE.release()
        if not saved:
            return self.json_resp(False, "没有识别到文件")
        msg_text = "已收到 %d 个文件：%s" % (len(saved), "、".join(saved[:3]))
        if len(saved) > 3:
            msg_text += " 等"
        return self.json_resp(True, msg_text)

    def handle_inbox_open(self):
        """控制台「打开文件夹」：在本机资源管理器里打开接收目录（只允许本机 + 同源请求）。"""
        if not self.is_local():
            return self.json_cors(False, "只有本机可以打开", status=403)
        if not self.origin_ok():
            return self.json_cors(False, "来源不被允许", status=403)
        try:
            os.startfile(INBOX)
        except OSError as e:
            return self.json_resp(False, "打不开：%s" % e)
        return self.json_resp(True, "已打开")

    def handle_delete(self):
        if not self.is_local():
            self.send_error(403, "Local only")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8", "replace")
            name = urllib.parse.parse_qs(body).get("name", [""])[0]
            full = os.path.join(INBOX, sanitize(name))
            if os.path.isfile(full):
                os.remove(full)
        except Exception:
            pass
        self.send_response(302)
        self.send_header("Location", "/inbox")
        self.end_headers()


def pick_port(start):
    for port in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    raise RuntimeError("8000-8019 端口都被占用了")


def main():
    global SERVER, QRJS
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    resolve_paths()
    port = pick_port(PORT)
    ips = lan_ips()
    urls = ["http://%s:%d/" % (ip, port) for ip in ips]
    if not urls:
        urls = ["http://127.0.0.1:%d/" % port]

    try:
        with open(os.path.join(RES_DIR, "qrcode.min.js"), "r", encoding="utf-8") as f:
            QRJS = f.read()
    except OSError:
        QRJS = ""

    handler = functools.partial(Handler, directory=SHARE)
    SERVER = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()

    print("=" * 60)
    print("  共享目录：" + SHARE)
    print("  收到文件：" + INBOX + "  （仅本机可见）")
    print("  服务端口：" + str(port))
    if port != PORT:
        print("  [!] %d 端口被占用（多半是上次的程序没退出），本次改用 %d。" % (PORT, port))
    print("  发布方网址（发给接收方或扫码）：")
    for u in urls:
        print("      " + u)
    print("  控制台（仅本机）：http://127.0.0.1:%d/" % port)
    print("  开关状态：下载 %s · 上传 %s"
          % ("开" if CFG["共享开关"] else "关",
             "开" if CFG["接收开关"] else "关"))
    print("  首次运行若被防火墙拦截，请选择「允许访问」/ 专用网络。")
    print("  停止服务：在控制台网页点「停止服务」，或直接关掉本程序。")
    print("=" * 60)

    webbrowser.open("http://127.0.0.1:%d/" % port)
    try:
        while True:
            threading.Event().wait(3600)
    except KeyboardInterrupt:
        SERVER.shutdown()


if __name__ == "__main__":
    main()
