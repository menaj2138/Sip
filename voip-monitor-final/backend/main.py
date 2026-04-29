#!/usr/bin/env python3
"""
VoIP Monitor Backend
====================
- Recibe paquetes HEP v3 en UDP/9060 (SIP capturado, RTP stats)
- Expone API REST para consultar llamadas, métricas y alertas
- WebSocket para streaming en vivo al frontend (tipo sngrep)
- Persiste en TimescaleDB + cache en Redis

Ejecutar:
    uvicorn main:app --host 0.0.0.0 --port 8000
    (el colector HEP se inicia como task en startup)
"""

import asyncio
import json
import logging
import os
import re
import socket
import struct
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Set

import asyncpg
import redis.asyncio as redis
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
log = logging.getLogger("backend")

# ============================================================
# CONFIG (desde variables de entorno)
# ============================================================

HEP_PORT = int(os.getenv("HEP_PORT", "9060"))
HEP_AUTH_KEY = os.getenv("HEP_AUTH_KEY", "")
DB_URL = os.getenv("DATABASE_URL", "postgresql://voip:voippass@localhost/voipmon")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# Umbrales para alertas automáticas
ALERT_MOS_MIN = float(os.getenv("ALERT_MOS_MIN", "3.5"))
ALERT_JITTER_MAX = float(os.getenv("ALERT_JITTER_MAX", "50"))
ALERT_LOSS_MAX = float(os.getenv("ALERT_LOSS_MAX", "3.0"))


# ============================================================
# HEP v3 DECODER
# ============================================================

HEP_CHUNKS = {
    0x0001: "ip_family", 0x0002: "ip_proto", 0x0003: "src_ip",
    0x0004: "dst_ip", 0x0007: "src_port", 0x0008: "dst_port",
    0x0009: "ts_sec", 0x000a: "ts_usec", 0x000b: "proto_type",
    0x000c: "capture_id", 0x000e: "auth_key", 0x000f: "payload",
    0x0011: "correlation_id",
}


def decode_hep(data: bytes) -> Optional[dict]:
    """Decodifica un paquete HEP v3."""
    if len(data) < 6 or data[:4] != b"HEP3":
        return None
    total_len = struct.unpack("!H", data[4:6])[0]
    if len(data) < total_len:
        return None

    out = {}
    offset = 6
    while offset < total_len:
        if offset + 6 > len(data):
            break
        vendor, chunk_id, chunk_len = struct.unpack("!HHH", data[offset:offset+6])
        if chunk_len < 6 or offset + chunk_len > len(data):
            break
        chunk_data = data[offset+6:offset+chunk_len]
        name = HEP_CHUNKS.get(chunk_id)
        if name:
            if name in ("src_ip", "dst_ip"):
                out[name] = socket.inet_ntoa(chunk_data)
            elif name in ("src_port", "dst_port"):
                out[name] = struct.unpack("!H", chunk_data)[0]
            elif name == "ts_sec" or name == "ts_usec" or name == "capture_id":
                out[name] = struct.unpack("!I", chunk_data)[0]
            elif name in ("ip_family", "ip_proto", "proto_type"):
                out[name] = chunk_data[0]
            elif name == "payload":
                out[name] = chunk_data
            else:
                out[name] = chunk_data.decode(errors="ignore")
        offset += chunk_len

    if "ts_sec" in out:
        out["timestamp"] = out["ts_sec"] + out.get("ts_usec", 0) / 1_000_000
    return out


# ============================================================
# SIP PARSER (ligero, no reemplaza a pjsip pero suficiente)
# ============================================================

SIP_METHOD_RE = re.compile(r"^([A-Z]+)\s+(\S+)\s+SIP/2\.0")
SIP_STATUS_RE = re.compile(r"^SIP/2\.0\s+(\d{3})\s+(.*)$")


def parse_sip(payload: bytes) -> dict:
    try:
        text = payload.decode("utf-8", errors="ignore")
    except Exception:
        return {}

    lines = text.split("\r\n")
    if not lines:
        return {}

    first = lines[0]
    result = {"raw": text, "headers": {}}

    m = SIP_METHOD_RE.match(first)
    if m:
        result["type"] = "request"
        result["method"] = m.group(1)
        result["ruri"] = m.group(2)
    else:
        m = SIP_STATUS_RE.match(first)
        if m:
            result["type"] = "response"
            result["status_code"] = int(m.group(1))
            result["reason"] = m.group(2)

    for line in lines[1:]:
        if not line:
            break
        if ":" in line:
            k, _, v = line.partition(":")
            result["headers"][k.strip().lower()] = v.strip()

    result["call_id"] = result["headers"].get("call-id", "")
    result["from"] = result["headers"].get("from", "")
    result["to"] = result["headers"].get("to", "")
    result["cseq"] = result["headers"].get("cseq", "")
    result["user_agent"] = result["headers"].get("user-agent", "")
    return result


