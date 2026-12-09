# Publishing SolidCraft crates to qubit

The `publish-crates` branch holds the fork's release tools. Each release starts from an
official stable upstream tag and overlays the fork's publishing files. The resulting
manifests are recorded in a separate worktree on `release/crates-<tag>-r<N>`.
Synchronizing the fork's `main` mirror is independent of crate publication.

Run the scripts from a clean checkout of `publish-crates` on Linux or macOS. They require
Bash, Git, GitHub CLI (`gh`), the Rust toolchain pinned by the selected release, Python 3.12 or newer and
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
| `./scripts/update-and-publish-crates.sh` | Fast-forward the tooling branch from the fork, then fetch the selected upstream tag and publish. |
| `./scripts/publish-crates.sh` | Use the current tooling checkout, fetch the selected upstream tag and publish. |

Both scripts default to the highest numeric `vX.Y.Z` tag with a published GitHub Release
marked stable. If selection or tag verification fails, publication stops. Pass
`--tag v0.53.0` (or `--tag 0.53.0`) to select a specific official stable release.
Use `--prepare-only` to generate and verify the release snapshot locally without uploads
or pushes. For an upload, the tooling checkout must match `origin/publish-crates`.

The publisher derives the package list from the selected library entry points and their
normal, build and target dependencies, including optional dependencies. It uses package
aliases to preserve Rust import names. The generated kernel manifest omits the experimental
`backend-occt` feature and its native dependency. The upstream build configuration stays
in the tooling branch for future merges.
The generated `crates-release.json` records the upstream tag, upstream commit, tooling
commit, source snapshot, revision and exact package names and versions in publishing order. The scripts choose the revision
automatically: a changed upstream commit starts at revision 1, while another successful
release of the same upstream commit increments the previous revision. An interrupted
release resumes its existing revision when its source snapshot is unchanged. All crates in a batch share the same version. New unpatched batches use versions such as `0.58.0-qubit.1`; older published versions may include an upstream commit suffix. The manifest records the full upstream commit for every batch.

## Recover or inspect a release

When a release fails, run the publisher again from the same `publish-crates` commit with
the same explicit `--tag` to resume that snapshot, even if a newer stable tag has appeared. Keep the generated worktree and report
the failing package if the retry stops again. The publisher skips a version only when its
registry checksum matches the local archive. If a partially published snapshot needs
correction, commit the fix and run the publisher again; it will allocate the next revision.
Keep released versions immutable.

After the registry consumer check succeeds, the script publishes the snapshot branch
and its fixed `crates/<upstream>-r<N>` tag. It also moves `crates/latest-published` to that
commit. New batches use the official stable tag in their branch and tag names.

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

Make release tooling fixes on `publish-crates`. The next run combines that tooling
with the selected upstream tag.

## Release-specific source patches

Store unified Git diffs under `scripts/crate-release-patches/<upstream-tag>/`.
Use paths relative to the upstream repository root and numeric file prefixes
to make application order explicit. Commit the patches on `publish-crates`.
The publisher applies them to the selected tag in a temporary Git index before
generating crate manifests. A patch that no longer applies stops preparation
before any package upload. The release snapshot records the patched source tree
and the tooling commit supplying the patches. The manifest lists the applied
patches in order, and patched versions end in `.patched`, for example
`0.58.0-qubit.3.patched`. All crates in the batch use the same
suffix so normal and patched dependencies do not mix.

To publish both variants of a new upstream tag, first run the publisher with
`--tag <tag> --without-patches`. Then publish again with `--tag <tag>` to apply
the patches. If the original batch is already available, publish only the
patched batch and keep the original version available.
