/* =========================================================================
 * 保存当前页内容图 — popup 逻辑层（Chrome MV3，原生 JS，无构建、无依赖）
 * v1.3.0
 * 核心流程：扫描当前网页正文图片 → 推送到自托管下载器 mt（POST /api/picture/push）
 *          → 轮询 GET /api/jobs 按 job.id 匹配任务状态 → 显示进度直到终态。
 * ========================================================================= */

/* ── DOM refs（新增 id 全部做空值判断，避免 UI 子任务未落地时抛错）── */
const logEl            = document.getElementById("log");
const saveBtn          = document.getElementById("saveBtn");
const scanBtn          = document.getElementById("scanBtn");
const exportBtn        = document.getElementById("exportBtn");
const cancelBtn        = document.getElementById("cancelBtn");
const copyFallbackBtn  = document.getElementById("copyFallbackBtn");
const folderInput      = document.getElementById("folder");
const mtBaseUrlInput   = document.getElementById("mtBaseUrl");
const mtTokenInput     = document.getElementById("mtToken");
const fallbackBox      = document.getElementById("fallbackBox");
const fallbackText     = document.getElementById("fallbackText");
const statusDot        = document.getElementById("statusDot");
const statusLabel      = document.getElementById("statusLabel");
const statusCount      = document.getElementById("statusCount");
const progressWrap     = document.getElementById("progressWrap");
const progressBar      = document.getElementById("progressBar");
const cancelRow        = document.getElementById("cancelRow");
// v1.3.0 新增：上次任务区 / 失败项区（元素可能尚不存在，全部用 ?. 或判空）
const lastJobBox       = document.getElementById("lastJobBox");
const lastJobText      = document.getElementById("lastJobText");
const trackJobBtn      = document.getElementById("trackJobBtn");
const clearJobBtn      = document.getElementById("clearJobBtn");
const failBox          = document.getElementById("failBox");
const failList         = document.getElementById("failList");

/* ── 顶部常量 ── */
// 站点优先级规则表（注入页面执行；tu.* 图床通常放原图，权重更高，行为与 v1.2.0 一致）
const TU_FULL_HOSTS = ["tu.ymawv.la"];   // 特定图床域名，最高优先级（4）
const TU_PREFIX     = "tu.";             // 以 tu. 开头的主机，次高优先级（3）

const MT_CONFIG_KEY = "mtEndpointConfig";   // mt 配置 {baseUrl, token}
const FOLDER_KEY    = "lastFolderName";     // 上次子目录名
const LAST_JOB_KEY  = "mtLastJob";          // 上次任务 {jobId, baseUrl, token, downloadDir, accepted, createdAt}
const DEFAULT_MT    = "http://127.0.0.1:9151";
const DEFAULT_FOLDER = "my-images";

const POLL_INTERVAL_MS = 5000;      // 轮询间隔
const MAX_POLL_MS      = 10 * 60 * 1000;  // 轮询超时上限 10 分钟
// mt 任务终态（实测：成功是 "done" 而非 "completed"；queued/downloading 为进行中）
const TERMINAL_STATUSES = ["done", "completed", "failed", "cancelled", "retried"];
const MAX_LOG_LINES    = 300;        // 日志条数上限，避免长任务轮询写卡弹窗

/* ── state ── */
let isRunning          = false;     // 并发锁（任何退出路径都必须回到 false）
let currentAbort       = null;      // 当前操作的 AbortController
let mtPollTimer        = null;      // 状态轮询定时器
let lastScanResult     = null;      // 最近一次扫描结果
let lastFallbackContent = "";       // 最近一次兜底文本
let currentJobRecord   = null;      // 上次任务的内存副本（对应 mtLastJob）
let logLines           = [];        // 日志行缓冲（配合上限截断）

/* ── helpers ── */
function log(msg) {
  logLines.push(String(msg));
  if (logLines.length > MAX_LOG_LINES) logLines = logLines.slice(-MAX_LOG_LINES);
  logEl.textContent = logLines.join("\n");
  logEl.scrollTop = logEl.scrollHeight;
}

function resetLog(msg = "开始处理...") {
  logLines = [String(msg)];
  logEl.textContent = msg;
}

function setStatus(state, label, count = "") {
  statusDot.className = "status-dot " + state;
  statusLabel.textContent = label;
  statusCount.textContent = count;
}

function setProgress(visible, pct = 0) {
  if (visible) {
    progressWrap.classList.add("active");
    progressBar.style.width = Math.min(100, Math.max(0, pct)) + "%";
  } else {
    progressWrap.classList.remove("active");
    progressBar.style.width = "0%";
  }
}

