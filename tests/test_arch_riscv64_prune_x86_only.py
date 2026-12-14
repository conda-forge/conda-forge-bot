import networkx as nx

from conda_forge_tick.migrators.arch import (
    LinuxRISCV64,
    _filter_stubby_and_ignored_nodes,
    _prune_incl_ancestors,
    _prune_incl_descendants,
)
from conda_forge_tick.migrators.core import cut_graph_to_target_packages

# These reach the riscv64 targets only through x86_64-only selectors in the
# linux_64 requirements (ffmpeg -> libvpl, openvino -> xbyak) or through
# optional JAX extras (mujoco-mjx, gymnasium-jax)
PRUNED = {
    "intel-gmmlib",
    "intel-media-driver",
    "libvpl",
    "xbyak",
    "jaxlib",
    "tensorstore",
    "blosc",
}
KEPT = {"libva", "ffmpeg", "openvino", "opencv", "mujoco", "gymnasium", "python"}
TARGETS = {"opencv", "gymnasium"}
EDGES = [
    ("intel-gmmlib", "intel-media-driver"),
    ("libva", "intel-media-driver"),
    ("intel-media-driver", "libvpl"),
    ("libva", "libvpl"),
    ("libvpl", "ffmpeg"),
    # libva is a real ffmpeg dependency and must survive pruning libvpl
    ("libva", "ffmpeg"),
    ("xbyak", "openvino"),
    ("openvino", "ffmpeg"),
    ("ffmpeg", "opencv"),
    ("python", "opencv"),
    ("python", "jaxlib"),
    ("jaxlib", "mujoco"),
    ("jaxlib", "gymnasium"),
    ("blosc", "tensorstore"),
    ("tensorstore", "gymnasium"),
    ("mujoco", "gymnasium"),
    ("python", "gymnasium"),
]


def _build_graph():
    gx = nx.DiGraph()
    gx.add_edges_from(EDGES)
    for node in gx.nodes:
        gx.nodes[node]["payload"] = {
            "meta_yaml": {},
            "outputs_names": {node},
            "requirements": {"host": set(gx.predecessors(node)), "run": set()},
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


def test_unpruned_graph_has_x86_only_deps():
    gx, outputs_lut = _build_graph()
    gx = _run_pipeline(gx, outputs_lut, set(), set())
    assert PRUNED <= set(gx.nodes)


def test_riscv64_prunes_x86_only_deps_but_keeps_targets():
    for node in ("libvpl", "xbyak", "jaxlib", "tensorstore"):
        assert node in LinuxRISCV64.nodes_to_prune_incl_ancestors

    gx, outputs_lut = _build_graph()
    gx = _run_pipeline(
        gx,
        outputs_lut,
        LinuxRISCV64.nodes_to_prune_incl_ancestors,
        LinuxRISCV64.nodes_to_prune_incl_descendants,
    )

    assert not PRUNED & set(gx.nodes)
    assert KEPT <= set(gx.nodes)
    assert gx.has_edge("libva", "ffmpeg")
    assert gx.has_edge("openvino", "ffmpeg")
    assert gx.has_edge("mujoco", "gymnasium")
