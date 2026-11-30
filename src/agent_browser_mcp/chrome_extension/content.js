if (!/streamlit/i.test(document.title)) {

// Isolated, hover-to-expand connection capsule. Only the top frame owns it.
if (window.self === window.top) {
  const STATES = Object.freeze({
    connected: { label: '已连接', detail: '本机桥接服务在线', color: '#36a775' },
    connecting: { label: '连接中', detail: '正在连接本机桥接服务', color: '#d69a32' },
    disconnected: { label: '已断开', detail: '本机桥接服务离线', color: '#d65f58' },
    unknown: { label: '状态未知', detail: '无法获取连接状态', color: '#8b8b91' },
  });
  const POS_KEY = 'tmwdCapsulePos';
  const HIDDEN_KEY = 'tmwdCapsuleHidden';
  const EDGE_MARGIN = 16;
  const DRAG_THRESHOLD = 5;
  const host = document.createElement('div');
  // Keep the page scanner's exclusion identifier.
  host.id='ljq-ind';
  host.dataset.tmwdCapsule = '';
  host.style.cssText = 'all:initial!important;position:fixed!important;top:16px!important;left:16px!important;z-index:2147483647!important;pointer-events:none!important;visibility:hidden!important;';
  const root = host.attachShadow({ mode: 'closed' });
  root.innerHTML = `
    <style>
      :host { color-scheme: light dark; }
      * { box-sizing: border-box; }
      .shell { filter: drop-shadow(0 2px 4px #18202c1c); }
      button {
        --status: #d69a32;
        --idle-opacity: .22;
        --unfold-duration: 1050ms;
        --fold-duration: 900ms;
        --unfold-ease: cubic-bezier(.32, .04, .18, 1);
        --fold-ease: cubic-bezier(.42, 0, .2, 1);
        opacity: var(--idle-opacity);
        appearance: none; position: relative; display: block;
        width: min(164px, calc(100vw - 32px)); height: 30px;
        padding: 0; border: 0; border-radius: 15px;
        background: transparent;
        color: #343536; cursor: grab; pointer-events: auto;
        font: 12px/1.3 -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
        clip-path: inset(0 0 0 calc(100% - 30px) round 15px);
        transform-origin: calc(100% - 15px) center;
        transition: clip-path var(--fold-duration) var(--fold-ease),
          transform 240ms ease, opacity 500ms ease 450ms;
        touch-action: none;
      }
      button[data-anchor='left'] {
        clip-path: inset(0 calc(100% - 30px) 0 0 round 15px);
        transform-origin: 15px center;
      }
      button[aria-expanded='true'] {
        clip-path: inset(0 0 0 0 round 15px); opacity: 1;
        transition: clip-path var(--unfold-duration) var(--unfold-ease),
          transform 240ms ease, opacity 300ms ease;
      }
      button.dragging { cursor: grabbing; }
      button::before {
        content: ''; position: absolute; inset: 0; border-radius: inherit;
        background: linear-gradient(180deg, #fffefa 0%, #f7f6f2 48%, #eeede8 100%);
        box-shadow: inset 0 1px 1px #ffffff, inset 0 0 0 1px #ffffff80, inset 0 -1px 2px #29282012;
        opacity: 0; transition: opacity 300ms ease 650ms;
      }
      button[aria-expanded='true']::before { opacity: 1; transition: opacity 220ms ease; }
      button:active { transform: scale(.985); }
      button:focus-visible { outline: none; }
      button:focus-visible::before { box-shadow: inset 0 0 0 2px #688eb7; }
      .light {
        position: absolute; right: 11px; top: 11px; width: 8px; height: 8px;
        border-radius: 50%; background: var(--status);
        box-shadow: inset 0 1px 2px #ffffff80, inset 0 -1px 2px #00000028, 0 0 0 4px #36a7750a;
        transition: background-color 220ms ease;
      }
      button[data-anchor='left'] .light { right: auto; left: 11px; }
      .copy {
        position: absolute; inset: 0 30px 0 14px; display: flex;
        align-items: center; gap: 7px; white-space: nowrap;
        opacity: 0; transform: translateX(18px);
        transition: opacity 240ms ease, transform 700ms var(--fold-ease);
      }
      button[data-anchor='left'] .copy { inset: 0 14px 0 30px; transform: translateX(-18px); }
      [aria-expanded='true'] .copy {
        opacity: 1; transform: translateX(0);
        transition: opacity 450ms ease 300ms, transform 750ms var(--unfold-ease) 180ms;
      }
      .brand { font-weight: 500; letter-spacing: .1px; }
      .separator { color: #92928c; }
      .label { color: #696a68; font-size: 11px; }
      [data-status='connecting'][aria-expanded='true'] .light { animation: breathe 2.2s ease-in-out infinite; }
      @keyframes breathe { 50% { opacity: .45; } }
      .sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
      .keyboard, .keyboard::before, .keyboard .copy { transition: none !important; }
      @media (prefers-color-scheme: dark) {
        button { color: #f3f1eb; }
        button::before { background: linear-gradient(180deg, #414344, #2c2e30);
          box-shadow: inset 0 1px 1px #ffffff30, inset 0 -1px 2px #00000060; }
        .label { color: #c1c2bc; }
      }
      @media (prefers-reduced-motion: reduce) {
        button, button::before, .copy, .light { transition: none !important; animation: none !important; }
      }
    </style>
    <div class="shell">
      <button type="button" aria-expanded="false" aria-label="连接中，悬停查看连接状态">
        <span class="copy" aria-hidden="true"><span class="brand">Bridge</span><span class="separator">·</span><span class="label">连接中</span></span>
        <span class="light" aria-hidden="true"></span>
      </button>
    </div>
    <span class="sr-only" role="status" aria-live="polite"></span>
  `;
  const button = root.querySelector('button');
  const label = root.querySelector('.label');
  const announcement = root.querySelector('[role="status"]');
  let current = STATES.connecting;
  let receivedStatus = false;
  const COLLAPSE_DELAY_MS = 260;
  let collapseTimer;
  let touchInput = false;

  function updateAccessibleLabel(expanded) {
    button.setAttribute('aria-label', `${current.label}，${current.detail}，${expanded ? '按 Escape 收起' : '悬停或聚焦查看'}，可拖动换位置`);
  }

  function setExpanded(expanded) {
    clearTimeout(collapseTimer);
    button.setAttribute('aria-expanded', String(expanded));
    updateAccessibleLabel(expanded);
  }

  function renderStatus(status) {
    const knownStatus = Object.hasOwn(STATES, status) ? status : 'unknown';
    current = STATES[knownStatus];
    button.dataset.status = knownStatus;
    button.style.setProperty('--status', current.color);
    label.textContent = current.label;

    announcement.textContent = `${current.label}：${current.detail}`;
    const expanded = button.getAttribute('aria-expanded') === 'true';
    updateAccessibleLabel(expanded);
  }

  // --- Draggable positioning with corner snapping ---
  let pos = null; // {x, y} viewport px of host's top-left corner
  let dragging = false;
  let justDragged = false;
  let dragStart = null;
  let snapTimer;

  function clamp(x, y) {
    const w = host.offsetWidth || 164;
    const h = host.offsetHeight || 30;
    return {
      x: Math.min(Math.max(x, 0), Math.max(0, window.innerWidth - w)),
      y: Math.min(Math.max(y, 0), Math.max(0, window.innerHeight - h)),
    };
  }

  function applyPosition(x, y, animate) {
    pos = clamp(x, y);
    clearTimeout(snapTimer);
    host.style.setProperty('transition', animate
      ? 'left 320ms cubic-bezier(.2,.8,.25,1), top 320ms cubic-bezier(.2,.8,.25,1)'
      : 'none', 'important');
    host.style.setProperty('left', pos.x + 'px', 'important');
    host.style.setProperty('top', pos.y + 'px', 'important');
    if (animate) snapTimer = setTimeout(() => { host.style.setProperty('transition', 'none', 'important'); }, 360);
  }

  function nearestCorner(x, y) {
    const w = host.offsetWidth || 164;
    const h = host.offsetHeight || 30;
    const corners = [
      { x: EDGE_MARGIN, y: EDGE_MARGIN },
      { x: window.innerWidth - w - EDGE_MARGIN, y: EDGE_MARGIN },
      { x: EDGE_MARGIN, y: window.innerHeight - h - EDGE_MARGIN },
      { x: window.innerWidth - w - EDGE_MARGIN, y: window.innerHeight - h - EDGE_MARGIN },
    ];
    const cx = x + w / 2;
    const cy = y + h / 2;
    let best = corners[0];
    let bestDist = Infinity;
    for (const c of corners) {
      const d = Math.hypot(c.x + w / 2 - cx, c.y + h / 2 - cy);
      if (d < bestDist) { bestDist = d; best = c; }
    }
    return best;
  }

  function savePosition() {
    if (!pos) return;
    chrome.storage.local.set({ [POS_KEY]: { x: pos.x, y: pos.y } });
  }

  function updateAnchor() {
    if (!pos) return;
    const w = host.offsetWidth || 164;
    button.dataset.anchor = (pos.x + w / 2 < window.innerWidth / 2) ? 'left' : 'right';
  }

  function setHidden(hidden) {
    host.style.setProperty('display', hidden ? 'none' : 'block', 'important');
  }

  button.addEventListener('pointerenter', event => {
    if (event.pointerType === 'touch') return;
    button.classList.remove('keyboard');
    setExpanded(true);
  });
  button.addEventListener('pointerleave', () => {
    if (dragging) return;
    collapseTimer = setTimeout(() => {
      if (!button.matches(':focus-visible')) setExpanded(false);
    }, COLLAPSE_DELAY_MS);
  });
  button.addEventListener('pointerdown', event => {
    touchInput = event.pointerType === 'touch';
    button.classList.remove('keyboard');
    if (event.button !== 0 && event.pointerType === 'mouse') return;
    dragStart = { px: event.clientX, py: event.clientY, x: pos ? pos.x : 0, y: pos ? pos.y : 0 };
    button.setPointerCapture(event.pointerId);
  });
  button.addEventListener('pointermove', event => {
    if (!dragStart) return;
    const dx = event.clientX - dragStart.px;
    const dy = event.clientY - dragStart.py;
    if (!dragging && Math.hypot(dx, dy) < DRAG_THRESHOLD) return;
    if (!dragging) {
      dragging = true;
      button.classList.add('dragging');
      host.style.setProperty('transition', 'none', 'important');
    }
    applyPosition(dragStart.x + dx, dragStart.y + dy, false);
    updateAnchor();
  });
  button.addEventListener('pointerup', event => {
    if (!dragStart) return;
    dragStart = null;
    if (!dragging) return;
    dragging = false;
    justDragged = true;
    setTimeout(() => { justDragged = false; }, 0);
    button.classList.remove('dragging');
    const target = nearestCorner(pos.x, pos.y);
    applyPosition(target.x, target.y, true);
    updateAnchor();
    savePosition();
  });
  button.addEventListener('pointercancel', () => {
    dragStart = null;
    if (!dragging) return;
    dragging = false;
    button.classList.remove('dragging');
    const target = nearestCorner(pos.x, pos.y);
    applyPosition(target.x, target.y, true);
    updateAnchor();
    savePosition();
  });
  button.addEventListener('focus', () => {
    if (!button.matches(':focus-visible')) return;
    button.classList.add('keyboard');
    setExpanded(true);
  });
  button.addEventListener('blur', () => setExpanded(false));
  button.addEventListener('keydown', event => {
    button.classList.add('keyboard');
    if (event.key === 'Escape') setExpanded(false);
  });
  button.addEventListener('click', event => {
    if (justDragged) return;
    if (!touchInput && event.detail !== 0) return;
    button.classList.toggle('keyboard', event.detail === 0);
    setExpanded(button.getAttribute('aria-expanded') !== 'true');
  });
  document.addEventListener('pointerdown', event => {
    if (!event.composedPath().includes(host)) setExpanded(false);
  }, { passive: true });
  window.addEventListener('resize', () => {
    if (pos) { applyPosition(pos.x, pos.y, false); updateAnchor(); }
  });
  chrome.runtime.onMessage.addListener(message => {
    if (message?.type !== 'tmwd_status') return;
    receivedStatus = true;
    renderStatus(message.data);
  });
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    if (changes[HIDDEN_KEY]) setHidden(Boolean(changes[HIDDEN_KEY].newValue));
    if (changes[POS_KEY] && !dragging && changes[POS_KEY].newValue) {
      const p = changes[POS_KEY].newValue;
      applyPosition(p.x, p.y, true);
      updateAnchor();
    }
  });
  renderStatus('connecting');
  chrome.runtime.sendMessage({ cmd: 'status' }, response => {
    const error = chrome.runtime.lastError;
    if (error) console.error('TMWD status query failed:', error.message);
    if (!receivedStatus) renderStatus(!error && response?.ok ? response.data : 'unknown');
  });
  (document.body || document.documentElement).appendChild(host);
  chrome.storage.local.get([POS_KEY, HIDDEN_KEY], stored => {
    setHidden(Boolean(stored[HIDDEN_KEY]));
    const saved = stored[POS_KEY];
    requestAnimationFrame(() => {
      if (saved && Number.isFinite(saved.x) && Number.isFinite(saved.y)) {
        applyPosition(saved.x, saved.y, false);
      } else {
        const w = host.offsetWidth || 164;
        applyPosition(window.innerWidth - w - EDGE_MARGIN, EDGE_MARGIN, false);
      }
      updateAnchor();
      host.style.setProperty('visibility', 'visible', 'important');
    });
  });
}

}
