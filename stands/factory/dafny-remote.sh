#!/bin/sh
# Dafny на другой машине — для dafny_command, когда на этой её ставить не на что.
#
#   DAFNY_HOST=<host> dafny-remote.sh verify [флаги] model.dfy
#   DAFNY_HOST=<host> dafny-remote.sh run    [флаги] model.dfy
#
# Нужны ssh без пароля, а там — docker и каталог ~/dafny-tool:
#   dafny/          распакованный релиз Dafny 4.x (в нём Dafny.dll)
#   node_modules/   npm i --prefix ~/dafny-tool bignumber.js@9
# Модель едет через stdin и лежит там во временном каталоге до конца вызова.
set -eu
: "${DAFNY_HOST:?задайте DAFNY_HOST — машину, где стоит Dafny}"
mode=$1; shift
flags=""
while [ $# -gt 1 ]; do flags="$flags $1"; shift; done

# Без одинарных кавычек внутри: скрипт целиком едет аргументом ssh.
remote='
d=$(mktemp -d); trap "rm -rf $d" EXIT; cat > "$d/model.dfy"
# И Dafny, и порождённый код — в контейнере без сети. Предел времени внутри:
# убитый снаружи клиент docker оставил бы контейнер работать.
box() {
  docker run --rm --init --network none --cap-drop ALL \
    --user "$(id -u):$(id -g)" -e HOME=/tmp "$@"
}
dafny() {
  box -e DOTNET_CLI_HOME=/tmp -v "$HOME/dafny-tool/dafny:/d:ro" -v "$d:/w" -w /w \
    mcr.microsoft.com/dotnet/runtime:8.0 timeout -k 5 "$LIMIT" dotnet /d/Dafny.dll "$@"
}
if [ "$MODE" = verify ]; then dafny verify $FLAGS model.dfy; exit; fi
dafny translate js --no-verify --include-runtime model.dfy >"$d/log" 2>&1 ||
  { cat "$d/log" >&2; exit 2; }
box --read-only -e NODE_PATH=/m -v "$HOME/dafny-tool/node_modules:/m:ro" \
  -v "$d:/w:ro" node:22-alpine timeout -k 5 "$LIMIT" node /w/model.js
'
exec ssh -o BatchMode=yes -o ConnectTimeout=10 \
  -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "$DAFNY_HOST" \
  "MODE='$mode' FLAGS='$flags' LIMIT='${DAFNY_TIMEOUT:-300}' sh -c '$remote'" < "$1"
