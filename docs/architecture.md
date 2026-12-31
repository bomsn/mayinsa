# Architecture

Mayinsa keeps what a project's AI apps have to know, and hands it to them. Two decisions shape
everything else.

**It pushes.** A search only helps an app that already suspects there is something to find. So an
app says where it is, a project and perhaps an area and a few words about its task, and gets what
matters there. The way memory is organized is what finds things; search comes on top.

**No language model reads or writes.** Structure and fixed rules do the work: the type of an
entry, its key, how alike two texts are, and Postgres' own text search. That makes every answer
repeatable, fast and free of cost per call. Embeddings are an extra that is off by default, so a
plain install carries no machine learning at all.

## Project, area, type

All three are made at runtime. Every query is held to one project. An area is a part of a project,
and entering it brings its rules together with those of the areas above it and of the project.

The type carries the behavior as data:

- **How it surfaces:** `always` (in every pack), `digest` (the newest few), `on_query` (when it
  matches), `reference` (a pointer).
- **How it merges:** `canonical` (one current value for each key and area; a new one supersedes the
  old, which stays in the history) or `log` (every entry stays, doubles are recognized).

A **preset** (`src/mayinsa/presets/`) is what a new project starts with: `default` for rules, a
backlog, progress, notes, failed ideas and documents, `gtm` for marketing work. A preset also names
the types that hold published claims, so that the core knows no type by name. It is applied when a
project is made and only adds.

People and apps read and type one word for each thing: project, area, rule, suggested rule, failed
idea, document. Code and tables use `niche`, `proposed` and `pointer` for three of them;
`core/kinds.said` and the aliases in `models.py` are where one becomes the other.

## What an app gets

`context()` returns the rules in force, recent records, matches for the task, pointers to
documents, a catalog of what else exists, and what was left out.

Over MCP it is compact text (`core/render.py`), one labelled line for each entry, because JSON
would be most of a pack's tokens. HTTP returns the same selection as structured data: every budget
is measured on the text.

**Rules have room of their own.** A project's rules come first, most important first: the
person's own before imported ones, this area before the project, then by the type's priority. The
rules that hold everywhere follow, with room of their own (`PINNED_MAX_RULES`, `PINNED_MAX_CHARS`,
`PINNED_GLOBAL_MAX_RULES`, `PINNED_GLOBAL_MAX_CHARS`). Where the two disagree, the project's rule
holds. Every other rule in force comes as one line, its number and title
(`PINNED_TITLES_MAX_CHARS`), and the app opens the ones its task touches. Past even that, the pack
says how many more there are and which call lists them.

**Everything else** shares `CONTEXT_TOKEN_BUDGET`. A budget of 0 means rules only.

The session-start hook has 9,000 bytes: the most important rules in full, the titles of as many
others as fit, and the number of the rest.

`list` answers completely and counts, `search_memory` finds what was said about something, and
`get` reads entries in full. An entry is never cut: what doesn't fit is named for another call.

## What a write goes through

1. **Form.** The text is put into one form, so the same words are the same entry on every store.
2. **Fixed checks.** Chatter, secrets, bare questions and entries far too long are refused, with a
   reason the app can act on.
3. **Doubles.** The same words, the same external id or the same key fields are recognized; near
   doubles are shown.
4. **The decision.** Added, updated or nothing to do.
5. **History.** A new version supersedes the old one, with the times it was true and the times it
   was recorded. Nothing is overwritten.

Writes that meet each other are tried again and end as one entry, never as an error.

## Parts

```
src/mayinsa/
  core/        what is decided: saving, changing, forgetting, packs, listings, export and import.
               service.py is the one way in
  store/       the SQL behind one protocol: postgres.py, sqlite.py, and what both share
  presets/     what a new project starts with
  relevance/   ranking by words (the default), and by meaning (an extra)
  interfaces/  MCP, the HTTP API, the command line, sign-in and OAuth
  local/       on one computer: the data folder, a folder's project, the hook, install, doctor
  workers/     the daily tidying of old versions, and the embeddings of the extra
  migrations/  the tables, and data steps (ops/upgrades.md)
  config.py    the settings · names.py  every public name · extensions.py  what a package can add
```

The interfaces hold no decisions, and `core/` holds no SQL.

## Decisions worth knowing

- **Two stores, one behavior.** A server uses Postgres, a single computer a SQLite file, and
  `DATABASE_URL` picks. Every test of the service runs on both, and the same writes read the same.
  Accounts, OAuth, keys and embeddings belong to a server and need Postgres.
- **A local client is not a server.** `mayinsa mcp` and the command line start for a session or a
  command, prepare the file themselves, take their settings from the data folder, and take the
  project from the folder when a call leaves it out. On a server the project is always named.
- **Every table begins with `fg_`,** and none points at a table outside, so Mayinsa can share a
  Postgres and leave it again.
- **Every public name stands in `names.py`:** the command, the data folder, the binding file,
  cookies and page titles.
- **A package can add to a server** (`extensions.py`): tools, pages, tables, limits. The engine
  works without any.
