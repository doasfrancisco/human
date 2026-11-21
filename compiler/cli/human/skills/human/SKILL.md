---
name: human
description: Compile human code in .human files into code with the human CLI. Use when the user invokes /human, writes or changes human code in the human reader, gives human code to compile into a project, or asks how a code file works.
---

# human

The user writes human code in `.human` files, in the human reader (the web editor). The AI harness is the compiler: it reads the human code and writes the code.
When the user asks how code that is already there works, the AI harness writes human code for it: a short explanation with links into the code.

The state of a project is one `human/` folder at the project root:
- `human/human.json`: the file list, the folder list, the ignore list and the project id.
- `human/human_<name>.json`: the link metadata of `<name>.human`, one JSON line per abstraction link.
- `human/server/`: the compilation events, the queue cursor and the not-compiled marks.
- `human/abs/`: the downloaded abstractions. `human/snapshots/`: the targets as they were at the last compile.

The `human` CLI owns the `human/` folder. Never write a file in `human/`.
The `.human` files are the user's text. They live anywhere in the project, outside `human/`.
The reader comes with the human program and `human serve` serves it.



## First use

When the user runs the human skill in a project with no `human/` folder, start them on human before anything else. The user never types `human init`; you run it.

1. **Register the project.** Run `human init` at the project root. It makes `human/`, gives the project its id, makes an empty `<project folder name>.human` when the project has no `.human` file, starts the reader and prints its link: `Click http://localhost:<port>/<project id>/human/web.html ...`.

2. **A project with code.** Write human code for the project in that `.human` file: a short flow of the whole project, one line per step, with abstraction links into the code. Then write one new abstraction for a small change the user would likely want, that breaks nothing.

3. **A project with no code.** Write human code for a new interesting project in that `.human` file.

4. **Mark the new words as not compiled.** Text written on disk gets no not-compiled mark, so the green compile button has nothing to send. Only a save through the server marks it, as the reader does.
   - Write on disk only the human code that is already true for the code (step 2). With no code (step 3), leave the file empty.
   - Write the whole new file text (with the new abstraction, or the whole new project) to a temporary file outside the project.
   - Save it through the server. `<port>` and `<project id>` are in the reader link:

```bash
python3 -c 'import json,sys; print(json.dumps({"name": sys.argv[1], "text": open(sys.argv[2], encoding="utf-8").read()}))' <file>.human <new text file> > <request>.json
curl -s -X POST "http://localhost:<port>/<project id>/human/save" -H "Content-Type: application/json" --data-binary @<request>.json
```

   The server writes the file and answers with the marks: each new abstraction is `new`. Any other JSON tool that escapes the text works too. Put the request file outside the project.

5. **Show the tip.**

```bash
human tip <file>.human --id <id> --words "<words of the new abstraction, as they are written>" --say "This is human code"
```

The reader opens on that file, a green handwritten arrow with "This is human code" points at the words, and the green compile button glows. The tip goes away on a click, an edit or a compile.

6. **Give the link.** Give the user the reader link that `human init` printed, and start listening (below).



## Refuse chat-only code requests

When the user asks for code in the chat and does not use the human reader, refuse.
Give the reader link (`human serve` prints it again) and explain shortly: the user writes or changes human code in the reader and pushes compile; the AI harness gets the event and writes the code.



## The .human file

A `.human` file is a text file with two primitives: text and abstraction links.

An abstraction starts at a line `::: <id>` and stops at a line `:::`. The id is a string, unique in the file. Text outside the blocks is free text.

```
::: 1
the [reader](abs:compiler/cli/human/reader/web.html#main) shows the [file tree](abs:compiler/cli/human/reader/web.html#treePaths)
:::
```

An abstraction link is `[words](abs:<target>)`. Write it with no space between `]` and `(`. A file path starts at the project root.

