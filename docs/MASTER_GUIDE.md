# Master guide: how everything in this project works

Written for a smart junior engineer taking over the system (that includes you, in six months). Plain words first,
technical names second. For the sales story read `CASE_STUDY.md`; for hands-on testing read `CLIENT_PLAYBOOK.md`;
for the cloud setup read `../deploy/README.md`.

## 1. The big picture

The product is a **watcher**. A client names some web pages. Every day the robot looks at them, compares what it
sees with what it remembered yesterday, and tells the client only what changed. It also watches itself, so a
broken robot is never mistaken for a quiet day.

```
YAML config -> Browser -> Cleaner -> Notebook -> Change detection -> Files -> Alerts -> Fleet operations
 (the order)   (reads)   (tidies)   (SQLite)    (what's different)   (Excel)  (Slack)   (many clients, daily)
```

In everyday words:

1. **YAML config.** A small text file describing one site: where it is, which parts of the page are the items, and
   what to do with the results. A new client is a new file, never new code.
2. **Browser (Playwright).** A real, invisible Chrome opens the page, waits for it to finish loading (so pages
   built with JavaScript work), copies out the text of each item, then clicks "next" until the pages run out.
3. **Cleaner.** Removes stray spaces, turns "£51.77" into the number 51.77, and drops duplicates.
4. **Notebook (SQLite).** One small database file per client. It remembers every item and its history.
5. **Change detection.** Compares today's items with the notebook: **new**, **changed**, **removed**, **returned**.
6. **Export.** Writes files the client can open: CSV, JSON, and an Excel workbook with one tab per kind of change.
7. **Alerts.** Sends one short message to Slack, Discord or any webhook, only when something is worth saying.
8. **Fleet operations.** Runs many clients in one go, keeps a diary of every run, and raises alarms when the robot
   itself fails or stops running. On GitHub Actions this happens every day with nobody watching.

## 2. File by file

### `src/` (the program)

| File | What it does, what goes in, what comes out |
|---|---|
| `__init__.py` | Marks `src` as a Python package. Empty on purpose. |
| `__main__.py` | Makes `python -m src ...` work. In: your command words. Out: it hands them to `cli.py`. |
| `cli.py` | The front door. Reads the command (`run`, `run-all`, `status`, ...), the flags, and calls the right module. Out: printed text and an **exit code** (a number that tells a script what happened). |
| `main.py` | One site, one run, in the right order: load config, scrape, clean, compare, export, alert. In: a config path. Out: an exit code 0 to 7. |
| `config.py` | Reads the YAML and checks every setting (Pydantic). A misspelt key or a webhook URL pasted into the file is an **error**, so mistakes show up before any scraping. Out: a checked settings object. |
| `extractor.py` | Drives the browser. Opens pages, waits, reads each item with the selectors, follows "next", retries when a page fails. Out: a list of raw items and a report of pages that worked or failed. |
| `browser.py` | Starts Chromium and blocks things we do not need (images, fonts, media) to save time and bandwidth. |
| `retry.py` | "Try again, waiting a bit longer each time, with a little randomness." Used for flaky pages. |
| `cleaner.py` | In: raw items. Out: tidy items, with `price_value` as a real number and duplicates removed. |
| `tracking.py` | Decides what makes an item "the same item" tomorrow (the `key_fields`, for example the name). |
| `changes.py` | Pure maths, no database, no network. In: yesterday's items and today's. Out: the lists new / changed / removed / returned, with price changes as a percentage. |
| `store.py` | The notebook. A SQLite file with runs, items and an event log. Every run is saved in one all-or-nothing transaction, so a crash cannot leave half a run. |
| `monitor.py` | One tracked run. Asks `changes.py` what differs, applies the **suspicious-drop guard**, and writes the result to the notebook. Out: a report and a flag "suspicious or not". |
| `exporters.py` | Writes CSV and JSON. Makes spreadsheet formulas harmless. Writes through a temporary file so a crash never leaves a half-written file. |
| `xlsx_export.py` | Builds the Excel workbook: Summary, Items, New, Changed, Removed, Returned tabs. |
| `alerts.py` | Decides whether a message is worth sending and what it says (pure text logic, sends nothing). Biggest price drop first, long lists capped. |
| `notifier.py` | Actually sends. Checks the URL is safe, times out, retries temporary errors, never prints the URL, can sign messages, and saves failed messages in an `outbox/` to resend next run. |
| `heartbeat.py` | Builds the calm "still monitoring" message after a quiet week, only if the latest run was clean. |
| `runlog.py` | The run diary (`runs.jsonl`, one line per site per run) and the health states HEALTHY / FAILING / STALE / NEVER RUN / INVALID. |
| `oncall.py` | Messages to **you** (not the client) when a site needs attention, plus the outside "I am alive" ping. |
| `fleet.py` | Many sites: finds config files, checks them together (for example two clients sharing one notebook), runs them one after another, catches a crash in one so the rest still run, prints one summary. |
| `ci.py` | Helpers for scheduled runs: hands secrets to the job safely (masked in logs) and checks saved notebooks before they are stored. |
| `demo.py` | The 60-second tour: a pretend shop on your own computer and five pretend days, with a self-check that the story went as scripted. |
| `healer.py` | Survives site changes. Tries a list of fallback selectors for a field, reads the page's embedded structured data (JSON-LD) when the selectors find nothing, and recognises "verify you are human" or "access denied" pages. A page like that is recorded as failed, so removals are held back instead of announced. |
| `actions_and_xhr.py` | Page steps before reading (scroll, click, wait) and background-data capture: many shops load their products from a JSON call after the page opens, and this reads that call directly. |
| `fast_http.py` | The no-browser engine for `mode: http_fast`: plain HTTP requests, several pages at once, politely spaced, with retries. Same records and the same run report as the browser engine. |
| `web_ui.py` | The public web demo (SentinelPulse): a small FastAPI server with a dashboard, a hard 2-page cap, per-visitor rate limits, protection against requests aimed at internal addresses, and downloads as xlsx, csv and json. |

