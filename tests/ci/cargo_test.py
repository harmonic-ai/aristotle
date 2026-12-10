"""Tests for aristotlelib.ci.cargo."""

import codecs
import os
from pathlib import Path

import pytest

from aristotlelib.ci import cargo
from aristotlelib.ci.cargo import MissingPath


def _package(name: str, extra: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}'


def _missing(root: Path, files: dict[str, str | bytes]) -> tuple[list[str], list[str]]:
    """What cargo.missing_paths() names for an upload of ``files``, each written under ``root``, one line each: what
    stops the step, then what only a workspace deeper in the upload needs."""
    for path, content in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            (root / path).write_bytes(content)
        else:
            (root / path).write_text(content)
    missing = cargo.missing_paths({path: root / path for path in files})
    return [str(item) for item in missing.top], [str(item) for item in missing.nested]


def test_an_upload_without_a_cargo_toml_lacks_nothing(tmp_path: Path):
    assert _missing(tmp_path, {"src/main.rs": "fn main() {}\n", "notes/Cargo.lock": ""}) == ([], [])


def test_a_workspace_cargo_can_load_lacks_nothing(tmp_path: Path):
    """Every path present, and those Cargo doesn't need: an unused workspace dependency's, a member's own patch, a
    folder exclude leaves out, a file a glob or a member names, and paths spelled with ./ or a trailing slash."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["./crates/*/", "NOTES.md"]\nexclude = ["crates/skip"]\n'
                '[workspace.package]\nversion = "1.0.0"\n'
                '[workspace.dependencies]\nb = { path = "crates/b" }\nunused = { path = "vendor/unused" }\n'
                '[patch.crates-io]\nserde = { path = "patched/serde" }\n'
            ),
            "NOTES.md": "",
            "crates/a/Cargo.toml": (
                '[package]\nname = "a"\nversion.workspace = true\n[lints]\nworkspace = true\n'
                '[dependencies]\nb = { workspace = true }\nc = { path = "../c/" }\n'
                '[patch.crates-io]\nlog = { path = "patched/log" }\n'
            ),
            "crates/b/Cargo.toml": _package("b"),
            "crates/c/Cargo.toml": _package("c"),
            "crates/skip/README.md": "",
            "crates/README.md": "",
            "patched/serde/Cargo.toml": _package("serde"),
        },
    ) == ([], [])


def test_a_member_the_upload_lacks_is_named_by_its_folder_or_by_its_cargo_toml(tmp_path: Path):
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/core", "crates/cli", "crates/server"]\n',
            "crates/core/Cargo.toml": _package("core"),
            "crates/server/src/main.rs": "fn main() {}\n",
        },
    ) == (
        [
            "crates/cli, which Cargo.toml asks for in workspace.members",
            "crates/server/Cargo.toml, which Cargo.toml asks for in workspace.members",
        ],
        [],
    )


def test_a_members_glob_needs_a_cargo_toml_in_each_folder_it_matches_and_a_folder_to_match(tmp_path: Path):
    """A hidden folder matches as any other, as Cargo's glob matches it."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*", "tools/*"]\n',
            "crates/core/Cargo.toml": _package("core"),
            "crates/cli/README.md": "",
            "crates/.cache/x": "",
        },
    ) == (
        [
            "crates/.cache/Cargo.toml, which Cargo.toml asks for in workspace.members",
            "crates/cli/Cargo.toml, which Cargo.toml asks for in workspace.members",
            "a folder that matches tools/*, which Cargo.toml asks for in workspace.members",
        ],
        [],
    )


@pytest.mark.parametrize(
    ("workspace", "missing"),
    [
        ('members = ["crates/*"]\nexclude = ["crates/cli"]', []),
        ('members = ["crates/*"]\nexclude = ["crates"]', []),
        ('members = ["crates/*"]\nexclude = ["crates/cli/Cargo.toml"]', []),
        ('members = ["crates/*", "crates/cli"]\nexclude = ["crates/cli"]', ["crates/cli/Cargo.toml"]),
        ('members = ["crates", "crates/*"]\nexclude = ["crates/cli"]', ["crates/cli/Cargo.toml"]),
        ('members = ["crates/*"]\nexclude = ["crates/c*"]', ["crates/cli/Cargo.toml"]),
    ],
    ids=[
        "a glob's folder",
        "a folder above it",
        "its Cargo.toml",
        "a folder named",
        "a folder below one named",
        "a glob, taken literally",
    ],
)
def test_exclude_leaves_out_a_folder_a_glob_matches_unless_members_names_it(
    tmp_path: Path, workspace: str, missing: list[str]
):
    files = {
        "Cargo.toml": f"[workspace]\n{workspace}\n",
        "crates/Cargo.toml": _package("crates"),
        "crates/core/Cargo.toml": _package("core"),
        "crates/cli/README.md": "",
    }
    assert _missing(tmp_path, files) == (
        [f"{path}, which Cargo.toml asks for in workspace.members" for path in missing],
        [],
    )


@pytest.mark.parametrize(
    ("workspace", "files"),
    [
        (
            'members = ["app"]\nexclude = ["tools/../vendor"]\n[workspace.package]\nversion = "1.0.0"\n',
            {
                "app/Cargo.toml": _package("app", '[dependencies]\ndep = { path = "../vendor/dep" }\n'),
                "vendor/dep/Cargo.toml": '[package]\nname = "dep"\nversion.workspace = true\nedition = "2021"\n',
            },
        ),
        ('members = ["app", "x/../crates/a"]\nexclude = ["crates"]\n', {"app/Cargo.toml": _package("app")}),
        (
            'members = ["app", "tools/../crates/*"]\nexclude = ["crates"]\n',
            {"app/Cargo.toml": _package("app"), "tools/README": ""},
        ),
    ],
    ids=[
        "an exclude entry, which leaves out nothing",
        "a member, which exclude can leave out",
        "a glob that matches nothing, which Cargo takes as written",
    ],
)
def test_cargo_compares_a_cargo_tomls_path_with_members_and_exclude_as_written(
    tmp_path: Path, workspace: str, files: dict[str, str]
):
    """Part by part, so one with ``..`` holds none: such an exclude entry leaves out no crate, and such a member doesn't
    count as named, so exclude can leave it out, as it can a glob that matches nothing, which Cargo takes as written."""
    assert _missing(tmp_path, {"Cargo.toml": f"[workspace]\n{workspace}", **files}) == ([], [])


@pytest.mark.parametrize(
    ("members", "default_member"),
    [('"app", "tools/../crates/*"', "crates/*"), ('"app"', "tools/../crates/*")],
    ids=["written plainly", "written with .."],
)
def test_a_default_members_glob_that_matches_nothing_isnt_passed_over_though_exclude_holds_it(
    tmp_path: Path, members: str, default_member: str
):
    """Cargo passes over a default member that exclude leaves out only where members lists that very path."""
    workspace = f'members = [{members}]\ndefault-members = ["{default_member}"]\nexclude = ["crates"]\n'
    files = {"Cargo.toml": f"[workspace]\n{workspace}", "app/Cargo.toml": _package("app"), "tools/README": ""}
    assert _missing(tmp_path, files) == (
        ["a folder that matches crates/*, which Cargo.toml asks for in workspace.default-members"],
        [],
    )


def test_a_members_glob_that_matches_nothing_counts_as_named_where_it_is_written_plainly(tmp_path: Path):
    """Cargo takes it as written, so exclude spares it as it spares a member named so."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app", "crates/*"]\nexclude = ["crates"]\n',
        "app/Cargo.toml": _package("app"),
    }
    assert _missing(tmp_path, files) == (
        ["a folder that matches crates/*, which Cargo.toml asks for in workspace.members"],
        [],
    )


def test_default_members_need_their_folders_as_members_do(tmp_path: Path):
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\ndefault-members = ["crates/core", "crates/cli", "apps/*"]\n',
            "crates/core/Cargo.toml": _package("core"),
        },
    ) == (
        [
            "crates/cli, which Cargo.toml asks for in workspace.default-members",
            "a folder that matches apps/*, which Cargo.toml asks for in workspace.default-members",
        ],
        [],
    )


@pytest.mark.parametrize(
    ("folder", "missing"),
    [
        ({"crates/docs/README.md": ""}, []),
        ({}, ["crates/docs, which Cargo.toml asks for in workspace.default-members"]),
    ],
    ids=["there", "not uploaded"],
)
def test_default_members_may_name_a_folder_exclude_leaves_out_that_a_members_glob_matches(
    tmp_path: Path, folder: dict[str, str], missing: list[str]
):
    """As Cargo passes over such a default member; one the upload lacks, no glob matches."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/docs"]\ndefault-members = ["crates/docs"]\n'
            ),
            "crates/core/Cargo.toml": _package("core"),
            **folder,
        },
    ) == (missing, [])


