import sys
import time

try:
    import serial
except ImportError:
    serial = None

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QGridLayout

HEARTBEAT_INTERVAL_MS = 100
WATCHDOG_TIMEOUT_MS = 300
UART_PORT = "/dev/serial0"
UART_BAUDRATE = 115200
UART_TIMEOUT_S = 0.01


class MinimalWatchdogGUI(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MTA Watchdog - Minimal Test")
        self.resize(1000, 560)

        self.rpi_running = True
        self.heartbeat_counter = 0
        self.last_heartbeat_time = time.monotonic()
        self.watchdog_fault = False
        self.serial_port = None

        self.setup_uart()
        self.setup_ui()
        self.setup_timers()

        self.log("SYSTEM", "Minimal watchdog GUI started.")
        if self.serial_port and self.serial_port.is_open:
            self.set_uart_status(True)
            self.log("UART", f"Connected: {UART_PORT} @ {UART_BAUDRATE}")
        else:
            self.set_uart_status(False)
            self.log("UART", f"Could not open {UART_PORT}")

    def setup_uart(self):
        if serial is None:
            return
        try:
            self.serial_port = serial.Serial(
                port=UART_PORT,
                baudrate=UART_BAUDRATE,
                timeout=UART_TIMEOUT_S,
                write_timeout=UART_TIMEOUT_S,
            )
        except (serial.SerialException, OSError):
            self.serial_port = None

    def closeEvent(self, event):
        if self.serial_port and self.serial_port.is_open:
            self.serial_port.close()
        event.accept()

    def setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("MTA WATCHDOG")
        title.setFont(QFont("Arial", 22, QFont.Bold))
        self.overall_status = QLabel("NORMAL")
        self.overall_status.setAlignment(Qt.AlignCenter)
        self.overall_status.setMinimumWidth(180)
        header.addWidget(title)
        header.addStretch()
        header.addWidget(self.overall_status)
        root.addLayout(header)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)

        self.uart_value = self.value_label("NOT CONNECTED")
        self.heartbeat_value = self.value_label("HB #0")
        self.counter_value = self.value_label("0")
        self.watchdog_value = self.value_label("WAITING")

        rows = [
            ("UART", self.uart_value),
            ("Last Heartbeat", self.heartbeat_value),
            ("Heartbeat Count", self.counter_value),
            ("Heartbeat Period", self.value_label("100 ms")),
            ("Watchdog Timeout", self.value_label("300 ms")),
            ("Local Watchdog", self.watchdog_value),
        ]
        for row, (name, value) in enumerate(rows):
            n = QLabel(name)
            n.setFont(QFont("Arial", 14, QFont.Bold))
            grid.addWidget(n, row, 0)
            grid.addWidget(value, row, 1)
        root.addLayout(grid)

        self.message_box = QLabel("Waiting for heartbeat...")
        self.message_box.setAlignment(Qt.AlignCenter)
        self.message_box.setMinimumHeight(65)
        self.message_box.setFont(QFont("Arial", 17, QFont.Bold))
        root.addWidget(self.message_box)

        controls = QHBoxLayout()
        self.failure_button = QPushButton("STOP HEARTBEAT")
        self.restore_button = QPushButton("RESTORE HEARTBEAT")
        self.reset_button = QPushButton("SEND RESET")
        self.exit_button = QPushButton("EXIT")

        for b in (self.failure_button, self.restore_button, self.reset_button, self.exit_button):
            b.setMinimumHeight(48)
            b.setFont(QFont("Arial", 12, QFont.Bold))

        self.failure_button.clicked.connect(self.simulate_failure)
        self.restore_button.clicked.connect(self.restore_heartbeat)
        self.reset_button.clicked.connect(self.send_reset)
        self.exit_button.clicked.connect(self.close)

        controls.addWidget(self.failure_button)
        controls.addWidget(self.restore_button)
        controls.addWidget(self.reset_button)
        controls.addWidget(self.exit_button)
        root.addLayout(controls)

        self.log_label = QLabel("Ready.")
        self.log_label.setWordWrap(True)
        self.log_label.setMinimumHeight(40)
        self.log_label.setFont(QFont("Arial", 10))
        root.addWidget(self.log_label)

        note = QLabel(
            "Actual STM32 state is checked in STM32CubeIDE: "
            "systemState and heartbeatSeen."
        )
        note.setAlignment(Qt.AlignCenter)
        note.setFont(QFont("Arial", 9))
        root.addWidget(note)

        self.setStyleSheet("""
            QWidget { background:#101820; color:white; }
            QLabel { color:white; }
            QPushButton {
                background:#263746; color:white;
                border:1px solid #607080; border-radius:6px; padding:5px;
            }
            QPushButton:pressed { background:#40576b; }
        """)
        self.set_normal_style()

    def value_label(self, text):
        x = QLabel(text)
        x.setFont(QFont("Arial", 16, QFont.Bold))
        return x

    def setup_timers(self):
        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(self.send_heartbeat)
        self.heartbeat_timer.start(HEARTBEAT_INTERVAL_MS)

        self.watchdog_timer = QTimer(self)
        self.watchdog_timer.timeout.connect(self.check_watchdog)
        self.watchdog_timer.start(20)

    def send_heartbeat(self):
        if not self.rpi_running:
            return

        self.heartbeat_counter += 1
        message = f"HB #{self.heartbeat_counter}"
        uart_sent = False

        if self.serial_port and self.serial_port.is_open:
            try:
                self.serial_port.write((message + "\n").encode("ascii"))
                uart_sent = True
            except (serial.SerialException, OSError):
                uart_sent = False

        self.heartbeat_value.setText(message)
        self.counter_value.setText(str(self.heartbeat_counter))

        if uart_sent:
            self.last_heartbeat_time = time.monotonic()
            self.message_box.setText(f"{message}  →  UART  →  STM32")
            self.log("HEARTBEAT", f"{message} sent")
            self.set_uart_status(True)
            self.watchdog_value.setText("HEALTHY")
            self.set_normal_style()
        else:
            self.message_box.setText(f"{message}  →  UART ERROR")
            self.log("UART", f"{message} not sent")
            self.set_uart_status(False)

    def check_watchdog(self):
        if self.rpi_running:
            self.watchdog_value.setText("HEALTHY")
            return

        elapsed_ms = int((time.monotonic() - self.last_heartbeat_time) * 1000)

        if elapsed_ms < WATCHDOG_TIMEOUT_MS:
            self.watchdog_value.setText(f"WAITING ({elapsed_ms} ms)")
            self.overall_status.setText("WAITING")
        elif not self.watchdog_fault:
            self.watchdog_fault = True
            self.watchdog_value.setText("FAULT")
            self.overall_status.setText("FAULT")
            self.message_box.setText("WATCHDOG TIMEOUT - HEARTBEAT LOST")
            self.log("WATCHDOG", "300 ms timeout reached")
            self.set_fault_style()

    def simulate_failure(self):
        if not self.rpi_running:
            return
        self.rpi_running = False
        self.watchdog_fault = False
        self.last_heartbeat_time = time.monotonic()
        self.message_box.setText("HEARTBEAT TRANSMISSION STOPPED")
        self.watchdog_value.setText("WAITING")
        self.overall_status.setText("TEST")
        self.log("TEST", "Heartbeat transmission stopped")

    def restore_heartbeat(self):
        self.rpi_running = True
        self.watchdog_fault = False
        self.last_heartbeat_time = time.monotonic()
        self.watchdog_value.setText("HEALTHY")
        self.overall_status.setText("NORMAL")
        self.message_box.setText("Heartbeat transmission restored")
        self.set_normal_style()
        self.log("TEST", "Heartbeat transmission restored")

    def send_reset(self):
        if not self.serial_port or not self.serial_port.is_open:
            self.log("RESET", "Cannot send RESET: UART unavailable")
            return
        try:
            self.serial_port.write(b"RESET\n")
            self.log("RESET", "RESET command sent to STM32")
        except (serial.SerialException, OSError):
            self.log("RESET", "RESET transmission failed")

    def set_uart_status(self, connected):
        self.uart_value.setText(
            f"CONNECTED @ {UART_BAUDRATE}" if connected else "NOT CONNECTED"
        )

    def set_normal_style(self):
        self.overall_status.setStyleSheet(
            "background:#1b5e20; color:white; padding:8px; border-radius:6px;"
        )
        self.watchdog_value.setStyleSheet("color:#66bb6a;")
        self.message_box.setStyleSheet(
            "background:#17351d; padding:12px; border-radius:6px;"
        )

    def set_fault_style(self):
        self.overall_status.setStyleSheet(
            "background:#b71c1c; color:white; padding:8px; border-radius:6px;"
        )
        self.watchdog_value.setStyleSheet("color:#ff5252;")
        self.message_box.setStyleSheet(
            "background:#4a1616; padding:12px; border-radius:6px;"
        )

    def log(self, category, message):
        self.log_label.setText(f"[{category}] {message}")


def main():
    app = QApplication(sys.argv)
    window = MinimalWatchdogGUI()

    screen = app.primaryScreen()
    if screen:
        geometry = screen.availableGeometry()
        if geometry.width() <= 1024 or geometry.height() <= 600:
            window.setGeometry(0, 0, geometry.width(), geometry.height())

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
