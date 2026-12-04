#!/usr/bin/env bash
# Provision the ADR-032 Device-Flow client + realm user against a
# RUNNING Keycloak via the admin REST API.
#
# Background: the realm-audittrace.json realm import only runs on
# Keycloak first-boot. If you already have a Keycloak container with
# the audittrace realm created (from before ADR-032 landed), this
# script brings your live realm up to the new spec without the
# destructive realm re-import.
#
# Idempotent: re-running is a no-op when the resources already exist.
#
#   scripts/setup-human-user.sh
#   KEYCLOAK_BASE=http://localhost:8080 \
#   KEYCLOAK_ADMIN_USER=admin \
#   KEYCLOAK_ADMIN_PASSWORD=... \
#     scripts/setup-human-user.sh
#
# Creates (if missing):
#   • Public client ``audittrace-opencode`` with Device Flow enabled
#   • The realm user you name (AUDITTRACE_HUMAN_USER, _EMAIL, _FIRST_NAME and
#     _LAST_NAME: all required, no personal default is shipped) with a temporary
#     password YOU supply (AUDITTRACE_HUMAN_TEMP_PASSWORD, or a prompt; no
#     default is shipped)
#   • Audience mapper (aud=audittrace-server) on the client
#
# Prints the client-id and the user-id to stdout (never the password);
# the user completes the password reset via the Device Flow login screen.

set -euo pipefail

# Keycloak is fronted by Traefik on :443 (see docker-compose.yml).
KEYCLOAK_BASE="${KEYCLOAK_BASE:-https://localhost}"
REALM="${KEYCLOAK_REALM:-audittrace}"
ADMIN_USER="${KEYCLOAK_ADMIN_USER:-admin}"
ADMIN_PASSWORD="${KEYCLOAK_ADMIN_PASSWORD:-}"
CLIENT_ID="${CLIENT_ID:-audittrace-opencode}"
USERNAME="${AUDITTRACE_HUMAN_USER:-}"
USER_EMAIL="${AUDITTRACE_HUMAN_EMAIL:-}"
USER_FIRST_NAME="${AUDITTRACE_HUMAN_FIRST_NAME:-}"
USER_LAST_NAME="${AUDITTRACE_HUMAN_LAST_NAME:-}"
TEMP_PASSWORD="${AUDITTRACE_HUMAN_TEMP_PASSWORD:-}"

require() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "error: $1 not found on PATH" >&2
    exit 2
  }
}
require curl
require jq

