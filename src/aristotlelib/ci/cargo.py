"""The paths the Rust workspaces in an upload need from it, as its Cargo.toml files ask for them, read without Cargo."""

import codecs
import dataclasses
import enum
import fnmatch
import functools
import json
import posixpath
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

# tomli 2.3, as the manifest reads it: a Cargo.toml in TOML 1.1 syntax, which Cargo also takes, is passed over.
from aristotlelib._vendor import tomli as tomllib
from aristotlelib.printable import on_one_line

MANIFEST_NAME = "Cargo.toml"

MAX_LISTED = 100
"""The most missing paths the error names; it counts the rest."""

UPLOADED_FOLDER = "the folder the step uploads"

UPLOADED_FILES = "The step uploads the files git tracks in the folder it checks, less those a .gitignore rule matches."

ROOT_ADVICE = (
    "A crate that takes values from its workspace root with `workspace = true` needs that root in the upload: set "
    "--directory to the root's folder, or write the values in the crate's Cargo.toml in place of `workspace = true`."
)

VENDORED_ADVICE = (
    "Aristotle prepares none of the upload's Rust workspaces when a Cargo.toml in it asks for a path into the vendored "
    "sources a .cargo/config.toml names, so Rust code that depends on a crate Aristotle would fetch couldn't build: move "
    "that crate out of them, or take out the key that asks for it."
)

OUTSIDE_ADVICE = (
    "Aristotle prepares none of the upload's Rust workspaces when a Cargo.toml in it gives a workspace member, an "
    "exclude entry, a patch or package.workspace outside the folder the step uploads, so Rust code that depends on a "
    "crate Aristotle would fetch couldn't build: set --directory to a folder that holds that path, take out the key that "
    "asks for it, or keep that Cargo.toml out of the upload."
)

ABSOLUTE_ADVICE = (
    "Aristotle prepares none of the upload's Rust workspaces when a Cargo.toml in it gives an absolute path, even one "
    "into the upload, so Rust code that depends on a crate Aristotle would fetch couldn't build: write that path "
    "relative to the Cargo.toml, inside the folder the step uploads, take out the key that asks for it, or keep that "
    "Cargo.toml out of the upload."
)

SET_ASIDE_ADVICE = (
    "Aristotle sets aside the vendored sources a .cargo/config.toml names before it runs Cargo, so Cargo can't find a "
    "crate there: move that crate out of them, or take out the key that asks for it."
)

LEFT_OUT_ADVICE = (
    "Aristotle leaves a dependency on a relative path outside the folder the step uploads out of the workspace it "
    "prepares, so the Rust code that needs it couldn't build: set --directory to a folder that holds that path, or "
    "take out the key that asks for it."
)

_DEPENDENCY_TABLES = (
    ("dependencies",),
    ("dev-dependencies", "dev_dependencies"),
    ("build-dependencies", "build_dependencies"),
)
"""The tables Cargo reads dependencies from, at the top of a Cargo.toml and in each of its ``target`` tables, each by
the first of its spellings there."""

_DEV_TABLES = ("dev-dependencies", "dev_dependencies")

_INHERITED_PACKAGE_KEYS = frozenset(
    {
        "authors",
        "categories",
        "description",
        "documentation",
        "edition",
        "exclude",
        "homepage",
        "include",
        "keywords",
        "license",
        "license-file",
        "publish",
        "readme",
        "repository",
        "rust-version",
        "version",
    }
)
"""The ``[package]`` keys a package can take from its workspace root with ``workspace = true``."""

_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")

_GLOB = re.compile(r"[*?[]")


@dataclasses.dataclass(frozen=True)
class MissingPath:
    """A path a Cargo.toml in the upload asks for, which the upload lacks."""

    path: str
    """As the error names it."""
    manifest: str
    """The Cargo.toml that asks for it, by its path in the upload."""
    key: str
    """The dotted key in it that asks for it."""
    inherited_from: str = ""
    """For a dependency taken with ``workspace = true``: the key its path is written under, and in which Cargo.toml."""
    outside: bool = False
    """Whether it is a relative path outside the upload, and not a dependency, for which the server prepares none of
    the upload's workspaces."""
    absolute: bool = False
    """Whether it is an absolute path, for which the server prepares none of the upload's workspaces, wherever it is."""
    left_out: bool = False
    """Whether it is a dependency on a relative path outside the upload, which the server leaves out of the workspace
    it prepares."""
    root: bool = False
    """Whether it is the workspace root a crate inherits from with ``workspace = true``."""
    vendored: bool = False
    """Whether it is a path into vendored sources, which the server refuses, preparing none of the upload's
    workspaces."""
    set_aside: bool = False
    """Whether it is a path into vendored sources the server refuses nothing over but sets aside before Cargo runs."""

    def __str__(self) -> str:
        line = f"{self.path}, which {self.manifest} asks for in {self.key}"
        return on_one_line(f"{line}, inherited from {self.inherited_from}" if self.inherited_from else line)


@dataclasses.dataclass(frozen=True)
class Missing:
    """What an upload lacks that its Cargo.toml files ask for, as missing_paths() finds it."""

    top: list[MissingPath] = dataclasses.field(default_factory=list)
    """What the workspace at the upload's top needs, the one the Cargo.toml there belongs to, but a dependency on a
    relative path outside the upload, and the paths for which the server prepares none of its workspaces."""
    nested: list[MissingPath] = dataclasses.field(default_factory=list)
    """What only a workspace deeper in the upload needs, which the server prepares apart from the others, and any
    dependency on a relative path outside the upload, which it leaves out."""

    @property
    def every(self) -> list[MissingPath]:
        """Both in one list, shallowest Cargo.toml first."""
        return sorted([*self.top, *self.nested], key=lambda item: (item.manifest.count("/"), item.manifest))


