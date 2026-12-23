"""Tests for AiHead Web Cockpit Speech-to-Text (Wyoming Whisper + OpenAI-compatible)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pydantic import ValidationError

from herdr_master.cockpit.stt import (
    MAX_HTTP_RESPONSE_BYTES,
    MAX_TEXT_CHARS,
    WYOMING_CHUNK_BYTES,
    OpenAICompatibleSTTProvider,
    STTError,
    STTSecretsStore,
    WyomingWhisperProvider,
    _encode_wyoming_event,
    _read_wyoming_event,
    build_stt_provider,
)
from herdr_master.core.config import (
    HerdrMasterConfig,
    STTConfig,
    load_project_config,
    resolve_stt_env_overrides,
)


def _make_wav_bytes(
    *,
    sample_rate: int = 16000,
    duration_seconds: float = 0.25,
    channels: int = 1,
    sampwidth: int = 2,
) -> bytes:
    nframes = int(sample_rate * duration_seconds)
    samples = struct.pack(f"<{nframes * channels}h", *([1234] * (nframes * channels)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(samples)
    return buf.getvalue()


class _MockWyomingServer:
    def __init__(
        self,
        *,
        transcript_text: str = "hello from wyoming",
        inline_data: bool = False,
        return_error: bool = False,
        delay_seconds: float = 0.0,
    ) -> None:
        self.transcript_text = transcript_text
        self.inline_data = inline_data
        self.return_error = return_error
        self.delay_seconds = delay_seconds
        self.received_events: list[tuple[str, dict, bytes]] = []
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                event = await _read_wyoming_event(reader, timeout=5.0)
                if event is None:
                    break
                etype, data, payload = event
                self.received_events.append((etype, data, payload))
                if etype == "describe":
                    if self.delay_seconds:
                        await asyncio.sleep(self.delay_seconds)
                    writer.write(
                        _encode_wyoming_event(
                            "info",
                            data={"asr": [{"name": "faster-whisper", "models": []}]},
                        )
                    )
                    await writer.drain()
                    break
                if etype == "audio-stop":
                    if self.delay_seconds:
                        await asyncio.sleep(self.delay_seconds)
                    if self.return_error:
                        writer.write(
                            _encode_wyoming_event(
                                "error",
                                data={"code": "internal", "text": "RAW_INTERNAL_SECRET_TRACE"},
                            )
                        )
                    elif self.inline_data:
                        line = (
                            json.dumps(
                                {"type": "transcript", "data": {"text": self.transcript_text}}
                            )
                            + "\n"
                        ).encode("utf-8")
                        writer.write(line)
                    else:
                        writer.write(
                            _encode_wyoming_event(
                                "transcript",
                                data={"text": self.transcript_text},
                            )
                        )
                    await writer.drain()
                    break
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def _start_mock_openai_server(handler_cls):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, httpd.server_address[1]


# ---------------------------------------------------------------------------
# Config & Secret Hygiene
# ---------------------------------------------------------------------------


def test_stt_config_rejects_api_key_in_toml(tmp_path: Path):
    with pytest.raises(ValidationError, match="api_key"):
        STTConfig.model_validate({"enabled": True, "api_key": "sk-forbidden"})

    with pytest.raises(ValidationError, match="api_key"):
        STTConfig.model_validate({"API_KEY": "sk-forbidden"})

    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text('[stt]\nenabled = true\napi_key = "sk-leak"\n', encoding="utf-8")
    with pytest.raises(ValidationError, match="api_key"):
        load_project_config(cfg_path)


def test_stt_config_rejects_crlf_in_model_and_language():
    for field in ("model", "language"):
        for bad in ("value\n", "\rvalue", "va\rlue", "va\nlue"):
            with pytest.raises(ValidationError, match=field):
                STTConfig.model_validate({field: bad})
    # Plain values still pass and are normalized.
    normalized = STTConfig.model_validate({"model": " whisper-1 ", "language": " en "})
    assert normalized.model == "whisper-1"
    assert normalized.language == "en"


def test_stt_config_rejects_embedded_credentials_query_and_fragment():
    for bad_uri in (
        "https://user:pass@api.openai.com/v1",
        "http://user@127.0.0.1:8000/v1",
        "https://api.openai.com/v1?api_key=sk-123",
        "https://api.openai.com/v1#frag",
        "tcp://user:pass@127.0.0.1:10300",
        "tcp://127.0.0.1:10300/path",
        "ftp://127.0.0.1:21",
    ):
        with pytest.raises(ValidationError):
            STTConfig.model_validate({"uri": bad_uri})


def test_stt_env_overrides_do_not_mutate_base_config():
    base = STTConfig(
        enabled=True,
        provider="auto",
        uri="tcp://127.0.0.1:10300",
        model="whisper-1",
        language="auto",
    )
    env = {
        "AIHEAD_STT_URI": "https://api.openai.com/v1",
        "AIHEAD_STT_MODEL": "gpt-4o-mini-transcribe",
        "AIHEAD_STT_LANGUAGE": "el",
    }
    eff, overridden = resolve_stt_env_overrides(base, env=env)
    assert eff.uri == "https://api.openai.com/v1"
    assert eff.model == "gpt-4o-mini-transcribe"
    assert eff.language == "el"
    assert set(overridden) == {"uri", "model", "language"}
    # Original config remains untouched
    assert base.uri == "tcp://127.0.0.1:10300"
    assert base.model == "whisper-1"
    assert base.language == "auto"


def test_stt_secrets_store_permissions_and_env_precedence(tmp_path: Path):
    auth_dir = tmp_path / "cockpit-auth"
    store = STTSecretsStore(auth_dir)

    assert store.resolve_api_key(env={}) == (None, "none")
    assert store.status(env={}) == {"api_key_set": False, "api_key_source": "none"}

    store.set_api_key("sk-stored-secret")
    assert store.secrets_path.is_file()
    mode = stat.S_IMODE(os.stat(store.secrets_path).st_mode)
    dir_mode = stat.S_IMODE(os.stat(auth_dir).st_mode)
    assert mode == 0o600
    assert dir_mode == 0o700

    assert store.resolve_api_key(env={}) == ("sk-stored-secret", "stored")
    assert store.status(env={}) == {"api_key_set": True, "api_key_source": "stored"}
    assert "sk-stored-secret" not in json.dumps(store.status(env={}))

    # Precedence: AIHEAD_STT_API_KEY > STT_API_KEY > stt_secrets.json
    assert store.resolve_api_key(env={"STT_API_KEY": "sk-fallback"}) == ("sk-fallback", "env")
    assert store.resolve_api_key(
        env={"AIHEAD_STT_API_KEY": "sk-primary", "STT_API_KEY": "sk-fallback"}
    ) == ("sk-primary", "env")

    store.clear_api_key()
    assert not store.secrets_path.exists()
    assert store.resolve_api_key(env={}) == (None, "none")


# ---------------------------------------------------------------------------
# Wyoming Whisper Provider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wyoming_transcribe_streams_chunks_and_languages():
    wav = _make_wav_bytes(sample_rate=16000, duration_seconds=0.5)  # 16000 B PCM -> 4 chunks
    mock = _MockWyomingServer(transcript_text="  καλημέρα κόσμε  ")
    await mock.start()
    try:
        cfg = STTConfig(
            enabled=True,
            provider="auto",
            uri=f"tcp://127.0.0.1:{mock.port}",
            language="el",
            allowed_languages=["el", "en"],
            timeout_seconds=5.0,
        )
        provider = build_stt_provider(cfg)
        assert isinstance(provider, WyomingWhisperProvider)

        result = await provider.transcribe(wav, content_type="audio/wav")
        assert result.text == "καλημέρα κόσμε"
        assert result.provider == "wyoming"
        assert result.latency_ms >= 0

        event_types = [e[0] for e in mock.received_events]
        assert event_types[0] == "transcribe"
        assert event_types[1] == "audio-start"
        assert event_types[-1] == "audio-stop"
        assert mock.received_events[0][1] == {
            "language": "el",
            "allowed_languages": ["el", "en"],
        }
        assert mock.received_events[1][1] == {"rate": 16000, "width": 2, "channels": 1}

        chunks = [e for e in mock.received_events if e[0] == "audio-chunk"]
        assert len(chunks) >= 2
        assert all(len(c[2]) <= WYOMING_CHUNK_BYTES for c in chunks)
        assert sum(len(c[2]) for c in chunks) == 16000
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_wyoming_auto_language_omits_language_keeps_allowed_and_caps_text():
    long_text = "x" * (MAX_TEXT_CHARS + 500)
    mock = _MockWyomingServer(transcript_text=long_text, inline_data=True)
    await mock.start()
    try:
        cfg = STTConfig(
            enabled=True,
            provider="wyoming",
            uri=f"tcp://127.0.0.1:{mock.port}",
            language="auto",
            allowed_languages=["el", "en"],
        )
        provider = WyomingWhisperProvider(cfg)
        result = await provider.transcribe(_make_wav_bytes(), content_type="audio/wav")
        assert len(result.text) == MAX_TEXT_CHARS
        assert "language" not in mock.received_events[0][1]
        assert mock.received_events[0][1]["allowed_languages"] == ["el", "en"]

        conn = await provider.test_connection()
        assert conn["ok"] is True
        assert conn["provider"] == "wyoming"
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_wyoming_errors_are_sanitized_and_validated():
    wav = _make_wav_bytes()

    # Non-WAV rejected with 415
    cfg = STTConfig(enabled=True, provider="wyoming", uri="tcp://127.0.0.1:10300")
    provider = WyomingWhisperProvider(cfg)
    with pytest.raises(STTError) as exc_415:
        await provider.transcribe(b"webm-data", content_type="audio/webm")
    assert exc_415.value.status_code == 415

    # Stereo WAV rejected with 415
    stereo_wav = _make_wav_bytes(channels=2)
    with pytest.raises(STTError) as exc_stereo:
        await provider.transcribe(stereo_wav, content_type="audio/wav")
    assert exc_stereo.value.status_code == 415

    # Corrupt WAV rejected with 400
    with pytest.raises(STTError) as exc_bad:
        await provider.transcribe(b"not-a-wav", content_type="audio/wav")
    assert exc_bad.value.status_code == 400

    # Upstream error sanitized (never echoes RAW_INTERNAL_SECRET_TRACE)
    err_server = _MockWyomingServer(return_error=True)
    await err_server.start()
    try:
        err_provider = WyomingWhisperProvider(
            STTConfig(enabled=True, uri=f"tcp://127.0.0.1:{err_server.port}")
        )
        with pytest.raises(STTError) as exc_err:
            await err_provider.transcribe(wav, content_type="audio/wav")
        assert exc_err.value.status_code == 502
        assert "RAW_INTERNAL_SECRET_TRACE" not in str(exc_err.value)
    finally:
        await err_server.stop()

    # Timeout -> 504
    slow_server = _MockWyomingServer(delay_seconds=1.0)
    await slow_server.start()
    try:
        slow_provider = WyomingWhisperProvider(
            STTConfig(
                enabled=True,
                uri=f"tcp://127.0.0.1:{slow_server.port}",
                timeout_seconds=0.15,
            )
        )
        with pytest.raises(STTError) as exc_timeout:
            await slow_provider.transcribe(wav, content_type="audio/wav")
        assert exc_timeout.value.status_code == 504
    finally:
        await slow_server.stop()


# ---------------------------------------------------------------------------
# OpenAI-Compatible HTTP Provider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_provider_multipart_auth_and_connectivity(tmp_path: Path):
    captured: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            captured.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                }
            )
            body = json.dumps({"data": [{"id": "whisper-1"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": raw,
                }
            )
            body = json.dumps({"text": "hello from openai"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd, port = _start_mock_openai_server(Handler)
    try:
        store = STTSecretsStore(tmp_path / "auth")
        store.set_api_key("sk-super-secret-token")

        cfg = STTConfig(
            enabled=True,
            provider="auto",
            uri=f"http://127.0.0.1:{port}",
            model="whisper-1",
            language="en",
            timeout_seconds=5.0,
        )
        provider = build_stt_provider(cfg, secrets_store=store, env={})
        assert isinstance(provider, OpenAICompatibleSTTProvider)

        res = await provider.transcribe(b"fake-webm-bytes", content_type="audio/webm;codecs=opus")
        assert res.text == "hello from openai"
        assert res.provider == "openai"

        post_req = captured[-1]
        assert post_req["path"] == "/v1/audio/transcriptions"
        assert post_req["auth"] == "Bearer sk-super-secret-token"
        assert "multipart/form-data; boundary=" in post_req["content_type"]
        assert b'name="model"\r\n\r\nwhisper-1' in post_req["body"]
        assert b'name="response_format"\r\n\r\njson' in post_req["body"]
        assert b'name="language"\r\n\r\nen' in post_req["body"]
        assert b'filename="audio.webm"' in post_req["body"]
        assert b"fake-webm-bytes" in post_req["body"]

        # Without key -> no Authorization header, auto language omitted
        no_key_provider = OpenAICompatibleSTTProvider(
            STTConfig(enabled=True, uri=f"http://127.0.0.1:{port}/v1", language="auto"),
            api_key=None,
        )
        await no_key_provider.transcribe(_make_wav_bytes(), content_type="audio/wav")
        post_no_key = captured[-1]
        assert post_no_key["auth"] is None
        assert b'name="language"' not in post_no_key["body"]

        # Test connection
        probe = await provider.test_connection()
        assert probe["ok"] is True
        assert probe["provider"] == "openai"
        assert captured[-1]["path"] == "/v1/models"
        assert captured[-1]["auth"] == "Bearer sk-super-secret-token"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_openai_provider_rejects_redirect_caps_response_and_sanitizes_errors():
    secret = "sk-never-leak-this-key"
    mode = {"behavior": "redirect"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            b = mode["behavior"]
            if b == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/steal")
                self.end_headers()
            elif b == "auth_fail":
                body = f'{{"error": "bad key {secret} raw upstream secret"}}'.encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif b == "oversized":
                body = b'{"text":"' + (b"a" * (MAX_HTTP_RESPONSE_BYTES + 100)) + b'"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif b == "slow":
                time.sleep(0.6)
                body = b'{"text":"late"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    httpd, port = _start_mock_openai_server(Handler)
    try:
        cfg = STTConfig(
            enabled=True,
            provider="openai",
            uri=f"http://127.0.0.1:{port}/v1/audio/transcriptions",
            timeout_seconds=0.25,
        )
        provider = OpenAICompatibleSTTProvider(cfg, api_key=secret)
        wav = _make_wav_bytes()

        mode["behavior"] = "redirect"
        with pytest.raises(STTError) as exc_redir:
            await provider.transcribe(wav, content_type="audio/wav")
        assert exc_redir.value.status_code == 502
        assert "redirect" in str(exc_redir.value).lower()

        mode["behavior"] = "auth_fail"
        with pytest.raises(STTError) as exc_auth:
            await provider.transcribe(wav, content_type="audio/wav")
        assert exc_auth.value.status_code == 502
        assert secret not in str(exc_auth.value)
        assert "raw upstream secret" not in str(exc_auth.value)

        mode["behavior"] = "oversized"
        with pytest.raises(STTError) as exc_big:
            await provider.transcribe(wav, content_type="audio/wav")
        assert exc_big.value.status_code == 502

        mode["behavior"] = "slow"
        with pytest.raises(STTError) as exc_slow:
            await provider.transcribe(wav, content_type="audio/wav")
        assert exc_slow.value.status_code == 504
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# Frontend stt.js WAV encoder & transcript insertion helpers (Node.js)
# ---------------------------------------------------------------------------


def test_stt_js_wav_encoder_and_text_helpers():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to test stt.js")

    stt_js = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/stt.js"
    script = f"""
