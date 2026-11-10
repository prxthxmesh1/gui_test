import sys
import time
import math
import queue
import argparse
import csv
import os
import uuid
from pathlib import Path
import socket
from datetime import datetime

import serial

from PySide6.QtCore import (
    Qt, QThread, Signal, QTimer, QSize
)
from PySide6.QtGui import (
    QPainter, QColor, QPen, QBrush
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFrame,
    QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QGridLayout, QScrollArea, QStackedWidget,
    QCheckBox, QMessageBox, QSizePolicy, QSlider, QComboBox
)

SERIAL_PORT = "/dev/serial0"
BAUD_RATE = 115200

TELEMETRY_TIMEOUT = 3.0
RF_GENERATOR_IP = "192.168.10.10"
RF_GENERATOR_PORT = 5025
GENERATOR_UI_MIN = -20
GENERATOR_UI_MAX = 12
GENERATOR_RESET_DBM = -5

BACKGROUND = "#F8FAFC"
CARD_COLOR = "#FFFFFF"
TEXT_COLOR = "#0B2D5B"
MUTED_COLOR = "#526C8D"
BLUE = "#1876C6"
GREEN = "#15803D"
ORANGE = "#F59E0B"
RED = "#DC3545"

def parse_telemetry(line):

    if not line.startswith("PA,"):
        return None

    result = {}

    for element in line.split(",")[1:]:
        if "=" not in element:
            continue

        key, value = element.split("=", 1)

        try:
            result[key] = int(value.strip())
        except ValueError:
            continue

    required = {
        "ms",
        "conn",
        "valid",
        "adc_valid",
        "enable",
        "alarm_in"
    }

    if not required.issubset(result):
        return None

    return result

def forward_dbm_to_watts(dbm, rf_active):
    if rf_active is False:
        return 0.0
    if rf_active is not True or dbm is None:
        return None
    try:
        value = float(dbm)
        if not math.isfinite(value) or not (-120.0 <= value <= 60.0):
            return None
        return 10.0 ** ((value - 30.0) / 10.0)
    except (TypeError, ValueError, OverflowError):
        return None

class CsvSessionLogger:
    CLINICAL_FIELDS = [
        "timestamp", "session_id", "role", "operator", "patient_id", "language",
        "event", "timer_setting_sec", "remaining_sec", "so24_temp_c", "so24_valid",
        "power_w", "power_dbm", "rf_measurement_valid", "pa_command_state",
        "rf_generator_reported_on", "pump_command_state", "comment"
    ]
    ENGINEER_FIELDS = CLINICAL_FIELDS + [
        "stm32_ms", "conn", "valid", "adc_valid", "rf_valid", "fwd_mdBm",
        "refl_mdBm", "vswr", "current_mA", "voltage_mV", "temp_mC", "alarm",
        "fwd_mV", "refl_mV", "isense_mV", "tsense_mV", "alarm_out",
        "enable", "alarm_in", "reset", "so24_temp_mC", "so24_raw", "pump_on",
        "so24_calibrated", "generator_setpoint_dbm", "pump_rpm"
    ]

    def __init__(self, base_dir, session_id):
        root = Path(base_dir).expanduser()
        (root / "clinical").mkdir(parents=True, exist_ok=True)
        (root / "engineering").mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        stem = f"MWA_{stamp}_{session_id}"
        self.clinical_path = root / "clinical" / (stem + "_clinical.csv")
        self.engineering_path = root / "engineering" / (stem + "_engineering.csv")
        self.clinical_file = None
        self.engineering_file = None
        try:
            self.clinical_file = self.clinical_path.open("x", newline="", encoding="utf-8")
            self.engineering_file = self.engineering_path.open("x", newline="", encoding="utf-8")
            self.clinical_writer = csv.DictWriter(self.clinical_file, fieldnames=self.CLINICAL_FIELDS, extrasaction="ignore")
            self.engineering_writer = csv.DictWriter(self.engineering_file, fieldnames=self.ENGINEER_FIELDS, extrasaction="ignore")
            self.clinical_writer.writeheader()
            self.engineering_writer.writeheader()
            self.clinical_file.flush()
            self.engineering_file.flush()
        except Exception:
            self.close()
            raise

    def write(self, row):
        self.clinical_writer.writerow(row)
        self.engineering_writer.writerow(row)
        self.clinical_file.flush()
        self.engineering_file.flush()

    def close(self):
        for handle in (self.clinical_file, self.engineering_file):
            if handle and not handle.closed:
                handle.close()

def calculate_vswr(forward_dbm, reflected_dbm):
    try:
        forward = float(forward_dbm)
        reflected = float(reflected_dbm)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(forward) and math.isfinite(reflected)):
        return None
    if not (-120.0 <= forward <= 60.0 and -120.0 <= reflected <= 60.0):
        return None
    if reflected >= forward:
        return None
    gamma = 10.0 ** ((reflected - forward) / 20.0)
    if not (0.0 <= gamma < 1.0):
        return None
    result = (1.0 + gamma) / (1.0 - gamma)
    return result if math.isfinite(result) else None

class SerialWorker(QThread):

    telemetry_received = Signal(dict)
    connection_changed = Signal(bool)
    acknowledgement = Signal(str)
    error_message = Signal(str)

    def __init__(self, port, baud, demo=False):
        super().__init__()

        self.port = port
        self.baud = baud
        self.demo = demo
        self.doctor_demo_enable = False

        self.running = True
        self.tx_queue = queue.Queue()

    def send_command(self, command):

        if command in ("DISABLE", "REQUEST_ON", "HEARTBEAT", "PUMP_ON", "PUMP_OFF"):
            self.tx_queue.put(command + "\n")
            return True
        return False

    def stop(self):
        self.running = False

    def run(self):
        if self.demo:
            self.run_demo()
            return

        while self.running:
            try:
                with serial.Serial(
                    self.port,
                    self.baud,
                    timeout=0.2,
                    write_timeout=0.5
                ) as uart:

                    self.connection_changed.emit(True)

                    while self.running:

                        try:
                            while True:
                                command = self.tx_queue.get_nowait()
                                uart.write(command.encode("ascii"))
                        except queue.Empty:
                            pass

                        raw = uart.readline()

                        if not raw.endswith(b"\n"):
                            continue

                        line = raw.decode(
                            "ascii",
                            errors="replace"
                        ).strip()

                        if line.startswith(("ACK,", "EVENT,")):
                            self.acknowledgement.emit(line)
                            continue

                        packet = parse_telemetry(line)

                        if packet is not None:
                            self.telemetry_received.emit(packet)

            except (serial.SerialException, OSError) as exc:

                retained = []
                while True:
                    try:
                        queued = self.tx_queue.get_nowait()
                    except queue.Empty:
                        break
                    if queued.strip() not in ("PUMP_ON", "PUMP_OFF"):
                        retained.append(queued)
                for queued in retained:
                    self.tx_queue.put(queued)
                self.connection_changed.emit(False)
                self.error_message.emit(str(exc))

                for _ in range(10):
                    if not self.running:
                        break
                    time.sleep(0.2)

        self.connection_changed.emit(False)

    def run_demo(self):
        self.connection_changed.emit(True)
        start = time.monotonic()
        self.demo_pump_on = 0
        self.demo_pa_enabled = False
        self.demo_rf_active = False

        while self.running:
            t = time.monotonic() - start

            data = {
                "ms": int(t * 1000),
                "conn": 1,
                "valid": 1,
                "adc_valid": 1,
                # Simulated meter data only. Not a calibrated measurement.
                "fwd_mdBm": 30000 if (self.demo_rf_active and self.demo_pa_enabled) else 0,
                "refl_mdBm": 14000 if (self.demo_rf_active and self.demo_pa_enabled) else 0,
                "rf_valid": 1 if (self.demo_rf_active and self.demo_pa_enabled) else 0,
                "temp_mC": int(
                    32000 + 1500 * math.sin(t / 5)
                ),
                "so24_temp_mC": int(29500 + 2700 * math.sin(t / 8)),
                "so24_valid": 1,
                "so24_raw": 1915,
                "pump_on": self.demo_pump_on,
                "current_mA": 120,
                "voltage_mV": 32000,
                "alarm": 0,
                "fwd_mV": 100,
                "refl_mV": 50,
                "isense_mV": 25,
                "tsense_mV": 2100,
                "alarm_out": 0,
                "enable": 0 if self.demo_pa_enabled else 1,
                "alarm_in": 0 if self.demo_pa_enabled else 1,
                "reset": 0
            }

            self.telemetry_received.emit(data)

            try:
                while True:
                    cmd = self.tx_queue.get_nowait()
                    if cmd.strip() == "DISABLE":
                        self.demo_pa_enabled = False
                        self.acknowledgement.emit("ACK,DISABLE,DEMO_ONLY")
                    elif cmd.strip() == "REQUEST_ON":
                        if self.demo_pump_on and self.doctor_demo_enable:
                            self.demo_pa_enabled = True
                            self.acknowledgement.emit("ACK,REQUEST_ON,ENABLED,DEMO_ONLY")
                        else:
                            self.acknowledgement.emit("ACK,REQUEST_ON,DENIED,PUMP_OFF")
                    elif cmd.strip() == "PUMP_ON":
                        self.demo_pump_on = 1
                        self.acknowledgement.emit("ACK,PUMP_ON,ON,DEMO_ONLY")
                    elif cmd.strip() == "PUMP_OFF":
                        self.demo_pump_on = 0
                        self.acknowledgement.emit("ACK,PUMP_OFF,OFF,DEMO_ONLY")
            except queue.Empty:
                pass

            self.msleep(500)

        self.connection_changed.emit(False)

class GeneratorWorker(QThread):
    state_changed = Signal(bool, str)
    level_changed = Signal(float)
    output_changed = Signal(bool)
    error_message = Signal(str)

    def __init__(self, ip=RF_GENERATOR_IP, port=RF_GENERATOR_PORT, demo=False):
        super().__init__()
        self.ip, self.port, self.demo = ip, port, demo
        self.running = True
        self.commands = queue.Queue()
        self.demo_level = float(GENERATOR_UI_MIN)
        self._last_output = False

    def set_power(self, level):
        if GENERATOR_UI_MIN <= level <= GENERATOR_UI_MAX:
            self.commands.put(("level", float(level)))
            return True
        return False

    def set_output(self, enabled):

        self.commands.put(("output", bool(enabled)))
        return True

    def stop(self):
        self.running = False

    @staticmethod
    def query(sock, cmd):
        sock.sendall((cmd + "\n").encode("ascii"))
        chunks = bytearray()
        while not chunks.endswith(b"\n"):
            part = sock.recv(4096)
            if not part:
                raise ConnectionError("SCPI connection closed")
            chunks.extend(part)
            if len(chunks) > 8192:
                raise ValueError("SCPI response too long")
        return chunks.decode("ascii", errors="replace").strip()

    @staticmethod
    def write(sock, cmd):
        sock.sendall((cmd + "\n").encode("ascii"))

    def run(self):
        if self.demo:
            self.state_changed.emit(True, "DEMO — no RF hardware")
            self.level_changed.emit(self.demo_level)
            self.output_changed.emit(False)
            while self.running:
                try:
                    action, value = self.commands.get(timeout=0.25)
                except queue.Empty:
                    continue
                if action == "level":
                    self.demo_level = value
                    self.level_changed.emit(value)
                elif action == "output":
                    self._last_output = bool(value)
                    self.output_changed.emit(self._last_output)
            self.state_changed.emit(False, "Disconnected")
            return

        while self.running:
            try:
                with socket.create_connection((self.ip, self.port), timeout=3) as sock:
                    sock.settimeout(3)
                    idn = self.query(sock, "*IDN?")
                    if "SMCV100B" not in idn.upper():
                        raise RuntimeError("Unexpected instrument: " + idn[:65])

                    self.state_changed.emit(True, "SMCV100B connected")
                    self.output_changed.emit(self.query(sock, "OUTP:STAT?").strip() in ("1", "+1"))
                    self.level_changed.emit(float(self.query(sock, "SOUR:POW:LEV:IMM:AMPL?")))
                    last_poll = time.monotonic()
                    while self.running:
                        try:
                            action, value = self.commands.get(timeout=0.15)
                        except queue.Empty:
                            action = None
                        if action == "level":

                            deferred = []
                            while True:
                                try:
                                    a, v = self.commands.get_nowait()
                                except queue.Empty:
                                    break
                                if a == "level":
                                    value = v
                                else:
                                    deferred.append((a, v))
                            for item in deferred:
                                self.commands.put(item)
                            if GENERATOR_UI_MIN <= value <= GENERATOR_UI_MAX:
                                self.write(sock, f"SOUR:POW:LEV:IMM:AMPL {value:.1f}")
                                actual = float(self.query(sock, "SOUR:POW:LEV:IMM:AMPL?"))
                                self.level_changed.emit(actual)
                                if abs(actual - value) > 0.05:
                                    self.error_message.emit("Generator rejected requested power level")
                        elif action == "output":

                            self.write(sock, "OUTP:STAT ON" if value else "OUTP:STAT OFF")
                            actual = self.query(sock, "OUTP:STAT?").strip()
                            if actual not in ("0", "+0", "1", "+1"):
                                raise RuntimeError("Unrecognized RF output response: " + actual)
                            state = actual in ("1", "+1")
                            self.output_changed.emit(state)
                            if state != value:
                                self.error_message.emit("RF output command not confirmed by generator")
                        if time.monotonic() - last_poll >= 1.5:
                            self.output_changed.emit(self.query(sock, "OUTP:STAT?").strip() in ("1", "+1"))
                            self.level_changed.emit(float(self.query(sock, "SOUR:POW:LEV:IMM:AMPL?")))
                            last_poll = time.monotonic()
            except (OSError, RuntimeError, ValueError) as exc:
                self.state_changed.emit(False, "Generator disconnected")
                self.error_message.emit(str(exc))

                while True:
                    try:
                        self.commands.get_nowait()
                    except queue.Empty:
                        break
                for _ in range(10):
                    if not self.running:
                        break
                    self.msleep(200)
        self.state_changed.emit(False, "Disconnected")

class PowerSwitch(QWidget):

    off_requested = Signal()
    on_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setFixedSize(180, 48)
        self.pending_on = False

    def set_pending(self, pending):
        self.pending_on = bool(pending)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#CBDAED"))
        painter.drawRoundedRect(8, 6, 164, 36, 18, 18)

        knob_x = 136 if self.pending_on else 14
        painter.setBrush(QColor("#F59E0B" if self.pending_on else "#FFFFFF"))
        painter.drawEllipse(knob_x, 10, 28, 28)
        painter.setPen(QColor("#244365"))
        font = painter.font()
        font.setPointSize(10)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(48, 29, "OFF")
        painter.drawText(111, 29, "ON")
        painter.end()

    def mouseReleaseEvent(self, event):

        if event.button() != Qt.LeftButton:
            return
        if self.pending_on:
            self.set_pending(False)
            self.off_requested.emit()
        else:
            self.on_requested.emit()
        event.accept()