@pytest.mark.parametrize("exclude", [".", "Cargo.toml"])
def test_a_root_that_excludes_itself_needs_no_members_but_its_own_dependencies(tmp_path: Path, exclude: str):
    """Cargo run from it loads it as a lone package, reading neither its members nor its default-members."""
    workspace = f'[workspace]\nmembers = ["crates/*", "gone"]\nexclude = ["{exclude}"]\ndefault-members = ["gone"]\n'
    files = {"Cargo.toml": _package("app", f'[dependencies]\nd = {{ path = "d" }}\n{workspace}')}
    assert _missing(tmp_path, files) == (["d, which Cargo.toml asks for in dependencies.d"], [])


def test_a_project_table_is_read_in_place_of_package_as_cargo_reads_it(tmp_path: Path):
    """As Cargo does before the 2024 edition: such a root whose exclude holds its own folder is a lone package, and such a
    package that inherits needs a workspace root."""
    alone = (
        '[project]\nname = "p"\nversion = "0.1.0"\nedition = "2021"\n[workspace]\nmembers = ["gone"]\nexclude = ["."]\n'
    )
    inherits = '[project]\nname = "p"\nversion.workspace = true\nedition = "2021"\n'
    assert _missing(tmp_path / "alone", {"Cargo.toml": alone}) == ([], [])
    assert _missing(tmp_path / "inherits", {"Cargo.toml": inherits}) == (
        ["a workspace root above the folder the step uploads, which Cargo.toml asks for in project.version.workspace"],
        [],
    )


def test_the_server_reads_package_workspace_from_package_alone(tmp_path: Path):
    """So a ``[project]`` table's workspace outside the upload, which Cargo reads, is refused nothing over: it fails
    only the crate that gives it, which a deeper crate's is only warned of."""
    deeper = '[project]\nname = "t"\nversion = "0.1.0"\nworkspace = "../../.."\n'
    assert _missing(tmp_path, {"Cargo.toml": _package("app"), "tools/t/Cargo.toml": deeper}) == (
        [],
        [".., outside the folder the step uploads, which tools/t/Cargo.toml asks for in project.workspace"],
    )


