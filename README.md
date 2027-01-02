# media-agent

MCP server that lets an AI agent search, download and import series through Sonarr, Jackett and qBittorrent.

## Prerequisites

| What | Requirement |
| --- | --- |
| Server | Docker with Compose, on the machine that runs the services. The time zone comes from the file `/etc/localtime` of this machine, without it the container does not start |
| Sonarr | Port 8989, "Rename Episodes" is on |
| Jackett | Port 9117, trackers are set up |
| qBittorrent | Port 8080, the same inside and outside the container |
| Client | Any MCP client |

Other ports, and API keys if Sonarr or Jackett ask for a login on the local network: [.env.example](.env.example).

## Install

1. Get the code:

   ```sh
   git clone https://github.com/kekal/arr-copilot.git
   cd arr-copilot
   cp .env.example .env
   ```

2. Fill in `.env`:

   | Variable | Value |
   | --- | --- |
   | `MCP_TOKEN` | Any long random text, for example from `openssl rand -hex 32` |
   | `QBITTORRENT_USERNAME` | qBittorrent login |
   | `QBITTORRENT_PASSWORD` | qBittorrent password |

3. Start, and repeat after every `git pull`:

   ```sh
   docker compose up -d --build
   ```

4. Check that `docker compose logs` shows `Sonarr is available`, `Jackett is available` and `qBittorrent is available`.

## Connect a client

The server speaks Streamable HTTP. A client that supports it needs only:

| Setting | Value |
| --- | --- |
| URL | `http://SERVER_ADDRESS:8765/mcp` |
| Header | `Authorization: Bearer TOKEN` |

`TOKEN` is `MCP_TOKEN` from `.env`. Then ask the agent: "What is missing in my library?"

### Claude app

1. Open `http://SERVER_ADDRESS:8765/media-agent.mcpb` in a browser on the computer with the Claude app and save the file.
2. In the app open **Settings → Desktop app**, press **Manage** next to Extensions, then **Advanced settings → Install Extension…** and choose the file.
3. Enter the access key, the value of `MCP_TOKEN`. The address of the server is already filled in.

The file is an extension with [bridge.ps1](bridge.ps1) for Windows and [bridge.sh](bridge.sh) for macOS and Linux inside. The app keeps its own copy, so the file can be deleted after that.

### Other clients that only start local programs

Such a client needs the same bridge.

1. Save it on the computer with the client: [bridge.ps1](bridge.ps1) for Windows, [bridge.sh](bridge.sh) for macOS and Linux (needs `curl`).
2. Add a block to `mcpServers` in the settings of the client, with your path, server address and token.

   Windows:

   ```json
   "media-agent": {
     "command": "powershell.exe",
     "args": [
       "-NoProfile", "-ExecutionPolicy", "Bypass",
       "-File", "C:\\path\\to\\bridge.ps1",
       "-Url", "http://SERVER_ADDRESS:8765/mcp"
     ],
     "env": { "MCP_TOKEN": "TOKEN" }
   }
   ```

   macOS or Linux:

   ```json
   "media-agent": {
     "command": "/bin/bash",
     "args": ["/path/to/bridge.sh", "http://SERVER_ADDRESS:8765/mcp"],
     "env": { "MCP_TOKEN": "TOKEN" }
   }
   ```

3. Restart the client.

## Sound in separate files

Plex does not play a sound track that lies beside the video. [sonarr/join-audio.sh](sonarr/join-audio.sh) puts such tracks into the video right after an import, without converting anything. The name and the container of the video stay the same. Subtitles and fonts inside the separate file go into an mkv video too. Other videos cannot hold them, so there the file is kept with `.joined` at the end of its name. The track in Russian plays by default, another language is set by the variable `JOIN_AUDIO_LANGUAGE` of the container, `rus` if there is none. Videos in `mpg`, `vob`, `flv` and `ogm` are left as they are. It works without the agent too.

1. Copy the script into the folder that is mounted as `/config` in the container of Sonarr and make it executable.
2. Give this container `ffmpeg`. For the images of linuxserver.io two variables are enough: `DOCKER_MODS=linuxserver/mods:universal-package-install` and `INSTALL_PACKAGES=ffmpeg`.
3. In Sonarr turn on **Settings → Media Management → Import Extra Files** and list the formats: `srt,ass,mka,aac,ac3,eac3,ec3,dts,dtshd,thd,truehd,flac,mp3,mp2,m4a,ogg,oga,opus,wav,wma`.
4. In Sonarr open **Settings → Connect**, add **Custom Script** with the path `/config/join-audio.sh` and turn on only **On File Import** and **On File Upgrade**.

For episodes that are already in the library ask the agent: "join the sound of this series". Or run it by hand: `docker exec -u abc SONARR_CONTAINER /config/join-audio.sh "/tv/Series/Season 1"`. The results are in `/config/logs/join-audio.txt`.

## Files of the videos

The agent can look at frames of the videos to find out by the title on the screen which episode is inside. It can also copy from the downloads the episodes and the sound that Sonarr could not import, and give the episodes the numbers of Plex. A file of the library is replaced by a better one only after you agree to the table of all replacements, and then the old one is gone. The order is always the same: the import, the copy, the join of the sound, and the numbers of Plex last. The server lets only one work into the library at a time and refuses one before its turn. The plan is shown first, and the numbers of Plex can be undone. Until then the server neither imports to such a series nor joins its sound. Sonarr itself does not know about the new numbers and may still import a new episode under its own. For all this the server needs the folders that Sonarr sees as `/tv` and `/downloads`. Set them in `.env`, or in the variables of the stack:

| Variable | Value |
| --- | --- |
| `TV_FOLDER` | Folder of the series on the server, for example `/volume1/video/TV` |
| `DOWNLOADS_FOLDER` | Folder of the downloads, for example `/volume1/public/downloads` |
| `FILES_USER` | Owner of these files, the same as `PUID:PGID` of Sonarr, for example `1026:100` |

The downloads are only read. In the folder of the series the server renames files, and its copies belong to `FILES_USER`. Set it together with the folders: a server that already worked as another user cannot read what it has remembered until the volume belongs to the new one, `docker run --rm -v media-agent_memory:/state alpine chown -R 1026:100 /state`. Without these variables everything else works. Then ask the agent: "check by the titles on the screen whether the episodes of season 3 are in their places".

## Development

`sh stand/run.sh` runs the tests on real services in Docker. See also [docs/services.md](docs/services.md) and [docs/dependencies.md](docs/dependencies.md).
