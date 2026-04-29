# VoIP Monitor — Guía de Deployment
## Setup: Asterisk Miami (100+ llamadas) + VM empresa (Proxmox/ESXi)

---

## Resumen del deployment

```
Miami (cloud)                    Empresa (servidor físico)
┌───────────────────┐           ┌─────────────────────────┐
│ Asterisk 11       │           │ Proxmox/ESXi            │
│ + agentes (80MB)  │──HEP──▶   │  └─ VM Linux            │
│                   │──HTTP─▶   │     └─ Docker stack     │
└───────────────────┘           └─────────────────────────┘
```

Tiempo estimado: **45-60 minutos** total (30min Miami + 30min empresa).

---

## PASO 1: Preparar la VM en tu servidor físico

### A. Crear VM en Proxmox/ESXi

**Proxmox:**
```bash
# Desde shell del Proxmox host
qm create 101 --name voipmon \
  --memory 16384 --cores 6 --sockets 1 \
  --net0 virtio,bridge=vmbr0 \
  --scsi0 local-lvm:500 \
  --ostype l26 --boot order=scsi0

# Montar ISO de Rocky Linux 9
qm set 101 --ide2 local:iso/Rocky-9-latest-x86_64-minimal.iso,media=cdrom

# Arrancar e instalar Rocky 9 minimal
qm start 101
# Conecta por consola: IP estática 192.168.X.Z/24
```

**ESXi:**
1. New Virtual Machine → Rocky Linux 9 (64-bit)
2. 6 vCPU, 16GB RAM
3. Disk 1: 50GB (thin provision) — sistema
4. Disk 2: 500GB (thick eager zeroed) — datos `/var/lib/voip-monitor`
5. Network: VM Network (tu LAN empresarial)
6. Install OS → Rocky Linux 9 minimal ISO

### B. Post-instalación básica

SSH a la VM recién instalada:

```bash
# Actualizar sistema
dnf update -y

# Configurar IP estática si no lo hiciste en instalación
nmcli con mod <nombre-interfaz> \
  ipv4.addresses 192.168.X.Z/24 \
  ipv4.gateway 192.168.X.1 \
  ipv4.dns "8.8.8.8 1.1.1.1" \
  ipv4.method manual
nmcli con up <nombre-interfaz>

# Herramientas básicas
dnf install -y git curl wget nano htop

# Firewall (se configura después con el script)
systemctl enable --now firewalld

# Timezone
timedatectl set-timezone America/Bogota
```

---

## PASO 2: Configurar port forwarding en router empresarial

**Antes de instalar el monitor**, asegúrate de tener las IPs:
- IP pública Miami (Asterisk): `X.X.X.X` — consíguelo con `curl ifconfig.me` desde el servidor
- IP pública empresa: `Y.Y.Y.Y` — consíguelo desde tu router o `curl ifconfig.me` desde cualquier PC interno
- IP privada VM: `192.168.X.Z` — la que configuraste arriba

### Port forwarding (ejemplo genérico)

Accede a tu router/firewall empresarial y configura:

| Protocolo | Puerto externo | IP interna | Puerto interno | Origen permitido |
|-----------|----------------|------------|----------------|------------------|
| UDP | 9060 | 192.168.X.Z | 9060 | X.X.X.X (Miami) |
| TCP | 8000 | 192.168.X.Z | 8000 | X.X.X.X (Miami) |

**CRÍTICO:** El "origen permitido" o "source filter" DEBE estar configurado. No dejes estos puertos abiertos a `0.0.0.0/0`.

Si tu router no tiene interfaz web, revisa `docs/firewall-setup.md` incluido en el tarball para ejemplos específicos de pfSense, Mikrotik, Fortinet, etc.

---

## PASO 3: Instalar el monitor en la VM

### A. Descargar el proyecto

```bash
# En la VM
cd /opt
curl -O https://TU-URL/voip-monitor.tar.gz
tar xzf voip-monitor.tar.gz
cd voip-monitor
```

### B. Ejecutar el instalador

```bash
cd install-scripts
chmod +x install-monitor.sh
./install-monitor.sh
```

