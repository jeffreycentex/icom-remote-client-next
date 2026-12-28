"""Radio session: one worker thread running asyncio, owning the three UDP streams.

Threading model
---------------
* connect()/disconnect()/send_civ() may be called from any thread (GUI,
  rigctld). Work is handed to the session's event loop with
  call_soon_threadsafe, so only the loop thread touches sockets.
* Received audio is decoded and written to the sinks on the loop thread.
* Events go to one callback, (kind, payload); the GUI forwards them into Qt
  signals so they arrive on the GUI thread.

Events: status (text, level) | connected bool | radio dict | rig RigState |
        meter (name, raw) | stats dict | stopped None
"""

import asyncio
import collections
import concurrent.futures
import logging
import queue
import threading
import time
from dataclasses import dataclass, replace
from functools import wraps
from typing import Optional

import numpy as np

from . import civ, netcompat
from .restore import RestoreStore
from .receive_dsp import ReceiveDSP
from .state import freq_limits
from .rsba1.stream import StreamError
from .rsba1.streams import AudioStream, AuthError, ControlStream, SerialStream
from .sinks import BufferedFileSink, SoundCardSink, audio_devices_conflict, make_file_sink
from .timerres import high_resolution_timer

log = logging.getLogger(__name__)

# Python 3.15 imports some stdlib modules lazily. Touch the thread-pool class
# here, on the importing (main) thread, so asyncio never has to finish that
# import from the session thread (seen failing on 3.15.0 with
# "'lazy_import' object is not callable").
_ = concurrent.futures.ThreadPoolExecutor

SAMPLE_RATE = 48000
FAST_RETRIES = 5
FAST_RETRY_DELAY = 1.0
SLOW_RETRY_DELAY = 65.0     # the IC-705 drops audio if you re-login too often
POLL_INTERVAL = 0.25                # TX meters every tick, S-meter every 2nd, state every 8th
TUNE_TIMEOUT = 30.0
CIV_SILENT_STANDBY = 3.0            # no CI-V answer for this long: radio is in standby
LINK_TIMEOUT = 6.0                  # nothing at all from the radio for this long: connection lost
POWER_ON_TIMEOUT = 25.0
RF_POWER_HOLD = 1.5
STATS_INTERVAL = 1.0
DEFAULT_PTT_TIMEOUT = 180.0
# Menu settings the app switches to LAN while connected: key -> (label, item table)
MOD_SETTINGS = {"data_mod": ("DATA MOD", "data_mod"),        # label, key in civ.MODELS
                "data_off_mod": ("DATA OFF MOD", "data_off_mod")}
FENCE_SECONDS = 1.5
CIV_PACING = 0.005                  # minimum spacing between CI-V TX frames (s)
CIV_ANSWER_TIMEOUT = 1.0
READ_LOST_AFTER = 0.5               # a state read unanswered this long is written off (RTT is ~50 ms)
MENU_READ_TRIES = 2
MOD_RETRY_TICKS = 40                # poll ticks (10 s) between re-reads of an unknown DATA MOD
MODS_SETUP_WAIT = 8.0               # key-down waits this long for DATA MOD setup to finish
TX_INPUT_WATCHDOG = 1.0             # keyed and no audio from the input for this long: reopen it
SINK_STALL_SECONDS = 2.0            # audio arriving but the sound card has stopped asking for it
HEALTH_LOG_INTERVAL = 60.0
LOW_TUNE_SECONDS = 5
LOW_TUNE_POWER = 13                  # closest CI-V step to 5%
LOW_TUNE_TONE_HZ = 1000
MAX_GAP_FILL = 1800.0               # seconds of silence inserted into a recording for one gap


@dataclass(frozen=True)
class ConnectionSpec:
    host: str
    user: str
    password: str
    control_port: int = 50001
    serial_port: int = 50002
    audio_port: int = 50003
    civ_address: Optional[int] = None     # None = take it from the radio
    tx_buffer_ms: int = 300
    bind_same_ports: bool = False         # local UDP ports = radio ports, like kappanhang

    def label(self):
        return "%s:%d" % (self.host, self.control_port)


class _Disconnected(Exception):
    pass


class NotConnected(RuntimeError):
    pass


class PttRefused(RuntimeError):
    """PTT not allowed right now; the message says why."""


def session_command(fn):
    """Apply radio control and PTT state on the session event loop."""
    @wraps(fn)
    def submit(self, *args, **kwargs):
        loop = self._loop
        if (threading.current_thread() is self._thread or loop is None
                or loop.is_closed() or not loop.is_running()):
            return fn(self, *args, **kwargs)
        future = concurrent.futures.Future()
        def apply():
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(fn(self, *args, **kwargs))
            except BaseException as exc:
                future.set_exception(exc)
        loop.call_soon_threadsafe(apply)
        try:
            return future.result(5)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise NotConnected("radio control timed out") from None
    return submit


