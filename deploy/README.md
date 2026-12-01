# Running the monitor on a schedule (GitHub Actions)

This folder turns the tool into a service that runs by itself every day, with nobody watching.

## The picture

```
 PUBLIC repo: python-data-extraction            PRIVATE repo: monitor-ops (you create it)
 the tool, your portfolio                       what belongs to your CLIENTS
 +-----------------------------+                +-----------------------------------------+
 | src/  tests/  deploy/       |   fetched at   | clients/*.yaml        (their sites)     |
 |                             | -------------> | .github/workflows/monitor.yml           |
 | (nothing about any client)  |   a pinned     | .github/workflows/watchdog.yml          |
 +-----------------------------+   version      | branch "state": notebooks + runs.jsonl  |
                                                 | Secrets: webhook URLs                   |
                                                 +-----------------------------------------+
```

**Why two repos?** The tool is public, so employers can read it. Client names, their products' prices and their
webhook URLs must never be public. The notebooks contain every item and price you have ever scraped for a client.

**Why a "state" branch?** A scheduled run starts on a brand-new machine that remembers nothing. Without memory,
every run is "the first run" and a price drop is never noticed. The notebooks and the run log are saved to a branch
called `state` at the end of each run and restored at the start of the next. That branch always holds **one**
commit (each save replaces it), so the repository does not grow every day.

## What runs, and what watches the watcher

| Piece | When | Job |
|---|---|---|
| `monitor.yml` | daily, 04:23 UTC (07:23 Nairobi) | restore memory, run every client, save memory |
| `watchdog.yml` | every 6 hours | read the run log; message YOU if a client has not been checked for 36 hours |
| `--ping-env HEALTHCHECK_URL` | after every finished run | tell a service **outside GitHub**; it alarms when the pings stop |
| the red job | when any client needs attention | GitHub emails you as well |

GitHub's own documentation says scheduled runs "can be delayed during periods of high loads" and that "some queued
jobs may be dropped", and that in a **public** repository scheduled workflows are automatically disabled after 60 days
without repository activity. A watchdog hosted on the same platform shares those weaknesses, so the outside ping is
the one alarm that still works if GitHub itself stops running your jobs.

## One-time setup

1. **Create a PRIVATE repository**, for example `monitor-ops`. Clone it.
2. **Copy files into it**
   - `deploy/ops-repo/.gitignore` -> `.gitignore`
   - `deploy/github-actions/monitor.yml` -> `.github/workflows/monitor.yml`
   - `deploy/github-actions/watchdog.yml` -> `.github/workflows/watchdog.yml`
   - `deploy/ops-repo/clients/_template.yaml` -> `clients/<client-name>.yaml` (one file per client)
3. **In each client config**: keep the notebook under `state/` (for example `database: state/acme.db`) and put
   exports under `out/`. The tool **refuses** a site whose notebook is anywhere else, because it would be forgotten
   after every run.
4. **Check the configs on your own computer** before pushing:
   ```bash
   python -m src validate clients/ --state-dir state
   ```
5. **Add secrets** (repository Settings > Secrets and variables > Actions > Secrets):

   | Secret | Content |
   |---|---|
   | `CLIENT_ENV` | one line per client webhook: `ACME_WEBHOOK=https://hooks.slack.com/services/...` (the names must match each config's `alerts.url_env`) |
   | `OPS_WEBHOOK` | the webhook of YOUR OWN private channel |
   | `HEALTHCHECK_URL` | the ping URL from an outside dead-man's-switch service (create a check that expects one ping per day, with a few hours of grace) |

   Test the `CLIENT_ENV` block on your own computer without exporting anything:
   ```bash
   export CLIENT_ENV="$(cat my-secret-block.txt)"
   python -m src ci-env --from-env CLIENT_ENV --configs clients/ --check-only
   ```
   It lists variable **names** only, and refuses names that no config uses (a typo would otherwise do nothing).
6. **Pin the tool version** (Settings > Secrets and variables > Actions > **Variables**): create `TOOL_REF` with a
   commit hash or tag of the tool that you have tested. Without it the workflows fetch `main`, which means a future
   change to the tool takes effect on your clients' monitoring without you deciding so.
7. **First run**: Actions > monitor > Run workflow. Expect a silent baseline, a new `state` branch, and a
   `state-backup` artifact. Run it a second time to see "no changes".
8. If the save step fails with a permission error, check Settings > Actions > General > Workflow permissions.

## When something goes wrong

| Symptom | Meaning | Do |
|---|---|---|
| Job red, `run-all` exit code 8 | at least one client needs attention | read the summary in the log; your on-call channel has the list |
| `restore` step fails | cannot reach the `state` branch | the run stops on purpose; **nothing is saved**; re-run later |
| "the push was REFUSED" | something else changed `state` during the run | nothing was overwritten; re-run |
| "Do NOT save this state" | a notebook failed its integrity check | the good notebook is still on the branch; investigate, then re-run |
| watchdog says STALE | a client was not checked for 36 hours | open Actions: is the monitor disabled, failing or queued? |
| outside service says the pings stopped | the robot is not running at all | GitHub may have disabled or dropped the schedule: open Actions and re-enable it |

**Rolling back** a bad save: download the `state-backup` artifact (kept 14 days) from an earlier run, then push its
contents to the `state` branch.

## Cost

GitHub's billing page says the Free plan includes $12 of compute per month for private repositories, which at the
Linux 2-core rate of $0.006 a minute is about 2,000 minutes (the minutes figure is my arithmetic, not a number from
the page). One daily run takes roughly 3 to 6 minutes (an estimate: installing the browser dominates), so a daily
schedule for a handful of clients uses a few hundred minutes a month. Look at your own usage after the first week.

## Limits

- Runs are **one after another**, and one job has a 45-minute limit for the whole fleet. For dozens of clients, split
  them into several workflows (each with its own state folder and concurrency group).
- Export files are kept only as a 7-day artifact. Getting them to the client automatically is the next step.
- The artifacts and the `state` branch contain client data. Keep the ops repository private.