def missing_paths(files: Mapping[str, Path]) -> Missing:
    """What the Rust workspaces in an upload need that it lacks, by the Cargo.toml files among ``files``, each path in
    the upload with the file it is read from, as Cargo loads the workspace at the upload's top and those the server runs
    it at: for each member, its path dependencies, the folder ``package.workspace`` names and, for one that inherits
    with ``workspace = true``, a workspace root; for each root, its members, its ``[patch]`` paths and the root its
    patches' crates inherit from; for a package Cargo reaches only as a dependency, the path dependencies it always needs
    and that root; and, in any Cargo.toml the server reads, what it refuses, preparing none of them, whatever Cargo
    loads: an absolute path, a member, exclude entry, patch or package.workspace outside the upload, and a path into
    vendored sources. A dependency on a relative path outside the upload, which the server leaves out, is named only
    as a workspace needs it, as one deeper in the upload is.

    Each is named once for each key that asks for it, in the order of the Cargo.toml files, shallowest first. A
    Cargo.toml that can't be read, isn't UTF-8 or isn't TOML 1.0 asks for nothing, and is taken as any root it could be.
    """
    vendored = _vendored(files)
    manifests = {
        path: _Manifest(path, _read(file), _starts_with_bom(file))
        for path, file in files.items()
        if posixpath.basename(path) == MANIFEST_NAME and not any(_holds(folder, path) for folder in vendored)
    }
    if not manifests:
        return Missing()
    return _Upload(files, manifests, vendored).missing()


def _vendored(files: Mapping[str, Path]) -> list[str]:
    """The folders of vendored sources a ``.cargo/config.toml`` or ``.cargo/config`` in the upload names, from the
    folder that holds its ``.cargo``, whose Cargo.toml files the server doesn't read; none inside another."""
    folders: list[str] = []
    for path in sorted(files, key=lambda p: p.count("/")):
        cargo_folder, name = posixpath.split(path)
        if posixpath.basename(cargo_folder) != ".cargo" or name not in ("config.toml", "config"):
            continue
        if any(_holds(folder, path) for folder in folders):
            continue
        sources = (_read(files[path]) or {}).get("source")
        for source in sources.values() if isinstance(sources, dict) else ():
            if isinstance(source, dict) and isinstance(directory := source.get("directory"), str):
                folder = _joined(posixpath.dirname(cargo_folder), directory)
                if folder and not _is_outside(folder):
                    folders.append(folder)
    return folders


def error(missing: Sequence[MissingPath]) -> str:
    """The error naming each of ``missing``, what the workspace at the upload's top needs, and what to do."""
    inside = _inside(missing)
    advice = [f"Upload {'it' if len(inside) == 1 else 'each one'}, or take it out of the workspace. {UPLOADED_FILES}"]
    return f"{_heading(missing, verdict=True)}{_listing(missing)}\n" + (
        "\n".join([*(advice if inside else []), *_other_advice(missing)])
    )


def warning(missing: Sequence[MissingPath], stopping: bool = False) -> str:
    """The warning naming each of ``missing``, what only a workspace deeper in the upload needs and any dependency on a
    relative path outside the upload, and why the run goes ahead, or, where other paths stop the step, as ``stopping``
    says, why these alone wouldn't."""
    left_out = any(item.left_out for item in missing)
    where = "in the upload" if left_out else "deeper in the upload"
    asks = (
        f"A Cargo.toml {where} asks for a path the upload lacks, so Cargo couldn't build the Rust code that needs it"
        if len(missing) == 1
        else f"Cargo.toml files {where} ask for paths the upload lacks, so Cargo couldn't build the Rust code that needs "
        "them"
    )
    alone = (
        "That path alone wouldn't stop the step" if len(missing) == 1 else "Those paths alone wouldn't stop the step"
    )
    prepares = (
        f"prepares the rest of the upload's Rust code without {'it' if len(missing) == 1 else 'them'}"
        if left_out
        else "prepares each Rust workspace on its own"
    )
    reason = f"{alone if stopping else 'The run goes ahead'}, as Aristotle {prepares}."
    return f"{asks}, and a run would get no verdict on that code:{_listing(missing)}\n" + _going_ahead(
        missing, reason, "that code"
    )


def warning_with_no_rust_property(missing: Sequence[MissingPath]) -> str:
    """The warning naming each of ``missing`` for a run whose properties are of kinds that can't be about Rust code,
    and why it goes ahead."""
    reason = (
        "The run goes ahead, as each property in the manifest is of kind sva or c_function_no_ub, which can't be about "
        "Rust code."
    )
    return f"{_heading(missing, verdict=False)}{_listing(missing)}\n" + _going_ahead(missing, reason, "Rust code too")


def _going_ahead(missing: Sequence[MissingPath], reason: str, checked: str) -> str:
    """A warning's ``reason``, then what to do to check ``checked``, for each kind of path ``missing`` holds."""
    inside = _inside(missing)
    upload = f" To check {checked}, upload {'it' if len(inside) == 1 else 'each one'}, or take it out of the workspace."
    first = f"{reason}{upload} {UPLOADED_FILES}" if inside else reason
    return "\n".join([first, *_other_advice(missing)])


