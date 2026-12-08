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
import tempfile


CURRENT = "refs/tags/crates/latest-published"
TOOL_BRANCH = "publish-crates"
UPSTREAM_TAGS = "refs/crate-release/upstream-tags"
MANIFEST = "crates-release.json"
RELEASES = "repos/tangency-labs/solidcraft/releases"
STABLE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
PATCH_ROOT = "scripts/crate-release-patches"
TOOL_PATHS = (
    "PUBLISH-CRATES.md",
    "scripts/crate_release.py",
    "scripts/crate_release_git.py",
    "scripts/crate_release_registry.py",
    "scripts/publish-crates.sh",
    "scripts/update-and-publish-crates.sh",
    "vendor/qubit-winit-adapters",
)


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


def update_tooling():
    remote_tool = f"refs/remotes/origin/{TOOL_BRANCH}"
    run("git", "fetch", "--no-tags", "origin", f"refs/heads/{TOOL_BRANCH}:{remote_tool}")
    if not is_ancestor(remote_tool, "HEAD"):
        run("git", "merge", "--ff-only", remote_tool)


def stable_release(requested):
    command = ("gh", "api", "--hostname", "github.com")
    if requested:
        releases = [json.loads(subprocess.check_output((*command, f"{RELEASES}/tags/{requested}")))]
    else:
        pages = json.loads(subprocess.check_output(
            (*command, "--paginate", "--slurp", f"{RELEASES}?per_page=100")
        ))
        releases = [release for page in pages for release in page]
    candidates = []
    for release in releases:
        tag = release.get("tag_name", "")
        match = STABLE_TAG.fullmatch(tag)
        if (
            match and release.get("draft") is False and release.get("prerelease") is False
            and release.get("published_at") and (requested is None or tag == requested)
        ):
            candidates.append((tuple(map(int, match.groups())), tag))
    candidates.sort(reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[0] == candidates[1]):
        choices = ", ".join(dict.fromkeys(tag for _, tag in candidates)) or "none"
        raise ReleaseError(
            f"could not identify a unique stable release (candidates: {choices}); "
            "select an official stable release with --tag vX.Y.Z"
        )
    tag = candidates[0][1]
    tag_ref = f"{UPSTREAM_TAGS}/{tag}"
    try:
        run("git", "fetch", "--no-tags", "--refmap=", "upstream", f"+refs/tags/{tag}:{tag_ref}")
        upstream = git("rev-parse", "--verify", f"{tag_ref}^{{commit}}")
    except subprocess.CalledProcessError as error:
        raise ReleaseError(
            f"could not verify the upstream tag {tag}; retry synchronization or choose "
            "another official stable release with --tag vX.Y.Z"
        ) from error
    print(f"Selected upstream release {tag} at {upstream}", flush=True)
    return tag, upstream


def release_patches(tag, tooling):
    patch_dir = f"{PATCH_ROOT}/{tag}"
    return [
        path for path in git("ls-tree", "-r", "--name-only", tooling, "--", patch_dir).splitlines()
        if path.endswith(".patch")
    ]


