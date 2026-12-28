"""PySide6 main window (layout and audio/rigctld boxes adapted from kiwisdr-remote)."""

import logging
import os
import shutil
import sys
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QIODevice, QObject, QSaveFile, QSettings, QStandardPaths, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QActionGroup, QColor, QFont, QFontDatabase, QIcon, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSlider, QSpinBox, QStatusBar, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget)

from . import __version__, civ, quicktune, themes
from .digital import DATA_MODES, TX_MODES, validate_callsign
from .flamp import format_fill_request
from .api import DEFAULT_PORT as API_DEFAULT_PORT, ApiServer
from .rigctld import RigctldServer
from .service import ApiError, IcomService, default_record_dir
from .session import ConnectionSpec, NotConnected, PttRefused
from .sinks import (HAVE_PYAV, HAVE_SOUNDDEVICE, PULSE_PREFIX, create_null_sink,
                    guess_virtual_cable, list_output_devices, sounddevice_error)
from .state import BASE_MODES, FILTERS, PROFILES, UI_MODES
from .txaudio import guess_tx_cable, list_input_devices

log = logging.getLogger(__name__)

STEPS_HZ = [10, 100, 500, 1000, 5000, 9000, 10000, 100000]
S_MAX_RAW = 241          # S9+60 dB
SWR_YELLOW = 1.5
SWR_RED = 2.5
THEME_CHOICES = themes.CHOICES


def _system_is_dark(app):
    hints = app.styleHints() if app is not None else None
    if hints is not None and hasattr(hints, "colorScheme"):
        scheme = hints.colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    if app is not None:
        # Our own palette replaces the system's, so remember what it was first.
        if not hasattr(_system_is_dark, "fallback"):
            _system_is_dark.fallback = app.palette().color(QPalette.Window).lightness() < 128
        return _system_is_dark.fallback
    return False


def _set_color_scheme(app, scheme):
    """Tell Qt which scheme the palette is for (Fusion draws checkbox frames and
    other details per scheme). Unknown hands the choice back to the OS."""
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme") and hints.colorScheme() != scheme:
        hints.setColorScheme(scheme)


def _resolve_theme(app, choice):
    """-> theme key; "system" (or an unknown name) follows the OS appearance."""
    if choice in themes.THEMES:
        return choice
    _set_color_scheme(app, Qt.ColorScheme.Unknown)
    return "dark" if _system_is_dark(app) else "light"


def apply_theme(app, dark=None, name=None):
    """Apply a Fusion palette theme. With neither argument, follow the system.

    A named theme (or dark=True/False) fixes Qt's colour scheme to match it;
    following the system leaves the scheme to the OS so later changes arrive.
    Returns the Theme applied, so the window can build its stylesheet from it."""
    if name is None and dark is not None:
        name = "dark" if dark else "light"
    following = name not in themes.THEMES
    theme = themes.THEMES[_resolve_theme(app, name or "system")]
    if not following:
        _set_color_scheme(app, Qt.ColorScheme.Dark if theme.dark else Qt.ColorScheme.Light)
    app.setStyle("Fusion")
    app.setPalette(themes.palette(theme))
    return theme


apply_light_theme = apply_theme


class _Bridge(QObject):
    """Carries events from the session and rigctld threads to the GUI thread."""
    event = Signal(str, object)


