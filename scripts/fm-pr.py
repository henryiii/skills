#!/usr/bin/env python3
"""Commit, push, and open a PR, with Apple Foundation Models or Ollama.

Follows the branch-and-pr skill, but the model only fills in text fields; this
script runs all commands. Requires git, gh, and either Apple's fm command or local Ollama.

WARNING: This is experimental!
"""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
from functools import cached_property
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any, Protocol

TYPES = ("feat", "fix", "docs", "refactor", "perf", "test", "ci", "style", "chore")
PROTECTED = re.compile(r"main|master|develop|stable|v\d.*|release.*|.*\.x")
GENERATED = ("*.lock", "*.lock.*", "*-lock.*", "go.sum", "*.min.js", "*.min.css", "*.svg")

# Tokens of diff per request. The on-device context is about 8k in total.
BUDGET = {"system": 6000, "pcc": 24000}
MIN_BUDGET = 1000
MAX_CHUNKS = 12
MAX_TITLE = 72
MAX_ID = 40
MAX_LINE = 500
MAX_STATS = 40

NOTICE = ":robot: _AI text below_ :robot:"

INSTRUCTIONS = """\
You write pull request metadata from a git diff. In the diff, lines starting with
"+" were added and lines starting with "-" were removed.

summary: what the change does, under 60 characters, no type prefix. Start with a plain
verb: "add", not "adds" or "added". Name the thing that changed.
type: feat adds or changes behavior for users; fix corrects a bug; docs is only
documentation; test is only tests; ci is only CI configuration; refactor keeps
behavior the same; chore is minor maintenance.
id: two to four words in kebab-case that identify the change.
description: one to three short, plain sentences on what changed, and why if the
author gives a reason. No test plan, no checkboxes, no praise.

State only what the input shows. Do not guess a reason."""

CHUNK_INSTRUCTIONS = """\
Summarize this part of a git diff in one to three short, plain sentences. Name the
files, functions, and options that changed. State only what the diff shows."""

SCHEMA = {
    "title": "PullRequest",
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "type": {"type": "string", "enum": list(TYPES)},
        "id": {"type": "string"},
        "description": {"type": "string"},
    },
    "x-order": ["summary", "type", "id", "description"],
    "required": ["summary", "type", "id", "description"],
    "additionalProperties": False,
}


class Error(Exception):
    pass


class ContextSizeError(Error):
    pass