# ============================================================
# STATE MANAGER
# ============================================================

@dataclass
class SIPMessage:
    timestamp: float
    src: str
    dst: str
    call_id: str
    method_or_status: str  # "INVITE" o "200 OK"
    raw: str
    direction: str = ""  # "request" / "response"


@dataclass
class CallState:
    call_id: str
    first_seen: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    messages: List[SIPMessage] = field(default_factory=list)
    rtp_streams: List[dict] = field(default_factory=list)
    state: str = "trying"  # trying, ringing, established, terminated
    from_uri: str = ""
    to_uri: str = ""
    user_agent: str = ""
    alerts: List[dict] = field(default_factory=list)


class StateManager:
    def __init__(self, redis_client, db_pool):
        self.calls: Dict[str, CallState] = {}
        self.redis = redis_client
        self.db = db_pool
        self.ws_clients: Set[WebSocket] = set()
        self.lock = asyncio.Lock()

    async def add_sip_message(self, hep: dict, parsed: dict):
        call_id = parsed.get("call_id", "")
        if not call_id:
            return

        async with self.lock:
            call = self.calls.get(call_id)
            if not call:
                call = CallState(
                    call_id=call_id,
                    from_uri=parsed.get("from", ""),
                    to_uri=parsed.get("to", ""),
                    user_agent=parsed.get("user_agent", "")
                )
                self.calls[call_id] = call

            call.last_seen = hep["timestamp"]

            if parsed.get("type") == "request":
                method_or_status = parsed["method"]
                # Actualizar estado lógico
                if parsed["method"] == "INVITE":
                    call.state = "trying"
                elif parsed["method"] == "BYE":
                    call.state = "terminated"
                elif parsed["method"] == "CANCEL":
                    call.state = "cancelled"
            else:
                code = parsed.get("status_code", 0)
                method_or_status = f"{code} {parsed.get('reason','')}"
                if 100 <= code < 200:
                    if code == 180 or code == 183:
                        call.state = "ringing"
                elif 200 <= code < 300:
                    call.state = "established"
                elif code >= 400:
                    call.state = f"failed_{code}"

            msg = SIPMessage(
                timestamp=hep["timestamp"],
                src=f"{hep['src_ip']}:{hep['src_port']}",
                dst=f"{hep['dst_ip']}:{hep['dst_port']}",
                call_id=call_id,
                method_or_status=method_or_status,
                raw=parsed.get("raw", ""),
                direction=parsed.get("type", "")
            )
            call.messages.append(msg)

        # Persistir en DB (async, no bloquear)
        asyncio.create_task(self._persist_sip(hep, parsed, msg))
        # Broadcast a websockets
        await self._broadcast({
            "type": "sip_message",
            "call_id": call_id,
            "msg": {
                "timestamp": msg.timestamp,
                "src": msg.src,
                "dst": msg.dst,
                "method_or_status": msg.method_or_status,
                "direction": msg.direction,
                "state": call.state
            }
        })

    async def add_rtp_stats(self, hep: dict, stats: dict):
        # Intentar asociar con una llamada por src/dst IPs
        async with self.lock:
            # Buscar llamada reciente con esos endpoints (heurística)
            call_id = self._find_call_by_endpoints(
                hep["src_ip"], hep["dst_ip"]
            )
            if call_id and call_id in self.calls:
                call = self.calls[call_id]
                # Reemplazar o añadir stats por ssrc
                found = False
                for i, s in enumerate(call.rtp_streams):
                    if s.get("ssrc") == stats.get("ssrc"):
                        call.rtp_streams[i] = stats
                        found = True
                        break
                if not found:
                    call.rtp_streams.append(stats)

                # Evaluar alertas
                alerts = self._evaluate_alerts(stats)
                if alerts:
                    call.alerts.extend(alerts)
                    for a in alerts:
                        await self._broadcast({
                            "type": "alert",
                            "call_id": call_id,
                            "alert": a
                        })

        asyncio.create_task(self._persist_rtp(hep, stats))
        await self._broadcast({"type": "rtp_stats", "stats": stats})

    def _find_call_by_endpoints(self, ip_a: str, ip_b: str) -> Optional[str]:
        """Heurística simple: última llamada activa que involucre estas IPs."""
        for call_id, call in sorted(self.calls.items(),
                                     key=lambda x: -x[1].last_seen):
            if call.state in ("terminated", "cancelled"):
                continue
            for msg in call.messages[-5:]:
                if ip_a in msg.src or ip_a in msg.dst:
                    if ip_b in msg.src or ip_b in msg.dst:
                        return call_id
        return None

    def _evaluate_alerts(self, stats: dict) -> List[dict]:
        alerts = []
        if stats.get("mos", 5) < ALERT_MOS_MIN:
            alerts.append({
                "severity": "critical" if stats["mos"] < 2.5 else "warning",
                "metric": "MOS",
                "value": stats["mos"],
                "threshold": ALERT_MOS_MIN,
                "message": f"Calidad de audio degradada (MOS={stats['mos']})"
            })
        if stats.get("jitter_ms", 0) > ALERT_JITTER_MAX:
            alerts.append({
                "severity": "warning",
                "metric": "jitter",
                "value": stats["jitter_ms"],
                "threshold": ALERT_JITTER_MAX,
                "message": f"Jitter elevado: {stats['jitter_ms']}ms"
            })
        if stats.get("loss_pct", 0) > ALERT_LOSS_MAX:
            alerts.append({
                "severity": "critical",
                "metric": "packet_loss",
                "value": stats["loss_pct"],
                "threshold": ALERT_LOSS_MAX,
                "message": f"Pérdida de paquetes: {stats['loss_pct']}%"
            })
        # Caso especial: stream sin paquetes (llamada muda)
        if stats.get("packets", 0) == 0 and stats.get("duration_s", 0) > 5:
            alerts.append({
                "severity": "critical",
                "metric": "no_audio",
                "message": "Stream RTP sin paquetes (llamada muda)"
            })
        return alerts

    async def _persist_sip(self, hep: dict, parsed: dict, msg: SIPMessage):
        try:
            async with self.db.acquire() as conn:
                await conn.execute("""
                    INSERT INTO sip_messages
                    (ts, call_id, src_ip, src_port, dst_ip, dst_port,
                     method, status_code, msg_type, from_uri, to_uri,
                     user_agent, raw_payload)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                """,
                    time.time(),
                    parsed.get("call_id", ""),
                    hep["src_ip"], hep["src_port"],
                    hep["dst_ip"], hep["dst_port"],
                    parsed.get("method"),
                    parsed.get("status_code"),
                    parsed.get("type", ""),
                    parsed.get("from", ""),
                    parsed.get("to", ""),
                    parsed.get("user_agent", ""),
                    parsed.get("raw", "")[:8000]
                )
        except Exception as e:
            log.error(f"Error persistiendo SIP: {e}")

    async def _persist_rtp(self, hep: dict, stats: dict):
        try:
            async with self.db.acquire() as conn:
                await conn.execute("""
                    INSERT INTO rtp_stats
                    (ts, ssrc, src_ip, dst_ip, payload_type,
                     packets, bytes, lost, loss_pct, jitter_ms, mos, duration_s)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                """,
                    time.time(), stats.get("ssrc", ""),
                    hep["src_ip"], hep["dst_ip"],
                    stats.get("payload_type", 0),
                    stats.get("packets", 0), stats.get("bytes", 0),
                    stats.get("lost", 0), stats.get("loss_pct", 0),
                    stats.get("jitter_ms", 0), stats.get("mos", 0),
                    stats.get("duration_s", 0)
                )
        except Exception as e:
            log.error(f"Error persistiendo RTP: {e}")

    async def _broadcast(self, message: dict):
        """Envía mensaje a todos los websockets conectados."""
        dead = []
        for ws in self.ws_clients:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.ws_clients.discard(ws)

    async def cleanup_old(self, max_age: int = 3600):
        """Remueve llamadas antiguas del estado en memoria."""
        now = time.time()
        async with self.lock:
            old = [cid for cid, c in self.calls.items()
                   if now - c.last_seen > max_age]
            for cid in old:
                del self.calls[cid]


