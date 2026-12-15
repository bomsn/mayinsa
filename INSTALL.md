# Install Mayinsa memory (instructions for an AI agent)

You are an AI agent, and your user asked you to install Mayinsa: durable memory for
their agent clients (Claude Code, Codex) that runs on this machine, on one SQLite file,
with no server and no account. Follow these steps in order. They install one command,
then let that command connect each client; you never edit a client's files yourself.

**Ground rules**

- Before any step that changes something (installing the tool, connecting a client,
  binding a folder), show your user what will happen and wait for an explicit yes.
- Never edit `~/.claude.json`, `~/.claude/settings.json`, `~/.codex/config.toml` or
  `~/.codex/hooks.json` by hand, and never approve a hook on the user's behalf: no
  `hasTrustDialogAccepted`, no `trusted_hash`, no `--dangerously-bypass-hook-trust`.
  The user approves hooks in their client.
- If a command refuses, show the user its message as it is and stop; don't work around
  it. A refusal changes nothing and says what to do.

## 1. Which clients

Ask which agent clients to connect: `claude-code`, `codex`, or both. If the user doesn't
say, propose the one you are running in.

## 2. Check the prerequisites

- Python 3.11 or newer: `python3 --version` (Windows: `py --version`).
- A tool installer: `pipx --version` or `uv --version`. If neither is there, tell the
  user and suggest one (https://pipx.pypa.io or https://docs.astral.sh/uv); installing
  it is their call.
- Each client to connect has started at least once on this machine (it creates its
  settings folder, `~/.claude` or `~/.codex`, the first time). If not, ask the user to
  start it once.

## 3. Install the command

Install from PyPI with a tool installer: `pipx install mayinsa` or
`uv tool install mayinsa` (or from a source checkout, `pipx install <that folder>`).
Not `uvx` or `pipx run`: those keep it in a cache that can be cleared, and the
connected clients would then fail to start it.

Then check: `mayinsa --help`. If the command isn't found, the installer's folder isn't
on PATH yet: run `pipx ensurepath` (or `uv tool update-shell`), and for the rest of these
steps run `mayinsa` by its full path: the folder the installer named (pipx: the one
it says isn't on PATH; `pipx environment --value PIPX_BIN_DIR` prints it) followed by
`mayinsa` (`mayinsa.exe` on Windows). Your shell won't see the new PATH until a new
terminal.

## 4. Show the plan

For each client: `mayinsa install <client> --dry-run` (`claude-code` or `codex`).
If the user asked for a named agent handle or default department (niche), add
`--agent <handle>` and/or `--niche <path>` (plus `--name <server>` when installing
multiple named profiles beside each other).
Show the user the whole output: the files it will change and exactly what goes in them.
In one line, tell them that other entries in those files stay as they are and that a
copy of each changed file is kept beside it. Wait for a yes.

A refusal lists every reason at once. The ones you can help with:

- A server named `mayinsa` already exists in that client (often the user's hosted
  connector): ask whether to install beside it under another name, and add
  `--name local-memory` to the `install` commands for that client.
- The terminal uses another store than the client's processes would: the message gives
  one line to add to `config.env` in the data folder (the memory's own settings file,
  not a client's). Show it; with the user's yes, add exactly that line to that file, then
  run the dry run again.
- A client's own settings give the memory another data folder, project or store today:
  the message names the setting and the two choices (keep it: set the same value in the
  terminal; drop it: remove it from that client's file). That file is the client's: ask
  the user to choose, and let them make the change.

## 5. Connect

After the yes: `mayinsa install <client> --yes` (with the same `--name`, `--agent` and
`--niche`, if any).
Show the output. Then `mayinsa install <client> --check` (every line `ok`) and
`mayinsa doctor` (where the memory is kept, and whether that place is safe).

## 6. Bind a project (ask first)

If the user works in a repository, offer: `mayinsa bind <project-name>` run inside
it. Agents working there may then leave `project` out of memory calls. It writes
`.mayinsa.toml` at the repository's root; the user decides whether to commit it.

## 7. Tell the user what is left

- Restart the client: a running session keeps the servers it started with.
- Claude Code runs the session-start hook once they accept the folder's trust dialog
  (`/hooks` lists it).
- Codex skips a new hook until they trust it: open `/hooks` in Codex and trust the
  `mayinsa` session-start hook.
- For Codex, `install` printed an optional `AGENTS.md` snippet; add it only if they ask.
- `mayinsa install <client> --check` tells them at any time whether a client still
  matches their terminal, and `mayinsa install <client> --remove` takes it out again
  (their memory stays).
