# Changing stored data

A release that needs other tables or other data brings the change with it. It lands in the same
deploy as the code, and nobody has to remember a step.

| Stage | What | When | Where |
|---|---|---|---|
| Schema | new tables, columns and indexes | before the new code serves | `src/mayinsa/migrations/postgres/`, `sqlite/` |
| Data | filling, converting, removing | after the new code passed its checks | `src/mayinsa/migrations/post_deploy/` |

During a deploy the previous release keeps serving until the new one is checked, and a rollback
puts it back. So both have to work with the same tables:

- **The schema stage only adds.** No `DROP`, no `RENAME`, no tighter rule.
- **Data is filled in the second stage**, because the previous release writes in its own way until
  it stops.
- **Removing comes last**, as a data step that waits until nothing reads the old shape.

`./deploy.sh` runs both. By hand it is `mayinsa-migrate`, then `mayinsa-migrate --post-deploy`. A
local client runs both as it starts.

## The schema stage

- `0001_schema.sql` is the whole schema. A change is a new file with the next number,
  `0002_<what>.sql`. What both stores keep gets one file for each with the same number.
- **A file that was applied is never edited.** Its checksum is kept, and a different one is
  refused. Write a new file.
- `optional_pgvector.sql` is applied only with `--all`.
- **A table that belongs to a workspace goes through `fg_keep_apart`** right after it is made:
  `SELECT fg_keep_apart('fg_links', 'project_id');`. That turns forced row security on and gives
  the restricted role its rights.
- **An installed extension brings its own files** (`schema_files` in `extensions.py`), which run
  after these. Their names start with a word, not a number.
- A server whose database is ahead of its code logs a warning and serves, because the schema only
  ever grows. A local client refuses such a file and says so.
- Queries are never prepared on the server (`prepare_threshold=None` in `db.py`), because a kept
  plan breaks when a column is added.

**On SQLite** the run holds the file's write lock from its first look to the commit, so two
clients that start together can't both apply a file. A file that holds data is copied beside
itself first (`memory.db.before-<level>-<time>.bak`). `PRAGMA user_version` carries the level, and
a session that is already running looks at it before each read and write.

## The data stage

Each step is a module:

```python
ID = "2027_03_01_status_of_items"          # unique, and never changed
TITLE = "Items get an explicit status"
DIALECTS = ("postgres", "sqlite")          # branch on ctx.dialect where the SQL differs

def precondition(ctx):   # None: run now. A text: wait, and say why
    if not ctx.column_exists("fg_memories", "status"):
        return "fg_memories.status does not exist yet"

def forward(ctx) -> str: # do the work, and report it in one line
    n = ctx.execute("UPDATE fg_memories SET status = 'open' WHERE status IS NULL")
    return f"{n} rows given a status"

def verify(ctx):         # raise when the result is not what it should be
    row = ctx.fetch_one("SELECT count(*) AS n FROM fg_memories WHERE status IS NULL")
    if row["n"]:
        raise ValueError(f"{row['n']} rows still have no status")
```

- `ONE_WAY = True`: the previous release can't work with the result. The step waits until that
  release is stopped, and `--rollback` is refused from then on.
- `REPAIRS_EXPORTS = False`: the step changes nothing an export carries, or makes the same change
  to a file on its way in (`on_import`, called in `core/transfer_in.py`). Without it, a file from a
  store that has not had the step is refused on import, so that a repaired mistake can't come back.

The runner does each step in one transaction together with its entry in `fg_deploy_migrations`. A
step that fails leaves nothing behind, is recorded with the reason and is tried again on the next
run. One runner works at a time. A step waits at most five seconds for a lock. A repair is a rule
over the data, never a list of ids, and every row it touches gets a line in the audit log.

```bash
mayinsa-migrate --post-deploy --dry-run          # what would run
mayinsa-migrate --post-deploy --json             # the report for a program
mayinsa-migrate --post-deploy --keep-rollback    # everything but the one-way steps
```