# ============================================================
# HEP COLLECTOR (UDP server asíncrono)
# ============================================================

class HEPCollectorProtocol(asyncio.DatagramProtocol):
    def __init__(self, state_mgr: StateManager):
        self.state_mgr = state_mgr

    def datagram_received(self, data: bytes, addr):
        hep = decode_hep(data)
        if not hep:
            return
        if HEP_AUTH_KEY and hep.get("auth_key") != HEP_AUTH_KEY:
            log.warning(f"HEP auth inválido desde {addr}")
            return

        proto_type = hep.get("proto_type", 0)
        payload = hep.get("payload", b"")

        if proto_type == 1:  # SIP
            parsed = parse_sip(payload)
            if parsed:
                asyncio.create_task(self.state_mgr.add_sip_message(hep, parsed))
        elif proto_type == 34:  # RTCP-JSON (nuestras stats)
            try:
                stats = json.loads(payload)
                asyncio.create_task(self.state_mgr.add_rtp_stats(hep, stats))
            except Exception as e:
                log.error(f"RTP stats parse error: {e}")


# ============================================================
# FASTAPI APP
# ============================================================

state_mgr: Optional[StateManager] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global state_mgr

    # Conexiones
    db_pool = await asyncpg.create_pool(DB_URL, min_size=2, max_size=10)
    redis_client = redis.from_url(REDIS_URL, decode_responses=True)

    # Asegurar schema
    await init_schema(db_pool)

    state_mgr = StateManager(redis_client, db_pool)

    # Iniciar colector HEP UDP
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: HEPCollectorProtocol(state_mgr),
        local_addr=("0.0.0.0", HEP_PORT)
    )
    log.info(f"HEP Collector escuchando en UDP/{HEP_PORT}")

    # Task de limpieza
    async def cleanup_loop():
        while True:
            await asyncio.sleep(300)
            await state_mgr.cleanup_old()

    cleanup_task = asyncio.create_task(cleanup_loop())

    yield

    cleanup_task.cancel()
    transport.close()
    await db_pool.close()
    await redis_client.close()


