#!/usr/bin/env python3
"""STM32H755ZI -> Raspberry Pi 4B live monitor with pump ON/OFF.

Light two-column interface based on the uploaded gui1.py. It intentionally displays
Requested measurements: temperature, pump speed category, RF detector and
STM32-reported watchdog status. Connection diagnostics are separate.

Verified from MTA_Controller.ioc: Cortex-M7 LPUART1, PB6=TX, PB7=RX, 115200.
Raspberry Pi: STM32 PB6 -> GPIO15 / physical pin 10; STM32 PB7 <- GPIO14 /
physical pin 8 (optional for a receive-only GUI); STM32 GND <-> Pi GND.
Logic must be 3.3 V TTL. STM32 must explicitly transmit newline-terminated
ASCII; CubeIDE Expressions / Live Expressions data is not a UART stream.

Example transmitted packet (one line ending in \\n):
Actual UART line observed on Raspberry Pi:
TEMP_X100=2683,NTC_ADC=32517,NTC_V=1637,NTC_R=4628,RF_ADC=0,RF_V=0,PUMP=95,BUZZER=0
TEMP_X100 is hundredths of a degree Celsius. RF_V is treated as mV,
consistent with NTC_V=1637 corresponding to 1.637 V.
An optional WATCHDOG=OK field may be transmitted by future firmware.
Otherwise the watchdog card displays *UART link heartbeat* only;
this is NOT proof of a healthy or even enabled MCU hardware watchdog.

"watchdog=OK" is a claim sent by firmware, NOT independent proof of IWDG
functionality. A numerical watchdog state has deliberately no assumed meaning.
"pump_duty" is commanded PWM, NOT measured pump RPM/flow; the LOW/MEDIUM/HIGH labels map exactly 95/97/100 percent PWM and are not
physical pump-speed measurements.
"rf_voltage" is detector sense voltage, NOT microwave output power in watts.
The RF dBm estimate uses the user's measured PD1/PD2/PD3 table at 2.45 GHz,
4.78 V. It is approximate and invalid outside the calibration range.
PD1 is the initial selection; select the actual detector from the GUI.

Test raw STM32 data without opening the GUI:
    python3 gui1.py --probe --port /dev/serial0 --seconds 10
"""

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field

BAUD = 115200
DEFAULT_PORT = os.environ.get("STM32_UART_PORT", "/dev/serial0")
TELEMETRY_TIMEOUT_S = 3.0
RECONNECT_DELAY_S = 3.0
# Exact pump PWM command-to-label mapping requested for this STM32 setup.
# These are NOT measured RPM, pump flow, or RF power levels.
PUMP_LEVELS = {95: "LOW", 97: "MEDIUM", 100: "HIGH"}

# Measured 2.45 GHz, 4.78 V calibration supplied by the user for PD1/PD2/PD3.
# RF input power is dBm; detector DC output is volts. This is a bench
# calibration, not a universal ZX47-55+ characteristic. Never extrapolate.
CALIBRATION_DBM = (-45, -40, -35, -30, -25, -20, -15, -10, -5, 0, 5, 10, 15, 16)
CALIBRATION_VOLTS = {
    "PD1": (2.080, 2.063, 2.017, 1.917, 1.989, 1.870, 1.573,
            1.639, 1.509, 1.381, 1.261, 1.141, 1.016, 0.989),
    "PD2": (2.120, 2.100, 2.050, 1.950, 2.030, 1.900, 1.610,
            1.670, 1.540, 1.410, 1.290, 1.170, 1.040, 1.010),
    "PD3": (2.080, 2.060, 2.020, 1.920, 1.990, 1.880, 1.580,
            1.650, 1.510, 1.380, 1.260, 1.140, 1.010, 0.980),
}
NO_RF_REFERENCE_VOLTS = {"PD1": 2.089, "PD2": 2.130, "PD3": 2.090}

FIELD_RE = re.compile(r"([A-Za-z_][A-Za-z_0-9]*)\s*[:=]\s*([^,;\s}\]]+)")
ALLOWED_FIELDS = {
    "temperature_c", "temperature", "temp", "ntc_temp", "ntc_temperature",
    "temp_x100", "ntc_adc", "ntc_v", "ntc_r",
    "pump_duty", "pump", "pump_speed", "pump_state", "pump_ack", "pump_en",
    "rf_voltage", "rf_v", "rf_adc", "adc_rf", "power_detector", "power_detect", "detector",
    "watchdog", "watchdog_status", "wdg", "wdg_status", "iwdg_status",
}


