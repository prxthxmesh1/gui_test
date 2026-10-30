
import sys
import time
import math
import queue
import argparse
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
    QCheckBox, QMessageBox, QSizePolicy
)


# ============================================================
# CONFIGURATION
# ============================================================

SERIAL_PORT = "/dev/serial0"
BAUD_RATE = 115200

TELEMETRY_TIMEOUT = 3.0
# Prototype limits; independently validate against PA specifications.
SAFETY_VSWR_LIMIT = 2.0
SAFETY_CURRENT_LIMIT_A = 15.0
SAFETY_VOLTAGE_LIMIT_V = 32.0  # near nominal! May trip normally
SAFETY_TEMPERATURE_LIMIT_C = 35.0  # TEMPORARY TEST ONLY; restore 55.0 after testing
SAFETY_VSWR_MIN_FWD_DBM = 10.0  # detector-floor guard; verify calibration

BACKGROUND = "#101827"
CARD_COLOR = "#223248"
TEXT_COLOR = "#F1F5F9"
MUTED_COLOR = "#9AAEC7"
BLUE = "#7DD3FC"
GREEN = "#4ADE80"
ORANGE = "#FBBF24"
RED = "#F87171"

# STM32 is responsible for accepting or denying RF enable requests.
# The GUI reports commanded state; it is not independent RF feedback.


# ============================================================
# SERIAL TELEMETRY PARSER
# ============================================================

def parse_telemetry(line):
    """
    Expected STM32 packet:

    PA,ms=1000,conn=0,valid=0,
    fwd_mdBm=0,refl_mdBm=0,
    current_mA=0,voltage_mV=0,temp_mC=0,
    alarm=0,adc_valid=0,
    fwd_mV=0,refl_mV=0,
    isense_mV=0,tsense_mV=0,
    alarm_out=0,enable=1,alarm_in=1,reset=0
    """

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


def calculate_vswr(forward_dbm, reflected_dbm):
    """VSWR from calibrated forward/reflected dBm at a common reference plane.

    None indicates invalid/unavailable data, not zero reflection.
    """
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


# ============================================================
# UART COMMUNICATION WORKER
# ============================================================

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

        self.running = True
        self.tx_queue = queue.Queue()

    def send_command(self, command):
        # Supported commands match the current CM7 diagnostic protocol.
        if command in ("DISABLE", "REQUEST_ON", "HEARTBEAT"):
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

                        # Transmit pending commands.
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

        while self.running:
            t = time.monotonic() - start

            # Simulation only, not real amplifier data.
            data = {
                "ms": int(t * 1000),
                "conn": 1,
                "valid": 1,
                "adc_valid": 1,
                "fwd_mdBm": 0,
                "refl_mdBm": 0,
                "rf_valid": 0,
                "temp_mC": int(
                    32000 + 1500 * math.sin(t / 5)
                ),
                "current_mA": 120,
                "voltage_mV": 32000,
                "alarm": 0,
                "fwd_mV": 100,
                "refl_mV": 50,
                "isense_mV": 25,
                "tsense_mV": 2100,
                "alarm_out": 0,
                "enable": 1,
                "alarm_in": 1,
                "reset": 0
            }

            self.telemetry_received.emit(data)

            try:
                while True:
                    cmd = self.tx_queue.get_nowait()
                    if cmd.strip() == "DISABLE":
                        self.acknowledgement.emit("ACK,DISABLE,DEMO_ONLY")
                    elif cmd.strip() == "REQUEST_ON":
                        self.acknowledgement.emit(
                            "ACK,REQUEST_ON,DENIED,INTERLOCK_NOT_VERIFIED"
                        )
            except queue.Empty:
                pass

            self.msleep(500)

        self.connection_changed.emit(False)


# ============================================================
# POWER AMPLIFIER SLIDER
# ============================================================

