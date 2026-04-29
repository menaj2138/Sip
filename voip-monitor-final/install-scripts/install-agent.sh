#!/bin/bash
# ============================================================
# install-agent.sh
# Instalador del agente VoIP Monitor para el servidor Asterisk
# Testeado en: CentOS 7, CentOS Stream 8, Rocky 8/9
# ============================================================

set -euo pipefail

# ---------- Configuración ----------
INSTALL_DIR="/opt/voip-monitor"
CONFIG_DIR="/etc/voip-monitor"
LOG_DIR="/var/log/voip-monitor"
PYTHON_VERSION="3.8"

# Colores para logging
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info()    { echo -e "${BLUE}[INFO]${NC} $*"; }
log_ok()      { echo -e "${GREEN}[OK]${NC} $*"; }
log_warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error()   { echo -e "${RED}[ERROR]${NC} $*" >&2; }
die()         { log_error "$*"; exit 1; }

# ---------- Verificaciones previas ----------
check_root() {
    [[ $EUID -eq 0 ]] || die "Este script debe ejecutarse como root"
}

check_os() {
    [[ -f /etc/os-release ]] || die "No se puede detectar el OS"
    source /etc/os-release
    log_info "OS detectado: $PRETTY_NAME"
    case "$ID" in
        centos|rocky|almalinux|rhel) PKG_MGR="yum" ;;
        *) die "OS no soportado: $ID (requiere CentOS/Rocky/Alma/RHEL)" ;;
    esac
}

check_asterisk() {
    if ! command -v asterisk &>/dev/null; then
        die "Asterisk no encontrado. Este script debe correr en el servidor Asterisk."
    fi
    local ver
    ver=$(asterisk -V 2>/dev/null | awk '{print $2}' | cut -d. -f1)
    log_info "Asterisk versión mayor detectada: $ver"
    if [[ "$ver" == "11" ]]; then
        log_warn "Asterisk 11 está EOL desde 2015. Considera migrar a Asterisk 20 LTS."
    fi
}

check_connectivity() {
    local monitor_host="$1"
    log_info "Verificando conectividad con $monitor_host..."
    if ping -c 2 -W 3 "$monitor_host" &>/dev/null; then
        log_ok "Monitor alcanzable por ICMP"
    else
        log_warn "Monitor no responde a ping (puede estar bloqueado, no es crítico)"
    fi
}

# ---------- Instalación de dependencias ----------
install_python() {
    log_info "Instalando Python ${PYTHON_VERSION} vía SCL..."
    if [[ "$ID" == "centos" && "$VERSION_ID" == "7" ]]; then
        # CentOS 7: vault.centos.org porque está EOL
        log_warn "CentOS 7 está EOL. Apuntando a vault.centos.org"
        sed -i 's|^mirrorlist=|#mirrorlist=|g' /etc/yum.repos.d/CentOS-*.repo
        sed -i 's|^#baseurl=http://mirror.centos.org|baseurl=http://vault.centos.org|g' /etc/yum.repos.d/CentOS-*.repo
        yum install -y centos-release-scl || true
        sed -i 's|^mirrorlist=|#mirrorlist=|g' /etc/yum.repos.d/CentOS-SCLo*.repo 2>/dev/null || true
        sed -i 's|^#baseurl=http://mirror.centos.org|baseurl=http://vault.centos.org|g' /etc/yum.repos.d/CentOS-SCLo*.repo 2>/dev/null || true
        yum install -y rh-python38 rh-python38-python-devel rh-python38-python-pip
        PYTHON_BIN="/opt/rh/rh-python38/root/usr/bin/python3"
        PIP_BIN="/opt/rh/rh-python38/root/usr/bin/pip3"
    else
        yum install -y python38 python38-devel python38-pip
        PYTHON_BIN="/usr/bin/python3.8"
        PIP_BIN="/usr/bin/pip3.8"
    fi
    [[ -x "$PYTHON_BIN" ]] || die "Python no se instaló correctamente"
    log_ok "Python: $($PYTHON_BIN --version)"
}

