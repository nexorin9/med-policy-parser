// med-policy-parser · 一屏前端（vanilla JS，无构建步骤）
// 责任：拖拽上传 / SSE 订阅 / 三栏对照表 / SQL 预览 / 主管确认 / 审计导出。

(function () {
  'use strict';

  // ===== 状态 =====
  var state = {
    pdfSha256: null,
    pdfState: 'uploaded',  // 当前状态机位（与 PolicyState 对齐）
    templateId: 'settlement_field',
    confirmUser: '',
    sse: null,
    lastTriLinks: [],
    dragDepth: 0,
  };

  // ===== 节点 =====
  var $uploadZone = document.getElementById('upload-zone');
  var $fileInput = document.getElementById('file-input');
  var $pickFileBtn = document.getElementById('pick-file-btn');
  var $stateBadge = document.getElementById('state-badge');
  var $statePdfHash = document.getElementById('state-pdf-hash');
  var $stateTimeline = document.getElementById('state-timeline');
  var $templateSelect = document.getElementById('template-select');
  var $confirmUserInput = document.getElementById('confirm-user-input');
  var $uploadBtn = document.getElementById('upload-btn');
  var $confirmBtn = document.getElementById('confirm-btn');
  var $sqlToggleBtn = document.getElementById('sql-toggle-btn');
  var $exportCsvBtn = document.getElementById('export-csv-btn');
  var $exportJsonlBtn = document.getElementById('export-jsonl-btn');
  var $actionHint = document.getElementById('action-hint');
  var $triLinkEmpty = document.getElementById('tri-link-empty');
  var $triLinkTable = document.getElementById('tri-link-table');
  var $triLinkTbody = document.getElementById('tri-link-tbody');
  var $sqlPreviewCard = document.getElementById('sql-preview-card');
  var $sqlPreview = document.getElementById('sql-preview');
  var $eventLog = document.getElementById('event-log');
  var $serverStatus = document.getElementById('server-status');

  // ===== 工具 =====
  function pad2(n) { return n < 10 ? '0' + n : String(n); }
  function fmtTime(d) {
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate())
      + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
  }
  function shortHash(h) {
    return h && h.length >= 12 ? h.slice(0, 12) + '…' : (h || '—');
  }
  function escapeHtml(s) {
    if (s === null || s === undefined) return '';
    return String(s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }
  function setHint(msg) { $actionHint.textContent = msg; }

  // ===== 状态徽章 =====
  var STATE_LABEL = {
    'uploaded': '已上传',
    'layouted': '已版面拆解',
    'extracted': '已抽取条款',
    'mapped': '已三键绑定',
    'awaiting_confirm': '待主管确认',
    'applied': '已落库',
    'failed': '失败',
  };
  var STATE_BADGE_CLASS = {
    'uploaded': 'badge-state-info',
    'layouted': 'badge-state-info',
    'extracted': 'badge-state-info',
    'mapped': 'badge-state-info',
    'awaiting_confirm': 'badge-state-warn',
    'applied': 'badge-state-ok',
    'failed': 'badge-state-bad',
  };

  function setStateBadge(s) {
    var label = STATE_LABEL[s] || ('未知(' + s + ')');
    $stateBadge.textContent = label;
    $stateBadge.className = 'badge badge-state ' + (STATE_BADGE_CLASS[s] || 'badge-state-empty');

    // 时间线：所有 < s 的阶段打勾，所有 == s 的高亮
    var order = ['uploaded', 'layouted', 'extracted', 'mapped', 'awaiting_confirm', 'applied'];
    var idx = order.indexOf(s);
    var items = $stateTimeline.querySelectorAll('li');
    items.forEach(function (li, i) {
      li.classList.remove('is-done', 'is-current');
      if (idx < 0) return;
      if (i < idx) li.classList.add('is-done');
      else if (i === idx) li.classList.add('is-current');
    });
  }

  function setPdfHash(h) {
    state.pdfSha256 = h || null;
    $statePdfHash.textContent = shortHash(h);
    $statePdfHash.title = h || '';
  }

  function setButtonsByState() {
    var s = state.pdfState;
    var canSqlPreview = (s === 'mapped' || s === 'awaiting_confirm' || s === 'applied');
    $sqlToggleBtn.disabled = !state.pdfSha256 || !canSqlPreview;
    $confirmBtn.disabled = !(s === 'awaiting_confirm') || !state.confirmUser.trim();
    $uploadBtn.disabled = !state.selectedFile;
  }

  // ===== 事件日志 =====
  function pushEvent(kind, msg) {
    var li = document.createElement('li');
    li.className = 'event-item event-' + kind;
    var ts = document.createElement('span');
    ts.className = 'event-ts';
    ts.textContent = fmtTime(new Date());
    var body = document.createElement('span');
    body.className = 'event-body';
    body.textContent = msg;
    li.appendChild(ts);
    li.appendChild(body);
    $eventLog.insertBefore(li, $eventLog.firstChild);
    while ($eventLog.children.length > 30) {
      $eventLog.removeChild($eventLog.lastChild);
    }
  }

  // ===== SSE =====
  function closeSse() {
    if (state.sse) {
      try { state.sse.close(); } catch (e) { /* noop */ }
      state.sse = null;
    }
  }

  function openSse(pdfSha) {
    if (!pdfSha) return;
    closeSse();
    var url = '/api/policies/' + encodeURIComponent(pdfSha) + '/events';
    var es = new EventSource(url);
    state.sse = es;

    es.addEventListener('state', function (ev) {
      try {
        var data = JSON.parse(ev.data);
        var nextState = data.state || data.context && data.context.state;
        if (!nextState) return;
        state.pdfState = nextState;
        setStateBadge(nextState);
        pushEvent(nextState === 'applied' ? 'ok' : (nextState === 'failed' ? 'bad' : 'info'), '状态跃迁 → ' + (STATE_LABEL[nextState] || nextState));
        if (nextState === 'mapped' || nextState === 'awaiting_confirm' || nextState === 'applied') {
          refreshSqlPreview().catch(function (e) { pushEvent('bad', 'SQL 预览拉取失败：' + e.message); });
        }
        setButtonsByState();
      } catch (e) {
        pushEvent('bad', 'SSE 事件解析失败：' + e.message);
      }
    });

    es.addEventListener('heartbeat', function () { /* 心跳，仅保持连接 */ });

    es.onerror = function () {
      pushEvent('warn', 'SSE 连接断开，等待重试或刷新页面');
      // 浏览器 EventSource 会自动重连；不主动 close，以免吃掉首次重连。
    };
  }

  // ===== 上传 =====
  $pickFileBtn.addEventListener('click', function () { $fileInput.click(); });
  $fileInput.addEventListener('change', function () {
    if ($fileInput.files && $fileInput.files[0]) {
      onFileSelected($fileInput.files[0]);
    }
  });

  ['dragenter', 'dragover'].forEach(function (ev) {
    $uploadZone.addEventListener(ev, function (e) {
      e.preventDefault(); e.stopPropagation();
      state.dragDepth += 1;
      $uploadZone.classList.add('is-drag');
    });
  });
  ['dragleave', 'drop'].forEach(function (ev) {
    $uploadZone.addEventListener(ev, function (e) {
      e.preventDefault(); e.stopPropagation();
      state.dragDepth = Math.max(0, state.dragDepth - 1);
      if (state.dragDepth === 0) $uploadZone.classList.remove('is-drag');
    });
  });
  $uploadZone.addEventListener('drop', function (e) {
    var dt = e.dataTransfer;
    if (!dt || !dt.files || !dt.files[0]) return;
    onFileSelected(dt.files[0]);
  });
  // 点击拖拽区也可挑文件
  $uploadZone.addEventListener('click', function (e) {
    if (e.target === $pickFileBtn) return; // 防止子按钮再次冒泡触发
    $fileInput.click();
  });
  $uploadZone.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      $fileInput.click();
    }
  });

  function onFileSelected(f) {
    if (!f) return;
    if (!/\.pdf$/i.test(f.name) && f.type !== 'application/pdf') {
      pushEvent('bad', '仅接受 PDF 文件：' + f.name);
      setHint('仅接受 PDF 文件。');
      return;
    }
    var maxBytes = 50 * 1024 * 1024;
    if (f.size > maxBytes) {
      pushEvent('bad', '文件超过 50MB 上限：' + f.name);
      setHint('文件超过 50MB 上限，请拆分后上传。');
      return;
    }
    state.selectedFile = f;
    setHint('待上传：' + f.name + '（' + Math.round(f.size / 1024) + ' KB）。点击「上传抽取」开始。');
    pushEvent('info', '已选择文件：' + f.name);
    setButtonsByState();
  }

  $uploadBtn.addEventListener('click', function () { doUpload().catch(function (e) { pushEvent('bad', e.message); }); });

  async function doUpload() {
    if (!state.selectedFile) {
      setHint('请先拖拽或选择 PDF 文件。');
      return;
    }
    var f = state.selectedFile;
    var fd = new FormData();
    fd.append('file', f, f.name);
    fd.append('template_id', state.templateId);
    fd.append('policy_type', state.templateId);

    setHint('上传中…');
    pushEvent('info', 'POST /api/policies/upload 开始');
    var resp = await fetch('/api/policies/upload', { method: 'POST', body: fd });
    var text = await resp.text();
    var data;
    try { data = JSON.parse(text); } catch (e) { data = { detail: text }; }

    if (resp.status === 413) {
      setHint('文件超过 50MB 上限，被服务器拒绝。');
      pushEvent('bad', '上传被拒绝：413 文件过大');
      return;
    }
    if (!resp.ok) {
      var msg = (data && data.detail && (data.detail.message || data.detail.code)) || ('HTTP ' + resp.status);
      setHint('上传失败：' + msg);
      pushEvent('bad', '上传失败：' + msg);
      return;
    }

    var payload = data && data.detail ? data.detail : data;
    var sha = payload.pdf_sha256 || (payload.context && payload.context.pdf_sha256);
    if (!sha) {
      setHint('上传成功，但未拿到 pdf_sha256。');
      pushEvent('bad', '响应缺少 pdf_sha256');
      return;
    }
    setPdfHash(sha);
    state.pdfState = payload.state || 'uploaded';
    setStateBadge(state.pdfState);
    pushEvent('ok', '上传成功，pdf_sha256=' + shortHash(sha) + (payload.hit ? '（幂等命中）' : ''));
    setHint('已上传，等待 SSE 推送抽取状态。');
    openSse(sha);
    setButtonsByState();
  }

  // ===== 模板 / 确认人 =====
  $templateSelect.addEventListener('change', function () {
    state.templateId = $templateSelect.value;
    pushEvent('info', '模板切换为：' + state.templateId);
  });
  $confirmUserInput.addEventListener('input', function () {
    state.confirmUser = $confirmUserInput.value.trim();
    setButtonsByState();
  });

  // ===== SQL 预览 =====
  $sqlToggleBtn.addEventListener('click', function () {
    if ($sqlPreviewCard.hidden) {
      refreshSqlPreview()
        .then(function () { $sqlPreviewCard.hidden = false; $sqlToggleBtn.textContent = '收起 SQL 预览'; })
        .catch(function (e) { pushEvent('bad', 'SQL 预览拉取失败：' + e.message); });
    } else {
      $sqlPreviewCard.hidden = true;
      $sqlToggleBtn.textContent = '展开 SQL 预览';
    }
  });

  async function refreshSqlPreview() {
    if (!state.pdfSha256) return;
    var resp = await fetch('/api/policies/' + encodeURIComponent(state.pdfSha256) + '/sql-preview');
    if (resp.status === 404) {
      pushEvent('warn', 'SQL 预览：未找到该 pdf 的抽取结果');
      return;
    }
    if (resp.status === 409) {
      setHint('SQL 预览尚未就绪（状态机未到 mapped）。');
      return;
    }
    if (!resp.ok) {
      throw new Error('HTTP ' + resp.status);
    }
    var text = await resp.text();
    var data;
    try { data = JSON.parse(text); } catch (e) { data = { detail: text }; }
    var payload = data && data.detail ? data.detail : data;
    var sql = payload.sql || '';
    var tri = payload.tri_link_count || 0;
    $sqlPreview.textContent = sql;
    state.lastTriLinks = new Array(tri);
    pushEvent('ok', 'SQL 预览就绪：' + tri + ' 条 INSERT 草稿');
  }

  // ===== 主管确认 =====
  $confirmBtn.addEventListener('click', function () {
    doConfirm().catch(function (e) { pushEvent('bad', e.message); });
  });

  async function doConfirm() {
    if (!state.pdfSha256) { setHint('没有待确认的 PDF。'); return; }
    var user = state.confirmUser;
    if (!user) { setHint('请先填写确认人。'); return; }
    setHint('正在写库…');
    pushEvent('warn', '主管确认发起 → /confirm (' + user + ')');
    var resp = await fetch('/api/policies/' + encodeURIComponent(state.pdfSha256) + '/confirm', {
      method: 'POST',
      headers: { 'X-Confirm-User': user },
    });
    var text = await resp.text();
    var data;
    try { data = JSON.parse(text); } catch (e) { data = { detail: text }; }
    var payload = data && data.detail ? data.detail : data;
    if (resp.status === 401) {
      setHint('未携带 X-Confirm-User 头部。');
      pushEvent('bad', '确认被拒：缺少 X-Confirm-User');
      return;
    }
    if (resp.status === 409) {
      setHint('当前状态不允许确认（需 awaiting_confirm）。');
      pushEvent('warn', '确认被拒：状态机不允许');
      return;
    }
    if (!resp.ok) {
      var msg = (payload && (payload.message || payload.code)) || ('HTTP ' + resp.status);
      setHint('确认失败：' + msg);
      pushEvent('bad', '确认失败：' + msg);
      return;
    }
    pushEvent('ok', '确认成功：' + JSON.stringify(payload.result || payload));
    setHint('已落库，状态机推进到 applied。');
    state.pdfState = 'applied';
    setStateBadge('applied');
    setButtonsByState();
  }

  // ===== 导出 =====
  $exportCsvBtn.addEventListener('click', function () { doExport('csv').catch(function (e) { pushEvent('bad', e.message); }); });
  $exportJsonlBtn.addEventListener('click', function () { doExport('jsonl').catch(function (e) { pushEvent('bad', e.message); }); });

  async function doExport(fmt) {
    var qs = 'format=' + encodeURIComponent(fmt);
    var url = '/api/policies/' + encodeURIComponent(state.pdfSha256 || 'current') + '/export?' + qs;
    var resp = await fetch(url);
    if (resp.status === 404) {
      pushEvent('warn', '导出：未找到该 pdf 的审计日志');
      return;
    }
    if (resp.status === 400) {
      pushEvent('bad', '导出参数错误：' + fmt);
      return;
    }
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    var blob = await resp.blob();
    var disp = resp.headers.get('Content-Disposition') || ('attachment; filename="audit.' + fmt + '"');
    var filename = /filename="?([^"]+)"?/.exec(disp)[1] || ('audit.' + fmt);
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(a.href);
    pushEvent('ok', '导出 ' + fmt.toUpperCase() + '：' + filename);
  }

  // ===== 三栏对照（占位刷新，可由 SSE 推送的 tri_link 填充） =====
  function renderTriLink(triLinks) {
    if (!triLinks || triLinks.length === 0) {
      $triLinkEmpty.hidden = false;
      $triLinkTable.hidden = true;
      $triLinkTbody.innerHTML = '';
      return;
    }
    $triLinkEmpty.hidden = true;
    $triLinkTable.hidden = false;
    $triLinkTbody.innerHTML = triLinks.map(function (r) {
      return '<tr>'
        + '<td>' + escapeHtml(r.clause_no || '') + '</td>'
        + '<td>' + escapeHtml(r.effective_date || '') + '</td>'
        + '<td>' + escapeHtml(r.scope || '') + '</td>'
        + '<td>' + escapeHtml((r.target_codes || []).join(', ')) + '</td>'
        + '<td>' + escapeHtml(r.grouper_version || '') + '</td>'
        + '<td>' + escapeHtml(r.his_rule_code || '') + '</td>'
        + '<td>' + escapeHtml(r.his_target_table || '') + '</td>'
        + '</tr>';
    }).join('');
  }
  // 初始空表格
  renderTriLink([]);

  // ===== 启动 =====
  setStateBadge('uploaded');
  setButtonsByState();
  $statePdfHash.addEventListener('click', function () {
    if (!state.pdfSha256) return;
    navigator.clipboard && navigator.clipboard.writeText(state.pdfSha256);
    pushEvent('info', '已复制 pdf_sha256 到剪贴板');
  });

  // 探活
  fetch('/api/health').then(function (r) {
    $serverStatus.textContent = r.ok ? '服务在跑' : '服务异常';
    $serverStatus.className = r.ok ? 'meta-chip meta-chip-ok' : 'meta-chip meta-chip-bad';
  }).catch(function () {
    $serverStatus.textContent = '服务不可达';
    $serverStatus.className = 'meta-chip meta-chip-bad';
  });
})();
