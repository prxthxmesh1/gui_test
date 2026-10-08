import sys
import math
import random
import time
import os
import re
from enum import Enum, auto

from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QPushButton, QCheckBox, QGroupBox, QFrame,
    QProgressBar, QDialog, QLineEdit, QComboBox, QScrollArea, QScroller
)
from PySide6.QtGui import QFont, QColor, QPainter, QPen, QPainterPath

# ---------------------------------------------------------------------------
# OPTIONAL PYSerial
# ---------------------------------------------------------------------------
try:
    import serial
    PYSERIAL_AVAILABLE = True
except ImportError:
    PYSERIAL_AVAILABLE = False


# ===========================================================================
# 1. STM32 SERIAL PROTOCOL
# ===========================================================================
# STM32H755 Cortex-M7 LPUART1: PB6 = TX, PB7 = RX, 115200 baud, 8N1.
# Raspberry Pi UART: /dev/serial0, 3.3 V TTL (TX and RX crossed, shared GND).
#
# NEW UART TELEMETRY (all seven fields, one newline-terminated ASCII record):
# adc_ntc=32709,ntc_voltage=1.6470542,ntc_resistance=4683.24805,
# temperature_c=26.5642395,adc_rf=0,rf_voltage=0,pump_duty=95
# The two lines above describe ONE transmitted line, not two lines.
# Individual key=value or key: value lines are supported as well.
# Optional safety/status fields: ESTOP=0,PUMP=LOW.
#
# The original GUI firmware format is ALSO supported:
# TEMP=28.45,ESTOP=0,GREEN=1,YELLOW=0,RED=0,BUZZER=0,PUMP=LOW
#
# IMPORTANT: CubeIDE debugger/watch expressions are NOT transmitted over UART
# unless the STM32 firmware explicitly sends these numbers via LPUART1.
# The GUI only displays real received data; no screenshot values are hardcoded.
# Pump duty is a commanded PWM percentage, NOT measured pump flow.
# Without an explicit STM32 ESTOP and PUMP status, the GUI cannot establish
# the safety/interlock state and will remain in its non-READY state.
# The GUI's emission/power test workflow is a SOFTWARE-ONLY simulation.
# ===========================================================================

STM32_DATA_TIMEOUT_S = 2.0
STM32_NEW_FIELDS = (
    "adc_ntc", "ntc_voltage", "ntc_resistance", "temperature_c",
    "adc_rf", "rf_voltage", "pump_duty"
)
STM32_LEGACY_FIELDS = (
    "temp", "estop", "green", "yellow", "red", "buzzer", "pump"
)
STM32_OPTIONAL_FIELDS = ("estop", "pump", "green", "yellow", "red", "buzzer")


class MTAState(Enum):
    INITIALIZING = auto()
    STANDBY = auto()
    READY = auto()
    ACTIVE = auto()
    COMPLETE = auto()
    ABORTED = auto()
    CRITICAL_FAULT = auto()


