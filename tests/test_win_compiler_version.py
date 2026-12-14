import pytest

from conda_forge_tick.migrators import WinCompilerVersionMigrator
from conda_forge_tick.migrators.win_compiler_version import _migrate_cbc

PINNING = {"clang_compiler_version": ["22"], "clangxx_compiler_version": ["22"]}


@pytest.fixture(autouse=True)
def global_pinning(monkeypatch):
    monkeypatch.setattr(
        "conda_forge_tick.migrators.win_compiler_version._global_pinning",
        lambda: PINNING,
    )


@pytest.mark.parametrize(
    "before, after",
    [
        pytest.param(
            "cxx_compiler:         # [win]\n  - clang-cl          # [win]\n",
            "cxx_compiler:         # [win]\n"
            "  - clang-cl          # [win]\n"
            "cxx_compiler_version: # [win]\n"
            "  - 22                # [win]\n",
            id="clang-cl",
        ),
        pytest.param(
            "c_compiler:    # [win]\n"
            "  - vs2019     # [win]\n"
            "cxx_compiler:  # [win]\n"
            "  - vs2019     # [win]\n",
            "c_compiler:    # [win]\n"
            "  - vs         # [win]\n"
            "c_compiler_version: # [win]\n"
            "  - 2019       # [win]\n"
            "cxx_compiler:  # [win]\n"
            "  - vs         # [win]\n"
            "cxx_compiler_version: # [win]\n"
            "  - 2019       # [win]\n",
            id="vs2019",
        ),
        pytest.param(
            "c_compiler:                # [win]\n"
            "  - vs2022                 # [win]\n"
            "cxx_compiler:              # [win]\n"
            "  - vs2022                 # [win]\n"
            "python_min:\n"
            "  - '3.10'\n",
            "python_min:\n  - '3.10'\n",
            id="vs2022-removed",
        ),
        pytest.param(
            "c_compiler:\n"
            "  - clang       # [unix]\n"
            "  - vs2019      # [win]\n"
            "c_compiler_version:\n"
            "  - 18          # [unix]\n",
            "c_compiler:\n"
            "  - clang       # [unix]\n"
            "  - vs          # [win]\n"
            "c_compiler_version:\n"
            "  - 18          # [unix]\n"
            "  - 2019        # [win]\n",
            id="append-to-existing-version",
        ),
        pytest.param(
            "c_compiler:            # [win]\n"
            "  - vs2019             # [win]\n"
            "c_compiler_version:    # [osx]\n"
            "  - 18                 # [osx]\n",
            "c_compiler:            # [win]\n"
            "  - vs                 # [win]\n"
            "c_compiler_version:    # [win]\n"
            "  - 2019               # [win]\n"
            "c_compiler_version:    # [osx]\n"
            "  - 18                 # [osx]\n",
            id="version-only-for-osx",
        ),
        pytest.param(
            "c_compiler:\n  - gcc   # [linux]\n  - vs2022  # [win]",
            "c_compiler:\n  - gcc   # [linux]",
            id="vs2022-keep-other-platforms-and-missing-newline",
        ),
    ],
)
def test_win_compiler_version_rewrites(before, after):
    assert _migrate_cbc(before) == after


@pytest.mark.parametrize(
    "cbc",
    [
        # version already set for Windows
        "cxx_compiler:  # [win]\n  - clang-cl  # [win]\n"
        "cxx_compiler_version:  # [win]\n  - 19  # [win]\n",
        # plain vs is the global default
        "c_compiler:  # [win]\n  - vs  # [win]\n",
        # other compilers on Windows are not ours to fix
        "c_compiler:  # [win]\n  - gcc  # [win]\n",
        # `arm64` also matches osx-arm64
        "c_compiler:\n  - vs2022  # [arm64]\n",
        # no selector at all
        "c_compiler:\n  - vs2019\n",
        # compiler versions are zipped locally
        "c_compiler:  # [win]\n  - vs2019  # [win]\n"
        "zip_keys:\n  - - c_compiler_version\n    - cuda_compiler_version\n",
        # nothing to do
        "python_min:\n  - '3.10'\n",
    ],
)
def test_win_compiler_version_leaves_alone(cbc):
    assert _migrate_cbc(cbc) == cbc


def test_win_compiler_version_clang_cl_without_pinning(monkeypatch):
    monkeypatch.setattr(
        "conda_forge_tick.migrators.win_compiler_version._global_pinning",
        lambda: {},
    )
    cbc = "cxx_compiler:  # [win]\n  - clang-cl  # [win]\n"
    assert _migrate_cbc(cbc) == cbc


def test_win_compiler_version_migrate(tmp_path):
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    cbc = recipe_dir / "conda_build_config.yaml"
    cbc.write_text("cxx_compiler:  # [win]\n  - clang-cl  # [win]\n")

    WinCompilerVersionMigrator().migrate(str(recipe_dir), {})

    assert cbc.read_text() == (
        "cxx_compiler:  # [win]\n"
        "  - clang-cl  # [win]\n"
        "cxx_compiler_version: # [win]\n"
        "  - 22        # [win]\n"
    )


def test_win_compiler_version_migrate_without_cbc(tmp_path):
    WinCompilerVersionMigrator().migrate(str(tmp_path), {})
    assert not (tmp_path / "conda_build_config.yaml").exists()
