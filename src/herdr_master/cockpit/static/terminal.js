export class TerminalPane {
  constructor(container, address, onMode = () => {}) {
    this.container = container; this.address = address; this.onMode = onMode; this.closed = false;
    this.lastCols = null; this.lastRows = null; this.connected = false;
    this.screen = document.createElement('div'); this.screen.className = 'terminal-screen';
    this.screen.setAttribute('aria-label', `Terminal ${address}`); container.append(this.screen);
    this.term = new window.Terminal({cursorBlink:true, fontFamily:'ui-monospace, Consolas, monospace', fontSize:13, lineHeight:1.0, letterSpacing:0, scrollback:5000, convertEol:false, theme:{background:'#080e17', foreground:'#d9e3ef', cursor:'#38bdf8'}});
    this.fitAddon = new window.FitAddon.FitAddon(); this.term.loadAddon(this.fitAddon);
    this.host = document.createElement('div'); this.host.className = 'terminal-host'; this.screen.append(this.host);
    this.term.open(this.host);
    this.term.onData(data => this.send({type:'input', data}));
    this.term.attachCustomKeyEventHandler(event => this.handleKey(event));
    this.screen.addEventListener('click', () => this.term.focus());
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
  async attach(file) {
    try {
      if (file.size > 10 * 1024 * 1024) throw new Error('File exceeds 10 MiB');
      const bytes = new Uint8Array(await file.arrayBuffer());
      let binary = ''; for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      const response = await fetch(`/api/terminals/${encodeURIComponent(this.address)}/put`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({filename:file.name || 'paste.png', data_base64:btoa(binary)})});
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
    if (!event.ctrlKey || !event.shiftKey || !['c', 'v'].includes(event.key.toLowerCase())) return true;
    if (event.type !== 'keydown') return false;
    event.preventDefault();
    if (event.key.toLowerCase() === 'c') {
      const selection = this.term.getSelection(); if (selection) navigator.clipboard.writeText(selection).catch(error => this.notice(`Copy failed: ${error.message}`));
    } else {
      this.readClipboard();
    }
    return false;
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
    this.lastCols = this.term.cols; this.lastRows = this.term.rows;
    this.connect();
  }
  connect() {
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    this.socket = new WebSocket(`${scheme}//${location.host}/ws/terminals/${encodeURIComponent(this.address)}?cols=${this.term.cols}&rows=${this.term.rows}`);
    this.socket.onopen = () => { this.connected = true; this.resize(false); };
    this.socket.onmessage = event => {
      let msg; try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.type === 'mode') { this.mode = msg.mode; this.onMode(msg.mode); if (msg.mode === 'snapshot') this.startPolling(); else this.resize(); }
      if (msg.type === 'output') { try { this.term.write(Uint8Array.from(atob(msg.data || ''), c => c.charCodeAt(0))); } catch {} }
      if (msg.type === 'snapshot') this.replace(msg.text || '');
      if (msg.type === 'closed') this.startPolling();
    };
    this.socket.onerror = () => this.startPolling(); this.socket.onclose = () => { this.connected = false; if (!this.closed) this.startPolling(); };
  }
  startPolling() { if (this.closed || this.poller) return; this.mode = 'snapshot'; this.onMode('snapshot'); this.poll(); this.poller = setInterval(() => this.poll(), 2000); }
  async poll() { try { const r = await fetch(`/api/terminals/${encodeURIComponent(this.address)}/read?lines=200`); if (r.ok) { const data = await r.json(); if (!this.closed) this.replace(data.text || ''); } } catch {} }
  resize(force = false) {
    if (this.closed || !this.host.isConnected || !this.host.clientWidth || !this.host.clientHeight) return;
    if (!this.socket) { this.mountAndConnect(); return; }
    this.fitAddon.fit();
    if (this.connected && (force || this.term.cols !== this.lastCols || this.term.rows !== this.lastRows)) {
      this.send({type:'resize', cols:this.term.cols, rows:this.term.rows});
      this.lastCols = this.term.cols; this.lastRows = this.term.rows;
    }
  }
  send(data) { if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(data)); }
  replace(text) { this.term.reset(); this.term.write(text.replace(/\r?\n/g, '\r\n')); }
  destroy() { this.closed=true; clearInterval(this.poller); clearTimeout(this.resizeTimer); clearTimeout(this.statusTimer); window.removeEventListener('resize', this.onWindowResize); this.observer.disconnect(); this.socket?.close(); this.term.dispose(); }
}
