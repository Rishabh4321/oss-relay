"""Command line interface for oss-relay.

The whole flow is fork -> branch -> commit file(s) -> open pull request, and
every one of those steps is a GitHub REST API call made through the ``gh`` CLI.
No ``git`` protocol traffic, no token in this process: ``gh`` keeps the token in
its own keyring/credential store and we only ever read its stdout.

The logic here is a productization of two shell scripts that were used to land
real pull requests from a network where the git protocol is blocked (403).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterable, Optional

try:  # normal package import
    from . import __version__
except ImportError:  # pragma: no cover - allows running the file directly
    __version__ = "0.0.0+unknown"


#: Number of numbered steps printed by ``push``. Kept in sync with the
#: ``[n/5]`` progress lines and with the step number in :class:`RelayError`.
TOTAL_STEPS = 5

#: Trailer the contributing account wants on its OSS commits. Kept here so the
#: README and the tool agree, but the tool never edits the user's message file:
#: whatever you put in ``--message-file`` is what gets committed.
DEFAULT_FOOTER = ""


class GhError(RuntimeError):
    """A ``gh`` invocation failed (non-zero exit, or ``gh`` is not installed)."""


class RelayError(RuntimeError):
    """A named step of the push flow failed.

    Carries the step number so the user is told *where* it broke, not just that
    something did.
    """

    def __init__(self, step: int, name: str, detail: str) -> None:
        self.step = step
        self.name = name
        self.detail = detail
        super().__init__(str(self))

    def __str__(self) -> str:  # noqa: D105 - explicit for stable output
        return f"ERROR at step {self.step}/{TOTAL_STEPS} ({self.name}): {self.detail}"


# --------------------------------------------------------------------------- #
# shelling out to gh
# --------------------------------------------------------------------------- #


def run_gh(args: Iterable[str], input_data: Optional[str] = None) -> str:
    """Run ``gh`` with *args* and return stdout with trailing whitespace stripped.

    Raises :class:`GhError` if ``gh`` is missing or exits non-zero.
    """
    cmd = ["gh", *args]
    try:
        proc = subprocess.run(
            cmd,
            input=input_data,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except FileNotFoundError as exc:
        raise GhError(
            "`gh` CLI not found on PATH. Install it from https://cli.github.com "
            "and run `gh auth login` first."
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or "no output"
        raise GhError(f"`gh {_short(args)}` failed: {detail}")

    return (proc.stdout or "").strip()


def _short(args: Iterable[str]) -> str:
    """Render a gh argv for error messages without dumping whole JSON bodies."""
    parts = []
    for arg in args:
        if len(arg) > 80:
            arg = arg[:77] + "..."
        parts.append(arg)
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# pure helpers (unit tested without any network)
# --------------------------------------------------------------------------- #


def normalize_lf(data: bytes) -> bytes:
    """Convert CRLF to LF.

    Windows checkouts with ``core.autocrlf`` rewrite working-tree files to CRLF.
    Committing that byte-for-byte shows up as a whole-file diff, so LF
    normalization is ON by default for text repos.
    """
    return data.replace(b"\r\n", b"\n")


def load_file_data(path: str, normalize: bool = True) -> bytes:
    """Read *path* as bytes, optionally normalizing CRLF to LF."""
    with open(path, "rb") as handle:
        data = handle.read()
    return normalize_lf(data) if normalize else data


def build_commit_message(title: str, index: int, message_file_text: str) -> str:
    """Commit message for file number *index* (1-based).

    The user's ``--message-file`` is used for the first file verbatim (minus a
    trailing newline); later files get a short ``"<title> (file N)"`` message so
    the individual commits stay readable.
    """
    if index == 1:
        return message_file_text.rstrip("\n")
    return f"{title} (file {index})"


def build_content_json(
    data: bytes,
    message: str,
    branch: str,
    sha: Optional[str] = None,
) -> dict:
    """Build the JSON body for ``PUT /repos/{owner}/{repo}/contents/{path}``.

    ``sha`` is the blob sha of the *existing* file on the branch; it must be
    omitted when the file does not exist yet, otherwise the API rejects the
    create.
    """
    body = {
        "message": message,
        "content": base64.b64encode(data).decode("ascii"),
        "branch": branch,
    }
    if sha:
        body["sha"] = sha
    return body


def parse_file_arg(value: str) -> tuple[str, str]:
    """Parse a ``LOCAL:REPO_PATH`` argument into ``(local_path, repo_path)``.

    Split on the *last* colon so Windows absolute paths (``C:/work/f.py``) work.
    Repo paths never contain a colon, so the last colon is the separator.
    """
    if ":" not in value:
        raise argparse.ArgumentTypeError(
            f"expected LOCAL:REPO_PATH, got {value!r} "
            "(example: ./quickstart.rst:docs/user/quickstart.rst)"
        )
    local, repo_path = value.rsplit(":", 1)
    if not local or not repo_path:
        raise argparse.ArgumentTypeError(
            f"expected LOCAL:REPO_PATH with both sides non-empty, got {value!r}"
        )
    return local, repo_path


def read_text(path: str) -> str:
    """Read a UTF-8 text file, raising ``OSError`` with a readable message."""
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


# --------------------------------------------------------------------------- #
# API wrappers
# --------------------------------------------------------------------------- #


def active_account() -> str:
    """The login of the currently authenticated ``gh`` account."""
    return run_gh(["api", "user", "--jq", ".login"])


def branch_exists(fork: str, branch: str) -> bool:
    """True when *branch* already exists on *fork*."""
    try:
        run_gh(["api", f"repos/{fork}/git/refs/heads/{branch}", "--jq", ".ref"])
        return True
    except GhError:
        # A 404 here means "no such branch", which is the normal first-run path.
        return False


def create_branch(
    fork: str,
    branch: str,
    sha: str,
    retries: int,
    delay: float,
    log: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Create ``refs/heads/<branch>`` at *sha*, retrying while the fork warms up.

    A freshly created fork can 404/409 for a while; the original scripts retried
    up to 12 times with a 10 second wait.
    """
    attempt = 0
    while True:
        try:
            return run_gh(
                [
                    "api",
                    f"repos/{fork}/git/refs",
                    "-f",
                    f"ref=refs/heads/{branch}",
                    "-f",
                    f"sha={sha}",
                    "--jq",
                    ".ref",
                ]
            )
        except GhError as exc:
            attempt += 1
            if attempt > retries:
                raise GhError(
                    f"could not create branch {branch!r} on {fork} after "
                    f"{retries} retries (the fork may not be ready yet): {exc}"
                ) from exc
            log(f"      branch create retry {attempt}/{retries} ({exc})")
            sleep(delay)


