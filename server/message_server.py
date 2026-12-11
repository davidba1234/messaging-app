# server/server.py
"""
Office Messenger — Server
Run on your always-on server: python server.py
"""

import json
import sqlite3
import aiosqlite
import html
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
from typing import Optional
import logging
from logging.handlers import TimedRotatingFileHandler

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
import uvicorn


# ═══════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════

def get_logic_id(full_id: str) -> str:
    """Converts 'nurses|ROOM-101' -> 'nurses'"""
    if not full_id:
        return full_id
    return full_id.split('|')[0] if '|' in full_id else full_id


# ═══════════════════════════════════════════════════════════════
# Configuration
# ═══════════════════════════════════════════════════════════════

DATABASE_PATH = Path(__file__).parent / "messenger.db"
GROUPS_FILE   = Path(__file__).parent / "groups.json"
LOCATIONS_FILE = Path(__file__).parent / "locations.json"
HOST = "0.0.0.0"      # Listen on all interfaces
PORT = 8765

# Configure logging
LOG_FILE = Path(__file__).parent / "server.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        TimedRotatingFileHandler(LOG_FILE, when="D", interval=1, backupCount=7),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════
# Database Layer
# ═══════════════════════════════════════════════════════════════

def get_db():
    conn = sqlite3.connect(str(DATABASE_PATH))
    conn.row_factory = sqlite3.Row
    return conn

def get_db_async():
    return aiosqlite.connect(str(DATABASE_PATH))

