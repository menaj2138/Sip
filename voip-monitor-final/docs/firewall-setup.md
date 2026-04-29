# Configuración de firewall y port forwarding — tu setup específico

## Diagrama de conexiones

```
┌────────────────────────────┐              ┌────────────────────────────────┐
│  Servidor Asterisk Miami   │              │  Red empresarial               │
│  IP pública: X.X.X.X       │              │  IP pública: Y.Y.Y.Y (fija)    │
│  IP privada cloud: 10.x    │              │                                 │
│                            │              │  ┌──────────────────────────┐  │
│  ┌──────────────────────┐  │              │  │  Router / Firewall       │  │
│  │ capture_agent.py     │  │              │  │  empresa                  │  │
│  │ ami_listener.py      │  │    HEP       │  │  (port forwarding)        │  │
│  └──────────────────────┘  │ ───UDP 9060──┼─▶│                           │  │
│                            │ ───TCP 8000──┼─▶│                           │  │
│                            │              │  └────────────┬─────────────┘  │
└────────────────────────────┘              │               │                │
                                             │               ▼                │
                                             │  ┌──────────────────────────┐  │
                                             │  │  Proxmox/ESXi host        │  │
                                             │  │  IP: 192.168.X.Y         │  │
                                             │  │                           │  │
                                             │  │  ┌────────────────────┐  │  │
                                             │  │  │  VM Monitor         │  │  │
                                             │  │  │  IP: 192.168.X.Z    │  │  │
                                             │  │  │  - Backend :8000    │  │  │
                                             │  │  │  - HEP :9060/udp    │  │  │
                                             │  │  │  - UI :3000         │  │  │
                                             │  │  └────────────────────┘  │  │
                                             │  └──────────────────────────┘  │
                                             └────────────────────────────────┘
```

## Paso 1 — Configuración en tu servidor Asterisk Miami

El firewall del **cloud provider** (AWS/GCP/Azure/DigitalOcean/etc.) debe permitir:

### Tráfico SALIENTE hacia tu empresa

| Destino | Puerto | Protocolo | Uso |
|---------|--------|-----------|-----|
| `Y.Y.Y.Y` (IP empresa) | 9060 | UDP | Envío HEP (SIP capturado) |
| `Y.Y.Y.Y` (IP empresa) | 8000 | TCP | Envío eventos AMI |

En la mayoría de clouds, el tráfico saliente viene por defecto abierto. Si tu provider tiene "security groups" o "firewall rules" restrictivas, agrega las reglas:

**AWS Security Group - Outbound:**
```
Type: Custom UDP, Port: 9060, Destination: Y.Y.Y.Y/32
Type: Custom TCP, Port: 8000, Destination: Y.Y.Y.Y/32
```

**iptables en el servidor Asterisk (redundante, buena práctica):**
```bash
iptables -A OUTPUT -p udp --dport 9060 -d Y.Y.Y.Y -j ACCEPT
iptables -A OUTPUT -p tcp --dport 8000 -d Y.Y.Y.Y -j ACCEPT
service iptables save  # CentOS 7
```

### Tráfico entrante (no se toca para el monitor)

El Asterisk sigue recibiendo llamadas normalmente — el monitor NO requiere puertos entrantes nuevos.

---

## Paso 2 — Port forwarding en tu router/firewall empresarial

Desde tu IP pública `Y.Y.Y.Y` debes redirigir hacia la IP privada de la VM:

### Reglas necesarias

| Origen permitido | Destino externo | Destino interno | Notas |
|------------------|-----------------|-----------------|-------|
| `X.X.X.X/32` (solo Miami) | `Y.Y.Y.Y:9060/UDP` | `VM_IP:9060/UDP` | HEP collector |
| `X.X.X.X/32` (solo Miami) | `Y.Y.Y.Y:8000/TCP` | `VM_IP:8000/TCP` | API para AMI events |
| **NO publicar** | `Y.Y.Y.Y:3000/TCP` | — | Dashboard: solo red interna |
| **NO publicar** | `Y.Y.Y.Y:5432/TCP` | — | DB: solo interno |

⚠️ **Crítico:** Restringe el origen al IP del servidor Asterisk. NO dejes los puertos abiertos a internet.

### Ejemplos por tipo de firewall

#### pfSense / OPNsense

1. Firewall → NAT → Port Forward → Add
2. Interface: WAN
3. Protocol: UDP (primera regla) / TCP (segunda regla)
4. Destination: WAN address
5. Destination port range: 9060 / 8000
6. Redirect target IP: `192.168.X.Z` (IP de tu VM)
7. Redirect target port: 9060 / 8000
8. **Source**: Single host — `X.X.X.X` (IP Miami)
9. Description: "VoIP Monitor HEP from Miami"

Esto crea automáticamente la regla de NAT + firewall allow.

#### Fortinet (FortiGate)

