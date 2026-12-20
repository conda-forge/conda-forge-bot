import os
from pathlib import Path

import networkx as nx
import pytest
from ruamel.yaml import YAML
from test_migrators import run_test_migration

from conda_forge_tick.migrators import CondaForgeYAMLCleanup, Version

TOTAL_GRAPH = nx.DiGraph()
TOTAL_GRAPH.graph["outputs_lut"] = {}
VERSION_CF = Version(
    set(),
    piggy_back_migrations=[CondaForgeYAMLCleanup()],
    total_graph=TOTAL_GRAPH,
)

YAML_PATHS = [
    os.path.join(os.path.dirname(__file__), "test_yaml"),
    os.path.join(os.path.dirname(__file__), "test_v1_yaml"),
]


@pytest.mark.parametrize(
    "cases",
    [
        tuple(),
        ("min_r_ver",),
        ("min_py_ver",),
        ("max_r_ver",),
        ("max_py_ver",),
        ("max_r_ver", "max_py_ver"),
        ("compiler_stack", "max_r_ver"),
        ("compiler_stack"),
    ],
)
@pytest.mark.parametrize("recipe_version", [0, 1])
def test_version_cfyaml_cleanup(cases, recipe_version, tmp_path):
    yaml = YAML()

    with open(
        os.path.join(YAML_PATHS[recipe_version], "version_cfyaml_cleanup_simple.yaml")
    ) as fp:
        in_yaml = fp.read()

    with open(
        os.path.join(
            YAML_PATHS[recipe_version], "version_cfyaml_cleanup_simple_correct.yaml"
        ),
    ) as fp:
        out_yaml = fp.read()

    cf_yml = {}
    for case in cases:
        cf_yml[case] = "10"
    cf_yml["foo"] = "bar"
    if len(cases) > 1:
        cf_yml["bot"] = {"inspection": "update-all"}
    elif len(cases) == 1:
        cf_yml["bot"] = {"inspection": "hint-all"}
    else:
        cf_yml["bot"] = {"inspection": "disabled"}

    cf_yml_pth = tmp_path / "conda-forge.yml"
    with open(cf_yml_pth, "w") as fp:
        yaml.dump(cf_yml, fp)

    run_test_migration(
        m=VERSION_CF,
        inp=in_yaml,
        output=out_yaml,
        kwargs={"new_version": "0.9"},
        prb="Dependencies have been updated if changed",
        mr_out={
            "migrator_name": Version.name,
            "migrator_version": Version.migrator_version,
            "version": "0.9",
        },
        tmp_path=tmp_path,
        recipe_version=recipe_version,
        allowed_text_replacements=[
            {
                "https://pypi.io/packages/source/v/viscm/viscm-{{ version }}.tar.gz": "https://files.pythonhosted.org/packages/b2/5b/fa640264b67062e9e881f42f5c0facf3205cf5378cd6067ef7060d08751a/viscm-{{ version }}.tar.gz",
            },
            {
                "https://pypi.io/packages/source/v/viscm/viscm-${{ version }}.tar.gz": "https://files.pythonhosted.org/packages/b2/5b/fa640264b67062e9e881f42f5c0facf3205cf5378cd6067ef7060d08751a/viscm-${{ version }}.tar.gz",
            },
        ],
    )

    with open(cf_yml_pth) as fp:
        new_cf_yml = yaml.load(fp)

    assert "min_r_ver" not in new_cf_yml
    assert "min_py_ver" not in new_cf_yml
    assert "max_r_ver" not in new_cf_yml
    assert "max_py_ver" not in new_cf_yml
    assert "compiler_stack" not in new_cf_yml
    assert new_cf_yml["foo"] == "bar"
    assert cf_yml["foo"] == "bar"
    if len(cases) > 1:
        assert new_cf_yml["bot"]["inspection"] == "update"
    elif len(cases) == 1:
        assert new_cf_yml["bot"]["inspection"] == "hint"
    else:
        assert new_cf_yml["bot"]["inspection"] == "disabled"


@pytest.mark.parametrize(
    "case", ["azure", "gha", "both_matching", "both_mismatched", "old_new_setting"]
)
@pytest.mark.parametrize("recipe_version", [0, 1])
def test_version_cfyaml_workflow_settings(case: str, recipe_version: int, tmp_path):
    in_yaml = (
        Path(YAML_PATHS[recipe_version]) / "version_cfyaml_cleanup_simple.yaml"
    ).read_text()
    out_yaml = (
        Path(YAML_PATHS[recipe_version]) / "version_cfyaml_cleanup_simple_correct.yaml"
    ).read_text()

    cf_yml_pth = tmp_path / "conda-forge.yml"
    cf_yml_pth.write_text(
        (
            Path(__file__).parent / "test_conda_forge_yml" / f"{case}_before.yaml"
        ).read_text()
    )

    run_test_migration(
        m=VERSION_CF,
        inp=in_yaml,
        output=out_yaml,
        kwargs={"new_version": "0.9"},
        prb="Dependencies have been updated if changed",
        mr_out={
            "migrator_name": Version.name,
            "migrator_version": Version.migrator_version,
            "version": "0.9",
        },
        tmp_path=tmp_path,
        recipe_version=recipe_version,
        allowed_text_replacements=[
            {
                "https://pypi.io/packages/source/v/viscm/viscm-{{ version }}.tar.gz": "https://files.pythonhosted.org/packages/b2/5b/fa640264b67062e9e881f42f5c0facf3205cf5378cd6067ef7060d08751a/viscm-{{ version }}.tar.gz",
            },
            {
                "https://pypi.io/packages/source/v/viscm/viscm-${{ version }}.tar.gz": "https://files.pythonhosted.org/packages/b2/5b/fa640264b67062e9e881f42f5c0facf3205cf5378cd6067ef7060d08751a/viscm-${{ version }}.tar.gz",
            },
        ],
    )

    new_cf_yml = cf_yml_pth.read_text()
    expected_cf_yml = (
        Path(__file__).parent / "test_conda_forge_yml" / f"{case}_after.yaml"
    ).read_text()
    assert new_cf_yml == expected_cf_yml
