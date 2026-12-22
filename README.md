# oss-relay

**Contribute to GitHub from locked-down corporate networks.**

`oss-relay` forks, branches, commits files and opens a pull request using
nothing but the GitHub REST API. It never speaks the git protocol, so it works
on networks where `git clone` / `git push` to github.com are blocked.

It is a productization of two shell scripts that were actually used to land real
pull requests from a locked-down corporate Windows laptop where the git protocol is blocked.

---

## The problem

If you have tried to contribute to open source from a locked-down corporate
network, you have probably hit all of these:

- **`git protocol` to github.com is blocked (HTTP 403).** `git clone`,
  `git fetch`, `git push` — all dead. `api.github.com` still works.
- **Your work account is an EMU (Enterprise Managed User).** EMU accounts
  cannot fork or push to repositories outside the enterprise, so the one account
  that *is* logged in is the one account that cannot contribute.
- **The GitHub website is unusable through Zscaler Browser Isolation.**
  Sign-up flows do not render; you get a title bar and a blank page.
- **The OAuth device flow is blocked.** `github.com/login/device` is not
  reachable, so `gh auth login` interactively does not work either. The only
  workable auth is a Personal Access Token pasted into `gh auth login
  --with-token` on a machine where you can already reach the CLI.

So you have a working `gh` CLI talking to `api.github.com`, a personal account
whose token lives in `gh`'s keyring, and no way to move a commit. `oss-relay`
closes that gap.

## What it does

One command does the whole flow through the REST API:

1. Verifies the **active `gh` account is the one you expect** (so you do not
   accidentally try to fork from an EMU account).
2. **Forks** the upstream repo under that account (idempotent — re-running is
   safe).
3. **Creates a branch** on the fork from the upstream default branch, retrying
   while GitHub finishes creating the fork.
4. **Commits each local file** to that branch via the contents API, with CRLF →
   LF normalization on by default (Windows checkouts rewrite line endings and
   would otherwise produce whole-file diffs).
5. **Opens the pull request** on the upstream repo — or, if an open PR already
   exists for that branch, reports it instead of creating a duplicate.

Every step is printed as `[n/5] …`, and a failure tells you exactly which step
broke:

```
ERROR at step 2/5 (base commit): `gh api repos/.../commits/master --jq .sha` failed: HTTP 502: Bad Gateway
```

## Install

`gh` must already be installed and authenticated (`gh auth status` should show
the account you want to contribute from).

