#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(python3 - "${BASH_SOURCE[0]}" <<'PY'
import os
import sys
print(os.path.dirname(os.path.realpath(sys.argv[1])))
PY
)
PHP_BIN=$(python3 - "$SCRIPT_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from drain_nogon_queue import php_binary
print(php_binary())
PY
)

FRESHRSS_USER="${FRESHRSS_USER:-}"
USERNAME_RE='^([0-9A-Za-z_][0-9A-Za-z_.@-]{1,38}|[0-9A-Za-z]|_)$'
if [[ -z "$FRESHRSS_USER" || ! "$FRESHRSS_USER" =~ $USERNAME_RE ]]; then
    echo "FRESHRSS_USER doit être un nom FreshRSS valide et explicite." >&2
    exit 1
fi
FRESHRSS_DIR="${FRESHRSS_DIR:-/opt/freshrss}"
FRESHRSS_DATA="${FRESHRSS_DATA:-${FRESHRSS_DIR}/data}"
CONFIG_FILE="${FRESHRSS_DATA}/users/${FRESHRSS_USER}/config.php"
FILE_USER=$(python3 - "$FRESHRSS_USER" <<'PY'
import hashlib
import re
import sys
original = sys.argv[1]
sanitized = re.sub(r"[^A-Za-z0-9_.-]", "_", original) or "_"
if sanitized != original:
    sanitized += "~" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:12]
print(sanitized)
PY
)
QUEUE_FILE="${FRESHRSS_DATA}/nogon-queue-${FILE_USER}.jsonl"
DEAD_FILE="${FRESHRSS_DATA}/nogon-dead-${FILE_USER}.jsonl"

GREEN="\033[0;32m"
YELLOW="\033[1;33m"
RED="\033[0;31m"
CYAN="\033[0;36m"
NC="\033[0m"
ERRORS=0

ok()   { echo -e "  [${GREEN}OK${NC}]   $1"; }
warn() { echo -e "  [${YELLOW}WARN${NC}] $1"; }
err()  { ERRORS=$((ERRORS + 1)); echo -e "  [${RED}ERR${NC}]  $1"; }

echo -e "${CYAN}=== DIAGNOSTIC SANTÉ FRESHRSS <-> NOGON ($(date '+%Y-%m-%d %H:%M:%S')) ===${NC}"

echo -e "\n${CYAN}1. Configuration & File d'attente${NC}"
[[ -f "$CONFIG_FILE" ]] || { err "Configuration introuvable pour cet utilisateur."; exit 1; }

