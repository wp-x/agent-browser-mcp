// background.js - Cookie + CDP Bridge
chrome.runtime.onInstalled.addListener(() => {
  console.log('CDP Bridge installed');
  // Clean up legacy CSP-stripping rule left by older extension versions.
  if (chrome.declarativeNetRequest) {
    chrome.declarativeNetRequest.updateDynamicRules({ removeRuleIds: [9999] }).catch(() => {});
  }
});

function validateNavigationUrl(value) {
  if (typeof value !== 'string' || /[\u0000-\u001f\u007f]/.test(value)) throw new Error('Invalid navigation URL');
  let url;
  try { url = new URL(value); } catch (_) { throw new Error('Navigation URL must be absolute'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Navigation URL must use http(s) without credentials');
  }
  return url.href;
}

const getTabUrl = t => (t && (t.url || t.pendingUrl)) || '';

async function handleExtMessage(msg, sender) {
  if (msg.cmd === 'status') return { ok: true, data: status };
  if (msg.cmd === 'cookies') return await handleCookies(msg, sender);
  if (msg.cmd === 'cdp') return await handleCDP(msg, sender);
  if (msg.cmd === 'batch') return await handleBatch(msg, sender);
  if (msg.cmd === 'tabs') {
    try {
      if (msg.method === 'create') {
        const validatedUrl = validateNavigationUrl(msg.url);
        const tab = await chrome.tabs.create({
          url: validatedUrl,
          active: msg.active !== undefined ? msg.active : false,
          index: msg.index,
          windowId: msg.windowId,
          openerTabId: msg.openerTabId
        });
        await sendTabsUpdate();
        return { ok: true, data: { id: tab.id, url: getTabUrl(tab) || validatedUrl, title: tab.title } };
      }
      if (msg.method === 'switch') {
        const tab = await chrome.tabs.update(msg.tabId, { active: true });
        await chrome.windows.update(tab.windowId, { focused: true });
        return { ok: true };
      } else {
        const tabs = (await chrome.tabs.query({})).filter(t => isScriptable(getTabUrl(t)));
        const data = tabs.map(t => ({ id: t.id, url: getTabUrl(t), title: t.title, active: t.active, windowId: t.windowId }));
        return { ok: true, data };
      }
    } catch (e) { return { ok: false, error: e.message }; }
  }
  if (msg.cmd === 'management') {
    try {
      if (msg.method !== 'list') return { ok: false, error: 'Unsupported management method: ' + msg.method };
      const all = await chrome.management.getAll();
      return { ok: true, data: all.map(e => ({ id: e.id, name: e.name, enabled: e.enabled, type: e.type, version: e.version })) };
    } catch (e) { return { ok: false, error: e.message }; }
  }
  return { ok: false, error: 'Unknown cmd: ' + msg.cmd };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  handleExtMessage(msg, sender).then(sendResponse);
  return true;
});

async function handleCookies(msg, sender) {
  try {
    let url = msg.url || sender.tab?.url;
    if (!url && msg.tabId) {
      const tab = await chrome.tabs.get(msg.tabId);
      url = tab.url;
    }
    const origin = url.match(/^https?:\/\/[^\/]+/)[0];
    const all = await chrome.cookies.getAll({ url });
    const part = await chrome.cookies.getAll({ url, partitionKey: { topLevelSite: origin } }).catch(() => []);
    const merged = [...all];
    for (const c of part) {
      if (!merged.some(x => x.name === c.name && x.domain === c.domain)) merged.push(c);
    }
    return { ok: true, data: merged };
  } catch (e) {
    return { ok: false, error: e.message };
  }
}