El script preguntará:
- **IP pública del servidor Asterisk (Miami):** `X.X.X.X`
- **Auth Key HEP:** Copia el que generes aquí (lo usarás en Miami)
- **IP privada de esta VM:** `192.168.X.Z`
- **Dominio o IP pública para acceder al dashboard:** `Y.Y.Y.Y` o `voipmon.tuempresa.com` si tienes DNS
- **Umbrales de alertas:** Enter para defaults (MOS 3.5, jitter 50ms, loss 3%)

El instalador hará:
1. Instalar Docker + docker-compose
2. Crear volúmenes persistentes
3. Configurar firewall con reglas específicas
4. Construir imágenes Docker
5. Levantar TimescaleDB + Redis + Backend + Frontend
6. Configurar backup automático diario

**Duración:** 5-10 minutos (depende de red para descargar imágenes Docker).

### C. Verificar que funciona

```bash
# Ver que todos los containers están UP
docker ps

# Deberías ver:
# voipmon-db        Up
# voipmon-redis     Up
# voipmon-backend   Up
# voipmon-frontend  Up

# Probar el API
curl http://localhost:8000/
# Esperado: {"service":"VoIP Monitor","status":"running"}

# Probar el dashboard desde tu PC empresarial
# Abrir navegador: http://192.168.X.Z:3000
# Deberías ver el dashboard (vacío, sin datos aún)
```

Si algún container no arranca:
```bash
docker logs voipmon-backend
docker logs voipmon-db
```

---

## PASO 4: Instalar agentes en servidor Asterisk Miami

### A. Conectarte al servidor Asterisk

```bash
ssh root@X.X.X.X
```

### B. Descargar el proyecto

```bash
cd /tmp
scp usuario@Y.Y.Y.Y:/opt/voip-monitor.tar.gz .
# O descarga directo:
# curl -O https://TU-URL/voip-monitor.tar.gz
tar xzf voip-monitor.tar.gz
cd voip-monitor
```

### C. Ejecutar el instalador del agente

```bash
cd install-scripts
chmod +x install-agent.sh
./install-agent.sh
```

El script preguntará:
- **IP del servidor Monitor:** `Y.Y.Y.Y` (tu IP pública empresarial)
- **Puerto HEP:** 9060 (default)
- **Puerto API:** 8000 (default)
- **Auth key:** El MISMO que generaste en install-monitor.sh
- **ID de este agente:** 2001 (default, si tienes múltiples Asterisk usa 2002, 2003...)
- **Interfaz de red:** `eth0` típico, o `ens3`, `enp0s3` — usa `ip a` para ver
- **Puerto SIP:** 5060
- **Rango RTP:** 10000-20000 (verifica en `/etc/asterisk/rtp.conf`)

El instalador hará:
1. Instalar Python 3.8 vía SCL (CentOS 7) o repos nativos
2. Instalar libpcap, tcpdump, dependencias
3. Copiar los agentes a `/opt/voip-monitor`
4. Configurar AMI en Asterisk (backup previo automático)
5. Crear servicios systemd
6. Configurar firewall local
7. Arrancar los servicios

**Duración:** 5-10 minutos.

### D. Verificar conectividad

```bash
# Desde el servidor Asterisk Miami, probar conectividad al monitor:

# Test 1: TCP al API
curl -v http://Y.Y.Y.Y:8000/
# Esperado: JSON con status

# Test 2: UDP al HEP (nc debe estar instalado)
echo "test" | nc -u -w 1 Y.Y.Y.Y 9060
# Esperado: sin error (timeout 1s silencioso = puerto abierto)

# Test 3: Ver logs del agente
tail -f /var/log/voip-monitor/capture_agent.log

# Deberías ver algo como:
# [INFO] Iniciando captura en iface=eth0 filter=udp and ...
# (aún no habrá streams RTP si no hay llamadas activas)
```

### E. Verificar que AMI funciona

```bash
# Estado del servicio AMI listener
systemctl status voip-ami-listener

tail -f /var/log/voip-monitor/ami_listener.log
# Esperado:
# [INFO] AMI conectado: Asterisk Call Manager/X.Y.Z
# [INFO] AMI login OK
```

---

## PASO 5: Generar tráfico de prueba

Para verificar que todo el pipeline funciona:

### A. Hacer una llamada de prueba

