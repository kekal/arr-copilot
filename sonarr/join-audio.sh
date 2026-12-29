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

# The language of a track that does not state its own. A track in this language plays by default.
LANGUAGE="${JOIN_AUDIO_LANGUAGE:-rus}"
LOG="${JOIN_AUDIO_LOG:-/config/logs/join-audio.txt}"
AUDIO=" mka aac ac3 eac3 ec3 dts dtshd thd truehd flac mp3 mp2 m4a ogg oga opus wav wma "
VIDEO=" mkv mp4 m4v mov avi ts m2ts webm wmv "

say() {
    echo "$*"
    [ ! -w "$(dirname "$LOG")" ] || echo "$(date '+%F %T') $*" >> "$LOG"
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
    local video="$1" tracks=() inputs=() ours=() others=() extra=() tags=() place=0 track number language kind other
    local apart=() first=() unnamed=() rest=() stream more_s=0 more_t=0
    mapfile -d '' tracks < <(tracks_of "$video")
    if [ ${#tracks[@]} = 0 ]; then
        for track in "${video%.*}".*; do
            [ -f "$track" ] && is "$track" "$AUDIO" || continue
            for other in "${video%.*}".*; do
                [ "$other" != "$video" ] && [ "${other%.*}" = "${video%.*}" ] && is "$other" "$VIDEO" || continue
                say "SKIPPED, two videos have this name and it is not clear whose the sound is: $video"
                return 1
            done
        done
        return 0
    fi

    for number in "${!tracks[@]}"; do
        track="${tracks[number]}"
        inputs+=(-i "$track")
        # The file is deleted afterwards, so its subtitles and fonts go into the video too. Only mkv takes all of them.
        # Beside another video the file itself is kept, under a name that is not joined again.
        if [ "$(count "$track" s)" != 0 ] || [ "$(count "$track" t)" != 0 ]; then
            if [ "$(format "$video")" = matroska ]; then
                extra+=(-map "$((number + 1)):s?" -map "$((number + 1)):t?")
                more_s=$((more_s + $(count "$track" s)))
                more_t=$((more_t + $(count "$track" t)))
            else apart+=("$track"); fi
        fi
        stream=0
        while IFS= read -r language; do
            # What states its language is worth more than what only may be in it, a commentary for example.
            case "$language" in
                "$LANGUAGE") first+=("$((number + 1)):a:$stream $LANGUAGE") ;;
                '' | und) unnamed+=("$((number + 1)):a:$stream $LANGUAGE") ;;
                *) rest+=("$((number + 1)):a:$stream $language") ;;
            esac
            stream=$((stream + 1))
        done < <(ffprobe -v error -select_streams a -show_entries stream=index:stream_tags=language -of csv=p=0 "$track" \
            | sed 's/^[0-9]*,\{0,1\}//')
    done
    for stream in "${first[@]}" "${unnamed[@]}" "${rest[@]}"; do
        ours+=(-map "${stream% *}")
        tags+=("-metadata:s:a:$place" "language=${stream#* }")
        place=$((place + 1))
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
    # A disc puts four more bytes before every packet, and a player of .m2ts expects them.
    local shape=(); [ "$(suffix "$video")" = m2ts ] && shape=(-mpegts_m2ts_mode 1)
    if ! nice -n 19 ffmpeg -nostdin -v error -y "${clock[@]}" -i "$video" "${inputs[@]}" \
        -map 0:v "${ours[@]}" -map '0:a?' -map '0:s?' -map '0:t?' "${extra[@]}" -c copy -map_metadata 0 -map_chapters 0 \
        "${tags[@]}" -max_muxing_queue_size 4096 "${shape[@]}" -f "$(format "$video")" "$fresh" 2> "/tmp/join-audio.$$.txt"; then
        say "FAILED, nothing was changed: $video: $(tail -n 2 "/tmp/join-audio.$$.txt" | tr '\n' ' ')"
        rm -f "$fresh" "/tmp/join-audio.$$.txt"
        return 1
    fi
    rm -f "/tmp/join-audio.$$.txt"

    local wrong=""
    [ "$(count "$fresh" v)" = "$(count "$video" v)" ] || wrong="video"
    [ "$(count "$fresh" s)" = $(($(count "$video" s) + more_s)) ] || wrong="subtitles"
    [ "$(count "$fresh" t)" = $(($(count "$video" t) + more_t)) ] || wrong="fonts"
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
    for track in "${apart[@]}"; do
        if mv -f "$track" "$track.joined"; then
            say "Kept for its subtitles or fonts, this kind of video cannot hold them: $track.joined"
        else
            say "FAILED, joined, but this file could not be renamed, remove it or its sound will be joined again: $track"
            rest=(failed)
        fi
    done
    for track in "${tracks[@]}"; do
        [[ " ${apart[*]} " == *" $track "* ]] || rm -f "$track"
    done
    say "Joined $place: $video"
    [ "${rest[0]}" != failed ]
}

setting() { sed -n "s:.*<$1>\(.*\)</$1>.*:\1:p" /config/config.xml 2> /dev/null; }

api() {
    curl -sf -m 60 -H "X-Api-Key: $(setting ApiKey)" "${@:2}" "http://localhost:$(setting Port)$(setting UrlBase)/api/v3/$1"
}

# Folders of the series media-agent asks for. The tag is removed at once: that is the answer "accepted". An empty line
# instead of a folder is a series that was not found.
requested() {
    local tag series folder
    while IFS= read -r tag; do
        series=$(grep -o 'join-audio-[0-9]*' <<< "$tag"); series="${series##*-}"
        folder=$(api "series/$series" | tr -d '\r\n' | grep -oE '"path": *"(\\.|[^"\\])*"' | head -n 1 | sed -E 's/^"path": *"(.*)"$/\1/')
        # JSON writes some letters as \u0026.
        folder=$(LC_ALL=C.UTF-8 printf '%b' "$folder")
        api "tag/$(grep -oE '"id": *[0-9]+' <<< "$tag" | grep -o '[0-9]*$')" -X DELETE > /dev/null
        [ -d "$folder" ] || folder=""
        printf '%s\0' "$folder"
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
# Two runs must not take the same files. The file may belong to another user after a run by hand.
if ! { exec 9> "/tmp/join-audio.lock"; } 2> /dev/null || ! flock 9; then
    say "FAILED, /tmp/join-audio.lock cannot be used, delete it"
    exit 1
fi

failed=0
if [ $# = 0 ] && [ "$event" = Test ]; then
    mapfile -d '' folders < <(requested)
    for current in "${folders[@]}"; do
        if [ -n "$current" ]; then set -- "$@" "$current"
        else say "FAILED, Sonarr did not tell the folder of the series or it is not visible here"; failed=1; fi
    done
    [ $# -gt 0 ] || exit $failed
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
