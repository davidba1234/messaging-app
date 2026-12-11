# client/client.py
"""
Office Messenger — Client
Runs on each user's Windows PC.
"""

import sys
import os
import json
import html
import time
import socket
from datetime import datetime, timezone, timedelta
from pathlib import Path
import ctypes
import ctypes.wintypes

try:
    from zoneinfo import ZoneInfo
    AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
    def get_auckland_time(): return datetime.now(AUCKLAND_TZ)
except Exception:
    def get_auckland_time(): return datetime.now()

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QListWidget, QListWidgetItem, QTreeWidget, QTreeWidgetItem,
    QTextBrowser, QTextEdit, QPushButton,
    QLabel, QSystemTrayIcon, QMenu, QSplitter, QMessageBox, QDialog,
    QFrame, QLineEdit, QFormLayout, QAction
)
from PyQt5.QtCore import Qt, pyqtSignal, QThread, QTimer
from PyQt5.QtGui import (
    QIcon, QColor, QFont, QPixmap, QPainter, QKeyEvent, QCloseEvent,
)

import websocket  # pip install websocket-client


# ═══════════════════════════════════════════════════════════════
# Configuration
# ═══════════════════════════════════════════════════════════════

import configparser

CONFIG_FILE = Path.home() / "messenger_config.ini"

def load_config() -> str:
    if not CONFIG_FILE.exists():
        return ""
    config = configparser.ConfigParser()
    config.read(CONFIG_FILE)
    if config.has_section("Server"):
        return config.get("Server", "host", fallback="")
    return ""

def save_config(host: str):
    config = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        config.read(CONFIG_FILE)
    if not config.has_section("Server"):
        config.add_section("Server")
    config.set("Server", "host", host)
    with open(CONFIG_FILE, "w") as f:
        config.write(f)

def load_last_username() -> str:
    if not CONFIG_FILE.exists():
        return ""
    config = configparser.ConfigParser()
    config.read(CONFIG_FILE)
    if config.has_section("User"):
        return config.get("User", "last_name", fallback="")
    return ""

def save_last_username(name: str):
    config = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        config.read(CONFIG_FILE)
    if not config.has_section("User"):
        config.add_section("User")
    config.set("User", "last_name", name)
    with open(CONFIG_FILE, "w") as f:
        config.write(f)

import getpass
try:
    WIN_USERNAME = os.environ.get("USERNAME") or os.getlogin()
except OSError:
    WIN_USERNAME = getpass.getuser()

USERNAME = WIN_USERNAME

# Get the Windows Computer Name (e.g., "SURGERY-PC")
COMPUTER_NAME = socket.gethostname()

# The unique technical ID for the server
room_name = COMPUTER_NAME
UNIQUE_ID = f"{USERNAME}|{COMPUTER_NAME}|{WIN_USERNAME}"

DEFAULT_HOST = "messenger.katimed.co.nz"
SHARED_ACCOUNTS = {"reception", "admin", "nurse", "officenurse", "office"}

HOST = load_config() or DEFAULT_HOST
PORT = 8765

class LoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("User Login")
        self.setFixedSize(350, 150)
        
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("This is a shared workstation.\nPlease enter your name to log in."))
        
        form = QFormLayout()
        self.name_input = QLineEdit()
        self.name_input.setText(load_last_username())
        self.name_input.setPlaceholderText("e.g. Sarah")
        form.addRow("Your Name:", self.name_input)
        layout.addLayout(form)
        
        btn = QPushButton("Login")
        btn.clicked.connect(self.accept)
        layout.addWidget(btn)

    def get_name(self) -> str:
        return self.name_input.text().strip()

class ConfigDialog(QDialog):
    def __init__(self, parent=None, current_host: str = DEFAULT_HOST):
        super().__init__(parent)
        self.setWindowTitle("Change Server")
        self.setFixedSize(350, 150)
        
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Enter the Server IP or Hostname to connect."))
        
        form = QFormLayout()
        self.ip_input = QLineEdit()
        self.ip_input.setText(current_host or DEFAULT_HOST)
        self.ip_input.setPlaceholderText("e.g. messenger.katimed.co.nz")
        form.addRow("Server:", self.ip_input)
        layout.addLayout(form)
        
        btn = QPushButton("Save && Reconnect")
        btn.clicked.connect(self.accept)
        layout.addWidget(btn)

    def get_ip(self) -> str:
        return self.ip_input.text().strip()


# ═══════════════════════════════════════════════════════════════
# WebSocket background thread
# ═══════════════════════════════════════════════════════════════

class WebSocketThread(QThread):
    message_received = pyqtSignal(dict)
    connected        = pyqtSignal()
    disconnected     = pyqtSignal()
    session_replaced = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._ws: websocket.WebSocketApp | None = None
        self._running = True

    def run(self):
        import urllib.parse
        url = f"ws://{HOST}:{PORT}/ws/{urllib.parse.quote(UNIQUE_ID)}"
        while self._running:
            try:
                self._ws = websocket.WebSocketApp(
                    url,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_close=self._on_close,
                    on_error=self._on_error,
                )
                self._ws.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as e:
                print(f"WS error: {e}")

            if self._running:
                self.disconnected.emit()
                time.sleep(5)

    def _on_open(self, ws):
        self.connected.emit()

    def _on_message(self, ws, raw):
        try:
            data = json.loads(raw)
            if data.get("type") == "session_replaced":
                self._running = False
                msg = data.get("message", "Logged in from another location")
                self.session_replaced.emit(msg)
                return
            self.message_received.emit(data)
        except json.JSONDecodeError:
            pass

    def _on_close(self, ws, code, msg):
        self.disconnected.emit()

    def _on_error(self, ws, err):
        print(f"WS err: {err}")

    # Called from the MAIN thread — websocket-client's send() is thread-safe
    def send(self, payload: dict):
        if self._ws and self._ws.sock and self._ws.sock.connected:
            try:
                self._ws.send(json.dumps(payload))
            except Exception as e:
                print(f"Send err: {e}")

    def stop(self):
        self._running = False
        if self._ws:
            self._ws.close()





# ═══════════════════════════════════════════════════════════════
# Custom text input — Enter sends, Shift+Enter = new line
# ═══════════════════════════════════════════════════════════════

