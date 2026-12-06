#!/bin/bash
# Ansible vault password for vault id "byoc" (managed by Ansible, pdg.workenv).
# Reads it from HashiCorp Vault with VAULT_TOKEN, or else the token file that vault login writes.
set -o pipefail
secret_path="vsc/prod/data/usegalaxy-be/byoc"

token="${VAULT_TOKEN:-}"
if [[ -z "$token" && -r "$HOME/.vault-token" ]]; then
    token="$(<"$HOME/.vault-token")"
fi

if [[ -z "${VAULT_ADDR:-}" || -z "$token" ]]; then
    echo "byoc vault password not loaded: VAULT_ADDR is not set or there is no Vault token, run vault_login first." >&2
    exit 1
fi

# Token goes in on stdin, so it does not show in the process list
printf 'X-Vault-Token: %s\n' "$token" |
    curl -sSf ${VAULT_CACERT:+--cacert "$VAULT_CACERT"} -H @- "$VAULT_ADDR/v1/$secret_path" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["data"]["vault_password"])'