def test_optional_and_feature_gated_path_dependencies_need_their_folders(tmp_path: Path):
    """Cargo loads every path dependency of a member, as it resolves the workspace with all its features on."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/core"]\n',
            "crates/core/Cargo.toml": _package(
                "core",
                '[dependencies]\nfast-math = { path = "../../vendor/fast-math", optional = true }\n'
                'simd = { path = "../../vendor/simd", version = "1.2" }\n'
                '[features]\nfast = ["dep:fast-math", "simd"]\n',
            ),
            "vendor/simd/README.md": "",
        },
    ) == (
        [
            "vendor/fast-math, which crates/core/Cargo.toml asks for in dependencies.fast-math",
            "vendor/simd/Cargo.toml, which crates/core/Cargo.toml asks for in dependencies.simd",
        ],
        [],
    )


def test_a_workspace_dependencys_path_is_needed_once_a_package_inherits_it(tmp_path: Path):
    """From the root's folder, for each package that takes it with workspace = true, in any of its tables; unused, none
    is named, and one outside the upload, which the server leaves out, is only warned of."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["crates/*"]\n[workspace.dependencies]\n'
                'fast-math = { path = "vendor/fast-math" }\nunused = { path = "vendor/unused" }\n'
                'shared = { path = "../shared" }\n'
            ),
            "crates/core/Cargo.toml": _package(
                "core",
                "[dependencies]\nfast-math = { workspace = true, optional = true }\nshared = { workspace = true }\n"
                '[features]\nfast = ["dep:fast-math"]\n',
            ),
            "crates/util/Cargo.toml": _package(
                "util", "[target.'cfg(unix)'.dev-dependencies]\nfast-math.workspace = true\n"
            ),
        },
    ) == (
        [
            "vendor/fast-math, which crates/core/Cargo.toml asks for in dependencies.fast-math, inherited from "
            "workspace.dependencies.fast-math in Cargo.toml",
            'vendor/fast-math, which crates/util/Cargo.toml asks for in target."cfg(unix)".dev-dependencies.fast-math, '
            "inherited from workspace.dependencies.fast-math in Cargo.toml",
        ],
        [
            "../shared, outside the folder the step uploads, which crates/core/Cargo.toml asks for in dependencies.shared, "
            "inherited from workspace.dependencies.shared in Cargo.toml"
        ],
    )


def test_a_dependency_taken_with_workspace_true_takes_the_roots_path_over_its_own(tmp_path: Path):
    """As Cargo does, passing over the crate's own, but for one outside the upload: the server reads the crate's own
    path and leaves that entry out of the Cargo.toml it hands Cargo, which only a warning names."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app"]\n[workspace.dependencies]\ndep = { path = "dep" }\n',
        "app/Cargo.toml": _package("app", '[dependencies]\ndep = { workspace = true, path = "not-uploaded" }\n'),
        "dep/Cargo.toml": _package("dep"),
    }
    assert _missing(tmp_path / "inside", files) == ([], [])
    outside = {
        **files,
        "app/Cargo.toml": _package("app", '[dependencies]\ndep = { workspace = true, path = "../../o" }\n'),
    }
    assert _missing(tmp_path / "outside", outside) == (
        [],
        ["../o, outside the folder the step uploads, which app/Cargo.toml asks for in dependencies.dep"],
    )


def test_a_dependency_the_server_leaves_out_takes_nothing_from_a_workspace_root(tmp_path: Path):
    """With that entry out of the Cargo.toml it hands Cargo, a crate that inherits nothing else needs no root."""
    files = {"Cargo.toml": _package("app", '[dependencies]\nd = { workspace = true, path = "../o" }\n')}
    assert _missing(tmp_path, files) == (
        [],
        ["../o, outside the folder the step uploads, which Cargo.toml asks for in dependencies.d"],
    )


def test_each_target_specific_dependency_table_is_read(tmp_path: Path):
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": _package(
                "fifo",
                "[target.'cfg(windows)'.dependencies]\nwin = { path = \"win\" }\n"
                '[target.x86_64-unknown-linux-gnu.build-dependencies]\ngen = { path = "gen" }\n'
                '[build-dependencies]\ncodegen = { path = "codegen" }\n'
                '[dev_dependencies]\nhelpers = { path = "helpers" }\n',
            ),
        },
    ) == (
        [
            "helpers, which Cargo.toml asks for in dev_dependencies.helpers",
            "codegen, which Cargo.toml asks for in build-dependencies.codegen",
            'win, which Cargo.toml asks for in target."cfg(windows)".dependencies.win',
            "gen, which Cargo.toml asks for in target.x86_64-unknown-linux-gnu.build-dependencies.gen",
        ],
        [],
    )


def test_patch_paths_are_needed_in_the_workspace_root_and_one_outside_the_upload_anywhere(tmp_path: Path):
    """A package with no workspace root in the upload is its own, so its patches count; a member's don't, as Cargo only
    warns of them."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["crates/core"]\nexclude = ["tools"]\n'
                '[patch.crates-io]\nserde = { path = "patched/serde" }\n'
            ),
            "crates/core/Cargo.toml": _package(
                "core", '[patch.crates-io]\nlog = { path = "patched/log" }\nrand = { path = "../../../rand" }\n'
            ),
            "tools/gen/Cargo.toml": _package(
                "gen", '[patch."https://github.com/example/sim"]\nsim = { path = "sim" }\n'
            ),
        },
    ) == (
        [
            "patched/serde, which Cargo.toml asks for in patch.crates-io.serde",
            "../rand, outside the folder the step uploads, which crates/core/Cargo.toml asks for in patch.crates-io.rand",
        ],
        ['tools/gen/sim, which tools/gen/Cargo.toml asks for in patch."https://github.com/example/sim".sim'],
    )


def test_a_roots_patch_needs_a_workspace_root_to_inherit_from_but_not_its_dependencies(tmp_path: Path):
    """Cargo reads each patch's Cargo.toml to load the workspace, even one no crate uses, but loads its dependencies only
    once a crate uses it."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["app"]\nexclude = ["patched"]\n'
                '[patch.crates-io]\nserde = { path = "patched/serde" }\nlog = { path = "patched/log" }\n'
            ),
            "app/Cargo.toml": _package("app"),
            "patched/serde/Cargo.toml": _package("serde", "license.workspace = true\n"),
            "patched/log/Cargo.toml": _package("log", '[dependencies]\nlog-impl = { path = "../log-impl" }\n'),
        },
    ) == (
        ["a workspace root above patched/serde, which patched/serde/Cargo.toml asks for in package.license.workspace"],
        [],
    )


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ("[package.description]\nworkspace = true\n", "package.description.workspace"),
        ("[lints]\nworkspace = true\n", "lints.workspace"),
        ("[dependencies]\nserde = { workspace = true }\n", "dependencies.serde.workspace"),
        (
            "[target.'cfg(unix)'.dependencies]\nlibc.workspace = true\n",
            'target."cfg(unix)".dependencies.libc.workspace',
        ),
    ],
    ids=["a package key", "lints", "a dependency", "a target's dependency"],
)
def test_a_package_that_inherits_needs_a_workspace_root_above_it(tmp_path: Path, extra: str, key: str):
    assert _missing(tmp_path, {"Cargo.toml": _package("core", extra), "crates/a/Cargo.toml": _package("a", extra)}) == (
        [f"a workspace root above the folder the step uploads, which Cargo.toml asks for in {key}"],
        [f"a workspace root above crates/a, which crates/a/Cargo.toml asks for in {key}"],
    )


@pytest.mark.parametrize(
    ("files", "missing"),
    [
        ({"Cargo.toml": '[workspace]\nmembers = ["crates/a"]\n'}, []),
        ({"crates/Cargo.toml": '[workspace]\nmembers = ["a"]\n'}, []),
        ({"Cargo.toml": '[workspace]\nmembers = []\nexclude = ["crates"]\n'}, ["crates/a"]),
        (
            {
                "crates/Cargo.toml": '[workspace]\nexclude = ["a"]\n',
                "Cargo.toml": '[workspace]\nmembers = ["crates/a"]\n',
            },
            [],
        ),
        ({"Cargo.toml": "[workspace\n"}, []),
        ({"Cargo.toml": '[workspace]\nmembers = ["crates/a"]\n', "crates/Cargo.toml": _package("crates")}, []),
        ({"crates/Cargo.toml": _package("crates", 'workspace = ".."'), "Cargo.toml": "[workspace]\n"}, []),
        ({"crates/Cargo.toml": _package("crates", 'workspace = "../ws"')}, ["crates/a"]),
    ],
    ids=[
        "at the top",
        "in a folder between",
        "excluding it",
        "past one excluding it",
        "unreadable",
        "past a package",
        "named by one above",
        "named by one above, missing",
    ],
)
def test_the_workspace_root_a_package_inherits_from_is_the_nearest_above_it_that_takes_it(
    tmp_path: Path, files: dict[str, str], missing: list[str]
):
    """An unreadable Cargo.toml may be that root, so a package below it is taken to have one; a package above that names
    a root with package.workspace names it for the folders below it too."""
    upload = {**files, "crates/a/Cargo.toml": _package("a", "rust-version.workspace = true\n")}
    top, nested = _missing(tmp_path, upload)
    assert [line for line in (*top, *nested) if line.startswith("a workspace root")] == [
        f"a workspace root above {folder}, which {folder}/Cargo.toml asks for in package.rust-version.workspace"
        for folder in missing
    ]


def test_package_workspace_names_a_root_the_upload_needs(tmp_path: Path):
    """The root it names is the one missing, so no workspace root above the package is asked for too."""
    assert _missing(
        tmp_path,
        {
            "crates/a/Cargo.toml": _package("a", 'workspace = "../.."\nlicense.workspace = true\n'),
            "crates/b/Cargo.toml": _package("b", 'workspace = "../ws"\n'),
            "crates/ws/README.md": "",
            "lib/Cargo.toml": _package("lib", 'workspace = "../../outside"\n'),
        },
    ) == (
        ["../outside, outside the folder the step uploads, which lib/Cargo.toml asks for in package.workspace"],
        [
            "Cargo.toml, which crates/a/Cargo.toml asks for in package.workspace",
            "crates/ws/Cargo.toml, which crates/b/Cargo.toml asks for in package.workspace",
        ],
    )


@pytest.mark.parametrize(
    ("member", "dependency", "shown"),
    [
        ("../shared", "../../../shared", "../shared"),
        ("src/../../shared", "../../src/../../shared", "../shared"),
        ("..", "../../..", ".."),
    ],
)
def test_a_path_outside_the_upload_is_named_as_outside_it(tmp_path: Path, member: str, dependency: str, shown: str):
    """The server prepares none of the upload's workspaces over a member outside it, so that stops the step, but leaves
    a dependency on a relative path outside it out of the workspace it prepares, so that is only warned of."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": f'[workspace]\nmembers = ["crates/a", "{member}"]\n',
            "crates/a/Cargo.toml": _package("a", f'[dependencies]\nshared = {{ path = "{dependency}" }}\n'),
        },
    ) == (
        [f"{shown}, outside the folder the step uploads, which Cargo.toml asks for in workspace.members"],
        [f"{shown}, outside the folder the step uploads, which crates/a/Cargo.toml asks for in dependencies.shared"],
    )


def test_an_absolute_path_stops_the_step_wherever_it_is_as_the_server_then_prepares_nothing(tmp_path: Path):
    """The server takes no absolute path, a dependency's included, in any Cargo.toml it reads, whether Cargo would load
    it or not, in ``[workspace]``'s dependency tables too; one taken with ``workspace = true`` is named where it is
    written."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["crates/a", "/opt/m"]\nexclude = ["fixtures", "vendor", "/opt/e"]\n'
                '[workspace.dependencies]\nshared = { path = "/opt/shared/" }\nunused = { path = "/opt/unused" }\n'
                '[workspace.dev-dependencies]\nt = { path = "/opt/t" }\n[workspace.build-dependencies]\nb = { path = "/opt/b" }\n'
            ),
            "crates/a/Cargo.toml": _package(
                "a",
                '[dependencies]\nshared = { workspace = true }\nv = { path = "../../vendor/v" }\n'
                "[target.'cfg(unix)'.dependencies]\nu = { path = \"/opt/u\" }\n",
            ),
            "fixtures/f/Cargo.toml": _package("f", '[dependencies]\nx = { path = "/opt/x", optional = true }\n'),
            "vendor/v/Cargo.toml": _package("v", '[dev-dependencies]\nh = { path = "/opt/h" }\n'),
        },
    ) == (
        [
            "/opt/m, an absolute path, which Cargo.toml asks for in workspace.members",
            "/opt/e, an absolute path, which Cargo.toml asks for in workspace.exclude",
            "/opt/shared, an absolute path, which Cargo.toml asks for in workspace.dependencies.shared",
            "/opt/unused, an absolute path, which Cargo.toml asks for in workspace.dependencies.unused",
            "/opt/t, an absolute path, which Cargo.toml asks for in workspace.dev-dependencies.t",
            "/opt/b, an absolute path, which Cargo.toml asks for in workspace.build-dependencies.b",
            '/opt/u, an absolute path, which crates/a/Cargo.toml asks for in target."cfg(unix)".dependencies.u',
            "/opt/x, an absolute path, which fixtures/f/Cargo.toml asks for in dependencies.x",
            "/opt/h, an absolute path, which vendor/v/Cargo.toml asks for in dev-dependencies.h",
        ],
        [],
    )


def test_cargo_reads_a_tables_old_spelling_only_where_the_new_one_is_absent(tmp_path: Path):
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": _package(
                "fifo",
                '[dev-dependencies]\nh = { path = "h" }\n[dev_dependencies]\ngone = { path = "gone" }\n'
                '[build_dependencies]\ngen = { path = "gen" }\n',
            ),
            "h/Cargo.toml": _package("h"),
        },
    ) == (["gen, which Cargo.toml asks for in build_dependencies.gen"], [])


@pytest.mark.parametrize(
    ("extra", "missing"),
    [
        ('[dev-dependencies]\nx-test = { path = "../x-test" }\n', []),
        ('[dependencies]\nsimd = { path = "../simd", optional = true }\n', []),
        ('[patch.crates-io]\nserde = { path = "../serde" }\n', []),
        ('[workspace]\nmembers = ["x-derive"]\n', []),
        ('workspace = "../upstream"\n', []),
        (
            '[dependencies]\nsimd = { path = "../simd" }\n',
            ["vendor/simd, which vendor/x/Cargo.toml asks for in dependencies.simd"],
        ),
        (
            '[build-dependencies]\ngen = { path = "../gen" }\n',
            ["vendor/gen, which vendor/x/Cargo.toml asks for in build-dependencies.gen"],
        ),
        (
            "[target.'cfg(unix)'.dependencies]\nlibc = { path = \"../libc\" }\n",
            ['vendor/libc, which vendor/x/Cargo.toml asks for in target."cfg(unix)".dependencies.libc'],
        ),
        (
            "license.workspace = true\n",
            ["a workspace root above vendor/x, which vendor/x/Cargo.toml asks for in package.license.workspace"],
        ),
        ('[dev-dependencies]\nup = { path = "../../../upstream" }\n', []),
    ],
    ids=[
        "a dev-dependency",
        "an optional dependency",
        "a patch",
        "its own workspace's member",
        "package.workspace",
        "a dependency",
        "a build-dependency",
        "a target's dependency",
        "a workspace root to inherit from",
        "a dev-dependency outside the upload",
    ],
)
def test_a_crate_cargo_reaches_only_as_a_dependency_needs_only_what_a_dependency_needs(
    tmp_path: Path, extra: str, missing: list[str]
):
    """A vendored crate the workspace excludes isn't a member, so Cargo loads its dependencies and build-dependencies
    that aren't optional, and the root it inherits from, but not the rest."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app"]\nexclude = ["vendor"]\n',
        "app/Cargo.toml": _package("app", '[dependencies]\nx = { path = "../vendor/x" }\n'),
        "vendor/x/Cargo.toml": _package("x", extra),
    }
    assert _missing(tmp_path, files) == (missing, [])


def test_cargo_loads_a_crate_any_dependency_of_a_member_reaches_but_not_one_only_a_dev_dependency_of_another_does(
    tmp_path: Path,
):
    """A member's dev-dependencies and optional dependencies are loaded, and what they need, but a crate reached only
    through a dependency's dev-dependency is never loaded; nor is a crate outside the workspace's folder a member."""
    assert _missing(
        tmp_path,
        {
            "ws/Cargo.toml": '[workspace]\nmembers = ["app"]\n',
            "ws/app/Cargo.toml": _package(
                "app",
                '[dev-dependencies]\nt = { path = "../../vendor/t" }\n'
                '[dependencies]\no = { path = "../../vendor/o", optional = true }\nx = { path = "../../vendor/x" }\n',
            ),
            "vendor/t/Cargo.toml": _package("t", '[dependencies]\nt-dep = { path = "../t-dep" }\n'),
            "vendor/o/Cargo.toml": _package("o", '[dependencies]\no-dep = { path = "../o-dep" }\n'),
            "vendor/x/Cargo.toml": _package("x", '[dev-dependencies]\ny = { path = "../y" }\n'),
            "vendor/y/Cargo.toml": _package("y", '[dependencies]\ny-dep = { path = "../y-dep" }\n'),
        },
    ) == (
        [],
        [
            "vendor/o-dep, which vendor/o/Cargo.toml asks for in dependencies.o-dep",
            "vendor/t-dep, which vendor/t/Cargo.toml asks for in dependencies.t-dep",
        ],
    )


@pytest.mark.parametrize("table", ["dev-dependencies", "build-dependencies"])
def test_a_path_under_workspace_dev_or_build_dependencies_reaches_a_crate_as_the_server_follows_it(
    tmp_path: Path, table: str
):
    """Cargo doesn't read those tables, but the server runs Cargo from no crate they reach, so that excluded crate is no
    workspace of its own, and what it lacks goes unnamed."""
    files = {
        "Cargo.toml": f'[workspace]\nmembers = ["a"]\nexclude = ["x"]\n[workspace.{table}]\nx = {{ path = "x" }}\n',
        "a/Cargo.toml": _package("a"),
        "x/Cargo.toml": _package("x", '[dependencies]\nm = { path = "missing" }\n'),
    }
    assert _missing(tmp_path, files) == ([], [])


def test_each_cargo_toml_no_path_dependency_reaches_is_a_workspace_the_server_loads_in_full(tmp_path: Path):
    """As the server runs Cargo from each: an excluded crate nothing depends on is a workspace of its own, and so is a
    workspace nested in the upload's."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["app"]\nexclude = ["examples", "tools"]\n',
            "app/Cargo.toml": _package("app"),
            "examples/old/Cargo.toml": _package("old", '[dev-dependencies]\nh = { path = "../h" }\n'),
            "tools/Cargo.toml": '[workspace]\nmembers = ["gen", "lint"]\n',
            "tools/gen/Cargo.toml": _package("gen", '[dependencies]\nfm = { path = "fm", optional = true }\n'),
        },
    ) == (
        [],
        [
            "tools/lint, which tools/Cargo.toml asks for in workspace.members",
            "examples/h, which examples/old/Cargo.toml asks for in dev-dependencies.h",
            "tools/gen/fm, which tools/gen/Cargo.toml asks for in dependencies.fm",
        ],
    )


def test_a_member_is_also_each_path_dependency_of_one_in_the_workspaces_folder_that_exclude_doesnt_leave_out(
    tmp_path: Path,
):
    """So its dev-dependencies are loaded too."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["app"]\nexclude = ["libs/skip"]\n',
            "app/Cargo.toml": _package(
                "app", '[dependencies]\nb = { path = "../libs/b" }\nc = { path = "../libs/skip/c" }\n'
            ),
            "libs/b/Cargo.toml": _package("b", '[dev-dependencies]\nh = { path = "../h" }\n'),
            "libs/skip/c/Cargo.toml": _package("c", '[dev-dependencies]\nh = { path = "../h" }\n'),
        },
    ) == (["libs/h, which libs/b/Cargo.toml asks for in dev-dependencies.h"], [])


def test_a_path_dependency_outside_the_workspaces_folder_that_names_its_root_is_a_member(tmp_path: Path):
    """So its dev-dependencies are loaded too."""
    assert _missing(
        tmp_path,
        {
            "ws/Cargo.toml": '[workspace]\nmembers = ["a"]\n',
            "ws/a/Cargo.toml": _package("a", '[dependencies]\nb = { path = "../../b" }\n'),
            "b/Cargo.toml": _package("b", 'workspace = "../ws"\n[dev-dependencies]\nx = { path = "../x" }\n'),
        },
    ) == ([], ["x, which b/Cargo.toml asks for in dev-dependencies.x"])


def test_an_exclude_path_outside_the_upload_is_named_as_the_server_then_prepares_nothing(tmp_path: Path):
    assert _missing(tmp_path, {"Cargo.toml": '[workspace]\nexclude = ["../legacy", "old"]\n'}) == (
        ["../legacy, outside the folder the step uploads, which Cargo.toml asks for in workspace.exclude"],
        [],
    )


def test_only_what_the_workspace_at_the_top_needs_stops_the_step(tmp_path: Path):
    """A Cargo.toml deeper in the upload, such as a stray fixture, is a workspace the server prepares apart, so what it
    alone needs is only warned of, as is a dependency on a relative path outside the upload, which the server leaves
    out."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["app", "cli"]\nexclude = ["tests"]\n',
            "app/Cargo.toml": _package("app"),
            "tests/fixtures/broken/Cargo.toml": _package(
                "broken", '[dependencies]\nnope = { path = "../nope" }\nup = { path = "../../../../up" }\n'
            ),
        },
    ) == (
        ["cli, which Cargo.toml asks for in workspace.members"],
        [
            "tests/fixtures/nope, which tests/fixtures/broken/Cargo.toml asks for in dependencies.nope",
            "../up, outside the folder the step uploads, which tests/fixtures/broken/Cargo.toml asks for in "
            "dependencies.up",
        ],
    )


def test_the_workspace_at_the_top_is_the_one_the_cargo_toml_there_belongs_to(tmp_path: Path):
    """Its own, or the one whose root its package.workspace names."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": _package("app", 'workspace = "ws"\n'),
            "ws/Cargo.toml": '[workspace]\nmembers = ["..", "lib"]\n',
        },
    ) == (["ws/lib, which ws/Cargo.toml asks for in workspace.members"], [])


def test_with_no_cargo_toml_at_the_top_each_workspace_is_only_warned_of(tmp_path: Path):
    assert _missing(
        tmp_path,
        {"rust/Cargo.toml": '[workspace]\nmembers = ["core", "cli"]\n', "rust/core/Cargo.toml": _package("core")},
    ) == ([], ["rust/cli, which rust/Cargo.toml asks for in workspace.members"])


def test_a_cargo_toml_the_server_cant_read_has_it_run_cargo_at_no_workspace(tmp_path: Path):
    """The server runs Cargo from none it can't read, so the root of a crate Cargo reaches only as a dependency isn't
    loaded for one below it."""
    files = {
        "Cargo.toml": _package("app", '[dependencies]\nlib = { path = "vendor/lib" }\n'),
        "vendor/lib/Cargo.toml": _package("lib", '[workspace]\nmembers = ["missing"]\n'),
        "vendor/lib/tests/fixture/Cargo.toml": "[package\n",
    }
    assert _missing(tmp_path, files) == ([], [])


def test_the_workspace_at_the_top_is_checked_where_another_cargo_toml_has_the_server_run_cargo_instead(tmp_path: Path):
    """A fuzz crate that depends on the package at the top covers it, so the server runs Cargo from the fuzz crate's
    workspace alone; the one at the top still needs its members."""
    assert _missing(
        tmp_path,
        {
            "Cargo.toml": _package("app", '[workspace]\nmembers = ["cli"]\n'),
            "fuzz/Cargo.toml": _package(
                "app-fuzz", '[dependencies]\napp = { path = ".." }\n[workspace]\nmembers = ["."]\n'
            ),
        },
    ) == (["cli, which Cargo.toml asks for in workspace.members"], [])


VENDORED_CONFIG = (
    '[source.crates-io]\nreplace-with = "vendored-sources"\n[source.vendored-sources]\ndirectory = "vendor"\n'
)
"""A .cargo/config.toml that names the folder vendor as vendored sources."""


@pytest.mark.parametrize("config", [".cargo/config.toml", ".cargo/config", None], ids=["config.toml", "config", "none"])
def test_vendored_sources_a_cargo_config_names_ask_for_nothing(tmp_path: Path, config: str | None):
    """As the server doesn't read them; a git dependency vendored keeps the paths of the repository it came from."""
    files = {
        "Cargo.toml": _package("app", '[dependencies]\nfoo = { git = "https://github.com/example/foo" }\n'),
        "vendor/foo/Cargo.toml": _package("foo", '[dependencies]\nbar = { path = "../../../libs/bar" }\n'),
        **({config: VENDORED_CONFIG} if config else {}),
    }
    outside = (
        "../libs/bar, outside the folder the step uploads, which vendor/foo/Cargo.toml asks for in dependencies.bar"
    )
    assert _missing(tmp_path, files) == ([], [] if config else [outside])


@pytest.mark.parametrize("vendored", [True, False], ids=["vendored", "not vendored"])
@pytest.mark.parametrize("table", ["dependencies", "patch.crates-io"])
def test_a_path_into_vendored_sources_is_missing_as_the_server_sets_them_aside_before_it_runs_cargo(
    tmp_path: Path, vendored: bool, table: str
):
    files = {
        "Cargo.toml": _package("app", f'[{table}]\nfoo = {{ path = "vendor/foo" }}\n'),
        "vendor/foo/Cargo.toml": _package("foo"),
        **({".cargo/config.toml": VENDORED_CONFIG} if vendored else {}),
    }
    missing = [f"vendor/foo, in vendored sources, which Cargo.toml asks for in {table}.foo"]
    assert _missing(tmp_path, files) == (missing if vendored else [], [])


def test_a_path_into_vendored_sources_stops_the_step_from_a_workspace_deeper_in_the_upload_too(tmp_path: Path):
    """The server refuses a Cargo.toml that asks for a path into vendored sources, and prepares none of the upload's
    workspaces then."""
    files = {
        "Cargo.toml": _package("app"),
        "tools/gen/Cargo.toml": _package("gen", '[dependencies]\nfoo = { path = "../../vendor/foo" }\n'),
        "vendor/foo/Cargo.toml": _package("foo"),
        ".cargo/config.toml": VENDORED_CONFIG,
    }
    assert _missing(tmp_path, files) == (
        ["vendor/foo, in vendored sources, which tools/gen/Cargo.toml asks for in dependencies.foo"],
        [],
    )


def test_the_server_refuses_a_path_into_vendored_sources_whatever_cargo_loads(tmp_path: Path):
    """One no crate uses, and a vendored folder a members glob matches in the upload as it came."""
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": '[workspace]\nmembers = ["app", "vendor/*"]\n[workspace.dependencies]\nfoo = { path = "vendor/foo" }\n',
        "app/Cargo.toml": _package("app"),
        "vendor/foo/Cargo.toml": _package("foo"),
    }
    assert _missing(tmp_path, files) == (
        [
            "vendor/foo, in vendored sources, which Cargo.toml asks for in workspace.members",
            "vendor/foo, in vendored sources, which Cargo.toml asks for in workspace.dependencies.foo",
        ],
        [],
    )


def test_a_member_in_vendored_sources_that_dont_go_up_is_missing_from_the_workspace_that_names_it_alone(tmp_path: Path):
    """The server's glob finds no such member, so it refuses nothing, and only that workspace fails."""
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": _package("app"),
        "tools/Cargo.toml": '[workspace]\nmembers = ["t", "../vendor/foo"]\n',
        "tools/t/Cargo.toml": _package("t"),
    }
    assert _missing(tmp_path, files) == (
        [],
        ["vendor/foo, in vendored sources, which tools/Cargo.toml asks for in workspace.members"],
    )


@pytest.mark.parametrize(
    ("member", "missing"),
    [("vendor/foo", "vendor/foo"), ("vendor/*", "a folder that matches vendor/*")],
    ids=["named", "a glob"],
)
def test_a_member_in_vendored_sources_that_exclude_leaves_out_is_missing_as_the_server_sets_it_aside(
    tmp_path: Path, member: str, missing: str
):
    """The server takes exclude to leave it out, so it refuses nothing, but deletes the vendored sources before Cargo,
    which spares a member named as written, and takes a glob that matches nothing as written, runs."""
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": f'[workspace]\nmembers = ["app", "{member}"]\nexclude = ["vendor"]\n',
        "app/Cargo.toml": _package("app"),
        "vendor/foo/Cargo.toml": _package("foo"),
    }
    assert _missing(tmp_path, files) == (
        [f"{missing}, in vendored sources, which Cargo.toml asks for in workspace.members"],
        [],
    )


@pytest.mark.parametrize(
    ("exclude", "refused"),
    [
        ("vendor/**", []),
        ("a/..", []),
        ("absent/..", ["vendor, in vendored sources, which Cargo.toml asks for in workspace.members"]),
    ],
    ids=["a trailing double star", "a climb back", "a climb back through a folder that doesn't go up"],
)
def test_the_servers_exclude_holds_each_folder_its_glob_matches(tmp_path: Path, exclude: str, refused: list[str]):
    """A trailing ``**`` matches the folder it starts from too, and ``a/..`` the root's own folder once ``a`` goes up, so
    the server leaves out a vendored folder a members glob matches, and refuses nothing; its glob can't go through a
    folder that doesn't go up, so ``absent/..`` leaves out nothing, and it refuses that folder."""
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": f'[workspace]\nmembers = ["[av]*"]\nexclude = ["{exclude}"]\n',
        "a/Cargo.toml": _package("a"),
        "vendor/foo/Cargo.toml": _package("foo"),
    }
    assert _missing(tmp_path, files) == (refused, [])


def test_a_path_into_vendored_sources_inherited_from_a_root_the_server_cant_read_is_set_aside(tmp_path: Path):
    """The server reads none of a root that starts with a byte-order mark, so it refuses nothing over the path, but
    deletes the vendored sources before Cargo, which reads that root, runs."""
    root = '[workspace]\nmembers = ["app"]\n[workspace.dependencies]\nv = { path = "vendor/v" }\n'
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": codecs.BOM_UTF8 + root.encode(),
        "app/Cargo.toml": _package("app", "[dependencies]\nv = { workspace = true }\n"),
        "vendor/v/Cargo.toml": _package("v"),
    }
    assert _missing(tmp_path, files) == (
        [
            "vendor/v, in vendored sources, which app/Cargo.toml asks for in dependencies.v, inherited from "
            "workspace.dependencies.v in Cargo.toml"
        ],
        [],
    )


def test_a_members_glob_over_vendored_sources_in_a_root_the_server_cant_read_is_set_aside(tmp_path: Path):
    """The server reads none of a root that starts with a byte-order mark, so it refuses nothing over what the glob
    matches, but deletes the vendored sources before Cargo, which reads that root, finds nothing to match."""
    root = '[workspace]\nmembers = ["app", "vendor/*"]\n'
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": codecs.BOM_UTF8 + root.encode(),
        "app/Cargo.toml": _package("app"),
        "vendor/foo/Cargo.toml": _package("foo"),
    }
    assert _missing(tmp_path, files) == (
        ["a folder that matches vendor/*, in vendored sources, which Cargo.toml asks for in workspace.members"],
        [],
    )


@pytest.mark.parametrize(("table", "refused"), [("package", True), ("project", False)])
def test_the_server_refuses_package_workspace_into_vendored_sources_and_sets_aside_a_project_tables(
    tmp_path: Path, table: str, refused: bool
):
    """It reads package.workspace from [package] alone, and deletes the vendored sources before Cargo, which reads
    either table, runs."""
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": f'[{table}]\nname = "app"\nversion = "0.1.0"\nworkspace = "vendor/ws"\n',
        "vendor/ws/Cargo.toml": "[workspace]\n",
    }
    assert _missing(tmp_path, files) == (
        [f"vendor/ws, in vendored sources, which Cargo.toml asks for in {table}.workspace"],
        [],
    )
    [item] = cargo.missing_paths({path: tmp_path / path for path in files}).top
    assert (item.vendored, item.set_aside) == (refused, not refused)


@pytest.mark.parametrize(
    ("member", "files", "missing"),
    [
        ("../outside", {}, "../outside, outside the folder the step uploads"),
        ("/opt/m", {}, "/opt/m, an absolute path"),
        (
            "vendor/foo",
            {".cargo/config.toml": VENDORED_CONFIG, "vendor/foo/Cargo.toml": _package("foo")},
            "vendor/foo, in vendored sources",
        ),
        (
            "vendor/**",
            {".cargo/config.toml": VENDORED_CONFIG, "vendor/Cargo.toml": _package("v")},
            "vendor, in vendored sources",
        ),
        (
            "vendor/**/**",
            {".cargo/config.toml": VENDORED_CONFIG, "vendor/Cargo.toml": _package("v")},
            "vendor, in vendored sources",
        ),
    ],
    ids=[
        "outside",
        "absolute",
        "vendored",
        "vendored where a trailing double star starts",
        "vendored where a run of them starts",
    ],
)
def test_the_server_refuses_a_member_of_a_root_that_excludes_itself(
    tmp_path: Path, member: str, files: dict[str, str], missing: str
):
    """Though Cargo loads that root alone: it refuses one outside the upload before it reads exclude, passes over an
    exclude entry with no parts, as ``.`` is, and takes a trailing ``**`` to match the folder it starts from too."""
    workspace = f'[workspace]\nmembers = ["{member}"]\nexclude = ["."]\n'
    assert _missing(tmp_path, {"Cargo.toml": _package("app", workspace), **files}) == (
        [f"{missing}, which Cargo.toml asks for in workspace.members"],
        [],
    )


