import textwrap

import pytest

from conda_forge_tick.migrators import WinCompilerVersionMigrator
from conda_forge_tick.migrators.win_compiler_version import _migrate_win_compilers

PINNING = {"clang_compiler_version": ["22"], "clangxx_compiler_version": ["22"]}


@pytest.fixture(autouse=True)
def global_pinning(monkeypatch):
    monkeypatch.setattr(
        "conda_forge_tick.migrators.win_compiler_version._global_pinning_win_64",
        lambda: PINNING,
    )


@pytest.mark.parametrize(
    "before, after",
    [
        pytest.param(
            """\
            cxx_compiler:         # [win]
              - clang-cl          # [win]
            """,
            """\
            cxx_compiler:         # [win]
              - clang-cl          # [win]
            cxx_compiler_version: # [win]
              - 22                # [win]
            """,
            id="clang-cl",
        ),
        pytest.param(
            """\
            c_compiler:    # [win]
              - vs2019     # [win]
            cxx_compiler:  # [win]
              - vs2019     # [win]
            """,
            """\
            c_compiler:    # [win]
              - vs         # [win]
            c_compiler_version: # [win]
              - 2019       # [win]
            cxx_compiler:  # [win]
              - vs         # [win]
            cxx_compiler_version: # [win]
              - 2019       # [win]
            """,
            id="vs2019",
        ),
        pytest.param(
            """\
            c_compiler:                # [win]
              - vs2022                 # [win]
            cxx_compiler:              # [win]
              - vs2022                 # [win]
            python_min:
              - '3.10'
            """,
            """\
            python_min:
              - '3.10'
            """,
            id="vs2022-removed",
        ),
        pytest.param(
            """\
            c_compiler:
              - clang       # [unix]
              - vs2019      # [win]
            c_compiler_version:
              - 18          # [unix]
            """,
            """\
            c_compiler:
              - clang       # [unix]
              - vs          # [win]
            c_compiler_version:
              - 18          # [unix]
              - 2019        # [win]
            """,
            id="append-to-existing-version",
        ),
        pytest.param(
            """\
            c_compiler:            # [win]
              - vs2019             # [win]
            c_compiler_version:    # [osx]
              - 18                 # [osx]
            """,
            """\
            c_compiler:            # [win]
              - vs                 # [win]
            c_compiler_version:    # [win]
              - 2019               # [win]
            c_compiler_version:    # [osx]
              - 18                 # [osx]
            """,
            id="version-only-for-osx",
        ),
        pytest.param(
            """\
            c_compiler:
              - gcc     # [linux]
              - vs2022  # [win]
            """,
            """\
            c_compiler:
              - gcc     # [linux]
            """,
            id="vs2022-keep-other-platforms",
        ),
        pytest.param(
            """\
            c_compiler:    # [not unix]
              - vs2019     # [not unix]
            """,
            """\
            c_compiler:    # [not unix]
              - vs         # [not unix]
            c_compiler_version: # [not unix]
              - 2019       # [not unix]
            """,
            id="negated-selector",
        ),
        pytest.param(
            """\
            cxx_compiler:  # [win and not arm64]
              - clang-cl   # [win and not arm64]
            """,
            """\
            cxx_compiler:  # [win and not arm64]
              - clang-cl   # [win and not arm64]
            cxx_compiler_version: # [win and not arm64]
              - 22         # [win and not arm64]
            """,
            id="combined-selector",
        ),
    ],
)
def test_win_compiler_version_rewrites(before, after):
    assert _migrate_win_compilers(textwrap.dedent(before)) == textwrap.dedent(after)


def test_win_compiler_version_keeps_missing_final_newline():
    before = "c_compiler:\n  - gcc     # [linux]\n  - vs2022  # [win]"
    assert _migrate_win_compilers(before) == "c_compiler:\n  - gcc     # [linux]"


@pytest.mark.parametrize(
    "cbc",
    [
        pytest.param(
            """\
            cxx_compiler:          # [win]
              - clang-cl           # [win]
            cxx_compiler_version:  # [win]
              - 19                 # [win]
            """,
            id="version-already-set",
        ),
        pytest.param(
            """\
            c_compiler:  # [win]
              - vs       # [win]
            """,
            id="plain-vs-is-the-default",
        ),
        pytest.param(
            """\
            c_compiler:  # [win]
              - gcc      # [win]
            """,
            id="other-compiler",
        ),
        pytest.param(
            """\
            c_compiler:
              - vs2022  # [arm64]
            """,
            id="arm64-also-matches-osx",
        ),
        pytest.param(
            """\
            c_compiler:  # [not linux]
              - vs2019   # [not linux]
            """,
            id="negated-selector-also-matches-osx",
        ),
        pytest.param(
            """\
            c_compiler:
              - vs2022  # [win64 or arm64]
            """,
            id="combined-selector-also-matches-osx",
        ),
        pytest.param(
            """\
            c_compiler:
              - vs2019
            """,
            id="no-selector",
        ),
        pytest.param(
            """\
            c_compiler:  # [win]
              - vs2019   # [win]
            zip_keys:
              - - c_compiler_version
                - cuda_compiler_version
            """,
            id="compiler-in-zip-keys",
        ),
        pytest.param(
            """\
            python_min:
              - '3.10'
            """,
            id="nothing-to-do",
        ),
    ],
)
def test_win_compiler_version_leaves_alone(cbc):
    cbc = textwrap.dedent(cbc)
    assert _migrate_win_compilers(cbc) == cbc


def test_win_compiler_version_clang_cl_without_pinning(monkeypatch):
    monkeypatch.setattr(
        "conda_forge_tick.migrators.win_compiler_version._global_pinning_win_64",
        lambda: {},
    )
    cbc = textwrap.dedent(
        """\
        cxx_compiler:  # [win]
          - clang-cl   # [win]
        """
    )
    assert _migrate_win_compilers(cbc) == cbc


def test_win_compiler_version_migrate(tmp_path):
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    cbc = recipe_dir / "conda_build_config.yaml"
    cbc.write_text(
        textwrap.dedent(
            """\
            cxx_compiler:  # [win]
              - clang-cl   # [win]
            """
        )
    )

    WinCompilerVersionMigrator().migrate(str(recipe_dir), {})

    assert cbc.read_text() == textwrap.dedent(
        """\
        cxx_compiler:  # [win]
          - clang-cl   # [win]
        cxx_compiler_version: # [win]
          - 22         # [win]
        """
    )


def test_win_compiler_version_migrate_without_cbc(tmp_path):
    WinCompilerVersionMigrator().migrate(str(tmp_path), {})
    assert not (tmp_path / "conda_build_config.yaml").exists()
