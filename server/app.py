"""Local MeshCore TCP bridge, persistent chat history and live event stream."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
import hashlib
import hmac
import json
import math
import secrets
import os
from pathlib import Path
import sqlite3
import time
import uuid
from types import SimpleNamespace
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from meshcore import EventType, MeshCore
from meshcore.tcp_cx import TCPConnection
from meshcore.packets import CommandType, PacketType
from pydantic import BaseModel, Field, SecretStr


FAVORITE_FLAG = 0x01
AUTO_ADD_FLAGS = {"replace_oldest": 0x01, "chat": 0x02, "repeater": 0x04, "room": 0x08, "sensor": 0x10}


class CompanionTCPConnection(TCPConnection):
    def set_reader(self, reader):
        self.message_reader = reader
        self.contact_mode = None
        super().set_reader(SimpleNamespace(handle_rx=self.read_frame))

    async def read_frame(self, frame):
        # meshcore_py decodes SELF_INFO's manual_add_contacts byte as a bool.
        # Keep the byte to read bit 0 and preserve the remaining bits on writes.
        if frame and frame[0] == PacketType.SELF_INFO.value:
            self.contact_mode = frame[47] if len(frame) > 47 else None
        await self.message_reader.handle_rx(frame)


def public(value):
    """JSON-safe payload without device PINs or channel secrets."""
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, dict):
        return {str(k): public(v) for k, v in value.items()
                if not any(s in str(k).lower() for s in ("secret", "private", "pin", "password"))}
    if isinstance(value, (list, tuple)):
        return [public(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def receive_path(payload):
    """Preserve only receive metadata; contact out_path is never an RX route."""
    count = payload.get("path_len")
    if count == 255:
        # Direct routing does not mean a zero-hop radio link.
        return {"routing": "direct", "hops": None, "path": None}
    if not isinstance(count, int) or not 0 <= count <= 63:
        return {"routing": "unknown", "hops": None, "path": None}
    result = {"routing": "flood", "hops": count, "path": [] if count == 0 else None}
    raw = payload.get("path")
    mode = payload.get("path_hash_mode")
    if isinstance(raw, str) and isinstance(mode, int) and 0 <= mode <= 2:
        width = (mode + 1) * 2
        if len(raw) == count * width and all(c in "0123456789abcdefABCDEF" for c in raw):
            result["path"] = [raw[i:i + width].lower() for i in range(0, len(raw), width)]
    return result


def channel_echo_key(channel_name, channel_hash, timestamp, message):
    return hashlib.sha256(json.dumps([channel_name, channel_hash, timestamp, message],
                                    ensure_ascii=False).encode()).hexdigest()


def channel_packet_key(payload):
    if payload.get("payload_type") != 5:
        return None
    if not isinstance(payload.get("message"), str) or not isinstance(payload.get("sender_timestamp"), int):
        return None
    if not isinstance(payload.get("chan_name"), str) or not isinstance(payload.get("chan_hash"), str):
        return None
    return channel_echo_key(payload["chan_name"], payload["chan_hash"], payload["sender_timestamp"], payload["message"])


def packet_scope(payload, known_scopes):
    """Match RX transport code against known names, never assume our TX scope.

    MeshCore TransportKeyStore.cpp: HMAC-SHA256(scope key, type + payload),
    truncated to a little-endian uint16, with 0/65535 reserved. A 16-bit match
    is only a candidate, not proof of the sender's configuration.
    """
    route = payload.get("route_type")
    if route in (1, 2):
        return {"status": "unscoped"}
    if route not in (0, 3):
        return {"status": "unknown"}
    raw = payload.get("transport_code")
    if not isinstance(raw, str) or len(raw) != 8 or any(c not in "0123456789abcdefABCDEF" for c in raw):
        return {"status": "unknown"}
    code = int.from_bytes(bytes.fromhex(raw)[:2], "little")
    result = {"status": "scoped", "code": f"0x{code:04X}", "candidates": []}
    if code in (0, 65535):
        result["status"] = "unknown"  # Reserved codes cannot identify a named scope.
        return result
    packet = payload.get("pkt_payload")
    kind = payload.get("payload_type")
    if not isinstance(packet, str) or not packet or len(packet) % 2 or any(c not in "0123456789abcdefABCDEF" for c in packet):
        return result
    if not isinstance(kind, int) or not 0 <= kind <= 15:
        return result
    data = bytes([kind]) + bytes.fromhex(packet)
    for name in sorted({s for s in known_scopes if isinstance(s, str) and s.startswith("#")}):
        key = hashlib.sha256(name.encode("utf-8")).digest()[:16]
        expected = int.from_bytes(hmac.new(key, data, hashlib.sha256).digest()[:2], "little")
        expected = max(1, min(65534, expected))
        if expected == code:
            result["candidates"].append(name)
    return result


def repeater_echo(payload):
    """Identify a decrypted channel echo and its last (audible) forwarding hop."""
    if payload.get("payload_type") != 5 or payload.get("route_type") not in (0, 1):
        return None
    count, size, path = payload.get("path_len"), payload.get("path_hash_size"), payload.get("path")
    if not isinstance(count, int) or not 1 <= count <= 63 or size not in (1, 2, 3):
        return None
    if not isinstance(path, str) or len(path) != count * size * 2 or any(c not in "0123456789abcdefABCDEF" for c in path):
        return None
    if not isinstance(payload.get("message"), str) or not isinstance(payload.get("sender_timestamp"), int):
        return None
    if not isinstance(payload.get("chan_name"), str) or not isinstance(payload.get("chan_hash"), str):
        return None
    key = channel_echo_key(payload["chan_name"], payload["chan_hash"], payload["sender_timestamp"], payload["message"])
    return key, path[-size * 2:].lower()


# Keep TRACE replies within the original 172-byte Companion frame budget.
TRACE_LIMITS = {size: min(63, 175 // size, 159 // (size + 1)) for size in (1, 2, 4, 8)}


def trace_path(setting, contacts):
    size = setting.hash_size
    path = []
    for value in setting.path:
        value = value.strip().lower()
        if len(value) == 64:
            contact = contacts.get(value)
            if not contact or contact.get("type") != 2:
                raise HTTPException(422, "Der Schlüssel gehört zu keinem bekannten Repeater.")
            value = value[:size * 2]
        if len(value) != size * 2 or any(c not in "0123456789abcdef" for c in value):
            raise HTTPException(422, f"Jede Repeater-ID muss {size * 2} Hexzeichen enthalten.")
        path.append(value)
    if setting.return_path:
        path += path[-2::-1]
    if not 1 <= len(path) <= TRACE_LIMITS[size]:
        raise HTTPException(422, f"TRACE erlaubt hier 1 bis {TRACE_LIMITS[size]} Hops einschließlich Rückweg.")
    return path


class Store:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, kind TEXT, target TEXT, direction TEXT,
                text TEXT, timestamp REAL, status TEXT, ack TEXT, fingerprint TEXT UNIQUE
            );
            CREATE INDEX IF NOT EXISTS conversation ON messages(kind, target, id);
            CREATE TABLE IF NOT EXISTS traces (id TEXT PRIMARY KEY, tag INTEGER UNIQUE, data TEXT);
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS manual_routes (target TEXT PRIMARY KEY, data TEXT NOT NULL);
        """)
        # Additive migration: existing chat history stays intact.
        if "reception" not in {row[1] for row in self.db.execute("PRAGMA table_info(messages)")}:
            with self.db:
                self.db.execute("ALTER TABLE messages ADD COLUMN reception TEXT")
        with self.db:
            if "echo_key" not in {row[1] for row in self.db.execute("PRAGMA table_info(messages)")}:
                self.db.execute("ALTER TABLE messages ADD COLUMN echo_key TEXT")
            self.db.execute("CREATE INDEX IF NOT EXISTS message_echo ON messages(echo_key)")
            self.db.execute("CREATE TABLE IF NOT EXISTS repeater_receipts (message_id INTEGER, hop TEXT, PRIMARY KEY(message_id, hop))")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(messages)")}
            for name, definition in (("tx_route", "TEXT"), ("tx_attempt", "INTEGER"), ("sender_key", "TEXT"), ("tx_mode", "TEXT"), ("tx_path", "TEXT")):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE messages ADD COLUMN {name} {definition}")
            self.db.execute("CREATE TABLE IF NOT EXISTS message_acks (message_id INTEGER, code TEXT, PRIMARY KEY(message_id, code))")
            self.db.execute("CREATE INDEX IF NOT EXISTS message_ack_code ON message_acks(code)")
            # A process restart must not silently restart radio transmissions.
            self.db.execute("UPDATE messages SET status='interrupted' WHERE status='sending'")

    def routes(self):
        return {row[0]: json.loads(row[1]) for row in self.db.execute("SELECT target,data FROM manual_routes")}

    def set_route(self, target, route):
        with self.db:
            if route is None:
                self.db.execute("DELETE FROM manual_routes WHERE target=?", (target,))
            else:
                self.db.execute("INSERT INTO manual_routes VALUES(?,?) ON CONFLICT(target) DO UPDATE SET data=excluded.data",
                                (target, json.dumps(route)))

    def save_trace(self, measurement):
        with self.db:
            self.db.execute("INSERT INTO traces VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                            (measurement["id"], measurement["tag"], json.dumps(measurement)))

    def traces(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT data FROM traces ORDER BY rowid DESC")]

    def save(self, kind, target, direction, text, timestamp, status, ack=None, reception=None, echo_key=None, sender_key=None):
        fingerprint = None
        if direction == "in":
            identity = [kind, target, text, timestamp]
            if kind == "room":
                identity.append(sender_key)
            fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO messages(kind,target,direction,text,timestamp,status,ack,fingerprint,reception,echo_key,sender_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (kind, target, direction, text, timestamp, status, ack, fingerprint,
                 json.dumps(reception) if reception is not None else None, echo_key, sender_key))
        return cursor.lastrowid if cursor.rowcount else None

    def history(self, kind, target, before=None):
        rows = self.db.execute(
            "SELECT *, (SELECT count(*) FROM repeater_receipts WHERE message_id=messages.id) AS repeater_count FROM messages WHERE kind=? AND target=? AND id<? ORDER BY id DESC LIMIT 100",
            (kind, target, before or 9223372036854775807)).fetchall()
        result = [dict(row) for row in reversed(rows)]
        receipts = {message["id"]: [] for message in result}
        if receipts:
            placeholders = ",".join("?" for _ in receipts)
            for mid, hop in self.db.execute(
                    f"SELECT message_id, hop FROM repeater_receipts WHERE message_id IN ({placeholders}) ORDER BY hop", tuple(receipts)):
                receipts[mid].append(hop)
        for message in result:
            message["repeater_hashes"] = receipts[message["id"]]
            message["reception"] = json.loads(message["reception"]) if message["reception"] else None
        return result

    def conversations(self):
        return [dict(row) for row in self.db.execute("""
            SELECT kind, target, MAX(id) AS latest_id,
                   MAX(CASE WHEN direction='in' THEN id ELSE 0 END) AS incoming_id,
                   MAX(timestamp) AS last_activity
            FROM messages GROUP BY kind, target
        """)]

    def record_repeater(self, key, hop):
        rows = self.db.execute("SELECT id FROM messages WHERE echo_key=? AND direction='out' AND kind='channel' LIMIT 2", (key,)).fetchall()
        if len(rows) != 1:
            return False  # Ambiguous identical transmissions cannot be attributed safely.
        mid = rows[0][0]
        known = [row[0] for row in self.db.execute("SELECT hop FROM repeater_receipts WHERE message_id=?", (mid,))]
        if any(hop.startswith(old) or old.startswith(hop) for old in known):
            return False  # Repeated echoes / overlapping short hashes count once.
        with self.db:
            self.db.execute("INSERT INTO repeater_receipts VALUES(?,?)", (mid, hop))
        return True

    def record_received_scope(self, key, scope):
        rows = self.db.execute(
            "SELECT id,reception FROM messages WHERE echo_key=? AND direction='in' AND kind='channel' LIMIT 2",
            (key,)).fetchall()
        if len(rows) != 1 or scope.get("status") == "unknown":
            return False
        reception = json.loads(rows[0]["reception"]) if rows[0]["reception"] else {}
        if reception.get("scope"):
            return False  # Keep the first observed scope, including across later relays.
        reception["scope"] = scope
        with self.db:
            self.db.execute("UPDATE messages SET reception=? WHERE id=?", (json.dumps(reception), rows[0]["id"]))
        return True

    def acknowledge(self, code):
        with self.db:
            self.db.execute("""UPDATE messages SET status='delivered' WHERE direction='out'
                AND (ack=? OR id IN (SELECT message_id FROM message_acks WHERE code=?))""", (code, code))

    def record_attempt(self, mid, code, route, attempt):
        with self.db:
            if code:
                self.db.execute("INSERT OR IGNORE INTO message_acks VALUES(?,?)", (mid, code))
            self.db.execute("""UPDATE messages SET ack=?, tx_route=?, tx_attempt=?,
                status=CASE WHEN status='delivered' THEN status ELSE 'sending' END WHERE id=?""",
                (code, route, attempt, mid))

    def delivered(self, mid):
        return self.db.execute("SELECT status FROM messages WHERE id=?", (mid,)).fetchone()[0] == "delivered"

    def finish_send(self, mid, status):
        with self.db:
            self.db.execute("UPDATE messages SET status=? WHERE id=? AND status!='delivered'", (status, mid))

    def archive_channel(self, index):
        # Slot numbers are reused by the radio; old messages must not become
        # the history of an unrelated channel occupying the same slot.
        with self.db:
            self.db.execute("UPDATE messages SET target=?, fingerprint=NULL WHERE kind='channel' AND target=?",
                            (f"archived:{index}:{uuid.uuid4().hex}", str(index)))

    def set_meta(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, json.dumps(value)))

    def get_meta(self, key, default):
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def terminal_settings(self):
        return self.get_meta("terminal_settings", {"revision": 0, "read": {}, "opened": {}})

    def update_terminal_settings(self, changes, legacy):
        current = self.terminal_settings()
        saved = {**current, "read": dict(current["read"]), "opened": dict(current["opened"])}
        for name in ("theme", "sort"):
            if name in changes:
                saved[name] = changes[name]
            elif name in legacy:
                saved.setdefault(name, legacy[name])
        for updates in (legacy, changes):
            for name in ("read", "opened"):
                for key, value in updates.get(name, {}).items():
                    if value > saved[name].get(key, 0):
                        if name == "read" and not self.has_incoming_message(key, value):
                            continue
                        saved[name][key] = value
        if saved != current:
            saved["revision"] += 1
            self.set_meta("terminal_settings", saved)
        return saved

    def has_incoming_message(self, key, message_id):
        try:
            _, _, kind, target, _ = json.loads(key)
        except (TypeError, ValueError):
            return False
        if kind not in ("channel", "dm", "room") or not isinstance(target, str):
            return False
        return self.db.execute(
            "SELECT 1 FROM messages WHERE id=? AND kind=? AND target=? AND direction='in'",
            (message_id, kind, target if kind == "channel" else target[:12]),
        ).fetchone() is not None


class Bridge:
    def __init__(self, store, host, port):
        self.store, self.host, self.port = store, host, port
        self.radio = None
        self.lock = asyncio.Lock()
        self.desired = False
        self.ready = False
        self.status = "offline"
        self.error = None
        self.channels = store.get_meta("channels", [])
        self.contacts = store.get_meta("contacts", {})
        self.contact_auto_add = None
        self.connection = None
        self.discovered = store.get_meta("discovered", {})
        self.trace_timers = {}
        for measurement in self.store.traces():
            if measurement["status"] in ("sending", "waiting"):
                measurement["status"] = "interrupted"
                self.store.save_trace(measurement)
        self.info = {}
        self.device = {}
        self.stats = {}
        self.default_scope = None
        self.scope_supported = False
        self.channel_scopes = store.get_meta("channel_scopes", {})
        self.known_scopes = store.get_meta("known_scopes", [])
        self.channel_keys = {}  # Memory only; never included in snapshots, logs or metadata.
        self.channel_hashes = {}
        self.channel_names = {}
        self.recent_echoes = deque(maxlen=300)
        self.recent_scopes = deque(maxlen=300)
        self.events = deque(maxlen=300)
        self.last_hops = {}
        self.acks = deque(maxlen=200)
        self.listeners = set()
        self.task = None
        self.pending_dms = {}
        self.dm_wakeups = {}
        self.repeaters = {}
        self.rooms = {}
        self.auth = None
        self.room_sends = {}
        self.room_timestamps = {}
        self.dm_targets = {}
        self.route_status = {}
        self.path_revision = 0

    def snapshot(self):
        self.prune_last_hops()
        return public(dict(status=self.status, error=self.error, host=self.host, port=self.port,
                           channels=self.channels, contacts=self.contacts, contact_auto_add=self.contact_auto_add,
                           discovered=self.discovered, info=self.info,
                           device=self.device, stats=self.stats, events=list(self.events), last_hops=self.last_hops,
                           repeaters=self.repeaters, traces=self.store.traces(), trace_limits=TRACE_LIMITS,
                           conversations=self.store.conversations(), routes=self.store.routes(), route_status=self.route_status,
                           rooms={key: {**room, "pending_send": key in self.room_sends} for key, room in self.rooms.items()},
                           scopes={"default": self.default_scope, "supported": self.scope_supported,
                                   "channels": self.channel_scopes, "known": self.known_scopes}))

    def emit(self, event, payload):
        if event == "message":
            payload = {**payload, "conversations": self.store.conversations()}
        for queue in tuple(self.listeners):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait({"event": event, "data": public(payload)})

    def changed(self):
        self.emit("state", self.snapshot())

    def prune_last_hops(self):
        cutoff = time.time() - 300
        self.last_hops = {key: value for key, value in self.last_hops.items() if value["time"] > cutoff}

    def log(self, kind, payload):
        event = {"time": time.time(), "type": kind, "payload": public(payload)}
        self.prune_last_hops()
        p = event["payload"]
        count, size, path = p.get("path_len"), p.get("path_hash_size"), p.get("path")
        if (kind == "RX_LOG_DATA" and p.get("route_type") in (0, 1) and p.get("payload_type") != 9
                and isinstance(count, int) and 1 <= count <= 63 and size in (1, 2, 3)
                and isinstance(path, str) and len(path) == count * size * 2
                and all(c in "0123456789abcdefABCDEF" for c in path)):
            self.last_hops[path[-size * 2:].lower()] = {
                "time": event["time"], "snr": p.get("snr", p.get("SNR")),
                "rssi": p.get("rssi", p.get("RSSI")),
            }
        if kind == "RX_LOG_DATA" and event["payload"].get("payload_type") == 5:
            event["payload"]["received_scope"] = packet_scope(event["payload"], self.scope_candidates())
            key = channel_packet_key(event["payload"])
            if key:
                scope = event["payload"]["received_scope"]
                self.recent_scopes.append((key, scope))
                if self.store.record_received_scope(key, scope):
                    self.emit("message", {"received_scope": True})
        self.events.append(event)
        self.emit("radio", event)

    async def on_event(self, event):
        if event.type == EventType.CLI_REPLY:
            # Local CLI output can contain credentials. Return only to its caller.
            return
        p = public(event.payload or {})
        name = event.type.name
        if name in ("DISCOVER_RESPONSE", "ADVERTISEMENT", "NEW_CONTACT") or (name == "RX_LOG_DATA" and p.get("payload_type") == 4):
            self.remember_discovery(name, p)
        if name == "DEVICE_INFO":
            self.device = p
        elif name.startswith("STATS_"):
            self.stats[name] = p
            self.changed()
        elif name == "CONTACT_MSG_RECV" and p.get("txt_type") == 1:
            prefix = p.get("pubkey_prefix")
            matches = [key for key in self.repeaters if prefix and key.startswith(prefix)]
            if len(matches) == 1:
                session = self.repeaters[matches[0]]
                session["replies"] = (session["replies"] + [{"time": time.time(), "text": p.get("text", "")}])[-50:]
                self.changed()
            # CLI replies may contain configuration secrets; keep them out of persistent chat/event logs.
        elif name in ("CONTACT_MSG_RECV", "CHANNEL_MSG_RECV"):
            kind = "channel" if name == "CHANNEL_MSG_RECV" else "dm"
            target = str(p["channel_idx"]) if kind == "channel" else p["pubkey_prefix"]
            sender_key = None
            if kind == "dm":
                room = any(k.startswith(target) and c.get("type") == 3 for k, c in self.contacts.items())
                if room or p.get("txt_type") == 2:
                    kind = "room"
                    sender_key = p.get("signature") if p.get("txt_type") == 2 else target
            key = None
            if kind == "channel" and target in self.channel_hashes and isinstance(p.get("sender_timestamp"), int):
                channel_name = self.channel_names.get(target)
                if channel_name is not None:
                    key = channel_echo_key(channel_name, self.channel_hashes[target], p["sender_timestamp"], p.get("text", ""))
            # DMs use the protocol's 6-byte prefix, including for unknown senders.
            mid = self.store.save(kind, target, "in", p.get("text", ""),
                                  p.get("sender_timestamp", time.time()), "received",
                                  reception=receive_path(p), echo_key=key, sender_key=sender_key)
            scope_updated = False
            if key:
                for packet_key, scope in self.recent_scopes:
                    if packet_key == key:
                        scope_updated = self.store.record_received_scope(key, scope) or scope_updated
            if kind in ("dm", "room") and not any(k.startswith(target) for k in self.contacts):
                self.contacts[target] = {"public_key": target, "adv_name": target, "type": 3 if kind == "room" else 1, "unknown": True}
                self.store.set_meta("contacts", self.contacts)
                self.changed()
            if mid or scope_updated:
                self.emit("message", {"kind": kind, "target": target})
            self.log(name, p)
        elif name in ("LOGIN_SUCCESS", "LOGIN_FAILED"):
            prefix = p.get("pubkey_prefix") or public(event.attributes).get("pubkey_prefix")
            auth = self.auth
            matches = [key for key in self.contacts if prefix and key.startswith(prefix)]
            if auth and not auth["done"].is_set() and matches == [auth["target"]]:
                self.finish_login(auth, "success" if name == "LOGIN_SUCCESS" else "rejected", p)
            self.log(name, p)
        elif name == "ACK":
            code = p.get("code") or public(event.attributes).get("code")
            if code:
                self.acks.append(code)
                self.store.acknowledge(code)
                for mid, wakeup in self.dm_wakeups.items():
                    if self.store.delivered(mid):
                        wakeup.set()
                self.emit("message", {"ack": code})
            self.log(name, p)
        elif name == "DISCONNECTED":
            self.ready = False
            self.interrupt_traces()
            self.invalidate_rooms()
            for task in self.pending_dms.values():
                task.cancel()
            self.status = "reconnecting" if self.desired else "offline"
            self.changed()
        elif name == "PATH_UPDATE":
            # Event callbacks must never acquire the command lock or write routes.
            self.path_revision += 1
            for status in self.route_status.values():
                if status.get("state") == "confirmed":
                    status["state"] = "stale"
            for key in self.contacts:
                if key not in self.store.routes():
                    self.route_status[key] = {"state": "stale"}
            self.log(name, p)
            self.changed()
        elif name in ("RX_LOG_DATA", "RAW_DATA", "ADVERTISEMENT", "NEW_CONTACT", "TRACE_DATA", "DISCOVER_RESPONSE", "CHANNEL_DATA_RECV"):
            if name == "RX_LOG_DATA" and (echo := repeater_echo(p)):
                self.recent_echoes.append(echo)
                if self.store.record_repeater(*echo):
                    self.emit("message", {"repeater_echo": True})
            self.log(name, p)
            if name == "TRACE_DATA":
                self.receive_trace(p)

    def remember_discovery(self, name, payload):
        key = payload.get("public_key") or payload.get("pubkey") or payload.get("adv_key")
        if not isinstance(key, str) or len(key) not in (16, 64) or any(c not in "0123456789abcdefABCDEF" for c in key):
            return
        key = key.lower()
        now = time.time()
        entry = self.discovered.setdefault(key, {"public_key": key, "first_seen": now, "sources": []})
        source = "DISCOVER" if name == "DISCOVER_RESPONSE" else "ADVERT"
        if source not in entry["sources"]:
            entry["sources"].append(source)
        entry["last_seen"] = now
        entry.setdefault("observations", {})[name] = {"time": now, "payload": payload}
        contact = {**self.contacts.get(key, {}), **(entry.get("contact") or {})}
        if name == "NEW_CONTACT":
            contact.update(payload)
        else:
            for field in ("adv_name", "adv_lat", "adv_lon"):
                if payload.get(field) is not None:
                    contact[field] = payload[field]
            if isinstance(payload.get("adv_timestamp"), int):
                contact["last_advert"] = payload["adv_timestamp"]
            kind = payload.get("node_type", payload.get("adv_type"))
            if kind in (1, 2, 3, 4):
                contact["type"] = kind
        contact["public_key"] = key
        entry["contact"] = contact
        self.store.set_meta("discovered", self.discovered)
        self.changed()

    def finish_trace(self, measurement, status):
        timer = self.trace_timers.pop(measurement["id"], None)
        if timer:
            timer.cancel()
        measurement["status"] = status
        self.store.save_trace(measurement)
        self.changed()

    def interrupt_traces(self):
        for measurement in self.store.traces():
            if measurement["status"] in ("sending", "waiting"):
                self.finish_trace(measurement, "interrupted")

    def expire_trace(self, trace_id):
        measurement = next((m for m in self.store.traces() if m["id"] == trace_id), None)
        if measurement and measurement["status"] == "waiting":
            self.finish_trace(measurement, "timeout")

    def receive_trace(self, payload):
        measurement = next((m for m in self.store.traces() if m["tag"] == payload.get("tag")
                            and m["auth"] == payload.get("auth")), None)
        if not measurement or measurement.get("received_at") or payload.get("flags") != measurement["flags"]:
            return
        nodes = payload.get("path", [])
        if not isinstance(nodes, list) or len(nodes) > len(measurement["path"]) + 1:
            return
        # Match by position, never by hash: a repeater may occur multiple times.
        for i, entry in enumerate(nodes):
            if not isinstance(entry, dict):
                return
            expected = measurement["path"][i] if i < len(measurement["path"]) else None
            if entry.get("hash") != expected:
                return
        values = [None] * (len(measurement["path"]) + 1)
        for i, entry in enumerate(nodes):
            snr = entry.get("snr")
            if type(snr) in (int, float) and math.isfinite(snr) and -32 <= snr <= 31.75:
                values[i] = snr
        measurement.update(snrs=values, received_at=time.time())
        self.finish_trace(measurement, "complete" if all(v is not None for v in values) else "partial")

    async def trace(self, setting):
        path = trace_path(setting, self.contacts)
        async with self.lock:
            self.require_ready()
            if not callable(getattr(self.radio.commands, "send_trace", None)):
                raise HTTPException(409, "Die Companion-Library unterstützt keine manuellen TRACE-Pfade.")
            tags = {m["tag"] for m in self.store.traces()}
            tag = secrets.randbits(32)
            while tag in tags:
                tag = secrets.randbits(32)
            names = []
            for hop in path:
                matches = [c.get("adv_name") for k, c in self.contacts.items()
                           if c.get("type") == 2 and k.startswith(hop)]
                names.append(matches[0] if len(matches) == 1 else None)
            measurement = dict(id=uuid.uuid4().hex, tag=tag, auth=0, flags=(1, 2, 4, 8).index(setting.hash_size),
                               timestamp=time.time(), path=path, names=names, snrs=[None] * (len(path) + 1),
                               status="sending", host=self.host, port=self.port,
                               companion=self.info.get("public_key"), return_path=setting.return_path)
            self.store.save_trace(measurement)
            self.changed()
            try:
                result = await self.command("send_trace", 0, tag, measurement["flags"], ",".join(path))
                if result.type != EventType.MSG_SENT:
                    raise RuntimeError("TRACE wurde vom Companion nicht als gesendet bestätigt.")
            except (RuntimeError, TimeoutError, ConnectionError) as exc:
                current = next(m for m in self.store.traces() if m["id"] == measurement["id"])
                if not current.get("received_at"):
                    current["error"] = str(exc) or "Companion-Timeout; Sendestatus unbekannt"
                    self.finish_trace(current, "unconfirmed")
                raise
            current = next(m for m in self.store.traces() if m["id"] == measurement["id"])
            if current["status"] == "sending":
                timeout = (result.payload or {}).get("suggested_timeout", 30000)
                timeout = max(1, min(float(timeout) / 1000, 3600))
                current.update(status="waiting", deadline=time.time() + timeout)
                self.store.save_trace(current)
                self.trace_timers[current["id"]] = asyncio.get_running_loop().call_later(timeout, self.expire_trace, current["id"])
            self.changed()
            return self.snapshot()

    async def discover(self):
        async with self.lock:
            self.require_ready()
            await self.command("send_node_discover_req", 0x1E, False)
            self.log("DISCOVER_SENT", {})
            return self.snapshot()

    async def save_discovered(self, key):
        async with self.lock:
            self.require_ready()
            entry = self.discovered.get(key)
            if not entry:
                raise HTTPException(404, "Gerät nicht in der Fundliste.")
            # Read first: never overwrite a contact's flags or route with discovery data.
            result = await self.command("get_contacts")
            self.contacts = public(result.payload)
            self.store.set_meta("contacts", self.contacts)
            if key not in self.contacts:
                contact = dict(entry.get("contact") or {})
                if len(key) != 64 or contact.get("type") not in (1, 2, 3, 4):
                    raise HTTPException(409, "Vollständiger Geräteschlüssel und Gerätetyp fehlen. Erneut DISCOVER senden oder ein ADVERT abwarten.")
                defaults = {"flags": 0, "out_path": "", "out_path_len": -1, "out_path_hash_mode": 0,
                            "last_advert": 0, "adv_lat": 0, "adv_lon": 0, "adv_name": key[:12]}
                contact = {**defaults, **contact, "public_key": key}
                contact["adv_name"] = contact["adv_name"].encode("utf-8")[:31].decode("utf-8", "ignore")
                await self.command("add_contact", contact)
                result = await self.command("get_contacts")
                self.contacts = public(result.payload)
                self.store.set_meta("contacts", self.contacts)
                if key not in self.contacts:
                    self.changed()
                    raise HTTPException(502, "Kontaktübernahme vom Companion nicht bestätigt. Bitte aktualisieren.")
            self.changed()
            return self.snapshot()

    async def raw_command(self, method, *args, route_guard=None, stop_event=None):
        async def invoke():
            if stop_event is not None and stop_event.is_set():
                return None
            if route_guard is not None:
                self.require_ready()
                if route_guard != self.path_revision:
                    raise RuntimeError("Pfad vor Versand geändert; kein Versand.")
            if method == "get_msg":
                # meshcore 2.3.14 decodes binary channel messages but omits
                # them from get_msg's expected replies. They also consume a
                # queue entry and must let the drain continue without timeout.
                return await self.radio.commands.send(b"\x0a", [
                    EventType.CONTACT_MSG_RECV, EventType.CHANNEL_MSG_RECV,
                    EventType.CHANNEL_DATA_RECV, EventType.ERROR, EventType.NO_MORE_MSGS,
                ])
            return await getattr(self.radio.commands, method)(*args)
        result = await asyncio.wait_for(invoke(), 10)
        if result is None and stop_event is not None and stop_event.is_set():
            return None
        if result is None or result.type == EventType.ERROR:
            raise RuntimeError(f"{method}: {public(result.payload) if result else 'Keine Antwort vom Companion'}")
        return result

    async def activate_route(self, target, route):
        # Called only within self.lock: no API command/retry can interleave.
        self.route_status[target] = {"state": "activating"}
        self.changed()
        try:
            if route["hash_size"] > 1:
                device = await self.raw_command("send_device_query")
                if device.payload.get("path_hash_mode") not in (0, 1, 2):
                    raise RuntimeError("Firmware bestätigt keine Mehrbyte-Pfade")
            # Refresh metadata: change_contact_path rewrites the whole contact.
            result = await self.raw_command("get_contacts")
            if result.type != EventType.CONTACTS:
                raise RuntimeError("Kontaktliste nicht bestätigt")
            contacts = public(result.payload)
            if len([key for key in contacts if key.startswith(target[:12])]) != 1:
                raise RuntimeError("Zielpräfix ist nicht eindeutig")
            contact = contacts.get(target)
            if not contact or contact.get("type") not in (1, 2, 3):
                raise RuntimeError("Zielkontakt fehlt im Companion")
            revision = self.path_revision
            result = await self.raw_command("change_contact_path", dict(contact), "".join(route["path"]), route["hash_size"] - 1)
            if result.type != EventType.OK:
                raise RuntimeError("Pfadänderung nicht bestätigt")
            result = await self.raw_command("get_contact_by_key", bytes.fromhex(target))
            actual = public(result.payload)
            if (result.type != EventType.NEXT_CONTACT or actual.get("public_key") != target
                    or actual.get("out_path") != "".join(route["path"])
                    or actual.get("out_path_len") != len(route["path"])
                    or actual.get("out_path_hash_mode") != route["hash_size"] - 1
                    or revision != self.path_revision):
                raise RuntimeError("DIRECT-Pfad nicht unverändert zurückgelesen")
            self.contacts[target] = actual
            self.route_status[target] = {"state": "confirmed", "path": route["path"],
                                         "hash_size": route["hash_size"], "time": time.time()}
        except (RuntimeError, TimeoutError, ConnectionError, AttributeError, KeyError) as exc:
            self.route_status[target] = {"state": "failed", "error": "Routenaktivierung fehlgeschlagen; kein Versand."}
            self.log("ROUTE_ACTIVATION_FAILED", {"target": target})
            raise RuntimeError("Manuelle DIRECT-Route konnte nicht bestätigt werden; kein Versand.") from exc
        finally:
            self.changed()

    async def command(self, method, *args):
        target, route = None, None
        if method in ("send_msg", "send_cmd", "send_login"):
            target = args[0].get("public_key") if isinstance(args[0], dict) else args[0]
            route = self.store.routes().get(target)
            if route:
                await self.activate_route(target, route)
        result = await self.raw_command(method, *args, route_guard=self.path_revision if route else None)
        if route:
            self.confirm_direct(target, result)
        return result

    def confirm_direct(self, target, result):
        # MSG_SENT confirms DIRECT/FLOOD, never the exact transmitted hops.
        status = self.route_status[target]
        confirmed = result.type == EventType.MSG_SENT and result.payload.get("type") == 0
        status["tx"] = "direct" if confirmed else "unconfirmed"
        if not confirmed:
            status.update(state="failed", error="Companion bestätigt keinen DIRECT-Versand; keine weiteren Versuche.")
        self.changed()
        if not confirmed:
            raise RuntimeError(status["error"])

    async def read_companion_contact(self, target):
        result = await self.raw_command("get_contact_by_key", bytes.fromhex(target))
        actual = public(result.payload)
        if result.type != EventType.NEXT_CONTACT or actual.get("public_key") != target:
            raise RuntimeError("Kontakt vom Companion nicht bestätigt.")
        return actual

    async def read_contact_route(self, target):
        actual = await self.read_companion_contact(target)
        self.contacts[target] = actual
        if target not in self.store.routes():
            self.route_status.pop(target, None)
        self.store.set_meta("contacts", self.contacts)
        self.changed()
        return actual

    async def reset_contact_route(self, target):
        try:
            result = await self.raw_command("reset_path", target)
            if result.type != EventType.OK:
                raise RuntimeError("Pfad-Reset nicht bestätigt.")
            actual = await self.read_contact_route(target)
            if actual.get("out_path_len") not in (-1, 255):
                raise RuntimeError("Companion hat keinen unbekannten Pfad bestätigt.")
        except (RuntimeError, TimeoutError, ConnectionError, AttributeError):
            self.route_status[target] = {"state": "failed", "error": "Pfad-Reset nicht bestätigt."}
            self.changed()
            raise RuntimeError("Pfad-Reset nicht bestätigt.") from None

    async def save_route(self, setting):
        target = setting.target.lower()
        async with self.lock:
            contact = self.contacts.get(target)
            if not contact or contact.get("unknown") or contact.get("type") not in (1, 2, 3):
                raise HTTPException(404, "Kein gespeicherter Chat-, Repeater- oder Roomserver-Kontakt.")
            if target in self.dm_targets.values() or (self.auth and self.auth["target"] == target):
                raise HTTPException(409, "Bitte laufende Sendeversuche abwarten.")
            route = None
            if setting.mode == "MANUAL":
                path = []
                for value in setting.path:
                    value = value.strip().lower()
                    if len(value) == 64:
                        if self.contacts.get(value, {}).get("type") != 2:
                            raise HTTPException(422, "Hop ist kein bekannter Repeater.")
                        value = value[:setting.hash_size * 2]
                    if len(value) != setting.hash_size * 2 or any(c not in "0123456789abcdef" for c in value):
                        raise HTTPException(422, "Ungültiges Repeater-Hash-Präfix.")
                    path.append(value)
                if not 1 <= len(path) <= min(63, 64 // setting.hash_size):
                    raise HTTPException(422, "DIRECT-Pfad: 1–63 Hops, höchstens 64 Pfad-Bytes.")
                warnings = [f"Mehrdeutiger Repeater-Hash: {hop}" for hop in dict.fromkeys(path)
                            if sum(key.startswith(hop) for key, c in self.contacts.items() if c.get("type") == 2) > 1]
                route = {"hash_size": setting.hash_size, "path": path, "warnings": warnings}
            if setting.mode == "AUTO" and target in self.store.routes():
                # A transition must clear the Companion's manual path before
                # advertising AUTO. Re-saving AUTO preserves learned paths.
                self.require_ready()
                await self.reset_contact_route(target)
            self.store.set_route(target, route)
            self.route_status.pop(target, None)
            self.changed()
            return self.snapshot()

    async def read_contacts(self):
        result = await self.command("get_contacts")
        self.contacts = public(result.payload)
        for key in self.contacts:
            if key not in self.store.routes():
                self.route_status.pop(key, None)
        self.store.set_meta("contacts", self.contacts)
        self.changed()

    async def save_contact_favorite(self, setting):
        key = setting.target.lower()
        async with self.lock:
            self.require_ready()
            contact = await self.read_companion_contact(key)
            flags = contact["flags"]
            updated = (flags & ~FAVORITE_FLAG) | int(setting.favorite)
            if updated != flags:
                # The firmware writes a whole contact. Use the freshly read
                # record so a cached route, name or other flags do not replace it.
                await self.command("change_contact_flags", dict(contact), updated)
                contact = await self.read_companion_contact(key)
            self.contacts[key] = contact
            self.store.set_meta("contacts", self.contacts)
            self.changed()
            if bool(contact["flags"] & FAVORITE_FLAG) != setting.favorite:
                raise HTTPException(502, "Favoritenstatus vom Companion nicht bestätigt.")
            return self.snapshot()

    async def change_contact(self, setting, remove=False):
        key = setting.target.lower()
        if not remove:
            name = setting.name.strip()
            if not name or len(name.encode("utf-8")) > 31 or any(ord(c) < 32 or ord(c) == 127 for c in name):
                raise HTTPException(422, "Der Name muss 1–31 UTF-8-Bytes lang sein und darf keine Steuerzeichen enthalten.")
        async with self.lock:
            self.require_ready()
            await self.read_contacts()
            if remove:
                # Keep retries and room login callbacks from using a deleted contact.
                pending = self.store.db.execute(
                    "SELECT 1 FROM messages WHERE target=? AND direction='out' AND status='sending' LIMIT 1",
                    (key[:12],)).fetchone()
                if pending or (self.auth and self.auth["target"] == key):
                    raise HTTPException(409, "Bitte den laufenden Versand oder die Roomserver-Anmeldung abwarten.")
                if key in self.contacts:
                    await self.command("remove_contact", key)
                await self.read_contacts()
                if key in self.contacts:
                    raise HTTPException(502, "Löschen vom Companion nicht bestätigt. Bitte aktualisieren.")
                self.rooms.pop(key, None)
            else:
                if key in self.contacts:
                    raise HTTPException(409, "Dieser Geräteschlüssel ist bereits im Kontaktbuch gespeichert.")
                contact = {"public_key": key, "adv_name": name, "type": setting.type,
                           "flags": 0, "out_path": "", "out_path_len": -1, "out_path_hash_mode": 0,
                           "last_advert": 0, "adv_lat": 0, "adv_lon": 0}
                await self.command("add_contact", contact)
                await self.read_contacts()
                saved = self.contacts.get(key, {})
                if saved.get("adv_name") != name or saved.get("type") != setting.type:
                    raise HTTPException(502, "Kontakt vom Companion nicht wie angefordert bestätigt. Bitte aktualisieren.")
            self.changed()
            return self.snapshot()

    async def refresh_locked(self):
        await self.read_device()
        await self.read_self_info()
        result = await self.command("get_contacts")
        self.contacts = public(result.payload)
        self.store.set_meta("contacts", self.contacts)
        await self.read_channels()
        try:
            await self.read_contact_auto_add()
        except (RuntimeError, TimeoutError):
            self.contact_auto_add = None
        try:
            await self.read_default_scope()
        except (RuntimeError, TimeoutError):
            self.default_scope, self.scope_supported = None, False
        self.changed()

    async def read_channels(self):
        channels = []
        slots = {}
        for index in range(min(int(self.device.get("max_channels", 8)), 256)):
            result = await self.command("get_channel", index)
            p = result.payload
            slots[index] = p
            if p.get("channel_name") or any(p.get("channel_secret", b"")):
                channels.append({"index": index, "name": p.get("channel_name") or ("Public" if index == 0 else f"Channel {index}")})
        current_names = {c["index"]: c["name"] for c in channels}
        for previous in self.channels:
            if current_names.get(previous["index"]) != previous["name"]:
                self.store.archive_channel(previous["index"])
                self.channel_scopes.pop(str(previous["index"]), None)
        self.store.set_meta("channel_scopes", self.channel_scopes)
        self.channels = channels
        self.channel_hashes = {str(i): hashlib.sha256(p["channel_secret"]).hexdigest()[:2]
                               for i, p in slots.items() if isinstance(p.get("channel_secret"), bytes)}
        self.channel_keys = {str(c["index"]): slots[c["index"]]["channel_secret"].hex()
                             for c in channels if isinstance(slots[c["index"]].get("channel_secret"), bytes)
                             and len(slots[c["index"]]["channel_secret"]) == 16}
        self.channel_names = {str(i): p.get("channel_name", "") for i, p in slots.items()}
        self.store.set_meta("channels", channels)
        self.changed()
        return slots

    async def drain_messages(self, limit):
        # Match meshcore's auto-fetch pacing: a backlog must not produce an
        # uninterrupted burst of requests to the Companion. Call under lock.
        for _ in range(limit):
            if (await self.command("get_msg")).type == EventType.NO_MORE_MSGS:
                return True
            await asyncio.sleep(.1)
        return False

    async def change_channel(self, setting, remove=False):
        name = normalize_channel(setting.name)
        async with self.lock:
            self.require_ready()
            slots = await self.read_channels()
            if remove:
                index = setting.index
                if index not in slots or slots[index].get("channel_name") != name:
                    raise HTTPException(409, "Channel wurde inzwischen geändert. Bitte aktualisieren.")
                expected_name, expected_secret = "", bytes(16)
            else:
                if any(p.get("channel_name") == name for p in slots.values()):
                    raise HTTPException(409, "Dieser Channel ist bereits im Companion gespeichert.")
                index = next((i for i, p in slots.items() if not p.get("channel_name") and p.get("channel_secret") == bytes(16)), None)
                if index is None:
                    raise HTTPException(409, "Im Companion ist kein freier Channel-Platz vorhanden.")
                expected_name = name
                expected_secret = hashlib.sha256(name.encode("utf-8")).digest()[:16]
            # Empty the device inbox before reusing slots, so buffered messages
            # cannot be assigned to a subsequently created channel.
            if not await self.drain_messages(1000):
                raise HTTPException(409, "Nachrichtenpuffer noch nicht leer. Bitte erneut versuchen.")
            try:
                await self.command("set_channel", index, expected_name, expected_secret)
                result = await self.command("get_channel", index)
                if result.payload.get("channel_name") != expected_name or result.payload.get("channel_secret") != expected_secret:
                    raise RuntimeError("Der Companion hat die Channel-Änderung nicht bestätigt.")
            except (RuntimeError, TimeoutError, ConnectionError):
                # A timed-out write may have reached the radio. Block sends
                # until the authoritative configuration is read again.
                self.ready, self.status = False, "reconnecting"
                self.changed()
                raise
            self.store.archive_channel(index)
            self.channel_hashes[str(index)] = hashlib.sha256(expected_secret).hexdigest()[:2]
            self.channel_keys.pop(str(index), None)
            if not remove:
                self.channel_keys[str(index)] = expected_secret.hex()
            self.channel_names[str(index)] = expected_name
            self.channel_scopes.pop(str(index), None)
            self.store.set_meta("channel_scopes", self.channel_scopes)
            self.channels = [c for c in self.channels if c["index"] != index]
            if not remove:
                self.channels.append({"index": index, "name": name})
                self.channels.sort(key=lambda c: c["index"])
            self.store.set_meta("channels", self.channels)
            self.log("CHANNEL_REMOVED" if remove else "CHANNEL_ADDED", {"index": index, "name": name})
            self.changed()
            return self.snapshot()

    async def companion_command(self, value):
        if (not value.strip() or len(value.encode("utf-8")) > 160
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise HTTPException(422, "Kommando: 1–160 UTF-8-Bytes, keine Zeilenumbrüche oder Steuerzeichen.")
        async with self.lock:
            self.require_ready()
            if int(self.device.get("fw ver", 0)) < 14:
                raise HTTPException(409, "Companion-CLI benötigt Firmware 1.18 oder neuer (Protokoll v14).")
            prefix = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(2)) + "|"
            try:
                # Firmware reflects the prefix only for at least two command characters.
                result = await self.command("run_cli_command", prefix + value.ljust(2))
            except (RuntimeError, TimeoutError, ConnectionError):
                raise HTTPException(502, "Keine CLI-Antwort. Ausführung unbestätigt; bei Neustart oder Ausschalten kann die Antwort ausbleiben.") from None
            text = result.payload.get("text")
            if result.type != EventType.CLI_REPLY or not isinstance(text, str) or not text.startswith(prefix):
                raise HTTPException(502, "Keine passende CLI-Antwort. Ausführung unbestätigt.")
            return {"text": text[len(prefix):]}

    async def read_device(self):
        result = await self.command("send_device_query")
        self.device = public(result.payload)

    async def read_self_info(self):
        if self.connection is not None:
            self.connection.contact_mode = None
        result = await self.command("send_appstart")
        self.info = public(result.payload)

    def contact_mode(self):
        if self.connection is not None:
            return self.connection.contact_mode
        return self.info.get("manual_add_contacts")

    async def read_contact_auto_add(self):
        mode = self.contact_mode()
        if type(mode) not in (int, bool):
            self.contact_auto_add = None
            return None
        result = await self.command("get_autoadd_config")
        flags = result.payload.get("config")
        hops = result.payload.get("max_hops")
        if (result.type != EventType.AUTOADD_CONFIG or type(flags) is not int or not 0 <= flags <= 255
                or ("max_hops" in result.payload and (type(hops) is not int or not 0 <= hops <= 64))):
            raise RuntimeError("Ungültige Einstellungen zur Kontaktübernahme.")
        self.contact_auto_add = {
            "all_types": not bool(mode & 1),
            **{name: bool(flags & bit) for name, bit in AUTO_ADD_FLAGS.items()},
            "hop_limit_supported": hops is not None,
            "max_hops": hops - 1 if hops else None,
        }
        return flags

    async def save_contact_auto_add(self, setting):
        async with self.lock:
            self.require_ready()
            try:
                await self.read_self_info()
                flags = await self.read_contact_auto_add()
                if flags is None:
                    raise HTTPException(409, "Kontaktübernahme auf diesem Companion nicht verfügbar.")
                current = self.contact_auto_add
                updates = setting.model_dump(exclude_unset=True)
                if "max_hops" in updates and not current["hop_limit_supported"]:
                    raise HTTPException(409, "Diese Companion-Firmware unterstützt kein Hop-Limit.")
                desired = {**current, **updates}
                updated_flags = flags
                for name, bit in AUTO_ADD_FLAGS.items():
                    if name in updates:
                        updated_flags = (updated_flags & ~bit) | (bit if desired[name] else 0)
                hop_byte = None
                if desired["max_hops"] != current["max_hops"]:
                    hop_byte = 0 if desired["max_hops"] is None else desired["max_hops"] + 1
                if updated_flags != flags or hop_byte is not None:
                    await self.command("set_autoadd_config", updated_flags, hop_byte)
                if desired["all_types"] != current["all_types"]:
                    mode = (self.contact_mode() & ~1) | int(not desired["all_types"])
                    # The short SET_OTHER_PARAMS frame only writes the contact mode.
                    await self.command("send", bytes([CommandType.SET_OTHER_PARAMS.value, mode]),
                                       [EventType.OK, EventType.ERROR])
                await self.read_self_info()
                await self.read_contact_auto_add()
            except (RuntimeError, TimeoutError, ConnectionError):
                self.contact_auto_add = None
                self.changed()
                raise
            self.changed()
            if self.contact_auto_add != desired:
                raise HTTPException(502, "Einstellungen zur Kontaktübernahme vom Companion nicht bestätigt.")
            return self.snapshot()

    async def save_multi_acks(self, setting):
        async with self.lock:
            self.require_ready()
            await self.read_device()
            await self.read_self_info()
            params = {**self.info, "manual_add_contacts": self.contact_mode()}
            limits = {"multi_acks": 1, "manual_add_contacts": 255, "adv_loc_policy": 2,
                      "telemetry_mode_base": 3, "telemetry_mode_loc": 3, "telemetry_mode_env": 3}
            if int(self.device.get("fw ver", 0)) < 7 or any(
                (type(params.get(key)) not in (int, bool) if key == "manual_add_contacts"
                 else type(params.get(key)) is not int) or not 0 <= params[key] <= maximum
                for key, maximum in limits.items()
            ):
                raise HTTPException(409, "ACK-Einstellung oder Companion-Parameter nicht verfügbar.")
            # SET_OTHER_PARAMS writes several settings at once. Preserve the
            # values freshly read from the companion, including telemetry.
            updated = {**params, "multi_acks": int(setting.enabled)}
            try:
                await self.command("set_other_params_from_infos", updated)
                await self.read_self_info()
                if self.info.get("multi_acks") != int(setting.enabled):
                    raise RuntimeError("Der Companion hat die ACK-Einstellung nicht bestätigt.")
            except (RuntimeError, TimeoutError, ConnectionError):
                self.info.pop("multi_acks", None)
                self.ready, self.status = False, "reconnecting"
                self.changed()
                raise
            self.log("MULTI_ACKS_UPDATED", {"enabled": setting.enabled})
            self.changed()
            return self.snapshot()

    async def save_path_hash(self, setting):
        async with self.lock:
            self.require_ready()
            await self.read_device()
            mode = self.device.get("path_hash_mode")
            if type(mode) is not int or mode not in (0, 1, 2):
                raise HTTPException(409, "Diese Firmware unterstützt keine einstellbare Pfad-Hash-Länge.")
            try:
                await self.command("set_path_hash_mode", setting.bytes - 1)
                await self.read_device()
                if self.device.get("path_hash_mode") != setting.bytes - 1:
                    raise RuntimeError("Der Companion hat eine andere Pfad-Hash-Länge zurückgemeldet.")
            except (RuntimeError, TimeoutError, ConnectionError):
                self.device.pop("path_hash_mode", None)
                self.ready, self.status = False, "reconnecting"
                self.changed()
                raise
            self.log("PATH_HASH_UPDATED", {"bytes": setting.bytes})
            self.changed()
            return self.snapshot()

    async def read_default_scope(self):
        result = await self.command("get_default_flood_scope")
        self.default_scope = result.payload.get("scope_name", "")
        self.scope_supported = True

    def scope_candidates(self):
        return [self.default_scope, *self.channel_scopes.values(), *self.known_scopes]

    def change_known_scope(self, setting):
        name = normalize_scope(setting.name)
        if name in ("", "*"):
            raise HTTPException(422, "Gib einen benannten Scope ein.")
        names = set(self.known_scopes)
        if setting.action == "add":
            names.add(name)
        else:
            names.discard(name)
        updated = sorted(names)
        if updated != self.known_scopes:
            self.store.set_meta("known_scopes", updated)
            self.known_scopes = updated
            candidates = self.scope_candidates()
            for event in self.events:
                payload = event["payload"]
                if event["type"] == "RX_LOG_DATA" and payload.get("received_scope", {}).get("status") == "scoped":
                    payload["received_scope"].update(packet_scope(payload, candidates))
            self.changed()
        return self.snapshot()

    async def save_scope(self, setting):
        scope = normalize_scope(setting.scope)
        async with self.lock:
            self.require_ready()
            if setting.channel is not None:
                if setting.channel not in {str(c["index"]) for c in self.channels}:
                    raise HTTPException(404, "Channel nicht gefunden.")
                if int(self.device.get("fw ver", 0)) < 8:
                    raise HTTPException(409, "Diese Firmware unterstützt keine Channel-Scopes.")
                if scope == "*" and int(self.device.get("fw ver", 0)) < 12:
                    raise HTTPException(409, "Diese Firmware unterstützt kein erzwungenes Senden ohne Scope.")
                self.channel_scopes[setting.channel] = scope
                self.store.set_meta("channel_scopes", self.channel_scopes)
            else:
                if not self.scope_supported:
                    raise HTTPException(409, "Standard-Scope konnte von dieser Firmware nicht gelesen werden.")
                # The firmware expects a 31-byte name field when setting a scope.
                # To clear the scope, it expects only the command byte.
                name = "" if scope == "*" else scope
                encoded = name.encode("utf-8")
                frame = bytes([CommandType.SET_DEFAULT_FLOOD_SCOPE.value])
                if encoded:
                    frame += encoded.ljust(31, b"\0") + hashlib.sha256(encoded).digest()[:16]
                await self.command("send", frame, [EventType.OK, EventType.ERROR])
                try:
                    await self.read_default_scope()
                except (RuntimeError, TimeoutError):
                    self.default_scope, self.scope_supported = None, False
                    self.changed()
                    raise
                if self.default_scope != name:
                    self.changed()
                    raise RuntimeError("Der Companion hat einen anderen Standard-Scope zurückgemeldet.")
            self.log("SCOPE_UPDATED", {"channel": setting.channel, "scope": scope})
            self.changed()
            return self.snapshot()

    async def run(self):
        while True:
            if not self.desired:
                await asyncio.sleep(.3)
                continue
            try:
                self.status, self.error = "connecting", None
                self.changed()
                self.connection = CompanionTCPConnection(self.host, self.port)
                self.radio = MeshCore(self.connection, default_timeout=5)
                self.radio.set_decrypt_channel_logs(True)
                for kind in EventType:
                    self.radio.subscribe(kind, self.on_event)
                async with self.lock:
                    result = await asyncio.wait_for(self.radio.connect(), 12)
                    if result is None or result.type == EventType.ERROR:
                        raise ConnectionError("Companion antwortet nicht auf den MeshCore-Handshake.")
                    await self.command("send_device_query")
                    if int(self.device.get("fw ver", 0)) >= 8:
                        await self.command("set_flood_scope", "")
                    await self.refresh_locked()
                    self.ready, self.status = True, "connected"
                    self.log("CONNECTED", {"address": f"{self.host}:{self.port}"})
                    self.changed()
                next_stats = 0
                while self.desired and self.ready and self.radio.is_connected:
                    async with self.lock:
                        # Polling also drains messages queued before the TCP connection.
                        await self.drain_messages(100)
                        if time.monotonic() >= next_stats:
                            for method in ("get_stats_core", "get_stats_radio", "get_stats_packets"):
                                try:
                                    await self.command(method)
                                except (RuntimeError, TimeoutError):
                                    pass  # Older companion firmware may not expose statistics.
                            next_stats = time.monotonic() + 15
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = str(exc) or type(exc).__name__
                self.log("CONNECTION_ERROR", {"message": self.error})
            finally:
                self.ready = False
                self.interrupt_traces()
                self.invalidate_rooms()
                await self.stop_dms()
                if self.radio:
                    with suppress(Exception):
                        await asyncio.wait_for(self.radio.disconnect(), 5)
                self.radio = None
                self.connection = None
                self.contact_auto_add = None
                self.status = "reconnecting" if self.desired else "offline"
                self.changed()
            await asyncio.sleep(5 if self.desired else .1)

    def require_ready(self):
        if not self.ready or not self.radio or not self.radio.is_connected:
            raise HTTPException(409, "Der Companion ist nicht verbunden.")

    def require_repeater(self, target):
        contact = self.contacts.get(target)
        if not contact or contact.get("type") not in (2, 3) or contact.get("unknown"):
            raise HTTPException(404, "Kein gespeicherter Repeater- oder Roomserver-Kontakt.")
        return contact

    def require_login_idle(self):
        # Firmware has one pending_login slot, shared across all destinations.
        if self.auth and not self.auth["done"].is_set():
            raise HTTPException(409, "Eine Geräteanmeldung läuft bereits.")

    @staticmethod
    def login_timeout(result):
        hint = (result.payload or {}).get("suggested_timeout")
        if not isinstance(hint, (int, float)) or not math.isfinite(hint) or hint <= 0:
            return 60.0
        return min(300.0, max(30.0, hint / 1000 * 1.5))

    def login_log(self, auth, outcome, **extra):
        self.log("AUTH_LOGIN", {"target": auth["target"], "attempt": auth["attempt"],
                                "mode": auth["mode"], "route": auth.get("route", "unknown"),
                                "result": outcome, **extra})

    def finish_login(self, auth, outcome, payload=None):
        if auth["done"].is_set():
            return
        payload = payload or {}
        session = auth["session"]
        status = {"success": "logged_in", "rejected": "failed", "timeout": "timeout",
                  "error": "failed", "cancelled": "disconnected"}[outcome]
        session["status"] = status
        if auth["room"]:
            acl = payload.get("acl_permissions")
            can_post = (acl & 3) >= 2 if isinstance(acl, int) else payload.get("permissions") in (0, 1)
            session.update(status="failed" if status == "timeout" else status,
                           can_post=outcome == "success" and can_post,
                           error={"rejected": "Anmeldung vom Roomserver abgelehnt.",
                                  "timeout": "Keine Anmeldebestätigung. Passwort und Erreichbarkeit prüfen.",
                                  "error": "Anmeldung konnte nicht bestätigt werden."}.get(outcome))
        auth["outcome"] = outcome
        auth["done"].set()
        self.login_log(auth, outcome)
        self.changed()

    async def send_login_attempt(self, auth, password):
        target = auth["target"]
        if auth["mode"] == "MANUAL":
            await self.activate_route(target, self.store.routes()[target])
        else:
            contact = await self.read_contact_route(target)
            auth["path_revision"] = self.path_revision
            auth["path"] = (contact.get("out_path_len"), contact.get("out_path"), contact.get("out_path_hash_mode"))
            if auth["flood_sent"] and contact.get("out_path_len") in (-1, 255):
                self.finish_login(auth, "timeout")
                return None
        # A reply can arrive during any of the local route commands.
        if auth["done"].is_set():
            return None
        auth["attempt"] += 1
        auth["route"] = "unknown"
        self.login_log(auth, "sending")
        result = await self.raw_command("send_login", target, password,
                                        route_guard=self.path_revision, stop_event=auth["done"])
        if result is None and auth["done"].is_set():
            return None
        if result.type != EventType.MSG_SENT:
            raise RuntimeError("Loginversand nicht bestätigt.")
        auth["route"] = {0: "direct", 1: "flood"}.get(result.payload.get("type"), "unknown")
        auth["flood_sent"] |= auth["route"] == "flood"
        self.login_log(auth, "sent", timeout=self.login_timeout(result))
        if auth["done"].is_set():
            # Early push replies precede MSG_SENT; report the actual mode too.
            self.login_log(auth, auth["outcome"])
        elif auth["route"] == "unknown":
            raise RuntimeError("Companion meldet keinen Routingmodus.")
        if auth["mode"] == "MANUAL":
            self.confirm_direct(target, result)
        return result

    async def start_login(self, target, password, session, room=False):
        self.require_login_idle()
        if target in self.dm_targets.values():
            raise HTTPException(409, "Bitte laufende Sendeversuche abwarten.")
        if sum(key.startswith(target[:12]) for key in self.contacts) != 1:
            raise HTTPException(409, "Zielpräfix ist nicht eindeutig.")
        auth = {"target": target, "session": session, "room": room, "done": asyncio.Event(),
                "attempt": 0, "mode": "MANUAL" if target in self.store.routes() else "AUTO",
                "flood_sent": False, "fallback": False, "radio": self.radio, "task": None}
        self.auth = auth
        session["status"] = "logging_in"
        self.changed()
        try:
            result = await self.send_login_attempt(auth, password)
        except asyncio.CancelledError:
            self.finish_login(auth, "cancelled")
            self.auth = None
            raise
        except (RuntimeError, TimeoutError, ConnectionError, AttributeError):
            if auth["done"].is_set():
                self.auth = None
                return
            self.finish_login(auth, "error")
            self.auth = None
            raise RuntimeError("Anmeldung konnte nicht bestätigt werden.") from None
        if auth["done"].is_set():
            self.auth = None
        else:
            auth["task"] = asyncio.create_task(self.retry_login(auth, password, result))

    async def wait_login(self, auth, timeout):
        with suppress(TimeoutError):
            await asyncio.wait_for(auth["done"].wait(), timeout)

    async def retry_login(self, auth, password, result):
        try:
            while not auth["done"].is_set():
                await self.wait_login(auth, self.login_timeout(result))
                async with self.lock:
                    if auth["done"].is_set():
                        return
                    self.require_ready()
                    if self.radio is not auth["radio"]:
                        raise ConnectionError("Companion gewechselt")
                    self.login_log(auth, "attempt_timeout")
                    # Never retransmit before an unusually large firmware estimate.
                    hint = (result.payload or {}).get("suggested_timeout", 0)
                    if auth["attempt"] >= 3 or (isinstance(hint, (int, float)) and hint > 300000):
                        self.finish_login(auth, "timeout")
                        return
                    if auth["mode"] == "AUTO":
                        contact = await self.read_contact_route(auth["target"])
                        if auth["done"].is_set():
                            return
                        path = (contact.get("out_path_len"), contact.get("out_path"), contact.get("out_path_hash_mode"))
                        unknown = path[0] in (-1, 255)
                        # Only one flood per login sequence. A newly learned
                        # direct path can still use the remaining attempt budget.
                        if auth["flood_sent"] and unknown:
                            self.finish_login(auth, "timeout")
                            return
                        if (auth["route"] == "direct" and path == auth.get("path")
                                and self.path_revision == auth.get("path_revision")
                                and not auth["fallback"] and not auth["flood_sent"]):
                            await self.reset_contact_route(auth["target"])
                            auth["fallback"] = True
                            self.login_log(auth, "flood_fallback")
                        if auth["done"].is_set():
                            return
                    result = await self.send_login_attempt(auth, password)
        except asyncio.CancelledError:
            self.finish_login(auth, "cancelled")
            raise
        except (RuntimeError, TimeoutError, ConnectionError, HTTPException, AttributeError, KeyError):
            self.finish_login(auth, "error")
        finally:
            if self.auth is auth:
                self.auth = None

    async def repeater_action(self, target, action, value=""):
        if action == "login" and ("\x00" in value or len(value.encode("utf-8")) > 15):
            raise HTTPException(422, "Passwort: höchstens 15 UTF-8-Bytes, keine Nullzeichen.")
        if action == "command" and (not value.strip() or len(value.encode("utf-8")) > 160
                                    or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise HTTPException(422, "Kommando: 1–160 UTF-8-Bytes, keine Zeilenumbrüche oder Steuerzeichen.")
        async with self.lock:
            self.require_ready()
            contact = self.require_repeater(target)
            # Remote login/logout is shared by room chat and CLI in the firmware.
            # Keep their credentials and rights separate, never silently reauthenticate.
            if self.rooms.get(target, {}).get("status") in ("logging_in", "logged_in") or target in self.room_sends:
                raise HTTPException(409, "Zuerst die Room-Sitzung im Terminal abmelden.")
            session = self.repeaters.setdefault(target, {"status": "disconnected", "replies": []})
            if session["status"] == "logging_in":
                raise HTTPException(409, "Bitte die laufende Anmeldung abwarten.")
            try:
                if action == "login":
                    await self.start_login(target, value, session)
                elif action == "logout":
                    await self.command("send_logout", target)
                    session.update(status="disconnected", replies=[])
                else:
                    if session["status"] != "logged_in":
                        raise HTTPException(409, "Zuerst am Gerät anmelden.")
                    await self.command("send_cmd", {**contact, "public_key": target}, value)
            except (RuntimeError, TimeoutError, ConnectionError):
                if action == "login":
                    session["status"] = "failed"
                self.changed()
                raise HTTPException(502, "CLI-Anfrage vom Companion nicht bestätigt.") from None
            self.changed()
            return self.snapshot()

    def require_room(self, target):
        contact = self.contacts.get(target)
        if not contact or contact.get("type") != 3 or contact.get("unknown"):
            raise HTTPException(404, "Kein gespeicherter Roomserver-Kontakt.")
        return contact

    def invalidate_rooms(self):
        if self.auth:
            self.finish_login(self.auth, "cancelled")
            if self.auth["task"]:
                self.auth["task"].cancel()
            self.auth = None
        self.route_status.clear()
        for session in self.repeaters.values():
            session["status"] = "disconnected"
        for room in self.rooms.values():
            room.update(status="disconnected", can_post=False, error=None)

    async def login_room(self, target, password):
        if "\x00" in password or len(password.encode("utf-8")) > 15:
            raise HTTPException(422, "Das Room-Passwort darf höchstens 15 UTF-8-Bytes und keine Nullzeichen enthalten.")
        async with self.lock:
            self.require_ready()
            self.require_room(target)
            if self.repeaters.get(target, {}).get("status") in ("logging_in", "logged_in"):
                raise HTTPException(409, "Zuerst die CLI-Sitzung unter Device abmelden.")
            self.require_login_idle()
            if target in self.room_sends:
                raise HTTPException(409, "Bitte den laufenden Room-Beitrag abwarten.")
            self.rooms[target] = {"status": "disconnected", "can_post": False, "error": None}
            try:
                await self.start_login(target, password, self.rooms[target], room=True)
            except (RuntimeError, TimeoutError, ConnectionError):
                # Never return command details that could contain credentials.
                self.rooms[target].update(status="failed", error="Anmeldung konnte nicht gesendet werden.")
                self.changed()
                raise HTTPException(502, "Anmeldung konnte nicht gesendet werden.") from None
            return self.snapshot()

    async def logout_room(self, target):
        async with self.lock:
            self.require_ready()
            self.require_room(target)
            if self.repeaters.get(target, {}).get("status") in ("logging_in", "logged_in"):
                raise HTTPException(409, "Zuerst die CLI-Sitzung unter Device abmelden.")
            await self.command("send_logout", target)
            if self.auth and self.auth["target"] == target:
                self.finish_login(self.auth, "cancelled")
                if self.auth["task"]:
                    self.auth["task"].cancel()
                self.auth = None
            mid = self.room_sends.get(target)
            if mid in self.pending_dms:
                self.pending_dms[mid].cancel()
            self.rooms[target] = {"status": "disconnected", "can_post": False, "error": None}
            self.changed()
            return self.snapshot()

    async def stop_dms(self):
        tasks = list(self.pending_dms.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def dm_done(self, mid):
        # Also covers cancellation before the coroutine's first execution.
        if mid in self.pending_dms:
            self.store.finish_send(mid, "interrupted")
            self.pending_dms.pop(mid, None)
            self.dm_targets.pop(mid, None)
            self.dm_wakeups.pop(mid, None)
            self.emit("message", {"id": mid})
        for target, pending in list(self.room_sends.items()):
            if pending == mid:
                del self.room_sends[target]
                self.changed()

    def dm_attempt(self, mid, result, route, attempt, target=None):
        payload = public(result.payload)
        code = payload.get("expected_ack")
        self.store.record_attempt(mid, code, route, attempt)
        configured = self.store.routes().get(target)
        with self.store.db:
            self.store.db.execute("UPDATE messages SET tx_mode=?, tx_path=? WHERE id=?",
                                  ("MANUAL" if configured else "AUTO",
                                   json.dumps(configured["path"]) if configured else None, mid))
        if code and code in self.acks:
            self.store.acknowledge(code)
        self.emit("message", {"id": mid})

    async def wait_dm_ack(self, mid, result):
        # The companion estimates airtime and route latency in milliseconds.
        timeout = max(5.0, result.payload.get("suggested_timeout", 10000) / 1000 * 1.2)
        if not self.store.delivered(mid):
            with suppress(TimeoutError):
                await asyncio.wait_for(self.dm_wakeups[mid].wait(), timeout)

    async def retry_dm(self, mid, target, text, timestamp, result, radio):
        route = "flood" if result.payload.get("type") == 1 else "direct"
        direct_count, flood_count = (0, 1) if route == "flood" else (1, 0)
        attempt = 0
        manual = target in self.store.routes()
        try:
            while True:
                await self.wait_dm_ack(mid, result)
                if self.store.delivered(mid):
                    return
                if flood_count >= 3 or (manual and direct_count >= 3):
                    self.store.finish_send(mid, "unconfirmed")
                    return
                async with self.lock:
                    if self.store.delivered(mid):
                        return
                    self.require_ready()
                    if self.radio is not radio:
                        raise ConnectionError("Companion-Verbindung gewechselt")
                    contact = self.contacts[target]
                    if contact.get("type") == 3 and not self.rooms.get(target, {}).get("can_post"):
                        raise RuntimeError("Roomserver-Anmeldung nicht mehr aktiv")
                    if not manual and (direct_count >= 3 or flood_count):
                        # Reset on each flood attempt: a PATH_UPDATE may have
                        # supplied a new direct route while waiting for an ACK.
                        await self.command("reset_path", target)
                        contact.update(out_path="", out_path_len=-1)
                        self.store.set_meta("contacts", self.contacts)
                        self.changed()
                    if self.store.delivered(mid):
                        return
                    attempt += 1
                    if manual:
                        await self.activate_route(target, self.store.routes()[target])
                        if self.store.delivered(mid):
                            return
                        # command() would activate again, opening another ACK window.
                        result = await self.raw_command("send_msg", contact, text, timestamp, attempt, route_guard=self.path_revision)
                        self.confirm_direct(target, result)
                    else:
                        result = await self.command("send_msg", contact, text, timestamp, attempt)
                    route = "flood" if result.payload.get("type") == 1 else "direct"
                    if route == "flood":
                        flood_count += 1
                    else:
                        direct_count += 1
                    self.dm_attempt(mid, result, route, flood_count if route == "flood" else direct_count, target)
                    self.log("MESSAGE_RETRY", {"id": mid, "route": route, "attempt": attempt + 1})
                    # A device that ignores reset_path must not cause an endless loop.
                    if direct_count > 3:
                        raise RuntimeError("Companion hat den Wechsel zu Flood nicht bestätigt")
        except asyncio.CancelledError:
            self.store.finish_send(mid, "interrupted")
            raise
        except (RuntimeError, TimeoutError, ConnectionError, HTTPException, KeyError) as exc:
            self.store.finish_send(mid, "interrupted")
            self.log("MESSAGE_RETRY_ERROR", {"id": mid, "message": str(exc) or type(exc).__name__})
        finally:
            self.emit("message", {"id": mid})
            self.pending_dms.pop(mid, None)
            self.dm_targets.pop(mid, None)
            self.dm_wakeups.pop(mid, None)

    async def send(self, kind, target, text):
        text = text.strip()
        if not text or "\x00" in text:
            raise HTTPException(422, "Bitte eine Nachricht ohne Nullzeichen eingeben.")
        # Conservative limit with room for the channel sender name and framing.
        if len(text.encode("utf-8")) > 160:
            raise HTTPException(422, "Die Nachricht darf höchstens 160 UTF-8-Bytes enthalten.")
        async with self.lock:
            self.require_ready()
            if kind == "channel" and self.info.get("name"):
                limit = max(0, 160 - len(f"{self.info['name']}: ".encode("utf-8")))
                if len(text.encode("utf-8")) > limit:
                    raise HTTPException(422, f"Mit deinem Absendernamen passen höchstens {limit} UTF-8-Bytes in eine Channel-Nachricht.")
            timestamp = int(time.time())
            echo_key = None
            if kind == "channel":
                if target not in {str(c["index"]) for c in self.channels}:
                    raise HTTPException(404, "Channel nicht gefunden.")
                if target in self.channel_hashes and self.info.get("name"):
                    channel_name = self.channel_names.get(target, next(c["name"] for c in self.channels if str(c["index"]) == target))
                    echo_key = channel_echo_key(channel_name, self.channel_hashes[target], timestamp,
                                                f"{self.info['name']}: {text}")
                scope = self.channel_scopes.get(target, "")
                supports_scope = int(self.device.get("fw ver", 0)) >= 8
                if scope and not supports_scope:
                    raise HTTPException(409, "Die Firmware unterstützt den gespeicherten Scope nicht.")
                if scope == "*" and int(self.device.get("fw ver", 0)) < 12:
                    raise HTTPException(409, "Die Firmware unterstützt kein Senden ohne Scope.")
                try:
                    if supports_scope:
                        await self.command("set_flood_scope", scope)
                    result = await self.command("send_chan_msg", int(target), text, timestamp)
                finally:
                    if supports_scope:
                        try:
                            await self.command("set_flood_scope", "")
                        except (RuntimeError, TimeoutError, ConnectionError):
                            # Block subsequent sends until a fresh session is ready.
                            self.ready = False
                            self.status = "reconnecting"
                            self.log("SCOPE_RESET_ERROR", {"message": "Scope-Rücksetzung unbestätigt; Neuverbindung erforderlich."})
                            self.changed()
            else:
                dm_target = target
                contact = self.contacts.get(target)
                if kind == "room":
                    contact = self.require_room(target)
                    if not self.rooms.get(target, {}).get("can_post"):
                        raise HTTPException(409, "Zuerst mit Schreibberechtigung am Roomserver anmelden.")
                    if target in self.room_sends:
                        raise HTTPException(409, "Bitte die Bestätigung des laufenden Room-Beitrags abwarten.")
                    if len(text.encode("utf-8")) > 150:
                        raise HTTPException(422, "Ein Room-Beitrag darf höchstens 150 UTF-8-Bytes enthalten.")
                    # Rooms reject older timestamps and consider equal ones a retry.
                    clock = await self.command("get_time")
                    timestamp = max(int(clock.payload["time"]) + 1, self.room_timestamps.get(target, 0) + 1)
                    self.room_timestamps[target] = timestamp
                elif not contact or contact.get("unknown") or contact.get("type") != 1:
                    raise HTTPException(404, "Kein gespeicherter Chat-Kontakt für diese Direktnachricht.")
                result = await self.command("send_msg", contact, text, timestamp)
                target = target[:12]
            ack = public(result.payload).get("expected_ack") if kind in ("dm", "room") else None
            status = "delivered" if ack and ack in self.acks else "sent"
            mid = self.store.save(kind, target, "out", text, timestamp, status, ack, echo_key=echo_key)
            if kind in ("dm", "room"):
                route = "flood" if result.payload.get("type") == 1 else "direct"
                self.dm_attempt(mid, result, route, 1, dm_target)
                status = "delivered" if self.store.delivered(mid) else "sending"
                if status != "delivered":
                    if kind == "room":
                        self.room_sends[dm_target] = mid
                    self.dm_targets[mid] = dm_target
                    self.dm_wakeups[mid] = asyncio.Event()
                    self.pending_dms[mid] = asyncio.create_task(
                        self.retry_dm(mid, dm_target, text, timestamp, result, self.radio))
                    self.pending_dms[mid].add_done_callback(lambda task, mid=mid: self.dm_done(mid))
                    if kind == "room":
                        self.changed()
            if echo_key:
                for key, hop in self.recent_echoes:
                    if key == echo_key:
                        self.store.record_repeater(key, hop)
            self.emit("message", {"kind": kind, "target": target})
            self.log("MESSAGE_SENT", {"kind": kind, "target": target, "text": text})
            return {"id": mid, "status": status}


class TraceInput(BaseModel):
    path: list[str] = Field(min_length=1, max_length=63)
    hash_size: Literal[1, 2, 4, 8] = 1
    return_path: bool = False


class MessageInput(BaseModel):
    kind: Literal["channel", "dm", "room"]
    target: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=160)


class RoomTarget(BaseModel):
    target: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class RouteInput(RoomTarget):
    mode: Literal["AUTO", "MANUAL"] = "AUTO"
    hash_size: Literal[1, 2, 3] = 1
    path: list[str] = Field(default_factory=list, max_length=63)


class ContactInput(RoomTarget):
    name: str = Field(min_length=1, max_length=100)
    type: int = Field(strict=True, ge=1, le=4)


class ContactFavorite(RoomTarget):
    favorite: bool = Field(strict=True)


class ContactAutoAdd(BaseModel):
    all_types: bool = Field(default=False, strict=True)
    replace_oldest: bool = Field(default=False, strict=True)
    chat: bool = Field(default=False, strict=True)
    repeater: bool = Field(default=False, strict=True)
    room: bool = Field(default=False, strict=True)
    sensor: bool = Field(default=False, strict=True)
    max_hops: int | None = Field(default=None, strict=True, ge=0, le=63)


class RepeaterAction(RoomTarget):
    action: Literal["login", "logout", "command"]
    value: SecretStr = SecretStr("")


class CompanionCommand(BaseModel):
    command: SecretStr


class RoomLogin(RoomTarget):
    password: SecretStr = SecretStr("")


def normalize_scope(value):
    value = value.strip()
    if value in ("", "*"):
        return value
    if not value.startswith("#"):
        value = "#" + value
    if len(value) < 2 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise HTTPException(422, "Scope-Namen dürfen keine Leer- oder Steuerzeichen enthalten.")
    if len(value.encode("utf-8")) > 30:
        raise HTTPException(422, "Der Scope darf einschließlich # höchstens 30 UTF-8-Bytes lang sein.")
    return value


class ScopeInput(BaseModel):
    channel: str | None = Field(default=None, max_length=3)
    scope: str = Field(max_length=100)


class KnownScopeInput(BaseModel):
    name: str = Field(max_length=100)
    action: Literal["add", "remove"]


class PathHashInput(BaseModel):
    bytes: int = Field(strict=True, ge=1, le=3)


class MultiAcksInput(BaseModel):
    enabled: bool = Field(strict=True)


class TerminalSettingsChanges(BaseModel):
    theme: Literal["dark-green", "dark-blue", "light"] | None = None
    sort: Literal["abc", "recent"] | None = None
    read: dict[Annotated[str, Field(min_length=1, max_length=512)],
               Annotated[int, Field(strict=True, ge=1, le=2**53-1)]] = Field(default_factory=dict)
    opened: dict[Annotated[str, Field(min_length=1, max_length=512)],
                 Annotated[int, Field(strict=True, ge=1, le=2**53-1)]] = Field(default_factory=dict)


class TerminalSettingsInput(TerminalSettingsChanges):
    legacy: TerminalSettingsChanges | None = None


def normalize_channel(value):
    value = value.strip()
    if not value.startswith("#"):
        value = "#" + value
    if len(value) < 2 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "#" for c in value[1:]):
        raise HTTPException(422, "Bitte einen Hashtag-Namen ohne Leerzeichen oder weitere # eingeben.")
    if len(value.encode("utf-8")) > 31:
        raise HTTPException(422, "Der Channel-Name darf mit # höchstens 31 UTF-8-Bytes enthalten.")
    return value


class ChannelInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ChannelRemoveInput(ChannelInput):
    index: int = Field(ge=0, le=255)


def create_app(db_path=None, autoconnect=None):
    @asynccontextmanager
    async def lifespan(app):
        store = Store(db_path or os.getenv("MESHCORE_DB", "data/messages.sqlite3"))
        bridge = Bridge(store, os.getenv("MESHCORE_HOST", "192.168.88.14"), int(os.getenv("MESHCORE_PORT", "5000")))
        app.state.bridge = bridge
        bridge.desired = autoconnect if autoconnect is not None else os.getenv("MESHCORE_AUTOCONNECT", "1") == "1"
        bridge.task = asyncio.create_task(bridge.run())
        yield
        bridge.desired = False
        bridge.task.cancel()
        with suppress(asyncio.CancelledError):
            await bridge.task
        bridge.interrupt_traces()
        await bridge.stop_dms()
        store.db.close()

    app = FastAPI(lifespan=lifespan)

    @app.middleware("http")
    async def protect_local_api(request: Request, call_next):
        if request.method == "POST" and request.url.path.startswith("/api/"):
            # A custom header requires a CORS preflight from foreign websites.
            if request.headers.get("x-meshcore-client") != "web":
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail": "Client-Header fehlt."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
        if not request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/api/state")
    async def state(request: Request):
        return request.app.state.bridge.snapshot()

    @app.get("/api/terminal-settings")
    async def terminal_settings(request: Request):
        return JSONResponse(request.app.state.bridge.store.terminal_settings(),
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/terminal-settings")
    async def save_terminal_settings(request: Request, setting: TerminalSettingsInput):
        bridge = request.app.state.bridge
        changes = setting.model_dump(exclude={"legacy"}, exclude_none=True)
        legacy = setting.legacy.model_dump(exclude_none=True) if setting.legacy else {}
        saved = bridge.store.update_terminal_settings(changes, legacy)
        bridge.emit("terminal-settings", {"revision": saved["revision"]})
        return saved

    @app.post("/api/connect")
    async def connect(request: Request):
        bridge = request.app.state.bridge
        bridge.desired = True
        return {"status": "connecting"}

    @app.post("/api/refresh")
    async def refresh(request: Request):
        bridge = request.app.state.bridge
        async with bridge.lock:
            bridge.require_ready()
            try:
                await bridge.refresh_locked()
            except (RuntimeError, TimeoutError) as exc:
                raise HTTPException(502, str(exc) or "Companion-Timeout") from exc
        return bridge.snapshot()

    @app.post("/api/companion/cli")
    async def companion_cli(request: Request, setting: CompanionCommand):
        return await request.app.state.bridge.companion_command(setting.command.get_secret_value())

    @app.post("/api/trace")
    async def trace(request: Request, setting: TraceInput):
        try:
            return await request.app.state.bridge.trace(setting)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, f"TRACE nicht bestätigt: {str(exc) or 'Timeout'}") from exc

    @app.post("/api/discover")
    async def discover(request: Request):
        try:
            return await request.app.state.bridge.discover()
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, f"DISCOVER nicht bestätigt: {str(exc) or 'Timeout'}") from exc

    @app.post("/api/discovered/save")
    async def save_discovered(request: Request, setting: RoomTarget):
        try:
            return await request.app.state.bridge.save_discovered(setting.target.lower())
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, "Kontaktübernahme unbestätigt. Bitte aktualisieren.") from exc

    async def contact_change(request, setting, remove=False):
        try:
            return await request.app.state.bridge.change_contact(setting, remove)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, "Kontaktänderung unbestätigt. Bitte aktualisieren.") from exc

    @app.post("/api/contacts")
    async def add_contact(request: Request, setting: ContactInput):
        return await contact_change(request, setting)

    @app.post("/api/contacts/remove")
    async def remove_contact(request: Request, setting: RoomTarget):
        return await contact_change(request, setting, True)

    @app.post("/api/contacts/favorite")
    async def contact_favorite(request: Request, setting: ContactFavorite):
        try:
            return await request.app.state.bridge.save_contact_favorite(setting)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, "Favoritenänderung unbestätigt. Bitte Kontakte neu laden.") from exc

    @app.post("/api/contacts/auto-add")
    async def contact_auto_add(request: Request, setting: ContactAutoAdd):
        try:
            return await request.app.state.bridge.save_contact_auto_add(setting)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, "Einstellungen zur Kontaktübernahme unbestätigt. Bitte Kontakte neu laden.") from exc

    @app.post("/api/routes")
    async def routes(request: Request, setting: RouteInput):
        return await request.app.state.bridge.save_route(setting)

    @app.get("/api/messages")
    async def messages(request: Request, kind: Literal["channel", "dm", "room"], target: str, before: int | None = None):
        return request.app.state.bridge.store.history(kind, target[:12] if kind in ("dm", "room") else target, before)

    @app.post("/api/repeaters")
    async def repeater_action(request: Request, setting: RepeaterAction):
        return await request.app.state.bridge.repeater_action(
            setting.target.lower(), setting.action, setting.value.get_secret_value())

    @app.post("/api/rooms/login")
    async def room_login(request: Request, setting: RoomLogin):
        return await request.app.state.bridge.login_room(setting.target.lower(), setting.password.get_secret_value())

    @app.post("/api/rooms/logout")
    async def room_logout(request: Request, setting: RoomTarget):
        try:
            return await request.app.state.bridge.logout_room(setting.target.lower())
        except (RuntimeError, TimeoutError, ConnectionError):
            raise HTTPException(502, "Lokale Abmeldung vom Companion nicht bestätigt.") from None

    @app.post("/api/path-hash")
    async def path_hash(request: Request, setting: PathHashInput):
        try:
            return await request.app.state.bridge.save_path_hash(setting)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, f"Pfad-Hash-Länge unbestätigt: {str(exc) or 'Timeout'}. Nach Neuverbindung prüfen.") from exc

    @app.post("/api/multi-acks")
    async def multi_acks(request: Request, setting: MultiAcksInput):
        try:
            return await request.app.state.bridge.save_multi_acks(setting)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, "ACK-Einstellung unbestätigt. Nach Neuverbindung prüfen.") from exc

    @app.post("/api/scopes")
    async def scopes(request: Request, setting: ScopeInput):
        try:
            return await request.app.state.bridge.save_scope(setting)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, f"Scope konnte nicht bestätigt werden: {str(exc) or 'Timeout'}. Bitte aktualisieren.") from exc

    @app.post("/api/scopes/known")
    async def known_scopes(request: Request, setting: KnownScopeInput):
        return request.app.state.bridge.change_known_scope(setting)

    async def channel_change(request, setting, remove):
        try:
            return await request.app.state.bridge.change_channel(setting, remove)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, f"Channel-Änderung unbestätigt: {str(exc) or 'Timeout'}. Nach Neuverbindung prüfen.") from exc

    @app.get("/api/channels/{index}/key")
    async def channel_key(request: Request, index: int):
        bridge = request.app.state.bridge
        channel = next((c for c in bridge.channels if c["index"] == index), None)
        if channel is None:
            raise HTTPException(404, "Channel nicht vorhanden.")
        return JSONResponse({"key": bridge.channel_keys.get(str(index)), "name": channel["name"]},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/channels")
    async def add_channel(request: Request, setting: ChannelInput):
        return await channel_change(request, setting, False)

    @app.post("/api/channels/remove")
    async def remove_channel(request: Request, setting: ChannelRemoveInput):
        return await channel_change(request, setting, True)

    @app.post("/api/messages")
    async def send(request: Request, message: MessageInput):
        try:
            return await request.app.state.bridge.send(message.kind, message.target, message.text)
        except (RuntimeError, TimeoutError, ConnectionError) as exc:
            raise HTTPException(502, f"Sendestatus unklar: {str(exc) or 'Timeout'}. Vor erneutem Senden prüfen.") from exc

    @app.get("/api/events")
    async def events(request: Request):
        bridge = request.app.state.bridge
        async def stream():
            queue = asyncio.Queue(maxsize=100)
            bridge.listeners.add(queue)
            try:
                yield f"event: state\ndata: {json.dumps(bridge.snapshot())}\n\n"
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), 15)
                        yield f"event: {item['event']}\ndata: {json.dumps(item['data'])}\n\n"
                    except TimeoutError:
                        yield ": heartbeat\n\n"
            finally:
                bridge.listeners.discard(queue)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    static_dir = Path(__file__).resolve().parent.parent / "static"

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/index.html", methods=["GET", "HEAD"], include_in_schema=False)
    async def index(request: Request):
        html = (static_dir / "index.html").read_text(encoding="utf-8")
        theme = request.app.state.bridge.store.terminal_settings().get("theme")
        if theme in ("dark-blue", "light"):
            html = html.replace('data-theme="dark-green"', f'data-theme="{theme}"', 1)
        for asset in static_dir.iterdir():
            if asset.is_file() and asset.suffix in {".js", ".css", ".svg"}:
                version = hashlib.sha256(asset.read_bytes()).hexdigest()[:16]
                html = html.replace(f'"/{asset.name}"', f'"/{asset.name}?v={version}"')
        return HTMLResponse(html)

    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


app = create_app()
