#!/bin/bash
# ============================================================
# install-monitor.sh
# Instalador del VoIP Monitor Backend + DB + UI
# Destinado a: VM Linux (Rocky/Ubuntu/Debian) en ESXi o Proxmox
# ============================================================

set -euo pipefail

# ---------- Configuración ----------
INSTALL_DIR="/opt/voip-monitor"
DATA_DIR="/var/lib/voip-monitor"
LOG_DIR="/var/log/voip-monitor"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info()  { echo -e "${BLUE}[INFO]${NC} $*"; }
log_ok()    { echo -e "${GREEN}[OK]${NC} $*"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*" >&2; }
die()       { log_error "$*"; exit 1; }

check_root() {
    [[ $EUID -eq 0 ]] || die "Debe ejecutarse como root"
}

detect_os() {
    [[ -f /etc/os-release ]] || die "No se puede detectar OS"
    source /etc/os-release
    log_info "OS: $PRETTY_NAME"
    case "$ID" in
        ubuntu|debian) PKG_MGR="apt-get"; INSTALL_CMD="apt-get install -y" ;;
        centos|rocky|almalinux|rhel|fedora) PKG_MGR="yum"; INSTALL_CMD="yum install -y" ;;
        *) die "OS no soportado: $ID" ;;
    esac
}

check_resources() {
    local cpu_count ram_gb disk_gb
    cpu_count=$(nproc)
    ram_gb=$(($(grep MemTotal /proc/meminfo | awk '{print $2}') / 1024 / 1024))
    disk_gb=$(df -BG "$DATA_DIR" 2>/dev/null | awk 'NR==2{print $4}' | tr -d 'G' || echo "0")
    [[ -z "$disk_gb" || "$disk_gb" == "0" ]] && disk_gb=$(df -BG / | awk 'NR==2{print $4}' | tr -d 'G')

    log_info "Recursos: ${cpu_count} vCPU, ${ram_gb}GB RAM, ${disk_gb}GB libre"

    [[ $cpu_count -lt 4 ]] && log_warn "Se recomiendan 6+ vCPU para 100+ llamadas simultáneas"
    [[ $ram_gb -lt 8 ]] && log_warn "Se recomiendan 16GB+ RAM para 100+ llamadas simultáneas"
    [[ $disk_gb -lt 100 ]] && log_warn "Se recomiendan 500GB+ de disco para retención de 30 días"
}

install_docker() {
    log_info "Instalando Docker..."
    if command -v docker &>/dev/null; then
        log_ok "Docker ya instalado: $(docker --version)"
    else
        case "$ID" in
            ubuntu|debian)
                apt-get update
                apt-get install -y ca-certificates curl gnupg
                install -m 0755 -d /etc/apt/keyrings
                curl -fsSL https://download.docker.com/linux/$ID/gpg | \
                    gpg --dearmor -o /etc/apt/keyrings/docker.gpg
                echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
                    https://download.docker.com/linux/$ID $VERSION_CODENAME stable" > /etc/apt/sources.list.d/docker.list
                apt-get update
                apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
                ;;
            centos|rocky|almalinux|rhel)
                yum install -y yum-utils
                yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
                yum install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
                ;;
        esac
        systemctl enable --now docker
        log_ok "Docker instalado"
    fi

    # docker compose (v2)
    docker compose version &>/dev/null || die "docker compose no disponible"
}

install_system_tools() {
    log_info "Instalando herramientas del sistema..."
    case "$PKG_MGR" in
        apt-get) apt-get update && $INSTALL_CMD curl nano htop ncat openssl ;;
        yum)     $INSTALL_CMD curl nano htop nc openssl ;;
    esac
}

create_dirs() {
    log_info "Creando directorios..."
    mkdir -p "$INSTALL_DIR" "$DATA_DIR/postgres" "$DATA_DIR/redis" "$LOG_DIR"
    # Permisos para volúmenes Docker
    chown -R 999:999 "$DATA_DIR/postgres"  # postgres uid dentro del container
    log_ok "Directorios creados"
}

