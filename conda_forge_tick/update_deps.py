import collections.abc
import contextlib
import copy
import io
import logging
import os
import pprint
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

import wurlitzer
from conda_forge_feedstock_ops.recipe_parser import CONDA_SELECTOR, CondaMetaYAML

from conda_forge_tick.feedstock_parser import load_feedstock
from conda_forge_tick.utils import (
    get_keys_default,
    get_recipe_schema_version,
    get_yaml_parser,
    normalize_conda_build_spec,
    version_specs_are_equiv,
    yaml_safe_load,
)

logger = logging.getLogger(__name__)

EnvDepComparison = dict[Literal["df_minus_cf", "cf_minus_df"], set[str]]
DepComparison = dict[Literal["host", "run"], EnvDepComparison]


# these are packages on conda-forge that we always ignore
CF_PACKAGES_TO_IGNORE = ["cross-python", "openssl", "python-abi3"]
SECTIONS_TO_PARSE = ["host", "run"]
SECTIONS_TO_UPDATE = ["run"]


@lru_cache(maxsize=1)
def _get_grayskull_pypi_mapping():
    with open(
        os.path.join(os.path.dirname(__file__), "grayskull_pypi_mapping.yaml")
    ) as fp:
        return yaml_safe_load(fp.read())


def _map_pypi_to_conda_forge(reqs: set[str]) -> set[str]:
    new_reqs = set()
    name_map = _get_grayskull_pypi_mapping()
    for req in reqs:
        req_parts = req.split(" ")
        if req_parts[0] in name_map:
            req_parts[0] = name_map[req_parts[0]]["conda_forge"]
        new_req = " ".join(req_parts)
        new_reqs.add(new_req)
    return new_reqs


def get_dep_updates_and_hints(
    update_deps: str | Literal[False],
    recipe_dir: str,
    attrs,
    python_nodes,
    version_key: str,
):
    """Get updated deps and hints.

    Parameters
    ----------
    update_deps : str | Literal[False]
        An update kind. See the code below for what is supported.
    recipe_dir : str
        The directory with the recipe.
    attrs : dict-like
        the bot node attrs for the feedstock.
    python_nodes : set-like
        A set of all bot python nodes.
    version_key : str
        The version key in the node attrs to use for rattler-build.

    Returns
    -------
    dep_comparison : dict of dicts of sets
        A dictionary with the dep updates. See the hint generation code below
        to understand its contents.
    hint : str
        The dependency update hint.

    Raises
    ------
    ValueError
        If the update kind is not supported.
    """
    if update_deps == "disabled":
        return {}, ""

    if update_deps in [
        "hint",
        "update",
        # old values also accepted
        "hint-all",
        "hint-grayskull",
        "update-all",
        "update-grayskull",
    ]:
        dep_comparison, _ = get_rattler_build_comparison(
            attrs,
            version_key=version_key,
        )
        logger.info("rattler-build dep. comp: %s", pprint.pformat(dep_comparison))
        kind = "rattler-build"
        hint = generate_dep_hint(dep_comparison, kind)
        return dep_comparison, hint

    raise ValueError(f"update kind '{update_deps}' not supported.")


def _is_list_like(obj):
    # based on https://stackoverflow.com/a/37842328 w/ help from google's AI
    return isinstance(obj, collections.abc.Sequence) and not isinstance(
        obj, (str, bytes, bytearray, collections.abc.Buffer, memoryview)
    )


def _check_if_package_is_from_pypi_and_munge_name(orig_name, src):
    # check if a package source comes from pypi
    all_urls = set()
    if isinstance(src, dict):
        src = [src]
    for s in src:
        if "url" in s:
            if _is_list_like(s):
                for _s in s:
                    all_urls.add(_s)
            else:
                all_urls.add(s["url"])

    is_pypi = False
    is_github = False
    for url in all_urls:
        if any(
            pypi_slug in url
            for pypi_slug in [
                "/pypi.io/",
                "/pypi.org/",
                "/pypi.python.org/",
                "/files.pythonhosted.org/",
            ]
        ):
            is_pypi = True
            break

    if not is_pypi:
        for url in all_urls:
            if "github.com/" in url:
                is_github = True
                github_url = url
                break

    if is_pypi:
        for url in all_urls:
            match = re.search(r"/packages/source/[a-z0-9]/([^/]+)/", url)
            if match:
                return match.group(1)
        return orig_name
    elif is_github:
        url_parts = github_url.split("/")
        if len(url_parts) < 5:
            logger.warning(
                "github url %s for rattler-build dep update is too short! assuming pypi...",
                github_url,
            )
            return orig_name
        else:
            return url_parts[4]