class MessageInput(QTextEdit):
    send_requested = pyqtSignal()

    def keyPressEvent(self, ev: QKeyEvent):
        if ev.key() in (Qt.Key_Return, Qt.Key_Enter):
            if ev.modifiers() & Qt.ShiftModifier:
                super().keyPressEvent(ev)
            else:
                self.send_requested.emit()
        else:
            super().keyPressEvent(ev)


# ═══════════════════════════════════════════════════════════════
# Popup notification dialog
# ═══════════════════════════════════════════════════════════════

class PopupNotification(QDialog):
    acknowledged  = pyqtSignal(int)      # message_id
    typing_reply  = pyqtSignal(int)      # message_id
    reply_clicked = pyqtSignal(str, str, int) # sender username, group_name, msg_id

    def __init__(self, sender: str, content: str, msg_id: int,
                 group_name: str = None, parent=None, main_window=None):
        super().__init__(parent)
        self.msg_id = msg_id
        self.sender = sender
        self.group_name = group_name
        self.main_window = main_window
        self.drag_position = None

        self.setWindowTitle("New Message")
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Dialog
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedWidth(380)

        lo = QVBoxLayout(self)
        lo.setContentsMargins(16, 14, 16, 14)

        # header
        hdr = f"📨  {group_name}" if group_name else "📨  Direct Message"
        h = QLabel(hdr)
        h.setFont(QFont("Segoe UI", 11, QFont.Bold))
        h.setStyleSheet("color:#1a73e8;")
        lo.addWidget(h)

        lo.addWidget(QLabel(f"From:  {sender}"))

        line = QFrame(); line.setFrameShape(QFrame.HLine)
        line.setStyleSheet("color:#ddd;")
        lo.addWidget(line)

        body = QLabel(content[:500])
        body.setWordWrap(True)
        body.setFont(QFont("Segoe UI", 10))
        body.setStyleSheet("padding:8px 0;")
        lo.addWidget(body)

        btns = QHBoxLayout()

        ack = QPushButton("✅ Acknowledge")
        ack.setStyleSheet(
            "QPushButton{background:#34a853;color:white;border:none;"
            "padding:8px 14px;border-radius:4px;font-weight:bold;}"
            "QPushButton:hover{background:#2d9249;}"
        )
        ack.clicked.connect(self._ack)
        btns.addWidget(ack)

        rep = QPushButton("💬 Reply")
        rep.setStyleSheet(
            "QPushButton{background:#1a73e8;color:white;border:none;"
            "padding:8px 14px;border-radius:4px;font-weight:bold;}"
            "QPushButton:hover{background:#1557b0;}"
        )
        rep.clicked.connect(self._reply)
        btns.addWidget(rep)

        dismiss = QPushButton("✕")
        dismiss.setFixedSize(30, 30)
        dismiss.setStyleSheet(
            "QPushButton{background:#aaa;color:white;border:none;"
            "border-radius:15px;font-weight:bold;}"
            "QPushButton:hover{background:#777;}"
        )
        dismiss.clicked.connect(self.close)
        btns.addWidget(dismiss)

        lo.addLayout(btns)

        self.setStyleSheet(
            "QDialog{background:white;border:2px solid #1a73e8;border-radius:10px;}"
        )
        #QTimer.singleShot(CFG.get("popup_duration_ms", 15000), self.close)

    def _ack(self):
        self.acknowledged.emit(self.msg_id)
        if self.main_window:
            self.main_window.select_contact(self.sender, activate=False)
        self.close()

    def _reply(self):
        self.typing_reply.emit(self.msg_id)
        self.reply_clicked.emit(self.sender, self.group_name or "", self.msg_id)
        self.close()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_position = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton and hasattr(self, 'drag_position') and self.drag_position is not None:
            self.move(event.globalPos() - self.drag_position)
            event.accept()


# ═══════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════
# Main Window
# ═══════════════════════════════════════════════════════════════