### `deploy/` (the scheduled cloud service)

| File | What it does |
|---|---|
| `README.md` | The setup guide: private repo, secrets, pinning the tool version, first run, what to do when something breaks. |
| `github-actions/monitor.yml` | The daily job (04:23 UTC). Order: restore memory, load secrets, check configs, run every client, check the notebooks, save memory, turn the job red if any client needs attention. Runs one at a time so two runs can never overwrite each other. |
| `github-actions/watchdog.yml` | Every 6 hours, read-only. Reads the diary and messages you if any client has not been checked for 36 hours. |
| `github-actions/scripts/state_pull.sh` | Start of a run: fetches the `state` branch (notebooks and diary) onto the fresh machine. On the very first run there is nothing yet, which is fine. |
| `github-actions/scripts/state_push.sh` | End of a run: saves the notebooks back as a single commit, with a lease so it refuses to overwrite a change made by someone else. Refuses if the folder is not its own checkout. |
| `ops-repo/.gitignore` | Goes into your **private** ops repo. Keeps per-run folders and `.env` out of git. |
| `ops-repo/clients/_template.yaml` | The starting config for a new client in the ops repo, with the notebook already under `state/`. |

Why a machine in the cloud needs `state_pull` and `state_push`: every GitHub run starts on a brand-new computer
that remembers nothing. Without the saved notebook every day would look like "day one" and no price drop would
ever be noticed.

## 3. Every command

Run as `python -m src COMMAND`. (The old `python -m src.main --config ...` still works.)

| Command | Use it when | In plain words |
|---|---|---|
| `demo` | Showing someone the tool, or checking your install | Runs five pretend days on a local shop. Needs no internet and no secrets. `--force` re-runs it. |
| `validate PATH` | Right after writing or editing a config | Checks the file without scraping or sending. Also warns if a webhook variable is not set. |
| `run --config FILE` | One site, by hand | The full run for a single site. Flags: `--no-alerts`, `--show-alert` (preview, sends nothing), `--no-track`, `--output`. |
| `run-all FOLDER` | The daily job, or all clients at once | Runs every config in the folder and prints one summary. |
| `status PATH` | "Is everything running on time?" | Reads the diary. Exits 8 if any site is failing, stale or never ran. |
| `history CONFIG` | "What did the robot see over time?" | One line per run: items, what happened. |
| `test-alert CONFIG` | Setting up a client's channel | Sends a test message through the real webhook (`--heartbeat` for the weekly sample). |
| `ci-env` | Inside the cloud job | Turns one secret block into masked variables, and refuses names no config uses (a typo would otherwise silently do nothing). |
| `state-check DIR` | Before saving state in the cloud job | Checks every saved notebook is healthy. Exit 5 means "do not save this". |
| `save-session CONFIG` | A client gave you an account on their own portal | Opens a visible browser; you log in yourself (including any second step) and press Enter. The login is saved in `sessions/` (never committed) and reused by later runs. |