def make_rattler_build_recipe(attrs, version_key="version"):
    """Make a v1 recipe using rattler-build.

    Parameters
    ----------
    attrs : dict or LazyJson
        The node attrs.
    version_key : str, optional
        The version key to use from the attrs. Default is "version".

    Returns
    -------
    recipe : str
        The generated rattler-build recipe as a string.

    Raises
    ------
    ValueError
        If recipe cannot be generated or the recipe has complex requirements with if...else statements.
    """
    recipe_schema_version = get_recipe_schema_version(attrs)
    if recipe_schema_version == 0:
        src = get_keys_default(attrs, ["meta_yaml", "source"], {}, {})
        recipe_name = get_keys_default(
            attrs, ["meta_yaml", "package", "name"], {}, None
        )
    elif recipe_schema_version == 1:
        src = get_keys_default(attrs, ["meta_yaml", "source"], {}, {})
        recipe_name = get_keys_default(
            attrs, ["meta_yaml", "package", "name"], {}, None
        )
    else:
        raise ValueError(f"Unknown recipe schema version: '{recipe_schema_version}'.")

    if recipe_name is None or len(src) == 0:
        raise ValueError(
            "Cannot generate rattler-build recipe due to missing `recipe.name` or empty `source` section!"
        )

    package_name = _check_if_package_is_from_pypi_and_munge_name(recipe_name, src)
    if version_key not in attrs:
        package_version = attrs.get("version_pr_info", {}).get(version_key)
    else:
        package_version = attrs[version_key]

    logger.info(
        "making rattler-build recipe for package '%s' w/ version '%s'",
        package_name,
        package_version,
    )
    f = io.StringIO()
    with contextlib.redirect_stdout(f), contextlib.redirect_stderr(f):
        with wurlitzer.sys_pipes():
            res = subprocess.run(
                [
                    "rattler-build",
                    "generate-recipe",
                    "pypi",
                    "-u",
                    "--version",
                    package_version,
                    package_name,
                ],
                check=False,
                text=True,
                capture_output=True,
            )
    if res.returncode != 0:
        raise ValueError(
            f"Could not generate rattler-build recipe!\nstdout: {res.stdout}\nstderr: {res.stderr}\nextra io: {f.getvalue()}"
        )

    logger.info("rattler-build recipe:\n%s", res.stdout)

    recipe = res.stdout
    yml = yaml_safe_load(recipe)

    # check for complex requirements
    if "requirements" in yml:
        for environment in ["host", "run"]:
            if environment in yml["requirements"]:
                for requirement in yml["requirements"][environment]:
                    if not isinstance(requirement, str):
                        raise ValueError(
                            f"Requirement in '{environment}' environment is not a string: '{requirement}'"
                        )

    # sometimes rattler-build generates an empty homepage and that is an issue
    if "homepage: ''" in recipe:
        recipe = recipe.replace(
            "homepage: ''", "homepage: 'https://www.conda-forge.org'"
        )

    # we replace the license too since this can come out funny
    for line in recipe.splitlines():
        if "license: " in line:
            recipe = recipe.replace(line.strip(), "license: BSD-3-Clause")
            break

    return recipe


def _reqs_are_equal(r1, r2):
    if r1 == r2:
        return True
    else:
        p1 = r1.split(" ")
        p2 = r2.split(" ")

        if len(p1) == len(p2) and len(p2) == 2:
            return (
                p1[0] == p2[0] or p1[0].replace("-", "_") == p2[0].replace("-", "_")
            ) and version_specs_are_equiv(p1[1], p2[1])
        else:
            return False


def _remove_cf_packages_to_ignore(reqs: set[str]) -> set[str]:
    return {req for req in reqs if req.split(" ")[0] not in CF_PACKAGES_TO_IGNORE}


