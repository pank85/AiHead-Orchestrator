"""Speech-to-text providers and write-only secret storage (100% Python stdlib)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import socket
import struct
import tempfile
import time
import urllib.error
import urllib.request
import wave
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from herdr_master.core.config import (
    STTConfig,
    resolve_stt_api_key_env,
    validate_stt_uri,
)

from .fs_lock import file_lock

MAX_AUDIO_BYTES = 15 * 1024 * 1024
MAX_TEXT_CHARS = 16384
MAX_HTTP_RESPONSE_BYTES = 1024 * 1024
WYOMING_CHUNK_BYTES = 4096
MAX_WYOMING_LINE_BYTES = 65536
MAX_WYOMING_EVENT_DATA_BYTES = 262144
MAX_WYOMING_PAYLOAD_BYTES = 262144

ALLOWED_AUDIO_CONTENT_TYPES: dict[str, str] = {
    "audio/wav": "wav",
    "audio/wave": "wav",
    "audio/x-wav": "wav",
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/mpeg": "mp3",
}


class STTError(Exception):
    """Sanitized speech-to-text error suitable for HTTP responses.

    Messages must never contain API keys, bearer tokens, or raw upstream bodies.
    """

    def __init__(self, message: str, *, status_code: int = 502, code: str = "stt_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    provider: Literal["wyoming", "openai"]
    latency_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "provider": self.provider,
            "latency_ms": self.latency_ms,
        }


def normalize_audio_content_type(content_type: str | None) -> tuple[str, str]:
    """Return ``(base_mime, extension)`` or raise STTError(415)."""
    raw = (content_type or "").split(";", 1)[0].strip().lower()
    ext = ALLOWED_AUDIO_CONTENT_TYPES.get(raw)
    if ext is None:
        raise STTError(
            "Unsupported audio content type; expected audio/wav, audio/webm, "
            "audio/ogg, audio/mp4, or audio/mpeg.",
            status_code=415,
            code="unsupported_media_type",
        )
    normalized_mime = "audio/wav" if ext == "wav" else raw
    return normalized_mime, ext


def validate_language_override(language: str | None) -> str | None:
    """Validate an optional query-string language override."""
    if language is None:
        return None
    cleaned = language.strip()
    if not cleaned:
        return None
    if len(cleaned) > 32 or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise STTError(
            "Invalid language parameter.",
            status_code=400,
            code="invalid_language",
        )
    return cleaned


def resolve_provider_kind(config: STTConfig) -> Literal["wyoming", "openai"]:
    """Determine concrete STT provider from config.provider and config.uri."""
    try:
        uri = validate_stt_uri(config.uri, provider=config.provider)
    except ValueError as exc:
        raise STTError(str(exc), status_code=400, code="invalid_config") from exc
    if config.provider == "wyoming":
        return "wyoming"
    if config.provider == "openai":
        return "openai"
    scheme = (urlsplit(uri).scheme or "").lower()
    if scheme == "tcp":
        return "wyoming"
    if scheme in ("http", "https"):
        return "openai"
    raise STTError("Unsupported STT URI scheme.", status_code=400, code="invalid_config")


class STTSecretsStore:
    """Write-only API key store at ``<auth_dir>/stt_secrets.json`` (mode 0600)."""

    def __init__(self, auth_dir: Path | None = None) -> None:
        self.auth_dir = (
            Path(auth_dir) if auth_dir is not None else Path.home() / ".config" / "aihead-cockpit"
        )

    @property
    def secrets_path(self) -> Path:
        return self.auth_dir / "stt_secrets.json"

    @contextmanager
    def _locked(self, *, write: bool = False):
        self.auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.auth_dir, 0o700)
        with file_lock(self.auth_dir / ".stt_secrets.lock", shared=not write):
            path = self.secrets_path
            data: dict[str, Any] = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, ValueError):
                    data = {}
            yield data
            if write:
                if data:
                    fd_tmp, tmp_name = tempfile.mkstemp(
                        dir=self.auth_dir,
                        prefix=".stt-secrets-",
                        suffix=".tmp",
                    )
                    try:
                        if hasattr(os, "fchmod"):
                            os.fchmod(fd_tmp, 0o600)
                        with os.fdopen(fd_tmp, "w", encoding="utf-8") as stream:
                            json.dump(data, stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(tmp_name, path)
                        if os.name != "nt":
                            os.chmod(path, 0o600)
                    finally:
                        if os.path.exists(tmp_name):
                            os.unlink(tmp_name)
                else:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass

    def set_api_key(self, api_key: str) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("API key must be a non-empty string.")
        cleaned = api_key.strip()
        if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
            raise ValueError("API key contains invalid control characters.")
        with self._locked(write=True) as data:
            data["api_key"] = cleaned

    def clear_api_key(self) -> None:
        with self._locked(write=True) as data:
            data.pop("api_key", None)

    def get_stored_api_key(self) -> str | None:
        if not self.secrets_path.is_file():
            return None
        with self._locked(write=False) as data:
            raw = data.get("api_key")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def resolve_api_key(
        self, env: Mapping[str, str] | None = None
    ) -> tuple[str | None, Literal["env", "stored", "none"]]:
        """Resolve API key: AIHEAD_STT_API_KEY -> STT_API_KEY -> stt_secrets.json."""
        env_key = resolve_stt_api_key_env(env)
        if env_key:
            return env_key, "env"
        stored = self.get_stored_api_key()
        if stored:
            return stored, "stored"
        return None, "none"

    def status(self, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Return safe status metadata without ever exposing the raw key."""
        key, source = self.resolve_api_key(env)
        return {
            "api_key_set": bool(key),
            "api_key_source": source,
        }