async function handleBatch(msg, sender) {
  const R = [];
  let attached = null;
  const resolve$N = (params) => JSON.parse(JSON.stringify(params || {}).replace(/"\$(\d+)\.([^"]+)"/g,
    (_, i, path) => { let v = R[+i]; for (const k of path.split('.')) v = v[k]; return JSON.stringify(v); }));
  try {
    for (const c of msg.commands) {
      if (c.tabId === undefined && msg.tabId !== undefined) c.tabId = msg.tabId;
      if (c.cmd === 'cookies') {
        R.push(await handleCookies(c, sender));
      } else if (c.cmd === 'tabs') {
        const tabs = (await chrome.tabs.query({})).filter(t => isScriptable(t.url));
        R.push({ ok: true, data: tabs.map(t => ({ id: t.id, url: t.url, title: t.title, active: t.active, windowId: t.windowId })) });
      } else if (c.cmd === 'cdp') {
        const tabId = c.tabId || msg.tabId || sender.tab?.id;
        if (attached !== tabId) {
          if (attached) { await chrome.debugger.detach({ tabId: attached }); attached = null; }
          await chrome.debugger.attach({ tabId }, '1.3');
          attached = tabId;
        }
        R.push(await chrome.debugger.sendCommand({ tabId }, c.method, resolve$N(c.params)));
      } else {
        R.push({ ok: false, error: 'unknown cmd: ' + c.cmd });
      }
    }
    if (attached) await chrome.debugger.detach({ tabId: attached });
    return { ok: true, results: R };
  } catch (e) {
    if (attached) try { await chrome.debugger.detach({ tabId: attached }); } catch (_) {}
    return { ok: false, error: e.message, results: R };
  }
}

async function handleCDP(msg, sender) {
  const tabId = msg.tabId || sender.tab?.id;
  if (!tabId) return { ok: false, error: 'no tabId' };
  try {
    await chrome.debugger.attach({ tabId }, '1.3');
    const result = await chrome.debugger.sendCommand({ tabId }, msg.method, msg.params || {});
    await chrome.debugger.detach({ tabId });
    return { ok: true, data: result };
  } catch (e) {
    try { await chrome.debugger.detach({ tabId }); } catch (_) {}
    return { ok: false, error: e.message };
  }
}
// Filter out chrome:// and other internal tabs that can't be scripted
const isScriptable = url => url && /^https?:/.test(url);

// --- Shared page/CDP script builder core ---
function buildExecScript(code, errorHandler) {
  return `(async () => {
    function smartProcessResult(result) {
      if (result === null || result === undefined || typeof result !== 'object') return result;
      try { if (result.window === result && result.document) return '[Window: ' + (result.location?.href || 'about:blank') + ']'; } catch(_){}
      if (typeof jQuery !== 'undefined' && result instanceof jQuery) {
        const elements = []; for (let i = 0; i < result.length; i++) { if (result[i] && result[i].nodeType === 1) elements.push(result[i].outerHTML); } return elements;
      }
      if (result instanceof NodeList || result instanceof HTMLCollection) {
        const elements = []; for (let i = 0; i < result.length; i++) { if (result[i] && result[i].nodeType === 1) elements.push(result[i].outerHTML); } return elements;
      }
      if (result.nodeType === 1) return result.outerHTML;
      if (!Array.isArray(result) && typeof result === 'object' && 'length' in result && typeof result.length === 'number') {
        const firstElement = result[0];
        if (firstElement && firstElement.nodeType === 1) {
          const elements = []; const length = Math.min(result.length, 100);
          for (let i = 0; i < length; i++) { const elem = result[i]; if (elem && elem.nodeType === 1) elements.push(elem.outerHTML); } return elements;
        }
      }
      try { return JSON.parse(JSON.stringify(result, function(key, value) { if (typeof value === 'object' && value !== null) { if (value.nodeType === 1) return value.outerHTML; if (value === window || value === document) return '[Object]'; try { if (value.window === value && value.document) return '[Window]'; } catch(_){} } return value; })); } catch (e) { return '[无法序列化: ' + e.message + ']'; }
    }
    try {
      const jsCode = ${JSON.stringify(code)}.trim();
      const lines = jsCode.split(/\\r?\\n/).filter(l => l.trim());
      const lastLine = lines.length > 0 ? lines[lines.length - 1].trim() : '';
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      let r;
      function _air(c) { const ls = c.split(/\\r?\\n/); let i = ls.length - 1; while (i >= 0 && !ls[i].trim()) i--; if (i < 0) return c; const t = ls[i].trim(); if (/^(return |return;|return$|let |const |var |if |if\\(|for |for\\(|while |while\\(|switch|try |throw |class |function |async |import |export |\\/\\/|})/.test(t)) return c; ls[i] = ls[i].match(/^(\\s*)/)[1] + 'return ' + t; return ls.join('\\n'); }
      if (lastLine.startsWith('return')) {
        r = await (new AsyncFunction(jsCode))();
      } else {
        try { r = eval(jsCode); if (r instanceof Promise) r = await r; } catch (e) {
          if (e instanceof SyntaxError && (/return/i.test(e.message) || /await/i.test(e.message))) { r = await (new AsyncFunction(_air(jsCode)))(); } else throw e;
        }
      }
      return { ok: true, data: smartProcessResult(r) };
    } catch (e) {
      ${errorHandler}
    }
  })()`;
}

