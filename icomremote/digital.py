# SPDX-License-Identifier: GPL-3.0-or-later
"""Bounded receive-only PCM bridge to the bundled GPL modem engine."""

import json
import math
from pathlib import Path
import queue
import re
import subprocess
import struct
import sys
import threading
import time

import numpy as np

from .resample import StreamResampler
from .audiofile import audio_file_blocks, local_audio_path
from .rsid import RsidDetector, rsid_symbols

# Nominal occupied audio widths. All four decoders consume mono 8000 Hz PCM.
DATA_MODES = {"Auto (RSID)": 0, "MFSK16": 250, "MFSK32": 500, "MFSK64": 1000, "Contestia 4-250": 250}
API_DATA_MODES = {
    "AUTO": "Auto (RSID)",
    "MFSK16": "MFSK16",
    "MFSK32": "MFSK32",
    "MFSK64": "MFSK64",
    "CONTESTIA-4-250": "Contestia 4-250",
}
UI_TO_API_DATA_MODE = {ui: api for api, ui in API_DATA_MODES.items()}
TX_MODES = ("MFSK16", "MFSK32", "MFSK64", "Contestia 4-250")
ENGINE_MODES = {"Contestia 4-250": "CONTESTIA4_250"}


def normalize_api_data_mode(mode):
    """Map a canonical API digital mode token to (api_mode, ui_mode)."""
    if not isinstance(mode, str) or not mode.strip():
        raise ValueError("mode must be one of %s" % ", ".join(API_DATA_MODES))
    key = mode.strip().upper()
    if key not in API_DATA_MODES:
        raise ValueError("unsupported digital mode %r (use %s)" % (mode, ", ".join(API_DATA_MODES)))
    return key, API_DATA_MODES[key]


def api_data_mode(ui_mode):
    """Map an internal/UI data mode name to its canonical API token."""
    if ui_mode is None:
        return None
    return UI_TO_API_DATA_MODE.get(ui_mode, ui_mode)
RSID_TX_CODES = {"MFSK16": 57, "MFSK32": 147, "MFSK64": 620, "Contestia 4-250": 55}
RSID_EXTENDED_PREFIX = 6
DECODER_RATE = 8000
_CALLSIGN_RE = re.compile(r"^[A-Z0-9][A-Z0-9/-]{1,14}[A-Z0-9]$")


def validate_callsign(callsign):
    """Validate and normalize a mandatory amateur radio callsign."""
    call = str(callsign or "").strip().upper()
    if not call:
        raise ValueError("Callsign is required to transmit")
    if (not _CALLSIGN_RE.fullmatch(call)
            or not any(ch.isalpha() for ch in call)
            or not any(ch.isdigit() for ch in call)):
        raise ValueError("Enter a valid callsign (letters and digits, e.g. K5XYZ)")
    return call


def format_tx_message(text, callsign):
    """Ensure a digital transmit message is non-empty and ends with 'de CALLSIGN'."""
    call = validate_callsign(callsign)
    body = str(text or "").strip()
    if not body:
        raise ValueError("Enter text to transmit")
    if re.search(r"(?:^|\s)de\s+" + re.escape(call) + r"(?:\s+k)?\s*$", body, re.IGNORECASE):
        return body + "\n"
    return "%s\nde %s\n" % (body, call)


def _rsid_burst_11025(code, center_hz, amplitude=0.5):
    parts = []
    phase = 0.0
    for symbol in rsid_symbols(code):
        freq = center_hz + (int(symbol) - 7) * 11025.0 / 1024.0
        angles = phase + np.arange(1024, dtype=np.float64) * 2.0 * np.pi * freq / 11025.0
        parts.append((amplitude * np.sin(angles)).astype(np.float32))
        phase = float((angles[-1] + 2.0 * np.pi * freq / 11025.0) % (2.0 * np.pi))
    return np.concatenate(parts)


