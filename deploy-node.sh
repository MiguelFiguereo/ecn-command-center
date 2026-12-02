#!/usr/bin/env bash
# Envía al nodo la TUI (ecosuite_app.py) para usarla allí por SSH. Se lanza desde la workstation, dentro del proyecto.
# El AGENTE no se despliega con este script: se instala/actualiza con ./install-agent.sh.
#   ./deploy-node.sh          ensayo (no cambia nada)
#   ./deploy-node.sh --go     envía de verdad
# Variables: NODE (por defecto ecn-node), DEST (por defecto ecosuite-tui, relativo al home del nodo)
set -euo pipefail
cd "$(dirname "$0")"

NODE="${NODE:-ecn-node}"
DEST="${DEST:-ecosuite-tui}"
mode=(-n)
[[ "${1:-}" == "--go" ]] && mode=()

# Lo que la TUI necesita: motor, TUI, mapas y librerías vendorizadas.
# No se envían tests, servidor web, base de datos, exports ni .env.
files=(ecosuite.py ecosuite_app.py README.md maps vendor)

for f in "${files[@]}"; do
  [[ -e "$f" ]] || { echo "falta $f: ¿estás en la raíz del proyecto?" >&2; exit 1; }
done

ssh "$NODE" "mkdir -p '$DEST'"
# -R conserva la ruta relativa (web/agent.py llega a $DEST/web/agent.py)
rsync -avR --itemize-changes "${mode[@]}" --exclude __pycache__ "${files[@]}" "$NODE:$DEST/"

if [[ ${#mode[@]} -gt 0 ]]; then
  echo
  echo "Esto fue un ensayo. Repite con:  $0 --go"
else
  echo
  echo "Enviado a $NODE:$DEST. Para la TUI:  ssh -t $NODE 'cd $DEST && python3 ecosuite_app.py'"
fi
