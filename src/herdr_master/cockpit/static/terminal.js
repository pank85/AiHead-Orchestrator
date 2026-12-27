export const terminalFontSize = {min: 9, max: 28, default: 13};
const fontSizeKey = 'cockpit.terminalFontSize';
const touchScrollThreshold = 10;
const clickFocusSuppressMs = 450;

export function pathBasename(raw) {
  const trimmed = String(raw ?? '').trim().replace(/[\\/]+$/, '');
  if (!trimmed) return '';
  const parts = trimmed.split(/[\\/]/);
  return parts[parts.length - 1] || '';
}

export function withQueryParams(url, params = {}) {
  const raw = String(url);
  const entries = Object.entries(params || {}).filter(([, value]) => value != null && value !== '');
  if (!entries.length) return raw;
  const qIdx = raw.indexOf('?');
  const base = qIdx === -1 ? raw : raw.slice(0, qIdx);
  const search = new URLSearchParams(qIdx === -1 ? '' : raw.slice(qIdx + 1));
  for (const [key, value] of entries) {
    if (!search.has(key)) search.set(key, String(value));
  }
  const qs = search.toString();
  return qs ? `${base}?${qs}` : base;
}

export function clampTerminalFontSize(size) {
  return Math.min(terminalFontSize.max, Math.max(terminalFontSize.min, Math.round(size)));
}

export function loadTerminalFontSize() {
  try {
    const saved = localStorage.getItem(fontSizeKey);
    if (saved?.trim() && Number.isFinite(Number(saved))) return clampTerminalFontSize(Number(saved));
  } catch { /* Storage may be unavailable. */ }
  return terminalFontSize.default;
}

export function saveTerminalFontSize(size) {
  try { localStorage.setItem(fontSizeKey, String(size)); } catch { /* Keep the live setting. */ }
}

export function applyCtrlModifier(data) {
  if (typeof data !== 'string' || data.length !== 1) return data;
  const code = data.charCodeAt(0);
  if ((code >= 0x41 && code <= 0x5a) || (code >= 0x61 && code <= 0x7a)) {
    return String.fromCharCode(code & 0x1f);
  }
  if (data === '@' || data === ' ') return '\x00';
  if (data === '[') return '\x1b';
  if (data === '\\') return '\x1c';
  if (data === ']') return '\x1d';
  if (data === '^') return '\x1e';
  if (data === '_') return '\x1f';
  if (data === '?') return '\x7f';
  return data;
}

