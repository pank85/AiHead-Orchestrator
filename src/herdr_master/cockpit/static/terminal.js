export class TerminalPane {
  constructor(container, address, onMode = () => {}) {
    this.container = container; this.address = address; this.onMode = onMode; this.closed = false;
    this.screen = document.createElement('div'); this.screen.className = 'terminal-screen';
    this.screen.setAttribute('aria-label', `Terminal ${address}`); container.append(this.screen);
    this.term = new window.Terminal({cursorBlink:true, fontFamily:'ui-monospace, Consolas, monospace', fontSize:13, scrollback:5000, convertEol:false, theme:{background:'#080e17', foreground:'#d9e3ef', cursor:'#38bdf8'}});
    this.fitAddon = new window.FitAddon.FitAddon(); this.term.loadAddon(this.fitAddon);
    this.term.open(this.screen);
    this.term.onData(data => this.send({type:'input', data}));
    this.screen.addEventListener('click', () => this.term.focus());
    this.observer = new ResizeObserver(() => { clearTimeout(this.resizeTimer); this.resizeTimer = setTimeout(() => this.resize(), 120); });
    this.observer.observe(this.screen); this.connect();
  }
  connect() {
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    this.socket = new WebSocket(`${scheme}//${location.host}/ws/terminals/${encodeURIComponent(this.address)}?cols=${this.term.cols}&rows=${this.term.rows}`);
    this.socket.onopen = () => this.resize();
    this.socket.onmessage = event => {
      let msg; try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.type === 'mode') { this.mode = msg.mode; this.onMode(msg.mode); if (msg.mode === 'snapshot') this.startPolling(); else this.resize(); }
      if (msg.type === 'output') { try { this.term.write(Uint8Array.from(atob(msg.data || ''), c => c.charCodeAt(0))); } catch {} }
      if (msg.type === 'snapshot') this.replace(msg.text || '');
      if (msg.type === 'closed') this.startPolling();
    };
    this.socket.onerror = () => this.startPolling(); this.socket.onclose = () => { if (!this.closed) this.startPolling(); };
  }
  startPolling() { if (this.closed || this.poller) return; this.mode = 'snapshot'; this.onMode('snapshot'); this.poll(); this.poller = setInterval(() => this.poll(), 2000); }
  async poll() { try { const r = await fetch(`/api/terminals/${encodeURIComponent(this.address)}/read?lines=200`); if (r.ok) { const data = await r.json(); if (!this.closed) this.replace(data.text || ''); } } catch {} }
  resize() { if (this.closed || !this.screen.isConnected || !this.screen.clientWidth || !this.screen.clientHeight) return; this.fitAddon.fit(); this.send({type:'resize', cols:this.term.cols, rows:this.term.rows}); }
  send(data) { if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(data)); }
  replace(text) { this.term.reset(); this.term.write(text.replace(/\r?\n/g, '\r\n')); }
  destroy() { this.closed=true; clearInterval(this.poller); clearTimeout(this.resizeTimer); this.observer.disconnect(); this.socket?.close(); this.term.dispose(); }
}
