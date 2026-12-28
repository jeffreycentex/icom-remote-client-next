# Icom Remote

Icom Remote is an open-source Python implementation of the RS-BA1 network
protocol for Windows, macOS, and Linux. It builds on the protocol implementation
in [kappanhang](https://github.com/nonoo/kappanhang), rewritten in Python and
integrated with a desktop interface for connecting directly to an Icom
IC-7300MK2 or IC-705 over the radio's built-in LAN or WLAN connection.

Receive and transmit voice, route audio to speakers or third-party programs
such as fldigi and WSJT-X, record received audio, and control the radio through
Hamlib or a local HTTP API. The client also adds receive audio filtering,
fldigi-compatible digital-mode reception and transmit, and FLAMP file and
message handling.

The author uses this project every day to participate in Air Force MARS nets
from remote sites, working both voice and digital traffic through the station's
radio. Switching between remote voice operation and data from a computer at the
radio is part of that everyday workflow.

![Icom Remote Radio tab](docs/screenshot-macos.png)

*Version 2.0.1 with the Light theme. All screenshots in this guide use a simulated
IC-7300MK2 with demonstration settings and sample text or transfer states.
No private traffic or real login credentials are shown.*

## What it does

- Connects to the radio's RS-BA1 server and controls frequency, mode, DATA,
  FIL1–FIL3, VFO A/B, attenuator, preamp, speech compressor, RF power, and the
  antenna tuner.
- Offers up to 15 preset buttons that can also set the mode and, for FM
  repeaters, the offset and CTCSS tone or DCS code.
- Plays receive audio to two independently selected output devices, including
  speakers and virtual audio cables, with separate gains and buffering.
- Takes transmit audio from a microphone or a virtual cable, with armed
  Space-bar voice PTT and CAT-controlled data PTT.
- Records received audio as WAV or AAC in M4A/MP4 containers.
- Provides radio DSP controls on the IC-7300MK2 and computer bandpass/notch
  filters for received audio.
- Decodes and transmits MFSK16, MFSK32, MFSK64, and Contestia 4-250, with
  RSID Auto detection and optional TxID.
- Receives FLAMP files, retains valid blocks across repeats, generates
  standard FLAMP missing-block / preamble / confirmation reports, and saves
  completed transfers automatically or on request.
- Follows the system light or dark appearance, or uses a chosen colour theme.

Programs such as fldigi, WSJT-X, or MS-DMT can also provide transmit audio
and use the client's rig control.

## Contents

- [Download and install](#download-and-install)
- [Run from source or the console](#run-from-source-or-the-console)
- [Connect to a radio](#connect-to-a-radio)
- [Audio routing and recording](#audio-routing-and-recording)
- [Voice, data, and transmit controls](#voice-data-and-transmit-controls)
- [DSP and custom receive filters](#dsp-and-custom-receive-filters)
- [Automation (CAT and HTTP API)](#automation-cat-and-http-api)
- [Data decoding](#data-decoding)
- [FLAMP messages and files](#flamp-messages-and-files)
- [Logs and troubleshooting](#logs-and-troubleshooting)
- [Development and tests](#development-and-tests)

## Download and install

Open this repository's [Releases page](https://github.com/jeffreycentex/icom-remote-client-next/releases)
and choose a release. Expand **Assets** and download the archive for your
operating system. The application archives include the Python runtime, GUI,
and native digital decoder. The **Source code** archives are for building
from source.

| Platform | Release download | Start the application |
|---|---|---|
| macOS, Apple Silicon | `IcomRemote-<version>-macos-arm64.zip` | Unzip and move **Icom Remote.app** to Applications |
| Windows, x64 | `IcomRemote-<version>-windows-amd64.zip` | Unzip and run **Icom Remote.exe** |
| Linux, x86-64 | `IcomRemote-<version>-linux-x86_64.tar.gz` | Extract and run **Icom Remote** |

Windows and Linux downloads contain a single application executable. The macOS
download contains an application bundle. Additional architectures require a
build on the target platform.

### Unsigned application warnings

The releases have no Apple Developer ID signature/notarization or Windows
code-signing certificate. Your operating system may block the first launch or
report an unknown publisher.

**macOS.** Move the app to Applications and try opening it. If macOS blocks
it and you choose to allow this download, open **System Settings → Privacy &
Security → Open Anyway** and confirm. Allow **Local Network** access for the
radio connection and **Microphone** access for transmit input when requested.
Apple describes this process in its support guide. [Opening an unidentified app](https://support.apple.com/en-us/102445)

**Windows.** An unsigned download may trigger SmartScreen. Review the download's
origin and, if you choose to proceed and the option is available, select
**More info → Run anyway**. Allow the app through the firewall on the network
used to reach your radio.

**Linux.** Install PortAudio if your distribution does not already provide it.
For Debian/Ubuntu, use `sudo apt install libportaudio2`. Start the extracted app
from a terminal:

```sh
tar xzf IcomRemote-*-linux-*.tar.gz
chmod +x "Icom Remote"
./"Icom Remote"
```

Builds from individual CI runs are also available under
[Actions](https://github.com/jeffreycentex/icom-remote-client-next/actions).
Open a completed **test-and-build** run and its **Artifacts** section.
Release downloads are the simplest place to find packaged versions.

## Run from source or the console

Use Python 3.12 or newer and a C/C++17 compiler for the native decoder.
On macOS, install the Xcode command-line tools. On Linux, install a C/C++
build toolchain and PortAudio. Windows native builds use MSYS2 UCRT64 with
MinGW GCC.

```sh
git clone https://github.com/jeffreycentex/icom-remote-client-next.git
cd icom-remote-client-next
git checkout v2.1
python -m venv .venv
```

On macOS/Linux, activate the environment and install the locked dependencies:

```sh
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
python build_decoder.py
python run_icomremote.py
```

On Windows, use PowerShell to install and run with the virtual environment:

```powershell
.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
```

Build the helper from an MSYS2 UCRT64 shell using the same environment:

```sh
.venv/Scripts/python.exe build_decoder.py --cc gcc --cxx g++
```

Then launch from PowerShell:

```powershell
.venv\Scripts\python.exe run_icomremote.py
```

Choose a different release tag if appropriate. `python -m icomremote` is an
equivalent console entry point. For verbose diagnostics:

```sh
python run_icomremote.py --debug --log-file icom-debug.log
```

Packaged applications also accept console options. For example, on macOS:

```sh
"/Applications/Icom Remote.app/Contents/MacOS/Icom Remote" --check
```

On Windows use `& ".\Icom Remote.exe" --check` in PowerShell. On Linux use
`./"Icom Remote" --check`. Windowed builds also write the results to the log.

## Connect to a radio

In the radio's network/remote settings, enable **Network Control**, configure
a network username and password, and note its IP address. The default UDP
ports are control **50001**, serial/CI-V **50002**, and audio **50003**.
The IC-705's remote settings are under **Menu → Set → WLAN Set → Remote Settings**.

On the **Radio** tab, enter the address and network credentials, leave the
radio profile at **Auto (from radio)** unless you need to force a CI-V
address, and click **Connect**. Use a trusted network or encrypted VPN/tunnel
when reaching the station remotely. The RS-BA1 credential encoding is reversible.

The header shows connection state and persistent failure details. If the radio
is in standby with its network server available, the client shows **STANDBY**.
Use the radio's physical power control to wake it.

| Radio | Default CI-V | Validation and model-specific controls |
|---|---|---|
| IC-7300MK2 | B6h | Primary radio, used daily by the author; radio DSP and tone-tune controls available |
| IC-705 | A4h | Owner-confirmed operation; automatic modulation-source switching uses WLAN |
| IC-9700 | A2h | Profile and protocol tested with the simulated radio; no antenna-tuner command |
| IC-7610 | 98h | Profile tested with the simulated radio; set modulation sources manually on the radio |

Modulation menu items are model-specific. The client only writes the settings
whose command mappings it knows. Connection with other RS-BA1 radios is not
established by the presence of an Auto profile.

### Radio controls and presets

Frequency is entered in **kHz**. Press Enter to apply it, or use **−** / **+**
or the arrows with the chosen tuning step. Select **LSB**, **USB**, **AM**, or
**FM**, with **DATA** for their data variants. **FIL1**, **FIL2**, and **FIL3**
select the radio's filters. **Custom** adds the computer bandpass described
under DSP.

The **VFO** row selects **A** or **B**, copies **A=B**, or swaps **A↔B**.
**ATT** switches the attenuator and **PreAmp** selects Off, P.AMP1, or P.AMP2.
On the Transmit row, **COMP** switches the speech compressor and its slider sets
the compressor level. **TX Meters** shows output power and SWR while
transmitting.

Use the **Presets** menu to manage up to 15 buttons: **Import presets…** loads
a text file, **Edit presets…** edits them in a table and saves the file, and
**Export presets…** saves the current presets to a new file. Each line is
`name, kHz[, mode[, offset[, tone]]]`, with names up to 10 characters. Blank
lines and lines beginning with `#` are ignored.

```text
40m Voice, 7110, LSB
40m FT8, 7074, USB-D
20m FT8, 14074
2m Rptr, 146940, FM, -600, 88.5
70cm Rptr, 446000, FM, +5000, D023
2m Simplx, 146520, FM, 0, off
```

- **mode** is LSB, USB, AM, FM or a DATA variant (USB-D …). Without a mode,
  the preset changes frequency only and keeps the mode and filter.
- **offset** (FM only) is the repeater offset in kHz: `-600`, `+5000`, or `0`
  for simplex. `MHz` and `Hz` suffixes are accepted.
- **tone** (FM only) is a CTCSS encode tone such as `88.5`, `TSQL 88.5` for
  tone squelch, `D023` for a DCS code (`D023I` inverted), or `off`.

The selected file is remembered and watched for changes. The default file is
`quicktune.txt` in the [state directory](#settings-and-state).

### Themes

The **Theme** menu defaults to **System**, which follows the operating system's
light or dark appearance and switches with it. Choose **Light**, **Dark**, or a
named scheme (GitHub Light/Dark, Catppuccin Latte/Mocha, Nord, Dracula, One
Dark, Monokai) to override it. The choice is saved.

![Radio tab with the Catppuccin Mocha theme](docs/screenshot-dark.png)

## Audio routing and recording

The **Audio** tab selects receive outputs, a transmit input, the radio's
modulation-source settings, and received-audio recording. Both receive
selectors work on Windows, macOS, and Linux.

<details>
<summary>Audio tab screenshot</summary>

![Audio tab with receive outputs, transmit routing, and recording](docs/screenshot-audio.png)

</details>

### Listening on two devices

Select a device under **Play to**, then enable **Also play to** for a second
output. Each output has its own gain and buffering. For example, use
**BlackHole 2ch** to feed a decoder and **MacBook Pro Speakers** to listen
at the same time. Either output can be disabled independently.

### Virtual audio cables for third-party programs

Use separate virtual cables for receive and transmit. The client rejects
routes that would feed receive audio back into its transmit input.
For voice, select your microphone under **Audio from**.

| Connection | Windows example | macOS example | Linux example |
|---|---|---|---|
| Client receive output | CABLE Input | BlackHole 2ch | IcomRX sink |
| fldigi/WSJT-X receive input | CABLE Output | BlackHole 2ch | Monitor of IcomRX |
| fldigi/WSJT-X transmit output | Second cable's input | BlackHole 16ch | IcomTX sink |
| Client transmit input | Second cable's output | BlackHole 16ch | IcomTX.monitor source |

On Windows, install [VB-Audio Virtual Cable](https://vb-audio.com/Cable/)
and a second independent cable for transmit. On macOS, the
[BlackHole project](https://github.com/ExistentialAudio/BlackHole) provides
separate 2-channel and 16-channel devices. With Homebrew:

```sh
brew install blackhole-2ch blackhole-16ch
```

On macOS, microphone permission applies to input devices, including virtual
cables. When running from source, permission may belong to Terminal or the
Python launcher. If transmit level remains at zero, check **System Settings →
Privacy & Security → Microphone**.

### Linux audio setup (PulseAudio / PipeWire)

Use PulseAudio or PipeWire's PulseAudio compatibility service for virtual cables.
Device names and application audio backends vary by distribution.

**1. Which sound server?**

```
pactl info | grep "Server Name"
```

`PulseAudio (on PipeWire …)` means PipeWire (Ubuntu 22.10+, Fedora 34+,
Debian 12 desktop …); plain `pulseaudio` means PulseAudio. If `pactl` is
missing, install the tools below.

**2. Packages.** PortAudio (used by the app), `pactl`, and the ALSA "pulse"
plugin, which lets the app pick a specific sink:

```
# Debian / Ubuntu / Raspberry Pi OS
sudo apt install libportaudio2 pulseaudio-utils libasound2-plugins
# Fedora
sudo dnf install portaudio pulseaudio-utils alsa-plugins-pulseaudio
# Arch
sudo pacman -S portaudio libpulse alsa-plugins
```

On PipeWire systems also make sure `pipewire-pulse` is installed (it usually
is); it provides the PulseAudio interface the app and `pactl` use.

**3. Create the two cables.** Either click **Create 'IcomRX' virtual sink**
(receive box) and **Create 'IcomTX' virtual sink** (transmit box) in the
app, or run:

```
pactl load-module module-null-sink sink_name=IcomRX sink_properties=device.description=IcomRX
pactl load-module module-null-sink sink_name=IcomTX sink_properties=device.description=IcomTX
pactl list short sinks | grep Icom          # both should be listed
```

These last until you log out or the sound server restarts.

**4. Make them permanent.**

PipeWire: create `~/.config/pipewire/pipewire-pulse.conf.d/icomremote.conf`:

```
pulse.cmd = [
  { cmd = "load-module" args = "module-null-sink sink_name=IcomRX sink_properties=device.description=IcomRX" flags = [ ] }
  { cmd = "load-module" args = "module-null-sink sink_name=IcomTX sink_properties=device.description=IcomTX" flags = [ ] }
]
```

then `systemctl --user restart pipewire-pulse` (or log out and in).

PulseAudio: add to `~/.config/pulse/default.pa` (create it if missing; the
`.include` line keeps the system defaults):

```
.include /etc/pulse/default.pa
load-module module-null-sink sink_name=IcomRX sink_properties=device.description=IcomRX
load-module module-null-sink sink_name=IcomTX sink_properties=device.description=IcomTX
```

then `pulseaudio -k` (it restarts by itself).

**5. Connect them.**

| Program | Setting | Device |
|---|---|---|
| Icom Remote | *Play to* (receive) | `PulseAudio/PipeWire sink: IcomRX` |
| Icom Remote | *Audio from* (transmit) | `PulseAudio/PipeWire source: IcomTX.monitor` |
| WSJT-X / fldigi | input | `Monitor of IcomRX` |
| WSJT-X / fldigi | output | `IcomTX` |

If WSJT-X or JS8Call lists only ALSA devices such as `pulse`, `default`,
or hardware cards, route its streams with `pavucontrol`
(`sudo apt install pavucontrol`; it also works on PipeWire):

1. In WSJT-X / JS8Call → Settings → Audio, set **Input** and **Output** to
   `pulse` (or `default` if `pulse` isn't listed).
2. With WSJT-X running, open pavucontrol. **Recording** tab: set WSJT-X's
   stream to **Monitor of IcomRX** (choose "Show: All streams" if it isn't
   listed). **Playback** tab: set WSJT-X's stream to **IcomTX**.
3. PulseAudio/PipeWire remember this per program, so it survives restarts.
   Repeat once for JS8Call.

Programs that list PulseAudio devices but hide monitor sources (some fldigi
setups) see the receive cable as a normal input after this remap; add the
same line to the persistence config above to keep it:

```
pactl load-module module-remap-source master=IcomRX.monitor source_name=IcomRX_in source_properties=device.description=IcomRX-Input
```

Avoid `pactl set-default-source IcomRX.monitor`: it works, but it also
redirects every other program's microphone to the radio.

## Voice, data, and transmit controls

The selected **Audio from** input is used for both voice and data. Choose a
microphone for voice or the transmit virtual cable for an external modem.

| PTT control | DATA modes | Voice modes |
|---|---|---|
| PTT button | Available | Refused |
| Hamlib `T 1` | Available | Refused |
| Hold Space with **Arm voice PTT** enabled | Available | Available |

The client checks the radio's reported DATA state before keying. Remote data
transmit requires **DATA MOD** set to LAN/WLAN. Remote voice requires **DATA OFF
MOD** set to LAN/WLAN. A transmit input must be selected.

While voice PTT is armed, Space keys transmit even when a text field has focus.
Release Space to return to receive. Disarming, leaving the Radio tab, losing
window focus, disconnecting, changing the transmit input, switching between
voice and DATA, and the transmit timeout also release the client's PTT.
Arming starts off and is cleared on disconnect. A CAT client's PTT is released
if that client disconnects. Repeated key-down requests do not extend the timeout.

The **RX/TX** indicator follows radio readback. The **Signal** bar stays a
receive meter; the **TX Meters** bars show output power and SWR while
transmitting, retaining the last reading after transmission.

### Switching between LAN and local USB audio

**DATA MOD → LAN** controls the transmit source in DATA modes.
**DATA OFF MOD → LAN** controls it in voice modes. Both checkboxes work while
connected.

- Checking saves the current source and selects LAN/WLAN.
- Unchecking restores the saved original source and confirms it on the radio.
- Receive audio continues over the existing connection.
- The client releases its PTT and confirms receive before changing the source.

The original source may be USB, MIC, or MIC+USB, depending on the radio's prior
setting. If you need USB when unchecked, start with USB selected on the radio.
A locally changed source while unchecked becomes the next saved original.

For remote voice with data from a computer connected to the radio's USB port,
use **DATA OFF MOD = LAN** and **DATA MOD = USB**. Leave the voice checkbox
checked and uncheck the DATA checkbox. Select DATA mode before transmitting
from the local USB program. The client's own data PTT is refused while the
radio is taking data audio from USB.

**After disconnect** chooses what each source is set to when you disconnect.
**What is on radio** (the default) puts back the original source. **LAN**,
**USB**, **MIC**, or **MIC/USB** sets that source instead, for example to leave
the radio ready for a computer on its USB port.

Original values are written to `restore.json` before the client changes them.
Disconnecting or quitting restores settings still managed by the client.
Uncertain writes keep the record for recovery at a later connection.
**Restore now** restores managed sources immediately. Use the checkboxes to
select LAN again when needed. A zero LAN MOD level produces a warning because
remote transmit audio would be silent.

### RF power and antenna tuning

**Power** sets the radio's RF POWER percentage when the slider is released.
**TUNE** toggles the antenna tuner on or off.

On the IC-7300MK2, **Low Power Tune** uses 5% RF power and **Powered Tune**
uses the selected RF power. Both start a steady 1 kHz audio tone, send the
start-tuning command, and continue for five seconds before returning to receive.
Low Power Tune restores the previous power after receive is confirmed.
Click either tone button again to stop early. USB, LSB, AM, and FM are
supported with DATA enabled or disabled; the active modulation source must be LAN.

## DSP and custom receive filters

The **DSP** tab separates the radio's receive processing from computer audio
filters.

<details>
<summary>DSP tab screenshot</summary>

![Radio DSP and computer receive filter controls](docs/screenshot-dsp.png)

</details>

**IC-7300MK2 radio controls** provide independent Noise Reduction and Noise
Blanker switches and levels, plus Off/Auto/Manual notch selection. Manual notch
has relative passband position and Wide/Mid/Narrow width. These controls show
readback from the radio. Hardware NR/NB/notch controls are currently enabled
for the IC-7300MK2.

**Computer receive filters** provide a SciPy bandpass and an independent manual
audio notch. Set center and full width in audio Hz, then click **Apply audio
filters**. Selecting **Custom** on Radio selects FIL1 and enables the computer
bandpass. Selecting FIL1–FIL3 disables that bandpass. The computer notch can
remain enabled independently.

These filters affect playback, virtual audio outputs, and recordings. Their
available audio is limited by the radio's IF filter. The built-in Data decoder
takes audio before these computer filters and before playback gain.

## Data decoding

The **Data** tab supports **MFSK16**, **MFSK32**, **MFSK64**, and
**Contestia 4-250**, using a bundled native fldigi-derived modem engine.
THOR is deferred.

![Data tab showing demonstration MFSK32 text](docs/screenshot-data.png)

1. Choose **Receiver audio** and tune the radio, normally in USB or USB-D.
   Choose an IF filter wide enough for the digital signal.
2. Select the modem and its **Sweetspot**, the signal's center in received
   audio Hz. The default is 1500 Hz. Changing it leaves RF tuning to the
   Radio tab.
3. Click **Start decoding**. Readable text appears with a decoder-quality
   meter and Open/Closed squelch indicator.
4. Use **Stop decoding** to stop or **Clear RX** to clear the display.
5. To transmit a net check-in or message directly from the **Data** tab,
   enter your **Callsign** (mandatory), select a DATA mode on the radio
   (such as `USB-D`), type your text in the transmit box, optionally tick
   **TxID** to prepend an RSID burst, and click **Transmit** (or **Abort TX**
   to stop immediately). Outgoing messages automatically end with
   `de <CALLSIGN>` and do not require an external virtual TX audio cable.

Decoder squelch starts enabled at threshold 20. Adjust it while decoding
without restarting the modem. Received backspaces are honored and text
history is bounded.

**Auto (RSID)** waits for a supported RSID announcement and selects the modem
and audio center, including extended RSID for MFSK64. If the transmission has
already started without a burst, select its mode and sweetspot manually.

Choose **Audio file** and a local recording to decode a saved transmission.
Decoding finishes automatically at the end of the file and can be cancelled.
PCM WAV works without PyAV. When PyAV is installed, additional formats such
as M4A, MP4, FLAC, OGG, and MP3 are available through its codecs.

The radio's own IF filter, NR, NB, and notch processing happen before audio
reaches the client and can affect decoding. The computer playback filters do
not alter the built-in decoder's input.

## FLAMP messages and files

FLAMP transfers decoded through Data appear on the **FLAMP** tab. Choose a
receive folder and enable **Automatically save completed files**, or use
**Save selected** after a transfer completes.

![FLAMP tab showing complete and partial demonstration transfers](docs/screenshot-flamp.png)

The table shows filename, received/total blocks, missing block numbers,
transfer ID, and status. Valid blocks survive repeated transmissions and Data
decoder restarts. Later blocks fill gaps in the original transfer. Compatible
duplicates are ignored; conflicting metadata or block contents are reported.

**Report / Fill…** loads a standard FLAMP `<MISSING>` report (missing block
numbers, `PREAMBLE` if headers are missing, or `CONFIRMED` when complete)
into the **Data** tab's transmit box using your callsign so you can review
it and click **Transmit**.

**Clear selected transfer** discards its retained blocks. Partial transfers
are held in memory until the application closes. Completed files already saved
to disk remain available.

Plain files, BASE64, BASE128, BASE256, and FLAMP LZMA are supported. The
assembler receives raw modem octets before display conversion and checks frame
CRC, reception size, and decompression limits. Saving preserves existing files
using numbered collision names. After fixing a folder or write error, use
**Save selected** to retry.

## Automation (CAT and HTTP API)

Use **Automation** for Hamlib rigctld and the local HTTP API. Recording
controls are on the **Audio** tab.

<details>
<summary>Automation tab screenshot</summary>

![Hamlib rigctld and local HTTP API controls](docs/screenshot-automation.png)

</details>

### Record received audio (Audio tab)

Choose a folder and **WAV**, **M4A**, or **MP4**, then click **Record**.
WAV uses 16-bit PCM at 48 kHz. M4A/MP4 uses AAC and requires PyAV, which is
included in the locked build dependencies. Recording may start before connecting
and waits for audio. Enabled computer receive filters are included in recordings.

Names include UTC time, frequency, and mode, such as
`icom_20261123T180000Z_7110.000kHz_USB.wav`. A classic WAV file has a 4 GB
limit, roughly 12 hours at this rate. Recordings are written on a bounded
background worker; a storage failure is reported.

### Hamlib rigctld

Enable the CAT server and use **127.0.0.1:4532** from programs on the same
computer. It accepts local loopback connections. For access from another
computer, use an authenticated tunnel.

| Application | Rig-control setup |
|---|---|
| WSJT-X / JTDX / JS8Call | Hamlib NET rigctl, server `127.0.0.1:4532`, CAT PTT; select the appropriate DATA mode |
| fldigi | Hamlib NET rigctl at `127.0.0.1:4532`; Capture uses the receive cable and Playback uses the transmit cable |
| MS-DMT | Hamlib rigctld TCP profile at `127.0.0.1:4532`; `T 1` keys and `T 0` releases PTT |

`PKTUSB`, `PKTLSB`, `PKTAM`, and `PKTFM` select DATA variants.
Plain USB/LSB also select their DATA variants by default; change the
**Plain USB/LSB from rigctl or the API selects USB-D/LSB-D** checkbox if needed.
Client-supplied passband values are ignored and `m` reports the selected
radio filter's width.

```sh
rigctl -m 2 -r 127.0.0.1:4532 F 7110000
rigctl -m 2 -r 127.0.0.1:4532 M PKTUSB 0
rigctl -m 2 -r 127.0.0.1:4532 f m l STRENGTH
```

CAT PTT follows the DATA-mode and audio-source rules above. The existing
recording/control API does not provide PTT.

### HTTP API and console control

Enable the HTTP API for local schedulers and scripts on **127.0.0.1:7373**.
It provides status, frequency/mode changes, and recording controls.
Frequency/mode changes are refused while transmitting or tuning.
Connect to the radio in the window before using these commands.

```sh
python run_icomremote.py ctl status
python run_icomremote.py ctl tune --khz 7110 --mode USB-D
python run_icomremote.py ctl record-start --name "{date}_net" --max-seconds 3600
python run_icomremote.py ctl record-stop
```

See [API reference](docs/API.md) for endpoints, tokens, and command options.

## Logs and troubleshooting

The **Log** tab displays recent entries from the current session.
**Export Log…** saves the full session log, including entries older than
those visible in the tab.

<details>
<summary>Log tab screenshot</summary>

![Current-session log and export button](docs/screenshot-log.png)

</details>

The current log is `icomremote.log`; the previous five runs are kept as
`.1` through `.5`. After restarting following a problem, `icomremote.log.1`
contains the previous session. Debug mode adds protocol diagnostics.

### Settings and state

| Platform | State directory |
|---|---|
| macOS | `~/Library/Application Support/IcomRemoteNext/` |
| Windows | `%APPDATA%\IcomRemoteNext\` |
| Linux | `~/.config/icomremote-next/` |

Logs, `quicktune.txt`, and the modulation restoration record use this directory.
`ICOM_REMOTE_STATE_DIR` overrides it for tests or diagnostics.
GUI preferences use QSettings under the **IcomRemoteNext / Icom Remote Next**
identity, independently of that directory override.

**Remember password** saves the radio password in unencrypted local settings.
The API token is also saved in local settings. Preferences are saved on exit.

### Installation self-check

```sh
python run_icomremote.py --check
```

The self-check reports Qt, PortAudio devices, recording support, the resampler,
protocol modules, and whether the bundled digital decoder can start.
Exit status 0 means required components passed. For packaged apps, use the
console commands shown under installation and inspect the log for results.

### Console connection test

The probe connects without the GUI. Close another client using the radio
before starting the probe.

```sh
python -m icomremote.probe --host 192.168.1.50 -u USER --seconds 20
```

Supply the password through the `ICOM_PASSWORD` environment variable or
the probe's `-p` option. Its optional controls include:

| Option | Purpose |
|---|---|
| `--play "BlackHole 2ch"` | Play receive audio to the named output |
| `--list-devices` | List output devices |
| `--wav rx.wav` | Record received audio |
| `--civ B6` | Force a CI-V address |
| `--debug` | Write protocol diagnostics with login password redaction |
| `--bind-same-ports` | Bind local UDP ports 50001–50003 |
| `--seconds N` | Set connection duration; default 20 seconds |

If the radio cannot be reached, check its network settings, credentials,
address, VPN route, and whether another client holds the session.
If transmit level remains at zero, check input selection, virtual cable
direction, microphone permission, and the radio's LAN MOD level.

## Licensing and credits

The application is GPL-3.0-or-later. The RS-BA1 implementation is based on
[kappanhang](https://github.com/nonoo/kappanhang), whose protocol implementation
is MIT-licensed. Audio and application components also draw on
[KiwiSDR Remote Client](https://github.com/jeffreycentex/kiwisdr-remote-client).

Digital reception uses fldigi-derived native modem sources. Their GPL/LGPL
texts, authors, pinned source files, and provenance are retained in
`third_party/fldigi-core/`. Corresponding source and build entry points are
included in this repository. See [LICENSE](LICENSE),
[third-party notices](THIRD_PARTY_NOTICES.md), and
[port provenance](native/PORT_PROVENANCE.json).

## Development and tests

The test suite uses a simulated radio over real UDP sockets, temporary files,
and generated modem signals. It covers protocol framing, connection recovery,
PTT ownership and release, source restoration, dual audio outputs, filtering,
recording, CAT/API behavior, Data decoding, RSID, FLAMP assembly, and GUI flows.

Build the test-signal library before running native decoder tests:

```sh
python build_decoder.py --test-library
python -m unittest tests.test_digital tests.test_flamp
```

On Windows, add `--cc gcc --cxx g++` in the MSYS2 UCRT64 shell.
For the complete test runner on macOS/Linux:

```sh
QT_QPA_PLATFORM=offscreen ICOM_REMOTE_STATE_DIR=/tmp/icom-test-state \
  python tests/ci_run.py
```

In PowerShell:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
$env:ICOM_REMOTE_STATE_DIR = Join-Path $env:TEMP "icom-test-state"
.venv\Scripts\python.exe tests/ci_run.py
```

GUI tests inject temporary QSettings as well as temporary state directories.
Use the simulated radio for transmit, tuner, power, and menu-write tests.
Live radio tests require explicit authorization for transmission or radio
state changes.

### Build standalone applications

Build on the target operating system. PyInstaller does not cross-compile.

```sh
python build.py
```

The build installs hash-locked dependencies, compiles the native decoder,
packages the app and licenses, runs its self-check, and creates an archive
under `dist/`. For a decoder already built in the current environment:

```sh
python build.py --no-install --no-decoder-build
```

`--console` keeps a console window on Windows for troubleshooting. The optional
`--test-library` decoder build creates a DLL, dylib, or shared library for
test-signal generation; the production app uses its private helper executable.

The [build workflow](.github/workflows/build.yml) tests and packages macOS,
Windows, and Linux. Successful `v*` tag builds attach archives to a GitHub
release. Dependency versions and hashes are pinned in `requirements.lock`.
To update the lock:

```sh
uv pip compile --universal --python-version 3.12 --generate-hashes requirements-build.in -o requirements.lock
```

### Code layout

| Path | Responsibility |
|---|---|
| `icomremote/gui.py` | Tabs, Qt events, user controls |
| `icomremote/themes.py` | Colour themes (palette and stylesheet) |
| `icomremote/service.py` | Shared command ownership and worker lifecycle |
| `icomremote/session.py` | RS-BA1 session, CI-V, PTT, audio fanout and restoration |
| `icomremote/rsba1/` | Control, serial and audio transport |
| `icomremote/rigctld.py`, `api.py`, `ctl.py` | CAT, HTTP API and console client |
| `icomremote/sinks.py`, `txaudio.py`, `receive_dsp.py` | Audio outputs, recording, transmit capture and computer filters |
| `icomremote/digital.py`, `rsid.py`, `audiofile.py` | Native decoder bridge, RSID, file input |
| `icomremote/flamp.py` | Framing, retained transfers and asynchronous saving |
| `native/`, `third_party/fldigi-core/`, `build_decoder.py` | Native entry points, corresponding source, compiler driver |
| `tests/` | Simulated radio and automated checks |