@pytest.mark.parametrize("through", ["t", "absent"])
def test_the_server_reads_a_member_written_with_dot_dot_as_its_glob_does(tmp_path: Path, through: str):
    """Its glob goes back through ``..`` only from a folder that goes up, so it refuses a member in vendored sources
    written through ``t``, and finds none through ``absent``, which leaves that member to the workspace that names it."""
    files = {
        "Cargo.toml": _package("app"),
        "tools/.cargo/config.toml": VENDORED_CONFIG,
        "tools/Cargo.toml": f'[workspace]\nmembers = ["t", "{through}/../vendor/foo"]\n',
        "tools/t/Cargo.toml": _package("t"),
        "tools/vendor/foo/Cargo.toml": _package("foo"),
    }
    line = "tools/vendor/foo, in vendored sources, which tools/Cargo.toml asks for in workspace.members"
    assert _missing(tmp_path, files) == (([line], []) if through == "t" else ([], [line]))


def test_the_server_reads_default_members_as_members(tmp_path: Path):
    """So it refuses a default member in vendored sources, and the error names it once."""
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": '[workspace]\nmembers = ["app"]\ndefault-members = ["vendor/foo"]\n',
        "app/Cargo.toml": _package("app"),
        "vendor/foo/Cargo.toml": _package("foo"),
    }
    assert _missing(tmp_path, files) == (
        ["vendor/foo, in vendored sources, which Cargo.toml asks for in workspace.default-members"],
        [],
    )


