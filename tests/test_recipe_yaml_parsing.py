import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import networkx as nx
import pytest

from conda_forge_tick.feedstock_parser import (
    populate_feedstock_attributes,
)
from conda_forge_tick.make_migrators import _extract_most_stringent_pin_from_recipe
from conda_forge_tick.migrators.migration_yaml import all_noarch
from conda_forge_tick.utils import (
    _parse_recipe_yaml_requirements,
    _parse_recipes,
    _process_recipe_for_pinning,
    _render_recipe_yaml,
    parse_meta_yaml,
    parse_munged_run_export,
    parse_recipe_yaml,
)

TEST_RECIPE_YAML_PATH = Path(__file__).parent / "test_recipe_yaml"
TEST_META_YAML_PATH = Path(__file__).parent / "test_yaml"


def test_render_recipe_yaml():
    text = TEST_RECIPE_YAML_PATH.joinpath("ipywidgets.yaml").read_text()
    data = _render_recipe_yaml(text)
    package_data = data[0]["package"]

    assert package_data["name"] == "ipywidgets"
    assert package_data["version"] == "8.1.2"


def test_parse_validated_recipes():
    text = TEST_RECIPE_YAML_PATH.joinpath("mplb.yaml").read_text()
    recipe_yaml_dict = parse_recipe_yaml(text)

    text = TEST_META_YAML_PATH.joinpath("mplb.yaml").read_text()
    meta_yaml_dict = parse_meta_yaml(text)

    for key in ["about", "build", "package", "requirements", "source", "extra"]:
        assert recipe_yaml_dict[key] == meta_yaml_dict[key]


def test_parse_recipe_yaml_keeps_python_version_independent():
    """``build.python.version_independent`` marks an abi3 build.

    ``all_noarch(only_python=True)`` reads it to decide that a feedstock does not
    need rebuilding for every python version, which keeps it out of the python
    migrations. Dropping the key at parse time made that check unreachable.
    """
    text = TEST_RECIPE_YAML_PATH.joinpath("abi3_pkg.yaml").read_text()
    recipe_yaml_dict = parse_recipe_yaml(text)

    assert recipe_yaml_dict["build"]["python"]["version_independent"] is True
    assert all_noarch({"meta_yaml": recipe_yaml_dict}, only_python=True)


def test_parse_recipe_yaml_keeps_per_output_build_section():
    """Each output's `build` section must survive parsing.

    It used to be replaced by the output's run exports, so `noarch` and
    `build.python` were unreachable for multi-output v1 recipes and
    `_extract_requirements` could not find run exports under `build` either.
    """
    text = TEST_RECIPE_YAML_PATH.joinpath("multi_output_build.yaml").read_text()
    recipe_yaml_dict = parse_recipe_yaml(text)

    builds = {output["name"]: output["build"] for output in recipe_yaml_dict["outputs"]}

    assert builds["multi_output_build"]["noarch"] == "python"
    assert builds["libmulti"]["run_exports"] == {"weak": ["libmulti"]}

    # _remove_none_values does not recurse into lists, so unset keys must be
    # omitted rather than stored as None; `"noarch" in build` is a consumer.
    assert all(
        value is not None for build in builds.values() for value in build.values()
    )

    # the only python-dependent output is noarch, so the feedstock does not
    # need rebuilding for each python version
    assert all_noarch({"meta_yaml": recipe_yaml_dict}, only_python=True)


@pytest.mark.parametrize(
    "is_abi3_per_variant,version_independent",
    [
        (["true", "true"], True),
        (["true", "false"], False),
        (["false", "false"], False),
    ],
)
def test_populate_feedstock_attributes_version_independent_needs_every_variant(
    is_abi3_per_variant, version_independent
):
    """A recipe is only version independent if every variant is.

    abi3 recipes commonly build one wheel covering python >=3.12 and version
    specific ones for the rest, e.g. an older python or a free threaded build.
    Reporting the feedstock as version independent overall would take it out of
    the python migrations it still needs.
    """
    recipe_yaml = TEST_RECIPE_YAML_PATH / "conditional_abi3_pkg.yaml"

    with TemporaryDirectory() as tmpdir:
        os.makedirs(Path(tmpdir) / "recipe", exist_ok=True)
        os.makedirs(Path(tmpdir) / ".ci_support", exist_ok=True)
        shutil.copy2(recipe_yaml, Path(tmpdir) / "recipe" / "recipe.yaml")
        for i, is_abi3 in enumerate(is_abi3_per_variant):
            (Path(tmpdir) / ".ci_support" / f"linux_64_v{i}.yaml").write_text(
                f"target_platform:\n - 'linux-64'\nis_abi3:\n - {is_abi3}\n"
            )
        node_attrs = populate_feedstock_attributes(
            "conditional_abi3_pkg",
            {},
            recipe_yaml=recipe_yaml.read_text(),
            feedstock_dir=tmpdir,
        )

    build_python = (node_attrs["meta_yaml"].get("build") or {}).get("python") or {}
    assert build_python.get("version_independent", False) is version_independent
    assert all_noarch(node_attrs, only_python=True) is version_independent


