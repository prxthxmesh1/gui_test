import sys
import math
import random
import time
from enum import Enum, auto
from datetime import datetime
from PySide6.QtCore import Qt, QTimer, Slot, QPointF
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QGridLayout, QLabel, QPushButton,
                             QCheckBox, QGroupBox, QFrame, QProgressBar, QDialog,
                             QLineEdit, QComboBox, QScrollArea, QSizePolicy)
from PySide6.QtGui import QFont, QColor, QPainter, QPen, QPainterPath, QIntValidator

# pyserial is only required once you actually connect the Arduino over USB.
# The rest of the app still runs fine (random data only) if it's missing.
try:
    import serial
    PYSERIAL_AVAILABLE = True
except ImportError:
    PYSERIAL_AVAILABLE = False


# ==============================================================================
# 0. NTC THERMISTOR LINK (Arduino -> real temperature)
# ==============================================================================
# Protocol matches your Arduino sketch (Steinhart-Hart, 3rd order): the Arduino
# itself does the resistance -> temperature math now and sends the finished
# value as plain text over serial, one reading per line, e.g.:
#
#     23.4
#     23.5
#     ERROR        <- sent when analogRead() hits 0 or 1023 (divide-by-zero guard)
#
# So the Python side no longer needs any conversion math — it just parses the
# line as a float, or treats an "ERROR" line as a bad reading for that cycle.
ARDUINO_DATA_TIMEOUT_S = 2.0   # no fresh valid serial line for this long = treat as data loss

# ==============================================================================
# 1. SYSTEM STATE MACHINE DEFINITIONS
# ==============================================================================
class MTAState(Enum):
    INITIALIZING = auto()
    STANDBY = auto()       
    READY = auto()         
    ACTIVE = auto()        
    COMPLETE = auto()      
    ABORTED = auto()       
    CRITICAL_FAULT = auto()

# ==============================================================================
# 2. HARDWARE COMMUNICATION ABSTRACTION LAYER (REPLACEMENT TARGET)
# ==============================================================================
class HardwareCommunicationLayer:
    """
    MODULAR HARDWARE INTERFACE
    --------------------------
    Currently implements random simulation data for UI/UX validation.
    When physical hardware (STM32, Arduino, Raspberry Pi, Generator) is connected,
    replace ONLY the methods inside this class with PySerial (UART) or Socket calls.
    """
    def __init__(self):
        self.is_connected = False
        self.is_receiving_data = False
        
        # Simulated hardware pin states
        self.hw_applicator_mated = False
        self.hw_pump_cover_closed = True
        self.hw_pump_running = False
        
        # Simulated telemetry values
        self.sim_power = 0.0
        self.sim_temp = 23.1

        # --- Real hardware: Arduino + NTC thermistor (temperature ONLY) ---
        # Everything else in this class stays random/simulated for now, as
        # requested — this is the one exception, sourced from real hardware.
        self.arduino_ser = None
        self.use_real_temp = False
        self.last_real_temp_time = None


    def connect_arduino_temp_sensor(self, port="/dev/ttyACM0", baudrate=9600) -> str:
        """Opens the USB-serial link to the Arduino (NTC thermistor circuit).
        Returns "" on success, or an error message on failure."""
        if not PYSERIAL_AVAILABLE:
            return "pyserial is not installed (pip install pyserial)."
        try:
            self.arduino_ser = serial.Serial(port, baudrate, timeout=0.2)
            time.sleep(2.0)  # Arduino resets on serial open; give it a moment to boot
            self.use_real_temp = True
            self.last_real_temp_time = None
            return ""
        except Exception as e:
            self.arduino_ser = None
            self.use_real_temp = False
            return str(e)

    def disconnect_arduino_temp_sensor(self):
        if self.arduino_ser and self.arduino_ser.is_open:
            self.arduino_ser.close()
        self.arduino_ser = None
        self.use_real_temp = False
        self.last_real_temp_time = None

    def poll_arduino_temperature(self):
        """Reads one line from the Arduino if available and updates sim_temp
        with the real value it already computed (Steinhart-Hart on the board
        itself). Call this often (e.g. every 200-300ms) from a QTimer
        regardless of MTAState, so the reading stays live even outside an
        active ablation. Returns True if a fresh valid reading was applied,
        False if nothing new/valid arrived this call, or None if the link has
        gone stale/timed out (caller should treat that as a data-loss condition)."""
        if not self.use_real_temp or not self.arduino_ser:
            return False
        try:
            line = self.arduino_ser.readline().decode(errors="ignore").strip()
            if line and line != "ERROR":
                self.sim_temp = float(line)
                self.last_real_temp_time = time.time()
                return True
            # "ERROR" = Arduino's own divide-by-zero guard tripped for this
            # cycle (analogRead hit 0 or 1023). Not fatal on its own — only a
            # genuine timeout below counts as real data loss.
        except (ValueError, Exception):
            pass

        if self.last_real_temp_time is not None and (time.time() - self.last_real_temp_time) > ARDUINO_DATA_TIMEOUT_S:
            return None  # stale — no fresh valid line in a while, treat as data loss
        return False

    def connect_link(self, port="COM3", baudrate=115200) -> bool:
        """Establishes connection to physical hardware."""
        # --- REAL HARDWARE INTEGRATION POINT ---
        # import serial
        # self.serial = serial.Serial(port, baudrate, timeout=0.1)
        # self.is_connected = self.serial.is_open
        # ---------------------------------------
        self.is_connected = True
        self.is_receiving_data = True
        return True

    def disconnect_link(self):
        """Closes hardware communication link."""
        # --- REAL HARDWARE INTEGRATION POINT ---
        # if hasattr(self, 'serial') and self.serial.is_open:
        #     self.serial.close()
        # ---------------------------------------
        self.is_connected = False
        self.is_receiving_data = False

    def send_command(self, command: str, value: float = 0.0):
        """Sends control instructions to the generator or cooling pump."""
        if not self.is_connected:
            return
        # --- REAL HARDWARE INTEGRATION POINT ---
        # packet = f"CMD:{command}:VAL:{value}\n".encode('utf-8')
        # self.serial.write(packet)
        # ---------------------------------------
        pass

    def fetch_telemetry(self, target_power: float, is_active: bool, progress_ratio: float) -> dict:
        """
        Reads live telemetry and interlock pin states from hardware.
        Returns None if data transmission drops (used to trigger UI data-loss alarms).
        """
        if not self.is_connected or not self.is_receiving_data:
            return None # Simulates communication packet loss / cable disconnection

        # --- REAL HARDWARE INTEGRATION POINT ---
        # line = self.serial.readline().decode('utf-8').strip()
        # # Example incoming packet: "PWR:98.5,TMP:44.2,APP:1,COV:1,PMP:1"
        # parts = dict(item.split(":") for item in line.split(","))
        # return {
        #     "power": float(parts["PWR"]),
        #     "temp": float(parts["TMP"]),
        #     "applicator_mated": bool(int(parts["APP"])),
        #     "pump_cover_closed": bool(int(parts["COV"])),
        #     "pump_running": bool(int(parts["PMP"]))
        # }
        # ---------------------------------------

        # === PROTOTYPE RANDOM SIMULATION LOGIC (Remove when hardware is attached) ===
        if is_active:
            # Asymptotic power rise with realistic high-frequency amplifier noise
            ceiling = target_power * 0.94
            self.sim_power += (ceiling - self.sim_power) * 0.15
            if self.sim_power > (ceiling - 5.0):
                self.sim_power += random.uniform(-0.8, 0.8)
            self.sim_power = max(0.0, self.sim_power)
            
            # Logarithmic tissue/coolant temperature rise — SKIPPED when the
            # real Arduino/NTC sensor is connected, since poll_arduino_temperature()
            # is already writing real readings straight into self.sim_temp.
            if not self.use_real_temp:
                target_temp = 49.5
                smooth = 1.0 - math.exp(-2.5 * progress_ratio)
                self.sim_temp = 23.1 + ((target_temp - 23.1) * smooth) + random.uniform(-0.15, 0.15)
        else:
            self.sim_power = 0.0
            if not self.use_real_temp:
                self.sim_temp += (23.1 - self.sim_temp) * 0.1 # Ambient cooldown
            
        return {
            "power": self.sim_power,
            "temp": self.sim_temp,
            "applicator_mated": self.hw_applicator_mated,
            "pump_cover_closed": self.hw_pump_cover_closed,
            "pump_running": self.hw_pump_running
        }

