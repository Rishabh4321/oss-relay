"""Unit tests for oss-relay.

No network: ``cli.subprocess.run`` is replaced with a fake ``gh`` that routes on
the argv it receives. The tests cover the message/JSON builders, the argument
parser, and the ordering plus safety behaviours of the full push flow.
"""

from __future__ import annotations

import argparse
import base64
import json
import types

import pytest

from oss_relay import __version__, cli


# --------------------------------------------------------------------------- #
# a fake `gh`
# --------------------------------------------------------------------------- #


class FakeGh:
    """Records every argv and answers from a user supplied handler.

    ``handler`` receives the full argv list (``["gh", "api", ...]``) and returns
    either a string (stdout), a ``(returncode, stdout, stderr)`` tuple, or raises
    :class:`cli.GhError`.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[list[str]] = []

    def __call__(self, cmd, input=None, capture_output=None, text=None, encoding=None):
        self.calls.append(list(cmd))
        result = self.handler(list(cmd))
        if isinstance(result, tuple):
            rc, out, err = result
        else:
            rc, out, err = 0, (result or ""), ""
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    # -- assertions helpers ------------------------------------------------ #
    def joined(self) -> list[str]:
        return [" ".join(call) for call in self.calls]

    def api_calls(self) -> list[str]:
        return [j for j in self.joined() if j.startswith("gh api")]


def install_fake_gh(monkeypatch, handler) -> FakeGh:
    fake = FakeGh(handler)
    monkeypatch.setattr(cli.subprocess, "run", fake)
    return fake


def make_inputs(tmp_path, body: bytes = b"hello\r\nworld\r\n"):
    local = tmp_path / "quickstart.rst"
    local.write_bytes(body)
    message = tmp_path / "msg.txt"
    message.write_text("Use style names, not style_id\n\nFixes #993\n", encoding="utf-8")
    pr_body = tmp_path / "body.md"
    pr_body.write_text("The long PR body.", encoding="utf-8")
    return local, message, pr_body


def push_argv(local, message, pr_body, *extra):
    return [
        "push",
        "python-openxml/python-docx",
        "fix/quickstart-style-name",
        "--file",
        f"{local}:docs/user/quickstart.rst",
        "--message-file",
        str(message),
        "--title",
        "Use table style name instead of deprecated style_id",
        "--body-file",
        str(pr_body),
        *extra,
    ]


BRANCH_REF = "repos/Rishabh4321/python-docx/git/refs/heads/fix/quickstart-style-name"


def happy_handler(cmd):
    """A happy-path fake gh: fork, missing branch, no existing PR."""
    argv = cmd[1:]
    joined = " ".join(argv)
    if argv[:2] == ["api", "user"]:
        return "Rishabh4321"
    if "-X POST" in joined and "repos/python-openxml/python-docx/forks" in joined:
        return "Rishabh4321/python-docx"
    if "-X POST" in joined and "/pulls" in joined:
        return "https://github.com/python-openxml/python-docx/pull/1693"
    if "-X PUT" in joined:
        return "newcommitsha123"
    if argv[1] == "repos/python-openxml/python-docx":
        return "master"
    if argv[1] == "repos/python-openxml/python-docx/commits/master":
        return "e4545460deadbeefcafe"
    if argv[1] == BRANCH_REF:
        raise cli.GhError("HTTP 404: Not Found")  # branch does not exist yet
    if argv[1] == "repos/Rishabh4321/python-docx/git/refs":
        return "refs/heads/fix/quickstart-style-name"
    if "contents/docs/user/quickstart.rst?ref=" in joined:
        return "oldblobsha"
    if "pulls?head=" in joined:
        return "null"
    return ""


# --------------------------------------------------------------------------- #
# version
# --------------------------------------------------------------------------- #


def test_version_is_a_string():
    assert isinstance(__version__, str)
    assert __version__


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #


def test_normalize_lf_converts_crlf():
    assert cli.normalize_lf(b"a\r\nb\r\nc") == b"a\nb\nc"


def test_normalize_lf_leaves_lf_alone():
    assert cli.normalize_lf(b"a\nb\n") == b"a\nb\n"


def test_load_file_data_normalizes_by_default(tmp_path):
    path = tmp_path / "f.txt"
    path.write_bytes(b"one\r\ntwo\r\n")
    assert cli.load_file_data(str(path)) == b"one\ntwo\n"


def test_load_file_data_can_skip_normalization(tmp_path):
    path = tmp_path / "f.txt"
    path.write_bytes(b"one\r\ntwo\r\n")
    assert cli.load_file_data(str(path), normalize=False) == b"one\r\ntwo\r\n"


def test_build_commit_message_first_uses_message_file_verbatim():
    text = "Subject line\n\nBody.\n\nFixes #993\n\n"
    assert cli.build_commit_message("Title", 1, text) == "Subject line\n\nBody.\n\nFixes #993"


def test_build_commit_message_later_files_use_title():
    assert cli.build_commit_message("My title", 2, "ignored") == "My title (file 2)"
    assert cli.build_commit_message("My title", 3, "ignored") == "My title (file 3)"


def test_build_content_json_encodes_bytes_and_omits_missing_sha():
    body = cli.build_content_json(b"hello\n", "msg", "my-branch")
    assert body == {
        "message": "msg",
        "content": base64.b64encode(b"hello\n").decode("ascii"),
        "branch": "my-branch",
    }
    assert "sha" not in body


def test_build_content_json_includes_sha_when_updating():
    body = cli.build_content_json(b"x", "msg", "br", sha="oldblobsha")
    assert body["sha"] == "oldblobsha"
    assert base64.b64decode(body["content"]) == b"x"


def test_build_content_json_is_json_serializable():
    body = cli.build_content_json(b"\r\n", "m", "b", "s")
    assert json.loads(json.dumps(body))["sha"] == "s"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("local.rst:docs/local.rst", ("local.rst", "docs/local.rst")),
        ("./a/b.py:src/b.py", ("./a/b.py", "src/b.py")),
        ("C:/work/f.py:docs/f.rst", ("C:/work/f.py", "docs/f.rst")),
        ("C:\\work\\f.py:docs/f.rst", ("C:\\work\\f.py", "docs/f.rst")),
    ],
)
def test_parse_file_arg(value, expected):
    assert cli.parse_file_arg(value) == expected


@pytest.mark.parametrize("value", ["nocolon", "onlyleft:", ":onlyright"])
def test_parse_file_arg_rejects_bad_input(value):
    with pytest.raises(argparse.ArgumentTypeError):
        cli.parse_file_arg(value)


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #


def test_parser_accepts_the_documented_invocation(tmp_path):
    local, message, pr_body = make_inputs(tmp_path)
    args = cli.build_parser().parse_args(push_argv(local, message, pr_body))
    assert args.command == "push"
    assert args.upstream == "python-openxml/python-docx"
    assert args.branch == "fix/quickstart-style-name"
    assert args.files == [(str(local), "docs/user/quickstart.rst")]
    assert args.normalize is True
    assert args.account is None
    assert args.dry_run is False
    assert args.retries == 12
    assert args.func is cli.cmd_push


def test_parser_file_is_repeatable(tmp_path):
    local, message, pr_body = make_inputs(tmp_path)
    args = cli.build_parser().parse_args(
        push_argv(
            local,
            message,
            pr_body,
            "--file",
            f"{local}:docs/other.rst",
        )
    )
    assert len(args.files) == 2
    assert args.files[1][1] == "docs/other.rst"


def test_parser_no_normalize_flips_the_default(tmp_path):
    local, message, pr_body = make_inputs(tmp_path)
    args = cli.build_parser().parse_args(push_argv(local, message, pr_body, "--no-normalize"))
    assert args.normalize is False


def test_parser_account_and_dry_run(tmp_path):
    local, message, pr_body = make_inputs(tmp_path)
    args = cli.build_parser().parse_args(
        push_argv(local, message, pr_body, "--account", "Rishabh4321", "--dry-run")
    )
    assert args.account == "Rishabh4321"
    assert args.dry_run is True


def test_parser_requires_at_least_one_file(tmp_path):
    local, message, pr_body = make_inputs(tmp_path)
    argv = [
        "push",
        "python-openxml/python-docx",
        "br",
        "--message-file",
        str(message),
        "--title",
        "t",
        "--body-file",
        str(pr_body),
    ]
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


def test_parser_requires_a_subcommand():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([])


# --------------------------------------------------------------------------- #
# the push flow (subprocess mocked)
# --------------------------------------------------------------------------- #


def test_push_full_flow_creates_branch_commits_and_opens_pr(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)
    fake = install_fake_gh(monkeypatch, happy_handler)

    rc = cli.main(push_argv(local, message, pr_body))

    assert rc == 0
    calls = fake.api_calls()
    # order of the important steps
    assert calls[0].startswith("gh api user")
    assert any("/forks" in c and "-X POST" in c for c in calls)
    assert any("git/refs -f ref=refs/heads/fix/quickstart-style-name" in c for c in calls)
    assert any("-X PUT repos/Rishabh4321/python-docx/contents/docs/user/quickstart.rst" in c for c in calls)
    assert any(c.startswith("gh api -X POST repos/python-openxml/python-docx/pulls") for c in calls)

    out = capsys.readouterr().out
    assert "[1/5]" in out and "[5/5]" in out
    assert "https://github.com/python-openxml/python-docx/pull/1693" in out


def test_push_normalizes_lf_in_the_committed_body(monkeypatch, tmp_path):
    local, message, pr_body = make_inputs(tmp_path, body=b"a\r\nb\r\n")
    captured = {}

    def handler(cmd):
        if "-X PUT" in " ".join(cmd[1:]):
            # the JSON body is passed via a temp file; read it before it is deleted
            path = cmd[cmd.index("--input") + 1]
            with open(path, "r", encoding="utf-8") as fh:
                captured["body"] = json.load(fh)
            return "sha"
        return happy_handler(cmd)

    install_fake_gh(monkeypatch, handler)
    cli.main(push_argv(local, message, pr_body))

    assert base64.b64decode(captured["body"]["content"]) == b"a\nb\n"
    assert captured["body"]["sha"] == "oldblobsha"
    assert captured["body"]["branch"] == "fix/quickstart-style-name"
    assert captured["body"]["message"].startswith("Use style names")


def test_push_no_normalize_keeps_crlf(monkeypatch, tmp_path):
    local, message, pr_body = make_inputs(tmp_path, body=b"a\r\nb\r\n")
    captured = {}

    def handler(cmd):
        if "-X PUT" in " ".join(cmd[1:]):
            path = cmd[cmd.index("--input") + 1]
            with open(path, "r", encoding="utf-8") as fh:
                captured["body"] = json.load(fh)
            return "sha"
        return happy_handler(cmd)

    install_fake_gh(monkeypatch, handler)
    cli.main(push_argv(local, message, pr_body, "--no-normalize"))
    assert base64.b64decode(captured["body"]["content"]) == b"a\r\nb\r\n"


def test_push_refuses_the_wrong_account(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)
    fake = install_fake_gh(monkeypatch, lambda cmd: "rishabh-s03_infosys")

    rc = cli.main(push_argv(local, message, pr_body, "--account", "Rishabh4321"))

    assert rc == 1
    err = capsys.readouterr().err
    assert "step 1/5" in err
    assert "account guard" in err
    assert "gh auth switch" in err
    # it must not have forked anything
    assert not any("/forks" in c for c in fake.joined())


def test_push_reuses_existing_branch_and_skips_duplicate_pr(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)

    def handler(cmd):
        argv = cmd[1:]
        if argv[1] == BRANCH_REF:
            return "refs/heads/fix/quickstart-style-name"  # branch already there
        if "pulls?head=" in " ".join(argv):
            return "https://github.com/python-openxml/python-docx/pull/1693"
        return happy_handler(cmd)

    fake = install_fake_gh(monkeypatch, handler)
    rc = cli.main(push_argv(local, message, pr_body))

    assert rc == 0
    out = capsys.readouterr().out
    assert "already exists" in out and "reusing" in out
    assert "existing open PR updated" in out
    # no branch create, no new PR
    assert not any("git/refs -f ref=" in c for c in fake.joined())
    assert not any(c.startswith("gh api -X POST repos/python-openxml/python-docx/pulls") for c in fake.joined())


def test_push_dry_run_writes_nothing(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)
    fake = install_fake_gh(monkeypatch, happy_handler)

    rc = cli.main(push_argv(local, message, pr_body, "--dry-run"))

    assert rc == 0
    joined = fake.joined()
    assert not any("/forks" in c and "-X POST" in c for c in joined)
    assert not any("-X PUT" in c for c in joined)
    assert not any(c.startswith("gh api -X POST repos/python-openxml/python-docx/pulls") for c in joined)
    out = capsys.readouterr().out
    assert "dry-run" in out


def test_push_reports_the_step_that_failed(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)

    def handler(cmd):
        if cmd[1:3] == ["api", "repos/python-openxml/python-docx/commits/master"]:
            raise cli.GhError("HTTP 502: Bad Gateway")
        return happy_handler(cmd)


    install_fake_gh(monkeypatch, handler)
    rc = cli.main(push_argv(local, message, pr_body))

    assert rc == 1
    err = capsys.readouterr().err
    assert "step 2/5" in err
    assert "base commit" in err


def test_push_reports_missing_local_file(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)
    install_fake_gh(monkeypatch, happy_handler)
    argv = push_argv(local, message, pr_body)
    argv[4] = f"{tmp_path / 'missing.rst'}:docs/user/quickstart.rst"

    rc = cli.main(argv)

    assert rc == 1
    err = capsys.readouterr().err
    assert "step 4/5" in err
    assert "cannot read" in err


def test_push_rejects_a_malformed_upstream(monkeypatch, tmp_path, capsys):
    local, message, pr_body = make_inputs(tmp_path)
    install_fake_gh(monkeypatch, happy_handler)
    argv = push_argv(local, message, pr_body)
    argv[1] = "not-a-repo"

    rc = cli.main(argv)

    assert rc == 1
    assert "owner/repo" in capsys.readouterr().err


def test_branch_create_retries_until_the_fork_is_ready(monkeypatch):
    attempts = {"n": 0}
    slept: list[float] = []

    def handler(cmd):
        if cmd[2].endswith("/git/refs"):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise cli.GhError("HTTP 409: fork is being created")
            return "refs/heads/br"
        return ""

    install_fake_gh(monkeypatch, handler)
    ref = cli.create_branch("me/repo", "br", "sha", retries=5, delay=0.01, log=lambda _: None, sleep=slept.append)

    assert ref == "refs/heads/br"
    assert attempts["n"] == 3
    assert slept == [0.01, 0.01]


def test_branch_create_gives_up_after_the_retry_budget(monkeypatch):
    def handler(cmd):
        raise cli.GhError("HTTP 404")

    install_fake_gh(monkeypatch, handler)
    with pytest.raises(cli.GhError) as excinfo:
        cli.create_branch("me/repo", "br", "sha", retries=2, delay=0.0, log=lambda _: None, sleep=lambda _: None)
    assert "after 2 retries" in str(excinfo.value)