class RadioSession:
    def __init__(self, on_event=None, state_dir=None):
        self._on_event = on_event or (lambda kind, payload: None)
        self._thread = None
        self._loop = None
        self._stop = None
        self._spec = None
        self._connected = False
        self._serial = None
        self._audio = None
        self._control = None
        self._decoder = None
        self.info = None
        self.civ_address = None
        self.rig = civ.RigState()
        self._rig_lock = threading.Lock()
        self.meters = {}
        self.freq_limits = freq_limits(None)
        self._sink_lock = threading.Lock()
        self._sinks = {}
        self._audio_muted = False
        self._audio_ring_raw = collections.deque()
        self._audio_ring_dsp = collections.deque()
        self._audio_ring_raw_bytes = 0
        self._audio_ring_dsp_bytes = 0
        self._audio_streams = {}         # queue -> raw_bool
        self._connected_at = None
        self.last_error = None           # what ended the last connection attempt
        self.failed = False              # gave up (bad login); None of the retries will help
        self.was_connected = False       # connected at least once since connect()
        # Recording: received audio's wall-clock end and whether a connection
        # ended since, so the gap can be filled with silence when audio returns.
        self._rec_last_audio = None
        self._rec_gap_pending = False
        self.gap_seconds = 0.0
        self._civ_waiters = []
        # Stale-reply fences: reads sent / replies received per group, and per
        # group (target reply count, deadline) after a change made by the app.
        self._reads_sent = dict.fromkeys(civ.READ_GROUPS, 0)
        self._replies = dict.fromkeys(civ.READ_GROUPS, 0)
        # Send times of reads not answered yet. The radio may answer a read
        # with NG (e.g. while transmitting) or the answer may be lost; such
        # reads are written off after READ_LOST_AFTER, or the counters would
        # stay behind for good and _civ_ask would reject every later answer
        # as "an older read's" (PTT refused: did not confirm its DATA mode).
        self._pending_reads = {g: collections.deque() for g in civ.READ_GROUPS}
        self._fence = {}
        self._civ_tx_queue = collections.deque()
        self._civ_tx_timer = None
        self._civ_last_tx = 0.0
        self._keying = False             # key-down requested, waiting for the DATA check
        # Desired PTT, ownership, timers and actual keying belong to the session
        # loop. Public PTT calls synchronously submit to that owner.
        # RF power, tuner, and front-end / TX audio controls
        self.rf_power = None             # 0..255 as the radio reports it
        self._rf_hold_until = 0.0        # ignore reports briefly after a change from the app
        self.attenuator = None           # 0 off, >0 on (e.g. 0x20 = 20 dB)
        self.preamp = None               # 0 off, 1 P.AMP1, 2 P.AMP2
        self.comp = None                 # speech compressor on/off
        self.comp_level = None           # 0..255 as the radio reports it
        self.tuner = None                # 0 off, 1 on, 2 tuning
        self._tuning = False             # a TUNE started from the app is running
        self._tune_timer = None
        self._low_tune_task = None
        self._low_tune_stop = False
        self._low_tune_keyed = False
        self._data_tx_task = None
        self._data_tx_stop = False
        self._data_tx_keyed = False
        # power: "on", "standby" (network up, CI-V silent) or None (unknown)
        self.power = None
        self.remote_power_setting = None   # 1A 05 01 09 value, None = unknown
        self._last_civ_rx = 0.0
        self._powering_on = False
        self._power_on_deadline = 0.0
        self._ignore_civ_until = 0.0
        self._mods_ready = False           # DATA MOD setup done for this power-on
        self._tuner_reads = 0            # 1C 01 reads sent / answers received, to ignore
        self._tuner_replies = 0          # answers to reads sent before a tune started
        self._tune_fence = 0
        # transmit
        self.ptt = False                 # what we commanded
        self.tx = False                  # what the radio reports (1C 00)
        self.ptt_timeout = DEFAULT_PTT_TIMEOUT
        self._keyed = False              # loop-thread view of self.ptt
        self._tx_frames_sent = 0         # audio frames sent since key-down
        self._tx_key_count = 0
        self._sink_watch = {}            # output name -> (callbacks, rx packets, time, sink)
        self._mod_change = None          # connected modulation-source change
        self._mod_retry = None           # task re-reading DATA MOD after a failed read
        self._wake_setup = None          # task switching DATA MOD to LAN after the radio woke up
        self._health_at = 0.0
        self._data_decoder = None   # service owns worker lifetime; radio only enqueues raw PCM
        self.receive_dsp = ReceiveDSP()
        self.dsp = {}
        self._ptt_owner = None
        self._ptt_timer = None
        self._tx_devices = {"data": None, "voice": None}   # kind -> (key, gain)
        self._tx_sources = {}            # kind -> open source
        self._tx_kind = None             # "data" or "voice" while keyed
        self._tx_src = None              # which source is feeding the radio while keyed
        self._key_voice_ok = False       # current key-down request allows voice
        self._tx_source_factory = None   # tests inject a fake source
        # DATA MOD / DATA OFF MOD management: setting -> state
        self.mods = {k: {"value": None, "original": None, "item": None, "manage": True,
                         "disconnect_target": "radio"}
                     for k in MOD_SETTINGS}
        self._store = RestoreStore(state_dir)

    # ------------------------------------------------------------------ events
    def _emit(self, kind, payload=None):
        try:
            self._on_event(kind, payload)
        except Exception:
            log.exception("event handler failed for %s", kind)

    def _status(self, text, level="info"):
        (log.warning if level == "error" else log.info)(text)
        self._emit("status", (text, level))

    @property
    def connected(self):
        return self._connected

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def spec(self):
        return self._spec

    def _set_connected(self, flag):
        if flag:
            self.was_connected = True
            self.last_error = None
        if flag != self._connected:
            self._connected = flag
            self._connected_at = time.monotonic() if flag else None
            self._emit("connected", flag)

    # ------------------------------------------------------------------ lifecycle
    def connect(self, spec: ConnectionSpec):
        self.disconnect()
        self._spec = spec
        self.last_error, self.failed, self.was_connected = None, False, False
        ready = threading.Event()
        self._thread = threading.Thread(target=self._thread_main, args=(ready,),
                                        name="rsba1-session", daemon=True)
        self._thread.start()
        ready.wait(2.0)

    def disconnect(self, timeout=8.0):
        t = self._thread
        if t is None:
            return
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass
        if t is threading.current_thread():
            raise RuntimeError("cannot join the session from its own event loop")
        t.join(timeout)
        if t.is_alive():
            raise RuntimeError("radio session did not stop; refusing a second session")
        self._thread = None

    def shutdown(self):
        self.disconnect()
        self._close_tx_sources()
        self.stop_recording()
        self._install_sink("card", None)
        self._install_sink("monitor", None)
        self.set_data_decoder(None)
        self.close_audio_streams()

    def _thread_main(self, ready):
        with high_resolution_timer():
            netcompat.run(self._main(ready))

    async def _main(self, ready):
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        ready.set()
        failures = 0
        try:
            while not self._stop.is_set():
                err = await self._run_once()
                if self._stop.is_set():
                    break
                if err is not None:
                    self.last_error = str(err) or type(err).__name__
                if isinstance(err, AuthError):
                    self.failed = True
                    self._status("Login failed: %s" % err, "error")
                    break
                if err is None:
                    failures = 0
                    delay = FAST_RETRY_DELAY
                else:
                    failures += 1
                    delay = FAST_RETRY_DELAY if failures <= FAST_RETRIES else SLOW_RETRY_DELAY
                    if failures > FAST_RETRIES:
                        failures = 0
                    self._status("%s; reconnecting in %.0f s" % (err, delay), "error")
                try:
                    await asyncio.wait_for(self._stop.wait(), delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._set_connected(False)
            self._status("Disconnected")
            self._emit("stopped")

    async def _run_once(self):
        """One connection attempt and its lifetime. Returns the error that ended it."""
        spec = self._spec
        loop = self._loop
        failed = loop.create_future()

        def on_error(exc):
            if not failed.done():
                failed.set_result(exc)

        control = serial = audio = None
        tasks = []
        try:
            self._status("Connecting to %s ..." % spec.label())
            control = ControlStream(spec.host, spec.control_port, spec.user, spec.password,
                                    spec.serial_port, spec.audio_port, SAMPLE_RATE,
                                    spec.tx_buffer_ms, on_error=on_error,
                                    local_port=self._local(spec.control_port))
            self._control = control
            info = await self._until_failed(control.start(), failed)
            self.info = info
            self.freq_limits = freq_limits(info.radio_name)
            self.receive_dsp.reset()
            addr = self._choose_civ_address(info)
            self._decoder = civ.CivDecoder(addr)

            serial = SerialStream(spec.host, spec.serial_port, self._on_civ, on_error=on_error,
                                  local_port=self._local(spec.serial_port))
            self._serial = serial
            await self._until_failed(serial.start(), failed)
            audio = AudioStream(spec.host, spec.audio_port, self._on_audio, on_error=on_error,
                                local_port=self._local(spec.audio_port))
            self._audio = audio
            await self._until_failed(audio.start(), failed)

            with self._sink_lock:
                if self._data_decoder is not None:
                    try:
                        self._data_decoder.set_input_rate(SAMPLE_RATE)
                    except RuntimeError:
                        self._data_decoder = None
                for name, sink in list(self._sinks.items()):
                    self._sink_set_rate(name, sink)
            self._emit("radio", {"name": info.radio_name, "civ_address": addr,
                                 "reported_civ": info.civ_address,
                                 "audio": info.capabilities.audio_name if info.capabilities else ""})
            for f in (civ.read_freq(addr), civ.read_mode(addr), civ.read_data_mode(addr),
                      civ.read_if_width(addr), civ.read_ptt(addr), civ.read_rf_power(addr),
                      civ.read_tuner(addr), civ.read_attenuator(addr), civ.read_preamp(addr),
                      civ.read_comp(addr), civ.read_comp_level(addr)):
                self._tx_civ(f)
            self.power = None
            self._mods_ready = False
            self._last_civ_rx = 0.0
            r = await self._civ_ask(civ.read_freq(addr), lambda k, v: k == "reply" and v == "freq",
                                    timeout=1.5, attempts=2)
            self._set_power("on" if r is not None else "standby")
            self._set_connected(True)
            self._status("Connected to %s (%s, CI-V %02Xh)" % (spec.label(), info.radio_name, addr))
            if r is not None:
                await self._power_is_on(info.radio_name, spec.host)
            self._open_tx_sources()
            tasks.append(loop.create_task(self._poll_loop(addr)))
            tasks.append(loop.create_task(self._stats_loop()))

            stop_wait = loop.create_task(self._stop.wait())
            done, _ = await asyncio.wait({failed, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
            stop_wait.cancel()
            return failed.result() if failed in done else None
        except _Disconnected as e:
            return e.args[0]
        except (StreamError, OSError) as e:
            return e
        except Exception as e:  # pragma: no cover - unexpected
            log.exception("session error")
            return e
        finally:
            for t in tasks:
                t.cancel()
            if self._low_tune_task is not None:
                self.stop_low_tune()
                await self._low_tune_task
            if self._data_tx_task is not None:
                self.stop_data_tx()
                await self._data_tx_task
            # Unkey and put radio settings back while the serial stream may still work.
            if serial is not None and not serial.closed:
                try:
                    self._stop_tune()
                    self._unkey()
                    if self.power == "on":
                        await self._finish_mod_setup()
                        await self._restore_data_mod()
                except Exception:
                    log.exception("cleanup before logout failed")
            else:
                self._unkey()
            self._close_tx_sources()
            self._clear_civ_queue()
            self.power = None
            self.dsp.clear()
            self._rec_gap_pending = True
            self._powering_on = False
            self._set_connected(False)
            # Same order as kappanhang: deauth + close control, then serial, then audio.
            if control is not None:
                try:
                    await control.logout()
                except Exception:
                    control.close()
            if serial is not None:
                serial.close()
            if audio is not None:
                audio.close()
            self._audio = self._serial = self._control = None

    def _local(self, port):
        return port if self._spec.bind_same_ports else 0

    async def _until_failed(self, coro, failed):
        """Await coro, but abort if a stream reported a fatal error meanwhile."""
        task = asyncio.ensure_future(coro)
        stop_wait = asyncio.ensure_future(self._stop.wait())
        done, _ = await asyncio.wait({task, failed, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        stop_wait.cancel()
        if task in done:
            return task.result()
        task.cancel()
        if failed in done:
            raise _Disconnected(failed.result())
        raise _Disconnected(None)

    def _choose_civ_address(self, info):
        reported = info.civ_address
        wanted = self._spec.civ_address
        if wanted is None:
            addr = reported if reported else civ.DEFAULT_ADDRESSES.get(info.radio_name, 0xA4)
        else:
            addr = wanted
            if reported and reported != wanted:
                self._status("Note: the radio reports CI-V address %02Xh but %02Xh is configured"
                             % (reported, wanted), "error")
        self.civ_address = addr
        return addr

    # ------------------------------------------------------------------ periodic
    async def _poll_loop(self, addr):
        n = 0
        try:
            while True:
                await asyncio.sleep(POLL_INTERVAL)
                s = self._serial
                if s is None:
                    return
                n += 1
                now = time.monotonic()
                c = self._control
                if c is not None and c.last_rx and now - c.last_rx > LINK_TIMEOUT:
                    c._fail(StreamError("the radio stopped responding (no packets for %.0f s)"
                                        % LINK_TIMEOUT))
                    return
                if self.power == "on" and self._last_civ_rx and now - self._last_civ_rx > CIV_SILENT_STANDBY:
                    self._set_power("standby")
                if self._powering_on and now > self._power_on_deadline:
                    self._powering_on = False
                    self._emit("powering_on", False)
                    self._status("The radio did not respond to power on", "error")
                if self.power == "standby":
                    if n % 4 == 0:                # cheap probe: does CI-V answer again?
                        self._tx_civ(civ.read_freq(addr))
                    continue
                # A missed PTT readback must not leave the last TX state latched.
                if self.tx or self._keyed or n % 8 == 0:
                    self._tx_civ(civ.read_ptt(addr))
                if self.tx or self._keyed or self._tuning:
                    self._tx_civ(civ.read_po(addr))
                    self._tx_civ(civ.read_swr(addr))
                elif n % 2 == 0:
                    self._tx_civ(civ.read_smeter(addr))
                if self._tuning:
                    self._tx_civ(civ.read_tuner(addr))
                if (n % MOD_RETRY_TICKS == 0 and self._mods_ready is True and self._mod_retry is None
                        and not self._keyed and self._unknown_mods()):
                    self._mod_retry = self._loop.create_task(self._retry_unknown_mods())
                if n % 8 == 0 and self.dsp_ready:
                    self._read_dsp()
                if n % 8 == 0:            # the radio also pushes changes (CI-V transceive)
                    self._tx_civ(civ.read_freq(addr))
                    self._tx_civ(civ.read_mode(addr))
                    self._tx_civ(civ.read_data_mode(addr))
                    if self.rig.mode != "FM":
                        self._tx_civ(civ.read_if_width(addr))
                    self._tx_civ(civ.read_rf_power(addr))
                    self._tx_civ(civ.read_attenuator(addr))
                    self._tx_civ(civ.read_preamp(addr))
                    self._tx_civ(civ.read_comp(addr))
                    self._tx_civ(civ.read_comp_level(addr))
                    if not self._tuning:
                        self._tx_civ(civ.read_tuner(addr))
                rtt = self._control.rtt if self._control else 0.0
                for st in (self._control, self._serial, self._audio):
                    if st is not None:
                        st.rx.rtt = rtt
        except asyncio.CancelledError:
            pass

    async def _stats_loop(self):
        try:
            while True:
                await asyncio.sleep(STATS_INTERVAL)
                self._emit("stats", self.stats())
                self._check_sink()
                now = time.monotonic()
                if now - self._health_at >= HEALTH_LOG_INTERVAL:
                    self._health_at = now
                    self._log_health()
        except asyncio.CancelledError:
            pass

    def _check_sink(self):
        """Audio is arriving but the sound card's callback has stopped running
        (device stalled or reset underneath us): reopen the output."""
        for output in ("card", "monitor"):
            self._check_output(output)

    def _check_output(self, output):
        a = self._audio
        sink = self._sinks.get(output)
        cb = getattr(sink, "callbacks", None)
        if a is None or cb is None:
            self._sink_watch.pop(output, None)
            return
        now = time.monotonic()
        w = self._sink_watch.get(output)
        if w is None or w[0] != cb or w[1] == a.rx_audio_packets or w[3] is not sink:
            self._sink_watch[output] = (cb, a.rx_audio_packets, now, sink)
            return
        if now - w[2] < SINK_STALL_SECONDS:
            return
        self._sink_watch.pop(output, None)
        name = sink.device_key.split("|")[0]
        log.warning("sound card '%s' stopped playing (%d callbacks, audio still arriving); reopening",
                    name, cb)
        try:
            self._install_sink(output, SoundCardSink(sink.device_key, sink.gain))
            self._status("Audio output '%s' had stalled and was reopened" % name, "error")
        except Exception as e:
            log.exception("reopening sound card failed")
            self._drop_sink(output, "Audio output '%s' stalled and could not be reopened: %s" % (name, e))

    def _log_health(self):
        st = self.stats()
        a = self._audio
        sink = self._sinks.get("card")
        log.info("health: rtt %.0f ms, rx audio %d packets (lost %d, resyncs %d, late %d), "
                 "card %s, tx input %s",
                 st.get("rtt_ms", 0.0), st.get("audio_packets", 0), st.get("audio_lost", 0),
                 a.rx.resyncs if a else 0, a.rx.duplicates if a else 0,
                 ("callbacks %s underruns %s" % (getattr(sink, "callbacks", "?"), getattr(sink, "underruns", "?")))
                 if sink else "none",
                 ", ".join("%s=%s peak %.2f" % (k, self._tx_input_name(k), s.peak)
                           for k, s in self._tx_sources.items()) or "none")

    def stats(self):
        out = {"connected": self._connected}
        if self._connected_at is not None:
            out["uptime"] = time.monotonic() - self._connected_at
        c, s, a = self._control, self._serial, self._audio
        if c is not None:
            out["rtt_ms"] = 1000.0 * c.rtt
        tx = rx = 0
        for st in (c, s, a):
            if st is not None:
                tx += st.stats.tx_bytes
                rx += st.stats.rx_bytes
        out["tx_bytes"], out["rx_bytes"] = tx, rx
        if a is not None:
            out["audio_packets"] = a.rx_audio_packets
            out["audio_seconds"] = a.rx_audio_bytes / (2.0 * SAMPLE_RATE)
            out["audio_lost"] = a.rx.lost
            out["audio_retx_requests"] = a.rx.retransmit_requests
        if s is not None:
            out["serial_lost"] = s.rx.lost
            out["serial_retx_requests"] = s.rx.retransmit_requests
        return out

    # ------------------------------------------------------------------ CI-V
    def _on_civ(self, data):
        dec = self._decoder
        if dec is None:
            return
        events = dec.feed(data)
        # Liveness: answers that carry state. Not bare OK/NG (the radio
        # acknowledges our power-off), and not right after a power-off.
        if (any(k not in ("foreign", "other", "ack") for k, _ in events)
                and time.monotonic() >= self._ignore_civ_until):
            self._last_civ_rx = time.monotonic()
            if self.power == "standby" and self._mods_ready is not None:
                self._wake_setup = self._loop.create_task(self._woke_up())
        for kind, value in events:
            if kind == "reply":
                pending = self._pending_reads[value]
                if pending:                         # else: late answer to a read already written off
                    pending.popleft()
                    self._replies[value] += 1      # count first: _civ_ask waiters check it
            for match, fut in list(self._civ_waiters):
                if not fut.done() and match(kind, value):
                    fut.set_result((kind, value))
            if kind == "reply":
                pass
            elif kind in ("freq", "mode"):
                st = self._fenced_state(dec.state)
                with self._rig_lock:
                    old_mode = self.rig.mode, self.rig.data
                    changed = st != self.rig
                    self.rig = st
                if self.receive_dsp.custom and st.filter != 1:
                    self.receive_dsp.disable_custom()
                    self._emit("receive_filter", False)
                if changed:
                    self._emit("rig", st)
                if (st.mode, st.data) != old_mode:
                    self.dsp.clear()
                    self._emit("dsp", {})
                    if self.dsp_ready:
                        self._read_dsp()
                # (a key-down still waiting for its check is refused by _key_after_check)
                if self._keyed and st.mode and st.data != (self._tx_kind == "data"):
                    self._unkey(reason=(
                        "Unkeyed: the radio left DATA mode (now %s)" % st.mode_label
                        if self._tx_kind == "data" else
                        "Unkeyed: the radio switched to %s while transmitting voice" % st.mode_label))
            elif kind == "dsp" and self.dsp_supported:
                name, setting = value
                if name in civ.dsp_fields(self.rig.mode) and self.dsp.get(name) != setting:
                    self.dsp[name] = setting
                    self._emit("dsp", dict(self.dsp))
            elif kind == "ptt":
                tx = value != 0
                if tx != self.tx:
                    self.tx = tx
                    self._emit("tx", tx)
            elif kind in ("smeter", "po", "swr"):
                self.meters[kind] = value
                self._emit("meter", (kind, value))
            elif kind == "rfpower":
                if time.monotonic() >= self._rf_hold_until and value != self.rf_power:
                    self.rf_power = value
                    self._emit("rf_power", value)
            elif kind == "attenuator":
                if value != self.attenuator:
                    self.attenuator = value
                    self._emit("attenuator", value)
            elif kind == "preamp":
                if value != self.preamp:
                    self.preamp = value
                    self._emit("preamp", value)
            elif kind == "comp":
                if value != self.comp:
                    self.comp = value
                    self._emit("comp", value)
            elif kind == "comp_level":
                if value != self.comp_level:
                    self.comp_level = value
                    self._emit("comp_level", value)
            elif kind == "tuner":
                self._on_tuner(value)
            elif kind == "foreign":
                log.debug("CI-V frame from unexpected address %02Xh", value)
            elif kind == "ack" and not value:
                # Normal in standby (the radio answers every command with NG)
                # and for items a mode doesn't have (1A 03 in FM).
                log.debug("radio answered NG to a CI-V command")

    def _clear_civ_queue(self):
        self._civ_tx_queue.clear()
        if self._civ_tx_timer is not None:
            self._civ_tx_timer.cancel()
            self._civ_tx_timer = None

    def _send_civ_now(self, frame):
        if self._serial is None or self._serial.closed:
            return
        self._civ_last_tx = time.monotonic()
        self._serial.send_civ(frame)

    def _drain_civ_queue(self):
        self._civ_tx_timer = None
        if not self._civ_tx_queue or self._serial is None or self._serial.closed:
            return
        frame = self._civ_tx_queue.popleft()
        self._send_civ_now(frame)
        if self._civ_tx_queue and self._loop is not None:
            self._civ_tx_timer = self._loop.call_later(CIV_PACING, self._drain_civ_queue)

    def _tx_civ(self, frame, urgent=False):
        """Loop thread: send a CI-V frame (paced), counting reads per group."""
        if self._serial is None or self._serial.closed:
            return
        g = civ.read_group(frame)
        if g is not None:
            self._expire_reads(g)
            self._reads_sent[g] += 1
            self._pending_reads[g].append(time.monotonic())
        elif len(frame) == 7 and frame[4] == 0x1C and frame[5] == 0x01:
            self._tuner_reads += 1
        is_ptt = len(frame) == 8 and frame[4] == 0x1C and frame[5] == 0x00
        if urgent or is_ptt:
            if is_ptt and frame[6] == 0x01:
                # Never let a queued freq/mode command go out after PTT keys.
                self._clear_civ_queue()
            self._send_civ_now(frame)
            return
        now = time.monotonic()
        if not self._civ_tx_queue and now - self._civ_last_tx >= CIV_PACING:
            self._send_civ_now(frame)
            return
        self._civ_tx_queue.append(frame)
        if self._civ_tx_timer is None and self._loop is not None:
            delay = max(0.0, self._civ_last_tx + CIV_PACING - now)
            self._civ_tx_timer = self._loop.call_later(delay, self._drain_civ_queue)

    def _expire_reads(self, g):
        """Write off reads of group g that got no answer in READ_LOST_AFTER."""
        pending = self._pending_reads[g]
        limit = time.monotonic() - READ_LOST_AFTER
        lost = 0
        while pending and pending[0] < limit:
            pending.popleft()
            self._replies[g] += 1
            lost += 1
        if lost:
            log.debug("CI-V: %d '%s' read(s) got no answer; written off", lost, g)

    def _fenced_state(self, st):
        """Replace fields whose fence is up with the app's own (newer) values."""
        now = time.monotonic()
        for g, (target, deadline) in list(self._fence.items()):
            if self._replies[g] >= target or now >= deadline:
                del self._fence[g]
                continue
            st = replace(st, **{f: getattr(self.rig, f) for f in civ.READ_GROUPS[g]})
        return st

    async def _civ_ask(self, frame, match, timeout=CIV_ANSWER_TIMEOUT, attempts=2, urgent=False):
        """Send a CI-V frame and wait for the first decoded event match(kind, value)
        accepts. Returns (kind, value) or None. Loop thread only.

        For a state read (03, 04, 1A 06, 1A 03) only the answer to *this* read
        counts: a reply to an earlier read still in flight (e.g. a poll sent
        before a mode change) is skipped by counting replies."""
        group = civ.read_group(frame)
        for _ in range(attempts):
            if self._serial is None or self._serial.closed:
                return None
            fut = self._loop.create_future()
            if group is None:
                own = match
            else:
                self._expire_reads(group)
                target = self._reads_sent[group] + 1          # this read's reply number

                def own(k, v, _m=match, _g=group, _t=target):
                    if k == "reply" and v == _g and self._replies[_g] < _t:
                        return False                          # answer to an older read
                    return _m(k, v)
            entry = (own, fut)
            self._civ_waiters.append(entry)
            try:
                self._tx_civ(frame, urgent=urgent)
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                continue
            finally:
                if entry in self._civ_waiters:
                    self._civ_waiters.remove(entry)
        return None

    async def _read_menu(self, item):
        # Only the matching answer counts: a late NG (e.g. to a probe sent while
        # the radio was in standby) must not be taken for this read's answer.
        r = await self._civ_ask(civ.read_menu(self.civ_address, item),
                                lambda k, v: k == "menu" and v[0] == item)
        if r is None or r[0] != "menu" or not r[1][1]:
            return None
        return civ.bcd_value(r[1][1][0]) if len(r[1][1]) == 1 else civ.decode_level(r[1][1][:2])

    async def _write_menu(self, item, value):
        """Set a one-byte menu value and confirm by reading it back."""
        await self._civ_ask(civ.set_menu(self.civ_address, item, [civ.bcd_byte(value)]),
                            lambda k, v: k == "ack")
        return await self._read_menu(item) == value

    def send_civ(self, frame):
        """Thread-safe: queue a raw CI-V frame for the radio."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return False

        def _send():
            self._tx_civ(frame)
        loop.call_soon_threadsafe(_send)
        return True

    # ------------------------------------------------------------------ control API
    # Thread-safe. Each setter updates self.rig at once (so a rigctl 'f' right
    # after 'F' sees the new value), queues the CI-V command and a read-back;
    # the radio's answer then confirms or corrects the state.

    def _require_on(self):
        if not self._connected:
            raise NotConnected("not connected to the radio")
        if self.power != "on":
            raise NotConnected("the radio is not powered on")

    def _apply(self, new_state, frames):
        self._require_on()
        with self._rig_lock:
            mode_changed = (self.rig.mode, self.rig.data) != (new_state.mode, new_state.data)
            self.rig = new_state
        if mode_changed and self.dsp_supported:
            self.dsp.clear()
            self._emit("dsp", {})
        self._emit("rig", new_state)

        def _send():
            if self._decoder is not None:
                self._decoder.state = new_state
            if self._serial is not None:
                for f in frames:
                    self._tx_civ(f)
                deadline = time.monotonic() + FENCE_SECONDS
                for f in frames:
                    g = civ.read_group(f)
                    if g is not None:            # ignore replies to reads sent before this change
                        self._fence[g] = (self._reads_sent[g], deadline)
                if mode_changed and self.dsp_ready:
                    self._read_dsp()
        self._loop.call_soon_threadsafe(_send)
        return new_state

    @session_command
    def control_tune(self, freq_hz=None, mode=None, data=None, filt=None):
        """Validate and apply a complete service tuning request atomically."""
        self._require_on()
        if self.ptt or self.tx or self._keyed or self._keying or self.low_tuning or self.data_tx_active:
            raise PttRefused("the radio is transmitting")
        if self._tuning or self.tuner == civ.TUNER_TUNING:
            raise PttRefused("the antenna tuner is tuning")
        if freq_hz is not None:
            hz = float(freq_hz)
            if not self.freq_limits[0] <= hz <= self.freq_limits[1]:
                raise ValueError("frequency is outside the radio's receive range")
        if mode is not None:
            if mode not in civ.MODE_CODES or (filt is not None and filt not in (1, 2, 3)):
                raise ValueError("unsupported mode or filter")
            if (self.rig.mode, self.rig.data) != (mode, bool(data)) or filt is not None:
                self.set_mode(mode, data, filt)
        elif filt is not None:
            self.set_filter(filt)
        if freq_hz is not None:
            self.set_frequency(freq_hz)
        return self.rig

    def apply_preset(self, freq_hz, mode=None, data=None, offset_hz=None, tone=None):
        """Apply a preset atomically: frequency, optional mode/DATA, and optional FM offset/tone."""
        self.control_tune(freq_hz=freq_hz, mode=mode, data=data)
        if mode == "FM" and (offset_hz is not None or tone is not None):
            a = self.civ_address
            frames = []
            if offset_hz is not None:
                if offset_hz == 0:
                    frames.append(civ.set_duplex(a, civ.DUPLEX_SIMPLEX))
                elif offset_hz < 0:
                    frames.append(civ.set_offset_freq(a, abs(offset_hz)))
                    frames.append(civ.set_duplex(a, civ.DUPLEX_MINUS))
                else:
                    frames.append(civ.set_offset_freq(a, offset_hz))
                    frames.append(civ.set_duplex(a, civ.DUPLEX_PLUS))
            if tone is not None:
                kind, val = tone
                if kind == "off":
                    frames.extend([
                        civ.set_repeater_tone_on(a, False),
                        civ.set_tsql_on(a, False),
                        civ.set_dcs_on(a, False),
                    ])
                elif kind == "tone":
                    frames.extend([
                        civ.set_repeater_tone_freq(a, val),
                        civ.set_tsql_on(a, False),
                        civ.set_dcs_on(a, False),
                        civ.set_repeater_tone_on(a, True),
                    ])
                elif kind == "tsql":
                    frames.extend([
                        civ.set_tsql_freq(a, val),
                        civ.set_repeater_tone_on(a, False),
                        civ.set_dcs_on(a, False),
                        civ.set_tsql_on(a, True),
                    ])
                elif kind == "dcs":
                    code, pol = val
                    frames.extend([
                        civ.set_dcs_code(a, code, pol),
                        civ.set_repeater_tone_on(a, False),
                        civ.set_tsql_on(a, False),
                        civ.set_dcs_on(a, True),
                    ])
            if frames:
                def _send():
                    for f in frames:
                        self._tx_civ(f)
                self._loop.call_soon_threadsafe(_send)
        return self.rig

    @session_command
    def select_vfo(self, which):
        sub_map = {"A": civ.VFO_A, "B": civ.VFO_B, "A=B": civ.VFO_EQUAL, "swap": civ.VFO_SWAP}
        if which not in sub_map:
            raise ValueError("unsupported VFO action %r" % which)
        a = self.civ_address
        frames = [civ.select_vfo(a, sub_map[which]), civ.read_freq(a), civ.read_mode(a),
                  civ.read_data_mode(a)]
        if self.rig.mode != "FM":
            frames.append(civ.read_if_width(a))
        def _send():
            for f in frames:
                self._tx_civ(f)
        self._loop.call_soon_threadsafe(_send)

    @session_command
    def set_attenuator(self, on):
        val = (0x20 if on else 0x00) if isinstance(on, bool) else int(on)
        a = self.civ_address
        def _send():
            self._tx_civ(civ.set_attenuator(a, val))
            self._tx_civ(civ.read_attenuator(a))
        self._loop.call_soon_threadsafe(_send)

    @session_command
    def set_preamp(self, val):
        val = int(val)
        if val not in (0, 1, 2):
            raise ValueError("preamp must be 0, 1, or 2")
        a = self.civ_address
        def _send():
            self._tx_civ(civ.set_preamp(a, val))
            self._tx_civ(civ.read_preamp(a))
        self._loop.call_soon_threadsafe(_send)

    @session_command
    def set_comp(self, on):
        a = self.civ_address
        def _send():
            self._tx_civ(civ.set_comp(a, bool(on)))
            self._tx_civ(civ.read_comp(a))
        self._loop.call_soon_threadsafe(_send)

    @session_command
    def set_comp_level(self, percent):
        level = int(round(max(0, min(100, float(percent))) * 255 / 100))
        a = self.civ_address
        def _send():
            self._tx_civ(civ.set_comp_level(a, level))
            self._tx_civ(civ.read_comp_level(a))
        self._loop.call_soon_threadsafe(_send)

    @session_command
    def set_frequency(self, hz):
        hz = int(round(float(hz)))
        lo, hi = self.freq_limits
        if not lo <= hz <= hi:
            raise ValueError("%.3f kHz is outside %.0f-%.0f kHz" % (hz / 1e3, lo / 1e3, hi / 1e3))
        a = self.civ_address
        st = replace(self.rig, freq_hz=hz)
        return self._apply(st, [civ.set_freq(a, hz), civ.read_freq(a)])

    @session_command
    def set_mode(self, civ_mode, data, filt=None):
        """civ_mode: LSB/USB/AM/FM; data: DATA mode on/off; filt: 1-3 or None = keep."""
        if civ_mode not in civ.MODE_CODES:
            raise ValueError("unsupported mode %r" % civ_mode)
        filt = filt or self.rig.filter or 1
        if filt not in (1, 2, 3):
            raise ValueError("filter must be 1-3")
        if self.ptt and bool(data) != self.rig.data:
            self.set_ptt(False, reason="Unkeyed: switching to %s while transmitting"
                         % (civ_mode + ("-D" if data else "")))
        a = self.civ_address
        st = replace(self.rig, mode=civ_mode, data=bool(data), filter=filt, if_width_index=-1)
        frames = [civ.set_mode(a, civ_mode, filt)]
        if bool(data) or self.rig.data or not self.rig.mode:
            frames.append(civ.set_data_mode(a, data, filt))
        frames.extend([civ.read_mode(a), civ.read_data_mode(a)])
        if civ_mode != "FM":
            frames.append(civ.read_if_width(a))
        return self._apply(st, frames)

    @session_command
    def set_filter(self, filt):
        if not self.rig.mode:
            raise NotConnected("mode not known yet")
        return self.set_mode(self.rig.mode, self.rig.data, filt)

    @property
    def dsp_supported(self):
        return self.info is not None and self.info.radio_name == "IC-7300MK2"

    @property
    def dsp_ready(self):
        return (self.dsp_supported and self._connected and self.power == "on"
                and not (self.ptt or self.tx or self._keyed or self._keying
                         or self.low_tuning or self.data_tx_active or self.mod_change_active or self._tuning or self.tuner == civ.TUNER_TUNING))

    def _read_dsp(self):
        fields = civ.dsp_fields(self.rig.mode)
        for name in civ.DSP_COMMANDS:
            if name in fields:
                self._tx_civ(civ.dsp_frame(self.civ_address, name))

    @session_command
    def set_dsp(self, name, value):
        self._require_on()
        if not self.dsp_supported:
            raise ValueError("Receive DSP is not available on this radio")
        if not self.dsp_ready:
            raise PttRefused("Receive DSP can only be changed while receiving")
        fields = civ.dsp_fields(self.rig.mode)
        if name == "notch":
            if value not in ("off", "auto_notch", "manual_notch") or (
                    value != "off" and value not in fields):
                raise ValueError("Notch mode is unavailable in this receive mode")
            changes = [(key, 0) for key in ("auto_notch", "manual_notch")
                       if key in fields and key != value]
            if value != "off":
                changes.append((value, 1))
        else:
            if name not in fields or name in ("auto_notch", "manual_notch"):
                raise ValueError("Receive DSP control is unavailable in this mode")
            if name in ("position", "width") and not self.dsp.get("manual_notch"):
                raise ValueError("Select Manual Notch first")
            changes = [(name, value)]
        a = self.civ_address

        def _send():
            for key, setting in changes:
                self._tx_civ(civ.dsp_frame(a, key, setting))
            for key, _ in changes:
                self._tx_civ(civ.dsp_frame(a, key))
        self._loop.call_soon_threadsafe(_send)

    # ------------------------------------------------------------------ PTT
    # Safety rules
    #   Data (radio in USB-D etc.): data TX input selected, DATA MOD = LAN.
    #   Voice (radio in LSB/USB/AM/FM): only when the caller allows voice (the
    #   GUI's armed space bar; never rigctl or the PTT button), voice TX input
    #   selected, DATA OFF MOD = LAN.
    #   Key-down asks the radio for its DATA state first and decides from the
    #   radio's answer, not from the app's copy.
    #   Unkeyed after ptt_timeout, on any voice<->data switch, on disconnect /
    #   shutdown, when the TX input in use changes, and (via rigctld) when the
    #   client that keyed disconnects.

    @property
    def data_mod(self):
        return self.mods["data_mod"]["value"]

    @property
    def manage_data_mod(self):
        return self.mods["data_mod"]["manage"]

    @manage_data_mod.setter
    def manage_data_mod(self, on):
        self.mods["data_mod"]["manage"] = bool(on)

    @property
    def manage_data_off_mod(self):
        return self.mods["data_off_mod"]["manage"]

    @manage_data_off_mod.setter
    def manage_data_off_mod(self, on):
        self.mods["data_off_mod"]["manage"] = bool(on)

    def _rule_violation(self, data, mode, voice_ok):
        """Why keying is not allowed for a radio in (mode, data), or None."""
        kind = "data" if data else "voice"
        if kind == "voice":
            if not voice_ok:
                return ("transmit from programs and the PTT button is only allowed in data modes "
                        "(USB-D, LSB-D, AM-D, FM-D); the radio is in %s" % civ.RigState(mode=mode).mode_label)
            if mode not in ("LSB", "USB", "AM", "FM"):
                return "voice transmit is only offered in LSB/USB/AM/FM; the radio is in %s" % mode
        if self._source_kind(kind) is None:
            return "no transmit audio input selected"
        setting = "data_mod" if kind == "data" else "data_off_mod"
        m = self.mods[setting]
        v = m["value"]
        if v is not None and v != self._lan:
            return "%s is %s, not LAN" % (MOD_SETTINGS[setting][0], self._mod_name(v))
        if v is None and m.get("item") is not None and self._mods_ready is True:
            # Keying with DATA MOD unknown could transmit a carrier with the
            # radio taking audio from USB/ACC instead of the LAN.
            return "%s could not be read from the radio (not confirmed as LAN)" % MOD_SETTINGS[setting][0]
        return None

    @property
    def mod_change_active(self):
        return self._mod_change is not None and not self._mod_change.done()

    @session_command
    def set_mod_management(self, changes):
        if self.mod_change_active:
            raise PttRefused("Wait for the modulation-source change to finish")
        if not self._connected or self.power != "on":
            for setting, enabled in changes.items():
                self.mods[setting]["manage"] = bool(enabled)
            return
        if self.tuner == civ.TUNER_TUNING and not self._tuning and not self.low_tuning:
            raise PttRefused("Wait for the antenna tuner to finish")
        for setting in changes:
            if self.mods[setting]["item"] is None:
                raise ValueError("Modulation-source switching is unavailable for this radio")
        self._mod_change = self._loop.create_task(self._change_mod_management(changes))
        self._emit_mods()

    async def _change_mod_management(self, changes):
        try:
            await self._finish_mod_setup(include_changes=False)
            if self.low_tuning:
                self.stop_low_tune()
                await self._low_tune_task
            if self.data_tx_active:
                self.stop_data_tx()
                await self._data_tx_task
            self._stop_tune()
            self._unkey(reason="Unkeyed: changing transmit audio source")
            a = self.civ_address
            rx = await self._civ_ask(civ.read_ptt(a), lambda k, v: k == "ptt")
            if rx != ("ptt", 0):
                raise PttRefused("Cannot change transmit audio source until the radio confirms receive")
            for setting, enabled in changes.items():
                m = self.mods[setting]
                label = MOD_SETTINGS[setting][0]
                current = await self._read_menu(m["item"])
                if current is None:
                    m["value"] = None
                    raise RuntimeError("Could not read " + label)
                m["value"] = current
                original = self._store.get(m["key"], setting)
                if enabled:
                    if current != self._lan:
                        # A pending original survives uncertain writes and retries.
                        original = original if original is not None else current
                        self._store.put(m["key"], setting, original)
                        m["original"] = original
                    target = self._lan
                else:
                    target = original if original is not None else current
                if target != current:
                    m["value"] = None
                    if not await self._write_menu(m["item"], target):
                        raise RuntimeError("Could not confirm " + label + " change")
                    m["value"] = target
                if not enabled:
                    self._store.clear(m["key"], setting)
                    m["original"] = None
                m["manage"] = bool(enabled)
                self._status("%s is %s" % (label, self._mod_name(target)))
        except (RuntimeError, OSError) as error:
            self._status(str(error), "error")
        finally:
            self._mod_change = None
            self._emit_mods()

    def ptt_refusal(self, voice_ok=False):
        """Why PTT can't be keyed now, or None if it can."""
        if self.mod_change_active:
            return "transmit audio source is changing"
        if not self._connected:
            return "not connected to the radio"
        if self.power != "on":
            return "the radio is not powered on"
        if not self.rig.mode:
            return "the radio's mode is not known yet"
        if self._tuning or self.tuner == civ.TUNER_TUNING:
            return "the antenna tuner is tuning"
        return self._rule_violation(self.rig.data, self.rig.mode, voice_ok)

    @session_command
    def set_ptt(self, on, owner=None, reason=None, voice_ok=False):
        """Thread-safe. Raises PttRefused when keying isn't allowed.
        voice_ok: allow transmitting in a voice mode (GUI space bar only)."""
        if self.low_tuning:
            if on:
                raise PttRefused("Low Power Tune is active")
            self.stop_low_tune()
            return
        if self.data_tx_active:
            if on:
                raise PttRefused("Digital transmit is active")
            self.stop_data_tx()
            return
        if on:
            why = self.ptt_refusal(voice_ok)
            if why:
                raise PttRefused("PTT refused: " + why)
            if self.ptt:
                if self._ptt_owner is not owner:
                    raise PttRefused("PTT is owned by another control client")
                return  # never extend an existing transmit deadline
        elif not self.ptt and not self._keyed and not self._keying:
            return
        self.ptt = bool(on)
        self._ptt_owner = owner if on else None
        self._ptt_apply(bool(on), reason, voice_ok)

    @session_command
    def release_ptt(self, owner, reason="Unkeyed: the rigctl client that keyed PTT disconnected"):
        """Unkey if `owner` keyed (rigctld calls this when a client disconnects)."""
        if self.ptt and self._ptt_owner is owner:
            self.set_ptt(False, reason=reason)

    def _unkey(self, reason=None):
        """Session loop (or teardown): cancel pending key-down and unkey now."""
        self.ptt = False
        self._ptt_owner = None
        self._ptt_apply(False, reason)

    def _ptt_apply(self, on, reason=None, voice_ok=False):
        """Loop thread. Key-down / unkey the radio and start/stop TX audio."""
        if on:
            if self._keyed or self._keying:
                return
            self._key_voice_ok = voice_ok
            if self._ptt_timer is not None:
                self._ptt_timer.cancel()
            self._ptt_timer = self._loop.call_later(self.ptt_timeout, self._ptt_timed_out)
            self._keying = True
            self._loop.create_task(self._key_after_check())
            return
        if self._ptt_timer is not None:
            self._ptt_timer.cancel()
            self._ptt_timer = None
        self._keying = False                 # cancels a key-down still waiting for its check
        self._emit("ptt", False)
        if not self._keyed:
            return
        self._keyed = False
        self._tx_civ(civ.set_ptt(self.civ_address, False))
        self._tx_civ(civ.read_ptt(self.civ_address))
        src = self._tx_sources.get(self._tx_src)
        if src is not None:
            src.stop()
        log.info("PTT off (%s, %d audio frames sent)", self._tx_kind, self._tx_frames_sent)
        self._tx_kind = None
        self._tx_src = None
        if reason:
            self._status(reason, "error")

    async def _key_after_check(self):
        a = self.civ_address
        deadline = time.monotonic() + MODS_SETUP_WAIT
        while self._mods_ready is None and self._keying and time.monotonic() < deadline:
            await asyncio.sleep(0.05)        # DATA MOD switch to LAN still running
        if not self._keying:
            return
        r = await self._civ_ask(civ.read_data_mode(a), lambda k, v: k == "reply" and v == "data", urgent=True)
        if not self._keying:                 # unkeyed or disconnected meanwhile
            return
        self._keying = False
        dec = self._decoder
        if r is None or dec is None:
            why = "the radio did not confirm its DATA mode"
        else:
            why = self._rule_violation(dec.state.data, dec.state.mode, self._key_voice_ok)
            if why and not dec.state.data and not self._key_voice_ok:
                why = "the radio reports %s, not a DATA mode" % dec.state.mode_label
        if why:
            self._unkey()
            self._emit("ptt", False)
            self._status("PTT refused: " + why, "error")
            return
        self._tx_kind = "data" if dec.state.data else "voice"
        self._tx_src = self._source_kind(self._tx_kind)
        self._keyed = True
        self._tx_frames_sent = 0
        self._tx_key_count += 1
        self._tx_sources[self._tx_src].start()
        self._tx_civ(civ.set_ptt(a, True))
        self._tx_civ(civ.read_ptt(a))
        log.info("PTT on (%s, input '%s')", self._tx_kind, self._tx_input_name(self._tx_src))
        self._emit("ptt", True)
        self._loop.call_later(TX_INPUT_WATCHDOG, self._tx_input_check, self._tx_key_count, False)

    def _tx_input_name(self, kind):
        dev = self._tx_devices.get(kind)
        return dev[0].split("|")[0] if dev else "?"

    def _tx_input_check(self, key_count, reopened):
        """Keyed but nothing captured from the transmit input: the capture
        stream has stalled (seen on macOS). Reopen it once, then report."""
        if not self._keyed or key_count != self._tx_key_count or self._tx_frames_sent > 0:
            return
        kind = self._tx_src
        name = self._tx_input_name(kind)
        if reopened:
            log.error("TX input '%s' still delivers no audio after reopening", name)
            self._status("No audio from transmit input '%s': the radio is keyed without audio"
                         % name, "error")
            return
        log.warning("TX input '%s' delivered no audio for %.1f s while keyed; reopening it",
                    name, TX_INPUT_WATCHDOG)
        self._close_tx_source(kind)
        self._open_tx_source(kind)
        src = self._tx_sources.get(kind)
        if src is None:                      # reopen failed (status already shown)
            self._unkey(reason="Unkeyed: transmit input '%s' failed" % name)
            return
        src.start()
        self._loop.call_later(TX_INPUT_WATCHDOG, self._tx_input_check, key_count, True)

    def _unknown_mods(self):
        return [k for k, m in self.mods.items() if m["value"] is None and m.get("item") is not None]

    async def _retry_unknown_mods(self):
        """DATA MOD / DATA OFF MOD could not be read at connect: try again
        (transmit is refused while they are unknown)."""
        try:
            for setting in self._unknown_mods():
                if self.mod_change_active or self._mods_ready is not True or self._keyed or self._keying or not self.info:
                    return
                m = self.mods[setting]
                label = MOD_SETTINGS[setting][0]
                log.info("%s still unknown; reading it again", label)
                await self._setup_mod(setting, label, m["item"], self.info.radio_name, m["key"])
            self._emit_mods()
        finally:
            self._mod_retry = None

    def _ptt_timed_out(self):
        self._ptt_timer = None
        self._unkey(reason="Unkeyed: PTT timeout (%.0f s)" % self.ptt_timeout)

    # ------------------------------------------------------------------ power
    def _set_power(self, state):
        if state == self.power:
            return
        self.power = state
        if self._audio is not None:
            self._audio.require_audio = state == "on"
        if state == "standby":
            self.stop_low_tune()
            self.stop_data_tx()
            self.dsp.clear()
            self._emit("dsp", {})
            self._rec_gap_pending = True
            self._unkey(reason="Unkeyed: the radio went to standby" if self._keyed else None)
            if self._tuning:
                self._end_tune("Tune stopped: the radio went to standby", "error")
        self._emit("power", state)
        if state == "standby":
            self._status("Radio is in standby (network up, radio off)")

    async def _power_is_on(self, radio_name, host):
        """Radio answers CI-V: read the remote power setting, switch DATA MOD etc."""
        self._mods_ready = None                     # setup running
        self._set_power("on")
        a = self.civ_address
        for f in (civ.read_mode(a), civ.read_data_mode(a), civ.read_if_width(a), civ.read_ptt(a),
                  civ.read_rf_power(a), civ.read_tuner(a)):
            self._tx_civ(f)
        if self.dsp_ready:
            self._read_dsp()
        item = civ.model_info(radio_name).get("remote_power")
        if item is not None:
            v = await self._read_menu(item)
            if v is not None and v != self.remote_power_setting:
                log.info("Power OFF Setting (for Remote Control): %s", civ.REMOTE_POWER_NAMES.get(v, v))
                self.remote_power_setting = v
                self._emit("remote_power_setting", v)
        await self._setup_mods(radio_name, host)
        self._mods_ready = True
        if self._powering_on:
            self._powering_on = False
            self._emit("powering_on", False)
            self._status("Radio powered on")

    async def _woke_up(self):
        if self.power != "standby" or self._mods_ready is None:
            return
        info = self.info
        await self._power_is_on(info.radio_name, self._spec.host)

    def power_off(self):
        """Thread-safe: unkey, put DATA MOD / DATA OFF MOD back, then switch the radio off."""
        if not self._connected or self.power != "on":
            raise NotConnected("the radio is not on")

        async def _do():
            self.stop_low_tune()
            if self._low_tune_task is not None:
                await self._low_tune_task
            self.stop_data_tx()
            if self._data_tx_task is not None:
                await self._data_tx_task
            self._stop_tune()
            self._unkey()
            await self._finish_mod_setup()
            await self._restore_data_mod()           # the radio may be used locally next
            self._ignore_civ_until = time.monotonic() + 2.0
            self._tx_civ(civ.power_off(self.civ_address))
            self._mods_ready = False
            self._set_power("standby")
            self._status("Radio switched off")
        asyncio.run_coroutine_threadsafe(_do(), self._loop)

    def power_on(self):
        """Thread-safe: wake a radio in standby."""
        if not self._connected:
            raise NotConnected("not connected to the radio's network server")
        if self.power == "on":
            return

        def _do():
            self._powering_on = True
            self._power_on_deadline = time.monotonic() + POWER_ON_TIMEOUT
            self._emit("powering_on", True)
            self._status("Switching the radio on …")
            self._tx_civ(civ.power_on(self.civ_address))
        self._loop.call_soon_threadsafe(_do)

    # ------------------------------------------------------------------ RF power and tuner
    @session_command
    def set_rf_power(self, percent):
        """Thread-safe: RF power 0-100 %."""
        self._require_on()
        if self.low_tuning:
            raise PttRefused("RF power cannot be changed during Low Power Tune")
        level = int(round(max(0.0, min(100.0, float(percent))) * 255 / 100))
        self.rf_power = level
        self._rf_hold_until = time.monotonic() + RF_POWER_HOLD
        a = self.civ_address

        def _send():
            self._tx_civ(civ.set_rf_power(a, level))
            self._tx_civ(civ.read_rf_power(a))
        self._loop.call_soon_threadsafe(_send)
        return level

    @session_command
    def tune(self):
        """Thread-safe: run the internal antenna tuner's tune cycle (like the TUNER button)."""
        self._require_on()
        if not civ.has_tuner(self._model):
            raise PttRefused("TUNE: the %s has no antenna tuner command" % self._model)
        if self.ptt or self._keyed or self.low_tuning or self.data_tx_active or self.mod_change_active:
            raise PttRefused("TUNE refused: transmitting or changing audio source")
        if self._tuning:
            return
        self._tuning = True
        self._loop.call_soon_threadsafe(self._start_tune)

    @property
    def low_tune_supported(self):
        return self._model == "IC-7300MK2"

    @property
    def low_tuning(self):
        return self._low_tune_task is not None

    @property
    def data_tx_active(self):
        return self._data_tx_task is not None

    @session_command
    def start_data_tx(self, frames, label=""):
        """Transmit pre-rendered 20 ms 48 kHz mono PCM frames in DATA mode."""
        if not frames:
            raise PttRefused("No digital audio to transmit")
        if self.mod_change_active:
            raise PttRefused("transmit audio source is changing")
        if not self._connected:
            raise PttRefused("not connected to the radio")
        if self.power != "on":
            raise PttRefused("the radio is not powered on")
        if not self.rig.mode:
            raise PttRefused("the radio's mode is not known yet")
        if self._tuning or self.tuner == civ.TUNER_TUNING:
            raise PttRefused("the antenna tuner is tuning")
        if self.low_tuning or self.data_tx_active or self.ptt or self.tx or self._keying or self._keyed:
            raise PttRefused("the radio is already transmitting")
        if not self.rig.data:
            raise PttRefused("digital transmit requires a DATA mode (USB-D, LSB-D, AM-D, FM-D); "
                             "the radio is in %s" % self.rig.mode_label)
        m = self.mods["data_mod"]
        if m.get("item") is not None and m["value"] is not None and m["value"] != self._lan:
            raise PttRefused("DATA MOD is %s, not LAN" % self._mod_name(m["value"]))
        if self._audio is None or self._audio.closed:
            raise PttRefused("digital transmit requires the radio audio stream")
        duration = len(frames) * 0.02
        if duration > self.ptt_timeout:
            raise PttRefused("message (%.0f s) exceeds PTT timeout (%.0f s)" % (duration, self.ptt_timeout))
        self._data_tx_stop = False
        self._data_tx_task = self._loop.create_task(self._run_data_tx(list(frames), str(label or "digital")))
        self._emit("data_tx", {"active": True, "label": label, "seconds": duration,
                               "message": "Starting transmit (%s)…" % (label or "digital")})

    @session_command
    def stop_data_tx(self):
        if self.data_tx_active:
            self._data_tx_stop = True
            if self._data_tx_keyed and self._loop is not None:
                self._loop.call_soon_threadsafe(self._tx_civ, civ.set_ptt(self.civ_address, False))

    async def _run_data_tx(self, frames, label):
        a = self.civ_address
        total_s = len(frames) * 0.02
        status, is_error = "Transmit complete (%s)" % label, False
        try:
            deadline = time.monotonic() + MODS_SETUP_WAIT
            while self._mods_ready is None and not self._data_tx_stop and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if self._data_tx_stop:
                status = "Transmit aborted"
                return
            m = self.mods["data_mod"]
            if m.get("item") is not None:
                v = m["value"]
                if v is None:
                    raise PttRefused("DATA MOD could not be read from the radio")
                if v != self._lan:
                    raise PttRefused("DATA MOD is %s, not LAN" % self._mod_name(v))
            r = await self._civ_ask(civ.read_data_mode(a), lambda k, v: k == "reply" and v == "data", urgent=True)
            if self._data_tx_stop:
                status = "Transmit aborted"
                return
            dec = self._decoder
            if r is None or dec is None:
                raise PttRefused("the radio did not confirm its DATA mode")
            if not dec.state.data:
                raise PttRefused("the radio reports %s, not a DATA mode" % dec.state.mode_label)
            if self._audio is None or self._audio.closed:
                raise PttRefused("radio audio stream is closed")
            self._data_tx_keyed = True
            self._tx_civ(civ.set_ptt(a, True))
            self._tx_civ(civ.read_ptt(a))
            self._emit("ptt", True)
            self._emit("data_tx", {"active": True, "label": label, "seconds": total_s,
                                   "message": "Transmitting %s (%.1f s)…" % (label, total_s)})
            log.info("Digital TX on (%s, %d frames, %.1f s)", label, len(frames), total_s)
            start_t = self._loop.time()
            tx_deadline = start_t + self.ptt_timeout
            sent = 0
            for index, frame in enumerate(frames):
                if self._data_tx_stop:
                    status = "Transmit aborted"
                    break
                if self._loop.time() >= tx_deadline:
                    status, is_error = "Unkeyed: PTT timeout (%.0f s)" % self.ptt_timeout, True
                    break
                if not self.rig.data:
                    status, is_error = "Unkeyed: the radio left DATA mode", True
                    break
                if self._audio is None or self._audio.closed:
                    status, is_error = "Transmit interrupted: audio stream closed", True
                    break
                self._audio.send_frame(frame)
                sent += 1
                next_t = start_t + (index + 1) * 0.02
                wait = next_t - self._loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
            log.info("Digital TX off (%s, %d/%d frames sent)", label, sent, len(frames))
        except PttRefused as exc:
            status, is_error = "Transmit refused: " + str(exc), True
        except (StreamError, OSError):
            log.exception("Digital TX connection failed")
            status, is_error = "Transmit interrupted by a connection error", True
        finally:
            if self._data_tx_keyed:
                self._data_tx_keyed = False
                self._tx_civ(civ.set_ptt(a, False))
                self._tx_civ(civ.read_ptt(a))
                self._emit("ptt", False)
            self._data_tx_task = None
            self._data_tx_stop = False
            self._emit("data_tx", {"active": False, "label": label, "message": status, "error": is_error})
            self._status(status, "error" if is_error else "info")

    @session_command
    def start_low_tune(self, powered=False):
        self._require_on()
        if not self.low_tune_supported:
            raise PttRefused("Low Power Tune is available on the IC-7300MK2")
        if self.low_tuning or self.data_tx_active or self.ptt or self.tx or self._keying or self._keyed:
            raise PttRefused("Low Power Tune requires the radio to be receiving")
        if self.mod_change_active or self._tuning or self.tuner == civ.TUNER_TUNING or self._mods_ready is not True:
            raise PttRefused("Wait for radio setup or antenna tuning to finish")
        if self.rig.mode not in ("USB", "LSB", "AM", "FM"):
            raise PttRefused("Select USB, LSB, AM or FM for tone tuning")
        self._low_tune_stop = False
        self._low_tune_task = self._loop.create_task(self._run_low_tune(powered))
        self._emit("low_tune", True)

    @session_command
    def stop_low_tune(self):
        if self.low_tuning:
            self._low_tune_stop = True
            if self._low_tune_keyed and self._loop is not None:
                self._loop.call_soon_threadsafe(self._tx_civ, civ.set_ptt(self.civ_address, False))

    async def _run_low_tune(self, powered):
        a = self.civ_address
        original = None
        power_changed = False
        label = "Powered Tune" if powered else "Low Power Tune"
        status, severity = label + " stopped", "info"
        try:
            mode, data_mode = self.rig.mode, self.rig.data
            setting = "data_mod" if data_mode else "data_off_mod"
            item = self.mods[setting]["item"]
            if item is None or await self._read_menu(item) != self._lan:
                raise PttRefused("Tone tuning requires %s set to LAN" % MOD_SETTINGS[setting][0])
            power = await self._civ_ask(civ.read_rf_power(a), lambda k, v: k == "rfpower")
            if power is None:
                raise PttRefused("Could not read the current RF power")
            original = power[1]
            if self._low_tune_stop:
                return
            if not powered:
                power_changed = True
                self._tx_civ(civ.set_rf_power(a, LOW_TUNE_POWER))
                result = await self._civ_ask(civ.read_rf_power(a), lambda k, v: k == "rfpower")
                if result is None or not 11 <= result[1] <= LOW_TUNE_POWER:
                    raise PttRefused("Radio did not confirm the 5% RF power setting")
            mode_reply = await self._civ_ask(civ.read_mode(a), lambda k, v: k == "reply" and v == "mode")
            confirmed = await self._civ_ask(civ.read_data_mode(a), lambda k, v: k == "reply" and v == "data")
            if mode_reply is None or confirmed is None or self.rig.data != data_mode or self.rig.mode != mode:
                raise PttRefused("Radio did not confirm the selected mode")
            rx = await self._civ_ask(civ.read_ptt(a), lambda k, v: k == "ptt")
            if rx != ("ptt", 0) or self.tuner == civ.TUNER_TUNING:
                raise PttRefused("Radio did not confirm receive")
            if self._low_tune_stop:
                return
            if self._audio is None or self._audio.closed:
                raise PttRefused("Low Power Tune requires the radio audio stream")

            self._low_tune_keyed = True
            self._tx_civ(civ.set_ptt(a, True))
            tx = await self._civ_ask(civ.read_ptt(a), lambda k, v: k == "ptt", attempts=1)
            if self._low_tune_stop:
                return
            if tx != ("ptt", 1):
                raise PttRefused("Radio did not confirm transmit")
            self._status("Powered Tune" if powered else "Low Power Tune: 5%")
            # Put tone audio on the LAN stream before requesting the ATU cycle.
            first = (4096 * np.sin(2 * np.pi * LOW_TUNE_TONE_HZ * np.arange(960) / 48000))
            self._audio.send_frame(first.astype("<i2").tobytes())
            await asyncio.sleep(0.02)
            if self._low_tune_stop:
                return
            self._tx_civ(civ.set_tuner(a, civ.TUNER_TUNING))
            self._tx_civ(civ.read_tuner(a))
            deadline = self._loop.time() + LOW_TUNE_SECONDS
            # 20 ms at 48 kHz is exactly 20 periods. Repeating this buffer
            # preserves phase across packet boundaries.
            samples = np.arange(960)
            tone = 4096 * np.sin(2 * np.pi * LOW_TUNE_TONE_HZ * samples / 48000)
            while (not self._low_tune_stop and self._loop.time() < deadline
                   and self.rig.data == data_mode and self.rig.mode == mode
                   and self._audio is not None and not self._audio.closed):
                self._audio.send_frame(tone.astype("<i2").tobytes())
                await asyncio.sleep(min(0.02, max(0, deadline - self._loop.time())))
            if not self._low_tune_stop and self._loop.time() >= deadline:
                status = label + " complete"
        except PttRefused as exc:
            status, severity = str(exc), "error"
        except (StreamError, OSError):
            log.exception("Low Power Tune connection failed")
            status, severity = "Low Power Tune interrupted by a connection error", "error"
        finally:
            try:
                received = not self._low_tune_keyed and not self.tx
                if self._low_tune_keyed:
                    # End the automatic tune cycle as well as software PTT.
                    self._tx_civ(civ.set_tuner(a, civ.TUNER_ON))
                    for _ in range(2):
                        self._tx_civ(civ.set_ptt(a, False))
                        rx = await self._civ_ask(civ.read_ptt(a), lambda k, v: k == "ptt", attempts=1)
                        if rx == ("ptt", 0):
                            received = True
                            break
                if self._low_tune_keyed:
                    tuner = await self._civ_ask(civ.read_tuner(a), lambda k, v: k == "tuner")
                    if tuner is None or tuner[1] == civ.TUNER_TUNING:
                        status, severity = "Could not confirm the antenna tuner stopped", "error"
                if not received and power_changed:
                    status, severity = "Could not confirm RX. RF power was not restored.", "error"
                elif power_changed:
                    self._tx_civ(civ.set_rf_power(a, original))
                    restored = await self._civ_ask(civ.read_rf_power(a), lambda k, v: k == "rfpower")
                    if restored != ("rfpower", original):
                        status, severity = "Could not confirm original RF power was restored", "error"
            finally:
                self._low_tune_keyed = False
                self._low_tune_task = None
                self._emit("low_tune", False)
                self._status(status, severity)

    @session_command
    def set_tuner_enabled(self, enabled):
        self._require_on()
        if not civ.has_tuner(self._model) or self.low_tuning or self.data_tx_active or self.mod_change_active or self.ptt or self.tx or self._keyed:
            raise PttRefused("Tuner switching requires receive and a supported tuner")
        val = civ.TUNER_ON if enabled else civ.TUNER_OFF
        self.tuner = val
        a = self.civ_address

        def _send():
            self._tx_civ(civ.set_tuner(a, val))
            self._tx_civ(civ.read_tuner(a))
        self._loop.call_soon_threadsafe(_send)

    @session_command
    def configure_receive_dsp(self, **settings):
        # Validate before sending FIL1 or changing the active audio pipeline.
        candidate = ReceiveDSP()
        candidate.configure(**settings)
        if candidate.custom and not self.receive_dsp.custom:
            self.control_tune(filt=1)
        self.receive_dsp = candidate

    def _start_tune(self):
        if self._tune_timer is not None:
            self._tune_timer.cancel()
        self._tune_timer = self._loop.call_later(TUNE_TIMEOUT, self._tune_timed_out)
        self._tune_fence = self._tuner_reads         # answers to earlier reads don't count
        self._tx_civ(civ.set_tuner(self.civ_address, civ.TUNER_TUNING))
        self._emit("tuning", True)
        self._status("Tuning …")

    def _on_tuner(self, value):
        self._tuner_replies += 1
        if self._tuning and self._tuner_replies <= self._tune_fence:
            return                               # stale: read was sent before the tune started
        self.tuner = value
        self._emit("tuner", value)
        if self._tuning and value != civ.TUNER_TUNING:
            # The radio answers 02 while tuning; anything else means the cycle ended.
            self._end_tune("Tune finished: tuner %s" % ("on" if value == civ.TUNER_ON else "off"),
                           "info" if value == civ.TUNER_ON else "error")

    def _tune_timed_out(self):
        self._tune_timer = None
        self._tx_civ(civ.set_tuner(self.civ_address, civ.TUNER_ON))      # stops the cycle
        self._end_tune("Tune stopped after %.0f s" % TUNE_TIMEOUT, "error")

    def _stop_tune(self):
        """Disconnect/teardown: abort a running tune cycle."""
        if self._tuning:
            self._tx_civ(civ.set_tuner(self.civ_address, civ.TUNER_ON))
            self._end_tune("Tune stopped: disconnecting", "error")

    def _end_tune(self, text, level):
        if self._tune_timer is not None:
            self._tune_timer.cancel()
            self._tune_timer = None
        if not self._tuning:
            return
        self._tuning = False
        self._emit("tuning", False)
        self._status(text, level)

    # ------------------------------------------------------------------ TX audio
    def set_tx_device(self, device_key, gain=1.0, kind="data"):
        """Select the data or voice transmit input (None = none). Opens it now if connected."""
        with self._sink_lock:
            if device_key and any(name in ("card", "monitor") and
                                  audio_devices_conflict(sink.device_key, device_key)
                                  for name, sink in self._sinks.items()):
                raise ValueError("Receive and transmit audio must use different devices")
        self._tx_devices[kind] = (device_key, gain) if device_key else None
        loop = self._loop
        if self._connected and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._reopen_tx_source, kind)

    def set_tx_gain(self, gain, kind="data"):
        dev = self._tx_devices.get(kind)
        if dev:
            self._tx_devices[kind] = (dev[0], gain)
        src = self._tx_sources.get(kind)
        if src is not None:
            src.set_gain(gain)

    def tx_level(self, kind="data"):
        src = self._tx_sources.get(kind)
        return src.peak if src is not None else None

    @property
    def _tx_source(self):                    # the data input (kept for older callers/tests)
        return self._tx_sources.get("data")

    def _source_kind(self, kind):
        """Which open source serves `kind`: voice falls back to the one input
        the GUI uses for both data and voice."""
        if kind in self._tx_sources:
            return kind
        if kind == "voice" and "data" in self._tx_sources:
            return "data"
        return None

    def _reopen_tx_source(self, kind):
        if self._keyed and self._tx_src == kind:
            self._unkey(reason="Unkeyed: transmit audio input changed")
        self._close_tx_source(kind)
        self._open_tx_source(kind)

    def _open_tx_sources(self):
        for kind in ("data", "voice"):
            self._open_tx_source(kind)

    def _open_tx_source(self, kind):
        dev = self._tx_devices.get(kind)
        if dev is None or kind in self._tx_sources:
            return
        key, gain = dev
        try:
            if self._tx_source_factory is not None:
                src = self._tx_source_factory(key, gain)
            else:
                from .txaudio import SoundCardSource
                src = SoundCardSource(key, gain)
            src.open(lambda pcm, k=kind: self._on_tx_frame(pcm, k))
        except Exception as e:
            log.exception("TX input open failed")
            self._status("%s transmit input failed: %s" % (kind.capitalize(), e), "error")
            self._emit("tx_source_failed", kind)
            return
        self._tx_sources[kind] = src

    def _close_tx_source(self, kind):
        src = self._tx_sources.pop(kind, None)
        if src is not None:
            try:
                src.close()
            except Exception:
                pass

    def _close_tx_sources(self):
        for kind in list(self._tx_sources):
            self._close_tx_source(kind)

    def _on_tx_frame(self, pcm, kind):
        """Called on the capture thread with one 20 ms frame."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._send_tx_frame, pcm, kind)
            except RuntimeError:
                pass

    def _send_tx_frame(self, pcm, kind):
        if self._keyed and kind == self._tx_src and self._audio is not None and not self._audio.closed:
            self._audio.send_frame(pcm)
            self._tx_frames_sent += 1

    # ------------------------------------------------------------------ DATA MOD / DATA OFF MOD
    @property
    def _model(self):
        return self.info.radio_name if self.info else None

    @property
    def _lan(self):
        return civ.lan_value(self._model)

    def _mod_name(self, v):
        return civ.mod_name(self._model, v)

    def _radio_key(self, radio_name, host):
        return "%s@%s" % (radio_name, host)

    async def _setup_mods(self, radio_name, host):
        """Switch DATA MOD and DATA OFF MOD to LAN, remembering originals on disk first."""
        key = self._radio_key(radio_name, host)
        info = civ.model_info(radio_name)
        for setting, (label, item_key) in MOD_SETTINGS.items():
            await self._setup_mod(setting, label, info.get(item_key), radio_name, key)
        self._emit_mods()
        lvl_item = info.get("lan_mod_level")
        if lvl_item is not None:
            lvl = await self._read_menu(lvl_item)
            if lvl == 0:
                self._status("LAN MOD Level is 0 %: transmit audio will be silent", "error")

    async def _setup_mod(self, setting, label, item, radio_name, key):
        m = self.mods[setting]
        m.update(value=None, original=None, item=item, key=key)
        if item is None:
            self._status("%s switching is not known for %s: set %s to LAN on the radio "
                         "for transmit audio" % (label, radio_name, label), "error")
            return
        cur = None
        for attempt in range(MENU_READ_TRIES):
            cur = await self._read_menu(item)
            if cur is not None:
                break
            log.warning("%s read %d/%d got no answer", label, attempt + 1, MENU_READ_TRIES)
        if cur is None:
            self._status("Could not read %s from the radio; transmit is refused until it can be "
                         "read (trying again every %.0f s)" % (label, MOD_RETRY_TICKS * POLL_INTERVAL),
                         "error")
            return
        m["value"] = cur
        pending = self._store.get(key, setting)
        if pending is not None and pending != cur:
            self._status("A previous session left %s changed; it will be restored to %s"
                         % (label, self._mod_name(pending)))
        original = pending if pending is not None else cur
        target_code = civ.mod_code(radio_name, m["disconnect_target"])
        if m["disconnect_target"] != "radio" and target_code is not None:
            restore_to = target_code
        else:
            restore_to = original
        if m["manage"] and cur != self._lan:
            if restore_to != self._lan:
                self._store.put(key, setting, restore_to)          # on disk before touching the radio
                m["original"] = restore_to
            else:
                self._store.clear(key, setting)
                m["original"] = None
            if await self._write_menu(item, self._lan):
                m["value"] = self._lan
                if restore_to != self._lan:
                    self._status("%s switched from %s to LAN (set to %s on disconnect)"
                                 % (label, self._mod_name(original), self._mod_name(restore_to)))
                else:
                    self._status("%s switched from %s to LAN" % (label, self._mod_name(original)))
            else:
                self._status("Could not switch %s to LAN" % label, "error")
        elif restore_to != self._lan and (m["disconnect_target"] != "radio" or pending is not None):
            m["original"] = restore_to
            self._store.put(key, setting, restore_to)
        elif pending is not None:
            self._store.clear(key, setting)                  # original was LAN: nothing to do

    def set_mod_disconnect_target(self, setting, choice):
        if setting not in MOD_SETTINGS:
            raise ValueError("unknown MOD setting %r" % setting)
        if choice not in civ.MOD_DISCONNECT_CHOICES:
            raise ValueError("unsupported disconnect choice %r" % choice)
        m = self.mods[setting]
        m["disconnect_target"] = choice
        if self._connected and m["item"] is not None and m.get("key"):
            target_code = civ.mod_code(self._model, choice)
            if choice != "radio" and target_code is not None:
                if target_code == self._lan:
                    m["original"] = None
                    self._store.clear(m["key"], setting)
                else:
                    m["original"] = target_code
                    self._store.put(m["key"], setting, target_code)
        self._emit_mods()

    def _emit_mods(self):
        out = {}
        for setting, (label, _) in MOD_SETTINGS.items():
            m = self.mods[setting]
            out[setting] = {"manage": m["manage"], "changing": self.mod_change_active, "item_known": m["item"] is not None, "label": label, "value": m["value"], "original": m["original"],
                            "disconnect_target": m["disconnect_target"],
                            "original_name": self._mod_name(m["original"]) if m["original"] is not None else None,
                            "name": self._mod_name(m["value"]) if m["value"] is not None else None}
        self._emit("data_mod", out)

    async def _restore_mods(self):
        ok = True
        for setting, (label, _) in MOD_SETTINGS.items():
            m = self.mods[setting]
            orig = m["original"]
            if orig is None:
                continue
            if await self._write_menu(m["item"], orig):
                self._store.clear(m["key"], setting)
                m["original"] = None
                m["value"] = orig
                self._status("%s restored to %s" % (label, self._mod_name(orig)))
            else:
                ok = False
                self._status("Could not restore %s to %s; it will be restored at the next connection"
                             % (label, self._mod_name(orig)), "error")
        self._emit_mods()
        return ok

    async def _finish_mod_setup(self, include_changes=True):
        """Before restoring: let a DATA MOD switch still running in the
        background (after a wake-up, or a re-read) finish, so the restore sees
        what it changed. Otherwise it could write LAN after the restore had
        found nothing to put back. Cancelling is safe at any point: the
        original is recorded (memory and disk) before the radio is touched."""
        current = asyncio.current_task()
        tasks = (self._wake_setup, self._mod_retry) + ((self._mod_change,) if include_changes else ())
        for t in tasks:
            if t is None or t.done() or t is current:
                continue
            try:
                await asyncio.wait_for(asyncio.shield(t), MODS_SETUP_WAIT)
            except asyncio.TimeoutError:
                log.warning("DATA MOD setup still running after %.0f s; cancelled", MODS_SETUP_WAIT)
                t.cancel()
                try:
                    await t
                except BaseException:
                    pass
            except Exception:
                log.exception("DATA MOD setup failed")

    # name kept for callers and tests
    async def _restore_data_mod(self):
        return await self._restore_mods()

    def restore_data_mod_now(self):
        """Thread-safe: put DATA MOD / DATA OFF MOD back now (transmit is then
        refused until reconnect)."""
        loop = self._loop
        if not self._connected or loop is None:
            raise NotConnected("not connected to the radio")

        async def _do():
            if self.low_tuning:
                self.stop_low_tune()
                await self._low_tune_task
            if self.data_tx_active:
                self.stop_data_tx()
                await self._data_tx_task
            if self._keyed:
                self._unkey(reason="Unkeyed: restoring DATA MOD")
            await self._finish_mod_setup()
            await self._restore_data_mod()
        asyncio.run_coroutine_threadsafe(_do(), loop)

    def pending_restores(self):
        return self._store.pending()

    @property
    def audio_muted(self):
        return self._audio_muted

    def set_audio_mute(self, muted):
        self._audio_muted = bool(muted)
        self._emit("audio_mute", self._audio_muted)
        return self._audio_muted

    def recent_audio(self, seconds=10.0, raw=False):
        """Return up to the last `seconds` of 48 kHz mono s16le PCM bytes."""
        want_bytes = max(2, int(round(float(seconds) * SAMPLE_RATE)) * 2)
        with self._sink_lock:
            ring = self._audio_ring_raw if raw else self._audio_ring_dsp
            chunks = list(ring)
        if not chunks:
            return b""
        collected = []
        total = 0
        for chunk in reversed(chunks):
            collected.append(chunk)
            total += len(chunk)
            if total >= want_bytes:
                break
        data = b"".join(reversed(collected))
        return data[-want_bytes:] if len(data) > want_bytes else data

    def subscribe_audio(self, raw=False, max_streams=4):
        """Subscribe to live 48 kHz mono s16le PCM chunks (bounded queue)."""
        q = queue.Queue(maxsize=64)
        with self._sink_lock:
            if len(self._audio_streams) >= max_streams:
                raise RuntimeError("too many concurrent audio streams (max %d)" % max_streams)
            self._audio_streams[q] = bool(raw)
        return q

    def unsubscribe_audio(self, q):
        with self._sink_lock:
            self._audio_streams.pop(q, None)

    def close_audio_streams(self):
        with self._sink_lock:
            queues = list(self._audio_streams)
            self._audio_streams.clear()
        for q in queues:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except queue.Empty:
                    pass

    # ------------------------------------------------------------------ audio
    def _on_audio(self, pcm):
        raw_samples = np.frombuffer(pcm, dtype="<i2")
        with self._sink_lock:
            if self._data_decoder is not None and self._connected:
                try:
                    self._data_decoder.write(raw_samples)
                except RuntimeError as error:
                    # Overload is reported by the decoder; its worker owns cleanup.
                    self._data_decoder = None
                    self._status(str(error), "error")
        samples = self.receive_dsp.process(raw_samples)
        dsp_pcm = samples.tobytes()
        max_ring_bytes = 60 * SAMPLE_RATE * 2
        with self._sink_lock:
            self._audio_ring_raw.append(pcm)
            self._audio_ring_raw_bytes += len(pcm)
            while self._audio_ring_raw_bytes > max_ring_bytes and self._audio_ring_raw:
                self._audio_ring_raw_bytes -= len(self._audio_ring_raw.popleft())
            self._audio_ring_dsp.append(dsp_pcm)
            self._audio_ring_dsp_bytes += len(dsp_pcm)
            while self._audio_ring_dsp_bytes > max_ring_bytes and self._audio_ring_dsp:
                self._audio_ring_dsp_bytes -= len(self._audio_ring_dsp.popleft())
            for q, is_raw in list(self._audio_streams.items()):
                chunk = pcm if is_raw else dsp_pcm
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(chunk)
                    except queue.Full:
                        pass
            if "file" in self._sinks:
                self._fill_recording_gap()
                self._rec_last_audio = time.monotonic()
            muted_samples = np.zeros_like(samples) if self._audio_muted else None
            for name, sink in list(self._sinks.items()):
                try:
                    out = muted_samples if (self._audio_muted and name in ("card", "monitor")) else samples
                    sink.write(out)
                except Exception as e:
                    log.exception("sink %s failed", name)
                    self._drop_sink(name, "Audio output '%s' stopped: %s" % (name, e))

    def _fill_recording_gap(self):
        """First audio after a reconnect or standby: insert silence for the
        time without audio, so a position in the file still matches the clock.
        (Within a connection, late packets arrive late; nothing is inserted.)"""
        last, pending = self._rec_last_audio, self._rec_gap_pending
        self._rec_gap_pending = False
        if not pending or last is None:
            return
        gap = min(time.monotonic() - last, MAX_GAP_FILL)
        if gap < 0.5:
            return
        sink = self._sinks["file"]
        sink.write_silence(int(gap * SAMPLE_RATE))
        self.gap_seconds += gap
        log.info("recording: inserted %.1f s of silence for the gap without audio", gap)

    def _sink_set_rate(self, name, sink):
        try:
            sink.set_input_rate(SAMPLE_RATE)
        except Exception as e:
            log.exception("sink %s open failed", name)
            self._drop_sink(name, "Audio output '%s' failed: %s" % (name, e))

    def _drop_sink(self, name, message):
        sink = self._sinks.pop(name, None)
        if sink is not None:
            try:
                if isinstance(sink, BufferedFileSink):
                    sink.close(wait=False)
                else:
                    sink.close()
            except Exception:
                pass
        self._status(message, "error")
        self._emit("sink_failed", name)

    def _install_sink(self, name, sink):
        with self._sink_lock:
            old = self._sinks.pop(name, None)
        if old is not None:
            old.close()  # never wait for the writer while holding the audio lock
        with self._sink_lock:
            if sink is not None:
                self._sinks[name] = sink
                if self._connected:
                    self._sink_set_rate(name, sink)
        return name in self._sinks if sink is not None else True

    def set_data_decoder(self, sink):
        # Service worker calls this. No process waits on the radio socket thread.
        with self._sink_lock:
            if sink is not None and self._connected:
                sink.set_input_rate(SAMPLE_RATE)
            self._data_decoder = sink
        return True

    def set_audio_device(self, device_key, gain=1.0, output="card"):
        """Select either independently buffered receive output."""
        if output not in ("card", "monitor"):
            raise ValueError("Unknown receive audio output")
        if device_key:
            with self._sink_lock:
                if any(name in ("card", "monitor") and name != output
                       and sink.device_key == device_key for name, sink in self._sinks.items()):
                    raise ValueError("Choose a different device for the second receive output")
            if any(device and audio_devices_conflict(device_key, device[0])
                   for device in self._tx_devices.values()):
                raise ValueError("Receive and transmit audio must use different devices")
        sink = SoundCardSink(device_key, gain) if device_key else None
        return self._install_sink(output, sink)

    def start_recording(self, path):
        """Record received audio (.wav, .m4a or .mp4). Waits for audio if not connected."""
        def failed(exc):
            loop = self._loop
            if loop is not None and loop.is_running() and not loop.is_closed():
                loop.call_soon_threadsafe(self._recording_failed, sink, str(exc))
            else:
                self._recording_failed(sink, str(exc))
        sink = BufferedFileSink(make_file_sink(path), on_error=failed)
        with self._sink_lock:
            self._rec_last_audio, self._rec_gap_pending, self.gap_seconds = None, False, 0.0
        ok = self._install_sink("file", sink)
        if ok:
            self._emit("recording", {"active": True, "path": path})
        return ok

    def _recording_failed(self, sink, error):
        with self._sink_lock:
            if self._sinks.get("file") is sink:
                self._drop_sink("file", "Recording failed: " + error)

    def stop_recording(self):
        with self._sink_lock:
            sink = self._sinks.pop("file", None)
        if sink is None:
            return None
        try:
            sink.close()
        except RuntimeError as exc:
            self._status(str(exc), "error")
            self._emit("sink_failed", "file")
            raise
        info = {"active": False, "path": sink.current_path or sink.path, "seconds": sink.seconds(),
                "gap_seconds": self.gap_seconds}
        self._emit("recording", info)
        return info

    def recording_path(self):
        sink = self._sinks.get("file")
        return (sink.current_path or sink.path) if sink else None

    def recording_seconds(self):
        sink = self._sinks.get("file")
        return sink.seconds() if sink else None

    def audio_stats(self):
        sink = self._sinks.get("card")
        return sink.stats() if sink else {}
