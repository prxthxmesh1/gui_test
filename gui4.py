import sys
import math
import random
import time
import re
import json
import os
from enum import Enum, auto
from datetime import datetime
from dataclasses import dataclass, field

from PySide6.QtCore import Qt, QTimer, Slot, QSize
from PySide6.QtGui import QFont, QColor, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QGridLayout, QLabel, QPushButton,
                             QCheckBox, QGroupBox, QFrame, QProgressBar, QDialog,
                             QStackedWidget, QComboBox, QScrollArea,
                             QTabWidget, QTextEdit, QAbstractButton, QLineEdit)

# ==============================================================================
# 1. STM32 UART TELEMETRY & PARSING ENGINE
# ==============================================================================
BAUD = 115200
DEFAULT_PORT = os.environ.get("STM32_UART_PORT", "/dev/serial0") 
TELEMETRY_TIMEOUT_S = 3.0
RECONNECT_DELAY_S = 3.0

PUMP_LEVELS = {95: "LOW", 97: "MEDIUM", 100: "HIGH"}

CALIBRATION_DBM = (-45, -40, -35, -30, -25, -20, -15, -10, -5, 0, 5, 10, 15, 16)
CALIBRATION_VOLTS = {
    "PD1": (2.080, 2.063, 2.017, 1.917, 1.989, 1.870, 1.573, 1.639, 1.509, 1.381, 1.261, 1.141, 1.016, 0.989),
    "PD2": (2.120, 2.100, 2.050, 1.950, 2.030, 1.900, 1.610, 1.670, 1.540, 1.410, 1.290, 1.170, 1.040, 1.010),
    "PD3": (2.080, 2.060, 2.020, 1.920, 1.990, 1.880, 1.580, 1.650, 1.510, 1.380, 1.260, 1.140, 1.010, 0.980),
}

FIELD_RE = re.compile(r"([A-Za-z_][A-Za-z_0-9]*)\s*[:=]\s*([^,;\s}\]]+)")
ALLOWED_FIELDS = {
    "temperature_c", "temperature", "temp", "ntc_temp", "ntc_temperature",
    "temp_x100", "ntc_adc", "ntc_v", "ntc_r",
    "pump_duty", "pump", "pump_speed", "pump_state", "pump_ack", "pump_en",
    "rf_voltage", "rf_v", "rf_adc", "adc_rf", "power_detector", "power_detect", "detector",
    "watchdog", "watchdog_status", "wdg", "wdg_status", "iwdg_status",
}

def extract_fields(line: str) -> dict:
    clean = line.replace("\x00", "").strip()
    if not clean: return {}
    fields = {}
    if clean.startswith("{"):
        try:
            parsed = json.loads(clean)
            if isinstance(parsed, dict):
                fields = {str(k).strip().lower(): str(v).strip() for k, v in parsed.items() if v is not None}
        except (ValueError, TypeError): pass
    if not fields:
        fields = {k.lower(): v.strip().strip('"\'') for k, v in FIELD_RE.findall(clean)}
    return {key: val for key, val in fields.items() if key in ALLOWED_FIELDS}

def finite_float(s, low=None, high=None):
    try: n = float(s)
    except (TypeError, ValueError): return None
    if not math.isfinite(n) or (low is not None and n < low) or (high is not None and n > high): return None
    return n

def pump_label(duty):
    if abs(duty) < 0.01: return "OFF (0% PWM)"
    for command, name in PUMP_LEVELS.items():
        if abs(duty - command) < 0.01: return f"{name} ({command}% PWM)"
    return f"{duty:g}% PWM (UNMAPPED)"

def monotone_voltage_table(detector):
    readings = CALIBRATION_VOLTS[detector]
    blocks = []
    for reading in readings:
        blocks.append([reading, 1])
        while len(blocks) >= 2 and blocks[-2][0] < blocks[-1][0]:
            last, prev = blocks.pop(), blocks.pop()
            count = prev[1] + last[1]
            blocks.append([(prev[0] * prev[1] + last[0] * last[1]) / count, count])
    fitted = []
    for mean, count in blocks: fitted.extend([mean] * count)
    return tuple(fitted)

def detector_dbm(volts, detector="PD1"):
    table = monotone_voltage_table(detector)
    if volts > table[0] or volts < table[-1]: return None
    for i in range(len(table) - 1):
        hi, lo = table[i], table[i + 1]
        if hi >= volts >= lo and hi > lo:
            ratio = (hi - volts) / (hi - lo)
            return CALIBRATION_DBM[i] + ratio * (CALIBRATION_DBM[i + 1] - CALIBRATION_DBM[i])
    matching = [i for i, v in enumerate(table) if abs(v - volts) < 1e-9]
    if matching: return (CALIBRATION_DBM[matching[0]] + CALIBRATION_DBM[matching[-1]]) / 2
    return None

def detector_display(volts, detector):
    estimate = detector_dbm(volts, detector)
    if estimate is None: return (f"{volts:.3f} V", f"{detector}: outside 2.45 GHz calibration · RF dBm unknown")
    return (f"{estimate:+.1f} dBm", f"{volts:.3f} V DC · {detector}, 2.45 GHz / 4.78 V · approximate")

def interpret_fields(fields: dict, detector="PD1") -> dict:
    result = {}
    for name in ("temperature_c", "temperature", "temp", "ntc_temp", "ntc_temperature"):
        if name in fields:
            value = finite_float(fields[name], -100, 300)
            if value is not None: result["temp"] = (f"{value:.2f} °C", "NTC temperature from STM32")
            break
    if "temp" not in result and "temp_x100" in fields:
        centidegrees = finite_float(fields["temp_x100"], -10000, 30000)
        if centidegrees is not None: result["temp"] = (f"{centidegrees / 100:.2f} °C", "Live STM32 TEMP_X100 / 100")

    for name in ("pump_speed", "pump_state", "pump"):
        if name in fields:
            word = fields[name].upper()
            if word in {"LOW", "MEDIUM", "HIGH", "FULL", "OFF", "STOPPED"}:
                result["pump"] = (("HIGH" if word == "FULL" else "OFF" if word == "STOPPED" else word), "Reported category")
                break
    if "pump" not in result:
        for name in ("pump_duty", "pump"):
            if name in fields:
                duty = finite_float(fields[name], 0, 100)
                if duty is not None:
                    result["pump"] = (pump_label(duty), "STM32 PWM command")
                    break

    for name in ("power_detector", "power_detect", "detector"):
        if name in fields:
            word = fields[name].upper()
            if word in {"ON", "OFF", "DETECTED", "NOT_DETECTED", "ACTIVE", "INACTIVE", "FAULT"}:
                result["power"] = (word.replace("_", " "), "STM32 detector status")
            else:
                result["power"] = (f"RAW: {fields[name]}", "Detector encoding not defined")
            break
    else:
        if "rf_voltage" in fields:
            volts = finite_float(fields["rf_voltage"], 0, 100)
            if volts is not None: result["power"] = detector_display(volts, detector)
        elif "rf_v" in fields:
            millivolts = finite_float(fields["rf_v"], 0, 100000)
            if millivolts is not None: result["power"] = detector_display(millivolts / 1000, detector)
        elif "adc_rf" in fields or "rf_adc" in fields:
            adc = finite_float(fields.get("adc_rf", fields.get("rf_adc")), 0)
            if adc is not None: result["power"] = (f"ADC {adc:g}", "Raw RF detector ADC count")

    for name in ("watchdog", "watchdog_status", "wdg", "wdg_status", "iwdg_status"):
        if name in fields:
            status = fields[name].upper()
            if status in {"OK", "RUNNING", "ACTIVE", "ENABLED", "HEALTHY", "FAULT", "ERROR", "FAILED", "TRIPPED", "RESET"}:
                result["watchdog"] = (f"STM32: {status}", "Status reported by firmware")
            else:
                result["watchdog"] = (f"RAW: {fields[name]}", "Watchdog encoding not defined")
            break
    return result

