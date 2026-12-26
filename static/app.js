const dom = {
  result: null,
  status: null,
  player: null,
  streamPanel: null,
  streamList: null,
  streamCountTag: null,
  output: null,
  jobs: null,
  taskJobs: null,
  taskCountTag: null,
  activeCountTag: null,
  queuedCountTag: null,
  failedCountTag: null,
  doneCountTag: null,
  cancelledCountTag: null,
  retriedCountTag: null,
  historyTabs: null,
  historySummary: null,
  historyLoadMore: null,
  historyLoadMoreWrap: null,
  taskPanelSubtitle: null,
  settingsBody: null,
  settingsPanel: null,
  historyPanel: null,
  taskStatusTabs: null,
};

const state = {
  hls: null,
  selectedStreamIndex: null,
  selectedStreamUrl: null,
  selectedMediaIndex: null,
  latestParseData: null,
  autoFilledOutput: '',
  jobsTimer: null,
  jobClockTimer: null,
  latestJobsSnapshot: [],
  historyFilter: 'all',
  taskFilter: 'active',
  historyJobs: [],
  historyOffset: 0,
  historyTotal: 0,
  historyHasMore: false,
  historyLoading: false,
  historySeq: 0,
  latestCounts: null,
};

const API_TIMEOUT_MS = 45000;
const PREVIEW_TIMEOUT_MS = 35000;
const DOWNLOADING_STATUSES = ['downloading'];
const QUEUED_STATUSES = ['queued'];
const RUNNING_STATUSES = [...QUEUED_STATUSES, ...DOWNLOADING_STATUSES];
const HISTORY_PAGE_SIZE = 50;
const TASK_DISPLAY_LIMIT = 12;

function $(id) {
  return document.getElementById(id);
}

function initDom() {
  dom.result = $('result');
  dom.status = $('status-pill');
  dom.player = $('player');
  dom.streamPanel = $('stream-panel');
  dom.streamList = $('stream-list');
  dom.streamCountTag = $('stream-count-tag');
  dom.output = $('output');
  dom.jobs = $('jobs');
  dom.taskJobs = $('task-jobs');
  dom.taskCountTag = $('task-count-tag');
  dom.activeCountTag = $('active-count-tag');
  dom.queuedCountTag = $('queued-count-tag');
  dom.failedCountTag = $('failed-count-tag');
  dom.doneCountTag = $('done-count-tag');
  dom.cancelledCountTag = $('cancelled-count-tag');
  dom.retriedCountTag = $('retried-count-tag');
  dom.historyTabs = $('history-tabs');
  dom.historySummary = $('history-summary');
  dom.historyLoadMore = $('history-load-more');
  dom.historyLoadMoreWrap = $('history-load-more-wrap');
  dom.taskPanelSubtitle = $('task-panel-subtitle');
  dom.settingsBody = $('settings-body');
  dom.settingsPanel = $('settings-panel');
  dom.historyPanel = $('history-panel');
  dom.taskStatusTabs = $('task-status-tabs');
}