install_app_code() {
    log_info "Copiando código de la aplicación..."
    local src_dir
    src_dir="$(dirname "$(readlink -f "$0")")/.."
    if [[ ! -d "$src_dir/backend" || ! -d "$src_dir/frontend" ]]; then
        die "Código fuente no encontrado en $src_dir. Verifica que descargaste el tarball completo."
    fi
    cp -r "$src_dir/backend" "$src_dir/frontend" "$src_dir/docker" "$INSTALL_DIR/"
    log_ok "Código copiado a $INSTALL_DIR"
}

prompt_config() {
    echo
    log_info "=== Configuración del monitor ==="

    read -rp "IP pública del servidor Asterisk (Miami) [para firewall]: " ASTERISK_IP
    [[ -z "$ASTERISK_IP" ]] && die "IP del Asterisk requerida"

    read -rp "Auth Key HEP (copia el mismo del install-agent.sh): " HEP_AUTH_KEY
    [[ -z "$HEP_AUTH_KEY" ]] && die "Auth key requerido"

    read -rp "IP privada de esta VM (ej: 192.168.10.50): " VM_IP
    [[ -z "$VM_IP" ]] && die "IP de la VM requerida"

    read -rp "Dominio o IP pública para acceder al dashboard: " PUBLIC_ACCESS
    PUBLIC_ACCESS=${PUBLIC_ACCESS:-$VM_IP}

    # Umbrales de alerta
    echo
    log_info "=== Umbrales de alertas (Enter para defaults) ==="
    read -rp "MOS mínimo [3.5]: " ALERT_MOS
    ALERT_MOS=${ALERT_MOS:-3.5}
    read -rp "Jitter máximo (ms) [50]: " ALERT_JITTER
    ALERT_JITTER=${ALERT_JITTER:-50}
    read -rp "Packet loss máximo (%) [3]: " ALERT_LOSS
    ALERT_LOSS=${ALERT_LOSS:-3}

    # DB passwords
    DB_PASS=$(openssl rand -base64 24 | tr -d '/+=' | head -c 24)
    log_info "Password de PostgreSQL generado: $DB_PASS"
}

write_docker_compose() {
    log_info "Generando docker-compose.yml..."

    cat > "$INSTALL_DIR/docker-compose.yml" <<EOF
version: '3.8'

services:
  db:
    image: timescale/timescaledb:latest-pg15
    container_name: voipmon-db
    environment:
      POSTGRES_DB: voipmon
      POSTGRES_USER: voip
      POSTGRES_PASSWORD: ${DB_PASS}
      TIMESCALEDB_TELEMETRY: 'off'
    volumes:
      - ${DATA_DIR}/postgres:/var/lib/postgresql/data
    ports:
      - "127.0.0.1:5432:5432"  # solo local
    restart: unless-stopped
    shm_size: 2gb  # importante para TimescaleDB con alto volumen
    command: >
      postgres
      -c max_connections=200
      -c shared_buffers=4GB
      -c effective_cache_size=8GB
      -c work_mem=16MB
      -c maintenance_work_mem=512MB
      -c wal_buffers=16MB
      -c checkpoint_completion_target=0.9
      -c random_page_cost=1.1
      -c effective_io_concurrency=200

  redis:
    image: redis:7-alpine
    container_name: voipmon-redis
    volumes:
      - ${DATA_DIR}/redis:/data
    ports:
      - "127.0.0.1:6379:6379"
    restart: unless-stopped
    command: redis-server --maxmemory 1gb --maxmemory-policy allkeys-lru

  backend:
    build: ./backend
    container_name: voipmon-backend
    environment:
      DATABASE_URL: "postgresql://voip:${DB_PASS}@db/voipmon"
      REDIS_URL: "redis://redis:6379/0"
      HEP_PORT: 9060
      HEP_AUTH_KEY: "${HEP_AUTH_KEY}"
      ALERT_MOS_MIN: "${ALERT_MOS}"
      ALERT_JITTER_MAX: "${ALERT_JITTER}"
      ALERT_LOSS_MAX: "${ALERT_LOSS}"
      TZ: "America/Bogota"
    ports:
      - "8000:8000"       # API + WebSocket
      - "9060:9060/udp"   # HEP collector
    depends_on:
      - db
      - redis
    restart: unless-stopped
    volumes:
      - ${LOG_DIR}:/var/log/voip-monitor
    ulimits:
      nofile:
        soft: 65536
        hard: 65536

  frontend:
    build:
      context: ./frontend
      args:
        VITE_API_BASE: "http://${PUBLIC_ACCESS}:8000"
        VITE_WS_URL: "ws://${PUBLIC_ACCESS}:8000/ws/live"
    container_name: voipmon-frontend
    ports:
      - "3000:80"
    depends_on:
      - backend
    restart: unless-stopped

networks:
  default:
    name: voipmon-network
EOF
    log_ok "docker-compose.yml generado"
}

