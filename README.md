# media-agent

MCP server that lets an AI agent search, download and import series through Sonarr, Jackett and qBittorrent.

## Prerequisites

| What | Requirement |
| --- | --- |
| Server | Docker with Compose, on the machine that runs the services |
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

## Development

`sh stand/run.sh` runs the tests on real services in Docker. See also [docs/services.md](docs/services.md) and [docs/dependencies.md](docs/dependencies.md).