- `abs:<file>`: a file of the project.
- `abs:<file>#<piece>`: one piece of a file.
- `abs:<name>.human`: a whole `.human` file.
- `abs:<name>.human#<id>`: one abstraction of a `.human` file.
- `abs:<url>`: a URL (RFC 3986) of an abstraction provider.
- `abs:<git repository url>@<branch>`: a git repository, at a branch. The branch is optional.

A piece is:
- `.py`: the name of a function or a class. `Outer.inner` also works.
- `.js`, `.mjs`, `.cjs`, `.ts`: the name of a function or a class.
- `.html`: a function name in a `<script>`, or a tag name that is used once.
- `.md`: the text of a heading.

The hash of an abstraction ignores its links: a link added to words changes no hash, so nothing goes stale when you add links.



## Listening

Once per session, from the project root, start one persistent Monitor on `human watch` with no pipe after it. A filter such as `grep` can hold back the last event until the next one comes.
`human watch` prints every event that is not done, one JSON line each, and then follows the queue.

An event has these fields:
- `seq`: the event number. `human ack <seq>` marks it done.
- `time`: when the compile sent it.
- `kind`: `new`, `edit`, `create`, `delete` or `link changed`.
- `file`: the `.human` file, from the project root. `path`: its absolute path.
- `id`: the abstraction id.
- `old_text`: the text at the last compile (`null` for `new`, `create` and `link changed`).
- `new_text`: the text now (`null` for `delete`).
- `links` (`link changed` only): one object per changed link: `link`, `compiled` (the hash at the last compile), `current` (the hash now), `snapshot` (the target at the last compile, from the project root, or `null` when there is none), `source` (the target now: a project path, or the download in `human/abs/`).
- `target` (`create` only): `<file>#<id>`, the abstraction that the new abstraction links to.
- `maybe_started`: `true` when an earlier session printed the event. The run may be half done: read the code and the `.human` file (for example with `git diff`) before you start it again.

Take the events in order, one at a time.



## Complexity

Before the run, decide the complexity of the event.
- Simple: compile it in this session.
- Large: choose an agent architecture. Use several agents that write, verify and test the compilation, or, in Claude Code, ultracode.



## The run per event

1. **Read the change.**
   - `new`, `edit`, `delete`: read `old_text` and `new_text`. Compare what the old and the new text ask of the program. The new code can add code, remove code, or both.
   - `link changed`: for each link in `links`, run `human fetch <link>`. Then read the diff between the snapshot and the source, for example `diff -ru <snapshot> <source>` (or `git diff --no-index <snapshot> <source>`) from the project root. When `snapshot` is `null`, read the whole source. When the fetch stops on a `locked` link, run `human login <link>`; on a `muted` or `failed` link, tell the user the link and its reason, and do not ack.
   - `create`: the new abstraction links to `target`. Read the target abstraction and the code it links to, and compile the new words over it.
   - `new`, `edit`, `create`: for each remote link (a URL or git link) in `new_text`, run `human fetch <link>`. Then the ack keeps a snapshot of it, and a later `link changed` event has a snapshot to diff against.

2. **Write the code.** Write code with no comments and no docstrings. Every code file must parse. A thing that no file holds yet goes in a new file, anywhere under the root except `human/`.

3. **Link the words.** In the `.human` file, put abstraction links around the words that the code implements: `[words](abs:<file>#<piece>)`. Never change the words: add only the `[`, the `](abs:...)` and nothing else.
   When the run removed or moved code that a link of the event abstraction points at, point the link at the new piece, or remove the link marks and keep the words. Else the ack mutes the link, and the next compile of the file is refused.

4. **Sync.** Run

```bash
human sync <each .human file compiled> <each code file changed> --source <file>#<id>
```

   with the `file` and `id` of the event. For a `delete` event the id is gone from the file: `human sync` skips that `--source` and goes on. `human sync` sends the stale abstractions to a headless `claude` once and writes the answer into the `.human` files. It prints `no stale abstraction` when nothing is stale. Else, for each stale abstraction, it prints `<file>#<id>: kept`, `<file>#<id>: no word changed`, or a diff (`--- <file>#<id>` and a unified diff), and last a `human sync <file>` line for each file it changed.
   Read each diff. Keep or revert each change: to revert, put the old body from the diff back in its `::: <id>` block. For each kept change, run the printed `human sync <file>`, and go on until no stale abstraction is printed.