async function api(path, payload, timeoutMs = API_TIMEOUT_MS) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
      signal: controller.signal,
      cache: 'no-store'
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `request failed (${res.status})`);
    return data;
  } catch (e) {
    if (e.name === 'AbortError') throw new Error(`请求超时（>${timeoutMs / 1000}s）`);
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

function collect() {
  return {
    url: $('url').value.trim(),
    output: $('output').value.trim(),
    referer: $('referer').value.trim(),
    user_agent: $('user_agent').value.trim(),
    proxy: $('proxy').value.trim(),
    stream_index: state.selectedStreamIndex,
    stream_url: state.selectedStreamUrl,
    media_index: state.selectedMediaIndex,
  };
}

function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function renderSummary(items = [], options = {}) {
  const cardClass = options.variant ? ` summary-card-${options.variant}` : '';
  if (!items.length) {
    dom.result.innerHTML = `<div class="summary-empty${cardClass}">等你贴链接。</div>`;
    return;
  }
  dom.result.innerHTML = items.map(item => `
    <div class="summary-item${item.highlight ? ' summary-item-highlight' : ''}${item.success ? ' summary-item-success' : ''}${cardClass}">
      <div class="summary-label">${escapeHtml(item.label)}</div>
      <div class="summary-value ${item.error ? 'error-text' : ''}${item.success ? ' success-text' : ''}">${escapeHtml(item.value)}</div>
    </div>
  `).join('');
}

function showParseSummary(data) {
  if (data?.media_type === 'image') {
    renderSummary([
      { label: '当前状态', value: `解析成功，共找到 ${Number(data?.image_count || (data?.images || []).length || 0)} 张图片`, success: true, highlight: true },
      { label: '标题', value: data?.title || '未抓到标题' },
      { label: '默认文件名前缀', value: $('output').value.trim() || '未生成' },
      { label: '下载目录', value: '/downloads/image' },
      { label: '下一步', value: '这是图片帖，直接点开始下载就行。' },
    ], { variant: 'success' });
    return;
  }
  const preferredIndex = getPreferredStreamIndex(data);
  const preferredOption = preferredIndex !== null ? (data?.stream_options || [])[preferredIndex] || {} : {};
  const mediaCount = Number(data?.media_entries?.length || 0);
  const videoCount = Number(data?.stream_count || 0);
  const multiVideoPost = isXUrl(data?.source_url) && mediaCount > 1;
  const isSingleHighest = !multiVideoPost && (shouldCollapseToBestOnly(data?.source_url) || videoCount <= 1);
  renderSummary([
    { label: '当前状态', value: multiVideoPost ? `解析成功，共找到 ${mediaCount} 个视频媒体` : (isSingleHighest ? '解析成功，已锁定最高画质' : `解析成功，共找到 ${videoCount} 个视频`), success: true, highlight: true },
    { label: '标题', value: data?.title || '未抓到标题' },
    { label: '默认文件名', value: $('output').value.trim() || '未生成' },
    { label: multiVideoPost ? '当前选中' : (isSingleHighest ? '当前画质' : '推荐画质'), value: multiVideoPost ? `视频 ${Number((preferredIndex ?? 0) + 1)}` : streamMetaText(preferredOption) },
    { label: '下一步', value: multiVideoPost ? '这是多视频帖子，点上方列表选第几个视频，再预览或下载。' : (isSingleHighest ? '直接下载就行。' : '点上方视频列表选一个，再预览或下载') },
  ], { variant: 'success' });
}

function explainFailure(message) {
  const text = String(message || '未知错误');
  if (/403|401|forbidden|unauthorized/i.test(text)) return '源站拒绝访问，通常要补 Referer、User-Agent 或代理。';
  if (/timeout|超时|timed out/i.test(text)) return '超时了，优先试代理、换线路，或者直接下载别预览。';
  if (/not found|未解析到/i.test(text)) return '这页没抠出可用 m3u8，可能不是直播放页，或者页面被风控。';
  if (/hls|manifest|frag/i.test(text)) return 'HLS 预览链路炸了，通常还能试下载，或者换另一个视频流。';
  return '先看原始错误；如果是站点限制，补 Referer / 代理 往往有用。';
}

function showPreviewErrorSummary(message, index) {
  renderSummary([
    { label: '当前状态', value: `视频 ${index + 1} 预览失败`, error: true },
    { label: '错误原因', value: message, error: true },
    { label: '建议处理', value: explainFailure(message) },
  ]);
}

function showConfigSummary(data) {
  renderSummary([
    { label: '当前状态', value: '设置已保存' },
    { label: '默认代理', value: data?.default_proxy || '未设置' },
    { label: '自动重试', value: data?.auto_retry_enabled ? '已开启' : '未开启' },
    { label: '重试策略', value: `${data?.auto_retry_max_attempts ?? 2} 次 / ${data?.auto_retry_delay_seconds ?? 30}s` },
    { label: '企业微信', value: data?.wecom_ready ? '配置已就绪' : (data?.wecom_enabled ? '已开启，但参数还没填完整' : '未启用') },
  ]);
}

function updateTwitterCookiesHint(data = {}) {
  const hint = $('twitter-cookies-hint');
  if (!hint) return;
  const path = data?.xck || data?.twitter_cookies_path || '/app/data/cookies/twitter.cookies.txt';
  hint.textContent = data?.twitter_cookies_exists
    ? `已检测到 cookies：${path}。X/Twitter 下载会自动带上。`
    : `未上传 cookies，X/Twitter 先按游客模式试。建议上传浏览器导出的 cookies.txt。`;
}

function updateYouTubeCookiesHint(data = {}) {
  const hint = $('youtube-cookies-hint');
  if (!hint) return;
  const path = data?.youtubeck || data?.youtube_cookies_path || '/app/data/cookies/youtube.cookies.txt';
  hint.textContent = data?.youtube_cookies_exists
    ? `已检测到 cookies：${path}。YouTube 下载会自动带上。`
    : `未上传 cookies，YouTube 先按公开视频模式试。遇到年龄限制/私密限制再补 cookies。`;
}

function updateBilibiliCookiesHint(data = {}) {
  const hint = $('bilibili-cookies-hint');
  if (!hint) return;
  const path = data?.bilibilick || data?.bilibili_cookies_path || '/app/data/cookies/bilibili.cookies.txt';
  hint.textContent = data?.bilibili_cookies_exists
    ? `已检测到 cookies：${path}。Bilibili 解析和下载会自动带上。`
    : `未上传 cookies，Bilibili 可能触发 412 或拿不到视频流。建议上传浏览器导出的 cookies.txt。`;
}

function updateWecomHints(data = {}) {
  const status = $('wecom-status-hint');
  if (status) {
    status.textContent = data?.wecom_ready
      ? '企业微信配置已就绪，可以去企业微信里校验回调并开始收消息。'
      : '企业微信配置未完成。把参数填完整后再保存。';
  }

  const secretHint = $('wecom-secret-hint');
  if (secretHint) {
    secretHint.textContent = data?.wecom_secret_masked
      ? `已保存：${data.wecom_secret_masked}。留空并保存表示保留原值。`
      : '未保存。Secret 只在保存时写入，接口返回会做掩码。';
  }

  const tokenHint = $('wecom-token-hint');
  if (tokenHint) {
    tokenHint.textContent = data?.wecom_token_masked
      ? `已保存：${data.wecom_token_masked}。留空并保存表示保留原值。`
      : '未保存。Token 只在保存时写入，接口返回会做掩码。';
  }

  const aesHint = $('wecom-aes-hint');
  if (aesHint) {
    aesHint.textContent = data?.wecom_encoding_aes_key_masked
      ? `已保存：${data.wecom_encoding_aes_key_masked}。留空并保存表示保留原值。`
      : '未保存。EncodingAESKey 只在保存时写入，接口返回会做掩码。';
  }

  }

function applyConfigToForm(data = {}) {
  if ($('cfg_proxy')) $('cfg_proxy').value = data?.default_proxy || '';
  if ($('cfg_auto_retry_enabled')) $('cfg_auto_retry_enabled').checked = Boolean(data?.auto_retry_enabled);
  if ($('cfg_auto_retry_delay_seconds')) $('cfg_auto_retry_delay_seconds').value = Number(data?.auto_retry_delay_seconds ?? 30);
  if ($('cfg_auto_retry_max_attempts')) $('cfg_auto_retry_max_attempts').value = Number(data?.auto_retry_max_attempts ?? 2);
  if ($('cfg_xck')) {
    $('cfg_xck').value = data?.xck || data?.twitter_cookies_path || '/app/data/cookies/twitter.cookies.txt';
  }
  if ($('cfg_youtubeck')) {
    $('cfg_youtubeck').value = data?.youtubeck || data?.youtube_cookies_path || '/app/data/cookies/youtube.cookies.txt';
  }
  if ($('cfg_bilibilick')) {
    $('cfg_bilibilick').value = data?.bilibilick || data?.bilibili_cookies_path || '/app/data/cookies/bilibili.cookies.txt';
  }
  if ($('cfg_wecom_enabled')) {
    $('cfg_wecom_enabled').checked = Boolean(data?.wecom_enabled);
  }
  if ($('cfg_wecom_corp_id')) {
    $('cfg_wecom_corp_id').value = data?.wecom_corp_id || '';
  }
  if ($('cfg_wecom_agent_id')) {
    $('cfg_wecom_agent_id').value = data?.wecom_agent_id || '';
  }
  if ($('cfg_wecom_secret')) {
    $('cfg_wecom_secret').value = '';
  }
  if ($('cfg_wecom_token')) {
    $('cfg_wecom_token').value = '';
  }
  if ($('cfg_wecom_encoding_aes_key')) {
    $('cfg_wecom_encoding_aes_key').value = '';
  }
  if ($('cfg_wecom_callback_url')) {
    $('cfg_wecom_callback_url').value = data?.wecom_callback_url || '';
  }
  // trawl（读新键，旧键兜底）
  if ($('cfg_trawl_enabled') !== null) {
    const trawlEnabled = data?.trawl_enabled ?? data?.flaresolverr_enabled;
    $('cfg_trawl_enabled').checked = trawlEnabled !== false;
  }
  if ($('cfg_trawl_url')) {
    $('cfg_trawl_url').value = data?.trawl_url || data?.flaresolverr_url || 'http://trawl:8191';
  }
  if ($('cfg_trawl_timeout')) {
    $('cfg_trawl_timeout').value = data?.trawl_timeout || data?.flaresolverr_timeout || 60;
  }
  updateTwitterCookiesHint(data);
  updateYouTubeCookiesHint(data);
  updateBilibiliCookiesHint(data);
  updateWecomHints(data);
}

async function loadConfig() {
  const res = await fetch('/api/config', { cache: 'no-store' });
  const data = await res.json();
  applyConfigToForm(data);
  return data;
}

function showError(stage, error) {
  const message = error?.message || String(error);
  renderSummary([
    { label: '阶段', value: stage, error: true },
    { label: '错误原因', value: message, error: true },
  ]);
}

function setStatus(text, type = '') {
  dom.status.textContent = text;
  dom.status.className = `status-pill${type ? ` ${type}` : ''}`;
}

function toast(message, type = 'info') {
  const el = document.createElement('div');
  el.className = `toast toast-${type}`;
  el.textContent = message;
  document.body.appendChild(el);
  requestAnimationFrame(() => el.classList.add('toast-visible'));
  setTimeout(() => {
    el.classList.remove('toast-visible');
    setTimeout(() => el.remove(), 300);
  }, 3200);
}

function destroyHls() {
  if (state.hls) {
    state.hls.destroy();
    state.hls = null;
  }
}

function resetPlayer() {
  destroyHls();
  dom.player.onerror = null;
  dom.player.onloadedmetadata = null;
  dom.player.pause();
  dom.player.removeAttribute('src');
  dom.player.load();
}

function syncSuggestedFilename(data) {
  const nextAutoName = String(data?.suggested_output || '').trim();
  if (!nextAutoName) {
    dom.output.value = '';
    state.autoFilledOutput = '';
    return;
  }

  dom.output.value = nextAutoName;
  state.autoFilledOutput = nextAutoName;
}

function formatBytes(bytes) {
  if (!bytes || Number.isNaN(Number(bytes))) return '大小未知';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = Number(bytes);
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(size >= 100 || unit === 0 ? 0 : size >= 10 ? 1 : 2)} ${units[unit]}`;
}

function formatDuration(seconds) {
  if (!seconds || Number.isNaN(Number(seconds))) return null;
  const total = Math.round(Number(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${m}:${String(s).padStart(2, '0')}`;
}