function buildPageScript(code) {
  return buildExecScript(code, `
      const errMsg = e.message || String(e);
      return { ok: false, error: { name: e.name || 'Error', message: errMsg, stack: e.stack || '' },
        csp: errMsg.includes('Refused to evaluate') || errMsg.includes('unsafe-eval') || errMsg.includes('Content Security Policy') };
  `);
}

function buildCdpScript(code) {
  return buildExecScript(code, `
      return { ok: false, error: { name: e.name || 'Error', message: e.message || String(e), stack: e.stack || '' } };
  `);
}

// --- WebSocket Client for TMWebDriver ---
let ws = null;
let status = 'connecting';
let connectStartedAt = 0;
let failedAttempts = 0;
let clientIdPromise = null;
const WS_URL = 'ws://127.0.0.1:18765';
const CONNECT_TIMEOUT_MS = 10_000;
const DISCONNECTED_AFTER_ATTEMPTS = 3;
function setStatus(s){if(s===status)return;status=s;chrome.tabs.query({}).then(T=>T.forEach(t=>chrome.tabs.sendMessage(t.id,{type:'tmwd_status',data:s}).catch(()=>{})));}

async function getClientId() {
  if (!clientIdPromise) {
    clientIdPromise = (async () => {
      const stored = await chrome.storage.local.get('tmwdClientId');
      if (typeof stored.tmwdClientId === 'string' && stored.tmwdClientId.length >= 8) {
        return stored.tmwdClientId;
      }
      const id = 'chrome-' + crypto.randomUUID().replace(/-/g, '');
      await chrome.storage.local.set({ tmwdClientId: id });
      return id;
    })();
  }
  return clientIdPromise;
}

function sendOnSocket(socket, payload) {
  if (socket !== ws || socket.readyState !== WebSocket.OPEN) return false;
  try {
    socket.send(typeof payload === 'string' ? payload : JSON.stringify(payload));
    return true;
  } catch (_) {
    return false;
  }
}

function scheduleProbe() {
  // Use chrome.alarms so MV3 can wake the service worker after a disconnect.
  chrome.alarms.create('tmwd-ws-probe', { delayInMinutes: 0.083 }); // ~5s
}

function scheduleKeepalive() {
  chrome.alarms.create('tmwd-ws-keepalive', { delayInMinutes: 0.4 }); // ~24s
}

function resetSocket() {
  const socket = ws;
  ws = null;
  connectStartedAt = 0;
  chrome.alarms.clear('tmwd-ws-keepalive').catch(() => {});
  if (socket && socket.readyState <= WebSocket.OPEN) {
    try { socket.close(); } catch (_) {}
  }
}

const cspTabs = new Set();

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'tmwd-ws-keepalive') {
    if (ws && ws.readyState === WebSocket.OPEN && sendOnSocket(ws, '{"type":"ping"}')) {
      scheduleKeepalive();
    } else {
      failedAttempts += 1;
      resetSocket();
      setStatus(failedAttempts >= DISCONNECTED_AFTER_ATTEMPTS ? 'disconnected' : 'connecting');
      scheduleProbe();
    }
  }
  if (alarm.name === 'tmwd-ws-probe') {
    if (ws && ws.readyState === WebSocket.OPEN) return;
    if (
      ws &&
      ws.readyState === WebSocket.CONNECTING &&
      Date.now() - connectStartedAt < CONNECT_TIMEOUT_MS
    ) {
      scheduleProbe();
      return;
    }
    resetSocket();
    connectWS();
  }
});