function setBusy(busy) {
  isRunning = busy;
  saveBtn.disabled   = busy;
  scanBtn.disabled   = busy;
  exportBtn.disabled = busy;
  folderInput.disabled = busy;
  if (mtBaseUrlInput) mtBaseUrlInput.disabled = busy;
  if (mtTokenInput)   mtTokenInput.disabled   = busy;
  copyFallbackBtn.disabled = false;
  cancelRow.classList.toggle("active", busy);
  if (!busy) {
    currentAbort = null;
    if (mtPollTimer) { clearTimeout(mtPollTimer); mtPollTimer = null; }
  }
}

function clampNum(v) {
  const n = Number(v);
  return Number.isFinite(n) ? Math.min(100, Math.max(0, n)) : 0;
}

/* ── storage ── */
async function storageGet(keys) {
  return new Promise((resolve) => {
    chrome.storage.local.get(keys, (result) => resolve(result || {}));
  });
}

async function storageSet(obj) {
  return new Promise((resolve) => {
    chrome.storage.local.set(obj, () => resolve());
  });
}

async function storageRemove(keys) {
  return new Promise((resolve) => {
    chrome.storage.local.remove(keys, () => resolve());
  });
}

/* ── config persistence ── */
async function loadMtConfig() {
  const result = await storageGet([MT_CONFIG_KEY]);
  const saved = result[MT_CONFIG_KEY] || {};
  return {
    baseUrl: String(saved.baseUrl || DEFAULT_MT),
    token:   String(saved.token || "")
  };
}

async function saveMtConfig() {
  const payload = {
    baseUrl: (mtBaseUrlInput?.value || DEFAULT_MT).trim() || DEFAULT_MT,
    token:   (mtTokenInput?.value || "").trim()
  };
  await storageSet({ [MT_CONFIG_KEY]: payload });
  return payload;
}

async function loadFolder() {
  const result = await storageGet([FOLDER_KEY]);
  return String(result[FOLDER_KEY] || DEFAULT_FOLDER);
}

async function saveFolder(name) {
  const cleaned = String(name || DEFAULT_FOLDER).trim() || DEFAULT_FOLDER;
  await storageSet({ [FOLDER_KEY]: cleaned });
  return cleaned;
}

async function initConfig() {
  const [mtCfg, folder] = await Promise.all([loadMtConfig(), loadFolder()]);
  if (mtBaseUrlInput) mtBaseUrlInput.value = mtCfg.baseUrl;
  if (mtTokenInput)   mtTokenInput.value   = mtCfg.token;
  folderInput.value = folder;
}

