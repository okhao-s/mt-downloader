/* ── DOM refs ── */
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

/* ── state ── */
let activePort      = null;
let activeJobId     = null;
let lastRenderedTs  = "";
let seenFailureKeys = new Set();
let lastScanResult  = null;
let lastFallbackContent = "";

let isRunning          = false;    // 并发锁
let currentAbort       = null;     // AbortController
let mtPollTimer        = null;     // 状态轮询定时器

/* ── storage keys ── */
const MT_CONFIG_KEY = "mtEndpointConfig";
const FOLDER_KEY    = "lastFolderName";
const DEFAULT_MT    = "http://127.0.0.1:9151";

/* ── helpers ── */
function log(msg) {
  logEl.textContent += `\n${msg}`;
  logEl.scrollTop = logEl.scrollHeight;
}

function resetLog(msg = "开始处理...") {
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
  return String(result[FOLDER_KEY] || "my-images");
}

async function saveFolder(name) {
  const cleaned = String(name || "my-images").trim() || "my-images";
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
  return sanitizeFileName(folder || "my-images") || "my-images";
}

function shellEscapeSingle(value) {
  return String(value || "").replace(/'/g, `'"'"'`);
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
      `wget -c --content-disposition -O '${shellEscapeSingle(dir)}/${String(i + 1).padStart(3, "0")}' '${shellEscapeSingle(url)}'`)
  ];
  const curlLines = [
    `mkdir -p '${shellEscapeSingle(dir)}'`,
    ...links.map((url, i) =>
      `curl -L --fail --output '${shellEscapeSingle(dir)}/${String(i + 1).padStart(3, "0")}' '${shellEscapeSingle(url)}'`)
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
    // clipboard API failed — don't fall back to deprecated execCommand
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

async function scanVisibleImagesOnPage(tabId) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: () => {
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
        if (h.includes("tu.ymawv.la")) return 4;
        if (h.startsWith("tu.")) return 3;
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
  const data = await scanVisibleImagesOnPage(tab.id);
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
  if (!urls.length) log("没有找到可下载图片，确认页面已解密/加载完成后再试。");
  return lastScanResult;
}

/* ── MT push with retry ── */
async function pushToMt(mtConfig, payload, signal) {
  const baseUrl = String(mtConfig?.baseUrl || DEFAULT_MT).trim().replace(/\/$/, "");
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
    const detail = data?.detail || data?.message || `HTTP ${res.status}`;
    throw new Error(detail);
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

/* ── MT status polling ── */
async function pollMtJobStatus(mtConfig, jobId) {
  const baseUrl = String(mtConfig?.baseUrl || DEFAULT_MT).trim().replace(/\/$/, "");
  const headers = {};
  const token = String(mtConfig?.token || "").trim();
  if (token) headers["X-MT-Token"] = token;

  let attempts = 0;
  const maxAttempts = 120; // up to 10 min at 5s intervals

  const poll = async () => {
    if (!isRunning || currentAbort?.signal.aborted) return;
    if (attempts >= maxAttempts) { log("MT 状态轮询超时，已跳过"); return; }
    attempts++;
    try {
      const res = await fetch(`${baseUrl}/api/picture/status?job_id=${encodeURIComponent(jobId)}`, { headers, signal: currentAbort?.signal });
      if (!res.ok) { mtPollTimer = setTimeout(poll, 5000); return; }
      const data = await res.json();
      const done  = Number(data?.completed || data?.done || 0);
      const total = Number(data?.total || data?.links || 0);
      const failed = Number(data?.failed || 0);
      if (total > 0) {
        setProgress(true, (done / total) * 100);
        const status = failed > 0 ? "warn" : "running";
        setStatus(status, `MT 下载中 ${done}/${total}`, failed ? `失败 ${failed}` : "");
      }
      if (data?.status === "completed" || data?.status === "done") {
        setProgress(true, 100);
        setStatus("success", `MT 下载完成 ${done}/${total}`, failed ? `失败 ${failed}` : "");
        log(`MT 任务完成：${done} 成功${failed ? `，${failed} 失败` : ""}`);
        return;
      }
    } catch (_) { /* polling error, retry */ }
    mtPollTimer = setTimeout(poll, 5000);
  };

  mtPollTimer = setTimeout(poll, 3000); // start after 3s
}

/* ── cancel ── */
function cancelOperation() {
  if (currentAbort) currentAbort.abort();
  log("⚠ 操作已取消");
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
  lastRenderedTs = "";
  seenFailureKeys = new Set();
  activeJobId = null;
  try {
    await doScan({ reset: true });
    setStatus("success", `扫描完成`, `${lastScanResult?.urls?.length || 0} 张`);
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
  lastRenderedTs = "";
  seenFailureKeys = new Set();
  activeJobId = null;
  try {
    resetLog("开始导出链接...");
    const scan = await doScan({ reset: false });
    if (!scan?.urls?.length) { setBusy(false); return; }
    const folder = normalizeFolder((folderInput.value || "my-images").trim());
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

/* ── build payload ── */
function buildMtReservedPayload(scan, folder) {
  return {
    source: "save-page-images-extension",
    pageUrl: scan.pageUrl,
    pageTitle: scan.title,
    pageHost: scan.host,
    suggestedSubdir: normalizeFolder(folder),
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
  lastRenderedTs = "";
  seenFailureKeys = new Set();
  activeJobId = null;
  fallbackBox.classList.remove("active");
  fallbackText.value = "";
  lastFallbackContent = "";
  setBusy(true);
  setProgress(false);
  setStatus("running", "扫描中...");

  try {
    // persist folder
    const folder = normalizeFolder(await saveFolder(folderInput.value || "my-images"));

    // scan
    const scan = await doScan({ reset: false });
    if (!scan?.urls?.length) { setBusy(false); setStatus("idle", "无图片"); return; }

    setStatus("running", "推送中...", `${scan.urls.length} 张`);

    // save mt config + push with retry
    const mtConfig = await saveMtConfig();
    const payload = buildMtReservedPayload(scan, folder);
    window.__MT_RESERVED_PAYLOAD__ = payload;

    log(`准备推送 ${scan.urls.length} 张到 mt → ${mtConfig.baseUrl}`);
    log(`子目录：picture/${payload.suggestedSubdir}/`);

    const result = await pushToMtWithRetry(mtConfig, payload);
    const accepted   = Number(result?.accepted || payload.links.length || 0);
    const jobId      = result?.job?.id;
    const downloadDir = result?.download_dir || `picture/${payload.suggestedSubdir}`;

    log(`MT 已接收：${accepted} 张`);
    if (jobId) {
      log(`任务 ID：${jobId}`);
      log(`输出目录：${downloadDir}`);
      setStatus("running", "MT 下载中...", `0/${accepted}`);
      // start polling
      pollMtJobStatus(mtConfig, jobId);
    } else {
      log(`输出目录：${downloadDir}`);
      setStatus("success", "已推送", `${accepted} 张`);
    }

    await showFallback(scan, folder, "已同步推送 mt；同时保留兜底导出内容");

    if (!jobId) {
      setBusy(false);
      setStatus("success", "完成", `${accepted} 张`);
    }
    // if jobId present, setBusy(false) happens in poll callback or user cancel
  } catch (err) {
    if (err.message === "已取消") { setBusy(false); return; }
    log(`执行失败：${err?.message || err}`);
    setStatus("error", "推送失败");
    if (lastScanResult?.urls?.length) {
      await showFallback(lastScanResult, folderInput.value || "my-images", "插件流程异常，已直接切到兜底模式");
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

scanBtn.addEventListener("click", scanOnly);
exportBtn.addEventListener("click", exportLinks);
saveBtn.addEventListener("click", scanAndDownload);

initConfig();
setStatus("idle", "就绪");