import sys
import math
import random
from enum import Enum, auto
from datetime import datetime
from PySide6.QtCore import Qt, QTimer, Slot, QPointF
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QGridLayout, QLabel, QPushButton,
                             QCheckBox, QGroupBox, QFrame, QProgressBar, QDialog,
                             QStackedWidget, QComboBox, QScrollArea,
                             QTabWidget, QTextEdit)
from PySide6.QtGui import QFont, QColor, QIntValidator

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
# 2. CUSTOM CLINICAL OVERLAYS
# ==============================================================================
class AlertPopup(QDialog):
    """Clinical Notification Modal Dialog matching the Light Calm Theme."""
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
        if border_color == "#10B981": 
            btn_ack.setStyleSheet("background-color: #10B981; color: white; font-weight: bold; padding: 8px 20px; border-radius: 4px;")
        else:
            btn_ack.setStyleSheet("background-color: #F1F5F9; color: #1E293B; font-weight: bold; padding: 8px 20px; border: 1px solid #CBD5E1; border-radius: 4px;")
            
        btn_ack.clicked.connect(self.accept)
        
        frame_layout.addWidget(lbl_title)
        frame_layout.addWidget(lbl_msg)
        frame_layout.addStretch()
        frame_layout.addWidget(btn_ack, alignment=Qt.AlignRight)
        layout.addWidget(frame)

