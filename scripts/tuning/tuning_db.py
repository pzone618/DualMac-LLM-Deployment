#!/usr/bin/env python3
"""SQLite store for per-model tuning runs and the chosen sweet spot (stdlib only).

  tuning_db.py add-run  --repo R --file F --ctx N [--ts S] [--extra E] [--status ok|failed] [metrics...]
  tuning_db.py set-sweet --repo R --file F --run-id ID [--notes TEXT]
  tuning_db.py show [--repo R --file F]
  tuning_db.py list-sweet
  tuning_db.py env --repo R --file F      print TENSOR_SPLIT / EXTRA_ARGS / CTX_SIZE for the sweet spot
"""
import argparse, os, sqlite3, sys, time
from pathlib import Path

DB = Path(os.environ.get("TUNING_DB", Path(__file__).resolve().parents[2] / "data" / "tuning.sqlite"))
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, model_repo TEXT NOT NULL, model_file TEXT NOT NULL,
  llama_commit TEXT, ctx INTEGER NOT NULL, tensor_split TEXT NOT NULL DEFAULT '',
  extra_args TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, load_s REAL,
  prompt_tokens INTEGER, pp_tps REAL, tg_tps REAL, tg_short_tps REAL,
  m6_rss_mb INTEGER, m4_rss_mb INTEGER, m6_swap_mb REAL, m4_swap_mb REAL, note TEXT);
"""
SPOTS_SCHEMA = """
CREATE TABLE sweet_spots (
  model_repo TEXT NOT NULL, model_file TEXT NOT NULL,
  profile TEXT NOT NULL DEFAULT 'default' CHECK(length(trim(profile)) > 0),
  run_id INTEGER NOT NULL, run_status TEXT NOT NULL DEFAULT 'ok' CHECK(run_status='ok'),
  notes TEXT, updated TEXT NOT NULL,
  PRIMARY KEY (model_repo, model_file, profile),
  FOREIGN KEY (model_repo, model_file, run_id, run_status)
    REFERENCES runs(model_repo, model_file, id, status));
"""


def conn():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    with c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(SCHEMA)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS runs_model_result ON runs(model_repo, model_file, id, status)")
        columns = {r["name"] for r in c.execute("PRAGMA table_info(sweet_spots)")}
        if not columns:
            c.execute(SPOTS_SCHEMA)
        elif "profile" not in columns:
            c.execute("ALTER TABLE sweet_spots RENAME TO sweet_spots_old")
            c.execute(SPOTS_SCHEMA)
            c.execute("""INSERT INTO sweet_spots (model_repo,model_file,run_id,notes,updated)
                         SELECT model_repo,model_file,run_id,notes,updated FROM sweet_spots_old""")
            c.execute("DROP TABLE sweet_spots_old")
        c.execute("""CREATE VIEW IF NOT EXISTS benchmark_runs AS SELECT * FROM runs
                     WHERE NOT (status='failed' AND COALESCE(note,'') LIKE '%: worker did not start'
                                AND load_s IS NULL AND pp_tps IS NULL AND tg_tps IS NULL
                                AND tg_short_tps IS NULL)""")
    return c


def main():
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-run")
    for k in ("repo", "file"): a.add_argument("--" + k, required=True)
    a.add_argument("--ctx", type=int, required=True); a.add_argument("--ts", default=""); a.add_argument("--extra", default="")
    a.add_argument("--status", default="ok"); a.add_argument("--commit"); a.add_argument("--note")
    for k in ("load-s", "pp", "tg", "tg-short", "m6-swap", "m4-swap"): a.add_argument("--" + k, type=float)
    for k in ("prompt-tokens", "m6-rss", "m4-rss"): a.add_argument("--" + k, type=int)
    s = sub.add_parser("set-sweet")
    for k in ("repo", "file"): s.add_argument("--" + k, required=True)
    s.add_argument("--run-id", type=int, required=True); s.add_argument("--notes")
    w = sub.add_parser("show"); w.add_argument("--repo"); w.add_argument("--file")
    sub.add_parser("list-sweet")
    e = sub.add_parser("env"); e.add_argument("--repo", required=True); e.add_argument("--file", required=True)
    for parser in (s, e):
        parser.add_argument("--profile", default="default", help="recommendation profile (default: default)")
    w.add_argument("--include-infra", action="store_true", help="include failures before the worker started")
    n = p.parse_args(); c = conn()
    if n.cmd == "add-run":
        cur = c.execute("""INSERT INTO runs(ts,model_repo,model_file,llama_commit,ctx,tensor_split,extra_args,status,load_s,
            prompt_tokens,pp_tps,tg_tps,tg_short_tps,m6_rss_mb,m4_rss_mb,m6_swap_mb,m4_swap_mb,note)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (time.strftime("%Y-%m-%d %H:%M:%S"), n.repo, n.file, n.commit, n.ctx, n.ts, n.extra, n.status, n.load_s,
             n.prompt_tokens, n.pp, n.tg, n.tg_short, n.m6_rss, n.m4_rss, n.m6_swap, n.m4_swap, n.note))
        c.commit(); print(cur.lastrowid)
    elif n.cmd == "set-sweet":
        if not c.execute("SELECT 1 FROM runs WHERE id=? AND model_repo=? AND model_file=? AND status='ok'", (n.run_id, n.repo, n.file)).fetchone():
            sys.exit("run id not found for this model, or it did not finish ok")
        c.execute("""INSERT INTO sweet_spots(model_repo,model_file,profile,run_id,notes,updated)
                     VALUES(?,?,?,?,?,?) ON CONFLICT(model_repo,model_file,profile) DO UPDATE SET
                     run_id=excluded.run_id, notes=excluded.notes, updated=excluded.updated""",
                  (n.repo, n.file, n.profile, n.run_id, n.notes, time.strftime("%Y-%m-%d %H:%M:%S")))
        c.commit(); print("sweet spot set: run", n.run_id)
    elif n.cmd == "show":
        table = "runs" if n.include_infra else "benchmark_runs"
        q, args = f"""SELECT r.*, (SELECT group_concat(profile, ',') FROM sweet_spots
                       WHERE run_id=r.id) AS sweet FROM {table} r""", []
        if n.repo: q += " WHERE r.model_repo=? AND r.model_file=?"; args = [n.repo, n.file]
        for r in c.execute(q + " ORDER BY r.id", args):
            print(f"{'*' if r['sweet'] else ' '}#{r['id']:<3} {r['model_file']} ctx={r['ctx']} ts={r['tensor_split'] or 'auto'} extra=[{r['extra_args']}] "
                  f"{r['status']} load={r['load_s']}s pp={r['pp_tps']} tg={r['tg_tps']} tg_short={r['tg_short_tps']} "
                  f"m6_rss={r['m6_rss_mb']}MB m6_swap={r['m6_swap_mb']}MB {r['note'] or ''} {r['sweet'] or ''}")
    elif n.cmd == "list-sweet":
        for r in c.execute("SELECT model_repo, model_file FROM sweet_spots WHERE profile='default'"): print(f"{r[0]}\t{r[1]}")
    else:
        r = c.execute("SELECT r.* FROM sweet_spots s JOIN runs r ON r.id=s.run_id WHERE s.model_repo=? AND s.model_file=? AND s.profile=?", (n.repo, n.file, n.profile)).fetchone()
        if not r: sys.exit("no sweet spot recorded")
        print(f"CTX_SIZE={r['ctx']}\nTENSOR_SPLIT={r['tensor_split']}\nEXTRA_ARGS={r['extra_args']}")

main()
