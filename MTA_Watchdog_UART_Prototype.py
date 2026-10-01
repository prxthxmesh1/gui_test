import sys
import time
import math
from datetime import datetime

try:
    import serial
except ImportError:
    serial = None

from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QFrame,
    QGridLayout
)
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont


# ==========================================================
# WATCHDOG CONFIGURATION
# ==========================================================

HEARTBEAT_INTERVAL_MS = 100

# Prototype assumption:
# STM32 declares communication failure after 300 ms
WATCHDOG_TIMEOUT_MS = 300

# UART prototype configuration
# Raspberry Pi GPIO UART usually appears as /dev/serial0.
# Change this if you are using a USB-to-UART adapter (for example /dev/ttyUSB0).
UART_PORT = "/dev/serial0"
UART_BAUDRATE = 115200
UART_TIMEOUT_S = 0.01


# ==========================================================
# STATUS CARD
# ==========================================================

class StatusCard(QFrame):

    def __init__(self, title, value):
        super().__init__()

        self.setObjectName("statusCard")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("cardTitle")

        self.value_label = QLabel(value)
        self.value_label.setObjectName("cardValue")
        self.value_label.setProperty("state", "normal")

        layout.addWidget(self.title_label)
        layout.addStretch()
        layout.addWidget(self.value_label)

    def set_value(self, text):
        self.value_label.setText(text)

    def set_status(self, status):

        self.value_label.setProperty("state", status)

        self.value_label.style().unpolish(
            self.value_label
        )

        self.value_label.style().polish(
            self.value_label
        )


# ==========================================================
# MAIN GUI
# ==========================================================

