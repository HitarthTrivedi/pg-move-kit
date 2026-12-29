"""pg_move: copy a PostgreSQL database to a new, empty one, and prove both are the same.

    export OLD_DB='postgresql://...'      the one in use. This script only ever READS it
    export NEW_DB='postgresql://...'      the new one

    python3 pg_move.py look               what is in both, and what a copy would miss
    python3 pg_move.py who                who is connected to each, and how long ago they last asked something
    python3 pg_move.py backup             save the old one to a file, nothing else
    python3 pg_move.py backup-new         save the new one to a file; needs only NEW_DB
    python3 pg_move.py copy               copy (NEW_DB must be empty). Keeps the dump as a backup file
    JOBS=4 python3 pg_move.py copy        the same with 4 workers, for big databases: tables side by side, big tables cut into id ranges
    python3 pg_move.py compare            every row, counter, index and right: "THE SAME", or what differs
    python3 pg_move.py empty-new          throw away a practice copy in NEW_DB (asks first, refuses while it is in use)

Works with Supabase, Render, AWS RDS, Neon or your own server. Only the "public" schema is copied.
Needs Python 3.9+, and pg_dump, pg_restore and psql no older than your databases (PG_BIN=/folder to choose them).
Stop your app before the final copy. The dump holds your users' data: keep it private. Practise first. No warranty (MIT licence).
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, unquote, urlsplit

BIN = os.environ.get("PG_BIN", "")
JOBS = int(os.environ.get("JOBS") or 1)
BIG = 100_000                       # rows from which a table is cut into id ranges


def place(which: str) -> dict:
    """The address as settings, so the password is never on a command line others can list."""
    u = urlsplit(os.environ.get(which, "").strip().replace("postgresql+psycopg", "postgresql"))
    if not u.hostname:
        sys.exit(f"{which} is not set.")
    if u.port == 6543:
        sys.exit(f"{which} is the transaction pooler (6543). Use the Session pooler (5432).")
    ssl = parse_qs(u.query).get("sslmode", ["prefer" if u.hostname in ("127.0.0.1", "localhost") else "require"])[0]
    return {"PGHOST": u.hostname, "PGPORT": str(u.port or 5432), "PGUSER": unquote(u.username or ""), "PGPASSWORD": unquote(u.password or ""),
            "PGDATABASE": u.path.strip("/") or "postgres", "PGSSLMODE": ssl, "PGCONNECT_TIMEOUT": "20"}


BACKUP_NEW = sys.argv[1:] == ["backup-new"]
OLD, NEW = place("NEW_DB" if BACKUP_NEW else "OLD_DB"), place("NEW_DB")
if not BACKUP_NEW and all(OLD[k] == NEW[k] for k in ("PGHOST", "PGPORT", "PGUSER", "PGDATABASE")):
    sys.exit("OLD_DB and NEW_DB are the same database.")


def run(where: dict, tool: str, *args, text: str | None = None) -> str:
    done = subprocess.run([os.path.join(BIN, tool), *args], input=text, capture_output=True, encoding="utf-8", env={**os.environ, "PGCLIENTENCODING": "UTF8", **where})
    if done.returncode:
        sys.exit(f"{tool} failed:\n{done.stderr[-1500:]}")
    return done.stdout


def ask(where: dict, sql: str):
    """One question, in a transaction that cannot write."""
    out = run(where, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", text=f"begin transaction isolation level repeatable read read only;\nset local timezone = 'UTC';\nset local search_path = '';\n"
              f"select coalesce(json_agg(q), '[]') from ({sql}) q;\ncommit;\n")
    return json.loads(out)


def tables(where) -> list:
    return [r["t"] for r in ask(where, "select tablename t from pg_catalog.pg_tables where schemaname = 'public' order by 1")]


def rows(where) -> dict:
    """Of every table: how many rows, and one fingerprint of everything in them."""
    names = tables(where)
    if not names:
        return {}
    each = " union all ".join("select '{}' t, count(*) n, md5(coalesce(string_agg(md5(x::text), '' order by md5(x::text)), '')) mark from public.\"{}\" x".format(n.replace("'", "''"), n.replace('"', '""')) for n in names)
    return {r["t"]: (r["n"], r["mark"]) for r in ask(where, each)}


SHAPE = {
    "columns": "select table_name || '.' || column_name k, concat_ws(' ', data_type, character_maximum_length, is_nullable, column_default) v from information_schema.columns where table_schema = 'public'",
    "indexes": "select indexname k, indexdef v from pg_catalog.pg_indexes where schemaname = 'public'",
    "links and checks": "select conrelid::regclass || '.' || conname k, pg_catalog.pg_get_constraintdef(oid) v from pg_catalog.pg_constraint where connamespace = 'public'::regnamespace and contype <> 'n'",  # 18 lists "not null" here too; it is compared under columns
    "counters": "select sequencename k, last_value v from pg_catalog.pg_sequences where schemaname = 'public'",
    "row security": "select relname k, relrowsecurity::text || relforcerowsecurity::text v from pg_catalog.pg_class where relnamespace = 'public'::regnamespace and relkind = 'r'",
    "access rules": "select tablename || '.' || policyname k, concat_ws(' ', cmd, roles, qual, with_check) v from pg_catalog.pg_policies where schemaname = 'public'",
    "who may use tables": """select c.relname || ' ' || coalesce(r.rolname, 'everyone') || ' ' || a.privilege_type k, 'yes' v from pg_catalog.pg_class c,
        lateral pg_catalog.aclexplode(c.relacl) a left join pg_catalog.pg_roles r on r.oid = a.grantee where c.relnamespace = 'public'::regnamespace and a.grantee <> c.relowner""",
    "functions": "select p.oid::regprocedure::text k, md5(p.prosrc) v from pg_catalog.pg_proc p where p.pronamespace = 'public'::regnamespace and not exists (select 1 from pg_catalog.pg_depend d where d.objid = p.oid and d.deptype = 'e')",
    "triggers": "select tgrelid::regclass || '.' || tgname k, pg_catalog.pg_get_triggerdef(t.oid) v from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid = tgrelid where not tgisinternal and c.relnamespace = 'public'::regnamespace",
    "views": "select viewname k, md5(definition) v from pg_catalog.pg_views where schemaname = 'public'",
}


def version(where) -> int:
    return ask(where, "select current_setting('server_version_num')::int / 10000 v")[0]["v"]


def plain(where) -> bool:
    """An ordinary PostgreSQL, without Supabase's web users. Rights and rules for those users mean nothing there."""
    return len(ask(where, "select rolname from pg_catalog.pg_roles where rolname in ('anon', 'authenticated', 'service_role')")) < 3


