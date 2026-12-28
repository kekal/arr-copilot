# The same Sonarr as at home, with ffmpeg for sonarr/join-audio.sh.
FROM linuxserver/sonarr:4.0.15.2941-ls292
RUN apk add --no-cache ffmpeg
