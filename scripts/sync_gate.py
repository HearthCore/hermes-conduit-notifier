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

FETCH_PROTOCOL = "https"
FORK = "HearthCore/hermes-conduit-notifier"
OFFICIAL = "kaishi00/hermes-conduit-notifier"
POLICY_FILES = (".github/workflows", ".github/scripts", "scripts/sync_gate.py",
                "scripts/release_notes.py", "tests/test_sync_gate.py")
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


def fetch_main(run, name):
    run("-c", "http.followRedirects=false", "fetch", "--no-tags", "--quiet",
        "https://github.com/" + name + ".git", "refs/heads/main")
    return run("rev-parse", "FETCH_HEAD").decode().strip()


def verify_sync(repo, base, head, merge):
    verify_repository()
    # Fresh full histories. No candidate config, replace refs, grafts, templates,
    # external merge drivers, URL rewrites, credentials or inherited Git options.
    with tempfile.TemporaryDirectory() as tmp:
        env = {"PATH": os.defpath, "HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
               "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": FETCH_PROTOCOL}

        def run(*args):
            return subprocess.run(["git", "--no-replace-objects", "-C", tmp, *args], env=env,
                                  check=True, stdout=subprocess.PIPE, timeout=120).stdout

        run("init", "--quiet", "--bare", "--template=")
        tip = fetch_main(run, OFFICIAL)
        # Check membership before fetching any fork objects. An arbitrary SHA
        # lookup can find commits from other repositories in the fork network.
        mainline = run("rev-list", "--first-parent", tip).decode().splitlines()
        if head not in mainline or run("rev-parse", head + "^{tree}") != git(repo, "rev-parse", head + "^{tree}"):
            raise ValueError("head is not the exact official mainline commit")
        if fetch_main(run, FORK) != base:
            raise ValueError("fork main moved or does not match the event")

        # The latest incorporated official commit is the anchor, even after
        # the fork lands local patches. Multiple or off-mainline bases fail.
        anchors = run("merge-base", "--all", base, tip).decode().splitlines()
        if len(anchors) != 1 or anchors[0] not in mainline or mainline.index(head) >= mainline.index(anchors[0]):
            raise ValueError("not a strict advance from a unique official anchor")
        anchor = anchors[0]
        if run("merge-base", "--all", base, head).decode().splitlines() != [anchor]:
            raise ValueError("ambiguous integration base")

        # A conflict returns nonzero even when Git emits a tree. Never use
        # that tree or accept a hand resolution supplied by a PR.
        tree = run("merge-tree", "--write-tree", base, head).decode().strip()
        if tree != git(repo, "rev-parse", merge + "^{tree}").decode().strip():
            raise ValueError("preview differs from the deterministic integration")
        for source, paths in ((base, POLICY_FILES), (head, RELEASE_FILES)):
            if run("ls-tree", "-rz", source, "--", *paths) != run("ls-tree", "-rz", tree, "--", *paths):
                raise ValueError("policy or release metadata differs from its trusted source")
        print("Verified official integration", anchor, base, head, tree)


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
                 "Check ordinary change notes or verify an exact official integration.")
