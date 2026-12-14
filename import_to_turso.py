"""One-time import of a local SQLite file into Turso. Safe to re-run: existing rows are skipped.

    set TURSO_DATABASE_URL=libsql://your-db.turso.io
    set TURSO_AUTH_TOKEN=...
    py import_to_turso.py [path\to\arcade.db]
"""
import os
import sqlite3
import sys

if not (os.environ.get("TURSO_DATABASE_URL") and os.environ.get("TURSO_AUTH_TOKEN")):
    sys.exit("Set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN first.")

import app  # creates the tables in Turso on import

src = sqlite3.connect(sys.argv[1] if len(sys.argv) > 1 else "arcade.db")
dst = app.Turso()
TABLES = ["members", "entries", "votes", "meta", "ideas", "idea_votes"]  # parents before children

for t in TABLES:
    cols = [r[1] for r in src.execute(f"pragma table_info({t})")]
    if not cols:
        continue
    rows = src.execute(f"select {','.join(cols)} from {t}").fetchall()
    sql = f"insert or ignore into {t}({','.join(cols)}) values({','.join('?' * len(cols))})"
    for i in range(0, len(rows), 5):  # small batches: rows can carry images
        dst.batch([(sql, r) for r in rows[i:i + 5]])
    print(f"{t}: {len(rows)} row(s) sent")

print("Done.")