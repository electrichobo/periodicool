# PeriodiCool API

PeriodiCool has a REST API under `/api/v1` and sends webhook events. Both follow Sonarr's conventions where they fit, so tools built for Sonarr's API (dashboards such as Homepage or Organizr, scripts) need little change.

## Authentication

Every call needs the API key, shown under Settings, General and stored in `/config/api.key`.

Send it as a header:

```
curl -H "X-Api-Key: YOUR_KEY" http://periodicool:8383/api/v1/system/status
```

or in the query string, for tools that cannot set headers:

```
http://periodicool:8383/api/v1/system/status?apikey=YOUR_KEY
```

- A missing or wrong key gets `401` and `{"message": "API key missing or wrong"}`.
- The key opens the API only: it is not a login for the web pages.
- API calls need no login session and no CSRF token.
- Regenerating the key under Settings, General makes the old one stop working at once. The calendar feed's address changes too.

With a URL base (Settings, General), the API is under it, for example `/periodicool/api/v1/...`.

## Conventions

- **JSON:** names are camelCase.
- **Dates:** dates are `YYYY-MM-DD`; times are ISO 8601 in UTC.
- **Paged lists:** `{"page", "pageSize", "totalPages", "totalRecords", "records"}`. Pages hold 50 records; pass `?page=2` for the next.
- **Errors:** `{"message": "..."}`. A request whose fields fail the checks also carries `"errors": {"field": "what is wrong"}`.
- **Status codes:** `400` bad input, `401` key, `404` not found, `409` name taken.
- **What answers never contain:** indexer or download client keys and passwords, webhook secrets, download links, or absolute paths. Issue files are given relative to the library.
- **Schema:** the OpenAPI schema is at `/api/v1/openapi.json` (key needed). PeriodiCool serves no Swagger page, because those load scripts from a CDN.

## Endpoints

### System

| Request | Answer |
| - | - |
| `GET /api/v1/system/status` | `appName`, `version`, `startTime`, `urlBase`, `timeZone`, `jobsEnabled` |
| `GET /api/v1/health` | The checks System, Status shows: `[{"name", "level", "message", "fix"}]`. Level is `ok`, `info`, `warn` or `bad`. Nothing remote is contacted. |

### Magazines

| Request | Answer |
| - | - |
| `GET /api/v1/magazine` | Every magazine, by title |
| `GET /api/v1/magazine/{id}` | One magazine |
| `POST /api/v1/magazine` | Add one; answers `201` with it |
| `PUT /api/v1/magazine/{id}` | Change the fields you send; the rest stay |
| `DELETE /api/v1/magazine/{id}` | Remove it from PeriodiCool. Its files stay on disk |

**Fields:**
- `title`
- `aliases`, a list
- `region`, `languages`, `issn`
- `frequency`: `weekly`, `biweekly`, `monthly`, `thirteen_per_year`, `bimonthly`, `quarterly`, `seasonal` or `irregular`
- `numbering`: `date`, `issue`, `volume` or `season`
- `anchorDate`, `anchorNumber`
- `monitored`
- `monitorMode`: `new_only`, `from_year` or `all`; plus `monitorFromYear`
- `formatProfileId`, `graceDays`, `onSaleDays`, `scheduleStart`, `publishWeekday`
- `searchTerm`, `mustContain`, `mustNotContain`, `tags`
- `issueNames`, an object of issue name to month number, for issues named instead of dated: `{"thanksgiving": 11}`. On input it may also be the form's text, `"Thanksgiving = November"`

The checks are the Add form's own; for example, a numbered magazine needs `anchorNumber` and `anchorDate`. Answers also carry `id`, `added` and `statistics` (`issueCount`, `fileCount`, `missingCount`, `monitoredCount`).

```
curl -X POST -H "X-Api-Key: YOUR_KEY" -H "Content-Type: application/json" \
  -d '{"title": "Linux Magazine", "frequency": "monthly", "numbering": "issue",
       "anchorNumber": 311, "anchorDate": "2026-10-01", "monitorMode": "new_only"}' \
  http://periodicool:8383/api/v1/magazine
```

Adding a magazine sends the `MagazineAdd` webhook event, as the web form does.

### Issues

| Request | Answer |
| - | - |
| `GET /api/v1/issue?magazineId=3` | The magazine's issues |
| `PUT /api/v1/issue/{id}` | Only `{"monitored": true}` or `{"monitored": false}` |