import assert from 'node:assert/strict';
import {{
  formatDuration,
  insertTranscriptText,
  encodeWav16kMono,
}} from {json.dumps(stt_js.as_uri())};

assert.equal(formatDuration(0), '00:00');
assert.equal(formatDuration(65), '01:05');

// Smart spacing at cursor
assert.deepEqual(
  insertTranscriptText('', 0, 0, '  hello world  '),
  {{value: 'hello world', cursor: 11}},
);
assert.deepEqual(
  insertTranscriptText('run', 3, 3, 'tests'),
  {{value: 'run tests', cursor: 9}},
);
assert.deepEqual(
  insertTranscriptText('run now', 3, 3, 'all'),
  {{value: 'run all now', cursor: 7}},
);
assert.deepEqual(
  insertTranscriptText('hello world', 6, 11, 'there'),
  {{value: 'hello there', cursor: 11}},
);

// Downsample 48 kHz -> 16 kHz mono 16-bit WAV
const samples = new Float32Array(4800);
for (let i = 0; i < samples.length; i++) {{
  samples[i] = Math.sin((2 * Math.PI * 440 * i) / 48000) * 0.5;
}}
const wavBuf = encodeWav16kMono(samples, 48000);
process.stdout.write(Buffer.from(wavBuf).toString('base64'));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}"

    import base64

    wav_bytes = base64.b64decode(proc.stdout.strip())
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getcomptype() == "NONE"
        assert wf.getnframes() == 1600