configure_firewall() {
    log_info "Configurando firewall..."

    if systemctl is-active --quiet firewalld 2>/dev/null; then
        # HEP solo desde Miami
        firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
            source address='${ASTERISK_IP}' port port='9060' protocol='udp' accept"
        # API desde Miami (eventos AMI)
        firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
            source address='${ASTERISK_IP}' port port='8000' protocol='tcp' accept"
        # Dashboard desde red interna
        firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
            source address='192.168.0.0/16' port port='3000' protocol='tcp' accept"
        firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
            source address='10.0.0.0/8' port port='3000' protocol='tcp' accept"
        firewall-cmd --permanent --add-rich-rule="rule family='ipv4' \
            source address='172.16.0.0/12' port port='3000' protocol='tcp' accept"
        firewall-cmd --reload
        log_ok "firewalld configurado"
    elif command -v ufw &>/dev/null; then
        ufw allow from "$ASTERISK_IP" to any port 9060 proto udp
        ufw allow from "$ASTERISK_IP" to any port 8000 proto tcp
        ufw allow from 192.168.0.0/16 to any port 3000 proto tcp
        ufw allow from 10.0.0.0/8 to any port 3000 proto tcp
        ufw allow from 172.16.0.0/12 to any port 3000 proto tcp
        log_ok "ufw configurado"
    else
        log_warn "No se detectó firewall. Reglas de iptables sugeridas:"
        cat <<EOF
    iptables -A INPUT -p udp --dport 9060 -s $ASTERISK_IP -j ACCEPT
    iptables -A INPUT -p tcp --dport 8000 -s $ASTERISK_IP -j ACCEPT
    iptables -A INPUT -p tcp --dport 3000 -s 192.168.0.0/16 -j ACCEPT
    iptables -A INPUT -p udp --dport 9060 -j DROP
    iptables -A INPUT -p tcp --dport 8000 -j DROP
EOF
    fi
}

build_and_start() {
    log_info "Construyendo imágenes Docker (puede tomar varios minutos)..."
    cd "$INSTALL_DIR"
    docker compose build
    log_info "Levantando servicios..."
    docker compose up -d

    log_info "Esperando que los servicios estén listos..."
    sleep 10

    for svc in db redis backend frontend; do
        if docker compose ps | grep -q "voipmon-$svc.*Up\|voipmon-$svc.*running"; then
            log_ok "$svc: corriendo"
        else
            log_error "$svc no está corriendo. Revisa: docker compose logs $svc"
        fi
    done
}

