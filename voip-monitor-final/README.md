# VoIP Monitor — Herramienta tipo sngrep + Wireshark para Asterisk

Plataforma de observabilidad VoIP para tu servidor Asterisk 11 (CentOS 7).
Combina captura en vivo de SIP, análisis RTP (jitter/MOS/pérdida) y eventos
AMI de hangup con causecode en una sola interfaz web.

## ⚠️ Advertencia importante sobre tu entorno

**CentOS 7** está end-of-life desde junio de 2024. **Asterisk 11** está
end-of-life desde 2015 y usa `chan_sip`, que tiene problemas conocidos de
NAT/RTP que muy probablemente causan tus llamadas mudas. Esta herramienta
funcionará y te dará visibilidad inmediata, pero **planea migrar** a:
- Rocky Linux 9 / AlmaLinux 9
- Asterisk 20 LTS con `chan_pjsip`

Los síntomas de audio mudo o entrecortado se reducen drásticamente solo con
la migración.

---

## Arquitectura

```
┌─── Servidor Asterisk 11 (CentOS 7) ────┐
│                                         │
│   Asterisk ──AMI──> ami_listener.py    │
│                                         │
│   [tráfico red] ──> capture_agent.py   │
│                     (SIP + RTP)         │
│                                         │
└─────────────┬──────────┬────────────────┘
              │          │
    eventos AMI        HEP v3 (UDP 9060)
              │          │
              ▼          ▼
┌─── Servidor Monitor ───────────────────┐
│                                         │
│   FastAPI  ────┬── HEP Collector        │
│                ├── REST /api/*          │
│                └── WebSocket /ws/live   │
│                │                         │
│          TimescaleDB + Redis            │
└─────────────────────────────────────────┘
                 │
                 ▼
           Dashboard React
```

## Componentes

| Componente | Ubicación | Función |
|-----------|-----------|---------|
| `agent/capture_agent.py` | Servidor Asterisk | Sniffa SIP + RTP, calcula MOS/jitter, envía vía HEP v3 |
| `agent/ami_listener.py` | Servidor Asterisk | Conecta al AMI, captura eventos de hangup con causecode |
| `backend/main.py` | Servidor Monitor | HEP collector + API REST + WebSocket |
| `frontend/App.jsx` | Servidor Monitor | UI tipo sngrep con ladder diagram |
| `asterisk-config/` | Ref. Asterisk | Ajustes recomendados para resolver audio mudo |

## Deploy paso a paso

### 1. Servidor Monitor (puede ser un VPS separado o el mismo Asterisk)

```bash
cd docker
docker-compose up -d
```

Esto levanta:
- TimescaleDB en :5432
- Redis en :6379
- Backend FastAPI en :8000 (API) y :9060/udp (HEP)
- Frontend React en :3000

### 2. Servidor Asterisk (CentOS 7)

Instalar Python 3.9+ (CentOS 7 trae Python 2; necesitas IUS o SCL):

```bash
# Con SCL
sudo yum install -y centos-release-scl
sudo yum install -y rh-python38 rh-python38-python-devel gcc libpcap-devel
scl enable rh-python38 bash

# Copiar agente
git clone <tu-repo> /opt/voip-monitor
cd /opt/voip-monitor/agent
pip install -r requirements.txt

# Configurar agent.yaml con la IP del monitor
vi agent.yaml

# Configurar manager.conf en Asterisk (ver asterisk-config/manager.conf)
sudo cp asterisk-config/manager.conf /etc/asterisk/manager.conf
sudo asterisk -rx "manager reload"
```

### 3. Servicios systemd en el servidor Asterisk

Crear `/etc/systemd/system/voip-capture-agent.service`:

```ini
[Unit]
Description=VoIP Capture Agent
After=network.target asterisk.service

[Service]
Type=simple
User=root
ExecStart=/opt/rh/rh-python38/root/usr/bin/python3 /opt/voip-monitor/agent/capture_agent.py --config /opt/voip-monitor/agent/agent.yaml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Crear `/etc/systemd/system/voip-ami-listener.service`:

```ini
[Unit]
Description=VoIP AMI Listener
After=network.target asterisk.service

[Service]
Type=simple
User=root
ExecStart=/opt/rh/rh-python38/root/usr/bin/python3 /opt/voip-monitor/agent/ami_listener.py --config /opt/voip-monitor/agent/ami.yaml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable voip-capture-agent voip-ami-listener
sudo systemctl start voip-capture-agent voip-ami-listener
```

### 4. Ajustes críticos en Asterisk 11 para resolver audio mudo

Ver `asterisk-config/sip_tuning_readme.conf`. Puntos clave:

- `externaddr = TU_IP_PUBLICA`
- `localnet = ...` todas tus subredes privadas
- `nat = force_rport,comedia` (por peer y en general)
- `canreinvite = no` y `directmedia = no`
- `qualify = yes` + `qualifyfreq = 30`
- Firewall: abrir UDP 5060 y el rango RTP (10000-20000 típico)

## Uso del dashboard

**URL:** `http://monitor-server:3000`