5. **Ack.** Run `human ack <seq>`. It marks the events up to `<seq>` done, keeps a snapshot of each link target, sets the hash at the last compile to the current hash, and lights the links. The reader removes the compiling mark. It prints `muted: <file>#<id> <link>` for each link whose target is gone: fix that link (step 3).



## Explain code

When the user asks how a file or a piece works, read it and write human code for it: a short flow, one line per step, with abstraction links into the pieces. Show the text in the chat first. Write it into a `.human` file only when the user asks for that.



## Commands

- `human --version`: prints the human version.
- `human init [<folder>] [--port 8010]`: finds the project root that holds `human/human.json`, or makes `human/` in the folder. It writes the file list and the project id, migrates an old `human/` folder, makes `<project folder name>.human` when the project has no `.human` file, and runs `human serve`. Run it again after files are added or removed outside the reader.
- `human serve [<folder>] [--port 8010] [--log]`: starts the human server, or gives the project to the server that runs. It prints the reader link (and the tailnet link when there is one).
- `human fetch <link> [--json]`: prints the path of a local link. For a remote link it downloads the abstraction into `human/abs/` and prints its path, or the path and `cached` when the hash did not change. On a stop it prints `<state>: <reason>`.
- `human login <link> [--iframe] [--json]`: logs in to the site of a locked link with the OAuth device flow. It prints `no login needed`, or `open <url> and write the code <code>`: give that line to the user. It waits until the user approves or the code expires, and saves the token in `~/.human/credentials`. `--iframe` logs in for the iframe of the abstraction.
- `human sync <file> [<file> ...] [--source <file>#<id> ...] [--tries 4]`: finds the changed abstractions and pieces since the last compile, and updates the stale abstractions that link to them with one headless `claude` request. `--source` names the abstractions that the change was written for: they do not go stale. Each file must be in `human/human.json`.
- `human watch [--once]`: prints the events that are not done and follows the queue. `--once` prints the events that wait now and stops.
- `human ack <seq>`: marks the events up to `<seq>` done.
- `human tip <file>.human --id <id> --words <words> --say <text>`: shows a tip in the reader at the words of that abstraction. `human tip --clear` removes it.
- `human skills [--dest claude|droid|shared|all]`: installs the human skills for the AI harness.
- `human update`: installs the newest human.
- `human uninstall`: removes human, its skills and `~/.human`.



## Link states

The reader shows the state of each abstraction link:
- `lit`: the target exists, and its current hash is the hash at the last compile.
- `changed`: the current hash is not the hash at the last compile. A compile sends a `link changed` event.
- `copying`: `human fetch` downloads the target now.
- `muted`: the target is gone: the file is not on disk, the URL answers "not found", or the abstraction id or the piece is not in the file.
- `locked`: the source answers 401. Run `human login <link>`, then `human fetch <link>`.
- `failed`, with a reason:
  - `no answer`: the source gave no answer.
  - `refused`: the source refused.
  - `no human hash`: the answer has no `Human-Hash` header.
  - `unsafe zip`: a path in the zip has `..`, is absolute or is a symlink.
  - `no manifest`: the zip has no `manifest.json` at its root.
  - `download stopped`: the download stopped.
  - `cycle`: the abstraction links make a cycle.

A compile is refused while a link of the file is `muted`, `locked` or `failed`.



## Rules

- Write code with no comments and no docstrings.
- Read and write every file as UTF-8.
- Every code file must parse.
- Never change the user's words in a `.human` file. Add links only.
- Never write a file in `human/`.
- Run `human sync` once per change, and ack an event only when its run is complete.
