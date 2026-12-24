#!/bin/bash
# 局域网传文件 v1.2.0 上线（2026-12-24：同意制中转 + 留存收紧 + 一键下载）
#   ① 服务器中转改为发文件一方同意才走（dt-relay 勾/「允许中转」，收回即停传并清密文）
#   ② 留存：房间按房主活跃过期、告别/超时/成员离开即清对应密文
#   ③ 下载改为点一下自动保存 + 排队 + 「全部下载」；请求队列化（queued）
#   ④ 绿色版升 v1.2.0（lan-share-1.2.0.zip），页面版本 20261224a
# nginx 沿用批次④的配置（内部下载通道 + 上传上限），本脚本不碰 nginx、不碰 systemd unit、
# 不碰 site.css、不碰其他页面。旧 zip（1.0.0 / 1.1.0）保留在服务器上，旧链接继续可用。
# 约定：/tmp/direct7-rel.tar.gz 已上传，内含（相对 zenghui-portal/）：
#   site/tools/lan-share/{index.html, direct.js, qrcode.min.js, lan-share-1.2.0.zip}
#   tools-signal/app.py、tools/smoke_blobs.py、tools/smoke_signal.py
set -uo pipefail

TS=$(date +%Y%m%d-%H%M%S)
B=/root/zh-direct7-$TS
WWW=/opt/zenghui-home/www
APP=/opt/tools-signal
STORE=/opt/tools-signal/store
U=/tmp/up7
log() { echo "[$(date +%H:%M:%S)] $*"; }
fail() { log "!!! $*"; exit 2; }

log "1/5 解包与核对"
rm -rf "$U" && mkdir -p "$U"
tar xzf /tmp/direct7-rel.tar.gz -C "$U" || fail "解包失败"
# 包内文件核对：必须是这一版的新代码、版本号正确、不带自测页
grep -q 'function setConsent' "$U/site/tools/lan-share/direct.js" || fail "direct.js 缺同意制中转"
grep -q '等对方允许服务器中转' "$U/site/tools/lan-share/direct.js" || fail "direct.js 缺中转等待文案"
grep -q 'function enqueueSave' "$U/site/tools/lan-share/direct.js" || fail "direct.js 缺自动保存队列"
grep -q 'def room_expired' "$U/tools-signal/app.py" || fail "app.py 缺房间过期判定"
grep -q 'def room_blobs_remove' "$U/tools-signal/app.py" || fail "app.py 缺密文清理"
grep -q 'id="dt-relay-ok"' "$U/site/tools/lan-share/index.html" || fail "页面缺「允许中转」按钮"
grep -q 'id="dt-dl-all"' "$U/site/tools/lan-share/index.html" || fail "页面缺「全部下载」"
grep -q 'id="dt-req-title"' "$U/site/tools/lan-share/index.html" || fail "页面缺接收确认卡"
grep -q 'v=20261224a' "$U/site/tools/lan-share/index.html" || fail "页面版本不是 20261224a"
grep -q 'lan-share-1.2.0.zip' "$U/site/tools/lan-share/index.html" || fail "页面没挂 1.2.0 绿色版"
test -s "$U/site/tools/lan-share/qrcode.min.js" || fail "缺 qrcode.min.js"
test -s "$U/site/tools/lan-share/lan-share-1.2.0.zip" || fail "缺 lan-share-1.2.0.zip"
test ! -e "$U/site/selftest-direct.html" || fail "自测页混进包里了"
test ! -e "$U/site/tools/lan-share/selftest-direct.html" || fail "自测页混进包里了"
python3 -m py_compile "$U/tools-signal/app.py" || fail "app.py 编译不过"
python3 -m py_compile "$U/tools/smoke_blobs.py" "$U/tools/smoke_signal.py" || fail "冒烟脚本编译不过"

log "2/5 备份恰好要动的文件到 $B"
mkdir -p "$B/lan-share"
for f in index.html direct.js qrcode.min.js lan-share-1.2.0.zip; do
  [ -e "$WWW/tools/lan-share/$f" ] && cp -a "$WWW/tools/lan-share/$f" "$B/lan-share/$f"
done
cp -a "$APP/app.py" "$B/app.py.orig"
log "    备份: $B"

