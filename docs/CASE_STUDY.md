# Case study: a monitoring robot that knows when not to trust itself

**The service:** watch a client's web pages every day and tell them what changed, in a message they can act on.
**The hard part:** not the scraping. It is making a robot that fails *loudly* instead of *quietly*.

> This is a portfolio build. The shop in the demo is a pretend shop that runs on your own computer, and every
> result below comes from that demo and from the test suite, not from a paying client. The scenario is a
> composite of a common request: "tell me when a competitor changes a price."

## 1. The problem

A small online shop owner wants to know the day a competitor drops a price or runs out of stock. They have tried
a script. It worked for three weeks, then the competitor redesigned the page and it kept running and reporting
nothing. Nobody noticed for a month.

That is the real problem. Anyone can write a script that scrapes a page. The expensive failures are the ones that
look like good news:

| What goes wrong | What the owner sees | What actually happened |
|---|---|---|
| The page is redesigned and no selector matches | "No changes" (or "everything was removed!") | The robot is blind |
| The data loads with JavaScript | Empty results | The script reads the page too early |
| The robot's machine is switched off | Silence | The robot is dead, and silence looks like peace |
| One alert fails to send | A price drop is never heard of | The change was already recorded, so it is never reported again |
| A product is named `<!channel>` | Everyone in the channel gets pinged | Scraped text was trusted |

## 2. Diagnosis: what a reliable monitor needs

I split the work into five questions, and each one became a piece of the tool.

1. **Can it read the page?** A real browser (Playwright), waits for content, pagination, retries with backoff.
2. **Does it remember?** A SQLite notebook, so it can say *new*, *changed*, *removed* or *back*, with the price
   change as a percentage.
3. **Can it tell "the site changed" from "I am broken"?** A guard that refuses to believe that most of the
   catalogue vanished at once.
4. **Does the right person hear the right thing?** Clients get news. The operator gets problems. Nobody gets
   noise on a quiet day.
5. **Who watches the robot?** A run diary, a health check, an outside "is it alive" ping.

## 3. The decisions, and what each one prevents

| Decision | What it prevents | How it is proven |
|---|---|---|
| **Baseline first.** The first run only remembers. | 500 "new product" alerts on day one. | Test: first run sends nothing unless you ask for a "monitoring started" message. |
| **Suspicious-drop guard.** If most items vanish at once, hold the removals back and flag the run. | Announcing "all 12 products removed" after a redesign, then "all 12 are back" the next day. | Demo day 3 and day 4. Tests for the exact limit (50% allowed, 51% held back). |
| **An empty first run is a failure (exit 4).** | A wrong selector reporting "OK" forever, because an empty notebook means every run is a "first run". | Found with a real config that matched nothing. Nine tests. |
| **A suspicious run never overwrites the client's files.** | Yesterday's full Excel list replaced by an empty one. | Test: the export file is byte-for-byte unchanged after a bad run. |
| **Failed alerts go to an outbox and are re-sent.** | A price drop lost because the webhook was down for an hour. | Integration test with a webhook that fails and later recovers. |
| **The webhook URL is a secret that never touches a YAML file, a command line or a log.** | A leaked Slack or Discord link. | The config loader rejects a URL. Tests check the URL never appears in any output. |
| **Scraped text is escaped.** | `@everyone` pings, `=HYPERLINK(...)` formulas in Excel. | Tests with hostile product names, in a real browser. |
| **A "still monitoring" message after a quiet week, only when the run was clean.** | The client wondering whether the robot is dead. | Demo day 11. Tests for the clock rules. |
| **A run diary and `status`.** | Not knowing when each site last ran. | HEALTHY / FAILING / STALE states, tested. |
| **Scheduled runs on GitHub Actions, with the notebook saved to a private `state` branch.** | A fresh cloud machine forgetting everything and treating every day as day one. | A test that runs three "machines" in a row against a real git remote, plus a control that proves the check fails without the restore step. |
| **An outside ping.** | GitHub itself dropping the schedule, which no watchdog hosted on GitHub could report. | Documented, and the ping is sent after every finished run. |

## 4. The demo

`python -m src demo` runs five pretend days on a local shop with the real tool and a real browser.

| Day | What happens | What the robot does |
|---|---|---|
| 1 | Nothing yet | Memorises 12 products, tells the client "monitoring started" |
| 2 | Kettle -20%, grinder -8%, scale sold out, one added, one dropped | One message, biggest price drop first, plus the Excel/CSV/JSON files |
| 3 | The shop renames every part of its page | Finds nothing, **holds the removals back**, tells the client the check could not be trusted, messages the operator, keeps yesterday's files |
| 4 | The shop is fixed | Nobody is messaged. No flood of "everything is back" |
| 11 | A quiet week | One calm "still monitoring" message |

It takes about ten seconds and needs no internet and no secrets.

## 5. What testing my own work found

The most useful part of the project was distrusting it. Real examples:

- **An empty first run passed as healthy.** A config pasted with a broken selector produced
  `OK, first run: 0 items remembered` and exit code 0. It would have said so forever. Now it exits 4.
- **A bad run overwrote good files.** On a redesign day the export step replaced the full item list with an empty
  one. Now it is skipped and says so.
- **The notebook ignored the pretend calendar.** The "still monitoring" message counted checks from the wrong
  dates. The notebook now uses the same clock as everything else.
- **A save script could have rewritten the wrong repository's history** if the state folder was a plain folder.
  It now refuses unless the folder is its own git checkout.
- **A test that could not fail.** Breaking the integrity check on purpose was *not* caught the first time, so
  the test was rewritten until it was.

Safety rules were checked by *mutation*: break the rule on purpose, run the tests, and confirm one fails. A rule
no test can see is not a rule.

## 6. Result (what is verifiable today)

- Over 700 fast offline tests and 20 browser tests (one needs the internet). The exact counts come from
  `pytest --collect-only -q`.
- The scheduled-run scripts are tested against a real local git remote, with each "machine" a fresh clone.
- The workflows pass `actionlint` and the scripts pass `shellcheck`.
- The demo runs end to end in about ten seconds and checks itself: if the story does not go as scripted, it says
  so and exits with an error.

## 7. Limits and honest next steps

- **No live client yet.** Everything above is tested against a local pretend shop, not a real site over months.
- GitHub can delay or drop scheduled runs. The outside ping is the answer, and it needs the owner to create the
  ping service account.
- It does not log in, solve CAPTCHAs or get around protections, and it is for sites you are allowed to monitor.
- The run diary and artifacts grow over time. Dozens of sites need several workflows.
- Next: a first real client on a short trial, and reporting what the first month of real data teaches.

## 8. Try it

```bash
pip install -r requirements.txt
playwright install chromium
python -m src demo
less demo-output/README.md
```