With [pipx](https://pipx.pypa.io/) (recommended):

```console
pipx install git+https://github.com/Rishabh4321/oss-relay
```

With pip:

```console
pip install git+https://github.com/Rishabh4321/oss-relay
```

There are **no Python runtime dependencies** — the tool is standard library only
and shells out to `gh`.

## Usage

This is the real invocation used on 2026-12-23 to open a pull request to
`python-openxml/python-docx`:

```console
oss-relay push python-openxml/python-docx fix/quickstart-style-name \
  --account Rishabh4321 \
  --file ./python-docx/docs/user/quickstart.rst:docs/user/quickstart.rst \
  --message-file pr-msg.txt \
  --title "Use table style name instead of deprecated style_id in Quickstart" \
  --body-file pr-body.md
```

```
[1/5] account=Rishabh4321 fork=Rishabh4321/python-docx default=master
[2/5] base master = e4545460...
[3/5] branch fix/quickstart-style-name created on Rishabh4321/python-docx
[4/5] file 1 committed: docs/user/quickstart.rst -> 9f2c1ab...
[5/5] PR: https://github.com/python-openxml/python-docx/pull/1693
```

Preview first with `--dry-run`: it makes the read-only API calls and prints what
it *would* write, without creating a fork, branch, commit or PR.

### Options

| Option | Meaning |
|---|---|
| `--file LOCAL:REPO_PATH` | Map a local file to its path in the repo. Repeatable. Split on the **last** colon, so `C:/work/f.py:docs/f.rst` works. |
| `--message-file F` | Commit message, used verbatim for the first file. |
| `--title T` | Pull request title (also used for the later per-file commits). |
| `--body-file B` | Pull request body. |
| `--account LOGIN` | Expected active `gh` account. Refuses to run if the active account differs. |
| `--no-normalize` | Do not convert CRLF to LF before committing. |
| `--dry-run` | Read-only preview; change nothing. |
| `--retries N` | Branch-create retries while a fresh fork warms up (default 12). |
| `--retry-delay S` | Seconds between those retries (default 10). |

## How it works

There is no git protocol and no token handling in this process. Every operation
is a `gh api` call, so `gh` supplies the credentials from its own keyring.

| Step | Method and endpoint |
|---|---|
| account guard | `GET /user` |
| fork | `POST /repos/{upstream}/forks` |
| default branch | `GET /repos/{upstream}` (`default_branch`) |
| base commit | `GET /repos/{upstream}/commits/{default_branch}` |
| branch exists? | `GET /repos/{fork}/git/refs/heads/{branch}` |
| create branch | `POST /repos/{fork}/git/refs` |
| current file blob | `GET /repos/{fork}/contents/{path}?ref={branch}` |
| commit file | `PUT /repos/{fork}/contents/{path}` |
| open PR already? | `GET /repos/{upstream}/pulls?head={account}:{branch}&state=open` |
| open PR | `POST /repos/{upstream}/pulls` |

Two details in the contents API drive the design:

- The `PUT` body needs the blob `sha` of the **existing** file to update it, and
  must **omit** `sha` to create a new file. The tool checks first and builds the
  right body.
- The body is written to a temp file and passed via `gh api --input`, which
  avoids the Windows command-line length limit for larger files.

### Safety behaviours

These are not decoration; each one is a bug that was hit for real:

- **Branches are reused, never deleted.** Deleting a fork branch auto-closes its
  pull request on GitHub. If the branch already exists, new commits stack on top
  of it.
- **Duplicate PR guard.** If an open PR already exists for
  `account:branch`, the tool reports its URL and does not open a second one.
- **Account guard.** `--account` refuses to run when the active `gh` account is
  not the one you expect, so a leftover work/EMU login cannot silently try to
  fork.
- **LF normalization by default.** Windows `core.autocrlf` rewrites working-tree
  files to CRLF; committing that byte-for-byte shows up as a whole-file diff.
  Use `--no-normalize` only for repos that genuinely use CRLF.

## Limitations

- **One commit per file.** Each `--file` becomes its own commit (the first uses
  your message file, later ones get `"<title> (file N)"`). There is no
  multi-file atomic commit.
- **Not for binary-heavy workflows.** Files go through the contents API as
  base64, which is fine for source and docs but wasteful for large binaries.
- **No history rewriting.** No force-push, no amend, no rebase, no
  "update branch from upstream". It only appends commits.
- **No branch deletion, merging or issue creation.** It deliberately does the
  minimum needed to open a PR.
- **The account must be able to fork.** An EMU account cannot fork repos outside
  its enterprise; that is a GitHub restriction, not something this tool can
  work around.
- **Repo-level restrictions still apply.** Some repos (for example
  `pallets/jinja`) restrict PR creation to collaborators and return `404` on
  `POST /pulls`. The tool will fail at step 5 with that error; there is nothing
  it can do about it.

## FAQ

**Why not just use SSH?**
The git protocol (SSH and HTTPS git) is blocked by the network — that is the
whole reason this tool exists. `api.github.com` over HTTPS is allowed.

**Why shell out to `gh api` instead of calling the REST API directly?**
So the token never passes through this program. `gh` stores it in the OS keyring
and injects it; `oss-relay` only reads `gh`'s stdout. There is no token in your
shell history, your config or the process arguments.

**Why not the GitHub CLI's own `gh pr create`?**
You can use it, but you still need the fork, the branch and the commit to exist
first, and those are the parts the git protocol normally handles. `oss-relay`
does all four through the API, so nothing depends on git being reachable.

**Why does it normalize line endings by default?**
Because a CRLF rewrite of an entire file is the single most common way this flow
produces a bad PR. Turn it off with `--no-normalize` if the repo really uses
CRLF.

**Can I use it for a repo I already have write access to?**
Yes, though forking is still what it does. If you already have a branch, it
reuses it and appends commits.

**Does it need Python?**
Yes — Python 3.10 or newer, plus the `gh` CLI on `PATH`. Nothing else.

## Verified in production

`oss-relay` (and the two shell scripts it was built from) was used on
**2026-12-23** to open pull requests to **python-openxml/python-docx** from an
locked-down corporate network where the git protocol is blocked — for example
[PR #1693](https://github.com/python-openxml/python-docx/pull/1693), which fixes
deprecated `style_id` lookups in the Quickstart. That is the entire track record:
it is a small tool that does one job on one kind of network.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Rishabh4321.