class MetricCard(QFrame):

    def __init__(self, name, unit, source):
        super().__init__()

        self.setObjectName("MetricCard")
        self.setMinimumHeight(68)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(2)

        self.name = QLabel(name)
        self.name.setObjectName("MetricTitle")

        value_row = QHBoxLayout()
        value_row.setSpacing(6)

        self.value = QLabel("—")
        self.value.setObjectName("MetricValue")

        self.unit = QLabel(unit)
        self.unit.setObjectName("MetricUnit")

        value_row.addWidget(self.value)
        value_row.addWidget(self.unit)
        value_row.addStretch()

        self.source = QLabel(source)
        self.source.setObjectName("MetricSource")

        layout.addWidget(self.name)
        layout.addLayout(value_row)
        layout.addWidget(self.source)

    def set_reading(self, value):
        self.value.setText(str(value))

    def clear(self):
        self.value.setText("—")

class DiagnosticRow(QFrame):

    def __init__(self, name, pin, unit=""):
        super().__init__()

        self.setObjectName("DiagnosticRow")
        self.setMinimumHeight(43)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 5, 12, 5)

        label = QLabel(name)
        label.setMinimumWidth(145)
        label.setStyleSheet(
            "font-weight:bold;font-size:13px;"
        )

        pin_label = QLabel(pin)
        pin_label.setStyleSheet(
            "color:#244365;font-size:12px;"
        )

        self.value = QLabel("—" + unit)
        self.value.setAlignment(
            Qt.AlignRight | Qt.AlignVCenter
        )
        self.value.setMinimumWidth(115)
        self.value.setStyleSheet(
            "color:#244365;"
            "font-weight:bold;font-size:13px;"
        )

        row.addWidget(label, 2)
        row.addWidget(pin_label, 2)
        row.addWidget(self.value, 1)

    def set_value(self, value):
        self.value.setText(str(value))