export class TerminalPane {
  constructor(container, address, onMode = () => {}, fontSize = terminalFontSize.default, connId = '', {transformInput} = {}) {
    this.container = container; this.address = address; this.onMode = onMode; this.closed = false;
    this.connId = String(connId || '').trim();
    this.transformInput = typeof transformInput === 'function' ? transformInput : null;
    this.lastCols = null; this.lastRows = null; this.connected = false;
    this.reconnectDelays = [1000, 2000, 5000]; this.reconnectAttempt = 0; this.reconnectTimer = null;
    this.suppressSelectionCopy = false; this.isSelecting = false; this.pendingSelectionCopy = false;
    this.scrollbarPointerActive = false; this.suppressClickFocusUntil = 0; this.touchScroll = null;
    this.screen = document.createElement('div'); this.screen.className = 'terminal-screen';
    this.screen.setAttribute('aria-label', `Terminal ${address}`); container.append(this.screen);
    this.term = new window.Terminal({
      cursorBlink: true,
      fontFamily: 'ui-monospace, Consolas, monospace',
      fontSize,
      lineHeight: 1.0,
      letterSpacing: 0,
      scrollback: 5000,
      convertEol: false,
      theme: {
        background: '#080e17',
        foreground: '#d9e3ef',
        cursor: '#38bdf8',
        scrollbarSliderBackground: 'rgba(148, 179, 209, 0.52)',
        scrollbarSliderHoverBackground: 'rgba(148, 179, 209, 0.72)',
        scrollbarSliderActiveBackground: 'rgba(56, 189, 248, 0.86)',
      },
    });
    this.fitAddon = new window.FitAddon.FitAddon(); this.term.loadAddon(this.fitAddon);
    this.host = document.createElement('div'); this.host.className = 'terminal-host'; this.screen.append(this.host);
    this.term.open(this.host);
    this.syncScrollableState();
    this.term.onData(data => this.send({type:'input', data: this.transformInput ? this.transformInput(data) : data}));
    this.selectionDisposable = this.term.onSelectionChange(() => this.handleSelectionChange());
    this.scrollDisposables = [
      this.term.onScroll?.(() => this.syncScrollableState()),
      this.term.onWriteParsed?.(() => this.syncScrollableState()),
      this.term.onResize?.(() => this.syncScrollableState()),
      this.term.buffer?.onBufferChange?.(() => this.syncScrollableState()),
    ].filter(Boolean);
    this.term.attachCustomKeyEventHandler(event => this.handleKey(event));
    this.onPointerDown = event => {
      if (event?.button !== undefined && event.button !== 0) return;
      if (this.isScrollbarTarget(event?.target)) {
        this.scrollbarPointerActive = true;
        return;
      }
      if (event?.pointerType && event.pointerType !== 'touch') {
        this.suppressClickFocusUntil = 0;
      }
      this.isSelecting = true;
      this.pendingSelectionCopy = false;
    };
    this.onPointerUp = () => {
      if (this.scrollbarPointerActive) {
        this.scrollbarPointerActive = false;
        this.suppressClickFocusUntil = Date.now() + clickFocusSuppressMs;
      }
      if (!this.isSelecting) return;
      const shouldCopy = this.pendingSelectionCopy;
      this.isSelecting = false;
      this.pendingSelectionCopy = false;
      if (shouldCopy) this.copyCurrentSelection();
    };
    this.onSelectionCancel = () => {
      if (this.scrollbarPointerActive) {
        this.scrollbarPointerActive = false;
        this.suppressClickFocusUntil = Date.now() + clickFocusSuppressMs;
      }
      this.isSelecting = false;
      this.pendingSelectionCopy = false;
    };
    this.onScreenClick = event => {
      if (this.suppressClickFocusUntil && Date.now() < this.suppressClickFocusUntil) {
        this.suppressClickFocusUntil = 0;
        return;
      }
      this.suppressClickFocusUntil = 0;
      if (this.isScrollbarTarget(event?.target)) return;
      this.term.focus();
    };
    this.onTouchStart = event => {
      this.suppressClickFocusUntil = 0;
      if (event.touches?.length !== 1 || this.isScrollbarTarget(event.target)) {
        this.resetTouchScroll();
        return;
      }
      const touch = event.touches[0];
      this.touchScroll = {
        identifier: touch.identifier,
        startX: touch.clientX,
        startY: touch.clientY,
        lastY: touch.clientY,
        remainderY: 0,
        mode: 'pending',
      };
    };
    this.onTouchMove = event => {
      const state = this.touchScroll;
      if (!state) return;
      if (event.touches?.length !== 1) {
        this.resetTouchScroll();
        return;
      }
      const touch = this.findTouch(event.touches, state.identifier);
      if (!touch) {
        this.resetTouchScroll();
        return;
      }
      if (state.mode === 'ignore') return;
      if (state.mode === 'pending') {
        const dx = touch.clientX - state.startX;
        const dy = touch.clientY - state.startY;
        if (Math.abs(dx) < touchScrollThreshold && Math.abs(dy) < touchScrollThreshold) return;
        if (Math.abs(dx) > Math.abs(dy) || !this.hasScrollback()) {
          state.mode = 'ignore';
          return;
        }
        state.mode = 'scroll';
        this.isSelecting = false;
        this.pendingSelectionCopy = false;
      }
      if (event.cancelable !== false) event.preventDefault();
      const deltaY = state.lastY - touch.clientY;
      state.lastY = touch.clientY;
      state.remainderY += deltaY;
      const lineHeight = this.getTouchLineHeight();
      const lines = Math.trunc(state.remainderY / lineHeight);
      if (lines !== 0) {
        state.remainderY -= lines * lineHeight;
        this.term.scrollLines?.(lines);
        this.syncScrollableState();
      }
    };
    this.onTouchEnd = event => {
      const state = this.touchScroll;
      if (!state) return;
      if (state.mode === 'scroll') {
        this.suppressClickFocusUntil = Date.now() + clickFocusSuppressMs;
      }
      if (!event?.touches || event.touches.length === 0 || !this.findTouch(event.touches, state.identifier)) {
        this.resetTouchScroll();
      }
    };
    this.screen.addEventListener('pointerdown', this.onPointerDown);
    this.screen.addEventListener('mousedown', this.onPointerDown);
    window.addEventListener('pointerup', this.onPointerUp);
    window.addEventListener('mouseup', this.onPointerUp);
    window.addEventListener('pointercancel', this.onSelectionCancel);
    window.addEventListener('blur', this.onSelectionCancel);
    this.screen.addEventListener('click', this.onScreenClick);
    this.host.addEventListener('touchstart', this.onTouchStart, {passive: true});
    this.host.addEventListener('touchmove', this.onTouchMove, {passive: false});
    this.host.addEventListener('touchend', this.onTouchEnd, {passive: true});
    this.host.addEventListener('touchcancel', this.onTouchEnd, {passive: true});
    this.screen.addEventListener('paste', event => {
      const item = [...(event.clipboardData?.items || [])].find(item => item.kind === 'file');
      if (item) { event.preventDefault(); event.stopPropagation(); const file = item.getAsFile(); if (file) this.attach(file); }
    }, true);
    this.screen.addEventListener('dragover', event => { event.preventDefault(); this.screen.classList.add('drop-active'); });
    this.screen.addEventListener('dragleave', event => { if (!this.screen.contains(event.relatedTarget)) this.screen.classList.remove('drop-active'); });
    this.screen.addEventListener('drop', event => { event.preventDefault(); this.screen.classList.remove('drop-active'); for (const file of event.dataTransfer?.files || []) this.attach(file); });
    this.onWindowResize = () => this.resize(); window.addEventListener('resize', this.onWindowResize);
    document.fonts?.ready.then(() => this.resize());
    this.observer = new ResizeObserver(() => { clearTimeout(this.resizeTimer); this.resizeTimer = setTimeout(() => this.resize(), 120); });
    this.observer.observe(this.host);
    if (this.host.clientWidth && this.host.clientHeight) this.mountAndConnect();
    else requestAnimationFrame(() => this.mountAndConnect());
  }
  setFontSize(size) {
    this.term.options.fontSize = size;
    this.resize();
  }
  isScrollbarTarget(target) {
    return typeof target?.closest === 'function' && Boolean(target.closest('.scrollbar'));
  }
  findTouch(touches, identifier) {
    if (!touches) return null;
    for (let i = 0; i < touches.length; i += 1) {
      if (touches[i].identifier === identifier) return touches[i];
    }
    return null;
  }
  resetTouchScroll() {
    this.touchScroll = null;
  }
  hasScrollback() {
    const active = this.term?.buffer?.active;
    return Boolean(active && active.type !== 'alternate' && active.baseY > 0);
  }
  syncScrollableState() {
    if (this.closed || !this.host) return;
    this.host.setAttribute?.('data-scrollable', String(this.hasScrollback()));
  }
  getTouchLineHeight() {
    const screenEl = this.term?.element?.querySelector?.('.xterm-screen');
    const rows = Number(this.term?.rows) || 0;
    if (screenEl?.clientHeight > 0 && rows > 0) {
      return screenEl.clientHeight / rows;
    }
    const fontSize = Number(this.term?.options?.fontSize) || terminalFontSize.default;
    const lineHeight = Number(this.term?.options?.lineHeight) || 1;
    return Math.max(12, Math.round(fontSize * lineHeight * 1.2));
  }
  async attach(file) {
    try {
      if (file.size > 10 * 1024 * 1024) throw new Error('File exceeds 10 MiB');
      const bytes = new Uint8Array(await file.arrayBuffer());
      let binary = ''; for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      const putUrl = withQueryParams(`/api/terminals/${encodeURIComponent(this.address)}/put`, {conn: this.connId});
      const response = await fetch(putUrl, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({filename:file.name || 'paste.png', data_base64:btoa(binary)})});
      const result = await response.json(); if (!response.ok) throw new Error(result.error?.message || 'Upload failed');
      if (this.closed || this.socket?.readyState !== WebSocket.OPEN) throw new Error('Terminal is disconnected');
      this.send({type:'input', data:result.path + ' '}); this.notice(`Attached ${result.filename} -> ${result.path}`);
    } catch (error) { this.notice(`Attachment failed: ${error.message}`); }
  }
  notice(message) {
    if (this.closed) return;
    if (!this.status) { this.status = document.createElement('div'); this.status.className = 'terminal-attachment-status'; this.status.setAttribute('role', 'status'); this.screen.append(this.status); }
    this.status.textContent = message; clearTimeout(this.statusTimer); this.statusTimer = setTimeout(() => this.status?.remove(), 5000);
    if (!this.status.isConnected) this.screen.append(this.status);
  }
  handleKey(event) {
    if (event.key === 'F5' || (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === 'r')) return false;
    if ((event.ctrlKey || event.metaKey) && !event.shiftKey && !event.altKey && event.key.toLowerCase() === 'v') return false;
    if (!event.ctrlKey || !event.shiftKey || !['c', 'v'].includes(event.key.toLowerCase())) return true;
    if (event.type !== 'keydown') return false;
    event.preventDefault();
    if (event.key.toLowerCase() === 'c') {
      const selection = this.term.getSelection();
      if (selection) this.copyText(selection);
    } else {
      this.readClipboard();
    }
    return false;
  }
  handleSelectionChange() {
    if (this.closed || this.suppressSelectionCopy) return;
    if (this.isSelecting) {
      this.pendingSelectionCopy = true;
      return;
    }
    this.copyCurrentSelection();
  }
  copyCurrentSelection() {
    if (this.closed || this.suppressSelectionCopy) return;
    if (this.term.hasSelection && !this.term.hasSelection()) return;
    const selection = this.term.getSelection();
    if (!selection) return;
    this.copyText(selection, {notifyOnError: false});
  }
  async copyText(text, {notifyOnError = true} = {}) {
    if (!text || this.closed) return false;
    let clipboardError = null;
    if (typeof navigator !== 'undefined' && typeof navigator?.clipboard?.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (error) {
        clipboardError = error;
        if (this.closed) return false;
      }
    }
    const copied = this.copyWithExecCommand(text);
    if (!copied && notifyOnError && !this.closed) {
      const reason = clipboardError?.message || 'Clipboard unavailable';
      this.notice(`Copy failed: ${reason}`);
    }
    return copied;
  }
  copyWithExecCommand(text) {
    if (!text || this.closed || typeof document === 'undefined' || !document.body || typeof document.execCommand !== 'function') {
      return false;
    }
    const activeElement = document.activeElement;
    const selection = typeof window !== 'undefined' ? window.getSelection?.() : null;
    const savedRanges = [];
    if (selection && selection.rangeCount > 0) {
      for (let i = 0; i < selection.rangeCount; i += 1) {
        const range = selection.getRangeAt(i);
        savedRanges.push(typeof range?.cloneRange === 'function' ? range.cloneRange() : range);
      }
    }
    let copied = false;
    try {
      copied = this.copyWithRange(text) || this.copyWithTextarea(text);
      return copied;
    } finally {
      if (selection) {
        try {
          selection.removeAllRanges?.();
          for (const range of savedRanges) selection.addRange?.(range);
        } catch { /* Selection may no longer be restorable. */ }
      }
      if (document.activeElement !== activeElement) this.restoreCopyFocus(activeElement);
    }
  }
  copyWithRange(text) {
    if (typeof document.createRange !== 'function') return false;
    const selection = typeof window !== 'undefined' ? window.getSelection?.() : null;
    if (!selection?.removeAllRanges || !selection?.addRange) return false;
    const holder = document.createElement('span');
    holder.textContent = text;
    holder.setAttribute('aria-hidden', 'true');
    holder.style.position = 'fixed';
    holder.style.left = '-9999px';
    holder.style.top = '0';
    holder.style.opacity = '0';
    holder.style.whiteSpace = 'pre';
    document.body.append(holder);
    try {
      const range = document.createRange();
      range.selectNodeContents(holder);
      selection.removeAllRanges();
      selection.addRange(range);
      return Boolean(document.execCommand('copy'));
    } catch {
      return false;
    } finally {
      holder.remove();
    }
  }
  copyWithTextarea(text) {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.setAttribute('readonly', '');
    textarea.setAttribute('aria-hidden', 'true');
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '0';
    textarea.style.opacity = '0';
    document.body.append(textarea);
    try {
      textarea.focus({preventScroll: true});
      textarea.select();
      textarea.setSelectionRange?.(0, text.length);
      return Boolean(document.execCommand('copy'));
    } catch {
      return false;
    } finally {
      textarea.remove();
    }
  }
  restoreCopyFocus(previous) {
    const helper = this.term?.textarea;
    const insideTerminal = previous && (previous === helper || this.host?.contains?.(previous) || this.screen?.contains?.(previous));
    if (insideTerminal && typeof this.term?.focus === 'function') {
      try { this.term.focus(); } catch { /* Terminal may already be closed. */ }
    }
    const target = insideTerminal && helper && typeof helper.focus === 'function' ? helper : previous;
    if (target && typeof target.focus === 'function') {
      try { target.focus({preventScroll: true}); } catch { /* Element may have been detached. */ }
    }
  }
  beginOutputGuard() {
    this.outputGuard = (this.outputGuard || 0) + 1;
    this.suppressSelectionCopy = true;
  }
  endOutputGuard() {
    this.outputGuard = Math.max(0, (this.outputGuard || 1) - 1);
    if (!this.outputGuard) this.suppressSelectionCopy = false;
  }
  writePty(data) {
    // xterm WriteBuffer.write queues the chunk and defers _innerWrite (and this
    // callback) with setTimeout. The callback is the only release: a timeout
    // would leave selection-copy suppressed after the write had already landed.
    this.beginOutputGuard();
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      this.endOutputGuard();
      this.syncScrollableState();
    };
    try {
      this.term.write(data, release);
    } catch {
      release();
    }
  }
  async readClipboard() {
    try {
      if (navigator.clipboard.read) {
        const items = await navigator.clipboard.read();
        for (const item of items) {
          const type = item.types.find(type => type.startsWith('image/'));
          if (type) { const blob = await item.getType(type); await this.attach(new File([blob], `paste.${type.split('/')[1] || 'png'}`, {type})); return; }
        }
        for (const item of items) if (item.types.includes('text/plain')) { this.term.paste(await (await item.getType('text/plain')).text()); return; }
      } else this.term.paste(await navigator.clipboard.readText());
    } catch (error) { this.notice(`Clipboard unavailable: ${error.message}`); }
  }
  mountAndConnect() {
    if (this.closed || this.socket || !this.host.isConnected || !this.host.clientWidth || !this.host.clientHeight) return;
    this.fitAddon.fit();
    this.syncScrollableState();
    this.lastCols = this.term.cols; this.lastRows = this.term.rows;
    this.connect();
  }
  connect() {
    clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsPath = withQueryParams(`/ws/terminals/${encodeURIComponent(this.address)}`, {cols: this.term.cols, rows: this.term.rows, conn: this.connId});
    const socket = new WebSocket(`${scheme}//${location.host}${wsPath}`);
    this.socket = socket;
    socket.onopen = () => {
      if (this.socket !== socket) return;
      this.connected = true;
      this.reconnectAttempt = 0;
      this.resize(false);
    };
    socket.onmessage = event => {
      if (this.socket !== socket) return;
      let msg; try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.type === 'mode') {
        this.mode = msg.mode;
        this.onMode(msg.mode);
        if (msg.mode === 'snapshot') this.startPolling();
        else { clearInterval(this.poller); this.poller = null; this.resize(true); }
      }
      if (msg.type === 'output') { try { this.writePty(Uint8Array.from(atob(msg.data || ''), c => c.charCodeAt(0))); } catch {} }
      if (msg.type === 'snapshot') this.replace(msg.text || '');
      if (msg.type === 'closed') this.startPolling();
    };
    socket.onerror = () => {
      if (this.socket !== socket) return;
      socket.close();
    };
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.connected = false;
      this.socket = null;
      if (this.closed) return;
      if (this.mode === 'pty' || !this.mode) this.scheduleReconnect();
    };
  }
  scheduleReconnect() {
    if (this.closed || this.reconnectTimer) return;
    this.onMode('reconnecting');
    const delay = this.reconnectDelays[Math.min(this.reconnectAttempt, this.reconnectDelays.length - 1)];
    this.reconnectAttempt += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.closed) this.connect();
    }, delay);
  }
  startPolling() { if (this.closed || this.poller) return; this.mode = 'snapshot'; this.onMode('snapshot'); this.poll(); this.poller = setInterval(() => this.poll(), 2000); }
  async poll() { try { const pollUrl = withQueryParams(`/api/terminals/${encodeURIComponent(this.address)}/read`, {lines: 200, conn: this.connId}); const r = await fetch(pollUrl); if (r.ok) { const data = await r.json(); if (!this.closed) this.replace(data.text || ''); } } catch {} }
  resize(force = false) {
    if (this.closed || !this.host.isConnected || !this.host.clientWidth || !this.host.clientHeight) return;
    if (!this.socket) { if (!this.reconnectTimer) this.mountAndConnect(); return; }
    this.fitAddon.fit();
    this.syncScrollableState();
    if (this.connected && (force || this.term.cols !== this.lastCols || this.term.rows !== this.lastRows)) {
      this.send({type:'resize', cols:this.term.cols, rows:this.term.rows});
      this.lastCols = this.term.cols; this.lastRows = this.term.rows;
    }
  }
  send(data) { if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(data)); }
  replace(text) {
    // reset() emits selection-change synchronously; the queued write emits again
    // only when its callback runs. Keep the refcount until that callback so a
    // stale selection cannot be copied, and so this release cannot drop a guard
    // that an earlier queued writePty still needs.
    this.beginOutputGuard();
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      this.endOutputGuard();
      this.syncScrollableState();
    };
    try {
      this.term.reset();
      this.term.write(text.replace(/\r?\n/g, '\r\n'), release);
    } catch {
      release();
    }
  }
  destroy() {
    this.closed = true;
    clearInterval(this.poller);
    clearTimeout(this.resizeTimer);
    clearTimeout(this.statusTimer);
    clearTimeout(this.reconnectTimer);
    this.selectionDisposable?.dispose?.();
    for (const disposable of this.scrollDisposables || []) disposable?.dispose?.();
    this.resetTouchScroll();
    this.screen.removeEventListener('pointerdown', this.onPointerDown);
    this.screen.removeEventListener('mousedown', this.onPointerDown);
    this.screen.removeEventListener('click', this.onScreenClick);
    this.host.removeEventListener('touchstart', this.onTouchStart);
    this.host.removeEventListener('touchmove', this.onTouchMove);
    this.host.removeEventListener('touchend', this.onTouchEnd);
    this.host.removeEventListener('touchcancel', this.onTouchEnd);
    window.removeEventListener('pointerup', this.onPointerUp);
    window.removeEventListener('mouseup', this.onPointerUp);
    window.removeEventListener('pointercancel', this.onSelectionCancel);
    window.removeEventListener('blur', this.onSelectionCancel);
    window.removeEventListener('resize', this.onWindowResize);
    this.observer.disconnect();
    this.socket?.close();
    this.term.dispose();
  }
}