@pytest.mark.parametrize("recipe_format", ["meta_yaml", "recipe_yaml"])
@pytest.mark.parametrize(
    "use_noarch_per_variant,is_noarch",
    [
        (["True"], True),
        (["True", "False"], False),
        (["False", "True"], False),
        (["False", "False"], False),
    ],
)
def test_populate_feedstock_attributes_noarch_needs_every_variant(
    use_noarch_per_variant, is_noarch, recipe_format
):
    """A recipe is only noarch if every variant is.

    Recipes like cython build `noarch: python  # [use_noarch]` for one variant
    and compiled packages for the rest. Reporting the feedstock as noarch overall
    would take it out of the python migrations it still needs.
    """
    if recipe_format == "meta_yaml":
        recipe = TEST_META_YAML_PATH / "conditional_noarch_pkg.yaml"
        recipe_name = "meta.yaml"
    else:
        recipe = TEST_RECIPE_YAML_PATH / "conditional_noarch_pkg.yaml"
        recipe_name = "recipe.yaml"

    with TemporaryDirectory() as tmpdir:
        os.makedirs(Path(tmpdir) / "recipe", exist_ok=True)
        os.makedirs(Path(tmpdir) / ".ci_support", exist_ok=True)
        shutil.copy2(recipe, Path(tmpdir) / "recipe" / recipe_name)
        for i, use_noarch in enumerate(use_noarch_per_variant):
            (Path(tmpdir) / ".ci_support" / f"linux_64_v{i}.yaml").write_text(
                "target_platform:\n - 'linux-64'\n"
                f"use_noarch:\n - {use_noarch}\n"
                "python_min:\n - '3.10'\n"
            )
        node_attrs = populate_feedstock_attributes(
            "conditional_noarch_pkg",
            {},
            feedstock_dir=tmpdir,
            **{recipe_format: recipe.read_text()},
        )

    assert ("noarch" in node_attrs["meta_yaml"]["build"]) is is_noarch
    assert all_noarch(node_attrs, only_python=True) is is_noarch


def test_process_recipe_for_pinning():
    input_recipes = [
        {
            "some_key": {
                "pin_subpackage": {"name": "example_package", "upper_bound": "x.x"}
            }
        },
        {
            "another_key": [
                {
                    "pin_compatible": {
                        "name": "another_package",
                        "lower_bound": "x.x.x.x",
                    }
                }
            ]
        },
    ]
    expected_result = [
        {
            "some_key": {
                "pin_subpackage": {
                    "name": "__quote_plus__%7B%27package_name%27%3A+%27example_package%27%2C+%27upper_bound%27%3A+%27x.x%27%7D__quote_plus__"
                },
            }
        },
        {
            "another_key": [
                {
                    "pin_compatible": {
                        "name": "__quote_plus__%7B%27package_name%27%3A+%27another_package%27%2C+%27lower_bound%27%3A+%27x.x.x.x%27%7D__quote_plus__"
                    },
                }
            ]
        },
    ]

    assert _process_recipe_for_pinning(input_recipes) == expected_result


def test_parse_recipe_yaml_requirements_pin_subpackage():
    requirements = {
        "run_exports": {
            "weak": [
                {
                    "pin_subpackage": {
                        "name": "slepc",
                        "lower_bound": "x.x.x.x.x.x",
                        "upper_bound": "x.x",
                    }
                }
            ]
        }
    }

    _parse_recipe_yaml_requirements(requirements)
    assert requirements["run_exports"]["weak"] == ["slepc"]