def _read_wav_pcm(audio_bytes: bytes, *, max_seconds: int) -> tuple[bytes, int, int, int]:
    """Decode uncompressed 16-bit signed LE mono PCM from a WAV buffer."""
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            comptype = wf.getcomptype()
            nframes = wf.getnframes()
            pcm = wf.readframes(nframes)
    except (wave.Error, EOFError, struct.error, ValueError) as exc:
        raise STTError(
            "Invalid WAV audio payload.",
            status_code=400,
            code="invalid_audio",
        ) from exc

    if comptype != "NONE":
        raise STTError(
            "Compressed WAV audio is not supported; expected uncompressed PCM.",
            status_code=415,
            code="unsupported_media_type",
        )
    if channels != 1 or width != 2:
        raise STTError(
            "Wyoming STT requires 16-bit mono PCM WAV audio.",
            status_code=415,
            code="unsupported_media_type",
        )
    if rate <= 0 or rate > 192000:
        raise STTError(
            "Invalid WAV sample rate.",
            status_code=400,
            code="invalid_audio",
        )
    if not pcm:
        raise STTError(
            "Audio payload contains no PCM samples.",
            status_code=400,
            code="empty_audio",
        )
    duration = len(pcm) / float(rate * width * channels)
    if duration > float(max_seconds) + 5.0:
        raise STTError(
            f"Audio duration exceeds the {max_seconds}s limit.",
            status_code=413,
            code="payload_too_large",
        )
    return pcm, rate, width, channels