# ==============================================================================
# 3. MAIN INTEGRATED SYSTEM LAYER (LIGHT CALM MULTI-LANGUAGE THEME)
# ==============================================================================
class MTAControlSystem(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("INDIGENOUS MICROWAVE THERMAL ABLATION CONTROLLER")
        
        # 7-inch display optimization (e.g., 1024x600 resolution base)
        self.setMinimumSize(800, 480)
        self.resize(1024, 600)
        
        # Operational State Registers
        self.current_state = MTAState.INITIALIZING
        self.selected_lang = "English"
        self.set_power = 60          
        self.set_time_seconds = 0    
        self.ms_remaining = 0        
        self.track_mode = False      
        self.hw_pump = False 
        
        # Dynamic Signal Smoothing Engine Smoothers
        self.live_power = 0.0
        self.live_temp = 23.1
        self._thermal_warning_active = False

        # ── Redundant Communication Link (UART primary / Ethernet backup) ────────
        self.comm_link_primary   = "UART"
        self.comm_link_active    = "UART"
        self.comm_link_available = {"UART": True, "ETHERNET": True}
        
        # Application settings 
        self.app_settings = {
            "sound_alerts":   True,
            "default_power":  60,
            "default_time":   0,
            "show_iec_bar":   True,
        }
        
        # System Executive Master Clock
        self.master_timer = QTimer()
        self.master_timer.setInterval(100) # Stable 10Hz sampling
        self.master_timer.timeout.connect(self.process_system_tick)
        
        self.init_theme_stylesheet()
        
        # Multipage Controller Stack: Language -> Dashboard
        self.main_stack = QStackedWidget()
        self.setCentralWidget(self.main_stack)
        
        self.build_language_screen()
        self.build_dashboard_screen()
        
        self.main_stack.addWidget(self.screen_lang)   # index 0
        self.main_stack.addWidget(self.screen_dash)   # index 1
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
        
        languages = [
            ("English", "English"),
            ("हिंदी (Hindi)", "Hindi"),
            ("मराठी (Marathi)", "Marathi"),
            ("বাঙালী (Bengali)", "Bengali")
        ]
        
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

        # ── Top Header Bar ──────────────────────────────────────────────────────
        header = QHBoxLayout()
        self.lbl_title = QLabel("INDIGENOUS MICROWAVE THERMAL ABLATION SYSTEM")
        self.lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #1E293B;")

        # Help & Settings buttons — compact, icon-style
        btn_help = QPushButton("❓  HELP")
        btn_help.setFixedSize(84, 28)
        btn_help.setStyleSheet(
            "background-color: #EFF6FF; color: #1D4ED8; border: 1px solid #BFDBFE; "
            "border-radius: 4px; font-size: 12px; font-weight: bold; padding: 0px 8px;")
        btn_help.clicked.connect(self.show_help_dialog)

        btn_settings = QPushButton("⚙  SETTINGS")
        btn_settings.setFixedSize(96, 28)
        btn_settings.setStyleSheet(
            "background-color: #F0FDF4; color: #166534; border: 1px solid #BBF7D0; "
            "border-radius: 4px; font-size: 12px; font-weight: bold; padding: 0px 8px;")
        btn_settings.clicked.connect(self.show_settings_dialog)

        self.badge_state = QLabel("INITIALIZING")
        self.badge_state.setFixedSize(150, 30)
        self.badge_state.setAlignment(Qt.AlignCenter)
        self.badge_state.setStyleSheet(
            "font-weight: bold; background-color: #E2E8F0; border-radius: 4px; "
            "font-size: 13px; color: #B45309;")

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
        
        # Exposure Parameters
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

        # Hardware Safety Interlocks
        self.grp_sensors = QGroupBox("HARDWARE SAFETY INTERLOCKS")
        l_sen = QVBoxLayout(self.grp_sensors)
        l_sen.setSpacing(10)
        self.chk_applicator = QCheckBox("Applicator Connected")
        self.chk_applicator.setChecked(False)
        self.chk_applicator.stateChanged.connect(self.evaluate_hardware_matrix)
        
        self.chk_pump_cover = QCheckBox("Pump Housing Cover Closed")
        self.chk_pump_cover.setChecked(True)
        self.chk_pump_cover.stateChanged.connect(self.evaluate_hardware_matrix)
        
        self.btn_pump = QPushButton("Engage Cooling Pump")
        self.btn_pump.setMinimumHeight(35)
        self.btn_pump.clicked.connect(self.toggle_pump)
        
        l_sen.addWidget(self.chk_applicator)
        l_sen.addWidget(self.chk_pump_cover)
        l_sen.addWidget(self.btn_pump)
        
        self.btn_footswitch = QPushButton("🦶  Footswitch  (Start / Abort)")
        self.btn_footswitch.setMinimumHeight(35)
        self.btn_footswitch.setStyleSheet(
            "background-color: #F0F9FF; color: #0369A1; border: 1px solid #BAE6FD; "
            "border-radius: 4px; font-size: 11px; font-weight: bold; padding: 4px 8px;")
        self.btn_footswitch.clicked.connect(self.handle_emission_master_press)
        l_sen.addWidget(self.btn_footswitch)
        
        left_layout.addWidget(self.grp_sensors)

        # Emission Master Button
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

        # Communication Link
        self.grp_comm = QGroupBox("COMMUNICATION LINK (REDUNDANT)")
        l_comm = QVBoxLayout(self.grp_comm)
        self.lbl_comm_status = QLabel(f"Active Link: {self.comm_link_active}  (Primary)")
        self.lbl_comm_status.setStyleSheet("color:#059669; font-weight:bold; font-size:12px;")
        l_comm.addWidget(self.lbl_comm_status)

        comm_btn_row = QHBoxLayout()
        self.btn_comm_test_failover = QPushButton("Test Failover")
        self.btn_comm_test_failover.setMinimumHeight(35)
        self.btn_comm_test_failover.setStyleSheet(
            "background-color: #FFF7ED; color: #9A3412; border: 1px solid #FED7AA; "
            "border-radius: 4px; font-size: 11px; font-weight: bold;")
        self.btn_comm_test_failover.clicked.connect(self.simulate_comm_link_failover)

        self.btn_comm_reset = QPushButton("Restore Both Links")
        self.btn_comm_reset.setMinimumHeight(35)
        self.btn_comm_reset.setStyleSheet(
            "background-color: #F0FDF4; color: #166534; border: 1px solid #BBF7D0; "
            "border-radius: 4px; font-size: 11px; font-weight: bold;")
        self.btn_comm_reset.clicked.connect(self.reset_comm_links)

        comm_btn_row.addWidget(self.btn_comm_test_failover)
        comm_btn_row.addWidget(self.btn_comm_reset)
        l_comm.addLayout(comm_btn_row)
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
        
        # ── System Status Bar ────────────────────────────────────────────────────
        cons = QFrame()
        cons.setStyleSheet("background-color: #F1F5F9; border: 1px solid #E2E8F0; border-radius: 4px;")
        lc = QHBoxLayout(cons)
        lc.setContentsMargins(8, 5, 8, 5)
        self.lbl_c_badge = QLabel(" STATUS ")
        self.lbl_c_badge.setStyleSheet(
            "font-weight: bold; color: white; background-color: #0EA5E9; "
            "border-radius: 3px; padding: 3px 8px; font-size: 11px;")
        self.lbl_c_text = QLabel("System self-test cycle running...")
        self.lbl_c_text.setStyleSheet("font-size: 12.5px; font-weight: bold; color: #1E293B;")
        lc.addWidget(self.lbl_c_badge)
        lc.addWidget(self.lbl_c_text, 1)
        main_layout.addWidget(cons)

        # ── IEC Standards & Copyright Footer Bar ────────────────────────────────
        iec_bar = QFrame()
        iec_bar.setStyleSheet("background-color: #1E293B; border-radius: 3px;")
        iec_bar.setFixedHeight(26)
        iec_layout = QHBoxLayout(iec_bar)
        iec_layout.setContentsMargins(10, 2, 10, 2)

        iec_text = QLabel(
            "IEC 60601-1 · IEC 60601-1-2 (EMC) · IEC 60601-2-2 (HF Surgical) · ISO 10993-1"
        )
        iec_text.setStyleSheet("color: #94A3B8; font-size: 10px; font-weight: normal;")

        copy_text = QLabel("© 2026 SAMEER – MeitY, Govt. of India. All Rights Reserved.")
        copy_text.setStyleSheet("color: #64748B; font-size: 10px; font-weight: normal;")
        copy_text.setAlignment(Qt.AlignRight)

        iec_layout.addWidget(iec_text, 3)
        iec_layout.addWidget(copy_text, 2)
        main_layout.addWidget(iec_bar)


    # ==============================================================================
    # 4. SYSTEM EVENT EXECUTIVE LAYER
    # ==============================================================================

    # ── Redundant Communication Link (UART / Ethernet) ───────────────────────────
    def simulate_comm_link_failover(self):
        old_link = self.comm_link_active
        new_link = "ETHERNET" if old_link == "UART" else "UART"
        self.comm_link_available[old_link] = False
        self.comm_link_active = new_link
        self.lbl_comm_status.setText(f"Active Link: {new_link}  (auto-switched from {old_link})")
        self.lbl_comm_status.setStyleSheet("color:#D97706; font-weight:bold; font-size:12px;")
        self.update_console(
            "WARN", f"{old_link} link lost — system auto-switched to {new_link} backup.")

    def reset_comm_links(self):
        self.comm_link_available = {"UART": True, "ETHERNET": True}
        self.comm_link_active = self.comm_link_primary
        self.lbl_comm_status.setText(f"Active Link: {self.comm_link_primary}  (Primary)")
        self.lbl_comm_status.setStyleSheet("color:#059669; font-weight:bold; font-size:12px;")
        self.update_console("INFO", "Both communication links restored and available.")

    # ── Help Dialog ──────────────────────────────────────────────────────────────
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
        tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #CBD5E1; background: #FFFFFF; }
            QTabBar::tab { background: #F1F5F9; border: 1px solid #CBD5E1; padding: 7px 16px;
                           font-size: 12px; font-weight: bold; color: #475569; }
            QTabBar::tab:selected { background: #FFFFFF; color: #0284C7;
                                    border-bottom: 2px solid #0284C7; }
        """)
        outer.addWidget(tabs)

        def make_scroll_tab(html_text):
            container = QWidget()
            lay = QVBoxLayout(container)
            lay.setContentsMargins(14, 10, 14, 10)
            te = QTextEdit()
            te.setReadOnly(True)
            te.setHtml(html_text)
            te.setStyleSheet(
                "QTextEdit { background:#FFFFFF; border:none; font-size:13px; color:#334155; }")
            lay.addWidget(te)
            return container

        how_html = """
        <h3 style='color:#0284C7;'>Step-by-Step Operating Procedure</h3>
        <ol style='line-height:1.7;'>
          <li><b>Language Selection</b> — Choose your preferred interface language on the splash screen.</li>
          <li><b>Hardware Safety Interlocks (STANDBY)</b> — Before anything else, confirm all three:
            <ul>
              <li>✅ Applicator Connected</li>
              <li>✅ Pump Housing Cover Closed</li>
              <li>✅ Cooling Pump Engaged</li>
            </ul>
            The system badge turns <b style='color:#059669;'>GREEN / READY</b> only once all three are satisfied.
          </li>
          <li><b>Set Parameters</b> — Adjust Output Power (60–140 W) and Treatment Time (0–360 s)
              using the ±20 W and ±10 s buttons. Use <b>TRACK MODE</b> for the standard 100 W / 30 s protocol.</li>
          <li><b>Start Ablation</b> — Click <b style='color:#059669;'>START MICROWAVE EMISSION</b>, or use
              the <b>🦶 Footswitch</b> for hands-free start. Monitor real-time Power (W) and Temperature (°C).</li>
          <li><b>Session End</b> — The session ends automatically at 0:00, or can be terminated at any time
              by clicking <b style='color:#DC2626;'>TERMINATE EMISSION</b> or pressing the footswitch again.</li>
        </ol>
        """
        tabs.addTab(make_scroll_tab(how_html), "📋  How to Use")

        safety_html = """
        <h3 style='color:#DC2626;'>⚠️  Safety Information</h3>
        <p style='line-height:1.7;'>This system delivers 2.45 GHz microwave energy for thermal tissue ablation.
        Strictly follow all safety protocols:</p>
        <ul style='line-height:1.8;'>
          <li>Never start emission unless the applicator is fully seated and confirmed sterile.</li>
          <li>The cooling pump <b>must</b> be running before and throughout emission.</li>
          <li>Monitor temperature continuously. Emission auto-aborts at <b>52°C</b>.</li>
          <li>Do not leave the system unattended during an active session.</li>
        </ul>
        """
        tabs.addTab(make_scroll_tab(safety_html), "⚠️  Safety")

        btn_close = QPushButton("Close")
        btn_close.setFixedWidth(100)
        btn_close.setStyleSheet(
            "background-color: #1E293B; color: #FFFFFF; border-radius: 4px; "
            "font-weight: bold; padding: 6px 16px;")
        btn_close.clicked.connect(dlg.accept)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        btn_row.setContentsMargins(12, 6, 12, 10)
        outer.addLayout(btn_row)
        dlg.exec()

    # ── Settings Dialog ──────────────────────────────────────────────────────────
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
            lbl.setStyleSheet(
                "color: #0284C7; font-size: 13px; font-weight: bold; "
                "border-bottom: 1px solid #BFDBFE; padding-bottom: 4px;")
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
            for w in widgets:
                h.addWidget(w)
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

        lbl_dt = QLabel(f"Default Time:  {self.app_settings['default_time']} s")
        lbl_dt.setStyleSheet("color:#1E293B; font-size:13px; font-weight:bold; min-width:160px;")
        btn_dt_dn = QPushButton("−10 s"); btn_dt_up = QPushButton("+10 s")
        for b in [btn_dt_dn, btn_dt_up]: b.setFixedWidth(68)
        def change_def_time(d):
            v = max(0, min(360, self.app_settings["default_time"] + d))
            self.app_settings["default_time"] = v
            lbl_dt.setText(f"Default Time:  {v} s")
        btn_dt_dn.clicked.connect(lambda: change_def_time(-10))
        btn_dt_up.clicked.connect(lambda: change_def_time(10))
        sv.addWidget(row_frame([lbl_dt, btn_dt_dn, btn_dt_up], "Default Treatment Time"))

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

        sv.addWidget(section_label("  🖥  Display & Alerts"))
        chk_sound = QCheckBox("Enable Sound Alerts on Fault / Completion")
        chk_sound.setChecked(self.app_settings["sound_alerts"])
        chk_sound.setStyleSheet("font-size:13px; color:#334155; padding:4px;")
        chk_sound.stateChanged.connect(lambda v: self.app_settings.update({"sound_alerts": bool(v)}))
        sv.addWidget(row_frame([chk_sound]))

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
            },
            "Hindi": {
                "title": "स्वदेशी माइक्रोवेव थर्मल एब्लेशन प्रणाली",
                "params_box": "एब्लेशन पैरामीटर सेटिंग्स",
                "interlock_box": "हार्डवेयर सुरक्षा इंटरलॉक्स",
                "evaluation_box": "हार्डवेयर तनाव परीक्षण मैट्रिक्स",
                "monitoring_box": "लाइव एब्लेशन मॉनिटरिंग",
                "lbl_time": "शेष समय", "lbl_pwr": "शुद्ध आउटपुट पावर", "lbl_tmp": "शीतलक का तापमान"
            },
            "Marathi": {
                "title": "स्वदेशी मायक्रोवेव्ह थर्मल एब्लेशन प्रणाली",
                "params_box": "एब्लेशन पॅरामीटर सेटिंग्स",
                "interlock_box": "हार्डवेयर सुरक्षा इंटरलॉक्स",
                "evaluation_box": "हार्डवेअर ताण चाचणी मॅट्रिक्स",
                "monitoring_box": "थेट एब्लेशन मॉनिटरिंग",
                "lbl_time": "उर्वरিত वेळ", "lbl_pwr": "नेट आउटपुट पॉवर", "lbl_tmp": "कूलंटचे तापमान"
            },
            "Bengali": {
                "title": "স্বদেশী মাইক্রোওয়েভ থার্মাল অ্যাবলেশন সিস্টেম",
                "params_box": "অ্যাবলেশন প্যারামিটার সেটিংস",
                "interlock_box": "হার্ডওয়্যার সুরক্ষা ইন্টারলক ফিড",
                "evaluation_box": "হার্ডওয়্যার স্ট্রেস মূল্যায়ন ম্যাট্রিক্স",
                "monitoring_box": "লাইভ অ্যাবলেশন মনিটরিং",
                "lbl_time": "অবশিষ্ট সময়", "lbl_pwr": "নেট আউটপুট পাওয়ার", "lbl_tmp": "কুল্যান্ট তাপমাত্রা"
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
        self.lbl_c_badge.setStyleSheet(
            f"font-weight: bold; color: white; background-color: {badge_color}; "
            f"border-radius: 3px; padding: 3px 8px; font-size: 11px;")
        self.lbl_c_text.setText(msg)

    def trigger_modal_notification(self, title, text, is_success=False):
        color = "#10B981" if is_success else "#EF4444" if "Fault" in title or "Error" in title else "#D97706"
        dlg = AlertPopup(title, text, color, self)
        dlg.exec()

        if self.current_state in [MTAState.COMPLETE, MTAState.ABORTED, MTAState.CRITICAL_FAULT]:
            self.live_power = 0.0
            self.live_temp = 23.1
            self.lbl_power_display.setText("0.0 W")
            self.lbl_temp_display.setText("23.1 °C")
            self.progress_ablation.setValue(0)
            self.lbl_time_display.setText(
                f"{self.set_time_seconds // 60}:{self.set_time_seconds % 60:02d}")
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

    # ==============================================================================
    # 5. HARDWARE INTERLOCK VERIFICATION ENGINE
    # ==============================================================================
    def toggle_pump(self):
        self.hw_pump = not self.hw_pump
        self.btn_pump.setText("Stop Pump" if self.hw_pump else "Engage Cooling Pump")
        if not self.hw_pump and self.current_state == MTAState.ACTIVE:
            self.trigger_critical_safety_trip("Pump Offline", "line circulation dropped to zero during energy generation.")
        else:
            self.evaluate_hardware_matrix()

    @Slot()
    def evaluate_hardware_matrix(self):
        app_connected = self.chk_applicator.isChecked()
        pump_cover = self.chk_pump_cover.isChecked()
        
        if self.current_state == MTAState.ACTIVE:
            if not app_connected:
                return self.trigger_critical_safety_trip("Applicator Disconnected", "Sterile transmission applicator severed.")
            if not pump_cover:
                return self.trigger_critical_safety_trip("Pump Cover Fault", "Peristaltic pump cover unlatched.")

        if self.current_state in [MTAState.INITIALIZING, MTAState.CRITICAL_FAULT, MTAState.ABORTED, MTAState.COMPLETE]:
            return

        if app_connected and pump_cover and self.hw_pump:
            self.set_system_state(MTAState.READY)
            self.update_console("INFO", "All interlocks safe. Ready for ablation.")
        else:
            self.set_system_state(MTAState.STANDBY)
            if not app_connected:
                self.update_console("WARN", "Connect Applicator - Attach sterile cartridge.")
            elif not pump_cover:
                self.update_console("WARN", "Close Pump Cover - Latch peristaltic frame.")
            elif not self.hw_pump:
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

    # ==============================================================================
    # 7. ASYMPTOTIC POWER & MOVEMENT TIMING ENGINE
    # ==============================================================================
    @Slot()
    def handle_emission_master_press(self):
        if self.current_state == MTAState.READY:
            if self.set_time_seconds <= 0:
                return self.trigger_modal_notification("Time Not Set", "Configure active treatment time before starting emission.")

            self.set_system_state(MTAState.ACTIVE)
            self.update_console("INFO", "Microwave active. High frequency thermal energy flowing.")

            self.live_power = 0.0
            self.live_temp = 23.1
            self._thermal_warning_active = False

            self.master_timer.start()

        elif self.current_state == MTAState.ACTIVE:
            self.master_timer.stop()
            self.set_system_state(MTAState.ABORTED)
            self.trigger_modal_notification("Ablation Aborted", "Energy delivery terminated early by operator command.")
    
    def system_cleanup(self):
        """Resets hardware and UI to force a manual re-start for the next case."""
        if self.hw_pump:
            self.toggle_pump()
        
        self.chk_applicator.setChecked(False)
        self.chk_pump_cover.setChecked(True)
        
        self.live_power = 0.0
        self.live_temp = 23.1
        self._thermal_warning_active = False
        self.lbl_power_display.setText("0.0 W")
        self.lbl_temp_display.setText("23.1 °C")
        self.progress_ablation.setValue(0)
        
        self.set_system_state(MTAState.STANDBY)
        self.evaluate_hardware_matrix()
        self.update_console("INFO", "System reset. Ready for new patient setup.")

    @Slot()
    def process_system_tick(self):
        if self.current_state != MTAState.ACTIVE: return

        if not self.chk_applicator.isChecked() or not self.chk_pump_cover.isChecked() or not self.hw_pump:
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

        target_max_temp = 49.5 
        temp_range = target_max_temp - 23.1
        smooth_factor = 1.0 - math.exp(-2.5 * completion_ratio)
        self.live_temp = 23.1 + (temp_range * smooth_factor)
        self.lbl_temp_display.setText(f"{self.live_temp:.1f} °C")

        self.progress_ablation.setValue(int(completion_ratio * 100))
        rem_min = int(self.ms_remaining // 60000)
        rem_sec = int((self.ms_remaining % 60000) // 1000)
        self.lbl_time_display.setText(f"{rem_min}:{rem_sec:02d}")

        if self.live_temp >= 52.0:
            return self.trigger_critical_safety_trip("Thermal Overrun Fault", "loop line temperature crossed safe 52°C ceiling.")
        elif self.live_temp >= 48.0:
            self.lbl_temp_display.setStyleSheet("color: #EF4444;")
            if not self._thermal_warning_active:
                self._thermal_warning_active = True
                self.master_timer.stop()
                self.trigger_modal_notification(
                    "Thermal Warning",
                    "line temperature has crossed 48°C and is approaching the 52°C safety ceiling. Treatment will stop automatically if it reaches 52°C.")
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

# ==============================================================================
# 8. EXECUTION ENTRY DISPATCH
# ==============================================================================
if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    dashboard = MTAControlSystem()
    dashboard.show()
    sys.exit(app.exec())