def extract_fields(line: str) -> dict:
    """Accept CSV key=value, key: value or a JSON object; never invent fields."""
    clean = line.replace("\x00", "").strip()
    if not clean:
        return {}
    fields = {}
    if clean.startswith("{"):
        try:
            parsed = json.loads(clean)
            if isinstance(parsed, dict):
                fields = {str(k).strip().lower(): str(v).strip()
                          for k, v in parsed.items() if v is not None}
        except (ValueError, TypeError):
            pass
    if not fields:
        fields = {k.lower(): v.strip().strip('"\'')
                  for k, v in FIELD_RE.findall(clean)}
    return {key: val for key, val in fields.items() if key in ALLOWED_FIELDS}


def finite_float(s, low=None, high=None):
    try:
        n = float(s)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or (low is not None and n < low) or (high is not None and n > high):
        return None
    return n


def pump_label(duty):
    """Map the exact PWM commands requested by the user; never guess others."""
    if abs(duty) < 0.01:
        return "OFF (0% PWM)"
    for command, name in PUMP_LEVELS.items():
        if abs(duty - command) < 0.01:
            return f"{name} ({command}% PWM)"
    return f"{duty:g}% PWM (UNMAPPED)"


def monotone_voltage_table(detector):
    """Pool adjacent voltage increases so noisy bench samples invert safely.

    Input RF power increases left-to-right; detector DC voltage should fall.
    The provided -30/-25 and -15/-10 samples are nonmonotonic, so this
    non-increasing least-squares fit is an *approximation*, not exact inversion.
    """
    readings = CALIBRATION_VOLTS[detector]
    blocks = []  # [mean_voltage, weight]
    for reading in readings:
        blocks.append([reading, 1])
        while len(blocks) >= 2 and blocks[-2][0] < blocks[-1][0]:
            last, prev = blocks.pop(), blocks.pop()
            count = prev[1] + last[1]
            blocks.append([(prev[0] * prev[1] + last[0] * last[1]) / count, count])
    fitted = []
    for mean, count in blocks:
        fitted.extend([mean] * count)
    return tuple(fitted)


def detector_dbm(volts, detector="PD1"):
    """Return approximate dBm within the measured calibration, else None.

    The no-RF voltage is too close to -45 dBm to reliably discriminate them;
    an out-of-range reading is not automatically evidence of no RF.
    """
    table = monotone_voltage_table(detector)
    if volts > table[0] or volts < table[-1]:
        return None
    for i in range(len(table) - 1):
        hi, lo = table[i], table[i + 1]
        if hi >= volts >= lo and hi > lo:
            ratio = (hi - volts) / (hi - lo)
            return CALIBRATION_DBM[i] + ratio * (CALIBRATION_DBM[i + 1] - CALIBRATION_DBM[i])
    # A plateau caused by noisy measurements cannot be uniquely inverted.
    matching = [i for i, v in enumerate(table) if abs(v - volts) < 1e-9]
    if matching:
        return (CALIBRATION_DBM[matching[0]] + CALIBRATION_DBM[matching[-1]]) / 2
    return None


def detector_display(volts, detector):
    """Always show measured voltage; show dBm only when calibratable."""
    estimate = detector_dbm(volts, detector)
    if estimate is None:
        return (f"{volts:.3f} V", f"{detector}: outside 2.45 GHz calibration · RF dBm unknown")
    return (f"{estimate:+.1f} dBm",
            f"{volts:.3f} V DC · {detector}, 2.45 GHz / 4.78 V · approximate")


