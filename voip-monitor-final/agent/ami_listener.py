#!/usr/bin/env python3
"""
AMI Listener
============
Se conecta al AMI de Asterisk 11 y captura eventos relevantes:
- Newchannel, Dial, Bridge, Hangup
- Extrae Cause + Cause-txt para saber POR QUÉ colgó la llamada
- Envía eventos al backend vía HTTP (o vía HEP tipo log)

Códigos de Cause Q.850 más comunes en Asterisk:
    16 = Normal Clearing          (colgó normal)
    17 = User Busy                (ocupado)
    18 = No User Response         (no contestó)
    19 = No Answer                (no contestó - alerting timeout)
    21 = Call Rejected            (rechazó)
    27 = Destination out of order
    28 = Invalid number format
    31 = Normal, unspecified      (genérico)
    34 = No circuit/channel available  ← saturación
    38 = Network out of order     ← problema de red
    41 = Temporary failure        ← problema transitorio
    42 = Switching equipment congestion
    44 = Requested channel not available
    47 = Resource unavailable, unspecified  ← típico en llamadas mudas
    50 = Requested facility not subscribed
    58 = Bearer capability not available (codec mismatch!)  ← MUY IMPORTANTE
    63 = Service or option not available, unspecified
    65 = Bearer capability not implemented
    79 = Service not implemented
    88 = Incompatible destination
   102 = Recovery on timer expiry  ← timeout, problema de señalización
   111 = Protocol error

Compatibilidad: Asterisk 1.8, 11, 13, 16, 18, 20+
"""

import asyncio
import json
import logging
import socket
import time
from dataclasses import dataclass, field, asdict
from typing import Dict, Optional

import aiohttp

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
log = logging.getLogger("ami_listener")


# Mapa de causas Q.850 a descripción en español + categoría para alertas
CAUSE_MAP = {
    16: ("Normal Clearing", "normal"),
    17: ("User Busy", "busy"),
    18: ("No User Response", "no_answer"),
    19: ("No Answer", "no_answer"),
    21: ("Call Rejected", "rejected"),
    27: ("Destination out of order", "error"),
    28: ("Invalid number", "error"),
    31: ("Normal, unspecified", "normal"),
    34: ("No circuit available (congestion)", "network_issue"),
    38: ("Network out of order", "network_issue"),
    41: ("Temporary failure", "network_issue"),
    42: ("Switching equipment congestion", "network_issue"),
    44: ("Requested channel not available", "network_issue"),
    47: ("Resource unavailable (possible RTP/audio issue)", "media_issue"),
    50: ("Facility not subscribed", "error"),
    58: ("Bearer capability not available (codec mismatch)", "codec_issue"),
    63: ("Service not available", "error"),
    65: ("Bearer capability not implemented", "codec_issue"),
    79: ("Service not implemented", "error"),
    88: ("Incompatible destination", "error"),
    102: ("Recovery on timer expiry (signaling timeout)", "timeout"),
    111: ("Protocol error", "protocol_error"),
}


@dataclass
class CallRecord:
    """Registro de una llamada en curso."""
    uniqueid: str
    linkedid: str = ""
    channel: str = ""
    caller_id_num: str = ""
    caller_id_name: str = ""
    exten: str = ""
    context: str = ""
    state: str = "Down"
    started: float = field(default_factory=time.time)
    answered: Optional[float] = None
    hangup: Optional[float] = None
    cause: Optional[int] = None
    cause_txt: str = ""
    hangup_source: str = ""  # quién inició el hangup
    bridged_with: Optional[str] = None
    events: list = field(default_factory=list)

    def add_event(self, event_type: str, details: dict = None):
        self.events.append({
            "ts": time.time(),
            "type": event_type,
            **(details or {})
        })


class AMIClient:
    """
    Cliente AMI asíncrono, compatible con Asterisk 1.8 / 11 / moderno.
    Protocolo AMI: líneas tipo 'Key: Value\\r\\n', terminadas con '\\r\\n\\r\\n'.
    """

    def __init__(self, host: str, port: int, username: str, secret: str):
        self.host = host
        self.port = port
        self.username = username
        self.secret = secret
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.event_handlers = []
        self.action_id = 0

    async def connect(self):
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        # Banner: "Asterisk Call Manager/X.Y.Z"
        banner = await self.reader.readline()
        log.info(f"AMI conectado: {banner.decode().strip()}")
        await self._login()

    async def _login(self):
        self.action_id += 1
        action = (
            f"Action: Login\r\n"
            f"Username: {self.username}\r\n"
            f"Secret: {self.secret}\r\n"
            f"Events: call,cdr,hangup_request\r\n"
            f"ActionID: {self.action_id}\r\n\r\n"
        )
        self.writer.write(action.encode())
        await self.writer.drain()
        # Leer respuesta hasta doble CRLF
        resp = await self._read_message()
        if resp.get("Response") == "Success":
            log.info("AMI login OK")
        else:
            raise RuntimeError(f"AMI login falló: {resp}")

    async def _read_message(self) -> Dict[str, str]:
        """Lee un mensaje AMI (delimitado por \\r\\n\\r\\n)."""
        msg = {}
        while True:
            line = await self.reader.readline()
            if not line:
                raise ConnectionError("AMI cerró la conexión")
            line = line.decode(errors="ignore").rstrip("\r\n")
            if line == "":
                return msg
            if ":" in line:
                key, _, value = line.partition(":")
                msg[key.strip()] = value.strip()

    def on_event(self, handler):
        self.event_handlers.append(handler)

    async def listen(self):
        while True:
            try:
                msg = await self._read_message()
            except ConnectionError:
                log.warning("AMI desconectado, reconectando en 5s...")
                await asyncio.sleep(5)
                await self.connect()
                continue

            if "Event" in msg:
                for h in self.event_handlers:
                    try:
                        await h(msg)
                    except Exception as e:
                        log.exception(f"Error en handler: {e}")


