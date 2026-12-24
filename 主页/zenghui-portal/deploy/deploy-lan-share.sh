#!/bin/bash
# 局域网传文件上线脚本（通用版，与版本号无关）
#   资源版本号与绿色版包名从包内 index.html 读出，不写死。
#   页面自检不比文本标记：把 https 返回的文件与包内文件比 sha256。
#   流程：核对包 → 备份恰好要动的文件 → 换 app.py 自检（失败回滚）
#         → 覆盖页面文件（index.html 最后）→ https 自检（失败：页面和 app.py 都回滚）
#   注意：set -o pipefail 下不要把大输出管道进 grep -q（SIGPIPE 会被误判为失败），
#         大文件一律先落盘再比对。
# nginx、systemd unit、site.css、其他页面都不动；旧 zip 留在服务器上，旧链接继续可用。
# 约定：/tmp/lan-share-rel.tar.gz 已上传，内含（相对 zenghui-portal/）：
#   site/tools/lan-share/{index.html, direct.js, qrcode.min.js, <绿色版 zip>}
#   tools-signal/app.py、tools/smoke_blobs.py、tools/smoke_signal.py
set -uo pipefail

TS=$(date +%Y%m%d-%H%M%S)
B=/root/zh-lan-share-$TS
WWW=/opt/zenghui-home/www
APP=/opt/tools-signal
STORE=/opt/tools-signal/store
U=/tmp/up-lan-share
CHK=/tmp/lan-share-selfchk
log() { echo "[$(date +%H:%M:%S)] $*"; }
fail() { log "!!! $*"; exit 2; }

log "1/5 解包与核对"
rm -rf "$U" && mkdir -p "$U"
tar xzf /tmp/lan-share-rel.tar.gz -C "$U" || fail "解包失败"
PAGE_DIR="$U/site/tools/lan-share"
ASSET_VER=$(grep -o 'direct\.js?v=[0-9a-zA-Z]*' "$PAGE_DIR/index.html" | head -1 | sed 's/.*v=//')
ZIP_NAME=$(grep -o 'lan-share-[0-9][0-9.]*\.zip' "$PAGE_DIR/index.html" | head -1)
[ -n "$ASSET_VER" ] || fail "index.html 里读不到资源版本号"
[ -n "$ZIP_NAME" ] || fail "index.html 里读不到绿色版包名"
test -s "$PAGE_DIR/qrcode.min.js" || fail "缺 qrcode.min.js"
test -s "$PAGE_DIR/$ZIP_NAME" || fail "缺 $ZIP_NAME"
test ! -e "$U/site/selftest-direct.html" || fail "自测页混进包里了"
test ! -e "$PAGE_DIR/selftest-direct.html" || fail "自测页混进包里了"
python3 -m py_compile "$U/tools-signal/app.py" || fail "app.py 编译不过"
python3 -m py_compile "$U/tools/smoke_blobs.py" "$U/tools/smoke_signal.py" || fail "冒烟脚本编译不过"
log "    页面版本 $ASSET_VER，绿色版 $ZIP_NAME"

log "2/5 备份恰好要动的文件到 $B"
mkdir -p "$B/lan-share"
for f in index.html direct.js qrcode.min.js "$ZIP_NAME"; do
  [ -e "$WWW/tools/lan-share/$f" ] && cp -a "$WWW/tools/lan-share/$f" "$B/lan-share/$f"
done
cp -a "$APP/app.py" "$B/app.py.orig"
log "    备份: $B"

rollback_app() {
  cp -a "$B/app.py.orig" "$APP/app.py"
  systemctl restart tools-signal
}
rollback_pages() {
  for f in index.html direct.js qrcode.min.js "$ZIP_NAME"; do
    if [ -e "$B/lan-share/$f" ]; then cp -a "$B/lan-share/$f" "$WWW/tools/lan-share/$f"
    else rm -f "$WWW/tools/lan-share/$f"; fi
  done
}