install_system_deps() {
    log_info "Instalando dependencias del sistema..."
    yum install -y gcc libpcap-devel tcpdump nc bind-utils
    log_ok "Dependencias instaladas"
}

# ---------- Creación de directorios y usuario ----------
create_dirs() {
    log_info "Creando estructura de directorios..."
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$LOG_DIR"
    mkdir -p "$INSTALL_DIR/buffer"  # para reintentos cuando cae el enlace
    chmod 750 "$CONFIG_DIR"
    log_ok "Directorios creados"
}

# ---------- Copia del código del agente ----------
install_agent_code() {
    log_info "Instalando código del agente..."
    # En un deploy real, esto haría git clone o descarga del tarball
    # Aquí asumimos que los archivos están en ./agent relativo al script
    local src_dir
    src_dir="$(dirname "$(readlink -f "$0")")/../agent"
    if [[ ! -d "$src_dir" ]]; then
        die "No se encontró código en $src_dir. Descarga el tarball completo primero."
    fi
    cp -r "$src_dir"/*.py "$INSTALL_DIR/"
    cp "$src_dir/requirements.txt" "$INSTALL_DIR/"

    log_info "Instalando dependencias Python..."
    "$PIP_BIN" install --upgrade pip
    "$PIP_BIN" install -r "$INSTALL_DIR/requirements.txt"
    # Agregar dpkt para parseo RTP rápido
    "$PIP_BIN" install dpkt
    log_ok "Agente instalado"
}

# ---------- Configuración ----------
prompt_config() {
    echo
    log_info "=== Configuración del agente ==="
    read -rp "IP del servidor Monitor (VM de tu empresa): " MONITOR_HOST
    [[ -z "$MONITOR_HOST" ]] && die "IP del monitor requerida"

    read -rp "Puerto HEP del monitor [9060]: " MONITOR_HEP_PORT
    MONITOR_HEP_PORT=${MONITOR_HEP_PORT:-9060}

    read -rp "Puerto API del monitor [8000]: " MONITOR_API_PORT
    MONITOR_API_PORT=${MONITOR_API_PORT:-8000}

    # Generar auth_key seguro
    AUTH_KEY=$(openssl rand -hex 16)
    log_info "Auth key generado: $AUTH_KEY"
    log_warn "Guárdalo - deberás ponerlo igual en la configuración del monitor"

    read -rp "ID único de este agente [2001]: " CAPTURE_ID
    CAPTURE_ID=${CAPTURE_ID:-2001}

    read -rp "Interfaz de red a snifear [eth0]: " CAPTURE_IFACE
    CAPTURE_IFACE=${CAPTURE_IFACE:-eth0}

    read -rp "Puerto SIP de Asterisk [5060]: " SIP_PORT
    SIP_PORT=${SIP_PORT:-5060}

    read -rp "Rango RTP inicio [10000]: " RTP_START
    RTP_START=${RTP_START:-10000}

    read -rp "Rango RTP fin [20000]: " RTP_END
    RTP_END=${RTP_END:-20000}

    echo
    log_info "=== Configuración AMI ==="
    read -rp "Usuario AMI [voipmonitor]: " AMI_USER
    AMI_USER=${AMI_USER:-voipmonitor}
    AMI_SECRET=$(openssl rand -base64 24 | tr -d '/+=' | head -c 24)
    log_info "Secret AMI generado: $AMI_SECRET"
}

write_configs() {
    log_info "Escribiendo archivos de configuración..."

    cat > "$CONFIG_DIR/agent.yaml" <<EOF
# VoIP Monitor Agent - configuración
agent:
  capture_id: $CAPTURE_ID
  auth_key: "$AUTH_KEY"
  buffer_dir: "$INSTALL_DIR/buffer"

collector:
  host: "$MONITOR_HOST"
  port: $MONITOR_HEP_PORT

capture:
  interface: "$CAPTURE_IFACE"
  sip_port: $SIP_PORT
  rtp_port_range: [$RTP_START, $RTP_END]
  # Muestreo adaptativo: procesa 1 de cada N paquetes RTP para stats
  # Con 100+ llamadas, ajusta esto si hay pérdida de paquetes en el sniffer
  rtp_sampling_ratio: 1
EOF

    cat > "$CONFIG_DIR/ami.yaml" <<EOF
# AMI Listener - configuración
ami:
  host: "127.0.0.1"
  port: 5038
  username: "$AMI_USER"
  secret: "$AMI_SECRET"

# URL donde enviar eventos de hangup
backend_url: "http://$MONITOR_HOST:$MONITOR_API_PORT/api/hangup-event"
buffer_dir: "$INSTALL_DIR/buffer"
EOF

    chmod 640 "$CONFIG_DIR"/*.yaml
    chown root:root "$CONFIG_DIR"/*.yaml
    log_ok "Configs escritas en $CONFIG_DIR"
}

# ---------- Configuración AMI en Asterisk ----------
configure_asterisk_ami() {
    log_info "Configurando AMI en Asterisk..."
    local manager_conf="/etc/asterisk/manager.conf"
    local backup="${manager_conf}.backup.$(date +%Y%m%d_%H%M%S)"

    [[ -f "$manager_conf" ]] && cp "$manager_conf" "$backup" && log_ok "Backup: $backup"

    # Verificar si ya existe el usuario
    if grep -q "^\[$AMI_USER\]" "$manager_conf" 2>/dev/null; then
        log_warn "Usuario AMI [$AMI_USER] ya existe, saltando..."
        return
    fi

    # Activar general si no está
    if ! grep -q "^enabled = yes" "$manager_conf" 2>/dev/null; then
        log_warn "AMI no está habilitado, habilitando..."
        cat > "$manager_conf" <<EOF
[general]
enabled = yes
port = 5038
bindaddr = 127.0.0.1
displayconnects = yes

EOF
    fi

    # Añadir usuario read-only
    cat >> "$manager_conf" <<EOF

[$AMI_USER]
secret = $AMI_SECRET
deny = 0.0.0.0/0.0.0.0
permit = 127.0.0.1/255.255.255.255
read = system,call,cdr,reporting,hangup_request,agent
write =
EOF

    # Reload
    asterisk -rx "manager reload" 2>/dev/null || \
        log_warn "No se pudo hacer reload de AMI (asterisk console no disponible)"
    log_ok "AMI configurado con usuario $AMI_USER"
}

# ---------- Servicios systemd ----------
create_systemd_services() {
    log_info "Creando servicios systemd..."

    cat > /etc/systemd/system/voip-capture-agent.service <<EOF
[Unit]
Description=VoIP Monitor Capture Agent
After=network.target asterisk.service
Wants=asterisk.service

[Service]
Type=simple
User=root
ExecStart=$PYTHON_BIN $INSTALL_DIR/capture_agent.py --config $CONFIG_DIR/agent.yaml
Restart=always
RestartSec=5
StandardOutput=append:$LOG_DIR/capture_agent.log
StandardError=append:$LOG_DIR/capture_agent.err
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

    cat > /etc/systemd/system/voip-ami-listener.service <<EOF
[Unit]
Description=VoIP Monitor AMI Listener
After=network.target asterisk.service
Wants=asterisk.service

[Service]
Type=simple
User=root
ExecStart=$PYTHON_BIN $INSTALL_DIR/ami_listener.py --config $CONFIG_DIR/ami.yaml
Restart=always
RestartSec=5
StandardOutput=append:$LOG_DIR/ami_listener.log
StandardError=append:$LOG_DIR/ami_listener.err

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable voip-capture-agent voip-ami-listener
    log_ok "Servicios systemd creados y habilitados"
}

# ---------- Logrotate ----------
configure_logrotate() {
    log_info "Configurando logrotate..."
    cat > /etc/logrotate.d/voip-monitor <<EOF
$LOG_DIR/*.log $LOG_DIR/*.err {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
    log_ok "Logrotate configurado"
}

# ---------- Firewall ----------
configure_firewall() {
    log_info "Configurando firewall local (salida)..."
    if systemctl is-active --quiet firewalld; then
        firewall-cmd --permanent --direct --add-rule ipv4 filter OUTPUT 0 \
            -p udp --dport "$MONITOR_HEP_PORT" -d "$MONITOR_HOST" -j ACCEPT || true
        firewall-cmd --permanent --direct --add-rule ipv4 filter OUTPUT 0 \
            -p tcp --dport "$MONITOR_API_PORT" -d "$MONITOR_HOST" -j ACCEPT || true
        firewall-cmd --reload
        log_ok "firewalld: reglas agregadas"
    elif command -v iptables &>/dev/null; then
        iptables -A OUTPUT -p udp --dport "$MONITOR_HEP_PORT" -d "$MONITOR_HOST" -j ACCEPT
        iptables -A OUTPUT -p tcp --dport "$MONITOR_API_PORT" -d "$MONITOR_HOST" -j ACCEPT
        service iptables save 2>/dev/null || iptables-save > /etc/sysconfig/iptables
        log_ok "iptables: reglas agregadas"
    else
        log_warn "No se detectó firewall, saltando..."
    fi
}

# ---------- Verificaciones finales ----------
start_services() {
    log_info "Iniciando servicios..."
    systemctl start voip-capture-agent
    sleep 2
    systemctl start voip-ami-listener
    sleep 2

    if systemctl is-active --quiet voip-capture-agent; then
        log_ok "voip-capture-agent: activo"
    else
        log_error "voip-capture-agent no arrancó. Revisa: journalctl -u voip-capture-agent -n 50"
    fi

    if systemctl is-active --quiet voip-ami-listener; then
        log_ok "voip-ami-listener: activo"
    else
        log_error "voip-ami-listener no arrancó. Revisa: journalctl -u voip-ami-listener -n 50"
    fi
}

print_summary() {
    echo
    echo "============================================================"
    echo "  Instalación completada"
    echo "============================================================"
    echo
    echo "  Monitor Host:     $MONITOR_HOST"
    echo "  Auth Key:         $AUTH_KEY"
    echo "  AMI User:         $AMI_USER"
    echo "  AMI Secret:       $AMI_SECRET"
    echo "  Capture ID:       $CAPTURE_ID"
    echo
    echo "  Archivos:"
    echo "    Config:   $CONFIG_DIR"
    echo "    Código:   $INSTALL_DIR"
    echo "    Logs:     $LOG_DIR"
    echo
    echo "  Comandos útiles:"
    echo "    systemctl status voip-capture-agent"
    echo "    systemctl status voip-ami-listener"
    echo "    journalctl -u voip-capture-agent -f"
    echo "    tail -f $LOG_DIR/capture_agent.log"
    echo
    echo "  Prueba de conectividad al monitor:"
    echo "    nc -u -z -v $MONITOR_HOST $MONITOR_HEP_PORT"
    echo "    curl -v http://$MONITOR_HOST:$MONITOR_API_PORT/"
    echo
    echo "  IMPORTANTE - usa este auth_key en el install-monitor.sh:"
    echo "    HEP_AUTH_KEY=$AUTH_KEY"
    echo "============================================================"
}

# ---------- Main ----------
main() {
    echo "============================================================"
    echo "  VoIP Monitor - Instalación del Agente"
    echo "  (Servidor Asterisk Miami)"
    echo "============================================================"
    echo
    check_root
    check_os
    check_asterisk
    prompt_config
    check_connectivity "$MONITOR_HOST"

    install_python
    install_system_deps
    create_dirs
    install_agent_code
    write_configs
    configure_asterisk_ami
    create_systemd_services
    configure_logrotate
    configure_firewall
    start_services
    print_summary
}

main "$@"
