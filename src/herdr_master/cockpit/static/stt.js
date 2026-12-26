/**
 * Web Cockpit Speech-to-Text controller (zero external deps, safe DOM only).
 * Records via MediaRecorder, decodes & downsamples via Web Audio API to
 * 16 kHz 16-bit signed LE mono WAV, and posts raw binary audio to /api/stt/transcribe.
 */

const TARGET_SAMPLE_RATE = 16000;
const SVG_NS = 'http://www.w3.org/2000/svg';

export function formatDuration(totalSeconds) {
  const secs = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  const mm = String(Math.floor(secs / 60)).padStart(2, '0');
  const ss = String(secs % 60).padStart(2, '0');
  return `${mm}:${ss}`;
}

export function insertTranscriptText(currentValue, selectionStart, selectionEnd, transcript) {
  const base = String(currentValue ?? '');
  const clean = String(transcript ?? '').trim();
  const len = base.length;
  const start = Math.max(0, Math.min(len, Number.isFinite(selectionStart) ? selectionStart : len));
  const end = Math.max(start, Math.min(len, Number.isFinite(selectionEnd) ? selectionEnd : start));
  if (!clean) return {value: base, cursor: end};
  const before = base.slice(0, start);
  const after = base.slice(end);
  const needLeadingSpace = before.length > 0 && !/\s$/.test(before);
  const needTrailingSpace = after.length > 0 && !/^\s/.test(after);
  const inserted = `${needLeadingSpace ? ' ' : ''}${clean}${needTrailingSpace ? ' ' : ''}`;
  return {
    value: before + inserted + after,
    cursor: before.length + inserted.length,
  };
}

export function mixToMono(audioBuffer) {
  const channels = audioBuffer.numberOfChannels || 1;
  const length = audioBuffer.length || 0;
  if (channels <= 1) {
    return new Float32Array(audioBuffer.getChannelData(0));
  }
  const out = new Float32Array(length);
  for (let ch = 0; ch < channels; ch += 1) {
    const data = audioBuffer.getChannelData(ch);
    for (let i = 0; i < length; i += 1) {
      out[i] += data[i];
    }
  }
  const scale = 1 / channels;
  for (let i = 0; i < length; i += 1) {
    out[i] *= scale;
  }
  return out;
}

export function resampleTo16kMono(samples, sourceSampleRate) {
  const srcRate = Number(sourceSampleRate) || TARGET_SAMPLE_RATE;
  if (!samples || !samples.length) return new Float32Array(0);
  if (srcRate === TARGET_SAMPLE_RATE) {
    return samples instanceof Float32Array ? samples : Float32Array.from(samples);
  }
  const ratio = srcRate / TARGET_SAMPLE_RATE;
  const targetLength = Math.max(1, Math.round(samples.length / ratio));
  const out = new Float32Array(targetLength);
  if (ratio > 1) {
    // Box-filter averaging for clean anti-aliased downsampling.
    for (let i = 0; i < targetLength; i += 1) {
      const start = Math.floor(i * ratio);
      const end = Math.min(samples.length, Math.max(start + 1, Math.floor((i + 1) * ratio)));
      let sum = 0;
      for (let j = start; j < end; j += 1) sum += samples[j];
      out[i] = sum / (end - start);
    }
  } else {
    // Linear interpolation for upsampling.
    for (let i = 0; i < targetLength; i += 1) {
      const pos = i * ratio;
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const a = samples[Math.min(idx, samples.length - 1)];
      const b = samples[Math.min(idx + 1, samples.length - 1)];
      out[i] = a + (b - a) * frac;
    }
  }
  return out;
}

export function encodeWav16kMono(samples, sampleRate = TARGET_SAMPLE_RATE) {
  const mono16k = resampleTo16kMono(samples, sampleRate);
  const dataSize = mono16k.length * 2;
  const buffer = new ArrayBuffer(44 + dataSize);
  const view = new DataView(buffer);

  const writeAscii = (offset, str) => {
    for (let i = 0; i < str.length; i += 1) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true); // PCM fmt chunk size
  view.setUint16(20, 1, true); // AudioFormat = 1 (PCM)
  view.setUint16(22, 1, true); // NumChannels = 1 (mono)
  view.setUint32(24, TARGET_SAMPLE_RATE, true); // SampleRate = 16000
  view.setUint32(28, TARGET_SAMPLE_RATE * 2, true); // ByteRate = 32000
  view.setUint16(32, 2, true); // BlockAlign = 2
  view.setUint16(34, 16, true); // BitsPerSample = 16
  writeAscii(36, 'data');
  view.setUint32(40, dataSize, true);

  let offset = 44;
  for (let i = 0; i < mono16k.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, mono16k[i]));
    const int16 = clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff);
    view.setInt16(offset, int16, true);
    offset += 2;
  }
  return buffer;
}