log "3/5 换信令服务并自检（失败自动回滚 app.py）"
cp -a "$U/tools-signal/app.py" "$APP/app.py"
chmod 644 "$APP/app.py"
systemctl restart tools-signal
sleep 2
if ! systemctl is-active --quiet tools-signal; then
  rollback_app
  journalctl -u tools-signal -n 20 --no-pager
  fail "信令服务没起来，已回滚"
fi
HEALTH=$(curl -s -m 5 http://127.0.0.1:8768/health)
log "    /health $HEALTH"
if ! printf '%s' "$HEALTH" | grep -q '"relay":true'; then
  rollback_app
  fail "信令服务没开临时存放（health 里没有 relay:true），已回滚"
fi
python3 "$U/tools/smoke_blobs.py" --base http://127.0.0.1:8768 --store "$STORE" > "$U/smoke-blobs.log" 2>&1
if ! grep -q 'pass=True' "$U/smoke-blobs.log"; then
  cat "$U/smoke-blobs.log"
  rollback_app
  fail "临时存放接口冒烟没过，信令服务已回滚"
fi
python3 "$U/tools/smoke_signal.py" --base http://127.0.0.1:8768 --ips > "$U/smoke-signal.log" 2>&1
if ! grep -q 'PASS' "$U/smoke-signal.log"; then
  cat "$U/smoke-signal.log"
  rollback_app
  fail "信令接口冒烟没过，已回滚"
fi

log "4/5 覆盖页面文件（index.html 最后，避免半新半旧的组合被访客拿到）"
cp -a "$PAGE_DIR/qrcode.min.js" "$WWW/tools/lan-share/qrcode.min.js" || fail "复制 qrcode.min.js 失败"
cp -a "$PAGE_DIR/$ZIP_NAME"     "$WWW/tools/lan-share/$ZIP_NAME"     || fail "复制绿色版失败"
cp -a "$PAGE_DIR/direct.js"     "$WWW/tools/lan-share/direct.js"     || fail "复制 direct.js 失败"
cp -a "$PAGE_DIR/index.html"    "$WWW/tools/lan-share/index.html"    || fail "复制 index.html 失败"
chmod a+r "$WWW/tools/lan-share/index.html" "$WWW/tools/lan-share/direct.js" \
          "$WWW/tools/lan-share/qrcode.min.js" "$WWW/tools/lan-share/$ZIP_NAME"

log "5/5 经 https 自检：线上文件与包内文件比 sha256（失败：页面和 app.py 一起回滚）"
R="--resolve zenghui.online:443:127.0.0.1"
rm -rf "$CHK" && mkdir -p "$CHK"
BAD=""
for f in index.html direct.js "$ZIP_NAME"; do
  CODE=$(curl -sk -m 60 -o "$CHK/$f" -w '%{http_code}' $R "https://zenghui.online/tools/lan-share/$f")
  if [ "$CODE" != "200" ]; then
    log "    $f 线上回 $CODE"
    BAD="$BAD $f"
    continue
  fi
  LSHA=$(sha256sum "$PAGE_DIR/$f" | awk '{print $1}')
  RSHA=$(sha256sum "$CHK/$f" | awk '{print $1}')
  if [ "$LSHA" = "$RSHA" ]; then
    log "    $f sha256 一致（$ASSET_VER）"
  else
    log "    $f sha256 不一致：线上 $RSHA / 包内 $LSHA"
    BAD="$BAD $f"
  fi
done
if [ -n "$BAD" ]; then
  rollback_pages
  rollback_app
  fail "页面自检没过（$BAD），页面文件与信令服务都已回滚"
fi
echo "  经 nginx 的接口冒烟："
python3 "$U/tools/smoke_blobs.py" --base https://zenghui.online/tools/api | tail -1
python3 "$U/tools/smoke_signal.py" --base https://zenghui.online/tools/api | tail -1
echo "  服务状态："
systemctl is-active tools-signal nginx
curl -s -m 5 http://127.0.0.1:8768/health; echo

echo
log "完成；回滚："
log "  cp -a $B/lan-share/. $WWW/tools/lan-share/（或按文件名逐个还原；新 zip 没备份则 rm -f）"
log "  cp -a $B/app.py.orig $APP/app.py && systemctl restart tools-signal"