def supabase(where) -> bool:
    return bool(ask(where, "select 1 x from pg_catalog.pg_namespace where nspname = 'auth'"))


def look() -> None:
    for name, where in (("OLD", OLD), ("NEW", NEW)):
        found = rows(where)
        print(f"\n{name}: PostgreSQL {version(where)}, {len(found)} tables, {sum(n for n, _ in found.values())} rows")
        for t, (n, _m) in sorted(found.items()):
            print(f"  {n:>8}  {t}")
        print("  Extensions:", ", ".join(r["extname"] for r in ask(where, "select extname from pg_catalog.pg_extension order by 1")))
        for schema, table, what in (("auth", "users", "login users"), ("storage", "objects", "stored files"), ("cron", "job", "timed jobs"), ("vault", "secrets", "vault secrets")):
            if ask(where, f"select pg_catalog.to_regclass('{schema}.{table}')::text t")[0]["t"] and (n := ask(where, f"select count(*) n from {schema}.{table}")[0]["n"]):
                print(f"  NOT COPIED by this script: {n} {what}")
        known = "'public','auth','storage','realtime','vault','extensions','graphql','graphql_public','pgbouncer','supabase_migrations','supabase_functions','information_schema','cron','net','pgsodium','_realtime','_analytics'"
        other = ask(where, f"select nspname from pg_catalog.pg_namespace where nspname not in ({known}) and nspname !~ '^pg_'")
        if other:
            print("  NOT COPIED, other schemas:", ", ".join(r["nspname"] for r in other))