def release_source(tag, upstream, tooling, patches):
    """Build a reproducible source commit from the tag and fork-owned tooling files."""
    with tempfile.TemporaryDirectory(prefix="solidcraft-release-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        subprocess.run(("git", "read-tree", upstream), env=env, check=True)
        paths = TOOL_PATHS
        if git("ls-tree", tooling, "--", PATCH_ROOT):
            paths += (PATCH_ROOT,)
        for path in paths:
            if git("ls-tree", upstream, "--", path):
                raise ReleaseError(f"upstream {tag} now owns {path}; reconcile the tooling overlay")
            if not git("ls-tree", tooling, "--", path):
                raise ReleaseError(f"release tooling is missing {path}")
        entries = subprocess.check_output(("git", "ls-tree", "-rz", tooling, "--", *paths))
        subprocess.run(("git", "update-index", "-z", "--index-info"), input=entries, env=env, check=True)
        for patch in patches:
            data = subprocess.check_output(("git", "show", f"{tooling}:{patch}"))
            print(f"Applying {patch}", flush=True)
            subprocess.run(("git", "apply", "--cached", "--whitespace=error"), input=data, env=env, check=True)
        tree = subprocess.check_output(("git", "write-tree"), text=True, env=env).strip()

    name, email, date = git("show", "-s", "--format=%an%x00%ae%x00%aI", tooling).split("\0")
    env = dict(os.environ)
    for role in ("AUTHOR", "COMMITTER"):
        env.update({
            f"GIT_{role}_NAME": name, f"GIT_{role}_EMAIL": email, f"GIT_{role}_DATE": date,
        })
    return subprocess.check_output(
        ("git", "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", upstream,
         "-m", f"Prepare source for SolidCraft {tag} with tooling {tooling}"),
        text=True, env=env,
    ).strip()


def is_ancestor(parent, commit):
    result = subprocess.run(
        ("git", "merge-base", "--is-ancestor", parent, commit), check=False
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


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


def prepare_snapshot(worktree, branch, source, upstream, tag, tooling, revision, commit, patches):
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
            "--revision", str(revision), "--source", source, "--tag", tag, "--tooling", tooling,
            *(argument for path in patches for argument in ("--patch", path)),
        )
        run("git", "add", "-A", cwd=worktree)
        run("git", "commit", "-m", f"Prepare qubit crate release {branch}", cwd=worktree)
        commit = git("rev-parse", "HEAD", cwd=worktree)

    info = snapshot_manifest(commit)
    if any(
        info.get(key) != expected
        for key, expected in (
            ("source", source), ("upstream", upstream), ("upstream_tag", tag),
            ("tooling", tooling), ("revision", revision),
        )
    ) or info.get("patches", []) != patches or git("rev-parse", f"{commit}^") != source:
        raise ReleaseError(f"release provenance does not match {branch}")
    print(f"Release snapshot {commit} at {worktree}", flush=True)
    return commit


def publish(prepare_only, requested, requested_tag, state, without_patches):
    check_remotes()
    label, upstream = stable_release(requested_tag)
    tooling = git("rev-parse", "HEAD")
    patches = [] if without_patches else release_patches(label, tooling)
    source = release_source(label, upstream, tooling, patches)
    refs = {}
    if not prepare_only:
        refs = remote_refs(
            CURRENT, f"refs/heads/{TOOL_BRANCH}",
            *(pattern for candidate in (label, upstream[:12]) for pattern in (
                f"refs/tags/crates/{candidate}-r*",
                f"refs/heads/release/crates-{candidate}-r*",
            )),
        )
        if refs.get(f"refs/heads/{TOOL_BRANCH}") != tooling:
            raise ReleaseError("push publish-crates to origin before publishing")

    tag = label
    revision, commit, label = choose_revision(label, source, upstream, requested, refs)
    branch, fixed = release_names(label, revision)
    branch_ref = "refs/heads/" + branch
    if fixed in refs:
        if not commit or refs[fixed] != commit or refs.get(branch_ref) != commit:
            raise ReleaseError(f"origin already uses {fixed} for another snapshot")
        print(f"Release revision: {revision} ({fixed}) already published at {commit}", flush=True)
        return

    worktree = state / branch.removeprefix("release/")
    commit = prepare_snapshot(worktree, branch, source, upstream, tag, tooling, revision, commit, patches)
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
    parser.add_argument("--tag", help="publish this official stable tag instead of the latest")
    parser.add_argument("--without-patches", action="store_true", help="publish the original upstream sources")
    parser.add_argument("--revision", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.tag is not None:
        args.tag = "v" + args.tag.removeprefix("v")
        if not STABLE_TAG.fullmatch(args.tag):
            parser.error("--tag must name a stable release (vX.Y.Z)")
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
            check_remotes()
            update_tooling()
            # The fast-forward may have replaced the script. Let the new process take the lock.
            lock.close()
            os.execv("./scripts/publish-crates.sh", ["./scripts/publish-crates.sh", *sys.argv[2:]])
        publish(args.prepare_only, args.revision, args.tag, releases, args.without_patches)


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError, ValueError, subprocess.CalledProcessError) as err:
        print(f"Crate release stopped: {err}", file=sys.stderr)
        print(
            "Resolve the reported issue, then rerun from publish-crates.",
            file=sys.stderr,
        )
        sys.exit(1)