# ===========================================================================
# 2. HARDWARE COMMUNICATION LAYER
# ===========================================================================
class HardwareCommunicationLayer:
    """Read-only STM32 telemetry. GUI power/fault tests remain simulations."""

    # Valid ASCII assignments such as "adc_ntc=32709" or "temp: 26.5".
    _FIELD_PATTERN = re.compile(r"([a-zA-Z_][a-zA-Z_0-9]*)\s*[:=]\s*([^,;\s]+)")

    def __init__(self):
        self.is_connected = False
        self.is_receiving_data = False
        self.serial = None
        self.last_rx_time = None
        self.last_serial_error = ""
        self._rx_buffer = bytearray()
        self._pending_fields = {}
        self._pending_since = None

        # All live STM32 measurements start out UNKNOWN, not zero.
        self.stm_temp = None
        self.stm_adc_ntc = None
        self.stm_ntc_voltage = None
        self.stm_ntc_resistance = None
        self.stm_adc_rf = None
        self.stm_rf_voltage = None
        self.stm_pump_duty = None
        self.stm_estop = None
        self.stm_green = None
        self.stm_yellow = None
        self.stm_red = None
        self.stm_buzzer = None
        self.stm_pump = "UNKNOWN"
        self.stm_protocol = None

        # GUI-only manually toggled conditions; NOT actual STM32 interlocks.
        self.hw_applicator_mated = False
        self.hw_pump_cover_closed = True
        self.sim_power = 0.0
        self.sim_pump_failure = False
        self.sim_amplifier_failure = False

    def connect_stm32(self, port=None, baudrate=115200):
        """Open the Pi's 3.3 V UART; allow a user-selected serial port."""
        if not PYSERIAL_AVAILABLE:
            return "pyserial is not installed. Run: pip install pyserial"
        if not port:
            port = "/dev/serial0" if os.name != "nt" else "COM3"

        try:
            self.serial = serial.Serial(
                port=port, baudrate=baudrate, bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                timeout=0, write_timeout=0.2
            )
            self.is_connected = True
            self.is_receiving_data = False  # Opening a port is not proof of data.
            self.last_rx_time = time.monotonic()  # Give STM32 time for first frame.
            self.last_serial_error = ""
            self._rx_buffer.clear()
            self._pending_fields.clear()
            self._pending_since = None
            self.clear_telemetry()
            return ""
        except Exception as e:
            self.disconnect_stm32()
            return str(e)

    def clear_telemetry(self):
        """Never treat stale or partial values as fresh measurements."""
        self.stm_temp = None
        self.stm_adc_ntc = None
        self.stm_ntc_voltage = None
        self.stm_ntc_resistance = None
        self.stm_adc_rf = None
        self.stm_rf_voltage = None
        self.stm_pump_duty = None
        self.stm_estop = None
        self.stm_green = None
        self.stm_yellow = None
        self.stm_red = None
        self.stm_buzzer = None
        self.stm_pump = "UNKNOWN"
        self.stm_protocol = None

    def disconnect_stm32(self):
        if self.serial is not None:
            try:
                if self.serial.is_open:
                    self.serial.close()
            except Exception:
                pass
        self.serial = None
        self.is_connected = False
        self.is_receiving_data = False
        self.last_rx_time = None
        self._rx_buffer.clear()
        self._pending_fields.clear()
        self._pending_since = None
        self.clear_telemetry()

    @classmethod
    def extract_stm32_fields(cls, line):
        """Extract serial key/value assignments without guessing ADC conversions."""
        line = line.strip()
        fields = {}
        for key, value in cls._FIELD_PATTERN.findall(line):
            fields[key.lower()] = value.strip()
        return fields

    @staticmethod
    def _float_value(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non-finite telemetry")
        return number

    @classmethod
    def parse_stm32_packet(cls, line):
        """Return a COMPLETE normalized packet, or None for incomplete/invalid data."""
        fields = cls.extract_stm32_fields(line)
        try:
            if all(name in fields for name in STM32_NEW_FIELDS):
                adc_ntc = cls._float_value(fields["adc_ntc"])
                adc_rf = cls._float_value(fields["adc_rf"])
                duty = cls._float_value(fields["pump_duty"])
                if not adc_ntc.is_integer() or not adc_rf.is_integer():
                    return None
                if not (0 <= duty <= 100):
                    return None
                packet = {
                    "protocol": "measurements",
                    "temp": cls._float_value(fields["temperature_c"]),
                    "adc_ntc": int(adc_ntc),
                    "ntc_voltage": cls._float_value(fields["ntc_voltage"]),
                    "ntc_resistance": cls._float_value(fields["ntc_resistance"]),
                    "adc_rf": int(adc_rf),
                    "rf_voltage": cls._float_value(fields["rf_voltage"]),
                    "pump_duty": duty,
                    "pump": fields.get("pump", "UNKNOWN").upper(),
                    "estop": None,
                }
                if "estop" in fields:
                    packet["estop"] = int(fields["estop"])
                for name in ("green", "yellow", "red", "buzzer"):
                    packet[name] = int(fields[name]) if name in fields else None
                if packet["estop"] not in (None, 0, 1):
                    return None
                return packet

            if all(name in fields for name in STM32_LEGACY_FIELDS):
                packet = {
                    "protocol": "legacy",
                    "temp": cls._float_value(fields["temp"]),
                    "estop": int(fields["estop"]),
                    "green": int(fields["green"]),
                    "yellow": int(fields["yellow"]),
                    "red": int(fields["red"]),
                    "buzzer": int(fields["buzzer"]),
                    "pump": fields["pump"].upper(),
                    "adc_ntc": None, "ntc_voltage": None,
                    "ntc_resistance": None, "adc_rf": None,
                    "rf_voltage": None, "pump_duty": None,
                }
                if packet["estop"] not in (0, 1):
                    return None
                return packet
        except (ValueError, TypeError, OverflowError):
            return None
        return None

    def _consume_line(self, line):
        """Accept complete CSV packets OR seven single-field UART lines."""
        packet = self.parse_stm32_packet(line)
        if packet is not None:
            self._pending_fields.clear()
            self._pending_since = None
            self.apply_stm32_packet(packet)
            return True

        fields = self.extract_stm32_fields(line)
        if not fields or not any(k in fields for k in STM32_NEW_FIELDS):
            return False

        now = time.monotonic()
        if self._pending_since is None or now - self._pending_since > STM32_DATA_TIMEOUT_S:
            self._pending_fields.clear()
            self._pending_since = now
        # A repeated ADC start marks a new update before a prior one completed.
        elif "adc_ntc" in fields and "adc_ntc" in self._pending_fields:
            self._pending_fields.clear()
            self._pending_since = now

        accepted = set(STM32_NEW_FIELDS) | set(STM32_OPTIONAL_FIELDS)
        self._pending_fields.update({k: v for k, v in fields.items() if k in accepted})
        if all(k in self._pending_fields for k in STM32_NEW_FIELDS):
            combined = ",".join(f"{k}={v}" for k, v in self._pending_fields.items())
            self._pending_fields.clear()
            self._pending_since = None
            packet = self.parse_stm32_packet(combined)
            if packet is not None:
                self.apply_stm32_packet(packet)
                return True
        return False

    def poll_stm32(self):
        """Nonblocking Raspberry Pi UART receiver called by the GUI timer."""
        if not self.is_connected or self.serial is None:
            return False
        got_packet = False
        try:
            # Drain a bounded amount of data without blocking Qt's event loop.
            for _ in range(8):
                count = self.serial.in_waiting
                if count <= 0:
                    break
                chunk = self.serial.read(min(count, 4096))
                if not chunk:
                    break
                # Accept LF, CRLF and CR-only line termination.
                self._rx_buffer.extend(chunk.replace(b"\r", b"\n"))
                if len(self._rx_buffer) > 16384:
                    # Recover from garbage/oversized unterminated UART messages.
                    self._rx_buffer.clear()
                    self._pending_fields.clear()
                    self._pending_since = None
                    continue
                while b"\n" in self._rx_buffer:
                    raw, _, rest = self._rx_buffer.partition(b"\n")
                    self._rx_buffer = bytearray(rest)
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line and self._consume_line(line):
                        got_packet = True
        except Exception as exc:
            self.last_serial_error = str(exc)
            self.disconnect_stm32()
            return None

        if self.last_rx_time is not None and (
            time.monotonic() - self.last_rx_time > STM32_DATA_TIMEOUT_S
        ):
            self.is_receiving_data = False
            self.clear_telemetry()
            return None
        return got_packet

    def apply_stm32_packet(self, packet):
        self.stm_temp = packet["temp"]
        self.stm_adc_ntc = packet["adc_ntc"]
        self.stm_ntc_voltage = packet["ntc_voltage"]
        self.stm_ntc_resistance = packet["ntc_resistance"]
        self.stm_adc_rf = packet["adc_rf"]
        self.stm_rf_voltage = packet["rf_voltage"]
        self.stm_pump_duty = packet["pump_duty"]
        self.stm_estop = packet["estop"]
        self.stm_green = packet["green"]
        self.stm_yellow = packet["yellow"]
        self.stm_red = packet["red"]
        self.stm_buzzer = packet["buzzer"]
        self.stm_pump = packet["pump"]
        self.stm_protocol = packet["protocol"]
        self.last_rx_time = time.monotonic()
        self.is_receiving_data = True

    def fetch_power(self, target_power, is_active):
        """
        Power remains GUI-side simulated/manual as requested.
        It is NOT used to drive STM32 pump/LED/buzzer logic.
        """
        if is_active:
            self.sim_power += (target_power - self.sim_power) * 0.18
            self.sim_power += random.uniform(-1.0, 1.0)
            self.sim_power = max(0.0, self.sim_power)
        else:
            self.sim_power += (0.0 - self.sim_power) * 0.20

        return self.sim_power

    def reset_power(self):
        self.sim_power = 0.0

    def simulate_pump_failure(self, enabled=True):
        """
        GUI test only. Does NOT command the real pump.
        When enabled, the GUI treats a missing/non-running cooling pump
        as a critical hardware fault.
        """
        self.sim_pump_failure = enabled

    def simulate_amplifier_failure(self, enabled=True):
        self.sim_amplifier_failure = enabled


# ===========================================================================
# 3. ALERT POPUP
# ===========================================================================
class AlertPopup(QDialog):
    def __init__(self, title, message, border_color="#D97706", parent=None):
        super().__init__(parent)
        self.setFixedSize(440, 180)
        self.setModal(True)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)

        self.setStyleSheet("QDialog { background-color: #F8FAFC; }")

        layout = QVBoxLayout(self)

        frame = QFrame()
        frame.setStyleSheet(
            f"background-color: #FFFFFF; border: 2px solid {border_color}; "
            "border-radius: 8px;"
        )

        frame_layout = QVBoxLayout(frame)

        lbl_title = QLabel(f"⚠ {title.upper()}")
        lbl_title.setStyleSheet(
            f"color: {border_color}; font-size: 15px; "
            "font-weight: bold; border: none;"
        )

        lbl_msg = QLabel(message)
        lbl_msg.setWordWrap(True)
        lbl_msg.setStyleSheet(
            "color: #334155; font-size: 13px; border: none;"
        )

        btn_ack = QPushButton("✓ ACKNOWLEDGE")
        btn_ack.clicked.connect(self.accept)

        frame_layout.addWidget(lbl_title)
        frame_layout.addWidget(lbl_msg)
        frame_layout.addStretch()
        frame_layout.addWidget(btn_ack, alignment=Qt.AlignRight)

        layout.addWidget(frame)