class CallTracker:
    """
    Rastrea llamadas usando eventos AMI.
    Funciona con Asterisk 11 (eventos clásicos) y versiones modernas.
    """

    def __init__(self, forward_url: Optional[str] = None):
        self.calls: Dict[str, CallRecord] = {}
        self.forward_url = forward_url
        self.session: Optional[aiohttp.ClientSession] = None

    async def start(self):
        self.session = aiohttp.ClientSession()

    async def handle_event(self, event: dict):
        etype = event.get("Event", "")
        uid = event.get("Uniqueid", "")

        if etype == "Newchannel":
            self._on_newchannel(event)
        elif etype == "Newstate":
            self._on_newstate(event)
        elif etype == "Dial" or etype == "DialBegin":
            self._on_dial(event)
        elif etype == "Bridge" or etype == "BridgeEnter":
            self._on_bridge(event)
        elif etype == "HangupRequest" or etype == "SoftHangupRequest":
            self._on_hangup_request(event)
        elif etype == "Hangup":
            await self._on_hangup(event)
        elif etype == "Cdr":
            # CDR evento disponible en A11 si está activado
            await self._on_cdr(event)

    def _get_or_create(self, uid: str, event: dict) -> CallRecord:
        if uid not in self.calls:
            self.calls[uid] = CallRecord(
                uniqueid=uid,
                linkedid=event.get("Linkedid", uid),
                channel=event.get("Channel", ""),
                caller_id_num=event.get("CallerIDNum", "") or event.get("CallerIDNumber", ""),
                caller_id_name=event.get("CallerIDName", ""),
                exten=event.get("Exten", ""),
                context=event.get("Context", "")
            )
        return self.calls[uid]

    def _on_newchannel(self, event: dict):
        rec = self._get_or_create(event["Uniqueid"], event)
        rec.add_event("NewChannel", {"channel": event.get("Channel")})

    def _on_newstate(self, event: dict):
        uid = event.get("Uniqueid", "")
        if uid in self.calls:
            rec = self.calls[uid]
            rec.state = event.get("ChannelStateDesc", rec.state)
            if rec.state == "Up" and rec.answered is None:
                rec.answered = time.time()
            rec.add_event("StateChange", {"state": rec.state})

    def _on_dial(self, event: dict):
        uid = event.get("Uniqueid", event.get("UniqueID", ""))
        if uid in self.calls:
            self.calls[uid].add_event("Dial", {
                "destination": event.get("Destination", ""),
                "dialstatus": event.get("DialStatus", "")
            })

    def _on_bridge(self, event: dict):
        uid1 = event.get("Uniqueid1", event.get("Uniqueid", ""))
        uid2 = event.get("Uniqueid2", "")
        if uid1 in self.calls:
            self.calls[uid1].bridged_with = uid2
            self.calls[uid1].add_event("Bridge", {"other": uid2})

    def _on_hangup_request(self, event: dict):
        uid = event.get("Uniqueid", "")
        if uid in self.calls:
            self.calls[uid].hangup_source = event.get("Channel", "unknown")
            self.calls[uid].add_event("HangupRequest")

    async def _on_hangup(self, event: dict):
        uid = event.get("Uniqueid", "")
        if uid not in self.calls:
            return

        rec = self.calls[uid]
        rec.hangup = time.time()
        try:
            rec.cause = int(event.get("Cause", 0))
        except ValueError:
            rec.cause = 0
        rec.cause_txt = event.get("Cause-txt", "") or event.get("CauseTxt", "")

        cause_info = CAUSE_MAP.get(rec.cause, (rec.cause_txt or "Unknown", "unknown"))
        log.info(f"HANGUP {rec.channel} cause={rec.cause} ({cause_info[0]}) "
                 f"category={cause_info[1]} duration={rec.hangup - rec.started:.1f}s")

        rec.add_event("Hangup", {
            "cause": rec.cause,
            "cause_txt": rec.cause_txt,
            "category": cause_info[1]
        })

        await self._forward(rec, cause_info[1])
        del self.calls[uid]

    async def _on_cdr(self, event: dict):
        # Útil para obtener billsec, disposition final
        uid = event.get("UniqueID", "")
        if uid in self.calls:
            self.calls[uid].add_event("CDR", {
                "billsec": event.get("BillableSeconds", "0"),
                "disposition": event.get("Disposition", "")
            })

    async def _forward(self, rec: CallRecord, category: str):
        """Envía el registro completo al backend."""
        if not self.forward_url or not self.session:
            return
        try:
            payload = asdict(rec)
            payload["category"] = category
            async with self.session.post(self.forward_url, json=payload,
                                          timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status >= 400:
                    log.warning(f"Backend respondió {r.status}")
        except Exception as e:
            log.error(f"Error reenviando al backend: {e}")


async def main():
    import argparse, yaml
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="ami.yaml")
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = yaml.safe_load(f)

    tracker = CallTracker(forward_url=cfg.get("backend_url"))
    await tracker.start()

    client = AMIClient(
        host=cfg["ami"]["host"],
        port=cfg["ami"]["port"],
        username=cfg["ami"]["username"],
        secret=cfg["ami"]["secret"]
    )
    client.on_event(tracker.handle_event)
    await client.connect()
    await client.listen()


if __name__ == "__main__":
    asyncio.run(main())
