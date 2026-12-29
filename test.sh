#!/usr/bin/env bash
# pg_move.py on made-up data, on this computer only. Needs initdb and postgres on the PATH.   bash test.sh
H=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d); BIN=${PG_BIN:+$PG_BIN/}; PORT=55448
"${BIN}initdb" -D "$T/pg" -U postgres -A trust -E UTF8 --locale=C >/dev/null
LC_ALL=C "${BIN}postgres" -D "$T/pg" -p $PORT -h 127.0.0.1 -k "" 2>"$T/log" & PG=$!
trap 'kill -INT $PG; wait $PG 2>/dev/null; rm -rf "$T"' EXIT; sleep 3
B=postgresql://postgres@127.0.0.1:$PORT; q(){ "${BIN}psql" -XqAt -v ON_ERROR_STOP=1 "$B/$1"; }; m(){ python3 "$H/pg_move.py" "$@" 2>&1; }
bad=0; want(){ if grep -q "$2" <<<"$3"; then echo "ok   $1"; else echo "FAIL $1: $3"; bad=1; fi; }
echo "create database old; create database new;" | q postgres
q old <<'S'
create table people (id serial primary key, name text not null, info jsonb, at timestamptz default now());
create table orders (id bigserial primary key, person int references people, amount numeric(10,2) check (amount >= 0));
create table "Odd 'name""" (id uuid primary key default gen_random_uuid(), v text);
create index on orders (person); create view big as select * from orders where amount > 50;
create function twice(i int) returns int language sql as 'select i * 2';
insert into people (name, info) select 'नाम ' || i || E'\n''x''', jsonb_build_object('n', i) from generate_series(1, 500) i;
insert into orders (person, amount) select 1 + i % 500, i / 7.0 from generate_series(1, 5000) i;
insert into "Odd 'name""" (v) values ('a'), (null);
S
export OLD_DB=$B/old NEW_DB=$B/new; cd "$T"
echo "create role reader" | q postgres; echo "alter table people enable row level security; create policy only_a on people for select to reader using (id < 100); grant select on people to reader" | q old
want "an empty database is not the same" "Do not switch" "$(m compare)"
want "copy" "Copied in" "$(m copy)"
want "the copy is the same" "THE SAME: 3 tables, 5502 rows" "$(m compare)"
want "never copies over something" "not empty" "$(m copy)"
echo "update orders set amount = amount + 1 where id = 7; select nextval('people_id_seq'); drop index orders_person_idx" | q new >/dev/null
O=$(m compare); want "sees one changed value" "orders: old 5000 rows, new 5000" "$O"; want "sees a moved counter" "counters: people" "$O"; want "sees a lost index" "indexes: orders" "$O"
"${BIN}psql" -Xq "$NEW_DB" -c "select pg_sleep(4)" >/dev/null & S=$!; sleep 1
want "a database in use is not emptied" "STOP" "$(echo 'empty the new one' | m empty-new)"; wait $S
want "needs the exact words" "Nothing was changed" "$(echo yes | m empty-new)"
want "empties a practice copy" "Emptied" "$(echo 'empty the new one' | m empty-new)"
want "copies again" "Copied in" "$(m copy)"; want "the same again" "THE SAME" "$(m compare)"
# 4 workers: gaps and minus numbers in the ids, a computed column, a table without columns
echo "insert into orders (id, person, amount) select 5000 + i * 3, 1 + i % 500, 1 from generate_series(1, 150000) i; insert into orders (id, person, amount) values (-5, 1, 1);
 create table made (a int primary key, b int generated always as (a * 2) stored); insert into made (a) values (1), (2); create table blank (); analyze" | q old
echo 'empty the new one' | m empty-new >/dev/null
want "4 workers: copy" "Copied in" "$(JOBS=4 m copy)"; want "4 workers: the same" "THE SAME: 5 tables, 155505 rows" "$(m compare)"
echo 'empty the new one' | m empty-new >/dev/null
mkdir "$T/broken"; for x in pg_dump pg_restore; do ln -s "$(command -v "${BIN}$x")" "$T/broken/$x"; done
printf '#!/bin/sh\ncase "$*" in *"id >= "*"to stdout"*) echo "line cut" >&2; exit 3;; esac\nexec "%s" "$@"\n' "$(command -v "${BIN}psql")" > "$T/broken/psql"; chmod +x "$T/broken/psql"
want "4 workers: a lost connection is reported" "half done and must not be used" "$(PG_BIN=$T/broken JOBS=4 m copy)"; want "4 workers: and compare sees it" "Do not switch" "$(m compare)"
echo 'empty the new one' | m empty-new >/dev/null; m copy >/dev/null; echo "drop policy only_a on people" | q new
want "sees a lost access rule" "access rules: people.only_a" "$(m compare)"
# leaving Supabase: its users are created, rules that call its login functions are left out and the table stays closed
echo "create database supa; create database host" | q postgres
echo "create role anon; create role authenticated; create role service_role; create schema auth; create function auth.uid() returns int language sql as 'select 1';
 create table notes (id int primary key, who int); alter table notes enable row level security; create policy mine on notes to authenticated using (who = auth.uid()); grant select on notes to authenticated; insert into notes values (1, 1)" | q supa
want "leaving Supabase: copy" "Copied in" "$(OLD_DB=$B/supa NEW_DB=$B/host m copy)"
want "leaving Supabase: the same, and says what is left out" "THE SAME.*Left out.*: access rules\.$" "$(OLD_DB=$B/supa NEW_DB=$B/host m compare)"
want "leaving Supabase: the table stays closed" "^0$" "$(echo "set role authenticated; select count(*) from notes" | q host)"
want "old and new must differ" "same database" "$(NEW_DB=$OLD_DB m look)"
want "the old one was never changed" "^155001 500$" "$(echo "select (select count(*) from orders) || ' ' || (select count(*) from people)" | q old)"
[ $bad = 0 ] && echo "ALL CHECKS PASSED"; exit $bad
