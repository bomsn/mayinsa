# Connecting apps

Apps reach Mayinsa over **MCP**; there is an HTTP API and a command line over the same core.

## Endpoints

- **MCP:** `https://<DOMAIN>/mcp` (streamable HTTP, stateless).
- **HTTP API:** `https://<DOMAIN>/v1/*`.
- **Health:** `GET /health` (unauthenticated, returns `{"status":"ok"}`).

`<DOMAIN>` is the server's `DOMAIN` setting (e.g. `app.mayinsa.com`). All `/mcp` and `/v1/*`
calls require an `Authorization: Bearer <token>` header: either the static `API_TOKEN`
(`deploy.sh` generates it into `.env`), a **hosted per-agent key** (`mayinsa_ak_*`,
made with `mayinsa key add`), or an OAuth 2.1 access token (what an app gets when its person
signs in).

A fixed `Authorization` header in a client's settings takes its sign-in away. To move Claude Code
from a key to signing in:

```bash
claude mcp remove --scope user mayinsa
claude mcp add --scope user --transport http mayinsa https://<DOMAIN>/mcp
claude mcp login mayinsa
```

## A key for each agent

When several agents share a server, give each its own key. On the server:

```bash
./deploy.sh exec mayinsa key add support-bot --project my-project --area support
./deploy.sh exec mayinsa key list
./deploy.sh exec mayinsa key end <id>
```

- **Agent handle** (e.g. `support-bot`, `gtm-writer`): stamped automatically into
  provenance (`[user 2026-12-08 support-bot via claude-code]`) from the key, never from
  tool arguments. Multiple active keys may share a handle for zero-downtime rotation.
- **Default project** (optional): on HTTP `/v1/*`, callers may omit `project`; on hosted
  MCP tools, pass `project=""` on `context`/`remember`/`search_memory` or omit
  `project` on `update`/`list`/`get`/`forget` for bare `#n` refs.
- **Its area** (optional, e.g. `support` or `gtm/reddit`): what
  `context()` and `remember()` use on that project (pass `area="/"` to read or write
  for the whole project; never leaks into other projects when `default_project` is pinned).
- **Shown once:** only a fingerprint of the key is kept. Make another one when it is lost.
- **Last seen and ended at once:** `key list` shows its masked prefix, defaults and
  `last_seen_at`; `key end` rejects the key with `401` on the
  very next `/mcp` or `/v1/*` call (audited in `fg_audit_log`, never deleted).

## MCP client config

Point any MCP client at the endpoint with the bearer header, e.g.:

```json
{
  "mcpServers": {
    "mayinsa": {
      "type": "streamable-http",
      "url": "https://memory.example.com/mcp",
      "headers": { "Authorization": "Bearer <API_TOKEN>" }
    }
  }
}
```

## Local mode (stdio, one machine)

No server: an agent client starts `mayinsa mcp` itself, one process per session, on
a SQLite file in your data directory (`%LOCALAPPDATA%\mayinsa\memory.db` on Windows,
`~/Library/Application Support/mayinsa/` on macOS, `$XDG_DATA_HOME/mayinsa/` or
`~/.local/share/mayinsa/` elsewhere; `MAYINSA_DATA_DIR` moves it). Every client and the CLI
share that one file; the first start creates and migrates it.

Install the core as a tool, so the `mayinsa` command is on the `PATH` your clients
start it from: `pipx install mayinsa` or `uv tool install mayinsa` (the first
time, `pipx ensurepath` and a new terminal put pipx's folder on `PATH`; from a source
checkout, `pipx install . --pip-args="-c constraints.txt"` gets the exact locked versions).
No extras are needed: a Postgres store needs `mayinsa[postgres]`, and a command that needs an
extra says so. Then connect each client you use, from the terminal you work in:

```bash
mayinsa install claude-code        # Claude Code
mayinsa install codex              # Codex
# Optional: give this agent a name, and the area it works in
mayinsa install claude-code --name support --agent support-bot --area support
```

