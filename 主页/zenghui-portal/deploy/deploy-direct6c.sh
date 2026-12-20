#!/bin/bash
# 局域网传文件 v6 批次② 上线（2026-11-27：服务器中转 + 浏览器端加密）
#   直连连不上（不在同一个网络 / 所在 WiFi 禁止设备互访）时自动改走服务器中转：
#   文件在本机加密后上传到信令服务的临时存放目录，对方下载后解密落盘。
# 动四处：
#   ① 信令服务 app.py（新增临时存放接口）+ systemd unit（放行存放目录）
#   ② nginx：/tools/api/ 放开上传大小（9MB）、不缓冲请求体；新增内部下载通道 /__tools_blob/
#   ③ 页面与脚本、样式表
#   ④ 存放目录 /opt/tools-signal/store（www-data 可写）
# 约定：/tmp/direct6c-rel.tar.gz 已上传，内含（相对 zenghui-portal/）：
#   site/tools/lan-share/index.html、site/tools/lan-share/direct.js、assets/site.css、
#   tools-signal/app.py、tools-signal/tools-signal.service、tools/smoke_blobs.py、tools/smoke_signal.py
# 只发这几样，站点其他页面不动。
set -uo pipefail

TS=$(date +%Y%m%d-%H%M%S)
B=/root/zh-direct6c-$TS
WWW=/opt/zenghui-home/www
ASSETS=/var/www/zenghui-assets
APP=/opt/tools-signal
STORE=/opt/tools-signal/store
UNIT=/etc/systemd/system/tools-signal.service
U=/tmp/up6c
log() { echo "[$(date +%H:%M:%S)] $*"; }
fail() { log "!!! $*"; exit 2; }

