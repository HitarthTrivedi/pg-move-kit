# pg-move-kit

Copy a PostgreSQL database to a new one, and **prove both are the same** before you switch.

One Python file, nothing to install with pip. We wrote it to move our own live database from Sydney to Singapore. Works with Supabase, Render, AWS RDS, Neon or your own server.

## What it does
- **Only reads your old database.** It refuses to copy onto a new one that already has tables.
- **Compares everything:** every row, counter, index, link, rule and right. The answer is `THE SAME`, or what differs.
- **Keeps a backup file** of every copy.
- **Parallel option for big databases:** `JOBS=4` copies tables side by side and cuts big ones into id ranges. All workers see the same moment of the old database.

## You need
Python 3.9+, and `pg_dump`, `pg_restore` and `psql` no older than your databases. If they are not on your PATH: `export PG_BIN=/folder/with/them`.

## Use
Paste each address after its `read` line. Nothing shows, and it stays out of your shell history.

```bash
read -rs OLD_DB; export OLD_DB
read -rs NEW_DB; export NEW_DB
python3 pg_move.py look
python3 pg_move.py copy
python3 pg_move.py compare
```

| Command | What it does |
|---|---|
| `look` | versions, tables and row counts, and what would not be copied |
| `who` | who is connected to each database |
| `backup` / `backup-new` | save the old / new one to a file |
| `copy` | copy everything as one step: all or nothing |
| `JOBS=4 ... copy` | the parallel copy. If it fails half way it says so: run `empty-new` and start again |
| `compare` | prove both are the same |
| `empty-new` | throw away a practice copy. Asks first, and refuses while something is connected |

## A calm switch
1. **Practise** while users keep working: `copy`, `compare`, then try your app on the copy.
2. `backup`, restore that file somewhere once, and save the old address.
3. **Stop your app.** `who`, `empty-new`, `copy`, `compare`.
4. Only on `THE SAME`: change the address in your app and start it.
5. Keep the old database untouched for a couple of weeks.

## Limits
- Your app must be **stopped** during the final copy. This is an offline migration, not zero downtime.
- Only the `public` schema. Not Supabase logins, stored files or cron jobs; `look` tells you if there are any.
- Leaving Supabase, access rules (policies) are left out, because they call Supabase's own functions. Those tables stay locked to everyone but their owner.
- Extensions other than `uuid-ossp` and `pgcrypto` must be created in the new database first.
- `JOBS` needs a direct or session connection, and helps most over a network with big tables. On one laptop, 2.3 million rows went from 6 to 5 seconds. Not tested on very large databases.
- Materialized views are not compared, and `JOBS` refuses them.
- Backup files hold your users' data, and are not encrypted. Keep them private.

## Test
`bash test.sh` runs it on made-up data on your own computer (needs `initdb` and `postgres`). Tested with PostgreSQL 16 and 18 on macOS.

MIT licence. No warranty: practise first.
