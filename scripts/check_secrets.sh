#!/bin/sh
# Fail if private key material (a PEM private-key block) is present in the tree.
# Usage: check_secrets.sh [ROOT]   (default: the repository root)
# Matches a PEM header at the start of a line, so a mention inside source text does not trip it.
set -u
root="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
hits=$(grep -rIlE --exclude-dir=.git --exclude-dir=.venv --exclude-dir=node_modules \
    -e '^-----BEGIN (OPENSSH |EC |RSA |ENCRYPTED |DSA )?PRIVATE KEY-----' "$root" 2>/dev/null)
if [ -n "$hits" ]; then
    echo "FAIL private key material found in:"
    echo "$hits"
    exit 1
fi
echo "ok: no private key material under $root"