def _encode_wyoming_event(
    event_type: str,
    *,
    data: dict[str, Any] | None = None,
    payload: bytes = b"",
) -> bytes:
    """Encode a Wyoming wire event: JSONL header + optional UTF-8 JSON data + optional payload."""
    header: dict[str, Any] = {"type": event_type}
    data_bytes = b""
    if data:
        data_bytes = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        header["data_length"] = len(data_bytes)
    if payload:
        header["payload_length"] = len(payload)
    line = (json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    return line + data_bytes + payload


async def _read_wyoming_event(
    reader: asyncio.StreamReader,
    *,
    timeout: float,
) -> tuple[str, dict[str, Any], bytes] | None:
    """Read a single Wyoming event (supports both inline data and data_length)."""
    try:
        raw_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise STTError(
            "Timed out waiting for Wyoming STT response.",
            status_code=504,
            code="stt_timeout",
        ) from exc

    if not raw_line:
        return None
    if len(raw_line) > MAX_WYOMING_LINE_BYTES:
        raise STTError(
            "Wyoming STT returned an oversized event header.",
            status_code=502,
            code="stt_response_too_large",
        )
    try:
        header = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise STTError(
            "Wyoming STT returned malformed JSON.",
            status_code=502,
            code="stt_upstream_error",
        ) from exc

    if not isinstance(header, dict) or not isinstance(header.get("type"), str):
        raise STTError(
            "Wyoming STT returned an invalid event envelope.",
            status_code=502,
            code="stt_upstream_error",
        )

    event_type = header["type"]
    data: dict[str, Any] = {}
    inline_data = header.get("data")
    if isinstance(inline_data, dict):
        data.update(inline_data)

    data_length = header.get("data_length", 0)
    payload_length = header.get("payload_length", 0)
    if (
        not isinstance(data_length, int)
        or isinstance(data_length, bool)
        or data_length < 0
        or data_length > MAX_WYOMING_EVENT_DATA_BYTES
    ):
        raise STTError(
            "Wyoming STT returned an invalid or oversized event data length.",
            status_code=502,
            code="stt_response_too_large",
        )
    if (
        not isinstance(payload_length, int)
        or isinstance(payload_length, bool)
        or payload_length < 0
        or payload_length > MAX_WYOMING_PAYLOAD_BYTES
    ):
        raise STTError(
            "Wyoming STT returned an invalid or oversized event payload length.",
            status_code=502,
            code="stt_response_too_large",
        )

    if data_length > 0:
        try:
            raw_data = await asyncio.wait_for(reader.readexactly(data_length), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise STTError(
                "Timed out reading Wyoming STT event data.",
                status_code=504,
                code="stt_timeout",
            ) from exc
        except asyncio.IncompleteReadError as exc:
            raise STTError(
                "Wyoming STT closed connection unexpectedly.",
                status_code=502,
                code="stt_upstream_error",
            ) from exc
        try:
            extra_data = json.loads(raw_data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise STTError(
                "Wyoming STT returned malformed event data.",
                status_code=502,
                code="stt_upstream_error",
            ) from exc
        if isinstance(extra_data, dict):
            data.update(extra_data)

    payload = b""
    if payload_length > 0:
        try:
            payload = await asyncio.wait_for(reader.readexactly(payload_length), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise STTError(
                "Timed out reading Wyoming STT event payload.",
                status_code=504,
                code="stt_timeout",
            ) from exc
        except asyncio.IncompleteReadError as exc:
            raise STTError(
                "Wyoming STT closed connection unexpectedly.",
                status_code=502,
                code="stt_upstream_error",
            ) from exc

    return event_type, data, payload


class WyomingWhisperProvider:
    """Pure-stdlib async Wyoming Whisper TCP client (tcp://host:port)."""

    def __init__(self, config: STTConfig) -> None:
        self.config = config
        try:
            validated = validate_stt_uri(config.uri, provider="wyoming")
        except ValueError as exc:
            raise STTError(str(exc), status_code=400, code="invalid_config") from exc
        parsed = urlsplit(validated)
        assert parsed.hostname is not None and parsed.port is not None
        self.host = parsed.hostname
        self.port = parsed.port

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        content_type: str = "audio/wav",
        language: str | None = None,
    ) -> TranscriptionResult:
        mime, ext = normalize_audio_content_type(content_type)
        if ext != "wav" or mime != "audio/wav":
            raise STTError(
                "Wyoming Whisper requires audio/wav (16-bit mono PCM).",
                status_code=415,
                code="unsupported_media_type",
            )
        if not audio_bytes:
            raise STTError("Audio payload is empty.", status_code=400, code="empty_audio")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise STTError(
                "Audio payload exceeds 15 MiB limit.",
                status_code=413,
                code="payload_too_large",
            )

        pcm, rate, width, channels = _read_wav_pcm(
            audio_bytes, max_seconds=self.config.max_seconds
        )
        eff_lang = validate_language_override(language) or self.config.language

        started = time.monotonic()
        deadline = started + float(self.config.timeout_seconds)

        def _remaining() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise STTError(
                    "Wyoming STT request timed out.",
                    status_code=504,
                    code="stt_timeout",
                )
            return rem

        writer: asyncio.StreamWriter | None = None
        try:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port),
                    timeout=_remaining(),
                )
            except asyncio.TimeoutError as exc:
                raise STTError(
                    "Timed out connecting to Wyoming STT service.",
                    status_code=504,
                    code="stt_timeout",
                ) from exc
            except OSError as exc:
                raise STTError(
                    "Could not connect to Wyoming STT service.",
                    status_code=503,
                    code="stt_unavailable",
                ) from exc

            transcribe_data: dict[str, Any] = {}
            if eff_lang and eff_lang.lower() != "auto":
                transcribe_data["language"] = eff_lang
            if self.config.allowed_languages:
                transcribe_data["allowed_languages"] = list(self.config.allowed_languages)

            audio_meta = {"rate": rate, "width": width, "channels": channels}
            try:
                writer.write(_encode_wyoming_event("transcribe", data=transcribe_data))
                writer.write(_encode_wyoming_event("audio-start", data=audio_meta))
                for offset in range(0, len(pcm), WYOMING_CHUNK_BYTES):
                    chunk = pcm[offset : offset + WYOMING_CHUNK_BYTES]
                    writer.write(
                        _encode_wyoming_event("audio-chunk", data=audio_meta, payload=chunk)
                    )
                    if offset % (WYOMING_CHUNK_BYTES * 16) == 0:
                        await asyncio.wait_for(writer.drain(), timeout=_remaining())
                writer.write(_encode_wyoming_event("audio-stop"))
                await asyncio.wait_for(writer.drain(), timeout=_remaining())
            except asyncio.TimeoutError as exc:
                raise STTError(
                    "Timed out streaming audio to Wyoming STT service.",
                    status_code=504,
                    code="stt_timeout",
                ) from exc
            except OSError as exc:
                raise STTError(
                    "Connection lost while streaming audio to Wyoming STT service.",
                    status_code=502,
                    code="stt_upstream_error",
                ) from exc

            while True:
                event = await _read_wyoming_event(reader, timeout=_remaining())
                if event is None:
                    raise STTError(
                        "Wyoming STT closed connection without returning a transcript.",
                        status_code=502,
                        code="stt_upstream_error",
                    )
                event_type, data, _payload = event
                if event_type == "transcript":
                    raw_text = data.get("text", "")
                    if not isinstance(raw_text, str):
                        raise STTError(
                            "Wyoming STT returned a non-string transcript.",
                            status_code=502,
                            code="stt_upstream_error",
                        )
                    text = raw_text.strip()[:MAX_TEXT_CHARS]
                    latency_ms = max(0, int((time.monotonic() - started) * 1000))
                    return TranscriptionResult(
                        text=text,
                        provider="wyoming",
                        latency_ms=latency_ms,
                    )
                if event_type == "error":
                    raise STTError(
                        "Wyoming STT service reported an upstream error.",
                        status_code=502,
                        code="stt_upstream_error",
                    )
        finally:
            if writer is not None:
                writer.close()
                try:
                    # Never let a stuck TLS/transport close exceed the STT timeout.
                    await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except (asyncio.TimeoutError, OSError):
                    pass

    async def test_connection(self) -> dict[str, Any]:
        started = time.monotonic()
        timeout = min(float(self.config.timeout_seconds), 10.0)
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=timeout,
            )
            writer.write(_encode_wyoming_event("describe"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            event = await _read_wyoming_event(reader, timeout=timeout)
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            if event is None:
                return {
                    "ok": False,
                    "provider": "wyoming",
                    "latency_ms": latency_ms,
                    "message": "Wyoming STT closed connection without responding to describe.",
                }
            event_type, data, _payload = event
            if event_type != "info":
                return {
                    "ok": False,
                    "provider": "wyoming",
                    "latency_ms": latency_ms,
                    "message": "Unexpected response from Wyoming STT endpoint.",
                }
            asr_entries = data.get("asr")
            asr_count = len(asr_entries) if isinstance(asr_entries, list) else 0
            detail = (
                f"Connected to Wyoming Whisper ({asr_count} ASR service(s))"
                if asr_count
                else "Connected to Wyoming Whisper"
            )
            return {
                "ok": True,
                "provider": "wyoming",
                "latency_ms": latency_ms,
                "message": detail,
            }
        except (asyncio.TimeoutError, STTError) as exc:
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            msg = str(exc) if isinstance(exc, STTError) else "Timed out connecting to Wyoming STT."
            return {
                "ok": False,
                "provider": "wyoming",
                "latency_ms": latency_ms,
                "message": msg,
            }
        except OSError:
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            return {
                "ok": False,
                "provider": "wyoming",
                "latency_ms": latency_ms,
                "message": "Could not connect to Wyoming STT service.",
            }
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects to prevent SSRF hops and Authorization header leakage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are disabled", headers, fp)


def _resolve_openai_transcription_url(uri: str) -> str:
    parsed = urlsplit(uri)
    path = parsed.path.rstrip("/")
    if path.endswith("/audio/transcriptions"):
        final_path = path
    elif path.endswith("/v1"):
        final_path = path + "/audio/transcriptions"
    elif path == "":
        final_path = "/v1/audio/transcriptions"
    else:
        final_path = path
    return f"{parsed.scheme}://{parsed.netloc}{final_path}"


def _resolve_openai_probe_url(uri: str) -> str:
    parsed = urlsplit(uri)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1/audio/transcriptions"):
        probe_path = path[: -len("/audio/transcriptions")] + "/models"
    elif path.endswith("/audio/transcriptions"):
        probe_path = path[: -len("/audio/transcriptions")] + "/models"
    elif path.endswith("/v1"):
        probe_path = path + "/models"
    elif path == "":
        probe_path = "/v1/models"
    else:
        probe_path = path
    return f"{parsed.scheme}://{parsed.netloc}{probe_path}"


def _build_multipart_form(
    *,
    audio_bytes: bytes,
    filename: str,
    mime: str,
    fields: list[tuple[str, str]],
) -> tuple[bytes, str]:
    boundary = f"----AiHeadSTT{secrets.token_hex(16)}"
    buf = io.BytesIO()
    for name, value in fields:
        buf.write(f"--{boundary}\r\n".encode("ascii"))
        buf.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        buf.write(value.encode("utf-8"))
        buf.write(b"\r\n")
    buf.write(f"--{boundary}\r\n".encode("ascii"))
    buf.write(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("ascii")
    )
    buf.write(f"Content-Type: {mime}\r\n\r\n".encode("ascii"))
    buf.write(audio_bytes)
    buf.write(b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode("ascii"))
    return buf.getvalue(), boundary


class OpenAICompatibleSTTProvider:
    """Pure-stdlib OpenAI-compatible HTTP(S) transcription provider."""

    def __init__(self, config: STTConfig, *, api_key: str | None = None) -> None:
        self.config = config
        try:
            self.uri = validate_stt_uri(config.uri, provider="openai")
        except ValueError as exc:
            raise STTError(str(exc), status_code=400, code="invalid_config") from exc
        self.endpoint_url = _resolve_openai_transcription_url(self.uri)
        self.probe_url = _resolve_openai_probe_url(self.uri)
        cleaned_key = api_key.strip() if isinstance(api_key, str) else ""
        self._api_key: str | None = cleaned_key or None

    def _post_sync(
        self,
        *,
        body: bytes,
        boundary: str,
        timeout: float,
    ) -> bytes:
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
            "User-Agent": "AiHead-Cockpit-STT/1.0",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        req = urllib.request.Request(
            self.endpoint_url,
            data=body,
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
                if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                    raise STTError(
                        "Upstream STT response exceeded 1 MiB limit.",
                        status_code=502,
                        code="stt_response_too_large",
                    )
                return raw
        except STTError:
            raise
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 502) or 502)
            try:
                exc.close()
            except Exception:
                pass
            if code in (301, 302, 303, 307, 308):
                raise STTError(
                    "Upstream STT redirect rejected.",
                    status_code=502,
                    code="stt_redirect_blocked",
                ) from None
            if code in (401, 403):
                raise STTError(
                    f"Upstream STT authentication failed (HTTP {code}).",
                    status_code=502,
                    code="stt_auth_error",
                ) from None
            if code == 413:
                raise STTError(
                    "Audio payload rejected as too large by upstream STT.",
                    status_code=413,
                    code="payload_too_large",
                ) from None
            if code == 415:
                raise STTError(
                    "Audio format rejected by upstream STT.",
                    status_code=415,
                    code="unsupported_media_type",
                ) from None
            if code == 429:
                raise STTError(
                    "Upstream STT rate limit exceeded.",
                    status_code=503,
                    code="stt_rate_limited",
                ) from None
            if code in (408, 504):
                raise STTError(
                    "Upstream STT request timed out.",
                    status_code=504,
                    code="stt_timeout",
                ) from None
            raise STTError(
                f"Upstream STT request failed (HTTP {code}).",
                status_code=502,
                code="stt_upstream_error",
            ) from None
        except (TimeoutError, socket.timeout):
            raise STTError(
                "Upstream STT request timed out.",
                status_code=504,
                code="stt_timeout",
            ) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise STTError(
                    "Upstream STT request timed out.",
                    status_code=504,
                    code="stt_timeout",
                ) from None
            raise STTError(
                "Could not connect to upstream STT service.",
                status_code=503,
                code="stt_unavailable",
            ) from None
        except OSError:
            raise STTError(
                "Could not connect to upstream STT service.",
                status_code=503,
                code="stt_unavailable",
            ) from None

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        content_type: str = "audio/wav",
        language: str | None = None,
    ) -> TranscriptionResult:
        mime, ext = normalize_audio_content_type(content_type)
        if not audio_bytes:
            raise STTError("Audio payload is empty.", status_code=400, code="empty_audio")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise STTError(
                "Audio payload exceeds 15 MiB limit.",
                status_code=413,
                code="payload_too_large",
            )

        eff_lang = validate_language_override(language) or self.config.language
        fields = [
            ("model", self.config.model),
            ("response_format", "json"),
        ]
        if eff_lang and eff_lang.lower() != "auto":
            fields.append(("language", eff_lang))

        body, boundary = _build_multipart_form(
            audio_bytes=audio_bytes,
            filename=f"audio.{ext}",
            mime=mime,
            fields=fields,
        )

        started = time.monotonic()
        timeout = float(self.config.timeout_seconds)
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(
                    self._post_sync,
                    body=body,
                    boundary=boundary,
                    timeout=timeout,
                ),
                timeout=timeout + 2.0,
            )
        except asyncio.TimeoutError as exc:
            raise STTError(
                "Upstream STT request timed out.",
                status_code=504,
                code="stt_timeout",
            ) from exc

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise STTError(
                "Upstream STT returned malformed JSON.",
                status_code=502,
                code="stt_upstream_error",
            ) from exc

        if not isinstance(parsed, dict) or not isinstance(parsed.get("text"), str):
            raise STTError(
                "Upstream STT response did not include a transcript text field.",
                status_code=502,
                code="stt_upstream_error",
            )

        text = parsed["text"].strip()[:MAX_TEXT_CHARS]
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        return TranscriptionResult(
            text=text,
            provider="openai",
            latency_ms=latency_ms,
        )

    def _probe_sync(self, *, timeout: float) -> tuple[bool, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "AiHead-Cockpit-STT/1.0",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        req = urllib.request.Request(self.probe_url, headers=headers, method="GET")
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp.read(4096)
                code = int(getattr(resp, "status", 200) or 200)
                return True, f"Connected to OpenAI-compatible STT (HTTP {code})"
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 502) or 502)
            try:
                exc.close()
            except Exception:
                pass
            if code in (404, 405):
                return True, f"STT endpoint reachable (HTTP {code} on probe)"
            if code in (301, 302, 303, 307, 308):
                return False, "Upstream STT redirect rejected."
            if code in (401, 403):
                return False, f"Upstream STT authentication failed (HTTP {code})."
            return False, f"Upstream STT probe failed (HTTP {code})."
        except (TimeoutError, socket.timeout):
            return False, "Timed out connecting to STT endpoint."
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                return False, "Timed out connecting to STT endpoint."
            return False, "Could not connect to STT endpoint."
        except OSError:
            return False, "Could not connect to STT endpoint."

    async def test_connection(self) -> dict[str, Any]:
        started = time.monotonic()
        timeout = min(float(self.config.timeout_seconds), 10.0)
        try:
            ok, message = await asyncio.wait_for(
                asyncio.to_thread(self._probe_sync, timeout=timeout),
                timeout=timeout + 2.0,
            )
        except asyncio.TimeoutError:
            ok, message = False, "Timed out connecting to STT endpoint."
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        return {
            "ok": ok,
            "provider": "openai",
            "latency_ms": latency_ms,
            "message": message,
        }


def build_stt_provider(
    config: STTConfig,
    *,
    secrets_store: STTSecretsStore | None = None,
    api_key_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> WyomingWhisperProvider | OpenAICompatibleSTTProvider:
    """Instantiate the concrete STT provider for ``config``."""
    kind = resolve_provider_kind(config)
    if kind == "wyoming":
        return WyomingWhisperProvider(config)
    api_key: str | None = None
    if isinstance(api_key_override, str) and api_key_override.strip():
        api_key = api_key_override.strip()
    elif secrets_store is not None:
        api_key, _source = secrets_store.resolve_api_key(env)
    else:
        api_key = resolve_stt_api_key_env(env)
    return OpenAICompatibleSTTProvider(config, api_key=api_key)