async function handleWsExec(data, socket) {
  const tabId = data.tabId;
  console.log('[TMWD-WS] Exec request', data.id, 'on tab', tabId);
  if (!sendOnSocket(socket, { type: 'ack', id: data.id })) return;
  if (!tabId) {
    sendOnSocket(socket, { type: 'error', id: data.id, error: 'No tabId provided' });
    return;
  }
  // Use onCreated listener to reliably capture new tabs (avoids race condition with query-diff)
  const newTabIds = new Set();
  const onCreated = (tab) => { newTabIds.add(tab.id); };
  chrome.tabs.onCreated.addListener(onCreated);
  try {
    let res;
    let tryCdp = false;
    let explicitCsp = false;
    if (cspTabs.has(tabId)) {
      tryCdp = true;
    } else {
      try {
        const result = await chrome.scripting.executeScript({
          target: { tabId },
          world: 'MAIN',
          func: async (s) => await eval(s),
          args: [buildPageScript(data.code)]
        });
        res = result[0]?.result;
        if (res === null || res === undefined) {
          console.log('[TMWD-WS] executeScript returned null/undefined, trying CDP fallback');
          res = { ok: false, error: { name: 'Error', message: 'executeScript returned null (possible CSP or context issue)', stack: '' }, csp: true };
          tryCdp = true;
        } else if (!res.ok && res.csp) {
          tryCdp = true;
          explicitCsp = true;
        }
      } catch (e) {
        console.log('[TMWD-WS] scripting.executeScript failed:', e.message);
        res = { ok: false, error: { name: e.name || 'Error', message: e.message || String(e), stack: e.stack || '' }, csp: true };
        tryCdp = true;
      }
      if (explicitCsp) cspTabs.add(tabId);
    }
    // CDP fallback for CSP-restricted pages
    if (tryCdp) {
      console.log('[TMWD-WS] CDP fallback for tab', tabId);
      const wrappedCode = buildCdpScript(data.code);
      try {
        await chrome.debugger.attach({ tabId }, '1.3');
        const cdpRes = await chrome.debugger.sendCommand({ tabId }, 'Runtime.evaluate', {
          expression: wrappedCode, awaitPromise: true, returnByValue: true
        });
        await chrome.debugger.detach({ tabId });
        if (cdpRes.exceptionDetails) {
          const desc = cdpRes.exceptionDetails.exception?.description || 'CDP Error';
          res = { ok: false, error: { name: 'Error', message: desc, stack: desc } };
        } else {
          res = cdpRes.result.value;
        }
      } catch (cdpErr) {
        try { await chrome.debugger.detach({ tabId }); } catch (_) {}
        res = { ok: false, error: { name: 'Error', message: 'CDP fallback failed: ' + cdpErr.message, stack: '' } };
      }
    }
    // Short grace period only when script could trigger async popup/tab creation
    if (newTabIds.size === 0 && /\b(click|open|submit|dispatchEvent)\b/.test(data.code)) {
      await new Promise(r => setTimeout(r, 25));
    }
    chrome.tabs.onCreated.removeListener(onCreated);
    // Get full info for captured new tabs
    const newTabs = [];
    for (const id of newTabIds) {
      try { const t = await chrome.tabs.get(id); newTabs.push({id: t.id, url: getTabUrl(t), title: t.title}); } catch (_) {}
    }
    if (res?.ok) {
      sendOnSocket(socket, { type: 'result', id: data.id, result: res.data, newTabs });
    } else {
      console.log(res);
      sendOnSocket(socket, { type: 'error', id: data.id, error: res?.error || 'Unknown error', newTabs });
    }
  } catch (e) {
    sendOnSocket(socket, { type: 'error', id: data.id, error: { name: e.name || 'Error', message: e.message || String(e), stack: e.stack || '' } });
  } finally {
    chrome.tabs.onCreated.removeListener(onCreated);
  }
}

