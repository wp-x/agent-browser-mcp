const HIDDEN_KEY = 'tmwdCapsuleHidden';
const STATUS_MAP = {
  connected: { label: '已连接', detail: '本机桥接服务在线', color: '#36a775' },
  connecting: { label: '连接中', detail: '正在连接本机桥接服务', color: '#d69a32' },
  disconnected: { label: '已断开', detail: '本机桥接服务离线', color: '#d65f58' },
  unknown: { label: '状态未知', detail: '无法获取连接状态', color: '#8b8b91' },
};

document.addEventListener('DOMContentLoaded', () => {
  const out = document.getElementById('out');
  const btn = document.getElementById('refresh');
  btn.addEventListener('click', fetchCookies);
  fetchCookies();

  initStatus();
  initCapsuleToggle();
});

async function initStatus() {
  const dot = document.getElementById('dot');
  const labelEl = document.getElementById('statusLabel');
  const detailEl = document.getElementById('statusDetail');
  function render(status) {
    const s = STATUS_MAP[status] || STATUS_MAP.unknown;
    dot.style.background = s.color;
    labelEl.textContent = s.label;
    detailEl.textContent = s.detail;
  }
  try {
    const resp = await chrome.runtime.sendMessage({ cmd: 'status' });
    render(resp?.ok ? resp.data : 'unknown');
  } catch (e) {
    render('unknown');
  }
}

async function initCapsuleToggle() {
  const toggle = document.getElementById('capsuleToggle');
  const stored = await chrome.storage.local.get(HIDDEN_KEY);
  toggle.checked = !stored[HIDDEN_KEY];
  toggle.addEventListener('change', () => {
    chrome.storage.local.set({ [HIDDEN_KEY]: !toggle.checked });
  });
  // 其他 popup 实例改动时保持同步
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes[HIDDEN_KEY]) {
      toggle.checked = !changes[HIDDEN_KEY].newValue;
    }
  });
}

async function fetchCookies() {
  const out = document.getElementById('out');
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.url) { out.textContent = 'No active tab'; return; }
    const resp = await chrome.runtime.sendMessage({ cmd: 'cookies', url: tab.url });
    if (!resp?.ok) { out.textContent = 'Error: ' + (resp?.error || 'unknown'); return; }
    if (!resp.data.length) { out.textContent = '(no cookies)'; return; }
    // 展示带标记
    out.textContent = resp.data.map(c =>
      `${c.name}=${c.value}` + (c.httpOnly ? ' [H]' : '') + (c.secure ? ' [S]' : '') + (c.partitionKey ? ' [P]' : '')
    ).join('\n');
    // 自动复制 name=value; 格式到剪贴板
    const str = resp.data.map(c => `${c.name}=${c.value}`).join('; ');
    await navigator.clipboard.writeText(str);
  } catch (e) { out.textContent = 'Error: ' + e.message; }
}
