import re
import typing
from typing import Any

from conda_forge_tick.migrators.core import MiniMigrator, skip_migrator_due_to_schema
from conda_forge_tick.os_utils import pushd

if typing.TYPE_CHECKING:
    from ..migrators_types import AttrsTypedDict

# matches an unquoted `version: {{ version|replace("-", "_") }}` line,
# allowing for whitespace variations, either quote style inside the jinja
# expression, and a trailing comment/selector
_UNQUOTED_VERSION_RE = re.compile(
    r"""^(?P<prefix>\s*version:\s*)"""
    r"""(?P<expr>\{\{\s*version\s*\|\s*replace\(\s*(?P<q1>["'])-(?P=q1)\s*,\s*(?P<q2>["'])_(?P=q2)\s*\)\s*\}\})"""
    r"""(?P<suffix>\s*(?:#.*)?)$"""
)


def _quote_version_line(line: str) -> str:
    m = _UNQUOTED_VERSION_RE.match(line)
    if m is None:
        return line
    return (
        f'{m.group("prefix")}\'{{{{ version|replace("-", "_") }}}}\'{m.group("suffix")}'
    )


class RQuoteVersion(MiniMigrator):
    """Quote ``version: {{ version|replace("-", "_") }}`` in ``r-*`` recipes."""

    post_migration = True
    allowed_schema_versions = {0}

    def filter(self, attrs: "AttrsTypedDict", not_bad_str_start: str = "") -> bool:
        if skip_migrator_due_to_schema(attrs, self.allowed_schema_versions):
            return True
        if not (attrs.get("feedstock_name") or "").startswith("r-"):
            return True
        raw_yaml = attrs.get("raw_meta_yaml", "") or ""
        return not any(
            _UNQUOTED_VERSION_RE.match(line) for line in raw_yaml.splitlines()
        )

    def migrate(self, recipe_dir: str, attrs: "AttrsTypedDict", **kwargs: Any) -> None:
        with pushd(recipe_dir):
            with open("meta.yaml") as fp:
                raw_yaml = fp.read()

            new_yaml = "\n".join(
                _quote_version_line(line) for line in raw_yaml.splitlines()
            )
            if raw_yaml.endswith("\n"):
                new_yaml += "\n"

            if new_yaml != raw_yaml:
                with open("meta.yaml", "w") as fp:
                    fp.write(new_yaml)