function normalizeResolution(option = {}) {
  const width = Number(option?.width || 0);
  const height = Number(option?.height || 0);
  if (width > 0 && height > 0) {
    const roundedWidth = Math.round(width / 2) * 2;
    const roundedHeight = Math.round(height / 2) * 2;
    return `${roundedWidth}x${roundedHeight}`;
  }
  return option?.resolution || '';
}

function streamMetaText(option) {
  const parts = [];
  const resolution = normalizeResolution(option);
  if (resolution) parts.push(resolution);
  if (option?.format_note) parts.push(String(option.format_note));
  const duration = formatDuration(option?.duration);
  if (duration) parts.push(duration);
  parts.push(formatBytes(option?.filesize));
  return parts.join(' · ');
}

function getPreferredStreamIndex(data) {
  const streams = data?.streams || [];
  const options = data?.stream_options || [];
  if (!streams.length) return null;

  let bestIndex = 0;
  let bestScore = -1;
  for (let index = 0; index < streams.length; index += 1) {
    const stream = streams[index];
    const option = options.find(item => item.url === stream) || {};
    const width = Number(option?.width || 0);
    const height = Number(option?.height || 0);
    const pixels = width * height;
    const tbr = Number(option?.tbr || 0);
    const filesize = Number(option?.filesize || option?.filesize_approx || 0);
    const score = pixels * 1000000 + tbr * 1000 + filesize;
    if (score > bestScore) {
      bestScore = score;
      bestIndex = index;
    }
  }
  return bestIndex;
}

function isXUrl(url = '') {
  return /https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)\//i.test(String(url || ''));
}

function isYouTubeUrl(url = '') {
  return /https?:\/\/(?:www\.)?(?:youtube\.com|youtu\.be)\//i.test(String(url || ''));
}

function isBilibiliUrl(url = '') {
  return /https?:\/\/(?:www\.)?(?:bilibili\.com|b23\.tv)\//i.test(String(url || ''));
}

function isXchinaUrl(url = '') {
  return /https?:\/\/(?:www\.)?(?:xchina\.co|xchina\.download|upload\.xchina\.io|xchina\.io)\//i.test(String(url || ''));
}

function shouldCollapseToBestOnly(url = '', data = null) {
  if (isXUrl(url) && Number(data?.media_entries?.length || 0) > 1) return false;
  return isXUrl(url) || isYouTubeUrl(url) || isBilibiliUrl(url);
}

function collapseStreamsForDisplay(data) {
  if (!data || !shouldCollapseToBestOnly(data?.source_url, data)) return data;
  const preferredIndex = getPreferredStreamIndex(data);
  if (preferredIndex === null || !data?.streams?.[preferredIndex]) return data;
  const preferredUrl = data.streams[preferredIndex];
  const preferredOption = (data.stream_options || []).find(item => item.url === preferredUrl);
  return {
    ...data,
    streams: [preferredUrl],
    stream_options: preferredOption ? [preferredOption] : [],
    stream_count: 1,
    preferred_stream_original_index: preferredIndex,
  };
}

function getMediaIndexForStream(data, streamIndex) {
  const entries = data?.media_entries || [];
  const entry = entries[streamIndex];
  if (entry && entry.media_index !== undefined && entry.media_index !== null) return Number(entry.media_index);
  return Number.isInteger(streamIndex) ? streamIndex : null;
}

function renderStreamList(data) {
  const options = data?.stream_options || [];
  const streams = data?.streams || [];
  if (data?.media_type === 'image') {
    dom.streamPanel.classList.remove('hidden');
    dom.streamCountTag.textContent = `${Number(data?.image_count || (data?.images || []).length || 0)} images`;
    dom.streamList.innerHTML = `<div class="summary-empty">这是图片帖，不需要选视频流，直接下载。</div>`;
    return;
  }
  if (!streams.length) {
    dom.streamPanel.classList.add('hidden');
    dom.streamList.innerHTML = '';
    dom.streamCountTag.textContent = '0 streams';
    return;
  }

  dom.streamPanel.classList.remove('hidden');
  dom.streamCountTag.textContent = `${streams.length} streams`;
  dom.streamList.innerHTML = streams.map((stream, index) => {
    const option = options.find(item => item.url === stream) || { url: stream };
    const mediaIndex = getMediaIndexForStream(data, index);
    const active = stream === state.selectedStreamUrl || index === state.selectedStreamIndex;
    return `
      <button class="stream-item ${active ? 'active' : ''}" data-stream-index="${index}" data-media-index="${mediaIndex ?? ''}">
        <div class="stream-item-title">
          <span>${shouldCollapseToBestOnly(data?.source_url, data) ? '最高画质' : `视频 ${index + 1}`}</span>
          <span>${active ? '当前选中' : '点击预览'}</span>
        </div>
        <div class="stream-item-meta">${escapeHtml(streamMetaText(option))}</div>
        <div class="stream-item-url">${escapeHtml(stream)}</div>
      </button>
    `;
  }).join('');
}

function buildPreviewUrl() {
  const payload = collect();
  return `/api/preview.m3u8?url=${encodeURIComponent(payload.url)}&referer=${encodeURIComponent(payload.referer || '')}&user_agent=${encodeURIComponent(payload.user_agent || '')}&proxy=${encodeURIComponent(payload.proxy || '')}&stream_index=${encodeURIComponent(payload.stream_index ?? '')}&stream_url=${encodeURIComponent(payload.stream_url || '')}&_=${Date.now()}`;
}

function loadPreviewNative(previewUrl) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const timer = setTimeout(() => finish(reject, new Error(`预览加载超时（${PREVIEW_TIMEOUT_MS / 1000}s）`)), PREVIEW_TIMEOUT_MS);

    const cleanup = () => {
      clearTimeout(timer);
      dom.player.onloadedmetadata = null;
      dom.player.onerror = null;
    };

    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      cleanup();
      fn(value);
    };

    dom.player.onloadedmetadata = () => finish(resolve, true);
    dom.player.onerror = () => finish(reject, new Error('播放器加载失败，请检查流地址、代理或站点防盗链'));
    dom.player.src = previewUrl;
    dom.player.load();
  });
}

function loadPreviewWithHls(previewUrl) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const timer = setTimeout(() => finish(reject, new Error(`预览加载超时（${PREVIEW_TIMEOUT_MS / 1000}s）`)), PREVIEW_TIMEOUT_MS);

    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn(value);
    };

    state.hls = new Hls({
      manifestLoadingTimeOut: PREVIEW_TIMEOUT_MS,
      levelLoadingTimeOut: PREVIEW_TIMEOUT_MS,
      fragLoadingTimeOut: PREVIEW_TIMEOUT_MS,
      enableWorker: true,
      lowLatencyMode: false,
      backBufferLength: 30,
    });
    state.hls.on(Hls.Events.MANIFEST_PARSED, () => finish(resolve, true));
    state.hls.on(Hls.Events.ERROR, (_event, data) => {
      if (!data?.fatal) return;
      finish(reject, new Error(`预览加载失败：${data?.details || 'unknown hls error'}`));
    });
    state.hls.loadSource(previewUrl);
    state.hls.attachMedia(dom.player);
  });
}