def get_rattler_build_comparison(attrs, version_key="version"):
    """Get the dependency comparison between the recipe and rattler-build.

    Parameters
    ----------
    attrs : dict or LazyJson
        The bot node attrs.
    version_key : str, optional
        The version key to use from the attrs. Default is "version".

    Returns
    -------
    d : dict
        The dependency comparison with conda-forge.
    """
    rattler_build_recipe = make_rattler_build_recipe(attrs, version_key=version_key)
    new_attrs = load_feedstock(
        attrs.get("feedstock_name"), {}, recipe_yaml=rattler_build_recipe
    )

    # python is difficult so we ignore it
    def _ignore_python(orig_set):
        return {req for req in orig_set if req.split()[0] != "python"}

    d: dict[str, dict[str, set[str]]] = {}
    for section in SECTIONS_TO_PARSE:
        gs_run = _ignore_python(
            {*get_keys_default(new_attrs, ["total_requirements", section], {}, set())},
        )
        cf_minus_df = _ignore_python(
            {*get_keys_default(attrs, ["total_requirements", section], {}, set())},
        )
        cf_minus_df = _remove_cf_packages_to_ignore(cf_minus_df)

        df_minus_cf = set()
        for req in gs_run:
            cf_req = None
            for cf_req_loop in cf_minus_df:
                if _reqs_are_equal(req, cf_req_loop):
                    cf_req = cf_req_loop
            if cf_req is not None:
                cf_minus_df = cf_minus_df - {cf_req}
            else:
                df_minus_cf.add(req)

        d[section] = {}
        d[section]["cf_minus_df"] = _map_pypi_to_conda_forge(
            {normalize_conda_build_spec(req) for req in cf_minus_df}
        )
        d[section]["df_minus_cf"] = _map_pypi_to_conda_forge(
            {normalize_conda_build_spec(req) for req in df_minus_cf}
        )

    return d, rattler_build_recipe


def generate_dep_hint(dep_comparison, kind):
    """Generate a dep hint.

    Parameters
    ----------
    dep_comparison : dict
        The dependency comparison.
    kind : str
        The kind of comparison (e.g., rattler-build, etc.)

    Returns
    -------
    hint : str
        The dependency hint string.
    """
    hint = "\n\nDependency Analysis\n--------------------\n\n"
    hint += (
        "Please note that this analysis is **highly experimental**. "
        "The aim here is to make maintenance easier by inspecting the package's dependencies. "  # noqa: E501
        "Importantly this analysis does not support optional dependencies, "
        "please double check those before making changes. "
        "If you do not want hinting of this kind ever please add "
        "`bot: inspection: disabled` to your `conda-forge.yml`. "
        "If you encounter issues with this feature please ping the bot team `conda-forge/bot`.\n\n"  # noqa: E501
    )

    df_cf = ""
    for sec in SECTIONS_TO_PARSE:
        for k in dep_comparison.get(sec, {}).get("df_minus_cf", set()):
            df_cf += f"- {k}" + "\n"
    cf_df = ""
    for sec in SECTIONS_TO_PARSE:
        for k in dep_comparison.get(sec, {}).get("cf_minus_df", set()):
            cf_df += f"- {k}" + "\n"

    if len(df_cf) > 0 or len(cf_df) > 0:
        hint += (
            f"Analysis by {kind} shows a discrepancy between it and the"
            " the package's stated requirements in the recipe."
        )
        if df_cf:
            hint += (
                f"\n\n### Packages found by {kind} but not in the recipe:\n"  # noqa: E501
                f"{df_cf}"
            )
        if cf_df:
            hint += (
                f"\n\n### Packages found in the recipe but not found by {kind}:\n"  # noqa: E501
                f"{cf_df}"
            )
    else:
        hint += f"Analysis by {kind} shows **no discrepancy** with the stated requirements in the recipe."  # noqa: E501
    return hint


def _ok_for_dep_updates(lines):
    is_multi_output = any(ln.lstrip().startswith("outputs:") for ln in lines)
    return not is_multi_output


def _update_sec_deps(recipe, dep_comparison, sections_to_update):
    updated_deps = False

    rqkeys = list(_gen_key_selector(recipe.meta, "requirements"))
    if len(rqkeys) == 0:
        recipe.meta["requirements"] = {}

    for rqkey in _gen_key_selector(recipe.meta, "requirements"):
        for section in sections_to_update:
            seckeys = list(_gen_key_selector(recipe.meta[rqkey], section))
            if len(seckeys) == 0:
                recipe.meta[rqkey][section] = []

            for seckey in _gen_key_selector(recipe.meta[rqkey], section):
                deps = sorted(
                    list(dep_comparison.get(section, {}).get("df_minus_cf", set())),
                )[::-1]
                for dep in deps:
                    dep_pkg_nm = dep.split(" ", 1)[0]

                    # do not touch python itself - to finicky
                    if dep_pkg_nm == "python":
                        continue

                    # do not replace pin compatible keys
                    if seckey.startswith("run") and any(
                        (
                            "pin_compatible" in rq
                            and ("'%s'" % dep_pkg_nm in rq or '"%s"' % dep_pkg_nm in rq)
                        )
                        for rq in recipe.meta[rqkey][seckey]
                    ):
                        continue

                    # find location of old dep
                    # add if not found, otherwise replace
                    loc = None
                    for i, rq in enumerate(recipe.meta[rqkey][seckey]):
                        pkg_nm = rq.split(" ", 1)[0]
                        if dep_pkg_nm == pkg_nm:
                            loc = i
                            break
                    if loc is None:
                        recipe.meta[rqkey][seckey].insert(0, dep)
                    else:
                        recipe.meta[rqkey][seckey][loc] = dep
                    updated_deps = True

    return updated_deps