def backup() -> str:
    tool, server = int(re.search(r"(\d+)", run(OLD, "pg_dump", "--version")).group(1)), version(OLD)
    if tool < server:
        sys.exit(f"pg_dump is version {tool}, the old database is {server}. Install PostgreSQL {server} and set PG_BIN.")
    handle, dump = tempfile.mkstemp(".dump", time.strftime("pg-backup-%Y%m%d-%H%M%S-"), os.getcwd())  # readable by this user only
    os.close(handle)
    run(OLD, "pg_dump", "-Fc", "--schema=public", "--no-owner", "-f", dump)
    print(f"Backup saved: {dump} ({os.path.getsize(dump) // 1024} KB)")
    return dump


def pieces() -> list:
    """(table, columns, condition) for every table; a big one with a whole-number key is cut into id ranges, open at both ends."""
    out = []
    for t in ask(OLD, """select pg_catalog.format('public.%I', c.relname) name,
            (select string_agg(pg_catalog.format('%I', attname), ', ' order by attnum) from pg_catalog.pg_attribute
             where attrelid = c.oid and attnum > 0 and not attisdropped and attgenerated = '') cols,
            (select pg_catalog.format('%I', a.attname) from pg_catalog.pg_index i join pg_catalog.pg_attribute a on a.attrelid = c.oid and a.attnum = i.indkey[0]
             where i.indrelid = c.oid and i.indisprimary and i.indnkeyatts = 1 and a.atttypid in (20, 21, 23)) key
            from pg_catalog.pg_class c where c.relnamespace = 'public'::regnamespace and c.relkind = 'r' order by pg_catalog.pg_relation_size(c.oid) desc"""):
        if not t["cols"]:
            continue
        cuts = []
        if t["key"]:
            seen = ask(OLD, f"select count(*) n, min({t['key']}) low, max({t['key']}) high from {t['name']}")[0]
            if seen["n"] >= BIG:
                cuts = sorted({seen["low"] + (seen["high"] - seen["low"]) * n // (JOBS * 2) for n in range(1, JOBS * 2)})
        edges = [None, *cuts, None]
        for a, b in zip(edges, edges[1:]):
            limits = ([] if a is None else [f"{t['key']} >= {a}"]) + ([] if b is None else [f"{t['key']} < {b}"])
            out.append((t["name"], t["cols"], " where " + " and ".join(limits) if limits else ""))
    return out


def side_by_side(options: list, dump: str) -> None:
    """Empty tables, then the rows with several workers that all see the same moment, then indexes and links, then counters."""
    psql, base = os.path.join(BIN, "psql"), {**os.environ, "PGCLIENTENCODING": "UTF8"}
    same = ["-Xq", "-v", "ON_ERROR_STOP=1", "-c", "set datestyle = iso; set intervalstyle = postgres; set search_path = ''; set row_security = off"]
    holder = subprocess.Popen([psql, "-XqAt"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", env={**base, **OLD})
    try:
        holder.stdin.write("begin transaction isolation level repeatable read read only;\nselect pg_catalog.pg_export_snapshot();\n")
        holder.stdin.flush()
        moment = holder.stdout.readline().strip()
        if not moment:
            raise RuntimeError("Could not freeze a moment of the old database. Copy without JOBS.")
        run(NEW, "pg_restore", "--section=pre-data", *options, dump)

        def one(piece) -> None:
            name, cols, where = piece
            with tempfile.TemporaryFile() as said:      # a file, because a full pipe nobody reads would stop the worker
                out = subprocess.Popen([psql, *same, "-c", "begin transaction isolation level repeatable read read only", "-c", f"set transaction snapshot '{moment}'",
                                        "-c", f"copy (select {cols} from only {name}{where}) to stdout"], stdout=subprocess.PIPE, stderr=said, env={**base, **OLD})
                into = subprocess.run([psql, *same, "-c", f"copy {name} ({cols}) from stdin"], stdin=out.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env={**base, **NEW})
                out.stdout.close()
                if out.wait() or into.returncode:
                    said.seek(0)
                    raise RuntimeError(f"{name}: {(said.read() + into.stderr).decode(errors='replace')[-600:]}")

        with ThreadPoolExecutor(JOBS) as pool:
            list(pool.map(one, pieces()))
        run(NEW, "pg_restore", "--section=post-data", f"--jobs={JOBS}", *options, dump)
        counters = ask(OLD, "select pg_catalog.format('%I.%I', schemaname, sequencename) name, last_value v from pg_catalog.pg_sequences where schemaname = 'public' and last_value is not null")
        run(NEW, "psql", "-Xq", "-o", os.devnull, "-v", "ON_ERROR_STOP=1", text="".join("select pg_catalog.setval('{}', {});\n".format(c["name"].replace("'", "''"), c["v"]) for c in counters))
    except (RuntimeError, SystemExit) as e:
        sys.exit(f"{e}\nThe copy is half done and must not be used. Run: python3 pg_move.py empty-new")
    finally:
        holder.stdin.close()
        holder.wait()


def copy() -> None:
    if tables(NEW):
        sys.exit("NEW_DB is not empty. Nothing was changed. For a second practice: python3 pg_move.py empty-new")
    if version(NEW) < version(OLD):
        sys.exit("The new database is an older PostgreSQL than the old one.")
    began = time.time()
    if JOBS > 1 and ask(OLD, "select 1 x from pg_catalog.pg_matviews where schemaname = 'public'"):
        sys.exit("This database has materialized views, which JOBS does not fill. Copy without JOBS.")
    dump = backup()
    # the new project has its own "public", and only Supabase itself may set its defaults
    keep = [line for line in run(NEW, "pg_restore", "-l", dump).splitlines() if not re.search(r" (SCHEMA - public|DEFAULT ACL|COMMENT - SCHEMA public|ACL - SCHEMA public)\b", line)]
    if leaving_supabase() and plain(NEW):
        # an app that lived on Supabase may name these users in its migrations, so they must exist, even if nobody can log in as them
        subprocess.run([os.path.join(BIN, "psql"), "-Xq"], capture_output=True, encoding="utf-8", env={**os.environ, **NEW},
                       input="create role anon nologin;\ncreate role authenticated nologin;\ncreate role service_role nologin;\n")
    if leaving_supabase():
        # Supabase keeps these helpers in a schema of its own, and a table's default value may call them there
        subprocess.run([os.path.join(BIN, "psql"), "-Xq"], capture_output=True, encoding="utf-8", env={**os.environ, **NEW},
                       input='create schema if not exists extensions;\ncreate extension if not exists "uuid-ossp" schema extensions;\ncreate extension if not exists pgcrypto schema extensions;\n')
        # its access rules call Supabase's login functions. Without a rule a locked table is closed to everyone but the server, its owner
        keep = [line for line in keep if not re.search(r"^\d+; \d+ \d+ POLICY ", line)]
    bare = leaving_supabase() and plain(NEW)
    if bare:
        print("WARNING: this login may not create users, so anon, authenticated and service_role are missing in the new database.\n"
              "The copy works, but a migration that names them (\"revoke ... from anon\") would fail.")
        keep = [line for line in keep if not re.search(r"^\d+; \d+ \d+ ACL ", line)]
    # Supabase gives its public web keys rights on every new table; the old rights come with the copy instead
    run(NEW, "psql", "-Xq", "-v", "ON_ERROR_STOP=1", text="""do $$ declare r text; begin
        foreach r in array array['anon', 'authenticated', 'service_role'] loop if exists (select 1 from pg_roles where rolname = r) then
          execute format('alter default privileges in schema public revoke all on tables from %I', r);
          execute format('alter default privileges in schema public revoke all on sequences from %I', r);
          execute format('alter default privileges in schema public revoke all on functions from %I', r);
        end if; end loop; end $$;""")
    with tempfile.NamedTemporaryFile("w", suffix=".list", delete=False) as f:
        f.write("\n".join(keep))
    options = ["--no-owner", "--exit-on-error", *(["--no-acl"] if bare else []), "-L", f.name, "-d", NEW["PGDATABASE"]]
    try:
        if JOBS > 1:
            side_by_side(options, dump)
        else:
            run(NEW, "pg_restore", "--single-transaction", *options, dump)
    finally:
        os.remove(f.name)
    print(f"Copied in {time.time() - began:.0f} seconds.\nNow run: python3 pg_move.py compare")


def compare() -> bool:
    bad = 0
    a, b = rows(OLD), rows(NEW)
    for t in sorted(set(a) | set(b)):
        if a.get(t) != b.get(t):
            bad += 1
            print(f"  DIFFERENT  {t}: old {a.get(t, ('no table',))[0]} rows, new {b.get(t, ('no table',))[0]} rows")
    skip = () if not leaving_supabase() else ("access rules",) + (("who may use tables",) if plain(NEW) else ())
    for what, sql in SHAPE.items():
        if what in skip:
            continue
        x, y = ({r["k"]: r["v"] for r in ask(w, sql)} for w in (OLD, NEW))
        for k in sorted(set(x) | set(y)):
            if x.get(k) != y.get(k) or (k in x) != (k in y):
                bad += 1
                print(f"  DIFFERENT  {what}: {k}")
    total = sum(n for n, _ in a.values())
    print(f"\n{bad} differences. Do not switch." if bad or not a else f"\nTHE SAME: {len(a)} tables, {total} rows, every value and counter" + (", rule and right." if not skip else ". Left out, because they call Supabase's own login functions: " + ", ".join(skip) + "."))
    return not bad and bool(a)


def leaving_supabase() -> bool:
    return supabase(OLD) and not supabase(NEW)


def users_of(where) -> dict:
    return ask(where, """select count(*) n, coalesce(min(extract(epoch from now() - greatest(state_change, query_start)))::int, -1) ago from pg_catalog.pg_stat_activity
        where usename = current_user and pid <> pg_catalog.pg_backend_pid() and backend_type = 'client backend'""")[0]


def who() -> None:
    for name, where in (("OLD", OLD), ("NEW", NEW)):
        u = users_of(where)
        print(f"{name}: " + (f"{u['n']} connected, last used {u['ago']} seconds ago" if u["n"] else "nobody is connected"))


def not_in_use() -> None:
    """The server keeps its connections open, so a database customers are on is never emptied or tested on."""
    if users_of(NEW)["n"]:
        sys.exit("STOP: something is connected to the new database, perhaps the live server. Nothing was changed.")


def empty_new() -> None:
    not_in_use()
    n = sum(x for x, _ in rows(NEW).values())
    if input(f"This deletes all {n} rows in NEW_DB ({NEW['PGHOST']}, {NEW['PGUSER']}). The old one is not touched. Type  empty the new one : ").strip() != "empty the new one":
        sys.exit("Nothing was changed.")
    run(NEW, "psql", "-Xq", "-v", "ON_ERROR_STOP=1", text="set client_min_messages = warning;\ndo $$ declare r record; begin for r in select tablename from pg_tables where schemaname = 'public' loop "
        "execute format('drop table if exists public.%I cascade', r.tablename); end loop; "
        "for r in select p.oid::regprocedure::text f from pg_proc p where pronamespace = 'public'::regnamespace and prokind <> 'a' and not exists (select 1 from pg_depend d where d.objid = p.oid and d.deptype = 'e') "
        "loop execute 'drop routine if exists ' || r.f || ' cascade'; end loop; "
        "for r in select typname from pg_type where typnamespace = 'public'::regnamespace and typtype in ('e', 'd') loop execute format('drop type if exists public.%I cascade', r.typname); end loop; end $$;")
    print("Emptied." if not tables(NEW) else "Something is left.")


if __name__ == "__main__":
    job = {"look": look, "backup": backup, "backup-new": backup, "copy": copy, "compare": compare, "who": who, "empty-new": empty_new}.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if not job:
        sys.exit(__doc__)
    sys.exit(1 if job() is False else 0)