function connectWS() {
  if (ws && ws.readyState === WebSocket.OPEN) return;
  if (
    ws &&
    ws.readyState === WebSocket.CONNECTING &&
    Date.now() - connectStartedAt < CONNECT_TIMEOUT_MS
  ) return;
  resetSocket();
  console.log('[TMWD-WS] Connecting to', WS_URL);
  let socket;
  try {
    socket = new WebSocket(WS_URL);
    ws = socket;
    connectStartedAt = Date.now();
    setStatus('connecting');
  } catch (e) {
    console.error('[TMWD-WS] Constructor error:', e);
    resetSocket();
    scheduleProbe();
    return;
  }
  socket.onopen = async () => {
    if (ws !== socket) return;
    connectStartedAt = 0;
    failedAttempts = 0;
    chrome.alarms.clear('tmwd-ws-probe').catch(() => {});
    console.log('[TMWD-WS] Connected!');
    setStatus('connected');
    scheduleKeepalive();
    const [clientId, tabs] = await Promise.all([
      getClientId(),
      chrome.tabs.query({}).then(all => all.filter(t => isScriptable(getTabUrl(t)))),
    ]);
    if (!sendOnSocket(socket, {
      type: 'ext_ready',
      clientId,
      tabs: tabs.map(t => ({ id: t.id, url: getTabUrl(t), title: t.title }))
    })) return;
    console.log('[TMWD-WS] Sent ext_ready with', tabs.length, 'tabs');
  };
  socket.onmessage = async (event) => {
    try {
      const data = JSON.parse(event.data);
      if (data.id && data.code) {
        let code = data.code;
        // If code is a JSON string representing an object, parse it
        if (typeof code === 'string') {
          try { const p = JSON.parse(code); if (p && typeof p === 'object') code = p; } catch (_) {}
        }
        if (typeof code === 'object' && code !== null && code.cmd) {
          // Custom protocol message → route to handleExtMessage
          if (code.tabId === undefined && data.tabId !== undefined) code.tabId = data.tabId;
          const res = await handleExtMessage(code, {});
          sendOnSocket(socket, { type: res.ok ? 'result' : 'error', id: data.id, result: res.data ?? res.results ?? res, error: res.error });
        } else if (typeof code === 'string') {
          // Plain JS code
          await handleWsExec(data, socket);
        } else if (typeof code === 'object' && code !== null) {
          // Object without cmd → legacy extension message
          const msg = code.tabId === undefined && data.tabId !== undefined ? { ...code, tabId: data.tabId } : code;
          const res = await handleExtMessage(msg, {});
          sendOnSocket(socket, { type: res.ok ? 'result' : 'error', id: data.id, result: res.data ?? res.results ?? res, error: res.error });
        }
      }
    } catch (e) {
      console.error('[TMWD-WS] message parse error', e);
    }
  };
  socket.onclose = () => {
    if (ws !== socket) return;
    console.log('[TMWD-WS] Disconnected');
    ws = null;
    connectStartedAt = 0;
    failedAttempts += 1;
    setStatus(failedAttempts >= DISCONNECTED_AFTER_ATTEMPTS ? 'disconnected' : 'connecting');
    scheduleProbe();
  };
  socket.onerror = (e) => {
    if (ws !== socket) return;
    console.error('[TMWD-WS] Error:', e);
    try { socket.close(); } catch (_) {}
  };
}

// Initial connect + wake-up hooks
connectWS();
chrome.runtime.onStartup.addListener(() => connectWS());
chrome.runtime.onInstalled.addListener(() => connectWS());

// Sync tab list on changes
async function sendTabsUpdate() {
  const socket = ws;
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  const [clientId, tabs] = await Promise.all([
    getClientId(),
    chrome.tabs.query({}).then(all => all.filter(t => isScriptable(getTabUrl(t)) && !/streamlit/i.test(t.title))),
  ]);
  sendOnSocket(socket, {
    type: 'tabs_update',
    clientId,
    tabs: tabs.map(t => ({ id: t.id, url: getTabUrl(t), title: t.title }))
  });
}
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.url) cspTabs.delete(tabId);
  if (changeInfo.status === 'complete' || changeInfo.url) sendTabsUpdate();
});
chrome.tabs.onRemoved.addListener((tabId) => {
  cspTabs.delete(tabId);
  sendTabsUpdate();
});
chrome.tabs.onCreated.addListener(() => sendTabsUpdate());