@pytest.mark.parametrize("member", ["vendor/*/", "vendor/*"], ids=["folders alone", "files too"])
def test_the_servers_glob_matches_folders_alone_for_an_entry_that_ends_in_a_slash(tmp_path: Path, member: str):
    """So it refuses nothing over a file in vendored sources such a members glob would match, and leaves the glob,
    which matches nothing once the server sets the vendored sources aside, to the workspace that names it."""
    files = {
        "Cargo.toml": _package("app"),
        "tools/.cargo/config.toml": VENDORED_CONFIG,
        "tools/Cargo.toml": f'[workspace]\nmembers = ["t", "{member}"]\nexclude = ["vendor/foo"]\n',
        "tools/t/Cargo.toml": _package("t"),
        "tools/vendor/README": "",
        "tools/vendor/foo/Cargo.toml": _package("foo"),
    }
    if member.endswith("/"):
        expected = (
            [],
            [
                "a folder that matches tools/vendor/*, in vendored sources, which tools/Cargo.toml asks for in "
                "workspace.members"
            ],
        )
    else:
        expected = (
            ["tools/vendor/README, in vendored sources, which tools/Cargo.toml asks for in workspace.members"],
            [],
        )
    assert _missing(tmp_path, files) == expected


def test_the_server_refuses_a_member_an_exclude_entry_through_a_folder_that_doesnt_go_up_seems_to_leave_out(
    tmp_path: Path,
):
    """Its glob can't go through ``absent``, so ``absent/..`` leaves out nothing, though Cargo, loading that root alone,
    reads no member."""
    workspace = '[workspace]\nmembers = ["vendor/foo"]\nexclude = [".", "absent/.."]\n'
    files = {
        ".cargo/config.toml": VENDORED_CONFIG,
        "Cargo.toml": _package("app", workspace),
        "vendor/foo/Cargo.toml": _package("foo"),
    }
    assert _missing(tmp_path, files) == (
        ["vendor/foo, in vendored sources, which Cargo.toml asks for in workspace.members"],
        [],
    )