def file_sha(fork: str, repo_path: str, branch: str) -> Optional[str]:
    """Blob sha of *repo_path* on *branch*, or ``None`` when it does not exist."""
    try:
        return run_gh(
            ["api", f"repos/{fork}/contents/{repo_path}?ref={branch}", "--jq", ".sha"]
        )
    except GhError:
        return None


def commit_file(fork: str, repo_path: str, body: dict) -> str:
    """PUT one file via the contents API and return the new commit sha.

    The JSON body goes through a temp file because ``gh api --input`` avoids the
    Windows argv length limit for larger files.
    """
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    )
    try:
        with handle:
            json.dump(body, handle)
        return run_gh(
            [
                "api",
                "-X",
                "PUT",
                f"repos/{fork}/contents/{repo_path}",
                "--input",
                handle.name,
                "--jq",
                ".commit.sha",
            ]
        )
    finally:
        try:
            os.unlink(handle.name)
        except OSError:  # pragma: no cover - best effort cleanup
            pass


def existing_open_pr(upstream: str, head: str) -> Optional[str]:
    """URL of the open PR for *head* (``owner:branch``), or ``None``."""
    result = run_gh(
        ["api", f"repos/{upstream}/pulls?head={head}&state=open", "--jq", ".[0].html_url"]
    )
    return result if result and result != "null" else None


# --------------------------------------------------------------------------- #
# the push flow
# --------------------------------------------------------------------------- #


