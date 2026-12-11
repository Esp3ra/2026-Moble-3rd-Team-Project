"""Repository collaboration checks; this is not a product build/test runner."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


REPOSITORY = "Esp3ra/2026-Moble-3rd-Team-Project"
STAGES = {"Alpha", "Beta", "Release"}
TASK_PREFIXES = ("feature/", "fix/", "docs/", "chore/", "test/", "refactor/")
STABILIZATION_PREFIXES = ("fix/", "hotfix/", "docs/", "chore/", "test/")
REQUIRED_FILES = (
    "README.md", "AGENTS.md", ".gitignore", ".github/CODEOWNERS",
    ".github/pull_request_template.md", ".github/workflows/repository-policy.yml",
    "docs/COLLABORATION.md", "docs/VERSIONING.md", "docs/TEAM.md",
    "docs/prompts/codex-github-manager-prompt.txt",
    "docs/prompts/codex-github-member-prompt.txt",
)


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], encoding="utf-8", errors="strict"
    ).strip()


def valid_task_name(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name.startswith(p) and len(name) > len(p) for p in prefixes)


def validate_pr(base: str, head: str, head_repository: str, files: list[str]) -> None:
    if head_repository != REPOSITORY:
        raise ValueError("Fork PRs are not used; push a task branch to the team repository.")
    if base == "Alpha":
        allowed = head in {"Beta", "Release"} or valid_task_name(head, TASK_PREFIXES)
    elif base == "Beta":
        allowed = head in {"Alpha", "Release"} or valid_task_name(head, STABILIZATION_PREFIXES)
    elif base == "Release":
        allowed = head == "Beta" or valid_task_name(head, STABILIZATION_PREFIXES)
    elif base == "main":
        allowed = valid_task_name(head, ("docs/", "chore/"))
        allowed = allowed and all(is_governance_file(path) for path in files)
    else:
        allowed = False
    if not allowed:
        raise ValueError(f"Unsupported PR route: {head} -> {base}. See docs/COLLABORATION.md.")


def is_governance_file(path: str) -> bool:
    return path in {"README.md", "AGENTS.md", ".gitignore", ".gitattributes", ".editorconfig"} or path.startswith(
        ("docs/", ".github/", "scripts/")
    )


def tag_stage(name: str) -> str:
    number = r"(?:0|[1-9][0-9]*)"
    if re.fullmatch(rf"0\.0\.{number}V", name):
        return "Alpha"
    if re.fullmatch(rf"0\.[1-9][0-9]*\.{number}V", name):
        return "Beta"
    if re.fullmatch(rf"1\.{number}\.{number}V", name):
        return "Release"
    raise ValueError(f"Invalid stage version tag: {name}")


def parse_tag_names(value: str) -> list[str]:
    names = list(dict.fromkeys(re.split(r"[\s,]+", value.strip()))) if value.strip() else []
    for name in names:
        tag_stage(name)
    return names


def validate_remote_tag(name: str, expected_commit: str | None = None) -> str:
    """Read the remote tag into isolated refs; never rewrite refs/tags or remote refs."""
    stage = tag_stage(name)
    if expected_commit is not None and not re.fullmatch(r"[0-9a-fA-F]{40}", expected_commit):
        raise ValueError("A tag push must identify its full event commit SHA.")
    tag_ref = f"refs/mobot-policy/tags/{name}"
    stage_ref = f"refs/mobot-policy/heads/{stage}"
    # checkout may have replaced its local tag ref with the peeled event commit.
    # Fetch failure must not fall back to a previously cached verification ref.
    subprocess.run([
        "git", "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "origin",
        f"+refs/tags/{name}:{tag_ref}", f"+refs/heads/{stage}:{stage_ref}",
    ], check=True)
    if git("cat-file", "-t", tag_ref) != "tag":
        raise ValueError("Version milestones must use annotated remote tags.")
    target = git("rev-parse", f"{tag_ref}^{{commit}}")
    if expected_commit is not None and target != expected_commit.lower():
        raise ValueError("The remote tag target differs from the tag push commit.")
    subprocess.run(["git", "merge-base", "--is-ancestor", target, stage_ref], check=True)
    print(f"Annotated remote tag {name} targets {target} in the {stage} history.")
    return target


def forbidden_file(name: str) -> bool:
    path = PurePosixPath(name)
    lower = name.lower()
    parts = {part.lower() for part in path.parts}
    basename = path.name.lower()
    if basename == ".env" or (basename.startswith(".env.") and not basename.endswith(".example")):
        return True
    if parts.intersection({".git", ".venv", "venv", "node_modules", "bin", "obj", "__pycache__", "backups"}):
        return True
    return lower.endswith((".db", ".sqlite", ".sqlite3", ".bak", ".pem", ".key", ".pfx", ".p12", ".pyc")) or any(
        marker in basename for marker in (".db-", ".sqlite-", ".sqlite3-")
    )


def main() -> int:
    root = Path(git("rev-parse", "--show-toplevel"))
    os.chdir(root)
    tracked = git("ls-files", "-z").split("\0")
    for name in REQUIRED_FILES:
        if name not in tracked or not (root / name).is_file():
            raise ValueError(f"Missing tracked collaboration file: {name}")
    denied = [name for name in tracked if name and forbidden_file(name)]
    if denied:
        raise ValueError("Remove local secrets/data/generated files from Git: " + ", ".join(denied))
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if event_name == "pull_request":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pr = event["pull_request"]
        base_sha, head_sha = pr["base"]["sha"], pr["head"]["sha"]
        changed = git("diff", "--name-only", "-z", f"{base_sha}...{head_sha}").split("\0")
        validate_pr(pr["base"]["ref"], pr["head"]["ref"], pr["head"]["repo"]["full_name"], [p for p in changed if p])
        subprocess.run(["git", "diff", "--check", f"{base_sha}...{head_sha}"], check=True)
        print(f"Same-repository PR policy passed: {pr['head']['ref']} -> {pr['base']['ref']}")
    elif os.environ.get("GITHUB_REF_TYPE") == "tag" and event_name != "workflow_dispatch":
        name = os.environ["GITHUB_REF_NAME"]
        expected_commit = os.environ["GITHUB_SHA"]
        if git("rev-parse", "HEAD") != expected_commit.lower():
            raise ValueError("The checkout HEAD differs from the tag push commit.")
        validate_remote_tag(name, expected_commit)
    else:
        subprocess.run(["git", "diff", "--check"], check=True)
        if event_name == "workflow_dispatch":
            for name in parse_tag_names(os.environ.get("POLICY_TAG_NAMES", "")):
                validate_remote_tag(name)
    print("Repository policy passed. No product build, runtime, DB or deployment validation is claimed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Repository policy failed: {error}", file=sys.stderr)
        sys.exit(1)