log "1/6 找到线上 nginx 配置并备份"
NGINX_CONF=""
for f in /etc/nginx/sites-enabled/*; do
  if grep -q 'location \^~ /tools/api/' "$f" 2>/dev/null; then NGINX_CONF="$f"; break; fi
done
if [ -z "$NGINX_CONF" ]; then fail "没找到含 /tools/api/ 的站点配置"; fi
NGINX_REAL=$(readlink -f "$NGINX_CONF")
mkdir -p "$B"
cp -a "$WWW/tools/lan-share" "$B/lan-share"
cp -a "$ASSETS/site.css" "$B/site.css"
cp -a "$APP/app.py" "$B/app.py.orig"
cp -a "$UNIT" "$B/tools-signal.service.orig"
cp -a "$NGINX_REAL" "$B/nginx.conf.orig"
[ -d "$STORE" ] && cp -a "$STORE" "$B/store"
log "    nginx: $NGINX_REAL"
log "    备份: $B"

rollback_app() {
  cp -a "$B/app.py.orig" "$APP/app.py"
  cp -a "$B/tools-signal.service.orig" "$UNIT"
  systemctl daemon-reload
  systemctl restart tools-signal
}
rollback_nginx() {
  cp -a "$B/nginx.conf.orig" "$NGINX_REAL"
  nginx -t >/dev/null 2>&1 && systemctl reload nginx
}

log "2/6 解包与核对"
rm -rf "$U" && mkdir -p "$U"
tar xzf /tmp/direct6c-rel.tar.gz -C "$U" || fail "解包失败"
grep -q 'def _blob_download' "$U/tools-signal/app.py" || fail "app.py 不是批次②的版本"
grep -q 'ReadWritePaths=/opt/tools-signal/store' "$U/tools-signal/tools-signal.service" || fail "unit 不对"
grep -q 'function relayUploadFile' "$U/site/tools/lan-share/direct.js" || fail "direct.js 不是批次②的版本"
grep -q 'is-relay' "$U/assets/site.css" || fail "site.css 不是批次②的版本"
grep -q 'v=20261127c' "$U/site/tools/lan-share/index.html" || fail "页面版本不是 20261127c"
test ! -e "$U/site/selftest-direct.html" || fail "自测页混进包里了"
python3 -m py_compile "$U/tools-signal/app.py" || fail "app.py 编译不过"

log "3/6 存放目录 + 信令服务"
mkdir -p "$STORE"
chown www-data:www-data "$STORE"
chmod 750 "$STORE"
cp -a "$U/tools-signal/app.py" "$APP/app.py"
cp -a "$U/tools-signal/tools-signal.service" "$UNIT"
chmod 644 "$APP/app.py" "$UNIT"
systemctl daemon-reload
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

log "4/6 接口冒烟（本机直连；服务带 --accel，下载只回跳转头，所以顺便核对磁盘上的密文文件）"
if ! python3 "$U/tools/smoke_blobs.py" --base http://127.0.0.1:8768 --store "$STORE" | tail -1 | grep -q 'pass=True'; then
  python3 "$U/tools/smoke_blobs.py" --base http://127.0.0.1:8768 --store "$STORE" | grep FAIL
  rollback_app
  fail "临时存放接口冒烟没过，信令服务已回滚"
fi
if ! python3 "$U/tools/smoke_signal.py" --base http://127.0.0.1:8768 --ips | tail -1 | grep -q PASS; then
  rollback_app
  fail "信令接口冒烟没过，已回滚"
fi
log "    存放目录可写（冒烟里真的写并删了文件）"

log "5/6 nginx：上传上限、不缓冲请求体、内部下载通道"
python3 - "$NGINX_REAL" <<'PY' || { rollback_nginx; fail "改 nginx 配置失败，已还原"; }
import re, sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
changed = []
if "location ^~ /__tools_blob/" not in text:
    block = (
        "    # relay download: tools-signal checks membership, then X-Accel-Redirects here.\n"
        "    # internal = direct access from outside always 404.\n"
        "    location ^~ /__tools_blob/ {\n"
        "        internal;\n"
        "        alias /opt/tools-signal/store/;\n"
        "    }\n\n")
    anchor = text.index("    location / {")
    text = text[:anchor] + block + text[anchor:]
    changed.append("internal location")
match = re.search(r"location \^~ /tools/api/ \{", text)
if not match:
    sys.exit(1)
end = text.index("}", match.end())
block = text[match.start():end]
extra = ""
if "client_max_body_size" not in block:
    extra += "        client_max_body_size 9m;\n"
if "proxy_request_buffering" not in block:
    extra += "        proxy_request_buffering off;\n"
if extra:
    text = text[:end] + extra + text[end:]
    changed.append("upload limits")
open(path, "w", encoding="utf-8").write(text)
print("    changed:", ", ".join(changed) or "nothing (already patched)")
PY
NGOUT=$(nginx -t 2>&1); NGRC=$?
printf '%s\n' "$NGOUT" | tail -2
if [ "$NGRC" -ne 0 ]; then rollback_nginx; fail "nginx -t 没过，已还原"; fi
systemctl reload nginx || { rollback_nginx; fail "nginx reload 失败，已还原"; }
log "    nginx 已重载"

log "6/6 覆盖页面与样式，然后自检"
cp -a "$U/site/tools/lan-share/index.html" "$WWW/tools/lan-share/index.html" || { log "!!! 复制页面失败"; }
cp -a "$U/site/tools/lan-share/direct.js"  "$WWW/tools/lan-share/direct.js"  || { log "!!! 复制脚本失败"; }
cp -a "$U/assets/site.css" "$ASSETS/site.css" || { log "!!! 复制样式表失败"; }
chmod a+r "$WWW/tools/lan-share/index.html" "$WWW/tools/lan-share/direct.js" "$ASSETS/site.css"

R="--resolve zenghui.online:443:127.0.0.1"
for u in /tools/lan-share/ /tools/lan-share/direct.js /assets/site.css /tools/api/health /tools/qrcode/ /; do
  printf '  %-30s %s\n' "$u" "$(curl -sk -o /dev/null -w '%{http_code}' $R "https://zenghui.online$u")"
done
PAGE=$(curl -sk $R https://zenghui.online/tools/lan-share/)
printf '  %-30s %s\n' "版本 20261127c" "$(printf '%s' "$PAGE" | grep -c 'direct.js?v=20261127c')"
printf '  %-30s %s\n' "开局说明提到中转" "$(printf '%s' "$PAGE" | grep -c '服务器中转')"
printf '  %-30s %s\n' "外部直连内部通道（应 404）" "$(curl -sk -o /dev/null -w '%{http_code}' $R https://zenghui.online/__tools_blob/x)"
printf '  %-30s %s\n' "脚本含中转代码" "$(curl -sk $R https://zenghui.online/tools/lan-share/direct.js | grep -c 'function relayUploadFile')"
printf '  %-30s %s\n' "样式含中转状态" "$(curl -sk $R https://zenghui.online/assets/site.css | grep -c 'is-relay')"
echo "  经 nginx 的接口冒烟："
python3 "$U/tools/smoke_blobs.py" --base https://zenghui.online/tools/api | tail -1
python3 "$U/tools/smoke_signal.py" --base https://zenghui.online/tools/api | tail -1
echo "  服务状态："
systemctl is-active tools-signal nginx
curl -s -m 5 http://127.0.0.1:8768/health; echo

echo
log "完成；回滚："
log "  cp -a $B/lan-share/. $WWW/tools/lan-share/ && cp -a $B/site.css $ASSETS/site.css"
log "  cp -a $B/app.py.orig $APP/app.py && cp -a $B/tools-signal.service.orig $UNIT && systemctl daemon-reload && systemctl restart tools-signal"
log "  cp -a $B/nginx.conf.orig $NGINX_REAL && nginx -t && systemctl reload nginx"