# ==============================================================================
# 3. CUSTOM UI COMPONENTS (MODALS & REAL-TIME GRAPH)
# ==============================================================================
class AlertPopup(QDialog):
    """Clinical Notification Modal Dialog."""
    def __init__(self, title, message, border_color="#D97706", parent=None):
        super().__init__(parent)
        self.setFixedSize(420, 160)
        self.setModal(True)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setStyleSheet("QDialog { background-color: #F8FAFC; }")
        
        layout = QVBoxLayout(self)
        frame = QFrame()
        frame.setStyleSheet(f"background-color: #FFFFFF; border: 2px solid {border_color}; border-radius: 8px;")
        frame_layout = QVBoxLayout(frame)
        
        lbl_title = QLabel(f"⚠️ {title.upper()}")
        lbl_title.setStyleSheet(f"color: {border_color}; font-size: 15px; font-weight: bold; border: none;")
        
        lbl_msg = QLabel(message)
        lbl_msg.setWordWrap(True)
        lbl_msg.setStyleSheet("color: #334155; font-size: 13px; border: none;")
        
        btn_ack = QPushButton("✓ ACKNOWLEDGE")
        btn_ack.setStyleSheet("background-color: #F1F5F9; color: #1E293B; font-weight: bold; padding: 8px 16px; border: 1px solid #CBD5E1; border-radius: 4px;")
        btn_ack.clicked.connect(self.accept)
        
        frame_layout.addWidget(lbl_title)
        frame_layout.addWidget(lbl_msg)
        frame_layout.addStretch()
        frame_layout.addWidget(btn_ack, alignment=Qt.AlignRight)
        layout.addWidget(frame)

