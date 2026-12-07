"""Pair Windows compiler overrides with a compiler version.

Since conda-forge/conda-forge-pinning-feedstock#9243 the Windows compiler is
``vs`` with ``c_compiler_version``/``cxx_compiler_version: 2022``. A recipe that
overrides only the compiler name now inherits that version, producing specs
that cannot be solved, e.g. ``clang-cl_win-64 2022.*`` or ``vs2019_win-64 2022``.
See conda-forge/conda-smithy#2778.

This rewrites ``recipe/conda_build_config.yaml``:

- ``vs2022`` is removed, as it is the global default;
- ``vs2017``/``vs2019`` become ``vs`` with the year as the compiler version;
- ``clang-cl`` gets the clang version from the global pinning.

Anything it cannot handle safely is left alone.
"""

import os
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from conda_forge_tick.migrators.core import MiniMigrator, skip_migrator_due_to_schema

if TYPE_CHECKING:
    from ..migrators_types import AttrsTypedDict

COMPILER_KEYS = ("c_compiler", "cxx_compiler")

# (platform, arch) pairs used to decide whether a selector is Windows-only
_WIN_PLATFORMS = (("win", "64"), ("win", "arm64"))
_OTHER_PLATFORMS = (
    ("linux", "64"),
    ("linux", "aarch64"),
    ("linux", "ppc64le"),
    ("osx", "64"),
    ("osx", "arm64"),
)

_KEY_RE = re.compile(r"^(?P<key>[A-Za-z_]\w*):\s*(?:#\s*\[(?P<sel>.*)\])?\s*(?:#.*)?$")
_ITEM_RE = re.compile(
    r"^(?P<indent>\s*-\s*)(?P<quote>[\"']?)(?P<value>[^\s\"'#]+)(?P=quote)"
    r"(?P<pad>\s*)(?P<comment>#\s*\[(?P<sel>.*)\].*)?$"
)
_VS_YEAR_RE = re.compile(r"^vs(?P<year>20\d\d)$")
_DEFAULT_VS_YEAR = "2022"


@lru_cache(maxsize=None)
def _namespace(platform: str, arch: str) -> dict[str, Any]:
    from conda_build.config import Config
    from conda_build.metadata import get_selectors

    return get_selectors(Config(host_platform=platform, host_arch=arch))


def _selected(selector: str, platform: str, arch: str) -> bool:
    from conda_build.metadata import eval_selector

    try:
        # like conda-build, unknown names (e.g. other variant keys) count as False
        return bool(
            eval_selector(selector, _namespace(platform, arch), variants_in_place=False)
        )
    except Exception:
        return False


def _is_win_only(selector: str | None) -> bool:
    if not selector:
        return False
    return any(_selected(selector, *p) for p in _WIN_PLATFORMS) and not any(
        _selected(selector, *p) for p in _OTHER_PLATFORMS
    )


def _applies_to_win(selector: str | None) -> bool:
    return not selector or any(_selected(selector, *p) for p in _WIN_PLATFORMS)


@lru_cache(maxsize=1)
def _global_clang_versions() -> dict[str, str]:
    """Clang versions from the global pinning installed with the bot."""
    from conda_build.config import Config
    from conda_build.variants import parse_config_file

    path = os.path.join(os.environ.get("CONDA_PREFIX", ""), "conda_build_config.yaml")
    if not os.path.exists(path):
        return {}
    pinning = parse_config_file(path, Config(host_platform="win", host_arch="64"))
    versions = {}
    for key, clang_key in [("c_compiler", "clang"), ("cxx_compiler", "clangxx")]:
        value = pinning.get(f"{clang_key}_compiler_version")
        if value:
            versions[key] = str(value[0])
    return versions


def _split_blocks(lines: list[str]) -> list[tuple[str, str | None, int, int]]:
    """Top-level keys as (key, selector, start, end) with ``lines[start]`` the
    key line and ``lines[start + 1:end]`` its items, comments and blank lines.
    """
    blocks = []
    starts = []
    for i, line in enumerate(lines):
        m = _KEY_RE.match(line)
        if m:
            starts.append((i, m.group("key"), m.group("sel")))
        elif line.strip() and not line.startswith((" ", "\t", "-", "#")):
            # some other top-level content (e.g. `key: value`) ends a block
            starts.append((i, None, None))
    for n, (start, key, sel) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        if key is not None:
            blocks.append((key, sel, start, end))
    return blocks


def _comment_column(line: str) -> int | None:
    pos = line.find("#")
    return pos if pos > 0 else None


def _with_comment(text: str, selector: str, column: int | None) -> str:
    pad = max((column or 0) - len(text), 1 if column else 2)
    return f"{text}{' ' * pad}# [{selector}]\n"