def test_parse_recipe_yaml_requirements_pin_compatible():
    requirements = {
        "run_exports": {
            "strong": [
                {
                    "pin_compatible": {
                        "name": "slepc",
                        "lower_bound": "x.x.x.x.x.x",
                        "upper_bound": "x.x",
                    }
                }
            ]
        }
    }

    _parse_recipe_yaml_requirements(requirements)
    assert requirements["run_exports"]["strong"] == ["slepc"]


def test_parse_recipe_yaml_requirements_str():
    requirements = {"run_exports": {"weak": ["slepc"]}}

    _parse_recipe_yaml_requirements(requirements)
    assert requirements["run_exports"]["weak"] == ["slepc"]


def test_parse_munged_run_export_slepc():
    recipe = TEST_RECIPE_YAML_PATH.joinpath("slepc.yaml").read_text()
    recipe_yaml = parse_recipe_yaml(
        recipe,
        for_pinning=True,
    )
    assert recipe_yaml["build"]["run_exports"]["weak"] == [
        "__quote_plus__%7B%27package_name%27%3A+%27slepc%27%2C+%27lower_bound%27%3A+%27x.x.x.x.x.x%27%2C+%27upper_bound%27%3A+%27x.x%27%7D__quote_plus__"
    ]

    assert parse_munged_run_export(recipe_yaml["build"]["run_exports"]["weak"][0]) == {
        "package_name": "slepc",
        "lower_bound": "x.x.x.x.x.x",
        "upper_bound": "x.x",
    }


def test_parse_munged_run_export_slepc_weak_strong():
    recipe = TEST_RECIPE_YAML_PATH.joinpath("slepc_weak_strong.yaml").read_text()
    recipe_yaml = parse_recipe_yaml(
        recipe,
        for_pinning=True,
    )
    assert recipe_yaml["build"]["run_exports"]["weak"] == [
        "__quote_plus__%7B%27package_name%27%3A+%27slepc%27%2C+%27lower_bound%27%3A+%27x.x.x.x.x.x%27%2C+%27upper_bound%27%3A+%27x.x%27%7D__quote_plus__"
    ]

    assert recipe_yaml["build"]["run_exports"]["strong"] == [
        "__quote_plus__%7B%27package_name%27%3A+%27slepc%27%2C+%27lower_bound%27%3A+%27x.x.x.x.x.x%27%2C+%27upper_bound%27%3A+%27x%27%7D__quote_plus__"
    ]

    assert parse_munged_run_export(recipe_yaml["build"]["run_exports"]["weak"][0]) == {
        "package_name": "slepc",
        "lower_bound": "x.x.x.x.x.x",
        "upper_bound": "x.x",
    }

    assert parse_munged_run_export(
        recipe_yaml["build"]["run_exports"]["strong"][0]
    ) == {
        "package_name": "slepc",
        "lower_bound": "x.x.x.x.x.x",
        "upper_bound": "x",
    }


@pytest.mark.parametrize("recipe_name", ["libssh", "torchvision-reduced"])
def test_populate_feedstock_attributes(recipe_name):
    """Test parsing different recipe files."""
    recipe_yaml = TEST_RECIPE_YAML_PATH / f"{recipe_name}.yaml"

    with TemporaryDirectory() as tmpdir:
        os.makedirs(Path(tmpdir) / "recipe", exist_ok=True)
        os.makedirs(Path(tmpdir) / ".ci_support", exist_ok=True)
        shutil.copy2(
            TEST_RECIPE_YAML_PATH / f"{recipe_name}.yaml",
            Path(tmpdir) / "recipe" / "recipe.yaml",
        )
        (Path(tmpdir) / ".ci_support" / "linux_64_.yaml").write_text(
            "target_platform:\n - 'linux-64'\ncuda_compiler_version:\n  - 'None'\n"
        )
        existing_attrs = {}
        node_attrs = populate_feedstock_attributes(
            recipe_name,
            existing_attrs,
            recipe_yaml=recipe_yaml.read_text(),
            feedstock_dir=tmpdir,
        )

    assert node_attrs["feedstock_name"] == recipe_name
    for key, value in node_attrs["total_requirements"].items():
        assert isinstance(value, set)
        for el in value:
            assert isinstance(el, str)