class MainWindow(QMainWindow):
    def __init__(self, settings=None, quicktune_path=None, log_path=None):
        super().__init__()
        app = QApplication.instance()
        self.setWindowIcon(QIcon(str(Path(__file__).with_name("assets") / "radio.svg")))
        self.setWindowTitle("Icom Remote %s" % __version__)
        self.settings = settings if settings is not None else QSettings("IcomRemoteNext", "Icom Remote Next")
        self._theme_choice = str(self.settings.value("theme", "system"))
        if self._theme_choice not in THEME_CHOICES:
            self._theme_choice = "system"
        self._apply_system_theme(app)
        if app is not None and hasattr(app.styleHints(), "colorSchemeChanged"):
            app.styleHints().colorSchemeChanged.connect(lambda *_: self._apply_system_theme(app))
        self._last_connection_error = None
        self._connection_cancelled = False
        self._connection_visual_state = None
        self.bridge = _Bridge()
        self.bridge.event.connect(self._on_event, Qt.QueuedConnection)
        self.service = IcomService(on_event=self.bridge.event.emit)
        self.radio = self.service.radio
        self.rigctld = None
        self.api = None
        self.quicktune_path = quicktune_path or self.settings.value("quicktune_path", quicktune.default_path())
        self.log_path = Path(log_path) if log_path else None
        self._log_stamp = None
        self._quicktune_stamp = ()          # (mtime, size) of the file last read; None = no file
        self._editing_freq = False
        self._rec_started = None
        self._space_owner = object()     # identifies space-bar keying to the session
        self._space_down = False
        self._data_active = False
        self._data_tx_active = False
        self._data_detected_mode = None
        self._data_session = 0
        self._flamp_transfers = []
        self._on_air = False             # radio transmitting or tuning: Po/SWR readout is live
        self._po = self._swr = None

        self._build_menus()

        central = QWidget()
        root = QVBoxLayout(central)
        header = QHBoxLayout()
        title = QLabel("Icom Remote")
        font = QFont(title.font())
        font.setPointSize(font.pointSize() + 3)
        font.setBold(True)
        title.setFont(font)
        header.addWidget(title)
        header.addStretch(1)
        self.state_badge = QLabel("DISCONNECTED")
        self.state_badge.setAccessibleName("Radio connection state")
        self.state_badge.setAlignment(Qt.AlignCenter)
        self.state_badge.setMinimumWidth(150)
        header.addWidget(self.state_badge)
        root.addLayout(header)
        self.connection_error = QLabel(wordWrap=True)
        self.connection_error.setAccessibleName("Connection failure details")
        self.connection_error.setTextFormat(Qt.PlainText)
        self.connection_error.setStyleSheet("background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; border-radius: 5px; padding: 7px;")
        self.connection_error.hide()
        root.addWidget(self.connection_error)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        radio_box = self._build_radio_box()
        tune_box = self._build_tune_box()
        tx_box = self._build_tx_box()
        quick_box = self._build_quicktune_box()
        for title, boxes in (
            ("Radio", (radio_box, tune_box, quick_box, tx_box)),
            ("Audio", (self._build_audio_box(), self.tx_audio_box, self._build_record_box())),
            ("DSP", (self._build_dsp_box(), self._build_receive_filter_box())),
            ("Automation", (self._build_rigctl_box(), self._build_api_box())),
            ("Data", (self._build_data_tab(),)),
            ("FLAMP", (self._build_flamp_tab(),)),
            ("Log", (self._build_log_box(),)),
        ):
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.setSpacing(5)
            for box in boxes:
                layout.addWidget(box)
            if title not in ("Data", "FLAMP", "Log"):
                layout.addStretch(1)
            self.tabs.addTab(page, title)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.resize(740, 740)
        self.setMinimumSize(560, 460)
        self.setCentralWidget(central)
        bar = QStatusBar()
        self.info_label = QLabel("Ready · Enter a radio address and connect")
        self.info_label.setObjectName("subtleText")       # colour follows the theme
        bar.addPermanentWidget(self.info_label, 1)
        self.setStatusBar(bar)

        self._load_settings()
        for name, control in self.receive_filter_inputs.items():
            control.setValue(self.settings.value("audio_filter_" + name, control.value(), type=int))
        self.audio_notch_enabled.setChecked(self.settings.value("audio_filter_notch", False, type=bool))
        self._apply_receive_filters(custom=False)
        self._refresh_connection_state()
        self._check_quicktune()
        self._set_controls_enabled(False)
        self._timer = QTimer(self, interval=500, timeout=self._tick)
        self._timer.start()

        if not HAVE_SOUNDDEVICE:
            self.monitor_enable.setEnabled(False)
            self.audio_enable.setEnabled(False)
            self.audio_enable.setToolTip("PortAudio not available: %s" % sounddevice_error())
        if self.rig_enable.isChecked():
            self._toggle_rigctld(True)
        if self.api_enable.isChecked():
            self._toggle_api(True)
        QApplication.instance().installEventFilter(self)

    def _apply_system_theme(self, app):
        """Apply the chosen theme; "system" follows the OS, also when it changes later."""
        if app is None:
            return
        if getattr(self, "_applying_theme", False):
            return                       # our own colour-scheme change echoing back
        self._applying_theme = True
        try:
            theme = apply_theme(app, name=getattr(self, "_theme_choice", "system"))
            self.setStyleSheet(themes.stylesheet(theme))
        finally:
            self._applying_theme = False

    def _theme_changed(self, choice):
        self._theme_choice = choice if choice in THEME_CHOICES else "system"
        self.settings.setValue("theme", self._theme_choice)
        self._apply_system_theme(QApplication.instance())

    # ================================================================== layout
    def _build_menus(self):
        bar = self.menuBar()
        file_menu = bar.addMenu("&File")
        self.exit_action = file_menu.addAction("E&xit")
        self.exit_action.triggered.connect(self.close)
        presets_menu = bar.addMenu("&Presets")
        self.edit_presets_action = presets_menu.addAction("&Edit presets…")
        self.edit_presets_action.triggered.connect(self._edit_presets)
        self.import_presets_action = presets_menu.addAction("&Import presets…")
        self.import_presets_action.triggered.connect(self._import_frequencies)
        self.export_presets_action = presets_menu.addAction("E&xport presets…")
        self.export_presets_action.triggered.connect(self._export_presets)
        theme_menu = bar.addMenu("&Theme")
        self.theme_action_group = QActionGroup(self)
        self.theme_action_group.setExclusive(True)
        self.theme_actions = {}
        for key, label in (("system", "System"),) + tuple((k, t.label) for k, t in themes.THEMES.items()):
            act = theme_menu.addAction(label)
            act.setCheckable(True)
            act.setData(key)
            act.setChecked(key == self._theme_choice)
            act.triggered.connect(lambda _=False, k=key: self._theme_changed(k))
            self.theme_action_group.addAction(act)
            self.theme_actions[key] = act

    def _build_data_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.data_mode = QComboBox()
        self.data_mode.addItems(list(DATA_MODES))
        self.data_mode.setAccessibleName("Digital mode")
        mode_label = QLabel("Mode")
        mode_label.setBuddy(self.data_mode)
        controls.addWidget(mode_label)
        controls.addWidget(self.data_mode)
        self.data_sweetspot = QDoubleSpinBox(decimals=1, singleStep=25, suffix=" Hz")
        self.data_sweetspot.setKeyboardTracking(False)
        self.data_sweetspot.setAccessibleName("Digital signal audio center")
        sweetspot_label = QLabel("Sweetspot")
        sweetspot_label.setBuddy(self.data_sweetspot)
        controls.addWidget(sweetspot_label)
        controls.addWidget(self.data_sweetspot)
        self.data_callsign = QLineEdit(placeholderText="Required for TX")
        self.data_callsign.setMaximumWidth(110)
        self.data_callsign.setAccessibleName("Station callsign")
        self.data_callsign.setToolTip("Mandatory for digital transmit (appended as 'de CALLSIGN' and used in FLAMP fill requests)")
        call_label = QLabel("Callsign")
        call_label.setBuddy(self.data_callsign)
        controls.addWidget(call_label)
        controls.addWidget(self.data_callsign)
        self.data_start = QPushButton("Start decoding")
        self.data_start.clicked.connect(self._toggle_data)
        controls.addWidget(self.data_start)
        controls.addStretch()
        layout.addLayout(controls)
        source_row = QHBoxLayout()
        self.data_source = QComboBox()
        self.data_source.addItems(["Receiver audio", "Audio file"])
        self.data_source.setAccessibleName("Decoder audio source")
        self.data_file = QLineEdit(readOnly=True, placeholderText="Choose an audio recording…")
        self.data_file.setAccessibleName("Audio recording path")
        self.data_choose_file = QPushButton("Choose…")
        self.data_choose_file.clicked.connect(self._choose_data_file)
        source_row.addWidget(self.data_source)
        source_row.addWidget(self.data_file, 1)
        source_row.addWidget(self.data_choose_file)
        layout.addLayout(source_row)
        squelch_row = QHBoxLayout()
        self.data_squelch = QCheckBox("Squelch", checked=True)
        self.data_threshold = QSpinBox(minimum=0, maximum=100, value=20)
        self.data_threshold.setKeyboardTracking(False)
        self.data_threshold.setAccessibleName("Decoder squelch threshold")
        squelch_row.addWidget(self.data_squelch)
        squelch_row.addWidget(self.data_threshold)
        squelch_row.addWidget(QLabel("Quality"))
        self.data_quality = QProgressBar(minimum=0, maximum=100, value=0)
        self.data_quality.setToolTip("Decoder quality, 0–100. Squelch suppresses text below the threshold.")
        squelch_row.addWidget(self.data_quality, 1)
        self.data_gate = QLabel("Closed")
        squelch_row.addWidget(self.data_gate)
        layout.addLayout(squelch_row)
        hint = QLabel("Tune the radio on Radio, normally in USB or USB-D. Sweetspot is the "
                      "signal's audio center in Hz. Auto needs an RSID announcement. The decoder "
                      "receives audio before computer filters; radio NR, NB and notch can still affect it.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.data_status = QLabel("Decoding stopped")
        self.data_status.setWordWrap(True)
        layout.addWidget(self.data_status)
        self.data_text = QPlainTextEdit(readOnly=True, maximumBlockCount=2000)
        self.data_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.data_text.setAccessibleName("Decoded digital text")
        self.data_text.setPlaceholderText("Decoded text will appear here.")
        layout.addWidget(self.data_text, 3)
        self.data_tx_text = QPlainTextEdit()
        self.data_tx_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.data_tx_text.setAccessibleName("Digital text to transmit")
        self.data_tx_text.setPlaceholderText("Type check-in or fill request… (ends with 'de CALLSIGN')")
        self.data_tx_text.setMaximumHeight(90)
        layout.addWidget(self.data_tx_text, 1)
        tx_row = QHBoxLayout()
        self.data_txid = QCheckBox("TxID")
        self.data_txid.setToolTip("Send an RSID mode announcement before transmitting")
        tx_row.addWidget(self.data_txid)
        self.data_tx_send = QPushButton("Transmit")
        self.data_tx_send.setEnabled(False)
        self.data_tx_send.clicked.connect(self._send_data_tx)
        tx_row.addWidget(self.data_tx_send)
        self.data_tx_abort = QPushButton("Abort TX")
        self.data_tx_abort.setEnabled(False)
        self.data_tx_abort.clicked.connect(self._abort_data_tx)
        tx_row.addWidget(self.data_tx_abort)
        tx_row.addStretch(1)
        clear = QPushButton("Clear RX")
        clear.clicked.connect(self.data_text.clear)
        tx_row.addWidget(clear)
        layout.addLayout(tx_row)
        self.data_mode.currentTextChanged.connect(self._data_mode_changed)
        self.data_source.currentIndexChanged.connect(self._data_source_changed)
        self.data_squelch.toggled.connect(self._data_squelch_changed)
        self.data_threshold.valueChanged.connect(self._data_squelch_changed)
        self.data_callsign.editingFinished.connect(self._normalize_callsign)
        self.data_callsign.textChanged.connect(self._update_data_tx_controls)
        self.data_tx_text.textChanged.connect(self._update_data_tx_controls)
        self._data_mode_changed()
        self._data_source_changed()
        self._update_data_tx_controls()
        return page

    def _normalize_callsign(self):
        text = self.data_callsign.text().strip().upper()
        if text != self.data_callsign.text():
            self.data_callsign.setText(text)

    def _effective_data_tx_mode(self):
        mode = self.data_mode.currentText()
        if mode in TX_MODES:
            return mode, self.data_sweetspot.value()
        if mode == "Auto (RSID)" and self._data_detected_mode in TX_MODES:
            return self._data_detected_mode, self.data_sweetspot.value()
        return None, None

    def _data_tx_block_reason(self):
        if self._data_tx_active:
            return "Digital transmit is already active"
        if not self.radio.connected or self.radio.power != "on":
            return "Connect to a powered-on radio to transmit"
        if not self.radio.rig.data:
            return "Switch radio to a DATA mode (e.g. USB-D) to transmit"
        if self.radio.ptt or self.radio.tx or self.radio.low_tuning:
            return "Radio is currently transmitting"
        mode, _ = self._effective_data_tx_mode()
        if mode is None:
            return "Select a mode (or wait for an RSID detection) to transmit"
        try:
            validate_callsign(self.data_callsign.text())
        except ValueError as error:
            return str(error)
        if not self.data_tx_text.toPlainText().strip():
            return "Enter text to transmit"
        return None

    def _update_data_tx_controls(self, *_):
        reason = self._data_tx_block_reason()
        self.data_tx_send.setEnabled(reason is None)
        self.data_tx_send.setToolTip(reason or "Encode and transmit in DATA mode")
        self.data_tx_abort.setEnabled(self._data_tx_active)

    def _send_data_tx(self):
        self._normalize_callsign()
        mode, center = self._effective_data_tx_mode()
        if mode is None:
            self.data_status.setText("Select a mode (or wait for an RSID detection) to transmit")
            return
        try:
            result = self.service.transmit_data(
                mode, center, self.data_tx_text.toPlainText(),
                self.data_callsign.text(), txid=self.data_txid.isChecked())
        except (ValueError, RuntimeError, PttRefused, NotConnected, OSError) as error:
            self.data_status.setText(str(error))
            return
        self._append_data_text("\n--- TX (%s) ---\n%s" % (result["label"], result["message"]))
        self.data_tx_text.clear()

    def _abort_data_tx(self):
        self.service.abort_data_tx()

    def _data_mode_changed(self, *_):
        half = DATA_MODES[self.data_mode.currentText()] / 2
        self.data_sweetspot.setRange(half + 1, 3000 - half - 1)
        self.data_sweetspot.setEnabled(not self._data_active and self.data_mode.currentText() != "Auto (RSID)")
        self._update_data_tx_controls()

    def _data_source_changed(self, *_):
        file_input = self.data_source.currentIndex() == 1
        self.data_file.setEnabled(file_input and not self._data_active)
        self.data_choose_file.setEnabled(file_input and not self._data_active)

    def _choose_data_file(self):
        start = self.data_file.text() or self.rec_dir.text()
        if sys.platform == "darwin":
            # macOS NSOpenPanel greys out files when a filter includes unregistered UTTypes like .ogg.
            filt = "All files (*);;Audio recordings (*.wav *.m4a *.mp4 *.mp3)"
        else:
            filt = "Audio recordings (*.wav *.m4a *.mp4 *.flac *.ogg *.mp3);;All files (*)"
        filename, _ = QFileDialog.getOpenFileName(
            self, "Choose audio to decode", start, filt)
        if filename:
            self.data_file.setText(filename)

    def _data_squelch_changed(self, *_):
        self.data_threshold.setEnabled(self.data_squelch.isChecked())
        self.data_gate.setText("Open" if not self.data_squelch.isChecked()
                              or self.data_quality.value() >= self.data_threshold.value() else "Closed")
        self.service.set_data_squelch(self.data_squelch.isChecked(), self.data_threshold.value())

    def _toggle_data(self):
        try:
            if self._data_active:
                self.service.stop_data()
            else:
                self.service.start_data(
                    self.data_mode.currentText(), self.data_sweetspot.value(),
                    squelch=self.data_squelch.isChecked(), threshold=self.data_threshold.value(),
                    source=self.data_file.text() if self.data_source.currentIndex() == 1 else None)
        except (ValueError, RuntimeError, OSError) as error:
            self.data_status.setText(str(error))

    def _append_data_text(self, text):
        cursor = self.data_text.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        for part in text.split("\b")[:-1]:
            cursor.insertText(part)
            cursor.deletePreviousChar()
        cursor.insertText(text.rsplit("\b", 1)[-1])
        # A transmission may contain no newline for hours.
        excess = self.data_text.document().characterCount() - 200000
        if excess > 0:
            cursor.setPosition(0)
            cursor.setPosition(excess, cursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        self.data_text.moveCursor(cursor.MoveOperation.End)

    def _build_flamp_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        hint = QLabel("Files received through Data appear here. Valid blocks are retained across "
                      "repeats while the app is open, so later transmissions can fill missing blocks.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        folder_row = QHBoxLayout()
        self.flamp_directory = QLineEdit()
        self.flamp_directory.setAccessibleName("FLAMP receive folder")
        self.flamp_directory.editingFinished.connect(self._configure_flamp)
        choose = QPushButton("Choose folder…")
        choose.clicked.connect(self._choose_flamp_folder)
        folder_row.addWidget(self.flamp_directory, 1)
        folder_row.addWidget(choose)
        layout.addLayout(folder_row)
        self.flamp_auto_save = QCheckBox("Automatically save completed files", checked=True)
        self.flamp_auto_save.toggled.connect(self._configure_flamp)
        layout.addWidget(self.flamp_auto_save)
        self.flamp_table = QTableWidget(0, 5)
        self.flamp_table.setHorizontalHeaderLabels(["File", "Blocks", "Missing", "Status", "ID"])
        self.flamp_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.flamp_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.flamp_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.flamp_table.verticalHeader().hide()
        self.flamp_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.flamp_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.flamp_table.itemSelectionChanged.connect(self._flamp_selection_changed)
        layout.addWidget(self.flamp_table, 1)
        self.flamp_details = QLabel("No FLAMP transfers received")
        self.flamp_details.setTextFormat(Qt.PlainText)
        self.flamp_details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.flamp_details.setWordWrap(True)
        layout.addWidget(self.flamp_details)
        self.flamp_status = QLabel("")
        self.flamp_status.setTextFormat(Qt.PlainText)
        self.flamp_status.setWordWrap(True)
        layout.addWidget(self.flamp_status)
        row = QHBoxLayout()
        self.flamp_save = QPushButton("Save selected")
        self.flamp_save.setEnabled(False)
        self.flamp_save.clicked.connect(self._save_flamp)
        self.flamp_clear = QPushButton("Clear selected transfer")
        self.flamp_clear.setEnabled(False)
        self.flamp_clear.clicked.connect(self._clear_flamp)
        self.flamp_fill_request = QPushButton("Report / Fill…")
        self.flamp_fill_request.setEnabled(False)
        self.flamp_fill_request.setToolTip("Load a FLAMP report (missing blocks, PREAMBLE, or CONFIRMED) into the Data transmit box")
        self.flamp_fill_request.clicked.connect(self._prepare_flamp_fill_request)
        row.addWidget(self.flamp_save)
        row.addWidget(self.flamp_clear)
        row.addWidget(self.flamp_fill_request)
        row.addStretch()
        layout.addLayout(row)
        return page

    def _configure_flamp(self, *_):
        try:
            self.service.configure_flamp(self.flamp_directory.text(), self.flamp_auto_save.isChecked())
            return True
        except (ValueError, RuntimeError) as error:
            self.flamp_status.setText(str(error))
            return False

    def _choose_flamp_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "FLAMP receive folder", self.flamp_directory.text())
        if folder:
            self.flamp_directory.setText(folder)
            self._configure_flamp()

    def _selected_flamp(self):
        row = self.flamp_table.currentRow()
        return self._flamp_transfers[row] if 0 <= row < len(self._flamp_transfers) else None

    def _flamp_selection_changed(self):
        transfer = self._selected_flamp()
        self.flamp_save.setEnabled(bool(transfer and transfer["ready"]))
        self.flamp_clear.setEnabled(transfer is not None)
        self.flamp_fill_request.setEnabled(transfer is not None)
        if transfer:
            detail = "%s · %s" % (transfer["filename"], transfer["status"])
            if transfer["sender"]:
                detail += "\nFrom " + transfer["sender"]
            if transfer["missing"]:
                detail += "\nMissing blocks: " + transfer["missing"]
            if transfer["path"]:
                detail += "\n" + transfer["path"]
            self.flamp_details.setText(detail)
        else:
            self.flamp_details.setText("No FLAMP transfer selected")

    def _show_flamp_transfers(self, transfers):
        previous = self._selected_flamp()
        identifier = previous["id"] if previous else None
        self._flamp_transfers = transfers
        self.flamp_table.blockSignals(True)
        self.flamp_table.setRowCount(len(transfers))
        for row, transfer in enumerate(transfers):
            total = "?" if transfer["total"] is None else str(transfer["total"])
            values = [transfer["filename"], "%d / %s" % (transfer["received"], total),
                      transfer["missing"], transfer["status"], transfer["id"]]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.flamp_table.setItem(row, column, item)
            if transfer["id"] == identifier:
                self.flamp_table.selectRow(row)
        if transfers and self.flamp_table.currentRow() < 0:
            self.flamp_table.selectRow(0)
        self.flamp_table.blockSignals(False)
        self._flamp_selection_changed()

    def _save_flamp(self):
        transfer = self._selected_flamp()
        if transfer and self._configure_flamp():
            self.service.save_flamp(transfer["id"])

    def _clear_flamp(self):
        transfer = self._selected_flamp()
        if transfer:
            self.service.clear_flamp(transfer["id"])

    def _prepare_flamp_fill_request(self):
        transfer = self._selected_flamp()
        if not transfer:
            return
        self._normalize_callsign()
        try:
            text = format_fill_request(transfer, self.data_callsign.text())
        except ValueError as error:
            self.flamp_status.setText(str(error))
            if "callsign" in str(error).lower():
                self._select_tab("Data")
                self.data_callsign.setFocus()
            return
        self.data_tx_text.setPlainText(text)
        self.data_status.setText("FLAMP report loaded — review and click Transmit")
        self._select_tab("Data")
        self._update_data_tx_controls()

    def _select_tab(self, title):
        for index in range(self.tabs.count()):
            if self.tabs.tabText(index) == title:
                self.tabs.setCurrentIndex(index)
                return

    def _build_receive_filter_box(self):
        box = QGroupBox("Computer receive audio filters")
        layout = QGridLayout(box)
        text = QLabel("Custom selects radio FIL1, then filters its received audio on this computer. "
                      "Filters apply to playback, virtual cables, and recordings.")
        text.setWordWrap(True)
        layout.addWidget(text, 0, 0, 1, 3)
        layout.addWidget(QLabel("Filter"), 1, 0)
        layout.addWidget(QLabel("Center (Hz)"), 1, 1)
        layout.addWidget(QLabel("Width (Hz)"), 1, 2)
        self.receive_filter_inputs = {}
        for row, (key, label, center, width) in enumerate((
                ("bandpass", "Custom bandpass", 1500, 2400),
                ("notch", "Manual audio notch", 1000, 50)), 2):
            layout.addWidget(QLabel(label), row, 0)
            for column, (part, default) in enumerate((("center", center), ("width", width)), 1):
                name = key + "_" + part
                control = QSpinBox(minimum=1, maximum=23999, value=default)
                control.setAccessibleName(label + " " + part)
                self.receive_filter_inputs[name] = control
                layout.addWidget(control, row, column)
        self.audio_notch_enabled = QCheckBox("Enable manual audio notch")
        layout.addWidget(self.audio_notch_enabled, 4, 0, 1, 2)
        apply = QPushButton("Apply audio filters")
        apply.clicked.connect(lambda: self._apply_receive_filters())
        layout.addWidget(apply, 4, 2)
        self.receive_filter_status = QLabel("Custom bandpass is selected on the Radio tab.")
        self.receive_filter_status.setWordWrap(True)
        layout.addWidget(self.receive_filter_status, 5, 0, 1, 3)
        return box

    def _apply_receive_filters(self, custom=None):
        if custom is None:
            custom = self.radio.receive_dsp.custom
        values = {name: control.value() for name, control in self.receive_filter_inputs.items()}
        try:
            self.service.configure_receive_dsp(
                custom=custom, center=values["bandpass_center"], width=values["bandpass_width"],
                notch=self.audio_notch_enabled.isChecked(),
                notch_center=values["notch_center"], notch_width=values["notch_width"])
        except (NotConnected, PttRefused, ValueError, RuntimeError) as exc:
            self.receive_filter_status.setText(str(exc))
            self.statusBar().showMessage(str(exc), 6000)
            self._show_rig(self.radio.rig)
            return
        for name, value in values.items():
            self.settings.setValue("audio_filter_" + name, value)
        self.settings.setValue("audio_filter_notch", self.audio_notch_enabled.isChecked())
        self.receive_filter_status.setText("Audio filters applied. Bandpass " + ("on." if custom else "off."))
        self._show_rig(self.radio.rig)

    def _build_log_box(self):
        self.log_box = QGroupBox("Current session")
        layout = QVBoxLayout(self.log_box)
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log_view.setAccessibleName("Application log")
        layout.addWidget(self.log_view, 1)
        row = QHBoxLayout()
        self.log_status = QLabel("The log is unavailable.")
        row.addWidget(self.log_status, 1)
        self.log_export_btn = QPushButton("Export Log…")
        self.log_export_btn.setEnabled(False)
        self.log_export_btn.clicked.connect(self._export_log)
        row.addWidget(self.log_export_btn)
        layout.addLayout(row)
        return self.log_box

    def _refresh_log(self):
        if self.log_path is None:
            return
        try:
            stat = self.log_path.stat()
            stamp = stat.st_ino, stat.st_mtime_ns, stat.st_size
            if stamp == self._log_stamp:
                return
            # Keep the viewer responsive even with verbose packet logging.
            offset = max(0, stat.st_size - 256 * 1024)
            with self.log_path.open("rb") as source:
                source.seek(offset)
                data = source.read(256 * 1024)
            if offset:
                _, _, data = data.partition(b"\n")
        except OSError:
            self._log_stamp = None
            self.log_status.setText("The log is unavailable.")
            self.log_view.clear()
            self.log_export_btn.setEnabled(False)
            return

        scroll = self.log_view.verticalScrollBar()
        previous = scroll.value()
        at_end = previous == scroll.maximum()
        self.log_view.setPlainText(data.decode("utf-8", errors="replace"))
        scroll.setValue(scroll.maximum() if at_end else previous)
        self.log_status.setText("Showing the latest entries. Export includes the full log."
                                if offset else "Updates while this tab is open.")
        self.log_export_btn.setEnabled(True)
        self._log_stamp = stamp

    def _export_log(self):
        if self.log_path is None:
            return
        name, _ = QFileDialog.getSaveFileName(
            self, "Export Log", "icomremote-export.log", "Log files (*.log);;All files (*)")
        if not name:
            return
        destination = QSaveFile(name)
        try:
            path = Path(name)
            if path.exists() and path.samefile(self.log_path):
                raise OSError("Choose a different file from the active log.")
            with self.log_path.open("rb") as source:
                if not destination.open(QIODevice.WriteOnly):
                    raise OSError(destination.errorString())
                remaining = os.fstat(source.fileno()).st_size
                while remaining:
                    data = source.read(min(remaining, 64 * 1024))
                    if not data:
                        raise OSError("The source log changed during export.")
                    if destination.write(data) != len(data):
                        raise OSError(destination.errorString())
                    remaining -= len(data)
                if not destination.commit():
                    raise OSError(destination.errorString())
        except OSError as exc:
            destination.cancelWriting()
            QMessageBox.warning(self, "Export Log", str(exc))
            return
        self.statusBar().showMessage("Log exported to %s" % name, 5000)

    def _build_dsp_box(self):
        box = QGroupBox("Receive DSP")
        layout = QGridLayout(box)
        self.dsp_status = QLabel("Connect to an IC-7300MK2 to use receive DSP.")
        self.dsp_status.setWordWrap(True)
        layout.addWidget(self.dsp_status, 0, 0, 1, 3)
        self.dsp_widgets = {}
        self.dsp_values = {}
        self.dsp_timers = {}
        for row, (key, label) in enumerate((
                ("nr", "Noise Reduction"), ("nb", "Noise Blanker")), start=1):
            toggle = QCheckBox(label)
            toggle.clicked.connect(lambda value, name=key: self._set_dsp(name, int(value)))
            self.dsp_widgets[key] = toggle
            layout.addWidget(toggle, row, 0)
            maximum = 15 if key == "nr" else 100
            self._add_dsp_slider(layout, row, key + "_level", maximum, label + " level")
        self.dsp_notch = QComboBox()
        self.dsp_notch.activated.connect(
            lambda _: self._set_dsp("notch", self.dsp_notch.currentData()))
        layout.addWidget(QLabel("Notch"), 3, 0)
        layout.addWidget(self.dsp_notch, 3, 1)
        layout.addWidget(QLabel("Notch position"), 4, 0)
        self._add_dsp_slider(layout, 4, "position", 255, "Notch position")
        self.dsp_widgets["position"].setToolTip(
            "Position in the receive passband. 128 is the midpoint.")
        width = QComboBox()
        width.addItems(("Wide", "Mid", "Narrow"))
        width.activated.connect(lambda value: self._set_dsp("width", value))
        self.dsp_widgets["width"] = width
        layout.addWidget(QLabel("Notch width"), 5, 0)
        layout.addWidget(width, 5, 1)
        layout.setColumnStretch(1, 1)
        self._dsp_state = {}
        self._show_dsp()
        return box

    def _add_dsp_slider(self, layout, row, name, maximum, label):
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, maximum)
        slider.setAccessibleName(label)
        timer = QTimer(slider, singleShot=True, interval=250)
        slider.valueChanged.connect(lambda _: None if slider.isSliderDown() else timer.start())
        self.dsp_timers[name] = timer
        def apply_level():
            value = slider.value()
            if name == "nr_level":
                value = value * 16 + 8       # verified IC-7300MK2 NR steps 0–15
            elif name == "nb_level":
                value = round(value * 255 / 100)
            self._set_dsp(name, value)
        timer.timeout.connect(apply_level)
        slider.sliderPressed.connect(timer.stop)
        slider.sliderReleased.connect(timer.start)
        self.dsp_widgets[name] = slider
        self.dsp_values[name] = QLabel("—")
        layout.addWidget(slider, row, 1)
        layout.addWidget(self.dsp_values[name], row, 2)

    def _set_dsp(self, name, value):
        self._control(self.service.set_dsp, name, value)
        self._show_dsp()

    def _show_dsp(self):
        ready = self.radio.dsp_ready
        fields = civ.dsp_fields(self.radio.rig.mode)
        state = self._dsp_state
        if not self.radio.connected:
            message = "Connect to an IC-7300MK2 to use receive DSP."
        elif not self.radio.dsp_supported:
            message = "Receive DSP is unavailable for this radio."
        elif not ready:
            message = "Receive DSP controls are available while receiving."
        elif not fields:
            message = "Receive DSP is unavailable in this mode."
        elif not state:
            message = "Waiting for the radio's receive DSP settings…"
        else:
            message = "Settings shown are read back from the radio."
        self.dsp_status.setText(message)

        notch_choices = [("Off", "off")]
        for label, name in (("Auto", "auto_notch"), ("Manual", "manual_notch")):
            if name in fields:
                notch_choices.append((label, name))
        if [self.dsp_notch.itemData(i) for i in range(self.dsp_notch.count())] != [
                name for _, name in notch_choices]:
            self.dsp_notch.clear()
            for label, name in notch_choices:
                self.dsp_notch.addItem(label, name)
        notch_known = len(notch_choices) > 1 and all(name in state for _, name in notch_choices[1:])
        selected = next((name for _, name in notch_choices[1:] if state.get(name)), "off")
        self.dsp_notch.setCurrentIndex(self.dsp_notch.findData(selected) if notch_known else -1)
        self.dsp_notch.setEnabled(ready and notch_known)
        for name, widget in self.dsp_widgets.items():
            value = state.get(name) if name in fields else None
            manual_only = name in ("position", "width")
            widget.setEnabled(ready and value is not None and (not manual_only or selected == "manual_notch"))
            widget.blockSignals(True)
            if isinstance(widget, QCheckBox):
                widget.setChecked(bool(value))
            elif isinstance(widget, QComboBox):
                widget.setCurrentIndex(value if value is not None else -1)
            elif not widget.isSliderDown() and not self.dsp_timers[name].isActive():
                shown = value or 0
                suffix = ""
                if name == "nr_level":
                    shown //= 16
                elif name == "nb_level":
                    shown = round(shown * 100 / 255)
                    suffix = "%"
                else:
                    suffix = " / 255"
                widget.setValue(shown)
                self.dsp_values[name].setText(f"{shown}{suffix}" if value is not None else "—")
            widget.blockSignals(False)

    def _build_radio_box(self):
        box = QGroupBox("Radio")
        g = QGridLayout(box)
        self.host = QLineEdit(placeholderText="IP address or host name, e.g. 192.168.1.50")
        self.host.returnPressed.connect(self._connect_clicked)
        self.user = QLineEdit(placeholderText="network user name set in the radio")
        self.password = QLineEdit(echoMode=QLineEdit.Password)
        self.password.returnPressed.connect(self._connect_clicked)
        self.remember_pw = QCheckBox("Remember password")
        self.remember_pw.setToolTip("Stored unencrypted in this computer's settings for the app")
        self.profile = QComboBox()
        for label, addr in PROFILES.items():
            self.profile.addItem(label, addr)
        self.profile.setToolTip("CI-V address. Auto uses the address the radio reports.")
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setObjectName("connectAction")
        self.connect_btn.clicked.connect(self._connect_clicked)
        self.smeter = QProgressBar(minimum=0, maximum=S_MAX_RAW, textVisible=True)
        self.smeter.setFormat("—")
        self.smeter.setValue(0)
        self.po_meter = QProgressBar(minimum=0, maximum=100, textVisible=True)
        self.po_meter.setFormat("Output —")
        self.po_meter.setValue(0)
        self.swr_meter = QProgressBar(minimum=10, maximum=60, textVisible=True)
        self.swr_meter.setFormat("SWR —")
        self.swr_meter.setValue(10)

        g.addWidget(QLabel("Address"), 0, 0)
        g.addWidget(self.host, 0, 1, 1, 2)
        g.addWidget(self.connect_btn, 0, 3)
        g.addWidget(QLabel("User"), 1, 0)
        g.addWidget(self.user, 1, 1)
        g.addWidget(QLabel("Radio"), 1, 2)
        g.addWidget(self.profile, 1, 3)
        g.addWidget(QLabel("Password"), 2, 0)
        g.addWidget(self.password, 2, 1)
        g.addWidget(self.remember_pw, 2, 2, 1, 2)
        g.addWidget(QLabel("Signal"), 3, 0)
        g.addWidget(self.smeter, 3, 1, 1, 3)
        meters = QHBoxLayout()
        meters.addWidget(self.po_meter, 1)
        meters.addWidget(self.swr_meter, 1)
        g.addWidget(QLabel("TX Meters"), 4, 0)
        g.addLayout(meters, 4, 1, 1, 3)
        g.setColumnStretch(1, 1)
        return box

    def _build_tune_box(self):
        box = QGroupBox("Tuning")
        v = QVBoxLayout(box)

        row = QHBoxLayout()
        self.freq = QDoubleSpinBox()
        self.freq.setDecimals(3)
        self.freq.setRange(30.0, 470000.0)
        self.freq.setSuffix(" kHz")
        self.freq.setKeyboardTracking(False)          # commit on Enter / arrows / wheel only
        self.freq.setAccelerated(True)
        self.freq.setButtonSymbols(QAbstractSpinBox.NoButtons)
        f = QFont(self.freq.font())
        f.setPointSize(f.pointSize() + 8)
        f.setBold(True)
        self.freq.setFont(f)
        self.freq.setMinimumWidth(220)
        self.freq.valueChanged.connect(self._freq_edited)
        self.freq.findChild(QLineEdit).textEdited.connect(self._freq_typing)
        self.freq.editingFinished.connect(self._freq_done)
        btn_font = QFont(self.freq.font())
        btn_font.setPointSize(btn_font.pointSize())
        btn_font.setBold(True)
        self.tune_down_btn = QPushButton("−")
        self.tune_down_btn.setFont(btn_font)
        self.tune_down_btn.setMinimumSize(46, 36)
        self.tune_down_btn.setAutoRepeat(True)
        self.tune_down_btn.setToolTip("Tune down by one step")
        self.tune_down_btn.clicked.connect(lambda: self.freq.stepBy(-1))
        self.tune_up_btn = QPushButton("+")
        self.tune_up_btn.setFont(btn_font)
        self.tune_up_btn.setMinimumSize(46, 36)
        self.tune_up_btn.setAutoRepeat(True)
        self.tune_up_btn.setToolTip("Tune up by one step")
        self.tune_up_btn.clicked.connect(lambda: self.freq.stepBy(1))
        self.step = QComboBox()
        for s in STEPS_HZ:
            self.step.addItem(("%d Hz" % s) if s < 1000 else ("%g kHz" % (s / 1000)), s)
        self.step.currentIndexChanged.connect(self._step_changed)
        row.addWidget(self.tune_down_btn)
        row.addWidget(self.freq, 1)
        row.addWidget(self.tune_up_btn)
        row.addWidget(QLabel("Step"))
        row.addWidget(self.step)
        v.addLayout(row)

        row = QHBoxLayout()
        self.mode_group = QButtonGroup(self)
        self.mode_buttons = {}
        for name in BASE_MODES:
            b = QPushButton(name, checkable=True)
            b.setMinimumWidth(56)
            self.mode_group.addButton(b)
            self.mode_buttons[name] = b
            row.addWidget(b)
        self.mode_group.buttonClicked.connect(self._mode_clicked)
        self.data_btn = QPushButton("DATA", checkable=True)
        self.data_btn.setToolTip("DATA mode (USB-D etc.): audio comes from the LAN, not the mic")
        self.data_btn.clicked.connect(self._data_clicked)
        row.addSpacing(12)
        row.addWidget(self.data_btn)
        row.addSpacing(24)
        self.filter_group = QButtonGroup(self)
        self.filter_buttons = {}
        for n in FILTERS:
            b = QPushButton("FIL%d" % n, checkable=True)
            self.filter_group.addButton(b, n)
            self.filter_buttons[n] = b
            row.addWidget(b)
        self.custom_filter_btn = QPushButton("Custom", checkable=True)
        self.filter_group.addButton(self.custom_filter_btn, 4)
        row.addWidget(self.custom_filter_btn)
        self.filter_group.idClicked.connect(self._filter_clicked)
        self.width_label = QLabel("")
        row.addWidget(self.width_label)
        row.addStretch(1)
        v.addLayout(row)

        rfrow = QHBoxLayout()
        rfrow.addWidget(QLabel("VFO"))
        self.vfo_a_btn = QPushButton("A")
        self.vfo_a_btn.setToolTip("Select VFO A")
        self.vfo_a_btn.clicked.connect(lambda: self._control(self.service.select_vfo, "A"))
        self.vfo_b_btn = QPushButton("B")
        self.vfo_b_btn.setToolTip("Select VFO B")
        self.vfo_b_btn.clicked.connect(lambda: self._control(self.service.select_vfo, "B"))
        self.vfo_eq_btn = QPushButton("A=B")
        self.vfo_eq_btn.setToolTip("Equalize VFO A and VFO B")
        self.vfo_eq_btn.clicked.connect(lambda: self._control(self.service.select_vfo, "A=B"))
        self.vfo_swap_btn = QPushButton("A↔B")
        self.vfo_swap_btn.setToolTip("Swap VFO A and VFO B")
        self.vfo_swap_btn.clicked.connect(lambda: self._control(self.service.select_vfo, "swap"))
        for b in (self.vfo_a_btn, self.vfo_b_btn, self.vfo_eq_btn, self.vfo_swap_btn):
            rfrow.addWidget(b)
        rfrow.addSpacing(12)
        self.att_btn = QPushButton("ATT", checkable=True)
        self.att_btn.setToolTip("Toggle receiver attenuator")
        self.att_btn.clicked.connect(lambda on: self._control(self.service.set_attenuator, on))
        rfrow.addWidget(self.att_btn)
        rfrow.addSpacing(8)
        rfrow.addWidget(QLabel("PreAmp"))
        self.preamp_combo = QComboBox()
        self.preamp_combo.addItem("Off", 0)
        self.preamp_combo.addItem("P.AMP1", 1)
        self.preamp_combo.addItem("P.AMP2", 2)
        self.preamp_combo.setToolTip("Receiver preamplifier")
        self.preamp_combo.currentIndexChanged.connect(self._preamp_changed)
        rfrow.addWidget(self.preamp_combo)
        rfrow.addStretch(1)
        v.addLayout(rfrow)
        return box

    def _build_audio_box(self):
        box = QGroupBox("Receive audio output (virtual cable / speakers)")
        g = QGridLayout(box)
        self.audio_enable = QCheckBox("Play to")
        self.audio_enable.toggled.connect(self._audio_toggled)
        self.device_combo = QComboBox()
        self.device_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device_combo.currentIndexChanged.connect(self._device_changed)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._refresh_devices)
        self.volume = QSlider(Qt.Horizontal, minimum=0, maximum=200, value=100)
        self.volume.setToolTip("Output gain (100% = unity)")
        self.volume.sliderReleased.connect(self._volume_changed)
        self.volume_label = QLabel("100%")
        self.volume.valueChanged.connect(lambda v: self.volume_label.setText("%d%%" % v))
        self.monitor_enable = QCheckBox("Also play to")
        self.monitor_device = QComboBox()
        self.monitor_device.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.monitor_volume = QSlider(Qt.Horizontal, minimum=0, maximum=200, value=100)
        self.monitor_volume.setToolTip("Second output gain")
        self.monitor_volume_label = QLabel("100%")
        self.monitor_enable.toggled.connect(self._monitor_toggled)
        self.monitor_device.currentIndexChanged.connect(self._monitor_device_changed)
        self.monitor_volume.sliderReleased.connect(self._monitor_volume_changed)
        self.monitor_volume.valueChanged.connect(lambda v: self.monitor_volume_label.setText("%d%%" % v))
        self.audio_stats = QLabel("")
        self.audio_stats.setObjectName("subtleText")       # colour follows the theme
        g.addWidget(self.audio_enable, 0, 0)
        g.addWidget(self.device_combo, 0, 1)
        g.addWidget(refresh, 0, 2)
        g.addWidget(QLabel("Gain"), 1, 0)
        g.addWidget(self.volume, 1, 1)
        g.addWidget(self.volume_label, 1, 2)
        g.addWidget(self.monitor_enable, 2, 0)
        g.addWidget(self.monitor_device, 2, 1)
        g.addWidget(QLabel("Gain"), 3, 0)
        g.addWidget(self.monitor_volume, 3, 1)
        g.addWidget(self.monitor_volume_label, 3, 2)
        g.addWidget(self.audio_stats, 4, 1, 1, 2)
        if sys.platform.startswith("linux") and shutil.which("pactl"):
            mk = QPushButton("Create 'IcomRX' virtual sink")
            mk.setToolTip("pactl load-module module-null-sink sink_name=IcomRX\n"
                          "Other programs record from 'Monitor of IcomRX'.")
            mk.clicked.connect(self._create_pulse_sink)
            g.addWidget(mk, 5, 1, 1, 2)
        g.setColumnStretch(1, 1)
        return box

    def _build_record_box(self):
        box = QGroupBox("Record received audio")
        g = QGridLayout(box)
        self.rec_format = QComboBox()
        self.rec_format.addItem("WAV (16-bit PCM, 48 kHz)", ".wav")
        self.rec_format.addItem("M4A (AAC in MP4 container)", ".m4a")
        self.rec_format.addItem("MP4 (AAC, .mp4 extension)", ".mp4")
        if not HAVE_PYAV:
            for i in (1, 2):
                item = self.rec_format.model().item(i)
                item.setEnabled(False)
                item.setToolTip("Install PyAV:  pip install av")
        self.rec_dir = QLineEdit()
        browse = QPushButton("Folder…")
        browse.clicked.connect(self._choose_dir)
        self.rec_btn = QPushButton("● Record")
        self.rec_btn.setObjectName("recordAction")
        self.rec_btn.setCheckable(True)
        self.rec_btn.toggled.connect(self._record_toggled)
        self.rec_label = QLabel("")
        g.addWidget(QLabel("Format"), 0, 0)
        g.addWidget(self.rec_format, 0, 1, 1, 2)
        g.addWidget(QLabel("Folder"), 1, 0)
        g.addWidget(self.rec_dir, 1, 1)
        g.addWidget(browse, 1, 2)
        g.addWidget(self.rec_btn, 2, 0)
        g.addWidget(self.rec_label, 2, 1, 1, 2)
        g.setColumnStretch(1, 1)
        return box

    def _build_tx_box(self):
        box = QGroupBox("Transmit")
        g = QGridLayout(box)
        self.tx_audio_box = QGroupBox("Transmit audio and radio routing")
        ag = QGridLayout(self.tx_audio_box)
        # data input
        self.tx_enable = QCheckBox("Audio from")
        self.tx_enable.setToolTip("Transmit audio, for data and voice. Pick the transmit virtual cable\n"
                                  "(BlackHole 16ch, a second VB-Cable, Monitor of IcomTX) for WSJT-X/fldigi,\n"
                                  "or your microphone for voice.")
        self.tx_enable.toggled.connect(self._tx_toggled)
        self.tx_combo = QComboBox()
        self.tx_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tx_combo.currentIndexChanged.connect(self._tx_device_changed)
        tx_refresh = QPushButton("Refresh")
        tx_refresh.clicked.connect(self._refresh_tx_devices)
        self.tx_gain = QSlider(Qt.Horizontal, minimum=0, maximum=200, value=100)
        self.tx_gain.setToolTip("Transmit audio gain (100% = unity). Set ALC on the radio as usual.")
        self.tx_gain.valueChanged.connect(self._tx_gain_changed)
        self.tx_gain_label = QLabel("100%")
        self.tx_level = QProgressBar(minimum=0, maximum=100, textVisible=True)
        self.tx_level.setFormat("input level")
        # keying
        self.ptt_btn = QPushButton("PTT", checkable=True)
        self.ptt_btn.setObjectName("pttAction")
        self.ptt_btn.setMinimumWidth(90)
        self.ptt_btn.setToolTip("Toggle transmit in DATA modes")
        self.ptt_btn.clicked.connect(self._ptt_clicked)
        self.tx_indicator = QLabel("RX")
        self.tx_indicator.setAlignment(Qt.AlignCenter)
        self.tx_indicator.setMinimumWidth(44)
        self._style_tx(False)
        self.voice_arm = QPushButton("Voice PTT armed: hold Space", checkable=True)
        self.voice_arm.setObjectName("voiceArmAction")
        self.voice_arm.setToolTip("While armed, holding the space bar anywhere in this window transmits\n"
                                  "(voice in LSB/USB/AM/FM, data in DATA modes), even in a text field.\n"
                                  "Releasing Space, disarming, or the window losing focus stops\n"
                                  "transmitting. Off at every start and disconnect.")
        self.voice_arm.toggled.connect(self._voice_arm_toggled)
        self._style_arm(False)
        self.rf_power = QSlider(Qt.Horizontal, minimum=0, maximum=100, value=50)
        self.rf_power.setTracking(False)          # send when released, not on every step
        self.rf_power.setToolTip("RF power (the radio's RF POWER setting)")
        self.rf_power.valueChanged.connect(self._rf_power_changed)
        self.rf_power.sliderMoved.connect(lambda v: self.rf_power_label.setText("%d %%" % v))
        self.rf_power_label = QLabel("—")
        self.rf_power_label.setMinimumWidth(40)
        self.tune_btn = QPushButton("TUNE", checkable=True)
        self.tune_btn.setToolTip("Turn the antenna tuner on or off.")
        self.tune_btn.clicked.connect(self._tune_clicked)
        self.low_tune_btn = QPushButton("Low Power Tune")
        self.low_tune_btn.setEnabled(False)
        self.low_tune_btn.setToolTip("Send a 1 kHz tone at 5% power, start antenna tuning, and continue for 5 seconds.")
        self.low_tune_btn.clicked.connect(self._low_tune_clicked)
        self.powered_tune_btn = QPushButton("Powered Tune")
        self.powered_tune_btn.clicked.connect(lambda: self._low_tune_clicked(powered=True))
        self.powered_tune_btn.setToolTip(
            "Send a 1 kHz tone at the selected power, start antenna tuning, and continue for 5 seconds.")
        self.tuner_label = QLabel("Tuner: —")
        self.ptt_timeout = QSpinBox(minimum=10, maximum=600, value=180, suffix=" s")
        self.ptt_timeout.setToolTip("Transmit is cut off after this long, whatever keyed it")
        self.ptt_timeout.valueChanged.connect(lambda v: self.service.configure_transmit(timeout=v))
        # radio settings
        self.manage_data_mod = QCheckBox("DATA MOD → LAN")
        self.manage_data_mod.setToolTip("Checked selects LAN for DATA-mode transmit audio.\n"
                                        "Unchecking restores the saved source immediately, without disconnecting.")
        self.manage_data_mod.toggled.connect(lambda on: self._mod_management_clicked("data_mod", on))
        self.manage_data_off_mod = QCheckBox("DATA OFF MOD → LAN")
        self.manage_data_off_mod.setToolTip("Checked selects LAN for voice transmit audio.\n"
                                            "Unchecking restores the saved source immediately, without disconnecting.")
        self.manage_data_off_mod.toggled.connect(lambda on: self._mod_management_clicked("data_off_mod", on))
        self.data_mod_label = QLabel("")
        self.data_mod_label.setWordWrap(True)
        self.restore_btn = QPushButton("Restore now")
        self.restore_btn.setToolTip("Put DATA MOD / DATA OFF MOD back to their original settings now.\n"
                                    "Transmit is then refused until you reconnect.")
        self.restore_btn.clicked.connect(self._restore_clicked)
        self.restore_btn.setEnabled(False)

        ag.addWidget(self.tx_enable, 0, 0)
        ag.addWidget(self.tx_combo, 0, 1, 1, 3)
        ag.addWidget(tx_refresh, 0, 4)
        ag.addWidget(QLabel("Gain"), 1, 0)
        ag.addWidget(self.tx_gain, 1, 1)
        ag.addWidget(self.tx_gain_label, 1, 2)
        ag.addWidget(self.tx_level, 1, 3)
        row = QHBoxLayout()
        row.addWidget(self.ptt_btn)
        row.addWidget(self.tx_indicator)
        row.addSpacing(12)
        row.addWidget(self.voice_arm)
        row.addStretch(1)
        g.addLayout(row, 4, 0, 1, 5)
        self.comp_btn = QPushButton("COMP", checkable=True)
        self.comp_btn.setToolTip("Speech compressor on/off")
        self.comp_btn.clicked.connect(lambda on: self._control(self.service.set_comp, on))
        self.comp_level = QSlider(Qt.Horizontal, minimum=0, maximum=100, value=50)
        self.comp_level.setTracking(False)
        self.comp_level.setMaximumWidth(90)
        self.comp_level.setToolTip("Speech compressor level")
        self.comp_level.valueChanged.connect(self._comp_level_changed)
        self.comp_level.sliderMoved.connect(lambda v: self.comp_label.setText("%d %%" % v))
        self.comp_label = QLabel("—")
        self.comp_label.setMinimumWidth(36)
        prow = QHBoxLayout()
        prow.addWidget(QLabel("Power"))
        prow.addWidget(self.rf_power, 1)
        prow.addWidget(self.rf_power_label)
        prow.addSpacing(8)
        prow.addWidget(self.comp_btn)
        prow.addWidget(self.comp_level)
        prow.addWidget(self.comp_label)
        prow.addSpacing(8)
        prow.addWidget(self.low_tune_btn)
        prow.addWidget(self.powered_tune_btn)
        prow.addWidget(self.tune_btn)
        g.addLayout(prow, 5, 0, 1, 5)
        trow = QHBoxLayout()
        trow.addWidget(QLabel("PTT timeout"))
        trow.addWidget(self.ptt_timeout)
        trow.addSpacing(16)
        trow.addWidget(self.tuner_label)
        trow.addStretch(1)
        g.addLayout(trow, 6, 0, 1, 5)
        if sys.platform.startswith("linux") and shutil.which("pactl"):
            mk = QPushButton("Create 'IcomTX' virtual sink")
            mk.setToolTip("pactl load-module module-null-sink sink_name=IcomTX\n"
                          "WSJT-X/fldigi play to 'IcomTX'; transmit audio comes from 'Monitor of IcomTX'.")
            mk.clicked.connect(self._create_tx_sink)
            ag.addWidget(mk, 1, 4)
        mods = QHBoxLayout()
        mods.addWidget(QLabel("While connected:"))
        mods.addWidget(self.manage_data_mod)
        mods.addWidget(self.manage_data_off_mod)
        mods.addStretch(1)
        ag.addLayout(mods, 7, 0, 1, 5)
        after = QHBoxLayout()
        after.addWidget(QLabel("After disconnect:"))
        after.addWidget(QLabel("DATA MOD"))
        self.data_mod_after = QComboBox()
        self.data_off_mod_after = QComboBox()
        for combo, setting in ((self.data_mod_after, "data_mod"),
                               (self.data_off_mod_after, "data_off_mod")):
            combo.addItem("What is on radio", "radio")
            for choice in ("LAN", "USB", "MIC", "MIC/USB"):
                combo.addItem(choice, choice)
            combo.setToolTip("Setting to leave on the radio after disconnecting (default: what was on the radio)")
            combo.currentIndexChanged.connect(lambda _=0, s=setting: self._mod_after_changed(s))
        after.addWidget(self.data_mod_after)
        after.addSpacing(8)
        after.addWidget(QLabel("DATA OFF MOD"))
        after.addWidget(self.data_off_mod_after)
        after.addStretch(1)
        ag.addLayout(after, 8, 0, 1, 5)
        ag.addWidget(self.data_mod_label, 9, 0, 1, 4)
        ag.addWidget(self.restore_btn, 9, 4)
        ag.setColumnStretch(1, 1)
        return box

    def _build_rigctl_box(self):
        box = QGroupBox("Hamlib rigctld (CAT control for WSJT-X, fldigi, JS8Call …)")
        g = QGridLayout(box)
        self.rig_enable = QCheckBox("Enable")
        self.rig_enable.toggled.connect(self._toggle_rigctld)
        self.rig_addr = QComboBox(editable=True)
        self.rig_addr.addItems(["127.0.0.1", "::1"])
        self.rig_addr.setToolTip("Keep loopback binding; use an authenticated tunnel for remote CAT control")
        self.rig_port = QSpinBox(minimum=1, maximum=65535, value=4532)
        self.rig_plain_data = QCheckBox("Plain USB/LSB from rigctl or the API selects USB-D/LSB-D")
        self.rig_plain_data.setToolTip("PKTUSB/PKTLSB always select DATA mode. With this on,\n"
                                       "plain USB/LSB do too (fldigi 'USB', WSJT-X mode 'USB',\n"
                                       "a scheduler's /tune with mode 'USB').")
        self.rig_plain_data.toggled.connect(self._rig_plain_data_toggled)
        self.rig_status = QLabel("Off")
        self.rig_enable.setToolTip("In the client choose rig 'Hamlib NET rigctl' (model 2), "
                                   "address 127.0.0.1:<port>.")
        g.addWidget(self.rig_enable, 0, 0)
        g.addWidget(QLabel("Address"), 0, 1)
        g.addWidget(self.rig_addr, 0, 2)
        g.addWidget(QLabel("Port"), 0, 3)
        g.addWidget(self.rig_port, 0, 4)
        g.addWidget(self.rig_plain_data, 1, 0, 1, 5)
        g.addWidget(self.rig_status, 2, 0, 1, 5)
        return box

    def _build_quicktune_box(self):
        box = QGroupBox("Presets")
        box.setToolTip("Buttons from %s\n(one 'name, kHz' per line, up to %d; names up to %d characters)"
                       % (self.quicktune_path, quicktune.MAX_BUTTONS, quicktune.MAX_LABEL))
        g = QGridLayout(box)
        g.setContentsMargins(6, 4, 6, 4)
        g.setVerticalSpacing(2)
        self.quicktune_buttons = []
        for i in range(quicktune.MAX_BUTTONS):
            b = QPushButton()
            b.clicked.connect(lambda _=False, i=i: self._quicktune_clicked(i))
            b.hide()
            g.addWidget(b, i // 5, i % 5)
            self.quicktune_buttons.append(b)
        self._quicktune_entries = []
        self.quicktune_box = box
        box.hide()
        return box

    def _import_frequencies(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import preset frequencies", "", "Frequency files (*.txt *.csv);;All files (*)")
        if not path:
            return
        entries, problems = quicktune.load(path)
        if not entries:
            QMessageBox.warning(self, "Import preset frequencies", "No valid 'name, kHz' entries were found.")
            return
        self.quicktune_path = path
        self.settings.setValue("quicktune_path", path)
        self._quicktune_stamp = ()
        self._check_quicktune()
        self.quicktune_box.setToolTip(path)

    def _export_presets(self):
        if not self._quicktune_entries:
            QMessageBox.information(self, "Export preset frequencies", "There are no presets to export.")
            return
        name, _ = QFileDialog.getSaveFileName(
            self, "Export preset frequencies", "quicktune.txt",
            "Frequency files (*.txt *.csv);;All files (*)")
        if not name:
            return
        try:
            with open(name, "w", encoding="utf-8") as f:
                f.write(quicktune.format_presets(self._quicktune_entries))
        except OSError as exc:
            QMessageBox.warning(self, "Export preset frequencies", str(exc))
            return
        self.statusBar().showMessage("Presets exported to %s" % name, 5000)


    def _build_api_box(self):
        box = QGroupBox("Remote control API (schedulers, scripts)")
        g = QGridLayout(box)
        self.api_enable = QCheckBox("Enable on 127.0.0.1")
        self.api_enable.setToolTip("HTTP/JSON API: status, tune and recording (docs/API.md).\n"
                                   "Control only: transmitting from this window and rigctld is unaffected;\n"
                                   "an API tune is refused while the radio is on the air.")
        self.api_enable.toggled.connect(self._toggle_api)
        self.api_port = QSpinBox(minimum=1, maximum=65535, value=API_DEFAULT_PORT)
        self.api_token = QLineEdit(echoMode=QLineEdit.Password, placeholderText="token (optional)")
        self.api_status = QLabel("Off")
        g.addWidget(self.api_enable, 0, 0)
        g.addWidget(QLabel("Port"), 0, 1)
        g.addWidget(self.api_port, 0, 2)
        g.addWidget(self.api_token, 0, 3)
        g.addWidget(self.api_status, 1, 0, 1, 4)
        g.setColumnStretch(3, 1)
        return box

    # ================================================================== settings
    def _load_settings(self):
        s = self.settings
        mode = s.value("data_mode", "MFSK32")
        self.data_mode.setCurrentText(mode if mode in DATA_MODES else "MFSK32")
        self.data_sweetspot.setValue(s.value("data_sweetspot_hz", 1500, type=float))
        self.data_squelch.setChecked(s.value("data_squelch", True, type=bool))
        self.data_threshold.setValue(s.value("data_threshold", 20, type=int))
        self.data_callsign.setText(str(s.value("data_callsign", "")).strip().upper())
        self.data_txid.setChecked(s.value("data_txid", False, type=bool))
        default_flamp = str(Path(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation))
                            / "IcomRemote" / "Received")
        self.flamp_directory.setText(s.value("flamp_directory", default_flamp))
        self.flamp_auto_save.setChecked(s.value("flamp_auto_save", True, type=bool))
        self._configure_flamp()
        self.host.setText(s.value("host", ""))
        self.user.setText(s.value("user", ""))
        remember = s.value("remember_pw", False, type=bool)
        self.remember_pw.setChecked(remember)
        if remember:
            self.password.setText(s.value("password", ""))
        i = self.profile.findText(s.value("profile", ""))
        self.profile.setCurrentIndex(i if i >= 0 else 0)
        idx = self.step.findData(s.value("step", 1000, type=int))
        self.step.setCurrentIndex(idx if idx >= 0 else 3)
        self._step_changed()
        self._refresh_devices(select=s.value("audio_device", ""), monitor_select=s.value("monitor_device", ""))
        self.volume.setValue(s.value("volume", 100, type=int))
        self.monitor_volume.setValue(s.value("monitor_volume", 100, type=int))
        i = self.rec_format.findData(s.value("rec_format", ".wav"))
        self.rec_format.setCurrentIndex(i if i >= 0 and self.rec_format.model().item(i).isEnabled() else 0)
        self.rec_dir.setText(s.value("rec_dir", default_record_dir()))
        self.service.record_dir = self.rec_dir.text()
        self.rec_dir.editingFinished.connect(self._rec_dir_changed)
        self._refresh_tx_devices(select=s.value("tx_device", ""))
        self.tx_gain.setValue(s.value("tx_gain", 100, type=int))
        self.ptt_timeout.setValue(s.value("ptt_timeout", 180, type=int))
        self.service.configure_transmit(timeout=self.ptt_timeout.value())
        self.manage_data_mod.setChecked(s.value("manage_data_mod", True, type=bool))
        self.service.configure_transmit(manage_data_mod=self.manage_data_mod.isChecked())
        self.manage_data_off_mod.setChecked(s.value("manage_data_off_mod", True, type=bool))
        self.service.configure_transmit(manage_data_off_mod=self.manage_data_off_mod.isChecked())
        for combo, key, opt in (
            (self.data_mod_after, "data_mod_after", "data_mod_after"),
            (self.data_off_mod_after, "data_off_mod_after", "data_off_mod_after"),
        ):
            val = s.value(key, "radio")
            idx = combo.findData(val)
            combo.blockSignals(True)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
            self.service.configure_transmit(**{opt: combo.currentData()})
        if s.value("tx_enable", False, type=bool) and self.tx_combo.currentData():
            self.tx_enable.setChecked(True)
        self._show_pending_restores()
        self.rig_addr.setCurrentText(s.value("rig_addr", "127.0.0.1"))
        self.rig_port.setValue(s.value("rig_port", 4532, type=int))
        self.rig_plain_data.setChecked(s.value("rig_plain_data", True, type=bool))
        self.service.plain_ssb_is_data = self.rig_plain_data.isChecked()
        self.api_port.setValue(s.value("api_port", API_DEFAULT_PORT, type=int))
        self.api_token.setText(s.value("api_token", ""))
        self.api_enable.blockSignals(True)
        self.api_enable.setChecked(s.value("api_enable", False, type=bool))
        self.api_enable.blockSignals(False)
        self.rig_enable.blockSignals(True)
        self.rig_enable.setChecked(s.value("rig_enable", True, type=bool))
        self.rig_enable.blockSignals(False)
        geo = s.value("geometry2")
        if geo is not None:
            self.restoreGeometry(geo)
        if s.value("audio_enable", False, type=bool) and self.device_combo.currentData():
            self.audio_enable.setChecked(True)
        if s.value("monitor_enable", False, type=bool) and self.monitor_device.currentData():
            self.monitor_enable.setChecked(True)
        for widget in (self.host, self.user, self.password):
            widget.textChanged.connect(self._sync_saved_connection)
        self.profile.currentIndexChanged.connect(self._sync_saved_connection)
        self._sync_saved_connection()

    def _sync_saved_connection(self, *_):
        host, user = self.host.text().strip(), self.user.text().strip()
        spec = (ConnectionSpec(host, user, self.password.text(), civ_address=self.profile.currentData())
                if host and user else None)
        self.service.set_saved_connection(spec)

    def _save_settings(self):
        s = self.settings
        s.setValue("data_mode", self.data_mode.currentText())
        s.setValue("data_sweetspot_hz", self.data_sweetspot.value())
        s.setValue("data_squelch", self.data_squelch.isChecked())
        s.setValue("data_threshold", self.data_threshold.value())
        s.setValue("data_callsign", self.data_callsign.text().strip().upper())
        s.setValue("data_txid", self.data_txid.isChecked())
        s.setValue("flamp_directory", self.flamp_directory.text())
        s.setValue("flamp_auto_save", self.flamp_auto_save.isChecked())
        s.setValue("host", self.host.text().strip())
        s.setValue("user", self.user.text().strip())
        s.setValue("remember_pw", self.remember_pw.isChecked())
        if self.remember_pw.isChecked():
            s.setValue("password", self.password.text())
        else:
            s.remove("password")
        s.setValue("profile", self.profile.currentText())
        s.setValue("step", self.step.currentData())
        s.setValue("audio_device", self.device_combo.currentData() or "")
        s.setValue("audio_enable", self.audio_enable.isChecked())
        s.setValue("monitor_device", self.monitor_device.currentData() or "")
        s.setValue("monitor_enable", self.monitor_enable.isChecked())
        s.setValue("monitor_volume", self.monitor_volume.value())
        s.setValue("volume", self.volume.value())
        s.setValue("rec_format", self.rec_format.currentData())
        s.setValue("rec_dir", self.rec_dir.text())
        s.setValue("tx_device", self.tx_combo.currentData() or "")
        s.setValue("tx_enable", self.tx_enable.isChecked())
        s.setValue("tx_gain", self.tx_gain.value())
        s.setValue("ptt_timeout", self.ptt_timeout.value())
        s.setValue("manage_data_mod", self.manage_data_mod.isChecked())
        s.setValue("manage_data_off_mod", self.manage_data_off_mod.isChecked())
        s.setValue("data_mod_after", self.data_mod_after.currentData())
        s.setValue("data_off_mod_after", self.data_off_mod_after.currentData())
        s.setValue("rig_enable", self.rig_enable.isChecked())
        s.setValue("rig_addr", self.rig_addr.currentText())
        s.setValue("rig_port", self.rig_port.value())
        s.setValue("rig_plain_data", self.rig_plain_data.isChecked())
        s.setValue("api_enable", self.api_enable.isChecked())
        s.setValue("api_port", self.api_port.value())
        s.setValue("api_token", self.api_token.text())
        s.setValue("geometry2", self.saveGeometry())
        s.setValue("quicktune_path", self.quicktune_path)
        s.sync()

    # ================================================================== connection
    def _connect_clicked(self, *_):
        if self.radio.running:
            self._connection_cancelled = True
            self._last_connection_error = None
            self.service.disconnect()
            self.connect_btn.setText("Connect")
            self._refresh_connection_state()
            return
        host, user = self.host.text().strip(), self.user.text().strip()
        if not host or not user:
            QMessageBox.warning(self, "Radio", "Enter the radio's address and the network user name.")
            return
        spec = ConnectionSpec(host, user, self.password.text(), civ_address=self.profile.currentData())
        self._save_settings()
        self._connection_cancelled = False
        self._last_connection_error = None
        try:
            self.service.connect(spec)
        except RuntimeError as exc:
            self._last_connection_error = str(exc)
        self._refresh_connection_state()

    def _refresh_connection_state(self):
        running = self.radio.running
        error = None if self._connection_cancelled else (self.radio.last_error or self._last_connection_error)
        if self.radio.connected:
            self._last_connection_error = None
            error = None
            state = "STANDBY" if self.radio.power == "standby" else "CONNECTED"
            color = "#b45309" if state == "STANDBY" else "#1d4ed8"
        elif error or (self.radio.failed and not self._connection_cancelled):
            state = "FAILED · RETRYING" if running and not self.radio.failed else "CONNECTION FAILED"
            color = "#b91c1c"
            error = error or "The radio connection failed."
        elif running:
            state, color = "CONNECTING…", "#b45309"
        else:
            state, color = "DISCONNECTED", "#475569"
        visual = (state, color)
        if visual != self._connection_visual_state:
            self.state_badge.setText(state)
            self.state_badge.setStyleSheet("background: %s; color: white; border-radius: 6px; padding: 6px 12px; font-weight: 600;" % color)
            self._connection_visual_state = visual
        self.state_badge.setToolTip(error or state.capitalize())
        self.connection_error.setText(("Connection failed: " + str(error)) if error else "")
        self.connection_error.setVisible(bool(error))
        self.connect_btn.setText("Disconnect" if running else "Connect")

    def _set_controls_enabled(self, on):
        for w in (self.freq, self.tune_down_btn, self.tune_up_btn, self.data_btn,
                  self.vfo_a_btn, self.vfo_b_btn, self.vfo_eq_btn, self.vfo_swap_btn,
                  self.att_btn, self.preamp_combo, self.comp_btn, self.comp_level,
                  self.ptt_btn, self.voice_arm, self.rf_power, self.tune_btn,
                  self.custom_filter_btn,
                  *self.mode_buttons.values(), *self.filter_buttons.values(), *self.quicktune_buttons):
            w.setEnabled(on)
        if not on:
            self.voice_arm.setChecked(False)       # never stays armed across connections
        if on and self.radio.info is not None and not civ.has_tuner(self.radio.info.radio_name):
            self.tune_btn.setEnabled(False)
            self.tune_btn.setToolTip("This radio has no antenna tuner command")
        self.low_tune_btn.setEnabled(on and self.radio.low_tune_supported)
        self.powered_tune_btn.setEnabled(on and self.radio.low_tune_supported)
        self._refresh_mod_controls()
        self._update_data_tx_controls()

    # ================================================================== tuning
    def _show_rig(self, st):
        if not self._editing_freq and st.freq_hz:
            self.freq.blockSignals(True)
            self.freq.setValue(st.freq_hz / 1000.0)
            self.freq.blockSignals(False)
        for name, b in self.mode_buttons.items():
            b.setChecked(name == st.mode)
        self.data_btn.setChecked(st.data)
        for n, b in self.filter_buttons.items():
            b.setChecked(n == st.filter and not self.radio.receive_dsp.custom)
        self.custom_filter_btn.setChecked(self.radio.receive_dsp.custom)
        w = st.width_hz
        self.width_label.setText(("%.1f kHz" % (w / 1000.0)) if w else "")
        if st.mode and st.mode not in BASE_MODES:
            self.statusBar().showMessage("Radio is in %s (not offered here)" % st.mode, 5000)
        self._update_data_tx_controls()

    def _step_changed(self, *_):
        self.freq.setSingleStep((self.step.currentData() or 1000) / 1000.0)

    def _freq_typing(self, *_):
        self._editing_freq = True

    def _freq_done(self):
        self._editing_freq = False

    @Slot(float)
    def _freq_edited(self, khz):
        self._editing_freq = False
        self._control(self.service.set_frequency, khz * 1000.0)

    def _mode_clicked(self, button):
        self._control(self.service.set_mode, button.text(), self.data_btn.isChecked())

    def _data_clicked(self, on):
        mode = self.radio.rig.mode
        if mode in BASE_MODES:
            self._control(self.service.set_mode, mode, on)
        else:
            self.data_btn.setChecked(not on)

    def _filter_clicked(self, n):
        if n == 4:
            self._apply_receive_filters(custom=True)
        else:
            self._apply_receive_filters(custom=False)
            self._control(self.service.set_filter, n)
        self._show_rig(self.radio.rig)

    def _check_quicktune(self):
        """(Re)load the quick-tune file when it appears, changes or goes away."""
        try:
            st = os.stat(self.quicktune_path)
            stamp = (st.st_mtime, st.st_size)
        except OSError:
            stamp = None
        if stamp == self._quicktune_stamp:
            return
        self._quicktune_stamp = stamp
        entries, problems = quicktune.load_presets(self.quicktune_path) if stamp else (None, [])
        self._quicktune_entries = entries or []
        for i, b in enumerate(self.quicktune_buttons):
            if i < len(self._quicktune_entries):
                p = self._quicktune_entries[i]
                b.setText(p.name)
                tip = "%.3f kHz" % (p.freq_hz / 1000.0)
                if p.mode:
                    tip += " · %s" % p.mode
                if p.mode in ("FM", "FM-D") and p.offset_hz is not None:
                    tip += " · %s kHz" % quicktune.format_offset(p.offset_hz)
                if p.mode in ("FM", "FM-D") and p.tone is not None:
                    tip += " · %s" % quicktune.format_tone(p.tone)
                b.setToolTip(tip)
                b.show()
            else:
                b.hide()
        self.quicktune_box.setVisible(bool(self._quicktune_entries))
        if problems:
            self.statusBar().showMessage("%s: %s" % (quicktune.FILE_NAME, "; ".join(problems)), 10000)

    def _quicktune_clicked(self, i):
        if i < len(self._quicktune_entries):
            p = self._quicktune_entries[i]
            mode_info = UI_MODES.get(p.mode) if p.mode else None
            civ_mode, data = mode_info if mode_info else (None, None)
            self._control(self.service.apply_preset, p.freq_hz, mode=civ_mode, data=data,
                          offset_hz=p.offset_hz, tone=p.tone)

    def _edit_presets(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Edit presets")
        layout = QVBoxLayout(dlg)
        table = QTableWidget(0, 5)
        table.setHorizontalHeaderLabels(["Name", "Freq (kHz)", "Mode", "FM Offset (kHz)", "FM Tone / DCS"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        layout.addWidget(table)

        def _add_row(p=None):
            r = table.rowCount()
            if r >= quicktune.MAX_BUTTONS:
                return
            table.insertRow(r)
            table.setItem(r, 0, QTableWidgetItem(p.name if p else ""))
            table.setItem(r, 1, QTableWidgetItem(("%.3f" % (p.freq_hz / 1000.0)) if p else ""))
            mode_cb = QComboBox()
            mode_cb.addItem("", "")
            for m in UI_MODES:
                mode_cb.addItem(m, m)
            if p and p.mode:
                mode_cb.setCurrentText(p.mode)
            table.setCellWidget(r, 2, mode_cb)
            off_txt = quicktune.format_offset(p.offset_hz) if p else ""
            tone_txt = quicktune.format_tone(p.tone) if p else ""
            table.setItem(r, 3, QTableWidgetItem(off_txt))
            table.setItem(r, 4, QTableWidgetItem(tone_txt))

        for p in self._quicktune_entries:
            _add_row(p)

        btns = QHBoxLayout()
        add_btn = QPushButton("Add")
        add_btn.clicked.connect(lambda: _add_row(None))
        del_btn = QPushButton("Remove")
        del_btn.clicked.connect(lambda: table.removeRow(table.currentRow()) if table.currentRow() >= 0 else None)
        btns.addWidget(add_btn)
        btns.addWidget(del_btn)
        btns.addStretch(1)
        layout.addLayout(btns)
        box = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        box.accepted.connect(dlg.accept)
        box.rejected.connect(dlg.reject)
        layout.addWidget(box)
        if dlg.exec() != QDialog.Accepted:
            return
        lines = []
        for r in range(table.rowCount()):
            name = (table.item(r, 0).text() if table.item(r, 0) else "").strip()
            khz = (table.item(r, 1).text() if table.item(r, 1) else "").strip()
            if not name or not khz:
                continue
            mode = table.cellWidget(r, 2).currentData() or ""
            off = (table.item(r, 3).text() if table.item(r, 3) else "").strip()
            tone = (table.item(r, 4).text() if table.item(r, 4) else "").strip()
            parts = [name, khz]
            if mode:
                parts.append(mode)
                if mode in ("FM", "FM-D") and (off or tone):
                    parts.append(off or "0")
                    if tone:
                        parts.append(tone)
            lines.append(", ".join(parts))
        entries, problems = quicktune.parse_presets("\n".join(lines))
        if problems:
            QMessageBox.warning(self, "Edit presets", "\n".join(problems))
        os.makedirs(os.path.dirname(os.path.abspath(self.quicktune_path)), exist_ok=True)
        with open(self.quicktune_path, "w", encoding="utf-8") as f:
            f.write(quicktune.format_presets(entries))
        self._quicktune_stamp = ()
        self._check_quicktune()

    def _control(self, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except (NotConnected, PttRefused, ValueError, RuntimeError) as e:
            self.statusBar().showMessage(str(e), 5000)
            self._show_rig(self.radio.rig)

    # ================================================================== audio device
    def _refresh_devices(self, select=None, monitor_select=None):
        current = select if isinstance(select, str) and select else self.device_combo.currentData()
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        devices = list_output_devices()
        for key, label in devices:
            self.device_combo.addItem(label, key)
        if not devices:
            self.device_combo.addItem("(no output devices found)", None)
        idx = self.device_combo.findData(current) if current else -1
        if idx < 0:
            guess = guess_virtual_cable(devices)
            idx = self.device_combo.findData(guess) if guess else 0
        self.device_combo.setCurrentIndex(max(idx, 0))
        self.device_combo.blockSignals(False)
        current_monitor = monitor_select if isinstance(monitor_select, str) else self.monitor_device.currentData()
        self.monitor_device.blockSignals(True)
        self.monitor_device.clear()
        self.monitor_device.addItem("Choose a second output…", None)
        for key, label in devices:
            self.monitor_device.addItem(label, key)
        self.monitor_device.setCurrentIndex(max(0, self.monitor_device.findData(current_monitor)))
        self.monitor_device.blockSignals(False)
        if self.monitor_enable.isChecked():
            self._monitor_toggled(True)

    def _monitor_toggled(self, on):
        key = self.monitor_device.currentData() if on else None
        if on and not key:
            self.monitor_enable.setChecked(False)
            return
        try:
            self.service.set_audio_device(key, self.monitor_volume.value() / 100.0, output="monitor")
        except Exception as error:
            self.monitor_enable.blockSignals(True)
            self.monitor_enable.setChecked(False)
            self.monitor_enable.blockSignals(False)
            self.service.set_audio_device(None, output="monitor")
            QMessageBox.warning(self, "Second audio output", str(error))

    def _monitor_device_changed(self, *_):
        if self.monitor_enable.isChecked():
            self._monitor_toggled(True)

    def _monitor_volume_changed(self, *_):
        sink = self.radio._sinks.get("monitor")
        if sink is not None:
            sink.gain = self.monitor_volume.value() / 100.0

    @Slot(bool)
    def _audio_toggled(self, on):
        key = self.device_combo.currentData() if on else None
        if on and not key:
            self.audio_enable.setChecked(False)
            return
        try:
            self.service.set_audio_device(key, self.volume.value() / 100.0)
        except Exception as e:
            QMessageBox.warning(self, "Audio device", str(e))
            self.audio_enable.blockSignals(True)
            self.audio_enable.setChecked(False)
            self.audio_enable.blockSignals(False)
            self.service.set_audio_device(None)
            self.audio_stats.setText("")

    def _create_pulse_sink(self, *_):
        try:
            name = create_null_sink("IcomRX")
        except Exception as e:
            QMessageBox.warning(self, "Virtual sink", str(e))
            return
        self._refresh_devices(select=PULSE_PREFIX + name)
        self._device_changed()

    def _device_changed(self, *_):
        if self.audio_enable.isChecked():
            self._audio_toggled(True)

    def _volume_changed(self, *_):
        sink = self.radio._sinks.get("card")
        if sink is not None:
            sink.gain = self.volume.value() / 100.0

    # ================================================================== recording
    def _choose_dir(self, *_):
        d = QFileDialog.getExistingDirectory(self, "Recording folder", self.rec_dir.text())
        if d:
            self.rec_dir.setText(d)
            self._rec_dir_changed()

    def _rec_dir_changed(self):
        self.service.record_dir = self.rec_dir.text().strip() or default_record_dir()

    @Slot(bool)
    def _record_toggled(self, on):
        if not on:
            self._show_recording(self.service.stop_recording(reason="ui") or {"active": False})
            return
        self._rec_dir_changed()
        try:
            info = self.service.start_recording(ext=self.rec_format.currentData(),
                                                formats=(".wav", ".m4a", ".mp4"))
        except ApiError as e:
            QMessageBox.warning(self, "Record", str(e))
            self._show_recording({"active": False}, label=False)
            return
        self._show_recording(info)

    def _show_recording(self, info, label=True):
        """Button and label for a recording started or stopped here or through the API."""
        active = bool(info.get("active"))
        self.rec_btn.blockSignals(True)
        self.rec_btn.setChecked(active)
        self.rec_btn.blockSignals(False)
        self.rec_btn.setText("■ Stop" if active else "● Record")
        if active:
            if self._rec_started is None:
                self._rec_started = time.monotonic()
            if label:
                self.rec_label.setText(os.path.basename(info["path"]))
            return
        self._rec_started = None
        if label and info.get("path"):
            self.rec_label.setText("Saved %s (%.0f s)" % (os.path.basename(info["path"]), info["seconds"]))

    # ================================================================== transmit
    def _refresh_tx_devices(self, select=None):
        current = select if isinstance(select, str) and select else self.tx_combo.currentData()
        self.tx_combo.blockSignals(True)
        self.tx_combo.clear()
        devices = list_input_devices()
        for key, label in devices:
            self.tx_combo.addItem(label, key)
        if not devices:
            self.tx_combo.addItem("(no input devices found)", None)
        idx = self.tx_combo.findData(current) if current else -1
        if idx < 0:
            guess = guess_tx_cable(devices)
            idx = self.tx_combo.findData(guess) if guess else 0
        self.tx_combo.setCurrentIndex(max(idx, 0))
        self.tx_combo.blockSignals(False)

    def _create_tx_sink(self, *_):
        try:
            name = create_null_sink("IcomTX")
        except Exception as e:
            QMessageBox.warning(self, "Virtual sink", str(e))
            return
        from .txaudio import PULSE_SOURCE_PREFIX
        self._refresh_tx_devices(select=PULSE_SOURCE_PREFIX + name + ".monitor")
        self._tx_device_changed()

    @Slot(bool)
    def _tx_toggled(self, on):
        key = self.tx_combo.currentData() if on else None
        if on and not key:
            self.tx_enable.setChecked(False)
            return
        try:
            self.service.set_tx_device(key, self.tx_gain.value() / 100.0)
        except ValueError as error:
            QMessageBox.warning(self, "Transmit audio", str(error))
            self.tx_enable.setChecked(False)

    def _tx_device_changed(self, *_):
        if self.tx_enable.isChecked():
            self._tx_toggled(True)

    def _tx_gain_changed(self, v):
        self.tx_gain_label.setText("%d%%" % v)
        self.service.set_tx_gain(v / 100.0)

    def _ptt_clicked(self, on):
        try:
            self.service.set_ptt(on, owner=self)
        except PttRefused as e:
            self.ptt_btn.setChecked(False)
            self.statusBar().showMessage(str(e), 8000)

    def _style_tx(self, tx):
        self.tx_indicator.setText("TX" if tx else "RX")
        self.tx_indicator.setStyleSheet(
            "background: #c0392b; color: white; font-weight: bold; border-radius: 3px; padding: 2px 6px;" if tx
            else "background: #1d4ed8; color: white; font-weight: bold; border-radius: 3px; padding: 2px 6px;")

    def _restore_clicked(self, *_):
        try:
            self.service.restore_data_mod_now()
        except NotConnected as e:
            self.statusBar().showMessage(str(e), 5000)

    def _refresh_mod_controls(self):
        for setting, checkbox in (("data_mod", self.manage_data_mod),
                                  ("data_off_mod", self.manage_data_off_mod)):
            m = self.radio.mods[setting]
            checkbox.blockSignals(True)
            checkbox.setChecked(m["manage"])
            checkbox.blockSignals(False)
            checkbox.setEnabled(not self.radio.connected or (
                self.radio.power == "on" and self.radio._mods_ready is True
                and m["item"] is not None and not self.radio.mod_change_active))

    def _mod_management_clicked(self, setting, enabled):
        option = "manage_" + setting
        try:
            self.service.configure_transmit(**{option: enabled})
        except (NotConnected, PttRefused, ValueError, RuntimeError) as error:
            self.statusBar().showMessage(str(error), 8000)
        self._refresh_mod_controls()

    def _mod_after_changed(self, setting):
        combo = self.data_mod_after if setting == "data_mod" else self.data_off_mod_after
        choice = combo.currentData()
        option = setting + "_after"
        try:
            self.service.configure_transmit(**{option: choice})
        except (NotConnected, PttRefused, ValueError, RuntimeError) as error:
            self.statusBar().showMessage(str(error), 8000)

    def _preamp_changed(self, *_):
        val = self.preamp_combo.currentData()
        if val is not None:
            self._control(self.service.set_preamp, val)

    def _comp_level_changed(self, v):
        self.comp_label.setText("%d %%" % v)
        self._control(self.service.set_comp_level, v)

    def _show_data_mod(self, info):
        self._refresh_mod_controls()
        lines = []
        restorable = False
        for setting in ("data_mod", "data_off_mod"):
            m = info.get(setting)
            if m is None:
                continue
            v, orig, name, label = m["value"], m["original"], m["name"], m["label"]
            if v is None:
                lines.append("%s: unknown (set it to LAN on the radio)" % label)
            elif orig is not None:
                lines.append("%s: %s (was %s; put back on disconnect)"
                             % (label, name, m.get("original_name") or orig))
                restorable = True
            else:
                lines.append("%s: %s" % (label, name))
        self.data_mod_label.setText("\n".join(lines))
        self.restore_btn.setEnabled(restorable)

    def _show_pending_restores(self):
        labels = {"data_mod": "DATA MOD", "data_off_mod": "DATA OFF MOD"}
        lines = []
        for radio, v in self.radio.pending_restores().items():
            for setting, label in labels.items():
                if setting in v:
                    lines.append("%s: %s is still LAN; it will be put back to %s at the next connection"
                                 % (radio, label, civ.mod_name(radio.split("@")[0], v[setting])))
        self.data_mod_label.setText("\n".join(lines))

    # ================================================================== voice
    # ================================================================== power, tuner, meter
    def _rf_power_changed(self, v):
        self.rf_power_label.setText("%d %%" % v)
        try:
            self.service.set_rf_power(v)
        except (NotConnected, PttRefused) as e:
            self.statusBar().showMessage(str(e), 5000)

    def _low_tune_clicked(self, checked=False, powered=False):
        if self.radio.low_tuning:
            self._control(self.service.stop_low_tune)
        else:
            self._control(self.service.start_low_tune, powered)

    def _tune_clicked(self, *_):
        try:
            self.service.set_tuner_enabled(self.radio.tuner == civ.TUNER_OFF)
        except (NotConnected, PttRefused) as e:
            self.statusBar().showMessage(str(e), 8000)

    def _show_tuner(self, value):
        self.tune_btn.setChecked(value in (civ.TUNER_ON, civ.TUNER_TUNING))
        self.tuner_label.setText("Tuner: " + {0: "off", 1: "on", 2: "tuning …"}.get(value, "?"))

    def _set_on_air(self, on):
        if on == self._on_air:
            return
        self._on_air = on
        if on:
            self._po = self._swr = None
            self._show_tx_meter()

    def _show_tx_meter(self):
        po = civ.po_percent(self._po) if self._po is not None else None
        swr = civ.swr(self._swr) if self._swr is not None else None
        self.po_meter.setValue(max(0, min(100, round(po))) if po is not None else 0)
        self.po_meter.setFormat("Output %.0f %%" % po if po is not None else "Output —")
        self.swr_meter.setValue(max(10, min(60, round(swr * 10))) if swr is not None else 10)
        self.swr_meter.setFormat("SWR %.1f" % swr if swr is not None else "SWR —")

    def _style_arm(self, armed):
        self.voice_arm.setText("Voice PTT armed: hold Space" if armed else "Arm voice PTT")

    @Slot(bool)
    def _voice_arm_toggled(self, armed):
        self._style_arm(armed)
        if not armed:
            self._space_release()
        else:
            fw = QApplication.focusWidget()
            if fw is not None:
                fw.clearFocus()               # out of any text field: Space is PTT now
            self.statusBar().showMessage("Voice PTT armed: hold the space bar to transmit", 5000)

    @Slot(int)
    def _tab_changed(self, index):
        if self.log_box.isVisible():
            self._refresh_log()
        if index != 0:
            self.service.stop_low_tune()
            self._space_release()
            self.voice_arm.setChecked(False)

    def _space_press(self):
        if self._space_down:
            return
        self._space_down = True
        try:
            self.service.set_ptt(True, owner=self._space_owner, voice_ok=True)
        except PttRefused as e:
            self.statusBar().showMessage(str(e), 8000)

    def _space_release(self):
        if not self._space_down:
            return
        self._space_down = False
        self.service.release_ptt(self._space_owner, reason=None)

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.KeyRelease and ev.key() == Qt.Key_Space and self._space_down:
            if not ev.isAutoRepeat():
                self._space_release()             # always, whatever has focus now
            return True
        if t in (QEvent.KeyPress, QEvent.KeyRelease) and ev.key() == Qt.Key_Space:
            # Armed: Space is PTT anywhere in the window, even in a text field.
            if self.tabs.currentIndex() == 0 and self.voice_arm.isChecked() and self.isActiveWindow():
                if not ev.isAutoRepeat():
                    if t == QEvent.KeyPress:
                        self._space_press()
                    else:
                        self._space_release()
                return True                       # don't let Space click a focused button
        elif t in (QEvent.ApplicationDeactivate, QEvent.WindowDeactivate):
            self.service.stop_low_tune()
            self._space_release()                 # a key release we'd never see
        return False

    # ================================================================== rigctld
    @Slot(bool)
    def _toggle_rigctld(self, on):
        if self.rigctld is not None:
            self.rigctld.stop()
            self.rigctld = None
        self.rig_addr.setEnabled(not on)
        self.rig_port.setEnabled(not on)
        if not on:
            self.rig_status.setText("Off")
            return
        try:
            self.rigctld = RigctldServer(self.radio, self.rig_addr.currentText().strip(),
                                         self.rig_port.value(), on_activity=self._rig_activity,
                                         plain_ssb_is_data=self.rig_plain_data.isChecked(), service=self.service)
            self.rigctld.start()
        except (OSError, ValueError) as e:
            self.rigctld = None
            self.rig_status.setText("Could not listen: %s" % e)
            self.rig_enable.blockSignals(True)
            self.rig_enable.setChecked(False)
            self.rig_enable.blockSignals(False)
            self.rig_addr.setEnabled(True)
            self.rig_port.setEnabled(True)
            return
        self._rig_activity("clients", (0, None, False))

    def _rig_plain_data_toggled(self, on):
        self.service.plain_ssb_is_data = on
        if self.rigctld is not None:
            self.rigctld.plain_ssb_is_data = on

    # ================================================================== remote control API
    @Slot(bool)
    def _toggle_api(self, on):
        if self.api is not None:
            self.api.stop()
            self.api = None
        self.api_port.setEnabled(not on)
        self.api_token.setEnabled(not on)
        if not on:
            self.api_status.setText("Off")
            return
        try:
            self.api = ApiServer(self.service, "127.0.0.1", self.api_port.value(),
                                 self.api_token.text().strip() or None)
            self.api.start()
        except (OSError, ValueError) as e:
            self.api = None
            self.api_status.setText("Could not start: %s" % e)
            self.api_enable.blockSignals(True)
            self.api_enable.setChecked(False)
            self.api_enable.blockSignals(False)
            self.api_port.setEnabled(True)
            self.api_token.setEnabled(True)
            return
        self.api_status.setText("Listening on %s%s" % (self.api.url, "  (token required)" if self.api.token else ""))

    def _rig_activity(self, kind, payload):
        # called from rigctld threads -> hop to GUI thread
        self.bridge.event.emit("rig_" + kind, payload)

    # ================================================================== events (GUI thread)
    @Slot(str, object)
    def _on_event(self, kind, payload):
        if kind == "flamp_transfers":
            self._show_flamp_transfers(payload)
        elif kind == "flamp_status":
            self.flamp_status.setText(payload)
        elif kind == "flamp_config":
            self.flamp_directory.blockSignals(True)
            self.flamp_directory.setText(payload["directory"])
            self.flamp_directory.blockSignals(False)
            self.flamp_auto_save.blockSignals(True)
            self.flamp_auto_save.setChecked(bool(payload["auto_save"]))
            self.flamp_auto_save.blockSignals(False)
        elif kind == "data_squelch":
            self.data_squelch.blockSignals(True)
            self.data_squelch.setChecked(bool(payload["squelch"]))
            self.data_squelch.blockSignals(False)
            self.data_threshold.blockSignals(True)
            self.data_threshold.setValue(int(payload["threshold"]))
            self.data_threshold.blockSignals(False)
            self.data_threshold.setEnabled(self.data_squelch.isChecked())
        elif kind == "data_tx":
            self._data_tx_active = bool(payload.get("active"))
            self.data_status.setText(payload.get("message", ""))
            self._update_data_tx_controls()
        elif kind in ("data_state", "data_text", "data_quality"):
            session = payload["session"]
            if session < self._data_session:
                return
            self._data_session = session
            if kind == "data_text":
                self._append_data_text(payload["text"])
            elif kind == "data_quality":
                self.data_quality.setValue(round(payload["value"]))
                self.data_gate.setText("Open" if not self.data_squelch.isChecked()
                                      or self.data_quality.value() >= self.data_threshold.value() else "Closed")
            else:
                self._data_active = payload["active"]
                detected = payload.get("mode")
                if payload.get("state") == "receiving" and detected in TX_MODES:
                    self._data_detected_mode = detected
                elif not self._data_active:
                    self._data_detected_mode = None
                if (self._data_active and detected in DATA_MODES
                        and self.data_mode.currentText() != "Auto (RSID)"
                        and self.data_mode.currentText() != detected):
                    self.data_mode.blockSignals(True)
                    self.data_mode.setCurrentText(detected)
                    self.data_mode.blockSignals(False)
                if self._data_active and "sweetspot_hz" in payload:
                    if (self.data_mode.currentText() != "Auto (RSID)"
                            or payload.get("state") == "receiving"):
                        self.data_sweetspot.setValue(payload["sweetspot_hz"])
                self.data_start.setText("Stop decoding" if self._data_active else "Start decoding")
                self.data_mode.setEnabled(not self._data_active)
                self._data_mode_changed()
                self.data_source.setEnabled(not self._data_active)
                self._data_source_changed()
                if not self._data_active:
                    self.data_quality.setValue(0)
                    self.data_gate.setText("Closed" if self.data_squelch.isChecked() else "Open")
                self.data_status.setText(payload["message"])
                self._update_data_tx_controls()
        elif kind == "receive_filter":
            self._show_rig(self.radio.rig)
        elif kind == "dsp":
            self._dsp_state = payload
            if not payload:
                for timer in self.dsp_timers.values():
                    timer.stop()
        elif kind == "rig":
            self._show_rig(payload)
        elif kind == "meter":
            name, raw = payload
            if name == "smeter":
                db = civ.s_meter_db(raw)
                self.smeter.setValue(min(raw, S_MAX_RAW))
                self.smeter.setFormat(civ.s_meter_text(db))
            elif name in ("po", "swr") and self._on_air:
                setattr(self, "_" + name, raw)
                self._show_tx_meter()
        elif kind == "rf_power":
            if not self.rf_power.isSliderDown():
                self.rf_power.blockSignals(True)
                self.rf_power.setValue(int(round(payload * 100 / 255)))
                self.rf_power.blockSignals(False)
                self.rf_power_label.setText("%d %%" % self.rf_power.value())
        elif kind == "attenuator":
            self.att_btn.blockSignals(True)
            self.att_btn.setChecked(bool(payload))
            self.att_btn.blockSignals(False)
        elif kind == "preamp":
            idx = self.preamp_combo.findData(payload)
            if idx >= 0:
                self.preamp_combo.blockSignals(True)
                self.preamp_combo.setCurrentIndex(idx)
                self.preamp_combo.blockSignals(False)
        elif kind == "comp":
            self.comp_btn.blockSignals(True)
            self.comp_btn.setChecked(bool(payload))
            self.comp_btn.blockSignals(False)
        elif kind == "comp_level":
            if not self.comp_level.isSliderDown():
                self.comp_level.blockSignals(True)
                self.comp_level.setValue(int(round(payload * 100 / 255)))
                self.comp_level.blockSignals(False)
                self.comp_label.setText("%d %%" % self.comp_level.value())
        elif kind == "tuner":
            self._show_tuner(payload)
        elif kind == "low_tune":
            self.low_tune_btn.setText("Stop Tone" if payload else "Low Power Tune")
            self.powered_tune_btn.setText("Stop Tone" if payload else "Powered Tune")
            self.rf_power.setEnabled(not payload and self.radio.power == "on")
        elif kind == "tuning":
            self.tune_btn.setEnabled(not payload and self.radio.connected)
            self._set_on_air(payload or self.radio.tx)
            if payload:
                self._show_tuner(2)
        elif kind == "status":
            text, level = payload
            if level == "error" and not self.radio.connected and self.radio.running:
                self._last_connection_error = text
            elif text:
                self.statusBar().showMessage(text, 5000)
        elif kind == "radio":
            lo, hi = self.radio.freq_limits
            self.freq.blockSignals(True)
            self.freq.setRange(lo / 1000.0, hi / 1000.0)
            self.freq.blockSignals(False)
            self._radio_info = "%s · CI-V %02Xh" % (payload["name"], payload["civ_address"])
            self.info_label.setText(self._radio_info)
        elif kind == "power":
            self._set_controls_enabled(self.radio.connected and payload == "on")
            if payload == "standby":
                self.smeter.setValue(0)
                self.smeter.setFormat("standby")
        elif kind == "remote_power_setting":
            pass                                  # logged only; its effect on the LAN is unclear
        elif kind == "connected":
            if not payload:
                self._dsp_state = {}
                for timer in self.dsp_timers.values():
                    timer.stop()
            self._set_controls_enabled(payload and self.radio.power == "on")
            if payload:
                self.connect_btn.setText("Disconnect")
            else:
                self.smeter.setValue(0)
                self.smeter.setFormat("—")
                self.info_label.setText("Ready · Enter a radio address and connect")
                self.ptt_btn.setChecked(False)
                self._style_tx(False)
                self._set_on_air(False)
                self.po_meter.setValue(0)
                self.po_meter.setFormat("Output —")
                self.swr_meter.setValue(10)
                self.swr_meter.setFormat("SWR —")
                self.rf_power_label.setText("—")
                self.comp_label.setText("—")
                self.att_btn.setChecked(False)
                self.comp_btn.setChecked(False)
                self.tuner_label.setText("Tuner: —")
                self.restore_btn.setEnabled(False)
                self._show_pending_restores()
                if not self.radio.running:
                    self.connect_btn.setText("Connect")
        elif kind == "stats":
            if payload.get("connected"):
                self.info_label.setText("%s · RTT %.0f ms · audio lost %d" % (
                    getattr(self, "_radio_info", ""), payload.get("rtt_ms", 0), payload.get("audio_lost", 0)))
        elif kind == "stopped":
            if not self.radio.running:
                self.connect_btn.setText("Connect")
                self._set_controls_enabled(False)
        elif kind == "recording":
            # Started or stopped through the API (or by max_seconds). Events are
            # queued: skip one that no longer matches the recording state.
            active = self.radio.recording_path() is not None
            if bool(payload.get("active")) == active and self.rec_btn.isChecked() != active:
                self._show_recording(payload)
        elif kind == "sink_failed":
            if payload == "monitor":
                self.monitor_enable.blockSignals(True)
                self.monitor_enable.setChecked(False)
                self.monitor_enable.blockSignals(False)
            elif payload == "card":
                self.audio_enable.blockSignals(True)
                self.audio_enable.setChecked(False)
                self.audio_enable.blockSignals(False)
            elif payload == "file":
                self.rec_btn.blockSignals(True)
                self.rec_btn.setChecked(False)
                self.rec_btn.setText("● Record")
                self.rec_btn.blockSignals(False)
                self._rec_started = None
        elif kind == "rig_clients":
            n = payload[0]
            if self.rigctld is not None:
                self.rig_status.setText("Listening on %s:%d — %d client%s"
                                        % (self.rigctld.host, self.rigctld.port, n, "" if n == 1 else "s"))
        elif kind == "ptt":
            self.ptt_btn.setChecked(payload)
        elif kind == "tx":
            self._style_tx(payload)
            self._set_on_air(payload or self.radio._tuning)
        elif kind == "data_mod":
            self._show_data_mod(payload)
        elif kind == "tx_source_failed":
            self.tx_enable.blockSignals(True)
            self.tx_enable.setChecked(False)
            self.tx_enable.blockSignals(False)
        elif kind == "rig_refused":
            self.statusBar().showMessage("rigctl: %s" % payload, 8000)
        elif kind == "rig_command":
            self.statusBar().showMessage("rigctl: %s" % payload, 3000)

        if kind in ("dsp", "rig", "radio", "connected", "power", "ptt", "tx", "tuning", "tuner", "low_tune"):
            self._show_dsp()
            self._update_data_tx_controls()
        if kind in ("status", "connected", "stopped", "power"):
            self._refresh_connection_state()

    def _tick(self, *_):
        if self.log_box.isVisible():
            self._refresh_log()
        self._refresh_connection_state()
        self._refresh_mod_controls()
        self._check_quicktune()
        if self.radio.recording_seconds() is not None and self._rec_started is not None:
            wall = time.monotonic() - self._rec_started
            self.rec_label.setText("Recording  %02d:%02d:%02d" % (wall // 3600, wall % 3600 // 60, wall % 60)
                                   + ("" if self.radio.connected else "  (waiting for audio)"))
        lvl = self.radio.tx_level()
        self.tx_level.setValue(int(100 * min(1.0, lvl)) if lvl is not None else 0)
        stats = self.radio.audio_stats()
        if stats:
            self.audio_stats.setText("buffer %.0f ms   clock trim %+.0f ppm   underruns %d"
                                     % (stats["buffer_ms"], stats["trim_ppm"], stats["underruns"]))
        elif not self.audio_enable.isChecked():
            self.audio_stats.setText("")

    def closeEvent(self, ev):
        QApplication.instance().removeEventFilter(self)
        self._space_release()
        self._save_settings()
        if self.rigctld is not None:
            self.rigctld.stop()
        if self.api is not None:
            self.api.stop()
        self.service.shutdown()
        super().closeEvent(ev)


def run(argv, log_path=None):
    app = QApplication(argv)
    app.setApplicationName("Icom Remote")
    w = MainWindow(log_path=log_path)
    w.show()
    return app.exec()
