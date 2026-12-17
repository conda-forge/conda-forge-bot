import networkx as nx
import pytest

from conda_forge_tick.migrators.arch import (
    _filter_stubby_and_ignored_nodes,
    _fold_noarch_node,
)


def _rich_feedstock_payload():
    # mirrors conda-forge/conda-forge-bot#6568: rich-feedstock produces two
    # noarch outputs, "rich" and "rich-with-jupyter", but only the latter
    # needs ipywidgets. The combined ("folded") node attrs look like this.
    meta_yaml = {
        "build": {"noarch": "python"},
        "outputs": [
            {"name": "rich", "requirements": {"host": ["python"], "run": ["python"]}},
            {
                "name": "rich-with-jupyter",
                "requirements": {
                    "host": ["python"],
                    "run": ["python", "rich", "ipywidgets"],
                },
            },
        ],
    }
    return {
        "meta_yaml": meta_yaml,
        "outputs_names": {"rich", "rich-with-jupyter"},
        "requirements": {
            "build": set(),
            "host": {"python"},
            "run": {"python", "ipywidgets"},
            "test": set(),
        },
    }


def _build_graph():
    gx = nx.DiGraph()
    gx.add_node("python", payload={"outputs_names": {"python"}, "requirements": {}})
    gx.add_node(
        "ipywidgets", payload={"outputs_names": {"ipywidgets"}, "requirements": {}}
    )
    gx.add_node("rich", payload=_rich_feedstock_payload())
    # only depends on the plain "rich" output
    gx.add_node(
        "anaconda-cli-base",
        payload={
            "outputs_names": {"anaconda-cli-base"},
            "requirements": {"host": set(), "run": {"rich"}},
        },
    )
    # depends on the "rich-with-jupyter" output specifically
    gx.add_node(
        "jupyter-thing",
        payload={
            "outputs_names": {"jupyter-thing"},
            "requirements": {"host": set(), "run": {"rich-with-jupyter"}},
        },
    )

    gx.add_edge("python", "rich")
    gx.add_edge("ipywidgets", "rich")
    gx.add_edge("rich", "anaconda-cli-base")
    gx.add_edge("rich", "jupyter-thing")

    outputs_lut = {
        "rich": {"rich"},
        "rich-with-jupyter": {"rich"},
    }
    return gx, outputs_lut


def test_fold_noarch_node_uses_output_specific_requirements():
    gx, outputs_lut = _build_graph()

    _fold_noarch_node(gx, outputs_lut, "rich")

    assert "rich" not in gx.nodes

    # anaconda-cli-base only ever depended on the "rich" output, which
    # doesn't need ipywidgets, so it must not gain a false edge from it
    assert not gx.has_edge("ipywidgets", "anaconda-cli-base")
    assert gx.has_edge("python", "anaconda-cli-base")

    # jupyter-thing genuinely depends on the "rich-with-jupyter" output,
    # which does need ipywidgets
    assert gx.has_edge("ipywidgets", "jupyter-thing")
    assert gx.has_edge("python", "jupyter-thing")


def test_filter_stubby_and_ignored_nodes_folds_noarch():
    gx, outputs_lut = _build_graph()

    _filter_stubby_and_ignored_nodes(gx, outputs_lut, ignored_packages=set())

    assert "rich" not in gx.nodes
    assert not gx.has_edge("ipywidgets", "anaconda-cli-base")
    assert gx.has_edge("ipywidgets", "jupyter-thing")


def _single_output_payload():
    # mirrors conda-forge/archspec-feedstock: archspec has no explicit
    # `outputs:` section (it's an implicit single output), and is built with
    # poetry (a host-only build backend). Consumers of archspec only need it
    # at run time and must not gain an edge from poetry (or anything poetry
    # itself needs, like rapidfuzz).
    meta_yaml = {
        "package": {"name": "archspec"},
        "build": {"noarch": "python"},
        "requirements": {"host": ["python", "poetry"], "run": ["python"]},
    }
    return {
        "meta_yaml": meta_yaml,
        "outputs_names": {"archspec"},
        "requirements": {
            "build": set(),
            "host": {"python", "poetry"},
            "run": {"python"},
            "test": set(),
        },
    }


def test_fold_noarch_node_single_output_only_forwards_run_deps():
    gx = nx.DiGraph()
    gx.add_node("python", payload={"outputs_names": {"python"}, "requirements": {}})
    gx.add_node("poetry", payload={"outputs_names": {"poetry"}, "requirements": {}})
    gx.add_node("archspec", payload=_single_output_payload())
    gx.add_node(
        "conda",
        payload={
            "outputs_names": {"conda"},
            "requirements": {"host": set(), "run": {"archspec"}},
        },
    )

    gx.add_edge("python", "archspec")
    gx.add_edge("poetry", "archspec")
    gx.add_edge("archspec", "conda")

    outputs_lut = {"archspec": {"archspec"}}

    _fold_noarch_node(gx, outputs_lut, "archspec")

    assert "archspec" not in gx.nodes
    assert gx.has_edge("python", "conda")
    # poetry only builds archspec, conda shouldn't depend on it
    assert not gx.has_edge("poetry", "conda")


def _compiled_payload(build):
    return {
        "meta_yaml": {"build": build},
        "outputs_names": {"hf-xet"},
        "requirements": {"host": {"python"}, "run": {"python"}},
    }


@pytest.mark.parametrize(
    "build, kept",
    [
        # abi3 builds are independent of the python version, but still compiled
        # per platform, so a new architecture needs them
        ({"python": {"version_independent": True}}, True),
        ({"python_version_independent": True}, True),
        ({"noarch": "python"}, False),
    ],
)
def test_filter_stubby_and_ignored_nodes_keeps_abi3(build, kept):
    # hf-xet (abi3) -> huggingface_hub (noarch) -> consumer (compiled)
    gx = nx.DiGraph()
    gx.add_node("python", payload={"meta_yaml": {}, "outputs_names": {"python"}})
    gx.add_node("hf-xet", payload=_compiled_payload(build))
    gx.add_node(
        "huggingface_hub",
        payload={
            "meta_yaml": {
                "package": {"name": "huggingface_hub"},
                "build": {"noarch": "python"},
                "requirements": {"run": ["python", "hf-xet"]},
            },
            "outputs_names": {"huggingface_hub"},
            "requirements": {"run": {"python", "hf-xet"}},
        },
    )
    gx.add_node(
        "consumer",
        payload={
            "meta_yaml": {},
            "outputs_names": {"consumer"},
            "requirements": {"run": {"python", "huggingface_hub"}},
        },
    )
    gx.add_edges_from(
        [
            ("python", "hf-xet"),
            ("python", "huggingface_hub"),
            ("hf-xet", "huggingface_hub"),
            ("python", "consumer"),
            ("huggingface_hub", "consumer"),
        ]
    )
    outputs_lut = {node: {node} for node in gx.nodes}

    _filter_stubby_and_ignored_nodes(gx, outputs_lut, ignored_packages=set())

    assert "huggingface_hub" not in gx
    assert ("hf-xet" in gx) is kept
    assert gx.has_edge("hf-xet", "consumer") is kept