@pytest.mark.parametrize(
    ("declared", "missing"),
    [
        ({"libs/d/Cargo.toml": _package("d")}, []),
        (
            {},
            [
                "libs/d, which sub/m/Cargo.toml asks for in dependencies.d, inherited from workspace.dependencies.d in "
                "Cargo.toml"
            ],
        ),
    ],
    ids=["there", "not uploaded"],
)
def test_a_member_inherits_from_the_root_that_loads_it_past_another_cargo_toml_between_them(
    tmp_path: Path, declared: dict[str, str], missing: list[str]
):
    """Cargo takes the root it is loading as the member's own, not the nearer root of another workspace."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["sub/m"]\n[workspace.dependencies]\nd = { path = "libs/d" }\n',
        "sub/Cargo.toml": '[workspace]\n[workspace.dependencies]\nd = { path = "gone" }\n',
        "sub/m/Cargo.toml": _package("m", "[dependencies]\nd.workspace = true\n"),
        **declared,
    }
    assert _missing(tmp_path, files) == (missing, [])


@pytest.mark.parametrize(
    "top",
    [
        {"Cargo.toml": '[workspace]\nmembers = ["libs/x"]\n[workspace.dependencies]\ndep = { path = "present" }\n'},
        {
            "Cargo.toml": '[workspace]\nmembers = ["app"]\n[workspace.dependencies]\ndep = { path = "present" }\n',
            "app/Cargo.toml": _package("app", '[dependencies]\nx = { path = "../libs/x" }\n'),
        },
    ],
    ids=["named", "a member's path dependency"],
)
def test_a_crate_two_workspaces_load_inherits_from_the_root_of_each_as_it_loads_it(tmp_path: Path, top: dict[str, str]):
    """The server also loads the workspace of the root between them, whose path the upload lacks, so that one gets a
    warning and the one at the top loads, whatever order the roots are read in."""
    files = {
        **top,
        "libs/Cargo.toml": '[workspace]\nmembers = ["x"]\n[workspace.dependencies]\ndep = { path = "gone" }\n',
        "libs/x/Cargo.toml": _package("x", "[dependencies]\ndep.workspace = true\n"),
        "present/Cargo.toml": _package("dep"),
    }
    assert _missing(tmp_path, files) == (
        [],
        [
            "libs/gone, which libs/x/Cargo.toml asks for in dependencies.dep, inherited from workspace.dependencies.dep "
            "in libs/Cargo.toml"
        ],
    )


@pytest.mark.parametrize(
    ("glob", "missing"),
    [
        ("libs/**/crate-*", ["libs/deep/crate-x/Cargo.toml"]),
        ("libs/**", ["libs/deep/Cargo.toml", "libs/deep/crate-x/Cargo.toml"]),
        ("libs/crate-?", []),
        ("libs/crate-[ab]", []),
        ("libs/crate-[!a]", []),
        ("libs/crate-[!ab]", ["a folder that matches libs/crate-[!ab]"]),
        ("libs/crate-[b-a]", ["a folder that matches libs/crate-[b-a]"]),
        ("libs/crate-a/**", ["a folder that matches libs/crate-a/**"]),
        ("libs/**/**", ["libs/deep/Cargo.toml", "libs/deep/crate-x/Cargo.toml"]),
    ],
    ids=[
        "** between",
        "** at the end",
        "?",
        "a class",
        "a negated class",
        "a negated class matching nothing",
        "a range that runs backwards",
        "** at the end over files alone",
        "** twice",
    ],
)
def test_globs_match_folders_as_cargo_matches_them(tmp_path: Path, glob: str, missing: list[str]):
    """``**`` at the end matches every folder below a folder, but not the folder itself, nor a file."""
    files = {
        "Cargo.toml": f'[workspace]\nmembers = ["{glob}"]\n',
        "libs/crate-a/Cargo.toml": _package("crate-a"),
        "libs/crate-b/Cargo.toml": _package("crate-b"),
        "libs/deep/crate-x/README.md": "",
    }
    assert _missing(tmp_path, files) == (
        [f"{path}, which Cargo.toml asks for in workspace.members" for path in missing],
        [],
    )


def test_globs_with_many_double_stars_match_in_time_linear_in_the_folders(tmp_path: Path):
    """A pull request can change Cargo.toml, so no glob in it can hold the step up."""
    deep = "/".join(f"d{i}" for i in range(40))
    assert _missing(
        tmp_path,
        {"Cargo.toml": '[workspace]\nmembers = ["**/*/**/*/**/*/**/zz"]\n', f"{deep}/x": ""},
    ) == (["a folder that matches **/*/**/*/**/*/**/zz, which Cargo.toml asks for in workspace.members"], [])


def test_only_a_key_cargo_inherits_takes_a_workspace_root(tmp_path: Path):
    """Cargo passes over a key it doesn't know, with a warning."""
    assert _missing(tmp_path, {"Cargo.toml": _package("core", "[package.foo]\nworkspace = true\n")}) == ([], [])


