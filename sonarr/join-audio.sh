#!/bin/bash
# Puts separate sound tracks into the video of the library, because Plex does not play them from separate files.
#
# Sonarr runs it after every import: Settings -> Connect -> Custom Script, On File Import and On File Upgrade.
# It needs ffmpeg.
# By hand, for episodes that are already in the library: join-audio.sh FILE_OR_FOLDER...
# On request of media-agent, for a whole series: it creates the tag "join-audio-SERIES_ID" and presses Test.
#
# "Episode.mka" beside "Episode.mkv" becomes the first sound track of "Episode.mkv". Nothing is converted, the name and
# the container of the video stay. If anything goes wrong, the video and the tracks stay as they were.

LANGUAGE="${JOIN_AUDIO_LANGUAGE:-rus}"  # for a track that does not state its language
LOG="${JOIN_AUDIO_LOG:-/config/logs/join-audio.txt}"
AUDIO=" mka aac ac3 eac3 ec3 dts dtshd thd truehd flac mp3 mp2 m4a ogg oga opus wav wma "
VIDEO=" mkv mp4 m4v mov avi ts m2ts webm wmv "

say() {
    echo "$*"
    [ -w "$(dirname "$LOG")" ] && echo "$(date '+%F %T') $*" >> "$LOG"
}

suffix() { local name="${1##*/}"; name="${name##*.}"; echo "${name,,}"; }

is() { [[ "$2" == *" $(suffix "$1") "* ]]; }  # is FILE "$AUDIO"

format() {
    case "$(suffix "$1")" in
        mkv) echo matroska ;; mp4 | m4v) echo mp4 ;; mov) echo mov ;; avi) echo avi ;;
        ts | m2ts) echo mpegts ;; webm) echo webm ;; wmv) echo asf ;;
    esac
}

# Streams of one kind. A stream of television is listed twice, alone and in its programme.
count() { ffprobe -v error -select_streams "$2" -show_entries stream=index -of csv=p=0 "$1" 2> /dev/null | grep -o "^[0-9]*" | sort -u | grep -c .; }