def test_populate_feedstock_attributes_staging_outputs():
    """Build/host deps declared in a staging output must appear in the
    parsed feedstock attributes, otherwise pinning migrations won't
    know that this feedstock needs to be rebuilt.
    """
    recipe_text = """\
outputs:
  - staging:
      name: shared-build
    source:
      url: https://example.com/foo-1.0.tar.gz
      sha256: "0000000000000000000000000000000000000000000000000000000000000000"
    requirements:
      build:
        - cxx_compiler_stub
      host:
        - cudnn 9.*
        - python
  - package:
      name: foo
      version: "1.0"
    inherit: shared-build
    requirements:
      host:
        - numpy
      run:
        - python
        - numpy
about:
  license: MIT
  summary: test
"""

    with TemporaryDirectory() as tmpdir:
        os.makedirs(Path(tmpdir) / "recipe", exist_ok=True)
        os.makedirs(Path(tmpdir) / ".ci_support", exist_ok=True)
        (Path(tmpdir) / "recipe" / "recipe.yaml").write_text(recipe_text)
        (Path(tmpdir) / ".ci_support" / "linux_64_.yaml").write_text("""\
target_platform:
  - linux-64
""")
        node_attrs = populate_feedstock_attributes(
            "foo",
            {},
            recipe_yaml=recipe_text,
            feedstock_dir=tmpdir,
        )

    build_reqs = node_attrs["total_requirements"]["build"]
    assert "cxx_compiler_stub" in build_reqs

    host_reqs = node_attrs["total_requirements"]["host"]
    # from staging
    assert "cudnn 9.*" in host_reqs
    assert "python" in host_reqs
    # from the package output itself
    assert "numpy" in host_reqs

    run_reqs = node_attrs["total_requirements"]["run"]
    assert "python" in run_reqs
    assert "numpy" in run_reqs


def test_parse_recipe_yaml_for_pinning_multi_output_run_exports():
    """Run exports on non-first outputs must be unwrapped when for_pinning=True."""
    recipe_text = """\
schema_version: 1

context:
  name: my-pkg-split
  version: "1.2.3"

recipe:
  name: ${{ name }}
  version: ${{ version }}

outputs:
  - package:
      name: my-pkg-split
    requirements:
      run:
        - ${{ pin_subpackage('libmy-pkg', exact=True) }}
  - package:
      name: libmy-pkg
    requirements:
      run_exports:
        weak:
          - ${{ pin_subpackage('libmy-pkg', upper_bound='x.x') }}
          - ${{ pin_compatible('dep', lower_bound='x.x', upper_bound='x') }}
          - other
  - package:
      name: libmy-pkg-strong
    requirements:
      run_exports:
        strong:
          - ${{ pin_subpackage('libmy-pkg-strong', lower_bound='x.x', upper_bound='x') }}

about:
  license: MIT
  summary: Multi-output test recipe
"""
    parsed_pinning = parse_recipe_yaml(recipe_text, for_pinning=True)
    outputs_by_name = {out["name"]: out for out in parsed_pinning["outputs"]}

    weak_exports = outputs_by_name["libmy-pkg"]["build"]["run_exports"]["weak"]
    assert all(isinstance(entry, str) for entry in weak_exports)
    assert [parse_munged_run_export(entry) for entry in weak_exports] == [
        {
            "package_name": "libmy-pkg",
            "lower_bound": "x.x.x.x.x.x",
            "upper_bound": "x.x",
        },
        {
            "package_name": "dep",
            "lower_bound": "x.x",
            "upper_bound": "x",
        },
        "other",
    ]

    strong_exports = outputs_by_name["libmy-pkg-strong"]["build"]["run_exports"][
        "strong"
    ]
    assert all(isinstance(entry, str) for entry in strong_exports)
    assert [parse_munged_run_export(entry) for entry in strong_exports] == [
        {
            "package_name": "libmy-pkg-strong",
            "lower_bound": "x.x",
            "upper_bound": "x",
        }
    ]

    parsed_regular = parse_recipe_yaml(recipe_text, for_pinning=False)
    regular_by_name = {out["name"]: out for out in parsed_regular["outputs"]}
    assert regular_by_name["libmy-pkg"]["build"]["run_exports"]["weak"] == [
        "libmy-pkg",
        "dep",
        "other",
    ]
    assert regular_by_name["libmy-pkg-strong"]["build"]["run_exports"]["strong"] == [
        "libmy-pkg-strong"
    ]