def _inside(missing: Sequence[MissingPath]) -> list[MissingPath]:
    return [
        item
        for item in missing
        if not (item.outside or item.absolute or item.left_out or item.root or item.vendored or item.set_aside)
    ]


def _other_advice(missing: Sequence[MissingPath]) -> list[str]:
    """What to do for a workspace root above a crate, a path into vendored sources, refused or set aside, one outside
    the upload, an absolute one and a dependency outside the upload, where ``missing`` holds one."""
    return [
        *([ROOT_ADVICE] if any(item.root for item in missing) else []),
        *([VENDORED_ADVICE] if any(item.vendored for item in missing) else []),
        *([SET_ASIDE_ADVICE] if any(item.set_aside for item in missing) else []),
        *([OUTSIDE_ADVICE] if any(item.outside for item in missing) else []),
        *([ABSOLUTE_ADVICE] if any(item.absolute for item in missing) else []),
        *([LEFT_OUT_ADVICE] if any(item.left_out for item in missing) else []),
    ]


def _heading(missing: Sequence[MissingPath], verdict: bool) -> str:
    """The first line of a message naming ``missing``: what the upload lacks, or what it gives for which the server
    prepares none of its workspaces, then, as ``verdict`` asks, the Rust code a run would get no verdict on."""
    refused = [item for item in missing if item.outside or item.absolute or item.vendored]
    if not refused:
        line = (
            "The upload lacks a path that a Cargo.toml in it asks for, so Cargo couldn't build the Rust code that needs it"
            if len(missing) == 1
            else "The upload lacks paths that its Cargo.toml files ask for, so Cargo couldn't build the Rust code that "
            "needs them"
        )
        code = "that code"
    elif len(refused) == len(missing):
        gives = (
            "A Cargo.toml in the upload gives a path"
            if len(missing) == 1
            else "Cargo.toml files in the upload give paths"
        )
        line = f"{gives} for which Aristotle would prepare none of the upload's Rust workspaces"
        code = "Rust code that depends on a crate Aristotle would fetch"
    else:
        line = (
            "Cargo.toml files in the upload ask for paths that it lacks, and give paths for which Aristotle would prepare "
            "none of the upload's Rust workspaces"
        )
        code = "Rust code that needs a path the upload lacks or a crate Aristotle would fetch"
    return f"{line}, and a run would get no verdict on {code}:" if verdict else f"{line}:"


def _listing(missing: Sequence[MissingPath]) -> str:
    """Each of ``missing`` on a line of its own, MAX_LISTED of them, then a count of the rest."""
    lines = [f"\n  {item}" for item in missing[:MAX_LISTED]]
    if len(missing) > MAX_LISTED:
        lines.append(f"\n  ... and {len(missing) - MAX_LISTED:,} more")
    return "".join(lines)


def _read(file: Path) -> dict[str, Any] | None:
    """The TOML document in ``file``, after any byte-order mark; None where it can't be read, isn't UTF-8 or isn't TOML
    1.0."""
    try:
        return tomllib.loads(file.read_bytes().decode("utf-8-sig"))
    # ValueError: a UnicodeDecodeError, a TOMLDecodeError, or an integer past int()'s digit limit; RecursionError:
    # nesting past the stack.
    except (OSError, ValueError, RecursionError):
        return None


def _starts_with_bom(file: Path) -> bool:
    try:
        with file.open("rb") as stream:
            return stream.read(len(codecs.BOM_UTF8)) == codecs.BOM_UTF8
    except OSError:
        return False


