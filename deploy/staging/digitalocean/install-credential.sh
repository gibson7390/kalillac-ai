#!/usr/bin/env bash
# Install one staging credential into a root-only file without it ever being shown, logged or put in argv.
#
#   sudo bash install-credential.sh <kind> <destination>
#
# The operator pastes the value at a hidden prompt (read -s: no echo, nothing in the shell history). The value
# is checked against its kind's format, written to a temporary file in the destination directory (umask 077),
# then given root:root 0600 and moved into place. An existing destination is refused: remove it deliberately
# first. Output names the file, its mode and its length only; never the value, a prefix or a hash.
#
# Kinds and destinations (deploy/staging/digitalocean/README.md, step C4 and C5; DIR as in deploy/staging/README.md):
#   stripe-key        DIR/private/stripe_secret_key       rk_test_... or sk_test_... (never live)
#   stripe-webhook    DIR/private/stripe_webhook_secret   whsec_... (reveal it in the Dashboard at this moment)
#   provider-keys     DIR/private/provider-keys.env       four prompts: OpenAI, Brave, Tavily, Resend
#   edge-access       the EDGE_ACCESS_CREDENTIAL file      two prompts: the Access service token's id and secret
#   tunnel-token      /etc/cloudflared/tunnel-token       the tunnel's token (eyJ...)
set -euo pipefail
set +x                                   # never trace: a trace would print the value
umask 077
[ "$(id -u)" -eq 0 ] || { echo "REFUSED: run with sudo"; exit 2; }
[ -t 0 ] || { echo "REFUSED: needs an interactive terminal (the value is typed, never piped)"; exit 2; }
kind=${1:-}; dest=${2:-}
[ -n "$kind" ] && [ -n "$dest" ] || { echo "usage: install-credential.sh <kind> <destination>"; exit 2; }
case "$dest" in /*) ;; *) echo "REFUSED: the destination must be an absolute path"; exit 2 ;; esac
dir=$(dirname "$dest")
[ -d "$dir" ] && [ ! -L "$dir" ] || { echo "REFUSED: $dir is not an existing directory"; exit 2; }
[ ! -e "$dest" ] && [ ! -L "$dest" ] || { echo "REFUSED: $dest exists; remove it deliberately first"; exit 2; }

ask() {   # ask <label> <extended regex>: a hidden prompt, checked; the value goes to the variable REPLY_VALUE
    local value
    IFS= read -r -s -p "$1 (hidden): " value; echo
    [[ "$value" =~ $2 ]] || { echo "REFUSED: that is not a valid $1 (nothing written)"; exit 2; }
    REPLY_VALUE=$value
}

content=
case "$kind" in
    stripe-key)     ask "Stripe test-mode key" '^(rk|sk)_test_[0-9A-Za-z]{8,}$'; content=$REPLY_VALUE ;;
    stripe-webhook) ask "Stripe webhook signing secret" '^whsec_[0-9A-Za-z+/=]{16,}$'; content=$REPLY_VALUE ;;
    tunnel-token)   ask "Cloudflare tunnel token" '^[0-9A-Za-z_=-]{100,}$'; content=$REPLY_VALUE ;;
    edge-access)
        ask "Access service token Client ID" '^[0-9A-Za-z]+\.access$'; id=$REPLY_VALUE
        ask "Access service token Client Secret" '^[0-9A-Za-z]{32,}$'
        content=$(printf 'CF-Access-Client-Id: %s\nCF-Access-Client-Secret: %s' "$id" "$REPLY_VALUE"); unset id ;;
    provider-keys)
        ask "OpenAI staging key" '^sk-[0-9A-Za-z_-]{20,}$'; o=$REPLY_VALUE
        ask "Brave staging key" '^[0-9A-Za-z_-]{16,}$'; b=$REPLY_VALUE
        ask "Tavily staging key" '^tvly-[0-9A-Za-z_-]{16,}$'; t=$REPLY_VALUE
        ask "Resend staging key" '^re_[0-9A-Za-z_]{16,}$'
        content=$(printf 'OPENAI_API_KEY=%s\nBRAVE_API_KEY=%s\nTAVILY_API_KEY=%s\nKALILLAC_RESEND_API_KEY=%s' \
            "$o" "$b" "$t" "$REPLY_VALUE"); unset o b t ;;
    *) echo "REFUSED: unknown kind $kind"; exit 2 ;;
esac
unset REPLY_VALUE

tmp=$(mktemp "$dir/.install-credential.XXXXXX")
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "$content" > "$tmp"
length=${#content}; unset content
chown root:root "$tmp"; chmod 0600 "$tmp"
mv -n "$tmp" "$dest"
[ ! -e "$tmp" ] || { echo "REFUSED: $dest appeared meanwhile; nothing replaced"; exit 2; }
trap - EXIT
echo "INSTALLED $dest ($(stat -c '%U:%G %a' "$dest"), $length characters)"