@dataclass
class TelemetryState:
    detector: str = "PD1"
    last_power_fields: dict = field(default_factory=dict)
    measurements: dict = field(default_factory=dict)
    times: dict = field(default_factory=dict)
    bytes_rx: int = 0
    line_count: int = 0
    valid_lines: int = 0
    last_raw: str = ""
    last_byte_at: float | None = None
    last_valid_at: float | None = None
    last_pump_ack: str | None = None
    last_pump_ack_at: float | None = None
    partial: bytearray = field(default_factory=bytearray)

    def feed_bytes(self, data: bytes, now=None):
        if now is None: now = time.monotonic()
        if not data: return
        self.bytes_rx += len(data)
        self.last_byte_at = now
        self.partial.extend(data.replace(b"\r", b"\n"))
        if len(self.partial) > 16384: self.partial = self.partial[-8192:]
        while b"\n" in self.partial:
            raw, _, rest = self.partial.partition(b"\n")
            self.partial = bytearray(rest)
            line = raw.decode("utf-8", "replace").strip()
            if not line: continue
            self.line_count += 1
            self.last_raw = line[:230]
            fields = extract_fields(line)
            ack = fields.get("pump_ack", "").upper()
            if ack in {"ON", "OFF", "ERROR"}:
                self.last_pump_ack = ack
                self.last_pump_ack_at = now
            interpreted = interpret_fields(fields, self.detector)
            if "power" in interpreted: self.last_power_fields = fields
            if interpreted:
                self.valid_lines += 1
                self.last_valid_at = now
                for name, result in interpreted.items():
                    self.measurements[name] = result
                    self.times[name] = now

    def set_detector(self, detector):
        if detector not in CALIBRATION_VOLTS: return
        self.detector = detector
        if self.last_power_fields:
            reading = interpret_fields(self.last_power_fields, detector).get("power")
            if reading: self.measurements["power"] = reading

    def display(self, key, now=None):
        if now is None: now = time.monotonic()
        if key not in self.times or now - self.times[key] > TELEMETRY_TIMEOUT_S:
            return ("NO LIVE DATA", "No fresh STM32 value received")
        return self.measurements[key]

class SerialReceiver:
    def __init__(self, port=DEFAULT_PORT):
        self.port = port
        self.serial_port = None
        self.last_error = ""
        self.detector = "PD1"
        self.telemetry = TelemetryState(detector=self.detector)
        self.next_retry_at = 0.0

    def connect(self, port=None):
        if port is not None: self.port = port
        self.close()
        self.telemetry = TelemetryState(detector=self.detector)
        try:
            import serial
        except ImportError:
            self.last_error = "pyserial missing (pip install pyserial)"
            self.next_retry_at = time.monotonic() + RECONNECT_DELAY_S
            return False
        try:
            self.serial_port = serial.Serial(
                self.port, BAUD, bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                timeout=0, write_timeout=0.2,
            )
            self.last_error = ""
            return True
        except (OSError, serial.SerialException, ValueError) as error:
            self.last_error = str(error)
            self.next_retry_at = time.monotonic() + RECONNECT_DELAY_S
            return False

    def send_pump_command(self, turn_on: bool):
        if self.serial_port is None: return False, "UART port is not open"
        if turn_on and self.status() != "STM32 TELEMETRY LIVE": return False, "No fresh STM32 telemetry: ON command blocked"
        try:
            payload = b"PUMP_ON\n" if turn_on else b"PUMP_OFF\n"
            sent = self.serial_port.write(payload)
            if sent != len(payload): return False, "UART sent incomplete command"
            return True, "Command sent; awaiting STM32 acknowledgement"
        except Exception as error: return False, f"UART transmit failed: {error}"

    def close(self):
        if self.serial_port is not None:
            try: self.serial_port.close()
            except Exception: pass
        self.serial_port = None

    def poll(self):
        if self.serial_port is None:
            if time.monotonic() >= self.next_retry_at: self.connect()
            return
        try:
            count = self.serial_port.in_waiting
            if count: self.telemetry.feed_bytes(self.serial_port.read(min(count, 8192)))
        except Exception as error:
            self.last_error = f"Serial read failed: {error}"
            self.close()
            self.next_retry_at = time.monotonic() + RECONNECT_DELAY_S

    def status(self):
        if self.serial_port is None: return f"UART NOT OPEN — {self.last_error or 'retrying'}"
        t = self.telemetry
        if t.last_byte_at is None: return "UART OPEN — no bytes received"
        if time.monotonic() - t.last_byte_at > TELEMETRY_TIMEOUT_S: return "UART OPEN — bytes stopped"
        if t.last_valid_at is None or time.monotonic() - t.last_valid_at > TELEMETRY_TIMEOUT_S: return "UART RX — no usable telemetry"
        return "STM32 TELEMETRY LIVE"