def _migrate_cbc(text: str, clang_versions: dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    missing_final_newline = bool(lines) and not lines[-1].endswith("\n")
    if missing_final_newline:
        lines[-1] += "\n"
    blocks = _split_blocks(lines)
    keys = [b[0] for b in blocks]

    if "zip_keys" in keys and any(
        "compiler" in line
        for key, _, start, end in blocks
        if key == "zip_keys"
        for line in lines[start:end]
    ):
        # changing the number of compiler versions could break the zip
        return text

    deletions: set[int] = set()
    insertions: dict[int, list[str]] = {}

    for key in COMPILER_KEYS:
        version_key = f"{key}_version"
        version_blocks = [b for b in blocks if b[0] == version_key]

        # skip if a version is already set for Windows
        if any(
            _applies_to_win(sel) and _applies_to_win(m.group("sel"))
            for _, sel, start, end in version_blocks
            for line in lines[start + 1 : end]
            if (m := _ITEM_RE.match(line))
        ):
            continue

        # existing version block that is not excluded on Windows, if any;
        # otherwise a new one is added next to the compiler block (duplicate
        # keys are fine as long as their selectors are exclusive)
        target = next((b for b in version_blocks if _applies_to_win(b[1])), None)

        new_versions: list[tuple[str, str, int | None]] = []
        for bkey, bsel, start, end in blocks:
            if bkey != key:
                continue
            item_lines = [i for i in range(start + 1, end) if _ITEM_RE.match(lines[i])]
            removed = []
            for i in item_lines:
                m = _ITEM_RE.match(lines[i])
                assert m is not None
                selector = m.group("sel") or bsel
                if not _is_win_only(selector):
                    continue
                assert selector is not None
                value = m.group("value")
                column = _comment_column(lines[i])
                vs = _VS_YEAR_RE.match(value)
                if vs and vs.group("year") == _DEFAULT_VS_YEAR:
                    removed.append(i)
                elif vs:
                    q = m.group("quote")
                    lines[i] = lines[i].replace(f"{q}{value}{q}", f"{q}vs{q}", 1)
                    if m.group("comment"):
                        # keep the selector comments aligned
                        lines[i] = lines[i].replace(
                            f"{q}vs{q}{m.group('pad')}",
                            f"{q}vs{q}{m.group('pad')}{' ' * (len(value) - 2)}",
                            1,
                        )
                    new_versions.append((vs.group("year"), selector, column))
                elif value == "clang-cl" and key in clang_versions:
                    new_versions.append((clang_versions[key], selector, column))

            if removed:
                deletions.update(removed)
                if len(removed) == len(item_lines):
                    # nothing left for any platform; drop the whole block
                    deletions.update(range(start, end))
                    # but keep trailing blank lines and comments
                    for i in range(end - 1, start, -1):
                        if _ITEM_RE.match(lines[i]):
                            break
                        deletions.discard(i)

            if new_versions and target is None:
                # add a new version block right after the compiler block
                last_item = item_lines[-1] if item_lines else start
                selectors = {sel for _, sel, _ in new_versions}
                key_sel = selectors.pop() if len(selectors) == 1 else None
                key_col = _comment_column(lines[start])
                new = [
                    _with_comment(f"{version_key}:", key_sel, key_col)
                    if key_sel
                    else f"{version_key}:\n"
                ]
                indent = _ITEM_RE.match(lines[last_item])
                prefix = indent.group("indent") if indent else "  - "
                new += [
                    _with_comment(f"{prefix}{ver}", sel, col)
                    for ver, sel, col in new_versions
                ]
                insertions.setdefault(last_item, []).extend(new)
                new_versions = []

        if new_versions:
            assert target is not None
            _, _, start, end = target
            item_lines = [i for i in range(start + 1, end) if _ITEM_RE.match(lines[i])]
            last_item = item_lines[-1] if item_lines else start
            m = _ITEM_RE.match(lines[last_item])
            prefix = m.group("indent") if m else "  - "
            insertions.setdefault(last_item, []).extend(
                _with_comment(f"{prefix}{ver}", sel, col)
                for ver, sel, col in new_versions
            )

    out = []
    for i, line in enumerate(lines):
        if i not in deletions:
            out.append(line)
        out.extend(insertions.get(i, []))
    result = "".join(out)
    if missing_final_newline and result.endswith("\n"):
        result = result[:-1]
    return result


class WinCompilerVersionMigrator(MiniMigrator):
    allowed_schema_versions = {0, 1}

    def filter(self, attrs: "AttrsTypedDict", not_bad_str_start: str = "") -> bool:
        return skip_migrator_due_to_schema(attrs, self.allowed_schema_versions)

    def migrate(self, recipe_dir: str, attrs: "AttrsTypedDict", **kwargs: Any) -> None:
        fname = os.path.join(recipe_dir, "conda_build_config.yaml")
        if not os.path.exists(fname):
            return
        with open(fname) as fp:
            text = fp.read()
        new_text = _migrate_cbc(text, _global_clang_versions())
        if new_text != text:
            with open(fname, "w") as fp:
                fp.write(new_text)