def synthesize_rsid(mode, center_hz, amplitude=0.5):
    """Generate an 8 kHz float32 RSID preamble for a supported transmit mode."""
    code = RSID_TX_CODES.get(mode)
    if code is None:
        raise ValueError("unsupported transmit mode: %s" % mode)
    parts = []
    if code == 620:
        parts.append(_rsid_burst_11025(RSID_EXTENDED_PREFIX, center_hz, amplitude))
        parts.append(np.zeros(4096, dtype=np.float32))
    parts.append(_rsid_burst_11025(code, center_hz, amplitude))
    parts.append(np.zeros(2205, dtype=np.float32))  # ~200 ms gap before modem start
    return StreamResampler(11025, DECODER_RATE).process(np.concatenate(parts))


def encode_digital_frames(mode, sweetspot_hz, text, *, txid=False,
                          rate=48000, frame_samples=960, amplitude=0.55):
    """Synthesize a digital transmission into 20 ms 48 kHz mono int16 PCM frames."""
    if mode not in TX_MODES:
        raise ValueError("Select a specific mode (%s) to transmit" % ", ".join(TX_MODES))
    center = validate_data_mode(mode, sweetspot_hz)
    payload = str(text or "")
    if not payload.strip():
        raise ValueError("Enter text to transmit")
    # Lead with a newline so the receiver's sync/squelch settles before the first character.
    if not payload.startswith(("\n", "\r")):
        payload = "\n" + payload
    executable = decoder_path()
    if not executable.is_file():
        raise RuntimeError("Digital modem engine is missing. Run python build_decoder.py "
                           "or install a build that includes the decoder.")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    result = subprocess.run(
        [str(executable), "--encode", ENGINE_MODES.get(mode, mode), str(center)],
        input=payload.encode("utf-8"),
        capture_output=True,
        timeout=30,
        creationflags=flags,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(err or "Digital encoder failed (exit %d)" % result.returncode)
    raw = result.stdout
    if len(raw) % 4 != 0 or not raw:
        raise RuntimeError("Digital encoder produced invalid audio")
    modem_audio = np.frombuffer(raw, dtype="<f4").copy()
    lead = np.zeros(int(DECODER_RATE * 0.15), dtype=np.float32)
    tail = np.zeros(int(DECODER_RATE * 0.15), dtype=np.float32)
    parts = [lead]
    if txid:
        parts.append(synthesize_rsid(mode, center, amplitude=0.5))
    parts.append(modem_audio)
    parts.append(tail)
    audio_8k = np.concatenate(parts)
    audio = StreamResampler(DECODER_RATE, rate).process(audio_8k) * float(amplitude)
    peak = np.abs(audio)
    over = peak > 0.9
    if over.any():
        head = 0.1
        audio[over] = np.sign(audio[over]) * (0.9 + head * np.tanh((peak[over] - 0.9) / head))
    rem = len(audio) % frame_samples
    if rem:
        audio = np.concatenate((audio, np.zeros(frame_samples - rem, dtype=np.float32)))
    pcm = np.clip(np.round(audio * 32767.0), -32768, 32767).astype("<i2")
    frames = [pcm[i:i + frame_samples].tobytes() for i in range(0, len(pcm), frame_samples)]
    duration = len(pcm) / float(rate)
    return frames, duration


def decoder_path():
    filename = "icom-data-decoder.exe" if sys.platform == "win32" else "icom-data-decoder"
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "decoder" / filename
    return Path(__file__).resolve().parent.parent / "build" / "decoder" / filename


def validate_data_mode(mode, sweetspot):
    if mode not in DATA_MODES:
        raise ValueError("unsupported data mode")
    center = float(sweetspot)
    half_width = DATA_MODES[mode] / 2
    if not math.isfinite(center) or not half_width < center < 3000 - half_width:
        raise ValueError("sweetspot for %s must be above %g and below %g Hz"
                         % (mode, half_width, 3000 - half_width))
    return center


class DataDecoderSink:
    """The receiver only enqueues PCM. Decoder I/O and resampling run separately."""

    def __init__(self, mode, sweetspot, on_event, session, *,
                 squelch=True, threshold=20, source=None):
        self.mode = mode
        self.sweetspot = validate_data_mode(mode, sweetspot)
        self._decode_mode = None if mode == "Auto (RSID)" else mode
        self._center = self.sweetspot
        self.source = local_audio_path(source) if source is not None else None
        self.set_squelch(squelch, threshold)
        self._executable = decoder_path()
        if not self._executable.is_file():
            raise RuntimeError("Digital decoder is missing. Run python build_decoder.py "
                               "or install a build that includes the decoder.")
        self._emit = on_event
        self.session = session
        self._queue = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._process_lock = threading.Lock()
        self._process = None
        self._error = None
        self._thread = threading.Thread(target=self._run, name="data-decoder", daemon=True)
        self._state("waiting", "Waiting for receiver audio")
        self._thread.start()

    def _state(self, state, message):
        self._emit("data_state", {"session": self.session, "state": state,
                                  "active": state in ("waiting", "receiving"),
                                  "mode": self._decode_mode or self.mode,
                                  "sweetspot_hz": self._center,
                                  "message": message})

    def set_squelch(self, enabled, threshold):
        if type(threshold) is not int or not 0 <= threshold <= 100:
            raise ValueError("squelch threshold must be between 0 and 100")
        self._squelch = (bool(enabled), threshold)

    def _put(self, item):
        if self._error:
            raise RuntimeError(self._error)
        if not self._stop.is_set():
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                self._error = "Digital decoder cannot keep up with receiver audio"
                self._state("failed", self._error)
                raise RuntimeError(self._error)

    def set_input_rate(self, rate):
        rate = float(rate)
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("invalid decoder sample rate")
        # Recreate the modem even at the same rate to clear FEC after reconnects.
        self._put(("rate", rate))

    def write(self, samples):
        self._put(("audio", np.asarray(samples, dtype=np.int16).copy()))

    def _read_text(self, process, ready):
        pending = []
        pending_raw = bytearray()
        pending_size = 0
        last_text = last_quality = 0

        def flush_text():
            if pending_raw:
                self._emit("data_raw", {"session": self.session, "data": bytes(pending_raw)})
                pending_raw.clear()
            if pending:
                self._emit("data_text", {"session": self.session, "text": "".join(pending)})
                pending.clear()

        try:
            if process.stdout.readline(64) != b"READY\n":
                raise RuntimeError("Digital decoder failed to initialize")
            ready.set()
            while not self._stop.is_set():
                data = process.stdout.readline(65537)
                if not data:
                    break
                if len(data) > 65536:
                    raise RuntimeError("Digital decoder output exceeds its limit")
                event = json.loads(data)
                now = time.monotonic()
                if event["kind"] == "text":
                    pending.append(event["text"])
                    pending_size += len(event["text"])
                elif event["kind"] == "raw":
                    pending_raw.extend(bytes.fromhex(event["hex"]))
                if (pending or pending_raw) and (
                        self.source is None or now - last_text >= 0.05 or pending_size + len(pending_raw) >= 8192):
                    flush_text()
                    pending_size = 0
                    last_text = now
                if event["kind"] == "quality" and now - last_quality >= 0.1:
                    self._emit("data_quality", {"session": self.session, "value": event["value"]})
                    last_quality = now
        except (OSError, ValueError, RuntimeError) as error:
            if not self._stop.is_set():
                self._error = str(error)
        finally:
            flush_text()
            ready.set()

    def _launch(self):
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = subprocess.Popen(
            [str(self._executable), ENGINE_MODES.get(self._decode_mode, self._decode_mode), str(self._center)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, creationflags=flags)
        with self._process_lock:
            self._process = process
        ready = threading.Event()
        reader = threading.Thread(target=self._read_text, args=(process, ready),
                                  name="data-text", daemon=True)
        reader.start()
        if self._stop.is_set():
            process.terminate()
        if not ready.wait(5) or self._error or process.poll() is not None:
            self._finish_process(process, reader)
            raise RuntimeError(self._error or "Digital decoder did not start")
        return process, reader

    def _finish_process(self, process, reader):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        reader.join(timeout=2)
        process.stdin.close()
        process.stdout.close()
        with self._process_lock:
            if self._process is process:
                self._process = None

    def _run(self):
        process = reader = resampler = None
        detector = None
        applied_squelch = None
        try:
            for kind, value in self._inputs():
                if self._stop.is_set():
                    break
                if self._error:
                    raise RuntimeError(self._error)
                if kind == "idle":
                    if process is not None and process.poll() is not None:
                        raise RuntimeError("Digital decoder stopped unexpectedly")
                    continue
                if kind == "rate":
                    if process is not None:
                        self._finish_process(process, reader)
                        process = reader = None
                    resampler = StreamResampler(value, DECODER_RATE)
                    if self.mode == "Auto (RSID)":
                        self._decode_mode = None
                        detector = RsidDetector(value)
                        self._state("waiting", "Listening for RSID for a supported mode")
                    else:
                        process, reader = self._launch()
                        applied_squelch = None
                        self._state("receiving", "Decoding %s at %g Hz" % (self._decode_mode, self._center))
                elif kind == "audio":
                    normalized = value.astype(np.float32) / 32768
                    if detector is not None:
                        for mode, center in detector.process(normalized):
                            try:
                                validate_data_mode(mode, center)
                            except ValueError:
                                continue
                            if process is not None:
                                self._finish_process(process, reader)
                                process = reader = None
                            self._decode_mode, self._center = mode, center
                            process, reader = self._launch()
                            applied_squelch = None
                            self._state("receiving", "RSID: %s at %.1f Hz" % (mode, center))
                    samples = resampler.process(normalized)
                    if process is not None:
                        if self._squelch != applied_squelch:
                            enabled, threshold = self._squelch
                            self._write_pipe(process, struct.pack("<III", 0, enabled, threshold))
                            applied_squelch = self._squelch
                        self._send_audio(process, samples)
                elif kind == "eof":
                    if process is not None:
                        self._send_audio(process, np.zeros(DECODER_RATE * 4, dtype=np.float32))
                        process.stdin.close()
                        if process.wait(timeout=10):
                            raise RuntimeError("Digital decoder failed while finishing the file")
                        reader.join(timeout=5)
                    message = ("File decoding complete: %s at %.1f Hz" % (self._decode_mode, self._center)
                               if self._decode_mode else "File complete: no supported RSID detected")
                    self._state("completed", message)
        except Exception as error:
            if not self._stop.is_set():
                self._error = str(error)
                self._state("failed", self._error)
        finally:
            if process is not None:
                self._finish_process(process, reader)
            self._stop.set()

    def _inputs(self):
        if self.source is not None:
            rate = None
            for new_rate, samples in audio_file_blocks(self.source):
                if self._stop.is_set():
                    return
                if new_rate != rate:
                    rate = new_rate
                    yield "rate", rate
                yield "audio", samples
            if rate is None:
                raise ValueError("The audio file contains no samples")
            yield "eof", None
            return
        while not self._stop.is_set():
            try:
                yield self._queue.get(timeout=0.1)
            except queue.Empty:
                yield "idle", None

    def _write_pipe(self, process, data):
        data = memoryview(data)
        while data and not self._stop.is_set():
            written = process.stdin.write(data)
            if not written:
                raise RuntimeError("Digital decoder input closed")
            data = data[written:]

    def _send_audio(self, process, samples):
        for start in range(0, len(samples), 512):
            block = np.ascontiguousarray(samples[start:start + 512], dtype="<f4")
            self._write_pipe(process, struct.pack("<I", len(block)) + block.tobytes())

    @property
    def active(self):
        return not self._stop.is_set() and self._error is None

    def close(self):
        self._stop.set()
        with self._process_lock:
            process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        self._thread.join(timeout=8)
        if self._thread.is_alive():
            raise RuntimeError("Digital decoder worker did not stop")
        if not self._error:
            self._state("stopped", "Decoding stopped")
