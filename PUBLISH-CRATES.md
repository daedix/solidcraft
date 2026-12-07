# Publishing SolidCraft crates to qubit

The fork's `main` mirrors the official `upstream/main`. The `publish-crates` branch holds
the release tools and merges changes from `main`. Each release uses a separate Git worktree
and records its transformed manifests on a `release/crates-<upstream>-r<N>` branch.

Run the scripts from a clean checkout of `publish-crates` on Linux or macOS. They require
Bash, Git, the Rust toolchain pinned by SolidCraft, Python 3.12 or newer and
[`tomlkit` 0.13.3](https://pypi.org/project/tomlkit/0.13.3/). Install the Python dependency
in your normal development environment or in an activated virtual environment.

```sh
python3 -m pip install 'tomlkit==0.13.3'
git remote -v
git switch publish-crates
```

Cargo must have the `qubit` registry and a credential provider configured. Git must have
push access to the fork configured as `origin`. Review the fetch and push URLs before
running the update script. The qubit release uses the SolidCore backend.

## Choose a script

| Script | Use |
| --- | --- |
| `./scripts/update-and-publish-crates.sh` | Fetch both remotes, fast-forward `main` to `upstream/main`, push it to the fork, merge it into `publish-crates`, push that branch and run the publisher. |
| `./scripts/publish-crates.sh` | Prepare and publish the already synchronized source. Use this after reviewing a snapshot or when resuming publication. |

Use `./scripts/publish-crates.sh --prepare-only` to generate and verify a local release
snapshot before an upload. The update script also accepts `--prepare-only` to fetch and
merge locally before preparing the snapshot.

The publisher derives the package list from the selected library entry points and their
normal, build and target dependencies, including optional dependencies. It uses package
aliases to preserve Rust import names. The generated kernel manifest omits the experimental
`backend-occt` feature and its native dependency. The upstream build configuration stays
in the tooling branch for future merges.
The generated `crates-release.json` records the upstream commit, tooling commit, revision
and exact package names and versions in publishing order. The scripts choose the revision
automatically: a changed upstream commit starts at revision 1, while another successful
release of the same upstream commit increments the previous revision. An interrupted
release resumes its existing revision when its source snapshot is unchanged. Versions contain the original
crate version, the private revision and a prefix of the upstream commit, for example
`0.54.0-qubit.1.g082858b82cfd`.

## Recover or inspect a release

When an update hits a merge conflict, resolve and commit it, or abort the merge before
running the update again. When a release fails, run the publisher again from the same
`publish-crates` commit to resume that snapshot. Keep the generated worktree and report
the failing package if the retry stops again. The publisher skips a version only when its
registry checksum matches the local archive. If a partially published snapshot needs
correction, commit the fix and run the publisher again; it will allocate the next revision.
Keep released versions immutable.

After the registry consumer check succeeds, the script publishes the snapshot branch
and its fixed `crates/<upstream>-r<N>` tag. It also moves `crates/latest-published` to that
commit. The upstream identifier is an official version tag at the upstream commit when
available, or the commit's short hash.

To inspect the latest successful release from a fresh or existing clone, fetch the
moving tag explicitly.

```sh
git fetch origin +refs/tags/crates/latest-published:refs/tags/crates/latest-published
git switch --detach crates/latest-published
```

Read `crates-release.json` at that commit for the dependency declarations to use in a
consumer. For example, a consumer that calls both the viewport and egui must select the
matching `solidcraft-viewport-egui` and `solidcraft-egui` packages from the same release.
Use the matching `solidcraft-eframe` and its patched egui/winit dependencies for desktop
and Web hosts that use the SolidCraft patches. The native AccessKit and optional glutin
adapters are repackaged against the same patched winit so window types match. When invoking `solidcraft-ui-text-macros`,
keep the consumer's English catalog at `assets/locales/en.json` in the invoking crate or
its workspace, with the optional shared and pending catalogs in their usual paths.
In the consumer manifest, set `registry = "qubit"` and use Cargo's `package` field when the
local dependency name differs from the published name.

Make release tooling fixes on `publish-crates`. New snapshots are generated from that
branch after the next upstream merge.