Vistas disponibles:
- **Lista de llamadas activas** con estado, MOS, alertas
- **Ladder diagram** al hacer clic en una llamada (flujo SIP estilo sngrep)
- **Métricas RTP en vivo** por stream (jitter, loss, MOS, paquetes)
- **Alertas automáticas** cuando MOS<3.5, jitter>50ms o loss>3%
- **Cuelgues por categoría** (codec_issue, media_issue, network_issue, etc.)

## API REST (para integraciones)

| Endpoint | Descripción |
|----------|-------------|
| `GET /api/calls/live` | Llamadas activas ahora |
| `GET /api/calls/{call_id}` | Detalle completo (mensajes SIP + RTP) |
| `GET /api/search?q=...&method=INVITE&status_code=486` | Buscador tipo Wireshark |
| `GET /api/stats/summary?minutes=15` | Resumen agregado |
| `WS /ws/live` | Stream en tiempo real (mensajes SIP, alertas) |

Ejemplo de búsqueda:
```bash
# Todas las llamadas que recibieron 486 Busy
curl 'http://localhost:8000/api/search?status_code=486'

# Todos los INVITEs de un número específico
curl 'http://localhost:8000/api/search?q=3001234567&method=INVITE'
```

## Troubleshooting de llamadas mudas — checklist

Cuando detectes una llamada muda en el dashboard, verifica en este orden:

1. **¿Hay streams RTP?** Si `rtp_streams=[]` o `packets=0`:
   - El audio no está fluyendo. Problema de NAT o firewall.
   - En Asterisk: `rtp set debug on` + `sip show channel <canal>`
   - Revisa `SDP c=` en el INVITE: ¿anuncia IP privada?

2. **¿RTP en una sola dirección?** Si hay un stream pero no el de vuelta:
   - Firewall del cliente bloqueando RTP entrante.
   - NAT asimétrico. Asegúrate de `force_rport,comedia`.

3. **Jitter alto (>50ms) o loss >3%:**
   - Problema de red, no de Asterisk.
   - Verifica el ISP del cliente o de la VPS.
   - Considera bajar a G.729 si tienes ancho de banda limitado.

4. **Causecode del hangup:**
   - `47` (Resource unavailable) → casi siempre problema de RTP/audio.
   - `58` (Bearer not available) → codec mismatch. Revisa `allow=` del peer.
   - `102` (Timer expiry) → el otro lado no respondió a tiempo.
   - `34/38/41/42` → congestión o problemas de red en tu lado o del proveedor.

5. **Revisa CPU del servidor Asterisk:** transcoding alaw↔ulaw↔g729 es
   costoso. Si hay >70% CPU sostenido, Asterisk empieza a perder paquetes RTP.

## Alertas automáticas

Umbrales configurables vía variables de entorno en `docker-compose.yml`:

```yaml
ALERT_MOS_MIN: "3.5"      # MOS mínimo antes de alertar
ALERT_JITTER_MAX: "50"    # Jitter máximo en ms
ALERT_LOSS_MAX: "3.0"     # Pérdida máxima en %
```

Para conectar con Slack/Telegram/email, extiende `_broadcast` en
`backend/main.py` para enviar también a webhooks externos.

## Seguridad

- **HEP_AUTH_KEY**: cambiar el valor default en producción
- **AMI secret**: usar contraseña fuerte, limitar a IPs internas
- **TLS**: poner un reverse proxy (nginx) con certificado para el frontend
- **Firewall**: el puerto 9060 UDP solo debe ser accesible desde los agentes
- **fail2ban**: activar en el servidor Asterisk para proteger SIP

## Próximos pasos recomendados

1. **Migrar a Asterisk 20 + PJSIP** — resuelve la mayoría de issues de NAT/RTP.
2. **Integrar con HOMER** si crece el tráfico (HEP es compatible).
3. **Añadir grabación selectiva** cuando una llamada dispare alertas críticas.
4. **Dashboards Grafana** apuntando a TimescaleDB para SLA/reportería.
5. **Alerting a Slack/Telegram** extendiendo el `_broadcast`.

## Licencia

Código propio — libre de usar y modificar para tu infraestructura.
