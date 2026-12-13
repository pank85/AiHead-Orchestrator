const palette = ['#000000','#cd3131','#0dbc79','#e5e510','#2472c8','#bc3fbc','#11a8cd','#e5e5e5','#666666','#f14c4c','#23d18b','#f5f543','#3b8eea','#d670d6','#29b8db','#ffffff'];
function color256(n) {
  if (n < 16) return palette[n];
  if (n < 232) { n -= 16; const c = v => v ? 55 + v * 40 : 0; return `rgb(${c(Math.floor(n / 36))},${c(Math.floor(n / 6) % 6)},${c(n % 6)})`; }
  const v = 8 + (n - 232) * 10; return `rgb(${v},${v},${v})`;
}

// A small screen model keeps control sequences and terminal text out of HTML parsing.
export class TerminalPane {
  constructor(container, address, onMode = () => {}) {
    this.container = container; this.address = address; this.onMode = onMode;
    this.lines = [[]]; this.row = 0; this.col = 0; this.style = {}; this.pending = ''; this.closed = false; this.decoder = new TextDecoder();
    this.screen = document.createElement('div'); this.screen.className = 'terminal-screen'; this.screen.tabIndex = 0;
    this.screen.setAttribute('role', 'textbox'); this.screen.setAttribute('aria-multiline', 'true'); this.screen.setAttribute('aria-label', `Terminal ${address}`);
    container.append(this.screen);
    this.screen.addEventListener('keydown', e => this.key(e));
    this.screen.addEventListener('paste', e => { e.preventDefault(); this.send({type:'input', data:e.clipboardData.getData('text')}); });
    this.observer = new ResizeObserver(() => { clearTimeout(this.resizeTimer); this.resizeTimer = setTimeout(() => this.resize(), 120); });
    this.observer.observe(this.screen); this.connect();
  }
  dimensions() { return {cols:Math.min(500, Math.max(20, Math.floor((this.screen.clientWidth - 24) / 7.8))), rows:Math.min(200, Math.max(5, Math.floor((this.screen.clientHeight - 24) / 17.55)))}; }
  connect() {
    const {cols, rows} = this.dimensions(); const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    this.socket = new WebSocket(`${scheme}//${location.host}/ws/terminals/${encodeURIComponent(this.address)}?cols=${cols}&rows=${rows}`);
    this.socket.onmessage = event => {
      let msg; try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.type === 'mode') { this.mode = msg.mode; this.onMode(msg.mode); if (msg.mode === 'snapshot') this.startPolling(); }
      if (msg.type === 'output') { let data = msg.data || ''; try { data = this.decoder.decode(Uint8Array.from(atob(data), c => c.charCodeAt(0)), {stream:true}); } catch {} this.write(data); }
      if (msg.type === 'snapshot') this.replace(msg.text || '');
      if (msg.type === 'closed') this.startPolling();
    };
    this.socket.onerror = () => this.startPolling(); this.socket.onclose = () => { if (!this.closed) this.startPolling(); };
  }
  startPolling() { if (this.closed || this.poller) return; this.mode = 'snapshot'; this.onMode('snapshot'); this.poll(); this.poller = setInterval(() => this.poll(), 2000); }
  async poll() { try { const r = await fetch(`/api/terminals/${encodeURIComponent(this.address)}/read?lines=200`); if (r.ok) { const data = await r.json(); this.replace(data.text || ''); } } catch {} }
  resize() { this.send({type:'resize', ...this.dimensions()}); }
  send(data) { if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(data)); }
  key(e) {
    if (e.altKey || e.metaKey) return;
    const keys = {Enter:'\r',Backspace:'\x7f',Tab:'\t',Escape:'\x1b',ArrowUp:'\x1b[A',ArrowDown:'\x1b[B',ArrowRight:'\x1b[C',ArrowLeft:'\x1b[D',Home:'\x1b[H',End:'\x1b[F',Delete:'\x1b[3~'};
    let data = keys[e.key]; if (e.ctrlKey && e.key.length === 1) { const n = e.key.toUpperCase().charCodeAt(0); if (n >= 64 && n <= 95) data = String.fromCharCode(n - 64); }
    else if (!data && e.key.length === 1) data = e.key;
    if (data) { e.preventDefault(); this.send({type:'input',data}); }
  }
  replace(text) { this.lines=[[]]; this.row=0; this.col=0; this.style={}; this.pending=''; this.write(text); }
  sgr(args) {
    const a = args.length ? args : [0];
    for (let i=0;i<a.length;i++) { const n = a[i] || 0;
      if (n === 0) this.style={}; else if (n === 1) this.style.bold=true; else if (n === 2) this.style.dim=true; else if (n === 3) this.style.italic=true; else if (n === 4) this.style.underline=true; else if (n === 7) this.style.inverse=true;
      else if (n === 22) { delete this.style.bold; delete this.style.dim; } else if (n === 23) delete this.style.italic; else if (n === 24) delete this.style.underline; else if (n === 27) delete this.style.inverse;
      else if (n === 39) delete this.style.fg; else if (n === 49) delete this.style.bg;
      else if (n>=30 && n<=37) this.style.fg=palette[n-30]; else if(n>=90 && n<=97) this.style.fg=palette[n-90+8]; else if(n>=40 && n<=47) this.style.bg=palette[n-40]; else if(n>=100 && n<=107) this.style.bg=palette[n-100+8];
      else if(n===38 || n===48) { const key=n===38?'fg':'bg'; if(a[i+1]===5 && Number.isFinite(a[i+2])) { this.style[key]=color256(a[i+2]); i+=2; } else if(a[i+1]===2 && a.length>i+4) { this.style[key]=`rgb(${a[i+2]},${a[i+3]},${a[i+4]})`; i+=4; } }
    }
  }
  write(text) {
    text = this.pending + text; this.pending='';
    for (let i=0;i<text.length;i++) { const ch=text[i];
      if(ch==='\x1b') { if(i+1>=text.length) { this.pending=text.slice(i); break; } if(text[i+1]==='[') { const match=text.slice(i).match(/^\x1b\[([0-9;?]*)([ -/]*)([@-~])/); if(!match) { this.pending=text.slice(i); break; } i+=match[0].length-1; const args=match[1].split(';').map(Number), n=args[0]||1, op=match[3]; if(op==='m') this.sgr(args); else if(op==='H'||op==='f') { this.row=Math.max(0,(args[0]||1)-1); this.col=Math.max(0,(args[1]||1)-1); } else if(op==='A') this.row=Math.max(0,this.row-n); else if(op==='B') this.row+=n; else if(op==='C') this.col+=n; else if(op==='D') this.col=Math.max(0,this.col-n); else if(op==='G') this.col=n-1; else if(op==='J' && (args[0]===2||args[0]===3)) { this.lines=[[]]; this.row=0; this.col=0; } else if(op==='K') { const line=this.lines[this.row]||[]; if(args[0]===2) this.lines[this.row]=[]; else if(args[0]===1) line.splice(0,this.col+1,...Array(this.col+1).fill(null)); else line.length=Math.min(line.length,this.col); } continue; }
        if(text[i+1]===']') { const end=text.indexOf('\x07',i+2), st=text.indexOf('\x1b\\',i+2); const stop=end<0?st:st<0?end:Math.min(end,st); if(stop<0) { this.pending=text.slice(i); break; } i=stop+(stop===st?1:0); continue; } i++; continue; }
      if(ch==='\n') { this.row++; this.col=0; } else if(ch==='\r') this.col=0; else if(ch==='\b') this.col=Math.max(0,this.col-1); else if(ch==='\t') this.col+=8-this.col%8; else if(ch>=' ') { while(this.lines.length<=this.row) this.lines.push([]); this.lines[this.row][this.col++]={ch,style:{...this.style}}; }
      if(this.row>3000) { this.lines.splice(0,1000); this.row-=1000; }
    }
    this.render();
  }
  render() { const fragment=document.createDocumentFragment(); this.lines.forEach((line,index)=>{ let span, previous=''; for(let i=0;i<line.length;i++) { const cell=line[i]||{ch:' ',style:{}}; const key=JSON.stringify(cell.style); if(key!==previous || !span) { span=document.createElement('span'); const s=cell.style; span.style.color=s.inverse?(s.bg||'#0b0f17'):(s.fg||''); span.style.backgroundColor=s.inverse?(s.fg||'#d9e3ef'):(s.bg||''); if(s.bold) span.style.fontWeight='bold'; if(s.dim) span.style.opacity='.6'; if(s.italic) span.style.fontStyle='italic'; if(s.underline) span.style.textDecoration='underline'; fragment.append(span); previous=key; } span.append(document.createTextNode(cell.ch)); } if(index<this.lines.length-1) fragment.append(document.createTextNode('\n')); }); const atBottom=this.screen.scrollHeight-this.screen.scrollTop-this.screen.clientHeight<50; this.screen.replaceChildren(fragment); if(atBottom) this.screen.scrollTop=this.screen.scrollHeight; }
  destroy() { this.closed=true; clearInterval(this.poller); clearTimeout(this.resizeTimer); this.observer.disconnect(); this.socket?.close(); }
}