# Self-signed mkcert TLS is the dev default; auto-bypass for localhost
# unless the operator opts in via CURL_VERIFY=1.
CURL_OPTS=()
if [[ "$KEYCLOAK_BASE" == https://localhost* ]] && [[ "${CURL_VERIFY:-0}" != "1" ]]; then
  CURL_OPTS+=("-k")
fi

log() { echo "[setup-human-user] $*" >&2; }

if [[ -z "$ADMIN_PASSWORD" ]]; then
  echo "error: KEYCLOAK_ADMIN_PASSWORD not set" >&2
  echo "(export the master-realm admin password before running)" >&2
  exit 3
fi

# The user's identity has NO default either: a public script must not carry
# a real person's name or address. Checked before any network call.
for _var in AUDITTRACE_HUMAN_USER AUDITTRACE_HUMAN_EMAIL \
  AUDITTRACE_HUMAN_FIRST_NAME AUDITTRACE_HUMAN_LAST_NAME; do
  _val="${!_var:-}"
  if [[ -z "${_val//[[:space:]]/}" ]]; then
    echo "error: $_var not set" >&2
    echo "(no default is shipped: export the user's username, e-mail," >&2
    echo " first name and last name before running)" >&2
    exit 2
  fi
done

# The temporary password has NO default: a published default is a known
# credential. Supply it in AUDITTRACE_HUMAN_TEMP_PASSWORD, or type it at the
# prompt (terminal only, not echoed). A blank or whitespace-only value counts
# as unset. Checked before any network call.
if [[ -z "${TEMP_PASSWORD//[[:space:]]/}" ]]; then
  if [[ -t 0 ]]; then
    read -r -s -p "Temporary password for '$USERNAME' (not echoed): " TEMP_PASSWORD
    echo >&2
  fi
  if [[ -z "${TEMP_PASSWORD//[[:space:]]/}" ]]; then
    echo "error: AUDITTRACE_HUMAN_TEMP_PASSWORD not set" >&2
    echo "(no default is shipped: export a temporary password of your choice," >&2
    echo " or run on a terminal to be prompted; the user must change it at first login)" >&2
    exit 2
  fi
fi

# ───────────────────────── master-realm admin token ─────────────────

# curl_cfg_quote VALUE — VALUE escaped for a double-quoted curl config string.
# Secrets go to curl through a config file descriptor (`-K <(...)`), so the argv
# carries only /dev/fd/N, never the secret.
curl_cfg_quote() {
  local v="$1"
  v="${v//\\/\\\\}"
  v="${v//\"/\\\"}"
  v="${v//$'\t'/\\t}"
  v="${v//$'\n'/\\n}"
  v="${v//$'\r'/\\r}"
  printf '%s' "$v"
}

log "requesting admin token from master realm"
ADMIN_TOKEN="$(curl "${CURL_OPTS[@]}" -s -S --fail \
  -d "client_id=admin-cli" \
  -d "username=$ADMIN_USER" \
  -K <(printf 'data-urlencode = "password=%s"\n' "$(curl_cfg_quote "$ADMIN_PASSWORD")") \
  -d "grant_type=password" \
  "$KEYCLOAK_BASE/realms/master/protocol/openid-connect/token" \
  | jq -r '.access_token')"

if [[ -z "$ADMIN_TOKEN" || "$ADMIN_TOKEN" == "null" ]]; then
  echo "error: failed to obtain admin token" >&2
  exit 4
fi

# curl with the admin bearer token supplied as a config on a file descriptor
# (-K <(...)): the argv carries /dev/fd/N, never the token.
curl_admin() {
  curl "${CURL_OPTS[@]}" -K <(printf 'header = "Authorization: Bearer %s"\n' "$(curl_cfg_quote "$ADMIN_TOKEN")") "$@"
}
JSON_H=(-H "Content-Type: application/json")

# ──────────────────────────── client ────────────────────────────────

log "checking whether client '$CLIENT_ID' exists"
CLIENT_JSON="$(curl_admin -s -S \
  "$KEYCLOAK_BASE/admin/realms/$REALM/clients?clientId=$CLIENT_ID")"
CLIENT_UUID="$(echo "$CLIENT_JSON" | jq -r '.[0].id // empty')"

if [[ -z "$CLIENT_UUID" ]]; then
  log "creating client '$CLIENT_ID'"
  CLIENT_PAYLOAD="$(jq -n --arg cid "$CLIENT_ID" '{
    clientId: $cid,
    enabled: true,
    publicClient: true,
    standardFlowEnabled: true,
    directAccessGrantsEnabled: false,
    serviceAccountsEnabled: false,
    protocol: "openid-connect",
    redirectUris: ["urn:ietf:wg:oauth:2.0:oob", "http://localhost:*"],
    webOrigins: ["+"],
    attributes: {
      "oauth2.device.authorization.grant.enabled": "true",
      "oauth2.device.polling.interval": "5"
    },
    defaultClientScopes: [
      "audittrace:query",
      "audittrace:context",
      "audittrace:audit",
      "memory:episodic:read",
      "memory:procedural:read",
      "memory:conversational:read-own",
      "memory:semantic:read"
    ]
  }')"
  curl_admin -s -S --fail -X POST \
    "${JSON_H[@]}" \
    -d "$CLIENT_PAYLOAD" \
    "$KEYCLOAK_BASE/admin/realms/$REALM/clients" > /dev/null
  CLIENT_UUID="$(curl_admin -s -S \
    "$KEYCLOAK_BASE/admin/realms/$REALM/clients?clientId=$CLIENT_ID" \
    | jq -r '.[0].id')"
  log "client uuid: $CLIENT_UUID"

  # Attach the audience mapper so tokens carry aud=audittrace-server
  # (our JWT validator checks this claim).
  log "adding audience mapper"
  MAPPER_PAYLOAD='{
    "name": "aud-audittrace-server",
    "protocol": "openid-connect",
    "protocolMapper": "oidc-audience-mapper",
    "config": {
      "included.custom.audience": "audittrace-server",
      "id.token.claim": "false",
      "access.token.claim": "true"
    }
  }'
  curl_admin -s -S --fail -X POST \
    "${JSON_H[@]}" \
    -d "$MAPPER_PAYLOAD" \
    "$KEYCLOAK_BASE/admin/realms/$REALM/clients/$CLIENT_UUID/protocol-mappers/models" > /dev/null
else
  log "client '$CLIENT_ID' already exists (uuid=$CLIENT_UUID) — skipping creation"
fi

# ──────────────────────────── user ──────────────────────────────────

log "checking whether user '$USERNAME' exists"
USER_JSON="$(curl_admin -s -S \
  "$KEYCLOAK_BASE/admin/realms/$REALM/users?username=$USERNAME&exact=true")"
USER_ID="$(echo "$USER_JSON" | jq -r '.[0].id // empty')"

if [[ -z "$USER_ID" ]]; then
  log "creating user '$USERNAME'"
  USER_PAYLOAD="$(TEMP_PW="$TEMP_PASSWORD" jq -n \
    --arg username "$USERNAME" \
    --arg email "$USER_EMAIL" \
    --arg first "$USER_FIRST_NAME" \
    --arg last "$USER_LAST_NAME" \
    '{
      username: $username,
      email: $email,
      firstName: $first,
      lastName: $last,
      enabled: true,
      emailVerified: true,
      credentials: [{type: "password", value: $ENV.TEMP_PW, temporary: true}]
    }')"
  # The payload carries the temporary password: it goes in on STDIN, never -d.
  printf '%s' "$USER_PAYLOAD" | curl_admin -s -S --fail -X POST \
    "${JSON_H[@]}" \
    --data-binary @- \
    "$KEYCLOAK_BASE/admin/realms/$REALM/users" > /dev/null
  USER_ID="$(curl_admin -s -S \
    "$KEYCLOAK_BASE/admin/realms/$REALM/users?username=$USERNAME&exact=true" \
    | jq -r '.[0].id')"
  log "user id: $USER_ID"
else
  log "user '$USERNAME' already exists (id=$USER_ID) — skipping creation"
fi

# ──────────────────────────── report ────────────────────────────────

cat <<EOF

  ✅ Keycloak ready for ADR-032 Device Flow

  Client:      $CLIENT_ID  (uuid=$CLIENT_UUID)
  User:        $USERNAME   (id=$USER_ID)
  Password:    the temporary one you supplied (must be changed at first login)

  Test it:
    scripts/audittrace-login

EOF