NOTIFY_FOR_THIS_SESSION = 0
WM_WTSSESSION_CHANGE = 0x02B1
WTS_CONSOLE_CONNECT = 0x1
WTS_CONSOLE_DISCONNECT = 0x2
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Office Messenger — {USERNAME}")
        self.setMinimumSize(900, 650)

        # state
        self.online_users: list[str] = []
        self.all_users:    list[str] = []
        self.groups:       list[str] = []
        self.locations:    dict[str, str] = {}
        self.categorized:  dict[str, list[str]] = {}
        self.current_chat: str | None = None
        self.chat_is_group = False
        self.current_reply_parent: int | None = None
        self._setting_reply_parent = False
        self.collapsed_threads: set[int] = set()
        self.dm_messages: list[dict] = []
        self.group_messages: list[dict] = []
        self.popups: list[PopupNotification] = []
        self._session_replaced = False

        self._build_ui()
        self._build_tray()
        self._start_ws()

    def showEvent(self, event):
        super().showEvent(event)
        self._register_session_notifications()

    # ── build UI ─────────────────────────────────────────────

    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        main = QHBoxLayout(root)
        main.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Horizontal)

        # LEFT — contact & group lists
        left = QWidget()
        left.setMinimumWidth(180)
        left.setMaximumWidth(270)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(8, 8, 4, 8)

        ll.addWidget(self._section_label("DIRECTORY"))
        
        # Switch User Button
        btn_layout = QHBoxLayout()
        self.switch_user_btn = QPushButton("Switch User")
        self.switch_user_btn.setStyleSheet("""
            QPushButton{background:#e0e0e0;color:#333;border:none;padding:6px;border-radius:4px;font-weight:bold;}
            QPushButton:hover{background:#d0d0d0;}
        """)
        self.switch_user_btn.clicked.connect(self._switch_user)
        btn_layout.addWidget(self.switch_user_btn)
        btn_layout.addStretch()
        ll.addLayout(btn_layout)
        
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemClicked.connect(self._tree_item_clicked)
        self.tree.itemChanged.connect(self._tree_item_checked)
        ll.addWidget(self.tree, stretch=1)

        left.setStyleSheet("background:#f7f8fa;")
        splitter.addWidget(left)

        # RIGHT — chat area
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(4, 8, 8, 8)

        self.chat_header = QLabel("Select a contact or check boxes to compose")
        self.chat_header.setFont(QFont("Segoe UI", 13, QFont.Bold))
        self.chat_header.setStyleSheet("padding:8px;color:#333;")
        rl.addWidget(self.chat_header)

        from PyQt5.QtWidgets import QTabWidget
        self.tabs = QTabWidget()
        
        self.dm_view = QTextBrowser()
        self.dm_view.setFont(QFont("Segoe UI", 10))
        self.dm_view.setOpenExternalLinks(False)
        self.dm_view.anchorClicked.connect(self._on_anchor_clicked)
        
        self.group_view = QTextBrowser()
        self.group_view.setFont(QFont("Segoe UI", 10))
        self.group_view.setOpenExternalLinks(False)
        self.group_view.anchorClicked.connect(self._on_anchor_clicked)
        
        self.tabs.addTab(self.dm_view, "Direct Messages")
        self.tabs.addTab(self.group_view, "Group Messages")
        rl.addWidget(self.tabs, stretch=1)

        # compose row
        compose = QVBoxLayout()
        compose.setSpacing(4)
        
        self.reply_indicator_widget = QWidget()
        ril = QHBoxLayout(self.reply_indicator_widget)
        ril.setContentsMargins(4, 0, 4, 0)
        self.reply_label = QLabel("")
        self.reply_label.setStyleSheet("color:#1a73e8; font-weight:bold; font-size:11px;")
        self.reply_cancel_btn = QPushButton("✕")
        self.reply_cancel_btn.setFixedSize(20, 20)
        self.reply_cancel_btn.setStyleSheet("QPushButton{background:#aaa;color:white;border:none;border-radius:10px;font-weight:bold;padding:0px;}QPushButton:hover{background:#ea4335;}")
        self.reply_cancel_btn.clicked.connect(self._cancel_reply)
        ril.addWidget(self.reply_label)
        ril.addWidget(self.reply_cancel_btn)
        ril.addStretch()
        self.reply_indicator_widget.hide()
        
        compose.addWidget(self.reply_indicator_widget)

        input_row = QHBoxLayout()
        self.msg_input = MessageInput()
        self.msg_input.setMaximumHeight(80)
        self.msg_input.setPlaceholderText(
            "Type a message…   (Enter → send · Shift+Enter → new line)"
        )
        self.msg_input.setFont(QFont("Segoe UI", 10))
        self.msg_input.send_requested.connect(self._send)
        input_row.addWidget(self.msg_input)

        bcol = QVBoxLayout()
        self.send_btn = QPushButton("Send  📤")
        self.send_btn.setFixedHeight(36)
        self.send_btn.clicked.connect(self._send)
        self.send_btn.setEnabled(False)
        bcol.addWidget(self.send_btn)


        input_row.addLayout(bcol)

        compose.addLayout(input_row)

        rl.addLayout(compose)

        self.status = QLabel("⏳ Connecting…")
        self.status.setFont(QFont("Segoe UI", 9))
        rl.addWidget(self.status)

        splitter.addWidget(right)
        splitter.setSizes([220, 680])
        main.addWidget(splitter)

        self.setStyleSheet("""
            QMainWindow{background:#fff;}
            QListWidget{border:1px solid #e0e0e0;border-radius:6px;outline:0;font-size:12px;}
            QListWidget::item{padding:8px 6px;border-bottom:1px solid #f0f0f0;}
            QListWidget::item:selected{background:#1a73e8;color:white;border-radius:4px;}
            QTextBrowser{border:1px solid #e0e0e0;border-radius:6px;padding:8px;background:#fafbfc;}
            QTextEdit{border:1px solid #e0e0e0;border-radius:6px;padding:6px;}
            QPushButton{background:#1a73e8;color:white;border:none;padding:8px 16px;
                        border-radius:6px;font-size:11px;font-weight:bold;}
            QPushButton:hover{background:#1557b0;}
            QPushButton:disabled{background:#b0b0b0;}
        """)

    @staticmethod
    def _section_label(text: str) -> QLabel:
        lb = QLabel(f"  {text}")
        lb.setFont(QFont("Segoe UI", 9, QFont.Bold))
        lb.setStyleSheet("color:#888;padding-top:4px;")
        return lb

    # ── system tray ──────────────────────────────────────────

    def _build_tray(self):
        px = QPixmap(32, 32)
        px.fill(QColor(0, 0, 0, 0))
        p = QPainter(px)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor("#1a73e8"))
        p.setPen(Qt.NoPen)
        p.drawEllipse(2, 2, 28, 28)
        p.setPen(QColor("white"))
        p.setFont(QFont("Segoe UI", 15, QFont.Bold))
        p.drawText(px.rect(), Qt.AlignCenter, "M")
        p.end()

        icon = QIcon(px)
        self.setWindowIcon(icon)

        self.tray = QSystemTrayIcon(icon, self)
        menu = QMenu()
        a1 = QAction("Open Messenger", self); a1.triggered.connect(self._raise)
        menu.addAction(a1)
        a_server = QAction("Change Server...", self); a_server.triggered.connect(self._change_server)
        menu.addAction(a_server)
        menu.addSeparator()
        a2 = QAction("Quit", self); a2.triggered.connect(self._quit)
        menu.addAction(a2)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda r: self._raise()
            if r in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger) else None
        )
        self.tray.setToolTip(f"Office Messenger — {USERNAME}")
        self.tray.show()

    def _refresh_tray(self):
        if hasattr(self, 'tray') and self.tray:
            self.tray.hide()
            self.tray.show()

    # ── websocket ────────────────────────────────────────────

    def _register_session_notifications(self):
        try:
            hwnd = int(self.winId())
            ctypes.windll.wtsapi32.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION)
        except Exception as e:
            print(f"Could not register session notification: {e}")

    def nativeEvent(self, eventType, message):
        try:
            addr = int(message)
            msg = ctypes.wintypes.MSG.from_address(addr)
            if msg.message == WM_WTSSESSION_CHANGE:
                event_type = msg.wParam
                if event_type in (WTS_SESSION_LOCK, WTS_CONSOLE_DISCONNECT):
                    self._on_session_suspended()
                elif event_type in (WTS_SESSION_UNLOCK, WTS_CONSOLE_CONNECT):
                    self._on_session_resumed()
        except Exception as e:
            pass
        return super().nativeEvent(eventType, message)

    def _on_session_suspended(self):
        self._session_locked = True
        if hasattr(self, 'ws') and self.ws:
            self.ws.stop()
            self.ws.wait(1000)
            self.ws = None
        if getattr(self, '_session_replaced', False):
            QApplication.quit()
            return
        self.status.setText("💤 Session Locked")
        self.status.setStyleSheet("color:#888;")

    def _on_session_resumed(self):
        self._session_locked = False
        self._refresh_tray()
        if not hasattr(self, 'ws') or not self.ws:
            self._start_ws()

    def _start_ws(self):
        self._session_replaced = False
        self.ws = WebSocketThread()
        self.ws.message_received.connect(self._on_msg)
        self.ws.connected.connect(lambda: self._set_conn(True))
        self.ws.disconnected.connect(lambda: self._set_conn(False))
        self.ws.session_replaced.connect(self._on_session_replaced)
        self.ws.start()

    def _set_conn(self, ok: bool):
        if getattr(self, '_session_locked', False):
            return
        if getattr(self, '_session_replaced', False):
            return
        if ok:
            self.status.setText("🟢  Connected")
            self.status.setStyleSheet("color:#34a853;")
            self.ws.send({"type": "history_request", "with_global": True})
            self._update_send_permission()
        else:
            self.status.setText("🔴  Disconnected — reconnecting…")
            self.status.setStyleSheet("color:#ea4335;")

    def _on_session_replaced(self, reason: str):
        self._session_replaced = True
        if getattr(self, '_session_locked', False):
            self._quit()
            return
        self.status.setText(f"⚠️ Disconnected — {reason}")
        self.status.setStyleSheet("color:#e67e22;font-weight:bold;")
        self._update_send_permission()
        self._refresh_tray()
        if hasattr(self, 'tray') and self.tray:
            self.tray.showMessage(
                "Office Messenger",
                f"Logged out on this PC ({reason}).\nClick 'Switch User' to log back in here.",
                QSystemTrayIcon.Warning,
                6000
            )

    # ── contact selection ────────────────────────────────────

    def _get_checked_users(self) -> list[str]:
        checked = []
        for i in range(1, self.tree.topLevelItemCount()):
            tli = self.tree.topLevelItem(i)
            for j in range(tli.childCount()):
                child = tli.child(j)
                if child.checkState(0) == Qt.Checked:
                    checked.append(child.data(0, Qt.UserRole))
        return checked

    def _tree_item_clicked(self, item: QTreeWidgetItem, col: int):
        import time
        if hasattr(self, '_last_checkbox_toggle_time') and time.time() - self._last_checkbox_toggle_time < 0.05:
            return
            
        modifiers = QApplication.keyboardModifiers()
        shift_pressed = bool(modifiers & Qt.ShiftModifier)

        self.tree.blockSignals(True)
        
        new_state = Qt.Checked if item.checkState(0) == Qt.Unchecked else Qt.Unchecked
        if not shift_pressed:
            new_state = Qt.Checked
            for i in range(self.tree.topLevelItemCount()):
                tli = self.tree.topLevelItem(i)
                tli.setCheckState(0, Qt.Unchecked)
                for j in range(tli.childCount()):
                    tli.child(j).setCheckState(0, Qt.Unchecked)
                
        if item.parent() is None and item.text(0) == "🌎 Send to Everyone":
            item.setCheckState(0, new_state)
            for i in range(1, self.tree.topLevelItemCount()):
                tli = self.tree.topLevelItem(i)
                tli.setCheckState(0, new_state)
                for j in range(tli.childCount()):
                    tli.child(j).setCheckState(0, new_state)
        else:
            item.setCheckState(0, new_state)
            if item.childCount() > 0:
                for j in range(item.childCount()):
                    item.child(j).setCheckState(0, new_state)
                    
            if item.parent() is not None:
                p = item.parent()
                all_checked = all(p.child(i).checkState(0) == Qt.Checked for i in range(p.childCount()))
                p.setCheckState(0, Qt.Checked if all_checked else Qt.Unchecked)
                    
        self.tree.blockSignals(False)
        self._update_ad_hoc_selection()

    def _tree_item_checked(self, item: QTreeWidgetItem, col: int):
        import time
        self._last_checkbox_toggle_time = time.time()
        
        modifiers = QApplication.keyboardModifiers()
        shift_pressed = bool(modifiers & Qt.ShiftModifier)
        
        self.tree.blockSignals(True)
        state = item.checkState(0)
        
        if not shift_pressed and state == Qt.Checked:
            for i in range(self.tree.topLevelItemCount()):
                tli = self.tree.topLevelItem(i)
                tli.setCheckState(0, Qt.Unchecked)
                for j in range(tli.childCount()):
                    tli.child(j).setCheckState(0, Qt.Unchecked)
            item.setCheckState(0, Qt.Checked)
        
        if item.parent() is None and item.text(0) == "🌎 Send to Everyone":
            for i in range(1, self.tree.topLevelItemCount()):
                tli = self.tree.topLevelItem(i)
                tli.setCheckState(0, state)
                for j in range(tli.childCount()):
                    tli.child(j).setCheckState(0, state)
        elif item.parent() is None:
            for i in range(item.childCount()):
                item.child(i).setCheckState(0, state)
        else:
            p = item.parent()
            all_checked = all(p.child(i).checkState(0) == Qt.Checked for i in range(p.childCount()))
            p.setCheckState(0, Qt.Checked if all_checked else Qt.Unchecked)

        self.tree.blockSignals(False)
        self._update_ad_hoc_selection()

    def _update_send_permission(self):
        if getattr(self, '_session_replaced', False):
            self.send_btn.setEnabled(False)
            self.msg_input.setEnabled(False)
            self.msg_input.setPlaceholderText("Session disconnected (active elsewhere). Use 'Switch User' to reconnect.")
            return
        if getattr(self, '_session_locked', False):
            self.send_btn.setEnabled(False)
            self.msg_input.setEnabled(False)
            self.msg_input.setPlaceholderText("Session locked.")
            return
        if self.chat_is_group:
            self.send_btn.setEnabled(True)
            self.msg_input.setEnabled(True)
            self.msg_input.setPlaceholderText("Type a message…   (Enter → send · Shift+Enter → new line)")
        elif self.current_chat:
            if "," in self.current_chat:
                self.send_btn.setEnabled(True)
                self.msg_input.setEnabled(True)
                self.msg_input.setPlaceholderText("Type a message…   (Enter → send · Shift+Enter → new line)")
            elif self.current_chat in self.online_users or any((u.split("|")[0] if "|" in u else u) == self.current_chat for u in self.online_users):
                self.send_btn.setEnabled(True)
                self.msg_input.setEnabled(True)
                self.msg_input.setPlaceholderText("Type a message…   (Enter → send · Shift+Enter → new line)")
            else:
                self.send_btn.setEnabled(False)
                self.msg_input.setEnabled(False)
                self.msg_input.setPlaceholderText("User is offline. You cannot send them messages.")

    def _update_ad_hoc_selection(self):
        checked_full_ids = self._get_checked_users()
        
        if not checked_full_ids:
            self.chat_header.setText("Select a contact or check boxes to compose")
            self.current_chat = None
            self.chat_is_group = False
            self.send_btn.setEnabled(False)
            self.msg_input.setEnabled(False)
            if not self._setting_reply_parent:
                self._set_reply_parent(None)
            return

        if not self._setting_reply_parent:
            self._set_reply_parent(None)
        
        if len(checked_full_ids) == 1:
            full_id = checked_full_ids[0]
            self.current_chat = full_id
            self.chat_is_group = False
            username = full_id.split("|")[0] if "|" in full_id else full_id
            dot = "🟢" if full_id in self.online_users else "⚪"
            self.chat_header.setText(f"{dot} Compose: {username}")
            self._update_send_permission()
            return
            
        logic_ids = [u.split("|")[0] if "|" in u else u for u in checked_full_ids]
        
        cat_match = None
        for i in range(1, self.tree.topLevelItemCount()):
            cat_item = self.tree.topLevelItem(i)
            cat_name = cat_item.data(0, Qt.UserRole).split(":")[1] if cat_item.data(0, Qt.UserRole) else ""
            cat_children = [cat_item.child(j).data(0, Qt.UserRole) for j in range(cat_item.childCount())]
            if set(cat_children) == set(checked_full_ids) and len(cat_children) > 0:
                cat_match = cat_name
                break
                
        total_users_in_tree = sum(self.tree.topLevelItem(i).childCount() for i in range(1, self.tree.topLevelItemCount()))
        if len(checked_full_ids) == total_users_in_tree and total_users_in_tree > 0:
            cat_match = "Everyone"
        
        if cat_match:
            self.current_chat = cat_match
            self.chat_is_group = True
            self.chat_header.setText(f"👥 Compose to Group: {cat_match}")
        else:
            sorted_logic = sorted(set(logic_ids))
            self.current_chat = ",".join(sorted_logic)
            self.chat_is_group = False
            if len(sorted_logic) <= 3:
                self.chat_header.setText(f"📨 Compose Directed: {', '.join(sorted_logic)}")
            else:
                self.chat_header.setText(f"📨 Compose Directed: {len(sorted_logic)} recipients")
            
        self._update_send_permission()

    def _cancel_reply(self):
        self._set_reply_parent(None)

    def _set_reply_parent(self, msg_id: int = None):
        self.current_reply_parent = msg_id
        if msg_id is None:
            self.reply_indicator_widget.hide()
            self.send_btn.setText("New Thread  📤" if self.chat_is_group else "Send  📤")
            self.tree.setEnabled(True)
            self.switch_user_btn.setEnabled(True)
            self._update_send_permission()
        else:
            self._setting_reply_parent = True
            try:
                orig = next((m for m in self.dm_messages + self.group_messages if m["id"] == msg_id), None)
                sender = orig["sender"] if orig else "thread"
                if "|" in sender: sender = sender.split("|", 1)[0]
                self.reply_label.setText(f"Replying to {sender}'s thread")
                self.reply_indicator_widget.show()
                self.send_btn.setText("Reply  📤")
                self.msg_input.setFocus()

                # Switch view and select target contact/group
                if orig:
                    grp = orig.get("group_name")
                    if grp:
                        self.select_group(grp)
                        self.tabs.setCurrentIndex(1)
                    else:
                        orig_sender = orig["sender"]
                        self.select_contact(orig_sender, activate=False)
                        self.tabs.setCurrentIndex(0)
            finally:
                self._setting_reply_parent = False

            self.tree.setEnabled(False)
            self.switch_user_btn.setEnabled(False)
            
    def _on_anchor_clicked(self, url):
        target = url.toString()
        if target.startswith("reply:"):
            msg_id = int(target.split(":")[1])
            self._set_reply_parent(msg_id)
        elif target.startswith("toggle:"):
            msg_id = int(target.split(":")[1])
            if msg_id in self.collapsed_threads:
                self.collapsed_threads.remove(msg_id)
            else:
                self.collapsed_threads.add(msg_id)
            self._render_chat(self.dm_view, self.dm_messages)
            self._render_chat(self.group_view, self.group_messages)

    # ── sending ──────────────────────────────────────────────

    def _send(self):
        text = self.msg_input.toPlainText().strip()
        if not text or not self.current_chat:
            return

        payload = {"type": "message", "content": text}
        if self.chat_is_group:
            payload["group_name"] = self.current_chat
            payload["recipient"] = None
        else:
            payload["recipient"] = self.current_chat
            payload["group_name"] = None

        if self.current_reply_parent:
            payload["parent_id"] = self.current_reply_parent

        self.ws.send(payload)
        
        fake_msg = {
            "id": int(time.time() * 1000) * -1,
            "sender": UNIQUE_ID,
            "content": text,
            "recipient": self.current_chat if not self.chat_is_group else None,
            "group_name": self.current_chat if self.chat_is_group else None,
            "timestamp": get_auckland_time().isoformat(),
            "parent_id": self.current_reply_parent
        }
        if self.chat_is_group:
            self.group_messages.append(fake_msg)
            self._render_chat(self.group_view, self.group_messages)
        else:
            self.dm_messages.append(fake_msg)
            self._render_chat(self.dm_view, self.dm_messages)

        self.msg_input.clear()
        self._set_reply_parent(None)



    # ── incoming server messages ─────────────────────────────

    def _on_msg(self, data: dict):
        t = data.get("type")

        if t == "user_list":
            self._refresh_lists(data)

        elif t == "message":
            self._on_incoming(data)

        elif t == "message_sent":
            st = data.get("status", "sent")
            if st == "delivered":
                label = "✓✓ Sent but not yet seen"
            elif st == "queued":
                label = "📥 Queued (recipient offline)"
            elif st == "acknowledged":
                label = "✅ Acknowledged"
            else:
                label = "✓ Sent"
            self.status.setText(label)

        elif t == "status_update":
            by = data.get("acknowledged_by", "")
            st = data.get("status", "")
            
            # Since chat view is global, we don't mute notifications easily.
            icons = {"delivered": "✓✓ Sent but not yet seen",
                     "acknowledged": f"✅ Acknowledged by {by}",
                     "typing_reply": f"✍️ {by} is typing a reply"}
            self.status.setText(icons.get(st, st))

        elif t == "global_history_response":
            self.dm_messages = data.get("direct_messages", [])
            self.group_messages = data.get("group_messages", [])
            self._render_chat(self.dm_view, self.dm_messages)
            self._render_chat(self.group_view, self.group_messages)

    def _refresh_lists(self, data: dict):
        self.online_users = data.get("online_users", [])
        self.all_users    = data.get("all_users", [])
        self.groups       = data.get("groups", [])
        self.locations    = {k.lower(): v for k, v in data.get("locations", {}).items()}
        self.categorized  = data.get("categorized_users", {})

        checked_users = self._get_checked_users()

        self.tree.blockSignals(True)
        self.tree.clear()

        # Send to Everyone node
        everyone = QTreeWidgetItem(["🌎 Send to Everyone"])
        everyone.setFlags(everyone.flags() | Qt.ItemIsUserCheckable)
        everyone.setCheckState(0, Qt.Unchecked)
        self.tree.addTopLevelItem(everyone)

        cats = ["Doctors", "Nurses", "Admin", "Management"]
        inserted_logic_ids = set()
        
        def _matches_user(full_id: str, target_logic: str) -> bool:
            parts = full_id.split("|")
            if parts[0].lower() == target_logic.lower():
                return True
            if len(parts) > 2 and parts[2].lower() in SHARED_ACCOUNTS and parts[2].lower() == target_logic.lower():
                return True
            return False

        for cat in cats + ["Other"]:
            if cat == "Other":
                other_logic_ids = set()
                cat_users = []
                for u in self.online_users:
                    l_id = (u.split("|")[0] if "|" in u else u)
                    win = (u.split("|")[2] if len(u.split("|")) > 2 else "")
                    in_shared_group = win.lower() in SHARED_ACCOUNTS and win.lower() in inserted_logic_ids

                    if l_id.lower() not in inserted_logic_ids and not in_shared_group and l_id.lower() not in other_logic_ids:
                        other_logic_ids.add(l_id.lower())
                        cat_users.append(l_id)
            else:
                cat_users = next((v for k, v in self.categorized.items() if k.lower() == cat.lower()), [])
                if not cat_users and cat not in ["Doctors", "Nurses", "Admin"]: continue
                for c in cat_users:
                    inserted_logic_ids.add(c.lower())
                
            matching_full_ids = []
            for logic in cat_users:
                online_matches = [u for u in self.online_users if _matches_user(u, logic)]

                if online_matches:
                    matching_full_ids.extend(online_matches)
                else:
                    offline_match = next((u for u in self.all_users if _matches_user(u, logic)), None)
                    matching_full_ids.append(offline_match if offline_match else logic)

            display_cat = cat
            cat_item = QTreeWidgetItem([f"📁 {display_cat}"])
            cat_item.setData(0, Qt.UserRole, f"CAT:{display_cat}")
            cat_item.setFlags(cat_item.flags() | Qt.ItemIsUserCheckable)
            cat_item.setCheckState(0, Qt.Unchecked)
            
            all_children_checked = True and len(matching_full_ids) > 0
            filtered_full_ids = [u for u in matching_full_ids if u != UNIQUE_ID]
            
            for full_id in sorted(set(filtered_full_ids)):
                logic_id = full_id.split("|")[0] if "|" in full_id else full_id
                inserted_logic_ids.add(logic_id.lower())
                on = full_id in self.online_users
                
                if on:
                    pc_name = full_id.split("|")[1] if "|" in full_id else full_id
                    loc = self.locations.get(pc_name.lower(), pc_name)
                    display = f"🟢 {logic_id} ({loc})" if loc else f"🟢 {logic_id}"
                else:
                    display = f"⚪ {logic_id}"
                    
                it = QTreeWidgetItem([display])
                it.setData(0, Qt.UserRole, full_id)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                is_checked = full_id in checked_users
                it.setCheckState(0, Qt.Checked if is_checked else Qt.Unchecked)
                if not is_checked: all_children_checked = False
                
                if not on:
                    it.setForeground(0, QColor("#a0a0a0"))
                    font = it.font(0)
                    font.setItalic(True)
                    it.setFont(0, font)
                    
                cat_item.addChild(it)
                
            if filtered_full_ids or cat != "Other":
                self.tree.addTopLevelItem(cat_item)
                if all_children_checked and filtered_full_ids:
                    cat_item.setCheckState(0, Qt.Checked)
                cat_item.setExpanded(True)
            
        self.tree.blockSignals(False)
        self._update_send_permission()

    def _on_incoming(self, data: dict):
        sender_raw = data["sender"]
        content   = data["content"]
        msg_id    = data["id"]
        grp       = data.get("group_name")
        parent_id = data.get("parent_id")

        target_list = self.group_messages if grp else self.dm_messages
        target_view = self.group_view if grp else self.dm_view

        replaced = False
        sender_logic = sender_raw.split("|")[0] if "|" in sender_raw else sender_raw
        if sender_logic == USERNAME:
            for idx, msg in enumerate(target_list):
                if msg["id"] < 0 and msg["content"] == content and msg.get("parent_id") == parent_id:
                    target_list[idx] = data
                    replaced = True
                    break

        if not replaced:
            target_list.append(data)
            
        self._render_chat(target_view, target_list)
            
        if self.status.text() == f"✍️ {sender_raw} is typing a reply":
            self.status.setText("")
            
        self._popup(sender_raw, content, msg_id, grp)

    # ── chat rendering ───────────────────────────────────────

    def _render_chat(self, target_view: QTextBrowser, messages: list[dict]):
        target_view.clear()
        
        msg_by_id = {m["id"]: m for m in messages}
        roots = []
        children_map = {} 
        
        for m in messages:
            pid = m.get("parent_id")
            if not pid:
                roots.append(m)
            elif pid in msg_by_id:
                if pid not in children_map:
                    children_map[pid] = []
                children_map[pid].append(m)
            else:
                roots.append(m)

        html_blocks = []
        
        def get_ts(msg):
            return msg.get("timestamp", "")
            
        roots.sort(key=get_ts)
        
        def render_thread(msg, depth, root_id):
            child_list = []
            if msg["id"] in children_map:
                child_list = children_map[msg["id"]]
                
            has_children = len(child_list) > 0
            is_root = (depth == 0)
            
            html_blocks.append(self._format_msg(msg, depth=depth, has_children=has_children, root_id=root_id))
            
            if is_root and root_id in self.collapsed_threads:
                return
                
            child_list.sort(key=get_ts)
            for child in child_list:
                render_thread(child, min(depth + 1, 6), root_id)
        
        for root in roots:
            render_thread(root, 0, root["id"])
            
        target_view.setHtml("".join(html_blocks))
        sb = target_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _format_msg(self, m: dict, depth: int = 0, has_children: bool = False, root_id: int | None = None) -> str:
        mine = m["sender"].split("|")[0] == USERNAME
        ts = m.get("timestamp", "")
        time_str = get_auckland_time().strftime("%H:%M")
        if ts:
            try:
                time_str = datetime.fromisoformat(ts).strftime("%H:%M")
            except Exception:
                pass
        
        grp = m.get("group_name")
        sender_raw = m["sender"]
        
        if "|" in sender_raw:
            parts = sender_raw.split("|")
            sender_logic = parts[0]
            pc = parts[1] if len(parts) > 1 else sender_raw
            loc = self.locations.get(pc.lower(), pc)
            sender_name = f"{sender_logic} ({loc})" if loc else sender_logic
        else:
            sender_name = sender_raw

        name = "You" if mine else sender_name
        
        # Display Context Prefix (To: Recipient or [Group Name])
        context_prefix = ""
        if grp:
            context_prefix = f"<span style='color:#777; font-size:10px;'>[Group: {html.escape(grp)}]</span> "
        else:
            recipient = m.get("recipient", "")
            if recipient:
                context_prefix = f"<span style='color:#777; font-size:10px;'>[To: {html.escape(recipient)}]</span> "

        status = m.get("status", "")
        
        indent = depth > 0
        if mine:
            bg = "#e3f2fd" if indent else "#4caf50"
            fg = "black" if indent else "white"
        else:
            bg = "#f5f5f5" if indent else "#d4edda"
            fg = "black"
            
        align = "right"   if mine else "left"
        st    = {"sent":"✓","delivered":"✓✓","acknowledged":"✅","queued":"📥"}.get(status,"")
        safe  = html.escape(m["content"]).replace("\n", "<br>")
        
        shift = 50 if indent else 8
        margin = f"margin: 4px 8px 4px {shift}px;"
            
        max_w = "60%" if indent else "70%"
        
        controls = ""
        can_reply = not (depth == 0 and mine)
        if can_reply:
            controls += f'<a href="reply:{m["id"]}" style="text-decoration:none; color:#1a73e8; font-size:11px; margin-right:8px;">[Reply]</a> '
            
        if depth == 0 and has_children:
            is_collapsed = root_id in self.collapsed_threads
            sym = "[+]" if is_collapsed else "[-]"
            controls += f'<a href="toggle:{root_id}" style="text-decoration:none; color:#1a73e8; font-size:11px; margin-right:4px;">{sym}</a>'

        return f'''
        <div style="text-align:{align}; {margin}">
          <div style="display:inline-block;background:{bg};color:{fg};
                      padding:8px 14px;border-radius:14px;max-width:{max_w};
                      text-align:left;font-size:13px;">
            {context_prefix}<b style="font-size:11px;">{html.escape(name)}</b>
            <span style="font-size:9px;opacity:.7;"> {time_str}</span>
            <span style="margin-left:10px;">{controls}</span><br>
            {safe}
            <span style="font-size:9px;opacity:.7;"> {st}</span>
          </div>
        </div>'''

    # ── popup notifications ──────────────────────────────────

    def _popup(self, sender, content, msg_id, grp):
        # self.tray.showMessage(
        #     f"Message from {sender}" + (f" ({grp})" if grp else ""),
        #     content[:150],
        #     QSystemTrayIcon.Information, 5000,
        # )

        if len(self.popups) >= 3:
            # We already have 3 popups, just acknowledge silently for the UI
            # to prevent freezing, or leave it in the tray.
            return
            
        pop = PopupNotification(sender, content, msg_id, grp, main_window=self)
        pop.acknowledged.connect(
            lambda mid: self.ws.send({"type": "acknowledge", "message_id": mid})
        )
        pop.typing_reply.connect(
            lambda mid: self.ws.send({"type": "typing_reply", "message_id": mid})
        )
        pop.reply_clicked.connect(self._jump_to)

        screen = QApplication.primaryScreen().availableGeometry()
        offset = len(self.popups) * (pop.sizeHint().height() + 10)
        pop.move(screen.right() - pop.width() - 20,
                 screen.bottom() - pop.sizeHint().height() - 20 - offset)
        pop.show()
        pop.finished.connect(lambda: (
            self.popups.remove(pop) if pop in self.popups else None
        ))
        self.popups.append(pop)

    def select_contact(self, username, activate=True):
        found_item = None
        username_logic = username.split("|")[0] if "|" in username else username
        
        for i in range(1, self.tree.topLevelItemCount()):
            tli = self.tree.topLevelItem(i)
            for j in range(tli.childCount()):
                child = tli.child(j)
                child_role = child.data(0, Qt.UserRole)
                child_logic = child_role.split("|")[0] if child_role and "|" in child_role else child_role
                if (child_logic and child_logic.lower() == username_logic.lower()) or (child_role and child_role.lower() == username.lower()):
                    found_item = child
                    break
            if found_item: break
        
        if found_item:
            self.tree.setCurrentItem(found_item)
            self._tree_item_clicked(found_item, 0)
        
        if activate:
            self._raise()

    def select_ad_hoc(self, members: list[str]):
        # Uncheck everything first
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            tli = self.tree.topLevelItem(i)
            tli.setCheckState(0, Qt.Unchecked)
            for j in range(tli.childCount()):
                tli.child(j).setCheckState(0, Qt.Unchecked)
        
        # Check matching members
        for member in members:
            for i in range(1, self.tree.topLevelItemCount()):
                tli = self.tree.topLevelItem(i)
                for j in range(tli.childCount()):
                    child = tli.child(j)
                    child_role = child.data(0, Qt.UserRole)
                    child_logic = child_role.split("|")[0] if child_role and "|" in child_role else child_role
                    if child_logic and child_logic.lower() == member.lower():
                        child.setCheckState(0, Qt.Checked)
        self.tree.blockSignals(False)
        self._update_ad_hoc_selection()

    def select_group(self, group_name: str):
        if group_name.startswith("AdHoc|"):
            members = group_name.split("|")[1].split(",")
            self.select_ad_hoc(members)
            return
            
        found_item = None
        for i in range(self.tree.topLevelItemCount()):
            tli = self.tree.topLevelItem(i)
            if group_name.lower() == "everyone" and "everyone" in tli.text(0).lower():
                found_item = tli
                break
            tli_role = tli.data(0, Qt.UserRole)
            if tli_role and tli_role.startswith("CAT:"):
                tli_group = tli_role.split(":", 1)[1]
                if tli_group.lower() == group_name.lower():
                    found_item = tli
                    break
        if found_item:
            self.tree.setCurrentItem(found_item)
            self._tree_item_clicked(found_item, 0)

    def _jump_to(self, username: str, group_name: str = None, msg_id: int = None):
        if group_name:
            self.select_group(group_name)
        else:
            self.select_contact(username, activate=False)

        self._raise()
        if msg_id is not None:
            self._set_reply_parent(msg_id)
        else:
            self.msg_input.setFocus()

    # ── window management ────────────────────────────────────

    def _raise(self, from_external_launch: bool = False):
        self._refresh_tray()
        self.show()
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowMinimized | Qt.WindowActive)
            self.showNormal()
        # Briefly set WindowStaysOnTopHint if needed or use Windows API to bypass foreground lock
        try:
            hwnd = int(self.winId())
            ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE = 9
            ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        self.activateWindow()
        self.raise_()

        if getattr(self, '_session_replaced', False):
            if WIN_USERNAME.lower() in ('reception', 'admin', 'nurse', 'officenurse', 'office'):
                QTimer.singleShot(100, self._switch_user)
            elif from_external_launch:
                # Individual account re-launching the app on this PC: automatically reconnect here
                if hasattr(self, 'ws') and self.ws:
                    self.ws.stop()
                    self.ws.wait(1000)
                self._start_ws()

    def closeEvent(self, ev: QCloseEvent):
        ev.ignore()
        self.hide()
        self.tray.showMessage(
            "Office Messenger",
            "Still running — click the tray icon or launch the shortcut to open.",
            QSystemTrayIcon.Information, 3000,
        )

    def _quit(self):
        if hasattr(self, 'ws') and self.ws:
            self.ws.stop()
            self.ws.wait(3000)
        QApplication.quit()

    def _switch_user(self):
        global USERNAME, UNIQUE_ID, room_name
        
        dlg = LoginDialog(self)
        if dlg.exec() == QDialog.Accepted:
            new_name = dlg.get_name()
            if new_name:
                save_last_username(new_name)
                USERNAME = new_name
                UNIQUE_ID = f"{USERNAME}|{room_name}|{WIN_USERNAME}"
                
                # Update UI
                self.setWindowTitle(f"Office Messenger — {USERNAME}")
                self.tray.setToolTip(f"Office Messenger — {USERNAME}")
                
                # Restart WS
                if hasattr(self, 'ws') and self.ws:
                    self.ws.stop()
                    self.ws.wait()
                
                self.dm_messages.clear()
                self.group_messages.clear()
                self.dm_view.clear()
                self.group_view.clear()
                self._start_ws()

    def _change_server(self):
        global HOST
        dlg = ConfigDialog(self, current_host=HOST)
        if dlg.exec() == QDialog.Accepted:
            new_host = dlg.get_ip()
            if new_host and new_host != HOST:
                save_config(new_host)
                HOST = new_host
                if hasattr(self, 'ws') and self.ws:
                    self.ws.stop()
                    self.ws.wait()
                self._start_ws()