rollback_app() {
  cp -a "$B/app.py.orig" "$APP/app.py"
  systemctl restart tools-signal
}
rollback_pages() {
  for f in index.html direct.js qrcode.min.js lan-share-1.2.0.zip; do
    if [ -e "$B/lan-share/$f" ]; then cp -a "$B/lan-share/$f" "$WWW/tools/lan-share/$f"
    else rm -f "$WWW/tools/lan-share/$f"; fi
  done
}

log "3/5 换信令服务并自检（失败自动回滚）"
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
if ! python3 "$U/tools/smoke_blobs.py" --base http://127.0.0.1:8768 --store "$STORE" | tail -1 | grep -q 'pass=True'; then
  python3 "$U/tools/smoke_blobs.py" --base http://127.0.0.1:8768 --store "$STORE" | grep FAIL
  rollback_app
  fail "临时存放接口冒烟没过，信令服务已回滚"
fi
if ! python3 "$U/tools/smoke_signal.py" --base http://127.0.0.1:8768 --ips | tail -1 | grep -q PASS; then
  rollback_app
  fail "信令接口冒烟没过，已回滚"
fi

log "4/5 覆盖页面文件（index.html 最后，避免半新半旧的组合被访客拿到）"
cp -a "$U/site/tools/lan-share/qrcode.min.js"        "$WWW/tools/lan-share/qrcode.min.js"        || fail "复制 qrcode.min.js 失败"
cp -a "$U/site/tools/lan-share/lan-share-1.2.0.zip"  "$WWW/tools/lan-share/lan-share-1.2.0.zip"  || fail "复制绿色版失败"
cp -a "$U/site/tools/lan-share/direct.js"            "$WWW/tools/lan-share/direct.js"            || fail "复制 direct.js 失败"
cp -a "$U/site/tools/lan-share/index.html"           "$WWW/tools/lan-share/index.html"           || fail "复制 index.html 失败"
chmod a+r "$WWW/tools/lan-share/index.html" "$WWW/tools/lan-share/direct.js" \
          "$WWW/tools/lan-share/qrcode.min.js" "$WWW/tools/lan-share/lan-share-1.2.0.zip"

log "5/5 经 https 自检"
R="--resolve zenghui.online:443:127.0.0.1"
for u in /tools/lan-share/ /tools/lan-share/direct.js /tools/lan-share/qrcode.min.js \
         /tools/lan-share/lan-share-1.2.0.zip /tools/api/health; do
  printf '  %-42s %s\n' "$u" "$(curl -sk -o /dev/null -w '%{http_code}' $R "https://zenghui.online$u")"
done
PAGE=$(curl -sk $R https://zenghui.online/tools/lan-share/)
JS=$(curl -sk $R https://zenghui.online/tools/lan-share/direct.js)
printf '  %-42s %s\n' "版本 20261224a" "$(printf '%s' "$PAGE" | grep -c 'direct.js?v=20261224a')"
printf '  %-42s %s\n' "页面挂 1.2.0 绿色版" "$(printf '%s' "$PAGE" | grep -c 'lan-share-1.2.0.zip')"
printf '  %-42s %s\n' "页面含「允许中转」" "$(printf '%s' "$PAGE" | grep -c 'id="dt-relay-ok"')"
printf '  %-42s %s\n' "脚本含同意制中转" "$(printf '%s' "$JS" | grep -c 'function setConsent')"
printf '  %-42s %s\n' "旧版链接仍可下载" "$(curl -sk -o /dev/null -w '%{http_code}' $R https://zenghui.online/tools/lan-share/lan-share-1.1.0.zip)"
if [ -z "$PAGE" ] || ! printf '%s' "$PAGE" | grep -q 'direct.js?v=20261224a' \
   || ! printf '%s' "$JS" | grep -q 'function setConsent'; then
  rollback_pages
  fail "页面自检没过（页面或脚本不是新版本），页面文件已回滚"
fi
echo "  经 nginx 的接口冒烟："
python3 "$U/tools/smoke_blobs.py" --base https://zenghui.online/tools/api | tail -1
python3 "$U/tools/smoke_signal.py" --base https://zenghui.online/tools/api | tail -1
echo "  服务状态："
systemctl is-active tools-signal nginx
curl -s -m 5 http://127.0.0.1:8768/health; echo

echo
log "完成；回滚："
log "  cp -a $B/lan-share/. $WWW/tools/lan-share/（或按文件名逐个还原；1.2.0.zip 没备份则 rm -f）"
log "  cp -a $B/app.py.orig $APP/app.py && systemctl restart tools-signal"
