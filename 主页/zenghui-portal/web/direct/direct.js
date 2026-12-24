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
 * 服务器中转（要发文件的一方同意才改道；见「传输层」「服务器中转」两节）：
 *   同一个网络但禁止设备互访、或两台设备根本不在同一个网络时，直连是连不上的。
 *   这时另一方会请求走服务器中转：文件先在本机按块加密（AES-GCM），上传到信令服务的临时存放目录，
 *   对方下载后边解密边落盘。文件密钥用 ECDH 公钥包装后经信令转发——服务器上只有密文，它自己也打不开。
 *   只有发文件的一方（分享模式的房主 / 接收模式的扫码方）能占中转名额并发出 'relay'，
 *   另一方只能请求（'relay-want'）和跟随；配对码全程不变。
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

  var GONE_SURE = '对方已关闭页面，请让对方重新分享';
  var GONE_MAYBE = '对方暂时不在线，回来后会自动继续';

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
    rx: null,              // 正在收的文件 {pid, id, name, size, got, chain, item, last, row?}
    rxBatch: null,         // receive 模式：已同意的批次 {pid, id}
    up: null,              // guest receive 模式：我发出的批次 {peer, entries, index, id}
    req: null,             // 房主待确认的批次 {pid, id, files, total}
    reqQueue: [],          // 房主：忙的时候收到的发送请求先排队（按到达顺序）
    pendingOffer: null,    // 扫码方连上之前/上一批传完之前先选好的文件
    live: [],
    seq: 0,
    // share 模式扫码方的下载队列：行即进度，一次一个
    dlFiles: [],           // 对方当前清单（'list' 消息的最新一份）
    dlRows: {},            // file id → 行对象（见 renderDownloads）
    dlQueue: [],           // 待下载的行（点击顺序）
    dlRunning: null,       // 正在下载的 {row, id, attempts, timer}
    // 服务器中转
    relayConsent: false,   // 发文件的一方是否允许服务器中转（每次打开页面默认关，不记忆）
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

  /** 进度行标签：发送方要分清是哪台设备（多台并发），接收方只有一条连接，不标。 */
  function labelFor(peer) {
    if (!peer || state.role !== 'host') { return ''; }
    return deviceName(peer) + (peer.relay ? ' · 中转' : '') + ' · ';
  }

  /* ---------- 临时群（仅直连；消息只在内存，不落盘、不进信令） ---------- */

  var chatInited = false;
  var chatUnread = 0;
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
    // 收起的群聊不打扰，只记一个未读数：展开即清零
    var box = $('dt-chat');
    if (msg.no !== myNo() && box && !box.open) { chatUnread += 1; }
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
    if (count) {
      count.textContent = chatUnread
        ? '群聊 · ' + chatUnread + ' 条新消息'
        : (state.role === 'host' ? '群聊 · ' + (chatPeers().length + 1) + ' 台设备' : '群聊');
    }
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
      box.addEventListener('toggle', function () {
        if (box.open && chatUnread) { chatUnread = 0; renderChat(); }
      });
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

  /** 连不上时的换路提示：出口不同 → 连同一个 WiFi；同网但禁止互访 → 换热点。 */
  function fixHint(same) {
    return same === false ? '两台连同一个 WiFi' : '改连手机热点';
  }

  /** 连不上的原因：出口地址不同 vs 相同，是两种完全不同的处境，出路也不同。 */
  function diagnoseText(same) {
    return same === false
      ? '不在同一个网络，连不上。请两台连同一个 WiFi 或热点，再重新扫码'
      : '这个 WiFi 不允许设备互连。请改连手机热点，再重新扫码';
  }

  /** 正在连接的基态文案：不带秒数——这条坐在 aria-live 里，跳字会一遍遍打扰读屏。 */
  function connectText(slow) {
    return '正在连接…' + (slow ? ' 有点慢，请确认两台设备连的是同一个 WiFi' : '');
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

  /** 谁能拍板用服务器中转：只有"发文件的一方"——分享模式的房主 / 接收模式的扫码方。 */
  function ownsFiles() {
    return state.role === 'host' ? state.mode === 'share' : state.mode === 'receive';
  }

  /** 基态：此刻最该让人看见的那一句话。优先级从上到下。 */
  function baseStatus() {
    var connected = peersConnected();
    var pending = 0;
    var need = 0;
    var stuck = null;
    var stuckFull = 0;
    var fullSame = null;
    var slowest = false;

    state.order.forEach(function (pid) {
      var peer = state.peers[pid];
      if (!peer || peer.connected) { return; }
      if (peer.needRelay) { need += 1; return; }
      if (peer.relayFull) { stuckFull += 1; fullSame = peer.sameNet; return; }
      if (peer.diagnosed) {
        if (!stuck) { stuck = peer; }
        return;
      }
      pending += 1;
      if (peer.slow) { slowest = true; }
    });

    if (state.role === 'host') {
      if (state.req) {
        // 多台设备时要说清是哪台在等你确认
        var asker = state.peers[state.req.pid];
        return { text: (asker ? deviceName(asker) : '有设备') + ' 想发文件给你，等你确认', kind: 'busy' };
      }
      if (need) {
        // 有人直连连不上、在等发文件方松口：排在"正在连接"前面，让人一眼看到该点哪
        return ownsFiles()
          ? { text: (connected.length ? '已连接 ' + connected.length + ' 台，另有 ' : '有 ') +
              need + ' 台直连不上，可改用服务器中转', kind: 'relay' }
          : { text: need + ' 台直连不上，等对方允许服务器中转', kind: 'busy' };
      }
      if (pending) { return { text: connectText(slowest), kind: 'busy' }; }
      if (stuck) { return { text: diagnoseText(stuck.sameNet), kind: 'warn' }; }
      if (stuckFull) {
        return { text: stuckFull + ' 台连不上：服务器中转人数已满（同时最多 ' + RELAY_SLOT_MAX +
          ' 台），请' + fixHint(fullSame) + '后重试', kind: 'warn' };
      }
      if (connected.length) {
        var relays = connected.filter(function (peer) { return peer.relay; }).length;
        return { text: '已连接 ' + (connected.length === 1 ? deviceName(connected[0]) : connected.length + ' 台') +
          (relays ? '，其中 ' + relays + ' 台走服务器中转，较慢' : ''), kind: relays ? 'relay' : 'ok' };
      }
      if (state.problem) { return { text: state.problem, kind: 'warn' }; }
      if (!state.rid) { return { text: '', kind: 'info' }; }     // 开局本身已经说清楚，不另占一条
      return { text: '让对方扫码，或输入配对码', kind: 'info' };
    }

    if (connected.length) {
      return connected[0].relay
        ? { text: '已连接，速度较慢。' + fixHint(state.sameNet) + '会更快', kind: 'relay' }
        : { text: '已连接', kind: 'ok' };
    }
    var mine = state.peers[state.hostPid] || state.peers[state.order[0]];
    if (mine && mine.needRelay) {
      return ownsFiles()
        ? { text: '和对方直连不上，可改用服务器中转', kind: 'relay' }
        : { text: '直连不上：' + fixHint(state.sameNet) + '，或等对方允许服务器中转', kind: 'busy' };
    }
    if (state.problem) { return { text: state.problem, kind: 'warn' }; }
    if (state.joinedAt) { return { text: connectText(state.slow), kind: 'busy' }; }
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

  /** 直连到了该下结论的时候：标记这条连接需要中转（needRelay），之后由发文件的一方拍板。
   *  没有中转可用（服务端没开 / 浏览器不支持 / 自测强制）才只给诊断和出路。
   *  PeerConnection 先留着：直连晚到一步连上了照样用（onChannelUp / enableRelay 会清掉 needRelay）。 */
  function diagnose(peer) {
    if (peer ? peer.connected : peersConnected().length) { return; }
    if (!relayAvailable()) {
      if (peer) {
        peer.diagnosed = true;
        refreshStatus();
      } else if (!peersConnected().length) {
        setProblem(diagnoseText(state.sameNet));
      }
      return;
    }
    peer = peer || guestHostPeer();
    if (!peer) { return; }
    if (ownsFiles() && state.relayConsent) { switchToRelay(peer); return; }
    peer.needRelay = true;
    if (!ownsFiles()) { askRelay(peer); }
    refreshStatus();
    syncUI();
  }

  /** 不是发文件的一方：直连走不通时向对方请求服务器中转。对方同意后回 'relay'，这边跟着改道。 */
  function askRelay(peer) {
    if (!peer) { return; }
    peer.askedAt = Date.now();
    sendSignal('relay-want', { no: myNo(), sameNet: state.sameNet, on: !!peer.relay }, peer.pid);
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
      backToStart(err.status === 429 ? '操作太快，请等一分钟再试' : '连不上服务器，请检查网络后重试');
    });
  }

  /** 建房/加入失败：退回开局界面——输入框还在、能改码重试，原因挂在状态栏。 */
  function backToStart(text) {
    state.role = 'host';
    state.mode = '';
    state.rid = '';
    state.pid = '';
    state.joinedAt = 0;
    state.polling = false;
    clearTimeout(state.connectTimer);
    setProblem(text);
    syncUI();
    var input = $('dt-code-input');
    if (input) { input.focus(); }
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
      if (err.status === 404) { backToStart('配对码不对或已过期，请让对方看一下最新的码'); }
      else if (err.status === 409) { backToStart('人数已满'); }
      else if (err.status === 429) { backToStart('操作太快，请等一分钟再试'); }
      else { backToStart('连不上服务器，请检查网络后重试'); }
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
   *  结论 = 标记这条连接需要中转，由发文件的一方拍板；没有中转可用才退回"诊断 + 出路"。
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
      // 走中转的那几条要恢复：对方那边把旧 pid 的连接丢了，会照常重新邀请直连。
      // 不是发文件方的重新请求同意；发文件的一方若已同意，用新 pid 重新占名额并通告
      state.order.forEach(function (pid) {
        var peer = state.peers[pid];
        if (!peer || !peer.relay) { return; }
        peer.relay = false;
        peer.connected = false;
        peer.needRelay = true;
        if (ownsFiles()) {
          if (state.relayConsent) { switchToRelay(peer); }
        } else {
          askRelay(peer);
        }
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
      if (peer.connected || active.indexOf(pid) >= 0) { return; }
      // 访客侧正在等中转答复的那条不能丢：丢了就把"已请求/可改用中转"的状态也丢了
      if (state.role !== 'host' && peer.needRelay) { return; }
      dropPeer(pid);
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
      // 发文件的一方拍板改走中转了：这边跟着改（同一条连接两边必须走同一种方式）。
      // 旧版本客户端会把 'relay' 当请求发出来——发文件方没同意时就按请求处理
      var relayPeer = state.peers[msg.from] || (state.role === 'host' ? null : guestHostPeer());
      if (ownsFiles() && !state.relayConsent) {
        onRelayWant(msg.from, data);
        return;
      }
      if (state.role !== 'host') { state.hostPid = msg.from; }
      if (relayPeer && !relayPeer.connected) { enableRelay(relayPeer); }
      return;
    }
    if (msg.type === 'relay-want') {
      if (ownsFiles()) { onRelayWant(msg.from, data); }
      return;
    }
    if (msg.type === 'relay-off') {
      // 发文件的一方收回了中转许可：正在传的中转立刻停，回到"等对方允许"
      var offPeer = state.peers[msg.from] || (state.role === 'host' ? null : guestHostPeer());
      if (!offPeer) { return; }
      var waitingRow = state.dlRunning && state.dlRunning.row;
      if (state.rx && state.rx.pid === offPeer.pid && state.rx.relay) { failReceive('对方停止了服务器中转'); }
      resetDlQueue(offPeer.pid);
      // 还没开始收、只在等对方上传的行也要有个交代：标出来，别无声退回「下载」
      if (waitingRow && waitingRow.pid === offPeer.pid && waitingRow.dlState === 'idle') {
        dlRunFail(waitingRow, '对方停止了服务器中转');
      }
      offPeer.relay = false;
      offPeer.connected = false;
      offPeer.needRelay = true;
      offPeer.askedAt = Date.now();
      offPeer.path = '';
      refreshStatus();
      syncUI();
      return;
    }
    if (msg.type === 'relay-full') {
      // 中转名额满了：把出路说清，配对码留着（重新扫码才能再来）
      var fullPeer = state.peers[msg.from];
      setProblem('服务器中转人数已满，请' + fixHint(fullPeer ? fullPeer.sameNet : state.sameNet) + '后重新扫码');
      return;
    }
    if (msg.type === 'app') {
      var sender = state.peers[msg.from] || (state.role === 'host' ? null : guestHostPeer());
      if (!sender) { return; }
      if (!sender.connected) {
        // 对方以为已经走中转了，这边还不知道：
        // 发文件方没同意 → 记下"它需要中转"并把这条消息丢掉，等同意后对方会重发；
        // 发文件方同意了 → 占名额、跟着改。名额登记是异步的：等它成功、中转通道真有了
        // 再处理这条消息——否则此刻没有通道，回的包对方收不到，对方的取件会一直挂。
        if (ownsFiles()) {
          if (!state.relayConsent) {
            sender.needRelay = true;
            refreshStatus();
            syncUI();
            return;
          }
          switchToRelay(sender).then(function () {
            if (sender.relay) { onControl(sender, msg.data || {}); }
          });
          return;
        }
        enableRelay(sender);
      }
      onControl(sender, msg.data || {});
    }
  }

  /** 发文件方收到"请求走中转"：同意了就连，没同意先记下，等点「允许中转」。 */
  function onRelayWant(pid, data) {
    var peer = state.peers[pid] ||
      (state.role === 'host' ? createPeer(pid, data.sameNet)
        : (pid === state.hostPid ? guestHostPeer() : null));
    if (!peer) { return; }
    if (data.no) { peer.no = data.no; }
    if (peer.connected && !peer.relay) { return; }    // 直连已经通了，不需要中转
    if (state.relayConsent) {
      if (peer.relay) {
        // 对方中途换过 pid（重进房间）：名额按 pid 对算，重新占一个再通告
        api('/rooms/' + state.rid + '/relay', { from: state.pid, to: pid })
          .then(function () { sendSignal('relay', {}, pid); })
          .catch(function () {});
      } else {
        switchToRelay(peer);
      }
    } else {
      peer.needRelay = true;
      clearTimeout(peer.connectTimer);
      if (data.on) { sendSignal('relay-off', {}, pid); }
    }
    refreshStatus();
    syncUI();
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
    clearPeerWork(pid);
    resetDlQueue(pid);
    dropPeer(pid);
    if (wasConnected) { flash(deviceName(peer) + ' 已断开（页面已关闭）', 'warn', 4000); }
  }

  /** 某台设备名下的"请求"收尾：排队的发送请求、开着的确认卡、已同意的批次——都只属于它。 */
  function clearPeerWork(pid) {
    state.reqQueue = state.reqQueue.filter(function (item) { return item.pid !== pid; });
    if (state.req && state.req.pid === pid) {
      state.req = null;
      $('dt-request').hidden = true;
    }
    if (state.rxBatch && state.rxBatch.pid === pid) { state.rxBatch = null; }
    state.relayQueue = state.relayQueue.filter(function (item) { return item.peer.pid !== pid; });
  }

  /** 曾经连上的那条连接断了（掉线、对方页面被系统回收）：房主只需知道是哪台，访客得重新来。
   *  浏览器会对同一次断开先后报"通道关闭"和"连接失败"，所以只处理第一回。 */
  function linkLost(peer) {
    if (peer.lost || peer.relay) { return; }     // 走中转的没有"直连"可断；它只经 member-leave 处理
    peer.lost = true;
    if (state.rx && state.rx.pid === peer.pid) { failReceive('连接断开，文件没传完'); }
    settlePeerItems(peer.pid, '连接断开');
    if (state.up && state.up.peer === peer.pid) { state.up = null; }
    clearPeerWork(peer.pid);
    resetDlQueue(peer.pid);
    if (state.role === 'host') {
      flash(deviceName(peer) + ' 的连接断开了', 'warn', 5000);
      return;
    }
    // 已经有更具体的说法（比如"对方的页面已关闭"）就别用笼统的覆盖掉
    if (!peersConnected().length && !state.problem) { setProblem('连接断开了，请重新扫码'); }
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
      needRelay: false,      // 直连走不通、需要走中转；发文件的一方同意后才真正改道
      askedAt: 0,            // 上一次向对方请求中转的时刻（20 秒重问一次）
      relayTryAt: 0,         // 上一次占名额失败的时刻（5 秒重试一次）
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
    peer.needRelay = false;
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
    flash(state.role === 'host' ? deviceName(peer) + (peer.relay ? ' 已连上（经服务器中转）' : ' 已连接')
      : '已连接', peer.relay ? 'relay' : 'ok', peer.relay ? 6000 : 3500);
    syncUI();
    refreshStatus();
  }

  /** 把这条连接改成走服务器中转：直连那套（PeerConnection）整个收掉，免得它稍后报"失败"把状态搅乱。 */
  function enableRelay(peer) {
    if (!peer || peer.relay) { return; }
    if (peer.connected) { return; }               // 直连已经通了，没必要改
    peer.relay = true;
    peer.needRelay = false;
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

  /** 只有发文件的一方调用：改道前先占一个中转名额。名额按连接算，服务端按两端 pid 去重。
   *  409 → 名额满了，告诉那台设备换路；别的失败 → 留在"等中转"状态，1 秒轮询里隔 5 秒重试。 */
  function switchToRelay(peer) {
    if (!peer || peer.connected || peer.relay) { return Promise.resolve(false); }
    peer.relayTryAt = Date.now();
    var to = state.role === 'host' ? peer.pid : (state.hostPid || state.order[0] || '');
    return api('/rooms/' + state.rid + '/relay', { from: state.pid, to: to })
      .then(function () {
        if (peer.connected || peer.relay) { return false; }
        // 名额登记在飞时许可被收回：不建连也不通告，留在"等允许"状态
        if (!state.relayConsent) { peer.needRelay = true; return false; }
        enableRelay(peer);
        sendSignal('relay', {}, peer.pid);
        refreshStatus();
        return true;
      })
      .catch(function (err) {
        if (err.status === 409) {
          peer.relayFull = true;
          peer.needRelay = false;
          sendSignal('relay-full', {}, peer.pid);
        } else {
          flash('服务器中转没连上，正在重试', 'warn', 4000);
        }
        refreshStatus();
        syncUI();
        return false;
      });
  }

  /** 发文件的一方勾/取消「服务器中转」。开了：把等在 needRelay 上的连接一条条改道；
   *  关了：正在走中转的全部停下来、服务器上的密文删掉、回到"需要对方允许"的状态。 */
  function setConsent(on) {
    state.relayConsent = !!on;
    var box = $('dt-relay');
    if (box) { box.checked = !!on; }
    if (on) {
      state.order.forEach(function (pid) {
        var peer = state.peers[pid];
        if (peer && peer.needRelay && !peer.connected) { switchToRelay(peer); }
      });
    } else {
      state.order.forEach(function (pid) {
        var peer = state.peers[pid];
        if (!peer || !peer.relay) { return; }
        stopPeerRelay(pid, '已停止');
        sendSignal('relay-off', {}, pid);
        peer.relay = false;
        peer.connected = false;
        peer.needRelay = true;
        peer.path = '';
      });
      // 扫码方发文件时收回许可：自己上传中的那批也立刻停
      if (state.role === 'guest' && state.up) {
        if (state.up.abort) { state.up.abort(); }
        state.up = null;
      }
      // 已上传到服务器的密文不再保留：删掉，下次要发重新上传
      state.files.forEach(discardEntryBlobs);
    }
    refreshStatus();
    syncUI();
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
    // 地址栏里若还带着 ?r=（扫码进来或加入失败退回开局），选了角色就摘了它：
    // 不然刷新一次又按码去加入，刚建的房就看不到了
    if (/[?&]r=/.test(location.search) && window.history && history.replaceState) {
      var q = new URLSearchParams(location.search);
      q.delete('r');
      history.replaceState(null, '', location.pathname + (q.toString() ? '?' + q.toString() : ''));
    }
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
          discardEntryBlobs(entry);          // 已经加密上传过的（可能有并发上传留下的多份），全部从服务器撤掉
          renderShareList();
          peersConnected().forEach(publishList);
          syncUI();
        }
      });
      row.btn.classList.add('dt-link');
      row.btn.classList.remove('dt-btn');
    });
    // 拖文件进来这个提示只对能悬停的设备有意义：手机上拖不了，空着就好
    var empty = $('dt-share-empty');
    empty.hidden = state.files.length > 0;
    empty.textContent = window.matchMedia('(hover:hover)').matches ? '也可以把文件拖进来' : '';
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

  /** 同一个文件并发上传会留下多份密文：全部记下，清的时候一份都不漏。 */
  function trackBlob(entry, blob) {
    if (!entry.blobs) { entry.blobs = []; }
    entry.blobs.push(blob);
  }

  function discardEntryBlobs(entry) {
    if (!entry) { return; }
    var seen = {};
    (entry.blobs || []).forEach(function (b) {
      if (b && b.bid && !seen[b.bid]) { seen[b.bid] = true; relayDiscard(b); }
    });
    entry.blobs = [];
    if (entry.blob && entry.blob.bid && !seen[entry.blob.bid]) { relayDiscard(entry.blob); }
    entry.blob = null;
  }

  function relayFailText(err) {
    var why = quotaError(err);
    if (why) { return why; }
    console.error('[direct] 经中转发送失败', err);
    return '没传成，请重试';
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
      flash(deviceName(peer) + ' 没传成，请让对方刷新页面重试', 'warn', 6000);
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
      // 没同意中转，一个字节都不能往服务器放——即使请求是先收到的
      if (!state.relayConsent) { return Promise.reject(new Error('cancelled')); }
      entry.blob = { partial: true };          // 占位：这次没传成就当没有缓存
      return relayUploadFile(entry, function (running) { op = running; }, function (cur) {
        setItemState(self.item, paceText('上传中', cur), cur.got / Math.max(1, cur.size) * 100);
      }, peer.pid).then(function (blob) {
        op = null;
        entry.blob = blob;
        trackBlob(entry, blob);
        return blob;
      }, function (err) {
        op = null;
        entry.blob = null;
        throw err;
      });
    }

    // 包装密钥要用这台设备自己的 ECDH 私钥：房主这边是第一次用到，得先生成
    var ready = (entry.blob && entry.blob.bid && state.relayConsent ? Promise.resolve(entry.blob) : upload())
      .then(function (blob) { return ecdhPair().then(function (mine) { return { blob: blob, mine: mine }; }); });

    ready.then(function (got) {
      if (cancelled || !state.relayConsent) { throw new Error('cancelled'); }
      var blob = got.blob;
      return relayWrap(blob.key, ecdhPub, got.mine).then(function (wrapped) {
        if (cancelled || !state.relayConsent) { throw new Error('cancelled'); }
        setItemState(self.item, '等对方接收');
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
      // 取消的同一瞬间许可被收回：若 blob 已经传完，顺手把服务器上的密文也撤了
      if (wasCancel && !state.relayConsent) { discardEntryBlobs(entry); }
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

  /** 每一行文件就是它自己的进度条：下载 → 排队中 → 取消 → 再存一次 / 重试。
   *  一次只下一个（手机浏览器对并发下载限得很死），点第二下先进队列。 */
  function renderDownloads(files) {
    state.dlFiles = files || [];
    var list = $('dt-download-list');
    var seen = {};
    state.dlFiles.forEach(function (item) { seen[item.id] = true; });
    Object.keys(state.dlRows).forEach(function (id) {
      var row = state.dlRows[id];
      if (!seen[id] && !row.busy) { removeDlRow(id); }
      else if (!seen[id]) { row.orphan = true; }    // 对方把它移除了：正在下的让它下完再消失
    });
    state.dlFiles.forEach(function (item) {
      var row = state.dlRows[item.id];
      if (!row) {
        row = makeRow(list, item.name, item.size, {
          btnText: '下载',
          onBtn: function () { dlRowClick(item.id); }
        });
        row.dlId = item.id;
        row.dlState = 'idle';
        state.dlRows[item.id] = row;
      }
      list.appendChild(row.li);                     // 已有的行也按最新清单排回顺序
    });
    // 没连上时不显示空态——"还没连上"状态栏已经说了
    $('dt-download-empty').hidden = state.dlFiles.length > 0 || peersConnected().length === 0;
    syncDlAll();
  }

  function removeDlRow(id) {
    var row = state.dlRows[id];
    if (!row) { return; }
    state.dlQueue = state.dlQueue.filter(function (item) { return item !== row; });
    if (row.li && row.li.parentNode) { row.li.parentNode.removeChild(row.li); }
    delete state.dlRows[id];
  }

  /** 行内按钮按当前状态换一个意思：下载 / 取消排队 / 取消下载 / 再存一次 / 重试。 */
  function dlRowPaint(row) {
    var st = row.dlState || 'idle';
    var btn = row.btn;
    btn.hidden = false;
    btn.disabled = false;
    row.li.classList.toggle('is-busy', st === 'running' || st === 'queued');
    row.busy = st === 'running' || st === 'queued';
    if (st === 'queued') {
      btn.textContent = '排队中';
      row.meta.textContent = fmt(row.size) + ' · 排队中';
    } else if (st === 'running') {
      btn.textContent = '取消';
    } else if (st === 'done') {
      btn.textContent = '再存一次';
      row.meta.textContent = fmt(row.size) + ' · ' + (row.dlMeta || '已下载');
    } else if (st === 'failed') {
      btn.textContent = '重试';
      row.meta.textContent = fmt(row.size) + ' · ' + (row.dlMeta || '下载失败');
    } else if (st === 'gone') {
      btn.textContent = '已移除';
      btn.disabled = true;
      row.meta.textContent = fmt(row.size) + ' · ' + (row.dlMeta || '对方已移除');
    } else {
      btn.textContent = '下载';
      row.meta.textContent = fmt(row.size);
    }
  }

  function dlRowClick(id) {
    var row = state.dlRows[id];
    if (!row) { return; }
    var st = row.dlState || 'idle';
    if (st === 'idle' || st === 'failed') {
      row.dlState = 'queued';
      row.dlMeta = '';
      dlRowPaint(row);
      state.dlQueue.push(row);
      syncUI();
      pumpDl();
      return;
    }
    if (st === 'queued') {
      state.dlQueue = state.dlQueue.filter(function (item) { return item !== row; });
      row.dlState = 'idle';
      dlRowPaint(row);
      syncUI();
      return;
    }
    if (st === 'running') {
      // 行上的「取消」只停这一个文件：告诉对方停手（它的取消按连接生效，正好停的就是当前这条），
      // 本地立刻收尾，队列里下一个接着来
      var peer = peersConnected()[0];
      ctl(peer, { t: 'cancel' });
      if (state.rx && state.rx.row === row) {
        state.rx.stopKind = 'cancel';
        failReceive('已取消');
      }
      if (state.dlRunning && state.dlRunning.row === row) { finishDlRun(row); }
      row.dlState = 'failed';
      row.dlMeta = '已取消';
      dlRowPaint(row);
      syncUI();
      return;
    }
    if (st === 'done' && row.saved) {
      enqueueSave(row.saved.blob, row.saved.name);   // 不重新传：内存里的副本再存一次
    }
  }

  function pumpDl() {
    if (state.dlRunning) { return; }
    var row = state.dlQueue.shift();
    if (!row) { return; }
    var peer = peersConnected()[0];
    if (!peer) {
      row.dlState = 'failed';
      row.dlMeta = '还没连上对方';
      dlRowPaint(row);
      pumpDl();
      return;
    }
    row.dlState = 'running';
    row.dlMeta = '等对方…';
    row.pid = peer.pid;
    row.meta.textContent = fmt(row.size) + ' · ' + (peer.relay ? '等对方上传…' : '等对方…');
    dlRowPaint(row);
    state.dlRunning = { row: row, id: row.dlId, attempts: 0, timer: 0 };
    sendFetch(row);
    syncUI();
  }

  /** 告诉对方我要哪个文件：直连直接发，经中转先给公钥好让它包密钥。 */
  function sendFetch(row) {
    var peer = state.peers[row.pid];
    if (!peer) { dlRunFail(row, '连接断开了'); return; }
    if (!peer.relay) {
      if (peer.dc && peer.dc.readyState === 'open') {
        try { peer.dc.send(JSON.stringify({ t: 'fetch', id: row.dlId })); } catch (e) { /* ignore */ }
      }
      return;
    }
    ecdhPubOf().then(function (pub) {
      ctl(peer, { t: 'fetch', id: row.dlId, ecdhPub: pub });
    }).catch(function () { dlRunFail(row, '这个浏览器版本太旧，请换一个'); });
  }

  function dlRunFail(row, meta) {
    row.dlState = 'failed';
    row.dlMeta = meta;
    row.settled = true;
    dlRowPaint(row);
    finishDlRun(row);
  }

  /** 一次下载收尾：清掉 running，行若已被对方移除就连行一起撤，再放行下一个。 */
  function finishDlRun(row) {
    if (state.dlRunning && state.dlRunning.row === row) {
      clearTimeout(state.dlRunning.timer);
      state.dlRunning = null;
    }
    if (row.orphan) { removeDlRow(row.dlId); }
    pumpDl();
    syncUI();
  }

  /** 对方取消/断开/收回中转许可：这台设备名下的队列清掉、行退回「下载」。 */
  function resetDlQueue(pid) {
    state.dlQueue = state.dlQueue.filter(function (row) {
      if (pid && row.pid && row.pid !== pid) { return true; }
      row.dlState = 'idle';
      row.dlMeta = '';
      row.settled = false;
      dlRowPaint(row);
      return false;
    });
    var running = state.dlRunning;
    if (running && (!pid || running.row.pid === pid) && !(state.rx && state.rx.row === running.row)) {
      running.row.dlState = 'idle';
      running.row.dlMeta = '';
      running.row.settled = false;
      dlRowPaint(running.row);
      state.dlRunning = null;
    }
  }

  /** 有 ≥2 个文件就出「全部下载」：把没下过、没排队的行都点一遍。 */
  function syncDlAll() {
    var btn = $('dt-dl-all');
    if (!btn) { return; }
    btn.hidden = !(state.dlFiles.length >= 2);
  }

  function dlAll() {
    var added = 0;
    state.dlFiles.forEach(function (item) {
      var row = state.dlRows[item.id];
      if (!row || row.busy || row.dlState === 'done') { return; }
      row.dlState = 'queued';
      row.dlMeta = '';
      dlRowPaint(row);
      state.dlQueue.push(row);
      added += 1;
    });
    if (added) { pumpDl(); }
    syncUI();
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
    if (state.up) {
      // 上一批还在传：这次选的拼进待发清单，传完当前这批自动接着发
      state.pendingOffer = (state.pendingOffer || []).concat(files);
      flash('已加入 ' + files.length + ' 个文件，传完当前自动发送', 'busy', 4000);
      syncUI();
      return;
    }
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
    flash('已发出 ' + entries.length + ' 个文件，等对方接收…', 'busy', 6000);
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
        flash('发送完成', 'ok');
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
      // 许可被收回后一个字节都不再上传：上传前和开始传之前各查一次
      if (!state.relayConsent) { throw new Error('cancelled'); }
      return relayUploadFile(entry, function (running) { up.abort = running.abort; }, function (cur) {
        setItemState(item, paceText('上传中', cur), cur.got / Math.max(1, cur.size) * 100);
      }, 'host');
    }).then(function (uploaded) {
      blob = uploaded;
      up.abort = null;
      return relayWrap(blob.key, up.ecdhPub, pair);
    }).then(function (wrapped) {
      if (!state.relayConsent) { throw new Error('cancelled'); }
      setItemState(item, '等对方接收');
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
          setItemState(item, paceText('对方接收中', cur), got / Math.max(1, cur.size) * 100);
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
    }).catch(function (err) {
      // 取消的瞬间许可被收回：若密文已经传完服务器，顺手撤掉（重复删除无害）
      if (blob && String(err && err.message) === 'cancelled' && !state.relayConsent) { relayDiscard(blob); }
      // 等回执之前的失败（含收回许可掐断的上传）都不会走到 settle：别让进度行停在"上传中"
      if (!item.settled) {
        settleItem(item, String(err && err.message) === 'cancelled' ? '已取消' : relayFailText(err));
      }
      throw err;
    });
  }

  /* ---------- receive 模式：房主 ---------- */

  /** 房主的接收侧。正在确认/接收/经中转在收时，后来的请求先排队、回一句「排队中」，
   *  空闲后由 1 秒轮询按到达顺序放行——不再直接拒绝（老版本用 reason=busy 拒绝）。 */
  function onOffer(peer, msg) {
    if (state.req || state.rx || state.rxBatch || state.relayQueue.length) {
      // 同一台设备连发两次：只留最新的一批，别让它等两轮
      state.reqQueue = state.reqQueue.filter(function (item) { return item.pid !== peer.pid; });
      state.reqQueue.push({ pid: peer.pid, msg: msg });
      ctl(peer, { t: 'queued', batchId: msg.batchId });
      return;
    }
    if (state.auto) { acceptBatch(peer, msg); return; }
    showRequest(peer, msg);
  }

  /** 轮询放出一个排队中的发送请求：只放行还连着的那台。 */
  function pumpReqQueue() {
    if (state.req || state.rx || state.rxBatch || state.relayQueue.length || !state.reqQueue.length) { return; }
    var next = null;
    while (state.reqQueue.length && !next) {
      var cand = state.reqQueue.shift();
      var candPeer = state.peers[cand.pid];
      if (candPeer && candPeer.connected) { next = cand; }
    }
    if (!next) { return; }
    var peer = state.peers[next.pid];
    if (state.auto) { acceptBatch(peer, next.msg); return; }
    showRequest(peer, next.msg);
  }

  function showRequest(peer, msg) {
    state.req = { pid: peer.pid, id: msg.batchId, files: msg.files || [], total: msg.total || 0 };
    var files = msg.files || [];
    $('dt-req-title').textContent = files.length === 1
      ? deviceName(peer) + ' 想发来「' + files[0].name + '」· ' + fmt(files[0].size)
      : deviceName(peer) + ' 想发来 ' + files.length + ' 个文件 · 共 ' + fmt(msg.total || 0);
    var list = $('dt-req-list');
    var details = list.parentNode;
    list.innerHTML = '';
    if (files.length === 1) {
      // 只有一个文件时标题已经说全了，不必再开一层清单
      if (details && details.tagName === 'DETAILS') { details.hidden = true; details.open = false; }
    } else {
      if (details && details.tagName === 'DETAILS') { details.hidden = false; }
      files.slice(0, 50).forEach(function (item) {
        var li = document.createElement('li');
        li.textContent = item.name + ' · ' + fmt(item.size);
        list.appendChild(li);
      });
    }
    // 走中转前让人心里有数：这个量大概要等多久
    var dir = $('dt-req-dir');
    dir.textContent = peer.relay && msg.total ? '预计 ' + humanTime(msg.total / RELAY_SLOW_BPS) : '';
    dir.hidden = !dir.textContent;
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
        .catch(function () { flash('这个浏览器版本太旧，请换一个', 'warn', 6000); });
    }
    flash('正在接收…', 'busy', 4000);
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
    if (code === 'file-too-big') { return '文件太大，服务器中转传不了（上限 ' + fmt(RELAY_MAX) + '），请直连或用热点'; }
    if (code === 'room-quota') { return '这个配对码经服务器中转的额度用完了，请直连或用热点'; }
    if (code === 'daily-quota') { return '今天的服务器中转额度用完了，请直连或用热点'; }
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
      // 取消可能落在两组之间的间隙：动下一个 PUT 前先看一眼，别再往服务器发
      if (running.aborted) { return Promise.reject(new Error('cancelled')); }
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

  /** 收尾：字节数核对、关闭文件、自动保存并给出"再存一次"。resolve 成 true = 完整收到。 */
  function finalizeReceive(cur) {
    return cur.chain.then(function () {
      if (cur.size && cur.got !== cur.size) { throw new Error('short:' + cur.got + '/' + cur.size); }
      if (cur.writable) {
        return cur.writable.close().then(function () {
          if (cur.row) {
            var row = cur.row;
            row.saved = null;
            row.settled = true;
            row.dlState = 'done';
            row.dlMeta = '已存到「' + state.dirHandle.name + '」';
            dlRowPaint(row);
            row.btn.hidden = true;          // 已落到选定文件夹的，不用再存
            finishDlRun(row);
            return true;
          }
          settleItem(cur.item, '已存到「' + state.dirHandle.name + '」');
          return true;
        });
      }
      var blob = new Blob(cur.chunks || [], { type: '' });
      cur.chunks = null;
      if (cur.row) { dlRowDone(cur, blob); return true; }
      settleItem(cur.item, '接收完成');
      enableSave(cur.item, blob, cur.finalName || cur.name);
      return true;
    }).catch(function (err) {
      var short = err && String(err.message || '').indexOf('short:') === 0;
      var why = short ? '接收不完整（' + String(err.message).slice(6).replace('/', ' / ') + ' 字节）' : '接收失败';
      if (cur.row) { dlRunFail(cur.row, why); } else { settleItem(cur.item, why); }
      if (cur.writable) { try { cur.writable.abort(); } catch (e) { /* ignore */ } }
      return false;
    });
  }

  /** 对方上传好了：下载、解密、落盘。一次只收一个，别的先排队。
   *  扫码方的清单下载：进度直接画在它那一行上，不再另开进度条条目。 */
  function beginRelay(peer, msg) {
    if (state.rx) { state.relayQueue.push({ peer: peer, msg: msg }); return; }
    var cur = {
      pid: peer.pid, id: msg.id, name: msg.name, size: msg.size || 0, got: 0,
      chain: Promise.resolve(), last: Date.now(), relay: true, stopped: false, startAt: 0
    };
    var row = (state.role !== 'host' && state.mode === 'share' && state.dlRunning &&
      state.dlRunning.id === msg.id) ? state.dlRunning.row : null;
    cur.row = row;
    if (row) { row.settled = false; row.dlMeta = ''; }
    cur.item = row || addProgressItem(msg.name, cur.size, labelFor(peer), peer.pid);
    if (state.mode === 'receive' && !state.dirHandle && cur.size > BIG_WARN) {
      flash('这个文件较大（' + fmt(cur.size) + '），会先占内存；建议先设置保存位置', 'warn', 6000);
    }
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
        ctl(state.peers[cur.pid], { t: ok ? 'relay-done' : 'relay-fail', id: cur.id });
        if (ok) {
          if (state.mode === 'receive') { relayDiscard(msg); }
          flash('下载完成', 'ok');
        } else {
          flash('没收到完整的文件，请让对方再发一次', 'warn', 6000);
        }
        if (cur.row) { finishDlRun(cur.row); }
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
          if (cur.row) { dlRunFail(cur.row, '已取消'); } else { settleItem(cur.item, '已取消'); }
        } else {
          if (!stopped) {
            console.error('[direct] 经中转下载失败', err);
            var why = err && err.message === 'short' ? '接收不完整' : '下载中断';
            if (cur.row) { dlRunFail(cur.row, why); } else { settleItem(cur.item, why); }
          }
          flash('下载中断，已让对方知道', 'warn', 6000);
          // 服务器上已没有这份密文（404）：告诉对方把缓存清掉，下次点重新上传
          ctl(state.peers[cur.pid], { t: 'relay-fail', id: cur.id, gone: !!(err && err.status === 404) });
        }
        if (cur.row) { finishDlRun(cur.row); }
        if (cur.row && cur.row.dlState === 'running') { dlRunFail(cur.row, '下载中断'); }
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
      // 对方正在给别人传：同一个文件隔 1 秒再要，10 次还不行就让人自己决定
      var running = state.dlRunning;
      if (running && running.id === msg.id) {
        running.attempts += 1;
        if (running.attempts <= 10) {
          running.row.meta.textContent = fmt(running.row.size) + ' · 对方正忙，自动重试…';
          running.timer = setTimeout(function () { sendFetch(running.row); }, 1000);
        } else {
          dlRunFail(running.row, '对方正忙，请稍后再试');
        }
      }
      return;
    }
    if (msg.t === 'gone') {
      var goneRow = state.dlRows[msg.id];
      if (goneRow) {
        goneRow.dlState = 'gone';
        goneRow.dlMeta = '对方已移除';
        goneRow.settled = true;
        dlRowPaint(goneRow);
        finishDlRun(goneRow);
      }
      return;
    }
    if (msg.t === 'relay-refused') {
      // 对方没法经中转发这个文件：额度、上限、被取消——行上留下原因和出路
      var refRow = state.dlRows[msg.id];
      var refWhy = msg.reason === 'cancelled' ? '对方取消了'
        : msg.reason === 'file-too-big' ? '文件太大，中转传不了（上限 ' + fmt(RELAY_MAX) + '），请直连或用热点'
        : msg.reason === 'daily-quota' || msg.reason === 'room-quota' ? '服务器中转的额度用完了，请直连或用热点'
        : msg.reason === 'store-full' ? '服务器的临时空间不够，稍后再试'
        : '对方没能传成，请让对方看一眼它那边的提示';
      if (refRow) { dlRunFail(refRow, refWhy); }
      if (state.rx && state.rx.id === msg.id) { failReceive(refWhy); }
      if (msg.reason !== 'cancelled') { flash(refWhy, 'warn', 6000); }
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
          setItemState(serve.item, paceText('对方接收中', cur), cur.got / Math.max(1, cur.size) * 100);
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
        // 对方说服务器上已没有这份密文（gone）：把缓存清掉，下次点重新上传
        if (msg.gone) {
          state.files.forEach(function (entry) {
            if (entry.id === msg.id) { entry.blob = null; entry.blobs = []; }
          });
        }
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
    if (msg.t === 'queued') {
      // 对方正在收别的文件：这批先挂着，轮到时会回 accept
      if (state.up) { state.up.queued = true; }
      flash('对方正在接收别的文件，轮到你会自动开始', 'busy', 6000);
      return;
    }
    if (msg.t === 'decline') {
      if (state.up) {
        state.up = null;
        flash(msg.reason === 'busy' ? '对方正忙，请稍后再发' : '对方没有接收', 'warn', 5000);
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
      clearPeerWork(peer.pid);
      resetDlQueue(peer.pid);
      syncUI();
      refreshStatus();
    }
  }

  function beginFile(peer, msg) {
    var cur = {
      pid: peer.pid, id: msg.id, name: msg.name, size: msg.size || 0, got: 0,
      chain: Promise.resolve(), last: Date.now()
    };
    var row = (state.role !== 'host' && state.mode === 'share' && state.dlRunning &&
      state.dlRunning.id === msg.id) ? state.dlRunning.row : null;
    cur.row = row;
    if (row) { row.settled = false; row.dlMeta = ''; }
    cur.item = row || addProgressItem(msg.name, msg.size || 0, labelFor(peer), peer.pid);
    if (state.mode === 'receive' && !state.dirHandle && cur.size > BIG_WARN) {
      flash('这个文件较大（' + fmt(cur.size) + '），会先占内存；建议先设置保存位置', 'warn', 6000);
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
    syncUI();
  }

  /** 收到一个文件就保存一次，不用先点「保存」（手机上那个按钮太容易被错过）。
   *  保存动作串行排队、每次隔开一点：多家浏览器对紧挨着的两次 a.click() 下载只执行第一次。
   *  系统到底有没有接住下载，页面无从得知——所以「再存一次」一直在：不放心就再点，
   *  只是把内存里的副本再存一遍，不会重新传。 */
  var saveQueue = [];
  var saveTimer = 0;

  function enqueueSave(blob, name) {
    saveQueue.push({ blob: blob, name: name });
    if (!saveTimer) { pumpSave(); }
  }

  function pumpSave() {
    var next = saveQueue.shift();
    if (!next) { saveTimer = 0; return; }
    saveTimer = setTimeout(pumpSave, 400);
    var url = URL.createObjectURL(next.blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = next.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 30000);
  }

  function enableSave(item, blob, name) {
    if (!item) { return; }
    enqueueSave(blob, name);
    if (!item.save) { return; }
    item.save.hidden = false;
    item.save.textContent = '再存一次';
    item.save.addEventListener('click', function () { enqueueSave(blob, name); });
  }

  /** 扫码方清单行的"下完了"：留在行上，给「再存一次」，顺手自动存一份。 */
  function dlRowDone(cur, blob) {
    var row = cur.row;
    row.saved = { blob: blob, name: cur.finalName || cur.name };
    row.settled = true;
    row.dlState = 'done';
    row.dlMeta = '已下载';
    dlRowPaint(row);
    enqueueSave(blob, row.saved.name);
    finishDlRun(row);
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
    if (cur.row) { dlRunFail(cur.row, reason); } else { settleItem(cur.item, reason); }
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
    state.reqQueue = [];
    resetDlQueue();             // 排队的下载行都退回「下载」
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
    item.li._settled = true;
    state.live = state.live.filter(function (entry) { return entry !== item; });
    // 已完成的条目最多留 30 条：挂着「再存一次」的不撤（撤了就没法再存），更早的清走
    var spare = Array.prototype.filter.call(
      $('dt-progress').querySelectorAll('li'), function (li) {
        var save = li.querySelector('.dt-save');
        return li._settled && (!save || save.hidden);
      });
    while (spare.length > 30) {
      var old = spare.shift();
      if (old.parentNode) { old.parentNode.removeChild(old); }
    }
    syncUI();
  }

  function settlePeerItems(pid, text) {
    state.live.slice().forEach(function (item) {
      if (item.owner === pid) { settleItem(item, text); }
    });
  }

  /* ---------- 保存位置 ---------- */

  function initDir() {
    var row = $('dt-dir-row');
    if (!window.showDirectoryPicker) {
      // 手机浏览器基本都没有目录选择：整行藏起来，收到的文件走自动保存
      if (row) { row.hidden = true; }
      return;
    }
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

  /** 有没有正在进行的传输：状态条「取消」、关页提醒、屏幕常亮都拿它当依据。
   *  rxBatch 算"进行中"：对方已经拿到同意、正在加密上传的那段时间，这边必须能点取消叫停。 */
  function workRunning() {
    return !!state.rx || !!state.up || !!state.rxBatch || !!state.dlRunning ||
      state.dlQueue.length > 0 || state.relayQueue.length > 0 ||
      state.order.some(function (pid) { var p = state.peers[pid]; return p && (p.streaming || !!p.serve); });
  }

  var wakeLock = null;

  /** 传文件时别让屏幕睡过去（手机上息屏 = 断传输）；没开着传输就还回去。 */
  function wantWake(on) {
    if (!navigator.wakeLock || !navigator.wakeLock.request) { return; }
    if (on && !wakeLock) {
      navigator.wakeLock.request('screen').then(function (lock) {
        wakeLock = lock;
        lock.addEventListener('release', function () { wakeLock = null; });
      }).catch(function () { /* 不给就算了 */ });
    } else if (!on && wakeLock) {
      wakeLock.release();
      wakeLock = null;
    }
  }

  /** 桌面端可以把文件直接拖进来：能放下的场景 = 房主分享中 / 扫码方发送中。 */
  function droppable() {
    return !!state.rid &&
      (state.role === 'host' ? state.mode === 'share' : state.mode === 'receive');
  }

  function syncUI() {
    var host = state.role === 'host';
    var connected = peersConnected().length > 0;
    var working = workRunning();
    var owner = ownsFiles();
    var waiting = state.order.filter(function (pid) {
      var p = state.peers[pid];
      return p && p.needRelay && !p.connected && !p.relayFull;
    }).length;

    $('dt-pair').hidden = !(state.rid && host);
    $('dt-share').hidden = !(host && state.mode === 'share' && state.rid);
    $('dt-receive').hidden = !(host && state.mode === 'receive' && state.rid);
    $('dt-downloads').hidden = !(!host && state.mode === 'share');
    $('dt-upload').hidden = !(!host && state.mode === 'receive');
    $('dt-cancel').hidden = !working;
    $('dt-reset').hidden = !(state.rid || connected);
    // 触发它的按钮都藏起来了，半模态不该还开着
    if ($('dt-reset').hidden && $('dt-reset-sheet').open) { $('dt-reset-sheet').close(); }
    $('dt-choose').hidden = !host || !!state.rid;

    // 中转的两处入口：有人在等 → 出一个直白的「允许中转」按钮；
    // 发文件的一方（且服务器支持）始终能看到那个默认关着的勾
    var relayOkBtn = $('dt-relay-ok');
    if (relayOkBtn) { relayOkBtn.hidden = !(owner && !state.relayConsent && waiting > 0); }
    var relayRow = $('dt-relay-row');
    if (relayRow) {
      relayRow.hidden = !(state.rid && owner && relayAvailable());
      var relayText = $('dt-relay-text');
      if (relayText) {
        relayText.textContent = state.mode === 'share'
          ? '直连不上时，允许服务器中转（加密暂存，关闭本页即删除，最长 24 小时）'
          : '直连不上时，允许服务器中转（加密暂存，对方收完即删除，最长 24 小时）';
      }
    }
    syncDlAll();

    // 没连上时别说"对方还没添加文件"——那是把问题推给对方；连上了才是对方的清单
    if (!host && state.mode === 'share') {
      $('dt-download-empty').textContent = connected ? '对方还没有添加文件' : '还没连上对方';
    }
    syncChat();
    wantWake(working);
  }

  /** 一秒一拍：刷基态文案 + 中转的重问/重试 + 放行排队的发送请求和待发文件。 */
  function tick() {
    if (!state.flashTimer || state.flashKind === 'busy') { refreshStatus(); }
    var now = Date.now();
    state.order.forEach(function (pid) {
      var peer = state.peers[pid];
      if (!peer || peer.connected || !peer.needRelay) { return; }
      if (ownsFiles()) {
        // 发文件方已同意：名额申请失败就隔 5 秒再试（临时抖动不该让用户干等）
        if (state.relayConsent && now - (peer.relayTryAt || 0) > 5000) { switchToRelay(peer); }
      } else if (now - (peer.askedAt || 0) > 20000) {
        // 不是发文件的一方：隔 20 秒再问一次，对方刚打开页面也能赶上
        askRelay(peer);
      }
    });
    pumpReqQueue();
    if (!state.up && state.pendingOffer && peersConnected().length && state.role !== 'host') {
      var offer = state.pendingOffer;
      state.pendingOffer = null;
      offerFiles(offer);
    }
  }

  /* ---------- 初始化 ---------- */

  function reset() {
    state.resetOk = true;                       // 用户已确认重新开始：关页提醒别再拦这次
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
    var codeInput = $('dt-code-input');
    function submitCode() {
      // 配对码是 6 位数字：顺手滤掉空格、连字符这类粘贴带进来的东西
      var code = (codeInput.value || '').replace(/[^0-9]/g, '');
      if (code.length === 6) { state.role = 'guest'; hideChoose(); joinRoom(code); return; }
      flash('请输入 6 位配对码', 'warn');
      codeInput.focus();
    }
    codeInput.addEventListener('input', function () {
      var digits = (codeInput.value || '').replace(/[^0-9]/g, '');
      if (codeInput.value !== digits) { codeInput.value = digits; }
      if (digits.length === 6) { submitCode(); }      // 输满 6 位直接加入，不用再点
    });
    codeInput.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); submitCode(); }
    });
    $('dt-join-btn').addEventListener('click', submitCode);
    // 配对码下面的小字：复制出带 ?r= 的链接（非安全上下文没有剪贴板，退成可复制的输入框）
    var copyBtn = $('dt-copy');
    if (copyBtn) {
      copyBtn.addEventListener('click', function () {
        var url = location.origin + location.pathname + '?r=' + state.rid;
        function copied() {
          copyBtn.textContent = '已复制';
          setTimeout(function () { copyBtn.textContent = '复制链接'; }, 2000);
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(url).then(copied, function () { window.prompt('手动复制：', url); });
        } else {
          window.prompt('手动复制：', url);
        }
      });
    }
    $('dt-relay').addEventListener('change', function (ev) { setConsent(ev.target.checked); });
    $('dt-relay-ok').addEventListener('click', function () { setConsent(true); });
    var dlAllBtn = $('dt-dl-all');
    if (dlAllBtn) { dlAllBtn.addEventListener('click', dlAll); }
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
      // 真会丢东西（连着设备、清单里有文件、传输进行中）才弹确认；否则直接重来
      var risky = peersConnected().length > 0 || state.files.length > 0 || workRunning();
      if (!risky) { reset(); return; }
      $('dt-reset-title').textContent = state.role === 'host'
        ? '当前配对码会作废，正在传的文件会中断'
        : '会断开和对方的连接';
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

    // 传着东西时关页/刷新，浏览器会多问一句"确定离开吗"——别让一次误点把传输掐了
    window.addEventListener('beforeunload', function (ev) {
      if (state.resetOk) { return; }
      if (workRunning()) { ev.preventDefault(); ev.returnValue = ''; }
    });

    // 手机息屏会断传输：传着东西时请屏幕保持亮，回前台时重新申请
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden && workRunning()) { wantWake(true); }
    });

    // 桌面端：文件拖到页面任意处（列表、空白都行），文件夹提醒走「选择文件夹」
    document.addEventListener('dragover', function (ev) {
      if (droppable()) { ev.preventDefault(); }
    });
    document.addEventListener('drop', function (ev) {
      if (!droppable()) { return; }
      ev.preventDefault();
      var items = ev.dataTransfer && ev.dataTransfer.items;
      var hasDir = false;
      if (items && items.length) {
        for (var i = 0; i < items.length; i++) {
          var ent = items[i].webkitGetAsEntry && items[i].webkitGetAsEntry();
          if (ent && ent.isDirectory) { hasDir = true; }
        }
      }
      if (hasDir) { flash('文件夹请用「选择文件夹」', 'warn', 5000); }
      var dropped = ev.dataTransfer && ev.dataTransfer.files;
      if (dropped && dropped.length) {
        if (state.role === 'host') { addFiles(dropped); } else { offerFiles(dropped); }
      }
    });

    initDir();
    initZoom();
    setInterval(checkWatchdog, 1000);
    setInterval(tick, 1000);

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