async function decodeBlobToWav16kMono(blob) {
  const AudioCtx = globalThis.AudioContext || globalThis.webkitAudioContext;
  if (!AudioCtx) {
    throw new Error('Web Audio API is unavailable in this browser.');
  }
  const rawBytes = await blob.arrayBuffer();
  const audioCtx = new AudioCtx();
  try {
    const decoded = await audioCtx.decodeAudioData(rawBytes.slice(0));
    const OfflineCtx = globalThis.OfflineAudioContext || globalThis.webkitOfflineAudioContext;
    if (OfflineCtx && decoded.sampleRate !== TARGET_SAMPLE_RATE && decoded.duration > 0) {
      try {
        const targetFrames = Math.max(1, Math.ceil(decoded.duration * TARGET_SAMPLE_RATE));
        const offline = new OfflineCtx(1, targetFrames, TARGET_SAMPLE_RATE);
        const src = offline.createBufferSource();
        src.buffer = decoded;
        src.connect(offline.destination);
        src.start(0);
        const rendered = await offline.startRendering();
        return encodeWav16kMono(rendered.getChannelData(0), TARGET_SAMPLE_RATE);
      } catch {
        // Fall through to pure-JS mono mix + box-filter resampling.
      }
    }
    const mono = mixToMono(decoded);
    return encodeWav16kMono(mono, decoded.sampleRate);
  } finally {
    try {
      await audioCtx.close();
    } catch {
      /* Ignore close errors. */
    }
  }
}

function pickRecorderMimeType() {
  if (typeof globalThis.MediaRecorder !== 'function') return '';
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/ogg;codecs=opus',
    'audio/mp4',
  ];
  for (const mime of candidates) {
    if (typeof globalThis.MediaRecorder.isTypeSupported === 'function'
      && globalThis.MediaRecorder.isTypeSupported(mime)) {
      return mime;
    }
  }
  return '';
}

function createMicSvg(mode) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('width', '15');
  svg.setAttribute('height', '15');

  if (mode === 'recording') {
    const rect = document.createElementNS(SVG_NS, 'rect');
    rect.setAttribute('x', '4');
    rect.setAttribute('y', '4');
    rect.setAttribute('width', '8');
    rect.setAttribute('height', '8');
    rect.setAttribute('rx', '1.5');
    rect.setAttribute('fill', 'currentColor');
    svg.append(rect);
    return svg;
  }

  if (mode === 'transcribing') {
    const circle = document.createElementNS(SVG_NS, 'circle');
    circle.setAttribute('cx', '8');
    circle.setAttribute('cy', '8');
    circle.setAttribute('r', '5.5');
    circle.setAttribute('fill', 'none');
    circle.setAttribute('stroke', 'currentColor');
    circle.setAttribute('stroke-width', '1.8');
    circle.setAttribute('stroke-dasharray', '22 12');
    circle.setAttribute('stroke-linecap', 'round');
    svg.append(circle);
    return svg;
  }

  const capsule = document.createElementNS(SVG_NS, 'rect');
  capsule.setAttribute('x', '5.5');
  capsule.setAttribute('y', '1.8');
  capsule.setAttribute('width', '5');
  capsule.setAttribute('height', '7.6');
  capsule.setAttribute('rx', '2.5');
  capsule.setAttribute('fill', 'none');
  capsule.setAttribute('stroke', 'currentColor');
  capsule.setAttribute('stroke-width', '1.5');

  const arc = document.createElementNS(SVG_NS, 'path');
  arc.setAttribute('d', 'M3.5 7.5a4.5 4.5 0 0 0 9 0M8 12v2.4M5.8 14.4h4.4');
  arc.setAttribute('fill', 'none');
  arc.setAttribute('stroke', 'currentColor');
  arc.setAttribute('stroke-width', '1.5');
  arc.setAttribute('stroke-linecap', 'round');

  svg.append(capsule, arc);
  return svg;
}

