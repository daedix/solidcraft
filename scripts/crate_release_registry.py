"""Package crates, verify them through Cargo, and publish to qubit in dependency order."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import tomllib

REGISTRY = "qubit"
CRATES_IO = "https://github.com/rust-lang/crates.io-index"
CONSUMER_ROOTS = {
    "solidcraft-control", "solidcraft-egui", "solidcraft-engine", "solidcraft-gpu",
    "solidcraft-io", "solidcraft-kernel", "solidcraft-kernel-api", "solidcraft-mcp",
    "solidcraft-viewport", "solidcraft-viewport-egui",
    "solidcraft-viewport-gpu",
    "solidcraft-control-egui", "solidcraft-eframe", "solidcraft-space-mouse",
    "solidcraft-theme", "solidcraft-ui-registry", "solidcraft-ui-text-macros", "solidcraft-window-gpu",
}


def cargo(directory, *args, capture=False):
    return subprocess.run(
        ["cargo", *args],
        cwd=directory,
        check=not capture,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def registry_index(root):
    override = os.environ.get("CARGO_REGISTRIES_QUBIT_INDEX")
    if override:
        return override
    cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    locations = [cargo_home, *(path / ".cargo" for path in reversed([root, *root.parents]))]
    index = None
    for directory in locations:
        config = directory / "config"
        if not config.is_file():
            config = directory / "config.toml"
        if config.is_file():
            with config.open("rb") as stream:
                index = tomllib.load(stream).get("registries", {}).get(REGISTRY, {}).get("index", index)
    if not index:
        raise ValueError("Cargo registry qubit needs an index in Cargo configuration")
    return index


def stage_inputs(root, packages):
    """Stage the same inventoried content as package-inputs.py, scoped to these packages."""
    for package in packages:
        directory = (root / package["manifest"]).parent
        inventory = directory / "package-inputs.txt"
        if not inventory.is_file():
            continue
        for entry in inventory.read_text().splitlines():
            source = (root / entry).resolve(strict=True)
            embedded = directory / "embedded"
            destination = embedded / entry
            if not source.is_relative_to(root) or not destination.resolve().is_relative_to(embedded):
                raise ValueError(f"Package input escapes its directory: {entry}")
            if destination.exists() or destination.is_symlink():
                raise ValueError(f"Package input already staged: {destination}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            yield source, destination


def archive_for(target, package):
    return target / "package" / f'{package["name"]}-{package["version"]}.crate'


def package_args(root, package, target):
    return (
        "--registry", REGISTRY,
        "--manifest-path", str(root / package["manifest"]),
        "--target-dir", str(target),
    )


def crate_index_path(name):
    if len(name) < 3:
        return Path(str(len(name))) / name
    if len(name) == 3:
        return Path("3") / name[0] / name
    return Path(name[:2]) / name[2:4] / name


def add_to_local_registry(registry, archive, package, index):
    name = package["name"]
    version = package["version"]
    with tarfile.open(archive, "r:gz") as tar:
        entry = tar.extractfile(f"{name}-{version}/Cargo.toml")
        if entry is None:
            raise ValueError(f"Missing normalized manifest in {archive}")
        manifest = tomllib.loads(entry.read().decode())
    dependencies = []
    for target, tables in [(None, manifest), *manifest.get("target", {}).items()]:
        for table, kind in [
            ("dependencies", "normal"), ("build-dependencies", "build"),
            ("dev-dependencies", "dev"),
        ]:
            for alias, dep in tables.get(table, {}).items():
                if isinstance(dep, str):
                    dep = {"version": dep}
                origin = dep.get("registry-index", CRATES_IO)
                dependencies.append({
                    "name": alias, "req": dep["version"], "target": target, "kind": kind,
                    "features": dep.get("features", []), "optional": dep.get("optional", False),
                    "default_features": dep.get("default-features", True),
                    "registry": None if origin == index else origin,
                    "package": dep.get("package"),
                })
    package_metadata = manifest["package"]
    index_entry = {
        "name": name, "vers": version, "deps": dependencies,
        "cksum": sha256(archive), "features": {}, "features2": manifest.get("features", {}),
        "links": package_metadata.get("links"), "rust_version": package_metadata.get("rust-version"),
        "yanked": False, "v": 2,
    }
    shutil.copyfile(archive, registry / archive.name)
    path = registry / "index" / crate_index_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(index_entry) + "\n")


def write_consumer(directory, packages):
    directory.mkdir()
    (directory / "src").mkdir()
    dependencies = ['serde_json = "1"']
    for package in packages:
        name = package["name"]
        if name not in CONSUMER_ROOTS:
            continue
        clause = f'package = "{name}", version = "={package["version"]}", registry = "{REGISTRY}"'
        if name == "solidcraft-engine":
            clause += ', features = ["bundled-render-library", "profile", "raytrace-cpu"]'
        if name == "solidcraft-eframe":
            clause += (
                ', default-features = false, features = ["persistence", "default_fonts", '
                '"wgpu", "accesskit", "wayland", "x11", "links", "clipboard", "glow"]'
            )
        if name == "solidcraft-space-mouse":
            clause += ', features = ["serde"]'
        alias = "egui" if name == "solidcraft-egui" else name
        dependencies.append(f"{alias} = {{ {clause} }}")
    header = (
        '[package]\nname = "solidcraft-release-check"\nversion = "0.0.0"\nedition = "2024"\n'
        "publish = false\n\n[dependencies]\n"
    )
    (directory / "Cargo.toml").write_text(header + "\n".join(sorted(dependencies)) + "\n")
    code = """fn main() {
    assert_eq!(
        solidcraft_kernel::which(solidcraft_kernel_api::OpKind::Box),
        solidcraft_kernel::Which::Solidcore,
    );
    let mut session = solidcraft_engine::Session::default();
    session.execute("solid.box", &serde_json::json!({"length": 2, "width": 3, "height": 4}))
        .expect("create a solid");
    let bytes = solidcraft_io::write_design(&session.doc).expect("write design");
    solidcraft_io::read_design(&bytes).expect("read design");
    let viewport = solidcraft_viewport::Scene::default();
    let camera = solidcraft_viewport::Camera::default();
    assert!(solidcraft_viewport::render_png(&viewport, &camera, 16, 16).is_some());
    let _: fn(&egui::Painter, egui::Rect, egui::Color32, Option<egui::Color32>, egui::Color32) =
        solidcraft_viewport_egui::paint_background;
}
"""
    (directory / "src/main.rs").write_text(code)


def check_consumer(directory, target, packages, index, source_args=()):
    configured_target = os.environ.get("CARGO_TARGET_DIR")
    if configured_target:
        target = Path(configured_target).resolve()
    consumer = directory / "consumer"
    write_consumer(consumer, packages)
    cargo(
        consumer, "run", "--target-dir", str(target),
        "--config", "profile.dev.debug = 0", "--config", "profile.dev.incremental = false",
        *source_args,
    )
    expected_source = index if index.startswith("sparse+") else f"registry+{index}"
    with (consumer / "Cargo.lock").open("rb") as stream:
        locked = tomllib.load(stream)["package"]
    for package in packages:
        entries = [entry for entry in locked if entry["name"] == package["name"]]
        if (not entries and package["name"] in CONSUMER_ROOTS) or any(
            entry["version"] != package["version"]
            or entry.get("source") != expected_source
            or not entry.get("checksum")
            for entry in entries
        ):
            raise ValueError(f'Package {package["name"]} did not resolve from the qubit registry')


def preflight(root, directory, packages, index):
    registry = directory / "registry"
    registry.mkdir()
    (registry / "index").mkdir()
    target = directory / "package-target"
    source_args = (
        "--config", f"source.qubit.registry = {json.dumps(index)}",
        "--config", 'source.qubit.replace-with = "crate-release-preflight"',
        "--config", f"source.crate-release-preflight.local-registry = {json.dumps(str(registry))}",
    )
    for package in packages:
        cargo(root, "package", *package_args(root, package, target), "--no-verify", "--allow-dirty", *source_args)
        add_to_local_registry(registry, archive_for(target, package), package, index)
    check_consumer(directory, directory / "consumer-target", packages, index, source_args)


def published_checksum(directory, package, index):
    name = package["name"]
    version = package["version"]
    result = cargo(directory, "info", "--registry", REGISTRY, f"{name}@{version}", capture=True)
    if result.returncode:
        if f"could not find `{name}@{version}` in registry" in result.stderr:
            return None
        raise RuntimeError(result.stderr.strip() or f"Cannot query {name}@{version}")
    probe = directory / "checksum-probe"
    probe.mkdir(exist_ok=True)
    (probe / "src").mkdir(exist_ok=True)
    (probe / "src/lib.rs").touch()
    (probe / "Cargo.lock").unlink(missing_ok=True)
    (probe / "Cargo.toml").write_text(
        '[package]\nname = "solidcraft-release-checksum"\nversion = "0.0.0"\nedition = "2024"\n'
        f'[dependencies]\nprobe = {{ package = "{name}", version = "={version}", '
        f'registry = "{REGISTRY}", default-features = false }}\n'
    )
    cargo(probe, "generate-lockfile")
    with (probe / "Cargo.lock").open("rb") as stream:
        entries = tomllib.load(stream)["package"]
    expected = index if index.startswith("sparse+") else f"registry+{index}"
    for entry in entries:
        if entry["name"] == name and entry["version"] == version and entry.get("source") == expected:
            return entry["checksum"]
    raise ValueError(f"Registry version {name}@{version} has no checksum in Cargo.lock")


def publish(root, directory, packages, index):
    target = directory / "package-target"
    for package in packages:
        arguments = package_args(root, package, target)
        cargo(root, "package", *arguments, "--no-verify", "--allow-dirty")
        archive = archive_for(target, package)
        checksum = sha256(archive)
        published = published_checksum(directory, package, index)
        if published is None:
            cargo(root, "publish", *arguments, "--no-verify", "--allow-dirty")
            published = published_checksum(directory, package, index)
        if published != checksum:
            raise ValueError(f'Registry checksum differs for {archive.name}: local {checksum}, registry {published}')
        print(f"Verified registry checksum for {archive.name}", flush=True)
    check_consumer(directory, directory / "consumer-target", packages, index)


def workspace_locks(root, packages):
    """Keep Cargo's packaging resolution from changing the release checkout."""
    directories = {
        parent for package in packages for parent in (root / package["manifest"]).parents
        if parent.is_relative_to(root) and (parent / "Cargo.toml").is_file()
    }
    return {
        lock: lock.read_bytes() if lock.is_file() else None
        for lock in (directory / "Cargo.lock" for directory in directories)
    }


def restore_locks(locks):
    for path, previous in locks.items():
        if previous is None:
            path.unlink(missing_ok=True)
        elif not path.exists() or path.read_bytes() != previous:
            path.write_bytes(previous)


def run(root, mode, manifest):
    root = Path(root).resolve()
    packages = manifest["packages"]
    index = registry_index(root)
    staged = []
    locks = workspace_locks(root, packages)
    try:
        for source, destination in stage_inputs(root, packages):
            staged.append(destination)
            shutil.copyfile(source, destination)
        with tempfile.TemporaryDirectory(prefix="solidcraft-crate-release-") as temporary:
            directory = Path(temporary)
            shutil.copyfile(root / "rust-toolchain.toml", directory / "rust-toolchain.toml")
            preflight(root, directory, packages, index)
            if mode == "publish":
                upload = directory / "upload"
                upload.mkdir()
                publish(root, upload, packages, index)
            elif mode != "verify":
                raise ValueError(f"Unknown release mode {mode}")
    finally:
        restore_locks(locks)
        for path in staged:
            path.unlink(missing_ok=True)