@pytest.mark.parametrize(
    "content",
    [
        b'[package]\nname = "core"\n[dependencies]\nb = {\n  path = "b",\n}\n',
        b"[dependencies\n",
        '[dependencies]\nb = { path = "b" }\n# caf\xe9\n'.encode("latin-1"),
        b"[dependencies]\nb = { path = " + b"[" * 10_000 + b"\n",
    ],
    ids=["TOML 1.1", "invalid TOML", "not UTF-8", "nested past the stack"],
)
def test_a_cargo_toml_that_cant_be_read_as_toml_asks_for_nothing(tmp_path: Path, content: bytes):
    assert _missing(tmp_path, {"Cargo.toml": content}) == ([], [])


def test_a_cargo_toml_that_starts_with_a_byte_order_mark_is_read_as_cargo_reads_it(tmp_path: Path):
    assert _missing(
        tmp_path,
        {"Cargo.toml": codecs.BOM_UTF8 + _package("core", '[dependencies]\ngone = { path = "gone" }\n').encode()},
    ) == (
        ["gone, which Cargo.toml asks for in dependencies.gone"],
        [],
    )


def test_the_server_refuses_nothing_in_a_cargo_toml_that_starts_with_a_byte_order_mark(tmp_path: Path):
    """Its reader rejects such a file and reads none of it, so it runs Cargo from none and refuses no path in one."""
    fixture = _package("fixture", '[dependencies]\nx = { path = "/opt/x" }\n[workspace]\nmembers = ["../../../m"]\n')
    files = {"Cargo.toml": _package("app"), "tests/fixture/Cargo.toml": codecs.BOM_UTF8 + fixture.encode()}
    assert _missing(tmp_path, files) == ([], [])


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
def test_a_cargo_toml_that_cant_be_read_asks_for_nothing(tmp_path: Path):
    """The archive names it, as any file it can't read."""
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text(_package("core", '[dependencies]\nb = { path = "b" }\n'))
    manifest.chmod(0)
    try:
        assert cargo.missing_paths({"Cargo.toml": manifest}) == cargo.Missing()
    finally:
        manifest.chmod(0o644)


def test_each_missing_path_is_named_once_for_each_key_asking_shallowest_cargo_toml_first(tmp_path: Path):
    assert _missing(
        tmp_path,
        {
            "z/Cargo.toml": _package("z", '[dependencies]\nm = { path = "../m" }\n'),
            "a/b/Cargo.toml": _package("b", '[dependencies]\nm = { path = "../../m" }\n'),
            "Cargo.toml": '[workspace]\nmembers = ["m", "./m/", "a/b", "z"]\ndefault-members = ["m"]\n',
        },
    ) == (
        [
            "m, which Cargo.toml asks for in workspace.members",
            "m, which Cargo.toml asks for in workspace.default-members",
            "m, which z/Cargo.toml asks for in dependencies.m",
            "m, which a/b/Cargo.toml asks for in dependencies.m",
        ],
        [],
    )


def test_both_lists_in_one_name_the_shallowest_cargo_toml_first(tmp_path: Path):
    """As the warning for properties that can't be about Rust code names them."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["crates/a/b"]\n',
        "crates/a/b/Cargo.toml": _package("b", '[dependencies]\nz = { path = "../../../z" }\n'),
        "tools/Cargo.toml": '[workspace]\nmembers = ["gen", "gone"]\n',
        "tools/gen/Cargo.toml": _package("gen"),
    }
    top = "z, which crates/a/b/Cargo.toml asks for in dependencies.z"
    nested = "tools/gone, which tools/Cargo.toml asks for in workspace.members"
    assert _missing(tmp_path, files) == ([top], [nested])
    assert [str(item) for item in cargo.missing_paths({path: tmp_path / path for path in files}).every] == [nested, top]


def test_a_path_or_key_that_breaks_a_line_is_kept_to_its_own(tmp_path: Path):
    """A pull request can change Cargo.toml, so nothing in it can start a line of the log."""
    assert _missing(
        tmp_path,
        {"Cargo.toml": _package("core", '[dependencies]\n"a\\nb" = { path = "x\\n::error::y\\u001b[31m" }\n')},
    ) == (['x\\n::error::y\\x1b[31m, which Cargo.toml asks for in dependencies."a\\nb"'], [])


def test_the_error_names_the_missing_path_and_says_what_to_do():
    missing = [MissingPath("crates/cli", "Cargo.toml", "workspace.members")]

    assert cargo.error(missing) == (
        "The upload lacks a path that a Cargo.toml in it asks for, so Cargo couldn't build the Rust code that needs it, "
        "and a run would get no verdict on that code:\n"
        "  crates/cli, which Cargo.toml asks for in workspace.members\n"
        "Upload it, or take it out of the workspace. The step uploads the files git tracks in the folder it checks, "
        "less those a .gitignore rule matches."
    )


def test_the_warning_names_what_a_workspace_deeper_in_the_upload_needs_and_says_the_run_goes_ahead():
    missing = [MissingPath("tests/fixtures/nope", "tests/fixtures/broken/Cargo.toml", "dependencies.nope")]

    assert cargo.warning(missing) == (
        "A Cargo.toml deeper in the upload asks for a path the upload lacks, so Cargo couldn't build the Rust code that "
        "needs it, and a run would get no verdict on that code:\n"
        "  tests/fixtures/nope, which tests/fixtures/broken/Cargo.toml asks for in dependencies.nope\n"
        "The run goes ahead, as Aristotle prepares each Rust workspace on its own. To check that code, upload it, or take "
        "it out of the workspace. The step uploads the files git tracks in the folder it checks, less those a .gitignore "
        "rule matches."
    )


@pytest.mark.parametrize(("count", "alone"), [(1, "That path alone"), (2, "Those paths alone")])
def test_the_warning_beside_a_stop_says_its_paths_alone_wouldnt_stop_the_step(count: int, alone: str):
    """Where the workspace at the top stops the step, the warning before the error doesn't say the run goes ahead."""
    missing = [MissingPath(f"tests/f{i}/x", f"tests/f{i}/Cargo.toml", "dependencies.x") for i in range(count)]

    assert (
        cargo.warning(missing, stopping=True)
        .splitlines()[-1]
        .startswith(
            f"{alone} wouldn't stop the step, as Aristotle prepares each Rust workspace on its own. To check that code, "
        )
    )


def test_the_warning_for_properties_that_cant_be_about_rust_code_says_why_the_run_goes_ahead():
    missing = [MissingPath("crates/cli", "Cargo.toml", "workspace.members")]

    assert cargo.warning_with_no_rust_property(missing) == (
        "The upload lacks a path that a Cargo.toml in it asks for, so Cargo couldn't build the Rust code that needs it:\n"
        "  crates/cli, which Cargo.toml asks for in workspace.members\n"
        "The run goes ahead, as each property in the manifest is of kind sva or c_function_no_ub, which can't be about "
        "Rust code. To check Rust code too, upload it, or take it out of the workspace. The step uploads the files git "
        "tracks in the folder it checks, less those a .gitignore rule matches."
    )


def test_the_warning_names_a_hundred_missing_paths_then_counts_the_rest():
    missing = [MissingPath(f"tests/f{i}/x", f"tests/f{i}/Cargo.toml", "dependencies.x") for i in range(101)]

    lines = cargo.warning(missing).splitlines()

    assert lines[0] == (
        "Cargo.toml files deeper in the upload ask for paths the upload lacks, so Cargo couldn't build the Rust code "
        "that needs them, and a run would get no verdict on that code:"
    )
    assert lines[100:] == [
        "  tests/f99/x, which tests/f99/Cargo.toml asks for in dependencies.x",
        "  ... and 1 more",
        "The run goes ahead, as Aristotle prepares each Rust workspace on its own. To check that code, upload each one, "
        "or take it out of the workspace. The step uploads the files git tracks in the folder it checks, less those a "
        ".gitignore rule matches.",
    ]


