"""Offline Git objects, including the same two-parent shape as a PR preview."""

import importlib.util
import io
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sync_gate", ROOT / "scripts" / "sync_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def git(repo, *args):
    return gate.git(repo, *args).decode().strip()


def commit(repo, version):
    (repo / "plugin.yaml").write_text(f"version: {version}\nname: conduit_push\ndescription: official\n")
    (repo / "dashboard/manifest.json").write_text(json.dumps({"version": version}))
    (repo / "CHANGELOG.md").write_text(f"## {version} (test)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Official upstream sync")
    return git(repo, "rev-parse", "HEAD")


def preview(repo, base, head, tree=None):
    return git(repo, "commit-tree", tree or head + "^{tree}", "-p", base, "-p", head, "-m", "preview")


@pytest.fixture
def history(tmp_path, monkeypatch):
    repo = tmp_path / "fork"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "dashboard").mkdir()
    base = commit(repo, "1.0.0")
    head = commit(repo, "1.1.0")
    commit(repo, "1.2.0")  # The verified head can be an earlier official release.
    official = tmp_path / "official"
    git(repo, "clone", "-q", "--bare", str(repo), str(official))
    git(repo, "checkout", "-q", "--detach", "HEAD")
    git(repo, "branch", "-f", "main", base)

    def local_main(run, name):
        # Exercise the same bare-repository fetch without network or credentials.
        remote = {gate.OFFICIAL: official, gate.FORK: repo}[name]
        run("fetch", "--quiet", "--no-tags", str(remote), "refs/heads/main")
        return run("rev-parse", "FETCH_HEAD").decode().strip()

    monkeypatch.setattr(gate, "fetch_main", local_main)
    monkeypatch.setattr(gate, "FETCH_PROTOCOL", "file")
    metadata = {"id": 1493852998, "full_name": gate.FORK,
                "parent": {"id": 1305052155, "full_name": gate.OFFICIAL, "default_branch": "main"}}
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(json.dumps(metadata).encode()))
    return repo, base, head, metadata


def test_exact_official_release(history):
    repo, base, head, _ = history
    gate.check(repo, base, head, preview(repo, base, head), "main")


def test_no_exception_on_other_targets(history):
    repo, base, head, _ = history
    with pytest.raises(ValueError):
        gate.check(repo, base, head, preview(repo, base, head), "other")


def test_ordinary_notes_offline_and_no_pr_code_execution(history, monkeypatch):
    repo, base, _, _ = history
    monkeypatch.setattr(gate, "verify_repository", lambda: pytest.fail("ordinary PR contacted upstream"))
    git(repo, "checkout", "-q", base)
    (repo / "changes").mkdir()
    (repo / "scripts").mkdir()
    (repo / "scripts/release_notes.py").write_text("raise AssertionError()")
    for text, good in [("### Fixes\n\n- Works.\n", True), ("invalid", False)]:
        (repo / "changes/test.md").write_text(text)
        head = commit(repo, "1.0.0")
        merge = preview(repo, base, head)
        if good:
            gate.check(repo, base, head, merge, "main")
        else:
            with pytest.raises(gate.notes.NoteError):
                gate.check(repo, base, head, merge, "main")


@pytest.mark.parametrize("case", ["ordinary", "copy", "tamper", "unrelated", "metadata", "offline",
                                  "non_ff", "unknown", "parent", "wrong_merge_tree", "missing_ref"])
def test_reject_unverified_sync(history, case, monkeypatch):
    repo, base, head, metadata = history
    if case == "ordinary":
        head = commit(repo, "9.9.9")
    elif case == "copy":
        head = git(repo, "commit-tree", head + "^{tree}", "-p", base, "-m", "identical tree, different SHA")
    elif case == "tamper":
        (repo / "payload").write_text("not in the release")
        head = commit(repo, "1.1.0")
    elif case == "unrelated":
        head = git(repo, "commit-tree", head + "^{tree}", "-m", "unrelated")
    elif case == "metadata":
        metadata["parent"]["id"] += 1
    elif case == "offline":
        def offline(*args, **kwargs):
            raise OSError("upstream unavailable")
        monkeypatch.setattr(gate.urllib.request, "urlopen", offline)
    elif case == "non_ff":
        base = commit(repo, "1.0.1")
        git(repo, "branch", "-f", "main", base)
    elif case == "missing_ref":
        git(repo.parent / "official", "branch", "-m", "main", "missing")
    merge = preview(repo, base, head, "HEAD^{tree}" if case == "wrong_merge_tree" else None)
    if case == "parent":
        head = git(repo, "rev-parse", "HEAD")
    elif case == "unknown":
        head = "not-a-sha"
    with pytest.raises((ValueError, OSError, subprocess.CalledProcessError)):
        gate.check(repo, base, head, merge, "main")


def fork_with_policy(repo, anchor):
    git(repo, "checkout", "-q", anchor)
    for name in ("scripts/sync_gate.py", ".github/workflows/release-policy.yml"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / name).read_bytes())
    commit(repo, "1.0.0")
    (repo / "local-feature").write_text("preserve this feature")
    base = commit(repo, "1.0.0")
    git(repo, "branch", "-f", "main", base)
    return base


def test_exact_upstream_integrates_over_fork_policy_and_feature(history, monkeypatch):
    repo, anchor, head, _ = history
    base = fork_with_policy(repo, anchor)
    tree = git(repo, "merge-tree", "--write-tree", base, head)
    assert git(repo, "show", tree + ":local-feature") == "preserve this feature"
    assert git(repo, "show", tree + ":plugin.yaml").splitlines()[0] == "version: 1.1.0"
    merge = preview(repo, base, head, tree)
    # Ambient command-scope Git config cannot redirect the isolated fetch.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "never")
    gate.check(repo, base, head, merge, "main")


def test_preview_cannot_drop_fork_files(history):
    repo, anchor, head, _ = history
    base = fork_with_policy(repo, anchor)
    with pytest.raises(ValueError, match="deterministic integration"):
        gate.check(repo, base, head, preview(repo, base, head), "main")


@pytest.mark.parametrize("case", ["conflict", "workflow", "release_drift", "stale_base"])
def test_unsafe_integration(history, case):
    repo, anchor, head, _ = history
    base = fork_with_policy(repo, anchor)
    if case == "stale_base":
        git(repo, "branch", "-f", "main", anchor)
    elif case == "release_drift":
        # Local non-version content must not leak into the official manifest.
        (repo / "plugin.yaml").write_text("version: 1.0.0\nname: conduit_push\ndescription: local\n")
        git(repo, "commit", "-qam", "local metadata")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "branch", "-f", "main", base)
    else:
        git(repo, "checkout", "-q", head)
        name = "release-policy.yml" if case == "conflict" else "additional.yml"
        path = repo / ".github/workflows" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unexpected policy")
        head = commit(repo, "1.3.0")
        git(repo.parent / "official", "fetch", "-q", str(repo), "HEAD:refs/heads/fixture")
        git(repo.parent / "official", "update-ref", "refs/heads/main", head)
    if case == "conflict":
        with pytest.raises(subprocess.CalledProcessError):
            gate.check(repo, base, head, preview(repo, base, head), "main")
    elif case in ("workflow", "release_drift"):
        tree = git(repo, "merge-tree", "--write-tree", base, head)
        with pytest.raises(ValueError, match="policy or release metadata"):
            gate.check(repo, base, head, preview(repo, base, head, tree), "main")
    else:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            gate.check(repo, base, head, preview(repo, base, head), "main")
