"""
Pretend the world changed, so you can watch the robot notice.

Usage:  python scripts/simulate_day2.py data/books-demo-client.db

It edits the robot's NOTEBOOK (its memory), not the website. It rewrites the first book's remembered price to
something higher and the second book's remembered stock to "Out of stock". On the next run the live site still
shows the real values, so the robot sees "the price dropped" and "it is back in stock", exactly what a real
price drop and restock would look like. Only use this on a practice notebook.
"""
import json
import sqlite3
import sys


def main(path: str) -> int:
    db = sqlite3.connect(path)
    rows = db.execute("SELECT item_key, data FROM items WHERE status = 'active' ORDER BY item_key").fetchall()
    if len(rows) < 2:
        print("The notebook has fewer than 2 items. Run Day 1 first.")
        return 1
    (key1, raw1), (key2, raw2) = rows[0], rows[1]
    first, second = json.loads(raw1), json.loads(raw2)
    new_price = round(first["price_value"] * 1.25, 2)
    symbol = "".join(ch for ch in first["price"] if not (ch.isdigit() or ch in ".,")).strip()
    first.update(price=f"{symbol}{new_price}", price_value=new_price)
    second.update(availability="Out of stock")
    for key, data in ((key1, first), (key2, second)):
        db.execute("UPDATE items SET data = ? WHERE item_key = ?", (json.dumps(data, sort_keys=True), key))
    db.commit()
    db.close()
    print(f"Edited the notebook: '{first['name']}' now remembered at {first['price']}, "
          f"'{second['name']}' remembered as Out of stock.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))