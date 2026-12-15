# Scheduler wrappers (archive)

The shell wrappers the schedulers actually invoke, kept here so they are
reviewable, diffable and recoverable. Ingestion is driven by these, not by
`src/cli.py` alone: the wrappers own locking, PATH, timeouts, retry and the
liveness stamps the health check reads.

## This is an archive, not a deploy source

**Pulling the repository changes nothing that runs.** The live copies are
`~/.local/bin/*.sh` on each host, and that is what the units and LaunchAgents
execute. A change is made here, reviewed and merged like any other, and then
installed on the host that runs it. On the producer `scripts/deploy.sh`, which the
hourly pull runs, installs each systemd wrapper whose installed copy differs (`cmp`);
a wrapper with no installed copy yet, and every launchd one, is installed by hand:

```bash
# on the producer, after pulling a change to a systemd wrapper
install -m 755 scripts/wrappers/systemd/sb-outlook-sync.sh ~/.local/bin/
# on the Mac, after pulling a change to a launchd wrapper
install -m 755 scripts/wrappers/launchd/sb-db-pull.sh ~/.local/bin/
```

Until it is installed the host runs the old copy, and the nightly health check
lists each archived wrapper of its own host's flavour (launchd on a Mac, systemd
elsewhere) whose installed copy differs, under WRAPPER DRIFT.
Verify the installed copy under its real scheduler (below). A fix made on a host
in an emergency goes the other way: copy it back here and commit it, so the
archive never trails what runs. `docs/DEPLOY.md`, section 12, has the rest of an
upgrade.

## Layout

| Directory | Host | Scheduler | Count |
| --- | --- | --- | --- |
| `systemd/` | the producer (a Linux VPS) | `systemctl --user` timers, plus one long-running service | 15 |
| `launchd/` | a Mac that holds a replica | LaunchAgents, and one Claude Code hook | 4, plus one plist template |