def interpret_fields(fields: dict, detector="PD1") -> dict:
    """Returns only fields actually reported by the microcontroller."""
    result = {}
    for name in ("temperature_c", "temperature", "temp", "ntc_temp", "ntc_temperature"):
        if name in fields:
            value = finite_float(fields[name], -100, 300)
            if value is not None:
                result["temp"] = (f"{value:.2f} °C", "NTC temperature from STM32")
            break
    if "temp" not in result and "temp_x100" in fields:
        centidegrees = finite_float(fields["temp_x100"], -10000, 30000)
        if centidegrees is not None:
            result["temp"] = (f"{centidegrees / 100:.2f} °C", "Live STM32 TEMP_X100 / 100")

    for name in ("pump_speed", "pump_state", "pump"):
        if name in fields:
            word = fields[name].upper()
            if word in {"LOW", "MEDIUM", "HIGH", "FULL", "OFF", "STOPPED"}:
                result["pump"] = (("HIGH" if word == "FULL" else "OFF" if word == "STOPPED" else word),
                                  "Reported category from STM32 firmware")
                break
    if "pump" not in result:
        # The actual STM32 sends numeric PUMP=95 rather than PUMP_DUTY=95.
        for name in ("pump_duty", "pump"):
            if name in fields:
                duty = finite_float(fields[name], 0, 100)
                if duty is not None:
                    result["pump"] = (pump_label(duty), "STM32 PWM command · not measured RPM or flow")
                    break

    for name in ("power_detector", "power_detect", "detector"):
        if name in fields:
            word = fields[name].upper()
            if word in {"ON", "OFF", "DETECTED", "NOT_DETECTED", "ACTIVE", "INACTIVE", "FAULT"}:
                result["power"] = (word.replace("_", " "), "STM32 detector status")
            else:
                # Avoid deciding whether 0/1 means triggered without firmware definition.
                result["power"] = (f"RAW: {fields[name]}", "Detector encoding not defined")
            break
    else:
        if "rf_voltage" in fields:
            volts = finite_float(fields["rf_voltage"], 0, 100)
            if volts is not None:
                result["power"] = detector_display(volts, detector)
        elif "rf_v" in fields:
            millivolts = finite_float(fields["rf_v"], 0, 100000)
            if millivolts is not None:
                result["power"] = detector_display(millivolts / 1000, detector)
        elif "adc_rf" in fields or "rf_adc" in fields:
            adc = finite_float(fields.get("adc_rf", fields.get("rf_adc")), 0)
            if adc is not None:
                result["power"] = (f"ADC {adc:g}", "Raw RF detector ADC count")

    for name in ("watchdog", "watchdog_status", "wdg", "wdg_status", "iwdg_status"):
        if name in fields:
            status = fields[name].upper()
            if status in {"OK", "RUNNING", "ACTIVE", "ENABLED", "HEALTHY", "FAULT", "ERROR", "FAILED", "TRIPPED", "RESET"}:
                result["watchdog"] = (f"STM32: {status}", "Status reported by firmware; not independently verified")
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
        if now is None:
            now = time.monotonic()
        if not data:
            return
        self.bytes_rx += len(data)
        self.last_byte_at = now
        self.partial.extend(data.replace(b"\r", b"\n"))
        # Bound memory use when firmware sends garbage or never ends a line.
        if len(self.partial) > 16384:
            self.partial = self.partial[-8192:]
        while b"\n" in self.partial:
            raw, _, rest = self.partial.partition(b"\n")
            self.partial = bytearray(rest)
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            self.line_count += 1
            self.last_raw = line[:230]
            fields = extract_fields(line)
            ack = fields.get("pump_ack", "").upper()
            if ack in {"ON", "OFF", "ERROR"}:
                self.last_pump_ack = ack
                self.last_pump_ack_at = now
            interpreted = interpret_fields(fields, self.detector)
            if "power" in interpreted:
                self.last_power_fields = fields
            if interpreted:
                self.valid_lines += 1
                self.last_valid_at = now
                for name, result in interpreted.items():
                    self.measurements[name] = result
                    self.times[name] = now

    def set_detector(self, detector):
        """Recalculate the latest RF value without marking old data fresh."""
        if detector not in CALIBRATION_VOLTS:
            return
        self.detector = detector
        if self.last_power_fields:
            reading = interpret_fields(self.last_power_fields, detector).get("power")
            if reading:
                self.measurements["power"] = reading

    def display(self, key, now=None):
        if now is None:
            now = time.monotonic()
        if key == "watchdog" and (key not in self.times or now - self.times[key] > TELEMETRY_TIMEOUT_S):
            # Communication watchdog fallback, NOT IWDG/WWDG status.
            if self.last_valid_at is not None:
                if now - self.last_valid_at <= TELEMETRY_TIMEOUT_S:
                    return ("UART LINK ALIVE", "Serial heartbeat only · MCU watchdog NOT reported")
                return ("UART TIMEOUT", "No recent telemetry · MCU watchdog unknown")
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
        self.ever_opened = False

    def connect(self, port=None):
        if port is not None:
            self.port = port
        self.close()
        self.telemetry = TelemetryState(detector=self.detector)
        try:
            import serial
        except ImportError:
            self.last_error = "pyserial missing: install python3-serial or pip install pyserial"
            self.next_retry_at = time.monotonic() + RECONNECT_DELAY_S
            return False
        try:
            self.serial_port = serial.Serial(
                self.port, BAUD, bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                timeout=0, write_timeout=0.2,
            )
            self.last_error = ""
            self.ever_opened = True
            return True
        except (OSError, serial.SerialException, ValueError) as error:
            self.last_error = str(error)
            self.next_retry_at = time.monotonic() + RECONNECT_DELAY_S
            return False

    def send_pump_command(self, turn_on: bool):
        """Send only; never claim the pump changed until STM32 acknowledges."""
        if self.serial_port is None:
            return False, "UART port is not open"
        if turn_on and self.status() != "STM32 TELEMETRY LIVE":
            return False, "No fresh STM32 telemetry: ON command blocked"
        try:
            payload = b"PUMP_ON\n" if turn_on else b"PUMP_OFF\n"
            sent = self.serial_port.write(payload)
            if sent != len(payload):
                return False, "UART sent incomplete command"
            return True, "Command sent; awaiting STM32 acknowledgement"
        except Exception as error:
            return False, f"UART transmit failed: {error}"

    def select_detector(self, detector):
        if detector in CALIBRATION_VOLTS:
            self.detector = detector
            self.telemetry.set_detector(detector)

    def close(self):
        if self.serial_port is not None:
            try:
                self.serial_port.close()
            except Exception:
                pass
        self.serial_port = None

    def poll(self):
        if self.serial_port is None:
            if time.monotonic() >= self.next_retry_at:
                self.connect()
            return
        try:
            count = self.serial_port.in_waiting
            if count:
                self.telemetry.feed_bytes(self.serial_port.read(min(count, 8192)))
        except Exception as error:
            self.last_error = f"Serial read failed: {error}"
            self.close()
            self.next_retry_at = time.monotonic() + RECONNECT_DELAY_S

    def status(self):
        if self.serial_port is None:
            return f"UART NOT OPEN — {self.last_error or 'retrying'}"
        t = self.telemetry
        if t.last_byte_at is None:
            return "UART OPEN — no bytes received from STM32"
        if time.monotonic() - t.last_byte_at > TELEMETRY_TIMEOUT_S:
            return "UART OPEN — incoming bytes stopped (timeout)"
        if t.last_valid_at is None or time.monotonic() - t.last_valid_at > TELEMETRY_TIMEOUT_S:
            return "UART RECEIVING BYTES — no usable STM32 telemetry fields"
        return "STM32 TELEMETRY LIVE"