class PumpSlideSwitch(QAbstractButton):
    """Scaled-down touch-friendly ON/OFF switch; checked means STM32 acknowledged ON."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumSize(90, 32) 

    def sizeHint(self):
        return QSize(90, 32)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        track = self.rect().adjusted(2, 2, -2, -2)
        track_color = QColor("#16A34A" if self.isChecked() else "#DC2626") if self.isEnabled() else QColor("#CBD5E1")
        p.setPen(Qt.NoPen)
        p.setBrush(track_color)
        p.drawRoundedRect(track, track.height()/2, track.height()/2)
        
        diameter = track.height() - 4
        x = track.right() - diameter - 2 if self.isChecked() else track.left() + 2
        y = track.top() + 2
        
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(int(x), int(y), int(diameter), int(diameter))
        
        p.setPen(QPen(QColor("#FFFFFF")))
        font = p.font()
        font.setBold(True)
        font.setPointSize(10)
        p.setFont(font)
        
        label = "ON" if self.isChecked() else "OFF"
        label_rect = track.adjusted(8, 0, -diameter-10, 0) if self.isChecked() else track.adjusted(diameter+10, 0, -8, 0)
        p.drawText(label_rect, Qt.AlignCenter, label)
        p.end()

# ==============================================================================
# 2. SYSTEM STATE MACHINE & ALERTS
# ==============================================================================
class MTAState(Enum):
    INITIALIZING = auto()
    STANDBY = auto()       
    READY = auto()         
    ACTIVE = auto()        
    COMPLETE = auto()      
    ABORTED = auto()       
    CRITICAL_FAULT = auto()

class AlertPopup(QDialog):
    def __init__(self, title, message, border_color="#D97706", parent=None):
        super().__init__(parent)
        self.setFixedSize(450, 180)
        self.setModal(True)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setStyleSheet("QDialog { background-color: #F8FAFC; }")
        
        layout = QVBoxLayout(self)
        frame = QFrame()
        frame.setStyleSheet(f"background-color: #FFFFFF; border: 2px solid {border_color}; border-radius: 8px;")
        frame_layout = QVBoxLayout(frame)
        
        lbl_title = QLabel(f"⚠️ {title.upper()}")
        lbl_title.setStyleSheet(f"color: {border_color}; font-size: 16px; font-weight: bold; border: none; background: none;")
        
        lbl_msg = QLabel(message)
        lbl_msg.setWordWrap(True)
        lbl_msg.setStyleSheet("color: #334155; font-size: 14px; border: none; background: none;")
        
        btn_ack = QPushButton("✓ ACKNOWLEDGE")
        btn_ack.setStyleSheet("background-color: #10B981; color: white; font-weight: bold; padding: 8px 20px; border-radius: 4px;" if border_color == "#10B981" else "background-color: #F1F5F9; color: #1E293B; font-weight: bold; padding: 8px 20px; border: 1px solid #CBD5E1; border-radius: 4px;")
        btn_ack.clicked.connect(self.accept)
        
        frame_layout.addWidget(lbl_title)
        frame_layout.addWidget(lbl_msg)
        frame_layout.addStretch()
        frame_layout.addWidget(btn_ack, alignment=Qt.AlignRight)
        layout.addWidget(frame)

# ==============================================================================
# 3. MAIN INTEGRATED SYSTEM LAYER 
# ==============================================================================
class MTAControlSystem(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("INDIGENOUS MICROWAVE THERMAL ABLATION CONTROLLER")
        self.setMinimumSize(800, 480)
        self.resize(1024, 600)
        
        self.current_state = MTAState.INITIALIZING
        self.selected_lang = "English"
        self.set_power = 60          
        self.set_time_seconds = 0    
        self.ms_remaining = 0        
        self.track_mode = False      
        
        self.live_power = 0.0
        self.live_temp = 23.1
        self._thermal_warning_active = False
        
        self.app_settings = {
            "sound_alerts":   True,
            "default_power":  60,
            "default_time":   0,
            "show_iec_bar":   True,
        }
        
        # STM32 UART Engine Setup
        self.receiver = SerialReceiver()
        self.pending_pump_command = None
        self.pending_pump_at = None
        self.confirmed_pump_state = None  # None means not yet ack'd
        self.receiver.connect()
        
        # Timers
        self.master_timer = QTimer()
        self.master_timer.setInterval(100)
        self.master_timer.timeout.connect(self.process_system_tick)
        
        self.uart_timer = QTimer(self)
        self.uart_timer.setInterval(100)
        self.uart_timer.timeout.connect(self.refresh_uart)
        self.uart_timer.start()

        self.init_theme_stylesheet()
        
        # Navigation
        self.main_stack = QStackedWidget()
        self.setCentralWidget(self.main_stack)
        self.build_language_screen()
        self.build_dashboard_screen()
        self.main_stack.addWidget(self.screen_lang)   
        self.main_stack.addWidget(self.screen_dash)   
        self.main_stack.setCurrentIndex(0)

    def init_theme_stylesheet(self):
        self.setStyleSheet("""
            QMainWindow { background-color: #F8FAFC; }
            QWidget { color: #334155; font-family: 'Segoe UI', Arial, sans-serif; }
            QGroupBox { border: 1px solid #CBD5E1; border-radius: 6px; margin-top: 9px; font-weight: bold; font-size: 12px; background-color: #FFFFFF; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; color: #0284C7; }
            QPushButton { background-color: #F1F5F9; border: 1px solid #CBD5E1; border-radius: 4px; padding: 6px 12px; font-weight: bold; color: #1E293B; }
            QPushButton:hover { background-color: #E2E8F0; border-color: #0284C7; }
            QPushButton:pressed { background-color: #0284C7; color: white; }
            QPushButton:disabled { background-color: #F8FAFC; color: #94A3B8; border-color: #E2E8F0; }
            QProgressBar { border: 1px solid #CBD5E1; border-radius: 4px; text-align: center; background-color: #F1F5F9; font-weight: bold; color: #1E293B; }
            QProgressBar::chunk { background-color: #0EA5E9; }
            QCheckBox { spacing: 8px; font-size: 13px; font-weight: bold; color: #475569; }
            QCheckBox::indicator { border: 1px solid #CBD5E1; border-radius: 3px; background: #FFFFFF; width: 14px; height: 14px; }
            QCheckBox::indicator:checked { background-color: #0EA5E9; border-color: #0284C7; }
        """)

    def build_language_screen(self):
        self.screen_lang = QWidget()
        layout = QVBoxLayout(self.screen_lang)
        layout.setAlignment(Qt.AlignCenter)
        lbl_logo = QLabel("INDIGENOUS MICROWAVE THERMAL ABLATION SYSTEM")
        lbl_logo.setStyleSheet("font-size: 20px; font-weight: bold; color: #0284C7; margin-bottom: 5px;")
        lbl_logo.setAlignment(Qt.AlignCenter)
        lbl_sub = QLabel("SAMEER - Ministry of Electronics & Information Technology (MeitY)")
        lbl_sub.setStyleSheet("font-size: 13px; color: #64748B; margin-bottom: 25px;")
        lbl_sub.setAlignment(Qt.AlignCenter)
        layout.addWidget(lbl_logo)
        layout.addWidget(lbl_sub)
        box = QFrame()
        box.setStyleSheet("background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 8px; padding: 25px;")
        box.setFixedWidth(400)
        box_layout = QVBoxLayout(box)
        lbl_prompt = QLabel("Select Interface Language / भाषा चुनें:")
        lbl_prompt.setStyleSheet("font-size: 14px; font-weight: bold; margin-bottom: 12px; color: #1E293B;")
        lbl_prompt.setAlignment(Qt.AlignCenter)
        box_layout.addWidget(lbl_prompt)
        languages = [("English", "English"), ("हिंदी (Hindi)", "Hindi"), 
                     ("मराठी (Marathi)", "Marathi"), ("বাঙালী (Bengali)", "Bengali")]
        for name, key in languages:
            btn = QPushButton(name)
            btn.setMinimumHeight(45)
            btn.setFont(QFont("Segoe UI", 11, QFont.Bold))
            btn.clicked.connect(lambda checked=False, k=key: self.transition_to_dashboard(k))
            box_layout.addWidget(btn)
        layout.addWidget(box)

    def build_dashboard_screen(self):
        self.screen_dash = QWidget()
        main_layout = QVBoxLayout(self.screen_dash)
        main_layout.setContentsMargins(6, 6, 6, 4)
        main_layout.setSpacing(6)

        header = QHBoxLayout()
        self.lbl_title = QLabel("INDIGENOUS MICROWAVE THERMAL ABLATION SYSTEM")
        self.lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #1E293B;")

        btn_help = QPushButton("❓  HELP")
        btn_help.setFixedSize(84, 28)
        btn_help.setStyleSheet("background-color: #EFF6FF; color: #1D4ED8; border: 1px solid #BFDBFE; border-radius: 4px; font-size: 12px; font-weight: bold; padding: 0px 8px;")
        btn_help.clicked.connect(self.show_help_dialog)

        btn_settings = QPushButton("⚙  SETTINGS")
        btn_settings.setFixedSize(96, 28)
        btn_settings.setStyleSheet("background-color: #F0FDF4; color: #166534; border: 1px solid #BBF7D0; border-radius: 4px; font-size: 12px; font-weight: bold; padding: 0px 8px;")
        btn_settings.clicked.connect(self.show_settings_dialog)

        self.badge_state = QLabel("INITIALIZING")
        self.badge_state.setFixedSize(150, 30)
        self.badge_state.setAlignment(Qt.AlignCenter)
        self.badge_state.setStyleSheet("font-weight: bold; background-color: #E2E8F0; border-radius: 4px; font-size: 13px; color: #B45309;")

        header.addWidget(self.lbl_title)
        header.addStretch()
        header.addWidget(btn_help)
        header.addSpacing(6)
        header.addWidget(btn_settings)
        header.addSpacing(10)
        header.addWidget(self.badge_state)
        main_layout.addLayout(header)
        
        split_layout = QHBoxLayout()
        
        # ── LEFT PANEL ────────────────────────────────────────────────────────
        left_content = QWidget()
        left_layout = QVBoxLayout(left_content)
        left_layout.setSpacing(12)
        left_layout.setContentsMargins(2, 2, 8, 2)
        
        self.grp_prm = QGroupBox("EXPOSURE PARAMETERS")
        l_prm = QGridLayout(self.grp_prm)
        l_prm.setSpacing(12)
        self.lbl_power_setpoint = QLabel("Power: 60 W")
        self.lbl_power_setpoint.setFont(QFont("Segoe UI", 12, QFont.Bold))
        btn_pd = QPushButton("-20 W"); btn_pd.setMinimumHeight(40); btn_pd.clicked.connect(lambda: self.adjust_power_setpoint(-20))
        btn_pu = QPushButton("+20 W"); btn_pu.setMinimumHeight(40); btn_pu.clicked.connect(lambda: self.adjust_power_setpoint(20))
        
        self.lbl_time_setpoint = QLabel("Time: 0:00")
        self.lbl_time_setpoint.setFont(QFont("Segoe UI", 12, QFont.Bold))
        btn_td = QPushButton("-10s"); btn_td.setMinimumHeight(40); btn_td.clicked.connect(lambda: self.adjust_time_setpoint(-10))
        btn_tu = QPushButton("+10s"); btn_tu.setMinimumHeight(40); btn_tu.clicked.connect(lambda: self.adjust_time_setpoint(10))
        
        self.btn_track_mode = QPushButton("TRACK MODE [OFF]")
        self.btn_track_mode.setMinimumHeight(40)
        self.btn_track_mode.clicked.connect(self.toggle_track_mode)
        
        l_prm.addWidget(self.lbl_power_setpoint, 0, 0)
        l_prm.addWidget(btn_pd, 0, 1)
        l_prm.addWidget(btn_pu, 0, 2)
        l_prm.addWidget(self.lbl_time_setpoint, 1, 0)
        l_prm.addWidget(btn_td, 1, 1)
        l_prm.addWidget(btn_tu, 1, 2)
        l_prm.addWidget(self.btn_track_mode, 2, 0, 1, 3)
        left_layout.addWidget(self.grp_prm)

        self.grp_sensors = QGroupBox("HARDWARE SAFETY INTERLOCKS")
        l_sen = QVBoxLayout(self.grp_sensors)
        l_sen.setSpacing(10)
        
        self.chk_applicator = QCheckBox("Applicator Connected")
        self.chk_applicator.setChecked(False)
        self.chk_applicator.stateChanged.connect(self.evaluate_hardware_matrix)
        l_sen.addWidget(self.chk_applicator)
        
        self.chk_pump_cover = QCheckBox("Pump Housing Cover Closed")
        self.chk_pump_cover.setChecked(True)
        self.chk_pump_cover.stateChanged.connect(self.evaluate_hardware_matrix)
        l_sen.addWidget(self.chk_pump_cover)
        
        # Scaled-Down Pump Slide Switch Integrated
        pump_row = QHBoxLayout()
        pump_row.addWidget(QLabel("Cooling Pump:"))
        self.pump_switch = PumpSlideSwitch()
        self.pump_switch.toggled.connect(self.send_pump)
        pump_row.addWidget(self.pump_switch)
        pump_row.addStretch()
        l_sen.addLayout(pump_row)
        
        self.pump_control_label = QLabel("Pump control: not confirmed by STM32")
        self.pump_control_label.setStyleSheet("color:#64748B; font-size:10px;")
        l_sen.addWidget(self.pump_control_label)
        
        self.btn_footswitch = QPushButton("🦶  Footswitch  (Start / Abort)")
        self.btn_footswitch.setMinimumHeight(35)
        self.btn_footswitch.setStyleSheet("background-color: #F0F9FF; color: #0369A1; border: 1px solid #BAE6FD; border-radius: 4px; font-size: 11px; font-weight: bold; padding: 4px 8px;")
        self.btn_footswitch.clicked.connect(self.handle_emission_master_press)
        l_sen.addWidget(self.btn_footswitch)
        left_layout.addWidget(self.grp_sensors)

        left_layout.addStretch()
        self.btn_emission_master = QPushButton("START MICROWAVE EMISSION")
        self.btn_emission_master.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.btn_emission_master.setMinimumHeight(65)
        self.btn_emission_master.clicked.connect(self.handle_emission_master_press)
        left_layout.addWidget(self.btn_emission_master)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.NoFrame)
        left_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        left_scroll.setWidget(left_content)
        split_layout.addWidget(left_scroll, 4)
        
        # ── RIGHT PANEL ───────────────────────────────────────────────────────
        right_content = QWidget()
        right_layout = QVBoxLayout(right_content)
        right_layout.setContentsMargins(2, 2, 8, 2)
        right_layout.setSpacing(12)
        
        self.grp_telemetry = QGroupBox("LIVE EMISSION MONITORING")
        telemetry_grid = QGridLayout(self.grp_telemetry)
        telemetry_grid.setVerticalSpacing(15)
        
        self.lbl_t1 = QLabel("TIME REMAINING"); self.lbl_t1.setFont(QFont("Segoe UI", 10))
        self.lbl_t1.setStyleSheet("color: #64748B; font-weight: bold;")
        self.lbl_time_display = QLabel("0:00")
        self.lbl_time_display.setFont(QFont("Consolas", 32, QFont.Bold))
        self.lbl_time_display.setStyleSheet("color: #1E293B;")
        
        self.lbl_t2 = QLabel("NET OUTPUT POWER"); self.lbl_t2.setFont(QFont("Segoe UI", 10))
        self.lbl_t2.setStyleSheet("color: #64748B; font-weight: bold;")
        self.lbl_power_display = QLabel("0.0 W")
        self.lbl_power_display.setFont(QFont("Consolas", 32, QFont.Bold))
        self.lbl_power_display.setStyleSheet("color: #0891B2;") 
        
        self.lbl_t3 = QLabel("TEMPERATURE"); self.lbl_t3.setFont(QFont("Segoe UI", 10))
        self.lbl_t3.setStyleSheet("color: #64748B; font-weight: bold;")
        self.lbl_temp_display = QLabel("23.1 °C")
        self.lbl_temp_display.setFont(QFont("Consolas", 32, QFont.Bold))
        self.lbl_temp_display.setStyleSheet("color: #D97706;") 
        
        telemetry_grid.addWidget(self.lbl_t1, 0, 0); telemetry_grid.addWidget(self.lbl_time_display, 1, 0)
        telemetry_grid.addWidget(self.lbl_t2, 0, 1); telemetry_grid.addWidget(self.lbl_power_display, 1, 1)
        telemetry_grid.addWidget(self.lbl_t3, 0, 2); telemetry_grid.addWidget(self.lbl_temp_display, 1, 2)
        
        self.progress_ablation = QProgressBar()
        self.progress_ablation.setValue(0)
        self.progress_ablation.setMinimumHeight(25)
        telemetry_grid.addWidget(self.progress_ablation, 2, 0, 1, 3)
        right_layout.addWidget(self.grp_telemetry)

        # REAL STM32 Communication Link Box (Replaces Redundant test box)
        self.grp_comm = QGroupBox("STM32 COMMUNICATION LINK — LPUART1")
        diag = QVBoxLayout(self.grp_comm)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("Serial port:"))
        self.port_edit = QLineEdit(DEFAULT_PORT)
        self.port_edit.setMinimumWidth(110)
        port_row.addWidget(self.port_edit, 1)
        port_row.addWidget(QLabel("115200 / 8N1"))
        reconnect_btn = QPushButton("RECONNECT UART")
        reconnect_btn.clicked.connect(self.reconnect_uart)
        port_row.addWidget(reconnect_btn)
        diag.addLayout(port_row)

        self.status_label = QLabel("Opening STM32 UART...")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("font-size:12px; font-weight:bold;")
        diag.addWidget(self.status_label)
        
        self.counter_label = QLabel("Received: 0 bytes  |  Lines: 0  |  Valid telemetry: 0")
        self.counter_label.setStyleSheet("color:#475569; font-size:11px;")
        diag.addWidget(self.counter_label)
        
        self.raw_label = QLabel("Last UART line: --")
        self.raw_label.setTextFormat(Qt.PlainText)
        self.raw_label.setWordWrap(True)
        self.raw_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.raw_label.setStyleSheet("color:#475569; font-size:11px;")
        diag.addWidget(self.raw_label)
        
        right_layout.addWidget(self.grp_comm)

        # Hardware Stress Evaluation Matrix
        self.grp_faults = QGroupBox("HARDWARE STRESS EVALUATION MATRIX")
        l_flt = QHBoxLayout(self.grp_faults)
        l_flt.setSpacing(6)

        btn_f_temp = QPushButton("High Temp"); btn_f_temp.setMinimumHeight(45)
        btn_f_temp.setStyleSheet("background-color: #EF4444; color: #FFFFFF; border: 1px solid #DC2626; border-radius: 4px; font-size: 11px; font-weight: bold; padding: 3px 6px;")
        btn_f_temp.clicked.connect(lambda: self.inject_fault("high_temp"))

        btn_f_rpm = QPushButton("Pump Speed\nError"); btn_f_rpm.setMinimumHeight(45)
        btn_f_rpm.setStyleSheet("background-color: #D97706; color: #FFFFFF; border: 1px solid #B45309; border-radius: 4px; font-size: 10px; font-weight: bold; padding: 3px 6px;")
        btn_f_rpm.clicked.connect(lambda: self.inject_fault("pump_rpm"))

        btn_f_refl = QPushButton("High Reflected\nPower"); btn_f_refl.setMinimumHeight(45)
        btn_f_refl.setStyleSheet("background-color: #7C3AED; color: #FFFFFF; border: 1px solid #6D28D9; border-radius: 4px; font-size: 10px; font-weight: bold; padding: 3px 6px;")
        btn_f_refl.clicked.connect(lambda: self.inject_fault("reflected_power"))

        btn_f_gen = QPushButton("Generator\nError"); btn_f_gen.setMinimumHeight(45)
        btn_f_gen.setStyleSheet("background-color: #DC2626; color: #FFFFFF; border: 1px solid #991B1B; border-radius: 4px; font-size: 10px; font-weight: bold; padding: 3px 6px;")
        btn_f_gen.clicked.connect(lambda: self.inject_fault("gen_error"))

        l_flt.addWidget(btn_f_temp)
        l_flt.addWidget(btn_f_rpm)
        l_flt.addWidget(btn_f_refl)
        l_flt.addWidget(btn_f_gen)
        right_layout.addWidget(self.grp_faults)

        right_layout.addStretch()
        
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.NoFrame)
        right_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        right_scroll.setWidget(right_content)
        split_layout.addWidget(right_scroll, 6)
        main_layout.addLayout(split_layout)
        
        cons = QFrame()
        cons.setStyleSheet("background-color: #F1F5F9; border: 1px solid #E2E8F0; border-radius: 4px;")
        lc = QHBoxLayout(cons)
        lc.setContentsMargins(8, 5, 8, 5)
        self.lbl_c_badge = QLabel(" STATUS ")
        self.lbl_c_badge.setStyleSheet("font-weight: bold; color: white; background-color: #0EA5E9; border-radius: 3px; padding: 3px 8px; font-size: 11px;")
        self.lbl_c_text = QLabel("System self-test cycle running...")
        self.lbl_c_text.setStyleSheet("font-size: 12.5px; font-weight: bold; color: #1E293B;")
        lc.addWidget(self.lbl_c_badge)
        lc.addWidget(self.lbl_c_text, 1)
        main_layout.addWidget(cons)

        iec_bar = QFrame()
        iec_bar.setStyleSheet("background-color: #1E293B; border-radius: 3px;")
        iec_bar.setFixedHeight(26)
        iec_layout = QHBoxLayout(iec_bar)
        iec_layout.setContentsMargins(10, 2, 10, 2)
        iec_text = QLabel("IEC 60601-1 · IEC 60601-1-2 (EMC) · IEC 60601-2-2 (HF Surgical) · ISO 10993-1")
        iec_text.setStyleSheet("color: #94A3B8; font-size: 10px; font-weight: normal;")
        copy_text = QLabel("© 2026 SAMEER – MeitY, Govt. of India. All Rights Reserved.")
        copy_text.setStyleSheet("color: #64748B; font-size: 10px; font-weight: normal;")
        copy_text.setAlignment(Qt.AlignRight)
        iec_layout.addWidget(iec_text, 3)
        iec_layout.addWidget(copy_text, 2)
        main_layout.addWidget(iec_bar)

    # ==============================================================================
    # 4. UART COMMUNICATIONS & PUMP LOGIC
    # ==============================================================================
    def set_switch_confirmed(self, on):
        self.pump_switch.blockSignals(True)
        self.pump_switch.setChecked(bool(on))
        self.pump_switch.blockSignals(False)
        self.pump_switch.update()

    def send_pump(self, turn_on):
        success, message = self.receiver.send_pump_command(turn_on)
        self.pump_control_label.setText("Pump control: " + message)
        if success:
            self.pending_pump_command = "ON" if turn_on else "OFF"
            self.pending_pump_at = time.monotonic()
        else:
            self.pending_pump_command = None
            self.pending_pump_at = None
            self.set_switch_confirmed(self.confirmed_pump_state is True)
            self.update_console("ERROR", message)

    def reconnect_uart(self):
        self.pending_pump_command = None
        self.pending_pump_at = None
        self.confirmed_pump_state = None
        self.set_switch_confirmed(False)
        self.pump_control_label.setText("Pump control: reconnecting; state unknown")
        self.receiver.connect(self.port_edit.text().strip() or DEFAULT_PORT)
        self.refresh_uart()

    @Slot()
    def refresh_uart(self):
        self.receiver.poll()
        state = self.receiver.telemetry
        now = time.monotonic()
        
        # Update Temperature from STM32 telemetry
        temp_val, _ = state.display("temp", now)
        if temp_val != "NO LIVE DATA":
            try:
                self.live_temp = float(temp_val.split()[0])
            except ValueError: pass
            
        # Optional: You could update self.live_power here if the STM32 sends watts, 
        # but since it sends RF ADC/Voltage we keep the Output Power simulated during ablation.
        if self.current_state != MTAState.ACTIVE:
            self.lbl_temp_display.setText(f"{self.live_temp:.1f} °C")

        # Update Pump ACK and slider confirmation logic
        live = self.receiver.status() == "STM32 TELEMETRY LIVE"
        uart_open = self.receiver.serial_port is not None
        if self.pending_pump_command is not None:
            ack_time = state.last_pump_ack_at
            if ack_time is not None and ack_time >= self.pending_pump_at:
                reply = state.last_pump_ack
                if reply in ("ON", "OFF"):
                    self.confirmed_pump_state = (reply == "ON")
                    self.set_switch_confirmed(self.confirmed_pump_state)
                    if reply == self.pending_pump_command:
                        self.pump_control_label.setText(f"STM32 ACK: PUMP {reply} — command accepted")
                    else:
                        self.pump_control_label.setText(f"STM32 ACK: PUMP {reply} — differs from requested command")
                else:
                    self.set_switch_confirmed(self.confirmed_pump_state is True)
                    self.pump_control_label.setText("STM32 reported pump command error")
                self.pending_pump_command = None
                self.pending_pump_at = None
                self.evaluate_hardware_matrix()
            elif now - self.pending_pump_at > 2.0:
                self.pump_control_label.setText("NO STM32 ACK — pump state UNCONFIRMED")
                self.set_switch_confirmed(self.confirmed_pump_state is True)
                self.pending_pump_command = None
                self.pending_pump_at = None
                
        self.pump_switch.setEnabled(self.pending_pump_command is None and uart_open and (live or self.confirmed_pump_state is True))

        # Update Diagnostics Labels
        status = self.receiver.status()
        self.status_label.setText(status)
        self.status_label.setStyleSheet(f"color:{'#059669' if live else '#D97706' if uart_open else '#EF4444'}; font-weight:bold; font-size:12px;")
        self.counter_label.setText(f"Received: {state.bytes_rx} bytes  |  Lines: {state.line_count}  |  Valid telemetry: {state.valid_lines}")
        self.raw_label.setText("Last UART line: " + (state.last_raw or "--"))
        
    def show_help_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("MTA Controller — Help & Reference")
        dlg.setFixedSize(720, 500)
        dlg.setStyleSheet("QDialog { background-color: #F8FAFC; }")
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(0, 0, 0, 0)
        title_bar = QFrame()
        title_bar.setStyleSheet("background-color: #0284C7;")
        title_bar.setFixedHeight(48)
        tb_lay = QHBoxLayout(title_bar)
        tb_lay.setContentsMargins(16, 0, 16, 0)
        lbl_ht = QLabel("❓  Help & Reference  —  MTA Controller v9")
        lbl_ht.setStyleSheet("color: #FFFFFF; font-size: 15px; font-weight: bold;")
        tb_lay.addWidget(lbl_ht)
        outer.addWidget(title_bar)
        tabs = QTabWidget()
        tabs.setStyleSheet("QTabWidget::pane { border: 1px solid #CBD5E1; background: #FFFFFF; } QTabBar::tab { background: #F1F5F9; border: 1px solid #CBD5E1; padding: 7px 16px; font-size: 12px; font-weight: bold; color: #475569; } QTabBar::tab:selected { background: #FFFFFF; color: #0284C7; border-bottom: 2px solid #0284C7; }")
        outer.addWidget(tabs)

        def make_scroll_tab(html_text):
            container = QWidget()
            lay = QVBoxLayout(container)
            lay.setContentsMargins(14, 10, 14, 10)
            te = QTextEdit()
            te.setReadOnly(True)
            te.setHtml(html_text)
            te.setStyleSheet("QTextEdit { background:#FFFFFF; border:none; font-size:13px; color:#334155; }")
            lay.addWidget(te)
            return container

        how_html = """
        <h3 style='color:#0284C7;'>Step-by-Step Operating Procedure</h3>
        <ol style='line-height:1.7;'>
          <li><b>Hardware Safety Interlocks (STANDBY)</b> — Before anything else, confirm all three:
            <ul>
              <li>✅ Applicator Connected (Simulated UI check)</li>
              <li>✅ Pump Housing Cover Closed (Simulated UI check)</li>
              <li>✅ Cooling Pump Engaged (Slider ON via STM32 UART)</li>
            </ul>
          </li>
          <li><b>Set Parameters</b> — Adjust Output Power (60–140 W) and Treatment Time.</li>
          <li><b>Start Ablation</b> — Click <b style='color:#059669;'>START MICROWAVE EMISSION</b>.</li>
        </ol>
        """
        tabs.addTab(make_scroll_tab(how_html), "📋  How to Use")
        btn_close = QPushButton("Close")
        btn_close.setFixedWidth(100)
        btn_close.setStyleSheet("background-color: #1E293B; color: #FFFFFF; border-radius: 4px; font-weight: bold; padding: 6px 16px;")
        btn_close.clicked.connect(dlg.accept)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        btn_row.setContentsMargins(12, 6, 12, 10)
        outer.addLayout(btn_row)
        dlg.exec()

    def show_settings_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("MTA Controller — Settings")
        dlg.setFixedSize(560, 400)
        dlg.setStyleSheet("QDialog { background-color: #F8FAFC; }")
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(0, 0, 0, 0)
        title_bar = QFrame()
        title_bar.setStyleSheet("background-color: #166534;")
        title_bar.setFixedHeight(48)
        tb_lay = QHBoxLayout(title_bar)
        tb_lay.setContentsMargins(16, 0, 16, 0)
        lbl_st = QLabel("⚙  Settings  —  MTA Controller v9")
        lbl_st.setStyleSheet("color: #FFFFFF; font-size: 15px; font-weight: bold;")
        tb_lay.addWidget(lbl_st)
        outer.addWidget(title_bar)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: #F8FAFC; }")
        content = QWidget()
        content.setStyleSheet("background: #F8FAFC;")
        sv = QVBoxLayout(content)
        sv.setContentsMargins(16, 12, 16, 12)
        sv.setSpacing(14)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        def section_label(text):
            lbl = QLabel(text)
            lbl.setStyleSheet("color: #0284C7; font-size: 13px; font-weight: bold; border-bottom: 1px solid #BFDBFE; padding-bottom: 4px;")
            return lbl
        def row_frame(widgets, label_txt=None):
            f = QFrame()
            f.setStyleSheet("background:#FFFFFF; border:1px solid #E2E8F0; border-radius:4px;")
            h = QHBoxLayout(f)
            h.setContentsMargins(10, 8, 10, 8)
            if label_txt:
                lbl = QLabel(label_txt)
                lbl.setStyleSheet("color:#334155; font-size:13px;")
                lbl.setMinimumWidth(200)
                h.addWidget(lbl)
            for w in widgets: h.addWidget(w)
            h.addStretch()
            return f

        sv.addWidget(section_label("  ⚕  Clinical Defaults"))
        lbl_dp = QLabel(f"Default Power:  {self.app_settings['default_power']} W")
        lbl_dp.setStyleSheet("color:#1E293B; font-size:13px; font-weight:bold; min-width:160px;")
        btn_dp_dn = QPushButton("−20 W"); btn_dp_up = QPushButton("+20 W")
        for b in [btn_dp_dn, btn_dp_up]: b.setFixedWidth(68)
        def change_def_power(d):
            v = max(60, min(140, self.app_settings["default_power"] + d))
            self.app_settings["default_power"] = v
            lbl_dp.setText(f"Default Power:  {v} W")
        btn_dp_dn.clicked.connect(lambda: change_def_power(-20))
        btn_dp_up.clicked.connect(lambda: change_def_power(20))
        sv.addWidget(row_frame([lbl_dp, btn_dp_dn, btn_dp_up], "Default Output Power"))

        btn_apply = QPushButton("⟳  Apply Defaults to Current Session")
        btn_apply.setStyleSheet("background:#0284C7; color:#FFFFFF; border-radius:4px; font-weight:bold; padding:6px 14px;")
        def apply_defaults():
            if self.current_state != MTAState.ACTIVE:
                self.set_power = self.app_settings["default_power"]
                self.set_time_seconds = self.app_settings["default_time"]
                self.ms_remaining = self.set_time_seconds * 1000
                self.lbl_power_setpoint.setText(f"Power: {self.set_power} W")
                m, s = self.set_time_seconds // 60, self.set_time_seconds % 60
                self.lbl_time_setpoint.setText(f"Time: {m}:{s:02d}")
                self.lbl_time_display.setText(f"{m}:{s:02d}")
                self.update_console("INFO", "Default parameters applied.")
        btn_apply.clicked.connect(apply_defaults)
        sv.addWidget(btn_apply)
        sv.addStretch()

        btn_close = QPushButton("✓  Done")
        btn_close.setFixedWidth(100)
        btn_close.setStyleSheet("background-color:#166534; color:#FFFFFF; border-radius:4px; font-weight:bold; padding:7px 16px;")
        btn_close.clicked.connect(dlg.accept)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        btn_row.setContentsMargins(12, 6, 12, 10)
        outer.addLayout(btn_row)
        dlg.exec()

    def transition_to_dashboard(self, lang):
        self.selected_lang = lang
        self.apply_language_translation_matrix()
        self.main_stack.setCurrentIndex(1)
        self.set_system_state(MTAState.STANDBY)
        self.evaluate_hardware_matrix()

    def apply_language_translation_matrix(self):
        matrix = {
            "English": {
                "title": "INDIGENOUS MICROWAVE THERMAL ABLATION SYSTEM",
                "params_box": "EXPOSURE PARAMETERS",
                "interlock_box": "HARDWARE SAFETY INTERLOCKS",
                "evaluation_box": "HARDWARE STRESS EVALUATION MATRIX",
                "monitoring_box": "LIVE EMISSION MONITORING",
                "lbl_time": "TIME REMAINING", "lbl_pwr": "NET OUTPUT POWER", "lbl_tmp": "TEMPERATURE"
            }
        }
        m = matrix.get(self.selected_lang, matrix["English"])
        self.lbl_title.setText(m["title"])
        self.grp_prm.setTitle(m["params_box"])
        self.grp_sensors.setTitle(m["interlock_box"])
        self.grp_faults.setTitle(m["evaluation_box"])
        self.grp_telemetry.setTitle(m["monitoring_box"])
        self.lbl_t1.setText(m["lbl_time"])
        self.lbl_t2.setText(m["lbl_pwr"])
        self.lbl_t3.setText(m["lbl_tmp"])

    def update_console(self, level_str, msg):
        colors_map = {"INFO": "#0EA5E9", "WARN": "#D97706", "ERROR": "#EF4444", "SUCCESS": "#059669"}
        badge_color = colors_map.get(level_str, "#475569")
        self.lbl_c_badge.setText(f" {level_str} ")
        self.lbl_c_badge.setStyleSheet(f"font-weight: bold; color: white; background-color: {badge_color}; border-radius: 3px; padding: 3px 8px; font-size: 11px;")
        self.lbl_c_text.setText(msg)

    def trigger_modal_notification(self, title, text, is_success=False):
        color = "#10B981" if is_success else "#EF4444" if "Fault" in title or "Error" in title else "#D97706"
        dlg = AlertPopup(title, text, color, self)
        dlg.exec()
        if self.current_state in [MTAState.COMPLETE, MTAState.ABORTED, MTAState.CRITICAL_FAULT]:
            self.live_power = 0.0
            self.lbl_power_display.setText("0.0 W")
            self.progress_ablation.setValue(0)
            self.lbl_time_display.setText(f"{self.set_time_seconds // 60}:{self.set_time_seconds % 60:02d}")
            self.ms_remaining = self.set_time_seconds * 1000
            self.set_system_state(MTAState.STANDBY)
            self.evaluate_hardware_matrix()

    def set_system_state(self, new_state: MTAState):
        self.current_state = new_state
        if new_state == MTAState.STANDBY:
            self.badge_state.setText("STANDBY")
            self.badge_state.setStyleSheet("color: #475569; background-color: #E2E8F0; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)
            self.btn_emission_master.setText("SYSTEM NOT READY")
            self.btn_emission_master.setStyleSheet("background-color: #F8FAFC; color: #94A3B8; border: 1px solid #E2E8F0;")
        elif new_state == MTAState.READY:
            self.badge_state.setText("READY")
            self.badge_state.setStyleSheet("color: #065F46; background-color: #D1FAE5; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(True)
            self.btn_emission_master.setText("START MICROWAVE EMISSION")
            self.btn_emission_master.setStyleSheet("background-color: #10B981; color: #FFFFFF; border: 1px solid #059669;")
        elif new_state == MTAState.ACTIVE:
            self.badge_state.setText("ACTIVE (2.45 GHz)")
            self.badge_state.setStyleSheet("color: #155E75; background-color: #CFFAFE; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(True)
            self.btn_emission_master.setText("TERMINATE EMISSION")
            self.btn_emission_master.setStyleSheet("background-color: #EF4444; color: #FFFFFF; border: 1px solid #DC2626;")
        elif new_state == MTAState.COMPLETE:
            self.badge_state.setText("ABLATION COMPLETE")
            self.badge_state.setStyleSheet("color: #FFFFFF; background-color: #10B981; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)
        elif new_state == MTAState.ABORTED:
            self.badge_state.setText("ABLATION ABORTED")
            self.badge_state.setStyleSheet("color: #9A3412; background-color: #FFEDD5; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)
        elif new_state == MTAState.CRITICAL_FAULT:
            self.badge_state.setText("CRITICAL FAULT")
            self.badge_state.setStyleSheet("color: #991B1B; background-color: #FEE2E2; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)

    @Slot()
    def evaluate_hardware_matrix(self):
        app_connected = self.chk_applicator.isChecked()
        pump_cover = self.chk_pump_cover.isChecked()
        pump_ready = (self.confirmed_pump_state is True)
        
        if self.current_state == MTAState.ACTIVE:
            if not app_connected:
                return self.trigger_critical_safety_trip("Applicator Disconnected", "Sterile transmission applicator severed.")
            if not pump_cover:
                return self.trigger_critical_safety_trip("Pump Cover Fault", "Peristaltic pump cover unlatched.")
            if not pump_ready:
                return self.trigger_critical_safety_trip("Pump Offline", "Line circulation dropped to zero during energy generation.")

        if self.current_state in [MTAState.INITIALIZING, MTAState.CRITICAL_FAULT, MTAState.ABORTED, MTAState.COMPLETE]:
            return

        if app_connected and pump_cover and pump_ready:
            self.set_system_state(MTAState.READY)
            self.update_console("INFO", "All interlocks safe. Ready for ablation.")
        else:
            self.set_system_state(MTAState.STANDBY)
            if not app_connected:
                self.update_console("WARN", "Connect Applicator - Attach sterile cartridge.")
            elif not pump_cover:
                self.update_console("WARN", "Close Pump Cover - Latch peristaltic frame.")
            elif not pump_ready:
                self.update_console("WARN", "Turn On Pump - Start circulation.")

    def trigger_critical_safety_trip(self, title, detail):
        self.master_timer.stop()
        self.set_system_state(MTAState.CRITICAL_FAULT)
        self.update_console("ERROR", detail)
        self.trigger_modal_notification(title, detail)

    def adjust_power_setpoint(self, delta):
        if self.current_state == MTAState.ACTIVE: return
        if self.track_mode: return
        target = self.set_power + delta
        if 60 <= target <= 140:
            self.set_power = target
            self.lbl_power_setpoint.setText(f"Power: {self.set_power} W")

    def adjust_time_setpoint(self, delta):
        if self.current_state == MTAState.ACTIVE: return
        target = self.set_time_seconds + delta
        if 0 <= target <= (90 if self.track_mode else 360):
            self.set_time_seconds = target
            self.ms_remaining = self.set_time_seconds * 1000
            self.lbl_time_setpoint.setText(f"Time: {target//60}:{target%60:02d}")
            self.lbl_time_display.setText(f"{target//60}:{target%60:02d}")

    def toggle_track_mode(self):
        if self.current_state == MTAState.ACTIVE: return
        self.track_mode = not self.track_mode
        if self.track_mode:
            self.btn_track_mode.setText("TRACK MODE [ON]")
            self.set_power = 100
            self.set_time_seconds = 30
            self.lbl_power_setpoint.setText("Power: 100 W")
            self.lbl_time_setpoint.setText("Time: 0:30")
            self.ms_remaining = 30 * 1000
            self.lbl_time_display.setText("0:30")
        else:
            self.btn_track_mode.setText("TRACK MODE [OFF]")
            self.adjust_power_setpoint(0)
            self.adjust_time_setpoint(0)

    @Slot()
    def handle_emission_master_press(self):
        if self.current_state == MTAState.READY:
            if self.set_time_seconds <= 0:
                return self.trigger_modal_notification("Time Not Set", "Configure active treatment time before starting emission.")
            self.set_system_state(MTAState.ACTIVE)
            self.update_console("INFO", "Microwave active. High frequency thermal energy flowing.")
            self.live_power = 0.0
            self._thermal_warning_active = False
            self.master_timer.start()

        elif self.current_state == MTAState.ACTIVE:
            self.master_timer.stop()
            self.set_system_state(MTAState.ABORTED)
            self.trigger_modal_notification("Ablation Aborted", "Energy delivery terminated early by operator command.")

    @Slot()
    def process_system_tick(self):
        if self.current_state != MTAState.ACTIVE: return

        if not self.chk_applicator.isChecked() or not self.chk_pump_cover.isChecked() or not (self.confirmed_pump_state is True):
            return self.evaluate_hardware_matrix()

        self.ms_remaining -= 100
        elapsed_seconds = self.set_time_seconds - (self.ms_remaining / 1000.0)
        completion_ratio = elapsed_seconds / max(1.0, float(self.set_time_seconds))

        theoretical_ceiling = float(self.set_power) * 0.94
        power_error = theoretical_ceiling - self.live_power
        self.live_power += power_error * 0.12 
        
        if self.live_power > (theoretical_ceiling - 4.0):
            thermal_noise = random.uniform(-0.8, 0.8)
            self.live_power += thermal_noise
            self.live_power = max(theoretical_ceiling - 3.5, min(self.live_power, theoretical_ceiling + 0.5))

        self.lbl_power_display.setText(f"{self.live_power:.1f} W")
        self.progress_ablation.setValue(int(completion_ratio * 100))
        rem_min = int(self.ms_remaining // 60000)
        rem_sec = int((self.ms_remaining % 60000) // 1000)
        self.lbl_time_display.setText(f"{rem_min}:{rem_sec:02d}")
        self.lbl_temp_display.setText(f"{self.live_temp:.1f} °C")

        if self.live_temp >= 52.0:
            return self.trigger_critical_safety_trip("Thermal Overrun Fault", "Loop line temperature crossed safe 52°C ceiling.")
        elif self.live_temp >= 48.0:
            self.lbl_temp_display.setStyleSheet("color: #EF4444;")
            if not self._thermal_warning_active:
                self._thermal_warning_active = True
                self.master_timer.stop()
                self.trigger_modal_notification(
                    "Thermal Warning",
                    "Line temperature has crossed 48°C and is approaching the 52°C safety ceiling. Treatment will stop automatically if it reaches 52°C.")
                if self.current_state == MTAState.ACTIVE:
                    self.master_timer.start()
        else:
            self.lbl_temp_display.setStyleSheet("color: #D97706;")
            self._thermal_warning_active = False

        if self.ms_remaining <= 0:
            self.ms_remaining = 0
            self.master_timer.stop()
            self.lbl_time_display.setText("0:00")
            self.progress_ablation.setValue(100)
            self.set_system_state(MTAState.COMPLETE)
            self.update_console("INFO", "Thermal ablation target matrix satisfied.")
            self.trigger_modal_notification("Ablation Complete", "The programmed ablation cycle finished successfully.", is_success=True)

    def inject_fault(self, fault_type):
        if fault_type == "high_temp":
            self.live_temp = 53.5
            self.lbl_temp_display.setText(f"{self.live_temp:.1f} °C")
            self.trigger_critical_safety_trip("Thermal Overrun Fault", "Diagnostic Stress Test: Temperature crossed safe 52.0°C hardware threshold.")
        elif fault_type == "pump_rpm":
            self.trigger_critical_safety_trip("Pump Error", "Circulation pump velocity reading mismatch.")
        elif fault_type == "reflected_power":
            self.trigger_critical_safety_trip("Reflected Power Overload", "Amplifier reflected power exceeded 10% of forward power. Impedance mismatch detected.")
        elif fault_type == "gen_error":
            self.trigger_critical_safety_trip("Microwave Generator Failure", "Solid-state generator framework core fault.")

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    dashboard = MTAControlSystem()
    dashboard.show()
    sys.exit(app.exec())