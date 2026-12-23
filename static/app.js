/* 字幕工坊 · CINESUB STUDIO — front-end controller (no build step) */
(function () {
  'use strict';

  var $ = function (sel) { return document.querySelector(sel); };
  var KEYS = { settings: 'cinesub.v1.settings', drafts: 'cinesub.v1.drafts' };
  var STATUSES = ['queued', 'running', 'done', 'error', 'cancelled'];
  var FILE_DEFS = [
    { key: 'zh_srt', name: '中文 SRT', tag: 'SRT' },
    { key: 'bilingual_srt', name: '双语 SRT', tag: 'SRT' },
    { key: 'zh_ass', name: '中文 ASS', tag: 'ASS' },
    { key: 'bilingual_ass', name: '双语 ASS', tag: 'ASS' },
    { key: 'source_srt', name: '原文 SRT', tag: 'SRT' },
    { key: 'source_ass', name: '原文 ASS', tag: 'ASS' },
    { key: 'fansub_ass', name: '原样 ASS', tag: 'ASS' },
    { key: 'source_info', name: '字幕来源说明', tag: 'TXT' }
  ];
  var EXTRA_LABELS = {
    mux: '无损封装 MKV',
    burn_zh: '硬压译文 MP4',
    burn_bilingual: '硬压双语 MP4',
    burn_source: '硬压原文 MP4'
  };

  var OUTPUT_MODE_LABELS = { subtitles: '仅字幕文件', mux: '无损封装 MKV', burn_bilingual: '硬压双语 MP4', burn_zh: '硬压译文 MP4', burn_source: '硬压原文 MP4' };
  var TARGET_FALLBACK = { 'zh-Hans': '简体中文', 'zh-Hant': '繁體中文', en: 'English', ja: '日本語', ko: '한국어', es: 'Español', fr: 'Français', de: 'Deutsch', ru: 'Русский' };

  var state = {
    status: null,
    jobs: [],
    drafts: [],
    settings: { language: 'auto', model: '', subtitle_mode: 'auto', online_subtitle_search: true, translate: true, ollama_model: '', glossary: '', target_language: 'zh-Hans', output_mode: 'subtitles' },
    modelPullSeen: null,
    logsOpen: new Set(),
    previewsOpen: new Set(),
    postBusy: new Set(),
    startBusy: false,
    pickBusy: false,
    connectionLost: false,
    lastJobsRaw: '',
    statusSeq: 0,
    historyOpen: false,
    historyOpenId: null,
    historyQuery: ''
  };
  var polling = false;

  /* ---------------- small helpers ---------------- */
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function pad2(n) { return n < 10 ? '0' + n : String(n); }
  function basename(path) {
    var parts = String(path || '').split(/[\\/]+/);
    return parts[parts.length - 1] || String(path || '');
  }
  function fmtClock(seconds) {
    var sec = Math.max(0, Math.floor(Number(seconds) || 0));
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec % 60;
    return h > 0 ? h + ':' + pad2(m) + ':' + pad2(s) : pad2(m) + ':' + pad2(s);
  }
  function fmtSeconds(seconds) {
    var n = Number(seconds) || 0;
    if (n < 60) return (n < 10 ? n.toFixed(1) : String(Math.round(n))) + ' 秒';
    return Math.floor(n / 60) + ' 分 ' + Math.round(n % 60) + ' 秒';
  }
  function modelLabel(m) {
    if (!m) return '';
    if (/large-v3/i.test(m.id || '')) return 'Large v3 · 最高精度';
    return m.label || m.id || '';
  }
  function icon(name) {
    return '<svg width="14" height="14" aria-hidden="true"><use href="#i-' + name + '"></use></svg>';
  }
  function storageGet(key, fallback) {
    try { var raw = window.localStorage.getItem(key); return raw ? JSON.parse(raw) : fallback; }
    catch (_e) { return fallback; }
  }
  function storageSet(key, value) {
    try { window.localStorage.setItem(key, JSON.stringify(value)); } catch (_e) { /* private mode */ }
  }
  function findJob(id) {
    for (var i = 0; i < state.jobs.length; i++) if (state.jobs[i].id === id) return state.jobs[i];
    return null;
  }

  /* ---------------- local persistence ---------------- */
  function loadPersisted() {
    var savedSettings = storageGet(KEYS.settings, null);
    if (savedSettings && typeof savedSettings === 'object') {
      if (typeof savedSettings.language === 'string') state.settings.language = savedSettings.language;
      if (typeof savedSettings.model === 'string') state.settings.model = savedSettings.model;
      if (typeof savedSettings.translate === 'boolean') state.settings.translate = savedSettings.translate;
      if (typeof savedSettings.ollama_model === 'string') state.settings.ollama_model = savedSettings.ollama_model;
      if (typeof savedSettings.glossary === 'string') state.settings.glossary = savedSettings.glossary;
      if (savedSettings.subtitle_mode === 'auto' || savedSettings.subtitle_mode === 'local') state.settings.subtitle_mode = savedSettings.subtitle_mode;
      if (typeof savedSettings.online_subtitle_search === 'boolean') state.settings.online_subtitle_search = savedSettings.online_subtitle_search;
      if (typeof savedSettings.target_language === 'string' && savedSettings.target_language) state.settings.target_language = savedSettings.target_language;
      if (savedSettings.output_mode in OUTPUT_MODE_LABELS) state.settings.output_mode = savedSettings.output_mode;
    }
    // v1.2: the old off-the-shelf model is too weak; let the refreshed status pick the new default.
    if (state.settings.ollama_model === 'qwen2.5vl:7b') state.settings.ollama_model = '';
    var savedDrafts = storageGet(KEYS.drafts, []);
    if (Array.isArray(savedDrafts)) {
      savedDrafts.forEach(function (entry) {
        if (!entry || typeof entry.path !== 'string' || !entry.path) return;
        state.drafts.push({
          path: entry.path,
          audioIndex: Number.isInteger(entry.audioIndex) ? entry.audioIndex : null,
          loading: true, error: '', probe: null,
          manualSubtitle: typeof entry.manualSubtitle === 'string' ? entry.manualSubtitle : '',
          batchId: typeof entry.batchId === 'string' ? entry.batchId : '',
          batchLabel: typeof entry.batchLabel === 'string' ? entry.batchLabel : ''
        });
      });
    }
  }
  function saveDrafts() {
    storageSet(KEYS.drafts, state.drafts.map(function (d) {
      return { path: d.path, audioIndex: Number.isInteger(d.audioIndex) ? d.audioIndex : null, manualSubtitle: d.manualSubtitle || '', batchId: d.batchId || '', batchLabel: d.batchLabel || '' };
    }));
  }
  function readSettingsFromForm() {
    var langEl = $('#setLanguage');
    var modelEl = $('#setModel');
    if (langEl && langEl.value) state.settings.language = langEl.value;
    if (modelEl && modelEl.value) state.settings.model = modelEl.value;
    state.settings.translate = $('#setTranslate').checked;
    state.settings.subtitle_mode = ($('#setPreferFansub') && !$('#setPreferFansub').checked) ? 'local' : 'auto';
    state.settings.online_subtitle_search = $('#setOnlineSearch') ? $('#setOnlineSearch').checked : true;
    state.settings.ollama_model = $('#setOllamaModel').value.trim();
    state.settings.glossary = $('#setGlossary').value;
    if ($('#setTargetLanguage') && $('#setTargetLanguage').value) state.settings.target_language = $('#setTargetLanguage').value;
    if ($('#setOutputMode') && $('#setOutputMode').value) state.settings.output_mode = $('#setOutputMode').value;
    storageSet(KEYS.settings, state.settings);
  }

  /* ---------------- HTTP ---------------- */
  async function api(url, options) {
    options = options || {};
    var init = { method: options.method || 'GET', headers: { 'Accept': 'application/json' } };
    if (options.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body);
    }
    var res;
    try { res = await fetch(url, init); }
    catch (_e) { throw new Error('无法连接本机字幕服务。请确认字幕工坊的启动窗口仍在运行。'); }
    var data = null;
    try { data = await res.json(); } catch (_e) { data = null; }
    if (!res.ok || !data || data.ok === false) {
      var message = data && data.error ? data.error : '请求失败（HTTP ' + res.status + '）';
      throw new Error(message);
    }
    return data;
  }

  /* ---------------- toast ---------------- */
  function toast(message, kind, duration) {
    var stack = $('#toastStack');
    if (!stack) return;
    while (stack.children.length >= 4) stack.removeChild(stack.firstElementChild);
    var box = document.createElement('div');
    box.className = 'toast ' + (kind || 'info');
    box.textContent = message;
    box.title = '点击关闭';
    var timer = null;
    function dismiss() {
      if (timer) { clearTimeout(timer); timer = null; }
      box.classList.add('out');
      setTimeout(function () { if (box.parentNode) box.parentNode.removeChild(box); }, 230);
    }
    box.addEventListener('click', dismiss);
    stack.appendChild(box);
    timer = setTimeout(dismiss, duration || 4800);
  }

  /* ---------------- status strip + option lists ---------------- */
  function statusChip(cls, html, title) {
    return '<span class="chip ' + cls + '" title="' + esc(title) + '"><i class="led"></i>' + html + '</span>';
  }
  function renderStatusStrip(s) {
    var chips = [];
    var g = (s && s.gpu) || {};
    if (g.cuda) {
      var gpuName = String(g.name || 'CUDA GPU').replace(/^NVIDIA\s+/i, '').replace(/^GeForce\s+/i, '');
      var vram = g.vram_total ? (Math.round(g.vram_total / 1024) + ' GB') : '';
      chips.push(statusChip('chip-ok', '<b>GPU</b> ' + esc(gpuName),
        'CUDA 可用 · ' + (g.name || '') + (vram ? ' · 显存 ' + vram : '') + (g.driver ? ' · 驱动 ' + g.driver : '')));
    } else {
      chips.push(statusChip('chip-warn', '<b>CPU</b> 模式',
        '未检测到可用的 CUDA GPU；Whisper 会用 CPU 识别，速度较慢。' + (g.error ? ' ' + g.error : '')));
    }
    var models = Array.isArray(s && s.models) ? s.models : [];
    if (models.length) {
      var firstModel = modelLabel(models[0]).split(' · ')[0] || models[0].id;
      if (models.length > 1) firstModel += ' 等 ' + models.length + ' 个';
      var modelTitle = models.map(function (m) {
        return modelLabel(m) + '（' + m.id + (m.size_gb ? '，' + m.size_gb + ' GB' : '') + '）';
      }).join(' · ');
      chips.push(statusChip('chip-ok', '<b>Whisper</b> ' + esc(firstModel), '本地识别模型：' + modelTitle));
    } else {
      chips.push(statusChip('chip-bad', '<b>Whisper</b> 模型缺失', '本地没有找到 Whisper 模型。请查看 README 的模型下载说明。'));
    }
    var o = (s && s.ollama) || {};
    var names = Array.isArray(o.models) ? o.models : [];
    if (o.running && names.length) {
      chips.push(statusChip('chip-ok', '<b>Ollama</b> 在线', '本机 Ollama 在线（' + (o.host || '') + '）· 已安装模型：' + names.join('、')));
    } else if (o.running) {
      chips.push(statusChip('chip-warn', '<b>Ollama</b> 无模型', 'Ollama 在线，但还没有安装模型。请运行：ollama pull ' + (o.default_model || 'qwen3.8:27b')));
    } else {
      chips.push(statusChip('chip-bad', '<b>Ollama</b> 未连接', '未检测到本机 Ollama 服务' + (o.error ? '：' + o.error : '') + '。请启动 Ollama 后点刷新。'));
    }
    if (s && s.ffmpeg && s.ffmpeg.ok === false) {
      chips.push(statusChip('chip-bad', '<b>FFmpeg</b> 缺失', '未检测到 FFmpeg / FFprobe。请安装 FFmpeg 并加入 PATH。'));
    }
    $('#statusStrip').innerHTML = chips.join('');
  }
  function renderStatusUnavailable(detail) {
    $('#statusStrip').innerHTML = statusChip('chip-bad', '<b>本机服务</b> 未连接', detail || '无法读取运行状态');
  }
  function ollamaHasModel(inputName, names) {
    if (!inputName) return false;
    if (names.indexOf(inputName) >= 0) return true;
    if (names.indexOf(inputName + ':latest') >= 0) return true;
    if (/:latest$/.test(inputName) && names.indexOf(inputName.slice(0, -7)) >= 0) return true;
    return false;
  }
  function updateOllamaHint() {
    var hint = $('#ollamaModelHint');
    if (!hint) return;
    var s = state.status;
    if (!s) { hint.textContent = '调用本机 Ollama · 译文不会上传云端'; return; }
    var o = s.ollama || {};
    var names = Array.isArray(o.models) ? o.models : [];
    var input = $('#setOllamaModel').value.trim();
    if (!o.running) { hint.textContent = '未检测到本机 Ollama。请先启动 Ollama，再点右上角刷新。'; return; }
    if (!names.length) {
      hint.textContent = 'Ollama 在线，但还没有模型。请运行：ollama pull ' + (input || o.default_model || 'qwen3.8:27b');
      return;
    }
    if (ollamaHasModel(input, names)) { hint.textContent = '已在本机找到该模型 · 调用时不会上传云端。'; return; }
    var shown = names.slice(0, 3).join('、') + (names.length > 3 ? ' 等' : '');
    hint.textContent = '当前在线模型：' + shown + '。可从输入框提示中选择。';
  }
  function updateTranslateUI() {
    var on = $('#setTranslate').checked;
    $('#setOllamaModel').disabled = !on;
    $('#translateCard').classList.toggle('is-off', !on);
    if (on) updateOllamaHint();
    else $('#ollamaModelHint').textContent = '已关闭 AI 翻译：本次仅生成原文字幕。';
  }
  function updateSubtitleModeUI() {
    var box = $('#setPreferFansub');
    var prefer = !box || box.checked;
    var policy = $('#subtitlePolicy');
    if (policy) policy.classList.toggle('is-off', !prefer);
    var hint = $('#fansubPolicyHint');
    var onlineBox = $('#setOnlineSearch');
    var onlineOn = !onlineBox || onlineBox.checked;
    if (onlineBox) onlineBox.disabled = !prefer;
    if (hint) hint.textContent = !prefer ? '当前：不查找现成字幕，直接使用本地 Whisper + Ollama' : (onlineOn ? '当前：先查射手网(伪) Assrt 在线首选源，再查本机字幕库；缺失时本地 AI 兜底' : '当前：只查本机字幕库与内封字幕；缺失时本地 AI 兜底');
    updateTargetLanguageUI();
  }
  function targetLabel(value) {
    if (!value) value = 'zh-Hans';
    var ts = (state.status && Array.isArray(state.status.target_languages)) ? state.status.target_languages : [];
    for (var i = 0; i < ts.length; i++) if (ts[i].value === value) return ts[i].label || value;
    return TARGET_FALLBACK[value] || value;
  }
  function populateTargetLanguages(s) {
    var sel = $('#setTargetLanguage');
    if (!sel) return;
    var ts = Array.isArray(s.target_languages) ? s.target_languages : [];
    if (ts.length) {
      sel.innerHTML = ts.map(function (t) { return '<option value="' + esc(t.value) + '">' + esc(t.label) + '</option>'; }).join('');
      if (!ts.some(function (t) { return t.value === state.settings.target_language; })) state.settings.target_language = 'zh-Hans';
      sel.value = state.settings.target_language;
    }
    updateTargetLanguageUI();
  }
  function updateTargetLanguageUI() {
    var hint = $('#targetLanguageHint');
    if (!hint) return;
    var value = state.settings.target_language || 'zh-Hans';
    var label = targetLabel(value);
    var prefer = $('#setPreferFansub') ? $('#setPreferFansub').checked : true;
    if (value !== 'zh-Hans') hint.textContent = '目标语言：' + label + '。会跳过中文字幕组译文，使用本地 Whisper + Ollama 翻译成' + label + '。';
    else if (!prefer) hint.textContent = '目标语言：简体中文。已关闭字幕组优先，使用本地 Whisper + Ollama 识别翻译。';
    else hint.textContent = '目标语言：简体中文。优先套用中文字幕组译文（在线首选源 / 本机字幕库 / 内封）；没有可用译文时才本地翻译。';
    var chips = $('#deliverChips');
    if (chips) {
      var mode = state.settings.output_mode || 'subtitles';
      var onlineChip = (prefer && $('#setOnlineSearch') && $('#setOnlineSearch').checked) ? '<span>首选 · 射手网(伪) Assrt</span>' : '';
      chips.innerHTML = '<span>' + esc(label) + ' SRT / ASS</span><span>双语对照</span><span>字幕来源说明</span>' + onlineChip + (mode !== 'subtitles' ? '<span>自动' + esc(OUTPUT_MODE_LABELS[mode] || '') + '</span>' : '');
    }
  }
  function syncModelPullState(s) {
    var pull = (s && s.model_pull) || { status: 'idle' };
    var prev = state.modelPullSeen;
    var st = pull.status || 'idle';
    if (prev && prev.status === 'running' && st === 'done') {
      var doneModel = pull.model || prev.model;
      if (doneModel) {
        state.settings.ollama_model = doneModel;
        var input = $('#setOllamaModel');
        if (input) input.value = doneModel;
        storageSet(KEYS.settings, state.settings);
        toast('模型 ' + doneModel + ' 下载完成，已设为翻译模型。', 'success', 5000);
      }
    }
    if (prev && prev.status === 'running' && st === 'error') {
      toast('模型下载失败：' + (pull.error || pull.message || '未知错误'), 'error', 8500);
    }
    state.modelPullSeen = { status: st, model: pull.model || '' };
  }
  function renderModelTiers() {
    var grid = $('#modelTierGrid');
    if (!grid) return;
    var s = state.status || {};
    var tiers = Array.isArray(s.model_tiers) ? s.model_tiers : [];
    var names = (s.ollama && Array.isArray(s.ollama.models)) ? s.ollama.models : [];
    var pull = s.model_pull || { status: 'idle' };
    var cur = state.settings.ollama_model || '';
    var recommended = Number(s.recommended_tier) || 0;
    var hint = $('#modelTierHint');
    if (hint) {
      var gpu = s.gpu || {};
      var vram = gpu.vram_total ? Math.round(gpu.vram_total / 1024) : 0;
      var rec = null;
      for (var i = 0; i < tiers.length; i++) if (Number(tiers[i].vram_gb) === recommended) rec = tiers[i];
      var txt = '';
      if (gpu.cuda && vram) txt = '本机显卡 ' + vram + ' GB 显存，推荐 ' + (rec ? rec.name : '—') + '。';
      else txt = '未检测到 NVIDIA 显卡，将使用 CPU 模式；翻译模型请按内存选择较小档位。';
      hint.textContent = txt + ' 已安装 ' + names.length + ' 个 Ollama 模型。';
      hint.title = names.join('\n');
    }
    if (!tiers.length) { grid.innerHTML = '<div class="tier-empty">未读取到显存档位，请点右上角刷新状态。</div>'; return; }
    var html = [];
    tiers.forEach(function (t) {
      var installed = ollamaHasModel(t.model, names);
      var current = installed && cur === t.model;
      var pulling = pull.status === 'running' && pull.model === t.model;
      var rec = recommended > 0 && Number(t.vram_gb) === recommended;
      var parts = String(t.name || '').split(' · ');
      var title = parts.length > 1 ? parts.slice(0, parts.length - 1).join(' · ') : String(t.name || '');
      var size = Number(t.size_gb);
      var pct = pulling ? Math.max(0, Math.min(100, Number(pull.percent) || 0)) : 0;
      html.push('<div class="tier-card' + (current ? ' is-current' : '') + (rec ? ' is-rec' : '') + (pulling ? ' is-pulling' : '') + '">');
      html.push('<div class="tier-top"><span class="tier-vram">' + esc(String(t.vram_gb)) + '<small> GB</small></span>' + (rec ? '<span class="tier-badge">本机推荐</span>' : '') + '</div>');
      html.push('<strong class="tier-name">' + esc(title) + '</strong><span class="tier-model">' + esc(t.model) + '</span>');
      html.push('<small class="tier-note">' + esc(t.note || '') + '</small>');
      if (pulling) {
        html.push('<div class="tier-progress"><div class="tier-progress-fill" style="width:' + pct + '%"></div></div>');
        html.push('<div class="tier-detail">' + esc(pull.message || '正在下载模型…') + '</div>');
        html.push('<button type="button" class="tier-btn" disabled>下载中 ' + pct + '%</button>');
      } else if (installed) {
        html.push('<button type="button" class="tier-btn' + (current ? ' current' : '') + '" data-action="use-tier-model" data-model="' + esc(t.model) + '"' + (current ? ' disabled' : '') + '>' + (current ? '当前使用中' : '使用此模型') + '</button>');
      } else {
        html.push('<button type="button" class="tier-btn" data-action="pull-tier-model" data-model="' + esc(t.model) + '">' + icon('download') + '下载 · ' + esc(isFinite(size) && size > 0 ? String(size) : '?') + ' GB</button>');
      }
      html.push('</div>');
    });
    grid.innerHTML = html.join('');
  }
  async function pullModel(model, button) {
    model = String(model || '').trim();
    if (!model) { toast('请先填写要下载的 Ollama 模型名。', 'info', 3200); return; }
    if (button) button.disabled = true;
    try {
      await api('/api/models/pull', { method: 'POST', body: { model: model } });
      toast('已开始下载模型 ' + model + '。下载完成后会自动切换为翻译模型。', 'info', 5000);
      await fetchStatus(true, true);
      if (button && button.isConnected && (!state.status || !state.status.model_pull || state.status.model_pull.status !== 'running')) button.disabled = false;
    } catch (e) {
      toast('无法开始下载模型：' + e.message, 'error', 9000);
      if (button) button.disabled = false;
    }
  }
  function useTierModel(model) {
    state.settings.ollama_model = model;
    var input = $('#setOllamaModel');
    if (input) input.value = model;
    storageSet(KEYS.settings, state.settings);
    updateOllamaHint();
    renderModelTiers();
    toast('已切换翻译模型为 ' + model + '。', 'success', 3000);
  }
  async function pullTypedModel(button) {
    var input = $('#setOllamaModel');
    var model = (input.value || '').trim();
    if (!model) { toast('请先在“本机 Ollama 翻译模型”输入框里填写模型名。', 'info', 3500); input.focus(); return; }
    var names = (state.status && state.status.ollama && Array.isArray(state.status.ollama.models)) ? state.status.ollama.models : [];
    if (ollamaHasModel(model, names)) {
      state.settings.ollama_model = model;
      storageSet(KEYS.settings, state.settings);
      updateOllamaHint();
      renderModelTiers();
      toast('该模型已在本机，已选用 ' + model + '。', 'success', 3000);
      return;
    }
    await pullModel(model, button);
  }
  function populateStatusOptions(s) {
    var langSel = $('#setLanguage');
    var langs = Array.isArray(s.languages) ? s.languages : [];
    if (langs.length) {
      langSel.innerHTML = langs.map(function (l) {
        return '<option value="' + esc(l.value) + '">' + esc(l.label) + '</option>';
      }).join('');
      var langOk = langs.some(function (l) { return l.value === state.settings.language; });
      if (!langOk) state.settings.language = 'auto';
      if (!langs.some(function (l) { return l.value === state.settings.language; })) state.settings.language = langs[0].value;
      langSel.value = state.settings.language;
    }
    var modelSel = $('#setModel');
    var models = Array.isArray(s.models) ? s.models : [];
    if (models.length) {
      modelSel.disabled = false;
      modelSel.innerHTML = models.map(function (m) {
        var label = modelLabel(m);
        if (m.size_gb) label += ' · ' + m.size_gb + ' GB';
        return '<option value="' + esc(m.id) + '">' + esc(label) + '</option>';
      }).join('');
      if (!models.some(function (m) { return m.id === state.settings.model; })) state.settings.model = models[0].id;
      modelSel.value = state.settings.model;
    } else {
      modelSel.innerHTML = '<option value="">未找到本地 Whisper 模型</option>';
      modelSel.disabled = true;
      modelSel.value = '';
      state.settings.model = '';
    }
    var names = (s.ollama && Array.isArray(s.ollama.models)) ? s.ollama.models : [];
    $('#ollamaModels').innerHTML = names.map(function (n) {
      return '<option value="' + esc(n) + '"></option>';
    }).join('');
    if (!state.settings.ollama_model || !state.settings.ollama_model.trim()) {
      state.settings.ollama_model = (s.ollama && s.ollama.default_model) || names[0] || 'qwen3.8:27b';
    }
    $('#setOllamaModel').value = state.settings.ollama_model;
    updateTranslateUI();
    populateTargetLanguages(s);
    renderModelTiers();
    storageSet(KEYS.settings, state.settings);
  }
  async function fetchStatus(force, silent) {
    var seq = ++state.statusSeq;
    try {
      var s = await api('/api/status' + (force ? '?force=1' : ''));
      if (seq !== state.statusSeq) return false;
      state.status = s;
      syncModelPullState(s);
      populateStatusOptions(s);
      renderStatusStrip(s);
      return true;
    } catch (e) {
      if (seq === state.statusSeq) renderStatusUnavailable(e.message);
      if (!silent) toast('刷新运行状态失败：' + e.message, 'error', 6000);
      return false;
    }
  }

  /* ---------------- draft film list ---------------- */
  function updateStartState() {
    var btn = $('#startBtn');
    var label = $('#startLabel');
    if (!btn || !label) return;
    btn.disabled = state.startBusy || state.drafts.length === 0;
    label.textContent = state.startBusy ? '正在提交任务…' : '开始生成字幕';
    btn.title = state.drafts.length === 0 ? '请先在片单中添加一部影片' : '';
  }
  function renderDrafts() {
    var draftList = $('#draftList');
    $('#draftCount').textContent = state.drafts.length + ' 部待处理';
    $('#emptyDrafts').hidden = state.drafts.length > 0;
    if (!state.drafts.length) {
      draftList.innerHTML = '';
      updateStartState();
      return;
    }
    var html = [];
    state.drafts.forEach(function (d, index) {
      var name = basename(d.path);
      html.push('<article class="draft">');
      html.push('<span class="draft-num">' + pad2(index + 1) + '</span>');
      html.push('<div class="draft-body">');
      html.push('<strong class="draft-name" title="' + esc(d.path) + '">' + esc(name) + '</strong>');
      if (d.batchLabel) html.push('<div class="draft-batch">' + icon('layers') + '同批字幕组 · ' + esc(d.batchLabel) + '</div>');
      if (d.loading) {
        html.push('<div class="draft-loading"><span class="spinner"></span>正在读取视频信息…</div>');
      } else if (d.error) {
        html.push('<div class="draft-error"><span>' + esc(d.error) + '</span><button type="button" class="text-btn" data-action="retry-draft" data-index="' + index + '">重试</button></div>');
      } else if (d.probe) {
        var p = d.probe;
        var v = p.video || {};
        html.push('<div class="draft-meta"><span>时长 ' + fmtClock(p.duration) + '</span><i></i><span>' + esc(p.size_label || '') + '</span><i></i><span>' + esc((v.width || '?') + '×' + (v.height || '?')) + '</span><i></i><span>' + esc(String(p.format || '').toUpperCase()) + '</span></div>');
        var audios = Array.isArray(p.audios) ? p.audios : [];
        html.push('<div class="draft-audio"><label for="draft-audio-' + index + '">音轨</label><select id="draft-audio-' + index + '" data-action="draft-audio" data-index="' + index + '">');
        audios.forEach(function (a) {
          html.push('<option value="' + esc(a.index) + '"' + (a.index === d.audioIndex ? ' selected' : '') + '>' + esc(a.label || ('音轨 ' + a.index)) + '</option>');
        });
        html.push('</select></div>');
      }
      html.push('<div class="draft-subrow"><button type="button" class="text-btn draft-sub-btn" data-action="attach-subtitle" data-index="' + index + '">' + icon('plus') + (d.manualSubtitle ? '更换已选字幕' : '添加已有字幕并自动校正') + '</button>');
      if (d.manualSubtitle) html.push('<span class="draft-subfile" title="' + esc(d.manualSubtitle) + '">' + esc(basename(d.manualSubtitle)) + '<button type="button" class="text-btn draft-subclear" data-action="clear-subtitle" data-index="' + index + '" aria-label="移除已选字幕">×</button></span>');
      html.push('</div>');
      html.push('</div>');
      html.push('<button type="button" class="round-btn draft-remove" data-action="remove-draft" data-index="' + index + '" title="从片单移除" aria-label="移除 ' + esc(name) + '">' + icon('close') + '</button>');
      html.push('</article>');
    });
    draftList.innerHTML = html.join('');
    updateStartState();
  }
  async function probeDraft(d) {
    try {
      var data = await api('/api/probe', { method: 'POST', body: { path: d.path } });
      if (state.drafts.indexOf(d) < 0) return;
      var p = data.probe;
      if (!p || !Array.isArray(p.audios) || !p.audios.length) throw new Error('该文件没有可用的音轨。');
      d.probe = p;
      if (!p.audios.some(function (a) { return a.index === d.audioIndex; })) {
        d.audioIndex = Number.isInteger(p.default_audio) ? p.default_audio : p.audios[0].index;
      }
      d.loading = false;
      d.error = '';
    } catch (e) {
      if (state.drafts.indexOf(d) < 0) return;
      d.loading = false;
      d.error = e.message;
    }
    saveDrafts();
    renderDrafts();
  }
  function newBatchId() { return 'b' + Date.now().toString(36) + Math.floor(Math.random() * 1000000).toString(36); }
  function addDraftPaths(paths, batch) {
    var added = 0;
    var duplicates = 0;
    (paths || []).forEach(function (raw) {
      var path = String(raw == null ? '' : raw).trim();
      if (path.length > 1 && path[0] === '"' && path[path.length - 1] === '"') path = path.slice(1, -1).trim();
      if (!path) return;
      var already = state.drafts.some(function (d) { return d.path.toLowerCase() === path.toLowerCase(); });
      if (already) { duplicates++; return; }
      var d = { path: path, audioIndex: null, loading: true, error: '', probe: null, manualSubtitle: '', batchId: batch && batch.batchId ? batch.batchId : '', batchLabel: batch && batch.batchLabel ? batch.batchLabel : '' };
      state.drafts.push(d);
      added++;
      probeDraft(d);
    });
    if (added) {
      saveDrafts();
      renderDrafts();
      if (added > 1) toast('已添加 ' + added + ' 部影片，正在读取视频信息。', 'success', 3200);
    } else if (duplicates) {
      toast('这个文件已经在片单里了。', 'info', 2800);
    }
  }
  function addScannedFolder(data) {
    var videos = Array.isArray(data.videos) ? data.videos : [];
    if (!videos.length) { toast('这个文件夹顶层没有找到视频。请选择包含影视文件的文件夹（不会递归扫描子文件夹）。', 'info', 5200); return; }
    var folder = data.folder || '';
    var batch = { batchId: newBatchId(), batchLabel: basename(folder) + ' · ' + videos.length + ' 集' };
    addDraftPaths(videos.map(function (v) { return v.path; }), batch);
    var skipped = Array.isArray(data.skipped_dirs) ? data.skipped_dirs : [];
    if (skipped.length) toast('已跳过子文件夹（不递归扫描）：' + skipped.slice(0, 4).join('、') + (skipped.length > 4 ? ' 等' : ''), 'info', 4200);
  }
  async function addPathFromInput() {
    var input = $('#pathInput');
    var raw = input.value.trim();
    if (!raw) { toast('请先粘贴视频或剧集文件夹的完整路径。', 'info', 2800); input.focus(); return; }
    var candidate = raw;
    if (candidate.length > 1 && candidate[0] === '"' && candidate[candidate.length - 1] === '"') candidate = candidate.slice(1, -1).trim();
    if (!candidate) return;
    if (/\.(mp4|mkv|mov|avi|webm|m4v|ts|m2ts|flv|wmv)$/i.test(candidate)) { addDraftPaths([candidate]); input.value = ''; return; }
    try {
      var data = await api('/api/scan-folder', { method: 'POST', body: { path: candidate } });
      addScannedFolder(data);
      input.value = '';
    } catch (e) { toast(e.message, 'error', 6500); }
  }
  async function pickFolder() {
    if (state.pickBusy) return;
    state.pickBusy = true;
    var btn = $('#pickFolderBtn');
    var original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span>请选择剧集文件夹…';
    try {
      var data = await api('/api/pick-folder', { method: 'POST', body: {} });
      if (data.path) {
        var scanned = await api('/api/scan-folder', { method: 'POST', body: { path: data.path } });
        addScannedFolder(scanned);
      }
    } catch (e) { toast(e.message, 'error', 7000); }
    finally { state.pickBusy = false; btn.disabled = false; btn.innerHTML = original; }
  }
  async function attachSubtitle(index) {
    var d = state.drafts[index];
    if (!d) return;
    try {
      var data = await api('/api/pick-subtitle', { method: 'POST', body: {} });
      if (data.path) {
        d.manualSubtitle = data.path;
        saveDrafts(); renderDrafts();
        toast('已为 ' + basename(d.path) + ' 指定字幕：' + basename(data.path) + '。生成时会自动校正时间轴并优先套用。', 'success', 4800);
      }
    } catch (e) { toast('无法选择字幕文件：' + e.message, 'error', 7500); }
  }
  function clearSubtitle(index) {
    var d = state.drafts[index];
    if (!d) return;
    d.manualSubtitle = '';
    saveDrafts(); renderDrafts();
    toast('已移除指定的字幕文件。', 'info', 2600);
  }
  async function pickVideos() {
    if (state.pickBusy) return;
    state.pickBusy = true;
    var btn = $('#pickBtn');
    var original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span>请在选择窗口中选择…';
    try {
      var data = await api('/api/pick-videos', { method: 'POST', body: {} });
      var paths = Array.isArray(data.paths) ? data.paths : [];
      if (paths.length) addDraftPaths(paths);
    } catch (e) {
      toast(e.message, 'error', 7000);
    } finally {
      state.pickBusy = false;
      btn.disabled = false;
      btn.innerHTML = original;
    }
  }

  /* ---------------- job cards ---------------- */
  async function pollJobs() {
    if (polling) return;
    polling = true;
    try {
      var data = await api('/api/jobs');
      if (state.connectionLost) {
        state.connectionLost = false;
        toast('已重新连接本机字幕服务。', 'success', 2600);
        fetchStatus(false, true);
      }
      var jobs = Array.isArray(data.jobs) ? data.jobs : [];
      var raw = JSON.stringify(jobs);
      if (raw !== state.lastJobsRaw) {
        state.lastJobsRaw = raw;
        state.jobs = jobs;
        renderJobs();
      }
      if (state.status && state.status.model_pull && state.status.model_pull.status === 'running') fetchStatus(false, true);
    } catch (e) {
      if (!state.connectionLost) {
        state.connectionLost = true;
        toast('与字幕服务的连接中断：' + e.message, 'error', 7000);
      }
    } finally {
      polling = false;
    }
  }
  function statusText(j) {
    if (j.status === 'running') return (j.stage_label && j.stage_label.indexOf('取消') >= 0) ? '正在取消' : '生成中';
    if (j.status === 'done') return '已完成';
    if (j.status === 'error') return '失败';
    if (j.status === 'cancelled') return '已取消';
    return '排队中';
  }
  function jobHasActiveWork(j) {
    if (j.status === 'queued' || j.status === 'running') return true;
    var ex = j.extras || {};
    return Object.keys(ex).some(function (k) { return ex[k] && (ex[k].status === 'queued' || ex[k].status === 'running'); });
  }
  function updateDocumentTitle() {
    var active = 0;
    state.jobs.forEach(function (j) { if (jobHasActiveWork(j)) active++; });
    document.title = active ? '（' + active + '）字幕工坊 · CINESUB STUDIO' : '字幕工坊 · CINESUB STUDIO';
  }
  function jobDisplayRecency(j) {
    var t = Date.parse(j.finished_at || j.updated_at || j.created_at || '');
    return isFinite(t) ? t : 0;
  }
  function splitJobsForDisplay() {
    var active = [];
    var terminal = [];
    state.jobs.forEach(function (j) {
      if (jobHasActiveWork(j)) active.push(j);
      else terminal.push(j);
    });
    terminal.sort(function (a, b) {
      return (jobDisplayRecency(b) - jobDisplayRecency(a)) || (state.jobs.indexOf(a) - state.jobs.indexOf(b));
    });
    var current = active.slice();
    if (terminal.length) current.push(terminal[0]);
    var currentIds = new Set(current.map(function (j) { return j.id; }));
    var history = state.jobs.filter(function (j) { return !currentIds.has(j.id); });
    history.sort(function (a, b) {
      return (jobDisplayRecency(b) - jobDisplayRecency(a)) || (state.jobs.indexOf(a) - state.jobs.indexOf(b));
    });
    return { current: current, latest: terminal[0] || null, history: history };
  }
  function fmtHistoryDate(value) {
    var d = new Date(value);
    if (isNaN(d.getTime())) return '';
    return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  function jobSourceSummary(j) {
    if (j.subtitle_source === 'fansub') return j.subtitle_credit || j.fansub_label || (j.fansub_manual ? '手动字幕' : '字幕组译文');
    if (j.subtitle_source === 'local_ai') return j.subtitle_credit || '本地 AI';
    if (j.status === 'error') return '处理失败';
    if (j.status === 'cancelled') return '已取消';
    return j.subtitle_credit || statusText(j);
  }
  function historyHaystack(j) {
    var bits = [];
    function add(v) {
      if (Array.isArray(v)) { if (v.length) bits.push(v.join(' ')); }
      else if (v !== null && v !== undefined && v !== '') bits.push(String(v));
    }
    add(j.filename); add(j.path); add(j.batch_label); add(j.subtitle_credit); add(j.fansub_label);
    add(j.source_note); add(j.subtitle_source_detail); add(j.detected_language_label); add(j.detected_language);
    add(statusText(j)); add(j.error); add(j.output_dir); add(j.subtitle_source);
    add(targetLabel((j.settings && j.settings.target_language) || 'zh-Hans'));
    if (j.settings) { add(j.settings.language); add(j.settings.model); add(j.settings.ollama_model); add(j.settings.glossary); }
    var cues = Array.isArray(j.cues) ? j.cues : [];
    for (var i = 0; i < cues.length; i++) {
      var c = cues[i] || {};
      if (c.text) bits.push(c.text);
      if (c.zh) bits.push(c.zh);
    }
    var extras = j.extras || {};
    Object.keys(extras).forEach(function (k) {
      var ex = extras[k];
      if (!ex) return;
      add(ex.message); add(ex.output); add(ex.error); add(ex.filename);
    });
    return bits.join('\n').toLowerCase();
  }
  function renderHistoryList(history) {
    var list = $('#historyList');
    if (!list) return;
    var query = String(state.historyQuery || '').trim();
    var words = query.toLowerCase().split(/\s+/).filter(Boolean);
    var matched = history;
    if (words.length) {
      matched = history.filter(function (j) {
        var hay = historyHaystack(j);
        for (var i = 0; i < words.length; i++) if (hay.indexOf(words[i]) < 0) return false;
        return true;
      });
    }
    var result = $('#historyResult');
    if (result) result.textContent = words.length ? ('找到 ' + matched.length + ' / ' + history.length + ' 条往期记录') : ('共 ' + history.length + ' 条 · 按完成时间从新到旧');
    var clearBtn = $('#historyClear');
    if (clearBtn) clearBtn.hidden = !query;
    if (!matched.length) {
      list.innerHTML = '<div class="history-empty"><strong>没有找到匹配的往期记录</strong><span>试试片名的一部分、字幕组名称、语言，或字幕里的某个词。</span></div>';
      return;
    }
    var html = [];
    matched.forEach(function (j) {
      var st = STATUSES.indexOf(j.status) >= 0 ? j.status : 'queued';
      var idx = state.jobs.indexOf(j);
      var open = state.historyOpenId === j.id;
      var time = j.finished_at || j.updated_at || j.created_at || '';
      var dateText = fmtHistoryDate(time);
      var source = jobSourceSummary(j);
      var cueCount = Number(j.cue_count) || (Array.isArray(j.cues) ? j.cues.length : 0);
      html.push('<div class="history-entry' + (open ? ' is-open' : '') + '">');
      html.push('<button type="button" class="history-row" data-action="toggle-history-job" data-id="' + esc(j.id) + '" aria-expanded="' + (open ? 'true' : 'false') + '" aria-controls="history-detail-' + esc(j.id) + '">');
      html.push('<span class="history-pill ' + st + '">' + esc(statusText(j)) + '</span>');
      html.push('<span class="history-row-main"><span class="history-row-name">' + esc(j.filename || basename(j.path)) + '</span><span class="history-row-meta">');
      html.push('<span class="history-source" title="' + esc(source) + '">' + esc(source) + '</span>');
      if (cueCount) html.push('<span>' + cueCount + ' 条字幕</span>');
      if (dateText) html.push('<span>' + esc(dateText) + '</span>');
      html.push('</span></span><span class="history-row-tail">' + (open ? '收起' : '查看') + '<svg aria-hidden="true"><use href="#i-chevron"></use></svg></span></button>');
      if (open) html.push('<div class="history-detail" id="history-detail-' + esc(j.id) + '">' + jobHtml(j, idx) + '</div>');
      html.push('</div>');
    });
    list.innerHTML = html.join('');
  }
  function renderHistoryArea(history) {
    var panel = $('#historyPanel');
    if (!panel) return;
    var body = $('#historyBody');
    var toggle = $('#historyToggle');
    var count = $('#historyCount');
    var reveal = $('#historyReveal');
    var input = $('#historySearch');
    if (!history.length) {
      panel.hidden = true;
      body.hidden = true;
      state.historyOpenId = null;
      state.historyQuery = '';
      $('#historyList').innerHTML = '';
      if (input) input.value = '';
      return;
    }
    panel.hidden = false;
    count.textContent = String(history.length);
    toggle.setAttribute('aria-expanded', state.historyOpen ? 'true' : 'false');
    if (reveal) reveal.textContent = state.historyOpen ? '收起' : '展开';
    body.hidden = !state.historyOpen;
    if (input && input.value !== state.historyQuery) input.value = state.historyQuery;
    if (!state.historyOpen) return;
    renderHistoryList(history);
  }
  function cueHtml(c) {
    var src = String((c && c.text) || '').trim();
    var zh = String((c && c.zh) || '').trim();
    var hasZh = zh.length > 0;
    var parts = ['<div class="cue' + (hasZh ? '' : ' source-only') + '"><span class="cue-time">' + fmtClock(c && c.start) + '</span><div class="cue-text">'];
    if (src && (!hasZh || src !== zh)) parts.push('<div class="cue-src">' + esc(src) + '</div>');
    if (hasZh) parts.push('<div class="cue-zh">' + esc(zh) + '</div>');
    parts.push('</div></div>');
    return parts.join('');
  }
  function downloadsHtml(j) {
    var outputs = j.outputs || {};
    var available = FILE_DEFS.filter(function (d) { return outputs[d.key]; });
    if (!available.length) return '';
    var primary = outputs.zh_srt ? 'zh_srt' : (outputs.bilingual_srt ? 'bilingual_srt' : 'source_srt');
    var out = [];
    out.push('<div class="section-label"><span>字幕文件</span><i></i><small>' + (j.output_fallback ? '已改存至应用数据目录' : '已保存至「字幕工坊」文件夹') + '</small></div><div class="dl-grid">');
    available.forEach(function (d) {
      var cls = d.key === primary ? 'dl primary' : ((d.key === 'bilingual_srt' || d.key === 'bilingual_ass') ? 'dl accent' : 'dl');
      var displayName = String(d.name).replace('中文', targetLabel(j.settings && j.settings.target_language || 'zh-Hans'));
      out.push('<a class="' + cls + '" href="/api/jobs/' + encodeURIComponent(j.id) + '/file/' + encodeURIComponent(d.key) + '" download title="' + esc(outputs[d.key]) + '">' + icon('download') + esc(displayName) + ' <small>' + d.tag + '</small></a>');
    });
    out.push('</div>');
    out.push('<div class="bundle-row"><a class="dl bundle" href="/api/jobs/' + encodeURIComponent(j.id) + '/bundle.zip" download>' + icon('download') + '打包下载字幕 ZIP <small>全部字幕 + 来源说明</small></a></div>');
    return out.join('');
  }
  function extraProgressHtml(j, def, ex) {
    var pct = Math.max(0, Math.min(100, Number(ex.progress) || 0));
    return '<div class="extra-item running"><div class="extra-top"><span class="extra-title"><span class="spinner"></span>' + esc(EXTRA_LABELS[def.key]) + '</span><span class="extra-badge">' + pct + '%</span></div>' +
      '<div class="progress-track mini"><div class="progress-fill" style="width:' + pct + '%"></div></div>' +
      '<div class="extra-detail">' + esc(ex.detail || ex.stage_label || '处理中…') + ' <button type="button" class="text-btn" data-action="cancel-job" data-id="' + esc(j.id) + '">取消</button></div></div>';
  }
  function extraDoneHtml(j, def, ex) {
    var filename = basename(ex.output || '');
    return '<div class="extra-item success"><div class="extra-top"><span class="extra-title">' + icon('check') + esc(EXTRA_LABELS[def.key]) + '</span><span class="extra-badge">完成</span></div>' +
      '<div class="extra-file"><span class="extra-filename" title="' + esc(ex.output || '') + '">' + esc(filename) + '</span><a class="extra-link" href="/api/jobs/' + encodeURIComponent(j.id) + '/extra-file/' + encodeURIComponent(def.key) + '" download>' + icon('download') + '下载</a></div>' +
      (ex.message ? '<div class="extra-detail">' + esc(ex.message) + '</div>' : '') + '</div>';
  }
  function extraFailedHtml(j, def, ex) {
    var badge = ex.status === 'cancelled' ? '已取消' : '失败';
    return '<div class="extra-item failed"><div class="extra-top"><span class="extra-title">' + esc(EXTRA_LABELS[def.key]) + '</span><span class="extra-badge">' + badge + '</span></div>' +
      '<div class="extra-detail">' + esc(ex.error || ex.message || '此版本未能生成。') + '</div>' +
      '<div class="extra-actions"><button type="button" class="btn-soft" data-action="post" data-id="' + esc(j.id) + '" data-key="' + esc(def.key) + '">' + icon('refresh') + '重试</button></div></div>';
  }
  function extrasHtml(j) {
    var outs = j.outputs || {};
    var extras = j.extras || {};
    var defs = [];
    if (outs.zh_srt || outs.bilingual_srt || outs.source_srt) defs.push({ key: 'mux', iconName: 'layers' });
    if (outs.zh_ass) defs.push({ key: 'burn_zh', iconName: 'zap' });
    if (outs.bilingual_ass) defs.push({ key: 'burn_bilingual', iconName: 'zap' });
    if (outs.source_ass) defs.push({ key: 'burn_source', iconName: 'zap' });
    if (!defs.length) return '';
    var blocks = [];
    var actions = [];
    defs.forEach(function (def) {
      var ex = extras[def.key];
      if (!ex) { actions.push(def); return; }
      if (ex.status === 'queued' || ex.status === 'running') blocks.push(extraProgressHtml(j, def, ex));
      else if (ex.status === 'done') blocks.push(extraDoneHtml(j, def, ex));
      else blocks.push(extraFailedHtml(j, def, ex));
    });
    var out = [];
    if (blocks.length) out.push(blocks.join(''));
    if (actions.length) {
      out.push('<div class="embed-actions">');
      actions.forEach(function (def) {
        var busyKey = j.id + '::' + def.key;
        var busy = state.postBusy.has(busyKey);
        out.push('<button type="button" class="btn-soft" data-action="post" data-id="' + esc(j.id) + '" data-key="' + esc(def.key) + '"' + (busy ? ' disabled' : '') + '>' + icon(def.iconName) + esc(EXTRA_LABELS[def.key]) + '</button>');
      });
      out.push('</div>');
    }
    return out.join('');
  }
  function jobHtml(j, index) {
    var st = STATUSES.indexOf(j.status) >= 0 ? j.status : 'queued';
    var busy = st === 'queued' || st === 'running';
    var pct = st === 'done' ? 100 : Math.max(0, Math.min(100, Number(j.progress) || 0));
    var canResume = (st === 'error' || st === 'cancelled') && (Number(j.cue_count) || (Array.isArray(j.cues) ? j.cues.length : 0)) > 0;
    var h = [];
    h.push('<article class="job status-' + st + (busy ? ' is-active' : '') + '" data-job-id="' + esc(j.id) + '">');
    h.push('<div class="job-head"><span class="job-index">' + pad2(index + 1) + '</span><div class="job-heading">');
    h.push('<h3 class="job-name" title="' + esc(j.path) + '">' + esc(j.filename || basename(j.path)) + '</h3>');
    h.push('<p class="job-dir" title="' + esc(j.path) + '">' + esc((j.probe && j.probe.dir) || '') + '</p></div>');
    h.push('<span class="status-pill ' + st + '">' + esc(statusText(j)) + '</span></div>');
    h.push('<div class="job-progress"><div class="progress-meta"><div class="progress-copy"><span class="stage-label">' + esc(j.stage_label || statusText(j)) + '</span>');
    if (j.detail) h.push('<span class="stage-detail">' + esc(j.detail) + '</span>');
    h.push('</div><span class="percent">' + pct + '<small>%</small></span></div>');
    h.push('<div class="progress-track" role="progressbar" aria-label="字幕生成进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + pct + '"><div class="progress-fill" style="width:' + pct + '%"></div></div></div>');

    var stats = [];
    if (j.detected_language) stats.push('<span class="stat">语言 <b>' + esc(j.detected_language_label || j.detected_language) + '</b></span>');
    var cueCount = Number(j.cue_count) || (Array.isArray(j.cues) ? j.cues.length : 0);
    if (cueCount) stats.push('<span class="stat"><b>' + cueCount + '</b> 条字幕</span>');
    if (j.duration) stats.push('<span class="stat">片长 <b>' + fmtClock(j.duration) + '</b></span>');
    if (j.total_seconds) stats.push('<span class="stat">用时 <b>' + fmtSeconds(j.total_seconds) + '</b></span>');
    else if (j.asr_seconds) stats.push('<span class="stat">识别用时 <b>' + fmtSeconds(j.asr_seconds) + '</b></span>');
    if (j.subtitle_source === 'fansub') stats.push('<span class="stat">来源 <b>' + (j.fansub_manual ? '手动字幕' : '字幕组译文') + '</b></span>');
    else if (j.subtitle_source === 'local_ai') stats.push('<span class="stat">来源 <b>本地 AI</b></span>');
    if (stats.length) h.push('<div class="job-stats">' + stats.join('') + '</div>');

    var targetText = targetLabel(j.settings && j.settings.target_language || 'zh-Hans');
    if (st === 'done' && j.translated === false) {
      h.push('<div class="job-note">' + esc(j.translation_skipped_reason || ('未生成' + targetText + '翻译')) + ' · 本次仅输出原文字幕。</div>');
    }
    if (st === 'error' && j.error) {
      h.push('<div class="job-error"><strong>处理失败</strong>' + esc(j.error) + '</div>');
    }
    if (j.output_warning) h.push('<div class="job-note warn">' + esc(j.output_warning) + '</div>');
    if (st === 'done' && j.subtitle_source === 'fansub') {
      var creditText = j.subtitle_credit || j.fansub_label || '字幕组译文';
      var alignText = j.fansub_manual ? '手动添加字幕 · 已自动校正时间轴' : (j.fansub_aligned ? '已自动对齐时间轴' : '');
      h.push('<div class="job-note source-ok" title="' + esc(j.fansub_file || '') + '"><strong>字幕来源</strong> ' + esc(creditText) + (alignText ? ' · ' + esc(alignText) : '') + ' · 未调用语音识别 / 机器翻译</div>');
      if (j.source_note) h.push('<div class="source-note"><strong>来源备注</strong> ' + esc(j.source_note) + '</div>');
    } else if (st === 'done' && j.subtitle_source === 'local_ai') {
      h.push('<div class="job-note"><strong>字幕来源</strong> ' + esc(j.subtitle_credit || '本地 AI · Whisper + Ollama') + '。未找到可用的现成字幕组译文。</div>');
    }
    if (canResume) h.push('<div class="job-note">已保留 ' + cueCount + ' 条语音识别结果。可点“继续生成”从翻译和导出继续，无需重新识别。</div>');

    var logs = Array.isArray(j.logs) ? j.logs : [];
    if (logs.length) {
      var logsOpen = state.logsOpen.has(j.id);
      var lastLog = logs[logs.length - 1];
      h.push('<div class="logbox"><div class="log-latest"><span class="log-mark">›</span><span class="log-text">' + esc(lastLog.msg || '') + '</span>');
      if (logs.length > 1) h.push('<button type="button" class="text-btn" data-action="toggle-log" data-id="' + esc(j.id) + '" aria-expanded="' + (logsOpen ? 'true' : 'false') + '">' + (logsOpen ? '收起日志' : '全部日志') + '</button>');
      h.push('</div>');
      if (logsOpen) {
        h.push('<div class="log-full" data-log="' + esc(j.id) + '">');
        logs.forEach(function (l) {
          var level = (l.level === 'error' || l.level === 'warn') ? l.level : 'info';
          h.push('<div class="log-line ' + level + '"><span class="log-time">' + esc(l.time || '') + '</span><span class="log-msg">' + esc(l.msg || '') + '</span></div>');
        });
        h.push('</div>');
      }
      h.push('</div>');
    }

    var cues = Array.isArray(j.cues) ? j.cues : [];
    if (cues.length) {
      var expanded = state.previewsOpen.has(j.id);
      var limit = Math.min(cues.length, expanded ? 300 : 5);
      h.push('<div class="preview"><div class="preview-head"><strong>字幕预览</strong><span class="preview-sub">' + cues.length + ' 条' + (j.translated ? ' · 原文 / ' + esc(targetText) : ' · 原文') + '</span></div>');
      h.push('<div class="preview-scroll" data-preview-scroll="' + esc(j.id) + '">');
      for (var k = 0; k < limit; k++) h.push(cueHtml(cues[k]));
      h.push('</div><div class="preview-foot"><span>' + (expanded ? (cues.length > 300 ? '仅展示前 300 条，完整内容请下载字幕文件。' : '已显示全部 ' + cues.length + ' 条') : '预览前 ' + limit + ' 条') + '</span>');
      if (cues.length > 5) h.push('<button type="button" class="text-btn" data-action="toggle-preview" data-id="' + esc(j.id) + '" aria-expanded="' + (expanded ? 'true' : 'false') + '">' + (expanded ? '收起预览' : '展开预览') + '</button>');
      h.push('</div></div>');
    }

    h.push(downloadsHtml(j));

    if (st === 'done' && j.outputs && Object.keys(j.outputs).length) {
      h.push('<div class="post"><div class="section-label"><span>带字幕的成片</span><i></i><small>可选后处理</small></div>');
      h.push('<p class="post-hint">无损封装：字幕可开关、不重编码。硬压：把字幕烧进画面，适合分享或上传。</p>');
      h.push(extrasHtml(j));
      h.push('</div>');
    }

    var extraValues = j.extras ? Object.keys(j.extras).map(function (k) { return j.extras[k]; }) : [];
    var anyExtraActive = extraValues.some(function (ex) { return ex && (ex.status === 'queued' || ex.status === 'running'); });
    h.push('<div class="job-foot">');
    h.push('<button type="button" class="foot-btn" data-action="open-folder" data-id="' + esc(j.id) + '">' + icon('folder') + '打开所在文件夹</button>');
    if (st === 'error' || st === 'cancelled') h.push('<button type="button" class="foot-btn" data-action="retry-job" data-id="' + esc(j.id) + '">' + icon('refresh') + (canResume ? '继续生成' : '重新生成') + '</button>');
    if (busy) h.push('<button type="button" class="foot-btn" data-action="cancel-job" data-id="' + esc(j.id) + '">' + icon('close') + '取消任务</button>');
    if (!busy && !anyExtraActive) h.push('<button type="button" class="foot-btn danger" data-action="delete-job" data-id="' + esc(j.id) + '">' + icon('trash') + '移除记录</button>');
    h.push('</div></article>');
    return h.join('');
  }
  function renderJobs() {
    var container = $('#jobList');
    var scrollSelector = '#jobList [data-preview-scroll], #historyPanel [data-preview-scroll]';
    var logSelector = '#jobList .log-full, #historyPanel .log-full';
    var scrolls = {};
    Array.prototype.forEach.call(document.querySelectorAll(scrollSelector), function (el) {
      scrolls[el.getAttribute('data-preview-scroll')] = el.scrollTop;
    });
    $('#jobCount').textContent = state.jobs.length + ' 个任务';
    $('#emptyQueue').hidden = state.jobs.length > 0;
    if (!state.jobs.length) {
      container.innerHTML = '';
      renderHistoryArea([]);
      updateDocumentTitle();
      return;
    }
    var split = splitJobsForDisplay();
    if (state.historyOpenId && !split.history.some(function (j) { return j.id === state.historyOpenId; })) state.historyOpenId = null;
    var html = [];
    for (var i = 0; i < split.current.length; i++) html.push(jobHtml(split.current[i], state.jobs.indexOf(split.current[i])));
    container.innerHTML = html.join('');
    renderHistoryArea(split.history);
    Array.prototype.forEach.call(document.querySelectorAll(scrollSelector), function (el) {
      var id = el.getAttribute('data-preview-scroll');
      if (scrolls[id]) el.scrollTop = scrolls[id];
    });
    Array.prototype.forEach.call(document.querySelectorAll(logSelector), function (el) { el.scrollTop = el.scrollHeight; });
    updateDocumentTitle();
  }

  /* ---------------- job actions ---------------- */
  async function toggleLog(id) {
    if (state.logsOpen.has(id)) state.logsOpen.delete(id); else state.logsOpen.add(id);
    renderJobs();
  }
  async function togglePreview(id) {
    if (state.previewsOpen.has(id)) state.previewsOpen.delete(id); else state.previewsOpen.add(id);
    renderJobs();
  }
  async function cancelJob(id) {
    var job = findJob(id);
    if (!job) return;
    if (job.status === 'running' || job.status === 'queued') {
      if (!window.confirm('要取消这个字幕任务吗？已经写入的字幕文件会保留。')) return;
    }
    try {
      await api('/api/jobs/' + encodeURIComponent(id) + '/cancel', { method: 'POST', body: {} });
      toast('已发送取消请求，正在停止当前处理…', 'info', 3500);
      await pollJobs();
    } catch (e) { toast(e.message, 'error', 6000); }
  }
  async function postProcess(id, key, button) {
    var busyKey = id + '::' + key;
    if (state.postBusy.has(busyKey)) return;
    state.postBusy.add(busyKey);
    if (button) button.disabled = true;
    var body = key === 'mux' ? { kind: 'mux' } : { kind: 'burn', mode: key.slice(5) };
    try {
      await api('/api/jobs/' + encodeURIComponent(id) + '/post', { method: 'POST', body: body });
      toast(key === 'mux' ? '已加入队列：无损封装 MKV 字幕轨。' : '已加入队列：硬压字幕 MP4。', 'success', 3500);
      await pollJobs();
    } catch (e) {
      toast(e.message, 'error', 6500);
      if (button) button.disabled = false;
    } finally {
      state.postBusy.delete(busyKey);
    }
  }
  async function openFolder(id, button) {
    if (button) button.disabled = true;
    try { await api('/api/jobs/' + encodeURIComponent(id) + '/open-folder', { method: 'POST', body: {} }); }
    catch (e) { toast(e.message, 'error', 6000); }
    finally { if (button) button.disabled = false; }
  }
  async function retryJob(id, button) {
    var job = findJob(id);
    if (!job) return;
    if (button) button.disabled = true;
    try {
      if ((job.status === 'error' || job.status === 'cancelled') && Number(job.cue_count) > 0) {
        await api('/api/jobs/' + encodeURIComponent(id) + '/resume', { method: 'POST', body: {} });
        toast('已继续生成：复用 ' + Number(job.cue_count) + ' 条' + (job.subtitle_source === 'fansub' ? (job.fansub_manual ? '手动校正字幕' : '字幕组译文') : '识别结果') + '，跳过已完成的阶段。', 'success', 4200);
      } else {
        var data = await api('/api/jobs', { method: 'POST', body: { path: job.path, audio_index: job.audio_index, settings: job.settings } });
        toast('已重新提交：' + (data.job && data.job.filename ? data.job.filename : basename(job.path)), 'success', 3800);
      }
      await pollJobs();
    } catch (e) {
      toast(e.message, 'error', 6500);
      if (button) button.disabled = false;
    }
  }
  async function deleteJob(id) {
    if (!window.confirm('移除这条任务记录？已生成的字幕和视频文件不会被删除。')) return;
    try {
      await api('/api/jobs/' + encodeURIComponent(id), { method: 'DELETE' });
      state.logsOpen.delete(id);
      state.previewsOpen.delete(id);
      await pollJobs();
    } catch (e) { toast(e.message, 'error', 6000); }
  }

  /* ---------------- start generation ---------------- */
  async function startGeneration() {
    if (state.startBusy) return;
    if (!state.drafts.length) { toast('请先在片单中添加至少一部影视文件。', 'info', 3000); return; }
    if (state.drafts.some(function (d) { return d.loading; })) {
      toast('片单中还有正在读取的视频，请稍等它们读取完成。', 'info', 3500);
      return;
    }
    var ready = state.drafts.filter(function (d) { return d.probe && !d.error; });
    if (!ready.length) { toast('片单中没有可用的影片。请处理错误提示，或重新添加文件。', 'error', 4500); return; }
    readSettingsFromForm();
    var settings = {
      language: state.settings.language || 'auto',
      model: state.settings.model || '',
      subtitle_mode: state.settings.subtitle_mode === 'local' ? 'local' : 'auto',
      online_subtitle_search: state.settings.online_subtitle_search !== false,
      translate: !!state.settings.translate,
      ollama_model: state.settings.ollama_model || '',
      glossary: state.settings.glossary || '',
      target_language: state.settings.target_language || 'zh-Hans',
      output_mode: state.settings.output_mode || 'subtitles'
    };
    var nonZhTarget = settings.target_language !== 'zh-Hans';
    var hasManualAll = ready.every(function (d) { return !!d.manualSubtitle; });
    var needsWhisperModel = (settings.subtitle_mode === 'local' || nonZhTarget) && ready.some(function (d) { return nonZhTarget || !d.manualSubtitle; });
    var needsOllama = settings.translate && (nonZhTarget || (settings.subtitle_mode === 'local' && !hasManualAll && settings.language !== 'zh' && settings.language !== 'yue'));
    if (needsWhisperModel && !settings.model) { toast('未找到本地 Whisper 模型。请先按 README 下载模型，再点右上角刷新。', 'error', 6500); return; }

    state.startBusy = true;
    updateStartState();
    try {
      var ok = await fetchStatus(true, true);
      if (!ok) { toast('无法读取运行环境状态，未提交任务。', 'error'); return; }
      var s = state.status || {};
      var freshModels = Array.isArray(s.models) ? s.models : [];
      if (needsWhisperModel && !freshModels.some(function (m) { return m.id === settings.model; })) {
        toast('所选 Whisper 模型不在本地模型列表中，请重新选择后再试。', 'error', 6500);
        return;
      }
      if (needsOllama) {
        var o = s.ollama || {};
        var names = Array.isArray(o.models) ? o.models : [];
        if (!o.running || !names.length) {
          toast('未检测到可用的本机 Ollama 翻译模型。请启动 Ollama 并安装模型后再试；也可关闭“AI 翻译”只生成原文字幕。', 'error', 8500);
          return;
        }
        if (!ollamaHasModel(settings.ollama_model, names)) {
          toast('本机 Ollama 中没有模型 “' + (settings.ollama_model || '未填写') + '”。在线模型：' + names.slice(0, 3).join('、') + (names.length > 3 ? ' 等' : ''), 'error', 9000);
          return;
        }
      }
      var submitted = 0;
      var failed = 0;
      var firstError = '';
      for (var i = 0; i < ready.length; i++) {
        var d = ready[i];
        try {
          var jobSettings = Object.assign({}, settings, { manual_subtitle: d.manualSubtitle || '', batch_id: d.batchId || '', batch_label: d.batchLabel || '' });
          await api('/api/jobs', { method: 'POST', body: { path: d.path, audio_index: d.audioIndex, settings: jobSettings } });
          submitted++;
          var idx = state.drafts.indexOf(d);
          if (idx >= 0) state.drafts.splice(idx, 1);
        } catch (e) {
          failed++;
          d.error = '提交失败：' + e.message;
          if (!firstError) firstError = basename(d.path) + '：' + e.message;
        }
      }
      saveDrafts();
      renderDrafts();
      if (submitted) toast('已提交 ' + submitted + ' 部影片，字幕任务已开始排队。', 'success', 4000);
      if (failed) toast('有 ' + failed + ' 部影片未能提交：' + firstError + (failed > 1 ? ' 等' : ''), 'error', 8500);
      await pollJobs();
      if (submitted && window.matchMedia('(max-width: 1080px)').matches) {
        setTimeout(function () {
          var title = $('#queueTitle');
          if (title) title.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }, 180);
      }
    } finally {
      state.startBusy = false;
      updateStartState();
    }
  }

  /* ---------------- event wiring ---------------- */
  function bindEvents() {
    $('#pickBtn').addEventListener('click', pickVideos);
    $('#pickFolderBtn').addEventListener('click', pickFolder);
    $('#addPathBtn').addEventListener('click', addPathFromInput);
    $('#pathInput').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); addPathFromInput(); }
    });
    $('#clearDrafts').addEventListener('click', function () {
      if (!state.drafts.length) return;
      state.drafts = [];
      saveDrafts();
      renderDrafts();
    });
    $('#startBtn').addEventListener('click', startGeneration);
    $('#refreshStatus').addEventListener('click', async function () {
      var btn = this;
      btn.disabled = true;
      var ok = await fetchStatus(true, false);
      btn.disabled = false;
      if (ok) toast('运行环境状态已刷新。', 'success', 2400);
    });
    $('#setLanguage').addEventListener('change', readSettingsFromForm);
    $('#setModel').addEventListener('change', readSettingsFromForm);
    $('#setTargetLanguage').addEventListener('change', function () { readSettingsFromForm(); updateTargetLanguageUI(); });
    $('#setOutputMode').addEventListener('change', function () { readSettingsFromForm(); updateTargetLanguageUI(); });
    $('#setOllamaModel').addEventListener('input', function () { readSettingsFromForm(); updateOllamaHint(); });
    $('#setGlossary').addEventListener('input', readSettingsFromForm);
    $('#setPreferFansub').addEventListener('change', function () {
      readSettingsFromForm();
      updateSubtitleModeUI();
    });
    $('#setOnlineSearch').addEventListener('change', function () {
      readSettingsFromForm();
      updateSubtitleModeUI();
    });
    $('#setTranslate').addEventListener('change', function () {
      state.settings.translate = $('#setTranslate').checked;
      storageSet(KEYS.settings, state.settings);
      updateTranslateUI();
    });
    $('#modelTierGrid').addEventListener('click', function (e) {
      var btn = e.target.closest('button[data-action]');
      if (!btn) return;
      if (btn.getAttribute('data-action') === 'use-tier-model') useTierModel(btn.getAttribute('data-model'));
      else if (btn.getAttribute('data-action') === 'pull-tier-model') pullModel(btn.getAttribute('data-model'), btn);
    });
    $('#pullTypedModel').addEventListener('click', function () { pullTypedModel(this); });

    $('#draftList').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-action]');
      if (!btn) return;
      var action = btn.getAttribute('data-action');
      var index = Number(btn.getAttribute('data-index'));
      if (action === 'remove-draft') {
        if (index >= 0 && index < state.drafts.length) {
          state.drafts.splice(index, 1);
          saveDrafts();
          renderDrafts();
        }
      } else if (action === 'retry-draft') {
        var d = state.drafts[index];
        if (!d) return;
        d.loading = true; d.error = ''; d.probe = null;
        renderDrafts();
        probeDraft(d);
      } else if (action === 'attach-subtitle') {
        attachSubtitle(index);
      } else if (action === 'clear-subtitle') {
        clearSubtitle(index);
      }
    });
    $('#draftList').addEventListener('change', function (e) {
      var sel = e.target.closest('select[data-action="draft-audio"]');
      if (!sel) return;
      var index = Number(sel.getAttribute('data-index'));
      var d = state.drafts[index];
      if (!d) return;
      d.audioIndex = Number(sel.value);
      saveDrafts();
    });

    function handleJobAreaClick(e) {
      var btn = e.target.closest('[data-action]');
      if (!btn) return;
      var action = btn.getAttribute('data-action');
      if (action === 'toggle-history') { state.historyOpen = !state.historyOpen; renderJobs(); return; }
      if (action === 'clear-history-search') {
        state.historyQuery = '';
        var input = $('#historySearch');
        if (input) { input.value = ''; input.focus(); }
        renderJobs();
        return;
      }
      if (action === 'toggle-history-job') {
        var hid = btn.getAttribute('data-id');
        state.historyOpenId = state.historyOpenId === hid ? null : hid;
        renderJobs();
        return;
      }
      var id = btn.getAttribute('data-id');
      if (action === 'toggle-log') toggleLog(id);
      else if (action === 'toggle-preview') togglePreview(id);
      else if (action === 'cancel-job') cancelJob(id);
      else if (action === 'open-folder') openFolder(id, btn);
      else if (action === 'retry-job') retryJob(id, btn);
      else if (action === 'delete-job') deleteJob(id);
      else if (action === 'post') postProcess(id, btn.getAttribute('data-key'), btn);
    }
    $('#jobList').addEventListener('click', handleJobAreaClick);
    $('#historyPanel').addEventListener('click', handleJobAreaClick);
    $('#historySearch').addEventListener('input', function () {
      state.historyQuery = this.value;
      renderHistoryList(splitJobsForDisplay().history);
    });

    var dialog = $('#helpDialog');
    $('#helpBtn').addEventListener('click', function () { try { dialog.showModal(); } catch (_e) { dialog.setAttribute('open', ''); } });
    $('#closeHelp').addEventListener('click', function () { try { dialog.close(); } catch (_e) { dialog.removeAttribute('open'); } });
    $('#helpOk').addEventListener('click', function () { try { dialog.close(); } catch (_e) { dialog.removeAttribute('open'); } });
    dialog.addEventListener('click', function (e) { if (e.target === dialog) { try { dialog.close(); } catch (_e) {} } });
  }

  /* ---------------- boot ---------------- */
  async function init() {
    loadPersisted();
    $('#setTranslate').checked = state.settings.translate !== false;
    $('#setPreferFansub').checked = state.settings.subtitle_mode !== 'local';
    $('#setOnlineSearch').checked = state.settings.online_subtitle_search !== false;
    $('#setOllamaModel').value = state.settings.ollama_model || '';
    $('#setGlossary').value = state.settings.glossary || '';
    $('#setOutputMode').value = state.settings.output_mode || 'subtitles';
    if (!$('#setOutputMode').value) { $('#setOutputMode').value = 'subtitles'; state.settings.output_mode = 'subtitles'; }
    $('#setTargetLanguage').innerHTML = '<option value="' + esc(state.settings.target_language) + '">' + esc(targetLabel(state.settings.target_language)) + '</option>';
    $('#setTargetLanguage').value = state.settings.target_language;
    updateTranslateUI();
    updateSubtitleModeUI();
    updateTargetLanguageUI();
    bindEvents();
    renderDrafts();
    state.drafts.slice().forEach(probeDraft);
    await Promise.all([fetchStatus(false, true), pollJobs()]);
    setInterval(function () { pollJobs(); }, 1200);
    setInterval(function () { if (!document.hidden) fetchStatus(false, true); }, 30000);
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) { pollJobs(); fetchStatus(false, true); }
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
