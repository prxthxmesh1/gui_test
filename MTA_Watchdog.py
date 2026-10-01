import sys, time, re
try:
    import serial
except ImportError:
    serial = None

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QGridLayout

HEARTBEAT_INTERVAL_MS = 100
WATCHDOG_TIMEOUT_MS = 300
ACK_TIMEOUT_MS = 450
UART_PORT = "/dev/serial0"
UART_BAUDRATE = 115200
UART_TIMEOUT_S = 0.01


class MinimalWatchdogGUI(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MTA Watchdog - UART Test")
        self.resize(1000, 560)

        self.rpi_running = True
        self.heartbeat_counter = 0
        self.last_ack_time = 0.0
        self.stm32_state = "WAITING"
        self.serial_port = None

        self.setup_uart()
        self.setup_ui()
        self.setup_timers()

        self.log("SYSTEM", "Real UART watchdog test started.")
        if self.serial_port and self.serial_port.is_open:
            self.set_uart_status("CONNECTED")
            self.log("UART", f"{UART_PORT} @ {UART_BAUDRATE}")
        else:
            self.set_uart_status("ERROR")
            self.log("UART", f"Cannot open {UART_PORT}")

    def setup_uart(self):
        if serial is None:
            return
        try:
            self.serial_port = serial.Serial(
                UART_PORT, UART_BAUDRATE,
                timeout=0, write_timeout=UART_TIMEOUT_S
            )
            self.serial_port.reset_input_buffer()
            self.serial_port.reset_output_buffer()
        except (serial.SerialException, OSError):
            self.serial_port = None

    def closeEvent(self, event):
        if self.serial_port and self.serial_port.is_open:
            self.serial_port.close()
        event.accept()

    def value_label(self, text):
        x = QLabel(text)
        x.setFont(QFont("Arial", 16, QFont.Bold))
        return x

    def setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(7)

        header = QHBoxLayout()
        title = QLabel("MTA WATCHDOG")
        title.setFont(QFont("Arial", 22, QFont.Bold))
        self.overall_status = QLabel("WAITING")
        self.overall_status.setAlignment(Qt.AlignCenter)
        self.overall_status.setMinimumWidth(190)
        header.addWidget(title)
        header.addStretch()
        header.addWidget(self.overall_status)
        root.addLayout(header)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)

        self.uart_value = self.value_label("NOT CONNECTED")
        self.tx_value = self.value_label("NONE")
        self.ack_value = self.value_label("NONE")
        self.stm32_value = self.value_label("WAITING")
        self.link_value = self.value_label("WAITING")
        self.counter_value = self.value_label("0")

        rows = [
            ("UART", self.uart_value),
            ("RPi TX", self.tx_value),
            ("STM32 ACK", self.ack_value),
            ("STM32 STATE", self.stm32_value),
            ("LINK", self.link_value),
            ("HB COUNT", self.counter_value),
        ]
        for row, (name, value) in enumerate(rows):
            n = QLabel(name)
            n.setFont(QFont("Arial", 14, QFont.Bold))
            grid.addWidget(n, row, 0)
            grid.addWidget(value, row, 1)
        root.addLayout(grid)

        self.message_box = QLabel("Waiting for STM32 ACK...")
        self.message_box.setAlignment(Qt.AlignCenter)
        self.message_box.setMinimumHeight(65)
        self.message_box.setFont(QFont("Arial", 16, QFont.Bold))
        root.addWidget(self.message_box)

        controls = QHBoxLayout()
        self.failure_button = QPushButton("STOP HEARTBEAT")
        self.restore_button = QPushButton("RESTORE HEARTBEAT")
        self.reset_button = QPushButton("SEND RESET")
        self.exit_button = QPushButton("EXIT")

        for b in (self.failure_button, self.restore_button,
                  self.reset_button, self.exit_button):
            b.setMinimumHeight(48)
            b.setFont(QFont("Arial", 12, QFont.Bold))

        self.failure_button.clicked.connect(self.simulate_failure)
        self.restore_button.clicked.connect(self.restore_heartbeat)
        self.reset_button.clicked.connect(self.send_reset)
        self.exit_button.clicked.connect(self.close)

        for b in (self.failure_button, self.restore_button,
                  self.reset_button, self.exit_button):
            controls.addWidget(b)
        root.addLayout(controls)

        self.log_label = QLabel("Ready.")
        self.log_label.setWordWrap(True)
        self.log_label.setMinimumHeight(40)
        self.log_label.setFont(QFont("Arial", 10))
        root.addWidget(self.log_label)

        note = QLabel("TX = RPi attempt | ACK = STM32 received and processed")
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

    def setup_timers(self):
        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(self.send_heartbeat)
        self.heartbeat_timer.start(HEARTBEAT_INTERVAL_MS)

        self.rx_timer = QTimer(self)
        self.rx_timer.timeout.connect(self.read_uart)
        self.rx_timer.start(10)

        self.monitor_timer = QTimer(self)
        self.monitor_timer.timeout.connect(self.check_link)
        self.monitor_timer.start(20)

    def send_heartbeat(self):
        if not self.rpi_running:
            return

        self.heartbeat_counter += 1
        message = f"HB #{self.heartbeat_counter}"
        self.tx_value.setText(message)
        self.counter_value.setText(str(self.heartbeat_counter))

        if not self.serial_port or not self.serial_port.is_open:
            self.link_value.setText("UART ERROR")
            self.message_box.setText(f"{message} - UART unavailable")
            self.set_fault_style()
            return

        try:
            self.serial_port.write((message + "\n").encode("ascii"))
            self.message_box.setText(f"TX: {message}  →  STM32")
        except (serial.SerialException, OSError) as exc:
            self.log("UART", f"TX error: {exc}")
            self.set_fault_style()

    def read_uart(self):
        if not self.serial_port or not self.serial_port.is_open:
            return
        try:
            while self.serial_port.in_waiting:
                raw = self.serial_port.readline()
                if not raw:
                    break
                line = raw.decode("ascii", errors="ignore").strip()
                if line:
                    self.process_stm32_message(line)
        except (serial.SerialException, OSError) as exc:
            self.log("UART", f"RX error: {exc}")
            self.set_uart_status("ERROR")

    def process_stm32_message(self, line):
        if line.startswith("ACK HB #") or line.startswith("ACK RESET"):
            self.last_ack_time = time.monotonic()
            self.ack_value.setText(line)

            match = re.search(r"STATE=([A-Z_]+)", line)
            if match:
                self.stm32_state = match.group(1)
                self.stm32_value.setText(self.stm32_state)

            self.link_value.setText("OK")
            self.log("STM32", f"RX: {line}")

            if self.stm32_state == "FAULT":
                self.set_fault_style()
            elif self.stm32_state == "READY":
                self.set_normal_style()
        else:
            self.ack_value.setText(line)
            self.log("STM32", f"RX: {line}")

    def check_link(self):
        if not self.last_ack_time:
            self.link_value.setText("WAITING FOR ACK")
            return

        elapsed = int((time.monotonic() - self.last_ack_time) * 1000)

        if self.rpi_running:
            if elapsed > ACK_TIMEOUT_MS:
                self.link_value.setText(f"LOST ({elapsed} ms)")
                self.message_box.setText("NO STM32 ACK - CHECK UART/WIRING")
                self.set_fault_style()
            else:
                self.link_value.setText(f"OK ({elapsed} ms)")
        else:
            if elapsed >= WATCHDOG_TIMEOUT_MS:
                self.link_value.setText(f"HEARTBEAT STOPPED ({elapsed} ms)")
                self.message_box.setText("RPi HEARTBEAT STOPPED")

    def simulate_failure(self):
        self.rpi_running = False
        self.message_box.setText("HEARTBEAT TRANSMISSION STOPPED")
        self.log("TEST", "RPi heartbeat transmission stopped.")

    def restore_heartbeat(self):
        self.rpi_running = True
        self.message_box.setText("HEARTBEAT TRANSMISSION RESTORED")
        self.log("TEST", "RPi heartbeat transmission restored.")

    def send_reset(self):
        if not self.serial_port or not self.serial_port.is_open:
            self.log("RESET", "UART unavailable.")
            return
        try:
            self.serial_port.write(b"RESET\n")
            self.log("RESET", "RESET sent to STM32.")
        except (serial.SerialException, OSError) as exc:
            self.log("RESET", f"RESET failed: {exc}")

    def set_uart_status(self, status):
        self.uart_value.setText(status)

    def set_normal_style(self):
        self.overall_status.setText("LINK OK")
        self.overall_status.setStyleSheet(
            "background:#1b5e20; color:white; padding:8px; border-radius:6px;"
        )
        self.stm32_value.setStyleSheet("color:#66bb6a;")
        self.link_value.setStyleSheet("color:#66bb6a;")
        self.message_box.setStyleSheet(
            "background:#17351d; padding:10px; border-radius:6px;"
        )

    def set_fault_style(self):
        self.overall_status.setText("CHECK LINK / FAULT")
        self.overall_status.setStyleSheet(
            "background:#b71c1c; color:white; padding:8px; border-radius:6px;"
        )
        self.stm32_value.setStyleSheet("color:#ff5252;")
        self.link_value.setStyleSheet("color:#ff5252;")
        self.message_box.setStyleSheet(
            "background:#4a1616; padding:10px; border-radius:6px;"
        )

    def log(self, category, message):
        self.log_label.setText(f"[{category}] {message}")


def main():
    app = QApplication(sys.argv)
    window = MinimalWatchdogGUI()

    screen = app.primaryScreen()
    if screen:
        g = screen.availableGeometry()
        if g.width() <= 1024 or g.height() <= 600:
            window.setGeometry(0, 0, g.width(), g.height())

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
