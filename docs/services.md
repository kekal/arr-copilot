# How the services behave

The answers come from the source code of the named versions and are confirmed on the real services of the test stand. The last column names the test that will fail if the behaviour changes.

## Sonarr 4.0.15.2941: search and download

| Question | Answer | Code | Test |
| --- | --- | --- | --- |
| How long does a search result live? | 30 minutes in memory. After that, and after a restart, a download answers with code 404 and a text about `cache`. | [ReleaseController.cs:79](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/Sonarr.Api.V3/Indexers/ReleaseController.cs#L79) | [test_expired_result_is_searched_again](../tests/integration/test_3_grab_import.py) |
| What does `shouldOverride` do? | It replaces the series, the episodes, the quality and the languages with those passed. All four fields are required. A release with an unrecognised title gets downloaded. | [ReleaseController.cs:84](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/Sonarr.Api.V3/Indexers/ReleaseController.cs#L84) | [test_d_first_episodes](../tests/integration/test_1_story.py) |
| How is an error of an indexer seen? | It is not: the answer is just empty. After a failure Sonarr does not ask this indexer for some time. | [IndexerFactory.cs:15](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Indexers/IndexerFactory.cs#L15) | [test_failing_indexer_starts_jackett](../tests/integration/test_4_settings.py) |
| How long does one request to an indexer take? | At most 100 seconds, but one search makes many requests, so it can take more than ten minutes. | [ManagedHttpDispatcher.cs:78](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Common/Http/Dispatchers/ManagedHttpDispatcher.cs#L78) | checked once by hand: a search of ten and a half minutes came to its end |

## Sonarr 4.0.15.2941: queue

| Question | Answer | Code | Test |
| --- | --- | --- | --- |
| How does a torrent get into the queue? | By its category in qBittorrent, no grab event is needed. If Sonarr did not recognise the series, the state is `importBlocked`. | [CompletedDownloadService.cs:106](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Download/CompletedDownloadService.cs#L106) | [test_i_jackett_release](../tests/integration/test_1_story.py) |
| How many records does a torrent have? | One per episode. Sonarr takes the episodes from the name of the torrent: a folder named after a season gives the whole season, even if there are fewer files. | [TrackedDownloadService.cs:118](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Download/TrackedDownloads/TrackedDownloadService.cs#L118) | [test_long_queue_is_read_whole](../tests/integration/test_3_grab_import.py) |
| What does `DELETE /queue/{id}` delete? | The whole torrent; its other records then answer with code 404. `removeFromClient` is `true` by default and deletes the files. | [QueueController.cs:73](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/Sonarr.Api.V3/Queue/QueueController.cs#L73) | [test_pack_leaves_the_queue_in_one_call](../tests/integration/test_3_grab_import.py) |
| When is a removal remembered? | When Sonarr knows the series: it writes an "ignored" event. For an unknown series there is no event, and the record comes back. | [IgnoredDownloadService.cs:29](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Download/IgnoredDownloadService.cs#L29) | [test_i_jackett_release](../tests/integration/test_1_story.py) |
| Does an imported torrent come back after a restart? | No: the state is restored from the history of downloads. | [TrackedDownloadService.cs:125](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Download/TrackedDownloads/TrackedDownloadService.cs#L125) | [test_f_imported_downloads_stay_away_after_a_restart](../tests/integration/test_1_story.py) |
| Does the record stay if only new episodes were imported? | Yes, if fewer episodes were imported than Sonarr expected from the release. `remove_from_queue` removes it. | [ManualImportService.cs:607](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/MediaFiles/EpisodeImport/Manual/ManualImportService.cs#L607) | [test_e_next_episode_of_the_same_topic](../tests/integration/test_1_story.py) |
| What is past the last page of the queue? | The last page once more, not an empty answer. The server compares with `totalRecords`. | [QueueController.cs:279](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/Sonarr.Api.V3/Queue/QueueController.cs#L279) | [test_paging_reads_everything](../tests/integration/test_6_libraries.py) |

## Sonarr 4.0.15.2941: manual import

| Question | Answer | Code | Test |
| --- | --- | --- | --- |
| When is the list of files empty? | When the torrent is not tracked or Sonarr does not see its folder. There is no error in either case. | [ManualImportService.cs:119](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/MediaFiles/EpisodeImport/Manual/ManualImportService.cs#L119) | [test_unknown_download](../tests/integration/test_3_grab_import.py) |
| Does `completed` mean that all files were imported? | No. The error of a single file only goes to the log, and the message still says "Manually imported N files". | [ImportApprovedEpisodes.cs:204](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/MediaFiles/EpisodeImport/ImportApprovedEpisodes.cs#L204) | [test_partial_import_is_reported](../tests/integration/test_3_grab_import.py) |
| Why is a file skipped silently? | For example, renaming is off and the title of the release was recognised as an episode: all files get the name of the release, and the second one has no place. | [SceneNameCalculator.cs:15](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/MediaFiles/EpisodeImport/SceneNameCalculator.cs#L15) | [test_partial_import_is_reported](../tests/integration/test_3_grab_import.py) |
| How can one tell that a file was imported? | By the event `downloadFolderImported` with a `droppedPath` equal to the path of the file, not earlier than the command was queued by the clock of Sonarr. | [HistoryService.cs:219](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/History/HistoryService.cs#L219) | [test_partial_import_is_reported](../tests/integration/test_3_grab_import.py) |
| What happens to the old file of an episode? | Sonarr replaces it without asking. That is why the server itself refuses without `allow_replace`. | [ImportApprovedEpisodes.cs:159](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/MediaFiles/EpisodeImport/ImportApprovedEpisodes.cs#L159) | [test_unrecognised_title_and_replacement](../tests/integration/test_3_grab_import.py) |
| Does the torrent stay in qBittorrent? | Yes, the mode `copy` does not touch the source files. | [ImportApprovedEpisodes.cs:149](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/MediaFiles/EpisodeImport/ImportApprovedEpisodes.cs#L149) | [test_d_first_episodes](../tests/integration/test_1_story.py) |
| What happens to tracks in a folder like `RUS Sound [Studio]`? | Sonarr copies them next to the video only if the import of extra files is on, the extension is in the list, the name of the track begins with the name of the video, and Sonarr has recognised the name of the release folder. Otherwise they silently stay in the release. That is why the server passes a recognisable folder name itself. | [ExtraService.cs:68](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Extras/ExtraService.cs#L68) | [test_separate_tracks_follow_the_video](../tests/integration/test_3_grab_import.py) |

## Sonarr 4.0.15.2941: settings and access

| Question | Answer | Code | Test |
| --- | --- | --- | --- |
| How are hidden keys kept? | `********` comes instead of the key. If this value is returned in a PUT, the old key stays. | [SchemaBuilder.cs:18](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/Sonarr.Http/ClientSchema/SchemaBuilder.cs#L18) | [test_indexer_priority_keeps_the_key](../tests/integration/test_4_settings.py) |
| What is checked when an indexer is saved? | Sonarr makes a test request. An unavailable or empty indexer is not saved. | [HttpIndexerBase.cs:370](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/Indexers/HttpIndexerBase.cs#L370) | [test_sonarr_checks_a_new_indexer](../tests/integration/test_4_settings.py) |
| Where does the API key come from? | `/initialize.json` gives it without a login if the login is off for local addresses. | [UiAuthorizationHandler.cs:27](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/Sonarr.Http/Authentication/UiAuthorizationHandler.cs#L27) | [test_changed_key_of_sonarr_is_picked_up](../tests/integration/test_5_server.py) |
| What does a missing format answer? | Code 500, not 404. That is why the server looks for the record in the whole list. | [CustomFormatService.cs:45](https://github.com/Sonarr/Sonarr/blob/v4.0.15.2941/src/NzbDrone.Core/CustomFormats/CustomFormatService.cs#L45) | [test_sonarr_missing_objects](../tests/integration/test_6_libraries.py) |

## Pages of RuTracker

On 27 December 2026 the release pages of RuTracker answered with a Cloudflare check, and the methods of the public API of this tracker for reading releases were disabled. The server does not get around the protection: it tells the studio by the folders of the tracks (`separate_tracks`) and gives the agent the address of the page, so that the person can open it. Search and download through Jackett keep working.

## Jackett 0.24.2586

| Question | Answer | Code | Test |
| --- | --- | --- | --- |
| How is an error of a tracker seen? | In the field `Indexers[].Error` with code 200. If the site answered with a page with code 500, Jackett may return an empty list without an error, and this cannot be told from "nothing found". | [ResultsController.cs:282](https://github.com/Jackett/Jackett/blob/v0.24.2586/src/Jackett.Server/Controllers/ResultsController.cs#L282) | [test_jackett](../tests/integration/test_6_libraries.py) |
| What happens to `S02E05` at the end of a query? | Jackett cuts it out and turns it into separate parameters. The server removes such an ending itself. | [ApiSearch.cs:32](https://github.com/Jackett/Jackett/blob/v0.24.2586/src/Jackett.Common/Models/DTO/ApiSearch.cs#L32) | [test_empty_sonarr_starts_jackett](../tests/integration/test_2_search.py) |
| What does the download link give? | A `.torrent`, a redirect to a magnet link, or code 404 if the tracker sent something that is not a torrent. | [DownloadController.cs:58](https://github.com/Jackett/Jackett/blob/v0.24.2586/src/Jackett.Server/Controllers/DownloadController.cs#L58) | [test_details_survive_every_bad_page](../tests/integration/test_2_search.py) |
| Where does the API key come from? | `/api/v2.0/server/config` gives it after `/UI/Login` if no admin password is set. | [ServerConfigurationController.cs:70](https://github.com/Jackett/Jackett/blob/v0.24.2586/src/Jackett.Server/Controllers/ServerConfigurationController.cs#L70) | [test_jackett](../tests/integration/test_6_libraries.py) |

## qBittorrent 4.2.5

| Question | Answer | Code | Test |
| --- | --- | --- | --- |
| How is a failed login seen? | Code 200 and the text `Fails.`. After several failures the address is banned. | [authcontroller.cpp:75](https://github.com/qbittorrent/qBittorrent/blob/release-4.2.5/src/webui/api/authcontroller.cpp#L75) | [test_qbittorrent](../tests/integration/test_6_libraries.py) |
| When does the login answer with code 401? | When the port in the address differs from the port of the web interface. | [webapplication.cpp:638](https://github.com/qbittorrent/qBittorrent/blob/release-4.2.5/src/webui/webapplication.cpp#L638) | checked by hand while setting up the stand |
| How is a failed addition seen? | Code 200 and the text `Fails.`. The server tells success by the appearance of a torrent with the right hash and category. | [torrentscontroller.cpp:604](https://github.com/qbittorrent/qBittorrent/blob/release-4.2.5/src/webui/api/torrentscontroller.cpp#L604) | [test_qbittorrent](../tests/integration/test_6_libraries.py) |
| Are torrents of version 2 only supported? | No. The server refuses before adding. | [torrentscontroller.cpp:593](https://github.com/qbittorrent/qBittorrent/blob/release-4.2.5/src/webui/api/torrentscontroller.cpp#L593) | [test_wrong_parameters_download_nothing](../tests/integration/test_3_grab_import.py) |

## Differences from the design document

- **API keys.** The document requires `SONARR_API_KEY` and `JACKETT_API_KEY`. Here they are optional: these services ask for no login on the local network of the owner, and the server gets the keys itself.
- **`ALLOWED_HOSTS`.** The document requires a list of the addresses of the server. Here addresses of the local network are accepted without a setting and foreign domain names are rejected, so the variable is needed only for access by an outside name.
- **The reason for an empty answer of Sonarr.** An error of an indexer cannot be told from an empty result. This does not affect the order of the search: in both cases the server goes on in Jackett.
- **`add_series`.** The optional parameter `series_type` was added: without it anime is added as an ordinary series, and Sonarr searches for it by season and episode instead of the number through all seasons.
- **`update_sonarr_settings`.** A new indexer is given by the field `jackett_tracker` inside `changes`. Hidden fields with keys cannot be changed. `revision` also covers `changes` themselves: only what was shown can be applied.
- **`guide`.** The thirteenth command: returns the full instructions for the agent. The document puts them into the field `instructions`, but Claude Code cuts this field at 4096 characters, and older versions at 2048. The model gets the answer of a command in full. A short digest is left in `instructions`.
- **`import_files`.** The command refuses while the release has a file that is neither in `items` nor in `skip_paths` and does not match the library by size. Without this the agent could silently drop disputed files, and Sonarr removes the record from the queue after a partial import.
- **`series_overview` and `pending_imports`.** Without parameters `series_overview` returns the library, and for a series it shows the quality profile and the number of series with this profile. `pending_imports` with `download_id` shows the address of the release page from the comment of the torrent or from the history, and with `description=true` also the lines of the description. Without this the agent has no way to find out the series of an unrecognised release. Before showing the list it asks Sonarr to refresh the queue: by itself Sonarr learns about the end of a download about a minute later.
- **One look for series.** All commands that return series give the field `card` with the ready columns `Series`, `Have`, `Aired` and `Missing`. The server sets the format ([cards.py](../src/media_agent/cards.py)), the agent only shows it and translates the headers into the language of the conversation. `Missing` is taken from the section Wanted, the server does not count gaps itself. The server reads the episodes of every series for this, so the library comes 50 series at a time. A series that is not in Sonarr has no `card`: Sonarr knows nothing about its episodes yet.
- **`wanted`.** The fourteenth command: returns the section Wanted, Missing of Sonarr without any selection, that is, aired and monitored episodes without a file. Without it the agent would go through the series one by one and count as missing also what is not monitored.
- **`logs`.** The fifteenth command: the last records of the log of the server itself, Sonarr, Jackett or qBittorrent through their API. It is needed to find the cause of a failure without access to the containers. The log of Jackett is open only if no admin password is set there.
- **`downloads` and `release_details`.** Both commands show the folders of separate tracks and subtitles. `downloads` with `hash` returns the files of one download: for a magnet link they are known only after it was added.
- **`add_series` and the options for adding.** Quality profiles come with the number of series in each, options with the language, the genres and the beginning of the description. This is enough to ask the person one question instead of three.
