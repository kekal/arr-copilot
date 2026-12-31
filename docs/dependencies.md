# Check of third-party libraries

Checked on 27 December 2026. What was read is the code of the functions the server calls, not the whole libraries. Known vulnerabilities were looked for with `pip-audit` over [requirements.lock](../requirements.lock): none were found.

| Library | Version | Licence | Last push to the repository | Contributors | Decision |
| --- | --- | --- | --- | --- | --- |
| [sonarr-py](https://github.com/devopsarr/sonarr-py) | commit `001b87a` | GPL-3.0 | 2026-12-24 | 3 | With limits and a fix |
| [qbittorrent-api](https://github.com/rmartin16/qbittorrent-api) | 2026.12.1 | MIT | 2026-12-25 | 20 | With limits |
| [mcp](https://github.com/modelcontextprotocol/python-sdk) | 2.4.1 | MIT | 2026-12-23 | 199 | Use |
| [httpx](https://github.com/encode/httpx) | 0.29.0 | BSD-3-Clause | 2026-11-26 | 248 | Use |
| [selectolax](https://github.com/rushter/selectolax) | 1.0.2 | MIT | 2026-12-26 | 34 | Use |
| [bencode2](https://github.com/trim21/bencode-py) | 0.3.38 | MIT | 2026-12-23 | 3 | Use |

The two libraries for the pictures of `episode_titles` were added on 31 December 2026. Of them only the licence, the known vulnerabilities and the functions in use were checked, their code was not read.

| Library | Version | Licence | Decision |
| --- | --- | --- | --- |
| [av](https://github.com/PyAV-Org/PyAV) | 19.1.0 | BSD-3-Clause, FFmpeg inside | Use in a process of its own |
| [pillow](https://github.com/python-pillow/Pillow) | 13.0.0 | MIT-CMU | Use |

## Findings

**sonarr-py.** The code is generated from the API description of Sonarr and has no tests against a real service.

- The model `CommandResource` loses the fields `files`, `importMode` and `seriesId`, so `ManualImport` arrives without files and `RescanSeries` scans the whole library. Fixed by [patches/sonarr-py](../patches/sonarr-py), checked by `test_manual_import_command_keeps_files`.
- By default urllib3 silently repeats requests, PUT and DELETE included, and follows redirects together with the key. Repeats and redirects are turned off in [sonarr.py](../src/media_agent/clients/sonarr.py); reads are repeated by the server itself.
- Strict models would reject an unfamiliar value, so reads go through the functions `*_without_preload_content`, which give the original JSON.
- A model silently drops unfamiliar fields. Before writing settings the server checks that no field was lost.
- The key is passed in a header, not in the address. The library writes to the disk only when it downloads files, and the server does not call that function.

**qbittorrent-api.** The library repeats any request after a broken connection, and this cannot be turned off. The server calls two changing functions, and a repeat of either changes nothing: `torrents_add` with the same hash, and `torrents_file_priority`, which sets the same files to the same state. One session is not made for parallel calls, so requests go one after another.

**mcp.** Only the command line and the client start processes, and the server uses neither. The library checks `Origin`; the access key and `Host` are checked by [main.py](../src/media_agent/main.py).

**httpx.** At the level INFO it writes the full address of a request to the log, together with the key. The level of its log is raised to WARNING, and all keys are also cut out of the log separately.

**selectolax, bencode2.** Their Python code does not touch the network, processes or the disk. Both have a compiled part that was not read, and both parse foreign data: the size of an answer is limited to 10 MB.

**av, pillow.** Pillow 13.0.0 has the known vulnerability CVE-2026-137940 in `ImageMath`, without a fixed version yet. The server does not call `ImageMath` and opens no pictures of strangers: Pillow only puts together the frames that av has decoded. av parses videos of strangers in compiled code, that is why this happens in a separate process: if it crashes, the command answers with an error and the server goes on.

## Functions in use and their tests

The functions of Sonarr, Jackett and qBittorrent are checked on the real services of the stand. The full list of reads and writes of Sonarr is kept by [test_6_libraries.py](../tests/integration/test_6_libraries.py), and `test_the_lists_are_complete` does not let a function of `SonarrClient` in without a test; for the other libraries nothing enforces that. The guides to titles are never asked by the tests: the stand answers in their place. Requests to FlareSolverr have no test.

| Library | Functions | Tests |
| --- | --- | --- |
| sonarr-py | Reads and writes through `SonarrClient` | `test_sonarr_read`, `test_sonarr_wrong_key`, `test_sonarr_missing_objects`; the state of the service after a write is checked by `test_1_story.py`, `test_3_grab_import.py` and `test_4_settings.py` |
| qbittorrent-api | `app_version`, `torrents_info`, `torrents_properties`, `torrents_files`, `torrents_add`, `torrents_file_priority`, `log_main` | `test_qbittorrent`, `test_i_jackett_release`, `test_magnet`, `test_a_part_first_and_the_rest_later`, `test_logs_of_every_service` |
| httpx | `AsyncClient.get`, `AsyncClient.stream` | `test_jackett`, `test_details_survive_every_bad_page`, `test_web_limits` |
| mcp | `MCPServer`, Streamable HTTP without sessions | `test_5_server.py` |
| bencode2 | `bdecode`, `bencode` | `test_torrent`, `test_i_jackett_release` |
| selectolax | `LexborHTMLParser` | `test_pages`, `test_the_page_of_plex`, `test_full_text_and_other_files` |
| av, pillow | `av.open`, `seek`, `decode`; `Image` | `test_frames_of_videos`, `test_frames_of_a_download` |
