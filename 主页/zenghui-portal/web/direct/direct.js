/* direct.js · 局域网传文件（在线版，WebRTC 点对点，文件不过服务器）
 *
 * 两种用法（房主开局前选一种，房间带 mode，扫码方据此渲染）：
 *   share   我分享文件：房主出清单，扫码方看到列表，点哪个下哪个（拉模型，一次一个）
 *   receive 我接收文件：扫码方选文件发过来，房主点「接收」才落盘（可勾「自动接收」）
 *
 * 安全边界：写入的一方必须有确认权（receive 模式的房主），
 * 只读的一方不需要（share 模式的扫码方点一下就是意图）。
 *
 * 提示（v6）：顶部一条常驻状态栏，任何时候都看得见。
 *   基态 = 由当前状态推出来的一句话（等人扫码 / 正在连接 / 已连接 / 连不上及原因），
 *   事件 = 加文件、对方断开这类消息，短暂盖在基态上几秒后自动回到基态。
 *   基态是"有问题"时事件一律让位——诊断信息不能被一句"已加入清单"冲掉。
 *
 * 传输：RTCDataChannel，分块大小按 SCTP 协商值自适应 + 背压；接收端有目录就边收边写盘，没有就进内存。
 *
 * 服务器中转（直连连不上时自动改道；见「传输层」「服务器中转」两节）：
 *   同一个网络但禁止设备互访、或两台设备根本不在同一个网络时，直连是连不上的。
 *   这时改走服务器过一手：文件先在本机按块加密（AES-GCM），上传到信令服务的临时存放目录，
 *   对方下载后边解密边落盘。文件密钥用 ECDH 公钥包装后经信令转发——服务器上只有密文，它自己也打不开。
 *   协议不变：控制消息还是原来那些（清单 / 下载 / 确认 / 取消 / 回执），只是换了条路走。
 */