class PowerSwitch(QWidget):
    """OFF / request-ON touch control. Never indicates unverified RF ON."""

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
        painter.setBrush(QColor("#37475D"))
        painter.drawRoundedRect(8, 6, 164, 36, 18, 18)
        # Right position means an ON *request*, never confirmed RF output.
        knob_x = 136 if self.pending_on else 14
        painter.setBrush(QColor("#FBBF24" if self.pending_on else "#F1F5F9"))
        painter.drawEllipse(knob_x, 10, 28, 28)
        painter.setPen(QColor("#AFC0D5"))
        font = painter.font()
        font.setPointSize(10)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(48, 29, "OFF")
        painter.drawText(111, 29, "ON")
        painter.end()

    def mouseReleaseEvent(self, event):
        # A single tap anywhere toggles the command; dragging is unnecessary.
        if event.button() != Qt.LeftButton:
            return
        if self.pending_on:
            self.set_pending(False)
            self.off_requested.emit()
        else:
            self.on_requested.emit()
        event.accept()


# ============================================================
# MEASUREMENT CARD
# ============================================================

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


# ============================================================
# DIAGNOSTIC ROW
# ============================================================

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
            "color:#AFC0D5;font-size:12px;"
        )

        self.value = QLabel("—" + unit)
        self.value.setAlignment(
            Qt.AlignRight | Qt.AlignVCenter
        )
        self.value.setMinimumWidth(115)
        self.value.setStyleSheet(
            "color:#E7EEF9;"
            "font-weight:bold;font-size:13px;"
        )

        row.addWidget(label, 2)
        row.addWidget(pin_label, 2)
        row.addWidget(self.value, 1)

    def set_value(self, value):
        self.value.setText(str(value))