@dataclasses.dataclass(frozen=True)
class _Manifest:
    """A Cargo.toml in the upload."""

    path: str
    """In the upload."""
    document: dict[str, Any] | None
    """None where it can't be read as TOML."""
    bom: bool = False
    """Whether it starts with a byte-order mark, which Cargo reads past and the server's reader rejects."""

    @property
    def folder(self) -> str:
        return posixpath.dirname(self.path)

    @property
    def is_workspace_root(self) -> bool:
        return isinstance(self.get("workspace"), dict)

    @property
    def server_reads(self) -> bool:
        return self.document is not None and not self.bom

    @property
    def package_key(self) -> str:
        """The name of the table read as ``[package]``: ``project``, which Cargo reads in its place, where only that is."""
        package, project = self.get("package"), self.get("project")
        return "project" if not isinstance(package, dict) and isinstance(project, dict) else "package"

    @property
    def package(self) -> dict[str, Any] | None:
        """The ``[package]`` table, or the ``[project]`` table Cargo reads in its place; None for neither."""
        table = self.get(self.package_key)
        return table if isinstance(table, dict) else None

    def get(self, *keys: str) -> Any:
        """The value at ``keys``; None where there is none."""
        value: Any = self.document
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value

    def table(self, *keys: str) -> dict[str, Any]:
        """The table at ``keys``; empty where there is none."""
        value = self.get(*keys)
        return value if isinstance(value, dict) else {}

    def strings(self, *keys: str) -> list[str]:
        """The strings the array at ``keys`` lists; none where there is no array."""
        value = self.get(*keys)
        return [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []

    def paths(self, *keys: str) -> list[str]:
        """The paths the array at ``keys`` lists, from the upload's top."""
        return [_joined(self.folder, entry) for entry in self.strings(*keys)]

    @functools.cached_property
    def cargo_excludes(self) -> frozenset[str]:
        """The paths ``workspace.exclude`` lists, from the upload's top, part by part as Cargo compares a Cargo.toml's path
        with them: ``.`` dropped and ``..`` kept."""
        return frozenset(_literal(self.folder, entry) for entry in self.strings("workspace", "exclude"))

    @functools.cached_property
    def cargo_members(self) -> frozenset[str]:
        """The paths ``workspace.members`` lists, as ``cargo_excludes`` gives those of ``workspace.exclude``."""
        return frozenset(_literal(self.folder, entry) for entry in self.strings("workspace", "members"))

    def dependency_tables(self, workspace: bool = False) -> Iterator[tuple[tuple[str, ...], dict[str, Any]]]:
        """Each dependency table, with its key: those at the top, then those of each ``target`` table, then, as
        ``workspace`` asks, those of ``[workspace]``, which only the server reads."""
        targets = [(("target", platform), target) for platform, target in self.table("target").items()]
        parents: list[tuple[tuple[str, ...], Any]] = [((), self.document), *targets]
        if workspace:
            parents.append((("workspace",), self.get("workspace")))
        for prefix, parent in parents:
            for spellings in _DEPENDENCY_TABLES if isinstance(parent, dict) else ():
                name = next((spelling for spelling in spellings if spelling in parent), None)
                if name is not None and isinstance(table := parent[name], dict):
                    yield (*prefix, name), table

    def inheriting_key(self) -> str | None:
        """The first key that takes a value from the workspace root with ``workspace = true``, but in a dependency the
        server leaves out; None if none does."""
        for name, value in (self.package or {}).items():
            if name in _INHERITED_PACKAGE_KEYS and isinstance(value, dict) and value.get("workspace") is True:
                return _dotted(self.package_key, name, "workspace")
        if self.table("lints").get("workspace") is True:
            return "lints.workspace"
        for key, table in self.dependency_tables():
            for name, entry in table.items():
                if isinstance(entry, dict) and entry.get("workspace") is True and not _left_out(self, entry):
                    return _dotted(*key, name, "workspace")
        return None


class _Load(enum.IntEnum):
    """How much of a Cargo.toml Cargo reads to load a workspace, more for a greater value."""

    PARSED = 1
    """A root's patch: the Cargo.toml alone, whose inherited keys need a workspace root."""
    DEPENDENCY = 2
    """A crate Cargo reaches only as a dependency: also the path dependencies it always needs."""
    MEMBER = 3
    """A member: also each of its path dependencies, and the folder its package.workspace names."""


class _Upload:
    """The upload's files and folders, and its Cargo.toml files by path."""

    def __init__(self, files: Mapping[str, Path], manifests: dict[str, _Manifest], vendored: list[str]) -> None:
        self.vendored = vendored
        """The folders of vendored sources, which the server sets aside before it runs Cargo."""
        self.files = {path for path in files if not self._in_vendored(path)}
        """The files Cargo finds in the upload once the server has set the vendored sources aside."""
        self.manifests = manifests
        self.children = _children(self.files)
        """The names in each folder that holds one of the files, by its path; the upload's top is ""."""
        self.uploaded = set(files)
        """The files as the upload holds them, vendored sources included, as the server's globs find them."""
        self.uploaded_children = _children(self.uploaded)
        self.server_exclusions: dict[str, set[str]] = {}
        """The paths the server's glob matches for each workspace root's exclude entries, by the root's path."""
        self.server_member_sets: dict[str, set[str]] = {}
        """The paths the server reads as each workspace root's members, by the root's path."""

    def missing(self) -> Missing:
        """What the upload lacks that its Cargo.toml files ask for, as missing_paths() says: the workspace at its top is
        checked as Cargo loads it at its root, whether or not the server would run Cargo there, and what the server
        refuses stops the step wherever it is."""
        top = self.manifests.get(MANIFEST_NAME)
        top_root = (self._workspace_root(top) or top).path if top is not None else None
        fetched = {(self._workspace_root(manifest) or manifest).path for manifest in self._tops()}
        if top_root is not None:
            fetched.add(top_root)
        found: dict[str, dict[MissingPath, None]] = {}
        stopping: set[MissingPath] = set()
        for root_path in sorted(fetched):
            root = self.manifests[root_path]
            load = self._loaded(root, self._members_of(root))
            for path in self._patches(root):
                load.setdefault(path, _Load.PARSED)
            # The root itself too, for its members and patches, though a root with no package isn't a member.
            for path in {root_path, *load}:
                items = list(self._missing(self.manifests[path], load.get(path), path == root_path, root))
                found.setdefault(path, {}).update(dict.fromkeys(items))
                # A dependency on a relative path outside the upload, which the server leaves out, never stops the step.
                if root_path == top_root:
                    stopping.update(item for item in items if not item.left_out)
        # What the server refuses stops the step wherever it is, as it then prepares none of the upload's workspaces.
        for manifest in self.manifests.values():
            refused = list(self._refused(manifest)) if manifest.server_reads else []
            found.setdefault(manifest.path, {}).update(dict.fromkeys(refused))
            stopping.update(refused)
        ordered: list[MissingPath] = []
        for manifest in sorted(self.manifests.values(), key=lambda m: (m.path.count("/"), m.path)):
            ordered += found.get(manifest.path, {})
        return Missing(
            [item for item in ordered if item in stopping], [item for item in ordered if item not in stopping]
        )

    def _missing(
        self, manifest: _Manifest, loaded: _Load | None, fetched: bool, within: _Manifest | None
    ) -> Iterator[MissingPath]:
        """What ``manifest`` asks for that the upload lacks, as Cargo loads it with the workspace of ``within``: once
        Cargo reads it, as ``loaded`` says, a workspace root to inherit from, then a relative path dependency
        _dependencies() gives, outside the upload or not; for a member, the folder ``package.workspace`` names; and for
        the root of a workspace the server loads, as ``fetched`` says, its members and patches."""
        pointer = (manifest.package or {}).get("workspace")
        inheriting = manifest.inheriting_key() if loaded is not None else None
        if isinstance(pointer, str):
            folder = _joined(manifest.folder, pointer)
            if (loaded is _Load.MEMBER or inheriting) and (lacked := self._lacked(folder)):
                # The server reads package.workspace from [package] alone.
                refused = manifest.server_reads and manifest.package_key == "package"
                if item := self._item(lacked, manifest, f"{manifest.package_key}.workspace", folder, refused=refused):
                    yield item
        elif inheriting and self._workspace_root(manifest, within) is None:
            root = f"a workspace root above {manifest.folder or UPLOADED_FOLDER}"
            yield MissingPath(root, manifest.path, inheriting, root=True)
        for key in ("members", "default-members"):
            for folder, lacked in self._named(manifest, key):
                if lacked and fetched and not _leaves_itself_out(manifest):
                    refused = manifest.server_reads and folder in self._server_member_set(manifest)
                    if item := self._item(lacked, manifest, _dotted("workspace", key), folder, refused=refused):
                        yield item
        # A [workspace.dependencies] path matters only to a package that inherits it, below, and an absolute one only
        # to the server, which refuses it.
        if loaded is not None and loaded >= _Load.DEPENDENCY:
            for key, folder, inherited, written_in in self._dependencies(manifest, loaded is _Load.MEMBER, within):
                if not folder.startswith("/") and (lacked := self._lacked(folder)):
                    refused = written_in.server_reads
                    if item := self._item(lacked, manifest, key, folder, inherited, dependency=True, refused=refused):
                        yield item
        for source, patches in manifest.table("patch").items() if fetched else ():
            for name, entry in patches.items() if isinstance(patches, dict) else ():
                patched = _path_of(manifest, entry)
                if patched is not None and (lacked := self._lacked(patched)):
                    key = _dotted("patch", source, name)
                    if item := self._item(lacked, manifest, key, patched, refused=manifest.server_reads):
                        yield item

    def _refused(self, manifest: _Manifest) -> Iterator[MissingPath]:
        """What the server refuses in ``manifest``, a Cargo.toml it reads, whatever Cargo loads, preparing none of the
        upload's workspaces: an absolute path, a member, exclude entry, patch or package.workspace outside the upload,
        and a path into vendored sources that a dependency in any table it reads, a patch or package.workspace names,
        or that a member or default member matches in the upload as it came, unless exclude leaves it out."""
        # The server reads package.workspace from [package] alone.
        if isinstance(pointer := manifest.get("package", "workspace"), str):
            if item := self._refusal(manifest, "package.workspace", _joined(manifest.folder, pointer)):
                yield item
        for key in ("members", "default-members"):
            for entry in manifest.strings("workspace", key):
                # It refuses one outside the upload before it reads exclude.
                pattern = _joined(manifest.folder, entry)
                matched = [pattern] if _is_outside(pattern) else self._server_members(manifest, entry)
                for path in matched:
                    if item := self._refusal(manifest, _dotted("workspace", key), path):
                        yield item
        for path in manifest.paths("workspace", "exclude"):
            if _is_outside(path) and (item := self._refusal(manifest, "workspace.exclude", path)):
                yield item
        for keys, table in manifest.dependency_tables(workspace=True):
            for name, entry in table.items():
                folder = _path_of(manifest, entry)
                # The server leaves out a dependency on a relative path outside the upload.
                if folder is not None and (folder.startswith("/") or not _is_outside(folder)):
                    if item := self._refusal(manifest, _dotted(*keys, name), folder):
                        yield item
        for source, patches in manifest.table("patch").items():
            for name, entry in patches.items() if isinstance(patches, dict) else ():
                patched = _path_of(manifest, entry)
                if patched is not None and (item := self._refusal(manifest, _dotted("patch", source, name), patched)):
                    yield item

    def _refusal(self, manifest: _Manifest, key: str, path: str) -> MissingPath | None:
        """The refusal of ``path``, which ``key`` of ``manifest`` names, if the server refuses it: an absolute path, one
        outside the upload or one in vendored sources; None for any other."""
        if path.startswith("/"):
            return MissingPath(_outside(path), manifest.path, key, absolute=True)
        if _is_outside(path):
            return MissingPath(_outside(path), manifest.path, key, outside=True)
        if self._in_vendored(path):
            return MissingPath(f"{self._lacked(path)}, in vendored sources", manifest.path, key, vendored=True)
        return None

    def _server_members(self, root: _Manifest, entry: str) -> list[str]:
        """The paths the ``members`` or ``default-members`` entry ``entry`` of the workspace ``root`` roots matches as the
        server reads its members: as its glob matches them, less those its exclude leaves out."""
        return [path for path in self._server_glob(root, entry) if not self._server_excludes(root, path)]

    def _server_member_set(self, root: _Manifest) -> set[str]:
        """The paths the server reads as members of the workspace ``root`` roots."""
        if root.path not in self.server_member_sets:
            found: set[str] = set()
            for key in ("members", "default-members"):
                for entry in root.strings("workspace", key):
                    found.update(self._server_members(root, entry))
            self.server_member_sets[root.path] = found
        return self.server_member_sets[root.path]

    def _server_excludes(self, root: _Manifest, path: str) -> bool:
        """Whether the server takes the workspace ``root`` roots to leave out ``path``: a path one of its exclude entries
        inside the upload matches, as its glob matches them, holds it."""
        if root.path not in self.server_exclusions:
            excluded: set[str] = set()
            for entry in root.strings("workspace", "exclude"):
                excluded.update(self._server_glob(root, entry))
            self.server_exclusions[root.path] = excluded
        return not self.server_exclusions[root.path].isdisjoint(_holders(path))

    def _server_glob(self, root: _Manifest, entry: str) -> list[str]:
        """The paths in the upload as it came that ``entry`` of the workspace ``root`` roots matches as the server's glob
        does: part by part from the root's folder, as written, through ``..`` only from a folder that goes up, with a
        trailing ``**`` that matches the folder it starts from too, and, for an entry that ends in ``/``, folders alone;
        nothing for an entry outside the upload, or one with no parts, as ``.`` is."""
        if not PurePosixPath(entry).parts or _is_outside(_joined(root.folder, entry)):
            return []
        pattern = _literal(root.folder, entry)
        found = self._glob(pattern, uploaded=True)
        if re.search(r"(^|/)\*\*$", pattern):
            start = re.sub(r"(^|/)\*\*(/\*\*)*$", "", pattern)
            found += [folder for folder in self._glob(start, uploaded=True) if folder in self.uploaded_children]
        if entry.endswith("/"):
            found = [path for path in found if path in self.uploaded_children]
        return found

    def _item(
        self,
        lacked: str,
        manifest: _Manifest,
        key: str,
        folder: str,
        inherited: str = "",
        dependency: bool = False,
        refused: bool = False,
    ) -> MissingPath | None:
        """The missing path ``lacked`` names, for ``folder``, which ``key`` of ``manifest`` asks for, as a
        ``dependency`` or not; None for a path into vendored sources where the server refuses one, as ``refused`` says,
        which _refused() names."""
        if folder.startswith("/"):
            return MissingPath(lacked, manifest.path, key, inherited, absolute=True)
        if _is_outside(folder):
            return MissingPath(lacked, manifest.path, key, inherited, outside=not dependency, left_out=dependency)
        if self._in_vendored(folder):
            if refused:
                return None
            return MissingPath(f"{lacked}, in vendored sources", manifest.path, key, inherited, set_aside=True)
        return MissingPath(lacked, manifest.path, key, inherited)

    def _in_vendored(self, path: str) -> bool:
        return any(_holds(folder, path) for folder in self.vendored)

    def _tops(self) -> list[_Manifest]:
        """The Cargo.toml files the server runs Cargo from: in its order, each one it can read that the path dependencies
        of none before it reach, through those of the ones they reach."""
        reaches = {path: self._reaches(manifest) for path, manifest in self.manifests.items() if manifest.server_reads}
        reached: set[str] = set().union(*reaches.values())
        covered: set[str] = set()
        tops = []
        for path in sorted(reaches, key=lambda p: (p in reached, p.count("/"), p.split("/"))):
            if path in covered:
                continue
            tops.append(self.manifests[path])
            pending = [path]
            while pending:
                if (current := pending.pop()) not in covered:
                    covered.add(current)
                    pending += reaches.get(current, ())
        return tops

    def _reaches(self, manifest: _Manifest) -> list[str]:
        """The Cargo.toml paths the ``path`` of each entry in ``manifest``'s dependency tables, ``[workspace]``'s
        included, and its patches names, as the server follows them."""
        tables = [table for _, table in manifest.dependency_tables(workspace=True)]
        tables += [patches for patches in manifest.table("patch").values() if isinstance(patches, dict)]
        found = []
        for table in tables:
            for entry in table.values():
                if (folder := _path_of(manifest, entry)) is not None:
                    found.append(_child(folder, MANIFEST_NAME))
        return found

    def _members_of(self, root: _Manifest) -> set[str]:
        """The Cargo.toml paths of the members of the workspace ``root`` roots, as Cargo finds them: ``root`` itself if it
        has no ``[workspace]``, leaves itself out or is a package, each member it names, and each path dependency of a
        member that ``exclude`` doesn't leave out, in its folder or naming it as its root."""
        if not root.is_workspace_root or _leaves_itself_out(root):
            return {root.path}
        named = {_child(folder, MANIFEST_NAME) for folder, lacked in self._named(root, "members") if lacked is None}
        members = {path for path in named if path in self.manifests}
        if root.package is not None:
            members.add(root.path)
        pending = sorted(members)
        while pending:
            for _, folder, _, _ in self._dependencies(self.manifests[pending.pop()], True, root):
                path = _child(folder, MANIFEST_NAME)
                if path in self.manifests and path not in members and not _excludes(root, folder):
                    if _holds(root.folder, folder) or self._workspace_root(self.manifests[path], root) is root:
                        members.add(path)
                        pending.append(path)
        return members

    def _loaded(self, root: _Manifest, members: set[str]) -> dict[str, _Load]:
        """Each Cargo.toml Cargo loads with the workspace of ``root``, by path, with how much: those of ``members`` as
        members', and those it reaches only through the path dependencies _dependencies() gives as dependencies'."""
        loaded = dict.fromkeys(sorted(members), _Load.MEMBER)
        pending = sorted(members)
        while pending:
            manifest = self.manifests[pending.pop()]
            for _, folder, _, _ in self._dependencies(manifest, loaded[manifest.path] is _Load.MEMBER, root):
                if (path := _child(folder, MANIFEST_NAME)) in self.manifests and path not in loaded:
                    loaded[path] = _Load.DEPENDENCY
                    pending.append(path)
        return loaded

    def _patches(self, root: _Manifest) -> list[str]:
        """The Cargo.toml paths in the upload of the crates ``root``'s patches name."""
        found = []
        for patches in root.table("patch").values():
            for entry in patches.values() if isinstance(patches, dict) else ():
                if (folder := _path_of(root, entry)) is not None and _child(folder, MANIFEST_NAME) in self.manifests:
                    found.append(_child(folder, MANIFEST_NAME))
        return found

    def _dependencies(
        self, manifest: _Manifest, every: bool, within: _Manifest | None
    ) -> Iterator[tuple[str, str, str, _Manifest]]:
        """Each path dependency of ``manifest`` that Cargo loads with the workspace of ``within``, with its key, its
        folder from the upload's top, for one taken with ``workspace = true`` the key and the Cargo.toml its path comes
        from, and the Cargo.toml it is written in: ``every`` one, for a member, else those a package needs as a
        dependency, the ones not optional outside its dev-dependencies."""
        root = self._workspace_root(manifest, within)
        for key, table in manifest.dependency_tables():
            if not every and key[-1] in _DEV_TABLES:
                continue
            for name, entry in table.items():
                if not isinstance(entry, dict) or (not every and entry.get("optional") is True):
                    continue
                own = _path_of(manifest, entry)
                # Cargo takes the path of one taken with workspace = true from the root, passing over its own, but for
                # one outside the upload, for which the server leaves the entry out.
                if entry.get("workspace") is True and not _left_out(manifest, entry):
                    if root is None:
                        continue
                    if (declared := _path_of(root, root.table("workspace", "dependencies").get(name))) is not None:
                        inherited = f"{_dotted('workspace', 'dependencies', name)} in {root.path}"
                        yield _dotted(*key, name), declared, inherited, root
                elif own is not None:
                    yield _dotted(*key, name), own, "", manifest

    def _named(self, root: _Manifest, key: str) -> Iterator[tuple[str, str | None]]:
        """Each folder the workspace ``key`` of ``root``, ``members`` or ``default-members``, names, from the upload's top,
        with what the upload lacks of it as the error names it, or None when it holds a Cargo.toml: a glob names each
        folder it matches that ``exclude`` doesn't leave out, or, matching none, itself. A file named or matched is passed
        over, as Cargo passes over it."""
        for entry in root.strings("workspace", key):
            pattern = _joined(root.folder, entry)
            if _is_outside(pattern):
                yield pattern, _outside(pattern)
            elif not _GLOB.search(entry):
                # Cargo passes over a member that exclude leaves out, which only one written with .. can be, as exclude
                # spares a member named as written, and a default member it leaves out once a members glob matches it.
                excluded = _excludes(root, pattern)
                passed = excluded and (key == "members" or pattern in self._globbed(root))
                if (pattern in self.children or pattern not in self.files) and not passed:
                    yield pattern, self._lacked(pattern)
            elif not (matched := self._glob(pattern)):
                # Cargo takes one that matches nothing as written, which exclude leaves out as it would a named member,
                # and _refused() names one that matches vendored sources the server reads as members, which it refuses.
                excluded = key == "members" and _excludes(root, pattern)
                refused = root.server_reads and any(map(self._in_vendored, self._server_members(root, entry)))
                if not excluded and not refused:
                    yield pattern, f"a folder that matches {pattern}"
            else:
                for folder in matched:
                    if folder in self.children and not _excludes(root, folder):
                        yield folder, self._lacked(folder)

    def _globbed(self, root: _Manifest) -> set[str]:
        """The folders in the upload that a glob in the workspace ``members`` of ``root`` matches."""
        found: set[str] = set()
        for entry in root.strings("workspace", "members"):
            if _GLOB.search(entry) and not _is_outside(pattern := _joined(root.folder, entry)):
                found.update(path for path in self._glob(pattern) if path in self.children)
        return found

    def _glob(self, pattern: str, uploaded: bool = False) -> list[str]:
        """The paths in the upload that ``pattern``, from its top, matches, as Cargo matches a member's glob, or, as
        ``uploaded`` asks, in the upload as it came: each part against the names in a folder, ``..`` back from a folder
        that goes up, and ``**``, with any run of them taken as one, against any number of folders, or, at the end,
        every folder below."""
        children, files = (self.uploaded_children, self.uploaded) if uploaded else (self.children, self.files)
        found = [""]
        split = pattern.split("/") if pattern else []
        parts = [part for index, part in enumerate(split) if part != "**" or split[index - 1 : index] != ["**"]]
        for index, part in enumerate(parts):
            if part == "**":
                below = _below(children, found)
                found = below if index == len(parts) - 1 else [*found, *below]
            elif part == "..":
                found = [posixpath.dirname(folder) for folder in found if folder and folder in children]
            elif _GLOB.search(part):
                matching: list[str] = []
                for folder in found:
                    names = children.get(folder, ())
                    matching += [_child(folder, name) for name in names if fnmatch.fnmatchcase(name, part)]
                found = matching
            else:
                found = [_child(folder, part) for folder in found]
            found = list(dict.fromkeys(found))
        return sorted({path for path in found if path in children or path in files})

    def _lacked(self, folder: str) -> str | None:
        """What the upload lacks of the package in ``folder``, from its top, as the error names it: the folder, or its
        Cargo.toml when only that is missing; None when neither is."""
        if _is_outside(folder):
            return _outside(folder)
        if _child(folder, MANIFEST_NAME) in self.files:
            return None
        return _child(folder, MANIFEST_NAME) if folder in self.children else folder

    def _workspace_root(self, manifest: _Manifest, within: _Manifest | None = None) -> _Manifest | None:
        """The Cargo.toml in the upload Cargo takes as ``manifest``'s workspace root as it loads the workspace of
        ``within``: itself with a ``[workspace]``, the one its ``package.workspace`` names, ``within`` when it is a root
        above that doesn't exclude it, else the nearest above it with a ``[workspace]`` that doesn't exclude it, or
        that one above names so, an unreadable one taken as it; None for none."""
        if manifest.is_workspace_root:
            return manifest
        pointer = (manifest.package or {}).get("workspace")
        if isinstance(pointer, str):
            return self.manifests.get(_child(_joined(manifest.folder, pointer), MANIFEST_NAME))
        if within is not None and within.is_workspace_root and _holds(within.folder, manifest.folder):
            if not _excludes(within, manifest.folder):
                return within
        folder = manifest.folder
        while folder:
            folder = posixpath.dirname(folder)
            above = self.manifests.get(_child(folder, MANIFEST_NAME))
            if above is None:
                continue
            if above.document is None or (above.is_workspace_root and not _excludes(above, manifest.folder)):
                return above
            if isinstance(pointer := (above.package or {}).get("workspace"), str):
                return self.manifests.get(_child(_joined(above.folder, pointer), MANIFEST_NAME))
        return None


def _excludes(root: _Manifest, folder: str) -> bool:
    """Whether the workspace ``root`` roots leaves out the package in ``folder``, as Cargo reads ``exclude``: a path it
    names holds the package's Cargo.toml, and no path ``members`` names does."""
    holders = _holders(_child(folder, MANIFEST_NAME))
    return not root.cargo_excludes.isdisjoint(holders) and root.cargo_members.isdisjoint(holders)


def _leaves_itself_out(root: _Manifest) -> bool:
    """Whether ``root`` is a package whose ``[workspace]`` excludes its own Cargo.toml, as ``exclude = ["."]`` does, so
    that Cargo run from it loads that package alone, with no other members; Cargo refuses a virtual one."""
    return root.is_workspace_root and root.package is not None and _excludes(root, root.folder)


def _path_of(manifest: _Manifest, entry: object) -> str | None:
    """The folder a dependency ``entry`` of ``manifest`` names under ``path``, from the upload's top; None for none."""
    if isinstance(entry, dict) and isinstance(path := entry.get("path"), str):
        return _joined(manifest.folder, path)
    return None


def _left_out(manifest: _Manifest, entry: object) -> bool:
    """Whether the server leaves a dependency ``entry`` of ``manifest`` out of the Cargo.toml it hands Cargo for its own
    ``path``, a relative one outside the upload, even beside ``workspace = true``."""
    own = _path_of(manifest, entry)
    return own is not None and _is_outside(own) and not own.startswith("/")


def _joined(folder: str, path: str) -> str:
    """``path`` from ``folder``, from the upload's top, normalized as Cargo reads it: "" for the top itself, and an
    absolute path or one that starts with ``..`` for one outside it."""
    joined = posixpath.normpath(posixpath.join(folder, path))
    return "" if joined == "." else joined


def _literal(folder: str, path: str) -> str:
    """``path`` from ``folder``, from the upload's top, part by part as Cargo compares paths: ``.`` and empty parts
    dropped and ``..`` kept, so that one with ``..`` holds no path in the upload."""
    parts = [part for part in posixpath.join(folder, path).split("/") if part not in ("", ".")]
    return ("/" if path.startswith("/") else "") + "/".join(parts)


def _children(files: set[str]) -> dict[str, set[str]]:
    """The names in each folder that holds one of ``files``, by its path; the top is ""."""
    children: dict[str, set[str]] = {}
    for path in files:
        parts = path.split("/")
        for depth, name in enumerate(parts):
            children.setdefault("/".join(parts[:depth]), set()).add(name)
    return children


def _below(children: dict[str, set[str]], folders: list[str]) -> list[str]:
    """Every folder ``children`` holds below one of ``folders``."""
    below: dict[str, None] = {}
    pending = list(folders)
    while pending:
        folder = pending.pop()
        for name in children.get(folder, ()):
            if (path := _child(folder, name)) in children and path not in below:
                below[path] = None
                pending.append(path)
    return list(below)


def _is_outside(path: str) -> bool:
    return path == ".." or path.startswith(("../", "/"))


def _outside(path: str) -> str:
    return f"{path}, an absolute path" if path.startswith("/") else f"{path}, outside {UPLOADED_FOLDER}"


def _holds(folder: str, path: str) -> bool:
    return not folder or path == folder or path.startswith(f"{folder}/")


def _holders(path: str) -> list[str]:
    """The paths that hold ``path``, as _holds() takes them: the upload's top "", each folder above it, and itself."""
    parts = path.split("/") if path else []
    return ["", *("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))]


def _child(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def _dotted(*keys: str) -> str:
    """``keys`` as a dotted TOML key, each one that isn't a bare key quoted."""
    return ".".join(key if _BARE_KEY.fullmatch(key) else json.dumps(key, ensure_ascii=False) for key in keys)