When `--agent` and/or `--area` are given, `install` writes them onto both the MCP
server (`mayinsa mcp --data-dir ... --agent ... --area ...`) and the session-start hook
(`mayinsa hook session-start ...`). Every write from that client stamps the agent handle
in provenance (`[user 2026-12-07 support-bot via claude-code]`, or `[agent ...]` when the
agent doesn't say `origin="user"`: `origin` is who directed the write, the handle is which
named agent wrote it, and `via` is the client software). On non-global projects `context()`,
`session-start` and `remember()` default to that area (pass `area="/"` to read or
write for the whole project; `list(agent=..., since=..., group_by="agent")` and
`mayinsa list --agent ... --since 7d --group-by agent` filter or group by agent;
`mayinsa suggestions` prints the suggested rules that wait for you, grouped by area then
agent, on both SQLite and Postgres).
`--check` and `doctor` validate stored handles and areas and verify that the server and
hook agree on `--agent` and `--area`.

The client must have started once first (it creates its settings folder then; install
refuses a client folder that doesn't exist). Each command shows its plan (the files, and
exactly what goes in them) and, in a terminal, asks before writing; `--yes` skips the
question (an agent running it for you passes it once you've said yes; without a
terminal and without `--yes` it stops and says so), `--dry-run` only shows the plan. It
writes, for that client, the memory server and the session-start hook described below,
both starting the absolute path of the `mayinsa` it was run as (`--command` names
another) with `--data-dir` set to this terminal's data folder (and `--project`, when this
terminal pins one with `MAYINSA_PROJECT`). Then restart the client and approve: Claude Code
starts the server and runs the hook once you accept the folder's trust dialog (until
then `claude mcp list` says the server is "not checked"); Codex skips the hook until you
trust it in `/hooks`. It never writes either approval for you.

- It changes only its own entries: a server or hook that starts the `mayinsa`
  executable with exactly the command line install writes. A command of yours that
  merely runs it among other things stays yours. Any key you add to its entries (a
  timeout, a `statusMessage`, an `env` for other tools) is kept when it runs again, and
  never printed.
- It refuses, changing nothing and naming every reason at once: a file it can't parse or
  write (read-only, say); a server already named `mayinsa` that it didn't write (the
  hosted server's connector, say: `--name local-memory` installs under another name, and
  that install's hook tells the agent which server reaches this memory); a terminal
  whose store differs from the one the client's processes would use (below); and a
  client config that gives the memory processes another data folder, project or store
  today (an `env` block in `~/.claude/settings.json`, or an `env` on the server entry):
  the processes install starts ignore those, so it asks you to keep the value (set it in
  your terminal) or drop it (remove it there) rather than move your agents silently.
  `--check` warns about such a value later.
- It keeps a copy of each file it changes, made readable by you only on Linux and macOS
  (on Windows it takes its folder's permissions, as the file beside it does)
  (`<file>.mayinsa-install.bak`, the state before its last change), and writes each
  one whole (a temporary file renamed over it).
- Run it again at any time: an entry that is already right is left as it is, one that
  differs (a moved data folder, a new install path) is replaced where it stands. Codex ties
  a hook's approval to its place in `hooks.json` and to its exact text, so a changed hook
  asks for approval again; install puts its own hook after the others and never moves
  another tool's, except that removing its own moves the ones after it up a place (it
  says so: Codex may ask to approve those again).
- `mayinsa install <client> --check` says whether the client still starts this command
  with this terminal's data folder, project and any pinned `--agent`/`--area` (matching
  between server and hook), for each server install wrote there under any name (exit 1 when
  not); `mayinsa doctor` says it too, for every client install has connected. `--remove`
  takes out its entries only (with `--name`, that one server's; `--remove` does not take
  `--agent` or `--area`) and leaves the files; your memory stays in the data folder.
- Run it from the installed command (pipx or uv tool), not a one-off run (`uvx`,
  `pipx run`): those live in a cache that can be cleared, so install refuses them (name
  one with `--command` if you must).

