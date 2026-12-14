import networkx as nx

from conda_forge_tick.migrators.arch import (
    LinuxRISCV64,
    _filter_stubby_and_ignored_nodes,
    _prune_incl_ancestors,
    _prune_incl_descendants,
)
from conda_forge_tick.migrators.core import cut_graph_to_target_packages

# mirrors conda-forge/conda-forge-bot#7414: R reaches the riscv64 targets only
# through the noarch jupyter-lsp-r output of jupyter-lsp-feedstock
R_NODES = {"r-base", "r-jsonlite", "r-languageserver"}
TARGETS = {"anaconda-client", "conda-forge-ci-setup", "datasets"}
NOARCH = {
    "jupyter-lsp",
    "jupyterlab",
    "jupyterlab_widgets",
    "ipywidgets",
    "rich",
    "anaconda-cli-base",
    "anaconda-client",
    "datasets",
}
EDGES = [
    ("r-base", "r-jsonlite"),
    ("r-base", "r-languageserver"),
    ("r-jsonlite", "r-languageserver"),
    # another R package that nothing in the targets needs, so that r-base is
    # still needed elsewhere in the graph and survives `prune` itself
    ("r-base", "r-ggplot2"),
    ("r-languageserver", "jupyter-lsp"),
    ("python", "jupyter-lsp"),
    ("jupyter-lsp", "jupyterlab"),
    ("jupyterlab", "jupyterlab_widgets"),
    ("jupyterlab_widgets", "ipywidgets"),
    ("ipywidgets", "rich"),
    ("python", "rich"),
    ("rich", "anaconda-cli-base"),
    ("anaconda-cli-base", "anaconda-client"),
    ("anaconda-client", "conda-forge-ci-setup"),
    ("python", "conda-forge-ci-setup"),
    ("pyarrow", "datasets"),
    ("python", "pyarrow"),
]


def _build_graph():
    gx = nx.DiGraph()
    gx.add_edges_from(EDGES)
    for node in gx.nodes:
        meta_yaml = {"build": {"noarch": "python"}} if node in NOARCH else {}
        gx.nodes[node]["payload"] = {
            "meta_yaml": meta_yaml,
            "outputs_names": {node},
            "requirements": {"host": set(), "run": set(gx.predecessors(node))},
        }
    outputs_lut = {node: {node} for node in gx.nodes}
    return gx, outputs_lut


def _run_pipeline(gx, outputs_lut, prune_incl_ancestors, prune_incl_descendants):
    # same order as _CrossCompileRebuild.__init__
    _prune_incl_ancestors(gx, prune_incl_ancestors)
    _prune_incl_descendants(gx, prune_incl_descendants)
    gx = cut_graph_to_target_packages(gx, TARGETS | {"python"})
    _filter_stubby_and_ignored_nodes(gx, outputs_lut, ignored_packages=set())
    return gx


def test_unpruned_graph_leaks_r():
    gx, outputs_lut = _build_graph()
    gx = _run_pipeline(gx, outputs_lut, set(), set())
    assert R_NODES <= set(gx.nodes)


def test_riscv64_prunes_r_but_keeps_targets():
    assert "r-languageserver" in LinuxRISCV64.nodes_to_prune_incl_ancestors
    assert "r-base" not in LinuxRISCV64.nodes_to_prune_incl_descendants

    gx, outputs_lut = _build_graph()
    gx = _run_pipeline(
        gx,
        outputs_lut,
        LinuxRISCV64.nodes_to_prune_incl_ancestors,
        LinuxRISCV64.nodes_to_prune_incl_descendants,
    )

    assert not (R_NODES | {"r-ggplot2"}) & set(gx.nodes)
    # conda-forge-ci-setup is not noarch and stays in the graph; the noarch
    # targets get folded away, but their run deps must survive
    assert "conda-forge-ci-setup" in gx.nodes
    assert "pyarrow" in gx.nodes
    assert gx.has_edge("python", "pyarrow")


def test_pruning_r_base_incl_descendants_removes_targets():
    # documents why r-base must not go into nodes_to_prune_incl_descendants
    gx, outputs_lut = _build_graph()
    _prune_incl_descendants(gx, {"r-base"})
    assert "conda-forge-ci-setup" not in gx.nodes
    assert "anaconda-client" not in gx.nodes
