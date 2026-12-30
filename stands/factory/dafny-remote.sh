#!/bin/sh
# Dafny на другой машине — для dafny_command, когда на этой её ставить не на что.
#
#   DAFNY_HOST=<host> dafny-remote.sh verify [флаги] model.dfy
#   DAFNY_HOST=<host> dafny-remote.sh run    [флаги] model.dfy
#
# Нужны ssh без пароля, а там — docker, node и каталог ~/dafny-tool:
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
dafny() {
  timeout -k 5 "$LIMIT" docker run --rm --user "$(id -u):$(id -g)" \
    -e HOME=/tmp -e DOTNET_CLI_HOME=/tmp \
    -v "$HOME/dafny-tool/dafny:/d:ro" -v "$d:/w" -w /w \
    mcr.microsoft.com/dotnet/runtime:8.0 dotnet /d/Dafny.dll "$@"
}
if [ "$MODE" = verify ]; then dafny verify $FLAGS model.dfy; exit; fi
dafny translate js --no-verify --include-runtime model.dfy >"$d/log" 2>&1 ||
  { cat "$d/log" >&2; exit 2; }
NODE_PATH="$HOME/dafny-tool/node_modules" timeout "$LIMIT" node "$d/model.js"
'
exec ssh -o BatchMode=yes -o ConnectTimeout=10 \
  -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "$DAFNY_HOST" \
  "MODE='$mode' FLAGS='$flags' LIMIT='${DAFNY_TIMEOUT:-300}' sh -c '$remote'" < "$1"
