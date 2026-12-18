# Aristotle CLI reference

The detail behind the [README](../README.md), in the order you meet it:

1. [Logging in](#logging-in)
2. [What goes up](#what-goes-up)
3. [Referring to a project](#referring-to-a-project), and [archiving one](#archiving-a-project)
4. [Following and waiting](#following-and-waiting)
5. [Results and artifacts](#results-and-artifacts)
6. [Questions](#questions)
7. [Scripts and `--non-interactive`](#scripts-and---non-interactive)
8. [Property statuses](#property-statuses), and [proof coverage](#proof-coverage)
9. [Proxies and private networks](#proxies-and-private-networks)
10. [The update notice](#update-notice)
11. For programs: [JSON output](#json-output), [exit codes](#exit-codes) and [retries](#retries-and-lost-requests)

To check credits before a run: [Checking your balance](#checking-your-balance).

## Logging in

The README's [Log in](../README.md#log-in) shows the login in the browser. Also:

- `aristotle login --no-browser` opens no browser: the page to open is printed either way.
- The code expires after 10 minutes. Ctrl-C stops waiting, and says where to revoke any key Aristotle may have made.
- The CLI checks the key with Aristotle, then stores it, readable only by you, in
  `~/.config/aristotle/credentials.json` (`$XDG_CONFIG_HOME/aristotle` if set, `%APPDATA%\aristotle` on Windows).
  [API keys](https://aristotle.harmonic.fun/keys) lists it under this machine's name, where you can revoke it.
- Once the key is stored, the CLI says who runs started with it are billed to: an organization's name, or your
  personal organization. `submit` says it for each new run, after the project's link. If Aristotle doesn't say within
  10 seconds, the line is left out.
- Logging in this way again replaces the key: once the new one arrives, Aristotle retires the one the last such login
  stored here, if it's yours, whichever organization it was for. A key given with `--api-key`, piped or pasted is never
  retired this way.
- A command that needs a key offers to log in at a terminal, but not with `--json`, `--non-interactive` or
  `questions --answer`, which never read stdin.
- If the server can't approve logins in the browser, `aristotle login` opens API keys for you to create a key, and
  reads it as you paste it, hidden.

| Another way to give a key | What it does |
|---|---|
| `printf '%s\n' "$KEY" \| aristotle login` | Checks and stores a key from stdin, for scripts. |
| `aristotle login --api-key <key>` | Checks and stores that key, which shows in the process list and your shell history. |
| `export ARISTOTLE_API_KEY=<your-key>` | Overrides the stored key, so a logged-in machine still behaves like a build agent. |
| `aristotle --api-key <your-key> submit "My prompt"` | A key for one command, in place of `ARISTOTLE_API_KEY` and the stored key. |

## Checking your balance

```bash
aristotle balance
aristotle balance --json
```

The command reads the organization associated with your API key. Log in first, or provide an existing key with
`ARISTOTLE_API_KEY` or `--api-key`. It does not offer a login, start a run, or start a purchase. Help works offline.

Organization admins see the available balance, free and purchased credits, active-grant amounts, and observation
and expiry times. Active-grant amounts are the credits originally issued, not an extra available balance.
Amounts use the billing page's configured Credit unit and precision. The command prints the conversion and
truncates amounts. Positive amounts below the display precision read `<1`, `<0.1`, or `<0.01`.

Members see an admin restriction and credit status. If an exact balance is unavailable because billing is off or
the account is not initialized, the command also checks credit status. An unknown balance stays unknown, never
zero. Status can be available, low, out of credits, disabled, or unavailable. `disabled` means consumption is not
billed; purchases can still be enabled. Credit status does not guarantee that a run can start.

A balance read or credit status other than unavailable exits 0. Failed reads and unavailable status exit nonzero;
see [Exit codes](#exit-codes). Errors go to stderr. Failed text output leaves stdout empty. `--json` prints a
structured result, except that missing or rejected credentials leave stdout empty and exit 5. JSON keeps exact
small-credit amounts and the returned display configuration. Missing or invalid configuration fails the read.

## What goes up

Without `--project-dir`, `-f` or `-F`, only the prompt goes up, and `submit` warns. A `--wait` without `--json` says so
again in one line when it ends. Unless the prompt includes the code itself or asks Aristotle to design new hardware,
such a run verifies nothing.

`--project-dir` uploads the folder as one compressed archive of at most 100 MB; over that, `submit` says how large it
is and exits 2 before uploading. Each file in it keeps its permissions, but not its modification time or the name and
id of the user and group that own it. The archive leaves out:

| Left out | Named by `submit` | Notes |
|---|---|---|
| `.git`, build output, editor files | No | Aristotle has no use for them. |
| What an ignore rule matches | A tracked file other than a `.lean` one, with the rule and how to upload it | `--include-ignored` uploads these too, such as sources a build generates, but nothing else in this table; `--dry-run` marks what it adds, but `--dry-run --json` doesn't: its `paths` lists those files with the rest. |
| Files named like credentials | Yes | The names `aristotle ci` drops, in any case, such as `.env`, `*.pem` or `.aws/credentials`, and anything in a hidden folder so named, such as `.env/`, or in a folder that holds credentials, such as `.ssh/`. The CI guide's [Security and data handling](aristotle-in-ci.md#security-and-data-handling) lists them all. Names only: a secret inside any other file goes up. |
| Result archives an earlier run saved | Yes | Files named as the CLI saves one, such as the `<project-id>-aristotle.tar.gz` that `submit --wait` and `download` save in the current folder, so a second submit doesn't upload the first one's result. Rename one to upload it. |
| Files whose names aren't UTF-8 | Yes | Aristotle can't take them. Rename one to upload it. |
| Folders it can't list, and what they hold | Yes, but not one that holds credentials, from which nothing goes up anyway | Such as one another user owns at mode `0700`. A file a filelist names in one it can still search, as at mode `0711`, goes up, and that folder isn't named. When nothing else would go up, `submit` stops with exit 2 and names them instead. A file in a folder it can list but not enter stops it with exit 3. |

| Where | Ignore rules |
|---|---|
| In a git repository | Every `.gitignore` that applies, the repository's own included when you submit a subfolder, plus `.git/info/exclude` and your global excludes. Only the repository's `.gitignore` files hold back a tracked file, since the other two are this machine's alone. |
| Elsewhere, in a folder git ignores, or, with a warning, where git isn't installed or refuses the repository, as for a checkout owned by another user | The folder's top-level `.gitignore`. If it can't be read, as when it links into a folder that can't be entered, `submit` stops with exit 2 before anything is sent. |

Lean's build files (`lakefile.lean`, `lakefile.toml`, `lake-manifest.json`, `lean-toolchain`) and `.lake` go up even
when an ignore rule matches them. Some of Lean's build output never does: `.olean` and similar files, `.lake/build/ir`,
`.lake/build/bin`, and mathlib and its packages under `.lake/packages`. Other build output in `.lake`, such as `.a` or
`.dylib` files, goes up. In any folder, no `*.o`, `*.so`, `*.ir` or `*.trace` file goes up. Aristotle doesn't verify
Lean you write: `submit` warns when a `.lean` file other than Lean's build files goes up. A statement Aristotle
published is the exception, which `aristotle ci` checks as a
[`lean` property](aristotle-in-ci.md#lean-statements).

**Verilog sources.** Without a filelist (an `aristotle.f` in the folder, `-f` or `-F`; see
[Verilog build configuration](verilog.md)), if ignore rules leave out every `.v` and `.sv` file, as with Verilog
generated from templates and ignored, `submit` names up to five, each with its `.gitignore` rule where git can say. It
suggests `--include-ignored`, or a filelist, which uploads every file it names, ignored or not. A header, such as a
`.vh` file, isn't a source. If no `.c` or `.rs` file goes up either, there's no code to verify, so `submit` exits 2
before uploading, as `--dry-run` does; otherwise both warn.

**Files with a prompt.** `continue --files PATH...` uploads selected local files when the project is idle. File
arguments are relative to the current directory or absolute. `--project-dir ROOT` determines their paths in the project; it defaults to the current
directory. For example, `--project-dir out --files out/rtl/fifo.sv` sends `rtl/fifo.sv`. Selecting just one file
does not remove its parent directories. Files outside ROOT, also through links, paths containing `..`, duplicate
paths and names that multipart cannot preserve are usage errors (exit 2), checked before any request. Only the selected
files go up; `--send-folder` sends the whole folder instead, as below.

`download --artifact` saves files at their project-relative paths beneath `--destination` (default:
`aristotle-artifacts`). Use that folder as the root when uploading them again. Plain `download` saves the archive
without extracting it or changing its directory structure.

**A folder with a prompt.** `continue --project-dir <dir> --send-folder` sends the whole folder again with the prompt
to an idle project, such as edited sources and new reports:
`aristotle continue <project-id> "Use the new timing reports" --project-dir ./rtl --send-folder --wait`. It picks the
folder's files as `submit` does, `--include-ignored` included, so the files the black boxes of its `aristotle.f` leave
out stay out. Nothing else of that `aristotle.f` applies: it and the files it names go up only as the folder's other
files do, so an ignore rule keeps them out without `--include-ignored`, and it goes up as written, in place of the
project's, even one `submit` generated; `continue` says so when it does. Each file that goes up replaces the project's
file at the same path, even one Aristotle has edited since, or is added; the project's other files stay, and nothing is
deleted. `--dry-run` lists the files that would go up and sends nothing, so it needs no key; with `--json`, it prints
them as one JSON object. Once the prompt is sent, `continue` says how many of them Aristotle applied. This needs a
server that takes a folder with a follow-up: an older one starts the task without the folder, and `continue` then names
the task, with the command that cancels it, and exits 3. `--send-folder` takes no `--files`. Without it, `--project-dir`
is only the root of `--files`' paths, as above, so `continue` exits 2 before any request when neither is given.

**Older projects with tasks.** On an account whose new projects are conversation projects, which Aristotle works on as a
single conversation, without tasks, `continue` to an idle project with tasks makes it a conversation project for good,
as a follow-up in the web app does, and says so. Aristotle copies the project's files before it takes the prompt, which
can take minutes for a large project, so `continue` waits up to 10 minutes for its reply. From then on, the CLI shows
the project's work as one task, whose id is the project's: `aristotle tasks` no longer lists the earlier tasks, which
the web app still shows, and `aristotle show <project-id> --task <task-id>` still shows one. `--no-questions` doesn't
carry over, as Aristotle can ask in a conversation project, and neither does the count of the `--send-folder` files that
Aristotle applied, which `continue` doesn't give, and which `files_applied` leaves `null`. A project whose latest task
hasn't ended takes the prompt as before. When Aristotle refuses the move, for credits, for a task that started
meanwhile, for a project too old to run, or for files that need more disk than a conversation's sandbox holds,
`continue` says the prompt was not sent, with the exit code of the refusal, 6 for credits, as it does for any other
error before the prompt goes in, such as an upload that fails. When the reply is lost, `continue` exits 7 and doesn't
send the prompt again, and an interrupt during the move says the same: check `aristotle tasks <project-id>`, which
lists the prompt once Aristotle has taken it. Until then, whether it lists only the earlier tasks, as while Aristotle
copies the files, or says the project isn't found, as while Aristotle moves the project and records the prompt, the
prompt may still go in, and sending it again could send it twice: if it still doesn't show after a few minutes, look at
the project in the web app.

**Long prompts.** `--prompt-file`, on `submit` and `continue`, reads the prompt from a file, for one too long for the
command line: Linux takes at most 128 KiB in one argument, and fails a longer one before the command starts.
`--prompt-file -` reads a pipe, and refuses a terminal, which would cut a long line short. The file is read as UTF-8,
or as UTF-16 with a byte-order mark, as Windows PowerShell 5.1 writes it, without its trailing newlines:
`aristotle submit --prompt-file prompt.md --project-dir ./rtl --wait`.

## Referring to a project

Wherever a command takes a `<project-id>`, it also takes the project's name or the first 8 or more characters of its
id, as in `aristotle show "FIFO overflow"` or `aristotle download 2fa30605 --destination result.tar.gz`. A full id, or
a name shaped like one, is used as an id, with no extra request. Anything else is looked up among your projects, as an
id prefix (case and dashes don't matter) or an exact name, then as the name in another case. If several match, the
command lists them with their ids and exits 2, doing nothing; if none does, it exits 4. Against an older server, which
can't filter projects by name, and for a name over 2,048 bytes, the lookup searches only your 2,000 most recent
projects. The lookup leaves out [archived projects](#archiving-a-project), but for `unarchive`, which looks among them
alone. When no other project matches, the command says which archived project does and how to unarchive it, or lists the
archived projects that do, and exits 4 either way. If the archived projects can't be listed within 10 seconds, the
message leaves them out.

A name or id prefix finds only your own projects, since names and id prefixes repeat across members of an organization.
A teammate's project takes its full id, as `aristotle list --organization` shows it or the link to it in the web app
gives it. See [Your organization's projects](#your-organizations-projects).

`show --task` and `questions --task` take a task's id or the first 8 or more characters of it (case and dashes don't
matter), which they look up among the project's 2,000 most recent tasks, as in
`aristotle show "FIFO overflow" --task 0a1b2c3d`. If several match, the command lists them with their ids and exits 2;
if none does, it exits 4. A task given to `cancel` is always given in full.

`submit` names a project after its `--project-dir` folder, else after the top module of a block given with `-f` or
`-F` (`block` when the filelists name none), else after its prompt; `--name` gives it another.

A name `aristotle list` cut with `...` to fit the terminal can't be given as shown. Piped, as in
`aristotle list | less`, it prints every name in full, though with its whitespace collapsed to single spaces and any
control character escaped; `--json` gives each name exactly.

At a terminal, `aristotle list` and `aristotle tasks` show the first 8 characters of each id. Where two ids in a table
start with the same 8, they show as many more of each as tell them apart. Piped, they print every id in full, as
`aristotle list` prints names, and so does `aristotle list --archived`, since other commands take an archived project
only by its full id. `--full-ids` shows every id in full at a terminal too, as `--json` does. Against an older server,
a project older than your 2,000 most recent is found only by its full id.

## Archiving a project

`aristotle archive <project-id>` takes a project out of `aristotle list` and out of name and id prefix lookups, and
`aristotle list --archived` lists your archived projects. `aristotle unarchive <project-id>` brings one back, as
sending it a prompt with `continue` does. Other commands take an archived project only by its full id, which
`aristotle list --archived` shows, and its shared link keeps working. Given a name or id prefix no other project has,
they say which archived project matches and how to unarchive it. A project whose run is still going can't be archived:
`archive` says so and exits 4, and once the run ends, or you stop it with `aristotle cancel`, it can be.

## Your organization's projects

Where your organization shares projects between its members, `aristotle list --organization` lists every member's
projects, yours among them, newest first, with an OWNER column: `you` for yours, else the owner's name, or their email
where they have none. It shows each id in full, which every command takes. `--json` gives each project's `read_only`,
`true` for someone else's, and the `owner` of each of those. It takes `--status`, `--archived`, `--limit` and
`--pagination-key` as `aristotle list` does. Where the organization doesn't share projects, or your key is for your
personal organization, or Aristotle doesn't say whether it does, the command says so, lists nothing and exits 4:
`aristotle list` lists your own. The list holds every member's conversation projects too, those Aristotle works on as a
single conversation. An older Aristotle server lists only your own conversation projects, and the command then says on
stderr that other members' are left out: to read a teammate's, pass its full id, as in the link to it in the web app.
It tells such a server by the conversation projects of yours it lists, so it says nothing where it lists none.

Every command that reads a project takes a teammate's by its full id, but only its owner can change it, though an admin
of the organization can also archive, unarchive or delete it. `continue`, `cancel` and `questions --answer` refuse a
teammate's project before sending anything, as `delete` does unless you're an admin, and `rename`, `archive`,
`unarchive`, `share` and `unshare` explain Aristotle's refusal: each says whose project it is, by its owner's initials,
and that you can read it but not change it, and exits 4. An admin's `delete` asks naming the project's owner. Plain
`questions` offers to answer no question of a teammate's project, and says whose it is.

On a teammate's project, `show`, and every other command, suggests only commands you can run: never `continue`, `cancel`
or `questions --answer`. A paused one says that only its owner can resume it, one whose run ended badly names no command
to resume it, and one Aristotle stopped for decisions says that only the project's owner can make them. Where Aristotle
waits for answers, `show` says that only the project's owner can give them, and names
`aristotle questions <project-id>`, which lists them. A `--non-interactive` wait doesn't stop for a teammate's
questions: it follows the run until it ends, or until Aristotle stops to wait for answers, which exits 10 with stdout
holding the project as `show --json` gives it. An admin's `archive` or `delete` of a teammate's project whose run is
still going says that only its owner can stop the run, and `aristotle ci --project` names no `aristotle cancel` for
someone else's run.

## Sharing a project

`aristotle share <project>` makes a project public and prints its link. Anyone with the link can open the project,
signed in or not, and view and download its files, properties and results, but only you can change it or start runs.
`aristotle unshare <project>` makes it private again, so only you, and members of its organization if the organization
shares projects, can open it. Anyone who opened or saved its files while it was public keeps them. The link stays the
same either way, and a run that's going carries on. `aristotle list` marks each public project `yes` under PUBLIC, each
private one `-`, and one Aristotle doesn't say of `?`, and `--json` gives each project's `visibility`. Only a project's
owner can share or unshare it: on a teammate's, the command says whose it is and exits 4. Where Aristotle's answer says
the project is private after `share`, or public after `unshare`, the command says so and exits 4, with nothing on stdout
even with `--json`. Where the answer doesn't say, it warns with the project's page, which shows it, and exits 0.

## Following and waiting

At a terminal, `show` follows a running task until it ends. Piped, as in `show <id> | tail`, it prints the task as it
stands and says how to wait for it, as `--json` does.

While a wait (`submit --wait`, `continue --wait`, or `show` of a running task) follows the task, it shows the task's
status, its project and its newest events. At a terminal it redraws them in place, below what the command printed
before, and leaves its last frame on screen. Piped, in a CI log or under `TERM=dumb`, it prints them once, then each
new event and each change of status or property counts as it comes, and the status again after five minutes with
nothing new. The wait ends with how the task ended and, if the project has properties, a count such as
`Properties: 25 proved · 5 refuted · 0 in progress`.
Once it has seen the task end, unless it is interrupted, it then prints the project's link in the web app and, if the
task completed and the project has properties, the `aristotle properties` command that lists them. At a terminal, when
the task completed in full, not `REVIEW SUGGESTED`, and is the project's latest, it ends with the
`aristotle ci setup --from <project-id>` command, which writes those properties to `aristotle.toml` for `aristotle ci`
to check on every pull request, with `--directory` for a `submit` or `continue` `--project-dir` other than the current
folder. It leaves that out when stdout or stderr isn't a terminal, when Aristotle withdrew every property, after a
`submit` of only a prompt, outside a git repository, and once `aristotle ci` run from that folder finds an
`aristotle.toml`, there or above it up to the repository's top level. If it breaks off or is interrupted before it sees
the task end, or the task fails, is cancelled or runs out of budget, it prints on stderr the command that carries on
the same way:

| The wait | Ended | The command it prints |
|---|---|---|
| `--non-interactive` | Broke off, or was interrupted before it saw the task end | `aristotle show <project-id> --task <task-id> --non-interactive` |
| `submit --wait` or `continue --wait` | Broke off, or was interrupted before it saw the task end | `aristotle show <project-id> --task <task-id> --wait` |
| Any | Task failed, cancelled or out of budget | `aristotle continue <project-id> Continue`, with the wait's `--wait`, `--wait --json` or `--non-interactive` |
| Any, with a `--destination` | Task failed, cancelled or out of budget | `aristotle continue <project-id> Continue`, which takes no `--destination`, then `aristotle show <project-id>` with it |

A task that billing stopped ends `OUT_OF_BUDGET` with a `budget_failure_reason`. The wait prints Aristotle's message
about it, and says when to resume: once credits are bought, in a few minutes when Aristotle couldn't read them, or,
under the free credits' limit of one active project, once no other project of the organization is running.

A conversation project's run that runs out of credits pauses instead, keeping its work, and a wait ends there with
exit 10. The wait and `show` say who ran out: the organization, which needs credits, or the project's owner, at the
monthly credit budget an organization admin set for them, which an admin can raise, or which starts again once the
month ends in UTC. On your own project, they say that you reached your budget. Either way, nothing runs until the
project's owner resumes it. Under `--json`, the task's `out_of_credits_scope` says which: `organization` or `member`.
An older Aristotle server doesn't say, and the CLI words it as the organization's.

The `show` commands keep `--json` and `submit`'s `--destination`. Interrupted after the wait has seen the task finish
and before the result archive is saved, or during the download, `submit` and a `show` with `--destination` say it wasn't
saved, and name the `aristotle download` command that saves it there. `show --wait` waits as `submit --wait` does,
without stopping for Aristotle's questions: at a terminal it offers to answer them, and otherwise Aristotle carries on
without answers after 15 minutes. It saves the result archive to `--destination` if given, and exits on how the task
ended.

## Results and artifacts

A wait that ends saves the result archive, or prints the `aristotle download` command that saves it:

| Wait | Saves the result archive |
|------|--------------------------|
| `submit --wait` or `--non-interactive` | To `--destination`, else into the current folder. |
| `show --wait` or `--non-interactive` | Only to a `--destination`; without one, it prints the command. |
| `continue --wait` or `--non-interactive`, and a plain `show` at a terminal | Never; it prints the command. |

`submit` without a wait ignores `--destination` and warns that it does; 4.0 will refuse it.

`--destination`, on `download`, `submit --wait`, `show --wait` and `show --non-interactive`, is a file to write,
replaced if it exists, or a directory to save into under the archive's own name, such as
`<project-id>-aristotle.tar.gz`. A path ending in `/` is a directory, and missing directories are made.
`submit --wait` checks it, or the current folder without one, before submitting anything, and `show` before sending
any request.

**Artifacts** are files Aristotle linked to a property, such as a refuted property's counterexample trace or a
testbench that reproduces it. `aristotle property` lists them as `Artifacts`, after a conversation project's proof of
the property's negation, as `Proof of negation` as in the web app, then the command that downloads them all into
`aristotle-artifacts`. So that the command pastes the same into any shell on any system, it names only paths of
letters, digits and `_.+-`, with `/` between folders, that every system can save; give any other with `--artifact`
yourself, quoted for your shell.

`download --artifact` saves files by their paths in the project, such as a property's `artifact_paths`, instead of the
archive: `aristotle download <project-id> --artifact sim/trace.vcd --artifact sim/trace_tb.sv`. Each goes at its path
under `--destination`, a folder, by default `aristotle-artifacts` in the current one, keeping its folders and
replacing a file there. Paths are relative, with `/` between folders. These exit 2 before anything is downloaded:

- a `.`, `..` or empty segment, a backslash, a drive or a leading `/`;
- a `.git` folder or a file `HEAD`, in any case, which keeps git from taking the files for a repository;
- on Windows, a name Windows would save otherwise, such as `CON` or a name ending in a dot;
- a path a link in the folder would lead out of it, into a `.git` folder or a git directory, such as a bare
  repository, or to a file `HEAD`; or a folder inside a `.git` folder or a git directory, as named or through links;
- without `--destination`, an `aristotle-artifacts` that is a link: the message says where it leads, and
  `--destination` names another folder.

A path the project has no file at is named, the rest are saved, and the command exits 4. Aristotle sends contents,
not modes, so the files are saved without execute permission, except one that replaces a file, which keeps that
file's mode. Run a script with the interpreter its `#!` line names, as in `bash aristotle-artifacts/sim/run_cex.sh`,
or `chmod +x` it first.

## Questions

Aristotle may ask something part-way through a run, whether or not you wait. It keeps working meanwhile, so skipping
or cancelling a question doesn't stop the run. When it needs an answer, it waits up to 15 minutes, then carries on
without one, leaving what depends on it unverified.

- Until they're answered, in the CLI or the web app, a progress display that redraws in place at a terminal ends with
  `2 questions pending — answer with: aristotle questions <project-id>`. A new question brings back the whole
  pending set.
- The CLI prompts only at an interactive terminal. Piped, redirected or in the background, it prints the questions
  on stderr, followed by that line unless the display redraws in place. Without `--wait`, `submit` and `continue`
  print the `aristotle questions` command.

| Command | What it does |
|---|---|
| `aristotle questions <project-id>` | Lists the task's questions, to answer later or from a terminal that wasn't watching. At a terminal it offers to answer the pending ones; in a script or a CI job it only logs how many are pending. For someone else's project it does neither, and says whose the project is. Once the run has ended, its open questions show as `UNANSWERED`, since no answer can reach Aristotle. |
| `aristotle questions <project-id> --answer <question-id>="Active low" --answer <question-id>=8` | Answers without prompting, by the ids in the `--json` output. Sends nothing unless every id names a question that is still open. |
| `--no-questions`, for a batch run nobody will answer | Aristotle can't ask: it verifies what doesn't need a decision only you can make, leaves the rest unverified, and names the open question in its summary, as when a question gets no answer. On `continue`, it applies only when the prompt starts a new task; a running task keeps its setting, and a project with tasks that the prompt makes a conversation project lets Aristotle ask. |

In the SDK, `Project.create()`, `Project.create_from_directory()` and `Project.ask()` let Aristotle ask unless you pass
`agent_questions_setting=AgentQuestionsSetting.DISABLED`. `aristotle ci` and `aristotle review` never let a run ask;
`aristotle ci setup` does.

## Scripts and `--non-interactive`

`--non-interactive`, on `submit`, `continue` and `show`, waits without ever prompting. When Aristotle asks something,
it stops, prints the questions as one JSON object and exits 10:

```json
{"project_id": "<project-id>", "task": {"agent_task_id": "<task-id>", "status": "IN_PROGRESS", "...": "..."},
 "questions": [{"question_id": "<question-id>", "content": "Is the reset active low?", "suggestions": ["Yes", "No"],
                "...": "..."}]}
```

Answer them, then carry on with the `show --non-interactive` command it prints on stderr, which keeps `submit`'s
`--destination`, so the archive still lands there. A question stays open until the run ends, so that command stops
again, with the same questions, until all are answered. To leave a decision to Aristotle, say so, as in
`--answer <question-id>="Use your best judgment"`. A run submitted without waiting can ask too, and
`show --non-interactive` picks its questions up. Questions `aristotle questions` doesn't list, which some runs ask only
as events that `show` displays, can't be handed back: `--non-interactive` logs them on stderr and waits on.

```bash
aristotle submit "Prove the FIFO never overflows" --project-dir rtl --destination result.tar.gz \
  --non-interactive > run.json
status=$?
while [ "$status" -eq 10 ]; do
  asked=$(jq -c '[.questions[].question_id]' run.json)
  # Read the questions from run.json and decide the answers.
  aristotle questions <project-id> --answer <question-id>="Active low"
  answered=$?
  aristotle show <project-id> --non-interactive --destination result.tar.gz > run.json
  status=$?
  # A refused answer that leaves the same questions open would loop forever.
  if [ "$status" -eq 10 ] && [ "$answered" -ne 0 ] &&
     [ "$(jq -c '[.questions[].question_id]' run.json)" = "$asked" ]; then
    status=$answered
    break
  fi
done
exit "$status"
```

The loop ends when the run does: 0 if the task completed, 1 if it finished without completing the request, with
`run.json` holding the finished run in the command's `--json` shape. Whichever command finished the wait saved the
result archive to `--destination`, and its `result_path` says where (`null` when the project has no files), so the
script needs no `aristotle download`. Any other code is in [the table](#exit-codes). After a 3,
`aristotle show <project-id> --json` tells what happened, and `show --non-interactive` picks a broken-off wait up again.
If `submit` fails after printing `Project created:`, the project exists: resume it rather than submit again.

`delete` asks before it deletes, so without a terminal, and with `--json`, it needs `--yes`.

## Property statuses

The README's [Read the results](../README.md#read-the-results) says what each word `aristotle properties` shows
means. Each comes from the status Aristotle reports, with `IN PROGRESS` and `UNRESOLVED` as the web app shows them:

| Status | `aristotle properties` shows |
|---|---|
| `PROVED` | `PROVED` |
| `REFUTED`: refuted by a counterexample, a proof of the negation, or both | `REFUTED`, with the kind in `EVIDENCE` |
| `IN_PROGRESS`: no verdict yet | `IN PROGRESS` |
| `FAILED`: the run stopped short of it, or its proof no longer checks | `UNRESOLVED`, with the reason |

Every `REFUTED` property requires `evidence`: `COUNTEREXAMPLE` (1), `NEGATION_PROVED` (2) or `BOTH` (3).
`aristotle property` shows the evidence kind separately and the agent's `evidence_message` before `Artifacts`.
The SDK preserves the message as received, including inline Markdown. It normalizes old API responses to this
contract, inferring missing evidence without creating a message. A kind of evidence this version doesn't know shows as
`UNKNOWN`, and as `0` in JSON. A `Declaration` created in Python requires explicit evidence of a known kind.

- A refuted property's failing case is in the run's summary, and the project's files (`aristotle download`) can hold
  a reproducer under `sim/`.
- `--status` takes `REFUTED`, `PROVED`, `IN_PROGRESS`, `UNRESOLVED`, `FAILED` or `ALL`, and repeats.
  `NOT_VERIFIED`, the old name for `UNRESOLVED`, still works. `--status REFUTED` lists every refutation; the filter
  does not select evidence kinds.
- `--sort updated` and `--sort created` list the newest first, and `--sort name` lists by name. `--sort priority`
  lists high, medium and low priority, then any priority this version doesn't know, then the properties Aristotle
  didn't rate, each with the refuted first, then the proved, unresolved and in progress, then by name. The default is
  `priority` where Aristotle rated any of the project's properties, as the web app orders them, and `updated`
  otherwise.
- A priority says how bad it is for the people who ship or run the code if the property doesn't hold, whatever its
  status. Where Aristotle rated any of the project's properties, the table has a `PRIORITY` column: `High`, `Medium`,
  `Low`, or `-` for one it didn't rate. A priority this version doesn't know, such as a new level, shows as sent.
  `aristotle property` shows the priority and Aristotle's reason for it under `Priority`.
- `--created-by you` lists only the properties you asked for, and `--created-by aristotle` those Aristotle proposed.
  `--kind definition` lists the definitions Aristotle wrote as supporting context instead of properties: they're never
  proved or refuted, so it takes no `--status`.
- `aristotle property` takes a name or a declaration id, and looks among properties and definitions both. A name can
  be given as `aristotle properties` shows it: shortened with `...`, or with its escapes, such as `\t` for a tab or
  `\x20` for a space at its end, since the table escapes every character of a name that Python doesn't count
  printable, such as a tab or a zero-width space, and a space at either end. Case and any leading namespace can be
  left out when that's unambiguous. A name that matches several lists them, with their kinds and ids, and exits 2:
  give the full name or the id, or, when a property and a definition share the name, `--kind property` or
  `--kind definition`.
- For a conversation project, `aristotle property` reads the Lean statement from the lines of the property's public
  specification, as the project last published that file, which can lag the property while Aristotle works. It shows
  `-` where those lines aren't one whole declaration, or where the file can't be read. Where the file can't be
  downloaded, or isn't UTF-8 text, it says why on stderr. Otherwise, while a run is going or paused, it warns on stderr
  that the file can lag the property, whether the statement shows or not, or that the download found no
  such file. After a run, it says on stderr why it shows `-` where the file lacks those lines or they aren't one whole
  declaration found once in it, and a project that doesn't hold the file shows `-` with no warning.

## Proof coverage

On a Verilog design, for an account with proof coverage turned on, Aristotle measures how much of the design's source
its proofs use, and the run's summary reports it, as the web app shows it. `aristotle show` prints the summary of a
run that has ended: the latest run's, or with `--task <task-id>`, an id `aristotle tasks` lists, an earlier run's. Code
no proof uses isn't verified at all, so low coverage points to logic that needs a property. High coverage doesn't mean
every behavior is verified, only that the proofs use most of the code.

- No command shows a figure for each property, as the web app doesn't: a property's figure is only an upper bound for
  its own proofs, not the coverage of the design.
- In `--json`, each property still carries that figure as `coverage` ([fields](#json-output)), `null` where there's
  none: one not proved or not measured, and every property of a project in another language. Its `uncovered` is
  Aristotle's own description of what the property doesn't cover, which nothing checks.

## Proxies and private networks

The client honors `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, with an `http://`, `https://`, `socks5://` or `socks5h://`
proxy. Behind a TLS-inspecting proxy, point it at your internal CA bundle with `ARISTOTLE_CA_BUNDLE`,
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` or `SSL_CERT_FILE`. The only host it needs is `aristotle.harmonic.fun`, on
443. The CI guide's [Security and data handling](aristotle-in-ci.md#security-and-data-handling) has the rest.

A refused request, an HTTP 403, reads:

| When | `Error:` line | `Hint:` line |
|---|---|---|
| It lacks Aristotle's JSON error format and goes through a configured proxy | `request blocked by a proxy (403 Forbidden, via proxy.example.com)` | `ask your network admin to allow aristotle.harmonic.fun.` |
| Its source can't be identified | `request refused (403 Forbidden)` | `this may come from a proxy or firewall on your network. Run with --verbose to see the response headers.` |
| Aristotle refuses a project or task the key can't see, or a prompt to a project someone else owns or that is in another organization | `this account can't see or change this project or task (403)` | `check its id. Only the project's owner can send it a prompt, with a key from the project's organization.` |
| Aristotle refuses an answer to someone else's question, or one sent with a key from another organization than the project's | `this account can't answer this question (403)` | `only the project's owner can answer it, with a key from the project's organization.` |
| Aristotle refuses to continue a project of another organization than the key's | `this project isn't in this key's organization (403)` | `continue it with a key from the project's organization.` |
| Any other refusal from Aristotle, such as of the key during login | `this account doesn't have access (403)` | `it may be awaiting approval or no longer in the key's organization. Contact aristotle@harmonic.fun.` |

Commands that look a project or task up by its id report one the key can't see as not found or not accessible instead,
as in `Project <id> not found or not accessible.` So the third and fifth rows' messages show when Aristotle refuses a
change, such as a prompt that `Project.ask()` sends to someone else's project, or to your own with a key from another
organization. `continue` refuses both before sending anything, and says whose the project is. Where Aristotle still
refuses with a 404 a prompt that would make a project with tasks a conversation project, `continue` reads `this account
can't send this project a prompt (404)`, with the third row's hint, then says the prompt was not sent.

On the download of one of a project's files, a 404 that comes as an HTML page, such as a proxy's or a gateway's own,
reads as the first two rows do, with its own status, as in `request refused (404 Not Found)`, since Aristotle's 404
comes as JSON and means the project has no file at that path. `download --artifact`, `aristotle ci` and
`aristotle ci setup` stop on it and exit 4.

`--verbose`, as in `aristotle login --verbose`, adds sanitized response headers and a short excerpt, such as an HTML
page's title. Trusting the corporate CA lets HTTPS connect, but doesn't override the proxy's access policy. A proxy
can return JSON too, so the format is a clue to the source, not proof.

Each request's `User-Agent` header names the client, as in `aristotlelib/3.10.0 (cli; python/3.12; linux)`: the SDK's
version; `cli` for a command, `ci` for `aristotle ci` and `aristotle review`, `action` when the GitHub Action runs
them, or `library` for a Python program; then the Python version and operating system. Nothing else: no arguments,
paths, host or user names, or anything about your projects.

## Update notice

When Aristotle names a newer release of the CLI than yours, a command ends with one line on stderr, such as:

```text
Aristotle CLI 3.8.0 is out (you have 3.7.0). Update with: uv tool upgrade aristotlelib
```

- The command it names matches how the CLI was installed: `uv tool upgrade aristotlelib` after a `uv tool install`
  that names no version or only a lowest one, as `uv tool install "aristotlelib>=3"` does, without an option that can
  hold the CLI back, such as `--constraints`, `--overrides`, `--exclude-newer`, `--resolution lowest`, or an extra
  index without `--index-strategy unsafe-best-match`, since uv reads it before the default one. A release candidate,
  and any other uv tool, gets `uv tool install "aristotlelib>=3.8.0"`, which moves the CLI wherever `uv tool upgrade`
  might not: a version pinned, capped or excluding a release, one such an option holds back, or an install from a
  folder, git or a URL. It installs the CLI afresh, without the `--with` packages and options of the install before.
  After pipx, it's `pipx upgrade aristotlelib`, and otherwise the Python of the CLI's environment, as in
  `/home/you/project/.venv/bin/python -m pip install --upgrade aristotlelib`.
- It shows at most once a day on a machine: `update-notice.json`, beside the credentials file, records when it last
  did. Where that file can't be written, it shows after every command that hears of a newer release.
- A release candidate counts as older than its release. A release older than yours, or the same, shows nothing.
- It never shows for `aristotle ci` or `aristotle review`, or in a CI job, which the CLI tells by `CI` set to anything
  but `0` or `false`, or by the variables of the CI systems it knows, such as Jenkins and Azure Pipelines, which don't
  set `CI`. Nor in the Docker image, which sets `ARISTOTLE_NO_UPDATE_NOTICE=1`, and so in the GitHub Action: that
  variable turns it off anywhere. The Python library never prints it.
- With `--json`, it goes to stderr like any other note, so stdout holds only the JSON. It never changes a command's
  exit code, even where stderr can't take it.
- The CLI reads the release from the `X-Aristotle-Latest-CLI-Version` header of the answers it gets anyway, so the
  notice costs no request.

## JSON output

Every command that returns data takes `--json`: the result goes to stdout as JSON, and nothing else does; progress,
warnings and errors go to stderr.

- A listing's `pagination_key` is the next page's key, as `--pagination-key` takes it, or `null` on the last page.
  It's printed on stderr too, as without `--json`.
- With `--wait`, `submit --json`, `continue --json` and `show --json` wait with no progress display or prompt, then
  print the task as it last stood: finished, or still running if the wait broke off (exit 3). Read `task.status` with
  the exit code.
- A `--json` wait (`submit --wait`, `continue --wait`, `show --wait`, `show --non-interactive`) cut short by Ctrl-C or
  a SIGTERM, such as `timeout` sends, still prints the task as it last stood and exits 130: `property_counts`,
  `requested_counts` and `properties` are null, and `result_path` names the archive only if it was saved first. So its
  output file holds the run's last known state.

| Command | Prints |
|---------|--------|
| `list` | `{"projects", "pagination_key"}` |
| `balance` | `{"status", "unit", "small_credits_per_credit", "decimal_places", "balance", "credit_status", "error"}` |
| `tasks` | `{"project_id", "tasks", "pagination_key"}` |
| `show` | `{"project_id", "project", "task", "web_url", "events", "result_path", "property_counts", "requested_counts", "properties"}` |
| `submit` | `{"project", "task", "web_url", "result_path", "property_counts", "requested_counts", "properties"}` |
| `continue` | `{"project_id", "project", "task", "web_url", "files_applied", "property_counts", "requested_counts", "properties"}` |
| `cancel` | a task |
| `rename` | a project |
| `share`, `unshare` | a project |
| `delete` | `{"project_id", "deleted"}` |
| `archive`, `unarchive` | a project |
| `download` | `{"project_id", "result_path"}` |
| `download --artifact` | `{"project_id", "files", "missing"}` |
| `login` | `{"verification_uri", "user_code", "expires_in"}` while it waits for approval in the browser, then `{"credentials_path", "key_name"}` |
| any `--non-interactive` wait that stops for questions (exit 10) | `{"project_id", "task", "questions"}` |
| `submit` or `continue` whose request may have gone through (exit 7) | `{"outcome": "unknown", "error"}` |
| `submit` or `continue` whose request didn't get through or was refused for too many runs or by billing, or `continue` or `questions --answer` whose lookup failed before anything was sent (exit 3, or 6 when rate limited or out of credits), or `continue` whose move of a project with tasks Aristotle refused or whose upload failed (the error's exit code, 6 for credits) | `{"outcome": "not_processed", "error"}` |
| `questions` | `{"project_id", "task", "questions"}` |
| `properties` | `{"project_id", "declarations", "pagination_key"}` |
| `property` | a declaration |

`balance --json` uses `status`: `available`, `restricted`, or `unavailable`. Its `balance` is null unless an admin
balance was read. Otherwise it contains integer `credits`, `paid_credits`, `free_credits`, and `granted_credits`,
with `observed_at`, nullable `next_expiry_at`, and the API's resolved `credit_display_config`. The `unit` is
`small_credits`; divide each amount by `small_credits_per_credit` to obtain Credits. `decimal_places` is the display
precision. These conversion fields match `credit_display_config` when a balance is read and are null otherwise.
`credit_status` contains the classification when read, otherwise null. A successful status read after an
unavailable exact balance can exit 0 with `status` set to `unavailable`. `error` explains restriction or a failed
read, otherwise it is null. Missing or rejected credentials leave stdout empty, including with `--json`.

| Command | Notes |
|---|---|
| `show` | Waits only with `--wait`, even for a running task. `task`: the one asked for, else the latest (`null` if none). `events`: its latest events, oldest first; none for a finished task unless `--limit` asks. `result_path`: where `--destination`, with `--wait` or `--non-interactive`, saved the result archive: `null` without `--destination`, and otherwise as in `submit`'s. |
| `submit` | `task`: the project's task (`null`, with a warning on stderr, if it couldn't be listed; `--wait` then exits 3, naming the `aristotle show` command that waits for it). `result_path`: where `--wait` saved the result archive; `null` without `--wait`, with nothing to download, when the wait ended first, or when saving failed, which exits 3. |
| `continue` | `task`: the one the prompt went to, new if the project was idle, else the running one it steered; for a conversation project, the project's one task, whose id is the project's. `files_applied`: how many of the files of the folder `--send-folder` sent Aristotle applied; `null` when no folder went up, for a conversation project, and when the server took the prompt without it, which exits 3. |
| `show`, `continue` | `project`: as it stands when printed, after any wait (`null` for `show --task` if it couldn't be fetched). `web_url`: its page in the web app, as in `submit`'s. If an interrupt cut the result short, or the project couldn't be refreshed, its `status` and `latest_run_status` are the latest task's, which the wait kept fresher, unless `show --task` names a finished task, which may be older. |
| `properties` | Reads every page itself, so its `pagination_key` is always `null`, and it prints every match unless `--limit` is given. |
| `download --artifact` | `files`: each file saved, in the order given, with its `artifact_path` in the project and its `saved_path`, where it went. `missing`: the paths with no file, which exit 4. |
| `login` | The first object as soon as it waits for approval, so a program can give a person the page to open (`verification_uri`) and the code to enter there (`user_code`); `expires_in`: the code's life in seconds. The second once the key is stored: `credentials_path`, the file; `key_name`, the key's name on API keys, or `null` for a key given with `--api-key`, piped or pasted, which prints only the second. |
| `questions` | `task` is `null` when the project has none. |

**Properties and counts.** `show`, `submit` and `continue` give the properties as they stand when the result is
printed, after any wait, leaving out any Aristotle withdrew. They come most recently updated first, or for a
conversation project last created first, or in the project's order from a server without the route of its
properties. Each has its
`declaration_id`, `name`, `status` and `failure_reason` as its declaration has them, with `status_name` and
`failure_reason_name`, its `source` and `source_name` (`USER` if you asked for it, `AGENT` if
Aristotle suggested it), its declaration's `evidence`, `evidence_message`, `artifact_paths`, `disproof_paths` and
`coverage`, and its
`outcome`. The `outcome` is the word every command
uses for what the status comes to: `proved`, `refuted` (`REFUTED`), `in_progress` (`IN_PROGRESS`:
no verdict), `unresolved` (`FAILED`: the run stopped first, or the proof no longer checks), or `unknown`
for a status this version of the CLI doesn't know.

| Topic | Detail |
|---|---|
| `property_counts` | Counts only `proved`, `refuted`, `in_progress` and `unresolved`, once the task has ended. Each refutation counts once, including one with both kinds of evidence; evidence stays on each property. Until then, or for a task status this version doesn't know, it's `null`. For `show --task`, it waits for the project's latest task, which can be newer than the one shown. |
| `requested_counts` | Counts the same way, but only the properties you asked for, and is `null` when `property_counts` is. Gate on it when you named the properties, and on `property_counts` for an open-ended run, whose properties may all be Aristotle's. |
| `null` | The counts and `properties` are `null` if the properties couldn't be fetched. For `show --task`, they're also `null` if the project's latest task couldn't be fetched, and `show --json` exits as for the error (3 for a server error, 6 when rate limited), after saving any files it would. |

**Fields.** Timestamps are ISO 8601 in UTC, with a `+00:00` offset, such as `2026-10-11T09:50:21.413442+00:00`, which
Python's `datetime.fromisoformat` reads as an aware datetime. Numeric codes other than `evidence` have their names
in fields with `_name` added, such as `status_name`: `PROVED` beside `status` 3. A numeric code this version doesn't
know is `0`, named `UNKNOWN`. An unknown task status is `UNKNOWN`.

| Record | Fields |
|---|---|
| Project | `project_id`, `name` (`Project.description` in Python, as the API calls it), `status` (1 running, 2 idle) and `status_name`, `latest_run_status` (how its latest run stands or ended, named as a task's `status` is; `null` before its first run), `created_at`, `last_updated`, `has_input`, `has_files`, `archived_at` (when it was archived; `null` unless it's archived), `visibility` (`public` when anyone with its link can view and download it, `private` when only its owner, and members of its organization if the organization shares projects, can; `null` from a server that doesn't say, and for a value this version doesn't know), `read_only` (`true` for a project you can read but not change: someone else's, or your own read with a key from another organization), `owner` (whose project it is, by name, or by email where they have none, where it's someone else's and a list of projects gives it; `null` for yours, and where Aristotle doesn't say, as for a project read by its id). |
| Task | `agent_task_id`, `project_id`, `status` (`QUEUED`, `IN_PROGRESS`, `COMPLETE`, `COMPLETE_WITH_ERRORS`, `OUT_OF_BUDGET`, `FAILED`, `CANCELED`, `PAUSED`, for a conversation project's run paused at a credit check-in or out of credits, or `UNKNOWN`), `budget_failure_reason` (why billing stopped an `OUT_OF_BUDGET` run: 1 your organization ran out of credits, 2 Aristotle couldn't read its credits, 3 free credits allow one active project per organization; `null` when billing didn't stop it, and for someone else's shared project) and `budget_failure_reason_name`, `out_of_credits_scope` (who ran out of credits while a conversation project's run is `PAUSED` out of credits: `organization`, or `member` when the project's owner reached the monthly credit budget an organization admin set for them; `null` otherwise, and from a server that doesn't say), `percent_complete` (deprecated: `null` from current servers; each property's `outcome` in `properties` says how the run stands), `description`, `output_summary`, `file_name`, `created_at`, `started_at` (when the run's job started, shortly before the run reports `IN_PROGRESS`; `null` while it is queued, for a run cancelled before it started, and from a server that doesn't send it, though a run that failed before it started may carry one), `last_updated_at`, `read_only` (someone else's shared project). |
| Event | `event_id`, `agent_task_id`, `event_type` (a number; see `aristotlelib.EventType`) and `event_type_name`, `content`, `explanation`, `file_path`, `suggestions`, `status` (1 complete, 2 sent: a message Aristotle hasn't received yet, or, from an older server, a question awaiting an answer) and `status_name`, `created_at`, `duration_seconds`, `declaration_id`, `declaration_status`. A question Aristotle asks has an `AGENT_QUESTION` (`17`) event, complete from the start, whose `content` only says that it asked one: `aristotle questions --json` has the question and its `state`. `EventType.AGENT_FOLLOW_UP` (`18`) carries a post-run message in `content`, such as a bug-fix offer or an invitation to continue after reaching the time limit. It's informational, and doesn't open the question-answer flow: act on it with a new prompt, through `Project.ask()` or `aristotle continue`. `PROPERTY_ADDED` (`19`), `PROPERTY_MODIFIED` (`20`), `PROPERTY_STATUS_CHANGED` (`21`), `PROPERTY_REMOVED` (`22`), `DEFINITION_ADDED` (`23`), `DEFINITION_MODIFIED` (`24`) and `DEFINITION_REMOVED` (`25`) record a change Aristotle made to a property or definition. Their `content` names it and says what changed, such as `` `Spec.noOverflow`: In progress → Proved ``, and `declaration_id` is the one `properties` and `Declaration` list; it's `null` on every other event. A `PROPERTY_STATUS_CHANGED` event's `declaration_status` is the status it moved to, as a declaration's `status` numbers it; it's `null` on every other event. |
| Question | `question_id`, `event_id`, `project_id`, `agent_task_id` (the task), `content`, `suggestions`, `response`, `state` (`PENDING` while it awaits an answer, `ANSWERED`, `IGNORED` when it closed without one, or, in `questions`, `UNANSWERED` when its run ended first, as the table shows it), `created_at`, `updated_at`, `blocking_since`, `ever_awaited`, `answered_at`, `ignored_at`. |
| Declaration | `declaration_id`, `project_id`, `declaration_type` (1 property, 2 definition) and `declaration_type_name`, `name`, `status` (0 unknown, 1 in progress, 2 refuted, 3 proved, 4 removed, 6 failed) and `status_name`, `failure_reason` (1 out of budget, 2 system error, 3 the proof no longer checks, 4 the run finished without a verdict on it, 5 the run was cancelled, 7 its Lean statement doesn't build) and `failure_reason_name`, `failure_message` (the error that comes with the failure reason, such as Lean's for a statement that doesn't build; null when there is none), `evidence` (0 unknown, 1 `COUNTEREXAMPLE`, 2 `NEGATION_PROVED`, 3 `BOTH`; required for `REFUTED`, otherwise nullable), `evidence_message` (the agent's explanation, preserved as received; it may contain inline Markdown), `source` (1 Aristotle, 2 you) and `source_name`, `filename`, `source_file`, `source_line`, `source_anchor`, `lean_code` (its Lean statement; for a conversation project's property only `property --json` gives it, from its published specification, and every other output and `Project.get_declarations()` leave it `null`), `description`, `artifact_paths` (the paths in the project of the files Aristotle linked to it, such as a counterexample's trace, as `download --artifact` takes them; empty when there are none), `disproof_paths` (for a conversation project's property, the paths of the Lean proofs of its negation, as `download --artifact` takes them; empty for any other), `coverage` (a proved property's [proof coverage](#proof-coverage): `percentage`, the share of the design's source its proofs use, from 0 to 100, to a tenth; `possibly_lower`, `true` when the actual share may be lower than `percentage`, an upper estimate; and `uncovered`, Aristotle's own description of the main parts of the design it doesn't cover, which nothing checks, as Markdown whose links are relative to the project's root, or `null` when not described; `null` for any other property, one not measured, and one this version can't read), `priority` (`high`, `medium` or `low`: how bad it is for the people who ship or run the code if the property doesn't hold, as Aristotle rated it; `null` for a definition, a property recorded before Aristotle rated priority, an account that isn't shown priority, and a priority that isn't text; a value this version doesn't know is emitted as sent and lists after `low` and before the unrated), `priority_reason` (Aristotle's one sentence on what goes wrong if the property doesn't hold; `null` whenever `priority` is), `created_at`, `last_updated`. |

The shapes are the SDK's pydantic models: a program can validate against them, or take their JSON Schema, as with
`aristotlelib.results.TaskSnapshot.model_json_schema(mode="serialization")`, which names every key the output carries,
computed ones such as `outcome` and `status_name` included.

## Exit codes

Every command exits with one of these codes, so a script can tell a failed run from a mistyped id:

| Code | Meaning |
|------|---------|
| 0 | Success. |
| 1 | The task a wait followed (`submit --wait`, `continue --wait`, `show --wait`, a `--non-interactive` run, or a plain `show` at a terminal) finished without completing the request: `OUT_OF_BUDGET`, or `COMPLETE_WITH_ERRORS`, which `--json` gives by name and text output shows as `REVIEW SUGGESTED`, as the web app does. Or the verdicts failed the build: `aristotle ci`'s on its manifest's properties, or `aristotle review`'s when `--fail-on` is `failure` or `no-verdict` ([What your team sees](aristotle-in-ci.md#what-your-team-sees)), a run Aristotle stopped for decisions only you can make included. Or `aristotle ci setup` found no proposed properties to write. |
| 2 | Usage error: a missing or invalid argument, input Aristotle can't take, a project name or id prefix that matches more than one project, a task id prefix that matches more than one of the project's tasks, an `aristotle ci --project` run that isn't of this checkout, or a tracked file that `aristotle ci`, `aristotle review` or `aristotle ci setup` can't read, but not on Windows, where a file another program holds open gives the same error, so it exits 3. |
| 3 | The command couldn't complete: a server or network error outlasted the retries; a task you waited on failed or was cancelled; a wait ended with the task still running; an `aristotle ci` or `aristotle review` run's time budget cut it, whatever `--fail-on` is; an `aristotle ci` run, or an `aristotle review` run when `--fail-on` is `failure` or `no-verdict`, ran out of budget, or billing stopped it, before Aristotle checked its results; a `continue --send-folder` prompt started a task without the folder, on a server that doesn't take one with a follow-up, which `continue` names with the command that cancels it; `aristotle login` checked a key but couldn't store it, or `aristotle logout` couldn't remove the stored one; a key a browser login handed out can't be sent; or an unexpected error. |
| 4 | The project, task, property or question doesn't exist or your key can't see it, no project has that name or id prefix or only archived projects do, no task of the project has that id prefix, or Aristotle refused the action: cancelling a finished task (one already cancelled counts as cancelled), or `questions --answer` for a closed question, an ended run or someone else's project, or `delete` or `archive` of a project whose run is still going. Also a change to someone else's project, which the command or Aristotle refuses, a `share` that Aristotle answers with the project private, or an `unshare` with it public, `list --organization` where your organization doesn't share projects, and `download` of a project with no files yet, or of an `--artifact` it has no file at. |
| 5 | No API key was found, Aristotle rejected it, it can't be sent (whitespace around a key is ignored, and what's left is empty or holds a space, a control character or a non-ASCII character), or `aristotle login` was denied in the browser or its code expired. |
| 6 | Aristotle is rate limiting your account: too many runs in progress or waiting to start, or too many requests at once, even after the retries. The message says which, with Aristotle's limits when it gives them. Retry later; for runs, wait for one of yours to finish, or cancel one. Or an organization doesn't have the credits to start a run: the message names the page to buy them on and, when Aristotle says which, the organization that needs them. Once they're bought, run it again. Or you reached the monthly credit budget an organization admin set for you: the message says so, and that an admin can raise it, not to buy credits. Run it again once an admin has, or once the month ends in UTC. Also an `aristotle ci` or `aristotle review` run still queued when its time budget ran out. |
| 7 | The request may have gone through: its response was lost after Aristotle may have acted on it, so it wasn't sent again, or an earlier copy was still in progress when the retries ran out. Check before sending it again ([Retries and lost requests](#retries-and-lost-requests)). |
| 10 | A `--non-interactive` wait stopped because Aristotle is waiting for answers; stdout holds the questions, or, for a teammate's project, whose questions only its owner can answer, the project as `show --json` gives it. Or a wait ended where a conversation project's run paused, at a credit check-in or out of credits, until its owner resumes it: under `--json` or `--non-interactive`, stdout holds the command's result, with `task.status` `PAUSED`. |
| 130 | Interrupted with Ctrl-C, or ended by SIGTERM. A task you were following keeps running, and the log says how to follow or cancel it, or says how it ended if the wait had seen it end before the interrupt; `aristotle ci` and `aristotle review` cancel their run unless `--on-timeout leave` is set, and `aristotle ci --project` leaves it going unless `--on-timeout cancel` is. A `submit` interrupted after sending its create says the project may exist, which can take a few minutes to show, and how to find and cancel it; one interrupted before says nothing was sent. A `submit --wait`, or a `show` with `--destination`, interrupted once it has seen the task finish and before the result archive is saved, or during the download, says the archive wasn't saved, and names the `aristotle download` command that saves it where the wait would have. `aristotle ci`, `aristotle review` and `aristotle ci setup` interrupted once their create was sent look for the project by the name it was uploaded under for up to 10 seconds, and cancel its run once it starts unless `--on-timeout leave` is set; if they can't find the project, or its run hasn't started, they say how to find and cancel it. |
| 141 | On Linux and macOS: stdout or stderr was closed before everything was written, as by `\| head`. |

`aristotle show` reports a task without judging it: an ended task's status, or that of a running one it prints piped
or with `--json`, doesn't make it exit non-zero. It exits 3 when it stops following a running task before the end,
and any other error with its code above. A `show` that waits exits on how the task ended, as `submit --wait` does:
`show --wait` and `show --non-interactive` always, and a plain `show` once it has followed a task to its end at a
terminal.

## Retries and lost requests

| Case | What the CLI does |
|---|---|
| Too many requests at once (any 429 but the ones for too many runs in progress and for the hourly budget of read-only Lean files), a server error, a proxy's 5xx or SOCKS failure, a dropped connection, a timeout, which includes a connection that isn't open within 25 seconds, as through a proxy that stops answering its handshake or tunnel request, or an answer that isn't Aristotle's, such as a captive portal's or a proxy's page: text, or no content type, that isn't JSON, any other content that isn't JSON where Aristotle answers with JSON, or JSON in a shape this version can't read | Retries, waiting at least as long as `Retry-After` asks, and starts no retry more than 90 seconds after the first attempt, so a request gives up within about two minutes. |
| The reply to an upload | Waits 30 seconds plus the upload's size at 16 KB/s, up to 10 minutes, since its last bytes can still be on their way to Aristotle once written. |
| The reply to a prompt that makes a project with tasks a conversation project | Waits up to 10 minutes, while Aristotle copies the project's files, and doesn't send it again once it may have reached Aristotle, which would copy them again: `continue` exits 7, as below. |
| A server certificate this machine doesn't trust | Doesn't retry. |
| The account's hourly budget of read-only Lean files used up (429, `read_only_file_budget`) | Doesn't retry: `aristotle ci` exits 6 with Aristotle's message, or 2 for a run that lists more files than an hour's budget admits, which the 429 tells by having no Retry-After, and `Project.create()` raises `AristotleAPIError`. |
| An outage while a wait (`--wait`, `--non-interactive`, `show`) follows a live run | Rides it out for up to 10 minutes, reconnecting every 30 seconds at most, then stops, saying why, while the run goes on. It says once that the connection failed and once that it's back. |

Each process starts at most five requests a second, which keeps a script polling through the SDK under Aristotle's
per-second limit. That limit counts every request from your account, so commands run side by side can still exceed
it, and then lean on the retries.

**A request that may have gone through.** `submit`, `continue` and answers are sent again only when Aristotle can't
have acted on them. When one may have gone through, the command exits 7 and says so, and `submit --json` and
`continue --json` print `{"outcome": "unknown", "error": "<what failed>"}`. Check, and send it again only if it didn't
go through:

| After | Look in |
|---|---|
| `submit` | `aristotle list`, for a project newer than the command, which may take a few minutes to show up; after a `submit --name`, `aristotle show -- <name>`, where an older project of that name would show too |
| `continue` | `aristotle tasks <id>`; a prompt that moves an older project goes in once Aristotle has copied its files, and until it shows there its outcome is unknown, so don't send it again, as the paragraph on older projects with tasks says |
| an answer | `aristotle questions <id> --json`, where an answered question has `response` set |

The rest handle it themselves:

| Command | When its request may have gone through |
|---|---|
| `cancel` | It's sent again like a read, since cancelling twice cancels once. If it still fails, or Aristotle refuses it, `cancel` reads the task, and a task that reads cancelled counts as cancelled. |
| `aristotle ci`, `aristotle review` | They look for the run themselves and follow it, and exit 7 only when they can't find a run that started. |
| `aristotle login` | When an answer that may have held the key is lost, the next answer decides, since Aristotle hands a key out once: one saying it's still waiting carries on, and anything but a denial exits 7. A key Aristotle made then shows on API keys, named after the machine, to revoke before logging in again. |

**A request that didn't get through.** When no attempt got through, because no connection opened, the HTTP library
refused to send the request, or Aristotle refused each as too many requests at once or because it couldn't read your
organization's credits, nothing was done. When Aristotle refused it for too many runs in progress, for credits or while
your organization is still setting up, no run was started and no prompt sent. Either way the command says so: it exits
3, or 6 for too many requests or runs and for credits, and `submit --json` and `continue --json` print
`{"outcome": "not_processed", "error": "<what failed>"}`. `continue` and `questions --answer` do the same when a lookup
they make first, such as the project's, fails with no response, one it can't read, a server error or too many requests
at once. Then the same command is safe to run again, but for a project with tasks that Aristotle refused to make a
conversation project because it's too old to run or its files need more disk than a conversation's sandbox holds, which
is refused again. Otherwise `questions --answer` sends each answer on its own, so send again only those whose error says
they weren't answered.