class LiveWaveformWidget(QWidget):
    """Real-time clinical parameter monitor graph (Power & Temperature)."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(180)
        self.power_history = []
        self.temp_history = []
        self.max_pts = 60
        self.M_LEFT, self.M_TOP, self.M_RIGHT, self.M_BOTTOM = 50, 25, 50, 35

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
        w, h = self.width(), self.height()
        plot_w = w - self.M_LEFT - self.M_RIGHT
        plot_h = h - self.M_TOP - self.M_BOTTOM

        painter.fillRect(self.rect(), QColor("#F8FAFC"))
        painter.fillRect(self.M_LEFT, self.M_TOP, plot_w, plot_h, QColor("#FFFFFF"))

        # Grid Lines
        painter.setPen(QPen(QColor("#E2E8F0"), 1, Qt.DashLine))
        for i in range(1, 5):
            gy = self.M_TOP + int(plot_h * i / 5)
            painter.drawLine(self.M_LEFT, gy, self.M_LEFT + plot_w, gy)
        for i in range(1, 6):
            gx = self.M_LEFT + int(plot_w * i / 6)
            painter.drawLine(gx, self.M_TOP, gx, self.M_TOP + plot_h)

        # Axes & Labels
        painter.setPen(QPen(QColor("#94A3B8"), 1))
        painter.drawRect(self.M_LEFT, self.M_TOP, plot_w, plot_h)
        painter.setFont(QFont("Segoe UI", 7))

        painter.setPen(QColor("#0891B2")) # Power (Left Axis)
        for i in range(6):
            val = i * 30
            y = self.M_TOP + plot_h - int((val / 150.0) * plot_h)
            painter.drawText(0, y - 6, self.M_LEFT - 4, 12, Qt.AlignRight | Qt.AlignVCenter, str(val))
        painter.drawText(2, 5, 60, 15, Qt.AlignLeft, "Power (W)")

        painter.setPen(QColor("#D97706")) # Temp (Right Axis)
        for i in range(5):
            val = 20 + i * 10
            y = self.M_TOP + plot_h - int(((val - 20.0) / 40.0) * plot_h)
            painter.drawText(self.M_LEFT + plot_w + 4, y - 6, self.M_RIGHT - 4, 12, Qt.AlignLeft | Qt.AlignVCenter, str(val))
        painter.drawText(self.M_LEFT + plot_w + 4, 5, 60, 15, Qt.AlignLeft, "Temp (°C)")

        if len(self.power_history) < 2:
            painter.setPen(QColor("#94A3B8"))
            painter.drawText(self.M_LEFT, self.M_TOP, plot_w, plot_h, Qt.AlignCenter, "Awaiting hardware telemetry data...")
            return

        def plot_x(idx): return self.M_LEFT + (idx / self.max_pts) * plot_w
        def plot_y_pwr(val): return self.M_TOP + plot_h - min(1.0, max(0.0, val / 150.0)) * plot_h
        def plot_y_tmp(val): return self.M_TOP + plot_h - min(1.0, max(0.0, (val - 20.0) / 40.0)) * plot_h

        # Draw Power Curve
        painter.setPen(QPen(QColor("#0891B2"), 2))
        path_p = QPainterPath()
        path_p.moveTo(plot_x(0), plot_y_pwr(self.power_history[0]))
        for i in range(1, len(self.power_history)): path_p.lineTo(plot_x(i), plot_y_pwr(self.power_history[i]))
        painter.drawPath(path_p)

        # Draw Temp Curve
        painter.setPen(QPen(QColor("#D97706"), 2))
        path_t = QPainterPath()
        path_t.moveTo(plot_x(0), plot_y_tmp(self.temp_history[0]))
        for i in range(1, len(self.temp_history)): path_t.lineTo(plot_x(i), plot_y_tmp(self.temp_history[i]))
        painter.drawPath(path_t)

        # 48°C Safety Warning Line
        warn_y = plot_y_tmp(48.0)
        painter.setPen(QPen(QColor("#EF4444"), 1, Qt.DashLine))
        painter.drawLine(self.M_LEFT, warn_y, self.M_LEFT + plot_w, warn_y)

# ==============================================================================
# 4. MAIN PROTOTYPE CONTROLLER
# ==============================================================================
class MTAProrotypeController(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MTA HARDWARE INTEGRATION PROTOTYPE | v1.0")
        self.setMinimumSize(960, 600)
        self.resize(1100, 700)
        
        # Instantiate Hardware Abstraction Layer
        self.hw = HardwareCommunicationLayer()
        self.hw.connect_link() # Auto-connect simulated link on boot
        
        # Operational State Registers
        self.current_state = MTAState.INITIALIZING
        self.set_power = 60          
        self.set_time_seconds = 0    
        self.ms_remaining = 0        
        self.track_mode = False      
        
        # Live Telemetry Metrics
        self.live_power = 0.0
        self.live_temp = 23.1
        self._thermal_warning_active = False

        # Application settings
        self.app_settings = {"default_power": 60, "default_time": 0}
        
        # System Master Clock (10Hz Telemetry & Safety Loop)
        self.master_timer = QTimer()
        self.master_timer.setInterval(100) 
        self.master_timer.timeout.connect(self.process_system_tick)

        # Runs continuously regardless of MTAState, so the real thermistor
        # reading stays live even in STANDBY/READY, not only during ACTIVE.
        self.temp_sensor_timer = QTimer()
        self.temp_sensor_timer.setInterval(300)
        self.temp_sensor_timer.timeout.connect(self.poll_temperature_sensor)
        self.temp_sensor_timer.start()

        self.init_theme_stylesheet()
        self.build_ui()
        self.set_system_state(MTAState.STANDBY)
        self.evaluate_hardware_matrix()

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

    def build_ui(self):
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(8, 8, 8, 8)
        main_layout.setSpacing(8)

        # ── Top Header Bar ──────────────────────────────────────────────────────
        header = QHBoxLayout()
        lbl_title = QLabel("MICROWAVE THERMAL ABLATION — HARDWARE PROTOTYPE")
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #1E293B;")

        # Hardware Data Reception Indicator
        self.badge_hw_status = QLabel("🟢 HW DATA RX: ACTIVE")
        self.badge_hw_status.setStyleSheet("font-weight: bold; background-color: #D1FAE5; color: #065F46; border: 1px solid #A7F3D0; border-radius: 4px; padding: 4px 10px; font-size: 11px;")

        btn_settings = QPushButton("⚙ SETTINGS")
        btn_settings.clicked.connect(self.show_settings_dialog)

        self.badge_state = QLabel("STANDBY")
        self.badge_state.setFixedSize(140, 28)
        self.badge_state.setAlignment(Qt.AlignCenter)
        self.badge_state.setStyleSheet("font-weight: bold; background-color: #E2E8F0; border-radius: 4px; font-size: 13px; color: #475569;")

        header.addWidget(lbl_title)
        header.addStretch()
        header.addWidget(self.badge_hw_status)
        header.addSpacing(8)
        header.addWidget(btn_settings)
        header.addSpacing(8)
        header.addWidget(self.badge_state)
        main_layout.addLayout(header)
        
        # ── Main Split Layout ───────────────────────────────────────────────────
        split_layout = QHBoxLayout()
        
        # LEFT CONFIG PANEL
        left_content = QWidget()
        left_layout = QVBoxLayout(left_content)
        left_layout.setContentsMargins(0, 0, 4, 0)

        # 1. Hardware Link Control
        grp_link = QGroupBox("HARDWARE CONNECTION LINK")
        l_link = QVBoxLayout(grp_link)
        self.btn_toggle_link = QPushButton("Disconnect Serial Link (Simulate Data Loss)")
        self.btn_toggle_link.setStyleSheet("background-color: #FFF7ED; color: #9A3412; border: 1px solid #FED7AA;")
        self.btn_toggle_link.clicked.connect(self.toggle_hardware_connection)
        l_link.addWidget(self.btn_toggle_link)
        left_layout.addWidget(grp_link)

        # 1b. Arduino + NTC Thermistor Link (REAL temperature, everything else stays simulated)
        grp_arduino = QGroupBox("ARDUINO NTC THERMISTOR LINK (REAL TEMPERATURE)")
        l_ard = QGridLayout(grp_arduino)

        l_ard.addWidget(QLabel("Serial Port:"), 0, 0)
        self.input_arduino_port = QLineEdit("/dev/ttyACM0")
        l_ard.addWidget(self.input_arduino_port, 0, 1)

        l_ard.addWidget(QLabel("Baud Rate:"), 1, 0)
        self.combo_arduino_baud = QComboBox()
        self.combo_arduino_baud.addItems(["9600", "19200", "38400", "57600", "115200"])
        l_ard.addWidget(self.combo_arduino_baud, 1, 1)

        self.btn_arduino_connect = QPushButton("Connect Arduino")
        self.btn_arduino_connect.setStyleSheet("background-color: #EFF6FF; color: #1D4ED8; border: 1px solid #BFDBFE;")
        self.btn_arduino_connect.clicked.connect(self.toggle_arduino_connection)
        l_ard.addWidget(self.btn_arduino_connect, 2, 0, 1, 2)

        self.lbl_arduino_status = QLabel("Not connected — showing simulated temperature.")
        self.lbl_arduino_status.setWordWrap(True)
        self.lbl_arduino_status.setStyleSheet("color:#64748B; font-size:10.5px;")
        l_ard.addWidget(self.lbl_arduino_status, 3, 0, 1, 2)

        if not PYSERIAL_AVAILABLE:
            note = QLabel("pyserial not installed — run: pip install pyserial")
            note.setStyleSheet("color:#D97706; font-size:10.5px;")
            note.setWordWrap(True)
            l_ard.addWidget(note, 4, 0, 1, 2)

        left_layout.addWidget(grp_arduino)

        # 2. Exposure Parameters
        grp_prm = QGroupBox("EXPOSURE PARAMETERS")
        l_prm = QGridLayout(grp_prm)
        self.lbl_power_setpoint = QLabel("Power: 60 W")
        self.lbl_power_setpoint.setFont(QFont("Segoe UI", 11, QFont.Bold))
        btn_pd = QPushButton("-20 W"); btn_pd.clicked.connect(lambda: self.adjust_power(-20))
        btn_pu = QPushButton("+20 W"); btn_pu.clicked.connect(lambda: self.adjust_power(20))
        
        self.lbl_time_setpoint = QLabel("Time: 0:00")
        self.lbl_time_setpoint.setFont(QFont("Segoe UI", 11, QFont.Bold))
        btn_td = QPushButton("-10s"); btn_td.clicked.connect(lambda: self.adjust_time(-10))
        btn_tu = QPushButton("+10s"); btn_tu.clicked.connect(lambda: self.adjust_time(10))
        
        self.btn_track_mode = QPushButton("TRACK MODE [OFF]")
        self.btn_track_mode.clicked.connect(self.toggle_track_mode)
        
        l_prm.addWidget(self.lbl_power_setpoint, 0, 0); l_prm.addWidget(btn_pd, 0, 1); l_prm.addWidget(btn_pu, 0, 2)
        l_prm.addWidget(self.lbl_time_setpoint, 1, 0); l_prm.addWidget(btn_td, 1, 1); l_prm.addWidget(btn_tu, 1, 2)
        l_prm.addWidget(self.btn_track_mode, 2, 0, 1, 3)
        left_layout.addWidget(grp_prm)
        
        # 3. Master Emission Button
        self.btn_emission_master = QPushButton("START MICROWAVE EMISSION")
        self.btn_emission_master.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.btn_emission_master.setMinimumHeight(50)
        self.btn_emission_master.clicked.connect(self.handle_emission_master_press)
        left_layout.addWidget(self.btn_emission_master)
        
        # 4. Hardware Safety Interlocks (Simulating physical digital input switches)
        grp_sensors = QGroupBox("HARDWARE SAFETY INTERLOCKS (PIN SIMULATION)")
        l_sen = QVBoxLayout(grp_sensors)
        self.chk_applicator = QCheckBox("Applicator Cartridge Mated (PIN 1)")
        self.chk_applicator.setChecked(False)
        self.chk_applicator.stateChanged.connect(self.on_interlock_toggled)
        
        self.chk_pump_cover = QCheckBox("Pump Housing Cover Closed (PIN 2)")
        self.chk_pump_cover.setChecked(True)
        self.chk_pump_cover.stateChanged.connect(self.on_interlock_toggled)
        
        self.btn_pump = QPushButton("Engage Cooling Pump (CMD: PUMP_ON)")
        self.btn_pump.clicked.connect(self.toggle_pump)
        
        l_sen.addWidget(self.chk_applicator)
        l_sen.addWidget(self.chk_pump_cover)
        l_sen.addWidget(self.btn_pump)
        left_layout.addWidget(grp_sensors)
        left_layout.addStretch()
        split_layout.addWidget(left_content, 2)
        
        # RIGHT MONITORING PANEL
        right_content = QWidget()
        right_layout = QVBoxLayout(right_content)
        right_layout.setContentsMargins(4, 0, 0, 0)

        # 1. Live Telemetry Readout
        grp_telemetry = QGroupBox("LIVE EMISSION MONITORING (HARDWARE TELEMETRY)")
        telemetry_grid = QGridLayout(grp_telemetry)
        
        lbl_t1 = QLabel("TIME REMAINING"); lbl_t1.setStyleSheet("color: #64748B; font-size: 10px; font-weight: bold;")
        self.lbl_time_display = QLabel("0:00"); self.lbl_time_display.setFont(QFont("Consolas", 26, QFont.Bold))
        
        lbl_t2 = QLabel("NET OUTPUT POWER"); lbl_t2.setStyleSheet("color: #64748B; font-size: 10px; font-weight: bold;")
        self.lbl_power_display = QLabel("0.0 W"); self.lbl_power_display.setFont(QFont("Consolas", 26, QFont.Bold)); self.lbl_power_display.setStyleSheet("color: #0891B2;") 
        
        lbl_t3 = QLabel("TEMPERATURE"); lbl_t3.setStyleSheet("color: #64748B; font-size: 10px; font-weight: bold;")
        self.lbl_temp_display = QLabel("23.1 °C"); self.lbl_temp_display.setFont(QFont("Consolas", 26, QFont.Bold)); self.lbl_temp_display.setStyleSheet("color: #D97706;") 
        
        telemetry_grid.addWidget(lbl_t1, 0, 0); telemetry_grid.addWidget(self.lbl_time_display, 1, 0)
        telemetry_grid.addWidget(lbl_t2, 0, 1); telemetry_grid.addWidget(self.lbl_power_display, 1, 1)
        telemetry_grid.addWidget(lbl_t3, 0, 2); telemetry_grid.addWidget(self.lbl_temp_display, 1, 2)
        
        self.progress_ablation = QProgressBar()
        self.progress_ablation.setValue(0)
        telemetry_grid.addWidget(self.progress_ablation, 2, 0, 1, 3)
        right_layout.addWidget(grp_telemetry)
        
        # 2. Waveforms
        grp_graph = QGroupBox("REAL-TIME TREATMENT WAVEFORMS (Teal: Power | Amber: Temp)")
        l_graph = QVBoxLayout(grp_graph)
        self.waveforms = LiveWaveformWidget()
        l_graph.addWidget(self.waveforms)
        right_layout.addWidget(grp_graph)

        # 3. Hardware Stress Evaluation Matrix (Fault injection testing)
        grp_faults = QGroupBox("HARDWARE STRESS EVALUATION MATRIX (FAULT TESTING)")
        l_flt = QHBoxLayout(grp_faults)
        
        btn_f_temp = QPushButton("Simulate High Temp Trip"); btn_f_temp.setStyleSheet("background-color: #EF4444; color: white;")
        btn_f_temp.clicked.connect(lambda: self.inject_fault("high_temp"))
        
        btn_f_refl = QPushButton("Simulate Reflected Power Trip"); btn_f_refl.setStyleSheet("background-color: #7C3AED; color: white;")
        btn_f_refl.clicked.connect(lambda: self.inject_fault("reflected_power"))
        
        btn_f_loss = QPushButton("Simulate Data RX Timeout"); btn_f_loss.setStyleSheet("background-color: #D97706; color: white;")
        btn_f_loss.clicked.connect(lambda: self.inject_fault("data_loss"))

        l_flt.addWidget(btn_f_temp)
        l_flt.addWidget(btn_f_refl)
        l_flt.addWidget(btn_f_loss)
        right_layout.addWidget(grp_faults)
        
        split_layout.addWidget(right_content, 3)
        main_layout.addLayout(split_layout)
        
        # ── Bottom Console Log Bar ──────────────────────────────────────────────
        cons = QFrame()
        cons.setStyleSheet("background-color: #F1F5F9; border: 1px solid #E2E8F0; border-radius: 4px;")
        lc = QHBoxLayout(cons)
        lc.setContentsMargins(8, 6, 8, 6)
        self.lbl_c_badge = QLabel(" STATUS ")
        self.lbl_c_badge.setStyleSheet("font-weight: bold; color: white; background-color: #0EA5E9; border-radius: 3px; padding: 3px 8px; font-size: 11px;")
        self.lbl_c_text = QLabel("System initialized. Hardware communication link established.")
        self.lbl_c_text.setStyleSheet("font-size: 12px; font-weight: bold; color: #1E293B;")
        lc.addWidget(self.lbl_c_badge)
        lc.addWidget(self.lbl_c_text, 1)
        main_layout.addWidget(cons)

    # ==============================================================================
    # 5. HARDWARE INTEGRATION & STATE MANAGEMENT
    # ==============================================================================
    def toggle_hardware_connection(self):
        if self.hw.is_connected:
            self.hw.disconnect_link()
            self.btn_toggle_link.setText("Reconnect Serial Link")
            self.btn_toggle_link.setStyleSheet("background-color: #F0FDF4; color: #166534; border: 1px solid #BBF7D0;")
            self.badge_hw_status.setText("🔴 HW DATA RX: DISCONNECTED")
            self.badge_hw_status.setStyleSheet("font-weight: bold; background-color: #FEE2E2; color: #991B1B; border: 1px solid #FECACA; border-radius: 4px; padding: 4px 10px; font-size: 11px;")
            self.update_console("WARN", "Hardware serial communication link disconnected.")
            if self.current_state == MTAState.ACTIVE:
                self.trigger_critical_safety_trip("Hardware Data Loss", "Telemetry data stream lost during active energy emission.")
        else:
            self.hw.connect_link()
            self.btn_toggle_link.setText("Disconnect Serial Link (Simulate Data Loss)")
            self.btn_toggle_link.setStyleSheet("background-color: #FFF7ED; color: #9A3412; border: 1px solid #FED7AA;")
            self.badge_hw_status.setText("🟢 HW DATA RX: ACTIVE")
            self.badge_hw_status.setStyleSheet("font-weight: bold; background-color: #D1FAE5; color: #065F46; border: 1px solid #A7F3D0; border-radius: 4px; padding: 4px 10px; font-size: 11px;")
            self.update_console("INFO", "Hardware serial communication link restored.")

    def toggle_arduino_connection(self):
        if not self.hw.use_real_temp:
            port = self.input_arduino_port.text().strip()
            baud = int(self.combo_arduino_baud.currentText())
            error = self.hw.connect_arduino_temp_sensor(port, baud)
            if error:
                self.lbl_arduino_status.setText(f"Connection failed: {error}")
                self.lbl_arduino_status.setStyleSheet("color:#DC2626; font-size:10.5px;")
                self.update_console("ERROR", f"Arduino thermistor link failed: {error}")
                return
            self.btn_arduino_connect.setText("Disconnect Arduino")
            self.input_arduino_port.setEnabled(False)
            self.combo_arduino_baud.setEnabled(False)
            self.lbl_arduino_status.setText("Connected — waiting for first reading...")
            self.lbl_arduino_status.setStyleSheet("color:#166534; font-size:10.5px;")
            self.update_console("INFO", f"Arduino thermistor link connected on {port} @ {baud} baud.")
        else:
            self.hw.disconnect_arduino_temp_sensor()
            self.btn_arduino_connect.setText("Connect Arduino")
            self.input_arduino_port.setEnabled(True)
            self.combo_arduino_baud.setEnabled(True)
            self.lbl_arduino_status.setText("Not connected — showing simulated temperature.")
            self.lbl_arduino_status.setStyleSheet("color:#64748B; font-size:10.5px;")
            self.update_console("WARN", "Arduino thermistor link disconnected. Reverting to simulated temperature.")

    @Slot()
    def poll_temperature_sensor(self):
        """Runs every 300ms independent of MTAState. Keeps the temperature
        readout live in STANDBY/READY too, not just during ACTIVE emission."""
        result = self.hw.poll_arduino_temperature()
        if result is None:
            # No fresh serial line for too long — real sensor data loss.
            self.lbl_arduino_status.setText("No data from Arduino — check the USB connection.")
            self.lbl_arduino_status.setStyleSheet("color:#DC2626; font-size:10.5px;")
            self.update_console("ERROR", "Arduino thermistor data timeout — no fresh reading received.")
            if self.current_state == MTAState.ACTIVE:
                self.trigger_critical_safety_trip("Hardware Data Loss", "Lost connection to the real thermistor sensor mid-ablation.")
            return
        if result is True:
            self.lbl_arduino_status.setText(
                f"Live — {self.hw.sim_temp:.1f} °C")
            self.lbl_arduino_status.setStyleSheet("color:#166534; font-size:10.5px;")
        if self.hw.use_real_temp and self.current_state != MTAState.ACTIVE:
            # Outside an active run, process_system_tick isn't updating the
            # display, so mirror the live real reading onto it here instead.
            self.lbl_temp_display.setText(f"{self.hw.sim_temp:.1f} °C")

    def on_interlock_toggled(self):
        # Update our mock hardware pin states based on GUI checkboxes
        self.hw.hw_applicator_mated = self.chk_applicator.isChecked()
        self.hw.hw_pump_cover_closed = self.chk_pump_cover.isChecked()
        self.evaluate_hardware_matrix()

    def toggle_pump(self):
        self.hw.hw_pump_running = not self.hw.hw_pump_running
        self.btn_pump.setText("Stop Cooling Pump (CMD: PUMP_OFF)" if self.hw.hw_pump_running else "Engage Cooling Pump (CMD: PUMP_ON)")
        self.hw.send_command("SET_PUMP", 1 if self.hw.hw_pump_running else 0)
        
        if not self.hw.hw_pump_running and self.current_state == MTAState.ACTIVE:
            self.trigger_critical_safety_trip("Pump Offline", "Coolant circulation dropped to zero during active emission.")
        else:
            self.evaluate_hardware_matrix()

    @Slot()
    def evaluate_hardware_matrix(self):
        app_connected = self.hw.hw_applicator_mated
        pump_cover = self.hw.hw_pump_cover_closed
        pump_on = self.hw.hw_pump_running
        
        if self.current_state == MTAState.ACTIVE:
            if not app_connected:
                return self.trigger_critical_safety_trip("Applicator Disconnected", "Transmission applicator severed mid-ablation.")
            if not pump_cover:
                return self.trigger_critical_safety_trip("Pump Cover Open", "Peristaltic housing unlatched mid-ablation.")

        if self.current_state in [MTAState.INITIALIZING, MTAState.CRITICAL_FAULT, MTAState.ABORTED, MTAState.COMPLETE]:
            return

        if app_connected and pump_cover and pump_on:
            self.set_system_state(MTAState.READY)
            self.update_console("INFO", "All hardware interlocks satisfied. System READY.")
        else:
            self.set_system_state(MTAState.STANDBY)
            if not app_connected: self.update_console("WARN", "Interlock Open: Connect applicator cartridge.")
            elif not pump_cover: self.update_console("WARN", "Interlock Open: Close peristaltic pump housing.")
            elif not pump_on: self.update_console("WARN", "Interlock Open: Engage cooling pump circulation.")

    def set_system_state(self, new_state: MTAState):
        self.current_state = new_state
        if new_state == MTAState.STANDBY:
            self.badge_state.setText("STANDBY"); self.badge_state.setStyleSheet("color: #475569; background-color: #E2E8F0; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False); self.btn_emission_master.setText("SYSTEM NOT READY"); self.btn_emission_master.setStyleSheet("background-color: #F8FAFC; color: #94A3B8; border: 1px solid #E2E8F0;")
        elif new_state == MTAState.READY:
            self.badge_state.setText("READY"); self.badge_state.setStyleSheet("color: #065F46; background-color: #D1FAE5; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(True); self.btn_emission_master.setText("START MICROWAVE EMISSION"); self.btn_emission_master.setStyleSheet("background-color: #10B981; color: #FFFFFF; border: 1px solid #059669;")
        elif new_state == MTAState.ACTIVE:
            self.badge_state.setText("ACTIVE (2.45 GHz)"); self.badge_state.setStyleSheet("color: #155E75; background-color: #CFFAFE; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(True); self.btn_emission_master.setText("TERMINATE EMISSION"); self.btn_emission_master.setStyleSheet("background-color: #EF4444; color: #FFFFFF; border: 1px solid #DC2626;")
        elif new_state == MTAState.COMPLETE:
            self.badge_state.setText("COMPLETE"); self.badge_state.setStyleSheet("color: #FFFFFF; background-color: #10B981; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)
        elif new_state == MTAState.ABORTED:
            self.badge_state.setText("ABORTED"); self.badge_state.setStyleSheet("color: #9A3412; background-color: #FFEDD5; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)
        elif new_state == MTAState.CRITICAL_FAULT:
            self.badge_state.setText("CRITICAL FAULT"); self.badge_state.setStyleSheet("color: #991B1B; background-color: #FEE2E2; padding: 4px; border-radius:4px;")
            self.btn_emission_master.setEnabled(False)

    # ==============================================================================
    # 6. MASTER TIMING & TELEMETRY LOOP
    # ==============================================================================
    @Slot()
    def handle_emission_master_press(self):
        if self.current_state == MTAState.READY:
            if self.set_time_seconds <= 0:
                return self.trigger_modal_notification("Time Not Set", "Configure treatment time before starting.")
            
            if not self.hw.is_connected:
                return self.trigger_modal_notification("Hardware Offline", "Cannot initiate emission without active hardware link.")

            self.set_system_state(MTAState.ACTIVE)
            self.waveforms.reset_chart()
            self.update_console("INFO", "Microwave active. Command sent to generator: EMISSION_START.")
            self.hw.send_command("EMISSION_START", self.set_power)
            
            self.live_power = 0.0
            self.live_temp = 23.1
            self._thermal_warning_active = False
            self.master_timer.start()

        elif self.current_state == MTAState.ACTIVE:
            self.master_timer.stop()
            self.hw.send_command("EMISSION_STOP", 0)
            self.set_system_state(MTAState.ABORTED)
            self.trigger_modal_notification("Ablation Aborted", "Energy delivery terminated by operator command.")

    @Slot()
    def process_system_tick(self):
        if self.current_state != MTAState.ACTIVE: return

        self.ms_remaining -= 100
        elapsed_seconds = self.set_time_seconds - (self.ms_remaining / 1000.0)
        completion_ratio = elapsed_seconds / max(1.0, float(self.set_time_seconds))

        # --- FETCH DATA FROM HARDWARE LAYER ---
        telemetry = self.hw.fetch_telemetry(self.set_power, True, completion_ratio)
        
        # Check for hardware communication timeout / packet loss
        if telemetry is None:
            return self.trigger_critical_safety_trip("Hardware Data Loss", "Lost connection to hardware telemetry sensors mid-ablation.")

        # Update UI with hardware metrics
        self.live_power = telemetry["power"]
        self.live_temp = telemetry["temp"]
        
        self.lbl_power_display.setText(f"{self.live_power:.1f} W")
        self.lbl_temp_display.setText(f"{self.live_temp:.1f} °C")
        self.waveforms.push_metrics(self.live_power, self.live_temp)

        self.progress_ablation.setValue(int(completion_ratio * 100))
        rem_min = int(self.ms_remaining // 60000)
        rem_sec = int((self.ms_remaining % 60000) // 1000)
        self.lbl_time_display.setText(f"{rem_min}:{rem_sec:02d}")

        # Safety Monitoring Thermal Bound Trips
        if self.live_temp >= 52.0:
            return self.trigger_critical_safety_trip("Thermal Overrun Fault", f"Temperature reached {self.live_temp:.1f}°C (Limit: 52°C).")
        elif self.live_temp >= 48.0 and not self._thermal_warning_active:
            self._thermal_warning_active = True
            self.lbl_temp_display.setStyleSheet("color: #EF4444;")
            self.trigger_modal_notification("Thermal Warning", "Temperature crossed 48°C. Automatic shutoff at 52°C.")
        elif self.live_temp < 48.0:
            self._thermal_warning_active = False
            self.lbl_temp_display.setStyleSheet("color: #D97706;")

        # Completion Check
        if self.ms_remaining <= 0:
            self.ms_remaining = 0
            self.master_timer.stop()
            self.hw.send_command("EMISSION_STOP", 0)
            self.lbl_time_display.setText("0:00")
            self.progress_ablation.setValue(100)
            self.set_system_state(MTAState.COMPLETE)
            self.update_console("SUCCESS", "Programmed ablation cycle completed successfully.")
            self.trigger_modal_notification("Ablation Complete", "The treatment cycle finished successfully.", is_success=True)

    def trigger_critical_safety_trip(self, title, detail):
        self.master_timer.stop()
        self.hw.send_command("EMISSION_EMERGENCY_STOP", 0)
        self.set_system_state(MTAState.CRITICAL_FAULT)
        self.update_console("ERROR", detail)
        self.trigger_modal_notification(title, detail)

    def trigger_modal_notification(self, title, text, is_success=False):
        color = "#10B981" if is_success else "#EF4444" if "Fault" in title or "Loss" in title else "#D97706"
        dlg = AlertPopup(title, text, color, self)
        dlg.exec()

        if self.current_state in [MTAState.COMPLETE, MTAState.ABORTED, MTAState.CRITICAL_FAULT]:
            self.live_power = 0.0; self.live_temp = 23.1
            self.lbl_power_display.setText("0.0 W"); self.lbl_temp_display.setText("23.1 °C")
            self.progress_ablation.setValue(0)
            self.lbl_time_display.setText(f"{self.set_time_seconds // 60}:{self.set_time_seconds % 60:02d}")
            self.ms_remaining = self.set_time_seconds * 1000
            self.waveforms.reset_chart()
            self.set_system_state(MTAState.STANDBY)
            self.evaluate_hardware_matrix()

    # ==============================================================================
    # 7. UTILITIES & SETTINGS
    # ==============================================================================
    def adjust_power(self, delta):
        if self.current_state == MTAState.ACTIVE or self.track_mode: return
        self.set_power = max(60, min(140, self.set_power + delta))
        self.lbl_power_setpoint.setText(f"Power: {self.set_power} W")

    def adjust_time(self, delta):
        if self.current_state == MTAState.ACTIVE: return
        self.set_time_seconds = max(0, min(360, self.set_time_seconds + delta))
        self.ms_remaining = self.set_time_seconds * 1000
        self.lbl_time_setpoint.setText(f"Time: {self.set_time_seconds//60}:{self.set_time_seconds%60:02d}")
        self.lbl_time_display.setText(f"{self.set_time_seconds//60}:{self.set_time_seconds%60:02d}")

    def toggle_track_mode(self):
        if self.current_state == MTAState.ACTIVE: return
        self.track_mode = not self.track_mode
        if self.track_mode:
            self.btn_track_mode.setText("TRACK MODE [ON]")
            self.set_power = 100; self.set_time_seconds = 30
            self.lbl_power_setpoint.setText("Power: 100 W"); self.lbl_time_setpoint.setText("Time: 0:30")
            self.ms_remaining = 30000; self.lbl_time_display.setText("0:30")
        else:
            self.btn_track_mode.setText("TRACK MODE [OFF]")
            self.adjust_power(0); self.adjust_time(0)

    def update_console(self, level, msg):
        colors_map = {"INFO": "#0EA5E9", "WARN": "#D97706", "ERROR": "#EF4444", "SUCCESS": "#059669"}
        self.lbl_c_badge.setText(f" {level} ")
        self.lbl_c_badge.setStyleSheet(f"font-weight: bold; color: white; background-color: {colors_map.get(level, '#475569')}; border-radius: 3px; padding: 3px 8px; font-size: 11px;")
        self.lbl_c_text.setText(msg)

    def inject_fault(self, fault_type):
        """Simulates immediate hardware faults for UI testing."""
        if fault_type == "high_temp":
            self.hw.sim_temp = 53.5
            self.lbl_temp_display.setText(f"{self.hw.sim_temp:.1f} °C")
            self.trigger_critical_safety_trip("Thermal Overrun Fault", "Simulated hardware trip: Temperature exceeded 52.0°C limit.")
        elif fault_type == "reflected_power":
            self.trigger_critical_safety_trip("Reflected Power Overload", "Simulated hardware trip: Reflected power > 10% of forward power.")
        elif fault_type == "data_loss":
            self.hw.is_receiving_data = False # Forces fetch_telemetry() to return None on next tick
            self.badge_hw_status.setText("🔴 HW DATA RX: DISCONNECTED")
            self.badge_hw_status.setStyleSheet("font-weight: bold; background-color: #FEE2E2; color: #991B1B; border: 1px solid #FECACA; border-radius: 4px; padding: 4px 10px; font-size: 11px;")

    def show_settings_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Prototype Settings")
        dlg.setFixedSize(360, 220)
        dlg.setStyleSheet("QDialog { background-color: #F8FAFC; }")
        layout = QVBoxLayout(dlg)
        
        lbl_pwr = QLabel(f"Default Power: {self.app_settings['default_power']} W")
        btn_pd = QPushButton("-20 W"); btn_pu = QPushButton("+20 W")
        def set_def_pwr(d):
            self.app_settings["default_power"] = max(60, min(140, self.app_settings["default_power"] + d))
            lbl_pwr.setText(f"Default Power: {self.app_settings['default_power']} W")
        btn_pd.clicked.connect(lambda: set_def_pwr(-20)); btn_pu.clicked.connect(lambda: set_def_pwr(20))
        
        row1 = QHBoxLayout(); row1.addWidget(lbl_pwr); row1.addWidget(btn_pd); row1.addWidget(btn_pu)
        layout.addLayout(row1)
        
        btn_apply = QPushButton("Apply Defaults to Current Session")
        btn_apply.setStyleSheet("background-color: #0284C7; color: white;")
        def apply_defs():
            if self.current_state != MTAState.ACTIVE:
                self.set_power = self.app_settings["default_power"]
                self.lbl_power_setpoint.setText(f"Power: {self.set_power} W")
                self.update_console("INFO", "Default parameters applied.")
            dlg.accept()
        btn_apply.clicked.connect(apply_defs)
        
        layout.addStretch()
        layout.addWidget(btn_apply)
        dlg.exec()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    window = MTAProrotypeController()
    window.show()
    sys.exit(app.exec())