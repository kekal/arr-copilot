#!/bin/bash
# Connects media-agent to MCP clients that only start local programs: the server itself speaks HTTP.
# Needs only curl and works on bash 3.2 of macOS. The access key comes from the environment variable MCP_TOKEN.
url=$1
version=
while IFS= read -r line || [ -n "$line" ]; do
  [ -n "$line" ] || continue
  # The id is at the beginning or at the end of a message; one in the middle belongs to the parameters of a command.
  id=
  value='("[^"]*"|[0-9]+)'
  first='^\{("jsonrpc":"2\.0",)?"id":'$value
  last='"id":'$value'(,"jsonrpc":"2\.0")?\}$'
  if [[ $line =~ $first ]]; then id=${BASH_REMATCH[2]}; elif [[ $line =~ $last ]]; then id=${BASH_REMATCH[1]}; fi
  while IFS= read -r part; do
    part=${part%$'\r'}
    case $part in
      'data:'*) part=${part#data:}; part=${part# } ;;
      '{'*) ;;
      'curl failed: '*)
        echo "$part" >&2
        [ -z "$id" ] || printf '{"jsonrpc":"2.0","id":%s,"error":{"code":-32000,"message":"media-agent did not answer, %s"}}\n' "$id" "$part"
        continue ;;
      *) continue ;;
    esac
    [ -n "$part" ] || continue
    found='"protocolVersion":"([^"]+)"'
    if [ -z "$version" ] && [[ $part =~ $found ]]; then version=${BASH_REMATCH[1]}; fi
    printf '%s\n' "$part"
  done < <(
    # The key goes through a file descriptor: arguments of a process are visible to other users.
    printf '%s' "$line" | curl -sSN --fail --max-time 300 --data-binary @- \
      -K <(printf 'header = "Authorization: Bearer %s"\n' "$MCP_TOKEN") \
      -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
      ${version:+-H "MCP-Protocol-Version: $version"} "$url" || echo "curl failed: code $?"
  )
done