def run_probe(port, seconds):
    """Standalone UART debug utility, with no Qt window or GUI dependencies."""
    try:
        import serial
    except ImportError:
        print("Missing pyserial. Install python3-serial or pip install pyserial", file=sys.stderr)
        return 2
    try:
        with serial.Serial(port, BAUD, timeout=0.25) as ser:
            print(f"Opened {port} at {BAUD} 8N1. Watching for {seconds:g} seconds.", flush=True)
            print("A silent port is not evidence of STM32 transmission.", flush=True)
            start = time.monotonic()
            state = TelemetryState()
            last_lines = 0
            while time.monotonic() - start < seconds:
                data = ser.read(2048)
                if data:
                    print(f"RX {len(data)} bytes: {data[:240]!r}", flush=True)
                    state.feed_bytes(data)
                    if state.line_count > last_lines:
                        last_lines = state.line_count
                        print(f"Parsed fields: {state.measurements}", flush=True)
            print(f"Total: {state.bytes_rx} bytes, {state.line_count} lines, "
                  f"{state.valid_lines} valid lines", flush=True)
            return 0 if state.valid_lines else 1
    except (OSError, serial.SerialException) as error:
        print(f"Cannot use {port}: {error}", file=sys.stderr)
        return 2


if "--probe" in sys.argv and __name__ == "__main__":
    cli = argparse.ArgumentParser(description="Inspect STM32 UART bytes and parsed telemetry")
    cli.add_argument("--probe", action="store_true")
    cli.add_argument("--port", default=DEFAULT_PORT)
    cli.add_argument("--seconds", type=float, default=10.0)
    opts = cli.parse_args()
    sys.exit(run_probe(opts.port, max(0.1, opts.seconds)))

