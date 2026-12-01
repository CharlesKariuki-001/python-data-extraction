# Client onboarding and live testing playbook

How to take a client's website from "here is the link" to "the robot is watching it", using
`https://books.toscrape.com/` as the pretend client. That site is a public practice shop made for learning web
scraping. The same steps apply to a real client's site, with one extra first step: make sure you are allowed to
monitor it (see the checklist at the end).

Everything below was rehearsed end to end on a local copy of the site's page structure. The real site could not
be reached from the build environment, so **your first real run is the live confirmation**. If a selector comes
back empty, Step 1 shows how to fix it in minutes.

## Step 1: inspect the live website (5 minutes)

1. Open `https://books.toscrape.com/` in Chrome or Firefox.
2. Right-click the first book's title and choose **Inspect**. DevTools opens with that element highlighted.
3. Find the **item**: the smallest box that contains one whole book. Move up the tree until the highlight covers
   the book's picture, title and price together. Here it is `<article class="product_pod">`.
   - `item_selector: "article.product_pod"`
4. Inside it, find each field:
   - Title: `<h3><a ...>`, so `name: "h3 a"`. Note the site shortens long titles ("A Light in the ..."); the full
     title is in a `title` attribute that this tool does not read. That is fine for tracking, because the shortened
     text is still stable and unique enough, but it is why names end in "...".
   - Price: `<p class="price_color">£51.77</p>`, so `price: "p.price_color"`.
   - Stock: `<p class="instock availability">`, so `availability: "p.availability"`.
5. **Test a selector in the Console.** Press Esc (or open the Console tab) and type:
   ```js
   document.querySelectorAll("article.product_pod").length
   ```
   Expect 20 (books per page). Then `document.querySelectorAll("p.price_color").length` should also be 20.
   If a number is 0, your selector is wrong; if it is far more than the items, it is too loose.
6. Find the **next** link at the bottom: `<li class="next"><a href="catalogue/page-2.html">`, so
   `next_selector: "li.next a"`. On the last page it does not exist, which is how the robot knows to stop.
7. Decide the identity and the price:
   - `key_fields: [name]`: what makes a book "the same book" tomorrow.
   - `price_fields: [price]`: the field to compare as a number (the £ sign is ignored, only the digits count).

Good selectors are short and use meaningful class names. Avoid long chains like `div > div:nth-child(3) > span`:
they break at the first redesign.

## Step 2: write and validate the config

The file is already in the repo: `configs/live_client_simulation.yaml`. Read it once. Key choices:
- `max_pages: 3` reads 60 books, enough to test and kind to the site.
- `database: data/books-demo-client.db` is this client's notebook.
- The `alerts:` block names `BOOKS_ALERT_WEBHOOK`, the **name** of a variable. The URL itself is never in the file.

Check it **before** scraping anything:

```bash
python -m src validate configs/live_client_simulation.yaml
```

Expected: `OK  configs/live_client_simulation.yaml  (books-demo-client)`, plus a warning that the webhook variable
is not set. That warning is normal until you set one.

## Step 3: simulate three days

You do not need a real webhook for this. `--no-alerts` skips sending, and `--show-alert` prints what would be sent.

### Day 1: the baseline

```bash
python -m src run --config configs/live_client_simulation.yaml --no-alerts --output data/day1.json
```

Expected: pages 1 to 3 read, 60 records kept, and
`First run: remembered 60 item(s) as the starting point.` Exit code 0, and five files appear in `exports/`.

Look inside the notebook (the robot's memory):

```bash
python -c "import sqlite3; c=sqlite3.connect('data/books-demo-client.db'); print(c.execute('select count(*) from items').fetchone()); print(c.execute('select data from items limit 2').fetchall())"
```

You should see a count of 60 and two items with `name`, `price`, `price_value` and `availability`.

If the first run says **0 records** or exits 4: a selector matches nothing. Go back to Step 1 and test it in the
Console. (This is the safety net working: an empty first run is a failure, never a silent "OK".)

### Day 2: a price drop and a stock change

The real shop will not change its prices for you, so change the robot's **memory** instead. The helper script
raises the first book's remembered price by 25% and marks the second as out of stock. The live site still shows
the real values, so the robot sees a price drop and a restock.

```bash
python scripts/simulate_day2.py data/books-demo-client.db
```

Preview the alert without sending anything. The variable only has to exist; it is not contacted:

```bash
export BOOKS_ALERT_WEBHOOK='https://hooks.example.invalid/not-a-real-hook'
python -m src run --config configs/live_client_simulation.yaml --show-alert --output data/day2.json
```

Expected, near the bottom of the printed message:

```text
Changed (2)
• <first book>: price £64.71 → £51.77 (-20.0%)
• <second book>: availability Out of stock → In stock
```

(The book names and the exact numbers depend on which two items the script picks; the pattern is always the same: the remembered price was 25% higher, so the live price shows as a drop of 20%.)

Open `exports/books-demo-client.xlsx` in Excel or LibreOffice. The tabs are Summary, Items, New, **Changed**,
Removed, Returned. The **Changed** tab has two rows: one price row with the percentage, one availability row.

Important: `--show-alert` only previews the alert; the run itself **was recorded**. So running it again now gives
"no changes". That is correct: each change is reported once.

### Day 3: a quiet day, and the robot's diary

Use `run-all`, which is what the daily cloud job uses. It writes to the run diary that `status` reads:

```bash
python -m src run-all configs/ --no-alerts --log data/runs.jsonl
python -m src history configs/live_client_simulation.yaml
python -m src status configs/ --log data/runs.jsonl
```

Expected `history`, newest first:

```text
   run  started (UTC)     pages  items  what happened
     3  ...                   3     60  no changes
     2  ...                   3     60  2 changed
     1  ...                   3     60  first run: 60 item(s) remembered
```

Expected `status`: `HEALTHY  books-demo-client  last run ... no changes`, and `Result: every site is healthy.`
This is exactly how you check a paying client: `status` for "is it running?", `history` for "what did it see?".

### Day 4 (optional): see the safety net fire

Break a selector on purpose: change `item_selector` to `"article.nothing"` in a **copy** of the config
(`cp configs/live_client_simulation.yaml configs/broken.yaml`, edit the copy, and use the same database line).
Run it: the robot finds nothing, **holds back** "all 60 removed", exits 4, and leaves yesterday's Excel file alone.
Delete the copy afterwards, or your `run-all configs/` will try to run it.

### Send a real test message (optional)

Create a free Slack or Discord incoming webhook in a channel you own, then:

```bash
export BOOKS_ALERT_WEBHOOK='<paste your own webhook URL>'
python -m src test-alert configs/live_client_simulation.yaml
```

Never paste the real URL into a file, a chat or a commit.

## Cleaning up

```bash
rm -rf data/books-demo-client.db* data/day*.json data/runs.jsonl exports/books-demo-client*
```

## Before onboarding a real paying client

1. **Permission.** Is it the client's own site, or a public page whose terms allow monitoring? Read the terms.
   Do not monitor pages behind a login, and do not try to get around blocks or CAPTCHAs; if the site blocks you,
   stop and tell the client.
2. **Personal data.** Monitor products and prices, not people.
3. **Be gentle.** One run a day, and a small `max_pages` while testing.
4. **Run Step 1 to Step 3 on their site**, with their real selectors, before promising anything.
5. **Agree what "an alert" means** (only changes? also problems?), who receives it, and who fixes a broken
   selector after a redesign. That last one is the retainer.
6. Then set up the scheduled run with `../deploy/README.md`.