class WatchdogPrototype(QWidget):

    def __init__(self):
        super().__init__()

        self.setWindowTitle(
            "MTA - Raspberry Pi UART Watchdog Prototype"
        )

        self.resize(1250, 800)

        # --------------------------------------------------
        # VARIABLES
        # --------------------------------------------------

        self.rpi_running = True

        self.heartbeat_counter = 0

        self.last_heartbeat_time = time.monotonic()

        self.watchdog_fault = False

        self.treatment_running = False

        # UART serial object. The GUI can still open if the UART port is
        # unavailable; the event log will show the connection error.
        self.serial_port = None
        self.setup_uart()

        self.setup_ui()

        self.apply_style()

        self.setup_timers()

        self.add_log(
            "SYSTEM",
            "Watchdog prototype started."
        )

        self.add_log(
            "CONFIG",
            "RPi heartbeat configured for every 100 ms."
        )

        self.add_log(
            "CONFIG",
            "Watchdog timeout configured for 300 ms."
        )

        if self.serial_port is not None and self.serial_port.is_open:
            self.add_log(
                "UART",
                f"UART connected: {UART_PORT} @ {UART_BAUDRATE} baud."
            )
        else:
            self.add_log(
                "UART",
                f"UART not connected. Check {UART_PORT} and wiring."
            )

    # ======================================================
    # UART COMMUNICATION
    # ======================================================

    def setup_uart(self):
        """Open the Raspberry Pi UART port for heartbeat transmission."""

        if serial is None:
            self.serial_port = None
            return

        try:
            self.serial_port = serial.Serial(
                port=UART_PORT,
                baudrate=UART_BAUDRATE,
                timeout=UART_TIMEOUT_S,
                write_timeout=UART_TIMEOUT_S
            )
        except (serial.SerialException, OSError):
            self.serial_port = None

    def closeEvent(self, event):
        """Close UART cleanly when the GUI exits."""

        if self.serial_port is not None and self.serial_port.is_open:
            self.serial_port.close()

        event.accept()

    # ======================================================
    # USER INTERFACE
    # ======================================================

    def setup_ui(self):

        main_layout = QVBoxLayout(self)

        main_layout.setContentsMargins(
            25, 20, 25, 20
        )

        main_layout.setSpacing(16)

        # ==================================================
        # HEADER
        # ==================================================

        header = QFrame()
        header.setObjectName("header")

        header_layout = QHBoxLayout(header)

        header_layout.setContentsMargins(
            20, 16, 20, 16
        )

        title_layout = QVBoxLayout()

        title = QLabel(
            "MICROWAVE THERMAL ABLATION SYSTEM"
        )

        title.setObjectName("mainTitle")

        subtitle = QLabel(
            "Raspberry Pi → UART → STM32 Communication Watchdog Prototype"
        )

        subtitle.setObjectName("subtitle")

        title_layout.addWidget(title)
        title_layout.addWidget(subtitle)

        header_layout.addLayout(title_layout)

        header_layout.addStretch()

        self.main_status = QLabel(
            "● SYSTEM READY"
        )

        self.main_status.setObjectName(
            "healthyStatus"
        )

        header_layout.addWidget(
            self.main_status
        )

        main_layout.addWidget(header)

        # ==================================================
        # TOP STATUS CARDS
        # ==================================================

        status_layout = QGridLayout()

        status_layout.setSpacing(12)

        self.rpi_card = StatusCard(
            "RASPBERRY PI",
            "RUNNING"
        )

        self.tx_card = StatusCard(
            "RPi → STM32",
            "TRANSMITTING"
        )

        self.watchdog_card = StatusCard(
            "STM32 WATCHDOG",
            "HEALTHY"
        )

        self.system_card = StatusCard(
            "SYSTEM STATE",
            "READY"
        )

        status_layout.addWidget(
            self.rpi_card, 0, 0
        )

        status_layout.addWidget(
            self.tx_card, 0, 1
        )

        status_layout.addWidget(
            self.watchdog_card, 0, 2
        )

        status_layout.addWidget(
            self.system_card, 0, 3
        )

        main_layout.addLayout(status_layout)

        # ==================================================
        # CENTER AREA
        # ==================================================

        center_layout = QHBoxLayout()
        center_layout.setSpacing(16)

        # ==================================================
        # LEFT - RPI HEARTBEAT
        # ==================================================

        heartbeat_panel = QFrame()
        heartbeat_panel.setObjectName("panel")

        heartbeat_layout = QVBoxLayout(
            heartbeat_panel
        )

        heartbeat_layout.setContentsMargins(
            20, 18, 20, 18
        )

        heartbeat_title = QLabel(
            "1. RPi → STM32 HEARTBEAT"
        )

        heartbeat_title.setObjectName(
            "sectionTitle"
        )

        heartbeat_layout.addWidget(
            heartbeat_title
        )

        description = QLabel(
            "Raspberry Pi sends a heartbeat message to STM32 "
            "over UART every 100 ms."
        )

        description.setWordWrap(True)
        description.setObjectName("description")

        heartbeat_layout.addWidget(description)

        heartbeat_layout.addSpacing(10)

        heartbeat_grid = QGridLayout()

        heartbeat_grid.setVerticalSpacing(15)

        heartbeat_grid.addWidget(
            QLabel("Heartbeat Period:"), 0, 0
        )

        self.period_value = QLabel(
            f"{HEARTBEAT_INTERVAL_MS} ms"
        )

        self.period_value.setObjectName(
            "valueLabel"
        )

        heartbeat_grid.addWidget(
            self.period_value, 0, 1
        )

        heartbeat_grid.addWidget(
            QLabel("Current Message:"), 1, 0
        )

        self.message_value = QLabel(
            "HB #0"
        )

        self.message_value.setObjectName(
            "valueLabel"
        )

        heartbeat_grid.addWidget(
            self.message_value, 1, 1
        )

        heartbeat_grid.addWidget(
            QLabel("Transmission:"), 2, 0
        )

        self.transmission_value = QLabel(
            "SENT"
        )

        self.transmission_value.setObjectName(
            "healthyValue"
        )

        heartbeat_grid.addWidget(
            self.transmission_value, 2, 1
        )

        heartbeat_grid.addWidget(
            QLabel("Last Heartbeat:"), 3, 0
        )

        self.last_hb_value = QLabel(
            "HB #0"
        )

        self.last_hb_value.setObjectName(
            "valueLabel"
        )

        heartbeat_grid.addWidget(
            self.last_hb_value, 3, 1
        )

        heartbeat_grid.addWidget(
            QLabel("Total Heartbeats:"), 4, 0
        )

        self.counter_value = QLabel("0")

        self.counter_value.setObjectName(
            "valueLabel"
        )

        heartbeat_grid.addWidget(
            self.counter_value, 4, 1
        )

        heartbeat_layout.addLayout(
            heartbeat_grid
        )

        heartbeat_layout.addSpacing(15)

        self.arrow_label = QLabel(
            "Raspberry Pi\n"
            "      ↓\n"
            "UART HEARTBEAT every 100 ms\n"
            "      ↓\n"
            "STM32"
        )

        self.arrow_label.setAlignment(
            Qt.AlignCenter
        )

        self.arrow_label.setObjectName(
            "flowBox"
        )

        heartbeat_layout.addWidget(
            self.arrow_label
        )

        heartbeat_layout.addStretch()

        # ==================================================
        # MIDDLE - WATCHDOG MONITOR
        # ==================================================

        watchdog_panel = QFrame()
        watchdog_panel.setObjectName("panel")

        watchdog_layout = QVBoxLayout(
            watchdog_panel
        )

        watchdog_layout.setContentsMargins(
            20, 18, 20, 18
        )

        watchdog_title = QLabel(
            "2. STM32 WATCHDOG MONITOR"
        )

        watchdog_title.setObjectName(
            "sectionTitle"
        )

        watchdog_layout.addWidget(
            watchdog_title
        )

        watchdog_description = QLabel(
            "Prototype simulates the STM32 checking "
            "whether the Raspberry Pi heartbeat "
            "arrives within the allowed timeout."
        )

        watchdog_description.setWordWrap(True)
        watchdog_description.setObjectName(
            "description"
        )

        watchdog_layout.addWidget(
            watchdog_description
        )

        watchdog_layout.addSpacing(10)

        watchdog_grid = QGridLayout()
        watchdog_grid.setVerticalSpacing(15)

        watchdog_grid.addWidget(
            QLabel("Expected Period:"), 0, 0
        )

        expected_value = QLabel(
            "100 ms"
        )

        expected_value.setObjectName(
            "valueLabel"
        )

        watchdog_grid.addWidget(
            expected_value, 0, 1
        )

        watchdog_grid.addWidget(
            QLabel("Watchdog Timeout:"), 1, 0
        )

        timeout_value = QLabel(
            f"{WATCHDOG_TIMEOUT_MS} ms"
        )

        timeout_value.setObjectName(
            "valueLabel"
        )

        watchdog_grid.addWidget(
            timeout_value, 1, 1
        )

        watchdog_grid.addWidget(
            QLabel("Time Since Heartbeat:"), 2, 0
        )

        self.elapsed_value = QLabel(
            "0 ms"
        )

        self.elapsed_value.setObjectName(
            "valueLabel"
        )

        watchdog_grid.addWidget(
            self.elapsed_value, 2, 1
        )

        watchdog_grid.addWidget(
            QLabel("Missed Heartbeats:"), 3, 0
        )

        self.missed_value = QLabel(
            "0"
        )

        self.missed_value.setObjectName(
            "valueLabel"
        )

        watchdog_grid.addWidget(
            self.missed_value, 3, 1
        )

        watchdog_grid.addWidget(
            QLabel("Heartbeat Received:"), 4, 0
        )

        self.received_value = QLabel(
            "YES"
        )

        self.received_value.setObjectName(
            "healthyValue"
        )

        watchdog_grid.addWidget(
            self.received_value, 4, 1
        )

        watchdog_grid.addWidget(
            QLabel("Watchdog Status:"), 5, 0
        )

        self.watchdog_value = QLabel(
            "HEALTHY"
        )

        self.watchdog_value.setObjectName(
            "healthyValue"
        )

        watchdog_grid.addWidget(
            self.watchdog_value, 5, 1
        )

        watchdog_layout.addLayout(
            watchdog_grid
        )

        watchdog_layout.addSpacing(15)

        self.timeout_progress = QLabel(
            "Heartbeat received normally."
        )

        self.timeout_progress.setAlignment(
            Qt.AlignCenter
        )

        self.timeout_progress.setObjectName(
            "flowBox"
        )

        watchdog_layout.addWidget(
            self.timeout_progress
        )

        watchdog_layout.addStretch()

        # ==================================================
        # RIGHT - SAFETY RESPONSE
        # ==================================================

        safety_panel = QFrame()
        safety_panel.setObjectName("panel")

        safety_layout = QVBoxLayout(
            safety_panel
        )

        safety_layout.setContentsMargins(
            20, 18, 20, 18
        )

        safety_title = QLabel(
            "3. WATCHDOG SAFETY RESPONSE"
        )

        safety_title.setObjectName(
            "sectionTitle"
        )

        safety_layout.addWidget(
            safety_title
        )

        safety_layout.addSpacing(10)

        safety_grid = QGridLayout()
        safety_grid.setVerticalSpacing(16)

        safety_grid.addWidget(
            QLabel("RPi Communication:"), 0, 0
        )

        self.comm_status = QLabel(
            "OK"
        )

        self.comm_status.setObjectName(
            "healthyValue"
        )

        safety_grid.addWidget(
            self.comm_status, 0, 1
        )

        safety_grid.addWidget(
            QLabel("Treatment Command:"), 1, 0
        )

        self.treatment_command = QLabel(
            "ENABLED"
        )

        self.treatment_command.setObjectName(
            "healthyValue"
        )

        safety_grid.addWidget(
            self.treatment_command, 1, 1
        )

        safety_grid.addWidget(
            QLabel("Microwave Output:"), 2, 0
        )

        self.microwave_status = QLabel(
            "AVAILABLE"
        )

        self.microwave_status.setObjectName(
            "healthyValue"
        )

        safety_grid.addWidget(
            self.microwave_status, 2, 1
        )

        safety_grid.addWidget(
            QLabel("Alarm:"), 3, 0
        )

        self.alarm_status = QLabel(
            "NONE"
        )

        self.alarm_status.setObjectName(
            "healthyValue"
        )

        safety_grid.addWidget(
            self.alarm_status, 3, 1
        )

        safety_grid.addWidget(
            QLabel("System State:"), 4, 0
        )

        self.state_status = QLabel(
            "READY"
        )

        self.state_status.setObjectName(
            "healthyValue"
        )

        safety_grid.addWidget(
            self.state_status, 4, 1
        )

        safety_layout.addLayout(
            safety_grid
        )

        safety_layout.addSpacing(15)

        self.safety_message = QLabel(
            "No watchdog fault detected."
        )

        self.safety_message.setWordWrap(True)
        self.safety_message.setAlignment(
            Qt.AlignCenter
        )

        self.safety_message.setObjectName(
            "safeBox"
        )

        safety_layout.addWidget(
            self.safety_message
        )

        safety_layout.addStretch()

        center_layout.addWidget(
            heartbeat_panel
        )

        center_layout.addWidget(
            watchdog_panel
        )

        center_layout.addWidget(
            safety_panel
        )

        main_layout.addLayout(
            center_layout
        )

        # ==================================================
        # CONTROLS
        # ==================================================

        control_panel = QFrame()
        control_panel.setObjectName("panel")

        control_layout = QHBoxLayout(
            control_panel
        )

        control_layout.setContentsMargins(
            20, 14, 20, 14
        )

        control_title = QLabel(
            "PROTOTYPE TEST CONTROLS"
        )

        control_title.setObjectName(
            "sectionTitle"
        )

        self.start_treatment_button = QPushButton(
            "START TREATMENT"
        )

        self.start_treatment_button.setObjectName(
            "startButton"
        )

        self.stop_treatment_button = QPushButton(
            "STOP TREATMENT"
        )

        self.stop_treatment_button.setObjectName(
            "stopButton"
        )

        self.stop_treatment_button.setEnabled(
            False
        )

        self.fail_button = QPushButton(
            "SIMULATE RPi FAILURE"
        )

        self.fail_button.setObjectName(
            "failureButton"
        )

        self.restore_button = QPushButton(
            "RESTORE RPi"
        )

        self.restore_button.setObjectName(
            "restoreButton"
        )

        control_layout.addWidget(
            control_title
        )

        control_layout.addStretch()

        control_layout.addWidget(
            self.start_treatment_button
        )

        control_layout.addWidget(
            self.stop_treatment_button
        )

        control_layout.addWidget(
            self.fail_button
        )

        control_layout.addWidget(
            self.restore_button
        )

        main_layout.addWidget(
            control_panel
        )

        # ==================================================
        # EVENT LOG
        # ==================================================

        log_panel = QFrame()
        log_panel.setObjectName("panel")

        log_layout = QVBoxLayout(
            log_panel
        )

        log_layout.setContentsMargins(
            20, 15, 20, 15
        )

        log_title = QLabel(
            "SYSTEM EVENT LOG"
        )

        log_title.setObjectName(
            "sectionTitle"
        )

        self.log_box = QTextEdit()

        self.log_box.setReadOnly(True)

        self.log_box.setObjectName(
            "logBox"
        )

        self.log_box.setMaximumHeight(
            160
        )

        log_layout.addWidget(
            log_title
        )

        log_layout.addWidget(
            self.log_box
        )

        main_layout.addWidget(
            log_panel
        )

        footer = QLabel(
            "PROTOTYPE: STM32 watchdog behaviour is currently simulated in software. "
            "Prototype communication uses actual RPi ↔ UART ↔ STM32 heartbeat transmission."
        )

        footer.setAlignment(
            Qt.AlignCenter
        )

        footer.setObjectName(
            "footer"
        )

        main_layout.addWidget(
            footer
        )

        # ==================================================
        # BUTTON CONNECTIONS
        # ==================================================

        self.fail_button.clicked.connect(
            self.simulate_rpi_failure
        )

        self.restore_button.clicked.connect(
            self.restore_rpi
        )

        self.start_treatment_button.clicked.connect(
            self.start_treatment
        )

        self.stop_treatment_button.clicked.connect(
            self.stop_treatment
        )

    # ======================================================
    # TIMERS
    # ======================================================

    def setup_timers(self):

        # RPi sends heartbeat every 100 ms
        self.heartbeat_timer = QTimer(self)

        self.heartbeat_timer.timeout.connect(
            self.send_heartbeat
        )

        self.heartbeat_timer.start(
            HEARTBEAT_INTERVAL_MS
        )

        # STM32 watchdog simulation checks frequently
        self.watchdog_timer = QTimer(self)

        self.watchdog_timer.timeout.connect(
            self.check_watchdog
        )

        self.watchdog_timer.start(20)

    # ======================================================
    # CONDITION 1:
    # RPI SENDS HEARTBEAT EVERY 100 ms
    # ======================================================

    def send_heartbeat(self):

        if not self.rpi_running:
            return

        self.heartbeat_counter += 1

        heartbeat_message = (
            f"HB #{self.heartbeat_counter}"
        )

        self.message_value.setText(
            heartbeat_message
        )

        self.last_hb_value.setText(
            heartbeat_message
        )

        self.counter_value.setText(
            str(self.heartbeat_counter)
        )

        # Send the heartbeat over UART. A newline gives the STM32 a simple
        # message delimiter for the prototype, e.g. b"HB #25\n".
        uart_sent = False

        if self.serial_port is not None and self.serial_port.is_open:
            try:
                self.serial_port.write(
                    (heartbeat_message + "\n").encode("ascii")
                )
                uart_sent = True
            except (serial.SerialException, OSError):
                uart_sent = False

        if uart_sent:
            self.transmission_value.setText("SENT")
        else:
            self.transmission_value.setText("UART ERROR")

        # IMPORTANT: the STM32 watchdog response is still simulated by this
        # GUI. Actual STM32 firmware must independently receive the UART
        # heartbeat and reset its own watchdog/communication timeout.
        self.last_heartbeat_time = (
            time.monotonic()
        )

        self.received_value.setText(
            "YES"
        )

        self.missed_value.setText(
            "0"
        )

        self.timeout_progress.setText(
            f"{heartbeat_message} RECEIVED\n"
            "Watchdog timer reset."
        )

        # Log only every 10th heartbeat
        # Otherwise event log becomes too fast.
        if self.heartbeat_counter % 10 == 0:

            if uart_sent:
                self.add_log(
                    "HEARTBEAT",
                    f"{heartbeat_message} sent RPi → UART → STM32"
                )
            else:
                self.add_log(
                    "UART",
                    f"{heartbeat_message} not sent: UART unavailable."
                )

    # ======================================================
    # STM32 WATCHDOG SIMULATION
    # ======================================================

    def check_watchdog(self):

        elapsed_seconds = (
            time.monotonic()
            - self.last_heartbeat_time
        )

        elapsed_ms = int(
            elapsed_seconds * 1000
        )

        self.elapsed_value.setText(
            f"{elapsed_ms} ms"
        )

        # Calculate how many expected heartbeat periods
        # have passed without a heartbeat.
        missed = elapsed_ms // HEARTBEAT_INTERVAL_MS

        if self.rpi_running:
            missed = 0

        self.missed_value.setText(
            str(missed)
        )

        # ------------------------------------------
        # NORMAL CONDITION
        # ------------------------------------------

        if self.rpi_running:

            self.received_value.setText(
                "YES"
            )

            return

        # ------------------------------------------
        # RPI HAS STOPPED
        # ------------------------------------------

        self.received_value.setText(
            "NO"
        )

        self.transmission_value.setText(
            "STOPPED"
        )

        # ------------------------------------------
        # SHOW 100 / 200 / 300 ms PROGRESSION
        # ------------------------------------------

        if elapsed_ms < 100:

            self.timeout_progress.setText(
                "Waiting for next heartbeat..."
            )

        elif elapsed_ms < 200:

            self.timeout_progress.setText(
                "100 ms\n"
                "Missed heartbeat #1"
            )

        elif elapsed_ms < WATCHDOG_TIMEOUT_MS:

            self.timeout_progress.setText(
                "200 ms\n"
                "Missed heartbeat #2"
            )

        else:

            self.timeout_progress.setText(
                "300 ms\n"
                "WATCHDOG TIMEOUT"
            )

        # ------------------------------------------
        # WATCHDOG TIMEOUT
        # ------------------------------------------

        if elapsed_ms >= WATCHDOG_TIMEOUT_MS:

            if not self.watchdog_fault:

                self.activate_watchdog_fault()

    # ======================================================
    # SIMULATE RPI FAILURE
    # ======================================================

    def simulate_rpi_failure(self):

        if not self.rpi_running:
            return

        self.rpi_running = False

        self.rpi_card.set_value(
            "NOT RESPONDING"
        )

        self.rpi_card.set_status(
            "warning"
        )

        self.tx_card.set_value(
            "STOPPED"
        )

        self.tx_card.set_status(
            "warning"
        )

        self.transmission_value.setText(
            "STOPPED"
        )

        self.add_log(
            "TEST",
            "SIMULATED RPi FAILURE"
        )

        self.add_log(
            "COMM",
            "RPi heartbeat transmission stopped."
        )

    # ======================================================
    # WATCHDOG FAULT RESPONSE
    # ======================================================

    def activate_watchdog_fault(self):

        self.watchdog_fault = True

        self.treatment_running = False

        # Header
        self.main_status.setText(
            "● WATCHDOG FAULT"
        )

        self.main_status.setObjectName(
            "faultStatus"
        )

        self.refresh_style(
            self.main_status
        )

        # Cards
        self.watchdog_card.set_value(
            "FAULT"
        )

        self.watchdog_card.set_status(
            "fault"
        )

        self.system_card.set_value(
            "FAULT"
        )

        self.system_card.set_status(
            "fault"
        )

        self.rpi_card.set_status(
            "fault"
        )

        self.tx_card.set_status(
            "fault"
        )

        # Watchdog information
        self.watchdog_value.setText(
            "FAULT"
        )

        self.watchdog_value.setObjectName(
            "faultValue"
        )

        self.refresh_style(
            self.watchdog_value
        )

        self.comm_status.setText(
            "LOST"
        )

        self.comm_status.setObjectName(
            "faultValue"
        )

        self.refresh_style(
            self.comm_status
        )

        # Treatment disabled
        self.treatment_command.setText(
            "DISABLED"
        )

        self.treatment_command.setObjectName(
            "faultValue"
        )

        self.refresh_style(
            self.treatment_command
        )

        # Important:
        # This is only a simulated OFF request
        self.microwave_status.setText(
            "OFF REQUEST"
        )

        self.microwave_status.setObjectName(
            "faultValue"
        )

        self.refresh_style(
            self.microwave_status
        )

        self.alarm_status.setText(
            "ACTIVE"
        )

        self.alarm_status.setObjectName(
            "faultValue"
        )

        self.refresh_style(
            self.alarm_status
        )

        self.state_status.setText(
            "FAULT"
        )

        self.state_status.setObjectName(
            "faultValue"
        )

        self.refresh_style(
            self.state_status
        )

        self.safety_message.setText(
            "WATCHDOG FAULT DETECTED\n\n"
            "RPi heartbeat missing for 300 ms.\n\n"
            "Treatment commands disabled.\n"
            "Microwave OFF request generated.\n"
            "System transitioned to FAULT."
        )

        self.safety_message.setObjectName(
            "faultBox"
        )

        self.refresh_style(
            self.safety_message
        )

        self.start_treatment_button.setEnabled(
            False
        )

        self.stop_treatment_button.setEnabled(
            False
        )

        self.add_log(
            "FAULT",
            "RPi heartbeat timeout reached: 300 ms."
        )

        self.add_log(
            "WATCHDOG",
            "STM32 watchdog fault simulated."
        )

        self.add_log(
            "SAFETY",
            "Treatment command disabled."
        )

        self.add_log(
            "SAFETY",
            "Microwave OFF request generated."
        )

        self.add_log(
            "STATE",
            "System transitioned to FAULT."
        )

    # ======================================================
    # RESTORE RPI
    # ======================================================

    def restore_rpi(self):

        self.rpi_running = True

        self.watchdog_fault = False

        self.treatment_running = False

        self.last_heartbeat_time = (
            time.monotonic()
        )

        self.rpi_card.set_value(
            "RUNNING"
        )

        self.rpi_card.set_status(
            "normal"
        )

        self.tx_card.set_value(
            "TRANSMITTING"
        )

        self.tx_card.set_status(
            "normal"
        )

        self.watchdog_card.set_value(
            "HEALTHY"
        )

        self.watchdog_card.set_status(
            "normal"
        )

        self.system_card.set_value(
            "READY"
        )

        self.system_card.set_status(
            "normal"
        )

        self.main_status.setText(
            "● SYSTEM READY"
        )

        self.main_status.setObjectName(
            "healthyStatus"
        )

        self.refresh_style(
            self.main_status
        )

        self.transmission_value.setText(
            "SENT"
        )

        self.received_value.setText(
            "YES"
        )

        self.watchdog_value.setText(
            "HEALTHY"
        )

        self.watchdog_value.setObjectName(
            "healthyValue"
        )

        self.refresh_style(
            self.watchdog_value
        )

        self.comm_status.setText(
            "OK"
        )

        self.comm_status.setObjectName(
            "healthyValue"
        )

        self.refresh_style(
            self.comm_status
        )

        self.treatment_command.setText(
            "ENABLED"
        )

        self.treatment_command.setObjectName(
            "healthyValue"
        )

        self.refresh_style(
            self.treatment_command
        )

        self.microwave_status.setText(
            "AVAILABLE"
        )

        self.microwave_status.setObjectName(
            "healthyValue"
        )

        self.refresh_style(
            self.microwave_status
        )

        self.alarm_status.setText(
            "NONE"
        )

        self.alarm_status.setObjectName(
            "healthyValue"
        )

        self.refresh_style(
            self.alarm_status
        )

        self.state_status.setText(
            "READY"
        )

        self.state_status.setObjectName(
            "healthyValue"
        )

        self.refresh_style(
            self.state_status
        )

        self.safety_message.setText(
            "No watchdog fault detected."
        )

        self.safety_message.setObjectName(
            "safeBox"
        )

        self.refresh_style(
            self.safety_message
        )

        self.timeout_progress.setText(
            "Heartbeat communication restored."
        )

        self.start_treatment_button.setEnabled(
            True
        )

        self.stop_treatment_button.setEnabled(
            False
        )

        self.add_log(
            "SYSTEM",
            "RPi watchdog transmission restored."
        )

        self.add_log(
            "WATCHDOG",
            "Watchdog reset."
        )

    # ======================================================
    # TREATMENT
    # ======================================================

    def start_treatment(self):

        if self.watchdog_fault:
            return

        self.treatment_running = True

        self.system_card.set_value(
            "TREATMENT"
        )

        self.state_status.setText(
            "TREATMENT"
        )

        self.start_treatment_button.setEnabled(
            False
        )

        self.stop_treatment_button.setEnabled(
            True
        )

        self.add_log(
            "TREATMENT",
            "Treatment started."
        )

    def stop_treatment(self):

        self.treatment_running = False

        self.system_card.set_value(
            "READY"
        )

        self.state_status.setText(
            "READY"
        )

        self.start_treatment_button.setEnabled(
            True
        )

        self.stop_treatment_button.setEnabled(
            False
        )

        self.add_log(
            "TREATMENT",
            "Treatment stopped by operator."
        )

    # ======================================================
    # LOG
    # ======================================================

    def add_log(self, category, message):

        timestamp = datetime.now().strftime(
            "%H:%M:%S.%f"
        )[:-3]

        self.log_box.append(
            f"[{timestamp}] "
            f"[{category}] "
            f"{message}"
        )

    # ======================================================
    # STYLE REFRESH
    # ======================================================

    def refresh_style(self, widget):

        widget.style().unpolish(widget)
        widget.style().polish(widget)

    # ======================================================
    # STYLING
    # ======================================================

    def apply_style(self):

        self.setStyleSheet("""
        QWidget {
           
            color: #243B53;
            font-family: Segoe UI;
            font-size: 13px;
        }

        #header {
           background-color: #102A43;
            border-radius: 12px;
        }

        #mainTitle {
            color: white;
            font-size: 21px;
            font-weight: 700;
        }

        #subtitle {
            color: #BCCCDC;
            font-size: 13px;
        }

        #healthyStatus {
            background-color: #D9F2E6;
            color: #087F5B;
            border-radius: 17px;
            padding: 9px 16px;
            font-weight: 700;
        }

        #faultStatus {
            background-color: #FFE3E3;
            color: #C92A2A;
            border-radius: 17px;
            padding: 9px 16px;
            font-weight: 700;
        }

        #statusCard {
            background-color: white;
            border: 1px solid #D9E2EC;
            border-radius: 10px;
            min-height: 90px;
        }

        #cardTitle {
            color: #627D98;
            font-size: 11px;
            font-weight: 700;
        }

        #cardValue {
            font-size: 19px;
            font-weight: 700;
        }

        #cardValue[state="normal"] {
            color: #087F5B;
        }

        #cardValue[state="warning"] {
            color: #D97706;
        }

        #cardValue[state="fault"] {
            color: #C92A2A;
        }

        #panel {
            background-color: white;
            border: 1px solid #D9E2EC;
            border-radius: 10px;
        }

        #sectionTitle {
            color: #102A43;
            font-size: 14px;
            font-weight: 700;
        }

        #description {
            color: #627D98;
            font-size: 12px;
        }

        #valueLabel {
            font-weight: 700;
            color: #334E68;
        }

        #healthyValue {
            font-weight: 700;
            color: #087F5B;
        }

        #faultValue {
            font-weight: 700;
            color: #C92A2A;
        }

        #flowBox {
            background-color: #F8FAFC;
            border: 1px solid #CBD5E1;
            border-radius: 8px;
            padding: 14px;
            color: #334E68;
            font-weight: 600;
        }

        #safeBox {
            background-color: #E6FCF5;
            border: 1px solid #96F2D7;
            border-radius: 8px;
            padding: 14px;
            color: #087F5B;
            font-weight: 600;
        }

        #faultBox {
            background-color: #FFF5F5;
            border: 1px solid #FFA8A8;
            border-radius: 8px;
            padding: 14px;
            color: #C92A2A;
            font-weight: 700;
        }

        QPushButton {
            min-height: 38px;
            border-radius: 7px;
            padding: 7px 14px;
            font-weight: 700;
        }

        #startButton {
            background-color: #087F5B;
            color: white;
            border: none;
        }

        #stopButton {
            background-color: #C92A2A;
            color: white;
            border: none;
        }

        #failureButton {
            background-color: #E67700;
            color: white;
            border: none;
        }

        #restoreButton {
            background-color: #1971C2;
            color: white;
            border: none;
        }

        QPushButton:disabled {
            background-color: #CBD5E1;
            color: #829AB1;
        }

        #logBox {
            background-color: #102A43;
            color: #D9E2EC;
            border: none;
            border-radius: 7px;
            padding: 8px;
            font-family: Consolas;
            font-size: 11px;
        }

        #footer {
            color: #829AB1;
            font-size: 11px;
        }
        """)


# ==========================================================
# APPLICATION
# ==========================================================

if __name__ == "__main__":

    app = QApplication(sys.argv)

    app.setFont(
        QFont("Segoe UI", 10)
    )

    window = WatchdogPrototype()

    window.show()

    sys.exit(app.exec())