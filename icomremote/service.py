"""Qt-free control boundary shared by the window, rigctld and HTTP API.

Ordinary mutations use one bounded command owner. Transmit safety requests
submit straight to the radio event loop so a disk drain cannot delay key-up.
Tune validation and application are atomic on that same radio loop. Worker
events remain observational and never synchronously call this service.
"""

import logging
import math
import string
import os
import re
import threading
import time

from . import __version__, civ
from .session import NotConnected, PttRefused, RadioSession
from .commands import CommandQueue, command
from .state import rig_mode_from_hamlib, ui_label

log = logging.getLogger(__name__)

TICK_SECONDS = 0.5
API_MODES = ("USB", "LSB", "AM", "FM", "PKTUSB", "PKTLSB", "PKTAM", "PKTFM",
             "USB-D", "LSB-D", "AM-D", "FM-D", "SAM")
DEFAULT_NAME = "icom_{date}T{time}_{freq_khz}kHz_{mode}"
S9_DBM = -73.0                     # HF S9; the S-meter reading is relative to it


class ApiError(Exception):
    """Error with a stable machine-readable code (used by the HTTP API)."""

    def __init__(self, code, message, http_status=400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


_SAFE = re.compile(r"[^A-Za-z0-9._+-]+")


def _safe(text):
    return _SAFE.sub("_", str(text)).strip("._") or "x"


def default_record_dir():
    return os.path.join(os.path.expanduser("~"), "Music", "IcomRemote")


class IcomService:
    def __init__(self, on_event=None, state_dir=None, record_dir=None, clock=time.monotonic,
                 start_ticker=True):
        self._commands = CommandQueue()
        self._shutdown_done = False
        self._on_event = on_event or (lambda kind, payload: None)
        self._data_session = 0
        self._data_decoder = None
        self._saved_spec = None
        self._data_log_file = None
        self._data_log_path = None
        self._data_text_buf = ""
        self._data_text_base = 0
        self._data_text_seq = 0
        self._data_info = {
            "active": False, "state": "stopped", "mode": None,
            "sweetspot_hz": None, "squelch": True, "threshold": 20,
            "quality": 0, "log_path": None,
        }
        from .flamp import FlampWorker
        self._flamp = FlampWorker(self._emit)
        self.radio = RadioSession(on_event=self._emit, state_dir=state_dir)
        self.record_dir = record_dir or default_record_dir()
        self.plain_ssb_is_data = True      # same rule as rigctl: plain USB/LSB -> USB-D/LSB-D
        self._clock = clock
        self._lock = threading.RLock()
        self._rec_deadline = None
        self._rec_max = None
        self._stop = threading.Event()
        self._ticker = None
        if start_ticker:
            self._ticker = threading.Thread(target=self._tick_loop, name="icom-service", daemon=True)
            self._ticker.start()

    def _emit(self, kind, payload=None):
        try:
            self._on_event(kind, payload)
        except Exception:
            log.exception("event handler failed for %s", kind)

    def _on_data_event(self, kind, payload):
        if payload["session"] != self._data_session:
            return
        if kind == "data_raw":
            self._flamp.feed(payload["data"])
            return
        if kind == "data_text":
            text = payload["text"]
            with self._lock:
                self._data_text_buf += text
                self._data_text_seq += len(text)
                if len(self._data_text_buf) > 65536:
                    drop = len(self._data_text_buf) - 65536
                    self._data_text_buf = self._data_text_buf[drop:]
                    self._data_text_base += drop
                log_file = self._data_log_file
                if log_file is not None:
                    try:
                        log_file.write(text)
                        log_file.flush()
                    except OSError:
                        log.exception("digital text log write failed")
                        self._close_data_log_locked()
        elif kind == "data_quality":
            with self._lock:
                self._data_info["quality"] = round(payload["value"])
        elif kind == "data_state":
            from .digital import api_data_mode
            with self._lock:
                self._data_info["active"] = bool(payload["active"])
                self._data_info["state"] = payload["state"]
                if "mode" in payload:
                    self._data_info["mode"] = api_data_mode(payload["mode"])
                if "sweetspot_hz" in payload:
                    self._data_info["sweetspot_hz"] = payload["sweetspot_hz"]
                if not payload["active"]:
                    self._data_info["quality"] = 0
                    self._close_data_log_locked()
                    self._data_info["log_path"] = None
            if not payload["active"]:
                try:
                    self._flamp.submit("flush")
                except RuntimeError as error:
                    self._emit("flamp_status", str(error))
        self._emit(kind, payload)

    def _close_data_log_locked(self):
        f, self._data_log_file = self._data_log_file, None
        self._data_log_path = None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass

    def _start_data_impl(self, mode, sweetspot_hz=1500, *, squelch=True, threshold=20,
                         source=None, log_path=None):
        from .digital import DataDecoderSink, api_data_mode, validate_data_mode
        from .sinks import _exclusive_file
        center = validate_data_mode(mode, sweetspot_hz)
        if type(threshold) is not int or not 0 <= threshold <= 100:
            raise ValueError("squelch threshold must be between 0 and 100")
        if source is not None:
            from .audiofile import local_audio_path
            source = local_audio_path(source)
        self._stop_data_impl()
        self._flamp.submit("reset")
        opened_path = None
        opened_file = None
        if log_path is not None:
            import io
            os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            opened_path, raw_file = _exclusive_file(log_path)
            opened_file = io.TextIOWrapper(raw_file, encoding="utf-8")
        self._data_session += 1
        with self._lock:
            self._data_log_file = opened_file
            self._data_log_path = opened_path
            self._data_info.update({
                "active": True, "state": "waiting",
                "mode": api_data_mode(mode), "sweetspot_hz": center,
                "squelch": bool(squelch), "threshold": threshold,
                "quality": 0, "log_path": opened_path,
            })
        try:
            sink = DataDecoderSink(mode, center, self._on_data_event, self._data_session,
                                   squelch=squelch, threshold=threshold, source=source)
            try:
                if source is None and not self.radio.set_data_decoder(sink):
                    raise RuntimeError("Could not start digital decoder")
            except Exception:
                sink.close()
                raise
        except Exception:
            with self._lock:
                self._close_data_log_locked()
                self._data_info.update({"active": False, "state": "stopped", "log_path": None})
            raise
        self._data_decoder = sink

    def _stop_data_impl(self):
        was_active = self._data_decoder is not None
        self.radio.set_data_decoder(None)
        sink, self._data_decoder = self._data_decoder, None
        if sink is not None:
            sink.close()
        with self._lock:
            self._close_data_log_locked()
            self._data_info["active"] = False
            self._data_info["state"] = "stopped"
            self._data_info["quality"] = 0
            self._data_info["log_path"] = None
        return was_active

    @command
    def start_data(self, mode, sweetspot_hz=1500, *, squelch=True, threshold=20, source=None, log_path=None):
        self._start_data_impl(mode, sweetspot_hz, squelch=squelch, threshold=threshold,
                              source=source, log_path=log_path)

    @command
    def stop_data(self):
        return self._stop_data_impl()

    @command
    def set_data_squelch(self, enabled, threshold):
        if type(threshold) is not int or not 0 <= threshold <= 100:
            raise ValueError("squelch threshold must be between 0 and 100")
        with self._lock:
            self._data_info["squelch"] = bool(enabled)
            self._data_info["threshold"] = threshold
        if self._data_decoder is not None:
            self._data_decoder.set_squelch(enabled, threshold)
        self._emit("data_squelch", {"squelch": bool(enabled), "threshold": threshold})

    def data_info(self):
        with self._lock:
            return dict(self._data_info)

    def data_text_since(self, since=0):
        if not isinstance(since, int) or since < 0:
            raise ApiError("bad_request", "since must be a non-negative integer")
        with self._lock:
            truncated = since < self._data_text_base
            start = 0 if truncated else min(since - self._data_text_base, len(self._data_text_buf))
            return {
                "seq": self._data_text_seq,
                "text": self._data_text_buf[start:],
                "truncated": truncated,
            }

    @command
    def api_start_data(self, mode, sweetspot_hz=1500, *, squelch=True, threshold=20,
                       log_path=None, log_dir=None, log_name=None):
        from .digital import normalize_api_data_mode
        try:
            _, ui_mode = normalize_api_data_mode(mode)
        except ValueError as e:
            raise ApiError("bad_request", str(e)) from e
        resolved_log = None
        if log_path is not None or log_dir is not None or log_name is not None:
            resolved_log = self.recording_path_for(
                path=log_path, directory=log_dir, name=log_name, ext=".txt", formats=(".txt",))
        try:
            self._start_data_impl(ui_mode, sweetspot_hz, squelch=bool(squelch),
                                  threshold=threshold, log_path=resolved_log)
        except ValueError as e:
            raise ApiError("bad_request", str(e)) from e
        except (OSError, RuntimeError) as e:
            raise ApiError("io_error", str(e), 500) from e
        return self.data_info()

    @command
    def api_stop_data(self):
        was_active = self._stop_data_impl()
        return was_active, self.data_info()

    @command
    def api_set_data_squelch(self, squelch=None, threshold=None):
        with self._lock:
            cur_sq = self._data_info["squelch"]
            cur_th = self._data_info["threshold"]
        sq = cur_sq if squelch is None else bool(squelch)
        th = cur_th if threshold is None else threshold
        if type(th) is not int or not 0 <= th <= 100:
            raise ApiError("bad_request", "threshold must be an integer between 0 and 100")
        with self._lock:
            self._data_info["squelch"] = sq
            self._data_info["threshold"] = th
        if self._data_decoder is not None:
            self._data_decoder.set_squelch(sq, th)
        self._emit("data_squelch", {"squelch": sq, "threshold": th})
        return self.data_info()

    def flamp_info(self):
        return self._flamp.state()

    @command
    def api_configure_flamp(self, directory=None, auto_save=None):
        cur = self._flamp.state()
        target_dir = cur["directory"] if directory is None else directory
        if target_dir is None or not str(target_dir).strip():
            raise ApiError("bad_request", "dir is required when no FLAMP receive folder is configured")
        folder = os.path.abspath(os.path.expanduser(str(target_dir)))
        target_auto = cur["auto_save"] if auto_save is None else bool(auto_save)
        try:
            self._flamp.submit("configure", (folder, target_auto))
        except RuntimeError as e:
            raise ApiError("internal_error", str(e), 500) from e
        self._emit("flamp_config", {"directory": folder, "auto_save": target_auto})
        return {"directory": folder, "auto_save": target_auto, "transfers": cur["transfers"]}

    @command
    def api_clear_flamp(self, identifier=None):
        if identifier is not None:
            identifier = str(identifier).strip().upper()
            if not re.fullmatch(r"[0-9A-F]{4}", identifier):
                raise ApiError("bad_request", "id must be a 4-character hex FLAMP transfer ID")
        try:
            self._flamp.submit("clear", identifier)
        except RuntimeError as e:
            raise ApiError("internal_error", str(e), 500) from e
        return self.flamp_info()

    def dsp_info(self):
        rdsp = self.radio.receive_dsp
        info = {
            "bandpass_enabled": bool(rdsp.custom),
            "bandpass_center": float(rdsp.center),
            "bandpass_width": float(rdsp.width),
            "notch_enabled": bool(rdsp.notch),
            "notch_center": float(rdsp.notch_center),
            "notch_width": float(rdsp.notch_width),
            "radio_supported": bool(self.radio.dsp_supported),
        }
        if self.radio.dsp_supported:
            info["radio"] = dict(self.radio.dsp)
        return info

    @command
    def api_set_dsp(self, settings):
        rx_map = {
            "bandpass_enabled": "custom",
            "bandpass_center": "center",
            "bandpass_width": "width",
            "notch_enabled": "notch",
            "notch_center": "notch_center",
            "notch_width": "notch_width",
        }
        radio_keys = ("nr", "nb", "manual_notch")
        rx_updates = {rx_map[k]: settings[k] for k in rx_map if k in settings}
        radio_updates = {k: settings[k] for k in radio_keys if k in settings}
        if not rx_updates and not radio_updates:
            raise ApiError("bad_request", "give at least one DSP setting (%s)"
                           % ", ".join((*rx_map, *radio_keys)))
        if rx_updates:
            rdsp = self.radio.receive_dsp
            merged = {
                "custom": rdsp.custom, "center": rdsp.center, "width": rdsp.width,
                "notch": rdsp.notch, "notch_center": rdsp.notch_center, "notch_width": rdsp.notch_width,
            }
            merged.update(rx_updates)
            try:
                self.radio.configure_receive_dsp(**merged)
            except (ValueError, NotConnected, PttRefused) as e:
                code = "not_connected" if isinstance(e, NotConnected) else (
                    "transmitting" if isinstance(e, PttRefused) else "bad_request")
                status = 409 if isinstance(e, (NotConnected, PttRefused)) else 400
                raise ApiError(code, str(e), status) from e
        if radio_updates:
            if not self.radio.connected or self.radio.power != "on":
                raise ApiError("not_connected", "radio DSP requires a connected, powered-on radio", 409)
            if not self.radio.dsp_supported:
                raise ApiError("bad_request", "radio DSP control is not supported on this radio")
            for k, v in radio_updates.items():
                try:
                    self.radio.set_dsp(k, bool(v))
                except (ValueError, NotConnected, PttRefused) as e:
                    status = 409 if isinstance(e, (NotConnected, PttRefused)) else 400
                    code = "not_connected" if isinstance(e, NotConnected) else (
                        "transmitting" if isinstance(e, PttRefused) else "bad_request")
                    raise ApiError(code, str(e), status) from e
        return self.dsp_info()

    def audio_info(self):
        return {
            "output": "card" in self.radio._sinks,
            "muted": bool(self.radio.audio_muted),
        }

    @command
    def api_set_audio(self, mute=None):
        if mute is None:
            raise ApiError("bad_request", "give mute (true or false)")
        if not isinstance(mute, bool):
            raise ApiError("bad_request", "mute must be a boolean")
        self.radio.set_audio_mute(mute)
        return self.audio_info()

    def capture_audio_clip(self, seconds=10.0, *, source="recent", raw=False, rate=48000):
        """Return a mono 16-bit WAV clip from the rolling ring or live stream."""
        import io
        import queue
        import wave
        import numpy as np
        from .resample import StreamResampler
        from .session import SAMPLE_RATE

        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
            raise ApiError("bad_request", "seconds must be a finite number")
        seconds = float(seconds)
        if not 0.5 <= seconds <= 60.0:
            raise ApiError("bad_request", "seconds must be between 0.5 and 60")
        if source not in ("recent", "live"):
            raise ApiError("bad_request", "source must be 'recent' or 'live'")
        if rate not in (8000, 16000, 24000, 48000):
            raise ApiError("bad_request", "rate must be one of 8000, 16000, 24000, 48000")

        if source == "recent":
            pcm = self.radio.recent_audio(seconds, raw=bool(raw))
        else:
            want_bytes = int(round(seconds * SAMPLE_RATE)) * 2
            try:
                q = self.radio.subscribe_audio(raw=bool(raw))
            except RuntimeError as e:
                raise ApiError("conflict", str(e), 409) from e
            chunks = []
            got = 0
            deadline = time.monotonic() + seconds + 2.0
            try:
                while got < want_bytes and time.monotonic() < deadline:
                    wait = min(0.2, max(0.01, deadline - time.monotonic()))
                    try:
                        chunk = q.get(timeout=wait)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        break
                    chunks.append(chunk)
                    got += len(chunk)
            finally:
                self.radio.unsubscribe_audio(q)
            pcm = b"".join(chunks)[:want_bytes]

        if rate != SAMPLE_RATE and pcm:
            samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
            resampled = StreamResampler(SAMPLE_RATE, rate).process(samples)
            pcm = np.clip(np.rint(resampled * 32767.0), -32768, 32767).astype("<i2").tobytes()

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        return buf.getvalue()

    @command
    def configure_flamp(self, directory, auto_save=True):
        folder = os.path.abspath(os.path.expanduser(str(directory)))
        if not str(directory).strip():
            raise ValueError("Choose a FLAMP receive folder")
        self._flamp.submit("configure", (folder, bool(auto_save)))

    @command
    def save_flamp(self, identifier):
        self._flamp.submit("save", identifier)

    @command
    def clear_flamp(self, identifier=None):
        self._flamp.submit("clear", identifier)

    @command
    def transmit_data(self, mode, sweetspot_hz, text, callsign, *, txid=False):
        from .digital import encode_digital_frames, format_tx_message
        message = format_tx_message(text, callsign)
        frames, duration = encode_digital_frames(mode, sweetspot_hz, message, txid=bool(txid))
        label = "%s @ %.1f Hz" % (mode, float(sweetspot_hz))
        self.radio.start_data_tx(frames, label=label)
        return {"message": message, "label": label, "seconds": duration}

    def abort_data_tx(self):
        # Safety stop submits straight to the radio loop, never behind queued commands.
        return self.radio.stop_data_tx()

    def set_saved_connection(self, spec):
        """Remember the window's configured ConnectionSpec for POST /api/v1/connect."""
        with self._lock:
            self._saved_spec = spec

    @command
    def connect(self, spec):
        with self._lock:
            self._saved_spec = spec
        return self.radio.connect(spec)

    @command
    def disconnect(self):
        return self.radio.disconnect()

    @command
    def api_connect(self, wait=0.0):
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not math.isfinite(wait) or not 0 <= wait <= 60:
            raise ApiError("bad_request", "wait must be a number between 0 and 60")
        already = bool(self.radio.connected or self.radio.running)
        if not already:
            with self._lock:
                spec = self._saved_spec
            if spec is None:
                raise ApiError("not_configured", "No radio address and credentials configured in the window", 409)
            try:
                self.radio.connect(spec)
            except RuntimeError as e:
                raise ApiError("internal_error", str(e), 500) from e
        if wait > 0 and not self.radio.connected:
            deadline = time.monotonic() + float(wait)
            while time.monotonic() < deadline:
                if self.radio.connected:
                    break
                if self.radio.failed or not self.radio.running:
                    raise ApiError("connect_failed", self.radio.last_error or "connection failed", 502)
                time.sleep(0.05)
            if not self.radio.connected:
                if self.radio.failed or not self.radio.running:
                    raise ApiError("connect_failed", self.radio.last_error or "connection failed", 502)
                raise ApiError("timeout", "still connecting after %.1f s" % float(wait), 504)
        status = 200 if (self.radio.connected or already) else 202
        return status, {"state": self.state(), "connected": self.radio.connected, "already_running": already}

    @command
    def api_disconnect(self):
        was_running = bool(self.radio.running or self.radio.connected)
        if was_running:
            self.radio.disconnect()
        return {"state": self.state(), "connected": False, "was_connected": was_running}

    @command
    def set_frequency(self, hz):
        return self.radio.control_tune(freq_hz=hz)

    @command
    def set_mode(self, mode, data, filt=None):
        return self.radio.control_tune(mode=mode, data=data, filt=filt)

    @command
    def set_filter(self, filt):
        return self.radio.control_tune(filt=filt)

    @command
    def apply_preset(self, freq_hz, mode=None, data=None, offset_hz=None, tone=None):
        return self.radio.apply_preset(freq_hz=freq_hz, mode=mode, data=data,
                                       offset_hz=offset_hz, tone=tone)

    @command
    def select_vfo(self, which):
        return self.radio.select_vfo(which)

    @command
    def set_attenuator(self, on):
        return self.radio.set_attenuator(on)

    @command
    def set_preamp(self, val):
        return self.radio.set_preamp(val)

    @command
    def set_comp(self, on):
        return self.radio.set_comp(on)

    @command
    def set_comp_level(self, percent):
        return self.radio.set_comp_level(percent)

    @command
    def set_dsp(self, name, value):
        return self.radio.set_dsp(name, value)

    def set_ptt(self, on, owner=None, reason=None, voice_ok=False):
        # Safety controls go straight to the session owner, never behind a disk drain.
        return self.radio.set_ptt(on, owner=owner, reason=reason, voice_ok=voice_ok)

    def release_ptt(self, owner, reason=None):
        return self.radio.release_ptt(owner, reason=reason)

    @command
    def set_rf_power(self, percent):
        return self.radio.set_rf_power(percent)

    @command
    def set_audio_device(self, device_key, gain=1.0, output="card"):
        return self.radio.set_audio_device(device_key, gain, output=output)

    @command
    def set_tx_device(self, device_key, gain=1.0, kind="data"):
        return self.radio.set_tx_device(device_key, gain, kind)

    @command
    def set_tx_gain(self, gain, kind="data"):
        return self.radio.set_tx_gain(gain, kind)

    @command
    def power_on(self):
        return self.radio.power_on()

    @command
    def power_off(self):
        return self.radio.power_off()

    def start_low_tune(self, powered=False):
        return self.radio.start_low_tune(powered=powered)

    @command
    def set_tuner_enabled(self, enabled):
        return self.radio.set_tuner_enabled(enabled)

    @command
    def configure_receive_dsp(self, **settings):
        return self.radio.configure_receive_dsp(**settings)

    def stop_low_tune(self):
        return self.radio.stop_low_tune()

    @command
    def start_tuner(self):
        return self.radio.tune()

    @command
    def restore_data_mod_now(self):
        return self.radio.restore_data_mod_now()

    @command
    def configure_transmit(self, *, timeout=None, manage_data_mod=None, manage_data_off_mod=None,
                           data_mod_after=None, data_off_mod_after=None):
        if timeout is not None:
            value = float(timeout)
            if not math.isfinite(value) or not 10 <= value <= 600:
                raise ValueError("PTT timeout must be between 10 and 600 seconds")
            self.radio.ptt_timeout = value
        for setting, choice in (("data_mod", data_mod_after), ("data_off_mod", data_off_mod_after)):
            if choice is not None:
                self.radio.set_mod_disconnect_target(setting, choice)
        changes = {key: bool(value) for key, value in (
            ("data_mod", manage_data_mod), ("data_off_mod", manage_data_off_mod))
            if value is not None}
        if changes:
            self.radio.set_mod_management(changes)

    # ------------------------------------------------------------------ tuning
    @command
    def tune(self, freq_hz=None, mode=None, passband=None):
        """Set frequency and/or mode. passband is accepted and ignored: the
        radio keeps its selected filter (FIL1/2/3), as with rigctl."""
        r = self.radio
        want = None
        if mode is not None:
            want = rig_mode_from_hamlib(mode, self.plain_ssb_is_data)
            if want is None:
                raise ApiError("bad_request", "unsupported mode %r (use %s)" % (mode, ", ".join(API_MODES)))
        if freq_hz is not None:
            lo, hi = r.freq_limits
            if not lo <= freq_hz <= hi:
                raise ApiError("bad_request", "%.3f kHz is outside %.0f-%.0f kHz"
                               % (freq_hz / 1e3, lo / 1e3, hi / 1e3))
        try:
            r.control_tune(freq_hz, *(want or (None, None)))
        except NotConnected as e:
            raise ApiError("not_connected", str(e), 409) from e
        except PttRefused as e:
            raise ApiError("transmitting", str(e), 409) from e
        except ValueError as e:
            raise ApiError("bad_request", str(e)) from e
        return self.tune_info()

    def tune_info(self):
        st = self.radio.rig
        if not st.mode:
            return {"freq_hz": st.freq_hz or None, "mode": None, "data": None, "filter": None,
                    "passband": None}
        return {"freq_hz": st.freq_hz, "mode": ui_label(st.mode, st.data), "data": st.data,
                "filter": st.filter, "passband": st.width_hz or civ.nominal_width_hz(st.mode, st.filter)}

    # ------------------------------------------------------------------ recording
    def recording_path_for(self, path=None, directory=None, name=None, ext=".wav", formats=(".wav",)):
        if path:
            path = os.path.expanduser(path)
            root, e = os.path.splitext(path)
            if e.lower() not in formats:
                if e:
                    raise ApiError("bad_request", "only %s recordings are supported" % "/".join(formats))
                path = root + ext
        else:
            directory = os.path.expanduser(directory or self.record_dir)
            st = self.radio.rig
            spec = self.radio.spec
            now = time.gmtime()
            fields = {
                "date": time.strftime("%Y%m%d", now),
                "time": time.strftime("%H%M%SZ", now),
                "freq_khz": "%.3f" % (st.freq_hz / 1000.0),
                "mode": ui_label(st.mode, st.data) if st.mode else "rx",
                "radio": self.radio.info.radio_name if self.radio.info else "radio",
                "server": spec.host if spec else "none",
            }
            try:
                template = name or DEFAULT_NAME
                if len(template) > 240:
                    raise ValueError("name template is too long")
                for _, field, spec, conversion in string.Formatter().parse(template):
                    if field is not None and (field not in fields or spec or conversion):
                        raise ValueError("use simple named placeholders only")
                base = template.format(**fields)
                if len(base.encode("utf-8")) > 240:
                    raise ValueError("expanded name is too long")
            except (KeyError, IndexError, ValueError) as e:
                raise ApiError("bad_request", "bad name template (fields: %s): %s"
                               % (", ".join(sorted(fields)), e))
            root, e = os.path.splitext(base)
            if e.lower() in formats:
                base, ext = root, e.lower()
            path = os.path.join(directory, _safe(base) + ext)
        root, e = os.path.splitext(path)
        n = 1
        while os.path.lexists(path):            # never overwrite an earlier recording
            path = "%s_%d%s" % (root, n, e)
            n += 1
        return path

    @command
    def start_recording(self, path=None, directory=None, name=None, max_seconds=None,
                        ext=".wav", formats=(".wav",)):
        """The API records WAV only; the GUI passes formats to also allow .m4a/.mp4."""
        if max_seconds is not None and (isinstance(max_seconds, bool) or
                                        not isinstance(max_seconds, (int, float)) or not math.isfinite(max_seconds) or max_seconds <= 0):
            raise ApiError("bad_request", "max_seconds must be a number > 0")
        with self._lock:
            if self.radio.recording_path() is not None:
                raise ApiError("conflict", "already recording to %s" % self.radio.recording_path(), 409)
            path = self.recording_path_for(path, directory, name, ext, formats)
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                ok = self.radio.start_recording(path)
            except (OSError, RuntimeError, ValueError) as e:
                raise ApiError("io_error", "cannot record to %s: %s" % (path, e), 500)
            if not ok:
                raise ApiError("io_error", "cannot record to %s" % path, 500)
            self._rec_max = float(max_seconds) if max_seconds else None
            self._rec_deadline = self._clock() + self._rec_max if self._rec_max else None
        log.info("recording started: %s%s", path,
                 " (stops after %.0f s)" % self._rec_max if self._rec_max else "")
        return self.recording_info()

    @command
    def stop_recording(self, reason="requested"):
        with self._lock:
            self._rec_deadline = self._rec_max = None
            info = self.radio.stop_recording()
        if info is not None:
            info["seconds"] = round(info["seconds"], 1)
            info["gap_seconds"] = round(info.get("gap_seconds", 0.0), 1)
            info["reason"] = reason
            log.info("recording stopped (%s): %s, %.1f s", reason, info["path"], info["seconds"])
        return info

    def recording_info(self):
        r = self.radio
        path = r.recording_path()
        if path is None:
            return {"active": False}
        d = {"active": True, "path": path,
             "seconds": round(r.recording_seconds() or 0.0, 1),
             "gap_seconds": round(r.gap_seconds, 1),
             "waiting_for_audio": not (r.connected and r.power == "on")}
        if self._rec_deadline is not None:
            d["max_seconds"] = self._rec_max
            d["remaining_s"] = max(0, round(self._rec_deadline - self._clock()))
        return d

    # ------------------------------------------------------------------ status
    def state(self):
        r = self.radio
        if r.connected:
            return "connected"
        if r.running:
            return "reconnecting" if r.was_connected else "connecting"
        if r.failed:
            return "failed"
        return "idle"

    def status(self):
        r = self.radio
        on = r.connected and r.power == "on"
        raw = r.meters.get("smeter")
        receiving = on and raw is not None and not (r.tx or r._keyed)
        return {
            "app_version": __version__,
            "state": self.state(),
            "connected": r.connected,
            "server": r.spec.label() if r.spec and r.running else None,
            "last_error": r.last_error,
            "radio": ({"name": r.info.radio_name, "civ_address": "%02Xh" % r.civ_address}
                      if r.connected and r.info else None),
            "power": r.power if r.connected else None,
            "tune": self.tune_info() if on else None,
            "s_meter_dbm": round(civ.s_meter_db(raw) + S9_DBM, 1) if receiving else None,
            "s_meter": civ.s_meter_text(civ.s_meter_db(raw)) if receiving else None,
            "transmitting": bool(r.connected and (r.tx or r._keyed or r.data_tx_active)),
            "session": None,
            "recording": self.recording_info(),
            "audio_output": "card" in r._sinks,
            "audio": self.audio_info(),
            "data": self.data_info(),
            "flamp": self.flamp_info(),
        }

    # ------------------------------------------------------------------ timers
    def _tick_loop(self):
        while not self._stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception:
                log.exception("service tick failed")

    @command
    def tick(self):
        """Stop a recording that reached its max_seconds."""
        with self._lock:
            due = self._rec_deadline is not None and self._clock() >= self._rec_deadline
            if due:
                info = self.stop_recording(reason="max_seconds")
        if due:
            self.radio._status("Recording reached its maximum length%s"
                               % (": %s" % os.path.basename(info["path"]) if info else ""))

    # ------------------------------------------------------------------ lifecycle
    def shutdown(self):
        if self._shutdown_done:
            return
        self._stop.set()
        try:
            self._shutdown()
        finally:
            self._commands.close()
            self._shutdown_done = True
            if self._ticker is not None:
                self._ticker.join(2.0)

    @command
    def _shutdown(self):
        with self._lock:
            self._saved_spec = None
        try:
            self.stop_data()
        finally:
            try:
                self._flamp.close()
            finally:
                try:
                    self.stop_recording(reason="shutdown")
                finally:
                    self.radio.shutdown()