from PySide6.QtCore import Qt, QTimer, QSize
from PySide6.QtGui import QFont, QPainter, QColor, QPen
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QComboBox, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)


class PumpSlideSwitch(QAbstractButton):
    """Large touch-friendly ON/OFF switch; checked means STM32 acknowledged ON."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName("Pump ON OFF switch")
        self.setToolTip("Slide or tap to request pump ON/OFF via STM32 UART")
        self.setMinimumSize(150, 58)

    def sizeHint(self):
        return QSize(160, 60)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        pad = 4
        track = self.rect().adjusted(pad, pad, -pad, -pad)
        if not self.isEnabled():
            track_color = QColor("#CBD5E1")
        else:
            track_color = QColor("#16A34A" if self.isChecked() else "#DC2626")
        p.setPen(Qt.NoPen)
        p.setBrush(track_color)
        p.drawRoundedRect(track, track.height()/2, track.height()/2)
        diameter = track.height() - 8
        x = track.right() - diameter - 4 if self.isChecked() else track.left() + 4
        y = track.top() + 4
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(int(x), int(y), int(diameter), int(diameter))
        p.setPen(QPen(QColor("#FFFFFF")))
        font = p.font()
        font.setBold(True)
        font.setPointSize(12)
        p.setFont(font)
        label = "ON" if self.isChecked() else "OFF"
        if self.isChecked():
            label_rect = track.adjusted(12, 0, -diameter-15, 0)
        else:
            label_rect = track.adjusted(diameter+15, 0, -12, 0)
        p.drawText(label_rect, Qt.AlignCenter, label)
        p.end()


class STM32Dashboard(QMainWindow):
    def __init__(self):
        super().__init__()
        self.receiver = SerialReceiver()
        self.setWindowTitle("INDIGENOUS MICROWAVE THERMAL ABLATION SYSTEM — STM32 MONITOR")
        self.resize(1024, 600)
        self.setMinimumSize(700, 420)
        self.setStyleSheet("""
            QMainWindow { background-color:#F8FAFC; }
            QWidget { color:#334155; font-family:'Segoe UI',Arial,sans-serif; }
            QGroupBox { background:#FFFFFF; border:1px solid #CBD5E1;
                        border-radius:7px; margin-top:13px; padding:10px;
                        font-size:12px; font-weight:bold; }
            QGroupBox::title { subcontrol-origin:margin; left:12px;
                               padding:0 6px; color:#0284C7; }
            QPushButton { background:#EFF6FF; border:1px solid #BFDBFE;
                          border-radius:5px; padding:7px; color:#1D4ED8;
                          font-size:12px; font-weight:bold; }
            QPushButton:pressed { background:#DBEAFE; }
            QLineEdit, QComboBox { background:#FFFFFF; border:1px solid #CBD5E1;
                                   border-radius:4px; padding:6px; }
        """)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        main = QWidget()
        main.setMinimumWidth(690)
        scroll.setWidget(main)
        self.setCentralWidget(scroll)
        root = QVBoxLayout(main)
        root.setContentsMargins(12, 10, 12, 8)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("INDIGENOUS MICROWAVE THERMAL ABLATION SYSTEM")
        title.setStyleSheet("font-size:16px; font-weight:bold; color:#1E293B;")
        header.addWidget(title, 1)
        self.badge = QLabel("STM32: CONNECTING")
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.setMinimumWidth(178)
        header.addWidget(self.badge)
        root.addLayout(header)

        intro = QLabel("LIVE STM32 CONTROLLER VALUES  •  PUMP ON/OFF ONLY — NO EMISSION CONTROL")
        intro.setStyleSheet("color:#64748B; font-size:11px; font-weight:bold;")
        root.addWidget(intro)

        panels = QGridLayout()
        panels.setSpacing(12)
        panels.setColumnStretch(0, 1)
        panels.setColumnStretch(1, 1)
        root.addLayout(panels, 1)
        self.number_labels = {}
        self.note_labels = {}
        self.pending_pump_command = None
        self.pending_pump_at = None
        self.confirmed_pump_state = None  # None means not yet acknowledged by STM32
        for index, key, heading in [
            (0, "temp", "LIVE TEMPERATURE"),
            (1, "pump", "PUMP SPEED"),
            (2, "power", "POWER DETECTOR"),
            (3, "watchdog", "WATCHDOG"),
        ]:
            group = QGroupBox(heading)
            content = QVBoxLayout(group)
            content.setSpacing(6)
            value = QLabel("NO LIVE DATA")
            value.setTextFormat(Qt.PlainText)
            value.setAlignment(Qt.AlignCenter)
            value.setMinimumHeight(66)
            value.setWordWrap(True)
            value.setFont(QFont("Segoe UI", 22, QFont.Bold))
            value.setStyleSheet("color:#64748B;")
            note = QLabel("Waiting for data from STM32")
            note.setAlignment(Qt.AlignCenter)
            note.setWordWrap(True)
            note.setStyleSheet("color:#64748B; font-size:11px;")
            content.addWidget(value, 1)
            content.addWidget(note)
            panels.addWidget(group, index//2, index%2)
            if key == "pump":
                # Same panel/layout; only the former two buttons become a slider.
                controls = QHBoxLayout()
                controls.setSpacing(12)
                controls.addStretch(1)
                self.pump_switch = PumpSlideSwitch()
                self.pump_switch.toggled.connect(self.send_pump)
                controls.addWidget(self.pump_switch)
                controls.addStretch(1)
                content.addLayout(controls)
                self.pump_control_label = QLabel("Pump control: not confirmed by STM32")
                self.pump_control_label.setAlignment(Qt.AlignCenter)
                self.pump_control_label.setWordWrap(True)
                self.pump_control_label.setStyleSheet("color:#64748B; font-size:11px;")
                content.addWidget(self.pump_control_label)
            if key == "power":
                # Calibration selector only changes how the voltage is interpreted;
                # it does not switch the STM32 hardware detector channel.
                selector_row = QHBoxLayout()
                selector_row.addStretch(1)
                selector_row.addWidget(QLabel("Calibration:"))
                self.detector_select = QComboBox()
                self.detector_select.addItems(["PD1", "PD2", "PD3"])
                self.detector_select.setToolTip(
                    "Choose which measured 2.45 GHz calibration applies to RF_V. "
                    "This does not switch hardware channels.")
                self.detector_select.currentTextChanged.connect(self.change_detector)
                selector_row.addWidget(self.detector_select)
                selector_row.addStretch(1)
                content.addLayout(selector_row)
            self.number_labels[key] = value
            self.note_labels[key] = note

        # Original gui1.py-style dedicated communications/status section, but
        # unlike its simulated redundant link this reflects real UART traffic.
        diagnostics = QGroupBox("STM32 COMMUNICATION LINK — LPUART1 / RASPBERRY PI UART")
        diag = QVBoxLayout(diagnostics)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("Serial port:"))
        self.port_edit = QLineEdit(DEFAULT_PORT)
        self.port_edit.setMinimumWidth(110)
        port_row.addWidget(self.port_edit, 1)
        port_row.addWidget(QLabel("115200 / 8N1"))
        reconnect = QPushButton("RECONNECT UART")
        reconnect.clicked.connect(self.reconnect)
        port_row.addWidget(reconnect)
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
        root.addWidget(diagnostics)

        footer = QFrame()
        footer.setStyleSheet("background:#1E293B; border-radius:4px;")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 6, 10, 6)
        footer_text = QLabel("STM32H755ZI-Q · PB6 TX → RPi GPIO15 RX · 3.3 V TTL · Shared GND")
        footer_text.setStyleSheet("color:#CBD5E1; font-size:11px;")
        footer_layout.addWidget(footer_text)
        root.addWidget(footer)

        self.receiver.connect()
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def change_detector(self, detector):
        self.receiver.select_detector(detector)
        self.refresh()

    def set_switch_confirmed(self, on):
        """Update switch without sending another command back to the STM32."""
        self.pump_switch.blockSignals(True)
        self.pump_switch.setChecked(bool(on))
        self.pump_switch.blockSignals(False)
        self.pump_switch.update()

    def send_pump(self, turn_on):
        # User input is a REQUEST. Do not present it as the actual pump state
        # until the STM32 replies PUMP_ACK=ON or PUMP_ACK=OFF.
        success, message = self.receiver.send_pump_command(turn_on)
        self.pump_control_label.setText("Pump control: " + message)
        if success:
            self.pending_pump_command = "ON" if turn_on else "OFF"
            self.pending_pump_at = time.monotonic()
        else:
            self.pending_pump_command = None
            self.pending_pump_at = None
            self.set_switch_confirmed(self.confirmed_pump_state is True)

    def reconnect(self):
        self.pending_pump_command = None
        self.pending_pump_at = None
        self.confirmed_pump_state = None
        self.set_switch_confirmed(False)
        self.pump_control_label.setText("Pump control: reconnecting; state unknown")
        self.receiver.connect(self.port_edit.text().strip() or DEFAULT_PORT)
        self.receiver.select_detector(self.detector_select.currentText())
        self.refresh()

    def refresh(self):
        self.receiver.poll()
        state = self.receiver.telemetry
        now = time.monotonic()
        for key, widget in self.number_labels.items():
            value, description = state.display(key, now)
            widget.setText(value)
            self.note_labels[key].setText(description)
            fresh = (key in state.times and now - state.times[key] <= TELEMETRY_TIMEOUT_S) or (
                key == "watchdog" and state.last_valid_at is not None and
                now - state.last_valid_at <= TELEMETRY_TIMEOUT_S)
            widget.setStyleSheet("color:#0891B2;" if fresh else "color:#B45309;")
            if key == "watchdog" and fresh and any(
                    token in value for token in ("FAULT", "ERROR", "FAILED", "TRIPPED", "TIMEOUT")):
                widget.setStyleSheet("color:#DC2626;")
        # ON requires fresh STM32 telemetry. OFF can be requested whenever
        # UART is open. Lock the slider while waiting for the MCU ACK.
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
                        self.pump_control_label.setText(
                            f"STM32 ACK: PUMP {reply} — command accepted (not flow feedback)")
                    else:
                        self.pump_control_label.setText(
                            f"STM32 ACK: PUMP {reply} — differs from requested command")
                else:
                    self.set_switch_confirmed(self.confirmed_pump_state is True)
                    self.pump_control_label.setText("STM32 reported pump command error")
                self.pending_pump_command = None
                self.pending_pump_at = None
            elif now - self.pending_pump_at > 2.0:
                self.pump_control_label.setText(
                    "NO STM32 ACK — pump state UNCONFIRMED; check PB7 / Pi GPIO14")
                self.set_switch_confirmed(self.confirmed_pump_state is True)
                self.pending_pump_command = None
                self.pending_pump_at = None
        self.pump_switch.setEnabled(
            self.pending_pump_command is None and uart_open and
            (live or self.confirmed_pump_state is True))
        status = self.receiver.status()
        self.status_label.setText(status)
        live = status == "STM32 TELEMETRY LIVE"
        self.badge.setText("STM32: LIVE RX" if live else
                           "STM32: UART OPEN" if self.receiver.serial_port is not None else
                           "STM32: OFFLINE")
        self.badge.setStyleSheet(
            f"color:{'#065F46' if live else '#92400E' if self.receiver.serial_port else '#991B1B'};"
            f"background:{'#D1FAE5' if live else '#FEF3C7' if self.receiver.serial_port else '#FEE2E2'};"
            "border-radius:5px; padding:7px; font-weight:bold; font-size:12px;"
        )
        self.counter_label.setText(
            f"Received: {state.bytes_rx} bytes  |  Lines: {state.line_count}  |  "
            f"Valid telemetry: {state.valid_lines}"
        )
        self.raw_label.setText("Last UART line: " + (state.last_raw or "--"))

    def closeEvent(self, event):
        self.timer.stop()
        self.receiver.close()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    win = STM32Dashboard()
    win.show()
    sys.exit(app.exec())
