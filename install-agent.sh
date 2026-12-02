#!/usr/bin/env bash
# Instala el agente de Ecosuite en un nodo como servicio de systemd (arranca solo y se reinicia si cae).
#
# Desde la workstation (lo normal; copia lo necesario al nodo y lo instala allí):
#   ./install-agent.sh --remote ecn-node --server http://192.0.2.20:8080
#   (pide el token sin mostrarlo; se puede pasar con ECOSUITE_TOKEN=... para no teclearlo)
#
# Directamente en el nodo, con los ficheros junto al script (ecosuite.py, agent.py, maps/):
#   sudo ./install-agent.sh --server http://192.0.2.20:8080
#
# Otras opciones:
#   (sin --token)   repetir la instalación para ACTUALIZAR el código conserva la configuración existente
#   --uninstall     quita servicio, código, configuración y usuario
#
# El agente corre con un usuario propio sin privilegios (ecosuite), solo con acceso a los puertos serie (grupo dialout).
set -euo pipefail

PREFIX="${PREFIX:-/opt/ecosuite-agent}"
ETC="${ETC:-/etc/ecosuite-agent}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SVC=ecosuite-agent
SVC_USER=ecosuite
NO_SYSTEMD="${NO_SYSTEMD:-}"     # solo para pruebas: no toca usuarios ni systemd

here="$(cd "$(dirname "$0")" && pwd)"
server="" remote="" uninstall=""
token="${ECOSUITE_TOKEN:-}"

usage() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --server)    server="${2:?falta el valor de --server}"; shift 2 ;;
    --remote)    remote="${2:?falta el valor de --remote}"; shift 2 ;;
    --uninstall) uninstall=1; shift ;;
    -h|--help)   usage 0 ;;
    *) echo "opción desconocida: $1" >&2; usage 1 ;;
  esac
done

# ------------------------------------------------------------------ modo remoto (workstation)
if [[ -n "$remote" ]]; then
  if [[ -n "$uninstall" ]]; then
    exec ssh -t "$remote" "sudo bash -s -- --uninstall" < "$here/install-agent.sh"
  fi
  [[ -n "$server" ]] || { echo "falta --server" >&2; exit 1; }
  for f in ecosuite.py web/agent.py maps; do
    [[ -e "$here/$f" ]] || { echo "falta $f junto al script" >&2; exit 1; }
  done
  if [[ -z "$token" ]]; then
    read -r -s -p "Token del nodo (se crea con Add node en la web; Enter deja la configuración que ya haya): " token
    echo
  fi
  tmp="$(ssh "$remote" 'mktemp -d')"
  stage="$(mktemp -d)"            # carpeta temporal local con 0700: ahí se prepara el paquete
  trap 'rm -rf "$stage"; ssh "$remote" "rm -rf \"$tmp\"" 2>/dev/null || true' EXIT
  cp "$here/ecosuite.py" "$here/web/agent.py" "$here/install-agent.sh" "$stage/"
  cp -r "$here/maps" "$stage/maps"
  find "$stage" -name __pycache__ -prune -exec rm -rf {} +
  if [[ -n "$token" ]]; then      # el token viaja en un fichero 0600, no en la línea de comandos
    ( umask 077; python3 -c 'import json,sys; print(json.dumps({"server": sys.argv[1], "token": sys.argv[2]}))' "$server" "$token" > "$stage/agent.json" )
  fi
  rsync -a "$stage/" "$remote:$tmp/"
  # el script instalado se borra a sí mismo y a su carpeta temporal al terminar
  ssh -t "$remote" "sudo bash '$tmp/install-agent.sh' --server '$server'; rc=\$?; rm -rf '$tmp'; exit \$rc"
  exit
fi

# ------------------------------------------------------------------ desde aquí: en el nodo
[[ "${EUID:-$(id -u)}" -eq 0 || -n "$NO_SYSTEMD" ]] || { echo "ejecútalo con sudo" >&2; exit 1; }

if [[ -n "$uninstall" ]]; then
  if [[ -z "$NO_SYSTEMD" ]]; then
    systemctl disable --now "$SVC" 2>/dev/null || true
    rm -f "$UNIT_DIR/$SVC.service"; systemctl daemon-reload
    id "$SVC_USER" &>/dev/null && userdel "$SVC_USER" || true
  fi
  rm -rf "$PREFIX" "$ETC"
  echo "Agente desinstalado."
  exit 0
fi

[[ -n "$server" ]] || { echo "falta --server" >&2; exit 1; }
for f in ecosuite.py agent.py maps; do
  [[ -e "$here/$f" ]] || { echo "falta $here/$f" >&2; exit 1; }
done
command -v python3 >/dev/null || { echo "python3 no está instalado" >&2; exit 1; }
py="$(command -v python3)"

# 1. usuario sin privilegios, con acceso a los puertos serie
if [[ -z "$NO_SYSTEMD" ]]; then
  if ! id "$SVC_USER" &>/dev/null; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
  fi
  getent group dialout >/dev/null && usermod -aG dialout "$SVC_USER"
fi

# 2. código (de root; el agente no puede modificarlo)
install -d -m 755 "$PREFIX"
install -m 644 "$here/ecosuite.py" "$here/agent.py" "$PREFIX/"
rm -rf "$PREFIX/maps"; cp -r "$here/maps" "$PREFIX/maps"
find "$PREFIX" -type d -exec chmod 755 {} + ; find "$PREFIX/maps" -type f -exec chmod 644 {} +

# 3. configuración con el token (legible solo por root y por el usuario del servicio)
install -d -m 750 "$ETC"
if [[ -f "$here/agent.json" ]]; then
  install -m 640 "$here/agent.json" "$ETC/agent.json"
  rm -f "$here/agent.json"
elif [[ ! -f "$ETC/agent.json" ]]; then
  echo "No hay configuración previa y no se dio token." >&2; exit 1
fi
if [[ -z "$NO_SYSTEMD" ]]; then
  chown root:"$SVC_USER" "$ETC" "$ETC/agent.json"
  chmod 750 "$ETC"; chmod 640 "$ETC/agent.json"
fi

# 4. servicio
cat > "$UNIT_DIR/$SVC.service" <<EOF
[Unit]
Description=Ecosuite node agent
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=$SVC_USER
Group=$SVC_USER
SupplementaryGroups=dialout
Environment=PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ExecStart=$py $PREFIX/agent.py --config $ETC/agent.json
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

[Install]
WantedBy=multi-user.target
EOF

if [[ -z "$NO_SYSTEMD" ]]; then
  systemctl daemon-reload
  systemctl enable "$SVC" >/dev/null
  systemctl restart "$SVC"
  sleep 2
  systemctl --no-pager --lines=8 status "$SVC" || true
  echo
  echo "Instalado. Logs:  journalctl -u $SVC -f"
fi
