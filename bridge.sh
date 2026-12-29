#!/bin/bash
# Connects media-agent to MCP clients that only start local programs: the server itself speaks HTTP.
# Needs only curl and works on bash 3.2 of macOS. The access key comes from the environment variable MCP_TOKEN.
url=$1
version=
lock=$(mktemp -d) || exit 1
trap 'rm -rf "$lock"' EXIT
# The key stands in quotes in the settings of curl.
key=$(printf '%s' "$MCP_TOKEN" | sed 's/[\\"]/\\&/g')

# Answers come at the same time, and a line must not break another one.
say() {
  until mkdir "$lock/busy" 2>/dev/null; do sleep 0.02; done
  printf '%s\n' "$1"
  rmdir "$lock/busy"
}

fail() {
  echo "curl failed: $2" >&2
  [ -z "$1" ] || say "{\"jsonrpc\":\"2.0\",\"id\":$1,\"error\":{\"code\":-32000,\"message\":\"media-agent did not answer, $2\"}}"
}

send() {
  local line=$1 id= part
  # The id of the message itself stands before the first inner object or after the last one; others belong to parameters.
  local value='[[:space:]]*:[[:space:]]*("[^"]*"|[0-9]+)'
  local first='^[[:space:]]*\{[^{}]*"id"'$value last='"id"'$value'[^{}]*\}[[:space:]]*$'
  if [[ $line =~ $first ]]; then id=${BASH_REMATCH[1]}; elif [[ $line =~ $last ]]; then id=${BASH_REMATCH[1]}; fi
  while IFS= read -r part || [ -n "$part" ]; do
    part=${part%$'\r'}
    case $part in
      'data:'*) part=${part#data:}; part=${part# } ;;
      '{'*) ;;
      'http 3'*) fail "$id" "code ${part#http }, the address is wrong"; continue ;;
      'curl failed: '*) fail "$id" "${part#curl failed: }"; continue ;;
      *) continue ;;
    esac
    [ -n "$part" ] || continue
    local found='"protocolVersion":"([^"]+)"'
    if [ -z "$version" ] && [[ $part =~ $found ]]; then version=${BASH_REMATCH[1]}; fi
    say "$part"
  done < <(
    # The key goes through a file descriptor: arguments of a process are visible to other users.
    printf '%s' "$line" | curl -sSN --fail --max-time 300 --data-binary @- -w '\nhttp %{http_code}\n' \
      -K <(printf 'header = "Authorization: Bearer %s"\n' "$key") \
      -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
      ${version:+-H "MCP-Protocol-Version: $version"} "$url" || echo "curl failed: code $?"
  )
}

while IFS= read -r line || [ -n "$line" ]; do
  [ -n "$line" ] || continue
  # The first answer tells the version of the protocol; everything after it goes side by side.
  if [ -z "$version" ]; then send "$line"; else send "$line" & fi
done
wait