class PowerAmplifierGUI(QMainWindow):

    def __init__(self, port, demo=False):
        super().__init__()

        self.demo = demo
        self.port = port

        self.serial_connected = False
        self.last_packet_time = 0.0
        self.status_message_until = 0.0
        self.pending_on_deadline = 0.0
        self.commanded_on = False
        self.exit_pending = False
        self.role = None
        self.operator = ""
        self.patient_id = ""
        self.language = "English"
        self.session_id = None
        self.logger = None
        self.last_telemetry = {}
        self.last_good_sensor = False
        self.logging_failed = False
        self.session_ended = False
        self.cycle_outcome = None
        self.timer_setting_sec = 0
        self.pending_treatment_start = False
        self.current_stage = "INITIALIZE / SYSTEM CHECK"
        self._active_popup = None
        self._popup_keys = set()
        self.timer_deadline = None
        self.timer_elapsed = False
        self.timer_last_shown = -1
        self.fault_latched = False
        self.fault_reason = ""
        self.warning_key = None
        self.last_warning_logged = None
        self.shutdown_confirmed = False
        self.pump_reported_on = None
        self.pump_pending = None
        self.pump_pending_deadline = 0.0
        self.doctor_demo_pump = False
        self.doctor_demo_applicator = False
        self.doctor_auto_start_pending = False
        self.doctor_pa_wait_deadline = 0.0
        self.doctor_pa_prepared = False
        self.doctor_confirm_deadline = 0.0

        self.setWindowTitle(
            "Microwave Ablation"
        )

        self.resize(800, 480)
        self.setMinimumSize(700, 420)

        self.build_ui()
        self.apply_styles()

        self.worker = SerialWorker(
            self.port,
            BAUD_RATE,
            demo=self.demo
        )

        self.worker.telemetry_received.connect(
            self.update_telemetry
        )
        self.worker.connection_changed.connect(
            self.update_connection
        )
        self.worker.acknowledgement.connect(
            self.show_acknowledgement
        )
        self.worker.error_message.connect(
            self.show_error
        )

        self.worker.start()
        self.generator_connected = False
        self.generator_rf_on = None
        self.generator_worker = GeneratorWorker(demo=self.demo)
        self.generator_worker.state_changed.connect(self.update_generator_state)
        self.generator_worker.level_changed.connect(self.update_generator_level)
        self.generator_worker.output_changed.connect(self.update_generator_output)
        self.generator_worker.error_message.connect(self.generator_error)
        self.generator_worker.start()

        self.timeout_timer = QTimer(self)
        self.timeout_timer.timeout.connect(
            self.check_timeout
        )
        self.timeout_timer.start(250)
        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(self.send_heartbeat)
        self.heartbeat_timer.start(1000)
        self.treatment_timer = QTimer(self)
        self.treatment_timer.timeout.connect(self.update_treatment_timer)
        self.treatment_timer.start(100)

    def build_ui(self):
        self.pages = QStackedWidget()
        self.setCentralWidget(self.pages)
        self.login_page = QWidget()
        self.main_page = QWidget()
        self.monitor_page = QWidget()
        self.diagnostics_page = QWidget()
        self.doctor_page = QWidget()
        for page in (self.login_page, self.main_page, self.monitor_page, self.diagnostics_page, self.doctor_page):
            self.pages.addWidget(page)
        self.build_login_page()
        self.build_main_page()
        self.build_monitor_page()
        self.build_diagnostics_page()
        self.build_doctor_page()
        self.pages.setCurrentIndex(0)

    def build_login_page(self):
        outer = QVBoxLayout(self.login_page)
        outer.setContentsMargins(30, 14, 30, 14)
        outer.setSpacing(12)

        top = QHBoxLayout()
        heading = QLabel("SAMEER Medical Tech   |   Microwave Ablation")
        heading.setObjectName("PageTitle")
        top.addWidget(heading, 1)
        self.login_exit_button = QPushButton("EXIT  ✕")
        self.login_exit_button.setObjectName("ExitButton")
        self.login_exit_button.clicked.connect(self.request_exit)
        top.addWidget(self.login_exit_button)
        outer.addLayout(top)

        outer.addStretch(1)
        title = QLabel("Select User Role")
        title.setStyleSheet("font-size:24px;font-weight:bold;color:#166BC0;")
        title.setAlignment(Qt.AlignCenter)
        outer.addWidget(title)

        subheading = QLabel("Choose a language, then tap Doctor or Engineer to continue")
        subheading.setAlignment(Qt.AlignCenter)
        subheading.setWordWrap(True)
        outer.addWidget(subheading)

        row = QHBoxLayout()
        language_label = QLabel("Language / भाषा")
        row.addWidget(language_label)
        self.language_combo = QComboBox()
        self.language_combo.addItems(["English", "Hindi / हिन्दी"])
        self.language_combo.setMinimumHeight(44)
        row.addWidget(self.language_combo, 1)
        outer.addLayout(row)

        role_row = QHBoxLayout()
        role_row.setSpacing(14)
        self.doctor_role_button = QPushButton("DOCTOR")
        self.engineer_role_button = QPushButton("ENGINEER")
        for button in (self.doctor_role_button, self.engineer_role_button):
            button.setObjectName("RoleLoginButton")
            button.setMinimumHeight(94)
            role_row.addWidget(button, 1)
        self.doctor_role_button.setToolTip("Open Doctor page without a password")
        self.engineer_role_button.setToolTip("Open Engineer pages without a password")
        self.doctor_role_button.clicked.connect(lambda: self.login_as("doctor"))
        self.engineer_role_button.clicked.connect(lambda: self.login_as("engineer"))
        outer.addLayout(role_row)

        self.login_message = QLabel(
            "Doctor: treatment page only  |  Engineer: treatment, monitoring and diagnostics\n"
            "Both clinical and engineering CSV logs are saved automatically."
        )
        self.login_message.setObjectName("FooterMessage")
        self.login_message.setAlignment(Qt.AlignCenter)
        self.login_message.setWordWrap(True)
        outer.addWidget(self.login_message)
        outer.addWidget(QLabel("IEC 60601-1 / IEC 60601-1-2 design references (not certified)  |  © SAMEER · MeitY · Government of India"))
        outer.addStretch(1)

    def login_as(self, role):
        if self.role is not None or self.exit_pending:
            return
        if role not in ("doctor", "engineer"):
            return
        session_id = uuid.uuid4().hex[:12]
        try:
            logger = CsvSessionLogger(
                os.environ.get("MWA_LOG_DIR", str(Path.home() / "MWA_Logs")),
                session_id,
            )
        except OSError as exc:
            self.login_message.setText("Unable to create clinical and engineering CSV files: " + str(exc))
            return

        self.session_id = session_id
        self.logger = logger
        self.role = role
        self.operator = "Doctor (unidentified)" if role == "doctor" else "Engineer (unidentified)"
        self.patient_id = ""
        self.language = "Hindi" if self.language_combo.currentIndex() == 1 else "English"
        self._popup_keys.clear()
        self.cycle_outcome = None
        self.timer_elapsed = False
        self.timer_setting_sec = 0
        self.timer_value.setText("00:00")
        self.doctor_demo_pump = False
        self.doctor_demo_applicator = False
        self.doctor_auto_start_pending = False
        self.doctor_pa_prepared = False
        self.doctor_confirm_deadline = 0.0
        self.worker.doctor_demo_enable = bool(role == "doctor" and self.demo)
        self.engineer_nav.setVisible(role == "engineer")
        self.engineer_generator_card.setVisible(role == "engineer")
        self.mode_label.setText("DOCTOR MODE" if role == "doctor" else "ENGINEER MODE")
        self.doctor_power_controls.setVisible(role == "doctor")
        if role == "engineer":
            self.apply_role_layout()
        self.apply_language()
        self.pages.setCurrentIndex(4 if role == "doctor" else 1)
        self.update_flow_stage()
        self.refresh_doctor_view()
        self.log_event("LOGIN", comment="Prototype role-only login; identity not verified")

    def apply_role_layout(self):
        doctor = self.role == "doctor"
        self.treatment_page_layout.setContentsMargins(
            13 if doctor else 12, 9 if doctor else 7,
            13 if doctor else 12, 9 if doctor else 7,
        )
        self.treatment_page_layout.setSpacing(10 if doctor else 7)
        self.treatment_page_content.setStyleSheet("""
            QLabel#PageTitle { font-size: 24px; font-weight: bold; }
            QLabel#FocusValue { font-size: 31px; font-weight: bold; color: #166BC0; }
            QLabel#DoctorHeading { font-size: 16px; font-weight: bold; }
            QLabel#FlowStep { font-size: 11px; padding: 6px; font-weight: bold; }
            QLabel#WarningBanner { font-size: 13px; font-weight: bold; }
            QLabel#FooterMessage { font-size: 11px; }
            QLabel#StandardsFooter { font-size: 9px; }
            QPushButton { font-size: 14px; padding: 9px 11px; }
            QPushButton#GeneratorRFSwitch, QPushButton#PumpSwitch {
                font-size: 15px; font-weight: bold;
            }
        """ if doctor else "")
        for button in (self.timer_minus, self.timer_plus,
                       self.start_button, self.stop_button,
                       self.pump_switch, self.doctor_rf_switch):
            button.setMinimumHeight(47 if doctor else 40)
        for button in self.doctor_power_controls.findChildren(QPushButton):
            button.setMinimumHeight(39 if doctor else 33)
        self.timer_value.setMinimumWidth(116 if doctor else 0)
        self.ntc_value.setMinimumHeight(45 if doctor else 0)
        self.doctor_power_value.setMinimumHeight(45 if doctor else 0)
        self.treatment_timer_card.setMinimumHeight(108 if doctor else 0)
        self.doctor_temperature_card.setMinimumHeight(112 if doctor else 0)
        self.doctor_power_card.setMinimumHeight(112 if doctor else 0)

    def apply_language(self):
        hindi = self.language == "Hindi"
        self.page_title_label.setText("माइक्रोवेव एब्लेशन" if hindi else "Microwave Ablation")
        self.timer_heading.setText("उपचार समय (0–6 मिनट)" if hindi else "Operation Timer (0–6 min)")
        self.so24_heading.setText("तापमान (SO24)" if hindi else "Temperature (SO24)")
        self.power_heading.setText("पावर" if hindi else "Power")
        self.pump_heading.setText("पंप ON / OFF" if hindi else "Pump ON / OFF")
        self.pa_heading.setText("PA ON / OFF" if hindi else "PA ON / OFF")
        self.rf_heading.setText("RF आउटपुट ON / OFF" if hindi else "RF Output ON / OFF")
        self.start_button.setText("शुरू करें" if hindi else "START")
        self.stop_button.setText("बंद करें" if hindi else "STOP")
        self.update_flow_stage()
        self.refresh_doctor_view()

    def navigation_button(self, title, destination):
        button = QPushButton(title)
        button.setObjectName("NavButton")
        def navigate():
            if self.role != "engineer" and destination in (2, 3):
                return
            self.pages.setCurrentIndex(destination)
        button.clicked.connect(navigate)
        button.setMinimumHeight(32)
        return button

    def build_main_page(self):
        scroller = QScrollArea()
        scroller.setWidgetResizable(True)
        scroller.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        content.setObjectName("TreatmentPageContent")
        self.treatment_page_content = content
        scroller.setWidget(content)
        page_layout = QVBoxLayout(self.main_page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.addWidget(scroller)
        outer = QVBoxLayout(content)
        self.treatment_page_layout = outer
        outer.setContentsMargins(12, 7, 12, 7)
        outer.setSpacing(7)
        header = QHBoxLayout()
        self.page_title_label = QLabel("Microwave Ablation")
        self.page_title_label.setObjectName("PageTitle")
        self.page_title_label.setStyleSheet("color: #0B2D5B;")
        self.mode_label = QLabel("LOGIN REQUIRED")
        self.mode_label.setObjectName("RFBadge")
        self.rf_badge = QLabel("PA UNKNOWN")
        self.rf_badge.setObjectName("RFBadge")
        self.exit_button = QPushButton("EXIT  ✕")
        self.exit_button.setObjectName("ExitButton")
        self.exit_button.clicked.connect(self.request_exit)
        header.addWidget(self.page_title_label)
        header.addStretch()
        header.addWidget(self.mode_label)
        header.addWidget(self.rf_badge)
        self.logout_button = QPushButton("LOGOUT")
        self.logout_button.setObjectName("NavButton")
        self.logout_button.clicked.connect(self.logout_to_login)
        header.addWidget(self.logout_button)
        header.addWidget(self.exit_button)
        outer.addLayout(header)

        flow = QHBoxLayout()
        flow.setSpacing(4)
        self.flow_labels = []
        for caption in ("1  SYSTEM CHECK", "2  STANDBY", "3  CONFIGURATION", "4  TREATMENT", "5  COMPLETE"):
            step = QLabel(caption)
            step.setObjectName("FlowStep")
            step.setAlignment(Qt.AlignCenter)
            step.setMinimumHeight(29)
            self.flow_labels.append(step)
            flow.addWidget(step, 1)
        outer.addLayout(flow)
        notice_row = QHBoxLayout()
        self.warning_banner = QLabel("Monitoring standby · pump flow/speed not verified")
        self.warning_banner.setObjectName("WarningBanner")
        self.warning_banner.setWordWrap(True)
        notice_row.addWidget(self.warning_banner, 1)
        self.reset_fault_button = QPushButton("RESET WARNING")
        self.reset_fault_button.setEnabled(False)
        self.reset_fault_button.clicked.connect(self.reset_fault)
        notice_row.addWidget(self.reset_fault_button)
        self.reset_cycle_button = QPushButton("RESET TREATMENT")
        self.reset_cycle_button.setObjectName("NavButton")
        self.reset_cycle_button.clicked.connect(self.reset_treatment_cycle)
        notice_row.addWidget(self.reset_cycle_button)
        outer.addLayout(notice_row)

        timer_card = QFrame()
        self.treatment_timer_card = timer_card
        timer_card.setObjectName("ControlCard")
        timer_box = QVBoxLayout(timer_card)
        timer_box.setContentsMargins(12, 7, 12, 7)
        self.timer_heading = QLabel("Operation Timer (0–6 min)")
        self.timer_heading.setObjectName("DoctorHeading")
        timer_box.addWidget(self.timer_heading)
        timer_row = QHBoxLayout()
        self.timer_value = QLabel("00:00")
        self.timer_value.setObjectName("FocusValue")
        self.timer_value.setAlignment(Qt.AlignCenter)
        timer_row.addWidget(self.timer_value)
        self.timer_minus = QPushButton("−10 s")
        self.timer_minus.setMinimumHeight(40)
        self.timer_minus.clicked.connect(lambda: self.change_timer_setting(-10))
        self.timer_plus = QPushButton("+10 s")
        self.timer_plus.setMinimumHeight(40)
        self.timer_plus.clicked.connect(lambda: self.change_timer_setting(+10))
        timer_row.addWidget(self.timer_minus)
        timer_row.addWidget(self.timer_plus)
        self.start_button = QPushButton("START")
        self.start_button.setObjectName("StartAction")
        self.start_button.clicked.connect(self.start_treatment_timer)
        timer_row.addWidget(self.start_button)
        self.stop_button = QPushButton("STOP")
        self.stop_button.setObjectName("StopAction")
        self.stop_button.clicked.connect(self.stop_treatment_timer)
        timer_row.addWidget(self.stop_button)
        timer_box.addLayout(timer_row)
        self.timer_note = QLabel("Set time first → enable PA → press START to request RF. STOP requests both OFF.")
        self.timer_note.setObjectName("FooterMessage")
        timer_box.addWidget(self.timer_note)
        outer.addWidget(timer_card)

        readings = QHBoxLayout()
        temp_card = QFrame()
        temp_card.setObjectName("ControlCard")
        temp_layout = QVBoxLayout(temp_card)
        temp_layout.setContentsMargins(12, 7, 12, 7)
        self.so24_heading = QLabel("Temperature (SO24)")
        self.so24_heading.setObjectName("DoctorHeading")
        self.ntc_value = QLabel("— °C")
        self.ntc_value.setObjectName("FocusValue")
        self.ntc_status = QLabel("Waiting for sensor")
        self.ntc_status.setObjectName("FooterMessage")
        temp_layout.addWidget(self.so24_heading)
        temp_layout.addWidget(self.ntc_value)
        temp_layout.addWidget(self.ntc_status)
        power_card = QFrame()
        power_card.setObjectName("ControlCard")
        power_layout = QVBoxLayout(power_card)
        power_layout.setContentsMargins(12, 7, 12, 7)
        self.power_heading = QLabel("Power")
        self.power_heading.setObjectName("DoctorHeading")
        self.doctor_power_value = QLabel("— W")
        self.doctor_power_value.setObjectName("FocusValue")
        self.power_note = QLabel("Measured PA forward power; 0 W when RF is confirmed OFF")
        self.power_note.setObjectName("FooterMessage")
        power_layout.addWidget(self.power_heading)
        power_layout.addWidget(self.doctor_power_value)
        power_layout.addWidget(self.power_note)
        self.doctor_power_controls = QWidget()
        power_controls = QHBoxLayout(self.doctor_power_controls)
        power_controls.setContentsMargins(0, 2, 0, 0)
        self.doctor_power_setpoint = QLabel("Generator: — dBm")
        self.doctor_power_setpoint.setObjectName("FooterMessage")
        power_controls.addWidget(self.doctor_power_setpoint)
        for change in (-3, -1, 1, 3):
            b = QPushButton(f"{change:+d}")
            b.setMinimumHeight(33)
            b.setToolTip("Generator input adjustment (dBm), not direct PA watts")
            b.clicked.connect(lambda _checked=False, d=change: self.change_generator_level(d))
            power_controls.addWidget(b)
        power_layout.addWidget(self.doctor_power_controls)
        self.doctor_temperature_card = temp_card
        self.doctor_power_card = power_card
        readings.addWidget(temp_card, 1)
        readings.addWidget(power_card, 1)
        outer.addLayout(readings)

        generator = QFrame()
        generator.setObjectName("ControlCard")
        gen_box = QVBoxLayout(generator)
        gen_box.setContentsMargins(14, 8, 14, 8)
        gen_box.setSpacing(6)
        gen_head = QHBoxLayout()
        gen_head.addWidget(QLabel("▣  R&S SMCV100B  –  RF Generator"))
        gen_head.addStretch()
        self.generator_connection = QLabel("●  LAN: Connecting...")
        gen_head.addWidget(self.generator_connection)
        gen_box.addLayout(gen_head)

        self.generator_output = QLabel("RF: UNKNOWN")
        self.generator_output.setObjectName("GeneratorRFStatus")
        gen_box.addWidget(self.generator_output)
        gen_row = QHBoxLayout()
        self.generator_level = None
        for label, delta in (("−3", -3), ("−1", -1)):
            button = QPushButton(label)
            button.setMinimumHeight(42)
            button.clicked.connect(lambda _checked=False, change=delta: self.change_generator_level(change))
            gen_row.addWidget(button, 1)
        self.generator_value = QLabel("— dBm")
        self.generator_value.setAlignment(Qt.AlignCenter)
        self.generator_value.setObjectName("FocusValue")
        self.generator_value.setMinimumWidth(115)
        self.generator_value.setStyleSheet("background: #E7F2FF; border: 2px solid #2E86EB; border-radius: 8px; padding: 5px;")
        gen_row.addWidget(self.generator_value, 3)
        for label, delta in (("+1", 1), ("+3", 3)):
            button = QPushButton(label)
            button.setMinimumHeight(42)
            button.clicked.connect(lambda _checked=False, change=delta: self.change_generator_level(change))
            gen_row.addWidget(button, 1)
        gen_box.addWidget(QLabel("RF Generator Power (dBm)"))
        gen_box.addLayout(gen_row)
        slider_row = QHBoxLayout()
        slider_row.addWidget(QLabel("−20"))
        self.generator_slider = QSlider(Qt.Horizontal)
        self.generator_slider.setRange(GENERATOR_UI_MIN, GENERATOR_UI_MAX)
        self.generator_slider.setSingleStep(1)
        self.generator_slider.setPageStep(3)
        self.generator_slider.setValue(GENERATOR_UI_MIN)
        self.generator_slider.setEnabled(False)
        self.generator_slider.sliderReleased.connect(self.commit_generator_slider)
        self.generator_slider.valueChanged.connect(self.preview_generator_slider)
        slider_row.addWidget(self.generator_slider, 1)
        slider_row.addWidget(QLabel("+12 dBm"))
        gen_box.addLayout(slider_row)
        self.generator_limit_label = QLabel(
            "Minimum: −20 dBm   |   Maximum: +12 dBm   |   Readback from generator"
        )
        self.generator_limit_label.setObjectName("FooterMessage")
        gen_box.addWidget(self.generator_limit_label)
        self.engineer_generator_card = generator
        outer.addWidget(generator)

        controls = QFrame()
        self.treatment_controls_card = controls
        controls.setObjectName("ControlCard")
        controls_row = QHBoxLayout(controls)
        controls_row.setContentsMargins(10, 7, 10, 7)
        controls_row.setSpacing(10)
        pump_col = QVBoxLayout()
        self.pump_heading = QLabel("Pump ON / OFF")
        self.pump_heading.setObjectName("DoctorHeading")
        self.pump_switch = QPushButton("OFF    ●    ON")
        self.pump_switch.setObjectName("PumpSwitch")
        self.pump_switch.setCheckable(True)
        self.pump_switch.setMinimumHeight(40)
        self.pump_switch.setEnabled(False)
        self.pump_switch.clicked.connect(self.toggle_pump)
        self.pump_value = QLabel("Unknown")
        self.pump_value.setObjectName("FooterMessage")
        pump_col.addWidget(self.pump_heading)
        pump_col.addWidget(self.pump_switch)
        pump_col.addWidget(self.pump_value)
        controls_row.addLayout(pump_col, 1)
        pa_col = QVBoxLayout()
        self.pa_heading = QLabel("PA ON / OFF")
        self.pa_heading.setObjectName("DoctorHeading")
        self.power_switch = PowerSwitch()
        self.power_switch.off_requested.connect(self.request_rf_off)
        self.power_switch.on_requested.connect(self.request_rf_on)
        pa_col.addWidget(self.pa_heading)
        pa_col.addWidget(self.power_switch)
        self.off_button = QPushButton("PA OFF")
        self.off_button.setObjectName("OffButton")
        self.off_button.clicked.connect(self.request_rf_off)
        pa_col.addWidget(self.off_button)
        controls_row.addLayout(pa_col, 1)
        rf_col = QVBoxLayout()
        self.rf_heading = QLabel("RF Output (START / OFF)")
        self.rf_heading.setObjectName("DoctorHeading")
        self.doctor_rf_switch = QPushButton("OFF    ●    ON")
        self.doctor_rf_switch.setObjectName("GeneratorRFSwitch")
        self.doctor_rf_switch.setCheckable(True)
        self.doctor_rf_switch.setMinimumHeight(40)
        self.doctor_rf_switch.setEnabled(False)
        self.doctor_rf_switch.clicked.connect(self.toggle_generator_rf)
        self.doctor_rf_status = QLabel("Unknown")
        self.doctor_rf_status.setObjectName("FooterMessage")
        rf_col.addWidget(self.rf_heading)
        rf_col.addWidget(self.doctor_rf_switch)
        rf_col.addWidget(self.doctor_rf_status)
        controls_row.addLayout(rf_col, 1)
        outer.addWidget(controls)
        self.control_status = QLabel("PA control awaiting STM32 authorization")
        self.control_status.setObjectName("FooterMessage")
        outer.addWidget(self.control_status)
        footer = QHBoxLayout()
        self.engineer_nav = self.navigation_button("Page 2  ›", 2)
        footer.addWidget(self.engineer_nav)
        footer.addStretch()
        self.i2c_status = QLabel("I²C: Unknown")
        self.adc_status = QLabel("ADC: Unknown")
        footer.addWidget(self.i2c_status)
        footer.addWidget(self.adc_status)
        outer.addLayout(footer)
        self.message = QLabel("Waiting for STM32 telemetry")
        self.message.setObjectName("FooterMessage")
        outer.addWidget(self.message)
        self.standards_footer = QLabel(
            "IEC 60601-1 / IEC 60601-1-2: design references, NOT certification  |  "
            "© SAMEER · MeitY · Government of India  |  Engineering prototype"
        )
        self.standards_footer.setObjectName("StandardsFooter")
        self.standards_footer.setAlignment(Qt.AlignCenter)
        self.standards_footer.setWordWrap(True)
        outer.addWidget(self.standards_footer)

    # Dedicated Doctor view. Engineer's original pages are intentionally unchanged.
    def build_doctor_page(self):
        outer = QVBoxLayout(self.doctor_page)
        outer.setContentsMargins(10, 7, 10, 5)
        outer.setSpacing(7)
        self.doctor_page.setObjectName("DoctorPage")

        header = QFrame()
        header.setObjectName("DoctorHeader")
        hdr = QHBoxLayout(header)
        hdr.setContentsMargins(11, 4, 8, 4)
        title = QLabel("⌁  Microwave Ablation")
        title.setObjectName("DoctorBrand")
        hdr.addWidget(title, 3)
        self.doctor_stage = QLabel("Current State: System Check")
        self.doctor_stage.setObjectName("DoctorStage")
        self.doctor_stage.setAlignment(Qt.AlignCenter)
        hdr.addWidget(self.doctor_stage, 3)
        hdr.addWidget(QLabel("Doctor"), 1)
        logout = QPushButton("LOGOUT")
        logout.setObjectName("DoctorNav")
        logout.clicked.connect(self.logout_to_login)
        hdr.addWidget(logout)
        exit_btn = QPushButton("EXIT ✕")
        exit_btn.setObjectName("DoctorExit")
        exit_btn.clicked.connect(self.request_exit)
        hdr.addWidget(exit_btn)
        outer.addWidget(header)

        self.doctor_alert = QLabel("SYSTEM CHECK · Pump and applicator simulation only")
        self.doctor_alert.setObjectName("DoctorAlert")
        self.doctor_alert.setWordWrap(True)
        self.doctor_alert.setMinimumHeight(34)
        outer.addWidget(self.doctor_alert)

        core = QHBoxLayout()
        core.setSpacing(7)
        left = QVBoxLayout()
        left.setSpacing(7)
        tcard = QFrame()
        tcard.setObjectName("DoctorCard")
        tl = QVBoxLayout(tcard)
        tl.setContentsMargins(10, 8, 10, 8)
        timer_title = QLabel("◷  Operation Timer")
        timer_title.setStyleSheet("font-size:17px;font-weight:bold;color:#0B2D5B;")
        tl.addWidget(timer_title)
        tm = QHBoxLayout()
        self.doctor_timer = QLabel("00:00")
        self.doctor_timer.setObjectName("DoctorTimer")
        self.doctor_timer.setAlignment(Qt.AlignCenter)
        self.doctor_timer.setMinimumHeight(90)
        self.doctor_timer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # Explicit widget styling avoids the parent-card QLabel rule masking
        # the timer background and text on the Raspberry Pi Qt build.
        self.doctor_timer.setStyleSheet(
            "QLabel { background-color:#075280; color:#FFFFFF; "
            "border:2px solid #338BC0; border-radius:10px; "
            "font-size:40px; font-weight:900; padding:5px; }"
        )
        tm.addWidget(self.doctor_timer, 3)
        tbuttons = QVBoxLayout()
        for caption, delta in (("− 10 s", -10), ("+ 10 s", 10)):
            b = QPushButton(caption)
            b.setObjectName("DoctorAdjust")
            b.setMinimumHeight(35)
            b.clicked.connect(lambda _checked=False, d=delta: self.change_timer_setting(d))
            tbuttons.addWidget(b)
        tm.addLayout(tbuttons, 1)
        tl.addLayout(tm)
        left.addWidget(tcard, 2)

        tempcard = QFrame()
        tempcard.setObjectName("DoctorCard")
        temp = QHBoxLayout(tempcard)
        temp.setContentsMargins(11, 7, 11, 7)
        temp.addWidget(QLabel("♨  Temperature (SO24)"))
        self.doctor_temp = QLabel("— °C")
        self.doctor_temp.setObjectName("DoctorTemp")
        self.doctor_temp.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.doctor_temp.setStyleSheet("font-size:27px;font-weight:bold;color:#0B3866;")
        temp.addWidget(self.doctor_temp, 1)
        left.addWidget(tempcard, 1)
        core.addLayout(left, 4)

        pcard = QFrame()
        pcard.setObjectName("DoctorCard")
        pl = QVBoxLayout(pcard)
        pl.setContentsMargins(10, 8, 10, 8)
        pl.addWidget(QLabel("☷  Set Power (Generator)"))
        self.doctor_set_power = QLabel("— dBm")
        self.doctor_set_power.setObjectName("DoctorSetPower")
        self.doctor_set_power.setAlignment(Qt.AlignCenter)
        self.doctor_set_power.setStyleSheet(
            "background-color:#D6EDFF;color:#063D62;"
            "border-radius:8px;font-size:30px;font-weight:900;"
        )
        pl.addWidget(self.doctor_set_power, 2)
        adjust = QHBoxLayout()
        adjust.setSpacing(3)
        for delta in (-3, -1, 1, 3):
            button = QPushButton(f"{delta:+d}")
            button.setObjectName("DoctorSmallAdjust")
            button.setToolTip("Generator level adjustment in dBm")
            button.clicked.connect(lambda _checked=False, d=delta: self.change_generator_level(d))
            adjust.addWidget(button)
        pl.addLayout(adjust)
        # Watts are measured at the PA, not a calibrated generator setpoint.
        watts = QHBoxLayout()
        for label in ("−10 W", "+10 W"):
            b = QPushButton(label)
            b.setObjectName("DoctorAdjust")
            b.setEnabled(False)
            b.setToolTip("Requires a calibrated, feedback-controlled PA power setpoint; not available")
            watts.addWidget(b)
        pl.addLayout(watts)
        core.addWidget(pcard, 3)

        delivered = QFrame()
        delivered.setObjectName("DoctorDeliveredCard")
        dl = QVBoxLayout(delivered)
        dl.setContentsMargins(9, 8, 9, 8)
        dl.addWidget(QLabel("ϟ  Delivered Power"))
        self.doctor_delivered = QLabel("— W")
        self.doctor_delivered.setObjectName("DoctorDelivered")
        self.doctor_delivered.setAlignment(Qt.AlignCenter)
        self.doctor_delivered.setStyleSheet(
            "background-color:#045E57;color:#FFFFFF;border-radius:12px;"
            "font-size:45px;font-weight:900;"
        )
        dl.addWidget(self.doctor_delivered, 1)
        core.addWidget(delivered, 4)
        outer.addLayout(core, 1)

        self.doctor_lock = QLabel("LOCKED · Complete pre-treatment checks")
        self.doctor_lock.setObjectName("DoctorLock")
        self.doctor_lock.setAlignment(Qt.AlignCenter)
        outer.addWidget(self.doctor_lock)

        controls = QHBoxLayout()
        controls.setSpacing(7)
        self.doctor_pump_button = QPushButton("Pump  OFF")
        self.doctor_pump_button.setObjectName("DoctorToggle")
        self.doctor_pump_button.setCheckable(True)
        self.doctor_pump_button.clicked.connect(self.toggle_doctor_sim_pump)
        controls.addWidget(self.doctor_pump_button, 2)
        self.doctor_applicator_button = QPushButton("Applicator  NOT CONNECTED")
        self.doctor_applicator_button.setObjectName("DoctorToggle")
        self.doctor_applicator_button.setCheckable(True)
        self.doctor_applicator_button.clicked.connect(self.toggle_doctor_sim_applicator)
        controls.addWidget(self.doctor_applicator_button, 3)
        self.doctor_start_button = QPushButton("▶  START")
        self.doctor_start_button.setObjectName("DoctorStart")
        self.doctor_start_button.clicked.connect(self.doctor_start_sequence)
        controls.addWidget(self.doctor_start_button, 3)
        self.doctor_stop_button = QPushButton("■  STOP")
        self.doctor_stop_button.setObjectName("DoctorStop")
        self.doctor_stop_button.clicked.connect(self.doctor_stop_sequence)
        controls.addWidget(self.doctor_stop_button, 2)
        for i in range(controls.count()):
            widget = controls.itemAt(i).widget()
            if widget is not None:
                widget.setMinimumHeight(50)
        outer.addLayout(controls)

        actions = QHBoxLayout()
        self.doctor_mode_note = QLabel("SIMULATED pump/applicator · Real RF START locked")
        self.doctor_mode_note.setObjectName("DoctorNote")
        actions.addWidget(self.doctor_mode_note, 1)
        doctor_reset = QPushButton("RESET TREATMENT")
        doctor_reset.setObjectName("DoctorNav")
        doctor_reset.clicked.connect(self.reset_treatment_cycle)
        actions.addWidget(doctor_reset)
        fault_reset = QPushButton("RESET WARNING")
        fault_reset.setObjectName("DoctorNav")
        fault_reset.clicked.connect(self.reset_fault)
        actions.addWidget(fault_reset)
        outer.addLayout(actions)
        footer = QLabel("IEC 60601-1 / IEC 60601-1-2: design references, NOT certification  |  © SAMEER · MeitY · Government of India  |  Prototype")
        footer.setObjectName("DoctorFooter")
        footer.setAlignment(Qt.AlignCenter)
        outer.addWidget(footer)

        self.doctor_page.setStyleSheet("""
        QWidget#DoctorPage { background: #EFF6FF; color:#0B2D5B; font-family:'DejaVu Sans'; font-size:12px; }
        QFrame#DoctorHeader { background:#0B3262; border-radius:9px; }
        QFrame#DoctorHeader QLabel { color:white; background:transparent; font-weight:bold; }
        QLabel#DoctorBrand { font-size:19px; }
        QLabel#DoctorStage { background:#2365A2; border:1px solid #8DC6FF; border-radius:11px; padding:7px; font-size:14px; }
        QLabel#DoctorAlert { background:#FFF2D6; color:#76420B; border:1px solid #E5AE45; border-radius:9px; padding:7px 11px; font-size:14px; font-weight:bold; }
        QFrame#DoctorCard { background:#F9FCFF; border:1px solid #98BDE9; border-radius:12px; }
        QFrame#DoctorCard QLabel { background:transparent; font-weight:bold; }
        QLabel#DoctorTimer { background:#075280; color:white; border-radius:10px; font-size:36px; padding:7px; }
        QLabel#DoctorTemp { font-size:25px; color:#0B3866; }
        QLabel#DoctorSetPower { background:#D6EDFF; border-radius:8px; color:#063D62; font-size:29px; }
        QFrame#DoctorDeliveredCard { background:#057D72; border:2px solid #27BDA5; border-radius:13px; }
        QFrame#DoctorDeliveredCard QLabel { background:transparent; color:white; font-weight:bold; }
        QLabel#DoctorDelivered { background:#045E57; border-radius:12px; font-size:43px; }
        QLabel#DoctorLock { background:#E3F1FF; border:1px solid #A8C5E8; border-radius:9px; padding:6px; color:#075582; font-weight:bold; }
        QPushButton#DoctorAdjust, QPushButton#DoctorSmallAdjust, QPushButton#DoctorNav { background:#1677B9; border:1px solid #095A98; border-radius:8px; color:white; font-weight:bold; padding:5px; }
        QPushButton#DoctorSmallAdjust { min-width:30px; font-size:16px; }
        QPushButton#DoctorAdjust:disabled { background:#B5C7D8; color:#405D76; border-color:#8EA9BF; }
        QPushButton#DoctorToggle { background:#6C8098; border:1px solid #4A6780; border-radius:11px; color:white; font-weight:bold; font-size:14px; padding:5px; }
        QPushButton#DoctorToggle:checked { background:#16864C; border-color:#0C6A34; }
        QPushButton#DoctorStart { background:#149C48; border:2px solid #0E7C34; border-radius:11px; font-weight:bold; font-size:17px; color:white; }
        QPushButton#DoctorStop, QPushButton#DoctorExit { background:#CC273A; border:1px solid #A21829; border-radius:10px; color:white; font-weight:bold; font-size:15px; }
        QLabel#DoctorFooter { color:#456B91; font-size:9px; }
        QLabel#DoctorNote { color:#87570F; font-size:12px; font-weight:bold; }
        """)

    def toggle_doctor_sim_pump(self, checked):
        if self.timer_deadline is not None or self.pending_treatment_start or self.doctor_auto_start_pending:
            self.doctor_pump_button.setChecked(self.doctor_demo_pump)
            self.notify_popup("PUMP_ACTIVE", "Treatment running", "Cannot change simulated pump during a treatment cycle.")
            return
        self.doctor_demo_pump = bool(checked)
        # In --demo only, mirror the manual simulation into simulated STM32 telemetry.
        if self.demo:
            self.worker.send_command("PUMP_ON" if checked else "PUMP_OFF")
        self.log_event("DOCTOR_SIM_PUMP", comment="SIMULATION ONLY " + str(checked))
        self.refresh_doctor_view()

    def toggle_doctor_sim_applicator(self, checked):
        if self.timer_deadline is not None or self.pending_treatment_start or self.doctor_auto_start_pending:
            self.doctor_applicator_button.setChecked(self.doctor_demo_applicator)
            self.notify_popup("APP_ACTIVE", "Treatment running", "Cannot change simulated applicator during a treatment cycle.")
            return
        self.doctor_demo_applicator = bool(checked)
        self.log_event("DOCTOR_SIM_APPLICATOR", comment="SIMULATION ONLY " + str(checked))
        self.refresh_doctor_view()

    def doctor_real_interlocks(self):
        """Hardware-reported, *not* touchscreen-simulated, readiness.

        These mandatory fields are not supplied by the current STM32 firmware;
        therefore real Doctor START remains disabled until firmware/hardware
        independently validates these measurements and reports them.
        """
        p = self.last_telemetry
        fresh = (self.serial_connected and self.last_packet_time > 0 and
                 time.monotonic() - self.last_packet_time <= TELEMETRY_TIMEOUT)
        if not fresh:
            return False, "STM32 telemetry is unavailable or stale"
        if p.get("applicator_connected") != 1:
            return False, "Applicator hardware connection not verified"
        if p.get("pump_cover_closed") != 1:
            return False, "Pump cover hardware interlock not verified"
        if p.get("coolant_flow_ok") != 1:
            return False, "Actual coolant flow not verified"
        if p.get("pump_on") != 1:
            return False, "Pump ON command state not reported by STM32"
        if p.get("so24_valid") != 1 or not self.last_good_sensor:
            return False, "SO24 temperature monitoring not valid"
        if self.active_fault(p)[0] is not None:
            return False, "Existing PA, temperature or VSWR monitoring fault"
        return True, "Verified hardware interlocks"

    def doctor_start_sequence(self):
        """Two-press Doctor workflow. Live use requires actual hardware interlocks.

        Press 1 requests PA enable. Press 2 requests RF ON ONLY after a
        confirmed PA state, valid monitoring, and repeated safety checks.
        """
        if self.role != "doctor":
            return
        if self.timer_deadline is not None or self.pending_treatment_start:
            return
        if self.cycle_outcome or self.fault_latched or self.logging_failed:
            return
        if self.doctor_auto_start_pending:
            self.set_status("Preparing system; await PA confirmation")
            return
        if not (0 < self.timer_setting_sec <= 360):
            self.notify_popup("TIMER_NOT_SET", "Set treatment time", "Choose a duration using +10 s first.")
            return
        if not self.serial_connected or not self.generator_connected or self.generator_rf_on is not False:
            self.notify_popup("DOCTOR_LINK", "System check", "STM32 and generator communication must be available; generator RF must be OFF.")
            return
        if not self.last_good_sensor:
            self.notify_popup("DOCTOR_SENSOR", "Monitoring unavailable", "Temperature sensor monitoring must be valid.")
            return
        if self.demo:
            if not self.doctor_demo_pump:
                self.notify_popup("DOCTOR_PUMP_FIRST", "Pump required", "Switch the simulated pump ON first.")
                return
            if not self.doctor_demo_applicator:
                self.notify_popup("DOCTOR_APP_SECOND", "Applicator required", "Confirm the simulated applicator first.")
                return
            if self.pump_reported_on is not True:
                self.notify_popup("DOCTOR_PUMP_TELEMETRY", "Pump check pending", "Await the simulated pump command status.")
                return
        else:
            verified, reason = self.doctor_real_interlocks()
            if not verified:
                self.notify_popup("DOCTOR_HW_INTERLOCK", "Treatment not ready", reason, True)
                return

        # Second press: only after PA was acknowledged and confirmed by telemetry.
        if self.doctor_pa_prepared:
            if time.monotonic() >= self.doctor_confirm_deadline:
                self.doctor_cancel_preparation("Confirmation timed out")
                return
            p = self.last_telemetry
            if not (self.commanded_on and p.get("enable") == 0 and p.get("alarm_in") == 0):
                self.doctor_cancel_preparation("PA enable state was lost")
                return
            if self.active_fault(p)[0] is not None:
                self.doctor_cancel_preparation("Monitoring fault detected")
                return
            self.doctor_pa_prepared = False
            self.doctor_confirm_deadline = 0.0
            self.log_event("DOCTOR_SECOND_PRESS_RF_REQUEST", comment="Confirmed PA ready; RF request")
            self.start_treatment_timer()
            self.refresh_doctor_view()
            return

        # First press: request PA only. Never request RF until a separate press.
        self.doctor_auto_start_pending = True
        self.doctor_pa_wait_deadline = time.monotonic() + 5.0
        self.log_event("DOCTOR_FIRST_PRESS_PA_REQUEST", comment="DEMO" if self.demo else "VERIFIED HARDWARE")
        self.request_rf_on()
        self.refresh_doctor_view()

    def doctor_cancel_preparation(self, reason):
        self.doctor_auto_start_pending = False
        self.doctor_pa_prepared = False
        self.doctor_confirm_deadline = 0.0
        self.request_all_rf_off("DOCTOR_PREPARATION_CANCELLED")
        self.set_status(reason + "; PA/RF OFF requested", 7.0)
        self.notify_popup("DOCTOR_PREPARATION_CANCEL", "Preparation cancelled", reason + ". Confirm PA and RF outputs are OFF before retrying.", True)
        self.refresh_doctor_view()

    def check_doctor_pa_start(self):
        if not (self.doctor_auto_start_pending or self.doctor_pa_prepared):
            return
        if self.fault_latched or self.cycle_outcome:
            self.doctor_cancel_preparation("Fault detected")
            return
        if self.demo:
            valid = self.doctor_demo_pump and self.doctor_demo_applicator and self.pump_reported_on is True
        else:
            valid, _ = self.doctor_real_interlocks()
        if not valid:
            self.doctor_cancel_preparation("Interlock status lost")
            return
        if self.generator_rf_on is not False or not self.serial_connected or not self.generator_connected:
            self.doctor_cancel_preparation("RF output or communication state changed")
            return
        if self.active_fault(self.last_telemetry)[0] is not None:
            self.doctor_cancel_preparation("Monitoring fault detected")
            return
        if self.doctor_pa_prepared:
            if time.monotonic() >= self.doctor_confirm_deadline:
                self.doctor_cancel_preparation("Second START confirmation timed out")
            return
        p = self.last_telemetry
        if self.commanded_on and p.get("enable") == 0 and p.get("alarm_in") == 0:
            self.doctor_auto_start_pending = False
            self.doctor_pa_prepared = True
            self.doctor_confirm_deadline = time.monotonic() + 15.0
            self.log_event("DOCTOR_PA_READY_AWAIT_SECOND_PRESS")
            self.refresh_doctor_view()
        elif time.monotonic() > self.doctor_pa_wait_deadline:
            self.doctor_cancel_preparation("PA enable was not confirmed")

    def doctor_stop_sequence(self):
        self.doctor_auto_start_pending = False
        self.doctor_pa_prepared = False
        self.doctor_confirm_deadline = 0.0
        if self.timer_deadline is not None or self.pending_treatment_start:
            self.stop_treatment_timer()
        else:
            self.request_all_rf_off("DOCTOR_STOP")
        self.refresh_doctor_view()

    def refresh_doctor_view(self):
        if not hasattr(self, "doctor_timer"):
            return
        remain = (max(0, math.ceil(self.timer_deadline - time.monotonic()))
                  if self.timer_deadline is not None else self.timer_setting_sec)
        self.doctor_timer.setText(self.format_duration(remain if not self.cycle_outcome else 0))
        self.doctor_timer.repaint()
        self.doctor_set_power.setText(
            f"{self.generator_level:+.1f} dBm" if self.generator_level is not None else "— dBm")
        w = self.get_forward_watts()
        self.doctor_delivered.setText(f"{w:.1f} W" if w is not None else "— W")
        t = self.last_telemetry.get("so24_temp_mC")
        self.doctor_temp.setText(
            f"{t / 1000:.2f} °C" if isinstance(t, int) and self.last_telemetry.get("so24_valid") == 1 else "— °C")
        self.doctor_pump_button.setChecked(self.doctor_demo_pump)
        self.doctor_pump_button.setText("Pump  ON · SIM" if self.doctor_demo_pump else "Pump  OFF · SIM")
        self.doctor_applicator_button.setChecked(self.doctor_demo_applicator)
        self.doctor_applicator_button.setText(
            "Applicator  CONNECTED · SIM" if self.doctor_demo_applicator else "Applicator  NOT CONNECTED")
        if self.fault_latched:
            banner = "FAULT · " + self.fault_reason + " · RF shutdown requested"
        elif self.cycle_outcome == "COMPLETE":
            banner = "TIMER COMPLETE · Confirm RF and PA are OFF before reset"
        elif self.cycle_outcome == "STOPPED":
            banner = "TREATMENT STOPPED · Confirm RF and PA are OFF before reset"
        elif self.timer_deadline is not None:
            banner = "TREATMENT ACTIVE · Monitor temperature, VSWR and coolant flow"
        elif self.doctor_pa_prepared:
            banner = "System prepared · Press CONFIRM START to begin"
        elif self.doctor_auto_start_pending:
            banner = "Preparing system · Checking PA enable confirmation"
        elif not self.doctor_demo_pump:
            banner = "1 / 3 · Turn on pump (SIMULATED control only)"
        elif not self.doctor_demo_applicator:
            banner = "2 / 3 · Confirm applicator connection (SIMULATED control only)"
        elif self.timer_setting_sec == 0:
            banner = "3 / 3 · Set treatment time (10 s to 6 min)"
        else:
            banner = ("READY (DEMO) · Simulated PA → RF → timer" if self.demo else
                      "START requires verified hardware applicator, cover and coolant flow")
        # Do not overwrite the underlying safety banner or conceal latched warnings.
        if self.fault_latched:
            banner += " · " + self.warning_banner.text()[:90]
        self.doctor_alert.setText(banner)
        hw_verified = False
        if not self.demo:
            hw_verified, _ = self.doctor_real_interlocks()
        ready = ((self.doctor_demo_pump and self.doctor_demo_applicator) if self.demo else hw_verified)
        ready = (ready and self.timer_setting_sec > 0 and not self.fault_latched and
                 not self.cycle_outcome and self.timer_deadline is None and
                 not self.pending_treatment_start and not self.doctor_auto_start_pending)
        self.doctor_start_button.setEnabled(bool(ready))
        self.doctor_start_button.setText("✓  CONFIRM START" if self.doctor_pa_prepared else "▶  START")
        if self.demo:
            self.doctor_lock.setText("DEMO ONLY · Press START to prepare PA, then CONFIRM START for RF")
            self.doctor_mode_note.setText("SIMULATED pump / applicator · No patient use")
        else:
            self.doctor_lock.setText("LIVE START AVAILABLE · hardware interlocks verified" if hw_verified else
                                     "LIVE RF LOCKED · Hardware interlocks not verified")
            self.doctor_mode_note.setText("Manual pump/applicator toggles are visual simulations, not interlocks")
        self.doctor_stage.setText("Current State: " + self.current_stage.title())

    def build_monitor_page(self):
        outer = QVBoxLayout(self.monitor_page)
        outer.setContentsMargins(12, 9, 12, 9)
        outer.setSpacing(8)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("▥   PA Telemetry  |  3 × 3"))
        heading.addStretch()
        btn = QPushButton("EXIT ✕")
        btn.setObjectName("ExitButton")
        btn.clicked.connect(self.request_exit)
        logout = QPushButton("LOGOUT")
        logout.setObjectName("NavButton")
        logout.clicked.connect(self.logout_to_login)
        heading.addWidget(logout)
        heading.addWidget(btn)
        outer.addLayout(heading)
        definitions = [
            ("forward", "Forward Power", "dBm", "I²C Reg 245"),
            ("reflected", "Reflected Power", "dBm", "I²C Reg 247"),
            ("vswr", "VSWR", ":1", "Calculated from P_f / P_r"),
            ("voltage", "Supply Voltage", "V", "I²C Reg 251"),
            ("current", "Supply Current", "A", "I²C Reg 249"),
            ("temperature", "Temperature", "°C", "I²C Reg 253"),
            ("alarm", "Alarm", "", "I²C Reg 119"),
            ("i2c", "I²C Status", "", "Amplifier ↔ STM32"),
            ("uart", "UART Status", "", "STM32 ↔ Raspberry Pi"),
        ]
        grid = QGridLayout()
        grid.setSpacing(8)
        self.cards = {}
        for index, (key, title, unit, source) in enumerate(definitions):
            card = MetricCard(title, unit, source)
            self.cards[key] = card
            grid.addWidget(card, index // 3, index % 3)
        for i in range(3):
            grid.setColumnStretch(i, 1)
            grid.setRowStretch(i, 1)
        outer.addLayout(grid, 1)
        nav = QHBoxLayout()
        nav.addWidget(self.navigation_button("‹  Home", 1))
        nav.addStretch()
        nav.addWidget(self.navigation_button("Additional Data  ›", 3))
        outer.addLayout(nav)

    @staticmethod
    def format_duration(seconds):
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    def update_flow_stage(self):
        if not hasattr(self, "flow_labels"):
            return
        if self.fault_latched:
            index, name = 4, "FAULT / STOP REQUESTED"
        elif self.cycle_outcome == "STOPPED":
            index, name = 4, "TREATMENT STOPPED"
        elif self.cycle_outcome == "COMPLETE":
            index, name = 4, "ABLATION COMPLETE"
        elif self.timer_deadline is not None:
            index, name = 3, "TREATMENT ACTIVE"
        elif self.pending_treatment_start:
            index, name = 2, "STARTING RF — AWAITING READBACK"
        elif self.timer_setting_sec > 0:
            index, name = 2, "CONFIGURATION & SETUP"
        elif self.serial_connected and self.generator_connected:
            index, name = 1, "STANDBY"
        else:
            index, name = 0, "INITIALIZE / SYSTEM CHECK"
        self.current_stage = name
        if hasattr(self, "doctor_stage"):
            self.doctor_stage.setText("Current State: " + name.title())
        for i, step in enumerate(self.flow_labels):
            if i == index:
                step.setStyleSheet("background:#0EA5A5;color:white;border:1px solid #0F8290;border-radius:6px;font-weight:bold;")
            elif i < index:
                step.setStyleSheet("background:#DAF4EA;color:#166534;border:1px solid #8AD0AD;border-radius:6px;")
            else:
                step.setStyleSheet("background:#DCE9FC;color:#476589;border:1px solid #B7CAE6;border-radius:6px;")

    def notify_popup(self, key, title, message, serious=False):

        if key in self._popup_keys:
            return
        self._popup_keys.add(key)
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setIcon(QMessageBox.Critical if serious else QMessageBox.Warning)
        dialog.setText(message)
        dialog.setInformativeText("Acknowledge this notification. RF OFF requests must be independently verified.")
        dialog.setStandardButtons(QMessageBox.Ok)
        dialog.button(QMessageBox.Ok).setText("ACKNOWLEDGE")
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        self._active_popup = dialog
        dialog.open()

    def change_timer_setting(self, delta_seconds):
        if (self.timer_deadline is not None or self.pending_treatment_start
                or self.fault_latched or self.session_ended or self.cycle_outcome):
            self.set_status("Select RESET TREATMENT before configuring another cycle")
            return
        self.timer_setting_sec = max(0, min(360, self.timer_setting_sec + int(delta_seconds)))
        self.timer_value.setText(self.format_duration(self.timer_setting_sec))
        self.refresh_doctor_view()
        self._popup_keys.discard("TIMER_NOT_SET")
        self.update_flow_stage()
        self.log_event("TIMER_SETTING", comment=str(self.timer_setting_sec))

    def start_treatment_timer(self):
        if (self.role is None or self.session_ended or self.logging_failed
                or self.fault_latched or self.cycle_outcome):
            self.set_status("Reset the previous treatment or clear the fault before START")
            return
        if self.timer_deadline is not None or self.pending_treatment_start:
            return
        if not (0 < self.timer_setting_sec <= 360):
            self.set_status("TIMER NOT SET — choose treatment duration first")
            self.notify_popup("TIMER_NOT_SET", "Timer not set", "Set a treatment duration (10-second increments) before enabling PA or RF.")
            return
        if not self.serial_connected or not self.generator_connected or self.generator_rf_on is not False:
            self.notify_popup("PRECHECK_COMMS", "System check required", "Check STM32 UART and generator LAN. Generator RF must be confirmed OFF before START.")
            return
        if self.pump_reported_on is not True or not self.last_good_sensor:
            self.notify_popup("PRECHECK_COOLING", "Cooling check required", "Pump command and SO24 temperature are not verified. Motor operation and coolant flow also require physical verification.")
            return
        p = self.last_telemetry
        if not (self.commanded_on and p.get("enable") == 0 and p.get("alarm_in") == 0):
            self.notify_popup("PA_NOT_ENABLED", "PA not ready", "Enable the PA first, then wait for STM32 telemetry to report its enabled command state.")
            return
        if self.active_fault(p)[0] is not None:
            self.notify_popup("PRECHECK_FAULT", "Monitoring fault", "Resolve the monitoring fault before attempting START.", serious=True)
            return

        self.pending_treatment_start = True
        self.timer_minus.setEnabled(False)
        self.timer_plus.setEnabled(False)
        self.start_button.setEnabled(False)
        self.update_flow_stage()
        self.generator_worker.set_output(True)
        self.log_event("START_RF_ON_REQUEST")
        self.set_status("START: RF ON requested; waiting for generator readback")
        QTimer.singleShot(4500, self.check_pending_start)

    def check_pending_start(self):
        if self.pending_treatment_start:
            self.pending_treatment_start = False
            self.cycle_outcome = "STOPPED"
            self.timer_minus.setEnabled(False)
            self.timer_plus.setEnabled(False)
            self.start_button.setEnabled(False)
            self.timer_value.setText("00:00")
            self.log_event("TREATMENT_STOPPED", comment="RF ON readback timed out")
            self.request_all_rf_off("RF_ON_READBACK_TIMEOUT")
            self.update_flow_stage()
            self.notify_popup("RF_START_TIMEOUT", "TREATMENT STOPPED", "Generator RF ON readback did not arrive. PA/RF OFF requested; verify shutdown before resetting.", serious=True)

    def stop_treatment_timer(self):
        if self.timer_deadline is None and not self.pending_treatment_start:
            return
        self.timer_deadline = None
        self.pending_treatment_start = False
        self.timer_elapsed = False
        self.cycle_outcome = "STOPPED"
        self.timer_minus.setEnabled(False)
        self.timer_plus.setEnabled(False)
        self.start_button.setEnabled(False)
        self.timer_value.setText("00:00")
        self.log_event("TREATMENT_STOPPED", comment="Operator pressed STOP")
        self.request_all_rf_off("MANUAL_STOP")
        self.warning_banner.setText("TREATMENT STOPPED — PA/RF OFF requested; verify OFF state")
        self.update_flow_stage()
        self.notify_popup("CYCLE_STOPPED", "TREATMENT STOPPED",
                          "Operation stopped by operator. RF generator and PA OFF requested. "
                          "Verify hardware outputs are OFF before resetting.", serious=True)

    def update_treatment_timer(self):
        if self.timer_deadline is None:
            return
        remaining = max(0, math.ceil(self.timer_deadline - time.monotonic()))
        if remaining != self.timer_last_shown:
            self.timer_last_shown = remaining
            self.timer_value.setText(self.format_duration(remaining))
        if remaining == 0:

            if (not self.serial_connected or not self.generator_connected
                    or self.last_packet_time <= 0
                    or time.monotonic() - self.last_packet_time > TELEMETRY_TIMEOUT
                    or self.generator_rf_on is not True
                    or self.active_fault(self.last_telemetry)[0] is not None):
                self.emergency_stop("END_CHECK_FAILED", "Treatment end check failed or monitoring unverified")
                return
            self.timer_deadline = None
            self.timer_elapsed = True
            self.cycle_outcome = "COMPLETE"
            self.timer_minus.setEnabled(False)
            self.timer_plus.setEnabled(False)
            self.start_button.setEnabled(False)
            self.log_event("TIMER_EXPIRED")
            self.request_all_rf_off("TIMER_EXPIRED")
            self.warning_banner.setText("TIME COMPLETE — PA OFF / RF OFF requested; verify outputs")
            self.update_flow_stage()
            self.notify_popup("TIMER_EXPIRED", "ABLATION COMPLETE",
                              "Preset time elapsed without a GUI-detected stop. PA and generator "
                              "RF OFF have been requested, NOT independently verified. "
                              "Confirm shutdown, then use RESET TREATMENT for another cycle.")
            self.set_status("TIMER EXPIRED: RF generator OFF + PA DISABLE requested", 10)

    def show_warning(self, key, message, critical=False):
        if key != self.warning_key:
            self.warning_key = key
            self.log_event("WARNING" if not critical else "SAFETY_FAULT", comment=message)
        self.warning_banner.setText(message)
        if key not in ("NO_PUMP_SPEED_FEEDBACK",):
            self.notify_popup("WARN_" + key, "Treatment warning" if not critical else "TREATMENT STOPPED", message, serious=critical)
        self.warning_banner.setStyleSheet(
            "background:#B42335;color:white;border:2px solid #DC3545;"
            "border-radius:7px;padding:7px;font-weight:bold;"
            if critical else
            "background:#FFF1CC;color:#744500;border:1px solid #F59E0B;"
            "border-radius:7px;padding:7px;font-weight:bold;"
        )

    def emergency_stop(self, reason, message):
        if self.fault_latched:
            return

        self.fault_latched = True
        self.fault_reason = reason
        self.timer_deadline = None
        self.pending_treatment_start = False
        self.timer_elapsed = True
        self.cycle_outcome = "STOPPED"
        self.timer_value.setText("00:00")
        self.timer_minus.setEnabled(False)
        self.timer_plus.setEnabled(False)
        self.start_button.setEnabled(False)
        self.reset_fault_button.setEnabled(True)
        self.update_flow_stage()
        self.show_warning(reason, message + " — RF/PA OFF REQUESTED", critical=True)
        self.request_all_rf_off(reason)
        self.log_event("TREATMENT_STOP_FAULT", comment=message)
        self.set_status(message + "; RF OFF requested, verify hardware state", 15)

    def active_fault(self, p):
        if p.get("so24_valid") != 1 or not isinstance(p.get("so24_temp_mC"), int):
            return "SO24_INVALID", "SO24 temperature sensor invalid"
        ntc = p["so24_temp_mC"] / 1000
        if ntc > 60.0:
            return "SO24_OVER_60", "TEMPERATURE OVEREXCEED — SO24 above 60°C"
        if p.get("pump_on") != 1:
            return "PUMP_COMMAND_OFF", "Pump command OFF/unavailable during treatment"
        if p.get("conn") != 1 or p.get("valid") != 1:
            return "PA_MONITOR_INVALID", "PA monitoring invalid during treatment"
        pa_temp = p.get("temp_mC")
        if not isinstance(pa_temp, int):
            return "PA_TEMP_INVALID", "PA temperature reading unavailable"
        if self.generator_rf_on is True and p.get("enable") == 0 and p.get("alarm_in") == 0:
            if p.get("rf_valid") != 1:
                return "RF_METRIC_INVALID", "RF monitoring invalid during treatment"
            f, r = p.get("fwd_mdBm"), p.get("refl_mdBm")
            if not isinstance(f, int) or not isinstance(r, int):
                return "RF_METRIC_INVALID", "RF power measurements unavailable"
            pf = f / 1000
            pr = r / 1000

            if pf >= 0.0:
                v = calculate_vswr(pf, pr)
                if v is None:
                    return "VSWR_INVALID", "VSWR measurement invalid during RF output"
                if v > 2.0:
                    return "VSWR_OVER_2", "REFLECTED POWER OVERLOADED — VSWR above 2"
        return None, None

    def reset_fault(self):
        if not self.fault_latched or self.timer_deadline is not None:
            return
        if not self.serial_connected or not self.generator_connected:
            self.set_status("Cannot reset fault: hardware communication unavailable")
            return
        if not self.last_telemetry or self.active_fault(self.last_telemetry)[0] is not None:
            self.set_status("Cannot reset: fault condition is unresolved")
            return
        if self.generator_rf_on is not False or self.last_telemetry.get("enable") != 1:
            self.set_status("Cannot reset: RF and PA OFF not confirmed")
            return
        self.fault_latched = False
        self.fault_reason = ""
        self.timer_elapsed = False
        self.timer_minus.setEnabled(False if self.cycle_outcome else True)
        self.timer_plus.setEnabled(False if self.cycle_outcome else True)
        self.start_button.setEnabled(False if self.cycle_outcome else True)
        self.reset_fault_button.setEnabled(False)
        self.timer_value.setText("00:00" if self.cycle_outcome else self.format_duration(self.timer_setting_sec))
        self.warning_key = None
        self.warning_banner.setText("Fault reset locally — verify independent interlocks")
        self.warning_banner.setStyleSheet("")
        self.log_event("FAULT_RESET")
        self._popup_keys.clear()
        self.update_flow_stage()

    def outputs_off_reported(self):
        p = self.last_telemetry
        fresh = (self.last_packet_time > 0 and
                 time.monotonic() - self.last_packet_time <= TELEMETRY_TIMEOUT)
        return bool(self.serial_connected and self.generator_connected and fresh
                    and self.generator_rf_on is False
                    and p.get("enable") == 1 and p.get("alarm_in") == 1
                    and not self.pending_treatment_start and self.timer_deadline is None)

    def reset_treatment_cycle(self):
        if self.role is None or self.exit_pending:
            return
        if self.timer_deadline is not None or self.pending_treatment_start:
            self.notify_popup("RESET_ACTIVE", "Stop operation first",
                              "STOP treatment and wait for RF/PA OFF before resetting.", True)
            return
        if not self.outputs_off_reported():
            self.notify_popup("RESET_NOT_SAFE", "Reset blocked",
                              "Cannot reset until STM32 telemetry reports PA DISABLED and "
                              "generator readback reports RF OFF. Verify shutdown independently.", True)
            return
        if self.fault_latched:
            self.notify_popup("RESET_FAULT", "Fault must be cleared",
                              "Clear the physical fault and use RESET WARNING first. "
                              "Resetting the treatment cannot bypass a fault latch.", True)
            return
        if self.logging_failed:
            self.notify_popup("RESET_LOGGING", "Logging unavailable",
                              "Logging failure must be resolved before restarting.", True)
            return
        previous = self.cycle_outcome or "CANCELLED_BEFORE_START"
        self.log_event("TREATMENT_CYCLE_RESET", comment=previous)

        if self.generator_connected:
            self.generator_worker.set_power(GENERATOR_RESET_DBM)
            self.log_event("GENERATOR_SETPOINT_RESET_REQUEST", comment=f"{GENERATOR_RESET_DBM} dBm")
        self.timer_deadline = None
        self.pending_treatment_start = False
        self.doctor_auto_start_pending = False
        self.doctor_pa_prepared = False
        self.doctor_confirm_deadline = 0.0
        self.timer_setting_sec = 0
        self.timer_elapsed = False
        self.timer_last_shown = -1
        self.cycle_outcome = None
        self.timer_value.setText("00:00")
        self.timer_minus.setEnabled(True)
        self.timer_plus.setEnabled(True)
        self.start_button.setEnabled(True)
        self.warning_key = None
        self.warning_banner.setText("Ready for new cycle · Set treatment time · Verify cooling")
        self.warning_banner.setStyleSheet("")
        self._popup_keys.clear()
        self.doctor_power_value.setText("0.00 W")
        self.update_flow_stage()
        self.set_status("Treatment settings reset — ready to configure a new cycle")

    def logout_to_login(self):
        if self.role is None or self.exit_pending:
            return
        if self.timer_deadline is not None or self.pending_treatment_start:
            self.notify_popup("LOGOUT_ACTIVE", "Treatment active",
                              "STOP treatment and confirm PA/RF shutdown before logout.", True)
            return
        if self.fault_latched:
            self.notify_popup("LOGOUT_FAULT", "Fault is latched",
                              "Resolve the hardware fault and clear RESET WARNING before logging out.", True)
            return
        if not self.outputs_off_reported():
            self.notify_popup("LOGOUT_NOT_SAFE", "Logout blocked",
                              "Generator RF OFF and PA DISABLED are not both reported. "
                              "Verify shutdown before logging out.", True)
            return
        self.log_event("LOGOUT", comment="Role session ended, outputs reported off")
        if self.logger is not None:
            self.logger.close()
            self.logger = None
        self.session_id = None
        self.role = None
        self.worker.doctor_demo_enable = False
        self.doctor_demo_applicator = False
        self.doctor_demo_pump = False
        self.doctor_auto_start_pending = False
        self.doctor_pa_prepared = False
        self.doctor_confirm_deadline = 0.0
        self.operator = ""
        self.patient_id = ""
        self.cycle_outcome = None
        self.timer_setting_sec = 0
        self.timer_elapsed = False
        self.fault_latched = False
        self.fault_reason = ""
        self.reset_fault_button.setEnabled(False)
        self.timer_value.setText("00:00")
        self.timer_minus.setEnabled(True)
        self.timer_plus.setEnabled(True)
        self.start_button.setEnabled(True)
        self.warning_key = None
        self.warning_banner.setText("Monitoring standby · pump flow/speed not verified")
        self.warning_banner.setStyleSheet("")
        self._popup_keys.clear()
        self.pages.setCurrentIndex(0)
        self.update_flow_stage()

    def request_all_rf_off(self, reason):
        self.request_rf_off()
        if self.generator_connected:
            self.generator_worker.set_output(False)
        self.log_event("RF_OFF_REQUEST", reason)

    def get_forward_watts(self, packet=None):
        p = packet if packet is not None else self.last_telemetry

        if not p or p.get("conn") != 1 or p.get("valid") != 1:
            return None
        if (self.generator_rf_on is False or
                (p.get("enable") == 1 and p.get("alarm_in") == 1)):
            return 0.0
        if (self.generator_rf_on is not True or p.get("enable") != 0 or
                p.get("alarm_in") != 0 or p.get("rf_valid") != 1):
            return None
        raw = p.get("fwd_mdBm")
        return forward_dbm_to_watts(raw / 1000.0 if isinstance(raw, int) else None, True)

    def log_event(self, event, comment="", packet=None):
        if self.logger is None or self.logging_failed:
            return
        p = packet if packet is not None else self.last_telemetry
        remaining = max(0, math.ceil(self.timer_deadline - time.monotonic())) if self.timer_deadline else 0
        power = self.get_forward_watts(p)
        raw = p.get("fwd_mdBm")
        forward_dbm = raw / 1000.0 if isinstance(raw, int) and p.get("rf_valid") == 1 else ""
        row = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "session_id": self.session_id, "role": self.role,
            "operator": self.operator, "patient_id": self.patient_id,
            "language": self.language, "event": event,
            "stm32_ms": p.get("ms", ""),
            "timer_setting_sec": self.timer_setting_sec, "remaining_sec": remaining,
            "so24_temp_c": round(p["so24_temp_mC"] / 1000, 3)
                if p.get("so24_valid") == 1 and isinstance(p.get("so24_temp_mC"), int) else "",
            "so24_valid": p.get("so24_valid", ""),
            "power_w": round(power, 6) if power is not None else "",
            "power_dbm": forward_dbm,
            "rf_measurement_valid": p.get("rf_valid", ""),
            "pa_command_state": ("DISABLED" if p.get("enable") == 1 and p.get("alarm_in") == 1 else
                                 "ENABLED" if p.get("enable") == 0 and p.get("alarm_in") == 0 else "UNKNOWN"),
            "rf_generator_reported_on": self.generator_rf_on if self.generator_rf_on is not None else "",
            "pump_command_state": p.get("pump_on", ""),
            "comment": comment, "vswr": "",
            "generator_setpoint_dbm": self.generator_level if self.generator_level is not None else "",
        }
        for field in CsvSessionLogger.ENGINEER_FIELDS:
            if field not in row:
                row[field] = p.get(field, "")
        if p.get("rf_valid") == 1:
            f, r = p.get("fwd_mdBm"), p.get("refl_mdBm")
            if isinstance(f, int) and isinstance(r, int):
                v = calculate_vswr(f / 1000.0, r / 1000.0)
                row["vswr"] = round(v, 4) if v is not None else ""
        try:
            self.logger.write(row)
        except OSError as exc:
            self.logging_failed = True
            self.request_rf_off()
            if self.generator_connected:
                self.generator_worker.set_output(False)
            QMessageBox.critical(self, "CSV logging failed", "RF shutdown requested. Logging error:\n" + str(exc))

    def toggle_generator_rf(self, _checked=False):

        self.doctor_rf_switch.blockSignals(True)
        self.doctor_rf_switch.setChecked(self.generator_rf_on is True)
        self.doctor_rf_switch.blockSignals(False)
        if self.generator_rf_on is True or self.pending_treatment_start or self.timer_deadline is not None:
            self.stop_treatment_timer()
            self.request_all_rf_off("RF_BOTTOM_OFF")
        else:
            self.notify_popup("START_REQUIRED", "Use START", "Set time, enable the PA, then press START to request generator RF ON. The bottom switch can turn RF OFF.")

    def preview_generator_slider(self, value):
        if self.generator_slider.isSliderDown():
            self.generator_value.setText(f"{value:+d} dBm · preview")

    def commit_generator_slider(self):
        self.set_generator_level(self.generator_slider.value())

    def change_generator_level(self, change):
        if self.generator_level is None:
            self.set_status("Generator level not yet verified")
            return
        self.set_generator_level(max(GENERATOR_UI_MIN, min(GENERATOR_UI_MAX,
            round(self.generator_level) + change)))

    def set_generator_level(self, level):
        if self.fault_latched or self.session_ended or self.logging_failed:
            self.set_status("Power setting blocked: safety fault or session unavailable")
            return
        if self.demo:
            pass
        if not GENERATOR_UI_MIN <= level <= GENERATOR_UI_MAX:
            self.set_status("Requested setting outside slider range")
            self.restore_generator_slider()
            return

        if (not self.demo and getattr(self, "generator_rf_on", None) is not False
                and level > -30 and (self.generator_level is None or level > self.generator_level)):
            answer = QMessageBox.warning(
                self, "Confirm RF generator power",
                f"Request {level:+.0f} dBm?\n\nThe generator RF output may be ON. "
                "Verify your PA input limit, RF load and protection hardware first.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if answer != QMessageBox.Yes:
                self.restore_generator_slider()
                return
        if not self.generator_worker.set_power(level):
            self.set_status("Generator unavailable or request blocked")
            self.restore_generator_slider()
            return
        self.generator_value.setText(f"{level:+.0f} dBm · pending")

    def restore_generator_slider(self):
        if self.generator_level is not None:
            self.generator_slider.blockSignals(True)
            self.generator_slider.setValue(round(self.generator_level))
            self.generator_slider.blockSignals(False)
            self.generator_value.setText(f"{self.generator_level:+.1f} dBm")

    def update_generator_state(self, connected, message):
        self.generator_connected = connected
        self.update_flow_stage()
        self.generator_connection.setText(("●  " if connected else "○  ") + "LAN: " + message)
        self.generator_slider.setEnabled(connected)
        self.doctor_rf_switch.setEnabled(connected and self.generator_rf_on is not None)
        self.doctor_rf_switch.setEnabled(connected and self.generator_rf_on is not None)
        if not connected:
            self.doctor_rf_switch.setEnabled(False)
            self.doctor_rf_switch.setEnabled(False)
            self.doctor_rf_switch.setChecked(False)
            self.doctor_rf_switch.setText("OFF    ●    ON")
            self.doctor_rf_status.setText("Unknown")
            self.doctor_rf_switch.setChecked(False)
            self.doctor_rf_switch.setText("OFF   ●   ON")
            self.generator_rf_on = None
            self.generator_level = None
            self.generator_value.setText("— dBm")
            self.generator_output.setText("Generator RF: Unverified")

    def update_generator_level(self, value):
        self.generator_level = value
        self.generator_value.setText(f"{value:+.1f} dBm")
        self.doctor_power_setpoint.setText(f"Generator: {value:+.1f} dBm")
        self.generator_slider.blockSignals(True)

        self.generator_slider.setValue(max(GENERATOR_UI_MIN, min(GENERATOR_UI_MAX, round(value))))
        self.generator_slider.blockSignals(False)

    def update_generator_output(self, on):
        self.generator_rf_on = bool(on)
        if self.demo:
            # Correlate simulated RF telemetry with demo generator readback.
            self.worker.demo_rf_active = bool(on)
        self.doctor_rf_switch.blockSignals(True)
        self.doctor_rf_switch.setChecked(bool(on))
        self.doctor_rf_switch.blockSignals(False)
        self.doctor_rf_switch.setEnabled(self.generator_connected)
        self.doctor_rf_status.setText("ON · generator readback" if on else "OFF · generator readback")
        self.generator_output.setText("RF: ON (readback)" if on else "RF: OFF (readback)")
        self.generator_output.setStyleSheet("color:#15803D;" if on else "color:#DC3545;")
        if self.pending_treatment_start and on:
            self.pending_treatment_start = False
            self.timer_deadline = time.monotonic() + self.timer_setting_sec
            self.timer_last_shown = -1
            self.timer_elapsed = False
            self.update_flow_stage()
            self.log_event("TREATMENT_STARTED_CONFIRMED_RF_READBACK")
            self.set_status("Treatment active: generator RF ON readback received; monitoring active")
        elif self.timer_deadline is not None and not on:

            self.emergency_stop("RF_LOST", "Generator RF output switched OFF during treatment")
        if self.last_telemetry:
            power = self.get_forward_watts()
            self.doctor_power_value.setText(f"{power:.2f} W" if power is not None else "— W")

    def generator_error(self, error):
        self.set_status("Generator: " + error[:95], 6.0)

    def build_diagnostics_page(self):
        outer = QVBoxLayout(
            self.diagnostics_page
        )

        outer.setContentsMargins(
            15, 10, 15, 10
        )
        outer.setSpacing(8)

        heading_row = QHBoxLayout()

        heading_box = QVBoxLayout()
        heading_box.setSpacing(1)

        title = QLabel("Additional Data")
        title.setObjectName("PageTitle")

        subtitle = QLabel(
            "Diagnostics & Pin Status"
        )
        subtitle.setStyleSheet(
            "color:#526C8D;font-size:12px;"
        )

        heading_box.addWidget(title)
        heading_box.addWidget(subtitle)

        back_button = QPushButton(
            "‹  Page 2"
        )
        back_button.setObjectName("NavButton")
        back_button.clicked.connect(
            lambda: self.pages.setCurrentIndex(2)
        )

        heading_row.addLayout(heading_box)
        heading_row.addStretch()
        heading_row.addWidget(back_button)
        details_exit_button = QPushButton("EXIT ✕")
        details_exit_button.setObjectName("ExitButton")
        details_exit_button.clicked.connect(self.request_exit)
        details_logout_button = QPushButton("LOGOUT")
        details_logout_button.setObjectName("NavButton")
        details_logout_button.clicked.connect(self.logout_to_login)
        heading_row.addWidget(details_logout_button)
        heading_row.addWidget(details_exit_button)

        outer.addLayout(heading_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        content = QWidget()
        scroll.setWidget(content)

        self.diag_layout = QVBoxLayout(content)
        self.diag_layout.setSpacing(6)
        self.diag_layout.setContentsMargins(
            0, 0, 8, 0
        )

        self.diag_rows = {}

        self.add_section("GPIO / Signal Status")

        gpio = [
            ("enable", "PA_ENABLE",
             "J2-5 / STM32 PC6"),
            ("reset", "RST_ALARM",
             "J2-3 / STM32 PC7"),
            ("alarm_out", "ALARM_OUT",
             "J2-11 / STM32 PC8"),
            ("alarm_in", "ALARM_IN",
             "J2-7 / STM32 PC9"),
            ("trigger", "TRIG_IN",
             "J2-1 / STM32 PB10"),
            ("scl", "I²C SCL",
             "J2-13 / STM32 PB8"),
            ("sda", "I²C SDA",
             "J2-15 / STM32 PB9"),
        ]

        for key, label, pin in gpio:
            self.add_diag_row(key, label, pin)

        self.add_section("Analog Measurements")

        analog = [
            ("fwd_adc", "Forward Detector",
             "J2-4 / STM32 PA0"),
            ("refl_adc", "Reflected Detector",
             "J2-2 / STM32 PA3"),
            ("current_adc", "Current Sense",
             "J2-6 / STM32 PC0"),
            ("temp_adc", "Temperature Sense",
             "J2-8 / STM32 PF11"),
        ]

        for key, label, pin in analog:
            self.add_diag_row(key, label, pin)

        self.add_section("Communication")

        communication = [
            ("i2c", "I²C Link", "PB8 / PB9"),
            ("adc", "ADC Sampling", "ADC1 + DMA"),
            ("uart", "UART Link", "UART4"),
            ("last_update", "Last Update", "STM32"),
            ("uptime", "STM32 Uptime", "CM7"),
        ]

        for key, label, pin in communication:
            self.add_diag_row(key, label, pin)

        self.add_section("Additional System Data")

        extras = [
            ("alarm_code", "Internal Alarm Code",
             "I²C Reg 119"),
            ("fwd_digital", "Digital Forward Power",
             "I²C Reg 245"),
            ("refl_digital", "Digital Reflected Power",
             "I²C Reg 247"),
            ("supply", "Supply Voltage",
             "I²C Reg 251"),
            ("supply_current", "Supply Current",
             "I²C Reg 249"),
            ("pa_temperature", "PA Temperature",
             "I²C Reg 253")
        ]

        for key, label, pin in extras:
            self.add_diag_row(key, label, pin)

        self.diag_layout.addStretch()

        outer.addWidget(scroll)
        outer.addWidget(self.navigation_button("‹  Back to Page 2", 2))
        legal = QLabel("© SAMEER · MeitY · Government of India | Engineering prototype · IEC design references, not certified")
        legal.setObjectName("StandardsFooter")
        legal.setAlignment(Qt.AlignCenter)
        outer.addWidget(legal)

    def add_section(self, name):
        label = QLabel(name)
        label.setObjectName("SectionTitle")

        self.diag_layout.addSpacing(5)
        self.diag_layout.addWidget(label)

    def add_diag_row(self, key, name, pin):
        row = DiagnosticRow(name, pin)
        self.diag_rows[key] = row

        self.diag_layout.addWidget(row)

    def apply_styles(self):
        self.setStyleSheet("""
        QMainWindow, QWidget {
            background: #F8FAFC;
            color: #0B2D5B;
            font-family: "DejaVu Sans";
            font-size: 12px;
        }

        QLabel#PageTitle {
            font-size: 20px;
            font-weight: bold;
            color: #0B2D5B;
        }

        QLabel#SectionTitle {
            font-size: 15px;
            font-weight: bold;
            color: #0B2D5B;
        }

        QLabel#RFBadge {
            background: #EAF2FD;
            color: #735116;
            border-radius: 12px;
            padding: 5px 12px;
            font-weight: bold;
        }

        QFrame#MetricCard {
            background: #FFFFFF;
            border: 1px solid #B6CBEA;
            border-radius: 9px;
        }

        QLabel#MetricTitle {
            color: #244365;
            font-size: 12px;
        }

        QLabel#MetricValue {
            color: #0B2D5B;
            font-size: 21px;
            font-weight: bold;
        }

        QLabel#MetricUnit {
            color: #526C8D;
            font-size: 11px;
        }

        QLabel#MetricSource {
            color: #536F8D;
            font-size: 10px;
        }

        QFrame#ControlCard {
            background: #FFFFFF;
            border: 1px solid #B6CBEA;
            border-radius: 9px;
        }

        QFrame#DiagnosticRow {
            background: #FFFFFF;
            border: 1px solid #B6CBEA;
            border-radius: 8px;
        }

        QPushButton {
            background: #2E86EB;
            border: 1px solid #2275D1;
            border: none;
            border-radius: 8px;
            color: white;
            padding: 8px 12px;
            font-weight: bold;
        }

        QPushButton:pressed {
            background: #195AA6;
        }

        QPushButton#RoleLoginButton {
            background: #166CC0;
            border: 2px solid #B8D6F6;
            font-size: 20px;
            font-weight: bold;
        }

        QPushButton#ExitButton {
            background: #DC3545;
            border: 1px solid #B42335;
            color: white;
            font-size: 12px;
            padding: 7px 12px;
        }

        QPushButton#OffButton {
            background: #DC3545;
            border: 1px solid #B42335;
            font-size: 14px;
            font-weight: bold;
        }

        QPushButton#OffButton:pressed {
            background: #B42335;
        }

        QPushButton#NavButton {
            background: #2E86EB;
            border: 1px solid #B8D6F6;
            font-size: 11px;
            padding: 7px 10px;
        }

        QLabel#FooterMessage {
            color: #476589;
            font-size: 10px;
        }
        QLabel#StandardsFooter {
            font-size: 9px;
            color: #587394;
            padding: 2px;
        }
        QLabel#FlowStep { font-size: 9px; padding: 4px; }
        QLabel#WarningBanner { background: #FFF1CC; color: #744500; border: 1px solid #F59E0B; border-radius: 7px; padding: 6px; }
        QPushButton#StartAction { background: #15803D; border: 1px solid #166534; color: white; }
        QPushButton#StartAction:pressed { background: #166534; }
        QPushButton#StopAction { background: #195AA6; border: 1px solid #0B2D5B; color: white; }
        QPushButton#StopAction:pressed { background: #0B2D5B; }
        QLabel#DoctorHeading { color: #0B2D5B; font-weight: bold; }
        QMessageBox { background: #F8FAFC; color: #0B2D5B; }
        QMessageBox QLabel { font-size: 14px; color: #0B2D5B; }
        QMessageBox QPushButton { min-width: 125px; background: #2E86EB; }

        QPushButton#PumpSwitch {
            background: #E2ECFB;
            color: #0B2D5B;
            border: 2px solid #ADC4E3;
            border-radius: 19px;
            font-size: 13px;
            font-weight: bold;
            padding: 6px 10px;
        }
        QPushButton#PumpSwitch:checked {
            color: white;
            background: #15803D;
            border: 2px solid #15803D;
        }
        QPushButton#PumpSwitch:disabled {
            color: #48617E;
            background: #DCE6F3;
            border-color: #BAC9DD;
        }
        QLabel#PumpReported {
            color: #244365;
            font-size: 12px;
            font-weight: bold;
        }
        QPushButton#GeneratorRFSwitch {
            background: #E2ECFB;
            border: 2px solid #ADC4E3;
            border-radius: 19px;
            font-size: 13px;
            font-weight: bold;
            color: #0B2D5B;
            padding: 6px 10px;
        }
        QPushButton#GeneratorRFSwitch:checked {
            color: white;
            background: #15803D;
            border: 2px solid #15803D;
        }
        QPushButton#GeneratorRFSwitch:disabled { color: #48617E; background: #DCE6F3; border-color: #BAC9DD; }
        QLabel#GeneratorRFStatus { font-size: 11px; font-weight: bold; }
        QLabel#FocusValue { color: #166BC0; font-size: 22px; font-weight: bold; }
        QSlider::groove:horizontal { height: 9px; border-radius: 4px; background: #CADAF0; }
        QSlider::sub-page:horizontal { background: #2E86EB; border-radius: 4px; }
        QSlider::handle:horizontal { background: #0B2D5B; width: 23px; margin: -8px 0; border-radius: 11px; }
        QSlider:disabled { opacity: 0.5; }
        QScrollArea {
            background: transparent;
            border: none;
        }

        QScrollBar:vertical {
            background: #E8F0FB;
            width: 12px;
            border-radius: 6px;
        }

        QScrollBar::handle:vertical {
            background: #90AACE;
            border-radius: 6px;
            min-height: 40px;
        }

        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical {
            height: 0px;
        }
        """)

    def request_exit(self):
        if self.exit_pending:
            return
        self.exit_pending = True
        self.timer_deadline = None
        self.log_event("EXIT_REQUEST")
        self.exit_button.setEnabled(False)
        self.login_exit_button.setEnabled(False)
        self.request_rf_off()
        self.set_status("Exiting: RF OFF requested; hardware state must be verified", 3.0)

        if self.generator_connected:
            self.generator_worker.set_output(False)

        QTimer.singleShot(1100, self.close)

    def set_status(self, message, seconds=4.0):
        self.status_message_until = time.monotonic() + seconds
        self.message.setText(message)

    def send_heartbeat(self):
        if self.commanded_on and self.serial_connected and not self.demo:
            self.worker.send_command("HEARTBEAT")

    def request_rf_on(self):

        if self.timer_setting_sec == 0:
            self.power_switch.set_pending(False)
            self.set_status("TIMER NOT SET — cannot enable PA")
            self.notify_popup("TIMER_NOT_SET", "Timer not set", "Set treatment time above 00:00 using +10 s, then PA can be requested.")
            return
        if (self.timer_deadline is not None or self.pending_treatment_start
                or self.timer_elapsed or self.cycle_outcome
                or self.logging_failed or self.fault_latched):
            self.power_switch.set_pending(False)
            self.set_status("PA ON blocked in current treatment state")
            return
        if self.pump_reported_on is not True or not self.last_good_sensor:
            self.power_switch.set_pending(False)
            self.notify_popup("PA_COOLING_NOT_VERIFIED", "Cooling not verified", "Pump command and SO24 reading must be valid; independent flow verification remains required.")
            return
        if not self.demo and not self.serial_connected:
            self.power_switch.set_pending(False)
            self.set_status("Cannot request ON: UART disconnected")
            return
        if not self.worker.send_command("REQUEST_ON"):
            self.power_switch.set_pending(False)
            self.set_status("ON request not supported")
            return
        self.power_switch.set_pending(True)
        self.pending_on_deadline = time.monotonic() + 3.0
        self.log_event("PA_ON_REQUEST")
        self.control_status.setText("PA enable requested — waiting for STM32 ACK")
        self.set_status("REQUEST_ON sent — awaiting STM32 decision")

    def request_rf_off(self):

        if self.timer_deadline is not None or self.pending_treatment_start:
            self.timer_deadline = None
            self.pending_treatment_start = False
            self.timer_elapsed = False
            if not self.fault_latched and self.cycle_outcome is None:
                self.cycle_outcome = "STOPPED"
                self.log_event("TREATMENT_STOPPED", comment="PA OFF requested during active cycle")
                self.notify_popup("CYCLE_STOPPED", "TREATMENT STOPPED",
                                  "PA OFF requested during the operation. RF/PA shutdown must be verified.", True)
            self.timer_minus.setEnabled(False)
            self.timer_plus.setEnabled(False)
            self.start_button.setEnabled(False)
            self.timer_value.setText("00:00")
            if self.generator_connected:
                self.generator_worker.set_output(False)
            self.update_flow_stage()
        self.commanded_on = False
        self.power_switch.set_pending(False)
        self.pending_on_deadline = 0.0
        self.control_status.setText("OFF requested — awaiting confirmation")
        if not self.demo and not self.serial_connected:
            self.set_status("UART disconnected: local OFF cannot be confirmed")
            return
        if self.worker.send_command("DISABLE"):
            self.log_event("PA_OFF_REQUEST")
            self.set_status("DISABLE sent — awaiting STM32 ACK")
        else:
            self.set_status("DISABLE command could not be queued")

    def refresh_pump_control(self):
        fresh = (self.serial_connected and self.last_packet_time > 0
                 and time.monotonic() - self.last_packet_time <= TELEMETRY_TIMEOUT)
        known = fresh and self.pump_reported_on is not None
        self.pump_switch.blockSignals(True)
        self.pump_switch.setChecked(bool(self.pump_reported_on) if known else False)
        self.pump_switch.blockSignals(False)
        self.pump_switch.setEnabled(bool(known and self.pump_pending is None))
        if self.pump_pending is not None:
            self.pump_value.setText("Switching…")
        elif not known:
            self.pump_value.setText("State unknown")
        else:
            self.pump_value.setText("ON · reported" if self.pump_reported_on else "OFF · reported")

    def toggle_pump(self, _checked=False):

        self.refresh_pump_control()
        if not self.serial_connected or self.pump_reported_on is None:
            self.set_status("Pump control unavailable: no live STM32 state")
            return
        if self.pump_pending is not None:
            return
        requested = not self.pump_reported_on
        command = "PUMP_ON" if requested else "PUMP_OFF"
        if not self.worker.send_command(command):
            self.set_status("Pump command not supported")
            return
        self.log_event("PUMP_ON_REQUEST" if requested else "PUMP_OFF_REQUEST")
        self.pump_pending = requested
        self.pump_pending_deadline = time.monotonic() + 3.5
        self.refresh_pump_control()
        self.set_status(command + " sent — waiting for STM32 telemetry")

    def show_acknowledgement(self, message):
        if message.startswith("ACK,PUMP_"):

            if any(token in message.upper() for token in ("DENIED", "REJECT", "ERROR", "LOCKED")):
                self.pump_pending = None
                self.pump_pending_deadline = 0.0
            self.refresh_pump_control()
            self.set_status("STM32: " + message, 6.0)
            return
        if message.startswith("ACK,REQUEST_ON,ENABLED"):
            self.commanded_on = True
            self.power_switch.set_pending(True)
            self.pending_on_deadline = 0.0
            self.control_status.setText("Amplifier enable commanded — RF power unverified")
            self.set_status("STM32 accepted ON; monitor RF output separately", 6.0)
        elif message.startswith("ACK,REQUEST_ON,DENIED"):
            self.notify_popup("PA_DENIED", "PA request denied", "STM32 rejected PA enable. Inspect interlocks and monitoring.")
            self.commanded_on = False
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.control_status.setText("ON denied — RF remains disabled")
            self.set_status("STM32 denied ON: interlocks not verified", 6.0)
        elif message.startswith("EVENT,RF_OFF,"):
            self.commanded_on = False
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.control_status.setText("STM32 reports RF OFF event")
            self.set_status("STM32: " + message, 6.0)
        elif message.startswith("ACK,DISABLE,"):
            self.commanded_on = False
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.control_status.setText("OFF requested — hardware not verified")
            self.set_status("STM32: " + message, 6.0)
        else:

            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.set_status("STM32: " + message, 6.0)

    def update_connection(self, connected):
        self.serial_connected = connected
        self.update_flow_stage()
        if not connected:
            self.pump_reported_on = None
            self.pump_pending = None
            self.pump_pending_deadline = 0.0
        self.refresh_pump_control()
        if connected:
            self.cards["uart"].set_reading("Connected")
        else:
            self.cards["uart"].set_reading("Disconnected")
            self.cards["i2c"].set_reading("Unknown")

        if not connected:
            self.commanded_on = False
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.i2c_status.setText(
                "UART: Disconnected"
            )
            self.invalidate_telemetry()
            self.cards["uart"].set_reading("Disconnected")
            self.cards["i2c"].set_reading("Unknown")

    def show_error(self, message):
        self.commanded_on = False
        self.power_switch.set_pending(False)
        self.pending_on_deadline = 0.0
        self.cards["uart"].set_reading("Error")
        self.set_status("Serial error: " + message[:75], 6.0)

    def update_telemetry(self, p):
        self.last_packet_time = time.monotonic()
        self.last_telemetry = dict(p)
        self.update_flow_stage()
        self.last_good_sensor = p.get("so24_valid") == 1
        watts = self.get_forward_watts(p)
        self.doctor_power_value.setText(f"{watts:.2f} W" if watts is not None else "— W")
        self.log_event("TELEMETRY", packet=p)
        if self.timer_deadline is not None:
            fault_key, fault_message = self.active_fault(p)
            if fault_key is not None:
                self.emergency_stop(fault_key, fault_message)
            elif isinstance(p.get("temp_mC"), int) and p["temp_mC"] >= 55000:
                self.show_warning("PA_TEMP_55", "WARNING: PA temperature reached 55°C")
            elif isinstance(p.get("so24_temp_mC"), int) and p["so24_temp_mC"] >= 52000:
                self.show_warning("SO24_TEMP_52", "WARNING: SO24 temperature reached 52°C")
            elif "pump_rpm" in p and (not isinstance(p["pump_rpm"], int) or p["pump_rpm"] <= 0):
                self.show_warning("PUMP_SPEED", "INVALID PUMP SPEED — inspect pump")
            elif "pump_rpm" not in p and self.warning_key != "NO_PUMP_SPEED_FEEDBACK":
                self.show_warning("NO_PUMP_SPEED_FEEDBACK", "Pump speed / coolant flow NOT monitored")
            elif self.warning_key not in (None, "NO_PUMP_SPEED_FEEDBACK"):
                self.warning_key = None
                self.warning_banner.setText("Treatment active — no current measured warning; verify coolant flow")
                self.warning_banner.setStyleSheet("")

        so24_mC = p.get("so24_temp_mC")
        if (p.get("so24_valid") == 1 and isinstance(so24_mC, int)
                and -40000 <= so24_mC <= 150000):
            self.ntc_value.setText(f"{so24_mC / 1000.0:.2f} °C")
            self.ntc_status.setText("PF6 / ADC3 · Sensor valid")
        else:
            self.ntc_value.setText("— °C")
            self.ntc_status.setText("SO24 reading unavailable / invalid")

        pump = p.get("pump_on")
        if pump in (0, 1):
            self.pump_reported_on = bool(pump)
            if self.pump_pending is not None and self.pump_reported_on == self.pump_pending:
                self.pump_pending = None
                self.pump_pending_deadline = 0.0
        else:
            self.pump_reported_on = None
        self.refresh_pump_control()

        digital_valid = (
            p.get("conn") == 1
            and p.get("valid") == 1
        )

        analog_valid = (
            p.get("adc_valid") == 1
        )

        def scaled(key):
            if key not in p:
                return None
            return p[key] / 1000.0

        def measurement(key, digits=2):
            val = scaled(key)
            if val is None:
                return "—"
            return f"{val:.{digits}f}"

        mapping = {
            "forward": "fwd_mdBm",
            "reflected": "refl_mdBm",
            "temperature": "temp_mC",
            "current": "current_mA",
            "voltage": "voltage_mV"
        }

        def power_plausible(key):

            if p.get("rf_valid") == 0:
                return False
            val = scaled(key)
            return val is not None and -120.0 <= val <= 60.0

        for card_name, data_key in mapping.items():
            plausible = (card_name not in ("forward", "reflected")
                         or power_plausible(data_key))
            if digital_valid and plausible:
                self.cards[card_name].set_reading(measurement(data_key))
            else:
                self.cards[card_name].clear()

        if digital_valid:
            alarm = p.get("alarm")
            if alarm is not None:
                self.cards["alarm"].set_reading(
                    f"0x{alarm:04X}"
                )
            else:
                self.cards["alarm"].clear()
        else:
            self.cards["alarm"].clear()

        self.i2c_status.setText(
            "I²C: Connected"
            if p.get("conn") == 1
            else "I²C: Disconnected"
        )

        self.cards["i2c"].set_reading(
            "Connected" if p.get("conn") == 1 else "Disconnected"
        )
        self.cards["uart"].set_reading("Receiving")

        if digital_valid and p.get("rf_valid") == 1 and p.get("enable") == 0 and p.get("alarm_in") == 0:
            pf = scaled("fwd_mdBm")
            pr = scaled("refl_mdBm")
            vswr = calculate_vswr(pf, pr)
        else:
            vswr = None
        self.cards["vswr"].set_reading(
            f"{vswr:.3f}" if vswr is not None else "N/A"
        )

        self.adc_status.setText(
            "ADC: Active"
            if analog_valid
            else "ADC: Not verified"
        )

        gpio_map = {
            "enable": "enable",
            "reset": "reset",
            "alarm_in": "alarm_in"
        }

        for gui_key, packet_key in gpio_map.items():
            level = p.get(packet_key)
            self.diag_rows[gui_key].set_value(
                "HIGH" if level == 1
                else "LOW" if level == 0
                else "—"
            )

        alarm_out = p.get("alarm_out")
        self.diag_rows["alarm_out"].set_value(
            "ALARM" if alarm_out == 1
            else "LOW" if alarm_out == 0
            else "—"
        )

        self.diag_rows["trigger"].set_value(
            "Not monitored"
        )

        bus_status = (
            "Link ACK" if p.get("conn") == 1
            else "Unavailable"
        )
        self.diag_rows["scl"].set_value(
            bus_status
        )
        self.diag_rows["sda"].set_value(
            bus_status
        )

        analog_map = {
            "fwd_adc": "fwd_mV",
            "refl_adc": "refl_mV",
            "current_adc": "isense_mV",
            "temp_adc": "tsense_mV"
        }

        for gui_key, packet_key in analog_map.items():
            if analog_valid:
                self.diag_rows[gui_key].set_value(
                    measurement(packet_key, 3) + " V"
                )
            else:
                self.diag_rows[gui_key].set_value("—")

        self.diag_rows["i2c"].set_value(
            "Connected"
            if p.get("conn") == 1
            else "Unavailable"
        )

        self.diag_rows["adc"].set_value(
            "Samples received"
            if analog_valid
            else "Unavailable"
        )

        self.diag_rows["uart"].set_value(
            "Receiving telemetry"
        )

        self.diag_rows["last_update"].set_value(
            datetime.now().strftime("%H:%M:%S")
        )

        ms = p.get("ms")

        self.diag_rows["uptime"].set_value(
            f"{ms / 1000:.1f} s"
            if ms is not None else "—"
        )

        if digital_valid:
            alarm = p.get("alarm")

            self.diag_rows["alarm_code"].set_value(
                f"0x{alarm:04X}"
                if alarm is not None else "—"
            )

            extra = {
                "fwd_digital": ("fwd_mdBm", "dBm"),
                "refl_digital": ("refl_mdBm", "dBm"),
                "supply": ("voltage_mV", "V"),
                "supply_current": ("current_mA", "A"),
                "pa_temperature": ("temp_mC", "°C")
            }

            for gui_key, (packet_key, unit) in extra.items():
                val = scaled(packet_key)
                if gui_key in ("fwd_digital", "refl_digital"):
                    if not power_plausible(packet_key):
                        val = None
                self.diag_rows[gui_key].set_value(
                    f"{val:.2f} {unit}" if val is not None else "—"
                )
        else:
            for key in (
                "alarm_code", "fwd_digital", "refl_digital",
                "supply", "supply_current", "pa_temperature"
            ):
                self.diag_rows[key].set_value("—")

        if (
            p.get("enable") == 1
            and p.get("alarm_in") == 1
        ):
            self.rf_badge.setText(
                "DISABLE REQ"
            )
            self.control_status.setText("Disabled command state")
            if self.commanded_on:
                self.commanded_on = False
                self.power_switch.set_pending(False)
        elif p.get("enable") == 0 and p.get("alarm_in") == 0:
            self.rf_badge.setText("ENABLE CMD")
            self.control_status.setText("Amplifier enable commanded; RF unverified")
        else:
            self.rf_badge.setText("STATE CHECK")
            self.control_status.setText("Unexpected control-pin state")

        if time.monotonic() >= self.status_message_until and not self.fault_latched:
            self.message.setText(
                "Live telemetry received"
                + (" [DEMO]" if self.demo else "")
            )

    def invalidate_telemetry(self):
        self.ntc_value.setText("— °C")
        self.ntc_status.setText("Waiting for valid SO24 telemetry")
        self.doctor_power_value.setText("— W")
        self.last_good_sensor = False
        self.last_telemetry = {}
        self.pump_reported_on = None
        self.pump_pending = None
        self.pump_pending_deadline = 0.0
        self.refresh_pump_control()
        for card in self.cards.values():
            card.clear()
        self.cards["vswr"].set_reading("N/A")

        for row in self.diag_rows.values():
            row.set_value("—")

        self.commanded_on = False
        self.power_switch.set_pending(False)
        self.pending_on_deadline = 0.0
        self.rf_badge.setText(
            "UNKNOWN"
        )
        self.control_status.setText(
            "RF state unverified — ON locked"
        )
        self.adc_status.setText(
            "ADC: Not verified"
        )

    def check_timeout(self):
        self.refresh_doctor_view()
        self.check_doctor_pa_start()
        if self.pump_pending_deadline and time.monotonic() >= self.pump_pending_deadline:
            self.pump_pending = None
            self.pump_pending_deadline = 0.0
            self.refresh_pump_control()
            self.set_status("Pump command not confirmed — check STM32 telemetry")
        if (self.pending_on_deadline and
                time.monotonic() >= self.pending_on_deadline):
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.control_status.setText("ON request timed out — not authorized")
            self.set_status("No STM32 ON response: treated as denied")
        if (self.timer_deadline is not None and
                (self.last_packet_time == 0 or
                 time.monotonic() - self.last_packet_time > TELEMETRY_TIMEOUT)):
            self.emergency_stop("TELEMETRY_TIMEOUT", "STM32 telemetry lost")
        if (
            self.last_packet_time == 0
            or time.monotonic() - self.last_packet_time
               > TELEMETRY_TIMEOUT
        ):
            self.invalidate_telemetry()
            self.cards["uart"].set_reading(
                "Stale" if self.serial_connected else "Disconnected"
            )
            self.cards["i2c"].set_reading("Unknown")
            self.cards["vswr"].set_reading("N/A")
            self.i2c_status.setText(
                "I²C: Unverified"
            )
            if time.monotonic() >= self.status_message_until:
                self.message.setText("No recent STM32 telemetry")

    def closeEvent(self, event):
        self.timer_deadline = None
        if self.logger is not None:
            self.log_event("SESSION_CLOSED")
        if self.serial_connected and not self.demo:
            self.worker.send_command("DISABLE")
        if self.generator_connected:
            self.generator_worker.set_output(False)

        self.generator_worker.stop()
        self.generator_worker.wait(1500)
        self.worker.stop()
        self.worker.wait(1500)
        if self.logger is not None:
            self.logger.close()
            self.logger = None
        super().closeEvent(event)

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--port",
        default=SERIAL_PORT
    )

    parser.add_argument(
        "--demo",
        action="store_true"
    )

    parser.add_argument(
        "--windowed",
        action="store_true"
    )

    args = parser.parse_args()

    app = QApplication(sys.argv[:1])

    window = PowerAmplifierGUI(
        port=args.port,
        demo=args.demo
    )

    if args.windowed:
        window.show()
    else:
        window.showFullScreen()

    sys.exit(app.exec())

if __name__ == "__main__":
    main()
