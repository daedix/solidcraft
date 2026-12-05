#!/usr/bin/env python3
"""Synchronize the fork and manage the source snapshot of a crate release."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys


CURRENT = "refs/tags/crates/latest-published"
TOOL_BRANCH = "publish-crates"
UPSTREAM_MAIN = "refs/remotes/upstream/main"
UPSTREAM_TAGS = "refs/crate-release/upstream-tags"
MANIFEST = "crates-release.json"


class ReleaseError(Exception):
    """An unmet release precondition."""


def run(*args, cwd=None):
    subprocess.run(args, check=True, cwd=cwd)


def git(*args, cwd=None):
    return subprocess.check_output(("git", *args), text=True, cwd=cwd).strip()


def ref(name, cwd=None):
    result = subprocess.run(
        ("git", "rev-parse", "--verify", "--quiet", name),
        check=False,
        stdout=subprocess.PIPE,
        text=True,
        cwd=cwd,
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.stdout.strip()


def clean(cwd=None):
    return not git("status", "--porcelain=v1", "--untracked-files=all", cwd=cwd)


def github_project(url):
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
        r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?",
        url,
        re.I,
    )
    return tuple(part.lower() for part in match.groups()) if match else ()


def check_remotes():
    official = ("tangency-labs", "solidcraft")
    if github_project(git("remote", "get-url", "upstream")) != official:
        raise ReleaseError("upstream must point to tangency-labs/solidcraft on GitHub")
    origin = github_project(git("remote", "get-url", "origin"))
    push_urls = git("remote", "get-url", "--all", "--push", "origin").splitlines()
    if (
        not origin
        or origin == official
        or len(push_urls) != 1
        or github_project(push_urls[0]) != origin
        or git("config", "--bool", "--default", "false", "--get", "remote.origin.mirror") == "true"
    ):
        raise ReleaseError("origin must have one push URL for the same GitHub fork as its fetch URL")
    print("Fork: " + "/".join(origin), flush=True)


def check_checkout():
    if git("branch", "--show-current") != TOOL_BRANCH or not clean():
        raise ReleaseError("switch to publish-crates and commit or set aside local changes first")


def push(*args):
    run("git", "push", "--no-follow-tags", *args)


def update(prepare_only):
    check_remotes()
    run(
        "git", "fetch", "--no-tags", "--prune", "upstream",
        f"refs/heads/main:{UPSTREAM_MAIN}",
        f"+refs/tags/*:{UPSTREAM_TAGS}/*",
    )
    run("git", "fetch", "--no-tags", "--prune", "origin")
    upstream = git("rev-parse", UPSTREAM_MAIN)
    remote_main = ref("refs/remotes/origin/main")
    if remote_main and not is_ancestor(remote_main, upstream):
        raise ReleaseError("origin/main has commits outside upstream/main; reconcile it first")

    if not is_ancestor("refs/heads/main", upstream):
        raise ReleaseError("local main has commits outside upstream/main; reconcile it first")
    run("git", "switch", "main")
    run("git", "merge", "--ff-only", upstream)
    if not prepare_only:
        push("origin", "refs/heads/main:refs/heads/main")
    run("git", "switch", TOOL_BRANCH)
    remote_tool = ref("refs/remotes/origin/publish-crates")
    if remote_tool and not is_ancestor(remote_tool, "HEAD"):
        run("git", "merge", "--ff-only", remote_tool)
    run("git", "merge", "--no-edit", upstream)
    if not prepare_only:
        push("origin", f"refs/heads/{TOOL_BRANCH}:refs/heads/{TOOL_BRANCH}")


def is_ancestor(parent, commit):
    result = subprocess.run(
        ("git", "merge-base", "--is-ancestor", parent, commit), check=False
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


def upstream_label(upstream):
    tags = git(
        "for-each-ref", "--sort=-version:refname", f"--points-at={upstream}",
        "--format=%(refname)", UPSTREAM_TAGS + "/",
    ).splitlines()
    for tag in tags:
        label = tag.removeprefix(UPSTREAM_TAGS + "/")
        if re.fullmatch(r"v?\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?", label):
            return label
    return upstream[:12]


def remote_refs(*patterns):
    return {
        name: oid
        for oid, name in (
            line.split("\t", 1)
            for line in git("ls-remote", "--refs", "origin", *patterns).splitlines()
        )
    }


def snapshot_manifest(commit):
    return json.loads(git("show", f"{commit}:{MANIFEST}"))


def has_snapshot_manifest(commit):
    return subprocess.run(
        ("git", "cat-file", "-e", f"{commit}:{MANIFEST}"), check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def release_names(label, revision):
    return (f"release/crates-{label}-r{revision}", f"refs/tags/crates/{label}-r{revision}")


def choose_revision(label, source, upstream, requested, refs):
    """Resume a matching incomplete snapshot or allocate the next upstream revision."""
    if requested:
        candidates = [requested]
    else:
        revisions = {}
        patterns = sorted({label, upstream[:12]})
        for candidate_label in patterns:
            prefix = f"release/crates-{candidate_label}-r"
            for branch_ref, remote in refs.items():
                match = re.fullmatch(re.escape(prefix) + r"(\d+)", branch_ref.removeprefix("refs/heads/"))
                if not match:
                    continue
                revision = int(match.group(1))
                local = ref(branch_ref)
                if remote and not local:
                    run("git", "fetch", "--no-tags", "origin", branch_ref)
                    local = ref(branch_ref)
                if local and remote and local != remote:
                    raise ReleaseError(f"{branch_ref} differs between the local repository and origin")
                commit = local or remote
                if not commit:
                    continue
                if not has_snapshot_manifest(commit):
                    if is_ancestor(commit, source):
                        return revision, "", candidate_label
                    raise ReleaseError(f"{branch_ref} has no release manifest and is not an ancestor of the current source")
                info = snapshot_manifest(commit)
                if info["upstream"] == upstream:
                    revisions[revision] = (candidate_label, commit, info)

        # Include local snapshots, which matter for --prepare-only and interrupted runs.
        for branch_ref in git("for-each-ref", "--format=%(refname)", "refs/heads/release/").splitlines():
            short = branch_ref.removeprefix("refs/heads/")
            match = re.fullmatch(r"release/crates-(.+)-r(\d+)", short)
            if not match or match.group(1) not in patterns:
                continue
            commit = ref(branch_ref)
            if not has_snapshot_manifest(commit):
                if is_ancestor(commit, source):
                    return int(match.group(2)), "", match.group(1)
                raise ReleaseError(f"{short} has no release manifest and is not an ancestor of the current source")
            info = snapshot_manifest(commit)
            if info["upstream"] == upstream:
                revisions[int(match.group(2))] = (match.group(1), commit, info)

        # A generated snapshot that has not reached its immutable release tag can be resumed
        # only from the same tooling source. Otherwise its partially uploaded crate versions
        # must remain immutable and a new revision is required.
        for revision in sorted(revisions, reverse=True):
            candidate_label, commit, info = revisions[revision]
            _, fixed = release_names(candidate_label, revision)
            if fixed not in refs and not ref(fixed) and info["source"] == source:
                return revision, commit, candidate_label

        return (max(revisions, default=0) + 1), "", label

    revision = candidates[0]
    branch, fixed = release_names(label, revision)
    branch_ref = "refs/heads/" + branch
    local = ref(branch_ref)
    remote = refs.get(branch_ref)
    if remote and not local:
        run("git", "fetch", "--no-tags", "origin", branch_ref)
        local = ref(branch_ref)
    if local and remote and local != remote:
        raise ReleaseError(f"{branch} differs between the local repository and origin")
    commit = local or remote
    if commit:
        info = snapshot_manifest(commit)
        if info["source"] == source and info["upstream"] == upstream:
            return revision, commit, label
        raise ReleaseError(f"{branch} already belongs to a different release source")
    if fixed in refs or ref(fixed):
        raise ReleaseError(f"{fixed} exists but {branch} is missing")
    return revision, "", label


def run_release(cwd, *args):
    run(sys.executable, "-B", "scripts/crate_release.py", *args, cwd=cwd)


def prepare_snapshot(worktree, branch, source, upstream, revision, commit):
    if not worktree.exists():
        if ref("refs/heads/" + branch):
            run("git", "worktree", "add", str(worktree), branch)
        else:
            run("git", "worktree", "add", "-b", branch, str(worktree), commit or source)
    elif not commit:
        if (
            git("rev-parse", "--show-toplevel", cwd=worktree) != str(worktree)
            or git("branch", "--show-current", cwd=worktree) != branch
            or not clean(worktree)
        ):
            raise ReleaseError(f"inspect the release worktree before retrying: {worktree}")
        previous = git("rev-parse", "HEAD", cwd=worktree)
        if previous != source:
            if not is_ancestor(previous, source):
                raise ReleaseError(f"release worktree is not an ancestor of the current source: {worktree}")
            run("git", "merge", "--ff-only", source, cwd=worktree)
    if (
        git("rev-parse", "--show-toplevel", cwd=worktree) != str(worktree)
        or git("branch", "--show-current", cwd=worktree) != branch
        or git("rev-parse", "HEAD", cwd=worktree) != (commit or source)
        or not clean(worktree)
    ):
        raise ReleaseError(f"inspect the release worktree before retrying: {worktree}")

    if not commit or commit == source:
        run_release(
            worktree, "generate", "--upstream", upstream,
            "--revision", str(revision), "--source", source,
        )
        run("git", "add", "-A", cwd=worktree)
        run("git", "commit", "-m", f"Prepare qubit crate release {branch}", cwd=worktree)
        commit = git("rev-parse", "HEAD", cwd=worktree)

    info = snapshot_manifest(commit)
    if any(
        info[key] != expected
        for key, expected in (("source", source), ("upstream", upstream), ("revision", revision))
    ) or git("rev-parse", f"{commit}^") != source:
        raise ReleaseError(f"release provenance does not match {branch}")
    print(f"Release snapshot {commit} at {worktree}", flush=True)
    return commit


def publish(prepare_only, requested, state):
    upstream = git("rev-parse", "--verify", UPSTREAM_MAIN)
    source = git("rev-parse", "HEAD")
    if upstream != ref("refs/heads/main") or not is_ancestor(upstream, source):
        raise ReleaseError("run scripts/update-and-publish-crates.sh to synchronize main first")

    label = upstream_label(upstream)
    hash_label = upstream[:12]
    hash_branches = f"refs/heads/release/crates-{hash_label}-r*"
    refs = {}
    if not prepare_only:
        check_remotes()
        refs = remote_refs(
            CURRENT, f"refs/heads/{TOOL_BRANCH}",
            *(pattern for candidate in sorted({label, hash_label}) for pattern in (
                f"refs/tags/crates/{candidate}-r*",
                f"refs/heads/release/crates-{candidate}-r*",
            )),
        )
        if refs.get(f"refs/heads/{TOOL_BRANCH}") != source:
            raise ReleaseError("push publish-crates to origin before publishing")

    # A tag added after a hash-based release should not allocate the same revision again.
    if label != hash_label and (
        any(name.startswith(hash_branches[:-1]) for name in refs)
        or git("for-each-ref", "--count=1", "--format=%(refname)", hash_branches)
    ):
        label = hash_label

    revision, commit, label = choose_revision(label, source, upstream, requested, refs)
    branch, fixed = release_names(label, revision)
    branch_ref = "refs/heads/" + branch
    if fixed in refs:
        if not commit or refs[fixed] != commit or refs.get(branch_ref) != commit:
            raise ReleaseError(f"origin already uses {fixed} for another snapshot")
        print(f"Release revision: {revision} ({fixed}) already published at {commit}", flush=True)
        return

    worktree = state / branch.removeprefix("release/")
    commit = prepare_snapshot(worktree, branch, source, upstream, revision, commit)
    if prepare_only:
        run_release(worktree, "verify")
        return

    local_fixed = ref(fixed)
    if local_fixed and local_fixed != commit:
        raise ReleaseError(f"local {fixed} points to a different commit")

    current = refs.get(CURRENT, "")
    lease_record = state / (worktree.name + ".current-lease")
    if lease_record.exists():
        if lease_record.read_text(encoding="utf-8").strip() != current:
            raise ReleaseError("origin's current release changed after this release started")
    else:
        lease_record.write_text(current + "\n", encoding="utf-8")

    run_release(worktree, "publish")
    if not clean(worktree) or git("rev-parse", "HEAD", cwd=worktree) != commit:
        raise ReleaseError(f"release worktree changed during publication: {worktree}")
    push(
        "--atomic",
        f"--force-with-lease={branch_ref}:{refs.get(branch_ref, '')}",
        f"--force-with-lease={fixed}:",
        f"--force-with-lease={CURRENT}:{current}",
        "origin", f"{commit}:{branch_ref}", f"{commit}:{fixed}", f"{commit}:{CURRENT}",
    )
    run("git", "update-ref", fixed, commit)
    run("git", "update-ref", CURRENT, commit)
    print(f"Release revision: {revision} ({fixed}) published successfully", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("publish", "update"))
    parser.add_argument("--prepare-only", action="store_true", help="skip pushes and uploads")
    parser.add_argument("--revision", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.revision is not None and args.revision < 1:
        parser.error("--revision must be positive")
    root = Path(git("rev-parse", "--show-toplevel")).resolve()
    os.chdir(root)
    entries = git("worktree", "list", "--porcelain", "-z").split("\0")
    primary = Path(entries[0].removeprefix("worktree ")).resolve()
    releases = primary.parent / f".{primary.name}-crate-releases"
    releases.mkdir(exist_ok=True)
    with (releases / "release.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReleaseError("another crate release is running in this repository") from error
        check_checkout()
        if args.mode == "update":
            update(args.prepare_only)
            # The merge may have replaced the script. Let the new process take the lock.
            lock.close()
            os.execv("./scripts/publish-crates.sh", ["./scripts/publish-crates.sh", *sys.argv[2:]])
        publish(args.prepare_only, args.revision, releases)


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError, ValueError, subprocess.CalledProcessError) as err:
        print(f"Crate release stopped: {err}", file=sys.stderr)
        print(
            "Resolve the reported issue, then rerun from publish-crates. "
            "If a merge stopped, resolve and commit it or run git merge --abort.",
            file=sys.stderr,
        )
        sys.exit(1)