**One data folder for everything.** Every process that touches your memory must use the
same store: your own terminal (the CLI), each client's memory server and each client's
hook. A process that resolves another one uses another store, and nothing says so. The
clients don't pass your environment on alike (Codex gives a server only a fixed list of
variables, and a hook whatever environment Codex itself started with; Claude Code can be
told to do the same with `CLAUDE_CODE_MCP_ALLOWLIST_ENV`), so `install` starts both
processes with `--data-dir`: a process started that way takes its store from that folder
alone (its `memory.db`, or `DATABASE_URL` in its `config.env`) and its project from
the folder's binding (or `--project`), whatever its environment names (`DATABASE_URL`,
and `MAYINSA_PROJECT` unless `--project` is given). Install then checks that your
terminal resolves the same store and refuses when it doesn't, with the fix: a dev shell
that exports `DATABASE_URL` for an application gets the line
`DATABASE_URL=sqlite:///<data folder>/memory.db` to add to the data folder's
`config.env`. That file is read before the environment, so every process, your terminal
included, then uses the memory store and the exported `DATABASE_URL` stays the
application's. A team's Postgres instead of the local file, the caps and the timeouts go
in that `config.env` too (the same unprefixed keys as a server's `.env`). Leave the data
folder where it is unless you must move it; if you do, set `MAYINSA_DATA_DIR` in your
user environment (Windows: `setx MAYINSA_DATA_DIR C:\path\to\data`, then a new terminal;
elsewhere, your shell profile) and run `install` again for each client.
`MAYINSA_PROJECT` (one project for every folder a client opens, ahead of any folder's
`.mayinsa.toml`, which is the per-folder way) follows the same rule. These two carry the
product's name because they live in your shell beside other programs' variables; only
the environment can give them.

**What `install` writes** (to do it by hand, or to read what it did). Claude Code, the
server in your user scope in `~/.claude.json` (`claude mcp add --scope user` writes the
same place) and the hook in `~/.claude/settings.json` (both under `CLAUDE_CONFIG_DIR`
when you set it):

```json
{"mcpServers": {"mayinsa": {"type": "stdio",
  "command": "C:\\Users\\me\\.local\\bin\\mayinsa.exe",
  "args": ["mcp", "--data-dir", "C:\\Users\\me\\AppData\\Local\\mayinsa"]}}}
```

Codex, the server in `~/.codex/config.toml` (or `$CODEX_HOME`):

```toml
[mcp_servers.mayinsa]
command = 'C:\Users\me\.local\bin\mayinsa.exe'
args = ['mcp', '--data-dir', 'C:\Users\me\AppData\Local\mayinsa']
```

A Windows path goes in a TOML literal string, in single quotes: inside double quotes a
backslash starts an escape, and the whole config file stops parsing. Codex also takes
`cwd = "..."`, the folder the server starts in. Install writes its table whole from what
the table holds (keys you added stay; a comment inside it doesn't).

A local client never reads the `.env` of the folder it works in: that file belongs to
your own project. It reads the data folder's `config.env` before the environment, where
a `DATABASE_URL` is often an application's (exported in a dev shell); the CLI says on
stderr when its store came from `DATABASE_URL` in the environment, and a Postgres
database holding no Mayinsa tables is refused in words: a local client never migrates a
server's database. The operator's CLI inside a server's container has no `config.env`,
so there the container's `DATABASE_URL` names the store.

**Project binding.** Run `mayinsa bind <project>` in a repository: it creates the
project if needed and writes `.mayinsa.toml` (`project = "<name>"`) at the
repository's root. Agents working anywhere under it may then leave `project` out (the
local tools publish it as optional; the hosted server keeps it required), and the CLI
takes `.` for it. A project named on a call always wins, and an item named by version
id or `project#n` keeps its own project. The binding is found from
`CLAUDE_PROJECT_DIR` (Claude Code's project root) or the working directory (Codex
starts a server in the session's folder unless its config sets `cwd`), walking up to
the repository's root and no further; `MAYINSA_PROJECT` in a client's config overrides it.
It is read again on every call, so a `bind` takes effect in a running session. Commit
the file to share it with every clone and teammate, or list it in `.git/info/exclude`.

**Load the rules at every session start.** An agent that has to decide to call
`context()` often doesn't, and `/clear` or a compaction drops what it had read. A
SessionStart hook pushes the bound project's rules in force (plus those of its area
when `--area` is set) and pointers to the rest at the start, again after
`/clear` and again after compaction: `mayinsa hook session-start` reads the client's
event on stdin and prints plain text (the most important rules in force with their
provenance, the titles of as many others as fit, how many more apply, suggested rules, backlog
counts, the areas with their own rules, and the type catalog; records and matches stay
with `context()`, which its first line tells the agent to call). It fits 9,000 bytes,
under both Claude Code's 10,000-character and Codex's 2,500-token limits on a hook's
output. It always exits 0: when there is nothing to load (no store yet, an unbound folder
with no global rules, a store another release migrated, a locked file) it prints one line
saying why, and it never waits more than 5 s or migrates anything.

`install` adds the `SessionStart` hook (above). What it writes, Claude Code, in `~/.claude/settings.json`
(beside any `hooks` you have; the `args` form starts the executable directly, without a
shell, so your shell profile adds nothing to the output; on Windows that needs a real
`.exe`, which the `mayinsa.exe` pipx and uv install is, where a `.cmd` shim would not
start):

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|clear|compact",
        "hooks": [
          {"type": "command", "command": "C:\\Users\\me\\.local\\bin\\mayinsa.exe",
           "args": ["hook", "session-start", "--data-dir",
                    "C:\\Users\\me\\AppData\\Local\\mayinsa"],
           "timeout": 30}
        ]
      }
    ]
  }
}
```

Codex, in `~/.codex/hooks.json` (Codex reads hooks there, or in `[hooks]` of
`config.toml`; it runs a command registered in both twice):

```json
{"hooks": {"SessionStart": [{"matcher": "startup|clear|compact", "hooks": [
  {"type": "command", "timeout": 30, "command":
   "C:\\Users\\me\\.local\\bin\\mayinsa.exe hook session-start --data-dir C:\\Users\\me\\AppData\\Local\\mayinsa"}]}]}}