OUTSIDE = MissingPath("../shared, outside the folder the step uploads", "Cargo.toml", "workspace.members", outside=True)
"""A member outside the upload, which the Cargo.toml at its top names."""

OUTSIDE_ADVICE = (
    "Aristotle prepares none of the upload's Rust workspaces when a Cargo.toml in it gives a workspace member, an exclude "
    "entry, a patch or package.workspace outside the folder the step uploads, so Rust code that depends on a crate "
    "Aristotle would fetch couldn't build: set --directory to a folder that holds that path, take out the key that asks "
    "for it, or keep that Cargo.toml out of the upload."
)


def test_the_error_says_why_a_path_outside_the_upload_stops_the_step_and_what_to_do_about_it():
    """Uploading the path from the folder the step checks can't help, so the error doesn't say to."""
    assert cargo.error([OUTSIDE]) == (
        "A Cargo.toml in the upload gives a path for which Aristotle would prepare none of the upload's Rust workspaces, "
        "and a run would get no verdict on Rust code that depends on a crate Aristotle would fetch:\n"
        "  ../shared, outside the folder the step uploads, which Cargo.toml asks for in workspace.members\n"
        f"{OUTSIDE_ADVICE}"
    )


def test_the_error_gives_the_advice_for_a_path_inside_the_upload_beside_that_for_one_outside_it():
    missing = [MissingPath("crates/cli", "Cargo.toml", "workspace.members"), OUTSIDE]

    lines = cargo.error(missing).splitlines()

    assert lines[0] == (
        "Cargo.toml files in the upload ask for paths that it lacks, and give paths for which Aristotle would prepare "
        "none of the upload's Rust workspaces, and a run would get no verdict on Rust code that needs a path the upload "
        "lacks or a crate Aristotle would fetch:"
    )
    assert lines[-2:] == [
        "Upload it, or take it out of the workspace. The step uploads the files git tracks in the folder it checks, less "
        "those a .gitignore rule matches.",
        OUTSIDE_ADVICE,
    ]


ABSOLUTE = MissingPath("/work/repo/b, an absolute path", "a/Cargo.toml", "dependencies.b", absolute=True)
"""An absolute dependency path, which may well lead into the upload."""

ABSOLUTE_ADVICE = (
    "Aristotle prepares none of the upload's Rust workspaces when a Cargo.toml in it gives an absolute path, even one "
    "into the upload, so Rust code that depends on a crate Aristotle would fetch couldn't build: write that path "
    "relative to the Cargo.toml, inside the folder the step uploads, take out the key that asks for it, or keep that "
    "Cargo.toml out of the upload."
)


def test_the_error_names_an_absolute_path_as_one_and_says_to_write_it_relative():
    """It may lead into the upload, so the error says neither that the upload lacks it nor to set --directory."""
    assert cargo.error([ABSOLUTE]) == (
        "A Cargo.toml in the upload gives a path for which Aristotle would prepare none of the upload's Rust workspaces, "
        "and a run would get no verdict on Rust code that depends on a crate Aristotle would fetch:\n"
        "  /work/repo/b, an absolute path, which a/Cargo.toml asks for in dependencies.b\n"
        f"{ABSOLUTE_ADVICE}"
    )


def test_the_warning_for_properties_that_cant_be_about_rust_code_names_paths_for_which_aristotle_prepares_nothing():
    assert cargo.warning_with_no_rust_property([OUTSIDE, ABSOLUTE]).splitlines()[0] == (
        "Cargo.toml files in the upload give paths for which Aristotle would prepare none of the upload's Rust "
        "workspaces:"
    )


LEFT_OUT = MissingPath(
    "../up, outside the folder the step uploads", "crates/core/Cargo.toml", "dependencies.up", left_out=True
)
"""A dependency on a relative path outside the upload, which the server leaves out of the workspace it prepares."""


def test_the_warning_says_what_to_do_for_a_dependency_outside_the_upload():
    """Wherever it is, as the server prepares the rest without it."""
    assert cargo.warning([LEFT_OUT]) == (
        "A Cargo.toml in the upload asks for a path the upload lacks, so Cargo couldn't build the Rust code that needs "
        "it, and a run would get no verdict on that code:\n"
        "  ../up, outside the folder the step uploads, which crates/core/Cargo.toml asks for in dependencies.up\n"
        "The run goes ahead, as Aristotle prepares the rest of the upload's Rust code without it.\n"
        "Aristotle leaves a dependency on a relative path outside the folder the step uploads out of the workspace it "
        "prepares, so the Rust code that needs it couldn't build: set --directory to a folder that holds that path, or "
        "take out the key that asks for it."
    )


ROOT = MissingPath(
    "a workspace root above the folder the step uploads", "Cargo.toml", "package.version.workspace", root=True
)
"""A workspace root a crate at the top of the upload inherits from, which the upload lacks."""

ROOT_ADVICE = (
    "A crate that takes values from its workspace root with `workspace = true` needs that root in the upload: set "
    "--directory to the root's folder, or write the values in the crate's Cargo.toml in place of `workspace = true`."
)


def test_the_error_says_what_to_do_for_a_workspace_root_above_a_crate():
    """Uploading the root from the folder the step checks can't help, and a root isn't taken out of a workspace."""
    assert cargo.error([ROOT]).splitlines()[1:] == [
        "  a workspace root above the folder the step uploads, which Cargo.toml asks for in package.version.workspace",
        ROOT_ADVICE,
    ]


def test_the_error_says_what_to_do_for_a_path_into_vendored_sources():
    """Uploading it can't help, as the server sets it aside and refuses a path into it."""
    missing = [MissingPath("vendor/foo, in vendored sources", "Cargo.toml", "dependencies.foo", vendored=True)]

    assert cargo.error(missing).splitlines()[1:] == [
        "  vendor/foo, in vendored sources, which Cargo.toml asks for in dependencies.foo",
        "Aristotle prepares none of the upload's Rust workspaces when a Cargo.toml in it asks for a path into the "
        "vendored sources a .cargo/config.toml names, so Rust code that depends on a crate Aristotle would fetch "
        "couldn't build: move that crate out of them, or take out the key that asks for it.",
    ]


SET_ASIDE_ADVICE = (
    "Aristotle sets aside the vendored sources a .cargo/config.toml names before it runs Cargo, so Cargo can't find a "
    "crate there: move that crate out of them, or take out the key that asks for it."
)


def test_the_error_says_what_to_do_for_a_path_into_vendored_sources_the_server_sets_aside():
    """Uploading it can't help, as the server deletes them before Cargo runs, though it refuses nothing over it."""
    missing = [MissingPath("vendor/foo, in vendored sources", "Cargo.toml", "workspace.members", set_aside=True)]

    assert cargo.error(missing).splitlines()[1:] == [
        "  vendor/foo, in vendored sources, which Cargo.toml asks for in workspace.members",
        SET_ASIDE_ADVICE,
    ]


def test_the_warning_says_what_to_do_for_a_path_into_vendored_sources_set_aside_deeper_in_the_upload():
    missing = [
        MissingPath("tools/vendor/y, in vendored sources", "tools/Cargo.toml", "workspace.members", set_aside=True)
    ]

    assert cargo.warning(missing).splitlines()[2:] == [
        "The run goes ahead, as Aristotle prepares each Rust workspace on its own.",
        SET_ASIDE_ADVICE,
    ]


def test_the_warning_says_what_to_do_for_a_workspace_root_above_a_crate_deeper_in_the_upload():
    missing = [MissingPath("a workspace root above tools/gen", "tools/gen/Cargo.toml", "lints.workspace", root=True)]

    assert cargo.warning(missing).splitlines()[2:] == [
        "The run goes ahead, as Aristotle prepares each Rust workspace on its own.",
        ROOT_ADVICE,
    ]


def test_the_error_names_a_hundred_missing_paths_then_counts_the_rest():
    missing = [MissingPath(f"crates/c{i}", "Cargo.toml", "workspace.members") for i in range(1_234)]

    lines = cargo.error(missing).splitlines()

    assert lines[0] == (
        "The upload lacks paths that its Cargo.toml files ask for, so Cargo couldn't build the Rust code that needs "
        "them, and a run would get no verdict on that code:"
    )
    assert lines[1:3] == [
        "  crates/c0, which Cargo.toml asks for in workspace.members",
        "  crates/c1, which Cargo.toml asks for in workspace.members",
    ]
    assert lines[100] == "  crates/c99, which Cargo.toml asks for in workspace.members"
    assert lines[101:] == [
        "  ... and 1,134 more",
        "Upload each one, or take it out of the workspace. The step uploads the files git tracks in the folder it "
        "checks, less those a .gitignore rule matches.",
    ]