export function createSTTController({
  micButton,
  cancelButton,
  statusEl,
  input,
  sendAction,
  notice,
  fetchStatus,
  getSelectedTerminal,
  getConnectionId,
}) {
  const ctx = {
    status: {
      enabled: false,
      provider: 'auto',
      resolved_provider: 'wyoming',
      auto_send: false,
      language: 'auto',
      max_seconds: 120,
    },
    phase: 'idle', // 'idle' | 'requesting' | 'recording' | 'transcribing'
    permissionRequest: null,
    stream: null,
    recorder: null,
    chunks: [],
    cancelled: false,
    elapsedSeconds: 0,
    timerId: null,
    maxTimerId: null,
    abortController: null,
  };

  function isHttpProvider() {
    return ctx.status.resolved_provider === 'openai' || ctx.status.provider === 'openai';
  }

  function clearTimers() {
    if (ctx.timerId !== null) {
      clearInterval(ctx.timerId);
      ctx.timerId = null;
    }
    if (ctx.maxTimerId !== null) {
      clearTimeout(ctx.maxTimerId);
      ctx.maxTimerId = null;
    }
  }

  function stopTracks() {
    if (ctx.stream) {
      for (const track of ctx.stream.getTracks()) {
        try {
          track.stop();
        } catch {
          /* Ignore track stop errors. */
        }
      }
      ctx.stream = null;
    }
  }

  function render() {
    if (!micButton) return;
    const enabled = Boolean(ctx.status.enabled);
    micButton.hidden = !enabled;
    micButton.classList.toggle('recording', ctx.phase === 'recording');
    micButton.classList.toggle('transcribing', ctx.phase === 'transcribing');
    micButton.setAttribute('aria-pressed', String(ctx.phase === 'recording'));
    micButton.disabled = ctx.phase === 'transcribing' || ctx.phase === 'requesting';

    const label = ctx.phase === 'recording'
      ? 'Stop recording (Alt+M)'
      : ctx.phase === 'transcribing'
        ? 'Transcribing audio...'
        : ctx.phase === 'requesting'
          ? 'Waiting for microphone permission…'
          : 'Voice input (Alt+M)';
    micButton.setAttribute('aria-label', label);
    micButton.title = label;
    micButton.replaceChildren(createMicSvg(ctx.phase));

    if (statusEl) {
      if (ctx.phase === 'recording') {
        statusEl.hidden = false;
        statusEl.className = 'stt-status recording';
        statusEl.textContent = formatDuration(ctx.elapsedSeconds);
      } else if (ctx.phase === 'transcribing' || ctx.phase === 'requesting') {
        statusEl.hidden = false;
        statusEl.className = 'stt-status transcribing';
        statusEl.textContent = ctx.phase === 'requesting' ? 'Microphone permission…' : 'Transcribing...';
      } else {
        statusEl.hidden = true;
        statusEl.className = 'stt-status';
        statusEl.textContent = '';
      }
    }

    if (cancelButton) {
      cancelButton.hidden = ctx.phase === 'idle';
      cancelButton.title = ctx.phase === 'transcribing' ? 'Cancel transcription (Esc)' : 'Cancel recording (Esc)';
    }
  }

  function resetToIdle() {
    clearTimers();
    stopTracks();
    ctx.recorder = null;
    ctx.chunks = [];
    ctx.abortController = null;
    ctx.permissionRequest = null;
    ctx.elapsedSeconds = 0;
    ctx.phase = 'idle';
    render();
  }

  async function uploadAndDeliver(blob, target) {
    ctx.phase = 'transcribing';
    // Register the abort controller before the async WAV decode so Esc/cancel
    // during decoding aborts the whole operation and never starts the fetch.
    const controller = new AbortController();
    ctx.abortController = controller;
    render();

    let payloadBody;
    let payloadMime;
    try {
      payloadBody = await decodeBlobToWav16kMono(blob);
      payloadMime = 'audio/wav';
    } catch {
      if (isHttpProvider() && blob.type) {
        const baseType = blob.type.split(';')[0].trim().toLowerCase();
        if (['audio/wav', 'audio/webm', 'audio/ogg', 'audio/mp4', 'audio/mpeg'].includes(baseType)) {
          payloadBody = blob;
          payloadMime = baseType;
        } else {
          resetToIdle();
          notice('Could not decode audio to WAV and recorded format is unsupported.');
          return;
        }
      } else {
        resetToIdle();
        notice('Could not decode recorded audio to 16 kHz mono WAV for Wyoming Whisper.');
        return;
      }
    }

    if (controller.signal.aborted || ctx.cancelled) {
      resetToIdle();
      notice('Transcription cancelled.');
      return;
    }

    try {
      const lang = String(ctx.status.language || '').trim();
      const params = new URLSearchParams();
      if (lang && lang.toLowerCase() !== 'auto') params.set('language', lang);
      const conn = typeof getConnectionId === 'function' ? String(getConnectionId() || '').trim() : '';
      if (conn) params.set('conn', conn);
      const qs = params.toString() ? `?${params.toString()}` : '';
      const response = await fetch(`/api/stt/transcribe${qs}`, {
        method: 'POST',
        headers: {'Content-Type': payloadMime},
        body: payloadBody,
        signal: controller.signal,
      });
      let data = {};
      try {
        data = await response.json();
      } catch {
        data = {};
      }
      if (!response.ok) {
        throw new Error(data.error?.message || `Transcription failed (${response.status})`);
      }

      const transcript = String(data.text || '').trim();
      if (controller.signal.aborted || ctx.cancelled) {
        resetToIdle();
        notice('Transcription cancelled.');
        return;
      }
      resetToIdle();
      if (typeof getSelectedTerminal === 'function' && target !== getSelectedTerminal()) {
        notice('Session changed. Voice input cancelled.');
        return;
      }
      if (!transcript) {
        notice('No speech detected.');
        return;
      }

      if (ctx.status.auto_send) {
        if (typeof sendAction === 'function') {
          await sendAction(transcript, target);
        }
      } else if (input) {
        const {value, cursor} = insertTranscriptText(
          input.value,
          input.selectionStart ?? input.value.length,
          input.selectionEnd ?? input.value.length,
          transcript,
        );
        input.value = value;
        input.focus();
        if (typeof input.setSelectionRange === 'function') {
          input.setSelectionRange(cursor, cursor);
        }
        notice(`Transcribed (${data.provider || 'stt'}, ${data.latency_ms ?? 0} ms)`);
      }
    } catch (err) {
      const aborted = err?.name === 'AbortError';
      resetToIdle();
      notice(aborted ? 'Transcription cancelled.' : (err?.message || 'Transcription failed.'));
    }
  }

  async function startRecording() {
    if (!ctx.status.enabled) return;
    const target = typeof getSelectedTerminal === 'function' ? getSelectedTerminal() : null;
    if (typeof getSelectedTerminal === 'function' && !target) {
      notice('Select a terminal before using voice input.');
      return;
    }
    const isSecure = globalThis.isSecureContext !== false;
    const hasGetUserMedia = Boolean(globalThis.navigator?.mediaDevices?.getUserMedia);
    if (!isSecure || !hasGetUserMedia) {
      notice('Microphone input requires HTTPS (or localhost) and browser microphone support.');
      return;
    }
    if (typeof globalThis.MediaRecorder !== 'function') {
      notice('This browser does not support MediaRecorder audio capture.');
      return;
    }

    const permissionRequest = Symbol();
    ctx.permissionRequest = permissionRequest;
    ctx.phase = 'requesting';
    render();
    let stream;
    try {
      stream = await globalThis.navigator.mediaDevices.getUserMedia({audio: true});
    } catch (err) {
      if (ctx.permissionRequest === permissionRequest) {
        resetToIdle();
        notice(`Microphone permission denied or unavailable: ${err?.message || 'access denied'}`);
      }
      return;
    }
    if (ctx.permissionRequest !== permissionRequest ||
        (typeof getSelectedTerminal === 'function' && getSelectedTerminal() !== target)) {
      for (const track of stream.getTracks()) track.stop();
      if (ctx.permissionRequest === permissionRequest) resetToIdle();
      return;
    }
    ctx.permissionRequest = null;

    const mimeType = pickRecorderMimeType();
    let recorder;
    try {
      recorder = mimeType
        ? new globalThis.MediaRecorder(stream, {mimeType})
        : new globalThis.MediaRecorder(stream);
    } catch (err) {
      for (const track of stream.getTracks()) track.stop();
      resetToIdle();
      notice(`Could not initialize audio recorder: ${err?.message || 'unsupported'}`);
      return;
    }

    ctx.stream = stream;
    ctx.recorder = recorder;
    ctx.chunks = [];
    ctx.cancelled = false;
    ctx.elapsedSeconds = 0;
    ctx.phase = 'recording';

    recorder.addEventListener('dataavailable', event => {
      if (event.data && event.data.size > 0) {
        ctx.chunks.push(event.data);
      }
    });

    recorder.addEventListener('stop', () => {
      clearTimers();
      stopTracks();
      const wasCancelled = ctx.cancelled;
      const blobType = recorder.mimeType || mimeType || 'audio/webm';
      const chunks = ctx.chunks;
      ctx.chunks = [];
      ctx.recorder = null;
      if (wasCancelled) {
        ctx.phase = 'idle';
        ctx.elapsedSeconds = 0;
        render();
        notice('Voice recording cancelled.');
        return;
      }
      if (!chunks.length) {
        ctx.phase = 'idle';
        ctx.elapsedSeconds = 0;
        render();
        notice('No audio captured.');
        return;
      }
      const blob = new Blob(chunks, {type: blobType});
      uploadAndDeliver(blob, target);
    });

    try {
      recorder.start(250);
    } catch (err) {
      for (const track of stream.getTracks()) {
        try {
          track.stop();
        } catch {
          /* Ignore track stop errors. */
        }
      }
      resetToIdle();
      notice(`Could not start audio recorder: ${err?.message || 'unsupported'}`);
      return;
    }
    render();

    ctx.timerId = setInterval(() => {
      ctx.elapsedSeconds += 1;
      if (statusEl && ctx.phase === 'recording') {
        statusEl.textContent = formatDuration(ctx.elapsedSeconds);
      }
    }, 1000);

    const maxSec = Math.max(1, Number(ctx.status.max_seconds) || 120);
    ctx.maxTimerId = setTimeout(() => {
      if (ctx.phase === 'recording') {
        notice(`Reached ${maxSec}s recording limit; transcribing...`);
        stopRecording();
      }
    }, maxSec * 1000);
  }

  function stopRecording() {
    if (ctx.phase !== 'recording' || !ctx.recorder) return;
    clearTimers();
    if (ctx.recorder.state !== 'inactive') {
      ctx.recorder.stop();
    }
  }

  function cancel() {
    if (ctx.phase === 'requesting') {
      resetToIdle();
      notice('Voice recording cancelled.');
      return true;
    }
    if (ctx.phase === 'recording') {
      ctx.cancelled = true;
      clearTimers();
      if (ctx.recorder && ctx.recorder.state !== 'inactive') {
        ctx.recorder.stop();
      } else {
        resetToIdle();
        notice('Voice recording cancelled.');
      }
      return true;
    }
    if (ctx.phase === 'transcribing' && ctx.abortController) {
      ctx.abortController.abort();
      return true;
    }
    return false;
  }

  function toggle() {
    if (!ctx.status.enabled) return;
    if (ctx.phase === 'idle') {
      startRecording();
    } else if (ctx.phase === 'recording') {
      stopRecording();
    }
  }

  function updateStatus(next) {
    if (!next || typeof next !== 'object') return;
    ctx.status = {
      enabled: Boolean(next.enabled),
      provider: String(next.provider || 'auto'),
      resolved_provider: String(next.resolved_provider || 'wyoming'),
      auto_send: Boolean(next.auto_send),
      language: String(next.language || 'auto'),
      max_seconds: Number(next.max_seconds) || 120,
    };
    if (!ctx.status.enabled && ctx.phase !== 'idle') {
      cancel();
    }
    render();
  }

  async function refreshStatus() {
    if (typeof fetchStatus !== 'function') return ctx.status;
    try {
      const next = await fetchStatus();
      updateStatus(next);
    } catch {
      /* Ignore transient status fetch failure. */
    }
    return ctx.status;
  }

  if (micButton) {
    micButton.addEventListener('click', () => toggle());
  }
  if (cancelButton) {
    cancelButton.addEventListener('click', () => cancel());
  }
  render();

  return {
    updateStatus,
    refreshStatus,
    toggle,
    cancel,
    isActive: () => ctx.phase !== 'idle',
    getState: () => ctx,
  };
}