### Exit codes of one run (0 to 7)

| Code | Real-life meaning | What you do |
|---|---|---|
| 0 | All good: every page read, nothing suspicious, everything delivered | Nothing. |
| 1 | The config is wrong, or the webhook variable is missing or unsafe | Run `validate`; fix the file or `export` the variable. |
| 2 | A page failed and the config says to abort | Look at the site: down, blocked or changed. |
| 3 | Partial: some pages failed; what was read is saved | Check which pages; often a temporary problem. |
| 4 | Suspicious: most items vanished at once (removals held back), or a **first** run found nothing | The site probably changed or the selectors are wrong. Look at the page before trusting anything. |
| 5 | The notebook could not be used | Do not overwrite it. Restore from the `state-backup` artifact. |
| 6 | Export files could not be written (the JSON scrape is still saved) | Check the folder and disk space. |
| 7 | An alert could not be delivered (it is kept and re-sent next run) | Check the webhook; it resends by itself. |

If several apply: 3 beats 4 beats 6 beats 7, and 5 returns at once. For many sites: **8** means at least one site
needs attention, **9** is shown for one site whose run crashed unexpectedly (a bug; the others still ran and the
overall code is 8), and **130** means you pressed Ctrl-C.

## 4. How the safety guards protect you and your client

**Suspicious-drop guard (`max_removed_percent`).** Imagine the shop redesigns its pages overnight. The robot finds
nothing. A naive tool announces "all 12 products removed!" and tomorrow "all 12 are back!". This one counts: if more
than `max_removed_percent` (default 50) of the remembered items vanish in one run, it **holds the removals back**,
flags the run (exit 4), tells the client the check could not be trusted, messages you, and leaves yesterday's
files alone. Exactly 50% is still believed; 51% is held. A page that failed to load never counts as "removed".
An empty **first** run is also a failure, because otherwise a wrong selector would report "OK" forever.

**Formula-injection escaping.** Scraped text is untrusted. A product named `=HYPERLINK("http://evil",...)` could
run as a formula when the client opens the Excel or CSV file. The tool stores such text as plain text (a leading
apostrophe in CSV, text cells in Excel), so nothing can execute. The same idea applies to chat: `@everyone` and
`<!channel>` are neutralised so a product name can never ping a whole channel, and Discord messages forbid mentions.

**Secret masking.** A webhook URL is a password. It never lives in the YAML (the config loader rejects a URL; it
only holds the *name* of an environment variable), never goes on a command line, and is never printed or logged.
In the cloud, `ci-env` hands secrets to the job in a way GitHub hides in logs. Failed alerts in the outbox keep
the message, not the URL.

**The alarms that watch the robot** (so silence is never mistaken for peace):

1. **On-call message.** When a site needs attention you get a private message (`--ops-webhook-env`). A good day sends nothing.
2. **Watchdog.** A second workflow reads the diary every 6 hours and messages you if a client has not been
   checked for 36 hours.
3. **Outside ping (a dead-man's switch, for example Healthchecks.io).** After every finished run the robot pings
   a service **outside GitHub**. If the pings stop, that service alarms you. This is the only alarm that still
   works if GitHub itself stops running your schedule, which GitHub's own documentation says can happen.

There is a fourth, free one: the job turns **red** when any client needs attention, so GitHub emails you too.

## 5. When something goes wrong: a short map

| You see | Likely cause | First move |
|---|---|---|
| Exit 4 on day 1 | Selectors match nothing | Open the page in DevTools, re-check `item_selector`. |
| Exit 4 later | Site redesign | Look at the page, update selectors, re-run. |
| Exit 7 | Webhook down or revoked | `test-alert`; make a new webhook if needed. |
| `status` says STALE | The robot has not run | Open GitHub Actions: disabled, failing or queued? |
| "the push was REFUSED" | `state` changed during the run | Nothing was overwritten; re-run. |
| `ModuleNotFoundError` or install fails | Wrong Python | Use Python 3.12. |

Every claim in this guide matches the code at the time of writing; `tests/test_docs.py` keeps the command list,
exit codes and links in step, so if you change one of those, a test tells you which document to update.