# ═══════════════════════════════════════════════════════════════
# Launch
# ═══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    app = QApplication(sys.argv)
    
    from PyQt5.QtCore import QSharedMemory
    from PyQt5.QtNetwork import QLocalServer, QLocalSocket

    ipc_key = f"OfficeMessengerApp_{WIN_USERNAME}"

    # First check if an instance is already listening and tell it to show its window
    probe_socket = QLocalSocket()
    probe_socket.connectToServer(ipc_key)
    if probe_socket.waitForConnected(500):
        probe_socket.write(b"SHOW")
        probe_socket.flush()
        probe_socket.waitForBytesWritten(500)
        probe_socket.disconnectFromServer()
        sys.exit(0)

    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Office Messenger")
    app.setStyle("Fusion")

    if "--server" in sys.argv:
        idx = sys.argv.index("--server")
        if idx + 1 < len(sys.argv) and sys.argv[idx + 1].strip():
            HOST = sys.argv[idx + 1].strip()

    # Fetch room name from server and update UNIQUE_ID
    room_name = COMPUTER_NAME
    if HOST:
        try:
            import urllib.request
            req = urllib.request.Request(f"http://{HOST}:{PORT}/locations", method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as r:
                import json
                locs = json.loads(r.read().decode())
                locs_lower = {k.lower(): v for k, v in locs.items()}
                room_name = locs_lower.get(COMPUTER_NAME.lower(), COMPUTER_NAME)
        except Exception as e:
            print(f"Could not load locations: {e}")
            
    if WIN_USERNAME.lower() in SHARED_ACCOUNTS:
        login = LoginDialog()
        if login.exec() == QDialog.Accepted:
            new_name = login.get_name()
            if new_name:
                save_last_username(new_name)
                USERNAME = new_name
            else:
                sys.exit(0)
        else:
            sys.exit(0)

    # Acquire single-instance lock & start local IPC server after dialogs succeed
    shared_mem = QSharedMemory(ipc_key)
    if not shared_mem.create(1):
        # If another instance started while a dialog was open, wake it up and exit
        retry_sock = QLocalSocket()
        retry_sock.connectToServer(ipc_key)
        if retry_sock.waitForConnected(500):
            retry_sock.write(b"SHOW")
            retry_sock.flush()
            retry_sock.waitForBytesWritten(500)
            retry_sock.disconnectFromServer()
            sys.exit(0)

    UNIQUE_ID = f"{USERNAME}|{room_name}|{WIN_USERNAME}"

    win = MainWindow()

    local_server = QLocalServer()
    QLocalServer.removeServer(ipc_key)
    local_server.listen(ipc_key)

    def _on_new_instance_connection():
        conn = local_server.nextPendingConnection()
        if conn:
            conn.waitForReadyRead(200)
            conn.close()
        win._raise(from_external_launch=True)

    local_server.newConnection.connect(_on_new_instance_connection)

    win.show()
    sys.exit(app.exec())