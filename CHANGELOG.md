# Changelog

## v2.2 — 2026-12-28

- Expanded the local HTTP Remote Control API (`/api/v1`) and `ctl` CLI as a
  shared contract across Icom Remote, KiwiSDR Remote, and future clients
  (documented in `docs/API.md`):
  - Standardized canonical digital mode tokens (`AUTO`, `MFSK16`, `MFSK32`,
    `MFSK64`, `CONTESTIA-4-250`) and advertised `capabilities` and `data_modes`
    in `GET /api/v1`.
  - Added `POST /api/v1/data/start` (with optional `.txt` transcript logging),
    `POST /api/v1/data/stop`, `POST /api/v1/data/squelch`, and
    `GET /api/v1/data/text?since=<seq>`.
  - Added `POST /api/v1/flamp/configure` and `POST /api/v1/flamp/clear`, plus
    live `data`, `flamp`, and `audio` state in `GET /api/v1/status`.
  - Added `POST /api/v1/dsp` (computer bandpass/notch and supported radio
    NR/NB/manual notch) and `POST /api/v1/audio` (speaker/monitor mute without
    affecting recording, Data decoding, or FLAMP).
  - Added `GET /api/v1/audio/clip` (bounded mono 16-bit WAV from a 60 s
    rolling ring buffer or live capture, `8000`/`16000`/`24000`/`48000` Hz)
    and `GET /api/v1/audio/stream` (live streaming WAV with bounded queues).
  - Added credential-free `POST /api/v1/connect` (with optional `wait`, using
    the window's saved address/Keychain credentials) and
    `POST /api/v1/disconnect`.

## v2.1 — 2026-12-27

- Added built-in digital-mode transmit on the **Data** tab for **Contestia
  4-250**, **MFSK16**, **MFSK32**, and **MFSK64**, using the bundled native
  `fldigi-core` modem engine (`--encode` mode) with optional **TxID** (RSID
  preamble) and **Abort TX** — no external fldigi or virtual TX audio cable
  required.
- Added a mandatory **Callsign** field on the **Data** tab (saved across
  sessions); outgoing check-ins automatically end with `de <CALLSIGN>`.
  Transmitting uses the existing DATA-mode PTT safety path (radio confirms
  DATA mode before keying, respects PTT timeout, and blocks `/tune` while on
  air).
- Added **Report / Fill…** on the **FLAMP** tab to load a standard FLAMP
  `<MISSING>` report into the Data transmit box for review before sending:
  missing data blocks, `PREAMBLE` when headers are missing, or `CONFIRMED`
  when complete.
- Fixed Contestia RX linefeeds (`\r` → `\n` without doubling `\r\n`, keeping
  raw FLAMP octets untouched) and normalized Contestia TX newlines (`\n` →
  `\r`).
- Fixed the macOS audio-file picker filter on the **Data** tab so `.wav`
  recordings are selectable directly.

## v2.0.1 — 2026-12-20

- Renamed the window title and header to **Icom Remote** (settings and state
  paths remain unchanged).
- Added a menu bar (**File**, **Presets**, **Theme**):
  - **File → Exit** replaces the bottom Exit button.
  - **Presets → Edit presets…**, **Import presets…**, and the new
    **Export presets…** replace the preset buttons on the Radio tab.
  - **Theme** moves the theme selector from the bottom bar into the menu.
- Reorganized tabs to match KiwiSDR Remote: **Radio**, **Audio** (now
  including **Record received audio**), **DSP**, **Automation** (**Hamlib
  rigctld** and **Remote control API**), **Data**, **FLAMP**, and **Log**.
- Moved radio model / CI-V / RTT status into the bottom status bar and
  removed duplicate connection text and bottom Output/SWR text so the Radio
  box stays steady on connect and disconnect.
- Refined theme styling so tab panes use the theme's window background with
  clear group-box separation and colorblind-safe button and badge contrast.

## v2.0 — 2026-12-13

- Added colour themes. **System** (default) follows the operating system's
  light or dark appearance, including live changes. Light, Dark, GitHub
  Light/Dark, Catppuccin Latte/Mocha, Nord, Dracula, One Dark and Monokai
  override it. The selector sits in the bottom-left corner and is saved.
  Dark mode now colours every control, including checked and disabled
  buttons, checkboxes and status text.
- Added VFO A, B, A=B and A↔B, attenuator, preamp (P.AMP1/P.AMP2), speech
  compressor on/off and level, and larger −/+ tuning buttons.
- Added Output and SWR bars under the Signal meter.
- Presets can set the mode and, for FM, the repeater offset and CTCSS tone,
  tone squelch or DCS code. Added an **Edit presets…** table editor.
- Added **After disconnect** choices for DATA MOD and DATA OFF MOD: put back
  the original source (default) or set LAN, USB, MIC or MIC/USB.
- Voice modes still transmit only with armed Space; the PTT button and
  Hamlib `T 1` remain data-only.
- Refreshed README and screenshots.

## v1.2 — 2026-11-15

- Added Data and FLAMP tabs using the verified KiwiSDR Remote Client decoder
  implementation. Supports MFSK16/32/64, Contestia 4-250, RSID Auto, live
  decoder squelch, receiver audio and audio-file decoding.
- Added FLAMP block retention across decoder restarts, raw binary reception,
  automatic and manual saving, safe collision handling and save retries.
  Partial transfers remain in memory until the application closes.
- Bundled the native decoder and its license/provenance resources. Added
  native build and test steps for macOS, Windows and Linux.
- Added two simultaneous receive audio outputs with independent gain,
  saved selections, device recovery and transmit-route checks.
- Enabled connected DATA MOD and DATA OFF MOD switching with PTT release,
  confirmed readback and restoration tracking, while receive audio continues.
- Changed TUNE to toggle the antenna tuner on/off. Low Power Tune and the
  new Powered Tune send a 1 kHz tone, start antenna tuning and continue for
  five seconds in USB, LSB, AM or FM with DATA enabled or disabled.
- Added a Custom receive filter that selects FIL1 and applies a SciPy
  bandpass, plus an independent audio notch configured on the DSP tab.
- Updated setup instructions and added decoder, FLAMP, audio routing and
  connected modulation-source regression tests.


## v1.1 — 2026-11-10

- Added a DSP tab for the IC-7300MK2 with independent Noise Reduction and
  Noise Blanker levels and a manual notch with adjustable position and width.
- Added Low Power Tune for the IC-7300MK2. It sends a 1 kHz tone for up to
  10 seconds at 5% RF power in USB-D or LSB-D and restores the previous
  power setting after the radio confirms receive.
- Expanded frequency presets from 10 to 15.
- Added a Log tab with a live view and full session log export.

## v1.0 — 2026-11-07

- Added an original radio icon to the app and desktop builds.
- Packaged Windows and Linux as single executables.
- Updated the app title and download filenames to version 1.0.

## v0.2 — 2026-11-07

- Fixed a stuck TX indicator after releasing Space during armed voice PTT. The
  client polls the radio's transmit status so a missed reply no longer leaves
  frequency and FIL1–FIL3 changes blocked after the radio returns to receive.

## v0.1 — 2026-11-04

- Restored the previous credential behavior. The app saves the API token and
  the optional remembered radio password in unencrypted local settings on exit.
  Credentials saved only in the operating system credential store must be
  entered again.
