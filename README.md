# Mayinsa

Memory for AI agents. Mayinsa keeps the rules, decisions and facts of a project in one place and
gives them to every AI app that works on it, at the start of the work. Claude Code, Codex,
ChatGPT, Claude and any other app that speaks **MCP** can use it, and there is an **HTTP API** and
a **command line** over the same core.

- **It pushes.** An app says which project it is working on and gets the rules in force, the
  recent records and whatever matches its task. It doesn't have to guess what to search for.
- **It is deterministic.** No language model reads or writes your memory. The same input gives the
  same result, costs nothing per call and adds no waiting.
- **Your word decides.** What you said is in force at once. What an app thought up by itself waits
  as a suggestion until you say yes, and every line says who wrote it, when and with which app.
- **It is yours.** One SQLite file on your computer, or your own server on Postgres. One command
  writes everything to a file, and any other Mayinsa reads it.

The hosted version, with a visual workspace on top, is at [mayinsa.com](https://mayinsa.com).

## Start on your own computer

You need Python 3.11 or newer and a tool installer: [pipx](https://pipx.pypa.io) or
[uv](https://docs.astral.sh/uv). Start each AI app you want to connect once, so that its settings
folder exists.

```bash
pipx install mayinsa             # or: uv tool install mayinsa
pipx ensurepath                  # once, then open a new terminal
mayinsa install claude-code      # and/or: mayinsa install codex
```

`install` shows what it will write and asks first. It connects the app to the memory and adds a
hook that hands over the rules in force at every session start, after `/clear` and after a
compaction. It changes only its own entries and keeps a copy of each file it touches. Restart the
app, and approve the hook where it asks you to.

Then give a folder its project and save something:

```bash
cd ~/code/my-project && mayinsa bind my-project
mayinsa remember . decision "Use SQLite for the local store." --metadata '{"topic":"storage"}'
mayinsa context                  # what an app gets for this project
mayinsa doctor                   # where the memory is kept, and whether it is safe there
```

In Windows PowerShell 5.1, write the inner quotes as `\"`: `--metadata '{\"topic\":\"storage\"}'`.

You can also let an agent do all of this: "Install Mayinsa memory: read INSTALL.md in
github.com/bomsn/mayinsa and follow it." More on connecting apps, named agents and settings:
[docs/ops/connecting.md](https://github.com/bomsn/mayinsa/blob/main/docs/ops/connecting.md).

## Run a server

On a Linux server with a domain, one script does everything: packages, Postgres, certificates,
nginx, firewall, backups and health checks.

```bash
cd /var/www && git clone https://github.com/bomsn/mayinsa.git mayinsa && cd mayinsa
cp .env.example .env
nano .env                        # DOMAIN=memory.example.com
./deploy.sh
```

Apps then connect to `https://memory.example.com/mcp` and sign in with OAuth, or with a key of
their own. The whole way, step by step: [docs/ops/deploying.md](https://github.com/bomsn/mayinsa/blob/main/docs/ops/deploying.md).

To try the server on your own computer:

```bash
docker compose up --build        # Postgres, the API and MCP on port 8080
curl localhost:8080/health
```

## How memory is organized

**Project, area, type.** A project can be a client, a book, a class or your home. An area is a
part of it, such as `blog`, `support` or `kitchen`. Every read is held to one project, so nothing
crosses over from another. Projects, areas and types are made while you work.

**The type decides what happens to an entry.** Two settings, kept as data:

| How it reaches an app | |
|---|---|
| `always` | in every pack of its place, without a search: rules |
| `digest` | the newest few: progress, records |
| `on_query` | when it matches the task: notes, research |
| `reference` | as a pointer to where a document is kept |

| How a new entry meets an old one | |
|---|---|
| `canonical` | one current value for each subject and area. A new one replaces it, and the old one stays in the history |
| `log` | every entry stays. Doubles are recognized and not saved twice |

A new project starts with rules, a backlog of ideas, plans and tasks, progress, notes, failed
ideas and documents. `create-project my-project --preset gtm` starts it with the types and areas
of marketing work.

**Every line says where it comes from:**

```
#202 decision @support: Refunds over 200 dollars need a second look. +why [user 2026-10-10 via claude-code]
```

`+why` means the reason is saved too, one `get("#202")` away.

**What an app gets.** `context(project)` answers in compact text: the most important rules in
full, the others by number and title, recent records, matches for the task, and what else exists.
A project's rules, the rules that hold everywhere, and the records each have room of their own, so
none crowds out the others. What doesn't fit is counted and named, never dropped in silence.

**What gets in.** Every write is checked by fixed rules: chatter from the conversation, passwords
and keys, and entries far too long are refused with a reason the app can act on. A forgotten
entry leaves every read; a hard delete erases it for good.

## The tools

| Tool | For |
|---|---|
| `context(project, area?, hint?)` | what to know before starting |
| `remember(project, type, content, ...)` | save one entry, or up to 25 with `entries=[...]` |
| `update(item, project, ...)` | change an entry by its number: text, title, status, scores, area |
| `list(project?, kind?, status?, ...)` | everything that matches, complete and counted. `sort="roi"` ranks ideas |
| `search_memory(project, query, ...)` | what was said about something, old versions on request |
| `get(items, project?, history?)` | entries in full, with their history |
| `forget(item, project, reason?, hard?)` | take an entry back |

The HTTP API has the same under `/v1` in JSON (`POST /v1/context`, `/v1/remember`, ...), and the
command line has the same commands (`mayinsa list my-project --sort roi`), with `--json` for
scripts. Whatever you type there counts as your own word. `mayinsa suggestions` lists the rules
that wait for your yes.

## Back up and move

One file holds everything, and goes from any store to any other: a local file to a server, or back.

```bash
mayinsa export -o memory.jsonl                         # every project (--project: only some)
mayinsa import memory.jsonl --dry-run                  # what it would do
mayinsa import memory.jsonl                            # all or nothing
./deploy.sh exec mayinsa export > memory.jsonl         # from a server
./deploy.sh exec mayinsa import - < memory.jsonl       # into a server
```

The file carries every version of every entry with its number, times and author, so the memory
reads the same afterwards. A project that already holds something is refused unless you add
`--replace`, which erases what is there first. Import while no app is writing. The file leaves out
accounts, sign-ins, keys and the audit log. On Windows use `-o`, because PowerShell's `>` changes
the encoding. A file from the hosted service can hold things only that service keeps: `import`
names them, and `--leave-out` brings in the rest.

`mayinsa export --markdown memory` writes the entries as Markdown files instead, one for each, so
that a pull request shows what changed in memory. `--check` writes nothing and says whether the
folder is up to date. The files are for reading: change memory with `mayinsa update`.

## Settings

A server reads its environment and then its own `.env`; [.env.example](https://github.com/bomsn/mayinsa/blob/main/.env.example) lists every
setting with what it does and its default. A local client reads `config.env` in its data folder
first, and never the `.env` of the folder you work in; `CALL_LOG=off` there stops its list of
calls. `MAYINSA_DATA_DIR` moves the data folder, and `MAYINSA_PROJECT` sets one project for every
folder.

| Extra | Brings |
|---|---|
| `mayinsa` | the local product: MCP, the command line, a SQLite file |
| `mayinsa[postgres]` | a Postgres store |
| `mayinsa[server]` | the server: HTTP API, accounts, OAuth |
| `mayinsa[pgvector]` | finding by meaning, switched on with `EMBEDDINGS=on` |

Both stores behave the same: the same writes give the same packs, lists and entries. Accounts,
OAuth, keys and finding by meaning need Postgres. Search differs in two small ways: each store
reduces words to their stem by its own rules (`week` finds `weekly` on Postgres only), and
Postgres keeps web addresses and the like whole where SQLite splits them into their parts.

Every table begins with `fg_`, and Mayinsa touches no other, so it can share a Postgres with
another application. [docs/ops/database.md](https://github.com/bomsn/mayinsa/blob/main/docs/ops/database.md) shows how to give it a login of
its own.

## Finding by meaning

Search matches words. To add matches by meaning, put this in `.env`:

```bash
WITH_EMBEDDINGS=1
EMBEDDINGS=on
RELEVANCE_BACKEND=pgvector
APP_MEMORY=2G
```

Then build and start it with `docker compose --profile meaning up -d --build`, or on a server with
`./deploy.sh`. The model comes with the image and runs on your own server. What was saved before is
found by meaning too, a little later. These matches are added to those by words, and without the
model search goes on with words alone. The model it comes with reads English.

## Work on the code

```bash
pip install -e ".[dev]"
pytest tests/unit                # no database needed
TEST_DATABASE_URL=postgresql://mayinsa:mayinsa@127.0.0.1:5433/mayinsa_test pytest
```

The integration tests and the agent workflows in `tests/scenarios/` run once on a fresh SQLite
file and once on Postgres; without a Postgres that half is skipped. The test database's name has to
end in `_test`, because the tests write and delete.

[docs/architecture.md](https://github.com/bomsn/mayinsa/blob/main/docs/architecture.md) explains how it is built, and
[docs/security.md](https://github.com/bomsn/mayinsa/blob/main/docs/security.md) what protects it. All documents: [docs/](https://github.com/bomsn/mayinsa/blob/main/docs/README.md).

## License

[Functional Source License 1.1](https://github.com/bomsn/mayinsa/blob/main/LICENSE) with Apache 2.0 as its future license (`FSL-1.1-ALv2`).
The source is available to read, change and run yourself for any purpose except offering it to
others as a competing product or service. Each version becomes available under Apache 2.0 two years
after its release. Created by [bomsn](https://github.com/bomsn). Copyright 2026 Falako Ltd.