# ===========================================================================
# 4. LIVE POWER + TEMPERATURE GRAPH
# ===========================================================================
class LiveWaveformWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)

        self.setMinimumHeight(180)

        self.power_history = []
        self.temp_history = []

        self.max_pts = 60

        self.M_LEFT = 50
        self.M_TOP = 25
        self.M_RIGHT = 50
        self.M_BOTTOM = 35

    def push_metrics(self, power, temp):
        self.power_history.append(power)
        self.temp_history.append(temp)

        if len(self.power_history) > self.max_pts:
            self.power_history.pop(0)
            self.temp_history.pop(0)

        self.update()

    def reset_chart(self):
        self.power_history.clear()
        self.temp_history.clear()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        w = self.width()
        h = self.height()

        plot_w = w - self.M_LEFT - self.M_RIGHT
        plot_h = h - self.M_TOP - self.M_BOTTOM

        painter.fillRect(self.rect(), QColor("#F8FAFC"))
        painter.fillRect(
            self.M_LEFT, self.M_TOP,
            plot_w, plot_h,
            QColor("#FFFFFF")
        )

        # Grid
        painter.setPen(QPen(QColor("#E2E8F0"), 1, Qt.DashLine))

        for i in range(1, 5):
            gy = self.M_TOP + int(plot_h * i / 5)
            painter.drawLine(
                self.M_LEFT, gy,
                self.M_LEFT + plot_w, gy
            )

        for i in range(1, 6):
            gx = self.M_LEFT + int(plot_w * i / 6)
            painter.drawLine(
                gx, self.M_TOP,
                gx, self.M_TOP + plot_h
            )

        painter.setPen(QPen(QColor("#94A3B8"), 1))
        painter.drawRect(
            self.M_LEFT, self.M_TOP,
            plot_w, plot_h
        )

        painter.setFont(QFont("Segoe UI", 7))

        # Power axis
        painter.setPen(QColor("#0891B2"))
        for i in range(6):
            val = i * 30
            y = self.M_TOP + plot_h - int((val / 150.0) * plot_h)
            painter.drawText(
                0, y - 6,
                self.M_LEFT - 4, 12,
                Qt.AlignRight | Qt.AlignVCenter,
                str(val)
            )

        painter.drawText(2, 5, 60, 15, Qt.AlignLeft, "Power (W)")

        # Temperature axis
        painter.setPen(QColor("#D97706"))

        for i in range(5):
            val = 20 + i * 10
            y = self.M_TOP + plot_h - int(
                ((val - 20.0) / 40.0) * plot_h
            )

            painter.drawText(
                self.M_LEFT + plot_w + 4,
                y - 6,
                self.M_RIGHT - 4,
                12,
                Qt.AlignLeft | Qt.AlignVCenter,
                str(val)
            )

        painter.drawText(
            self.M_LEFT + plot_w + 4,
            5,
            60,
            15,
            Qt.AlignLeft,
            "Temp (°C)"
        )

        if len(self.power_history) < 2:
            painter.setPen(QColor("#94A3B8"))
            painter.drawText(
                self.M_LEFT,
                self.M_TOP,
                plot_w,
                plot_h,
                Qt.AlignCenter,
                "Waiting for STM32 telemetry..."
            )
            return

        def plot_x(idx):
            return self.M_LEFT + (idx / self.max_pts) * plot_w

        def plot_y_pwr(val):
            return (
                self.M_TOP
                + plot_h
                - min(1.0, max(0.0, val / 150.0)) * plot_h
            )

        def plot_y_tmp(val):
            return (
                self.M_TOP
                + plot_h
                - min(
                    1.0,
                    max(0.0, (val - 20.0) / 40.0)
                ) * plot_h
            )

        # Power curve
        painter.setPen(QPen(QColor("#0891B2"), 2))

        path_p = QPainterPath()
        path_p.moveTo(
            plot_x(0),
            plot_y_pwr(self.power_history[0])
        )

        for i in range(1, len(self.power_history)):
            path_p.lineTo(
                plot_x(i),
                plot_y_pwr(self.power_history[i])
            )

        painter.drawPath(path_p)

        # Temperature curve
        painter.setPen(QPen(QColor("#D97706"), 2))

        path_t = QPainterPath()
        path_t.moveTo(
            plot_x(0),
            plot_y_tmp(self.temp_history[0])
        )

        for i in range(1, len(self.temp_history)):
            path_t.lineTo(
                plot_x(i),
                plot_y_tmp(self.temp_history[i])
            )

        painter.drawPath(path_t)

        # 50 C STM32 threshold
        warn_y = plot_y_tmp(50.0)

        painter.setPen(
            QPen(QColor("#EF4444"), 1, Qt.DashLine)
        )
        painter.drawLine(
            self.M_LEFT,
            warn_y,
            self.M_LEFT + plot_w,
            warn_y
        )