```
config firewall vip
    edit "voipmon-hep"
        set extip Y.Y.Y.Y
        set extintf "wan1"
        set mappedip "192.168.X.Z"
        set protocol udp
        set extport 9060
        set mappedport 9060
    next
    edit "voipmon-api"
        set extip Y.Y.Y.Y
        set extintf "wan1"
        set mappedip "192.168.X.Z"
        set protocol tcp
        set extport 8000
        set mappedport 8000
    next
end

config firewall policy
    edit 0
        set name "voipmon-inbound"
        set srcintf "wan1"
        set dstintf "lan"
        set srcaddr "miami-asterisk"  # address object con X.X.X.X
        set dstaddr "voipmon-hep" "voipmon-api"
        set action accept
        set schedule "always"
        set service "voipmon-ports"  # service object
    next
end
```

#### MikroTik RouterOS

```
/ip firewall nat
add chain=dstnat protocol=udp dst-port=9060 src-address=X.X.X.X \
    action=dst-nat to-addresses=192.168.X.Z to-ports=9060 \
    comment="VoIP Monitor HEP"
add chain=dstnat protocol=tcp dst-port=8000 src-address=X.X.X.X \
    action=dst-nat to-addresses=192.168.X.Z to-ports=8000 \
    comment="VoIP Monitor API"

/ip firewall filter
add chain=forward protocol=udp dst-port=9060 src-address=X.X.X.X \
    dst-address=192.168.X.Z action=accept
add chain=forward protocol=tcp dst-port=8000 src-address=X.X.X.X \
    dst-address=192.168.X.Z action=accept
```

#### Cisco ASA

```
object network miami-asterisk
 host X.X.X.X

object network voipmon-vm
 host 192.168.X.Z

nat (outside,inside) source static miami-asterisk miami-asterisk \
    destination static interface voipmon-vm service udp9060 udp9060

access-list OUTSIDE_IN extended permit udp object miami-asterisk \
    object voipmon-vm eq 9060
access-list OUTSIDE_IN extended permit tcp object miami-asterisk \
    object voipmon-vm eq 8000
```

#### Linux iptables genérico (si tu "router" es un Linux)

```bash
# Habilitar forwarding
echo 1 > /proc/sys/net/ipv4/ip_forward

# DNAT (port forwarding)
iptables -t nat -A PREROUTING -p udp --dport 9060 -s X.X.X.X \
    -j DNAT --to-destination 192.168.X.Z:9060
iptables -t nat -A PREROUTING -p tcp --dport 8000 -s X.X.X.X \
    -j DNAT --to-destination 192.168.X.Z:8000

# FORWARD allow
iptables -A FORWARD -p udp --dport 9060 -s X.X.X.X -d 192.168.X.Z -j ACCEPT
iptables -A FORWARD -p tcp --dport 8000 -s X.X.X.X -d 192.168.X.Z -j ACCEPT

# Masquerade de respuesta (si la VM no tiene ruta por defecto al router)
iptables -t nat -A POSTROUTING -d 192.168.X.Z -j MASQUERADE

# Persistir
iptables-save > /etc/iptables/rules.v4
```

---

## Paso 3 — Firewall interno de la VM

En la VM misma, abrir los puertos SOLO para los origenes correctos:

```bash
# En la VM (Rocky/Alma con firewalld):
firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
    source address='X.X.X.X' port port='9060' protocol='udp' accept"
firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
    source address='X.X.X.X' port port='8000' protocol='tcp' accept"
# Dashboard para toda la red interna
firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
    source address='192.168.0.0/16' port port='3000' protocol='tcp' accept"
firewall-cmd --reload

# En la VM (Ubuntu con ufw):
ufw allow from X.X.X.X to any port 9060 proto udp
ufw allow from X.X.X.X to any port 8000 proto tcp
ufw allow from 192.168.0.0/16 to any port 3000 proto tcp
ufw enable
```

El `install-monitor.sh` hace esto automáticamente.

---

## Paso 4 — Verificación end-to-end

Desde el servidor Asterisk Miami:

```bash
# Test 1: conectividad TCP a la API
curl -v http://Y.Y.Y.Y:8000/
# Esperado: HTTP 200 con JSON del status

# Test 2: UDP al HEP collector (no hay respuesta, solo verificar que no rebote ICMP unreachable)
echo "test" | nc -u -w 1 Y.Y.Y.Y 9060
# Si tarda 1s sin error, está abierto

# Test 3: verificar que el backend recibe el paquete HEP de prueba
# En la VM, mira el log:
docker logs voipmon-backend | tail -20

# Test 4: enviar un paquete HEP "hello" con el agente
/opt/voip-monitor/capture_agent.py --test-connectivity
```

Desde tu computadora en la red empresarial:

```bash
# Abre en navegador
http://VM_IP:3000

# Deberías ver el dashboard con "live" en verde
```

---

## Paso 5 — Configuración de red en Proxmox/ESXi

### Proxmox VE (recomendado)

Para la VM Linux del monitor:

**Opción 1: Bridge a red empresarial (recomendado)**
```
VM Hardware → Network Device
  Bridge: vmbr0 (tu bridge principal)
  Model: VirtIO (mejor rendimiento que E1000)
  MAC: automático
```
La VM obtiene IP del DHCP empresarial o la configuras estática.

**Opción 2: LXC Container (menor overhead)**
Si quieres exprimir más el hardware, usa un container LXC con Debian/Ubuntu/Rocky en lugar de VM completa:
```
pct create 101 local:vztmpl/rockylinux-9-default.tar.xz \
  --hostname voipmon \
  --memory 16384 \
  --cores 6 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --rootfs local-lvm:500 \
  --unprivileged 0  # importante para Docker dentro
```
⚠️ Para correr Docker en LXC necesitas `--unprivileged 0` + algunos mount flags. Si no quieres complicarte, usa VM normal.

### VMware ESXi

```
VM Settings → Network Adapter
  Port Group: VM Network (tu network empresarial)
  Adapter Type: VMXNET 3 (mejor rendimiento que E1000)
```

Asegúrate de que la VM tenga IP estática o reserva de DHCP para que nunca cambie.

---

## Alternativa: túnel VPN (más seguro)

Si prefieres no abrir puertos directos a internet, usa WireGuard entre Miami y tu empresa:

### WireGuard setup rápido

**En ambos servidores:**
```bash
# CentOS 7 en Asterisk
yum install -y epel-release
yum install -y wireguard-tools

# Ubuntu/Rocky en VM monitor
apt/yum install -y wireguard
```

**Configuración `wg0.conf`:**

En Miami (Asterisk):
```ini
[Interface]
PrivateKey = <privkey-miami>
Address = 10.10.0.1/24
ListenPort = 51820

[Peer]
PublicKey = <pubkey-empresa>
AllowedIPs = 10.10.0.2/32
Endpoint = Y.Y.Y.Y:51820
PersistentKeepalive = 25
```

En la VM (empresa):
```ini
[Interface]
PrivateKey = <privkey-empresa>
Address = 10.10.0.2/24
ListenPort = 51820

[Peer]
PublicKey = <pubkey-miami>
AllowedIPs = 10.10.0.1/32
Endpoint = X.X.X.X:51820
PersistentKeepalive = 25
```

Luego en `agent.yaml` de Miami apuntas a `10.10.0.2` (IP del túnel) en lugar de `Y.Y.Y.Y`.

**Ventajas:**
- No expones HEP/API al internet público
- Todo el tráfico cifrado (AES-256 vía ChaCha20-Poly1305)
- Si cambia tu IP empresarial, solo actualizas el Endpoint
- Solo abres UN puerto en tu firewall (51820/UDP) en vez de dos

---

## Monitoreo y troubleshooting

### Ver si el agente está enviando datos

En el servidor Asterisk Miami:
```bash
tail -f /var/log/voip-monitor/capture_agent.log
```

Deberías ver líneas como:
```
[INFO] Nuevo stream RTP: ssrc=0x12345678 192.168.x.x:18302 -> 10.0.0.x:10456 PT=0
[INFO] Stream terminado: ssrc=0x12345678 packets=1500 loss=0.00% jitter=4.32ms MOS=4.4
```

### Ver si el monitor está recibiendo

En la VM:
```bash
docker exec voipmon-backend tcpdump -i any -n udp port 9060 -c 10
# O en vivo:
docker logs -f voipmon-backend
```

### Problema común: No llegan paquetes

Checklist en orden:
1. `iptables -L -n -v` en Miami → ¿hay paquetes salientes en UDP 9060?
2. `tcpdump -i any udp port 9060` en la VM → ¿llegan?
3. Security group del cloud → ¿permite salida?
4. Port forwarding empresa → ¿configurado con origen correcto?
5. ¿Cambió tu IP pública? `curl ifconfig.me` desde adentro

### Performance tuning si hay pérdida

Con 100+ llamadas simultáneas, si el capture_agent pierde paquetes:
```bash
# Aumentar buffer de socket RAW
sysctl -w net.core.rmem_max=134217728
sysctl -w net.core.rmem_default=67108864
# Persistir
echo "net.core.rmem_max=134217728" >> /etc/sysctl.conf
echo "net.core.rmem_default=67108864" >> /etc/sysctl.conf
```

Si persiste, en `agent.yaml`:
```yaml
capture:
  rtp_sampling_ratio: 10  # procesa 1 de cada 10 paquetes RTP para stats
```

Esto reduce 10× el trabajo sin perder precisión significativa en MOS/jitter (son métricas estadísticas).