```

Resume and fork are left out on purpose: they continue a conversation that already
holds the pack. A Codex hook is a command line its session's shell runs: PowerShell on
Windows, your shell (`$SHELL -c`) elsewhere. `install` writes plain words when every
path is one; a path with a space or a quote is written PowerShell's way on Windows (`&
'C:\Users\Alex Smith\.local\bin\mayinsa.exe' 'hook' 'session-start' ...`: a line that
starts with a quoted path is only a string to PowerShell) and quoted for `sh` elsewhere.
Codex keeps a hook's approval for its exact text at its place in the file: `install`
leaves another tool's hooks where they are and puts its own last, and a changed hook (a
new data folder, a new install path) asks for approval again. The hook reads its
settings as the CLI does (`config.env` in the data folder, then its environment), except
that with `--data-dir` only that folder decides its store; under `--name`, it is written
with `--server <name>` and its first line says which MCP server reaches the memory. When
it says the bound project isn't in the store, it names the store it looked in: a
different one than you expected means a client was installed from another terminal, or
before you moved the folder (`mayinsa install <client> --check` says which).

`mayinsa doctor` says where the store is and what named it, whether that place is
safe for SQLite (synced folders such as OneDrive or Dropbox, network drives and shares,
a Windows drive reached from WSL), the schema level, the data steps, this folder's
binding, and settings a client may not see. It never writes the database or creates
one.

**Back up and recover.** The local store is one file, `memory.db` in the data
directory. Back it up with `mayinsa export -o backup.jsonl` (a consistent snapshot,
safe while agents work); a copy of the file itself is safe only while no client runs.
Before a migration a client start also copies it beside itself
(`memory.db.before-<level>-<time>.bak`), and doctor lists those. If doctor reports the
file damaged: stop the agent clients, move `memory.db` aside, and either copy a `.bak` to
`memory.db`, or let the next start create an empty store and `mayinsa import
backup.jsonl` into it.

## The tool surface

Primary: **`context(project, area?, hint?)`**, called at the start of a task: it
pushes a compact pack (rules in force + recent records + best hint matches + the areas and
types that exist;
an app set up for one area passes `area="/"` to read the whole project). Then
`remember` (one entry or up to 25; `area="/"` likewise),
`update` and `forget` by item number (`#12` with the project), `list` (complete and
counted; `agent`, `since` and `group_by="agent"` filter or group by agent or window;
`sort="roi"` ranks; no project lists the projects), `search_memory` and `get`. A server can
offer more, as app.mayinsa.com does; each tool says itself what it is for. Every answer is
compact text, and an argument a tool doesn't have is refused by name. See
the top-level [README](../../README.md) for the full model.

## Keeping track of what was published

A project made with `--preset gtm` has a content ledger, so an agent looks before it writes and
notes down afterwards:

1. **Before a draft:** `context("my-project", area="gtm/<platform>")` for the voice rules, the
   latest entries and past lessons, and `search_memory("my-project", <topic>,
   include_superseded=true)`, so that nothing published is repeated or contradicted.
2. **After posting:** `remember("my-project", type="content-ledger", area="gtm/<platform>",
   content=<one line>, metadata={date, platform, claim, ...})`. Saving the same entry again
   changes nothing.

## What to tell your agents

One sentence is enough: *call `context()` at the start of a task, with the project and what you are
about to do.* The pack is small enough to ask for every time.
