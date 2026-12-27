"""Trusted release policy. Read PR objects as data, never import candidate code."""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request

FORK = "HearthCore/hermes-conduit-notifier"
OFFICIAL = "kaishi00/hermes-conduit-notifier"
RELEASE_FILES = ("plugin.yaml", "dashboard/manifest.json", "CHANGELOG.md")

spec = importlib.util.spec_from_file_location("release_notes", Path(__file__).with_name("release_notes.py"))
notes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notes)


def git(repo, *args):
    return subprocess.run(["git", "--no-replace-objects", "-C", repo, *args], check=True,
                          stdout=subprocess.PIPE, timeout=120).stdout


def verify_repository():
    # The public repository IDs survive renames. Refuse transfers or a different fork network.
    with urllib.request.urlopen("https://api.github.com/repos/" + FORK, timeout=15) as response:
        fork = json.load(response)
    parent = fork["parent"]
    if (fork["id"], fork["full_name"], parent["id"], parent["full_name"], parent["default_branch"]) != (
            1493852998, FORK, 1305052155, OFFICIAL, "main"):
        raise ValueError("unexpected fork or official parent")


def verify_sync(repo, base, head, merge):
    verify_repository()
    # Fetch only the canonical branch, in a separate, non-shallow object store.
    # A commit lookup by SHA alone can find objects from other forks.
    with tempfile.TemporaryDirectory() as tmp:
        git(tmp, "init", "--quiet", "--bare")
        git(tmp, "-c", "http.followRedirects=false", "fetch", "--quiet", "--no-tags",
            "https://github.com/" + OFFICIAL + ".git", "refs/heads/main")
        if base == head or head.encode() not in git(tmp, "rev-list", "--first-parent", "FETCH_HEAD").splitlines():
            raise ValueError("head is not an official mainline advance")
        git(tmp, "merge-base", "--is-ancestor", base, head)
        tree = git(tmp, "rev-parse", head + "^{tree}")
        for revision in (head, merge):
            if git(repo, "rev-parse", revision + "^{tree}") != tree:
                raise ValueError("candidate tree differs from upstream")
        print("Verified official fast-forward", base, head, tree.decode().strip())


def export_metadata(repo, merge, root):
    # Materialize regular metadata blobs only. No checkout, filters, hooks or symlinks.
    records = git(repo, "ls-tree", "-rz", merge, "--", *RELEASE_FILES, "changes")
    for record in records.rstrip(b"\0").split(b"\0"):
        header, raw = record.split(b"\t", 1)
        mode, kind, oid = header.split()
        name = raw.decode()
        if (mode not in (b"100644", b"100755") or kind != b"blob" or
                (name not in RELEASE_FILES and not re.fullmatch(r"changes/[^/]+[.]md", name))):
            raise ValueError("invalid release metadata path or type")
        dest = root / name
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(git(repo, "cat-file", "blob", oid.decode()))
    if not all((root / path).is_file() for path in RELEASE_FILES):
        raise ValueError("missing release metadata")


def check(repo, base, head, merge, target):
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, head, merge)):
        raise ValueError("expected full commit IDs")
    if git(repo, "show", "-s", "--format=%P", merge).decode().split() != [base, head]:
        raise ValueError("merge parents do not match the PR event")
    # Keep the base repository visible to release_notes._at from the scratch directory.
    with tempfile.TemporaryDirectory(dir=repo) as tmp:
        root = Path(tmp)
        export_metadata(repo, merge, root)
        notes.read_notes(root)
        problems = notes.version_edits(root, base)
        if not problems:
            print("No version edits; change notes readable.")
            return
        if target != "main":
            raise ValueError("version changes outside main")
        verify_sync(repo, base, head, merge)
        # Validate the same files against the verified head as well.
        if notes.version_edits(root, head):
            raise ValueError("invalid official release metadata")


if __name__ == "__main__":
    try:
        check(Path.cwd(), os.environ["BASE_SHA"], os.environ["HEAD_SHA"],
              os.environ["MERGE_SHA"], os.environ["BASE_REF"])
    except Exception as error:
        # Do not echo candidate-controlled text as workflow commands.
        sys.exit(f"Release policy rejected the PR ({type(error).__name__}). "
                 "Check ordinary change notes or verify an exact official fast-forward.")