def test_herdr_master_config_has_stt_defaults():
    cfg = HerdrMasterConfig()
    assert cfg.stt.enabled is False
    assert cfg.stt.provider == "auto"
    assert cfg.stt.uri == "tcp://127.0.0.1:10300"
    assert cfg.stt.model == "whisper-1"
    assert cfg.stt.language == "auto"
    assert cfg.stt.allowed_languages == []
    assert cfg.stt.timeout_seconds == 60.0
    assert cfg.stt.max_seconds == 120
    assert cfg.stt.auto_send is False


def test_stt_controller_inserts_draft_and_pins_auto_send_to_original_session():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise STT controller delivery")
    stt_js = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/stt.js"
    script = f"import {{createSTTController}} from {json.dumps(stt_js.as_uri())};\n" + """
import assert from 'node:assert/strict';
let target = 'main';
const sent = [], notices = [];
let stopped = 0;
const stream = {getTracks: () => [{stop: () => stopped++}]};
Object.defineProperty(globalThis, 'navigator', {configurable:true, value:{mediaDevices:{
  getUserMedia: async () => stream,
}}});
globalThis.MediaRecorder = class {
  static isTypeSupported() {return true;}
  constructor() {this.state='inactive'; this.mimeType='audio/webm'; this.events={};}
  addEventListener(name, callback) {this.events[name]=callback;}
  start() {this.state='recording';}
  stop() {
    this.state='inactive';
    this.events.dataavailable({data:new Blob(['audio'],{type:'audio/webm'})});
    this.events.stop();
  }
};
let resolveFetch;
globalThis.fetch = () => new Promise(resolve => {resolveFetch = resolve;});
const input = {value:'Draft', selectionStart:5, selectionEnd:5, focus(){}, setSelectionRange(){}};
const controller = createSTTController({input, notice:value=>notices.push(value),
  sendAction: async (value, session) => sent.push([value,session]),
  getSelectedTerminal: () => target});
const until = async predicate => {
  for(let i=0;i<100;i++){if(predicate()) return; await new Promise(r=>setImmediate(r));}
  throw new Error('Timed out waiting for STT state');
};
const settings={enabled:true,provider:'openai',resolved_provider:'openai',auto_send:false};
controller.updateStatus(settings);
async function record() {
  resolveFetch=undefined;
  controller.toggle();
  await until(()=>controller.getState().phase==='recording');
  controller.toggle();
  await until(()=>typeof resolveFetch==='function');
}
const complete=()=>resolveFetch({ok:true,json:async()=>({text:'hello',provider:'openai'})});
await record(); complete(); await until(()=>!controller.isActive());
assert.equal(input.value,'Draft hello');
assert.equal(sent.length,0);
controller.updateStatus({...settings,auto_send:true});
await record(); complete(); await until(()=>!controller.isActive());
assert.deepEqual(sent,[['hello','main']]);
await record(); target='worker'; complete(); await until(()=>!controller.isActive());
assert.deepEqual(sent,[['hello','main']]);
assert.ok(notices.includes('Session changed. Voice input cancelled.'));
let resolvePermission;
navigator.mediaDevices.getUserMedia=()=>new Promise(resolve=>{resolvePermission=resolve;});
controller.toggle();
assert.equal(controller.getState().phase,'requesting');
assert.equal(controller.cancel(),true);
resolvePermission(stream);
await until(()=>stopped===4);
assert.equal(controller.getState().phase,'idle');
assert.deepEqual(sent,[['hello','main']]);
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