async function loadPreview() {
  resetPlayer();
  const previewUrl = buildPreviewUrl();
  if (dom.player.canPlayType('application/vnd.apple.mpegurl')) {
    return loadPreviewNative(previewUrl);
  }
  if (window.Hls && Hls.isSupported()) {
    return loadPreviewWithHls(previewUrl);
  }
  throw new Error('当前浏览器不支持 HLS 预览');
}

function applyParseData(data) {
  const displayData = collapseStreamsForDisplay(data);
  state.latestParseData = displayData;
  const preferredIndex = getPreferredStreamIndex(displayData);
  if (preferredIndex !== null && displayData?.streams?.[preferredIndex]) {
    state.selectedStreamIndex = preferredIndex;
    state.selectedStreamUrl = displayData.streams[preferredIndex];
    state.selectedMediaIndex = getMediaIndexForStream(displayData, preferredIndex);
  } else {
    state.selectedStreamIndex = null;
    state.selectedStreamUrl = null;
    state.selectedMediaIndex = null;
  }
  syncSuggestedFilename(displayData);
  renderStreamList(displayData);
  resetPlayer();
  showParseSummary(displayData);
}

/** 请求期间锁住按钮：连点会重复建任务（解析一次 2~3 分钟，用户很容易多点几下）。 */
function lockBtn(id, text) {
  const btn = typeof id === 'string' ? document.getElementById(id) : id;
  if (!btn) return null;
  if (btn.disabled) return 'busy';
  btn.dataset.label = btn.textContent;
  btn.disabled = true;
  btn.textContent = text;
  return btn;
}