if ! NOGON_CONFIG=$("$PHP_BIN" -r '
    $c = include $argv[1];
    $ext = $c["extensions"]["Nogon"] ?? $c["extensions"]["xExtension-Nogon"] ?? [];
    echo json_encode([
        "api_url" => (string)($ext["api_url"] ?? ""),
        "endpoint_path" => (string)($ext["endpoint_path"] ?? "/api/add"),
        "api_token" => (string)($ext["api_token"] ?? ""),
        "api_origin" => (string)($ext["api_origin"] ?? ""),
    ]);
' "$CONFIG_FILE"); then
    err "Lecture impossible de la configuration Nogon."
    exit 1
fi
NOGON_TOKEN=$(jq -r '.api_token // empty' <<<"$NOGON_CONFIG")
NOGON_API_URL=$(jq -r '.api_url // empty' <<<"$NOGON_CONFIG")
NOGON_ENDPOINT=$(jq -r '.endpoint_path // "/api/add"' <<<"$NOGON_CONFIG")
NOGON_CONFIGURED_ORIGIN=$(jq -r '.api_origin // empty' <<<"$NOGON_CONFIG")
NOGON_BASE_URL="${NOGON_BASE_URL:-${NOGON_API_URL:-http://127.0.0.1:4433}}"
NOGON_ORIGIN="${NOGON_ORIGIN:-${NOGON_CONFIGURED_ORIGIN:-$NOGON_BASE_URL}}"
NOGON_ADD_URL="${NOGON_BASE_URL%/}/${NOGON_ENDPOINT#/}"
if [[ "$NOGON_ADD_URL" == */api/add ]]; then
    NOGON_BATCH_URL="${NOGON_ADD_URL%/api/add}/api/batch"
else
    NOGON_BATCH_URL="${NOGON_ADD_URL%/}/api/batch"
fi

if [[ -n "$NOGON_TOKEN" ]]; then
    ok "Jeton API utilisateur chargé depuis la configuration (${#NOGON_TOKEN} caractères)"
else
    err "Aucun api_token trouvé dans la configuration."; exit 1
fi

AUTH_HEADER_FILE=$(mktemp)
chmod 600 "$AUTH_HEADER_FILE"
trap 'rm -f "$AUTH_HEADER_FILE"' EXIT
printf 'Authorization: Bearer %s\n' "$NOGON_TOKEN" > "$AUTH_HEADER_FILE"

if systemctl is-active --quiet nogon-drain.timer; then
    NEXT_RUN=$(systemctl show nogon-drain.timer -p NextElapseUSecRealtime --value)
    ok "Timer nogon-drain.timer actif (prochain passage : ${NEXT_RUN:-imminent})"
else
    err "Timer nogon-drain.timer INACTIF"
fi

SERVICE_RESULT=$(systemctl show nogon-drain.service -p Result --value)
if systemctl is-failed --quiet nogon-drain.service || [[ "$SERVICE_RESULT" == "failed" ]]; then
    err "Service nogon-drain.service en échec (voir journalctl)."
elif systemctl is-active --quiet nogon-drain.service || [[ "$SERVICE_RESULT" == "success" ]]; then
    ok "Service nogon-drain.service sain (dernier résultat : ${SERVICE_RESULT:-success})"
else
    err "État du service nogon-drain.service inconnu."
fi

Q_COUNT=0
for qf in "$QUEUE_FILE" "${QUEUE_FILE}.in" "${QUEUE_FILE}.processing" "${QUEUE_FILE}.processing.tmp"; do
    if [[ -f "$qf" ]]; then
        c=$(wc -l < "$qf" | tr -d ' ')
        Q_COUNT=$((Q_COUNT + c))
    fi
done
if [[ "$Q_COUNT" -gt 500 ]]; then
    warn "File d'attente élevée : $Q_COUNT articles en attente"
elif [[ "$Q_COUNT" -gt 0 ]]; then
    ok "File d'attente active : $Q_COUNT article(s) en attente de dépilage"
else
    ok "File d'attente vide (0 article en attente)"
fi

if [[ -f "$DEAD_FILE" ]]; then
    D_COUNT=$(wc -l < "$DEAD_FILE" | tr -d ' ')
    warn "Articles écartés (dead-letter) : $D_COUNT ligne(s)"
else
    ok "Aucun article rejeté (0 dead-letter)"
fi

echo -e "\n${CYAN}2. Serveur Nogon & Validation CSRF (${NOGON_BASE_URL})${NC}"
HTTP_HEALTH=$(curl -s -o /dev/null -w "%{http_code}" -H "Origin: ${NOGON_ORIGIN}" --connect-timeout 3 --max-time 10 "${NOGON_BASE_URL}/" || echo "000")
if [[ "$HTTP_HEALTH" == "200" || "$HTTP_HEALTH" == "302" ]]; then
    ok "Serveur Nogon joignable (HTTP ${HTTP_HEALTH})"
else
    err "Serveur Nogon injoignable (HTTP ${HTTP_HEALTH})"; exit 1
fi

if ! CSRF_PROBE=$(curl -s -i -X POST "$NOGON_BATCH_URL" \
    -H "Content-Type: application/json" \
    -H "Origin: ${NOGON_ORIGIN}" \
    -H "@${AUTH_HEADER_FILE}" \
    -d '{"ops":[]}' --connect-timeout 5 --max-time 15); then
    err "Échec de la requête d'authentification sur le endpoint de lot."
    exit 1
fi
PROBE_CODE=$(printf '%s\n' "$CSRF_PROBE" | awk 'NR==1 {print $2}')
BODY_ERR=$(printf '%s\n' "$CSRF_PROBE" | tail -n 1)
if [[ "$PROBE_CODE" == "200" || "$PROBE_CODE" == "201" || "$PROBE_CODE" == "204" ]]; then
    ok "Authentification Bearer + CSRF validés sur /api/batch (HTTP ${PROBE_CODE})"
elif [[ "$PROBE_CODE" == "400" ]] && printf '%s\n' "$BODY_ERR" | jq -e '.error == "empty batch"' >/dev/null 2>&1; then
    ok "Authentification Bearer + CSRF validés (HTTP 400 sur ops vide : ${BODY_ERR})"
elif [[ "$PROBE_CODE" == "403" ]]; then
    err "Rejet HTTP 403 sur /api/batch : ${BODY_ERR:-Jeton invalide ou CSRF refusé}"
else
    err "Réponse inattendue sur /api/batch : HTTP ${PROBE_CODE}"
fi

echo -e "\n${CYAN}3. Indexation & Embeddings Nogon${NC}"
STATS_JSON=$(curl -s -H "@${AUTH_HEADER_FILE}" -H "Accept: application/json" \
    "${NOGON_BASE_URL}/api/stats" --connect-timeout 5 --max-time 15 || true)
if jq -e 'type == "object" and length > 0 and (.error == null)' <<<"$STATS_JSON" >/dev/null 2>&1; then
    printf '%s\n' "$STATS_JSON" | jq -r 'keys[]' | while IFS= read -r key; do
        printf '  [INFO] %s\n' "$key"
    done
else
    err "API de statistiques invalide ou refusée."
    SEARCH_JSON=$(curl -s -H "@${AUTH_HEADER_FILE}" -H "Accept: application/json" \
        "${NOGON_BASE_URL}/api/search?q=&limit=1" --connect-timeout 5 --max-time 15 || true)
    if jq -e 'type == "object" and (.error == null) and ((.total // .count // null) | type == "number")' <<<"$SEARCH_JSON" >/dev/null 2>&1; then
        TOTAL_DOCS=$(jq -r '.total // .count' <<<"$SEARCH_JSON")
        ok "API de recherche opérationnelle (documents indexés détectés : ${TOTAL_DOCS})"
    else
        err "API de recherche indisponible ou réponse invalide"
    fi
fi

echo -e "\n${CYAN}=== FIN DU DIAGNOSTIC ===${NC}"
if (( ERRORS > 0 )); then
    exit 1
fi
exit 0