def test_extract_most_stringent_pin_multi_output_v1_recipe():
    """Pin migrator must extract pin specs from run_exports on non-first v1 outputs."""
    recipe_text = """\
schema_version: 1

context:
  name: my-pkg-split
  version: "1.2.3"

recipe:
  name: ${{ name }}
  version: ${{ version }}

outputs:
  - package:
      name: my-pkg-split
    requirements:
      run:
        - ${{ pin_subpackage('libmy-pkg', exact=True) }}
  - package:
      name: libmy-pkg
    requirements:
      run_exports:
        - ${{ pin_subpackage('libmy-pkg', upper_bound='x.x') }}
  - package:
      name: libmy-pkg-strong
    requirements:
      run_exports:
        strong:
          - ${{ pin_subpackage('libmy-pkg-strong', lower_bound='x.x', upper_bound='x') }}

about:
  license: MIT
  summary: Multi-output test recipe
"""
    gx = nx.DiGraph()
    gx.graph["outputs_lut"] = {
        "my-pkg-split": {"my-pkg-split"},
        "libmy-pkg": {"my-pkg-split"},
        "libmy-pkg-strong": {"my-pkg-split"},
    }
    feedstock_attrs = {
        "meta_yaml": {"schema_version": 1},
        "raw_meta_yaml": recipe_text,
    }

    pin_spec_weak, _ = _extract_most_stringent_pin_from_recipe(
        "my-pkg-split", "libmy-pkg", feedstock_attrs, gx
    )
    assert pin_spec_weak == "x.x"

    pin_spec_strong, _ = _extract_most_stringent_pin_from_recipe(
        "my-pkg-split", "libmy-pkg-strong", feedstock_attrs, gx
    )
    assert pin_spec_strong == "x"


def test_parse_recipes_handles_none_requirements_and_non_first_run_exports():
    """_parse_recipes should tolerate None requirements and parse later outputs."""
    validated_recipes = [
        {
            "package": {"name": "first-pkg", "version": "1.0.0"},
            "about": None,
            "build": None,
            "requirements": None,
        },
        {
            "package": {"name": "second-pkg", "version": "1.0.0"},
            "about": None,
            "build": {},
            "requirements": {
                "run_exports": {
                    "weak": [
                        {
                            "pin_subpackage": {
                                "name": "second-pkg",
                                "upper_bound": "x.x",
                            }
                        }
                    ]
                }
            },
        },
    ]

    parsed = _parse_recipes(validated_recipes)
    outputs_by_name = {out["name"]: out for out in parsed["outputs"]}
    assert outputs_by_name["second-pkg"]["build"]["run_exports"] == {
        "weak": ["second-pkg"]
    }


@pytest.mark.parametrize(
    "requirements",
    [
        None,
        {},
        {"run_exports": None},
    ],
)
def test_parse_recipe_yaml_requirements_empty_or_none(requirements):
    """_parse_recipe_yaml_requirements should ignore empty or None inputs."""
    _parse_recipe_yaml_requirements(requirements)
    if isinstance(requirements, dict) and "run_exports" in requirements:
        assert requirements["run_exports"] is None


def test_parse_recipe_yaml_requirements_list_and_all_run_export_keys():
    """All run_exports dict keys and list-form run_exports should be unwrapped."""
    list_requirements = {
        "run_exports": [
            {"pin_subpackage": {"name": "pkg-a", "upper_bound": "x.x"}},
            {"pin_compatible": {"name": "pkg-b", "lower_bound": "x.x"}},
            "pkg-c",
        ]
    }
    _parse_recipe_yaml_requirements(list_requirements)
    assert list_requirements["run_exports"] == ["pkg-a", "pkg-b", "pkg-c"]

    dict_requirements = {
        "run_exports": {
            "weak": [{"pin_subpackage": {"name": "w", "upper_bound": "x.x"}}],
            "strong": [{"pin_subpackage": {"name": "s", "upper_bound": "x"}}],
            "noarch": [{"pin_subpackage": {"name": "n", "upper_bound": "x.x.x"}}],
            "weak_constraints": [
                {"pin_compatible": {"name": "wc", "lower_bound": "x.x"}}
            ],
            "strong_constraints": [
                {"pin_compatible": {"name": "sc", "lower_bound": "x"}}
            ],
        }
    }
    _parse_recipe_yaml_requirements(dict_requirements)
    assert dict_requirements["run_exports"] == {
        "weak": ["w"],
        "strong": ["s"],
        "noarch": ["n"],
        "weak_constraints": ["wc"],
        "strong_constraints": ["sc"],
    }