def cmd_push(args: argparse.Namespace) -> int:
    upstream = args.upstream
    if "/" not in upstream:
        raise RelayError(1, "input", f"UPSTREAM must be owner/repo, got {upstream!r}")
    repo_name = upstream.split("/", 1)[1]
    branch = args.branch

    # ---- step 1: account guard, fork, default branch --------------------- #
    try:
        account = active_account()
    except GhError as exc:
        raise RelayError(1, "account", str(exc)) from exc

    if args.account and account.lower() != args.account.lower():
        raise RelayError(
            1,
            "account guard",
            f"the active gh account is {account!r}, expected {args.account!r}. "
            f"Run: gh auth switch --hostname github.com --user {args.account}",
        )

    fork = f"{account}/{repo_name}"
    try:
        default_branch = run_gh(["api", f"repos/{upstream}", "--jq", ".default_branch"])
    except GhError as exc:
        raise RelayError(1, "fork", str(exc)) from exc

    print(f"[1/5] account={account} fork={fork} default={default_branch}")
    if args.dry_run:
        print(f"      dry-run: would POST repos/{upstream}/forks (idempotent)")
    else:
        try:
            run_gh(["api", f"repos/{upstream}/forks", "-X", "POST", "--jq", ".full_name"])
        except GhError as exc:
            # The API returns the existing fork too; a failure here is almost
            # always "already exists", which is fine.
            print(f"      fork POST returned: {exc} (assuming it already exists)")

    # ---- step 2: base commit -------------------------------------------- #
    try:
        base_sha = run_gh(["api", f"repos/{upstream}/commits/{default_branch}", "--jq", ".sha"])
    except GhError as exc:
        raise RelayError(2, "base commit", str(exc)) from exc
    print(f"[2/5] base {default_branch} = {base_sha}")

    # ---- step 3: branch (reuse, never delete) ---------------------------- #
    try:
        if branch_exists(fork, branch):
            print(
                f"[3/5] branch {branch} already exists on {fork} - reusing it "
                "(new commits stack on top; never delete a branch that has an open PR)"
            )
        elif args.dry_run:
            print(f"[3/5] dry-run: would create branch {branch} from {base_sha[:7]}")
        else:
            create_branch(fork, branch, base_sha, args.retries, args.retry_delay)
            print(f"[3/5] branch {branch} created on {fork}")
    except GhError as exc:
        raise RelayError(3, "branch", str(exc)) from exc

    # ---- step 4: commit each file (one commit per file) ------------------ #
    try:
        message_text = read_text(args.message_file)
    except OSError as exc:
        raise RelayError(4, "message file", f"cannot read {args.message_file}: {exc}") from exc

    for index, (local, repo_path) in enumerate(args.files, start=1):
        message = build_commit_message(args.title, index, message_text)
        try:
            data = load_file_data(local, normalize=args.normalize)
        except OSError as exc:
            raise RelayError(4, f"file {index}", f"cannot read {local}: {exc}") from exc

        if args.dry_run:
            print(
                f"[4/5] dry-run: would commit {local} -> {repo_path} "
                f"({len(data)} bytes, normalize={args.normalize})"
            )
            continue

        sha = file_sha(fork, repo_path, branch)
        body = build_content_json(data, message, branch, sha)
        try:
            commit_sha = commit_file(fork, repo_path, body)
        except GhError as exc:
            raise RelayError(4, f"file {index} ({repo_path})", str(exc)) from exc
        print(f"[4/5] file {index} committed: {repo_path} -> {commit_sha}")

    # ---- step 5: open the PR, or report the existing one ----------------- #
    head = f"{account}:{branch}"
    try:
        url = existing_open_pr(upstream, head)
    except GhError as exc:
        raise RelayError(5, "pull request lookup", str(exc)) from exc

    if url:
        print(f"[5/5] existing open PR updated: {url}")
        return 0

    if args.dry_run:
        print(f"[5/5] dry-run: would open PR {upstream} {head} -> {default_branch}")
        return 0

    try:
        body_text = read_text(args.body_file)
    except OSError as exc:
        raise RelayError(5, "body file", f"cannot read {args.body_file}: {exc}") from exc

    try:
        pr_url = run_gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{upstream}/pulls",
                "-f",
                f"title={args.title}",
                "-f",
                f"head={head}",
                "-f",
                f"base={default_branch}",
                "-f",
                f"body={body_text}",
                "--jq",
                ".html_url",
            ]
        )
    except GhError as exc:
        raise RelayError(5, "open PR", str(exc)) from exc

    print(f"[5/5] PR: {pr_url}")
    return 0


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oss-relay",
        description=(
            "Contribute to GitHub from locked-down corporate networks: fork, "
            "branch, commit files and open a pull request using only the GitHub "
            "REST API (via the gh CLI). No git protocol traffic."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    push = sub.add_parser(
        "push",
        help="fork -> branch -> commit files -> open PR, entirely through the REST API",
        description=(
            "Fork the upstream repo under the active gh account, create (or "
            "reuse) a branch from the upstream default branch, commit each file "
            "via the contents API, then open a pull request."
        ),
    )
    push.add_argument("upstream", metavar="UPSTREAM", help="upstream repo as owner/repo")
    push.add_argument("branch", metavar="BRANCH", help="head branch name on your fork")
    push.add_argument(
        "--file",
        dest="files",
        metavar="LOCAL:REPO_PATH",
        action="append",
        required=True,
        type=parse_file_arg,
        help=(
            "map a local file to its path in the repo; repeat for each file. "
            "Split on the last colon, so C:/work/f.py:docs/f.rst works."
        ),
    )
    push.add_argument(
        "--message-file",
        required=True,
        help="file with the commit message (used verbatim for the first file)",
    )
    push.add_argument("--title", required=True, help="pull request title")
    push.add_argument("--body-file", required=True, help="file with the pull request body")
    push.add_argument(
        "--account",
        default=None,
        help=(
            "expected active gh account; the push is refused if the active "
            "account differs (prevents committing from an EMU/work account)"
        ),
    )
    push.add_argument(
        "--no-normalize",
        dest="normalize",
        action="store_false",
        help="do not convert CRLF to LF before committing (default: normalize)",
    )
    push.add_argument(
        "--dry-run",
        action="store_true",
        help="run the read-only API calls and print the planned writes, change nothing",
    )
    push.add_argument(
        "--retries",
        type=int,
        default=12,
        help="branch-create retries while a fresh fork warms up (default: 12)",
    )
    push.add_argument(
        "--retry-delay",
        type=float,
        default=10.0,
        help="seconds between branch-create retries (default: 10)",
    )
    push.set_defaults(func=cmd_push, normalize=True)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RelayError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