# ============================================================
# MAIN APPLICATION WINDOW
# ============================================================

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
        self.safety_latched = False
        self.safety_reason = ""
        self.last_safety_off_retry = 0.0
        self.exit_pending = False

        self.setWindowTitle(
            "Power Amplifier Control"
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

        self.timeout_timer = QTimer(self)
        self.timeout_timer.timeout.connect(
            self.check_timeout
        )
        self.timeout_timer.start(250)
        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(self.send_heartbeat)
        self.heartbeat_timer.start(1000)

    # --------------------------------------------------------
    # BUILD UI
    # --------------------------------------------------------

    def build_ui(self):
        self.pages = QStackedWidget()
        self.setCentralWidget(self.pages)

        self.main_page = QWidget()
        self.diagnostics_page = QWidget()

        self.pages.addWidget(self.main_page)
        self.pages.addWidget(self.diagnostics_page)

        self.build_main_page()
        self.build_diagnostics_page()

        self.pages.setCurrentIndex(0)

    # --------------------------------------------------------
    # MAIN PAGE
    # --------------------------------------------------------

    def build_main_page(self):
        layout = QVBoxLayout(self.main_page)
        layout.setContentsMargins(12, 8, 12, 7)
        layout.setSpacing(5)

        header = QHBoxLayout()

        title = QLabel("Power Amplifier")
        title.setObjectName("PageTitle")

        self.rf_badge = QLabel("RF OFF")
        self.rf_badge.setObjectName("RFBadge")

        header.addWidget(title)
        header.addStretch()
        header.addWidget(self.rf_badge)
        self.exit_button = QPushButton("EXIT ✕")
        self.exit_button.setObjectName("ExitButton")
        self.exit_button.setToolTip("Request RF OFF, then close GUI")
        self.exit_button.clicked.connect(self.request_exit)
        header.addWidget(self.exit_button)

        layout.addLayout(header)

        # Nine main monitoring cards, exactly 3 rows x 3 columns.
        grid = QGridLayout()
        grid.setHorizontalSpacing(7)
        grid.setVerticalSpacing(6)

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

        self.cards = {}
        for index, (key, name, unit, source) in enumerate(definitions):
            card = MetricCard(name, unit, source)
            self.cards[key] = card
            grid.addWidget(card, index // 3, index % 3)
        for col in range(3):
            grid.setColumnStretch(col, 1)
        for row in range(3):
            grid.setRowStretch(row, 1)

        layout.addLayout(grid, 1)

        # Control header
        control_header = QHBoxLayout()

        control_title = QLabel("RF Output Control")
        control_title.setObjectName("SectionTitle")

        self.control_status = QLabel(
            "OFF — ON locked"
        )
        self.control_status.setStyleSheet(
            "color:#FBBF24;font-size:12px;"
        )

        control_header.addWidget(control_title)
        control_header.addStretch()
        control_header.addWidget(
            self.control_status
        )

        layout.addLayout(control_header)

        # Amplifier power slider row
        switch_frame = QFrame()
        switch_frame.setObjectName("ControlCard")

        switch_layout = QHBoxLayout(switch_frame)
        switch_layout.setContentsMargins(
            10, 2, 10, 2
        )

        switch_name = QLabel(
            "Power Amplifier"
        )
        switch_name.setStyleSheet(
            "font-weight:bold;font-size:14px;"
        )

        self.power_switch = PowerSwitch()
        self.power_switch.off_requested.connect(self.request_rf_off)
        self.power_switch.on_requested.connect(self.request_rf_on)

        switch_layout.addWidget(switch_name)
        switch_layout.addStretch()
        switch_layout.addWidget(self.power_switch)

        layout.addWidget(switch_frame)

        # RF OFF button
        self.off_button = QPushButton(
            "REQUEST RF OFF"
        )
        self.off_button.setObjectName("OffButton")
        self.off_button.setMinimumHeight(36)
        self.off_button.clicked.connect(
            self.request_rf_off
        )

        layout.addWidget(self.off_button)

        # Footer and navigation
        footer = QHBoxLayout()

        self.i2c_status = QLabel(
            "I²C: Disconnected"
        )
        self.adc_status = QLabel(
            "ADC: Not verified"
        )

        self.details_button = QPushButton(
            "Additional Data  ›"
        )
        self.details_button.setObjectName(
            "NavButton"
        )
        self.details_button.clicked.connect(
            lambda: self.pages.setCurrentIndex(1)
        )

        footer.addWidget(self.i2c_status)
        footer.addStretch()
        footer.addWidget(self.adc_status)
        footer.addSpacing(12)
        footer.addWidget(self.details_button)

        layout.addLayout(footer)

        self.message = QLabel(
            "Waiting for STM32 telemetry"
        )
        self.message.setObjectName("FooterMessage")
        layout.addWidget(self.message)

    # --------------------------------------------------------
    # ADDITIONAL DATA PAGE
    # --------------------------------------------------------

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
            "color:#9AAEC7;font-size:12px;"
        )

        heading_box.addWidget(title)
        heading_box.addWidget(subtitle)

        back_button = QPushButton(
            "‹  Main Page"
        )
        back_button.setObjectName("NavButton")
        back_button.clicked.connect(
            lambda: self.pages.setCurrentIndex(0)
        )

        heading_row.addLayout(heading_box)
        heading_row.addStretch()
        heading_row.addWidget(back_button)
        details_exit_button = QPushButton("EXIT ✕")
        details_exit_button.setObjectName("ExitButton")
        details_exit_button.clicked.connect(self.request_exit)
        heading_row.addWidget(details_exit_button)

        outer.addLayout(heading_row)

        # Scrollable diagnostics area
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

    def add_section(self, name):
        label = QLabel(name)
        label.setObjectName("SectionTitle")

        self.diag_layout.addSpacing(5)
        self.diag_layout.addWidget(label)

    def add_diag_row(self, key, name, pin):
        row = DiagnosticRow(name, pin)
        self.diag_rows[key] = row

        self.diag_layout.addWidget(row)

    # --------------------------------------------------------
    # GUI STYLES
    # --------------------------------------------------------

    def apply_styles(self):
        self.setStyleSheet("""
        QMainWindow, QWidget {
            background: #101827;
            color: #F1F5F9;
            font-family: "DejaVu Sans";
            font-size: 12px;
        }

        QLabel#PageTitle {
            font-size: 20px;
            font-weight: bold;
            color: white;
        }

        QLabel#SectionTitle {
            font-size: 15px;
            font-weight: bold;
            color: #F1F5F9;
        }

        QLabel#RFBadge {
            background: #392A29;
            color: #F97316;
            border-radius: 12px;
            padding: 5px 12px;
            font-weight: bold;
        }

        QFrame#MetricCard {
            background: #223248;
            border-radius: 9px;
        }

        QLabel#MetricTitle {
            color: #CDD9E7;
            font-size: 12px;
        }

        QLabel#MetricValue {
            color: white;
            font-size: 21px;
            font-weight: bold;
        }

        QLabel#MetricUnit {
            color: #9AAEC7;
            font-size: 11px;
        }

        QLabel#MetricSource {
            color: #8FA3BC;
            font-size: 10px;
        }

        QFrame#ControlCard {
            background: #223248;
            border-radius: 9px;
        }

        QFrame#DiagnosticRow {
            background: #223248;
            border-radius: 8px;
        }

        QPushButton {
            background: #293C54;
            border: none;
            border-radius: 8px;
            color: white;
            padding: 8px 12px;
            font-weight: bold;
        }

        QPushButton:pressed {
            background: #405773;
        }

        QPushButton#ExitButton {
            background: #A33545;
            color: white;
            font-size: 12px;
            padding: 7px 12px;
        }

        QPushButton#OffButton {
            background: #912F3D;
            font-size: 14px;
            font-weight: bold;
        }

        QPushButton#OffButton:pressed {
            background: #B83A4B;
        }

        QPushButton#NavButton {
            background: #253A52;
            font-size: 11px;
            padding: 7px 10px;
        }

        QLabel#FooterMessage {
            color: #A9BACF;
            font-size: 10px;
        }

        QScrollArea {
            background: transparent;
            border: none;
        }

        QScrollBar:vertical {
            background: #17253A;
            width: 12px;
            border-radius: 6px;
        }

        QScrollBar::handle:vertical {
            background: #6483AC;
            border-radius: 6px;
            min-height: 40px;
        }

        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical {
            height: 0px;
        }
        """)

    # --------------------------------------------------------
    # CONTROL COMMAND
    # --------------------------------------------------------

    def request_exit(self):
        """Ask STM32 to turn RF off before quitting; do not imply confirmation."""
        if self.exit_pending:
            return
        self.exit_pending = True
        self.exit_button.setEnabled(False)
        self.request_rf_off()
        self.set_status("Exiting: RF OFF requested; hardware state must be verified", 3.0)
        # Allow time for the worker to transmit its queued DISABLE command.
        # The independent hardware shutdown must not depend on this delay.
        QTimer.singleShot(700, self.close)

    def set_status(self, message, seconds=4.0):
        self.status_message_until = time.monotonic() + seconds
        self.message.setText(message)

    def send_heartbeat(self):
        # Never keep the STM32 watchdog alive on stale telemetry.
        fresh = (self.last_packet_time > 0 and
                 time.monotonic() - self.last_packet_time <= TELEMETRY_TIMEOUT)
        if (self.commanded_on and self.serial_connected and
                not self.demo and fresh and not self.safety_latched):
            self.worker.send_command("HEARTBEAT")

    def request_rf_on(self):
        if self.safety_latched:
            self.power_switch.set_pending(False)
            self.set_status("SAFETY LATCHED: " + self.safety_reason, 15.0)
            return
        if self.exit_pending:
            return
        # STM32 will authorize only if monitoring is healthy.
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
        self.control_status.setText("ON request pending — not RF ON")
        self.set_status("REQUEST_ON sent — awaiting STM32 decision")

    def request_rf_off(self):
        # Red button and OFF switch share the same shutdown command.
        self.commanded_on = False
        self.power_switch.set_pending(False)
        self.pending_on_deadline = 0.0
        self.control_status.setText("OFF requested — awaiting confirmation")
        if not self.demo and not self.serial_connected:
            self.set_status("UART disconnected: local OFF cannot be confirmed")
            return
        if self.worker.send_command("DISABLE"):
            self.set_status("DISABLE sent — awaiting STM32 ACK")
        else:
            self.set_status("DISABLE command could not be queued")

    def show_acknowledgement(self, message):
        # A delayed ON acknowledgement must never clear a latched trip.
        if self.safety_latched:
            if message.startswith("ACK,REQUEST_ON,ENABLED"):
                self.worker.send_command("DISABLE")
            self.power_switch.set_pending(False)
            self.rf_badge.setText("SAFETY TRIP")
            self.control_status.setText("SAFETY TRIP — ON locked")
            return
        if message.startswith("EVENT,RF_OFF,SAFETY_TRIP"):
            self.trigger_safety("STM32 safety trip")
            return
        if message.startswith("ACK,REQUEST_ON,ENABLED"):
            self.commanded_on = True
            self.power_switch.set_pending(True)
            self.pending_on_deadline = 0.0
            self.control_status.setText("Amplifier enable commanded — RF power unverified")
            self.set_status("STM32 accepted ON; monitor RF output separately", 6.0)
        elif message.startswith("ACK,REQUEST_ON,DENIED"):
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
            # Unknown replies never imply RF ON.
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.set_status("STM32: " + message, 6.0)

    # --------------------------------------------------------
    # CONNECTION STATUS
    # --------------------------------------------------------

    def update_connection(self, connected):
        self.serial_connected = connected
        if connected:
            self.cards["uart"].set_reading("Connected")
        else:
            self.cards["uart"].set_reading("Disconnected")
            self.cards["i2c"].set_reading("Unknown")

        if not connected:
            if self.commanded_on and not self.safety_latched:
                self.trigger_safety("UART connection lost")
            self.commanded_on = False
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.i2c_status.setText(
                "UART: Disconnected"
            )
            self.invalidate_telemetry()
            if self.safety_latched:
                self.rf_badge.setText("SAFETY TRIP")
                self.control_status.setText("SAFETY TRIP — ON locked")
            self.cards["uart"].set_reading("Disconnected")
            self.cards["i2c"].set_reading("Unknown")

    def show_error(self, message):
        self.commanded_on = False
        self.power_switch.set_pending(False)
        self.pending_on_deadline = 0.0
        self.cards["uart"].set_reading("Error")
        self.set_status("Serial error: " + message[:75], 6.0)

    # --------------------------------------------------------
    # UPDATE TELEMETRY
    # --------------------------------------------------------

    def trigger_safety(self, reason):
        """Secondary GUI shutdown and latched display; STM32 must enforce limits."""
        if self.safety_latched:
            return
        self.safety_latched = True
        self.safety_reason = reason
        # Queue the existing STM32 DISABLE command. This is best effort,
        # NOT independent protection or confirmation that RF has stopped.
        self.request_rf_off()
        self.last_safety_off_retry = time.monotonic()
        self.rf_badge.setText("SAFETY TRIP")
        self.control_status.setText("SAFETY TRIP — ON locked")
        self.set_status("SAFETY SHUTDOWN: " + reason, 3600.0)

    def update_telemetry(self, p):
        self.last_packet_time = time.monotonic()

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

        # Main measurement cards
        mapping = {
            "forward": "fwd_mdBm",
            "reflected": "refl_mdBm",
            "temperature": "temp_mC",
            "current": "current_mA",
            "voltage": "voltage_mV"
        }

        def power_plausible(key):
            # rf_valid=0 means STM32 sent a placeholder, not a real dBm reading.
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

        # Communications
        self.i2c_status.setText(
            "I²C: Connected"
            if p.get("conn") == 1
            else "I²C: Disconnected"
        )

        self.cards["i2c"].set_reading(
            "Connected" if p.get("conn") == 1 else "Disconnected"
        )
        self.cards["uart"].set_reading("Receiving")

        # Only calculate VSWR from TWO valid RF readings.
        # STM32's rf_valid=0 marks zero placeholders as non-measurements.
        if digital_valid and p.get("rf_valid") == 1:
            pf = scaled("fwd_mdBm")
            pr = scaled("refl_mdBm")
            vswr = calculate_vswr(pf, pr)
        else:
            vswr = None
        self.cards["vswr"].set_reading(
            f"{vswr:.3f}" if vswr is not None else "N/A"
        )

        # Check thresholds every fresh telemetry packet, only when the PA
        # is currently commanded enabled. This GUI check is NOT a hardware
        # safety controller; the STM32 must enforce the same checks locally.
        pa_enabled_now = p.get("enable") == 0 and p.get("alarm_in") == 0
        fault_bits = p.get("safety_trip", 0)
        if fault_bits:
            self.trigger_safety(f"STM32 fault code 0x{fault_bits:02X}")
        elif pa_enabled_now or self.commanded_on:
            if not digital_valid:
                self.trigger_safety("PA monitoring unavailable")
            elif p.get("alarm") is None:
                self.trigger_safety("Missing PA alarm status")
            elif p.get("alarm") != 0:
                self.trigger_safety("Internal PA alarm")
            else:
                current = scaled("current_mA")
                voltage = scaled("voltage_mV")
                temperature = scaled("temp_mC")
                if current is None or voltage is None or temperature is None:
                    self.trigger_safety("Missing safety measurement")
                elif current > SAFETY_CURRENT_LIMIT_A:
                    self.trigger_safety(f"Current {current:.2f} A > 15 A")
                elif voltage > SAFETY_VOLTAGE_LIMIT_V:
                    self.trigger_safety(f"Voltage {voltage:.2f} V > 32 V")
                elif temperature > SAFETY_TEMPERATURE_LIMIT_C:
                    self.trigger_safety(f"Temperature {temperature:.1f} C > {SAFETY_TEMPERATURE_LIMIT_C:g} C")
                elif (p.get("rf_valid") != 1 or vswr is None):
                    # Fail closed if the detector values cannot establish VSWR.
                    self.trigger_safety("VSWR measurement unavailable")
                elif (pf is not None and pf >= SAFETY_VSWR_MIN_FWD_DBM and
                      vswr > SAFETY_VSWR_LIMIT):
                    self.trigger_safety(f"VSWR {vswr:.2f} > 2.0")

        self.adc_status.setText(
            "ADC: Active"
            if analog_valid
            else "ADC: Not verified"
        )

        # GPIO status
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

        # No actual trigger pin feedback in current packet.
        self.diag_rows["trigger"].set_value(
            "Not monitored"
        )

        # Individual SCL/SDA line health isn't measured.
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

        # Analog channels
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

        # Communication details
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

        # Additional information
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

        if self.safety_latched:
            # If hardware continues reporting ENABLE CMD, repeat the
            # shutdown request at most once per second.
            if (pa_enabled_now and self.serial_connected and not self.demo and
                    time.monotonic() - self.last_safety_off_retry >= 1.0):
                self.worker.send_command("DISABLE")
                self.last_safety_off_retry = time.monotonic()
            self.rf_badge.setText("SAFETY TRIP")
            self.control_status.setText("SAFETY TRIP — ON locked")
            self.power_switch.set_pending(False)
            return

        # RF state:
        # GPIO levels show commanded pin states only.
        # They do NOT independently prove absence of RF.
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

        if time.monotonic() >= self.status_message_until:
            self.message.setText(
                "Live telemetry received"
                + (" [DEMO]" if self.demo else "")
            )

    # --------------------------------------------------------
    # TIMEOUT
    # --------------------------------------------------------

    def invalidate_telemetry(self):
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
        if (self.pending_on_deadline and
                time.monotonic() >= self.pending_on_deadline):
            self.power_switch.set_pending(False)
            self.pending_on_deadline = 0.0
            self.control_status.setText("ON request timed out — not authorized")
            self.set_status("No STM32 ON response: treated as denied")
        if (
            self.last_packet_time == 0
            or time.monotonic() - self.last_packet_time
               > TELEMETRY_TIMEOUT
        ):
            if self.commanded_on and not self.safety_latched:
                self.trigger_safety("UART telemetry timed out")
            self.invalidate_telemetry()
            if self.safety_latched:
                self.rf_badge.setText("SAFETY TRIP")
                self.control_status.setText("SAFETY TRIP — ON locked")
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
        if self.serial_connected and not self.demo and not self.exit_pending:
            self.worker.send_command("DISABLE")
            # Best-effort queue flush only; not hardware shutdown confirmation.
            self.worker.msleep(250)
        self.commanded_on = False
        self.worker.stop()
        self.worker.wait(1500)
        super().closeEvent(event)


# ============================================================
# APPLICATION START
# ============================================================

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