async def init_schema(pool):
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS sip_messages (
                id BIGSERIAL PRIMARY KEY,
                ts DOUBLE PRECISION NOT NULL,
                call_id TEXT,
                src_ip TEXT, src_port INT,
                dst_ip TEXT, dst_port INT,
                method TEXT,
                status_code INT,
                msg_type TEXT,
                from_uri TEXT, to_uri TEXT,
                user_agent TEXT,
                raw_payload TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sip_callid ON sip_messages(call_id);
            CREATE INDEX IF NOT EXISTS idx_sip_ts ON sip_messages(ts DESC);

            CREATE TABLE IF NOT EXISTS rtp_stats (
                id BIGSERIAL PRIMARY KEY,
                ts DOUBLE PRECISION NOT NULL,
                ssrc TEXT,
                src_ip TEXT, dst_ip TEXT,
                payload_type INT,
                packets INT, bytes BIGINT,
                lost INT, loss_pct REAL,
                jitter_ms REAL, mos REAL,
                duration_s REAL
            );
            CREATE INDEX IF NOT EXISTS idx_rtp_ts ON rtp_stats(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_rtp_ssrc ON rtp_stats(ssrc);

            CREATE TABLE IF NOT EXISTS hangup_events (
                id BIGSERIAL PRIMARY KEY,
                ts DOUBLE PRECISION NOT NULL,
                uniqueid TEXT, linkedid TEXT,
                channel TEXT, caller_id TEXT,
                exten TEXT, cause INT, cause_txt TEXT,
                category TEXT, hangup_source TEXT,
                duration_s REAL, details JSONB
            );
            CREATE INDEX IF NOT EXISTS idx_hangup_ts ON hangup_events(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_hangup_cat ON hangup_events(category);
        """)
        # Si TimescaleDB está disponible, convertir a hypertables
        try:
            await conn.execute(
                "SELECT create_hypertable('sip_messages','ts',"
                "chunk_time_interval => 3600, if_not_exists => TRUE);"
            )
            await conn.execute(
                "SELECT create_hypertable('rtp_stats','ts',"
                "chunk_time_interval => 3600, if_not_exists => TRUE);"
            )
            log.info("TimescaleDB hypertables configuradas")
        except Exception:
            log.info("TimescaleDB no disponible, usando PostgreSQL estándar")


app = FastAPI(title="VoIP Monitor", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])


# -------------------- ENDPOINTS --------------------

@app.get("/api/calls/live")
async def live_calls():
    """Llamadas actualmente activas."""
    return [
        {
            "call_id": c.call_id,
            "state": c.state,
            "from": c.from_uri, "to": c.to_uri,
            "first_seen": c.first_seen,
            "last_seen": c.last_seen,
            "duration": time.time() - c.first_seen,
            "messages_count": len(c.messages),
            "rtp_streams": c.rtp_streams,
            "alerts_count": len(c.alerts)
        }
        for c in state_mgr.calls.values()
        if c.state not in ("terminated", "cancelled")
    ]


@app.get("/api/calls/{call_id}")
async def call_detail(call_id: str):
    call = state_mgr.calls.get(call_id)
    if not call:
        # Buscar en DB
        async with state_mgr.db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM sip_messages WHERE call_id = $1 ORDER BY ts",
                call_id
            )
        if not rows:
            raise HTTPException(404, "Call not found")
        return {"call_id": call_id, "messages": [dict(r) for r in rows]}

    return {
        "call_id": call.call_id,
        "state": call.state,
        "from": call.from_uri, "to": call.to_uri,
        "user_agent": call.user_agent,
        "first_seen": call.first_seen,
        "last_seen": call.last_seen,
        "messages": [asdict(m) for m in call.messages],
        "rtp_streams": call.rtp_streams,
        "alerts": call.alerts
    }


@app.get("/api/search")
async def search(
    q: str = Query("", description="Filtro: from/to/call_id"),
    method: Optional[str] = None,
    status_code: Optional[int] = None,
    since: Optional[float] = None,
    limit: int = 100
):
    """Búsqueda tipo wireshark con filtros."""
    sql = ["SELECT * FROM sip_messages WHERE 1=1"]
    params = []
    if q:
        params.append(f"%{q}%")
        sql.append(f"AND (call_id ILIKE ${len(params)} OR "
                   f"from_uri ILIKE ${len(params)} OR "
                   f"to_uri ILIKE ${len(params)})")
    if method:
        params.append(method)
        sql.append(f"AND method = ${len(params)}")
    if status_code:
        params.append(status_code)
        sql.append(f"AND status_code = ${len(params)}")
    if since:
        params.append(since)
        sql.append(f"AND ts >= ${len(params)}")
    sql.append(f"ORDER BY ts DESC LIMIT {int(limit)}")

    async with state_mgr.db.acquire() as conn:
        rows = await conn.fetch(" ".join(sql), *params)
    return [dict(r) for r in rows]


@app.get("/api/stats/summary")
async def stats_summary(minutes: int = 15):
    since = time.time() - minutes * 60
    async with state_mgr.db.acquire() as conn:
        rtp = await conn.fetchrow("""
            SELECT
              COUNT(*) AS streams,
              AVG(mos) AS avg_mos,
              AVG(jitter_ms) AS avg_jitter,
              AVG(loss_pct) AS avg_loss,
              MAX(jitter_ms) AS max_jitter,
              MAX(loss_pct) AS max_loss
            FROM rtp_stats WHERE ts >= $1
        """, since)

        hangups = await conn.fetch("""
            SELECT category, COUNT(*) AS n
            FROM hangup_events WHERE ts >= $1
            GROUP BY category ORDER BY n DESC
        """, since)

    return {
        "window_minutes": minutes,
        "rtp": dict(rtp) if rtp else {},
        "hangups_by_category": [dict(r) for r in hangups]
    }


@app.post("/api/hangup-event")
async def receive_hangup(event: dict):
    """Endpoint para recibir eventos del AMI listener."""
    try:
        async with state_mgr.db.acquire() as conn:
            await conn.execute("""
                INSERT INTO hangup_events
                (ts, uniqueid, linkedid, channel, caller_id, exten,
                 cause, cause_txt, category, hangup_source,
                 duration_s, details)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
            """,
                event.get("hangup", time.time()),
                event.get("uniqueid", ""),
                event.get("linkedid", ""),
                event.get("channel", ""),
                event.get("caller_id_num", ""),
                event.get("exten", ""),
                event.get("cause", 0),
                event.get("cause_txt", ""),
                event.get("category", ""),
                event.get("hangup_source", ""),
                (event.get("hangup", 0) - event.get("started", 0)) if event.get("hangup") else 0,
                json.dumps(event.get("events", []))
            )
        await state_mgr._broadcast({"type": "hangup", "event": event})
        return {"ok": True}
    except Exception as e:
        log.exception("Error guardando hangup")
        raise HTTPException(500, str(e))


@app.websocket("/ws/live")
async def ws_live(ws: WebSocket):
    await ws.accept()
    state_mgr.ws_clients.add(ws)
    try:
        # Enviar snapshot inicial
        await ws.send_json({
            "type": "snapshot",
            "calls": [
                {"call_id": c.call_id, "state": c.state,
                 "from": c.from_uri, "to": c.to_uri}
                for c in state_mgr.calls.values()
                if c.state not in ("terminated", "cancelled")
            ]
        })
        while True:
            await ws.receive_text()  # keep-alive
    except WebSocketDisconnect:
        pass
    finally:
        state_mgr.ws_clients.discard(ws)


@app.get("/")
async def root():
    return {"service": "VoIP Monitor", "status": "running"}
