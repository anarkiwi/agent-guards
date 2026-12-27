#!/usr/bin/env bash
# Build through a throwaway mutual-TLS BuildKit server from a container set up
# only by the image's fleet/builder.py: definition, certificates, key group and
# the address the "host" resolves the server to.
# Usage: fleet/e2e_builder.sh GUARDS_IMAGE [SESSION_IMAGE]
# SESSION_IMAGE is a client's image to check in place of a minimal one.
set -euo pipefail

GUARDS="$1"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${ROOT}/build/e2e-builder"
ID="builder-e2e-$$"
NAME=buildkit.e2e.test
KEY_GID=4242
BUILDER_PY=/usr/local/lib/agent-guards/fleet/builder.py
BUILDKIT=moby/buildkit:v0.35.2
PYTHON=python:3.15.2-slim

step() { printf '[%d/6] %s\n' "$1" "$2" >&2; }

cleanup() {
    docker rm -f "${ID}" >/dev/null 2>&1 || true
    docker network rm "${ID}" >/dev/null 2>&1 || true
    [[ ! -d "${WORK}" ]] ||
        docker run --rm -v "${WORK}:${WORK}" "${PYTHON}" rm -rf "${WORK:?}/${ID}"
}
trap cleanup EXIT

step 1 "certificates"
mkdir -p "${WORK}/${ID}/"{server,client,home,context}
D="${WORK}/${ID}"
docker run --rm -i -v "${D}:${D}" -w "${D}" "${PYTHON}" bash -e <<EOF
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -days 1 \
    -subj /CN=ca -keyout ca.key -out ca.pem 2>/dev/null
for side in server client; do
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -subj /CN=\${side} \
        -keyout \${side}/key.pem -out \${side}.csr 2>/dev/null
    printf 'subjectAltName=DNS:${NAME}\nextendedKeyUsage=%sAuth\n' \${side} >\${side}.ext
    openssl x509 -req -in \${side}.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 1 \
        -extfile \${side}.ext -out \${side}/cert.pem 2>/dev/null
    cp ca.pem \${side}/ca.pem
done
chgrp ${KEY_GID} client/key.pem
chmod 0640 client/key.pem
chmod 0644 client/ca.pem client/cert.pem
chmod -R a+rwX home context
printf 'FROM scratch\nCOPY marker /\n' >context/Dockerfile
echo built >context/marker
EOF

step 2 "server"
docker network create "${ID}" >/dev/null
docker run -d --name "${ID}" --network "${ID}" --privileged \
    -v "${D}/server:/certs:ro" "${BUILDKIT}" \
    --addr tcp://0.0.0.0:5003 --tlscacert /certs/ca.pem \
    --tlscert /certs/cert.pem --tlskey /certs/key.pem >/dev/null
ADDRESS="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "${ID}")"

step 3 "builder definition of a host account"
docker run --rm -e "BUILDX_CONFIG=${D}/home/.docker/buildx" -v "${D}:${D}" docker:29-cli \
    docker buildx create --name finf-agent --driver remote \
    --driver-opt "cacert=${D}/client/ca.pem" --driver-opt "cert=${D}/client/cert.pem" \
    --driver-opt "key=${D}/client/key.pem" "tcp://${NAME}:5003" >/dev/null

step 4 "run options from a host that overrides the server's address"
mapfile -d '' ARGS < <(docker run --rm -i --add-host "${NAME}:${ADDRESS}" \
    -e "HOME=${D}/home" -v "${D}:${D}" "${PYTHON}" bash -c '
        chmod -R a+rX "$1/home" && python3 -I - args' _ "${D}" <"${ROOT}/fleet/builder.py")
printf '      %s\n' "${ARGS[@]//AGENT_BUILDER_INSTANCE=*/AGENT_BUILDER_INSTANCE=...}" >&2
[[ " ${ARGS[*]} " == *" --add-host ${NAME}:${ADDRESS} "* ]]

step 5 "session image"
SESSION="${2:-}"
if [[ -z "${SESSION}" ]]; then
    SESSION=builder-e2e-session
    docker build -q -t "${SESSION}" --build-arg "GUARDS=${GUARDS}" - >/dev/null <<EOF
ARG GUARDS
FROM \${GUARDS} AS guards
FROM ${PYTHON}
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/
COPY --from=docker:29-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/
COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
RUN useradd -m -u 4000 agent && ln -s /usr/local/bin/python3 /usr/bin/python3
USER agent
EOF
fi

step 6 "build from the session"
session() {
    docker run --rm --network "${ID}" --entrypoint bash -v "${D}/context:/context:ro" \
        "$@" "${SESSION}" -c "${BUILDER_PY} seed &&
        docker buildx build --builder finf-agent --progress plain \
            --output type=local,dest=/tmp/out /context && cat /tmp/out/marker"
}
[[ "$(session "${ARGS[@]}")" == built ]]
WITHOUT_GROUP=()
for ((i = 0; i < ${#ARGS[@]}; i++)); do
    if [[ "${ARGS[i]}" == --group-add ]]; then
        i=$((i + 1))
    else
        WITHOUT_GROUP+=("${ARGS[i]}")
    fi
done
if session "${WITHOUT_GROUP[@]}" >/dev/null 2>&1; then
    echo "!! the client key was readable without its group" >&2
    exit 1
fi
echo ">> builder e2e ok" >&2