What each one runs, and when on the reference deployment (Europe/Athens; the unit
files are host configuration and not in this repository, and `docs/DEPLOY.md`
section 6 shows the same schedule from the pipeline's side):

| Wrapper | Started by | When | What it runs |
| --- | --- | --- | --- |
| `systemd/sb-outlook-sync.sh` | `sb-outlook-sync` | :10 at 01 and 07 to 22 | `sb-auth-watch.sh`, the Inbox, Archive and Sent Items exports, `inbox_reconcile`, `sync` (which loads Claude Code conversations every hour), `sweep-files --policy` |
| `systemd/sb-teams-sync.sh` | `sb-teams-sync` | :30 at 01 and 07 to 22 | `teams-sync` |
| `systemd/sb-whatsapp-sync.sh` | `sb-whatsapp-sync` | :55 at 01 and 07 to 22 | `whatsapp-sync`, after the Mac's :50 push |
| `systemd/sb-calendar-sync.sh` | `sb-calendar-sync` | :48 at 07 to 22 | `calendar-sync` |
| `systemd/sb-news-sync.sh` | `sb-news-sync` | :50 at even hours | `news-sync`, then `sync --lock-wait 600` to load what it staged |
| `systemd/sb-conversation-sync.sh` | `sb-conversation-sync` | 08:45, 14:45, 20:45 | `export-conversations --days 7`, `extract-conversations`, `ingest-session-notes` |
| `systemd/sb-daily-sync.sh` | `sb-daily-sync` | 07:05 | `scripts/backup_db.py`, `sync`, `src.store.action_lifecycle`, and the mail plugin's style-sync when installed |
| `systemd/sb-noon-catchup.sh` | `sb-noon-catchup` | 13:17 | `sync --lock-wait 600` |
| `systemd/sb-attachment-pass.sh` | `sb-attachments` | 02:00 | the nightly attachment pass: registration, Phase 1, Phase 2, images, SharePoint, the orphan reaper, the file sweep, `mail-reconcile --since 7d` |
| `systemd/sb-auth-watch.sh` | `sb-auth-watch`, and `sb-outlook-sync.sh` before each run | every 4 hours | checks the Outlook and Teams sessions, renews them, and sets or clears the re-auth sentinels |
| `systemd/sb-health-check.sh` | `sb-health-check` | 23:50 | `scripts/health_check.py --fix --email-if-issues`, then the `sb-brain-freshness` ping (`docs/DEPLOY.md`, section 7) |
| `systemd/sb-topic-pages.sh` | `sb-topic-pages` | 03:30 | `topic-pages`: the pages of the live topics with new evidence (`docs/DEPLOY.md`, section 6) |
| `systemd/sb-pages.sh` | `sb-pages` (installed on the reference producer on 2026-11-04) | 04:10 | `pages`: the synthesis of the compiled pages marked dirty, at most `BRAIN_PAGES_LLM_CALLS` (40) calls (`docs/DEPLOY.md`, section 6) |
| `systemd/sb-backfill.sh` | `sb-backfill` (temporary: it disables its own timer when done) | 04:45 | one batch of `maint topic-registry` and one of `maint vectors-backfill`, each after its dry run (`docs/DEPLOY.md`, section 6) |
| `systemd/sb-mcp.sh` | `sb-mcp` | always on | `python -m src.mcp_server --http` with `BRAIN_ROLE=replica` (`docs/DEPLOY.md`, section 9) |
| `launchd/sb-db-pull.sh` | a LaunchAgent | :45 every hour | the replica pull, and the copy of the encrypted backup archives (`docs/DEPLOY.md`, section 5) |
| `launchd/wait-for-vps.sh` | `sb-db-pull.sh` | before each pull | waits up to 180 s for the producer to answer ssh |
| `launchd/sync-whatsapp-to-vps.sh` | the LaunchAgent template beside it, `com.plessas.whatsapp-sync-vps.plist` | :50 every hour | the WhatsApp snapshot push (`docs/DEPLOY.md`, section 5) |
| `launchd/push-meeting-transcripts-to-vps.sh` | the LaunchAgent template beside it, `com.plessas.meeting-transcript-push-vps.plist` | hourly | `brain meetings-fetch` (Teams meeting transcripts, through the M365 CLI session), then the records to the producer's meeting transcript inbox, which `sb-attachment-pass` ingests nightly (`docs/DEPLOY.md`, section 5) |
| `launchd/push-documents-to-vps.sh` | the LaunchAgent template beside it, `com.plessas.document-push-vps.plist` | every 6 hours | the files changed in the National OneDrive tree, to the producer's document inbox, which `sb-attachment-pass` ingests nightly (`docs/DEPLOY.md`, section 5) |
| `launchd/sync-transcripts-to-vps.sh` | the SessionEnd hook `scripts/hooks/session-end-push.sh` | when a session ends | that session's transcript, to the producer (`docs/DEPLOY.md`, section 5) |

The Mac also runs the weekly restore drill, Sundays at 10:15 in the LaunchAgent
`docs/RESTORE.md` gives; it calls `scripts/backup_db.py --drill` directly, with no
wrapper.

**Environment.** Each systemd unit's `ExecStart` is a host-local shim,
`~/scripts/run-sb-*.sh`, which sets `PATH`, sources the Vertex environment file and
execs the wrapper archived here. The shims hold absolute home paths and recipient
addresses, so they stay host-local, which is the right place for machine-specific
configuration and credentials. `sb-daily-sync.sh`, `sb-health-check.sh` and
`sb-auth-watch.sh` also source `~/.config/healthchecks-ping.env` for `HC_PING_URL`.

**Old headers.** Several systemd wrappers still open with the name of the launchd
job they were before the producer moved to Linux ("launchd surface for ..."), and
several source `~/.zprofile` when it exists. All of `systemd/` runs under systemd on
the producer, where that file may be absent and is then skipped.

The Mac's other `sb-*` wrappers correspond to jobs retired to the VPS and are
deliberately not archived, because committing retired duplicates would only make
it harder to tell which copy matters.

**Do not expect a `*.disabled-migrated-to-vps` plist to mark a retired job.** An
earlier version of this file said the retired plists carry that suffix; zero such
files exist on either Mac today. The renames were lost when the LaunchAgents
directory was re-laid on 2026-08-28, which is exactly why
`scripts/health_check.py::_is_migrated` stopped treating the marker as its only
evidence and added a second, timestamped one (a freshly received replica). Treat
the marker as a convention that may or may not be present, never as the test.

## What the three sync wrappers ask of `src.cli sync`

`sb-outlook-sync.sh` (hourly), `sb-noon-catchup.sh` (noon) and `sb-daily-sync.sh`
(morning) each run the whole sync, Claude Code conversations included, and
`sb-conversation-sync.sh` exports and extracts conversations three times a day
besides. `sync --skip-conversations` (conversations left out) and
`sync --full-dedup` (the people dedup over the whole table, which `sync` already
takes once a day) are for a hand run: no wrapper passes either.

## Two families, not one

`systemd/` and `launchd/` are independent lineages, and no name appears in both.
Until 2026-10-21 `systemd/` also held an old copy of `sb-db-pull.sh` that no unit
ran (the producer runs no pull); it was removed, and with it the one filename the
two families shared. Some differences between the families are legitimate (macOS
and Linux differ on `launchctl`/`systemctl`, `stat`, `date`), so do not expect a
script of one to run on the other's host.

## A skip on a re-auth sentinel is red

A systemd wrapper that leaves work undone because a session is dead
(`~/.second-brain/needs_reauth`, `needs_gcloud_reauth`, `needs_teams_reauth`) exits
69 (EX_UNAVAILABLE), never 0, and still runs whatever does not need that session:
the morning backup, the calendar's facts, the Teams pull, the attachment stages that
read files on disk. Each unit with `Restart=on-failure` lists 69 in
`RestartPreventExitStatus=`, because sb-auth-watch, not a restart, clears the
sentinel. A skip that is not missing work stays 0: another run holding the lock, an
opt-out, a pilot that is off. `docs/DEPLOY.md` section 6 has the drop-ins.

`needs_reauth` means outlook-cli is signed out. It does not stop `sb-outlook-sync.sh`
when that run reads mail through the Graph CLI (`SB_MAIL_BACKEND=auto` or `graph`) and
the Graph CLI answers `status`: the run goes on without its outlook-cli fallback and
says so in its log. The jobs that still read through outlook-cli keep the skip.

## Comparing attachment downloads on the two mail backends

`SB_ATTACH_SHADOW=1` repeats a message's attachment download on the backend that did not
serve it: outlook-cli when the Graph CLI did (`SB_MAIL_BACKEND=auto` or `graph`), the Graph
CLI otherwise, which needs `GRAPH_CLI_PATH`. The repeat goes to a temporary directory that is
deleted; names, sizes and sha256 are compared, and one line per message goes to
`data/attachment_backend_events.jsonl` (ids, counts, sizes and hashes; file names hashed). It
is off by default. A process compares at most `SB_ATTACH_SHADOW_MAX` messages (default 5),
each within the timeout of the real call (60 s in the hourly sync), and none after a timeout or
a lost login. A failed or slow repeat never fails the download. A call outlook-cli served
because the Graph CLI failed is not compared.

To turn it on for the hourly mail sync, add a drop-in and reload:

```ini
# ~/.config/systemd/user/sb-outlook-sync.service.d/attach-shadow.conf
[Service]
Environment=SB_ATTACH_SHADOW=1
```

```bash
systemctl --user daemon-reload
./brain attachment-backend-report --since <date>
```

The report counts the messages really compared, identical and differing, and apart from them
the ones where the other backend could not run (signed out or not installed): a window of those
proves nothing. The kinds of difference are `missing_on_graph`,
`extra_on_graph`, `size`, `hash`, and `name`, the same bytes under another name. One `name`
difference is known: when attachments of a message share a name, outlook-cli numbers the copies
from `(1)` and the Graph CLI (2.8.1) from `(2)`. To turn it off, delete the drop-in and reload.

### Attachment lists (`SB_GRAPH_ATTACH_LIST`)

Values `1` and `0`, default `0`: `get-mail --body none`, the list of a message's attachments,
goes to outlook-cli whatever `SB_MAIL_BACKEND` says. Leave it off until the two lists have been
compared: the download shadow does not compare them. With `1` the Graph CLI answers, and labels
every attachment a file, because its listing (2.8.1) has no attachment type and no link for a
cloud attachment. A message with a row that has no content type still goes to outlook-cli. That
was seen for embedded messages; what a cloud link looks like there is unknown.

## Calendar shadow (`SB_CAL_BACKEND`)

`calendar-sync` reads the calendar through outlook-cli. With `SB_CAL_BACKEND=shadow` it
also asks the Graph CLI for the same window and events, compares the rows both would
store, and writes one line per event to `data/calendar_backend_events.jsonl` (ids, field
names and hashes, no content). The store gets outlook-cli's answer only, and a Graph
failure never fails the run.

| Variable | Meaning |
| --- | --- |
| `SB_CAL_BACKEND` | `outlook-cli` (default) or `shadow`. `graph` and `auto` do not exist yet: they log a warning and run as `outlook-cli` |
| `GRAPH_CLI_PATH` | Absolute path of the Graph CLI |
| `SB_CAL_SHADOW_BUDGET_SEC` | Most seconds the shadow may add to one run (default 120) |

Not enabled anywhere by this repo. To enable it on the VPS, add a drop-in
`~/.config/systemd/user/sb-calendar-sync.service.d/calendar-backend.conf`, then run
`systemctl --user daemon-reload`. To go back, delete the file and reload.

```ini
[Service]
Environment=SB_CAL_BACKEND=shadow
Environment=GRAPH_CLI_PATH=<absolute path>
```

Read it with `./brain calendar-backend-report --since <enable time>`. The gate is 14 days
with 0 mismatches. A field is compared only when both answers carry it, and the report
counts the others as not comparable. Graph CLI 2.8.1 does not send the owner's response
status, the created and modified times, or the change key. The sync skips unchanged events
by their change key, so going live also needs that field.

## The Teams backend switch

`SB_TEAMS_BACKEND` says who answers the Teams sync. `teams-cli`, the default, is
teams-cli alone. `shadow` is the same, and the run then reads a sample of the same teams,
chats and channels through the Graph CLI and logs how the two compare
(`src/export/teams_shadow.py`). `auto` and `graph` are not built: they, like any
misspelling, mean `teams-cli`.

The shadow writes nothing to `brain.db`. It starts after the sync's last stage, uses at
most 35 s, skips a run that is already late, and no failure of it reaches the sync's exit
code. To switch it on, add a drop-in of `sb-teams-sync.service`
(`~/.config/systemd/user/sb-teams-sync.service.d/teams-backend.conf`), then
`systemctl --user daemon-reload`:

```ini
[Service]
Environment=SB_TEAMS_BACKEND=shadow GRAPH_CLI_PATH=<absolute path of the Graph CLI>
```

Delete the drop-in to switch it off. One hourly run in three compares
(`SB_TEAMS_SHADOW_EVERY`, 1 for every run), with the messages of at most 12 chats and
channels (`SB_TEAMS_SHADOW_UNITS`). Each run reads the Graph CLI's own
`timezone` setting and converts its times, so that setting can be any zone.

```bash
./brain teams-backend-report --since 2026-12-15
```

The gate to the next stage is 14 days without a mismatch. The report lists apart, as
known differences, what the Graph CLI cannot give, such as the content of a call record or
a sender's name it leaves blank beside the right id (`sender_name_blank_on_graph`); the next
stage needs a decision on each. Quoted and forwarded text, the names and addresses of
files, and the times of edits (to the minute) and deletes are compared, which needs Graph CLI
2.12.0: an older one shows them as mismatches. The events file,
`data/teams_backend_events.jsonl`, holds ids, counts, field names and hashes, no text and no
name.

A channel is compared on the 20 threads teams-cli gives, against 50 of the Graph CLI's,
whose order is not quite the same. A thread that is not among the 50 is a mismatch.

Not compared: `raw_json` (its shape differs by design) and reactions. MRI resolution and the
directory lookup have their own shadow, `SB_DIR_SHADOW` below.

## SharePoint shadow (`SB_SP_SHADOW`)

`process-sharepoint` reads SharePoint through sharepoint-cli: `get` for a file and `page` for
an intranet page. With `SB_SP_SHADOW=1`, each read sharepoint-cli has just done is read again
through the Graph CLI (`GRAPH_CLI_PATH`), and the two are compared
(`src/export/sharepoint_shadow.py`). A file: `files info` for its name and `files download`
into a temporary directory that is deleted, compared on name, size and sha256 (`name`, `size`,
`hash`). A page: `sites pages read --format html`, compared as the store keeps it: title,
lower-cased decoded path, and the text `html_to_text` makes of it (`title`, `path`, `text`).
sharepoint-cli's answer is what is stored, and a read it failed is not repeated.

It is off by default and writes nothing to `brain.db`. A process compares at most
`SB_SP_SHADOW_MAX` reads (default 5), each Graph call within 30 s, and none after a timeout, a
lost login or a missing Graph CLI. The time it takes counts against the pass's
`--deadline-s`, so at most a few links a night move to the next run. One line per read goes to
`data/sharepoint_backend_events.jsonl`: verb, outcome, kinds of difference, sizes and short
hashes; links, names, titles and text are hashed.

To turn it on for the nightly attachment pass, add a drop-in and reload:

```ini
# ~/.config/systemd/user/sb-attachments.service.d/sharepoint-shadow.conf
[Service]
Environment=SB_SP_SHADOW=1 GRAPH_CLI_PATH=<absolute path of the Graph CLI>
```

```bash
systemctl --user daemon-reload
./brain sharepoint-backend-report --since <date>
```

The `sharepoint_index` tool's refetch reads through the same fetcher, but in the MCP server's
process, which this drop-in does not reach: it is not compared. Delete the drop-in to switch it
off.

## Directory shadow (`SB_DIR_SHADOW`)

Two reads ask the organisation's directory through teams-cli: `lookup-users`, which
`directory-sync` stores in `directory_entries`, and `resolve-mri`, which the Teams sync's step 4
uses to map a sender's MRI to an address and a name. With `SB_DIR_SHADOW=1` a sample of each is
asked again through the Graph CLI's `org users` (by address, and by the MRI's object id) and
compared field by field as the store holds them (`src/export/directory_shadow.py`): status,
object id, name, title, department, office, company, account enabled, and the manager's address
and name; for an MRI, status, address and name. Graph CLI 2.12.0 does not give the manager's
job title, so a title teams-cli gives is counted apart, as the known difference
`manager_title_absent_on_graph`; the next stage needs a decision on it.