setup_retention() {
    log_info "Configurando políticas de retención en TimescaleDB..."
    sleep 15  # esperar que DB esté lista

    docker compose -f "$INSTALL_DIR/docker-compose.yml" exec -T db \
        psql -U voip -d voipmon <<'SQL' || log_warn "Retention policies no aplicadas (DB aún no lista?). Ejecuta manualmente."
-- Políticas de retención automáticas
SELECT add_retention_policy('sip_messages', INTERVAL '30 days', if_not_exists => TRUE);
SELECT add_retention_policy('rtp_stats', INTERVAL '90 days', if_not_exists => TRUE);
-- Compresión automática para datos viejos
ALTER TABLE sip_messages SET (timescaledb.compress, timescaledb.compress_segmentby = 'call_id');
ALTER TABLE rtp_stats SET (timescaledb.compress, timescaledb.compress_segmentby = 'ssrc');
SELECT add_compression_policy('sip_messages', INTERVAL '7 days', if_not_exists => TRUE);
SELECT add_compression_policy('rtp_stats', INTERVAL '7 days', if_not_exists => TRUE);
SQL
    log_ok "Políticas de retención configuradas"
}

create_backup_script() {
    log_info "Creando script de backup..."
    cat > "$INSTALL_DIR/backup.sh" <<'BACKUP_EOF'
#!/bin/bash
# Backup diario de la DB
BACKUP_DIR="/var/lib/voip-monitor/backups"
mkdir -p "$BACKUP_DIR"
DATE=$(date +%Y%m%d_%H%M%S)
cd /opt/voip-monitor
docker compose exec -T db pg_dump -U voip voipmon | gzip > "$BACKUP_DIR/voipmon_${DATE}.sql.gz"
# Mantener solo 7 días
find "$BACKUP_DIR" -name "*.sql.gz" -mtime +7 -delete
BACKUP_EOF
    chmod +x "$INSTALL_DIR/backup.sh"

    # Cron diario
    (crontab -l 2>/dev/null; echo "0 2 * * * $INSTALL_DIR/backup.sh >> $LOG_DIR/backup.log 2>&1") | crontab -
    log_ok "Backup configurado (cron diario 2am)"
}

print_summary() {
    local public_ip
    public_ip=$(curl -s --max-time 3 ifconfig.me 2>/dev/null || echo "tu-ip-publica")
    echo
    echo "============================================================"
    echo "  Instalación del monitor completada"
    echo "============================================================"
    echo
    echo "  Dashboard:  http://${PUBLIC_ACCESS}:3000"
    echo "  API:        http://${PUBLIC_ACCESS}:8000"
    echo "  API docs:   http://${PUBLIC_ACCESS}:8000/docs"
    echo
    echo "  IP pública detectada: $public_ip"
    echo "  Asterisk autorizado:  $ASTERISK_IP"
    echo
    echo "  Credenciales DB (guárdalas):"
    echo "    User:     voip"
    echo "    Password: $DB_PASS"
    echo "    Database: voipmon"
    echo
    echo "  Comandos útiles:"
    echo "    cd $INSTALL_DIR && docker compose ps"
    echo "    docker compose logs -f backend"
    echo "    docker compose logs -f db"
    echo "    docker compose restart backend"
    echo
    echo "  Siguiente paso:"
    echo "    1. Asegúrate que en tu ROUTER/FIREWALL empresarial hiciste"
    echo "       port forwarding desde $public_ip hacia $VM_IP para:"
    echo "         UDP 9060 (HEP) - solo desde $ASTERISK_IP"
    echo "         TCP 8000 (API) - solo desde $ASTERISK_IP"
    echo
    echo "    2. Ejecuta el install-agent.sh en el servidor Asterisk."
    echo "       Cuando te pida 'IP del monitor', usa: $public_ip"
    echo "       Cuando te pida 'Auth Key', usa el mismo que esta instalación."
    echo "============================================================"
}

main() {
    echo "============================================================"
    echo "  VoIP Monitor - Instalación del Backend/DB/UI"
    echo "  (VM en servidor físico de la empresa)"
    echo "============================================================"
    echo
    check_root
    detect_os
    check_resources
    prompt_config

    install_system_tools
    install_docker
    create_dirs
    install_app_code
    write_docker_compose
    configure_firewall
    build_and_start
    setup_retention
    create_backup_script
    print_summary
}

main "$@"