function cssEscapeSelector(value) {
  return String(value).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

function findLiveJobButton(btn) {
  const jid = btn?.getAttribute('data-job-id');
  const action = btn?.getAttribute('data-action');
  if (!jid || !action) return null;
  return document.querySelector(`button[data-job-id="${cssEscapeSelector(jid)}"][data-action="${action}"]`);
}

function unlockBtn(btn) {
  if (!btn || btn === 'busy') return;
  // 1s 时钟/轮询会重建卡片，原按钮引用脱离 DOM；此时按 data 属性找回活节点解锁，
  // 否则只改到脱离的旧节点，新按钮会永久 disabled。
  const live = btn.isConnected ? btn : findLiveJobButton(btn);
  (live || btn).disabled = false;
  if (live) live.textContent = live.dataset.label || live.textContent;
}

async function parseUrl() {
  const lock = lockBtn('btn-parse', '解析中…');
  if (lock === 'busy') return;
  try {
    state.selectedStreamIndex = null;
    state.selectedStreamUrl = null;
    state.selectedMediaIndex = null;
    renderStreamList(state.latestParseData || null);

    const payload = collect();
    if (!payload.url) throw new Error('先贴链接，别让我猜你脑内 URL。');

    // xchina 站点需要 Referer 才能下载 TS 分片，自动补全
    if (isXchinaUrl(payload.url) && !payload.referer) {
      $('referer').value = 'https://www.xchina.co/';
      payload.referer = 'https://www.xchina.co/';
    }

    setStatus('解析中…', 'loading');
    const data = await api('/api/parse', payload, 180000); // 解析可能走 trawl/yt-dlp 多轮探测,后端最坏 2-3 分钟,默认 45s 会误报失败
    applyParseData(data);
    const shownCount = state.latestParseData?.stream_count ?? data.stream_count;
    const shownMediaCount = Number(state.latestParseData?.media_entries?.length || 0);
    if (isXUrl(payload.url) && shownMediaCount > 1) {
      setStatus(`解析完成 · 显示 ${shownMediaCount} 个视频媒体`, 'success');
    } else {
      setStatus(shownCount > 1 ? `解析完成 · 显示 ${shownCount} 个可用视频` : '解析完成 · 仅显示最高画质', 'success');
    }
  } catch (e) {
    resetPlayer();
    renderStreamList(null);
    showError('parse', e);
    setStatus(`解析失败：${e.message}`, 'error');
  } finally {
    unlockBtn(lock);
  }
}

async function selectStream(index) {
  if (!state.latestParseData?.streams?.[index]) return;
  state.selectedStreamIndex = index;
  state.selectedStreamUrl = state.latestParseData.streams[index];
  state.selectedMediaIndex = getMediaIndexForStream(state.latestParseData, index);
  renderStreamList(state.latestParseData);
  try {
    setStatus(`加载视频 ${index + 1} 预览…`, 'loading');
    await loadPreview();
    renderSummary([
      { label: '当前状态', value: `视频 ${index + 1} 已选中并完成预览` },
      { label: '将用于下载', value: `视频 ${index + 1}` },
      { label: '输出文件名', value: $('output').value.trim() || '未生成' },
    ]);
    setStatus(`已选视频 ${index + 1}`, 'success');
  } catch (e) {
    showPreviewErrorSummary(e?.message || String(e), index);
    setStatus(`预览失败：${e.message}`, 'error');
  }
}

async function downloadVideo() {
  const lock = lockBtn('btn-download', '创建中…');
  if (lock === 'busy') return;
  try {
    const payload = collect();
    if (!payload.url) throw new Error('链接都没填，下载个锤子。');
    const isImageMode = state.latestParseData?.media_type === 'image';
    if (!isImageMode && (state.selectedStreamIndex === null || !state.selectedStreamUrl)) {
      throw new Error('先解析出可用视频，再下载。');
    }
    setStatus('创建下载任务…', 'loading');
    // 图片帖：把已解析出的图片列表带过去，后端有支持时可直接复用，省去重跑完整 discover_stream（2~3 分钟）
    const parsed = state.latestParseData;
    const parsedUrl = parsed?.source_url || parsed?.url || '';
    const payloadToSend = { ...payload };
    if (parsed?.media_type === 'image' && Array.isArray(parsed.images) && parsed.images.length && parsedUrl === payload.url) {
      payloadToSend.images = parsed.images;
    }
    let data;
    try {
      data = await api('/api/download', payloadToSend, 180000);
    } catch (e) {
      if (String(e?.message || '').includes('请求超时')) {
        throw new Error('解析较慢，任务可能已创建，请稍后刷新列表再重试');
      }
      throw e;
    }
    renderSummary([
      { label: '当前状态', value: data?.status_text || '任务已创建' },
      { label: '任务编号', value: data?.id || '未知' },
      { label: '输出文件', value: data?.output || '未知文件' },
      { label: '下载类型', value: data?.media_type === 'image' ? `图片 · ${Number(data?.image_count || 0)} 张` : (data?.stream_index !== null && data?.stream_index !== undefined ? `视频 ${Number(data.stream_index) + 1}` : '未标记') },
    ]);
    await refreshJobs();
    setStatus('下载任务已创建', 'success');
  } catch (e) {
    showError('download', e);
    setStatus(`下载失败：${e.message}`, 'error');
  } finally {
    unlockBtn(lock);
  }
}

async function saveConfig() {
  const lock = lockBtn('btn-save-config', '保存中…');
  if (lock === 'busy') return;
  try {
    setStatus('保存设置…', 'loading');
    const wecomSecretInput = $('cfg_wecom_secret')?.value.trim();
    const wecomTokenInput = $('cfg_wecom_token')?.value.trim();
    const wecomAesInput = $('cfg_wecom_encoding_aes_key')?.value.trim();
    const data = await api('/api/config', {
      default_proxy: $('cfg_proxy')?.value.trim() || '',
      auto_retry_enabled: Boolean($('cfg_auto_retry_enabled')?.checked),
      auto_retry_delay_seconds: Number($('cfg_auto_retry_delay_seconds')?.value || 30),
      auto_retry_max_attempts: Number($('cfg_auto_retry_max_attempts')?.value || 0),
      xck: $('cfg_xck')?.value.trim() || '/app/data/cookies/twitter.cookies.txt',
      youtubeck: $('cfg_youtubeck')?.value.trim() || '/app/data/cookies/youtube.cookies.txt',
      bilibilick: $('cfg_bilibilick')?.value.trim() || '/app/data/cookies/bilibili.cookies.txt',
      wecom_enabled: Boolean($('cfg_wecom_enabled')?.checked),
      wecom_corp_id: $('cfg_wecom_corp_id')?.value.trim() || '',
      wecom_agent_id: $('cfg_wecom_agent_id')?.value.trim() || '',
      wecom_secret: wecomSecretInput === '' ? '__KEEP__' : wecomSecretInput,
      wecom_token: wecomTokenInput === '' ? '__KEEP__' : wecomTokenInput,
      wecom_encoding_aes_key: wecomAesInput === '' ? '__KEEP__' : wecomAesInput,
      wecom_callback_url: $('cfg_wecom_callback_url')?.value.trim() || '',
      // trawl
      trawl_enabled: Boolean($('cfg_trawl_enabled')?.checked ?? true),
      trawl_url: $('cfg_trawl_url')?.value.trim() || 'http://trawl:8191',
      trawl_timeout: Number($('cfg_trawl_timeout')?.value || 60),
    });
    applyConfigToForm(data);
    showConfigSummary(data);
    setStatus('设置已保存', 'success');
  } catch (e) {
    showError('config', e);
    setStatus(`保存失败：${e.message}`, 'error');
  } finally {
    unlockBtn(lock);
  }
}

async function uploadTwitterCookies() {
  const fileInput = $('twitter_cookies_file');
  const file = fileInput?.files?.[0];
  if (!file) {
    setStatus('先选一个 cookies.txt 文件', 'error');
    return;
  }

  const formData = new FormData();
  formData.append('file', file);

  try {
    setStatus('上传 cookies.txt…', 'loading');
    const res = await fetch('/api/upload/twitter-cookies', {
      method: 'POST',
      body: formData,
      cache: 'no-store'
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `upload failed (${res.status})`);
    await loadConfig();
    renderSummary([
      { label: '当前状态', value: 'Twitter cookies 已上传', success: true, highlight: true },
      { label: '保存路径', value: data?.path || '/app/data/cookies/twitter.cookies.txt' },
      { label: '文件大小', value: `${Number(data?.size || 0)} bytes` },
      { label: '下一步', value: '重新贴 X / Twitter 链接直接下载，它会自动带 cookies。' },
    ], { variant: 'success' });
    setStatus('cookies 已上传', 'success');
  } catch (e) {
    setStatus(`上传失败：${e.message}`, 'error');
  }
}

async function uploadYouTubeCookies() {
  const fileInput = $('youtube_cookies_file');
  const file = fileInput?.files?.[0];
  if (!file) {
    setStatus('先选一个 YouTube cookies.txt 文件', 'error');
    return;
  }

  const formData = new FormData();
  formData.append('file', file);

  try {
    setStatus('上传 YouTube cookies.txt…', 'loading');
    const res = await fetch('/api/upload/youtube-cookies', {
      method: 'POST',
      body: formData,
      cache: 'no-store'
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `upload failed (${res.status})`);
    await loadConfig();
    renderSummary([
      { label: '当前状态', value: 'YouTube cookies 已上传', success: true, highlight: true },
      { label: '保存路径', value: data?.path || '/app/data/cookies/youtube.cookies.txt' },
      { label: '文件大小', value: `${Number(data?.size || 0)} bytes` },
      { label: '下一步', value: '重新贴 YouTube 链接下载；遇到年龄限制视频时会自动带 cookies。' },
    ], { variant: 'success' });
    setStatus('YouTube cookies 已上传', 'success');
  } catch (e) {
    setStatus(`上传失败：${e.message}`, 'error');
  }
}

async function uploadBilibiliCookies() {
  const fileInput = $('bilibili_cookies_file');
  const file = fileInput?.files?.[0];
  if (!file) {
    setStatus('先选一个 Bilibili cookies.txt 文件', 'error');
    return;
  }

  const formData = new FormData();
  formData.append('file', file);

  try {
    setStatus('上传 Bilibili cookies.txt…', 'loading');
    const res = await fetch('/api/upload/bilibili-cookies', {
      method: 'POST',
      body: formData,
      cache: 'no-store'
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `upload failed (${res.status})`);
    await loadConfig();
    renderSummary([
      { label: '当前状态', value: 'Bilibili cookies 已上传', success: true, highlight: true },
      { label: '保存路径', value: data?.path || '/app/data/cookies/bilibili.cookies.txt' },
      { label: '文件大小', value: `${Number(data?.size || 0)} bytes` },
      { label: '下一步', value: '重新贴 Bilibili 链接解析或下载；它会自动带 cookies。' },
    ], { variant: 'success' });
    setStatus('Bilibili cookies 已上传', 'success');
  } catch (e) {
    setStatus(`上传失败：${e.message}`, 'error');
  }
}

async function retryJob(jobId, btn) {
  if (!jobId) return;
  const lock = lockBtn(btn, '重试中…');
  if (lock === 'busy') return;
  try {
    setStatus('重新创建任务…', 'loading');
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/retry`, {}, 30000);
    await refreshJobs();
    await refreshHistoryIfOpen();
    const newJobId = data?.new_job?.id || '未知';
    setStatus(`已重试，新的任务编号：${newJobId}`, 'success');
  } catch (e) {
    toast(`重试失败：${e.message}`, 'error');
    setStatus(`重试失败：${e.message}`, 'error');
  } finally {
    unlockBtn(lock);
  }
}

async function deleteJob(jobId, btn) {
  if (!jobId) return;
  const lock = lockBtn(btn, '删除中…');
  if (lock === 'busy') return;
  try {
    setStatus('删除任务…', 'loading');
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/delete`, {}, 20000);
    await refreshJobs();
    await refreshHistoryIfOpen();
    setStatus(data?.cancelling ? '已请求取消任务' : '任务已删除', 'success');
  } catch (e) {
    toast(`删除失败：${e.message}`, 'error');
    setStatus(`删除失败：${e.message}`, 'error');
  } finally {
    unlockBtn(lock);
  }
}

async function clearHistory(btn) {
  const lock = lockBtn(btn, '清空中…');
  if (lock === 'busy') return;
  try {
    setStatus('清空历史…', 'loading');
    const data = await api('/api/jobs/clear-history', {}, 20000);
    await refreshJobs();
    await refreshHistoryIfOpen();
    setStatus(`已清空 ${Number(data?.removed || 0)} 条历史`, 'success');
  } catch (e) {
    toast(`清空失败：${e.message}`, 'error');
    setStatus(`清空失败：${e.message}`, 'error');
  } finally {
    unlockBtn(lock);
  }
}

function setTaskFilter(filter) {
  state.taskFilter = filter || 'active';
  if (!dom.taskStatusTabs) return;
  dom.taskStatusTabs.querySelectorAll('[data-task-filter]').forEach(button => {
    button.classList.toggle('active', button.dataset.taskFilter === state.taskFilter);
  });
}

function getTaskFilterJobs(groups) {
  switch (state.taskFilter) {
    case 'queued':
      return groups.queuedJobs;
    case 'failed':
      return groups.failedJobs;
    case 'done':
      return groups.doneJobs;
    case 'cancelled':
      return groups.cancelledJobs;
    case 'retried':
      return groups.retriedJobs;
    case 'active':
    default:
      return groups.activeJobs;
  }
}

function taskFilterLabel(filter) {
  const map = {
    active: '下载中任务',
    queued: '等待中任务',
    failed: '失败任务',
    done: '已完成任务',
    cancelled: '已取消任务',
    retried: '已重试任务',
  };
  return map[filter] || '任务';
}

function taskFilterEmptyText(filter) {
  const map = {
    active: '当前没有下载中的任务。',
    queued: '当前没有等待中的任务。',
    failed: '当前没有失败任务。',
    done: '当前没有已完成任务。',
    cancelled: '当前没有已取消任务。',
    retried: '当前没有已重试任务。',
  };
  return map[filter] || '当前没有任务。';
}

function setHistoryFilter(filter) {
  state.historyFilter = filter || 'all';
  if (!dom.historyTabs) return;
  dom.historyTabs.querySelectorAll('[data-filter]').forEach(button => {
    button.classList.toggle('active', button.dataset.filter === state.historyFilter);
  });
  // 切换 tab 重置到第一页；面板打开时立即重新加载
  if (isHistoryPanelOpen()) {
    loadHistoryPage({ reset: true });
  }
}

function jobStatusText(job) {
  const statusMap = {
    queued: '排队中',
    downloading: '下载中',
    done: '已完成',
    failed: '失败',
    cancelled: '已取消',
    retried: '已重试',
  };
  return statusMap[job?.status] || '未知状态';
}

function humanizeJobMeta(job) {
  const raw = String(job?.status_text || '').trim();
  if (!raw) return '';
  return raw
    .replace(/^正在下载…\s*/g, '')
    .replace(/^激进模式下载中…\s*/g, '正在并发抓分片 · ')
    .replace(/^开始抓取视频（带 cookies）\s*·\s*/g, '开始抓取视频（带登录态） · ')
    .replace(/^开始抓取视频\s*·\s*/g, '开始抓取视频 · ')
    .replace(/^开始直连下载\s*·\s*/g, '开始直连下载 · ')
    .replace(/^开始下载\s*·\s*/g, '开始下载 · ')
    .replace(/^已开始下载视频/g, '已开始下载视频')
    .replace(/^主方案失败，已切到兼容下载\s*·\s*/g, '主方案失败，已切到兼容下载 · ')
    .replace(/^排队中\s*·\s*/g, '')
    .replace(/\b并发槽\s*/g, '下载槽位 ')
    .replace(/\b分片\s*/g, '已完成分片 ')
    .replace(/\b视频进度\s*/g, '视频进度 ')
    .replace(/\b已下载\s*/g, '已下载 ')
    .replace(/\b速度\s*/g, '下载速度 ')
    .replace(/\b下载速度\s+/g, '下载速度 ')
    .replace(/\b总大小\s*/g, '总大小 ')
    .replace(/\b剩余\s*/g, '剩余 ')
    .replace(/当前并行 /g, '当前下载槽位 ')
    .replace(/当前下载槽位 /g, '当前下载槽位 ')
    .replace(/，前面还有 /g, '，前面还有 ');
}

function formatRelativeDuration(ms) {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) return `${hours}小时${String(minutes).padStart(2, '0')}分`;
  if (minutes > 0) return `${minutes}分${String(seconds).padStart(2, '0')}秒`;
  return `${seconds}秒`;
}

function parseIsoTime(value) {
  if (!value) return null;
  const ts = Date.parse(String(value));
  return Number.isNaN(ts) ? null : ts;
}

function formatJobTime(job) {
  const now = Date.now();
  const createdAt = parseIsoTime(job?.created_at);
  const startedAt = parseIsoTime(job?.started_at);
  const finishedAt = parseIsoTime(job?.finished_at);
  const updatedAt = parseIsoTime(job?.updated_at);

  if (job?.status === 'downloading' && startedAt) {
    return `已运行 ${formatRelativeDuration(now - startedAt)}`;
  }
  if (job?.status === 'queued' && createdAt) {
    return `已等待 ${formatRelativeDuration(now - createdAt)}`;
  }
  if ((job?.status === 'done' || job?.status === 'failed' || job?.status === 'cancelled') && finishedAt) {
    const finishedAgo = formatRelativeDuration(now - finishedAt);
    if (startedAt) {
      return `${finishedAgo}前 · 耗时 ${formatRelativeDuration(finishedAt - startedAt)}`;
    }
    return `${finishedAgo}前`;
  }
  if (updatedAt) {
    return `${formatRelativeDuration(now - updatedAt)}前更新`;
  }
  if (createdAt) {
    return `${formatRelativeDuration(now - createdAt)}前创建`;
  }
  return '';
}

function jobSortTimestamp(job) {
  return parseIsoTime(job?.updated_at) || parseIsoTime(job?.finished_at) || parseIsoTime(job?.started_at) || parseIsoTime(job?.created_at) || 0;
}

function sortJobsByRecent(jobs = []) {
  return [...jobs].sort((a, b) => jobSortTimestamp(b) - jobSortTimestamp(a));
}

function summarizeSource(job) {
  const source = String(job?.source_url || '');
  if (!source) return '';
  try {
    const url = new URL(source);
    return `${url.hostname}${url.pathname !== '/' ? url.pathname : ''}`;
  } catch {
    return source;
  }
}

function truncateText(value, max = 120) {
  const text = String(value || '');
  if (text.length <= max) return text;
  return `${text.slice(0, max - 1)}…`;
}

function buildJobCard(job, { compact = false } = {}) {
  const status = job?.status || 'queued';
  const progress = Math.max(0, Math.min(100, Number(job.progress ?? 0)));
  const sourceSummary = truncateText(summarizeSource(job), compact ? 52 : 88);
  const metaText = truncateText(humanizeJobMeta(job), compact ? 92 : 160);
  const retryMeta = Number(job?.retry_count || 0) > 0 ? ` · 第 ${Number(job.retry_count)} 次重试` : '';
  const errorText = job?.error ? truncateText(job.error, compact ? 120 : 240) : '';
  const actionLabel = status === 'downloading' ? '取消' : '删除';
  const retryButton = status === 'failed'
    ? `<button class="btn btn-inline btn-secondary-lite" data-job-id="${escapeHtml(job.id || '')}" data-action="retry" onclick="retryJob('${escapeHtml(job.id || '')}', this)">重试</button>`
    : '';

  return `
    <article class="job ${compact ? 'job-compact' : ''} job-status-${escapeHtml(status)}">
      <div class="job-top">
        <strong title="${escapeHtml(job.output || '未命名文件')}">${escapeHtml(job.output || '未命名文件')}</strong>
        <span>${escapeHtml(formatJobTime(job))}</span>
      </div>
      <div class="job-status-row">
        <span class="job-badge ${escapeHtml(status)}">${escapeHtml(jobStatusText(job))}</span>
        <span class="job-progress-text">${progress}%</span>
      </div>
      <div class="job-progress"><div class="job-progress-bar ${escapeHtml(status)}" style="width:${progress}%"></div></div>
      <div class="job-meta-grid">
        <div class="job-meta-text" title="${escapeHtml(job.status_text || '')}">${escapeHtml(metaText + retryMeta)}</div>
        ${sourceSummary ? `<div class="job-source" title="${escapeHtml(job.source_url || '')}">${escapeHtml(sourceSummary)}</div>` : ''}
      </div>
      ${errorText ? `<div class="job-error" title="${escapeHtml(job.error)}">${escapeHtml(errorText)}</div>` : ''}
      <div class="job-actions">
        ${retryButton}
        <button class="btn btn-inline btn-danger" data-job-id="${escapeHtml(job.id || '')}" data-action="delete" onclick="deleteJob('${escapeHtml(job.id || '')}', this)">${actionLabel}</button>
      </div>
    </article>
  `;
}

function captureBusyButtons(container) {
  const busy = [];
  if (!container) return busy;
  container.querySelectorAll('button[disabled][data-action]').forEach(btn => {
    const jid = btn.getAttribute('data-job-id');
    const action = btn.getAttribute('data-action');
    if (jid && action) busy.push({ jid, action, busyText: btn.textContent });
  });
  return busy;
}

function restoreBusyButtons(container, busy) {
  (busy || []).forEach(({ jid, action, busyText }) => {
    const btn = container.querySelector(`button[data-job-id="${cssEscapeSelector(jid)}"][data-action="${action}"]`);
    if (btn) {
      btn.dataset.label = btn.textContent;
      btn.disabled = true;
      btn.textContent = busyText;
    }
  });
}

function renderJobList(container, jobs, { compact = false, emptyText = '还没有下载任务。', limit = jobs.length } = {}) {
  if (!container) return;
  // 重绘前记住正在 busy 的按钮（连点重试/删除），重绘后恢复，别被 1s 时钟/轮询击穿
  const busyButtons = captureBusyButtons(container);
  if (!jobs.length) {
    container.innerHTML = `<p class="muted">${escapeHtml(emptyText)}</p>`;
    return;
  }
  const visibleJobs = jobs.slice(0, limit);
  container.innerHTML = visibleJobs.map(job => buildJobCard(job, { compact })).join('');
  restoreBusyButtons(container, busyButtons);
}

function rerenderJobClocks() {
  // 每秒只重绘主任务面板（更新「已运行 X 秒」），绝不触碰历史分页，避免把已加载页覆盖回第一页
  if (!state.latestJobsSnapshot?.length) return;
  const taskGroups = groupJobs(sortJobsByRecent(state.latestJobsSnapshot));
  const taskJobs = getTaskFilterJobs(taskGroups);
  renderJobList(dom.taskJobs, taskJobs, {
    compact: true,
    emptyText: taskFilterEmptyText(state.taskFilter),
    limit: TASK_DISPLAY_LIMIT,
  });
}

function startJobClock() {
  if (state.jobClockTimer) return;
  state.jobClockTimer = setInterval(() => {
    rerenderJobClocks();
  }, 1000);
}

function handleVisibilityChange() {
  if (document.hidden) {
    // 页面隐藏时暂停时钟与轮询，避免后台空转
    if (state.jobClockTimer) {
      clearInterval(state.jobClockTimer);
      state.jobClockTimer = null;
    }
    if (state.jobsTimer) {
      clearTimeout(state.jobsTimer);
      state.jobsTimer = null;
    }
  } else {
    startJobClock();
    refreshJobs({ silent: true }).catch(() => {});
  }
}

function groupJobs(sortedJobs = []) {
  const activeJobs = sortedJobs.filter(job => DOWNLOADING_STATUSES.includes(job.status));
  const queuedJobs = sortedJobs.filter(job => QUEUED_STATUSES.includes(job.status));
  const historyJobs = sortedJobs.filter(job => !RUNNING_STATUSES.includes(job.status));
  const failedJobs = historyJobs.filter(job => job.status === 'failed');
  const doneJobs = historyJobs.filter(job => job.status === 'done');
  const cancelledJobs = historyJobs.filter(job => job.status === 'cancelled');
  const retriedJobs = historyJobs.filter(job => job.status === 'retried');
  return { activeJobs, queuedJobs, historyJobs, failedJobs, doneJobs, cancelledJobs, retriedJobs };
}

function computeCountsFromSnapshot(jobs = []) {
  const counts = { all: 0, active: 0, downloading: 0, queued: 0, failed: 0, done: 0, cancelled: 0, retried: 0 };
  for (const job of jobs) {
    counts.all += 1;
    if (RUNNING_STATUSES.includes(job.status)) counts.active += 1;
    if (job.status === 'downloading') counts.downloading += 1;
    else if (job.status === 'queued') counts.queued += 1;
    else if (job.status === 'failed') counts.failed += 1;
    else if (job.status === 'done') counts.done += 1;
    else if (job.status === 'cancelled') counts.cancelled += 1;
    else if (job.status === 'retried') counts.retried += 1;
  }
  return counts;
}

function updateTaskCountTags(counts = {}) {
  // 「下载中」页签列表只放 downloading，徽标必须用 downloading 数；active=queued+downloading 只用于聚合判断
  if (dom.activeCountTag) dom.activeCountTag.textContent = String(counts.downloading ?? 0);
  if (dom.queuedCountTag) dom.queuedCountTag.textContent = String(counts.queued ?? 0);
  if (dom.failedCountTag) dom.failedCountTag.textContent = String(counts.failed ?? 0);
  if (dom.doneCountTag) dom.doneCountTag.textContent = String(counts.done ?? 0);
  if (dom.cancelledCountTag) dom.cancelledCountTag.textContent = String(counts.cancelled ?? 0);
  if (dom.retriedCountTag) dom.retriedCountTag.textContent = String(counts.retried ?? 0);
}

function historyEmptyText(filter) {
  const map = {
    all: '还没有下载记录。',
    active: '当前没有活跃任务。',
    failed: '当前没有失败任务。',
    done: '当前没有已完成任务。',
    cancelled: '当前没有已取消任务。',
    retried: '当前没有已重试任务。',
  };
  return map[filter] || '还没有下载记录。';
}

function isHistoryPanelOpen() {
  return Boolean(dom.historyPanel && !dom.historyPanel.classList.contains('hidden'));
}

function updateHistorySummary() {
  if (!dom.historySummary) return;
  const filterMap = {
    all: '全部历史',
    active: '活跃任务',
    failed: '失败任务',
    done: '已完成任务',
    cancelled: '已取消任务',
  };
  const label = filterMap[state.historyFilter] || '全部历史';
  dom.historySummary.textContent = `${label} · 显示 ${state.historyJobs.length}/${state.historyTotal}`;
}

function updateLoadMoreButton() {
  if (!dom.historyLoadMoreWrap || !dom.historyLoadMore) return;
  const show = state.historyHasMore && state.historyJobs.length > 0;
  dom.historyLoadMoreWrap.classList.toggle('hidden', !show);
  dom.historyLoadMore.disabled = state.historyLoading;
  if (state.historyHasMore) {
    dom.historyLoadMore.textContent = `加载更多（已显示 ${state.historyJobs.length}/${state.historyTotal}）`;
  }
}

function renderHistoryJobs() {
  if (!dom.jobs) return;
  if (!(state.historyJobs || []).length) {
    dom.jobs.innerHTML = `<p class="muted">${escapeHtml(historyEmptyText(state.historyFilter))}</p>`;
  } else {
    dom.jobs.innerHTML = state.historyJobs.map(job => buildJobCard(job, { compact: false })).join('');
  }
  updateHistorySummary();
  updateLoadMoreButton();
}

async function loadHistoryPage({ reset = false } = {}) {
  // 切 tab/重新打开必须能抢占上一笔请求：旧响应回来时用 seq 丢弃，否则会把旧筛选结果盖到新 tab 上
  if (!reset && state.historyLoading) return;
  const seq = ++state.historySeq;
  state.historyLoading = true;
  const offset = reset ? 0 : state.historyOffset;
  try {
    const url = `/api/jobs/history?filter=${encodeURIComponent(state.historyFilter)}&offset=${offset}&limit=${HISTORY_PAGE_SIZE}`;
    const res = await fetch(url, { cache: 'no-store' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `request failed (${res.status})`);
    if (seq !== state.historySeq) return;
    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    if (reset) {
      state.historyJobs = jobs;
    } else {
      // 翻页期间有新任务完成/置顶时 offset 可能漂移：按 id 去重再追加
      const byId = new Map((state.historyJobs || []).map(job => [job.id, job]));
      jobs.forEach(job => byId.set(job.id, job));
      state.historyJobs = [...byId.values()];
    }
    state.historyOffset = offset + jobs.length;
    state.historyTotal = Number(data.total || 0);
    state.historyHasMore = Boolean(data.has_more);
    renderHistoryJobs();
  } catch (e) {
    if (seq === state.historySeq) toast(`历史加载失败：${e.message}`, 'error');
  } finally {
    if (seq === state.historySeq) {
      state.historyLoading = false;
      updateLoadMoreButton();
    }
  }
}

function loadMoreHistory() {
  loadHistoryPage({ reset: false });
}

function refreshHistoryIfOpen() {
  if (isHistoryPanelOpen()) {
    return loadHistoryPage({ reset: true });
  }
  return Promise.resolve();
}

async function refreshJobs({ silent = false } = {}) {
  try {
    // 任务列表仍用 /api/jobs 快照（活跃全量 + 最近 50 条非活跃），计数用 /api/jobs/summary 保证历史 >50 时准确
    const [res, summaryRes] = await Promise.all([
      fetch('/api/jobs', { cache: 'no-store' }),
      fetch('/api/jobs/summary', { cache: 'no-store' }),
    ]);
    const jobs = await res.json();
    state.latestJobsSnapshot = Array.isArray(jobs) ? jobs : [];
    const summaryData = await summaryRes.json().catch(() => ({}));
    const counts = summaryData?.counts || computeCountsFromSnapshot(state.latestJobsSnapshot);
    state.latestCounts = counts;

    const taskGroups = groupJobs(sortJobsByRecent(state.latestJobsSnapshot));
    const taskJobs = getTaskFilterJobs(taskGroups);

    renderJobList(dom.taskJobs, taskJobs, {
      compact: true,
      emptyText: taskFilterEmptyText(state.taskFilter),
      limit: TASK_DISPLAY_LIMIT,
    });

    updateTaskCountTags(counts);
    if (dom.taskCountTag) {
      dom.taskCountTag.textContent = `${Math.min(taskJobs.length, TASK_DISPLAY_LIMIT)} 条`;
    }
    if (dom.taskPanelSubtitle) {
      dom.taskPanelSubtitle.textContent = `${taskFilterLabel(state.taskFilter)} · 当前显示 ${Math.min(taskJobs.length, TASK_DISPLAY_LIMIT)} 条`;
    }

    if (!silent) {
      if (counts.downloading > 0) {
        setStatus(`任务刷新完成 · 下载中 ${counts.downloading} 个`, 'loading');
      } else if (counts.queued > 0) {
        setStatus(`任务刷新完成 · 等待中 ${counts.queued} 个`, 'loading');
      } else if (counts.failed > 0) {
        setStatus(`任务刷新完成 · 有 ${counts.failed} 个失败任务待处理`, 'error');
      } else {
        setStatus(`任务刷新完成 · ${taskFilterLabel(state.taskFilter)}`, 'success');
      }
    }
  } finally {
    // 重排 timer 放 finally：单次 fetch 异常不再断链，只要还有活跃任务就继续轮询
    if (state.jobsTimer) {
      clearTimeout(state.jobsTimer);
      state.jobsTimer = null;
    }
    const hasActive = (state.latestJobsSnapshot || []).some(
      job => RUNNING_STATUSES.includes(job.status) || QUEUED_STATUSES.includes(job.status));
    if (hasActive) {
      state.jobsTimer = setTimeout(() => refreshJobs({ silent: true }).catch(() => {}), 1500);
    }
  }
}

function toggleSettingsPanel(force) {
  if (!dom.settingsPanel) return;
  const shouldShow = typeof force === 'boolean' ? force : dom.settingsPanel.classList.contains('hidden');
  dom.settingsPanel.classList.toggle('hidden', !shouldShow);
}

function toggleHistoryPanel(force) {
  if (!dom.historyPanel) return;
  const shouldShow = typeof force === 'boolean' ? force : dom.historyPanel.classList.contains('hidden');
  dom.historyPanel.classList.toggle('hidden', !shouldShow);
  if (shouldShow) {
    // 打开面板时加载/刷新第一页
    loadHistoryPage({ reset: true });
  }
}

function bindEvents() {
  dom.streamList.addEventListener('click', (event) => {
    const button = event.target.closest('[data-stream-index]');
    if (!button) return;
    selectStream(Number(button.dataset.streamIndex));
  });

  dom.output.addEventListener('input', () => {
    if (dom.output.value.trim() !== state.autoFilledOutput) {
      state.autoFilledOutput = '';
    }
  });

  if (dom.taskStatusTabs) {
    dom.taskStatusTabs.addEventListener('click', (event) => {
      const button = event.target.closest('[data-task-filter]');
      if (!button) return;
      setTaskFilter(button.dataset.taskFilter);
      refreshJobs().catch(() => {});
    });
  }

  if (dom.historyTabs) {
    dom.historyTabs.addEventListener('click', (event) => {
      const button = event.target.closest('[data-filter]');
      if (!button) return;
      setHistoryFilter(button.dataset.filter);
    });
  }

  document.addEventListener('visibilitychange', handleVisibilityChange);
}

window.parseUrl = parseUrl;
window.downloadVideo = downloadVideo;
window.retryJob = retryJob;
window.deleteJob = deleteJob;
window.clearHistory = clearHistory;
window.loadMoreHistory = loadMoreHistory;
window.saveConfig = saveConfig;
window.uploadTwitterCookies = uploadTwitterCookies;
window.toggleSettingsPanel = toggleSettingsPanel;
window.toggleHistoryPanel = toggleHistoryPanel;

window.addEventListener('load', async () => {
  initDom();
  bindEvents();
  startJobClock();
  setTaskFilter(state.taskFilter);
  setHistoryFilter(state.historyFilter);
  try {
    await loadConfig();
  } catch (e) {
    // 配置读失败别静默：设置面板会停在空值，用户以为「配置丢了」
    setStatus(`加载配置失败：${e.message || e}`, 'error');
  }
  refreshJobs().catch((e) => setStatus(`加载任务列表失败：${e.message || e}`, 'error'));
});