Each issue has these fields:
- `id`, `magazineId`, `key` and `label`;
- `coverDate`, `year`, `month`, `season`, `issueNumber`, `volumeNumber`, `special`;
- `monitored` and `state`: `imported`, `downloaded`, `grabbed`, `wanted`, `missing`, `failed`, `upcoming` or `unmonitored`;
- `file`: `path` (relative to the library), `format`, `size` and `imported`, or `null` when there is no file.

### Wanted, queue, history, calendar

| Request | Answer |
| - | - |
| `GET /api/v1/wanted/missing?page=1&magazineId=3` | Paged missing issues, as on the Wanted page, with `magazineTitle` |
| `GET /api/v1/queue` | Downloads in progress or waiting for review: `title`, `status`, `protocol`, `downloadClient`, `downloadId`, `progress`, `size`, `sizeLeft`, `timeLeft`, `error`, `grabbed` |
| `GET /api/v1/history?page=1&magazineId=3&eventType=imported` | Paged history. Event types: `grabbed`, `download_failed`, `download_removed`, `imported`, `import_failed`, `import_review`, `file_moved`, `file_linked`, `blocklisted` |
| `GET /api/v1/calendar?start=2026-10-01&end=2026-11-30` | Issues by cover date in that range (at most a year), with `onSale` when the magazine has an on-sale window. The default is from a week ago for five weeks |

### Commands

`POST /api/v1/command` with `{"name": "..."}` starts a command and answers `201`. Commands run one at a time, the same way as System, Tasks, Run now. If a scheduled task is running, the command waits for it to finish.

| Name | Does |
| - | - |
| `RssSync` | RSS sync |
| `MissingSearch` | Search for wanted issues |
| `MagazineSearch` | Search one magazine and grab what is wanted; needs `"magazineId"` |
| `RescanLibrary` | Library rescan |
| `ImportFolder` | Process the import folder |
| `CheckDownloads` | Check the download clients and import finished downloads |
| `Backup` | Make a backup |
| `HealthCheck` | Run the health checks (and send webhook health events) |

```
curl -X POST -H "X-Api-Key: YOUR_KEY" -H "Content-Type: application/json" \
  -d '{"name": "MagazineSearch", "magazineId": 3}' http://periodicool:8383/api/v1/command
```

```json
{"id": 7, "name": "MagazineSearch", "magazineId": 3, "status": "queued", "message": "",
 "queued": "2026-10-23T18:04:22+00:00", "started": null, "ended": null}
```

`GET /api/v1/command/{id}` follows a command. Its `status` goes from `queued` to `started`, then to `completed` or `failed`; `message` says what happened. `GET /api/v1/command` lists recent commands, newest first. Only the last 50 are kept, and only until a restart.

Indexers, download clients and webhook connections are set up in the web UI only for now, since their keys and passwords are write-only.

## Webhooks

Settings, Connect, Add connection, Webhook: PeriodiCool posts events as JSON to an address you choose, like Sonarr's Webhook connection. Point it at Apprise, ntfy, Home Assistant, n8n, a chat bridge or your own script.

**Settings**

- URL, and method POST or PUT.
- Optional username and password, sent as basic authentication.
- Optional extra headers, under Show advanced; their values are kept out of the logs.

**Events**

- One switch per event. The `eventType` values are `Test`, `Grab`, `Download` (an import, as Sonarr names it), `DownloadFailure`, `ImportFailure`, `ManualInteractionRequired`, `MagazineAdd`, `MagazineDelete`, `Health` and `HealthRestored`.
- Health events come from a check every 5 minutes. Problems are always sent; warnings only when "Include health warnings" is on.

**Sending**

- An event is sent only after the change it reports is saved.
- Redirects are not followed.
- A failed send is logged and shown in the connection list. It never stops a grab or an import.

**Payload**

- Every event carries `eventType`, `instanceName`, `applicationUrl` (Settings, General, Application URL) and `date` (UTC).
- Depending on the event, it also carries:
  - `magazine`: `id`, `title`, `issn`, `frequency`;
  - `issue`: `key`, `coverDate`, `issueNumber`, `volumeNumber`, `special`;
  - `release`: `title`, `indexer`, `size`, `protocol`, `downloadClient`, `downloadId`;
  - `file`: `path` relative to the library, `format`, `size`;
  - `reason`;
  - `health`: `name`, `level`, `message`, `fix`.