def init_database():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            username     TEXT PRIMARY KEY,
            first_seen   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS messages (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            sender       TEXT NOT NULL,
            group_name   TEXT DEFAULT NULL,
            content      TEXT NOT NULL,
            timestamp    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        
        CREATE TABLE IF NOT EXISTS message_recipients (
            msg_id       INTEGER NOT NULL,
            recipient    TEXT NOT NULL,
            status       TEXT DEFAULT 'sent',
            FOREIGN KEY(msg_id) REFERENCES messages(id)
        );

        CREATE INDEX IF NOT EXISTS idx_msg_recipient
            ON message_recipients(recipient, status);

        CREATE INDEX IF NOT EXISTS idx_msg_conversation
            ON messages(sender, timestamp);
    """)
    
    try:
        conn.execute("ALTER TABLE messages ADD COLUMN parent_id INTEGER DEFAULT NULL")
    except sqlite3.OperationalError:
        pass # Column likely already exists
        
    # Normalize existing users rows to logical username (strip |room|win_user) and deduplicate
    rows = conn.execute("SELECT username, first_seen, last_seen FROM users").fetchall()
    if any("|" in r["username"] for r in rows) or len({r["username"].lower() for r in rows}) < len(rows):
        merged: dict[str, tuple[str, str, str]] = {}
        for r in rows:
            logic = get_logic_id(r["username"])
            if not logic:
                continue
            key = logic.lower()
            first_seen = r["first_seen"] or ""
            last_seen = r["last_seen"] or ""
            if key not in merged:
                merged[key] = (logic, first_seen, last_seen)
            else:
                prev_logic, prev_first, prev_last = merged[key]
                best_first = min(prev_first, first_seen) if (prev_first and first_seen) else (prev_first or first_seen)
                best_last = max(prev_last, last_seen) if (prev_last and last_seen) else (prev_last or last_seen)
                best_logic = logic if last_seen >= prev_last else prev_logic
                merged[key] = (best_logic, best_first, best_last)
        conn.execute("DELETE FROM users")
        conn.executemany(
            "INSERT INTO users (username, first_seen, last_seen) VALUES (?, ?, ?)",
            list(merged.values()),
        )

    conn.commit()
    conn.close()
    logger.info(f"[DB] Initialized at {DATABASE_PATH}")


async def db_register_user(username: str):
    logic_user = get_logic_id(username)
    if not logic_user:
        return
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        now = datetime.now(AUCKLAND_TZ).isoformat()
        await conn.execute("""
            INSERT INTO users (username, last_seen) VALUES (?, ?)
            ON CONFLICT(username) DO UPDATE SET last_seen = ?
        """, (logic_user, now, now))
        await conn.commit()


async def db_all_users() -> list[str]:
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT username FROM users ORDER BY username") as cursor:
            rows = await cursor.fetchall()
            return [r["username"] for r in rows]


async def db_save_message(sender: str, recipients: list[str], content: str,
                    group_name: Optional[str] = None, parent_id: Optional[int] = None) -> int:
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        now = datetime.now(AUCKLAND_TZ).isoformat()
        cursor = await conn.execute("""
            INSERT INTO messages (sender, group_name, content, timestamp, parent_id)
            VALUES (?, ?, ?, ?, ?)
        """, (sender, group_name, content, now, parent_id))
        msg_id = cursor.lastrowid
        
        await conn.executemany("""
            INSERT INTO message_recipients (msg_id, recipient, status)
            VALUES (?, ?, 'sent')
        """, [(msg_id, r) for r in recipients])
        
        await conn.commit()
        return msg_id


async def db_update_status(message_id: int, status: str, recipient: Optional[str] = None):
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        if recipient:
            await conn.execute("UPDATE message_recipients SET status = ? WHERE msg_id = ? AND recipient = ?", (status, message_id, recipient))
        else:
            await conn.execute("UPDATE message_recipients SET status = ? WHERE msg_id = ?", (status, message_id))
        await conn.commit()


async def db_get_message(message_id: int) -> Optional[dict]:
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def db_get_undelivered(username: str) -> list[dict]:
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("""
            SELECT m.id, m.sender, m.group_name, m.content, m.timestamp, m.parent_id, r.recipient, r.status
            FROM messages m
            JOIN message_recipients r ON m.id = r.msg_id
            WHERE r.recipient = ? AND r.status IN ('sent', 'queued')
            ORDER BY m.timestamp
        """, (username,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]


async def db_get_history(user1: str, user2: str, limit: int = 100) -> list[dict]:
    today_start = datetime.now(AUCKLAND_TZ).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("""
            SELECT m.id, m.sender, m.group_name, m.content, m.timestamp, m.parent_id, r.recipient, r.status
            FROM messages m
            JOIN message_recipients r ON m.id = r.msg_id
            WHERE ((m.sender=? AND r.recipient=?) OR (m.sender=? AND r.recipient=?))
              AND m.group_name IS NULL
              AND m.timestamp >= ?
            ORDER BY m.timestamp DESC
            LIMIT ?
        """, (user1, user2, user2, user1, today_start, limit)) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in reversed(rows)]


async def db_get_group_history(group_name: str, limit: int = 100) -> list[dict]:
    today_start = datetime.now(AUCKLAND_TZ).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("""
            SELECT id, sender, group_name, content, timestamp, parent_id
            FROM messages
            WHERE group_name = ? COLLATE NOCASE AND timestamp >= ?
            ORDER BY timestamp DESC
            LIMIT ?
        """, (group_name, today_start, limit)) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in reversed(rows)]


async def db_get_global_direct_history(username: str, limit: int = 500) -> list[dict]:
    today_start = datetime.now(AUCKLAND_TZ).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("""
            SELECT m.id, m.sender, m.group_name, m.content, m.timestamp, m.parent_id, GROUP_CONCAT(r.recipient) AS recipient
            FROM messages m
            JOIN message_recipients r ON m.id = r.msg_id
            WHERE (m.sender=? OR r.recipient=?)
              AND m.group_name IS NULL
              AND m.timestamp >= ?
            GROUP BY m.id
            ORDER BY m.timestamp DESC
            LIMIT ?
        """, (username, username, today_start, limit)) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in reversed(rows)]


async def db_get_global_group_history(logic_user: str, win_user: str = "", limit: int = 500) -> list[dict]:
    today_start = datetime.now(AUCKLAND_TZ).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    all_groups = get_groups()
    my_groups = ["Everyone"]
    for g_name, members in all_groups.items():
        if "*" in members or any(m.lower() == logic_user.lower() for m in members) or (win_user and any(m.lower() == win_user.lower() for m in members)):
            my_groups.append(g_name)
            
    async with get_db_async() as conn:
        conn.row_factory = aiosqlite.Row
        placeholders = ','.join('?' * len(my_groups))
        query = f"""
            SELECT m.id, m.sender, m.group_name, m.content, m.timestamp, m.parent_id
            FROM messages m
            LEFT JOIN message_recipients r ON m.id = r.msg_id
            WHERE m.timestamp >= ? AND m.group_name IS NOT NULL
              AND (
                 m.group_name IN ({placeholders}) COLLATE NOCASE
                 OR r.recipient = ? COLLATE NOCASE
                 OR m.sender = ? COLLATE NOCASE
              )
            GROUP BY m.id
            ORDER BY m.timestamp DESC
            LIMIT ?
        """
        params = [today_start] + my_groups + [logic_user, logic_user, limit]
        async with conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in reversed(rows)]



# ═══════════════════════════════════════════════════════════════
# Groups (loaded from JSON config file)
# ═══════════════════════════════════════════════════════════════

def get_groups():
    try:
        with open(GROUPS_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        print(f"Error reading groups: {e}")
        return {}


async def resolve_group_members(group_name: str) -> list[str]:
    if group_name.lower() == "everyone":
        all_users = await db_all_users()
        return list(set(get_logic_id(u) for u in all_users))
    groups = get_groups()
    matched_key = next((k for k in groups if k.lower() == group_name.lower()), None)
    if not matched_key:
        return []
    members = groups[matched_key]
    if "*" in members:
        all_users = await db_all_users()
        return list(set(get_logic_id(u) for u in all_users))      # Everyone
    return members


# ═══════════════════════════════════════════════════════════════
# Connection Manager — tracks every connected client
# ═══════════════════════════════════════════════════════════════

class ConnectionManager:
    def __init__(self):
        self.active: dict[str, WebSocket] = {}

    # ── connect / disconnect ─────────────────────────────────

    async def connect(self, username: str, ws: WebSocket):
        await ws.accept()
        
        logic_user = get_logic_id(username)
        parts = username.split("|")
        new_pc = parts[1] if len(parts) > 1 else "another workstation"

        # Check for multiple logins by logical username and close older connections
        existing_keys = [k for k in list(self.active.keys()) if get_logic_id(k).lower() == logic_user.lower()]
        for old_key in existing_keys:
            old_ws = self.active.pop(old_key, None)
            if old_ws:
                try:
                    await old_ws.send_json({
                        "type": "session_replaced",
                        "message": f"Logged in from {new_pc}"
                    })
                    await old_ws.close()
                except Exception:
                    pass
                logger.info(f"[!] Closed older connection {old_key} for logical user {logic_user}")
        
        self.active[username] = ws
        await db_register_user(username)
        logger.info(f"[+] {username} connected  ({len(self.active)} online)")
        await self.broadcast_user_list()
        await self._flush_queue(username)

    async def disconnect(self, username: str):
        if username in self.active:
            self.active.pop(username, None)
            logger.info(f"[-] {username} disconnected  ({len(self.active)} online)")
            await self.broadcast_user_list()

    # ── send helpers ─────────────────────────────────────────

    async def send_to(self, username: str, payload: dict) -> bool:
        ws = self.active.get(username)
        if ws:
            try:
                await ws.send_json(payload)
                return True
            except Exception:
                return False
        return False

    async def send_to_logic(self, logic_id: str, payload: dict, exclude_full_id: str = None) -> bool:
        sent = False
        for full_id, ws in list(self.active.items()):
            if get_logic_id(full_id) == logic_id and full_id != exclude_full_id:
                try:
                    await ws.send_json(payload)
                    sent = True
                except Exception:
                    pass
        return sent

    async def broadcast_user_list(self):
        all_users = await db_all_users()
        try:
            with open(LOCATIONS_FILE, "r") as f:
                locs = json.load(f)
        except Exception:
            locs = {}
        payload = {
            "type":         "user_list",
            "online_users": list(self.active.keys()),
            "all_users":    all_users,
            "groups":       list(get_groups().keys()),
            "categorized_users": get_groups(),
            "locations":    locs,
        }
        for ws in list(self.active.values()):
            try:
                await ws.send_json(payload)
            except Exception:
                pass

    async def _flush_queue(self, username: str):
        """Push every undelivered message to a user who just came online."""
        logic_user = get_logic_id(username)
        undelivered = await db_get_undelivered(logic_user)
        for msg in undelivered:
            ok = await self.send_to(username, {
                "type":       "message",
                "id":         msg["id"],
                "sender":     msg["sender"],
                "recipient":  msg["recipient"],
                "group_name": msg["group_name"],
                "content":    msg["content"],
                "timestamp":  msg["timestamp"],
                "parent_id":  msg["parent_id"],
            })
            if ok:
                await db_update_status(msg["id"], "delivered", logic_user)
                await self.send_to_logic(msg["sender"], {
                    "type":       "status_update",
                    "message_id": msg["id"],
                    "status":     "delivered",
                })


mgr = ConnectionManager()


# ═══════════════════════════════════════════════════════════════
# FastAPI app + WebSocket endpoint
# ═══════════════════════════════════════════════════════════════

app = FastAPI(title="Office Messenger Server")


@app.on_event("startup")
async def startup():
    init_database()
    get_groups()
    logger.info(f"Server listening on {HOST}:{PORT}")


@app.get("/health")
async def health():
    return {"status": "ok", "online": list(mgr.active.keys())}

@app.get("/locations")
async def serve_locations():
    try:
        with open(LOCATIONS_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error reading locations: {e}")
        return {}


@app.websocket("/ws/{username}")
async def ws_endpoint(websocket: WebSocket, username: str):
    await mgr.connect(username, websocket)
    try:
        while True:
            data = await websocket.receive_json()
            await route(username, data)
    except WebSocketDisconnect:
        await mgr.disconnect(username)
    except Exception as exc:
        try:
           await websocket.send_json({"type": "error", "message": "Invalid format or error"})
        except Exception:
           pass
        logger.exception(f"[!] Error ({username}): {exc}")
        await mgr.disconnect(username)


# ═══════════════════════════════════════════════════════════════
# Message routing
# ═══════════════════════════════════════════════════════════════

async def route(sender: str, data: dict):
    t = data.get("type")

    if t == "message":
        await _handle_message(sender, data)

    elif t == "acknowledge":
        await _handle_ack(sender, data)

    elif t == "typing_reply":
        await _handle_typing_reply(sender, data)

    elif t == "history_request":
        await _handle_history(sender, data)


async def _handle_message(sender: str, data: dict):
    content    = (data.get("content") or "").strip()
    group_name = data.get("group_name")
    recipient  = data.get("recipient")
    parent_id  = data.get("parent_id")
    if not content:
        return

    logic_sender = get_logic_id(sender)
    parts_sender = sender.split("|")
    win_user_sender = parts_sender[2] if len(parts_sender) > 2 else ""

    if group_name:
        current_groups = get_groups()
        canonical_group = next((k for k in current_groups if k.lower() == group_name.lower()), None)
        if group_name.lower() == "everyone":
            canonical_group = "Everyone"
            members = await resolve_group_members("Everyone")
        elif canonical_group:
            members = await resolve_group_members(canonical_group)
        elif group_name.startswith("AdHoc|"):
            canonical_group = group_name
            members = group_name.split("|")[1].split(",")
        else:
            logger.warning(f"[!] Unknown group message target: {group_name} from {sender}")
            await mgr.send_to(sender, {"type": "error", "message": f"Group '{group_name}' not found."})
            return

        group_name = canonical_group

        if True:
            # ── Group message → fan-out ──
            online_logic_ids = {get_logic_id(k) for k in mgr.active.keys()}
            
            # (Feature removed: We no longer auto-add the sender to the members list for live-syncing to other PCs, to prevent shared accounts popping up on every desk).
                
            # If this is a reply, we must include the original sender too so they can see replies
            if parent_id:
                orig_msg = await db_get_message(parent_id)
                if orig_msg:
                    orig_sender = orig_msg["sender"]
                    if orig_sender not in members:
                        members.append(orig_sender)

            # Ensure all base members are included so offline members get the message when they log in
            recipients = list(members)
            for active_full_id in mgr.active.keys():
                parts = active_full_id.split("|")
                logic_id = parts[0]
                win_user = parts[2] if len(parts) > 2 else ""
                
                # If this active connection matches a group member by logic_id or win_user, add their specific logic_id to recipients
                if any(logic_id.lower() == m.lower() for m in members) or (win_user and any(win_user.lower() == m.lower() for m in members)):
                    if logic_id not in recipients:
                        recipients.append(logic_id)
                    
            recipients = list(set(recipients))
            
            msg_id = await db_save_message(logic_sender, recipients, content, group_name, parent_id)
            
            # Send success confirmation to sender before broadcasting (if others exist)
            if not recipients:
                 await mgr.send_to(sender, {"type": "message_sent", "group_name": group_name, "status": "sent"})
                 return
                 
            # Check if the sender is a nurse (so they receive their own message back)
            nurses_group = next((v for k, v in get_groups().items() if k.lower() == "nurses"), [])
            nurses_lower = {n.lower() for n in nurses_group}
            nurses_lower.update({"nurse", "officenurse"})
            
            is_nurse_sender = (
                logic_sender.lower() in nurses_lower or 
                (win_user_sender and win_user_sender.lower() in nurses_lower)
            )
            
            exclude_id = None if is_nurse_sender else sender

            for member in recipients:
                ok = await mgr.send_to_logic(member, {
                    "type": "message", "id": msg_id,
                    "sender": sender,
                    "recipient": member,
                    "group_name": group_name, "content": content,
                    "timestamp": datetime.now(AUCKLAND_TZ).isoformat(),
                    "parent_id": parent_id,
                }, exclude_full_id=exclude_id)
                
                # Exclude the exact sending connection from being marked "delivered" if it's the sender
                if ok and (member != logic_sender or len(recipients) > 1):
                    await db_update_status(msg_id, "delivered", member)

            await mgr.send_to(sender, {
                "type": "message_sent", "group_name": group_name, "status": "sent"
            })

    elif recipient:
        # ── Direct message ──
        recipient_list = [r.strip() for r in recipient.split(",")] if "," in recipient else [recipient]
        logic_recipients = [get_logic_id(r) for r in recipient_list]
        
        # Save one message with all intended recipients
        msg_id = await db_save_message(logic_sender, logic_recipients, content, parent_id=parent_id)
        
        # Status checks will be updated based on logic delivery success
        for logic_rec in logic_recipients:
            ok = await mgr.send_to_logic(logic_rec, {
                "type": "message", "id": msg_id,
                "sender": sender,
                "recipient": logic_rec,
                "group_name": None, "content": content,
                "timestamp": datetime.now(AUCKLAND_TZ).isoformat(),
                "parent_id": parent_id,
            })
            status = "delivered" if ok else "queued"
            await db_update_status(msg_id, status, logic_rec)
        
        await mgr.send_to(sender, {
            "type": "message_sent", "message_id": msg_id,
            "recipient": logic_recipients[0] if len(logic_recipients) == 1 else "multiple",
            "status": "sent" if len(logic_recipients) > 1 else status,
        })


async def _handle_ack(sender: str, data: dict):
    msg_id = data.get("message_id")
    if not msg_id:
        return
    logic_sender = get_logic_id(sender)
    await db_update_status(msg_id, "acknowledged", logic_sender)
    msg = await db_get_message(msg_id)
    if msg:
        await mgr.send_to_logic(msg["sender"], {
            "type": "status_update",
            "message_id": msg_id,
            "status": "acknowledged",
            "acknowledged_by": logic_sender,
        })


async def _handle_typing_reply(sender: str, data: dict):
    msg_id = data.get("message_id")
    if not msg_id:
        return
    logic_sender = get_logic_id(sender)
    await db_update_status(msg_id, "acknowledged", logic_sender)
    msg = await db_get_message(msg_id)
    if msg:
        await mgr.send_to_logic(msg["sender"], {
            "type": "status_update",
            "message_id": msg_id,
            "status": "typing_reply",
            "acknowledged_by": logic_sender,
        })


async def _handle_history(sender: str, data: dict):
    parts = sender.split("|")
    logic_user = parts[0]
    win_user = parts[2] if len(parts) > 2 else ""
    
    if data.get("with_global"):
        dm_history = await db_get_global_direct_history(logic_user)
        group_history = await db_get_global_group_history(logic_user, win_user)
        await mgr.send_to(sender, {
            "type": "global_history_response",
            "direct_messages": dm_history,
            "group_messages": group_history,
        })
        return

    group = data.get("with_group")
    if group:
        current_groups = get_groups()
        canonical_group = next((k for k in current_groups if k.lower() == group.lower()), None)
        if group.lower() == "everyone":
            canonical_group = "Everyone"
            members = await resolve_group_members("Everyone")
        elif canonical_group:
            members = await resolve_group_members(canonical_group)
        elif group.startswith("AdHoc|"):
            canonical_group = group
            members = group.split("|")[1].split(",")
        else:
            canonical_group = None
            members = []
            
        if not canonical_group:
            return

        group = canonical_group
        is_member = any(m.lower() == logic_user.lower() for m in members) or (win_user and any(m.lower() == win_user.lower() for m in members))
        
        if not is_member:
            await mgr.send_to(sender, {
                "type":       "history_response",
                "with_group": group,
                "messages":   [{
                    "id": -1,
                    "sender": "System",
                    "group_name": group,
                    "content": "You are not a member of this group. Chat history is hidden.",
                    "timestamp": datetime.now(AUCKLAND_TZ).isoformat(),
                    "parent_id": None
                }],
            })
            return

        history = await db_get_group_history(group)
        await mgr.send_to(sender, {
            "type":       "history_response",
            "with_group": group,
            "messages":   history,
        })
        return

    other = data.get("with_user")
    if not other:
        return
    logic_other = get_logic_id(other)
    history = await db_get_history(logic_user, logic_other)
    await mgr.send_to(sender, {
        "type":      "history_response",
        "with_user": other,
        "messages":  history,
    })


# ═══════════════════════════════════════════════════════════════
# Run
# ═══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")