# ===========================================================================
# 5. MAIN GUI
# ===========================================================================
class MTAProrotypeController(QMainWindow):

    def __init__(self):
        super().__init__()

        self.setWindowTitle(
            "MICROWAVE THERMAL ABLATION — STM32 CONTROLLER"
        )

        self.setMinimumSize(960, 600)
        self.resize(1100, 700)

        self.hw = HardwareCommunicationLayer()

        self.current_state = MTAState.INITIALIZING

        # Manual GUI settings
        self.set_power = 60
        self.set_time_seconds = 0
        self.ms_remaining = 0
        self.track_mode = False

        self.live_power = 0.0
        self.live_temp = 0.0

        self.last_temp_zone = None
        self.last_notification_time = 0.0

        self.app_settings = {
            "default_power": 60,
            "default_time": 0
        }

        # Main GUI/system timer
        self.master_timer = QTimer()
        self.master_timer.setInterval(100)
        self.master_timer.timeout.connect(self.process_system_tick)

        # STM32 telemetry polling
        self.stm32_timer = QTimer()
        self.stm32_timer.setInterval(100)
        self.stm32_timer.timeout.connect(self.poll_stm32)
        self.stm32_timer.start()

        self.init_theme_stylesheet()
        self.build_ui()

        self.set_system_state(MTAState.STANDBY)
        self.evaluate_hardware_matrix()

    # -----------------------------------------------------------------------
    # STYLE
    # -----------------------------------------------------------------------
    def init_theme_stylesheet(self):
        self.setStyleSheet("""
            QMainWindow {
                background-color: #F8FAFC;
            }

            QWidget {
                color: #334155;
                font-family: 'Segoe UI', Arial, sans-serif;
            }

            QGroupBox {
                border: 1px solid #CBD5E1;
                border-radius: 6px;
                margin-top: 9px;
                font-weight: bold;
                font-size: 12px;
                background-color: #FFFFFF;
            }

            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
                color: #0284C7;
            }

            QPushButton {
                background-color: #F1F5F9;
                border: 1px solid #CBD5E1;
                border-radius: 4px;
                padding: 6px 12px;
                font-weight: bold;
                color: #1E293B;
            }

            QPushButton:hover {
                background-color: #E2E8F0;
                border-color: #0284C7;
            }

            QPushButton:pressed {
                background-color: #0284C7;
                color: white;
            }

            QPushButton:disabled {
                background-color: #F8FAFC;
                color: #94A3B8;
                border-color: #E2E8F0;
            }

            QProgressBar {
                border: 1px solid #CBD5E1;
                border-radius: 4px;
                text-align: center;
                background-color: #F1F5F9;
                font-weight: bold;
                color: #1E293B;
            }

            QProgressBar::chunk {
                background-color: #0EA5E9;
            }

            QCheckBox {
                spacing: 8px;
                font-size: 13px;
                font-weight: bold;
                color: #475569;
            }

            QCheckBox::indicator {
                border: 1px solid #CBD5E1;
                border-radius: 3px;
                background: #FFFFFF;
                width: 14px;
                height: 14px;
            }

            QCheckBox::indicator:checked {
                background-color: #0EA5E9;
                border-color: #0284C7;
            }
        """)

    # -----------------------------------------------------------------------
    # UI
    # -----------------------------------------------------------------------
    def build_ui(self):
        main_widget = QWidget()
        self.setCentralWidget(main_widget)

        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(8, 8, 8, 8)
        main_layout.setSpacing(8)

        # ================================================================
        # HEADER
        # ================================================================
        header = QHBoxLayout()

        lbl_title = QLabel(
            "MICROWAVE THERMAL ABLATION — STM32 HARDWARE CONTROLLER"
        )

        lbl_title.setStyleSheet(
            "font-size: 15px; font-weight: bold; color: #1E293B;"
        )

        self.badge_hw_status = QLabel(
            "🔴 STM32: NOT CONNECTED"
        )

        self.badge_hw_status.setStyleSheet(
            "font-weight: bold; background-color: #FEE2E2; "
            "color: #991B1B; border: 1px solid #FECACA; "
            "border-radius: 4px; padding: 4px 10px; font-size: 11px;"
        )

        btn_settings = QPushButton("⚙ SETTINGS")
        btn_settings.clicked.connect(self.show_settings_dialog)

        self.badge_state = QLabel("STANDBY")
        self.badge_state.setFixedSize(150, 28)
        self.badge_state.setAlignment(Qt.AlignCenter)

        header.addWidget(lbl_title)
        header.addStretch()
        header.addWidget(self.badge_hw_status)
        header.addSpacing(8)
        header.addWidget(btn_settings)
        header.addSpacing(8)
        header.addWidget(self.badge_state)

        main_layout.addLayout(header)

        # ================================================================
        # SPLIT
        # ================================================================
        split_layout = QHBoxLayout()

        # ================================================================
        # LEFT
        # ================================================================
        left_content = QWidget()
        left_layout = QVBoxLayout(left_content)
        left_layout.setContentsMargins(0, 0, 4, 0)

        # STM32 connection
        grp_stm = QGroupBox("STM32 LPUART1 — LIVE CONTROLLER LINK")
        l_stm = QGridLayout(grp_stm)

        l_stm.addWidget(QLabel("Serial Port:"), 0, 0)

        self.input_stm32_port = QLineEdit("COM3" if os.name == "nt" else "/dev/serial0")
        l_stm.addWidget(self.input_stm32_port, 0, 1)

        l_stm.addWidget(QLabel("Baud Rate:"), 1, 0)

        self.combo_stm32_baud = QComboBox()
        self.combo_stm32_baud.addItems(
            ["115200", "9600", "19200", "38400", "57600"]
        )
        self.combo_stm32_baud.setCurrentText("115200")

        l_stm.addWidget(self.combo_stm32_baud, 1, 1)

        self.btn_stm32_connect = QPushButton(
            "CONNECT STM32"
        )

        self.btn_stm32_connect.setStyleSheet(
            "background-color: #EFF6FF; color: #1D4ED8; "
            "border: 1px solid #BFDBFE;"
        )

        self.btn_stm32_connect.clicked.connect(
            self.toggle_stm32_connection
        )

        l_stm.addWidget(
            self.btn_stm32_connect,
            2, 0, 1, 2
        )

        self.lbl_stm32_status = QLabel(
            "Not connected — temperature requires STM32 telemetry."
        )

        self.lbl_stm32_status.setWordWrap(True)
        self.lbl_stm32_status.setStyleSheet(
            "color:#64748B; font-size:10.5px;"
        )

        l_stm.addWidget(
            self.lbl_stm32_status,
            3, 0, 1, 2
        )

        left_layout.addWidget(grp_stm)

        # ================================================================
        # EXPOSURE PARAMETERS
        # ================================================================
        grp_prm = QGroupBox("EXPOSURE PARAMETERS")
        l_prm = QGridLayout(grp_prm)

        self.lbl_power_setpoint = QLabel("Power: 60 W")
        self.lbl_power_setpoint.setFont(
            QFont("Segoe UI", 11, QFont.Bold)
        )

        btn_pd = QPushButton("-20 W")
        btn_pd.clicked.connect(
            lambda: self.adjust_power(-20)
        )

        btn_pu = QPushButton("+20 W")
        btn_pu.clicked.connect(
            lambda: self.adjust_power(20)
        )

        self.lbl_time_setpoint = QLabel("Time: 0:00")
        self.lbl_time_setpoint.setFont(
            QFont("Segoe UI", 11, QFont.Bold)
        )

        btn_td = QPushButton("-10s")
        btn_td.clicked.connect(
            lambda: self.adjust_time(-10)
        )

        btn_tu = QPushButton("+10s")
        btn_tu.clicked.connect(
            lambda: self.adjust_time(10)
        )

        self.btn_track_mode = QPushButton(
            "TRACK MODE [OFF]"
        )
        self.btn_track_mode.clicked.connect(
            self.toggle_track_mode
        )

        l_prm.addWidget(
            self.lbl_power_setpoint, 0, 0
        )
        l_prm.addWidget(btn_pd, 0, 1)
        l_prm.addWidget(btn_pu, 0, 2)

        l_prm.addWidget(
            self.lbl_time_setpoint, 1, 0
        )
        l_prm.addWidget(btn_td, 1, 1)
        l_prm.addWidget(btn_tu, 1, 2)

        l_prm.addWidget(
            self.btn_track_mode, 2, 0, 1, 3
        )

        left_layout.addWidget(grp_prm)

        # ================================================================
        # MASTER EMISSION
        # ================================================================
        self.btn_emission_master = QPushButton(
            "START MICROWAVE EMISSION"
        )

        self.btn_emission_master.setFont(
            QFont("Segoe UI", 12, QFont.Bold)
        )

        self.btn_emission_master.setMinimumHeight(50)

        self.btn_emission_master.clicked.connect(
            self.handle_emission_master_press
        )

        left_layout.addWidget(
            self.btn_emission_master
        )

        # ================================================================
        # MANUAL / RANDOM HARDWARE CONDITIONS
        # ================================================================
        grp_sensors = QGroupBox(
            "MANUAL HARDWARE CONDITIONS"
        )

        l_sen = QVBoxLayout(grp_sensors)

        self.chk_applicator = QCheckBox(
            "Applicator Cartridge Mated"
        )

        self.chk_applicator.setChecked(False)

        self.chk_applicator.stateChanged.connect(
            self.on_interlock_toggled
        )

        self.chk_pump_cover = QCheckBox(
            "Pump Housing Cover Closed"
        )

        self.chk_pump_cover.setChecked(True)

        self.chk_pump_cover.stateChanged.connect(
            self.on_interlock_toggled
        )

        l_sen.addWidget(self.chk_applicator)
        l_sen.addWidget(self.chk_pump_cover)

        self.lbl_pump_logic = QLabel(
            "Cooling pump: WAITING FOR STM32"
        )

        self.lbl_pump_logic.setStyleSheet(
            "font-weight:bold; color:#475569;"
        )

        l_sen.addWidget(self.lbl_pump_logic)

        left_layout.addWidget(grp_sensors)

        # ================================================================
        # FAULT TESTING
        # ================================================================
        grp_fault = QGroupBox(
            "FAULT / FAILURE TESTING"
        )

        l_fault = QVBoxLayout(grp_fault)

        self.btn_pump_failure = QPushButton(
            "SIMULATE COOLING PUMP FAILURE"
        )

        self.btn_pump_failure.setStyleSheet(
            "background-color:#FFF7ED; color:#9A3412; "
            "border:1px solid #FED7AA;"
        )

        self.btn_pump_failure.clicked.connect(
            self.toggle_pump_failure_test
        )

        l_fault.addWidget(
            self.btn_pump_failure
        )

        self.btn_amp_failure = QPushButton(
            "SIMULATE AMPLIFIER FAILURE"
        )

        self.btn_amp_failure.setStyleSheet(
            "background-color:#F3E8FF; color:#6B21A8; "
            "border:1px solid #DDD6FE;"
        )

        self.btn_amp_failure.clicked.connect(
            self.toggle_amplifier_failure_test
        )

        l_fault.addWidget(
            self.btn_amp_failure
        )

        left_layout.addWidget(grp_fault)
        left_layout.addStretch()

        split_layout.addWidget(
            left_content, 2
        )

        # ================================================================
        # RIGHT
        # ================================================================
        right_content = QWidget()
        right_layout = QVBoxLayout(right_content)
        right_layout.setContentsMargins(4, 0, 0, 0)

        # ================================================================
        # TELEMETRY
        # ================================================================
        grp_telemetry = QGroupBox(
            "LIVE MTA MONITORING"
        )

        telemetry_grid = QGridLayout(
            grp_telemetry
        )

        lbl_t1 = QLabel("TIME REMAINING")
        lbl_t1.setStyleSheet(
            "color:#64748B; font-size:10px; font-weight:bold;"
        )

        self.lbl_time_display = QLabel("0:00")
        self.lbl_time_display.setFont(
            QFont("Consolas", 26, QFont.Bold)
        )

        lbl_t2 = QLabel("POWER (GUI SIMULATION)")
        lbl_t2.setStyleSheet(
            "color:#64748B; font-size:10px; font-weight:bold;"
        )

        self.lbl_power_display = QLabel("0.0 W")
        self.lbl_power_display.setFont(
            QFont("Consolas", 26, QFont.Bold)
        )
        self.lbl_power_display.setStyleSheet(
            "color:#0891B2;"
        )

        lbl_t3 = QLabel("STM32 TEMPERATURE")
        lbl_t3.setStyleSheet(
            "color:#64748B; font-size:10px; font-weight:bold;"
        )

        self.lbl_temp_display = QLabel("--.- °C")
        self.lbl_temp_display.setFont(
            QFont("Consolas", 26, QFont.Bold)
        )
        self.lbl_temp_display.setStyleSheet(
            "color:#D97706;"
        )

        telemetry_grid.addWidget(
            lbl_t1, 0, 0
        )
        telemetry_grid.addWidget(
            self.lbl_time_display, 1, 0
        )

        telemetry_grid.addWidget(
            lbl_t2, 0, 1
        )
        telemetry_grid.addWidget(
            self.lbl_power_display, 1, 1
        )

        telemetry_grid.addWidget(
            lbl_t3, 0, 2
        )
        telemetry_grid.addWidget(
            self.lbl_temp_display, 1, 2
        )

        self.progress_ablation = QProgressBar()
        self.progress_ablation.setValue(0)

        telemetry_grid.addWidget(
            self.progress_ablation,
            2, 0, 1, 3
        )

        right_layout.addWidget(
            grp_telemetry
        )

        # ================================================================
        # STM32 STATUS SUMMARY
        # ================================================================
        grp_status = QGroupBox(
            "STM32 SAFETY / COOLING STATUS"
        )

        status_grid = QGridLayout(grp_status)

        status_grid.addWidget(
            QLabel("TEMPERATURE ZONE:"), 0, 0
        )

        self.lbl_temp_zone = QLabel(
            "WAITING"
        )
        self.lbl_temp_zone.setFont(
            QFont("Segoe UI", 11, QFont.Bold)
        )

        status_grid.addWidget(
            self.lbl_temp_zone, 0, 1
        )

        status_grid.addWidget(
            QLabel("COOLING PUMP:"), 1, 0
        )

        self.lbl_pump_display = QLabel(
            "WAITING"
        )
        self.lbl_pump_display.setFont(
            QFont("Segoe UI", 11, QFont.Bold)
        )

        status_grid.addWidget(
            self.lbl_pump_display, 1, 1
        )

        status_grid.addWidget(
            QLabel("E-STOP:"), 2, 0
        )

        self.lbl_estop_display = QLabel(
            "NOT RECEIVED"
        )

        self.lbl_estop_display.setFont(
            QFont("Segoe UI", 11, QFont.Bold)
        )

        status_grid.addWidget(
            self.lbl_estop_display, 2, 1
        )

        # Compact live readout: all six additional debugger measurements are
        # shown without changing the existing panels or their arrangement.
        self.lbl_stm32_raw_values = QLabel(
            "NTC ADC: --    NTC V: --    NTC R: --\n"
            "RF ADC: --    RF V: --    PUMP PWM: --"
        )
        self.lbl_stm32_raw_values.setWordWrap(True)
        self.lbl_stm32_raw_values.setStyleSheet(
            "font-size:11px; color:#334155; font-weight:bold;"
        )
        status_grid.addWidget(self.lbl_stm32_raw_values, 3, 0, 1, 2)

        right_layout.addWidget(
            grp_status
        )

        # ================================================================
        # GRAPH
        # ================================================================
        grp_graph = QGroupBox(
            "REAL-TIME TREATMENT WAVEFORMS "
            "(Teal: Power | Amber: STM32 Temperature)"
        )

        l_graph = QVBoxLayout(grp_graph)

        self.waveforms = LiveWaveformWidget()
        l_graph.addWidget(
            self.waveforms
        )

        right_layout.addWidget(
            grp_graph
        )

        # ================================================================
        # NOTIFICATION / FAULT TEST BUTTONS
        # ================================================================
        grp_faults = QGroupBox(
            "NOTIFICATIONS / FAULT TESTING"
        )

        l_flt = QHBoxLayout(grp_faults)

        btn_f_temp = QPushButton(
            "Simulate High Temperature Notification"
        )

        btn_f_temp.setStyleSheet(
            "background-color:#EF4444; color:white;"
        )

        btn_f_temp.clicked.connect(
            self.simulate_high_temp_notification
        )

        btn_f_refl = QPushButton(
            "Simulate Amplifier Failure"
        )

        btn_f_refl.setStyleSheet(
            "background-color:#7C3AED; color:white;"
        )

        btn_f_refl.clicked.connect(
            self.toggle_amplifier_failure_test
        )

        btn_f_loss = QPushButton(
            "Simulate STM32 Data Loss"
        )

        btn_f_loss.setStyleSheet(
            "background-color:#D97706; color:white;"
        )

        btn_f_loss.clicked.connect(
            self.simulate_data_loss
        )

        l_flt.addWidget(btn_f_temp)
        l_flt.addWidget(btn_f_refl)
        l_flt.addWidget(btn_f_loss)

        right_layout.addWidget(
            grp_faults
        )

        split_layout.addWidget(
            right_content, 3
        )

        main_layout.addLayout(
            split_layout
        )

        # ================================================================
        # BOTTOM CONSOLE
        # ================================================================
        cons = QFrame()

        cons.setStyleSheet(
            "background-color:#F1F5F9; "
            "border:1px solid #E2E8F0; "
            "border-radius:4px;"
        )

        lc = QHBoxLayout(cons)
        lc.setContentsMargins(8, 6, 8, 6)

        self.lbl_c_badge = QLabel(
            " STATUS "
        )

        self.lbl_c_badge.setStyleSheet(
            "font-weight:bold; color:white; "
            "background-color:#0EA5E9; "
            "border-radius:3px; padding:3px 8px; "
            "font-size:11px;"
        )

        self.lbl_c_text = QLabel(
            "System initialized. Connect STM32 LPUART1."
        )

        self.lbl_c_text.setStyleSheet(
            "font-size:12px; font-weight:bold; "
            "color:#1E293B;"
        )

        lc.addWidget(
            self.lbl_c_badge
        )
        lc.addWidget(
            self.lbl_c_text, 1
        )

        main_layout.addWidget(
            cons
        )

        # Preserve every existing panel/column while keeping the complete GUI
        # reachable on either 800x480 or 1024x600 Waveshare touch displays.
        screen = QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            sw, sh = available.width(), available.height()
            if sw > 0 and sh > 0 and (sw < 1100 or sh < 700):
                self.setMinimumSize(min(960, sw), min(600, sh))
                self.resize(min(1100, sw), min(700, sh))
                if sw < 960 or sh < 680:
                    main_widget.setMinimumSize(960, 680)
                    scrolling = QScrollArea()
                    scrolling.setWidgetResizable(False)
                    scrolling.setFrameShape(QFrame.NoFrame)
                    scrolling.setWidget(self.takeCentralWidget())
                    self.setCentralWidget(scrolling)
                    # Enable finger-drag scrolling, not just thin scrollbars.
                    QScroller.grabGesture(scrolling.viewport(), QScroller.ScrollerGestureType.TouchGesture)

    # -----------------------------------------------------------------------
    # STM32 CONNECTION
    # -----------------------------------------------------------------------
    def toggle_stm32_connection(self):
        if self.hw.is_connected:
            self.hw.disconnect_stm32()
            self.input_stm32_port.setEnabled(True)
            self.combo_stm32_baud.setEnabled(True)
            self.clear_stm32_status_display()

            self.btn_stm32_connect.setText(
                "CONNECT STM32"
            )

            self.badge_hw_status.setText(
                "🔴 STM32: DISCONNECTED"
            )

            self.badge_hw_status.setStyleSheet(
                "font-weight:bold; background-color:#FEE2E2; "
                "color:#991B1B; border:1px solid #FECACA; "
                "border-radius:4px; padding:4px 10px; font-size:11px;"
            )

            self.lbl_stm32_status.setText(
                "STM32 disconnected. Temperature telemetry unavailable."
            )

            self.update_console(
                "WARN",
                "STM32 LPUART1 link disconnected."
            )

            self.set_system_state(
                MTAState.STANDBY
            )

        else:
            port = self.input_stm32_port.text().strip()
            baud = int(
                self.combo_stm32_baud.currentText()
            )

            error = self.hw.connect_stm32(
                port, baud
            )

            if error:
                self.lbl_stm32_status.setText(
                    f"Connection failed: {error}"
                )

                self.lbl_stm32_status.setStyleSheet(
                    "color:#DC2626; font-size:10.5px;"
                )

                self.update_console(
                    "ERROR",
                    f"STM32 connection failed: {error}"
                )

                return

            self.btn_stm32_connect.setText(
                "DISCONNECT STM32"
            )

            self.input_stm32_port.setEnabled(False)
            self.combo_stm32_baud.setEnabled(False)

            self.lbl_stm32_status.setText(
                f"UART opened on {port} @ {baud}. Waiting for STM32 data..."
            )

            self.lbl_stm32_status.setStyleSheet(
                "color:#166534; font-size:10.5px;"
            )

            self.update_console(
                "INFO",
                f"STM32 LPUART1 connected on {port} @ {baud}."
            )

    @Slot()
    def poll_stm32(self):
        result = self.hw.poll_stm32()
        if result is None:
            self.badge_hw_status.setText("🔴 STM32: DATA TIMEOUT")
            self.badge_hw_status.setStyleSheet(
                "font-weight:bold; background-color:#FEE2E2; "
                "color:#991B1B; border:1px solid #FECACA; "
                "border-radius:4px; padding:4px 10px; font-size:11px;"
            )
            if not self.hw.is_connected:
                self.btn_stm32_connect.setText("CONNECT STM32")
                self.input_stm32_port.setEnabled(True)
                self.combo_stm32_baud.setEnabled(True)
            reason = (f"UART error: {self.hw.last_serial_error}" if self.hw.last_serial_error
                      else "No fresh STM32 telemetry. Check UART pins and STM32 transmit code.")
            self.lbl_stm32_status.setText(reason)
            self.clear_stm32_status_display()
            if self.current_state == MTAState.ACTIVE:
                self.trigger_critical_safety_trip(
                    "STM32 DATA LOSS",
                    "Temperature/safety telemetry was lost during the GUI simulation."
                )
            else:
                self.evaluate_hardware_matrix()
            return

        if result is True:
            self.badge_hw_status.setText("🟢 STM32: LIVE DATA RX")
            self.badge_hw_status.setStyleSheet(
                "font-weight:bold; background-color:#D1FAE5; "
                "color:#065F46; border:1px solid #A7F3D0; "
                "border-radius:4px; padding:4px 10px; font-size:11px;"
            )
            self.lbl_stm32_status.setText(
                f"Live STM32 UART data — {self.hw.stm_temp:.2f} °C"
            )
            self.live_temp = self.hw.stm_temp
            self.lbl_temp_display.setText(f"{self.live_temp:.2f} °C")
            self.update_stm32_status_display()
            self.evaluate_temperature_notifications()
            if self.current_state == MTAState.ACTIVE:
                self.waveforms.push_metrics(self.live_power, self.live_temp)
            self.evaluate_hardware_matrix()

    def clear_stm32_status_display(self):
        self.live_temp = 0.0
        self.lbl_temp_display.setText("--.- °C")
        self.lbl_temp_zone.setText("NO LIVE DATA")
        self.lbl_pump_display.setText("UNKNOWN")
        self.lbl_pump_logic.setText("Cooling pump: WAITING FOR STM32")
        self.lbl_estop_display.setText("NOT RECEIVED")
        self.lbl_stm32_raw_values.setText(
            "NTC ADC: --    NTC V: --    NTC R: --\n"
            "RF ADC: --    RF V: --    PUMP PWM: --"
        )
        self.last_temp_zone = None

    # -----------------------------------------------------------------------
    # STM32 STATUS DISPLAY
    # -----------------------------------------------------------------------
    def update_stm32_status_display(self):
        temp = self.hw.stm_temp
        if temp is None:
            self.clear_stm32_status_display()
            return

        if self.hw.stm_estop is None:
            self.lbl_estop_display.setText("NOT REPORTED")
            self.lbl_estop_display.setStyleSheet("color:#A16207; font-weight:bold;")
        elif self.hw.stm_estop:
            self.lbl_estop_display.setText("PRESSED")
            self.lbl_estop_display.setStyleSheet("color:#991B1B; font-weight:bold;")
        else:
            self.lbl_estop_display.setText("NORMAL (REPORTED)")
            self.lbl_estop_display.setStyleSheet("color:#166534; font-weight:bold;")

        pump = self.hw.stm_pump
        duty = self.hw.stm_pump_duty
        duty_text = f"{duty:g}% PWM" if duty is not None else None
        pump_text = pump if pump != "UNKNOWN" else (duty_text or "NOT REPORTED")
        if pump != "UNKNOWN" and duty_text:
            pump_text += f" ({duty_text})"
        self.lbl_pump_display.setText(pump_text)
        if pump == "LOW":
            color = "#166534"
        elif pump == "MEDIUM":
            color = "#A16207"
        elif pump == "FULL":
            color = "#B91C1C"
        else:
            color = "#64748B"
        self.lbl_pump_display.setStyleSheet(f"color:{color}; font-weight:bold;")

        if self.hw.stm_estop == 1:
            zone, style = "E-STOP ACTIVE", "color:#991B1B; font-weight:bold;"
        elif temp < 30.0:
            zone, style = "NORMAL < 30°C", "color:#166534; font-weight:bold;"
        elif temp <= 50.0:
            zone, style = "CAUTION 30–50°C", "color:#A16207; font-weight:bold;"
        else:
            zone, style = "HIGH > 50°C", "color:#B91C1C; font-weight:bold;"
        self.lbl_temp_zone.setText(zone)
        self.lbl_temp_zone.setStyleSheet(style)
        self.lbl_pump_logic.setText(
            f"STM32 cooling PWM reported: {pump_text}"
            if duty_text else f"STM32 cooling status: {pump_text}"
        )

        def value(number, fmt, suffix=""):
            return (format(number, fmt) + suffix) if number is not None else "--"

        self.lbl_stm32_raw_values.setText(
            f"NTC ADC: {value(self.hw.stm_adc_ntc, 'd')}    "
            f"NTC V: {value(self.hw.stm_ntc_voltage, '.4f', ' V')}    "
            f"NTC R: {value(self.hw.stm_ntc_resistance, '.2f', ' Ω')}\n"
            f"RF ADC: {value(self.hw.stm_adc_rf, 'd')}    "
            f"RF V: {value(self.hw.stm_rf_voltage, '.4f', ' V')}    "
            f"PUMP PWM: {value(duty, 'g', '%')}"
        )

    # -----------------------------------------------------------------------
    # NOTIFICATIONS BASED ON STM32 TEMPERATURE
    # -----------------------------------------------------------------------
    def evaluate_temperature_notifications(self):
        temp = self.hw.stm_temp

        if self.hw.stm_estop:
            if self.current_state != MTAState.CRITICAL_FAULT:
                self.trigger_critical_safety_trip(
                    "E-STOP PRESSED",
                    "STM32 reports E-STOP active. "
                    "Buzzer and all LEDs remain under STM32 control."
                )
            return

        if temp > 50.0:
            zone = "HIGH"

            if self.last_temp_zone != zone:
                self.last_temp_zone = zone

                self.update_console(
                    "ERROR",
                    f"STM32 high-temperature state: {temp:.2f} °C. "
                    f"STM32 reports pump output: {self.hw.stm_pump}."
                )

                if self.current_state != MTAState.CRITICAL_FAULT:
                    self.trigger_modal_notification(
                        "High Temperature",
                        f"STM32 temperature is {temp:.2f} °C. "
                        "Check physical controller alarms and cooling status."
                    )

        elif temp >= 30.0:
            zone = "CAUTION"

            if self.last_temp_zone != zone:
                self.last_temp_zone = zone

                self.update_console(
                    "WARN",
                    f"STM32 temperature entered 30–50 °C zone: "
                    f"{temp:.2f} °C. Pump = {self.hw.stm_pump}."
                )

        else:
            zone = "NORMAL"

            if self.last_temp_zone != zone:
                self.last_temp_zone = zone

                self.update_console(
                    "INFO",
                    f"STM32 temperature normal: {temp:.2f} °C. "
                    f"Pump = {self.hw.stm_pump}."
                )

    # -----------------------------------------------------------------------
    # MANUAL CONDITIONS
    # -----------------------------------------------------------------------
    def on_interlock_toggled(self):
        self.hw.hw_applicator_mated = (
            self.chk_applicator.isChecked()
        )

        self.hw.hw_pump_cover_closed = (
            self.chk_pump_cover.isChecked()
        )

        self.evaluate_hardware_matrix()

    # -----------------------------------------------------------------------
    # HARDWARE MATRIX
    # -----------------------------------------------------------------------
    def evaluate_hardware_matrix(self):
        if self.current_state in [
            MTAState.CRITICAL_FAULT,
            MTAState.COMPLETE,
            MTAState.ABORTED
        ]:
            return

        if self.hw.stm_estop:
            return self.trigger_critical_safety_trip(
                "E-STOP PRESSED",
                "STM32 reports the physical E-STOP as active."
            )

        app_connected = (
            self.hw.hw_applicator_mated
        )

        pump_cover = (
            self.hw.hw_pump_cover_closed
        )

        # PWM duty is a COMMAND, not flow proof. Do not infer pump OK from
        # duty alone, and do not mark safety READY without reported E-STOP.
        pump_ok = (
            self.hw.is_receiving_data
            and self.hw.stm_estop == 0
            and self.hw.stm_pump in ["LOW", "MEDIUM", "FULL"]
            and not self.hw.sim_pump_failure
        )

        if self.current_state == MTAState.ACTIVE:
            if not app_connected:
                return self.trigger_critical_safety_trip(
                    "APPLICATOR DISCONNECTED",
                    "Applicator interlock opened during active treatment."
                )

            if not pump_cover:
                return self.trigger_critical_safety_trip(
                    "PUMP COVER OPEN",
                    "Cooling pump housing cover opened during active treatment."
                )

            if not pump_ok:
                return self.trigger_critical_safety_trip(
                    "COOLING PUMP FAILURE",
                    "Cooling pump is not available during active treatment."
                )

            if self.hw.sim_amplifier_failure:
                return self.trigger_critical_safety_trip(
                    "AMPLIFIER FAILURE",
                    "Simulated amplifier failure detected."
                )

            return

        if app_connected and pump_cover and pump_ok:
            self.set_system_state(
                MTAState.READY
            )

            self.update_console(
                "INFO",
                "Applicator + pump cover + STM32 cooling status satisfied. "
                "System READY."
            )

        else:
            self.set_system_state(
                MTAState.STANDBY
            )

            if not app_connected:
                self.update_console(
                    "WARN",
                    "Interlock: connect applicator cartridge."
                )
            elif not pump_cover:
                self.update_console(
                    "WARN",
                    "Interlock: close pump housing cover."
                )
            elif not pump_ok:
                self.update_console(
                    "WARN",
                    "Cooling pump unavailable. Waiting for valid STM32 pump status."
                )

    # -----------------------------------------------------------------------
    # STATE MACHINE
    # -----------------------------------------------------------------------
    def set_system_state(self, new_state):
        self.current_state = new_state

        if new_state == MTAState.STANDBY:
            self.badge_state.setText("STANDBY")
            self.badge_state.setStyleSheet(
                "color:#475569; background-color:#E2E8F0; "
                "padding:4px; border-radius:4px;"
            )

            self.btn_emission_master.setEnabled(False)
            self.btn_emission_master.setText(
                "SYSTEM NOT READY"
            )

        elif new_state == MTAState.READY:
            self.badge_state.setText("READY")
            self.badge_state.setStyleSheet(
                "color:#065F46; background-color:#D1FAE5; "
                "padding:4px; border-radius:4px;"
            )

            self.btn_emission_master.setEnabled(True)
            self.btn_emission_master.setText(
                "START MICROWAVE EMISSION"
            )

        elif new_state == MTAState.ACTIVE:
            self.badge_state.setText(
                "ACTIVE"
            )

            self.badge_state.setStyleSheet(
                "color:#155E75; background-color:#CFFAFE; "
                "padding:4px; border-radius:4px;"
            )

            self.btn_emission_master.setEnabled(True)
            self.btn_emission_master.setText(
                "TERMINATE EMISSION"
            )

        elif new_state == MTAState.COMPLETE:
            self.badge_state.setText(
                "COMPLETE"
            )

            self.badge_state.setStyleSheet(
                "color:#FFFFFF; background-color:#10B981; "
                "padding:4px; border-radius:4px;"
            )

            self.btn_emission_master.setEnabled(False)

        elif new_state == MTAState.ABORTED:
            self.badge_state.setText(
                "ABORTED"
            )

            self.badge_state.setStyleSheet(
                "color:#9A3412; background-color:#FFEDD5; "
                "padding:4px; border-radius:4px;"
            )

            self.btn_emission_master.setEnabled(False)

        elif new_state == MTAState.CRITICAL_FAULT:
            self.badge_state.setText(
                "CRITICAL FAULT"
            )

            self.badge_state.setStyleSheet(
                "color:#991B1B; background-color:#FEE2E2; "
                "padding:4px; border-radius:4px;"
            )

            self.btn_emission_master.setEnabled(False)

    # -----------------------------------------------------------------------
    # EMISSION
    # -----------------------------------------------------------------------
    def handle_emission_master_press(self):
        if self.current_state == MTAState.READY:

            if self.set_time_seconds <= 0:
                return self.trigger_modal_notification(
                    "TIME NOT SET",
                    "Configure treatment time before starting."
                )

            if not self.hw.is_connected or not self.hw.is_receiving_data:
                return self.trigger_modal_notification(
                    "STM32 OFFLINE",
                    "Connect STM32 LPUART1 before starting treatment."
                )

            if self.hw.stm_estop:
                return self.trigger_modal_notification(
                    "E-STOP ACTIVE",
                    "Treatment cannot start while E-STOP is active."
                )

            self.set_system_state(
                MTAState.ACTIVE
            )

            self.waveforms.reset_chart()

            self.live_power = 0.0

            self.hw.reset_power()

            self.ms_remaining = (
                self.set_time_seconds * 1000
            )

            self.update_console(
                "INFO",
                "GUI-only treatment timer started (NO RF emission command). "
                "Power is simulated; sensor values are received from STM32."
            )

            self.master_timer.start()

        elif self.current_state == MTAState.ACTIVE:
            self.master_timer.stop()

            self.set_system_state(
                MTAState.ABORTED
            )

            self.trigger_modal_notification(
                "ABLATION ABORTED",
                "Energy delivery terminated by operator."
            )

    # -----------------------------------------------------------------------
    # MASTER LOOP
    # -----------------------------------------------------------------------
    @Slot()
    def process_system_tick(self):
        if self.current_state != MTAState.ACTIVE:
            return

        self.ms_remaining -= 100

        elapsed_seconds = (
            self.set_time_seconds
            - (self.ms_remaining / 1000.0)
        )

        completion_ratio = (
            elapsed_seconds
            / max(
                1.0,
                float(self.set_time_seconds)
            )
        )

        # ---------------------------------------------------------------
        # Power is GUI simulation/manual
        # ---------------------------------------------------------------
        self.live_power = self.hw.fetch_power(
            self.set_power,
            True
        )

        self.lbl_power_display.setText(
            f"{self.live_power:.1f} W"
        )

        # ---------------------------------------------------------------
        # Temperature is ALWAYS from STM32
        # ---------------------------------------------------------------
        self.live_temp = self.hw.stm_temp

        self.lbl_temp_display.setText(
            f"{self.live_temp:.2f} °C"
        )

        self.waveforms.push_metrics(
            self.live_power,
            self.live_temp
        )

        self.progress_ablation.setValue(
            max(
                0,
                min(
                    100,
                    int(completion_ratio * 100)
                )
            )
        )

        rem_min = int(
            self.ms_remaining // 60000
        )

        rem_sec = int(
            (self.ms_remaining % 60000) // 1000
        )

        self.lbl_time_display.setText(
            f"{rem_min}:{rem_sec:02d}"
        )

        # ---------------------------------------------------------------
        # Safety
        # ---------------------------------------------------------------
        self.evaluate_temperature_notifications()

        self.evaluate_hardware_matrix()

        if self.current_state == MTAState.CRITICAL_FAULT:
            return

        # ---------------------------------------------------------------
        # Completion
        # ---------------------------------------------------------------
        if self.ms_remaining <= 0:

            self.ms_remaining = 0

            self.master_timer.stop()

            self.hw.reset_power()

            self.lbl_time_display.setText(
                "0:00"
            )

            self.progress_ablation.setValue(
                100
            )

            self.set_system_state(
                MTAState.COMPLETE
            )

            self.update_console(
                "SUCCESS",
                "Programmed ablation cycle completed successfully."
            )

            self.trigger_modal_notification(
                "ABLATION COMPLETE",
                "The programmed treatment cycle finished successfully.",
                is_success=True
            )

    # -----------------------------------------------------------------------
    # CRITICAL SAFETY
    # -----------------------------------------------------------------------
    def trigger_critical_safety_trip(
        self,
        title,
        detail
    ):
        if self.current_state == MTAState.CRITICAL_FAULT:
            return

        self.master_timer.stop()

        self.hw.reset_power()

        self.set_system_state(
            MTAState.CRITICAL_FAULT
        )

        self.update_console(
            "ERROR",
            detail
        )

        self.trigger_modal_notification(
            title,
            detail
        )

    # -----------------------------------------------------------------------
    # NOTIFICATION
    # -----------------------------------------------------------------------
    def trigger_modal_notification(
        self,
        title,
        text,
        is_success=False
    ):
        if is_success:
            color = "#10B981"
        elif any(
            word in title.upper()
            for word in [
                "FAULT",
                "LOSS",
                "E-STOP",
                "FAILURE",
                "DISCONNECTED"
            ]
        ):
            color = "#EF4444"
        else:
            color = "#D97706"

        dlg = AlertPopup(
            title,
            text,
            color,
            self
        )

        dlg.exec()

    # -----------------------------------------------------------------------
    # MANUAL POWER
    # -----------------------------------------------------------------------
    def adjust_power(self, delta):
        if (
            self.current_state == MTAState.ACTIVE
            or self.track_mode
        ):
            return

        self.set_power = max(
            0,
            min(
                140,
                self.set_power + delta
            )
        )

        self.lbl_power_setpoint.setText(
            f"Power: {self.set_power} W"
        )

    # -----------------------------------------------------------------------
    # TIME
    # -----------------------------------------------------------------------
    def adjust_time(self, delta):
        if self.current_state == MTAState.ACTIVE:
            return

        self.set_time_seconds = max(
            0,
            min(
                360,
                self.set_time_seconds + delta
            )
        )

        self.ms_remaining = (
            self.set_time_seconds * 1000
        )

        self.lbl_time_setpoint.setText(
            f"Time: {self.set_time_seconds // 60}:"
            f"{self.set_time_seconds % 60:02d}"
        )

        self.lbl_time_display.setText(
            f"{self.set_time_seconds // 60}:"
            f"{self.set_time_seconds % 60:02d}"
        )

    # -----------------------------------------------------------------------
    # TRACK MODE
    # -----------------------------------------------------------------------
    def toggle_track_mode(self):
        if self.current_state == MTAState.ACTIVE:
            return

        self.track_mode = not self.track_mode

        if self.track_mode:
            self.btn_track_mode.setText(
                "TRACK MODE [ON]"
            )

            self.set_power = 100
            self.set_time_seconds = 30

            self.lbl_power_setpoint.setText(
                "Power: 100 W"
            )

            self.lbl_time_setpoint.setText(
                "Time: 0:30"
            )

            self.ms_remaining = 30000

            self.lbl_time_display.setText(
                "0:30"
            )

        else:
            self.btn_track_mode.setText(
                "TRACK MODE [OFF]"
            )

    # -----------------------------------------------------------------------
    # COOLING PUMP FAILURE TEST
    # -----------------------------------------------------------------------
    def toggle_pump_failure_test(self):
        enabled = not self.hw.sim_pump_failure

        self.hw.simulate_pump_failure(
            enabled
        )

        if enabled:
            self.btn_pump_failure.setText(
                "CLEAR COOLING PUMP FAILURE"
            )

            self.update_console(
                "ERROR",
                "Cooling pump failure simulation enabled."
            )

            if self.current_state == MTAState.ACTIVE:
                self.trigger_critical_safety_trip(
                    "COOLING PUMP FAILURE",
                    "Simulated cooling pump failure during treatment."
                )
            else:
                self.evaluate_hardware_matrix()

        else:
            self.btn_pump_failure.setText(
                "SIMULATE COOLING PUMP FAILURE"
            )

            self.update_console(
                "INFO",
                "Cooling pump failure simulation cleared."
            )

            self.evaluate_hardware_matrix()

    # -----------------------------------------------------------------------
    # AMPLIFIER FAILURE TEST
    # -----------------------------------------------------------------------
    def toggle_amplifier_failure_test(self):
        enabled = not self.hw.sim_amplifier_failure

        self.hw.simulate_amplifier_failure(
            enabled
        )

        if enabled:
            self.btn_amp_failure.setText(
                "CLEAR AMPLIFIER FAILURE"
            )

            self.update_console(
                "ERROR",
                "Amplifier failure simulation enabled."
            )

            if self.current_state == MTAState.ACTIVE:
                self.trigger_critical_safety_trip(
                    "AMPLIFIER FAILURE",
                    "Simulated RF amplifier failure."
                )

        else:
            self.btn_amp_failure.setText(
                "SIMULATE AMPLIFIER FAILURE"
            )

            self.update_console(
                "INFO",
                "Amplifier failure simulation cleared."
            )

            self.evaluate_hardware_matrix()

    # -----------------------------------------------------------------------
    # HIGH TEMP TEST
    # -----------------------------------------------------------------------
    def simulate_high_temp_notification(self):
        self.trigger_modal_notification(
            "HIGH TEMPERATURE TEST",
            "This is a GUI notification test. "
            "Real temperature remains controlled and reported by STM32."
        )

    # -----------------------------------------------------------------------
    # DATA LOSS TEST
    # -----------------------------------------------------------------------
    def simulate_data_loss(self):
        self.hw.is_receiving_data = False
        self.hw.last_rx_time = (
            time.monotonic() - STM32_DATA_TIMEOUT_S - 1
        )

        self.update_console(
            "ERROR",
            "STM32 telemetry timeout test enabled."
        )

    # -----------------------------------------------------------------------
    # CONSOLE
    # -----------------------------------------------------------------------
    def update_console(self, level, msg):
        colors_map = {
            "INFO": "#0EA5E9",
            "WARN": "#D97706",
            "ERROR": "#EF4444",
            "SUCCESS": "#059669"
        }

        self.lbl_c_badge.setText(
            f" {level} "
        )

        self.lbl_c_badge.setStyleSheet(
            "font-weight:bold; color:white; "
            f"background-color:{colors_map.get(level, '#475569')}; "
            "border-radius:3px; padding:3px 8px; font-size:11px;"
        )

        self.lbl_c_text.setText(
            msg
        )

    # -----------------------------------------------------------------------
    # SETTINGS
    # -----------------------------------------------------------------------
    def show_settings_dialog(self):
        dlg = QDialog(self)

        dlg.setWindowTitle(
            "Prototype Settings"
        )

        dlg.setFixedSize(
            380,
            240
        )

        dlg.setStyleSheet(
            "QDialog { background-color:#F8FAFC; }"
        )

        layout = QVBoxLayout(dlg)

        lbl_pwr = QLabel(
            f"Default Power: "
            f"{self.app_settings['default_power']} W"
        )

        btn_pd = QPushButton(
            "-20 W"
        )

        btn_pu = QPushButton(
            "+20 W"
        )

        def set_def_pwr(d):
            self.app_settings["default_power"] = max(
                0,
                min(
                    140,
                    self.app_settings["default_power"] + d
                )
            )

            lbl_pwr.setText(
                f"Default Power: "
                f"{self.app_settings['default_power']} W"
            )

        btn_pd.clicked.connect(
            lambda: set_def_pwr(-20)
        )

        btn_pu.clicked.connect(
            lambda: set_def_pwr(20)
        )

        row1 = QHBoxLayout()

        row1.addWidget(lbl_pwr)
        row1.addWidget(btn_pd)
        row1.addWidget(btn_pu)

        layout.addLayout(row1)

        btn_apply = QPushButton(
            "Apply Defaults to Current Session"
        )

        btn_apply.setStyleSheet(
            "background-color:#0284C7; color:white;"
        )

        def apply_defs():
            if self.current_state != MTAState.ACTIVE:
                self.set_power = (
                    self.app_settings["default_power"]
                )

                self.lbl_power_setpoint.setText(
                    f"Power: {self.set_power} W"
                )

                self.update_console(
                    "INFO",
                    "Default parameters applied."
                )

            dlg.accept()

        btn_apply.clicked.connect(
            apply_defs
        )

        layout.addStretch()
        layout.addWidget(btn_apply)

        dlg.exec()

    # -----------------------------------------------------------------------
    # CLOSE
    # -----------------------------------------------------------------------
    def closeEvent(self, event):
        self.master_timer.stop()
        self.stm32_timer.stop()
        self.hw.disconnect_stm32()
        event.accept()


# ===========================================================================
# 6. APPLICATION ENTRY
# ===========================================================================
if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    window = MTAProrotypeController()
    window.show()

    sys.exit(app.exec())