seconds() { local value; value=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$1" 2> /dev/null); value="${value%%.*}"; [[ "$value" =~ ^[0-9]+$ ]] && echo "$value"; }

# The tracks of this video: "Episode.mka", "Episode.ru.ac3", but not those of a video "Episode.part2.mkv".
tracks_of() {
    local stem="${1%.*}" file other
    for file in "$stem".*; do
        [ -f "$file" ] && is "$file" "$AUDIO" || continue
        for other in "$stem".*; do
            [ "$other" != "$1" ] && is "$other" "$VIDEO" && [[ "$file" == "${other%.*}".* ]] && continue 2
        done
        printf '%s\0' "$file"
    done
}

join() {
    local video="$1" tracks=() inputs=() maps=() tags=() place=0 track number language kind
    mapfile -d '' tracks < <(tracks_of "$video")
    [ ${#tracks[@]} -gt 0 ] || return 0

    for number in "${!tracks[@]}"; do
        track="${tracks[number]}"
        inputs+=(-i "$track")
        maps+=(-map "$((number + 1)):a")
        while IFS= read -r language; do
            [ -n "$language" ] && [ "$language" != und ] || language="$LANGUAGE"
            tags+=("-metadata:s:a:$place" "language=$language")
            place=$((place + 1))
        done < <(ffprobe -v error -select_streams a -show_entries stream=index:stream_tags=language -of csv=p=0 "$track" \
            | sed 's/^[0-9]*,\{0,1\}//')
    done
    if [ "$place" = 0 ]; then
        say "SKIPPED, no sound in the separate files: $video"
        return 1
    fi
    # The first new track is the default one, the old ones only lose this mark.
    tags+=(-disposition:a:0 default)
    local old_sound; old_sound=$(count "$video" a)
    for ((number = 1; number < place + old_sound; number++)); do tags+=("-disposition:a:$number" -default); done

    # The clock of the files stays as it is, otherwise a track that begins later would move. Streams of television have
    # a clock of their own, there both begin at zero.
    local clock=(-copyts)
    [ "$(format "$video")" = mpegts ] && clock=()

    local fresh; fresh="$(dirname "$video")/.join-audio.$$.tmp"
    if ! nice -n 19 ffmpeg -nostdin -v error -y "${clock[@]}" -i "$video" "${inputs[@]}" \
        -map 0:v "${maps[@]}" -map '0:a?' -map '0:s?' -map '0:t?' -c copy -map_metadata 0 -map_chapters 0 \
        "${tags[@]}" -max_muxing_queue_size 4096 -f "$(format "$video")" "$fresh" 2> "/tmp/join-audio.$$.txt"; then
        say "FAILED, nothing was changed: $video: $(tail -n 2 "/tmp/join-audio.$$.txt" | tr '\n' ' ')"
        rm -f "$fresh" "/tmp/join-audio.$$.txt"
        return 1
    fi
    rm -f "/tmp/join-audio.$$.txt"

    local wrong=""
    for kind in v s t; do [ "$(count "$fresh" $kind)" = "$(count "$video" $kind)" ] || wrong="streams"; done
    [ "$(count "$fresh" a)" = $((place + old_sound)) ] || wrong="sound"
    local before after; before=$(seconds "$video"); after=$(seconds "$fresh")
    [ -n "$after" ] && [ "$after" -ge $((${before:-0} - 2)) ] || wrong="length"
    if [ -n "$wrong" ]; then
        say "FAILED, the new file has lost something ($wrong), nothing was changed: $video"
        rm -f "$fresh"
        return 1
    fi

    chmod "$(stat -c %a "$video")" "$fresh"
    touch -r "$video" "$fresh"
    if ! mv -f "$fresh" "$video"; then
        say "FAILED, the new file could not take the place of the old one: $video"
        rm -f "$fresh"
        return 1
    fi
    rm -f "${tracks[@]}"
    say "Joined $place: $video"
}

setting() { sed -n "s:.*<$1>\(.*\)</$1>.*:\1:p" /config/config.xml 2> /dev/null; }

api() {
    curl -sf -m 60 -H "X-Api-Key: $(setting ApiKey)" "${@:2}" "http://localhost:$(setting Port)$(setting UrlBase)/api/v3/$1"
}

# Folders of the series media-agent asks for. The tag is removed at once: that is the answer "accepted".
requested() {
    local tag series folder
    while IFS= read -r tag; do
        series=$(grep -o 'join-audio-[0-9]*' <<< "$tag"); series="${series##*-}"
        folder=$(api "series/$series" | tr -d '\r\n' | grep -oE '"path": *"(\\.|[^"\\])*"' | head -n 1 | sed -E 's/^"path": *"(.*)"$/\1/')
        # JSON writes some letters as \u0026.
        folder=$(LC_ALL=C.UTF-8 printf '%b' "$folder")
        api "tag/$(grep -oE '"id": *[0-9]+' <<< "$tag" | grep -o '[0-9]*$')" -X DELETE > /dev/null
        [ -n "$folder" ] && [ -d "$folder" ] && printf '%s\0' "$folder"
    done < <(api tag | tr -d '\r\n' | grep -oE '\{[^{}]*"label": *"join-audio-[0-9]+"[^{}]*\}')
}

if ! command -v ffmpeg > /dev/null || ! command -v ffprobe > /dev/null; then
    say "FAILED, there is no ffmpeg in this container"
    exit 1
fi
# On Linux Sonarr writes these names in lower case.
event="${sonarr_eventtype:-$Sonarr_EventType}"
imported="${sonarr_episodefile_path:-$Sonarr_EpisodeFile_Path}"
trap 'rm -f "$(dirname "${current:-/tmp/x}")/.join-audio.$$.tmp" "/tmp/join-audio.$$.txt"' EXIT
trap 'exit 1' INT TERM
exec 9> /tmp/join-audio.lock && flock 9

failed=0
if [ $# = 0 ] && [ "$event" = Test ]; then
    mapfile -d '' folders < <(requested)
    [ ${#folders[@]} -gt 0 ] || exit 0
    set -- "${folders[@]}"
fi
if [ $# -gt 0 ]; then
    while IFS= read -r -d '' current; do
        is "$current" "$VIDEO" && { join "$current" || failed=1; }
    done < <(find "$@" -type f ! -name '.*' -print0 | sort -z)
elif [ "$event" = Download ] && [ -n "$imported" ]; then
    current="$imported"
    join "$current" || failed=1
fi
exit $failed
