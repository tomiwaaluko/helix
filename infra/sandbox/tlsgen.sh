#!/bin/sh
# Rehearsal-only certificates, generated inside a network-less container.
# Writes the leaf chain and key to /out/edge and only the CA certificate to /out/ca.
# The CA key is discarded, so nothing else can be signed later. Valid for 7 days.
set -eu

: "${SANDBOX_SERVER_NAME:?SANDBOX_SERVER_NAME is required}"

if [ -s /out/edge/fullchain.pem ] && [ -s /out/edge/privkey.pem ] && [ -s /out/ca/ca.pem ]; then
  echo "tlsgen: certificates already present"
  exit 0
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"

openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -days 7 \
  -subj "/CN=Helix sandbox rehearsal CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

openssl req -newkey rsa:2048 -nodes -keyout privkey.pem -out leaf.csr \
  -subj "/CN=${SANDBOX_SERVER_NAME}"

printf 'subjectAltName=DNS:%s\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n' \
  "$SANDBOX_SERVER_NAME" > ext.cnf

openssl x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -out leaf.pem -days 7 -extfile ext.cnf

cat leaf.pem ca.pem > /out/edge/fullchain.pem
cp privkey.pem /out/edge/privkey.pem
chmod 600 /out/edge/privkey.pem
cp ca.pem /out/ca/ca.pem
echo "tlsgen: wrote rehearsal certificates for ${SANDBOX_SERVER_NAME}"