def _gen_key_selector(dct, key):
    for k in dct:
        if k == key or (CONDA_SELECTOR in k and k.split(CONDA_SELECTOR)[0] == key):
            yield k


@dataclass
class Patch:
    before: str | None = None
    after: str | None = None


def _env_dep_comparison_to_patches(
    env_dep_comparison: EnvDepComparison,
) -> dict[str, Patch]:
    deps_to_remove = copy.copy(env_dep_comparison["cf_minus_df"])
    deps_to_add = copy.copy(env_dep_comparison["df_minus_cf"])
    patches: dict[str, Patch] = defaultdict(Patch)
    for dep in deps_to_add:
        package = dep.split(" ")[0]
        patches[package] = Patch(after=dep)
    for dep in deps_to_remove:
        package = dep.split(" ")[0]
        patches[package].before = dep
    return patches


def is_expression_requirement(dep: str) -> bool:
    return dep.startswith(r"${{")


def _apply_env_dep_comparison(
    deps: list[str], env_dep_comparison: EnvDepComparison
) -> list[str]:
    """Apply updates to dependency list while maintaining original package order."""
    new_deps = copy.copy(deps)
    patches = _env_dep_comparison_to_patches(env_dep_comparison)
    for package, patch in patches.items():
        # Do not touch Python itself - too finicky.
        if package == "python":
            continue
        # Do not try to replace expressions.
        if patch.before is not None and is_expression_requirement(patch.before):
            continue
        # Add new package.
        if patch.before is None:
            new_deps.append(patch.after)  # type: ignore[arg-type]
        # Remove old package.
        elif patch.after is None:
            if patch.before in new_deps:
                new_deps.remove(patch.before)
        # Update existing package.
        else:
            if patch.before in new_deps:
                new_deps[new_deps.index(patch.before)] = patch.after
            else:
                new_deps.append(patch.after)  # type: ignore[arg-type]
    return new_deps


def _is_multi_output_v1_recipe(recipe: dict) -> bool:
    return "outputs" in recipe


def _is_v1_recipe_okay_for_dep_updates(recipe: dict) -> bool:
    return not _is_multi_output_v1_recipe(recipe=recipe)


def _apply_dep_update_v1(recipe: dict, dep_comparison: DepComparison) -> dict:
    new_recipe = copy.deepcopy(recipe)
    if not _is_v1_recipe_okay_for_dep_updates(recipe):
        return new_recipe

    for section in SECTIONS_TO_UPDATE:
        new_recipe["requirements"][section] = _apply_env_dep_comparison(
            recipe["requirements"][section],
            dep_comparison[section],  # type: ignore[index]
        )

    return new_recipe


def _get_v1_recipe_file_if_exists(recipe_dir: Path) -> Path | None:
    if (recipe_file := Path(recipe_dir).joinpath("recipe.yaml")).is_file():
        return recipe_file
    return None


def apply_dep_update(recipe_dir, dep_comparison):
    """Update a recipe given a dependency comparison.

    Parameters
    ----------
    recipe_dir : str
        The path to the recipe dir.
    dep_comparison : dict
        The dependency comparison.
    """
    yaml = get_yaml_parser()
    if recipe_file := _get_v1_recipe_file_if_exists(recipe_dir):
        recipe = yaml.load(recipe_file.read_text())
        if (new_recipe := _apply_dep_update_v1(recipe, dep_comparison)) != recipe:
            with recipe_file.open("w") as f:
                yaml.dump(new_recipe, f)
        return
    recipe_pth = os.path.join(recipe_dir, "meta.yaml")
    with open(recipe_pth) as fp:
        lines = fp.readlines()

    if _ok_for_dep_updates(lines) and any(
        len(dep_comparison.get(s, {}).get("df_minus_cf", set())) > 0
        for s in SECTIONS_TO_UPDATE
    ):
        recipe = CondaMetaYAML("".join(lines))
        updated_deps = _update_sec_deps(
            recipe,
            dep_comparison,
            SECTIONS_TO_UPDATE,
        )
        # updated_deps is True if deps were updated, False otherwise.
        if updated_deps:
            with open(recipe_pth, "w") as fp:
                recipe.dump(fp)