def run(
    *cmd: str, stdin: str | None = None, env: dict[str, str] | None = None, check: bool = True
) -> str:
    try:
        result = subprocess.run(
            cmd,
            check=False,
            input=stdin,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise Error(f"`{cmd[0]}` not found") from None
    if check and result.returncode:
        message = result.stderr.strip() or result.stdout.strip()
        raise Error(f"`{shlex.join(cmd[:3])}` failed: {message}")
    return result.stdout


def git(*args: str) -> str:
    return run("git", *args).rstrip("\n")


def log(message: str) -> None:
    print(message, file=sys.stderr)


# --- Text fields -----------------------------------------------------------


@dataclasses.dataclass
class Fields:
    type: str
    scope: str
    id: str
    summary: str
    description: str

    def __post_init__(self) -> None:
        self.type = self.type.strip()
        self.scope = self.scope.strip()
        slug = re.sub(r"[^a-z0-9]+", "-", self.id.lower()).strip("-")
        if len(slug) > MAX_ID:
            slug = slug[: MAX_ID + 1].rpartition("-")[0] or slug[:MAX_ID]
        self.id = slug
        summary = " ".join(self.summary.split()).rstrip(".")
        summary = re.sub(
            rf"^({'|'.join(TYPES)})(\([^)]*\))?!?:\s*", "", summary, flags=re.IGNORECASE
        )
        if summary[:1].isupper() and summary[1:2].islower():
            summary = summary[0].lower() + summary[1:]
        self.summary = summary
        self.description = quote_mentions(self.description.strip())

    @property
    def title(self) -> str:
        scope = f"({self.scope})" if self.scope else ""
        return f"{self.type}{scope}: {self.summary}"

    def problems(self) -> list[str]:
        found = []
        if self.type not in TYPES:
            found.append(f"type must be one of: {', '.join(TYPES)}")
        if not self.id:
            found.append("id must be a short kebab-case name for the change")
        if not self.summary:
            found.append("summary is empty")
        elif len(self.title) > MAX_TITLE:
            found.append(f"title is {len(self.title)} characters, the limit is {MAX_TITLE}")
        if not self.description:
            found.append("description is empty")
        return found


def quote_mentions(text: str) -> str:
    """Put @names in backticks, so that GitHub does not notify anyone."""
    parts = text.split("`")
    parts[::2] = [re.sub(r"(?<!\w)@[\w/-]+", r"`\g<0>`", part) for part in parts[::2]]
    return "`".join(parts)


def wrap(text: str) -> str:
    return "\n".join(
        textwrap.fill(
            line,
            72,
            subsequent_indent="  " if line.startswith(("- ", "* ")) else "",
            break_long_words=False,
            break_on_hyphens=False,
        )
        for line in text.splitlines()
    )


# --- Diff ------------------------------------------------------------------


@dataclasses.dataclass
class FileDiff:
    path: str
    text: str

    @property
    def generated(self) -> bool:
        name = self.path.rpartition("/")[2]
        return any(fnmatch.fnmatch(name, pattern) for pattern in GENERATED)

    @property
    def stat(self) -> str:
        _, _, hunks = self.text.partition("\n@@")
        lines = hunks.splitlines()[1:]
        added = sum(line.startswith("+") for line in lines)
        removed = sum(line.startswith("-") for line in lines)
        note = " (generated, diff not shown)" if self.generated else ""
        return f"{self.path} +{added} -{removed}{note}"


def get_diff(*args: str) -> list[FileDiff]:
    config = ("core.quotePath=false", "diff.noprefix=false", "diff.mnemonicPrefix=false")
    text = git(
        *(arg for item in config for arg in ("-c", item)),
        *("diff", "--no-color", "--no-ext-diff", "--no-relative", "--submodule=short", "-M"),
        *args,
        "--",
    )
    return split_diff(text)


def split_diff(text: str) -> list[FileDiff]:
    files = []
    for part in re.split(r"^(?=diff --git )", text, flags=re.MULTILINE):
        if not part.strip():
            continue
        header = part.partition("\n@@")[0]
        match = (
            re.search(r"^\+\+\+ b/(.*)$", header, re.MULTILINE)
            or re.search(r"^--- a/(.*)$", header, re.MULTILINE)
            or re.search(r"^diff --git .* b/(.*)$", header, re.MULTILINE)
        )
        files.append(FileDiff(match[1].strip() if match else "unknown", part))
    return files


def make_chunks(files: list[FileDiff], max_chars: int) -> list[str]:
    """Pack whole files together; split a file only if it is too large alone."""
    chunks: list[str] = []
    current = ""
    for file in files:
        if len(current) + len(file.text) <= max_chars:
            current += file.text
            continue
        if current:
            chunks.append(current)
        if len(file.text) <= max_chars:
            current = file.text
            continue
        current = ""
        for line in file.text.splitlines(keepends=True):
            short = line if len(line) <= MAX_LINE else line[:MAX_LINE] + "\n"
            if len(current) + len(short) > max_chars:
                chunks.append(current)
                current = f"(continued) {file.path}\n"
            current += short
    if current:
        chunks.append(current)
    return chunks


# --- Model -----------------------------------------------------------------


class Model(Protocol):
    @property
    def budget(self) -> int: ...

    @property
    def label(self) -> str: ...

    def max_chars(self, sample: str, budget: int) -> int: ...

    def respond(
        self, instructions: str, prompt: str, schema: dict[str, Any] | None = None
    ) -> str: ...


@dataclasses.dataclass
class AppleModel:
    name: str

    @property
    def budget(self) -> int:
        return BUDGET[self.name]

    @property
    def label(self) -> str:
        """Use the installed model name in the trailer when available."""
        if self.name == "system":
            # This exits with an error if any model is unavailable.
            models = self._fm("models", check=False)
            match = re.search(r"\bsystem\s+\(([^)]+)\)", models)
            if match:
                return "fm:" + match[1].replace(" ", "-")
        return f"fm:{self.name}"

    def max_chars(self, sample: str, budget: int) -> int:
        count = self._fm("count-tokens", "--quiet", stdin=sample)
        if not count.strip().isdigit() or not int(count):
            raise Error("invalid token count from fm")
        return budget * len(sample) // int(count)

    def respond(self, instructions: str, prompt: str, schema: dict[str, Any] | None = None) -> str:
        if schema is None:
            return self._respond(instructions, prompt)
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as file:
            json.dump(schema, file)
            file.flush()
            return self._respond(instructions, prompt, "--schema", file.name)

    def _respond(self, instructions: str, prompt: str, *options: str) -> str:
        cmd = ["respond", "--model", self.name, "--no-stream", "--greedy", *options]
        if self.name == "system":
            cmd += ["--guardrails", "permissive-content-transformations"]
        try:
            return self._fm(*cmd, "--instructions", instructions, stdin=prompt).strip()
        except Error as exc:
            if "context size" in str(exc):
                raise ContextSizeError(str(exc)) from None
            raise

    @staticmethod
    def _fm(*args: str, stdin: str | None = None, check: bool = True) -> str:
        return run("fm", *args, stdin=stdin, env={**os.environ, "NO_COLOR": "1"}, check=check)


@dataclasses.dataclass
class OllamaModel:
    name: str

    @cached_property
    def context_limit(self) -> int:
        info = self._request("/api/show", {"model": self.name}).get("model_info") or {}
        architecture = info.get("general.architecture")
        size = info.get(f"{architecture}.context_length")
        if isinstance(size, int) and size > 0:
            return min(size, 65536)
        log(f"Warning: Ollama did not report the context for {self.name}. Using 4096 tokens.")
        return 4096

    @property
    def reserve(self) -> int:
        return min(2048, self.context_limit // 2)

    @property
    def budget(self) -> int:
        return self.context_limit - self.reserve

    @property
    def label(self) -> str:
        return f"ollama:{self.name}"

    def max_chars(self, sample: str, budget: int) -> int:
        # Approximate two bytes per token for code.
        return 2 * budget * len(sample) // len(sample.encode())

    def respond(self, instructions: str, prompt: str, schema: dict[str, Any] | None = None) -> str:
        # Round up to 4K blocks to avoid resizing for small prompt changes.
        needed = (len(prompt.encode()) + 1) // 2 + self.reserve
        num_ctx = min(self.context_limit, (needed + 4095) // 4096 * 4096)
        payload: dict[str, Any] = {
            "model": self.name,
            "system": instructions,
            "prompt": prompt,
            "stream": False,
            "think": False,
            "options": {"temperature": 0, "num_ctx": num_ctx},
        }
        if schema:
            payload["format"] = schema
        data = self._request("/api/generate", payload)
        if not isinstance(data.get("response"), str) or not data["response"].strip():
            raise Error("empty response from Ollama")
        return data["response"].strip()

    def _request(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        server = HTTPConnection("127.0.0.1", 11434, timeout=300)
        try:
            server.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            response = server.getresponse()
            data = json.loads(response.read())
        except (OSError, HTTPException, ValueError) as exc:
            raise Error(f"cannot get a response from local Ollama: {exc}") from exc
        finally:
            server.close()
        if not isinstance(data, dict):
            raise Error("invalid response from Ollama")
        if response.status != 200 or "error" in data:
            message = str(data.get("error", response.reason))
            if "context length" in message.lower():
                raise ContextSizeError(message)
            raise Error(f"Ollama: {message}")
        return data


def parse_model(value: str) -> Model:
    provider, _, name = value.partition(":")
    if provider == "fm" and name in BUDGET:
        return AppleModel(name)
    if provider == "ollama" and name and not any(c.isspace() for c in name):
        return OllamaModel(name)
    raise argparse.ArgumentTypeError("expected fm:system, fm:pcc, or ollama:NAME")


def generate(
    model: Model, files: list[FileDiff], context: str, forced_type: str | None, scope: str
) -> Fields:
    budget = model.budget
    while True:
        try:
            return generate_with_budget(model, files, context, forced_type, scope, budget)
        except ContextSizeError:
            budget //= 2
            if budget < MIN_BUDGET:
                raise
            log(f"Too large for the model, retrying with {budget} tokens per request")


def generate_with_budget(
    model: Model,
    files: list[FileDiff],
    context: str,
    forced_type: str | None,
    scope: str,
    budget: int,
) -> Fields:
    stats = [file.stat for file in files]
    if len(stats) > MAX_STATS:
        stats = [*stats[:MAX_STATS], f"and {len(stats) - MAX_STATS} more files"]
    context += "\nChanged files:\n" + "\n".join(stats) + "\n"

    shown = [file for file in files if not file.generated]
    diff = "".join(file.text for file in shown)
    # Counting a sample gives a characters-per-token ratio without a call per file.
    sample = diff[:20000]
    max_chars = model.max_chars(sample, budget) if sample else 0

    if len(diff) <= max_chars:
        prompt = f"{context}\nDiff:\n{diff}"
    else:
        chunks = make_chunks(shown, max_chars)
        if len(chunks) > MAX_CHUNKS:
            log(f"Warning: the model reads only {MAX_CHUNKS} of {len(chunks)} parts of this diff")
            chunks = chunks[:MAX_CHUNKS]
        notes = []
        for i, chunk in enumerate(chunks, 1):
            log(f"Summarizing part {i} of {len(chunks)}...")
            notes.append("- " + model.respond(CHUNK_INSTRUCTIONS, chunk))
        prompt = f"{context}\nSummaries of the parts of the diff:\n" + "\n".join(notes)

    log("Writing the PR text...")
    fields = ask_fields(model, prompt, forced_type, scope)
    if problems := fields.problems():
        feedback = f"{prompt}\n\nA previous answer was rejected: {'; '.join(problems)}."
        fields = ask_fields(model, feedback, forced_type, scope)
    return fields


def ask_fields(model: Model, prompt: str, forced_type: str | None, scope: str) -> Fields:
    answer = model.respond(INSTRUCTIONS, prompt, SCHEMA)
    try:
        data = json.loads(answer)
        return Fields(
            type=forced_type or data["type"],
            scope=scope,
            id=data["id"],
            summary=data["summary"],
            description=data["description"],
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Error(f"the model did not return valid fields: {answer[:500]}") from None


# --- Review ----------------------------------------------------------------


def edit(fields: Fields, name: str) -> Fields:
    text = (
        f"type: {fields.type}\nscope: {fields.scope}\nid: {fields.id}\n"
        f"summary: {fields.summary}\n\n{fields.description}\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, name)
        path.write_text(text, encoding="utf-8")
        editor = git("var", "GIT_EDITOR")
        # Git also runs the editor through the shell, so it can contain arguments.
        if subprocess.run(["sh", "-c", f'{editor} "$1"', "sh", str(path)], check=False).returncode:
            log("The editor failed, keeping the text")
            return fields
        header, _, description = path.read_text(encoding="utf-8").partition("\n\n")
    values = {}
    for line in header.splitlines():
        key, _, value = line.partition(":")
        values[key.strip()] = value.strip()
    return Fields(
        type=values.get("type", ""),
        scope=values.get("scope", ""),
        id=values.get("id", ""),
        summary=values.get("summary", ""),
        description=description,
    )


# --- GitHub ----------------------------------------------------------------


@dataclasses.dataclass
class Repo:
    remote: str
    slug: str
    default_branch: str
    can_push: bool
    parent: str

    @property
    def owner(self) -> str:
        return self.slug.partition("/")[0]


def view_repo(remote: str) -> Repo:
    keys = "nameWithOwner,defaultBranchRef,viewerPermission,parent"
    data = json.loads(run("gh", "repo", "view", git("remote", "get-url", remote), "--json", keys))
    parent = data["parent"]
    return Repo(
        remote=remote,
        slug=data["nameWithOwner"],
        default_branch=data["defaultBranchRef"]["name"],
        can_push=data["viewerPermission"] in {"ADMIN", "MAINTAIN", "WRITE"},
        parent=f"{parent['owner']['login']}/{parent['name']}" if parent else "",
    )


def find_push_repo(target: Repo, remotes: list[str], user: str) -> Repo:
    """Prefer the user's fork, then the target repo."""
    if target.owner.lower() == user.lower():
        return target
    for remote in remotes:
        url = git("remote", "get-url", remote)
        if remote != target.remote and re.search(rf"[:/]{re.escape(user)}/", url, re.IGNORECASE):
            repo = view_repo(remote)
            if repo.parent.lower() == target.slug.lower():
                return repo
    if target.can_push:
        return target
    raise Error(f"no push access to {target.slug}, and no remote for a fork owned by {user}")


def open_pr_url(target: Repo, push: Repo, branch: str) -> str | None:
    cmd = ("gh", "pr", "list", "--repo", target.slug, "--head", branch, "--state", "open")
    for pr in json.loads(run(*cmd, "--json", "url,headRepositoryOwner")):
        if (pr["headRepositoryOwner"] or {}).get("login", "").lower() == push.owner.lower():
            return pr["url"]
    return None


def new_branch_name(user: str, fields: Fields, remote: str) -> str:
    name = base = f"{user}/{fields.type}/{fields.id}"
    refs = git("ls-remote", "--heads", remote, f"refs/heads/{base}*")
    taken = {line.split("\t")[-1] for line in refs.splitlines()}
    count = 1
    while f"refs/heads/{name}" in taken or git("branch", "--list", name):
        count += 1
        name = f"{base}-{count}"
    return name


# --- Main ------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Commit staged changes, push, and open a PR, with text from Apple Foundation Models or Ollama."
    )
    parser.add_argument(
        "-m", "--message", default="", help="Reason for the change, given to the model"
    )
    parser.add_argument(
        "-a", "--all", action="store_true", help="Commit all changes to tracked files"
    )
    parser.add_argument("-t", "--type", choices=TYPES, help="Set the conventional commit type")
    parser.add_argument("-s", "--scope", default="", help="Set the conventional commit scope")
    parser.add_argument("-B", "--base", help="Base branch for the PR (default: the default branch)")
    parser.add_argument(
        "--model",
        type=parse_model,
        metavar="{fm:system,fm:pcc,ollama:NAME}",
        default="fm:system",
        help="fm:system runs on-device (default), fm:pcc uses Apple's Private Cloud Compute, "
        "ollama:NAME uses local Ollama",
    )
    parser.add_argument("--ready", action="store_true", help="Open the PR as ready, not as a draft")
    parser.add_argument("-n", "--dry-run", action="store_true", help="Show the text, then stop")
    parser.add_argument("-y", "--yes", action="store_true", help="Do not ask for confirmation")
    return parser.parse_args()


@dataclasses.dataclass
class State:
    """The repository before the review."""

    current: str
    head: str
    diff_args: tuple[str, ...]
    changes: list[FileDiff]
    commits: list[str]
    merge_base: str
    base: str
    needs_branch: bool
    user: str
    target: Repo
    push: Repo


def collect(args: argparse.Namespace) -> State:
    current = git("branch", "--show-current")
    remotes = git("remote").splitlines()
    remote = next((name for name in ("upstream", "origin") if name in remotes), None)
    if remote is None:
        raise Error("no remote named upstream or origin")

    head = git("rev-parse", "HEAD")
    diff_args = () if args.all else ("--cached",)
    changes = get_diff(*diff_args, head)

    target = view_repo(remote)
    needs_branch = (
        not current or current == target.default_branch or bool(PROTECTED.fullmatch(current))
    )
    base = args.base or (current if current and needs_branch else target.default_branch)
    if current == base:
        needs_branch = True

    git("fetch", "--quiet", remote, f"refs/heads/{base}")
    merge_base = git("merge-base", head, "FETCH_HEAD")
    commits = git("log", "--reverse", "--format=%s", f"{merge_base}..{head}").splitlines()

    if not changes and not commits:
        raise Error("nothing to do: stage changes, or use --all for all tracked files")

    user = run("gh", "api", "user", "--jq", ".login").strip()
    push = find_push_repo(target, remotes, user)
    if not needs_branch and (url := open_pr_url(target, push, current)):
        raise Error(f"{current} already has an open PR: {url}")

    return State(
        current=current,
        head=head,
        diff_args=diff_args,
        changes=changes,
        commits=commits,
        merge_base=merge_base,
        base=base,
        needs_branch=needs_branch,
        user=user,
        target=target,
        push=push,
    )


def write_text(args: argparse.Namespace, state: State) -> tuple[Fields, Fields]:
    """Return the text for the PR and for the new commit."""
    reason = f"Reason from the author: {args.message}\n" if args.message else ""
    log_text = "Commits:\n" + "\n".join(state.commits[-20:]) + "\n" if state.commits else ""
    pr_diff = get_diff(*state.diff_args, state.merge_base) if state.commits else state.changes
    if not pr_diff:
        raise Error(f"no difference from {state.base}")
    pr = generate(args.model, pr_diff, reason + log_text, args.type, args.scope)
    if not (state.changes and state.commits):
        return pr, pr
    # The new commit needs its own message if the PR also has older commits.
    return pr, generate(args.model, state.changes, reason, args.type, args.scope)


def review(
    args: argparse.Namespace, state: State, pr: Fields, commit: Fields
) -> tuple[str, Fields, Fields] | None:
    """Show the text until the user accepts it. Return None to stop."""
    branch = ""
    while True:
        if not branch:
            branch = state.current
            if state.needs_branch:
                branch = new_branch_name(state.user, pr, state.push.remote)
        kind = "ready" if args.ready else "draft"
        print(f"\n{state.target.slug}: {state.push.slug}:{branch} -> {state.base} ({kind})")
        if state.commits:
            print(f"Includes {len(state.commits)} existing commit(s)")
        if commit is not pr:
            print(f"\nNew commit:\n{commit.title}\n\n{wrap(commit.description)}\n\nPR:")
        print(f"\n{pr.title}\n\n{wrap(pr.description)}\n")

        problems = pr.problems() + (commit.problems() if commit is not pr else [])
        for problem in problems:
            print(f"Problem: {problem}")
        if args.dry_run:
            return None
        if args.yes:
            if problems:
                raise Error("the text is not valid; run without --yes to edit it")
            return branch, pr, commit
        answer = input("[e]dit, [q]uit? " if problems else "[a]ccept, [e]dit, [q]uit? ")
        answer = answer.strip().lower()[:1]
        if answer == "q":
            return None
        if answer == "a" and not problems:
            return branch, pr, commit
        if answer == "e":
            shared = commit is pr
            pr = edit(pr, "PULL_REQUEST.md")
            commit = pr if shared else edit(commit, "COMMIT.md")
            branch = ""


def publish(
    args: argparse.Namespace, state: State, branch: str, pr: Fields, commit: Fields
) -> None:
    if (
        git("branch", "--show-current") != state.current
        or git("rev-parse", "HEAD") != state.head
        or get_diff(*state.diff_args, state.head) != state.changes
    ):
        raise Error("HEAD, branch, or diff changed during review; run again")

    trailer = f"Assisted-by: fm-pr:{args.model.label}"
    if state.needs_branch:
        git("switch", "--quiet", "-c", branch)
    if state.changes:
        message = f"{commit.title}\n\n{wrap(commit.description)}\n\n{trailer}\n"
        cmd = ["git", "commit", "--quiet", "--file=-", *(["--all"] if args.all else [])]
        if subprocess.run(cmd, check=False, input=message, encoding="utf-8").returncode:
            raise Error(f"commit failed on branch {branch}; fix the problem and run again")

    push, target = state.push, state.target
    git("push", "--quiet", "--set-upstream", push.remote, f"HEAD:refs/heads/{branch}")

    body = f"{NOTICE}\n\n{pr.description}\n\n{trailer}\n"
    pr_head = branch if push.slug == target.slug else f"{push.owner}:{branch}"
    cmd = ["gh", "pr", "create", "--repo", target.slug, "--base", state.base, "--head", pr_head]
    cmd += ["--title", pr.title, "--body-file", "-", *([] if args.ready else ["--draft"])]
    print(run(*cmd, stdin=body).strip())


def main() -> None:
    args = parse_args()
    if not (args.dry_run or args.yes or sys.stdin.isatty()):
        raise Error("not a terminal; use --dry-run or --yes")

    state = collect(args)
    pr, commit = write_text(args, state)
    if accepted := review(args, state, pr, commit):
        publish(args, state, *accepted)


if __name__ == "__main__":
    try:
        main()
    except Error as exc:
        sys.exit(f"fm-pr: {exc}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nfm-pr: stopped")