/* ── text utils ── */
function sanitizeFileName(name) {
  return String(name || "")
    .replace(/[\\/:*?"<>|]/g, "_")
    .replace(/\s+/g, "_")
    .slice(0, 120);
}

function normalizeFolder(folder) {
  return sanitizeFileName(folder || DEFAULT_FOLDER) || DEFAULT_FOLDER;
}

function shellEscapeSingle(value) {
  return String(value || "").replace(/'/g, `'"'"'`);
}

// 从图片 URL 解析扩展名，解析不到默认 .jpg（P1-5：兜底脚本输出文件缺扩展名）
function extOfUrl(url) {
  try {
    const m = new URL(url).pathname.match(/\.(png|jpe?g|gif|webp|bmp|svg|avif)(?:[?#]|$)/i);
    if (m) return "." + m[1].toLowerCase().replace("jpeg", "jpg");
  } catch (_) { /* ignore */ }
  return ".jpg";
}

/* ── fallback ── */
function buildFallbackContent(scan, folder) {
  const host  = sanitizeFileName(scan.host  || "site") || "site";
  const title = sanitizeFileName(scan.title || "page") || "page";
  const dir   = `${normalizeFolder(folder)}/${host}/${title}`;
  const links = scan.urls.map(item => item.url);
  const wgetLines = [
    `mkdir -p '${shellEscapeSingle(dir)}'`,
    ...links.map((url, i) =>
      `wget -c --content-disposition -O '${shellEscapeSingle(dir)}/${String(i + 1).padStart(3, "0")}${extOfUrl(url)}' '${shellEscapeSingle(url)}'`)
  ];
  const curlLines = [
    `mkdir -p '${shellEscapeSingle(dir)}'`,
    ...links.map((url, i) =>
      `curl -L --fail --output '${shellEscapeSingle(dir)}/${String(i + 1).padStart(3, "0")}${extOfUrl(url)}' '${shellEscapeSingle(url)}'`)
  ];
  return [
    `# Save Current Page Images fallback`,
    `# page: ${scan.pageUrl}`,
    `# total: ${links.length}`,
    "",
    "## URLS",
    ...links.map((url, i) => `${i + 1}. ${url}`),
    "",
    "## wget",
    ...wgetLines,
    "",
    "## curl",
    ...curlLines
  ].join("\n");
}

async function copyText(text) {
  if (!text) return false;
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    // clipboard API 失败——不回退到已废弃的 execCommand
    return false;
  }
}

async function showFallback(scan, folder, reason = "") {
  if (!scan?.urls?.length) return;
  lastFallbackContent = buildFallbackContent(scan, folder);
  fallbackText.value = lastFallbackContent;
  fallbackBox.classList.add("active");
  const copied = await copyText(lastFallbackContent);
  if (reason) log(reason);
  log(`已生成兜底内容：${scan.urls.length} 条链接${copied ? "，并已自动复制到剪贴板" : ""}`);
  log("兜底里同时带纯链接列表和 wget/curl 命令，浏览器直下不稳时可直接拿去跑。");
}

/* ── page scan ── */
async function getActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) throw new Error("没拿到当前标签页");
  return tab;
}

// 扫描页面正文图片（注入函数保持 v1.2.0 权重逻辑不变，仅把站点规则抽成顶部常量传入）
async function scanVisibleImagesOnPage(tabId) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    args: [{ tuFullHosts: TU_FULL_HOSTS, tuPrefix: TU_PREFIX }],
    func: (cfg) => {
      const normalizeUrl = (raw) => {
        if (!raw) return "";
        try { return new URL(raw, location.href).href; } catch (_) { return ""; }
      };
      const parseUrl = (raw) => {
        try { return new URL(raw, location.href); } catch (_) { return null; }
      };
      const isHttpUrl = (url) => /^https?:/i.test(url || "");
      const isImageLikeUrl = (url) => /\.(?:png|jpe?g|gif|webp|bmp|svg|avif)(?:[?#]|$)/i.test(url || "");

      const blockedUrlKeywords = ["emoji","smiley","smilies","/avatar/","uc_server/avatar.php","ads","doubleclick","googlesyndication"];
      const blockedClassKeywords = ["emoji","smiley","avatar","icon","logo","badge"];
      const blockedAncestorKeywords = ["tab","tabs","nav","navbar","menu","header","footer","sidebar","aside","breadcrumb","pager","pagination","toolbar","thumb","thumbnail","gallery-nav","banner","advert","ad-","ads","logo","icon","avatar","profile","author","comment","reply","signature"];
      const preferredContainerKeywords = ["content","main","article","post","thread","message","messagebody","postbody","viewthread","forum_content","read","detail","entry","rich_media","pic","image","img","photo","viewer"];
      const hardRejectTags = new Set(["HEADER","FOOTER","NAV","ASIDE"]);

      const getRectArea = (r) => Math.max(0,r.width||0)*Math.max(0,r.height||0);
      const isVisible = (el) => {
        if (!el?.isConnected) return false;
        const s = getComputedStyle(el);
        if (s.display==="none"||s.visibility==="hidden"||Number(s.opacity||1)===0) return false;
        const r = el.getBoundingClientRect();
        return !!(r.width && r.height);
      };
      const nodeText = (el) => {
        if (!el) return "";
        return [el.id,el.className,el.getAttribute?.("role"),el.getAttribute?.("aria-label"),el.getAttribute?.("data-role"),el.getAttribute?.("data-type")].filter(Boolean).join(" ").toLowerCase();
      };
      const hostPriority = (url) => {
        const h = parseUrl(url)?.hostname?.toLowerCase()||"";
        if (!h) return 0;
        if (cfg.tuFullHosts.some(host => h.includes(host))) return 4;
        if (h.startsWith(cfg.tuPrefix)) return 3;
        if (h===location.hostname.toLowerCase()) return 2;
        return 1;
      };
      const isBlockedByUrl = (url) => blockedUrlKeywords.some(w=>url.toLowerCase().includes(w));
      const collectAnchorHref = (el) => {
        const a=el.closest("a[href]"); if(!a) return "";
        const h=normalizeUrl(a.getAttribute("href")||a.href||"");
        return isHttpUrl(h)&&isImageLikeUrl(h)?h:"";
      };
      const getCandidates = (img) => [
        {url:normalizeUrl(img.currentSrc),source:"img.currentSrc"},
        {url:normalizeUrl(img.src),source:"img.src"},
        {url:normalizeUrl(img.getAttribute("data-src")),source:"img.data-src"},
        {url:normalizeUrl(img.getAttribute("data-original")),source:"img.data-original"},
        {url:normalizeUrl(img.getAttribute("data-lazy-src")),source:"img.data-lazy-src"},
        {url:normalizeUrl(img.getAttribute("file")),source:"img.file"},
        {url:normalizeUrl(img.getAttribute("zoomfile")),source:"img.zoomfile"},
        {url:collectAnchorHref(img),source:"anchor.href"}
      ].filter(x=>x.url&&isHttpUrl(x.url));
      const getAncestorInfo = (el) => {
        let d=0;
        for(let n=el;n&&n!==document.body;n=n.parentElement){
          if(!(n instanceof HTMLElement)) continue;
          if(hardRejectTags.has(n.tagName)) return {blocked:true,reason:n.tagName.toLowerCase()+" ancestor",depth:d};
          const t=nodeText(n);
          if(blockedAncestorKeywords.some(w=>t.includes(w))) return {blocked:true,reason:"ancestor kw:"+t.slice(0,120),depth:d};
          d++;
        }
        return {blocked:false,reason:"",depth:-1};
      };
      const scoreContainer = (el) => {
        if(!(el instanceof HTMLElement)||!isVisible(el)) return -Infinity;
        const r=el.getBoundingClientRect(),a=getRectArea(r);
        if(a<40000) return -Infinity;
        const t=nodeText(el);
        let s=0;
        if(el.tagName==="MAIN") s+=40;
        if(el.tagName==="ARTICLE") s+=28;
        if(el.id==="content"||el.classList.contains("content")) s+=20;
        if(preferredContainerKeywords.some(w=>t.includes(w))) s+=18;
        if(r.width>=innerWidth*.45) s+=18;
        if(r.height>=innerHeight*.28) s+=18;
        if(r.top<innerHeight*.75) s+=6;
        if(r.left<innerWidth*.35) s+=4;
        if(blockedAncestorKeywords.some(w=>t.includes(w))) s-=50;
        if(hardRejectTags.has(el.tagName)) s-=80;
        return s;
      };

      const allContainers=[document.body,...document.querySelectorAll("main,article,section,div,td")];
      const ranked=allContainers.map(el=>({el,score:scoreContainer(el)})).filter(x=>Number.isFinite(x.score)&&x.score>-20).sort((a,b)=>b.score-a.score);
      const preferred=ranked[0]?.el||document.body;
      const prefRect=preferred.getBoundingClientRect();
      const insidePref=(el)=>preferred===document.body||preferred.contains(el);
      const overlapsPref=(r)=>!(r.right<prefRect.left||r.left>prefRect.right||r.bottom<prefRect.top||r.top>prefRect.bottom);

      const seen=new Set(),items=[];
      const push=(item)=>{if(item?.url&&isHttpUrl(item.url)&&!seen.has(item.url)){seen.add(item.url);items.push(item);}};

      // img elements
      document.querySelectorAll("img").forEach(img=>{
        if(!(img instanceof HTMLImageElement)||!isVisible(img)) return;
        const r=img.getBoundingClientRect(),a=getRectArea(r);
        if(a<900) return;
        const own=(img.className+" "+img.id+" "+img.alt+" "+img.title).toLowerCase();
        if(blockedClassKeywords.some(w=>own.includes(w))) return;
        const ai=getAncestorInfo(img);
        if(ai.blocked) return;
        const cands=getCandidates(img).filter(x=>!isBlockedByUrl(x.url));
        if(!cands.length) return;
        const inside=insidePref(img),overlap=overlapsPref(r);
        const picked=cands.sort((a,b)=>hostPriority(b.url)-hostPriority(a.url))[0];
        const p=hostPriority(picked.url);
        if(!inside&&!overlap&&p<3) return;
        if(!inside&&!overlap&&a<40000) return;
        if(p<3&&a<3600) return;
        let score=a;
        if(inside) score+=2e8; else if(overlap) score+=1e8;
        score+=p*5e7;
        score-=ai.depth>=0?ai.depth*500:0;
        push({url:picked.url,source:picked.source,kind:"img",width:Math.round(r.width),height:Math.round(r.height),text:(img.alt||img.title||"").trim().slice(0,80),priority:p,inPreferredContainer:inside,score});
      });

      // background-image — use TreeWalker for early exit
      const tw=document.createTreeWalker(document.body,NodeFilter.SHOW_ELEMENT,{acceptNode:(el)=>{if(!(el instanceof HTMLElement)||!isVisible(el)) return NodeFilter.FILTER_REJECT;const r=el.getBoundingClientRect();return getRectArea(r)>=2500?NodeFilter.FILTER_ACCEPT:NodeFilter.FILTER_REJECT;}});
      let bgCount=0;
      while(tw.nextNode()&&bgCount<2500){
        const el=tw.currentNode;
        if(!(el instanceof HTMLElement)) continue;
        const ai=getAncestorInfo(el);
        if(ai.blocked) continue;
        const r=el.getBoundingClientRect(),a=getRectArea(r);
        const bg=getComputedStyle(el).backgroundImage;
        if(!bg||bg==="none") continue;
        bgCount++;
        [...bg.matchAll(/url\(["']?(.*?)["']?\)/g)].forEach(m=>{
          const url=normalizeUrl(m[1]);
          if(!isHttpUrl(url)||isBlockedByUrl(url)) return;
          const inside=insidePref(el),overlap=overlapsPref(r),p=hostPriority(url);
          if(!inside&&!overlap&&p<3) return;
          if(p<3&&a<12000) return;
          let score=a;
          if(inside) score+=2e8; else if(overlap) score+=1e8;
          score+=p*5e7;
          push({url,source:"background-image",kind:"background",width:Math.round(r.width),height:Math.round(r.height),text:(el.getAttribute("aria-label")||el.title||"").trim().slice(0,80),priority:p,inPreferredContainer:inside,score});
        });
      }

      items.sort((a,b)=>(b.score||0)-(a.score||0));
      const tuItems=items.filter(x=>x.priority>=3);
      const final=tuItems.length?tuItems:items;
      return {
        title:document.title||"page",host:location.hostname||"site",pageUrl:location.href,urls:final,
        debug:{totalImgs:document.images.length,visibleCandidates:items.length,finalCount:final.length,tuPreferredCount:tuItems.length,imgCount:final.filter(x=>x.kind==="img").length,bgCount:final.filter(x=>x.kind==="background").length,preferredContainerTag:preferred?.tagName||"BODY",preferredContainerId:preferred?.id||"",preferredContainerClass:preferred?.className||"",sampleSources:final.slice(0,12)}
      };
    }
  });
  return results?.[0]?.result;
}

/* ── doScan ── */
async function doScan({ reset = true } = {}) {
  if (reset) resetLog("开始扫描...");
  const tab = await getActiveTab();
  // P1-4：注入前校验协议，chrome://、扩展页、about:blank、PDF 无法注入
  if (!/^https?:/i.test(String(tab.url || ""))) {
    throw new Error("当前页面无法扫描：仅支持 http/https 网页（chrome:// 页、扩展页、空白页、PDF 等无法注入脚本）");
  }
  let data;
  try {
    data = await scanVisibleImagesOnPage(tab.id);
  } catch (err) {
    // 透出注入真实原因，避免吞掉权限/注入错误
    throw new Error(`页面脚本注入失败：${err?.message || err}（请确认扩展已授予该页面访问权限）`);
  }
  if (!data) throw new Error("页面扫描失败");
  lastScanResult = { ...data, tabId: tab.id };
  const { host, pageUrl, urls, debug } = data;
  log(`站点：${host}`);
  log(`页面：${pageUrl}`);
  log(`找到 ${urls.length} 张候选内容图`);
  if (debug) {
    log(`明细：img ${debug.imgCount}，background ${debug.bgCount}，页面总 img ${debug.totalImgs}`);
    log(`正文容器：${debug.preferredContainerTag}#${debug.preferredContainerId}.${String(debug.preferredContainerClass||"").trim()||"(no-class)"}`);
    log(`tu.* 命中：${debug.tuPreferredCount}，候选：${debug.visibleCandidates}，保留：${debug.finalCount}`);
    debug.sampleSources.slice(0,6).forEach((item,i)=>log(`样本${i+1}: ${item.source} | 优先级${item.priority} | ${item.width}x${item.height}`));
  }
  if (!urls.length) log("没有找到可下载图片，请等图片解密/加载完成后再试。");
  return lastScanResult;
}

/* ── MT push with retry ── */
async function pushToMt(mtConfig, payload, signal) {
  const baseUrl = String(mtConfig?.baseUrl || DEFAULT_MT).trim().replace(/\/+$/, "");
  const headers = { "Content-Type": "application/json" };
  const token = String(mtConfig?.token || "").trim();
  if (token) headers["X-MT-Token"] = token;

  const res = await fetch(`${baseUrl}/api/picture/push`, {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
    signal
  });

  let data = null;
  try { data = await res.json(); } catch (_) { data = null; }
  if (!res.ok) {
    // detail 可能是字符串或数组（422 校验失败），统一转成可读文案
    const detail = Array.isArray(data?.detail)
      ? data.detail.map(x => String(x?.msg || x)).join("；")
      : (data?.detail || data?.message || `HTTP ${res.status}`);
    throw new Error(String(detail));
  }
  return data || { ok: true };
}

async function pushToMtWithRetry(mtConfig, payload, maxRetries = 3) {
  let lastErr;
  for (let attempt = 1; attempt <= maxRetries; attempt++) {
    if (currentAbort?.signal.aborted) throw new Error("已取消");
    try {
      return await pushToMt(mtConfig, payload, currentAbort?.signal);
    } catch (err) {
      lastErr = err;
      if (err.name === "AbortError" || currentAbort?.signal.aborted) throw new Error("已取消");
      const isNetworkErr = /network|fetch|timeout|failed|ECONN/i.test(err.message);
      if (!isNetworkErr || attempt >= maxRetries) throw err;
      const delay = Math.min(1000 * Math.pow(2, attempt - 1), 8000);
      log(`MT 推送失败 (${attempt}/${maxRetries})，${(delay/1000).toFixed(0)}s 后重试...`);
      await new Promise(r => setTimeout(r, delay));
    }
  }
  throw lastErr;
}

/* ── 上次任务区（P0-2：MV3 弹窗关闭即销毁，靠 mtLastJob 续跟）── */
function renderLastJob(saved) {
  if (lastJobBox) lastJobBox.classList.add("active");
  if (lastJobText) lastJobText.textContent = `任务 ${saved.jobId} · ${saved.accepted} 张 · ${saved.downloadDir}`;
}

function hideLastJob() {
  if (lastJobBox) lastJobBox.classList.remove("active");
  if (lastJobText) lastJobText.textContent = "";
}

async function clearLastJob() {
  currentJobRecord = null;
  await storageRemove([LAST_JOB_KEY]);
  hideLastJob();
  clearFailures();
}

function resumeLastJob(saved) {
  const rec = saved || currentJobRecord;
  if (!rec?.jobId) return;
  if (isRunning) return;
  currentAbort = new AbortController();
  resetLog("恢复跟踪上次任务...");
  setBusy(true);
  setProgress(false);
  setStatus("running", "跟踪中...");
  const mtConfig = { baseUrl: rec.baseUrl || DEFAULT_MT, token: rec.token || "" };
  log(`继续跟踪任务 ${rec.jobId}（${rec.accepted} 张，目录 ${rec.downloadDir}）`);
  pollMtJob(mtConfig, rec.jobId, { resume: true });
}

async function initLastJob() {
  const saved = (await storageGet([LAST_JOB_KEY]))[LAST_JOB_KEY];
  if (!saved?.jobId) return;
  currentJobRecord = saved;
  renderLastJob(saved);
  log(`检测到上次任务 ${saved.jobId}（${saved.accepted} 张），自动继续跟踪...`);
  resumeLastJob(saved);
}

/* ── 失败项区 ── */
function showFailures(items) {
  if (!failBox || !failList) return;
  failList.innerHTML = "";
  const list = Array.isArray(items) ? items : (items ? [items] : []);
  if (!list.length) { failBox.classList.remove("active"); return; }
  list.forEach((it) => {
    const li = document.createElement("li");
    li.textContent = String(it);
    failList.appendChild(li);
  });
  failBox.classList.add("active");
}

function clearFailures() {
  if (!failBox || !failList) return;
  failList.innerHTML = "";
  failBox.classList.remove("active");
}

/* ── MT status polling（GET /api/jobs 按 id 匹配；旧版单任务查询接口已下线）── */
async function pollMtJob(mtConfig, jobId, { resume = false } = {}) {
  const baseUrl = String(mtConfig?.baseUrl || DEFAULT_MT).trim().replace(/\/+$/, "");
  const headers = {};
  const token = String(mtConfig?.token || "").trim();
  if (token) headers["X-MT-Token"] = token;

  const startAt = Date.now();
  let attempts = 0;
  let missingLogged = false;   // “尚未出现”只打一次，避免刷屏
  let errLogged = false;       // 查询出错只打一次

  const findJob = async () => {
    const res = await fetch(`${baseUrl}/api/jobs`, { headers, signal: currentAbort?.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const jobs = await res.json();
    if (!Array.isArray(jobs)) return null;
    return jobs.find(j => String(j?.id) === String(jobId)) || null;
  };

  // 终态/超时统一收尾：停轮询、解锁按钮（任何退出路径都不能永久 busy）
  // keepRecord=true 时保留 mtLastJob，用户可稍后点“继续跟踪”恢复（超时、取消走这条）
  const finish = async (state, label, count, logMsg, keepRecord = false) => {
    setProgress(false);
    setStatus(state, label, count);
    if (logMsg) log(logMsg);
    if (!keepRecord) await clearLastJob();
    setBusy(false);
  };

  const schedule = (delay = POLL_INTERVAL_MS) => {
    if (!isRunning || currentAbort?.signal.aborted) return;
    mtPollTimer = setTimeout(poll, delay);
  };

  const poll = async () => {
    if (!isRunning || currentAbort?.signal.aborted) return;   // 用户取消 / 弹窗销毁
    if (Date.now() - startAt > MAX_POLL_MS) {
      await finish("warn", "轮询超时", "", "MT 状态轮询超过 10 分钟，已停止跟踪；任务仍在 mt 端运行，可稍后点“继续跟踪”或重新推送。", true);
      return;
    }
    attempts++;
    try {
      const job = await findJob();
      if (!job) {
        if (!missingLogged) { missingLogged = true; log("任务尚未出现在 mt 列表，继续等待..."); }
        schedule();
        return;
      }
      missingLogged = false;
      errLogged = false;

      const st = String(job.status || "");
      const progress = clampNum(job.progress);
      const imageCount = Number(job.image_count) || 0;
      const savedFiles = Array.isArray(job.saved_files)
        ? job.saved_files.length
        : (Number(job.saved_files) || 0);
      const statusText = String(job.status_text || "");

      if (TERMINAL_STATUSES.includes(st)) {
        if (st === "done" || st === "completed") {
          setProgress(true, 100);
          setStatus("success", statusText || "MT 下载完成", imageCount ? `${savedFiles}/${imageCount}` : `${savedFiles} 张`);
          log(`MT 任务完成：成功 ${savedFiles}${imageCount ? `/${imageCount}` : ""}${job.error ? `，出错信息：${job.error}` : ""}`);
        } else if (st === "cancelled") {
          setStatus("idle", statusText || "已取消");
          log("MT 任务已取消");
        } else { // failed / retried
          setStatus("error", statusText || "MT 任务失败");
          log(`MT 任务失败：${job.error || statusText || st}`);
          if (job.error) showFailures([job.error]);
        }
        await clearLastJob();
        setBusy(false);
        return;
      }

      // 进行中：用 status_text / progress / saved_files 驱动 UI
      setProgress(true, progress);
      setStatus("running", statusText || "MT 下载中", imageCount ? `${savedFiles}/${imageCount}` : "");
      schedule();
    } catch (err) {
      if (err.name === "AbortError" || currentAbort?.signal.aborted) return;   // 用户取消
      if (!errLogged) { errLogged = true; log(`查询任务状态出错（${err?.message || err}），稍后重试...`); }
      schedule();
    }
  };

  mtPollTimer = setTimeout(poll, resume ? 500 : 3000);
}

/* ── cancel（P2-9：abort 请求 + 停定时器 + 解锁 + 状态栏“已取消”）── */
function cancelOperation() {
  if (currentAbort) currentAbort.abort();
  if (mtPollTimer) { clearTimeout(mtPollTimer); mtPollTimer = null; }
  log("⏹ 操作已取消（mt 端任务不受影响，可通过“继续跟踪”恢复）");
  setStatus("idle", "已取消");
  setProgress(false);
  setBusy(false);
}

/* ── scanOnly ── */
async function scanOnly() {
  if (isRunning) return;
  currentAbort = new AbortController();
  setBusy(true);
  setProgress(false);
  setStatus("running", "扫描中...");
  try {
    await doScan({ reset: true });
    setStatus("success", "扫描完成", `${lastScanResult?.urls?.length || 0} 张`);
    setBusy(false);
  } catch (err) {
    if (err.message === "已取消") { setBusy(false); return; }
    log(`扫描失败：${err?.message || err}`);
    setStatus("error", "扫描失败");
    setBusy(false);
  }
}

/* ── exportLinks ── */
async function exportLinks() {
  if (isRunning) return;
  currentAbort = new AbortController();
  setBusy(true);
  setProgress(false);
  setStatus("running", "导出中...");
  try {
    resetLog("开始导出链接...");
    const scan = await doScan({ reset: false });
    if (!scan?.urls?.length) { setBusy(false); return; }
    const folder = normalizeFolder((folderInput.value || DEFAULT_FOLDER).trim());
    const text = scan.urls.map((item, i) => `${i + 1}. ${item.url}`).join("\n");
    const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
    const objectUrl = URL.createObjectURL(blob);
    const host  = sanitizeFileName(scan.host  || "site") || "site";
    const title = sanitizeFileName(scan.title || "page") || "page";
    const filename = `${folder}/${host}/${title}/current-page-image-links.txt`;
    await chrome.downloads.download({ url: objectUrl, filename, conflictAction: "uniquify", saveAs: false });
    log(`已导出 ${scan.urls.length} 条链接 → ${filename}`);
    await showFallback(scan, folder, "已同步生成可复制兜底文本");
    setStatus("success", "导出完成", `${scan.urls.length} 条`);
    setBusy(false);
  } catch (err) {
    if (err.message === "已取消") { setBusy(false); return; }
    log(`导出失败：${err?.message || err}`);
    setStatus("error", "导出失败");
    setBusy(false);
  }
}

/* ── build payload（P1-8：自定义子目录时让 pageTitle 也取用户输入）── */
function buildMtReservedPayload(scan, folder) {
  const cleanFolder = normalizeFolder(folder);
  // mt 的 resolve_picture_subdir_name 是 pageTitle 优先，插件总发 pageTitle=document.title，
  // 导致用户填的“图片子目录名”被忽略；这里用户自定义时把 pageTitle 一并改成目录名。
  const customSubdir = cleanFolder && cleanFolder !== DEFAULT_FOLDER;
  return {
    source: "save-page-images-extension",
    pageUrl: scan.pageUrl,
    pageTitle: customSubdir ? cleanFolder : scan.title,
    pageHost: scan.host,
    suggestedSubdir: cleanFolder,
    referer: scan.pageUrl,
    links: (scan.urls || []).map(item => ({
      url: item.url,
      source: item.source || "unknown",
      width: item.width || 0,
      height: item.height || 0,
      priority: item.priority || 0,
      kind: item.kind || "img"
    }))
  };
}

/* ── scanAndDownload (main flow) ── */
async function scanAndDownload() {
  if (isRunning) { log("已有任务在运行，请等待完成或取消"); return; }

  currentAbort = new AbortController();
  resetLog("开始处理...");
  fallbackBox.classList.remove("active");
  fallbackText.value = "";
  lastFallbackContent = "";
  setBusy(true);
  setProgress(false);
  setStatus("running", "扫描中...");

  try {
    // persist folder
    const folder = normalizeFolder(await saveFolder(folderInput.value || DEFAULT_FOLDER));

    // scan
    const scan = await doScan({ reset: false });
    if (!scan?.urls?.length) { setBusy(false); setStatus("idle", "无图片"); return; }

    setStatus("running", "推送中...", `${scan.urls.length} 张`);

    // save mt config + push with retry
    const mtConfig = await saveMtConfig();
    const payload = buildMtReservedPayload(scan, folder);

    log(`准备推送 ${scan.urls.length} 张到 mt → ${mtConfig.baseUrl}`);
    log(`子目录：photo/${payload.suggestedSubdir}/`);

    const result = await pushToMtWithRetry(mtConfig, payload);
    const accepted    = Number(result?.accepted || payload.links.length || 0);
    const jobId       = result?.job?.id;
    const downloadDir = result?.download_dir || `photo/${payload.suggestedSubdir}`;

    log(`MT 已接收：${accepted} 张`);
    // 真值：始终打印 mt 返回的实际输出目录
    log(`mt 实际输出目录：${downloadDir}`);

    if (jobId) {
      log(`任务 ID：${jobId}`);
      // P0-2：持久化最近任务，弹窗关闭后打开可自动续跟
      currentJobRecord = {
        jobId, baseUrl: mtConfig.baseUrl, token: mtConfig.token,
        downloadDir, accepted, createdAt: Date.now()
      };
      await storageSet({ [LAST_JOB_KEY]: currentJobRecord });
      renderLastJob(currentJobRecord);
      setStatus("running", "MT 下载中...", `0/${accepted}`);
      pollMtJob(mtConfig, jobId);   // 终态/超时/取消时由 poll 负责 setBusy(false)
    } else {
      setStatus("success", "已推送", `${accepted} 张`);
    }

    await showFallback(scan, folder, "已同步推送 mt；同时保留兜底导出内容");

    if (!jobId) {
      setBusy(false);
      setStatus("success", "完成", `${accepted} 张`);
    }
    // 有 jobId 时：setBusy(false) 由轮询回调或用户取消触发，保证永不永久 busy
  } catch (err) {
    if (err.message === "已取消") { setBusy(false); return; }
    log(`执行失败：${err?.message || err}`);
    setStatus("error", "推送失败");
    if (lastScanResult?.urls?.length) {
      await showFallback(lastScanResult, folderInput.value || DEFAULT_FOLDER, "插件流程异常，已直接切到兜底模式");
    }
    setBusy(false);
  }
}

/* ── init ── */
cancelBtn.addEventListener("click", cancelOperation);
copyFallbackBtn?.addEventListener("click", async () => {
  const ok = await copyText(lastFallbackContent || fallbackText.value || "");
  log(ok ? "兜底内容已复制到剪贴板" : "复制失败，请手动全选兜底文本");
});

// persist config on change
if (mtBaseUrlInput) {
  mtBaseUrlInput.addEventListener("change", saveMtConfig);
  mtBaseUrlInput.addEventListener("blur", saveMtConfig);
}
if (mtTokenInput) {
  mtTokenInput.addEventListener("change", saveMtConfig);
  mtTokenInput.addEventListener("blur", saveMtConfig);
}
if (folderInput) {
  folderInput.addEventListener("change", () => saveFolder(folderInput.value));
}

// 上次任务区按钮（元素可能尚不存在，用 ?.）
trackJobBtn?.addEventListener("click", () => resumeLastJob());
clearJobBtn?.addEventListener("click", async () => {
  await clearLastJob();
  log("已清除上次任务记录");
});

scanBtn.addEventListener("click", scanOnly);
exportBtn.addEventListener("click", exportLinks);
saveBtn.addEventListener("click", scanAndDownload);

initConfig();
setStatus("idle", "就绪");
initLastJob();
