#!/usr/bin/env python3
"""Plan and generate qubit release manifests from the upstream Cargo workspaces."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import tomlkit

REGISTRY = "qubit"
MANIFEST = "crates-release.json"
ROOTS = {
    "solidcraft-engine", "solidcraft-io", "solidcraft-mcp", "solidcraft-control",
    "solidcraft-viewport", "solidcraft-viewport-gpu", "solidcraft-viewport-egui",
    "solidcraft-gpu", "solidcraft-control-egui", "solidcraft-space-mouse",
    "solidcraft-theme", "solidcraft-ui-registry", "solidcraft-ui-text-macros",
    "solidcraft-window-gpu",
}
PATCH_ROOTS = {"eframe"}
WINIT_ADAPTERS = {"accesskit_winit", "glutin-winit"}
RENAMES = {
    "accesskit_winit": "solidcraft-accesskit-winit",
    "glutin-winit": "solidcraft-glutin-winit",
    "solidcore": "solidcore-core",
    "cad-geom": "solidcore-cad-geom",
    "cad-mesh": "solidcore-cad-mesh",
    "cad-nurbs": "solidcore-cad-nurbs",
    "cad-values": "solidcore-cad-values",
    "craft-plugin": "solidcraft-plugin",
    "craft-plugin-wasm": "solidcraft-plugin-wasm",
    "craft-script": "solidcraft-script",
}
PATCHES = {
    "ecolor", "eframe", "egui", "egui-wgpu", "egui-winit", "egui_glow",
    "emath", "epaint", "epaint_default_fonts", "winit",
}
DEPENDENCIES = ("dependencies", "build-dependencies", "dev-dependencies")


@dataclass(frozen=True)
class Edge:
    manifest: Path
    table: Mapping
    alias: str
    options: Mapping
    target: Path
    inherited: bool
    development: bool


class Workspace:
    """Resolve local dependencies before changing any Cargo names."""

    def __init__(self, root):
        self.root = root
        tracked = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "Cargo.toml", "*/Cargo.toml"], cwd=root,
        ).decode().split("\0")
        self.documents = {root / p: tomlkit.parse((root / p).read_text()) for p in tracked if p}
        self.original_contents = {path: tomlkit.dumps(doc) for path, doc in self.documents.items()}
        self.restrict_kernel_backend()
        self.patch_table = self.documents[root / "Cargo.toml"].get("patch", {}).get("crates-io", {})
        self.patch_paths = {}
        for alias, options in self.patch_table.items():
            name = options.get("package", alias)
            if "path" not in options:
                raise ValueError(f"Add a release policy for the crates.io patch {alias}")
            self.patch_paths[name] = (root / options["path"] / "Cargo.toml").resolve()
        # Registry packages must use the same winit type as the patched egui family.
        # The source workspace's global patch handles this before packaging.
        self.patch_paths.update({
            name: root / "vendor/qubit-winit-adapters" / name / "Cargo.toml"
            for name in WINIT_ADAPTERS
        })
        self.package_paths = {}
        for path, document in self.documents.items():
            package = document.get("package")
            if package is not None and not path.is_relative_to(root / "vendor"):
                if len(path.relative_to(root).parts) == 3 or path.parent == root / "crates/kernel/services":
                    self.package_paths[package["name"]] = path

    def restrict_kernel_backend(self):
        for crate in ("kernel", "kernel-solidcore"):
            path = self.root / "crates" / crate / "Cargo.toml"
            kernel = self.documents.get(path)
            if kernel is None:
                continue
            kernel.get("features", {}).pop("backend-occt", None)
            if kernel["dependencies"].pop("occt-capi", None) is not None:
                self.omit_occt_example(path, kernel)

        # The release keeps upstream's feature guards, but Cargo cannot enable them.
        lints = self.documents[self.root / "Cargo.toml"]["workspace"]["lints"]["rust"]
        unexpected = lints.get("unexpected_cfgs")
        if unexpected is None:
            unexpected = tomlkit.inline_table()
            unexpected["level"] = "warn"
            unexpected["check-cfg"] = []
            lints["unexpected_cfgs"] = unexpected
        unexpected["check-cfg"].append('cfg(feature, values("backend-occt"))')

    def omit_occt_example(self, path, kernel):
        # Keep the experimental source available in the snapshot without exposing
        # its example as an auto-discovered Cargo target.
        kernel["package"]["autoexamples"] = False
        examples = tomlkit.aot()
        for example in kernel.get("example", []):
            if "backend-occt" not in example.get("required-features", []):
                examples.append(example)
        names = {example["name"] for example in examples}
        directory = path.parent / "examples"
        discovered = {file.stem for file in directory.glob("*.rs")}
        discovered.update(file.parent.name for file in directory.glob("*/main.rs"))
        for name in sorted(discovered - names - {"occt_matrix"}):
            example = tomlkit.table()
            example["name"] = name
            examples.append(example)
        kernel["example"] = examples

    def workspace(self, path):
        document = self.documents[path]
        explicit = document.get("package", {}).get("workspace")
        if explicit:
            return (path.parent / explicit / "Cargo.toml").resolve()
        for parent in path.parents:
            candidate = parent / "Cargo.toml"
            if "workspace" in self.documents.get(candidate, {}):
                return candidate
        return None

    def edge(self, path, table, alias, development=False, *, allow_patch=True):
        value = table[alias]
        options = dict(value) if isinstance(value, Mapping) else {"version": value}
        workspace_path = self.workspace(path)
        inherited = options.get("workspace", False)
        base = path
        if inherited:
            base = workspace_path
            value = self.documents[base]["workspace"]["dependencies"][alias]
            options = dict(value) if isinstance(value, Mapping) else {"version": value}
        original = options.get("package", alias)
        if "path" in options:
            target = (base.parent / options["path"] / "Cargo.toml").resolve()
        elif allow_patch and "git" not in options and "registry" not in options:
            target = self.patch_paths.get(original)
        else:
            target = None
        return Edge(path, table, alias, options, target, inherited, development) if target else None

    def edges(self, path):
        document = self.documents[path]
        for section in [document, *document.get("target", {}).values()]:
            for kind in DEPENDENCIES:
                table = section.get(kind, {})
                for alias in table:
                    edge = self.edge(path, table, alias, kind == "dev-dependencies")
                    if edge:
                        yield edge

    def release_plan(self, revision, upstream, upstream_tag, patched=False):
        marker = ".patched" if patched else ""
        version = f"{upstream_tag[1:]}-qubit.{revision}{marker}.g{upstream[:12]}"
        roots = {self.package_paths[name] for name in ROOTS}
        roots.update(self.patch_paths[name] for name in PATCH_ROOTS)
        graph = {}
        pending = sorted(roots)
        while pending:
            path = pending.pop()
            if path in graph:
                continue
            if path not in self.documents:
                raise ValueError(f"Dependency manifest is not tracked: {path}")
            dependencies = {edge.target for edge in self.edges(path) if not edge.development}
            graph[path] = dependencies
            pending.extend(sorted(dependencies - graph.keys()))
        result = {}
        while graph:
            ready = sorted(path for path, deps in graph.items() if deps <= result.keys())
            if not ready:
                raise ValueError(f"Cycle in release dependencies: {sorted(graph)}")
            for path in ready:
                package = self.documents[path]["package"]
                original = package["name"]
                name = RENAMES.get(original, original)
                if path.is_relative_to(self.root / "vendor/egui") or original in PATCHES:
                    name = f"solidcraft-{original.replace('_', '-')}"
                if not name.startswith(("solidcraft-", "solidcore-")):
                    raise ValueError(f"Add a published name for {original} ({path})")
                if any(entry["name"] == name for entry in result.values()):
                    raise ValueError(f"Duplicate published package name: {name}")
                result[path] = {
                    "original": original, "name": name, "version": version,
                    "manifest": str(path.relative_to(self.root)),
                }
                del graph[path]
        return result

    def generate(self, plan):
        # Resolve all edges against the original manifests before editing workspace inheritance.
        edges = [edge for path in self.documents for edge in self.edges(path)]
        workspace_edges = []
        for path, document in self.documents.items():
            table = document.get("workspace", {}).get("dependencies", {})
            for alias in table:
                edge = self.edge(path, table, alias)
                if edge:
                    workspace_edges.append(edge)
        for edge in edges:
            if edge.target not in plan:
                if edge.manifest not in plan or not edge.development:
                    continue
            if edge.inherited and not (edge.development and edge.manifest in plan):
                continue
            self.rewrite(edge, plan)
        for edge in workspace_edges:
            if edge.target in plan:
                self.rewrite(edge, plan)
        for path, entry in plan.items():
            document = self.documents[path]
            package = document["package"]
            package["name"] = entry["name"]
            package["version"] = entry["version"]
            package["publish"] = [REGISTRY]
            if entry["original"] == "winit" and not (path.parent / "README.md").exists():
                # The upstream vendor snapshot has no README, but its manifest names one.
                package["readme"] = False
            self.bundle_licenses(path, package)
            if entry["name"] != entry["original"]:
                if "lib" not in document:
                    document["lib"] = tomlkit.table()
                if "name" not in document["lib"]:
                    document["lib"]["name"] = entry["original"].replace("-", "_")
        for alias in list(self.patch_table):
            del self.patch_table[alias]
        for path, document in self.documents.items():
            if "workspace" not in document:
                continue
            members = [
                str(member.parent.relative_to(path.parent))
                for member in plan
                if member != path and self.workspace(member) == path
            ]
            if members:
                document["workspace"]["members"] = sorted(members)
                document["workspace"].pop("default-members", None)
        for path, document in self.documents.items():
            output = tomlkit.dumps(document)
            if output != self.original_contents[path]:
                path.write_text(output)

    def bundle_licenses(self, path, package):
        if path.is_relative_to(self.root / "vendor/egui"):
            directory = self.root / "vendor/egui"
            names = ("LICENSE-APACHE", "LICENSE-MIT")
        elif path.is_relative_to(self.root / "solidcore"):
            directory = self.root / "solidcore"
            names = ("LICENSE", "NOTICE")
        elif any(path.is_relative_to(self.root / "vendor" / directory)
                 for directory in ("winit", "qubit-winit-adapters")):
            return  # These packages already include their upstream licenses.
        else:
            directory = self.root
            names = ("LICENSE-APACHE", "LICENSE-MIT", "NOTICE")
        for name in names:
            destination = path.parent / name
            if not destination.exists():
                shutil.copyfile(directory / name, destination)
        if "include" in package:
            for name in names:
                if name not in package["include"]:
                    package["include"].append(name)

    def rewrite(self, edge, plan):
        options = dict(edge.options)
        if edge.inherited:
            local = edge.table[edge.alias]
            options.update({key: value for key, value in local.items() if key != "workspace"})
            options["features"] = sorted(set(edge.options.get("features", [])) | set(local.get("features", [])))
        options["path"] = os.path.relpath(edge.target.parent, edge.manifest.parent)
        if edge.target in plan:
            entry = plan[edge.target]
            options["package"] = entry["name"]
        if edge.development and edge.manifest in plan:
            # Cargo drops path-only dev dependencies when packaging. Keeping registry
            # versions here would turn test-only cycles into publication dependencies.
            options.pop("version", None)
            options.pop("registry", None)
        else:
            options["version"] = "=" + entry["version"]
            options["registry"] = REGISTRY
        inline = tomlkit.inline_table()
        inline.update(options)
        edge.table[edge.alias] = inline


def bundle_plugin_interfaces(root, plan):
    host = root / "crates/craft-plugin-wasm"
    if host / "Cargo.toml" not in plan:
        return
    source = root / "crates/craft-plugin"
    destination = host / "package-wit"
    destination.mkdir()
    manifest = host / "Cargo.toml"
    document = tomlkit.parse(manifest.read_text())
    if "include" in document["package"]:
        document["package"]["include"].append("package-wit/**")
        manifest.write_text(tomlkit.dumps(document))
    for name in ("wit", "wit-0.1", "wit-host"):
        shutil.copytree(source / name, destination / name)
    for path in host.rglob("*.rs"):
        original = path.read_text()
        rewritten = original.replace("../craft-plugin/wit", "package-wit/wit")
        if original != rewritten:
            path.write_text(rewritten)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    from crate_release_git import STABLE_TAG

    for name in ("plan", "generate"):
        command = commands.add_parser(name)
        command.add_argument("--revision", type=int, required=True)
        command.add_argument("--upstream", required=True)
        command.add_argument("--tag", required=True)
        command.add_argument("--source", required=name == "generate")
        command.add_argument("--tooling", required=name == "generate")
        command.add_argument("--patch", action="append", default=[], help=argparse.SUPPRESS)
    for name in ("verify", "publish"):
        commands.add_parser(name)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.command in {"verify", "publish"}:
        from crate_release_registry import run

        run(root, args.command, json.loads((root / MANIFEST).read_text()))
        return
    if args.revision < 1:
        parser.error("--revision must be positive")
    if not re.fullmatch(r"[0-9a-f]{40,64}", args.upstream):
        parser.error("--upstream must be a full commit hash")
    if not STABLE_TAG.fullmatch(args.tag):
        parser.error("--tag must name a stable release (vX.Y.Z)")
    workspace = Workspace(root)
    plan = workspace.release_plan(args.revision, args.upstream, args.tag, patched=bool(args.patch))
    manifest = {
        "source": args.source, "upstream": args.upstream, "upstream_tag": args.tag,
        "tooling": args.tooling, "revision": args.revision,
        "registry": REGISTRY, "patches": args.patch, "packages": list(plan.values()),
    }
    output = json.dumps(manifest, indent=2) + "\n"
    if args.command == "generate":
        workspace.generate(plan)
        bundle_plugin_interfaces(root, plan)
        workspaces = sorted({workspace.workspace(path) for path in plan} - {None})
        for path in workspaces:
            subprocess.run(
                ["cargo", "metadata", "--format-version", "1", "--manifest-path", str(path)],
                cwd=root, stdout=subprocess.DEVNULL, check=True,
            )
        (root / MANIFEST).write_text(output)
    else:
        print(output, end="")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