(function () {
  'use strict';

  var API = '/tools/api';
  var CHUNK_MAX = 64 * 1024;          // 上限；实际按 SCTP 协商的 maxMessageSize 取小值
  var CHUNK_SAFE = 16 * 1024;         // 读不到协商值时退回（老 Safari 保守）
  var HIGH_WATER = 8 * 1024 * 1024;   // 背压水位：低于 Chrome 的队列上限（约 16MB），只防内存爆
  var LOW_WATER = 2 * 1024 * 1024;
  var WATCHDOG_MS = 20000;
  var CONNECT_SLOW_MS = 12000;        // 这时先说"比平时慢"：实测偶有直连本来就要十几秒，一上来下结论会误报
  var CONNECT_MS = 20000;             // 这时给出诊断和出路（浏览器自己判失败要 15~40 秒，比这慢得多）
  // 直连不设产品人数限制：几十台同网络同时连是正常教学场景。保留安全上限只为防刷爆内存。
  var MAX_PEERS = 250;
  var RELAY_SLOT_MAX = 12;           // 服务器中转名额：和服务端 MAX_RELAYS 一致
  var CHAT_KEEP = 100;               // 群里最多留几条（只在内存，页面一关就没）
  var CHAT_MAX = 200;                // 单条字数上限
  var BIG_WARN = 300 * 1024 * 1024;

  // 服务器中转：文件先在本机加密、分片上传；对方凭房间成员身份下载、解密。
  // 每个明文块单独做 AES-GCM，密文 = 明文 + 16 字节校验；对方按同样的块边界切开解密，可以边下边写盘。
  var ENC_CHUNK = 1024 * 1024;         // 明文分块
  var ENC_TAG = 16;                    // AES-GCM 校验长度
  var PUT_GROUP = 4;                   // 一次 PUT 放几个密文块（4MB 出头，慢网络也不至于一次传太久）
  var RELAY_MAX = 500 * 1024 * 1024;   // 单个文件上限（与服务端 BLOB_MAX 一致，服务端是准）
  var RELAY_SLOW_BPS = 0.4 * 1024 * 1024;   // 线上实测的下载速度，只用来在刚起步、还没测到速度时估时间

  // 自测钩子（只影响带这个参数的页面自己，拿来"故意连不上"验证每条失败提示）：
  //   dttest=nodirect     不发起、也不接受直连（两端都走到诊断）
  //   dttest=other        请求里带上测试头，由本地联调服务冒充成另一个网络的出口地址
  //   dttest=fastrelay    把 12 秒 / 20 秒缩成 1.5 秒 / 2.6 秒（验证"改走服务器中转"）
  //   dttest=norelay      假装服务端没开中转（验证没有中转可用时的诊断提示）
  //   dttest=slowrelay    中转时每块人为放慢（本机太快，否则验不到"传到一半取消"）
  //   dttest=relaycap     把中转的单文件上限临时调成 1MB（否则造不出 500MB 的文件来验"超限"提示）
  var TEST = new URLSearchParams(location.search).get('dttest') || '';

  function has(flag) { return TEST.split(',').indexOf(flag) >= 0; }

  if (has('fastrelay')) { CONNECT_SLOW_MS = 1500; CONNECT_MS = 2600; }
  var RELAY_DELAY_MS = has('slowrelay') ? 120 : 0;
  if (has('relaycap')) { RELAY_MAX = 1024 * 1024; }

  var GONE_SURE = '对方的页面已关闭，请让对方重新生成配对码';
  var GONE_MAYBE = '对方好像已经离开（页面关闭、断网或长时间在后台），请让对方重新生成配对码';

  var state = {
    role: 'host',          // host = 出码的一方；guest = 扫码/输码进来的一方
    mode: '',              // share | receive
    rid: '',
    pid: '',
    since: 0,
    polling: false,
    peers: {},             // pid → {pc, dc, connected, label, ice, streaming, cancelled, sameNet, diagnosed, path}
    order: [],
    counter: 0,
    files: [],             // share 模式：我分享的清单 [{id, file, name, size, blob?}]
    dirHandle: null,
    auto: false,           // receive 模式：自动接收
    rx: null,              // 正在收的文件 {pid, id, name, size, got, chain, item, last}
    rxBatch: null,         // receive 模式：已同意的批次 {pid, id}
    up: null,              // guest receive 模式：我发出的批次 {peer, entries, index, id}
    req: null,             // 房主待确认的批次 {pid, id, files, total}
    pendingOffer: null,    // 扫码方连上之前先选好的文件
    live: [],
    seq: 0,
    // 服务器中转
    relayOk: true,         // 服务端是否开了中转（建房/加入的应答里带 relay）
    hostPid: '',           // 访客：房主的 pid（改走中转时要告诉对方）
    ecdh: null,            // 这台设备的 ECDH 密钥对（懒生成）：用来解开头文件密钥
    relayQueue: [],        // 房主接收：还没轮到下载的中转文件（一次只收一个）
    // 临时群（仅直连设备；消息只在内存，不落盘、不进信令）
    myNo: 0,               // 我在群里的设备编号；进房时由服务端分配，稳定到本次会话结束
    chat: [],              // [{no, text, at}]，最多保留 CHAT_KEEP 条
    // 提示相关
    sameNet: null,         // 访客：和房主是否同一出口地址（服务端比对，只是启发式）
    joinedAt: 0,           // 访客：开始等直连的时刻
    connectTimer: 0,
    slow: false,           // 访客：直连已经等过 12 秒（先提示，不下结论）
    problem: '',           // 访客：需要一直显示到情况变化为止的问题（加入失败 / 连不上 / 对方已离开）
    gone: false,           // 访客：对方"好像"不在（靠时间窗判的，对方回来就清掉）
    flashTimer: 0,
    flashText: '',
    flashKind: ''
  };

  function fmt(bytes) {
    if (!bytes) { return '0 B'; }
    if (bytes < 1024) { return bytes + ' B'; }
    if (bytes < 1048576) { return (bytes / 1024).toFixed(1) + ' KB'; }
    if (bytes < 1073741824) { return (bytes / 1048576).toFixed(1) + ' MB'; }
    return (bytes / 1073741824).toFixed(2) + ' GB';
  }

  function $(id_) { return document.getElementById(id_); }

  function peersConnected() {
    return state.order.map(function (pid) { return state.peers[pid]; })
      .filter(function (peer) { return peer && peer.connected; });
  }

  /** 设备显示名：统一用服务端发号（和临时群一致），不再用本地连入顺序的 label。 */
  function deviceName(peer) {
    return '设备 ' + (peer.no || peer.label.replace(/^[^\d]*/, '') || '?');
  }

  /** 进度行标签：发送方要分清是哪台设备（多台并发），接收方只有一条连接，只标路径即可。 */
  function labelFor(peer) {
    if (!peer) { return ''; }
    var path = peer.relay ? '中转' : '直连';
    return state.role === 'host'
      ? deviceName(peer) + '·' + path + ' · '
      : path + ' · ';
  }

  /* ---------- 临时群（仅直连；消息只在内存，不落盘、不进信令） ---------- */

  var chatInited = false;
  var NICK_KEY = 'zh-lan-share-nick';
  var NICK_MAX = 12;

  /** 昵称只存在本机浏览器，不进信令、不上传服务器；同一浏览器下次进来自动带出。 */
  function myNick() {
    try {
      var v = (localStorage.getItem(NICK_KEY) || '').trim().slice(0, NICK_MAX);
      return v || '';
    } catch (e) { return ''; }
  }
  function setNick(v) {
    v = String(v || '').trim().replace(/\s+/g, ' ').slice(0, NICK_MAX);
    try {
      if (v) { localStorage.setItem(NICK_KEY, v); }
      else { localStorage.removeItem(NICK_KEY); }
    } catch (e) { /* 隐私模式下写不进去：本次会话仍可用内存里的值 */ }
    state.nick = v;
    renderChat();
  }
  function whoText(no, nick, isMine) {
    var base = no === myNo() && isMine ? '设备 ' + (no || '?') + '（你）' : '设备 ' + (no || '?');
    return nick ? nick + '（' + base + '）' : base;
  }

  function myNo() {
    return state.myNo || (state.role === 'host' ? 1 : 0);
  }

  /** 此刻能否进群：必须有一条直连通道。走中转的不进群，也不显示入口。 */
  function chatPeers() {
    return peersConnected().filter(function (peer) { return !peer.relay; });
  }

  function chatVisible() {
    if (!state.rid || !state.pid) { return false; }
    if (state.role === 'host') { return chatPeers().length > 0; }
    var mine = state.peers[state.hostPid] || state.peers[state.order[0]];
    return !!(mine && mine.connected && !mine.relay);
  }

  function sendChat(text) {
    text = String(text || '').trim().slice(0, CHAT_MAX);
    if (!text) { return; }
    var msg = { t: 'chat', no: myNo(), nick: myNick(), text: text, at: Date.now() };
    appendChat(msg);
    if (state.role === 'host') {
      chatPeers().forEach(function (peer) { ctl(peer, msg); });
    } else {
      var host = state.peers[state.hostPid] || state.peers[state.order[0]];
      if (host) { ctl(host, msg); }
    }
  }

  function onChat(peer, msg) {
    if (!msg || typeof msg.text !== 'string') { return; }
    appendChat({ no: msg.no || 0, nick: String(msg.nick || '').slice(0, NICK_MAX),
      text: msg.text.slice(0, CHAT_MAX), at: msg.at || Date.now() });
    // 房主是星形中心：转给其他直连设备，不发回来源；绝不经过信令/服务器
    if (state.role === 'host') {
      chatPeers().forEach(function (other) {
        if (other.pid !== peer.pid) { ctl(other, msg); }
      });
    }
  }

  function appendChat(msg) {
    state.chat.push(msg);
    if (state.chat.length > CHAT_KEEP) { state.chat.splice(0, state.chat.length - CHAT_KEEP); }
    renderChat();
  }

  function renderChat() {
    var list = $('dt-chat-list');
    if (!list) { return; }
    list.innerHTML = '';
    state.chat.forEach(function (msg) {
      var li = document.createElement('li');
      li.className = 'dt-chat__msg' + (msg.no && msg.no === myNo() ? ' is-mine' : '');
      var who = document.createElement('b');
      who.textContent = whoText(msg.no, msg.nick, msg.no === myNo());
      var body = document.createElement('span');
      body.textContent = msg.text;               // 用户文字一律 textContent，不解析 HTML
      li.appendChild(who);
      li.appendChild(body);
      list.appendChild(li);
    });
    list.scrollTop = list.scrollHeight;
    var count = $('dt-chat-count');
    if (count) { count.textContent = '临时群 · ' + chatPeers().length + ' 台其他设备'; }
    var me = $('dt-chat-me');
    if (me) {
      var nick = myNick();
      me.textContent = myNo() ? '你是设备 ' + myNo() + (nick ? ' · ' + nick : '') : '';
    }
  }

  function syncChat() {
    var box = $('dt-chat');
    if (!box) { return; }
    var visible = chatVisible();
    box.hidden = !visible;
    if (visible && !chatInited) {
      chatInited = true;
      // 手机端默认收起，桌面端默认展开；同一个 details，点一下切换
      box.open = !window.matchMedia('(max-width:640px)').matches;
    }
    if (visible) { renderChat(); }
  }

  function initChat() {
    if (! $('dt-chat')) { return; }
    if ($('dt-chat-send').dataset.bound) { return; }
    $('dt-chat-send').dataset.bound = '1';

    function showNickForm(show) {
      $('dt-chat-nick').hidden = show;
      $('dt-chat-nickform').hidden = !show;
      if (show) {
        $('dt-nick-input').value = myNick();
        $('dt-nick-input').focus();
      }
    }
    $('dt-nick-edit-btn').addEventListener('click', function () { showNickForm(true); });
    $('dt-nick-cancel').addEventListener('click', function () { showNickForm(false); });
    $('dt-nick-save').addEventListener('click', function () {
      setNick($('dt-nick-input').value);
      showNickForm(false);
    });
    $('dt-nick-clear').addEventListener('click', function () {
      setNick('');
      showNickForm(false);
    });
    $('dt-nick-input').addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); $('dt-nick-save').click(); }
      if (ev.key === 'Escape') { ev.preventDefault(); showNickForm(false); }
    });
    $('dt-chat-send').addEventListener('click', function () {
      var input = $('dt-chat-input');
      sendChat(input.value);
      input.value = '';
      input.focus();
    });
    $('dt-chat-input').addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); $('dt-chat-send').click(); }
    });
  }

  /* ---------- 状态栏 ---------- */

  function secondsSince(stamp) {
    return stamp ? Math.max(0, Math.round((Date.now() - stamp) / 1000)) : 0;
  }

  function pathWord(list) {
    var first = list[0] && list[0].path;
    if (!first) { return ''; }
    var same = list.every(function (peer) { return peer.path === first; });
    return same ? ' · ' + first : '';
  }

  /** 连不上的原因：出口地址不同 vs 相同，是两种完全不同的处境，出路也不同。 */
  function diagnoseText(same, role) {
    if (same === false) {
      return role === 'host'
        ? '有设备扫码了，但它和这台不在同一个网络，直连不上。请让那台设备连上和这里相同的 WiFi，或连这台设备开的热点，然后重新扫码。'
        : '和对方不在同一个网络，直连不上。请连上和对方相同的 WiFi，或连对方开的热点，然后重新扫码。';
    }
    return role === 'host'
      ? '有设备和这台在同一个网络，但这个网络禁止设备之间互访（校园、酒店 WiFi 常见）。想快些：用手机开热点，各台设备都连上热点，再重新生成配对码。'
      : '和对方在同一个网络，但这个网络禁止设备之间互访（校园、酒店 WiFi 常见）。请对方用手机开热点，两台都连上热点，再重新生成配对码。如果对方的页面开着但切到了后台，请让它回到前台。';
  }

  function connectText(role, since, slow) {
    var waited = secondsSince(since);
    var text;
    if (role === 'host') {
      var waiting = state.order.filter(function (pid) {
        var peer = state.peers[pid];
        return peer && !peer.connected && !peer.diagnosed;
      }).length;
      text = (waiting > 1 ? waiting + ' 台设备已扫码' : '有设备已扫码') + '，正在连接…（已等 ' + waited + ' 秒）';
    } else {
      text = '正在连接对方设备…（已等 ' + waited + ' 秒）';
    }
    if (slow) {
      // 只是慢，还没下结论：先把最常见的两个原因点出来，让人有时间自查
      text += role === 'host'
        ? '。比平时慢：请确认那台设备和这台连的是同一个 WiFi，且它的页面没有长时间停在后台'
        : '。比平时慢：请确认这台设备和对方连的是同一个 WiFi，且对方的页面没有长时间停在后台';
    }
    return text;
  }

  /** 走中转时那几台设备为什么直连不上（一句话）。 */
  function relayReason(same) {
    return same === false ? '不在同一个网络' : '所在的 WiFi 禁止设备互访';
  }

  function humanTime(seconds) {
    if (!isFinite(seconds) || seconds < 0) { return ''; }
    if (seconds < 1) { return '不到 1 秒'; }
    if (seconds < 60) { return '约 ' + Math.ceil(seconds / 10) * 10 + ' 秒'; }
    var minutes = Math.round(seconds / 60);
    if (minutes < 60) { return '约 ' + minutes + ' 分钟'; }
    return '约 ' + Math.floor(minutes / 60) + ' 小时 ' + (minutes % 60 ? minutes % 60 + ' 分钟' : '');
  }

  /** 传输速率文案：起步阶段用线上实测值估，测到自己的速度后改用实测。 */
  function paceText(verb, cur) {
    var elapsed = (Date.now() - (cur.startAt || Date.now())) / 1000;
    var rate = elapsed > 2 && cur.got > 0 ? cur.got / elapsed : RELAY_SLOW_BPS;
    var left = cur.size > cur.got ? (cur.size - cur.got) / rate : 0;
    return verb + ' ' + Math.round(cur.got / Math.max(1, cur.size) * 100) + '% · ' +
      (rate >= 1048576 ? (rate / 1048576).toFixed(1) + ' MB/s' : Math.round(rate / 1024) + ' KB/s') +
      (left > 0 ? ' · 还要' + humanTime(left) : '');
  }

  /** 底部说明：按角色 + 我这条连接，不按房间整体。房间里混着多种网络时，谁也不替别人下结论。 */
  function noteForMe() {
    // 2026-11-27：常态下不写「文件直连、不经过服务器」这类说明（页面上已删），
    // 只有真的改走中转时才需要解释——那是用户会感到"慢"的例外情况。
    if (state.role !== 'host') {
      var mine = state.peers[state.hostPid] || state.peers[state.order[0]];
      return mine && mine.relay
        ? '对方把文件加密上传到服务器，你下载后在本机解密保存。'
        : '';
    }
    var relays = peersConnected().filter(function (peer) { return peer.relay; });
    if (!relays.length) { return ''; }
    return '文件在设备间直连；连不上的 ' + relays.length + ' 台改走服务器中转' +
      '（加密后上传，服务器上只有密文）。';
  }

  function relayStatusText() {
    var relays = peersConnected().filter(function (peer) { return peer.relay; });
    var reasons = {};
    var self = state.role === 'host';
    relays.forEach(function (peer) {
      reasons[relayReason(self ? peer.sameNet : state.sameNet)] = true;
    });
    var who = self
      ? (relays.length === 1 ? '和' + relays[0].label : '和其中 ' + relays.length + ' 台设备')
      : '和对方';
    return who + '直连不上（' + Object.keys(reasons).join('、') + '），已改走服务器中转，速度较慢。' +
      (self ? '想更快：用手机开热点，各台设备连上热点后重新扫码。' : '想更快：连上和对方相同的 WiFi 或对方的热点后重新扫码。');
  }

  /** 基态：此刻最该让人看见的那一句话。优先级从上到下。 */
  function baseStatus() {
    var connected = peersConnected();
    var pending = 0;
    var stuck = null;
    var oldest = 0;
    var slowest = false;

    if (state.role === 'host') {
      state.order.forEach(function (pid) {
        var peer = state.peers[pid];
        if (!peer || peer.connected) { return; }
        if (peer.diagnosed) {
          if (!stuck) { stuck = peer; }
        } else {
          pending += 1;
          if (!oldest || peer.invitedAt < oldest) {
            oldest = peer.invitedAt;
            slowest = peer.slow;
          }
        }
      });
      if (state.req) {
        // 多台设备时要说清是哪台在等你确认
        var asker = state.peers[state.req.pid];
        return { text: (asker ? asker.label : '有设备') + ' 想发文件给你，等你确认', kind: 'busy' };
      }
      if (pending) { return { text: connectText('host', oldest, slowest), kind: 'busy' }; }
      if (stuck) { return { text: diagnoseText(stuck.sameNet, 'host'), kind: 'warn' }; }
      var stuckFull = state.order.filter(function (pid) {
        var p = state.peers[pid]; return p && p.relayFull && !p.connected && !p.relay;
      });
      if (stuckFull.length) {
        return { text: stuckFull.length + ' 台连不上直连，服务器中转名额已满（' + RELAY_SLOT_MAX +
          ' 台）；请让它们连同一个 WiFi 或用热点', kind: 'warn' };
      }
      if (connected.length) {
        var relays = connected.filter(function (peer) { return peer.relay; }).length;
        if (relays === connected.length) { return { text: relayStatusText(), kind: 'relay' }; }
        return { text: '已连接 ' + connected.length + ' 台' +
            (relays ? '（其中 ' + relays + ' 台经服务器中转，名额 ' + RELAY_SLOT_MAX + ' 台）' : '') +
            (connected.length === 1 && !relays ? '：' + connected[0].label : '') + pathWord(connected), kind: relays ? 'relay' : 'ok' };
      }
      if (state.problem) { return { text: state.problem, kind: 'warn' }; }
      if (!state.rid) { return { text: '', kind: 'info' }; }     // 开局两张卡片本身已经说清楚，不另占一条
      // 两种模式都说这一句：文案不再复述扫码后会看到什么
      return { text: '扫码或配对码加入', kind: 'info' };
    }

    if (connected.length) {
      var byRelay = connected[0].relay;
      return byRelay
        ? { text: relayStatusText(), kind: 'relay' }
        : { text: '已连接对方' + pathWord(connected), kind: 'ok' };
    }
    if (state.problem) { return { text: state.problem, kind: 'warn' }; }
    if (state.joinedAt) { return { text: connectText('guest', state.joinedAt, state.slow), kind: 'busy' }; }
    return { text: '', kind: 'info' };
  }

  function paintStatus(text, kind) {
    var bar = $('dt-statusbar');
    if (!bar) { return; }
    bar.hidden = !text;
    bar.className = 'dt-statusbar' + (kind && kind !== 'info' ? ' is-' + kind : '');
    $('dt-status-text').textContent = text || '';
  }

  function refreshStatus() {
    var base = baseStatus();
    if (base.kind === 'warn') {          // 有问题时事件消息一律让位（"已在走中转"不算，它下面照样能出事件）
      clearTimeout(state.flashTimer);
      state.flashTimer = 0;
      paintStatus(base.text, base.kind);
      return;
    }
    if (state.flashTimer) {
      paintStatus(state.flashText, state.flashKind);
    } else {
      paintStatus(base.text, base.kind);
    }
  }

  /** 事件消息：短暂盖在基态上。 */
  function flash(text, kind, ms) {
    if (baseStatus().kind === 'warn') { return; }
    clearTimeout(state.flashTimer);
    state.flashText = text;
    state.flashKind = kind || 'info';
    paintStatus(text, state.flashKind);
    state.flashTimer = setTimeout(function () {
      state.flashTimer = 0;
      refreshStatus();
    }, ms || 3500);
  }

  /** 需要一直显示到情况变化为止的消息（加入失败、连不上、对方已离开）。 */
  function setProblem(text) {
    clearTimeout(state.flashTimer);
    state.flashTimer = 0;
    state.problem = text;
    refreshStatus();
    syncUI();
  }

  function relayAvailable() {
    return !has('norelay') && state.relayOk !== false &&
      !!(window.crypto && window.crypto.subtle);
  }

  /** 房主pid 对应的那条连接（访客侧）；还没有就建一条空壳，马上要改成走中转。 */
  function guestHostPeer() {
    var pid = state.hostPid || state.order[0];
    if (!pid) { return null; }
    return state.peers[pid] || createPeer(pid, state.sameNet);
  }

  /** 直连到了该下结论的时候：能改走服务器中转就改走（原因一直显示在状态栏，不藏），
   *  没有中转可用（服务端没开 / 浏览器不支持 / 自测强制）才只给诊断和出路。 */
  function diagnose(peer) {
    if (peer ? peer.connected : peersConnected().length) { return; }
    if (relayAvailable()) {
      switchToRelay(peer || guestHostPeer());
      return;
    }
    if (peer) {
      peer.diagnosed = true;
      refreshStatus();
    } else if (!peersConnected().length) {
      setProblem(diagnoseText(state.sameNet, state.role));
    }
  }

  /** 直连走的是哪条路。
   *  两端都是局域网地址 = 局域网直连。
   *  只看地址类型不够：同一台路由器下，浏览器有时会选用公网映射地址来连（数据并不出路由器），
   *  所以再用服务端比对的"是否同一出口地址"兜一层。出口不同而绕出去了的，才是外网直连（走流量/宽带）。 */
  function pathOf(pc, same, attempt) {
    if (!pc || !pc.getStats) { return Promise.resolve(''); }
    return pc.getStats().then(function (stats) {
      var pair = null;
      var cands = {};
      stats.forEach(function (item) {
        if (item.type === 'candidate-pair' && item.nominated && item.state === 'succeeded') { pair = item; }
        if (item.type === 'local-candidate' || item.type === 'remote-candidate') { cands[item.id] = item; }
      });
      if (!pair) { return ''; }
      var local = cands[pair.localCandidateId];
      var remote = cands[pair.remoteCandidateId];
      if (!local || !remote) { return ''; }
      if ((local.candidateType === 'host' && remote.candidateType === 'host') || same === true) {
        return '局域网直连';
      }
      return same === false ? '外网直连' : '直连';
    }).then(function (path) {
      if (!path && !attempt) {           // 刚连上时统计还没就绪，稍后再看一眼
        return new Promise(function (resolve) { setTimeout(resolve, 600); })
          .then(function () { return pathOf(pc, same, 1); });
      }
      return path;
    }).catch(function () { return ''; });
  }

  function markPath(peer) {
    pathOf(peer.pc, state.role === 'host' ? peer.sameNet : state.sameNet).then(function (path) {
      if (path) { peer.path = path; }
      refreshStatus();
    });
  }

  /* ---------- 信令 ---------- */

  function api(path, body) {
    var opt = body
      ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
      : { method: 'GET', cache: 'no-store' };
    if (has('other')) { opt.headers = Object.assign({ 'X-DT-Test-Net': 'other' }, opt.headers); }
    return fetch(API + path, opt).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) {
          var err = new Error('HTTP ' + res.status);
          err.status = res.status;
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  /** 经信令发一条消息。网络抖动、限流、服务端短暂故障时自动重试两次——
   *  走中转以后，控制消息（开始传、同意、回执）都靠它，丢了会让人干等。
   *  每条消息带一个序号：重试时服务端认得出来是同一条，不会重复投递给对方。 */
  function sendSignal(type, data, to, attempt, nonce) {
    if (!state.rid || !state.pid) { return Promise.resolve(); }
    var tag = nonce || (type + '-' + (++state.seq) + '-' + Date.now().toString(36));
    return api('/rooms/' + state.rid + '/send',
      { type: type, data: data, from: state.pid, to: to || null, nonce: tag })
      .catch(function (err) {
        var tries = attempt || 0;
        var transient = !err.status || err.status === 429 || err.status >= 500;
        if (!transient || tries >= 2) { return undefined; }
        return delay(1200).then(function () { return sendSignal(type, data, to, tries + 1, tag); });
      });
  }

  function createRoom(mode) {
    return api('/rooms', { mode: mode }).then(function (res) {
      state.rid = res.rid;
      state.pid = res.pid;
      state.mode = res.mode || mode;
      state.myNo = res.no || 1;
      state.since = 0;
      state.problem = '';
      state.relayOk = res.relay !== false;
      showPair(res.rid);
      startPoll();
      syncUI();
      refreshStatus();
    }).catch(function (err) {
      setProblem(err.status === 429 ? '建房太频繁，等一分钟再试' : '服务暂时不可用，请稍后重试');
    });
  }

  function joinRoom(rid) {
    return api('/rooms/' + rid + '/join', {}).then(function (res) {
      state.rid = rid;
      state.pid = res.pid;
      state.mode = res.mode || 'share';
      state.myNo = res.no || 0;
      state.hostNo = res.hostNo || 1;
      state.sameNet = typeof res.sameNet === 'boolean' ? res.sameNet : null;
      state.relayOk = res.relay !== false;
      state.hostPid = res.hostPid || '';
      state.since = 0;
      state.problem = '';
      state.gone = false;
      armGuestTimer();
      startPoll();
      syncUI();
      refreshStatus();
      noteHostPresence(res);
    }).catch(function (err) {
      if (err.status === 409) { setProblem('这个配对码已连满，请让对方重新生成'); }
      else if (err.status === 429) { setProblem('加入太频繁，等一分钟再试'); }
      else if (err.status === 404) { setProblem('这个配对码不存在或已过期，请让对方重新生成'); }
      else { setProblem('服务暂时不可用，请稍后重试'); }
    });
  }

  /** 服务端说对方页面不在了：明确告别的是确定的，直接停下；只是"好久没动静"的不确定，继续慢速探。 */
  function noteHostPresence(res) {
    if (res.hostActive !== false) {
      if (state.gone) {                   // 对方回来了：清掉"已离开"，重新开始计连接时间
        state.gone = false;
        state.problem = '';
        armGuestTimer();
        refreshStatus();
      }
      return true;
    }
    if (res.hostLeft) {
      state.polling = false;
      clearTimeout(state.connectTimer);
      setProblem(GONE_SURE);
      return false;
    }
    if (!state.gone) {
      state.gone = true;
      clearTimeout(state.connectTimer);
      setProblem(GONE_MAYBE);
    }
    return false;
  }

  /** 连接计时的两段：12 秒先提示"比平时慢"（只是慢，不下结论），20 秒才下结论。
   *  scope 是存放计时器的对象（房主是每台设备一个，访客是全局一个）。
   *  结论 = 能中转就改走服务器中转，并把原因一直显示着；没有中转可用才退回"诊断 + 出路"。
   *  明知不在同一个网络的，等到 12 秒就够了——外网直连本来就没多大指望，不必让人再干等 8 秒。 */
  function armConnect(scope, peer) {
    clearTimeout(scope.connectTimer);
    scope.slow = false;
    scope.connectTimer = setTimeout(function () {
      if (peer ? peer.connected : peersConnected().length) { return; }
      var same = peer ? peer.sameNet : state.sameNet;
      if (same === false && relayAvailable()) { diagnose(peer); return; }
      scope.slow = true;
      refreshStatus();
      scope.connectTimer = setTimeout(function () { diagnose(peer); }, CONNECT_MS - CONNECT_SLOW_MS);
    }, CONNECT_SLOW_MS);
  }

  function armGuestTimer() {
    clearTimeout(state.connectTimer);
    state.joinedAt = Date.now();
    state.slow = false;
    armConnect(state, null);
  }

  /** 访客被服务端清出了房间（锁屏太久没动静）：只要房间还在就悄悄重新加入，用户无感。 */
  function rejoin() {
    api('/rooms/' + state.rid + '/join', {}).then(function (res) {
      state.pid = res.pid;
      state.since = 0;
      state.problem = '';
      state.hostPid = res.hostPid || state.hostPid;
      state.relayOk = res.relay !== false;
      armGuestTimer();
      startPoll();
      // 走中转的那几条要重新告诉对方"我们走中转"：房主那边已经把旧 pid 的连接丢了，会照常重新邀请直连
      state.order.forEach(function (pid) {
        if (state.peers[pid] && state.peers[pid].relay) { sendSignal('relay', {}, pid); }
      });
      syncUI();
      refreshStatus();
      noteHostPresence(res);
    }).catch(function (err) {
      if (err.status === 404) { setProblem(GONE_SURE); }
      else if (err.status === 403) { setProblem('配对码已失效，请让对方重新生成'); }
      else if (err.status === 409) { setProblem('这个配对码已连满，请让对方重新生成'); }
      else if (err.status === 429) { setTimeout(rejoin, 15000); }
      else { setTimeout(rejoin, 1500); }
    });
  }

  function startPoll() {
    if (state.polling) { return; }
    state.polling = true;
    (function loop() {
      if (!state.polling || !state.rid) { return; }
      api('/rooms/' + state.rid + '/wait?pid=' + state.pid + '&since=' + state.since)
        .then(function (res) {
          state.since = res.seq;
          (res.msgs || []).forEach(handleSignal);
          prunePeers(res.active || []);
          if (state.role !== 'host' && res.hostActive === false) {
            noteHostPresence(res);
            if (state.polling) { setTimeout(loop, 5000); }    // 不确定对方是否真走了：每 5 秒看一眼
            return;
          }
          if (state.role !== 'host') { noteHostPresence(res); }
          setTimeout(loop, 80);
        })
        .catch(function (err) {
          if (err.status === 404) {
            state.polling = false;
            clearTimeout(state.connectTimer);
            setProblem(state.role === 'host' ? '配对码已过期，点「重新开始」' : GONE_SURE);
            return;
          }
          if (err.status === 403 && state.role !== 'host' && err.data && err.data.error === 'not a member') {
            state.polling = false;
            rejoin();
            return;
          }
          if (err.status === 403) {
            state.polling = false;
            setProblem('配对码已失效，请让对方重新生成');
            return;
          }
          setTimeout(loop, 1500);
        });
    }());
  }

  function dropPeer(pid) {
    var peer = state.peers[pid];
    if (!peer) { return; }
    clearTimeout(peer.connectTimer);
    try { peer.pc.close(); } catch (e) { /* ignore */ }
    delete state.peers[pid];
    state.order = state.order.filter(function (item) { return item !== pid; });
    refreshStatus();
    syncUI();
  }

  function prunePeers(active) {
    Object.keys(state.peers).forEach(function (pid) {
      var peer = state.peers[pid];
      if (!peer.connected && active.indexOf(pid) < 0) { dropPeer(pid); }
    });
  }

  function handleSignal(msg) {
    if (!msg || msg.from === state.pid) { return; }
    var data = msg.data || {};
    if (msg.type === 'member-join') {
      if (state.role === 'host') {
        var joining = state.peers[msg.from] || createPeer(msg.from, data.sameNet);
        if (joining) { joining.no = data.no || 0; }
        state.problem = '';
        invite(msg.from, data.sameNet);
      }
      return;
    }
    if (msg.type === 'member-leave') {
      onMemberLeave(msg.from, data.who);
      return;
    }
    if (msg.type === 'offer') { acceptOffer(msg.from, msg.data); return; }
    if (msg.type === 'answer') { acceptAnswer(msg.from, msg.data); return; }
    if (msg.type === 'ice') { addIce(msg.from, msg.data); return; }
    if (msg.type === 'relay') {
      // 对方判定直连不上、改走服务器中转了：这边跟着改（同一条连接两边必须走同一种方式）
      if (state.role !== 'host') { state.hostPid = msg.from; }
      var peer = state.peers[msg.from] || (state.role === 'host' ? null : guestHostPeer());
      if (peer && !peer.connected) { enableRelay(peer); }
      return;
    }
    if (msg.type === 'app') {
      var sender = state.peers[msg.from] || (state.role === 'host' ? null : guestHostPeer());
      if (!sender) { return; }
      if (!sender.connected) { enableRelay(sender); }
      onControl(sender, msg.data || {});
    }
  }

  /** 对方离开：房主那边记下是哪台设备；访客那边等于"没人在了"（已直连的也保不住——对方页面一关，直连跟着断）。 */
  function onMemberLeave(pid, who) {
    if (who === 'host') {
      if (state.role !== 'host') {
        state.polling = false;
        clearTimeout(state.connectTimer);
        setProblem(GONE_SURE);
      }
      return;
    }
    var peer = state.peers[pid];
    if (!peer) { return; }
    var wasConnected = peer.connected;
    peer.connected = false;
    stopPeerRelay(pid, '连接断开');
    if (state.rx && state.rx.pid === pid) { failReceive('连接断开，文件没传完'); }
    settlePeerItems(pid, '连接断开');
    if (state.up && state.up.peer === pid) { state.up = null; }
    if (state.rxBatch && state.rxBatch.pid === pid) { state.rxBatch = null; }
    if (state.req && state.req.pid === pid) {
      state.req = null;
      $('dt-request').hidden = true;
    }
    dropPeer(pid);
    if (wasConnected) { flash(deviceName(peer) + ' 已断开（页面已关闭）', 'warn', 4000); }
  }

  /** 曾经连上的那条连接断了（掉线、对方页面被系统回收）：房主只需知道是哪台，访客得重新来。
   *  浏览器会对同一次断开先后报"通道关闭"和"连接失败"，所以只处理第一回。 */
  function linkLost(peer) {
    if (peer.lost || peer.relay) { return; }     // 走中转的没有"直连"可断；它只经 member-leave 处理
    peer.lost = true;
    if (state.rx && state.rx.pid === peer.pid) { failReceive('连接断开，文件没传完'); }
    settlePeerItems(peer.pid, '连接断开');
    if (state.up && state.up.peer === peer.pid) { state.up = null; }
    if (state.role === 'host') {
      flash(deviceName(peer) + ' 的连接断开了', 'warn', 5000);
      return;
    }
    // 已经有更具体的说法（比如"对方的页面已关闭"）就别用笼统的覆盖掉
    if (!peersConnected().length && !state.problem) { setProblem('连接断开了，请让对方重新生成配对码'); }
  }

  /* ---------- WebRTC ---------- */

  function createPeer(pid, sameNet) {
    if (state.peers[pid]) { return state.peers[pid]; }
    if (state.order.length >= MAX_PEERS) { return null; }
    var pc = new RTCPeerConnection({ iceServers: [{ urls: 'stun:stun.qq.com:3478' }] });
    var peer = {
      pid: pid, pc: pc, dc: null, connected: false,
      label: '设备 ' + (++state.counter),
      ice: [],
      streaming: false, cancelled: false,
      sameNet: typeof sameNet === 'boolean' ? sameNet : null,
      diagnosed: false, path: '', invitedAt: 0, connectTimer: 0, slow: false,
      everConnected: false, lost: false,
      relay: false,          // 这条连接走服务器中转（没有直连，控制消息经信令、文件经临时存放）
      serve: null            // share 模式经中转：正在给这台设备发的那个文件 {id, item, stop}
    };
    pc.onicecandidate = function (ev) {
      if (ev.candidate && !peer.relay) { sendSignal('ice', ev.candidate.toJSON(), pid); }
    };
    pc.onconnectionstatechange = function () {
      if (peer.relay || pc.connectionState !== 'failed') {
        return;      // 走中转的连接已经没有直连了；浏览器稍后补报的"失败"不算数
      }
      peer.connected = false;
        if (peer.everConnected) {
          // 曾经连上的连接断了（掉线、对方页面被回收）：这是"连接断了"，不是"网络不对"。
          // 必须用"曾经连上过"来判断：对方消失后浏览器先关通道、再报失败，
          // 只看"此刻是否连着"会把已经写好的"对方的页面已关闭"覆盖成诊断文案。
          linkLost(peer);
        } else {
          // 浏览器自己判失败比我们的 20 秒慢得多；走到这里说明确实连不上，按原因说清楚
          diagnose(state.role === 'host' ? peer : null);
        }
    };
    pc.ondatachannel = function (ev) { bindChannel(peer, ev.channel); };
    state.peers[pid] = peer;
    state.order.push(pid);
    return peer;
  }

  function invite(pid, sameNet) {
    var peer = createPeer(pid, sameNet);
    if (!peer) { return; }
    peer.invitedAt = Date.now();
    peer.diagnosed = false;
    armConnect(peer, peer);
    refreshStatus();
    if (has('nodirect')) { return; }
    bindChannel(peer, peer.pc.createDataChannel('file', { ordered: true }));
    peer.pc.createOffer()
      .then(function (offer) { return peer.pc.setLocalDescription(offer); })
      .then(function () { sendSignal('offer', { sdp: peer.pc.localDescription }, pid); })
      .catch(function () { diagnose(peer); });
  }

  function acceptOffer(pid, data) {
    if (!data || !data.sdp) { return; }
    var peer = createPeer(pid);
    if (!peer) { return; }
    if (has('nodirect') || peer.relay) { return; }     // 这条已经改走中转了：房主重新邀请也不必再试直连
    peer.pc.setRemoteDescription(data.sdp)
      .then(function () { flushIce(peer); return peer.pc.createAnswer(); })
      .then(function (answer) { return peer.pc.setLocalDescription(answer); })
      .then(function () { sendSignal('answer', { sdp: peer.pc.localDescription }, pid); })
      .catch(function () { diagnose(null); });
  }

  function acceptAnswer(pid, data) {
    var peer = state.peers[pid];
    if (!peer || !data || !data.sdp) { return; }
    peer.pc.setRemoteDescription(data.sdp).then(function () { flushIce(peer); }).catch(function () {});
  }

  function addIce(pid, data) {
    var peer = state.peers[pid];
    if (!peer || !data) { return; }
    if (!peer.pc.remoteDescription) { peer.ice.push(data); return; }
    peer.pc.addIceCandidate(data).catch(function () {});
  }

  function flushIce(peer) {
    peer.ice.splice(0).forEach(function (candidate) {
      peer.pc.addIceCandidate(candidate).catch(function () {});
    });
  }

  /* ---------- 传输层：控制消息统一出口 ---------- */

  /** 给某台设备发一条控制消息。直连走数据通道，走中转的经信令转发——上面的协议不用关心走哪条。 */
  function ctl(peer, msg) {
    if (!peer) { return; }
    if (peer.relay) { sendSignal('app', msg, peer.pid); return; }
    var dc = peer.dc;
    if (dc && dc.readyState === 'open') {
      try { dc.send(JSON.stringify(msg)); } catch (e) { /* ignore */ }
    }
  }

  /** 通道可用了（直连连上、或改走中转）：两种方式在这里汇合，后面的事都一样。 */
  function onChannelUp(peer) {
    clearTimeout(peer.connectTimer);
    clearTimeout(state.connectTimer);
    peer.connected = true;
    peer.diagnosed = false;
    peer.slow = false;
    peer.everConnected = true;
    peer.lost = false;
    state.slow = false;
    if (state.role !== 'host') { state.problem = ''; state.gone = false; }
    hideChoose();
    if (state.role === 'host' && state.mode === 'share') { publishList(peer); }
    if (state.role === 'guest' && state.pendingOffer) {
      var queued = state.pendingOffer;
      state.pendingOffer = null;
      offerFiles(queued);
    }
    if (!peer.relay) { markPath(peer); }
    flash(state.role === 'host' ? deviceName(peer) + (peer.relay ? ' 已连上（经服务器中转）' : ' 已连接')
      : '已连接' + (peer.relay ? '（经服务器中转）' : ''), peer.relay ? 'relay' : 'ok', peer.relay ? 6000 : 3500);
    syncUI();
    refreshStatus();
  }

  /** 把这条连接改成走服务器中转：直连那套（PeerConnection）整个收掉，免得它稍后报"失败"把状态搅乱。 */
  function enableRelay(peer) {
    if (!peer || peer.relay) { return; }
    if (peer.connected) { return; }               // 直连已经通了，没必要改
    peer.relay = true;
    peer.path = '服务器中转';
    clearTimeout(peer.connectTimer);
    peer.pc.onconnectionstatechange = null;
    peer.pc.ondatachannel = null;
    if (peer.dc) {
      peer.dc.onopen = null;
      peer.dc.onclose = null;
      peer.dc.onmessage = null;
      peer.dc = null;
    }
    try { peer.pc.close(); } catch (e) { /* ignore */ }
    if (state.role !== 'host') { clearTimeout(state.connectTimer); }
    onChannelUp(peer);
  }

  /** 改道前先占一个中转名额：名额按连接算，满了就留在直连诊断上，并说清出路。
   *  服务端按两端 pid 去重，双方同时申请也只占一个；失败不推、也不发 relay 消息。 */
  function switchToRelay(peer) {
    if (!peer || peer.connected || peer.relay) { return; }
    var to = state.role === 'host' ? peer.pid : (state.hostPid || state.order[0] || '');
    api('/rooms/' + state.rid + '/relay', { from: state.pid, to: to })
      .then(function () {
        if (peer.connected || peer.relay) { return; }
        enableRelay(peer);
        sendSignal('relay', {}, peer.pid);
        refreshStatus();
      })
      .catch(function (err) {
        if (err.status === 409) {
          relayFull(peer);
        } else {
          // 网络抖动等临时失败：退回诊断文案，别让人干等
          setProblem(state.role === 'host'
            ? '服务器中转暂时没连上，请让这台设备连同一个 WiFi 或用热点后重新扫码'
            : '服务器中转暂时没连上，请连上和对方相同的 WiFi 或对方的热点后重新扫码');
        }
      });
  }

  function relayFull(peer) {
    peer.relayFull = true;
    refreshStatus();
    if (state.role === 'host') {
      flash('服务器中转名额已满（' + RELAY_SLOT_MAX + ' 台）；这台设备请连同一个 WiFi 或用热点', 'warn', 10000);
    } else {
      setProblem('服务器中转名额已满（' + RELAY_SLOT_MAX + ' 台），请连上和对方相同的 WiFi 或对方的热点后重新扫码');
    }
  }

  function bindChannel(peer, dc) {
    peer.dc = dc;
    dc.binaryType = 'arraybuffer';
    dc.bufferedAmountLowThreshold = LOW_WATER;
    dc.onopen = function () { onChannelUp(peer); };
    dc.onclose = function () {
      if (state.peers[peer.pid] !== peer) { return; }     // 已被移除（对方告别那条路已经处理过）
      peer.connected = false;
      if (peer.everConnected) { linkLost(peer); }
      syncUI();
      refreshStatus();
    };
    dc.onmessage = function (ev) {
      if (typeof ev.data === 'string') { onControl(peer, ev.data); } else { onChunk(peer, ev.data); }
    };
  }

  /* ---------- 模式选择 ---------- */

  function chooseMode(mode) {
    state.mode = mode;
    state.role = 'host';
    createRoom(mode);
  }

  function showPair(rid) {
    var box = $('dt-qr');
    box.innerHTML = '';
    var url = location.origin + location.pathname + '?r=' + rid;
    if (window.QRCode) {
      new window.QRCode(box, {
        text: url, width: 200, height: 200, correctLevel: window.QRCode.CorrectLevel.M
      });
    }
    $('dt-code').textContent = rid;
    $('dt-pair').hidden = false;
  }

  function hideChoose() {
    $('dt-choose').hidden = true;
  }

  /* ---------- share 模式：房主 ---------- */

  function addFiles(list) {
    var files = Array.prototype.slice.call(list || []);
    if (!files.length) { return; }
    files.forEach(function (file) {
      state.files.push({ id: 'f' + (++state.seq), file: file, name: file.name, size: file.size });
    });
    renderShareList();
    peersConnected().forEach(publishList);
    syncUI();
    flash('已加入分享清单（' + state.files.length + ' 个）' +
      (peersConnected().length ? '' : '，其他设备扫码即可看到'));
  }

  function renderShareList() {
    var list = $('dt-share-list');
    list.innerHTML = '';
    state.files.forEach(function (entry) {
      var row = makeRow(list, entry.name, entry.size, {
        btnText: '移除',
        onBtn: function () {
          state.files = state.files.filter(function (item) { return item.id !== entry.id; });
          relayDiscard(entry.blob);          // 已经加密上传过的，从服务器上撤掉
          entry.blob = null;
          renderShareList();
          peersConnected().forEach(publishList);
          syncUI();
        }
      });
      row.btn.classList.add('dt-link');
      row.btn.classList.remove('dt-btn');
    });
    $('dt-share-empty').hidden = state.files.length > 0;
  }

  function publishList(peer) {
    if (!peer || !peer.connected) { return; }
    ctl(peer, {
      t: 'list',
      files: state.files.map(function (entry) {
        return { id: entry.id, name: entry.name, size: entry.size };
      })
    });
  }

  function relayFailText(err) {
    var detail = err && (err.message || err.name || '');
    return quotaError(err) || '服务器中转没成功（' + (detail ? detail.slice(0, 80) : err === undefined ? '内部错误' : String(err)) + '）';
  }

  /** 中转失败时告诉对方"别等了"。额度类的原因对方也得知道该怎么换路。 */
  function relayRefuse(peer, msgId, err) {
    var code = err && err.data && err.data.error;
    ctl(peer, { t: 'relay-refused', id: msgId, reason: code || 'failed' });
  }

  function serveFetch(peer, msg) {
    var entry = null;
    state.files.forEach(function (item) { if (item.id === msg.id) { entry = item; } });
    if (!entry) { ctl(peer, { t: 'gone', id: msg.id }); return; }
    if (peer.streaming) { ctl(peer, { t: 'busy', id: msg.id }); return; }
    if (peer.relay) { relayServe(peer, entry, msg.ecdhPub); return; }
    streamFile(peer, entry).catch(function (err) {
      if (String(err && err.message) !== 'cancelled') {
        flash(deviceName(peer) + ' 的下载中断：' + (err && err.message ? err.message : '未知原因'), 'warn', 5000);
      }
    });
  }

  /** share 模式经中转：对方点了哪个文件，才加密上传哪一个。
   *  同一个文件被多台设备下载只上传一次（密钥分别包装给各台），所以课件场景不必重复占服务器。 */
  function relayServe(peer, entry, ecdhPub) {
    if (!ecdhPub) {                    // 对方没带公钥就包不了密钥：早点说清楚，别走到一半才失败
      ctl(peer, { t: 'relay-refused', id: entry.id, reason: 'failed' });
      flash(deviceName(peer) + ' 那边没给出加密用的公钥，没法经中转发送', 'warn', 6000);
      return;
    }
    var self = { id: entry.id, item: null, stop: null, size: entry.size };
    var cancelled = false;
    var op = null;
    self.stop = function () { cancelled = true; if (op) { op.abort(); } };
    peer.serve = self;
    peer.streaming = true;
    peer.cancelled = false;
    self.item = addProgressItem(entry.name, entry.size, labelFor(peer), peer.pid);
    syncUI();
    refreshStatus();

    function upload() {
      entry.blob = { partial: true };          // 占位：这次没传成就当没有缓存
      return relayUploadFile(entry, function (running) { op = running; }, function (cur) {
        setItemState(self.item, paceText('上传到服务器', cur), cur.got / Math.max(1, cur.size) * 100);
      }, peer.pid).then(function (blob) {
        op = null;
        entry.blob = blob;
        return blob;
      }, function (err) {
        op = null;
        entry.blob = null;
        throw err;
      });
    }

    // 包装密钥要用这台设备自己的 ECDH 私钥：房主这边是第一次用到，得先生成
    var ready = (entry.blob && entry.blob.bid ? Promise.resolve(entry.blob) : upload())
      .then(function (blob) { return ecdhPair().then(function (mine) { return { blob: blob, mine: mine }; }); });

    ready.then(function (got) {
      if (cancelled) { throw new Error('cancelled'); }
      var blob = got.blob;
      return relayWrap(blob.key, ecdhPub, got.mine).then(function (wrapped) {
        if (cancelled) { throw new Error('cancelled'); }
        setItemState(self.item, '已上传到服务器，等对方下载');
        // ecdhPub 是这台设备自己的公钥：对方要用它才能解开文件密钥
        return ecdhPubOf().then(function (mine) {
          return ctl(peer, {
            t: 'begin', relay: true, id: entry.id, name: entry.name, size: entry.size,
            bid: blob.bid, cipher: blob.cipher, iv: blob.iv, wrapped: wrapped, ecdhPub: mine
          });
        });
      });
    }).catch(function (err) {
      op = null;
      peer.streaming = false;
      peer.serve = null;
      var wasCancel = cancelled || String(err && err.message) === 'cancelled';
      settleItem(self.item, wasCancel ? '已取消' : relayFailText(err));
      if (!wasCancel) { flash(relayFailText(err), 'warn', 6000); }
      relayRefuse(peer, entry.id, wasCancel ? { data: { error: 'cancelled' } } : err);
      syncUI();
      refreshStatus();
    });
  }

  /** 对方下完了 / 不要了 / 掉线了：把这次经中转的发送收尾。 */
  function stopPeerRelay(pid, reason) {
    var peer = state.peers[pid];
    if (peer && peer.serve) {
      var serve = peer.serve;
      peer.serve = null;
      peer.streaming = false;
      serve.stop();
      settleItem(serve.item, reason || '已中断');
    }
    if (state.up && state.up.peer === pid && state.up.abort) { state.up.abort(); }
  }

  /* ---------- share 模式：扫码方 ---------- */

  function renderDownloads(files) {
    var list = $('dt-download-list');
    list.innerHTML = '';
    $('dt-download-empty').hidden = files.length > 0;
    $('dt-download-empty').textContent = '对方还没有添加文件';
    files.forEach(function (item) {
      var row = makeRow(list, item.name, item.size, {
        btnText: '下载',
        onBtn: function () {
          if (row.busy) { return; }
          var peer = peersConnected()[0];
          if (!peer) { flash('还没连上对方，稍等一下再点', 'warn'); return; }
          row.busy = true;
          row.li.classList.add('is-busy');
          row.btn.disabled = true;
          row.btn.textContent = peer.relay ? '准备中…' : '等待对方…';
          if (!peer.relay) {
            peer.dc.send(JSON.stringify({ t: 'fetch', id: item.id }));
          } else {
            // 经中转要给对方一把公钥，它才能把文件密钥包好了发过来
            ecdhPubOf().then(function (pub) {
              ctl(peer, { t: 'fetch', id: item.id, ecdhPub: pub });
            }).catch(function () { releaseFetch('下载', '加密用不了：这个浏览器不支持', 'warn'); });
          }
          state.pendingFetch = { id: item.id, row: row };
        }
      });
    });
  }

  /** 把"点了下载"的那一行恢复成可再点（对方忙、文件没了、失败、取消都用它）。 */
  function releaseFetch(btnText, flashText, kind) {
    var pending = state.pendingFetch;
    state.pendingFetch = null;
    if (pending) {
      pending.row.li.classList.remove('is-busy');
      pending.row.busy = false;
      pending.row.btn.disabled = false;
      pending.row.btn.textContent = btnText;
    }
    if (flashText) { flash(flashText, kind || 'warn', 5000); }
  }

  /* ---------- receive 模式：扫码方发送 ---------- */

  function offerFiles(list) {
    var files = Array.prototype.slice.call(list || []);
    if (!files.length) { return; }
    var peer = peersConnected()[0];
    if (!peer) {
      // 还没连上就先存着，连上后自动发（手机上经常手快过连接速度）
      state.pendingOffer = files;
      flash('已选 ' + files.length + ' 个文件，连上对方后自动发送', 'busy', 6000);
      syncUI();
      return;
    }
    if (state.up) { flash('上一批还在传，稍等', 'warn'); return; }
    var batchId = 'b' + Math.random().toString(36).slice(2, 8);
    var entries = files.map(function (file) {
      return { id: 'u' + (++state.seq), file: file, name: file.name, size: file.size };
    });
    var total = entries.reduce(function (sum, item) { return sum + item.size; }, 0);
    state.up = { peer: peer.pid, id: batchId, entries: entries, index: 0, abort: null, wait: null };
    ctl(peer, {
      t: 'offer', batchId: batchId,
      files: entries.map(function (item) { return { name: item.name, size: item.size }; }),
      total: total
    });
    flash('已发出 ' + entries.length + ' 个文件，等对方点「接收」…', 'busy', 6000);
    syncUI();
  }

  function startUpload() {
    var up = state.up;
    var peer = state.peers[up.peer];
    if (!peer || !peer.connected) { flash('对方已断开', 'warn'); state.up = null; syncUI(); return; }
    flash('对方已同意，开始发送…', 'busy', 4000);
    (function next() {
      if (!state.up || up.index >= up.entries.length) {
        if (state.up && peer.connected) { ctl(peer, { t: 'done', batchId: up.id }); }
        state.up = null;
        flash('发送完成，对方已收到', 'ok');
        syncUI();
        refreshStatus();
        return;
      }
      var entry = up.entries[up.index];
      up.index += 1;
      (peer.relay ? relaySendFile(peer, entry, up) : streamFile(peer, entry)).then(next).catch(function (err) {
        var why = String(err && err.message);
        if (why !== 'cancelled') {
          flash(why === 'refused' ? '对方没收成：' + (err.reason || '接收失败') : '发送中断', 'warn', 5000);
        }
        state.up = null;
        syncUI();
        refreshStatus();
      });
    }());
  }

  /** receive 模式经中转：逐个文件"加密上传 → 告诉对方 → 等对方下载完的回执"，回执到了才发下一个。
   *  对方一次只收一个文件，所以这里不能像直连那样把一批连着推。 */
  function relaySendFile(peer, entry, up) {
    var pair = null;
    var pubB64 = '';
    var blob = null;
    peer.streaming = true;
    peer.cancelled = false;
    var item = addProgressItem(entry.name, entry.size, labelFor(peer), peer.pid);
    syncUI();
    return ecdhPair().then(function (mine) {
      pair = mine;
      return crypto.subtle.exportKey('spki', mine.publicKey).then(b64);    // 公钥要转成文本才能随消息发
    }).then(function (pub) {
      pubB64 = pub;
      return relayUploadFile(entry, function (running) { up.abort = running.abort; }, function (cur) {
        setItemState(item, paceText('上传到服务器', cur), cur.got / Math.max(1, cur.size) * 100);
      }, 'host');
    }).then(function (uploaded) {
      blob = uploaded;
      up.abort = null;
      return relayWrap(blob.key, up.ecdhPub, pair);
    }).then(function (wrapped) {
      setItemState(item, '已上传到服务器，等对方下载');
      return ctl(peer, {
        t: 'begin', relay: true, id: entry.id, name: entry.name, size: entry.size,
        bid: blob.bid, cipher: blob.cipher, iv: blob.iv, wrapped: wrapped, ecdhPub: pubB64
      });
    }).then(function () {
      // 等对方的回执：下完了 / 没收成 / 取消了
      return new Promise(function (resolve, reject) {
        var waiting = { id: entry.id, startedAt: 0 };
        up.wait = waiting;
        waiting.ok = function () {
          peer.streaming = false;
          peer.serve = null;
          up.wait = null;
          settleItem(item, '已发送');
          resolve();
        };
        waiting.fail = function (reason) {
          peer.streaming = false;
          peer.serve = null;
          up.wait = null;
          settleItem(item, reason || '对方接收失败');
          relayDiscard(blob);
          var err = new Error('refused');
          err.reason = reason || '接收失败';
          reject(err);
        };
        waiting.progress = function (got) {
          var now = Date.now();
          if (!up.wait || (waiting.painted && now - waiting.painted < 900)) { return; }
          waiting.painted = now;
          if (!waiting.startedAt) { waiting.startedAt = now - got / RELAY_SLOW_BPS * 1000; }
          var cur = { got: got, size: entry.size, startAt: waiting.startedAt };
          setItemState(item, paceText('对方下载中', cur), got / Math.max(1, cur.size) * 100);
        };
        peer.serve = { id: entry.id, item: item, stop: function () {
          peer.streaming = false;
          peer.serve = null;
          up.wait = null;
          settleItem(item, '已取消');
          relayDiscard(blob);
          reject(new Error('cancelled'));
        } };
      });
    });
  }

  /* ---------- receive 模式：房主 ---------- */

  function onOffer(peer, msg) {
    if (state.req || state.rx || state.rxBatch || state.relayQueue.length) {
      ctl(peer, { t: 'decline', batchId: msg.batchId, reason: 'busy' });
      return;
    }
    if (state.auto) { acceptBatch(peer, msg); return; }
    state.req = { pid: peer.pid, id: msg.batchId, files: msg.files || [], total: msg.total || 0 };
    $('dt-req-title').textContent = deviceName(peer) + ' 想发来 ' + (msg.files || []).length + ' 个文件 · 共 ' + fmt(msg.total || 0) +
      (peer.relay ? '（经服务器中转，较慢）' : '');
    var list = $('dt-req-list');
    list.innerHTML = '';
    (msg.files || []).slice(0, 50).forEach(function (item) {
      var li = document.createElement('li');
      li.textContent = item.name + ' · ' + fmt(item.size);
      list.appendChild(li);
    });
    $('dt-req-dir').textContent = (state.dirHandle
      ? '将保存到「' + state.dirHandle.name + '」，同名文件自动加序号。'
      : '将保存到浏览器下载目录，同名文件自动加序号。') +
      // 走中转前让人心里有数：这个量大概要等多久
      (peer.relay && msg.total ? '经服务器中转，' + fmt(msg.total) + ' 大约要' + humanTime(msg.total / RELAY_SLOW_BPS) + '。' : '');
    $('dt-request').hidden = false;
    refreshStatus();
    syncUI();
  }

  function acceptBatch(peer, msg) {
    state.req = null;
    $('dt-request').hidden = true;
    state.rxBatch = { pid: peer.pid, id: msg.batchId };
    var accept = { t: 'accept', batchId: msg.batchId };
    if (!peer.relay) {
      ctl(peer, accept);
    } else {
      // 经中转：把自己的公钥一并给对方，它才能把文件密钥包好了发过来
      ecdhPubOf().then(function (pub) { accept.ecdhPub = pub; ctl(peer, accept); })
        .catch(function () { flash('加密用不了：这个浏览器不支持', 'warn', 6000); });
    }
    flash(peer.relay ? '已同意，经服务器中转接收（较慢）…' : '已同意，正在接收…', 'busy', 4000);
    syncUI();
    refreshStatus();
  }

  function declineBatch() {
    if (!state.req) { return; }
    var peer = state.peers[state.req.pid];
    if (peer && peer.connected) {
      ctl(peer, { t: 'decline', batchId: state.req.id });
    }
    state.req = null;
    $('dt-request').hidden = true;
    flash('已拒绝', 'info');
    refreshStatus();
    syncUI();
  }

  /* ---------- 传输原语 ---------- */

  /** 每台设备的实际分块：Chrome 支持 256KB，Safari 只到 64KB，按协商值自适应。 */
  function chunkSizeFor(peer) {
    var max = peer && peer.pc && peer.pc.sctp && peer.pc.sctp.maxMessageSize;
    if (max && max > 32 * 1024) { return Math.min(CHUNK_MAX, max - 1024); }
    return CHUNK_SAFE;
  }

  /** 发送一块数据：水位到顶就等回填；队列满（Chrome 会直接抛）也等回填再重试，不丢块。 */
  function guardedSend(dc, payload, attempt) {
    var tries = attempt || 0;
    if (dc.readyState !== 'open') { return Promise.reject(new Error('closed')); }
    if (typeof payload.byteLength === 'number' && dc.bufferedAmount + payload.byteLength > HIGH_WATER) {
      return waitDrain(dc).then(function () { return guardedSend(dc, payload, tries); });
    }
    try {
      dc.send(payload);
      return Promise.resolve();
    } catch (err) {
      if (tries >= 6) { return Promise.reject(err); }
      return waitDrain(dc).then(function () { return guardedSend(dc, payload, tries + 1); });
    }
  }

  function streamFile(peer, entry) {
    var dc = peer.dc;
    if (!dc || dc.readyState !== 'open') { return Promise.reject(new Error('closed')); }
    peer.streaming = true;
    peer.cancelled = false;
    var chunk = chunkSizeFor(peer);
    var item = addProgressItem(entry.name, entry.size, labelFor(peer), peer.pid);
    syncUI();

    var readPos = 0;
    var pendingRead = null;
    var sent = 0;
    var total = Math.max(1, entry.size);

    // 预读：始终保持一块在飞，读盘与发送重叠（顺序仍由 pendingRead 保证）
    function kick() {
      if (pendingRead || readPos >= entry.size) { return; }
      var start = readPos;
      var end = Math.min(entry.size, start + chunk);
      readPos = end;
      pendingRead = entry.file.slice(start, end).arrayBuffer();
    }
    kick();

    function step() {
      if (dc.readyState !== 'open') { return Promise.reject(new Error('closed')); }
      if (peer.cancelled) { return Promise.reject(new Error('cancelled')); }
      if (!pendingRead) {
        return guardedSend(dc, JSON.stringify({ t: 'end', id: entry.id })).then(function () {
          settleItem(item, '已发送');
        });
      }
      var reading = pendingRead;
      pendingRead = null;
      kick();
      return reading.then(function (buf) {
        return guardedSend(dc, buf).then(function () {
          sent += buf.byteLength;
          setItemState(item, '发送中', Math.round(sent / total * 100));
        });
      }).then(step);
    }

    return guardedSend(dc, JSON.stringify({
      t: 'begin', id: entry.id, name: entry.name, size: entry.size
    })).then(step).then(function () {
      peer.streaming = false;
    }, function (err) {
      peer.streaming = false;
      settleItem(item, String(err && err.message) === 'cancelled' ? '已取消' : '未完成');
      throw err;
    });
  }

  function waitDrain(dc) {
    return new Promise(function (resolve) {
      var done = function () {
        dc.removeEventListener('bufferedamountlow', done);
        resolve();
      };
      dc.addEventListener('bufferedamountlow', done);
      setTimeout(done, 4000);
    });
  }

  /* ---------- 服务器中转：加密、上传、下载 ---------- */

  function b64(data) {
    var bytes = data instanceof ArrayBuffer ? new Uint8Array(data) : data;
    var text = '';
    for (var i = 0; i < bytes.length; i += 0x8000) {
      text += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(bytes.length, i + 0x8000)));
    }
    return btoa(text);
  }

  function unb64(text) {
    var raw = atob(text);
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
    return out;
  }

  function joinBytes(parts) {
    var total = 0;
    parts.forEach(function (part) { total += part.byteLength; });
    var out = new Uint8Array(total);
    var at = 0;
    parts.forEach(function (part) { out.set(part, at); at += part.byteLength; });
    return out;
  }

  function delay(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  /** 这台设备的 ECDH 密钥对（懒生成、整个页面周期复用）。私钥不出浏览器。 */
  function ecdhPair() {
    if (state.ecdh) { return Promise.resolve(state.ecdh); }
    return crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveKey'])
      .then(function (pair) { state.ecdh = pair; return pair; });
  }

  function ecdhPubOf() {
    return ecdhPair().then(function (pair) { return crypto.subtle.exportKey('spki', pair.publicKey); }).then(b64);
  }

  /** 两边各自用"自己的私钥 + 对方的公钥"推出同一把包装密钥：上传方加密、下载方解密。 */
  function wrapKey(remotePub, mine, usage) {
    return crypto.subtle.importKey('spki', unb64(remotePub), { name: 'ECDH', namedCurve: 'P-256' }, false, [])
      .then(function (remote) {
        return crypto.subtle.deriveKey({ name: 'ECDH', public: remote }, mine.privateKey,
          { name: 'AES-GCM', length: 256 }, false, [usage]);
      });
  }

  /** 文件密钥（32 字节）→ {12 字节 iv ‖ 密文} 的 base64。经信令转发，服务端拿到也解不开。 */
  function relayWrap(fileKey, remotePub, mine) {
    return wrapKey(remotePub, mine, 'encrypt').then(function (kek) {
      var iv = crypto.getRandomValues(new Uint8Array(12));
      return crypto.subtle.encrypt({ name: 'AES-GCM', iv: iv }, kek, fileKey).then(function (sealed) {
        return b64(joinBytes([iv, new Uint8Array(sealed)]));
      });
    });
  }

  function relayUnwrap(wrapped, remotePub, mine) {
    var raw = unb64(wrapped);
    return wrapKey(remotePub, mine, 'decrypt').then(function (kek) {
      return crypto.subtle.decrypt({ name: 'AES-GCM', iv: raw.subarray(0, 12) }, kek, raw.subarray(12));
    }).then(function (key) {
      return crypto.subtle.importKey('raw', new Uint8Array(key), { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']);
    });
  }

  /** 第 index 块的初始向量：4 字节随机前缀 + 8 字节块序号。 */
  function encIv(prefix, index) {
    var iv = new Uint8Array(12);
    iv.set(prefix, 0);
    for (var i = 11; i >= 4; i--) {
      iv[i] = index & 255;
      index = Math.floor(index / 256);
    }
    return iv;
  }

  function testHeaders() {
    return has('other') ? { 'X-DT-Test-Net': 'other' } : {};
  }

  /** 带进度的上传 / 普通 JSON 请求。网络类错误（断网、超时）统一成 Error('network')，调用方据此续传。
   *  onStart 会拿到 XMLHttpRequest 本身——要能中途掐断上传，就得留住它。 */
  function xhrJson(method, url, body, onProgress, onStart) {
    return new Promise(function (resolve, reject) {
      var xhr = new XMLHttpRequest();
      var done = false;
      function once(fn) { if (!done) { done = true; fn(); } }
      xhr.open(method, url);
      if (onStart) { onStart(xhr); }
      Object.keys(testHeaders()).forEach(function (name) { xhr.setRequestHeader(name, testHeaders()[name]); });
      xhr.setRequestHeader('Content-Type', body instanceof ArrayBuffer ? 'application/octet-stream' : 'application/json');
      if (onProgress && xhr.upload) {
        xhr.upload.onprogress = function (ev) { if (ev.lengthComputable) { onProgress(ev.loaded, ev.total); } };
      }
      xhr.onload = function () {
        var data = {};
        try { data = JSON.parse(xhr.responseText); } catch (e) { /* ignore */ }
        if (xhr.status >= 200 && xhr.status < 300) {
          once(function () { resolve(data); });
        } else {
          var err = new Error('HTTP ' + xhr.status);
          err.status = xhr.status;
          err.data = data;
          once(function () { reject(err); });
        }
      };
      xhr.onerror = function () { once(function () { reject(new Error('network')); }); };
      xhr.ontimeout = function () { once(function () { reject(new Error('network')); }); };
      xhr.onabort = function () { once(function () { reject(new Error('cancelled')); }); };
      xhr.send(body instanceof ArrayBuffer ? body : (body ? JSON.stringify(body) : null));
    });
  }

  function relayDiscard(blob) {
    if (!blob || !blob.bid) { return; }
    api('/blobs/' + blob.bid + '/delete', { from: state.pid }).catch(function () {});
  }

  function quotaError(err) {
    var code = err && err.data && err.data.error;
    if (code === 'file-too-big') { return '文件超过服务器中转的上限（' + fmt(RELAY_MAX) + '）'; }
    if (code === 'room-quota') { return '这个配对码经服务器中转的量已到上限（1GB）'; }
    if (code === 'daily-quota') { return '今天服务器中转的总额度已用完，明天再来，或改用同一个 WiFi / 热点'; }
    if (code === 'store-full' || code === 'store-unavailable') { return '服务器的临时空间不够，稍后再试'; }
    return '';
  }

  /** 把一个文件加密后上传：每块明文单独 AES-GCM，按 PUT_GROUP 块一组顺序 PUT。
   *  服务端只按密文字节 offset 追加；失败后按 state.have 跳过完整块，并从部分块的字节位置续传。
   *  resolve 成 {bid, key, ckey, iv, cipher}；被中止或失败时把服务器上的半成品删掉。 */
  function relayUploadFile(entry, register, onProgress, to) {
    if (entry.size > RELAY_MAX) {
      var tooBig = new Error('HTTP 413');
      tooBig.status = 413;
      tooBig.data = { error: 'file-too-big' };
      return Promise.reject(tooBig);
    }
    var key = crypto.getRandomValues(new Uint8Array(32));
    var prefix = crypto.getRandomValues(new Uint8Array(4));
    var pieces = Math.ceil(entry.size / ENC_CHUNK);
    var cipherSize = entry.size + pieces * ENC_TAG;
    var running = { abort: function () {
      running.aborted = true;
      if (running.xhr) { try { running.xhr.abort(); } catch (e) { /* ignore */ } }   // 真把在传的那一片掐断
    }, xhr: null, aborted: false };
    var cur = { got: 0, size: entry.size, startAt: Date.now() };
    var bid = '';
    var ckey = null;
    var retries = 0;
    register(running);

    function pieceCipher(index) {
      var start = index * ENC_CHUNK;
      var end = Math.min(entry.size, start + ENC_CHUNK);
      return entry.file.slice(start, end).arrayBuffer().then(function (plain) {
        return crypto.subtle.encrypt({ name: 'AES-GCM', iv: encIv(prefix, index) }, ckey, plain);
      });
    }

    function putGroup(fromPiece, offset, skipBytes) {
      var count = Math.min(PUT_GROUP, pieces - fromPiece);
      var base = cur.got;
      var chain = Promise.resolve();
      var ciphers = [];
      for (var i = 0; i < count; i++) {
        (function (index) {
          chain = chain.then(function () { return pieceCipher(index); }).then(function (sealed) {
            ciphers.push(new Uint8Array(sealed));
          });
        }(fromPiece + i));
      }
      return chain.then(function () {
        var buf = joinBytes(ciphers);
        var payload = skipBytes ? buf.slice(skipBytes) : buf;
        var groupEnd = Math.min(entry.size, (fromPiece + count) * ENC_CHUNK);
        var groupPlain = groupEnd - Math.min(entry.size, fromPiece * ENC_CHUNK);
        var remainingPlain = groupPlain * payload.byteLength / buf.byteLength;
        return xhrJson('PUT', API + '/blobs/' + bid + '?pid=' + state.pid + '&offset=' + offset, payload.buffer, function (loaded, total) {
          cur.got = base + groupPlain - remainingPlain + remainingPlain * loaded / total;
          onProgress(cur);
        }, function (xhr) { running.xhr = xhr; }).then(function () {
          running.xhr = null;
          cur.got = groupEnd;
          onProgress(cur);
          return RELAY_DELAY_MS ? delay(RELAY_DELAY_MS * 3) : null;   // 自测用：放慢才抓得住"传到一半"
        }).then(function () {
          return { to: fromPiece + count, len: payload.byteLength };
        });
      });
    }

    function uploadFrom(fromPiece, offset, skipBytes) {
      if (fromPiece >= pieces) { return Promise.resolve(); }
      return putGroup(fromPiece, offset, skipBytes).then(function (step) {
        retries = 0;
        return uploadFrom(step.to, offset + step.len);
      }, function (err) {
        if (err.message === 'cancelled') { throw err; }
        var retryable = err.message === 'network' || err.status === 408 || err.status === 429 || err.status >= 500 ||
          (err.status === 400 && err.data && err.data.error === 'short body');
        if (!retryable || ++retries > 3) { throw err; }
        return delay(1500).then(function () {
          return xhrJson('GET', API + '/blobs/' + bid + '/state?pid=' + state.pid);
        }).then(function (st) {
          if (!Number.isInteger(st.have) || st.have < 0 || st.have > cipherSize) { throw err; }
          if (st.have === cipherSize) { return; }
          var piece = Math.floor(st.have / (ENC_CHUNK + ENC_TAG));
          var pieceOffset = piece * (ENC_CHUNK + ENC_TAG);
          var skip = st.have - pieceOffset;
          if (piece >= pieces || skip >= ENC_CHUNK + ENC_TAG) { throw err; }
          cur.got = Math.min(entry.size, piece * ENC_CHUNK);
          onProgress(cur);
          return uploadFrom(piece, st.have, skip);
        }, function () { throw err; });
      });
    }

    return crypto.subtle.importKey('raw', key, { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']).then(function (k) {
      ckey = k;
      return xhrJson('POST', API + '/rooms/' + state.rid + '/blobs', {
        pid: state.pid, name: entry.name, size: cipherSize, to: to || 'host'
      });
    }).then(function (res) {
      bid = res.bid;
      onProgress(cur);
      return uploadFrom(0, 0);
    }).then(function () {
      return xhrJson('POST', API + '/blobs/' + bid + '/close', { from: state.pid });
    }).then(function () {
      if (running.aborted) { throw new Error('cancelled'); }
      return { bid: bid, key: key, ckey: ckey, iv: b64(prefix), cipher: cipherSize };
    }).catch(function (err) {
      if (bid) { relayDiscard({ bid: bid }); }
      throw err;
    });
  }

  /** 从服务器下载密文、边下边解密、边解边交给 sink。可被 cur.abort() 打断。 */
  function relayDownload(cur, msg, ckey, sink, onPiece) {
    var prefix = unb64(msg.iv);
    var pieces = Math.ceil(cur.size / ENC_CHUNK);
    var ctrl = new AbortController();
    cur.abort = function () {
      if (cur.stopped) { return; }
      cur.stopped = true;
      try { ctrl.abort(); } catch (e) { /* ignore */ }
    };
    return fetch(API + '/blobs/' + msg.bid + '?pid=' + state.pid, { signal: ctrl.signal, cache: 'no-store', headers: testHeaders() })
      .then(function (res) {
        if (!res.ok) {
          var err = new Error('HTTP ' + res.status);
          err.status = res.status;
          throw err;
        }
        var reader = res.body.getReader();
        var held = new Uint8Array(0);
        function want(n) {
          return new Promise(function (resolve, reject) {
            (function step() {
              if (cur.stopped) { reject(Object.assign(new Error('cancelled'), { name: 'AbortError' })); return; }
              if (held.byteLength >= n) {
                var out = held.slice(0, n);
                held = held.slice(n);
                resolve(out);
                return;
              }
              reader.read().then(function (chunk) {
                if (cur.stopped) { reject(Object.assign(new Error('cancelled'), { name: 'AbortError' })); return; }
                if (chunk.done) { reject(new Error('short')); return; }
                held = held.byteLength ? joinBytes([held, chunk.value]) : chunk.value;
                step();
              }, reject);
            }());
          });
        }
        function loop(index) {
          if (cur.stopped) { return Promise.reject(Object.assign(new Error('cancelled'), { name: 'AbortError' })); }
          if (index >= pieces) { return Promise.resolve(); }
          var plainLen = Math.min(ENC_CHUNK, cur.size - index * ENC_CHUNK);
          return want(plainLen + ENC_TAG).then(function (sealed) {
            return crypto.subtle.decrypt({ name: 'AES-GCM', iv: encIv(prefix, index) }, ckey, sealed);
          }).then(function (plain) {
            return sink(plain);
          }).then(function () {
            if (onPiece) { onPiece(cur.got); }
            return RELAY_DELAY_MS ? delay(RELAY_DELAY_MS) : null;     // 自测用：放慢才抓得住"传到一半"
          }).then(function () {
            return loop(index + 1);
          });
        }
        return loop(0);
      });
  }

  /* ---------- 接收 ---------- */

  /** 把一块明文交给落盘或内存（串行保证顺序；返回的 Promise 用来做背压）。 */
  function pushPlain(cur, buf) {
    cur.last = Date.now();
    cur.chain = cur.chain.then(function () {
      if (cur.writable) { return cur.writable.write(buf); }
      if (cur.chunks) { cur.chunks.push(buf); }
      return undefined;
    }).then(function () {
      cur.got += buf.byteLength;
      setItemState(cur.item, cur.relay ? paceText('下载中', cur) : '接收中',
        cur.size ? Math.round(cur.got / cur.size * 100) : 0);
    });
    return cur.chain;
  }

  /** 收尾：字节数核对、关闭文件、给出"保存"按钮。resolve 成 true = 完整收到。 */
  function finalizeReceive(cur) {
    return cur.chain.then(function () {
      if (cur.size && cur.got !== cur.size) { throw new Error('short:' + cur.got + '/' + cur.size); }
      if (cur.writable) {
        return cur.writable.close().then(function () {
          settleItem(cur.item, '已存到「' + state.dirHandle.name + '」');
          return true;
        });
      }
      var blob = new Blob(cur.chunks || [], { type: '' });
      cur.chunks = null;
      settleItem(cur.item, '接收完成');
      enableSave(cur.item, blob, cur.finalName || cur.name);
      return true;
    }).catch(function (err) {
      var short = err && String(err.message || '').indexOf('short:') === 0;
      settleItem(cur.item, short
        ? '接收不完整（' + String(err.message).slice(6).replace('/', ' / ') + ' 字节）'
        : '接收失败');
      if (cur.writable) { try { cur.writable.abort(); } catch (e) { /* ignore */ } }
      return false;
    });
  }

  /** 对方上传好了：下载、解密、落盘。一次只收一个，别的先排队。 */
  function beginRelay(peer, msg) {
    if (state.rx) { state.relayQueue.push({ peer: peer, msg: msg }); return; }
    var cur = {
      pid: peer.pid, id: msg.id, name: msg.name, size: msg.size || 0, got: 0,
      chain: Promise.resolve(), last: Date.now(), relay: true, stopped: false, startAt: 0
    };
    cur.item = addProgressItem(msg.name, cur.size, labelFor(peer), peer.pid);
    if (state.mode === 'receive' && !state.dirHandle && cur.size > BIG_WARN) {
      flash('这个文件较大（' + fmt(cur.size) + '），会先占内存；建议先设置保存位置', 'warn', 6000);
    }
    if (state.pendingFetch) { state.pendingFetch.row.btn.textContent = '下载中'; }
    state.rx = cur;
    syncUI();
    refreshStatus();

    var lastNote = 0;
    // cur.chain 只管"落盘/入内存"的先后顺序（和直连时一样）；
    // 下载解密是另一条链 cur.job——它每解出一块要等 cur.chain 写完，两条链混成一条就会自己等自己
    cur.chain = prepareSink(cur);
    cur.job = cur.chain.then(function () {
      cur.startAt = Date.now();
      return ecdhPair().then(function () { return relayUnwrap(msg.wrapped, msg.ecdhPub, state.ecdh); });
    }).then(function (ckey) {
      return relayDownload(cur, msg, ckey, function (plain) { return pushPlain(cur, plain); }, function (got) {
        // 每 2 秒报一次进度：11 台同时在收也就 330 条/分钟，在服务端限流（600）之内
        var now = Date.now();
        if (now - lastNote > 2000 && got < cur.size) {
          lastNote = now;
          ctl(state.peers[cur.pid], { t: 'relay-progress', id: cur.id, got: got });
        }
      });
    }).then(function () { return cur.chain; })
      .then(function () {
        if (cur.stopped) { return false; }
        state.rx = null;
        return finalizeReceive(cur);
      })
      .then(function (ok) {
        if (cur.stopped) { return; }
        releaseFetch('重新下载');
        ctl(state.peers[cur.pid], { t: ok ? 'relay-done' : 'relay-fail', id: cur.id });
        if (ok) {
          if (state.mode === 'receive') { relayDiscard(msg); }
          flash('下载完成', 'ok');
        } else {
          flash('没收到完整的文件，请让对方再发一次', 'warn', 6000);
        }
        syncUI();
        refreshStatus();
        pumpRelayQueue();
      })
      .catch(function (err) {
        if (state.rx === cur) { state.rx = null; }
        if (cur.writable) { try { cur.writable.abort(); } catch (e) { /* ignore */ } }
        // 本机主动取消的，"取消"那条消息已经告诉对方了，别再补一条"失败"把它盖掉
        // （两条消息到达顺序不保证，对方会显示成"没收到完整的文件"）
        // 中断分两种，要告诉对方的方式不一样：
        //   主动取消（本机点了取消 / 对方发来取消）——"取消"那条消息已经说过了，别再补"失败"盖掉它；
        //   真失败（看门狗超时等）——对方在等"下完了吗"的回执，必须通知它。
        var stopped = cur.stopped || (err && err.name === 'AbortError');
        var selfCancel = stopped && cur.stopKind !== 'fail';
        if (selfCancel) {
          settleItem(cur.item, '已取消');
        } else {
          if (!stopped) {
            console.error('[direct] 经中转下载失败', err);
            // 把原因带出来：解密失败基本等于密钥不对；别的至少报个错误类型，别让人对着"下载中断"猜
            var cause = err && err.status ? '服务器回 ' + err.status
              : err && err.name === 'OperationError' ? '解密失败，密钥对不上'
              : err && err.name && err.name !== 'Error' ? err.name : '';
            settleItem(cur.item, err && err.message === 'short' ? '接收不完整'
              : '下载中断' + (cause ? '（' + cause + '）' : ''));
          }
          flash('下载中断，已让对方知道', 'warn', 6000);
          ctl(state.peers[cur.pid], { t: 'relay-fail', id: cur.id });
        }
        releaseFetch('重新下载');
        syncUI();
        refreshStatus();
        pumpRelayQueue();
      });
  }

  function pumpRelayQueue() {
    var next = state.relayQueue.shift();
    if (next && !state.rx && state.peers[next.peer.pid]) { beginRelay(next.peer, next.msg); }
  }

  function onControl(peer, text) {
    var msg = typeof text === 'string' ? JSON.parse(text) : text;
    if (!msg) { return; }

    if (msg.t === 'chat') { onChat(peer, msg); return; }
    if (msg.t === 'list') { renderDownloads(msg.files || []); return; }
    if (msg.t === 'fetch') { serveFetch(peer, msg); return; }
    if (msg.t === 'busy') {
      releaseFetch('下载', '对方正忙，稍后再点一次', 'warn');
      return;
    }
    if (msg.t === 'gone') {
      if (state.pendingFetch) {
        state.pendingFetch.row.li.classList.remove('is-busy');
        state.pendingFetch.row.btn.textContent = '已移除';
        state.pendingFetch.row.btn.disabled = true;
        state.pendingFetch = null;
      }
      return;
    }
    if (msg.t === 'relay-refused') {
      // 对方没法经中转发这个文件：额度、上限、被取消
      if (msg.reason === 'cancelled') {
        releaseFetch('下载', '对方取消了', 'info');
        if (state.rx && state.rx.id === msg.id) { failReceive('对方取消了'); }
      } else {
        var why = msg.reason === 'file-too-big' ? '这个文件太大，服务器中转传不了（上限 ' + fmt(RELAY_MAX) + '）。请在同一个 WiFi 下直连，或用绿色版'
          : msg.reason === 'daily-quota' || msg.reason === 'room-quota' ? '服务器中转的额度用完了，请在同一个 WiFi 下直连或用热点'
          : msg.reason === 'store-full' ? '服务器的临时空间不够，稍后再试'
          : '对方没能上传成功，请让对方看一眼它那边的提示';
        releaseFetch('下载', why, 'warn');
        if (state.rx && state.rx.id === msg.id) { failReceive('对方取消了'); }
      }
      return;
    }
    if (msg.t === 'relay-progress') {
      if (peer.serve && peer.serve.id === msg.id) {
        var now = Date.now();
        var serve = peer.serve;
        if (!serve.painted || now - serve.painted > 800) {
          serve.painted = now;
          if (!serve.startedAt) { serve.startedAt = now - msg.got / RELAY_SLOW_BPS * 1000; }
          var cur = { got: msg.got, size: serve.size || msg.got, startAt: serve.startedAt };
          setItemState(serve.item, paceText('对方下载中', cur), cur.got / Math.max(1, cur.size) * 100);
        }
      }
      if (state.up && state.up.wait && state.up.wait.id === msg.id) { state.up.wait.progress(msg.got); }
      return;
    }
    if (msg.t === 'relay-done') {
      if (peer.serve && peer.serve.id === msg.id) {
        var done = peer.serve;
        peer.serve = null;
        peer.streaming = false;
        settleItem(done.item, '已发送');
        syncUI();
        refreshStatus();
      }
      if (state.up && state.up.wait && state.up.wait.id === msg.id) { state.up.wait.ok(); }
      return;
    }
    if (msg.t === 'relay-fail') {
      if (peer.serve && peer.serve.id === msg.id) {
        var lost = peer.serve;
        peer.serve = null;
        peer.streaming = false;
        settleItem(lost.item, '对方没收到完整的文件');
        syncUI();
        refreshStatus();
      }
      if (state.up && state.up.wait && state.up.wait.id === msg.id) { state.up.wait.fail(); }
      return;
    }
    if (msg.t === 'offer') { onOffer(peer, msg); return; }
    if (msg.t === 'accept') {
      if (state.up) { state.up.ecdhPub = msg.ecdhPub || ''; startUpload(); }
      return;
    }
    if (msg.t === 'decline') {
      if (state.up) {
        state.up = null;
        flash('对方拒绝了这次发送', 'warn', 5000);
        syncUI();
      }
      return;
    }
    if (msg.t === 'begin') {
      if (msg.relay) { beginRelay(peer, msg); } else { beginFile(peer, msg); }
      return;
    }
    if (msg.t === 'end') { endFile(peer, msg); return; }
    if (msg.t === 'done') {
      if (state.rxBatch && state.rxBatch.pid === peer.pid) {
        state.rxBatch = null;
        flash('接收完成', 'ok');
        syncUI();
      }
      return;
    }
    if (msg.t === 'cancel') {
      peer.cancelled = true;
      // 经中转的收发：先停手头的（上传中的 / 等回执的），再走下面通用的收尾
      stopPeerRelay(peer.pid, '已取消');
      if (state.rx && state.rx.pid === peer.pid) { failReceive('对方取消了'); }
      settlePeerItems(peer.pid, '已取消');
      if (state.up) { state.up = null; }
      if (state.rxBatch && state.rxBatch.pid === peer.pid) {
        state.rxBatch = null;
        flash('对方取消了发送', 'warn');
      }
      releaseFetch('下载');
      syncUI();
      refreshStatus();
    }
  }

  function beginFile(peer, msg) {
    var cur = {
      pid: peer.pid, id: msg.id, name: msg.name, size: msg.size || 0, got: 0,
      chain: Promise.resolve(), last: Date.now()
    };
    cur.item = addProgressItem(msg.name, msg.size || 0, labelFor(peer), peer.pid);
    if (state.mode === 'receive' && !state.dirHandle && cur.size > BIG_WARN) {
      flash('这个文件较大（' + fmt(cur.size) + '），会先占内存；建议先设置保存位置', 'warn', 6000);
    }
    if (state.pendingFetch) {
      state.pendingFetch.row.btn.textContent = '下载中';
    }
    state.rx = cur;
    syncUI();
    cur.chain = prepareSink(cur);
  }

  function prepareSink(cur) {
    if (!state.dirHandle) { cur.chunks = []; return Promise.resolve(); }
    cur.chunks = [];
    return uniqueName(state.dirHandle, cur.name)
      .then(function (finalName) {
        cur.finalName = finalName;
        return state.dirHandle.getFileHandle(finalName, { create: true });
      })
      .then(function (handle) { return handle.createWritable(); })
      .then(function (writable) { cur.writable = writable; cur.chunks = null; })
      .catch(function () { /* 退回内存 + 保存按钮 */ });
  }

  function uniqueName(dir, name) {
    var dot = name.lastIndexOf('.');
    var base = dot > 0 ? name.slice(0, dot) : name;
    var ext = dot > 0 ? name.slice(dot) : '';
    var candidate = name;
    var index = 2;
    function probe() {
      return dir.getFileHandle(candidate).then(function () {
        candidate = base + ' (' + index + ')' + ext;
        index += 1;
        if (index > 999) { candidate = base + '-' + Date.now() + ext; return candidate; }
        return probe();
      }).catch(function () { return candidate; });
    }
    return probe();
  }

  function onChunk(peer, buf) {
    var cur = state.rx;
    if (!cur || cur.pid !== peer.pid) { return; }
    pushPlain(cur, buf);
  }

  function endFile(peer, msg) {
    var cur = state.rx;
    if (!cur || cur.pid !== peer.pid) { return; }
    state.rx = null;
    cur.chain = finalizeReceive(cur);
    releaseFetch('重新下载');
    syncUI();
  }

  function enableSave(item, blob, name) {
    if (!item || !item.save) { return; }
    item.save.hidden = false;
    item.save.textContent = '保存';
    item.save.addEventListener('click', function () {
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(function () { URL.revokeObjectURL(url); }, 30000);
      item.save.hidden = true;
      // 不写"已保存"：系统是否真的接住下载，页面无从得知，报成功就是假状态。
      // 保留接收完成时的原样，不额外给提示。
    }, { once: true });
  }

  function failReceive(reason) {
    var cur = state.rx;
    state.rx = null;
    if (!cur) { return; }
    if (cur.abort) {
      cur.stopKind = /取消/.test(reason) ? 'cancel' : 'fail';   // 中转的下载被掐断后，靠它决定要不要通知对方
      cur.abort();          // 经中转的：把下载也掐掉，不让它在后台继续跑
    }
    if (cur.writable) { try { cur.writable.abort(); } catch (e) { /* ignore */ } }
    settleItem(cur.item, reason);
    flash(reason, 'warn', 5000);
    syncUI();
    refreshStatus();
    pumpRelayQueue();
  }

  function checkWatchdog() {
    var cur = state.rx;
    if (!cur || !cur.last) { return; }
    if (Date.now() - cur.last < WATCHDOG_MS) { return; }
    failReceive('超过 20 秒没收到数据，已中断');
  }

  /* ---------- 取消 ---------- */

  function cancelAll() {
    peersConnected().forEach(function (peer) {
      var busy = peer.streaming
        || (state.up && state.up.peer === peer.pid)
        || (state.rxBatch && state.rxBatch.pid === peer.pid)
        || (state.rx && state.rx.pid === peer.pid)
        || state.relayQueue.some(function (item) { return item.peer.pid === peer.pid; });
      if (busy) { ctl(peer, { t: 'cancel' }); }   // 对方收到后停它那边对应的那条，别的设备不受影响
      peer.cancelled = true;
      stopPeerRelay(peer.pid, '已取消');
    });
    if (state.up && state.up.abort) { state.up.abort(); }
    if (state.rx) { failReceive('已取消'); }
    state.up = null;
    state.rxBatch = null;
    state.relayQueue = [];
    releaseFetch('下载');
    flash('已取消', 'info');
    syncUI();
    refreshStatus();
  }

  /* ---------- 行 / 进度 ---------- */

  function makeRow(container, name, size, opts) {
    var li = document.createElement('li');
    li.className = 'dt-item dt-item--row';

    var head = document.createElement('div');
    head.className = 'dt-item__head';
    var title = document.createElement('span');
    title.className = 'dt-item__name';
    title.textContent = name;
    title.title = name;
    var meta = document.createElement('span');
    meta.className = 'dt-item__meta';
    meta.textContent = fmt(size);
    head.appendChild(title);
    head.appendChild(meta);

    var track = document.createElement('div');
    track.className = 'dt-bar';
    var bar = document.createElement('i');
    track.appendChild(bar);

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'dt-btn';
    btn.textContent = (opts && opts.btnText) || '操作';
    if (opts && opts.onBtn) { btn.addEventListener('click', opts.onBtn); }

    li.appendChild(head);
    li.appendChild(track);
    li.appendChild(btn);
    container.appendChild(li);

    return { li: li, meta: meta, bar: bar, btn: btn, size: size, settled: false, busy: false };
  }

  function addProgressItem(name, size, label, owner) {
    var li = document.createElement('li');
    li.className = 'dt-item';

    var head = document.createElement('div');
    head.className = 'dt-item__head';
    var title = document.createElement('span');
    title.className = 'dt-item__name';
    if (label) {
      var tag = document.createElement('b');
      tag.className = 'dt-tag';
      tag.textContent = label;
      title.appendChild(tag);
      title.appendChild(document.createTextNode(name));
    } else {
      title.textContent = name;
    }
    var meta = document.createElement('span');
    meta.className = 'dt-item__meta';
    meta.textContent = fmt(size);
    head.appendChild(title);
    head.appendChild(meta);

    var track = document.createElement('div');
    track.className = 'dt-bar';
    var bar = document.createElement('i');
    track.appendChild(bar);

    var save = document.createElement('button');
    save.type = 'button';
    save.className = 'dt-save';
    save.hidden = true;

    li.appendChild(head);
    li.appendChild(track);
    li.appendChild(save);
    $('dt-progress').appendChild(li);

    var item = { li: li, meta: meta, bar: bar, save: save, size: size, owner: owner || '', settled: false };
    state.live.push(item);
    return item;
  }

  function setItemState(item, text, pct) {
    if (!item || item.settled) { return; }
    // 每块都刷 DOM 会成为瓶颈：进度最多每 120ms 画一次（百分比变化才画）
    var now = Date.now();
    var value = Math.round(pct || 0);
    if (item.lastPaint && now - item.lastPaint < 120 && value !== 100 && value === item.lastPct) { return; }
    item.lastPaint = now;
    item.lastPct = value;
    item.meta.textContent = (item.size ? fmt(item.size) + ' · ' : '') + text;
    item.bar.style.width = Math.max(0, Math.min(100, value)) + '%';
  }

  function settleItem(item, text, pct) {
    if (!item) { return; }
    item.settled = true;
    item.meta.textContent = (item.size ? fmt(item.size) + ' · ' : '') + text;
    item.bar.style.width = Math.max(0, Math.min(100, pct === undefined ? 100 : pct)) + '%';
    state.live = state.live.filter(function (entry) { return entry !== item; });
    syncUI();
  }

  function settlePeerItems(pid, text) {
    state.live.slice().forEach(function (item) {
      if (item.owner === pid) { settleItem(item, text); }
    });
  }

  /* ---------- 保存位置 ---------- */

  function initDir() {
    if (!window.showDirectoryPicker) { return; }
    $('dt-dir-btn').hidden = false;
    $('dt-dir-btn').addEventListener('click', function () {
      window.showDirectoryPicker({ mode: 'readwrite' }).then(function (handle) {
        state.dirHandle = handle;
        $('dt-dir-label').textContent = handle.name;
      }).catch(function () {});
    });
  }

  /* ---------- 二维码放大 ---------- */

  // 二维码本身就是按钮：点开整屏看，点哪都关、Esc 也关。
  // 不加说明文字也不加放大镜图标——可点的信号是 cursor:zoom-in 与键盘焦点框。
  function initZoom() {
    var qr = $('dt-qr');
    var layer = $('dt-zoom');
    var box = $('dt-zoom-box');
    if (!qr || !layer || !box) { return; }
    qr.addEventListener('click', function () {
      // 注意：cloneNode 克隆 canvas 不带位图，必须把原画面 drawImage 过来
      var src = qr.querySelector('canvas');
      var img = qr.querySelector('img');
      box.innerHTML = '';
      if (src) {
        var canvas = document.createElement('canvas');
        canvas.width = src.width;
        canvas.height = src.height;
        canvas.getContext('2d').drawImage(src, 0, 0);
        box.appendChild(canvas);
      } else if (img) {
        box.appendChild(img.cloneNode(true));
      } else {
        return;
      }
      // 放大后码下面再写一行：屏幕离得远、或对方念不出来时，看这一行
      var codeEl = $('dt-zoom-code');
      if (codeEl) {
        codeEl.textContent = '配对码：';
        var num = document.createElement('b');
        num.textContent = state.rid || ($('dt-code') ? $('dt-code').textContent : '');
        codeEl.appendChild(num);
      }
      layer.hidden = false;
    });
    layer.addEventListener('click', function () { layer.hidden = true; });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !layer.hidden) { layer.hidden = true; }
    });
  }

  /* ---------- 选择文件夹 ---------- */

  // 优先 showDirectoryPicker：它的对话框标题是「选择文件夹」。
  // <input webkitdirectory> 在 Chrome 里弹的是浏览器自己的对话框，标题写着「上传」——
  // 这个工具一个字节都不上传，那个词会把人吓住。
  function pickFolder() {
    if (!window.showDirectoryPicker) { $('dt-dir-input').click(); return; }
    window.showDirectoryPicker({ mode: 'read' }).then(function (dir) {
      if (!dir || typeof dir.values !== 'function') { $('dt-dir-input').click(); return; }
      return collectDir(dir, []).then(function (files) {
        if (!files.length) { flash('这个文件夹是空的', 'warn'); return; }
        if (state.role === 'host') { addFiles(files); } else { offerFiles(files); }
      });
    }).catch(function () { /* 用户取消 / 没授权，什么都不做 */ });
  }

  // 递归取文件（含子目录）。列表只显示文件名，所以路径不入库。
  function collectDir(dir, out) {
    var it = dir.values();
    function step() {
      return it.next().then(function (res) {
        if (res.done) { return out; }
        var entry = res.value;
        if (entry.kind === 'file') {
          return entry.getFile().then(function (file) { out.push(file); return step(); });
        }
        if (entry.kind === 'directory') { return collectDir(entry, out).then(step); }
        return step();
      });
    }
    return step();
  }

  /* ---------- UI 总刷新 ---------- */

  function syncUI() {
    var host = state.role === 'host';
    var connected = peersConnected().length > 0;
    // rxBatch 算"进行中"：对方已经拿到同意、正在加密上传的那段时间，这边必须能点取消叫停
    var working = !!state.rx || !!state.up || !!state.rxBatch || state.relayQueue.length > 0 ||
      state.order.some(function (pid) { var p = state.peers[pid]; return p && (p.streaming || !!p.serve); });

    $('dt-pair').hidden = !(state.rid && host);
    $('dt-share').hidden = !(host && state.mode === 'share' && state.rid);
    $('dt-receive').hidden = !(host && state.mode === 'receive' && state.rid);
    $('dt-downloads').hidden = !(!host && state.mode === 'share');
    $('dt-upload').hidden = !(!host && state.mode === 'receive');
    $('dt-cancel').hidden = !working;
    $('dt-reset').hidden = !(state.rid || connected || state.problem);
    // 触发它的按钮都藏起来了，半模态不该还开着
    if ($('dt-reset').hidden && $('dt-reset-sheet').open) { $('dt-reset-sheet').close(); }
    $('dt-choose').hidden = !host || !!state.rid;

    // 没连上时别说"对方还没添加文件"——那是把问题推给对方；连上了才是对方的清单
    if (!host && state.mode === 'share') {
      $('dt-download-empty').textContent = connected ? '对方还没有添加文件' : '还没连上对方';
    }
    // 底部说明按"我是谁 + 我这条连接走哪条路"写，不按房间里有没有人走中转。
    // 房间混着直连和中转时，各自只说自己的那条，不替别人下结论。
    $('dt-note').textContent = noteForMe();
    syncChat();
  }

  /* ---------- 初始化 ---------- */

  function reset() {
    state.polling = false;
    Object.keys(state.peers).forEach(function (pid) { try { state.peers[pid].pc.close(); } catch (e) { /* ignore */ } });
    location.href = location.pathname;
  }

  function init() {
    // 微信内置浏览器：a.download + Blob 不被支持，文件只在页面内存里，
    // 换浏览器重开就是新会话、要对方重发；不如开场就说清楚，别让人白传一遍。
    if (/MicroMessenger/i.test(navigator.userAgent)) {
      $('dt-wechat').hidden = false;
      $('dt-choose').hidden = true;
      $('dt-pair').hidden = true;
      $('dt-share').hidden = true;
      $('dt-receive').hidden = true;
      $('dt-downloads').hidden = true;
      $('dt-upload').hidden = true;
      $('dt-request').hidden = true;
      $('dt-progress').hidden = true;
      var note = $('dt-note');
      if (note) { note.hidden = true; }
      document.documentElement.setAttribute('data-dt-ready', '1');
      return;
    }
    $('dt-file-input').addEventListener('change', function (ev) {
      try {
        if (state.role === 'host') { addFiles(ev.target.files); } else { offerFiles(ev.target.files); }
      } catch (err) {
        flash('选文件失败：' + (err && err.message ? err.message : err), 'warn', 6000);
      }
      ev.target.value = '';
    });
    $('dt-dir-input').addEventListener('change', function (ev) {
      try {
        if (state.role === 'host') { addFiles(ev.target.files); } else { offerFiles(ev.target.files); }
      } catch (err) {
        flash('选文件夹失败：' + (err && err.message ? err.message : err), 'warn', 6000);
      }
      ev.target.value = '';
    });
    $('dt-pick').addEventListener('click', function () { $('dt-file-input').click(); });
    $('dt-pick2').addEventListener('click', function () { $('dt-file-input').click(); });
    $('dt-pick-folder').addEventListener('click', pickFolder);
    $('dt-mode-share').addEventListener('click', function () { chooseMode('share'); });
    $('dt-mode-receive').addEventListener('click', function () { chooseMode('receive'); });
    $('dt-code-only').addEventListener('click', function () {
      $('dt-join').hidden = false;
      $('dt-code-input').focus();
    });
    $('dt-join-btn').addEventListener('click', function () {
      // 配对码是 6 位数字：顺手滤掉空格、连字符这类粘贴带进来的东西
      var code = ($('dt-code-input').value || '').replace(/[^0-9]/g, '');
      if (code.length === 6) { state.role = 'guest'; hideChoose(); joinRoom(code); }
    });
    $('dt-auto').addEventListener('change', function (ev) {
      state.auto = ev.target.checked;
    });
    $('dt-accept').addEventListener('click', function () {
      if (!state.req) { return; }
      var peer = state.peers[state.req.pid];
      if (!peer || !peer.connected) { flash('那台设备已断开', 'warn'); return; }
      acceptBatch(peer, { batchId: state.req.id });
    });
    $('dt-decline').addEventListener('click', declineBatch);
    $('dt-cancel').addEventListener('click', cancelAll);
    // 破坏性操作走半模态确认：先亮出后果，确认后才真重载
    var sheet = $('dt-reset-sheet');
    function closeSheet() {
      if (sheet.close) { sheet.close(); } else { sheet.removeAttribute('open'); }
      // 关掉后把焦点还给触发它的按钮，键盘用户不丢位置（它隐藏时 focus 无效，无害）
      $('dt-reset').focus();
    }
    $('dt-reset').addEventListener('click', function () {
      if (sheet.showModal) { sheet.showModal(); } else { sheet.setAttribute('open', ''); }
      // 焦点先落在面板上：不预选任何按钮，回车不会误触；Tab 一下才进按钮
      sheet.focus();
    });
    $('dt-reset-cancel').addEventListener('click', closeSheet);
    $('dt-reset-ok').addEventListener('click', reset);
    // 点遮罩关闭：原生 dialog 里点在 backdrop 上，target 就是 dialog 本身
    sheet.addEventListener('click', function (ev) { if (ev.target === sheet) { closeSheet(); } });
    initChat();

    // 关页面/刷新时打声招呼：对方不用等 90 秒的时间窗才知道没人在了
    window.addEventListener('pagehide', function () {
      if (!state.rid || !state.pid || !navigator.sendBeacon) { return; }
      try {
        navigator.sendBeacon(API + '/rooms/' + state.rid + '/leave',
          new Blob([JSON.stringify({ from: state.pid })], { type: 'text/plain' }));
      } catch (e) { /* ignore */ }
    });

    initDir();
    initZoom();
    setInterval(checkWatchdog, 1000);
    setInterval(function () {
      if (!state.flashTimer || state.flashKind === 'busy') { refreshStatus(); }
    }, 1000);

    var param = new URLSearchParams(location.search).get('r');
    if (param) {
      state.role = 'guest';
      state.mode = '';
      hideChoose();
      $('dt-pair').hidden = true;
      joinRoom(param.replace(/[^0-9]/g, ''));
    }
    syncUI();
    refreshStatus();
    document.documentElement.setAttribute('data-dt-ready', '1');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