An example `Grab`:

```json
{
  "eventType": "Grab",
  "instanceName": "PeriodiCool",
  "applicationUrl": "https://mags.example",
  "date": "2026-10-23T18:04:22+00:00",
  "magazine": {"id": 3, "title": "Linux Magazine", "issn": "1471-5678", "frequency": "monthly"},
  "issue": {"key": "n311", "coverDate": "2026-10-01", "issueNumber": 311, "volumeNumber": null, "special": false},
  "release": {"title": "Linux Magazine USA - Issue 311, October 2026", "indexer": "NZBgeek", "size": 52428800,
              "protocol": "usenet", "downloadClient": "SABnzbd", "downloadId": "SABnzbd_nzo_abc123"}
}
```

`python -m periodicool notify test ID` sends a `Test` event from the command line.

## Custom scripts

Settings, Connect, Add connection, Custom Script: PeriodiCool runs a program of yours on the same events, like Sonarr's Custom Script connection. Use it when you need the imported file itself, for example to fix the title inside a PDF.

**Setup**

1. Put the script in a folder PeriodiCool can see, such as `/config/scripts`.
2. Give it a first line that names its program (`#!/bin/sh`, `#!/usr/bin/env python3`), Unix line endings, and make it executable: `chmod +x`.
3. Add the connection, enter the script's full path as PeriodiCool sees it, pick the events, and press Test.

**How it runs**

- It runs as PeriodiCool's own user (`PUID`/`PGID`), so it can change or delete library files. PeriodiCool does not check what it does.
- It may not be inside the library, downloads or import folders, so a downloaded file can never be run.
- It gets no arguments. The details are environment variables, listed below. PeriodiCool's own keys and secrets are not among them.
- It runs after the change is saved, one script at a time, and never holds up a grab, an import or a webhook.
- Exit code 0 means it worked. Any other code shows as failed in the connection list, with the last line the script printed. The end of its output (8 KB) goes to the log.
- It is stopped at its time limit (300 seconds unless you change it), along with anything it started. PeriodiCool also stops it when it shuts down, and does not run it again.
- After an import, PeriodiCool updates the size it stores for the issue if the script changed the file.
- Test runs it with the event type `Test` and no magazine, issue or file, for at most 30 seconds. Let your script exit with 0 for `Test`.

**Variables**

Names are lowercase. A value that is missing or does not apply is empty.

| Variable | What |
| - | - |
| `periodicool_eventtype` | The same values as the webhook's `eventType`; an import is `Download` |
| `periodicool_instancename`, `periodicool_applicationurl` | As in the webhook |
| `periodicool_magazine_id`, `_title`, `_issn`, `_frequency` | The magazine |
| `periodicool_issue_key`, `_date`, `_number`, `_volume`, `_special` | The issue. The date is the cover date, `YYYY-MM-DD`; special is `True` or `False` |
| `periodicool_issuefile_path` | Full path of the imported file |
| `periodicool_issuefile_relativepath`, `_format`, `_size` | Path inside the library, format, size in bytes |
| `periodicool_issuefile_hardlinked` | `True` when the file shares its data with another one, usually a torrent that is still seeding |
| `periodicool_release_title`, `_indexer`, `_size`, `_protocol` | The release |
| `periodicool_download_client`, `periodicool_download_id` | Where it was downloaded |
| `periodicool_reason` | Why a download or import failed, or waits for review |
| `periodicool_health_issue_name`, `_level`, `_message` | The health check |

Release names come from the indexers, so treat them as untrusted: always quote them in a shell script (`"$periodicool_release_title"`) and never pass them to `eval`.

**Changing the file: write a new one, then swap it in**

An imported torrent is usually a hard link: the library file and the file being seeded are the same data on disk. Editing it in place breaks the seed. Write a new file next to it and rename it over the old one, which leaves the seeding copy as it was:

```sh
#!/bin/sh
set -eu
[ "$periodicool_eventtype" = "Download" ] || exit 0

file="$periodicool_issuefile_path"
your-tool --input "$file" --output "$file.new"
mv "$file.new" "$file"
echo "Changed $periodicool_magazine_title $periodicool_issue_date"
```

Keep the file's name and place, since PeriodiCool looks for it there. The Docker image has `sh` and Python 3 (with pypdf, which PeriodiCool uses itself; its version can change between releases). For anything else, install it in an image of your own.