It is off by default and writes nothing to `brain.db`. One Graph call per lookup chunk and one
per Teams run, each within 20 s; a process compares at most `SB_DIR_SHADOW_MAX` addresses
(default 20) and `SB_DIR_SHADOW_MRI_MAX` resolutions (default 5), and none after a timeout, a
lost login or a missing Graph CLI. Answers teams-cli failed are not asked again. One line per
entry goes to `data/directory_backend_events.jsonl`, the entry named by a short hash: no
address and no name.

Both reads run in `sb-teams-sync`, so one drop-in covers them:

```ini
# ~/.config/systemd/user/sb-teams-sync.service.d/directory-shadow.conf
[Service]
Environment=SB_DIR_SHADOW=1 GRAPH_CLI_PATH=<absolute path of the Graph CLI>
```

```bash
systemctl --user daemon-reload
./brain directory-backend-report --since <date>
```

Delete the drop-in to switch it off.

## Verifying a change

CI parses every script with the interpreter named in its shebang, and fails on a
missing or unrecognised one. That catches syntax breakage; it cannot catch
behaviour. After installing a change, exercise the real scheduler path:

```bash
launchctl kickstart -k "gui/$(id -u)/<label>"   # macOS
systemctl --user start <unit>                   # VPS
```

Running the script yourself is the test that lies. A launchd job inherits none of
your terminal's environment or its TCC grants, so a wrapper can pass by hand and
fail on every scheduled run, which is exactly how a document push failed 56
consecutive times over 8 days while every manual check looked fine.