Desde cualquier extensión registrada, llama a otra extensión o haz una llamada saliente.

### B. Monitorear en tiempo real

**En el dashboard (http://192.168.X.Z:3000):**
- Deberías ver la llamada aparecer en la lista
- Al hacer clic, ver el ladder diagram (flujo SIP)
- Ver las métricas RTP (jitter, MOS, loss)

**En los logs del servidor Miami:**
```bash
# Ver que detectó SIP
tail -f /var/log/voip-monitor/capture_agent.log | grep "SIP"

# Ver que detectó RTP
tail -f /var/log/voip-monitor/capture_agent.log | grep "RTP"
```

**En los logs del monitor (VM):**
```bash
docker logs -f voipmon-backend | grep HEP
# Deberías ver:
# Procesando paquete HEP de X.X.X.X
```

### C. Verificar que el hangup se registró

Cuelga la llamada. En el dashboard:
- La llamada debería cambiar a estado "terminated"
- Si hubo problemas de audio, aparecerán alertas

En el monitor:
```bash
docker exec -it voipmon-db psql -U voip voipmon -c "SELECT * FROM hangup_events ORDER BY ts DESC LIMIT 5;"
```

Deberías ver el evento con `cause`, `cause_txt`, `category`.

---

## PASO 6: Configuración avanzada (opcional pero recomendada)

### A. Ajustar Asterisk para resolver audio mudo

En el servidor Miami, edita `/etc/asterisk/sip.conf` (ver archivo completo en `asterisk-config/sip_tuning_readme.conf`):

Puntos clave:
```ini
[general]
externaddr = X.X.X.X   ; tu IP pública de Miami
localnet = 10.0.0.0/255.0.0.0
nat = force_rport,comedia
canreinvite = no
directmedia = no
qualify = yes
qualifyfreq = 30
rtptimeout = 60
```

```bash
asterisk -rx "sip reload"
```

### B. Ajustar muestreo RTP si hay carga alta

Si ves en el dashboard que el agente está perdiendo paquetes (CPU >80% en htop), ajusta el muestreo.

Edita `/etc/voip-monitor/agent.yaml`:
```yaml
capture:
  rtp_sampling_ratio: 10  # procesa 1 de cada 10 paquetes RTP
```

```bash
systemctl restart voip-capture-agent
```

Esto reduce 90% la carga CPU sin afectar significativamente la precisión de MOS/jitter.

### C. Configurar retención de datos

Por defecto:
- SIP messages: 30 días
- RTP stats: 90 días
- Hangup events: 1 año

Para ajustar (en la VM):
```bash
docker exec -it voipmon-db psql -U voip voipmon

-- Cambiar a 60 días
SELECT remove_retention_policy('sip_messages');
SELECT add_retention_policy('sip_messages', INTERVAL '60 days');
```

### D. Configurar HTTPS (recomendado para producción)

En la VM, instala nginx como reverse proxy:

```bash
dnf install -y nginx certbot python3-certbot-nginx

# Si tienes dominio (ej: voipmon.tuempresa.com)
certbot --nginx -d voipmon.tuempresa.com

# Edita /etc/nginx/conf.d/voipmon.conf
upstream backend {
    server localhost:8000;
}
upstream frontend {
    server localhost:3000;
}
server {
    listen 443 ssl;
    server_name voipmon.tuempresa.com;
    
    ssl_certificate /etc/letsencrypt/live/voipmon.tuempresa.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/voipmon.tuempresa.com/privkey.pem;
    
    location /api/ {
        proxy_pass http://backend;
        proxy_http_version 1.1;
    }
    location /ws/ {
        proxy_pass http://backend;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
    location / {
        proxy_pass http://frontend;
    }
}

systemctl enable --now nginx
```

Ahora accede por https://voipmon.tuempresa.com

---

## PASO 7: Backups y mantenimiento

### A. Backup automático

Ya configurado por el instalador. Verifica:
```bash
crontab -l
# Debería mostrar: 0 2 * * * /opt/voip-monitor/backup.sh

# Los backups se guardan en:
ls -lh /var/lib/voip-monitor/backups/
```

### B. Restaurar un backup

```bash
cd /opt/voip-monitor
docker-compose exec -T db psql -U voip voipmon < backup_20260424.sql
```

### C. Actualizar el sistema

```bash
# VM monitor
cd /opt/voip-monitor
git pull  # si usas repo git
docker-compose down
docker-compose build
docker-compose up -d

# Servidor Asterisk (agentes)
cd /opt/voip-monitor
git pull
pip install -r agent/requirements.txt --upgrade
systemctl restart voip-capture-agent voip-ami-listener
```

---

## Troubleshooting

### Problema: No llegan datos al dashboard

**Checklist:**
1. ¿Los servicios en Miami están corriendo?
   ```bash
   systemctl status voip-capture-agent voip-ami-listener
   ```

2. ¿El agente puede alcanzar al monitor?
   ```bash
   curl http://Y.Y.Y.Y:8000/
   nc -u -z -v Y.Y.Y.Y 9060
   ```

3. ¿El monitor está recibiendo?
   ```bash
   docker exec voipmon-backend tcpdump -i any -n udp port 9060 -c 5
   ```

4. ¿El firewall empresarial tiene las reglas?
   - Verifica en la UI de tu router que el port forwarding está activo

5. ¿Cambió la IP pública de Miami o de tu empresa?
   ```bash
   # Desde Miami:
   curl ifconfig.me
   # Compara con lo que configuraste
   ```

### Problema: Dashboard muestra "offline"

WebSocket no conecta. Revisa:
```bash
# En navegador, consola de desarrollador (F12), pestaña Network
# Debería haber una conexión WS a ws://IP:8000/ws/live
# Si dice "failed", probablemente firewall bloqueando
```

### Problema: Llamadas aparecen sin streams RTP

1. ¿El rango de puertos RTP es correcto?
   ```bash
   grep -E "rtpstart|rtpend" /etc/asterisk/rtp.conf
   # Debe coincidir con agent.yaml
   ```

2. ¿Scapy está viendo tráfico?
   ```bash
   tcpdump -i eth0 -n udp portrange 10000-20000 -c 10
   # Deberías ver paquetes durante una llamada activa
   ```

### Problema: CPU alta en servidor Asterisk

Aumenta el `rtp_sampling_ratio`:
```bash
vi /etc/voip-monitor/agent.yaml
# rtp_sampling_ratio: 10  (o hasta 20 si sigue alto)
systemctl restart voip-capture-agent
```

---

## Métricas de éxito

Después del deployment completo, deberías poder:

✅ Ver llamadas activas en tiempo real en el dashboard  
✅ Hacer clic en una llamada y ver el ladder diagram SIP  
✅ Ver métricas RTP (MOS, jitter, loss) por stream  
✅ Recibir alertas cuando MOS < 3.5 o jitter > 50ms  
✅ Buscar llamadas históricas por número/call-id  
✅ Ver estadísticas agregadas de cuelgues por categoría  
✅ Filtrar eventos como en Wireshark (método SIP, status code)  

---

## Próximos pasos recomendados

1. **Migrar a Asterisk 20 + PJSIP** — esto solo te resolverá el 70% de problemas de audio
2. **Integrar alertas con Slack/Telegram** (extiende `_broadcast` en backend)
3. **Dashboards Grafana** apuntando a TimescaleDB para reportes ejecutivos
4. **Grabación automática** cuando una llamada dispara alertas críticas
5. **Segunda región** — agregar otro servidor Asterisk enviando al mismo monitor

---

## Soporte y recursos

- Logs importantes:
  - Agente: `/var/log/voip-monitor/*.log`
  - Monitor: `docker logs voipmon-backend`
  - DB: `docker logs voipmon-db`

- Comandos útiles:
  ```bash
  # En Miami
  systemctl status voip-capture-agent
  journalctl -u voip-capture-agent -f
  
  # En VM
  docker-compose ps
  docker-compose logs -f backend
  docker exec -it voipmon-db psql -U voip voipmon
  ```

- Archivos de configuración:
  - Agente: `/etc/voip-monitor/agent.yaml`
  - AMI: `/etc/voip-monitor/ami.yaml`
  - Docker: `/opt/voip-monitor/docker-compose.yml`

---

**¡Deployment completo!** 🎉
