import copy
import os
import re
from collections.abc import Collection, Sequence
from textwrap import dedent
from typing import Any, Literal

import networkx as nx

from conda_forge_tick.contexts import ClonedFeedstockContext, FeedstockContext
from conda_forge_tick.feedstock_parser import _extract_requirements
from conda_forge_tick.make_graph import (
    get_deps_from_outputs_lut,
)
from conda_forge_tick.migrators.core import (
    GraphMigrator,
    MiniMigrator,
    cut_graph_to_target_packages,
    get_outputs_lut,
    load_target_packages,
)
from conda_forge_tick.migrators_types import AttrsTypedDict, MigrationUidTypedDict
from conda_forge_tick.os_utils import pushd
from conda_forge_tick.utils import (
    as_iterable,
    get_keys_default,
    pluck,
    prune,
    yaml_safe_dump,
    yaml_safe_load,
)

from ..migrators_types import PackageName
from .migration_yaml import all_noarch


def _prune_incl_descendants(graph, nodes_to_prune_incl_descendants):
    """Filter out excluded dependencies and their descendants from the graph.

    This function removes any node that descends from an excluded dependency
    in addition to removing the excluded dependency itself.

    Used to be called `_filter_excluded_deps` before clarifying directionality
    w.r.t. ancestors/descendants.

    **operates in place**
    """
    nodes_to_remove = set(nodes_to_prune_incl_descendants)
    for excluded_dep in nodes_to_prune_incl_descendants:
        if excluded_dep in graph.nodes:
            nodes_to_remove |= set(nx.descendants(graph, excluded_dep))
    for node in nodes_to_remove:
        pluck(graph, node)
    # post-plucking cleanup
    graph.remove_edges_from(nx.selfloop_edges(graph))


def _prune_incl_ancestors(graph, nodes_to_prune_incl_ancestors):
    """Filter out excluded dependencies and their ancestors from the graph.

    This function removes any ancestors of an excluded dependency
    (if not needed elsewhere in the graph!) in addition to removing the
    excluded dependencies themselves.

    **operates in place**
    """
    nodes_to_remove = set(nodes_to_prune_incl_ancestors)
    # prune cuts off ancestors that aren't needed elsewhere,
    # but does not yet remove the nodes themselves
    prune(graph, nodes_to_remove)
    for node in nodes_to_remove:
        pluck(graph, node)
    # post-plucking cleanup
    graph.remove_edges_from(nx.selfloop_edges(graph))


def _requirement_names(reqs):
    """Flatten the build/host/run sections of a requirements dict into a set
    of package names.
    """
    names: set[str] = set()
    for section in ("build", "host", "run"):
        names.update(as_iterable(reqs.get(section, []) or []))
    return names


def _fold_noarch_node(graph, outputs_lut, node):
    """Remove a noarch node from the graph, fusing its in-edges to its
    out-edges (like `pluck`), but only connect the predecessors that are
    actually required by the specific output each successor depends on.

    A naive pluck connects *every* predecessor of the noarch feedstock (i.e.
    the union of the requirements of *all* of its outputs) to *every*
    successor. For a multi-output feedstock, that overconnects the graph: a
    successor which only depends on one output ends up looking like it
    depends on the requirements of every other output too.

    **operates in place**
    """
    attrs = graph.nodes[node].get("payload") or {}
    meta_yaml = attrs.get("meta_yaml", {}) or {}
    outputs_names = attrs.get("outputs_names") or {node}

    preds = {p for p in graph.predecessors(node) if p != node}
    succs = {s for s in graph.successors(node) if s != node}

    new_edges: set[tuple[str, str]] = set()
    for succ in succs:
        succ_attrs = graph.nodes[succ].get("payload") or {}
        succ_reqs = succ_attrs.get("requirements", {}) or {}
        succ_dep_names = _requirement_names(succ_reqs)

        # figure out which specific output(s) of this noarch feedstock
        # `succ` actually depends on
        needed_outputs = succ_dep_names & outputs_names
        if needed_outputs:
            _, output_reqs, _ = _extract_requirements(
                meta_yaml, outputs_to_keep=needed_outputs
            )
            # only the *run* deps of the needed output(s) matter to `succ`:
            # build/host deps (e.g. a build backend like poetry) are only
            # needed to build this noarch package, not by things that
            # merely depend on it afterwards
            deps = (
                get_deps_from_outputs_lut(output_reqs.get("run", set()), outputs_lut)
                & preds
            )
        else:
            # we can't tell which output is needed (e.g. an indirect edge),
            # so be conservative and fall back to using all of them, like a
            # plain pluck would
            deps = preds

        new_edges.update((dep, succ) for dep in deps)

    graph.remove_node(node)
    graph.add_edges_from(new_edges)


def _filter_stubby_and_ignored_nodes(graph, outputs_lut, ignored_packages):
    """Remove any stub packages and ignored packages from the graph.

    **operates in place**
    """
    # filter out stub packages and ignored packages
    for node, attrs in list(graph.nodes("payload")):
        if (
            (not attrs)
            or node.endswith("_stub")
            or node.startswith("m2-")
            or node.startswith("m2w64-")
            or node.startswith("__")
            or (node in ignored_packages)
        ):
            pluck(graph, node)
        # abi3 builds are compiled per platform, so they have to stay in the graph
        elif all_noarch(attrs, version_independent_is_noarch=False):
            _fold_noarch_node(graph, outputs_lut, node)
    # post-plucking cleanup
    graph.remove_edges_from(nx.selfloop_edges(graph))

    # special handling for meta-packages
    if "blas" in graph.nodes("payload"):
        # blas has many implementations, and its feedstock depends on all of them;
        # for arch migrations, we generally only need/want lapack & openblas.
        prune(graph, ["blas"], keep=["lapack", "openblas"])
        # lapack->blas is a genuine edge; blas->lapack is the bot getting confused
        # by outputs with the same name that are being built on several feedstocks
        graph.remove_edges_from([("blas", "lapack")])


# linux-riscv64 has no sysroot older than this glibc
LINUX_RISCV64_MIN_GLIBC = (2, 39)

_LINUX_SELECTOR_RE = re.compile(r"#\s*\[\s*linux\s*\]")
_CBC_VERSION_ITEM_RE = re.compile(r"""^\s*-\s*["']?(\d+(?:\.\d+)*)["']?\s*(?:#|$)""")


def _exclude_riscv64_from_linux_stdlib_pin(cbc_text: str) -> str:
    """Restrict a ``c_stdlib_version`` pin selected with ``# [linux]`` to
    non-riscv64 platforms when the pinned glibc is older than riscv64 supports.

    A recipe-local ``c_stdlib_version: # [linux]`` pin of e.g. 2.17 would
    otherwise override the global riscv64 baseline and request a
    ``sysroot_linux-riscv64`` that does not exist.
    """
    lines = cbc_text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        start = i
        i += 1
        if not lines[start].startswith("c_stdlib_version:"):
            continue
        while i < len(lines) and (
            not lines[i].strip() or lines[i][0] in (" ", "\t", "-", "#")
        ):
            i += 1
        # only handle blocks whose key is itself selected with "# [linux]",
        # otherwise riscv64 could be left with the key but no values
        if not _LINUX_SELECTOR_RE.search(lines[start]):
            continue

        linux_items: list[int] = []
        for j in range(start + 1, i):
            if not lines[j].strip() or lines[j].lstrip().startswith("#"):
                continue
            m = _CBC_VERSION_ITEM_RE.match(lines[j])
            if m is None or not _LINUX_SELECTOR_RE.search(lines[j]):
                # an entry we can't reason about, or one without the same
                # selector as the key (it would be orphaned), leave it alone
                linux_items = []
                break
            if tuple(int(x) for x in m.group(1).split(".")) >= LINUX_RISCV64_MIN_GLIBC:
                linux_items = []
                break
            linux_items.append(j)

        if linux_items:
            for j in [start, *linux_items]:
                lines[j] = _LINUX_SELECTOR_RE.sub("# [linux and not riscv64]", lines[j])
    return "".join(lines)


def _arches_are_configured(attrs: "AttrsTypedDict", arches: dict) -> bool:
    """Whether the feedstock itself already builds every one of ``arches``.

    This reads the state off ``conda-forge.yml``, so it is true for feedstocks that
    were migrated by hand or by a rerender as well as for ones the bot PRed.

    Any missing arch fails the check.
    """

    def _already_has_arch(arch):
        # This arch has to be in provider or build_platform
        return get_keys_default(
            attrs, ["conda-forge.yml", "provider", arch], {}, None
        ) or (
            get_keys_default(
                attrs, ["conda-forge.yml", "build_platform", arch], {}, None
            )
            not in [None, arch]
        )

    # ternary condition because `all` over an empty list is always true; we want
    # to default to False rather than marking a feedstock as done
    return all(_already_has_arch(arch) for arch in arches) if arches else False


class _ArchesConfiguredMixin:
    """Answers "is this feedstock already building our arches?" off ``conda-forge.yml``.

    Shared by the arch migrators, whose migrated state is visible in the feedstock
    itself rather than only in the bot's PR records.
    """

    arches: dict[str, str] = {}
    nodes_to_prune_incl_ancestors: set[str] = set()
    # used to be called "excluded_dependencies"
    nodes_to_prune_incl_descendants: set[str] = set()

    def filter_node_migrated(
        self, attrs: "AttrsTypedDict", not_bad_str_start: str = ""
    ):
        return _arches_are_configured(
            attrs, self.arches
        ) or super().filter_node_migrated(attrs, not_bad_str_start)  # type: ignore[misc]

    def predecessor_already_migrated(self, attrs: "AttrsTypedDict") -> bool:
        return _arches_are_configured(attrs, self.arches)


class ArchRebuild(_ArchesConfiguredMixin, GraphMigrator):
    """A Migrator that adds aarch64 builds to feedstocks."""

    allowed_schema_versions = {0, 1}
    migrator_version = 1
    pkg_list_filename = "arch_rebuild.txt"
    rerender = True
    # We purposefully don't want to bump build number for this migrator
    bump_number = 0
    ignored_packages = {
        "make",
        "perl",
        "toolchain",
        "posix",
        "patchelf",  # weird issue
    }
    arches = {
        "linux_aarch64": "default",
    }

    def __init__(
        self,
        graph: nx.DiGraph | None = None,
        # do not change the name, but this doesn't actually add ppc anymore
        name: str = "aarch64 and ppc64le addition",
        pr_limit: int = 0,
        piggy_back_migrations: Sequence[MiniMigrator] | None = None,
        target_packages: Collection[str] | None = None,
        effective_graph: nx.DiGraph | None = None,
        total_graph: nx.DiGraph | None = None,
        top_level: set["PackageName"] | None = None,
    ):
        if total_graph is not None:
            if target_packages is None:
                # We are constraining the scope of this migrator
                target_packages = load_target_packages(self.pkg_list_filename)

            outputs_lut = get_outputs_lut(total_graph, graph, effective_graph)

            # rebuild the graph to only use edges from the arm and power requirements
            graph2 = nx.create_empty_copy(total_graph)
            for node, attrs in total_graph.nodes(data="payload"):
                for plat_arch in self.arches:
                    deps = set().union(
                        *attrs.get(
                            f"{plat_arch}_requirements",
                            attrs.get("requirements", {}),
                        ).values()
                    )
                    for dep in get_deps_from_outputs_lut(deps, outputs_lut):  # type: ignore[arg-type]
                        graph2.add_edge(dep, node)
                pass

            total_graph = graph2

            # Excluded dependencies need to be removed before non target_packages are
            # filtered out, so that if a target_package ends up being removed through this,
            # its ancestors resp. dependencies do not spuriously remain in the graph
            _prune_incl_ancestors(total_graph, self.nodes_to_prune_incl_ancestors)
            _prune_incl_descendants(total_graph, self.nodes_to_prune_incl_descendants)

            target_packages = set(target_packages)
            if target_packages:
                target_packages.add("python")  # hack that is ~harmless?
                total_graph = cut_graph_to_target_packages(total_graph, target_packages)

            # filter out stub packages and ignored packages
            _filter_stubby_and_ignored_nodes(
                total_graph, outputs_lut, self.ignored_packages
            )

        if not hasattr(self, "_init_args"):
            self._init_args = []

        if not hasattr(self, "_init_kwargs"):
            self._init_kwargs = {
                "graph": graph,
                "name": name,
                "pr_limit": pr_limit,
                "piggy_back_migrations": piggy_back_migrations,
                "target_packages": target_packages,
                "effective_graph": effective_graph,
                "total_graph": total_graph,
            }

        self.target_packages = target_packages

        super().__init__(
            graph=graph,
            pr_limit=pr_limit,
            check_solvable=False,
            piggy_back_migrations=piggy_back_migrations,
            effective_graph=effective_graph,
            total_graph=total_graph,
            name=name,
            top_level=top_level,
        )
        assert not self.check_solvable, "We don't want to check solvability for aarch!"

    def migrate(
        self, recipe_dir: str, attrs: "AttrsTypedDict", **kwargs: Any
    ) -> MigrationUidTypedDict | Literal[False]:
        with pushd(recipe_dir + "/.."):
            recipe_file = next(
                filter(os.path.exists, ("recipe/recipe.yaml", "recipe/meta.yaml"))
            )
            self.set_build_number(recipe_file)

            with open("conda-forge.yml") as f:
                y = yaml_safe_load(f)

            y_orig = copy.deepcopy(y)

            if "provider" not in y:
                y["provider"] = {}
            for k, v in self.arches.items():
                if k not in y["provider"]:
                    y["provider"][k] = v

            with open("conda-forge.yml", "w") as f:
                yaml_safe_dump(y, f)

        muid = super().migrate(recipe_dir, attrs, **kwargs)
        if muid is False:
            return False
        if y_orig == y:
            muid["already_done"] = True

        return muid

    def pr_title(self, feedstock_ctx: FeedstockContext) -> str:
        title = "Linux aarch64 Migrator"
        branch = feedstock_ctx.attrs.get("branch", "main")
        if branch not in ["main", "master"]:
            return f"[{branch}] " + title
        else:
            return title

    def pr_body(
        self, feedstock_ctx: ClonedFeedstockContext, add_label_text: bool = False
    ) -> str:
        body = super().pr_body(feedstock_ctx)
        body = body.format(
            dedent(
                """\
        This feedstock is being rebuilt as part of the aarch64 migration.

        **Feel free to merge the PR if CI is all green, but please don't close it
        without reaching out the the ARM migrators first at <code>@</code>conda-forge/arm-arch.**
        """,
            ),
        )
        return body

    def remote_branch(self, feedstock_ctx: FeedstockContext) -> str:
        return super().remote_branch(feedstock_ctx) + "_arch"


class _CrossCompileRebuild(_ArchesConfiguredMixin, GraphMigrator):
    """A Migrator that adds arch platform builds to feedstocks."""

    rerender = True
    # We purposefully don't want to bump build number for this migrator
    bump_number = 0

    ignored_packages: set[str] = set()
    build_platform: dict[str, str] = {}

    @property
    def additional_keys(self):
        return {
            "build_platform": self.build_platform,
            "test": "native_and_emulated",
        }

    def __init__(
        self,
        graph: nx.DiGraph | None = None,
        pr_limit: int = 0,
        name: str = "",
        piggy_back_migrations: Sequence[MiniMigrator] | None = None,
        target_packages: Collection[str] | None = None,
        effective_graph: nx.DiGraph | None = None,
        total_graph: nx.DiGraph | None = None,
        top_level: set["PackageName"] | None = None,
    ):
        if total_graph is not None:
            if target_packages is None:
                # We are constraining the scope of this migrator
                target_packages = load_target_packages(self.pkg_list_filename)  # type: ignore[attr-defined]
            outputs_lut = get_outputs_lut(total_graph, graph, effective_graph)

            # rebuild the graph to only use edges from the arch requirements
            graph2 = nx.create_empty_copy(total_graph)
            for node, attrs in total_graph.nodes(data="payload"):
                for plat_arch, build_plat_arch in self.build_platform.items():  # type: ignore[attr-defined]
                    reqs = attrs.get(
                        f"{plat_arch}_requirements",
                        attrs.get(
                            f"{build_plat_arch}_requirements",
                            attrs.get("requirements", {}),
                        ),
                    )
                    host_deps = set(as_iterable(reqs.get("host", set())))
                    run_deps = set(as_iterable(reqs.get("run", set())))
                    deps = host_deps.union(run_deps)

                    # We are including the compiler stubs here so that
                    # nodes_to_prune_incl_descendants work correctly.
                    # Edges to these compiler stubs are removed afterwards
                    build_deps = set(as_iterable(reqs.get("build", set())))
                    for build_dep in build_deps:
                        if build_dep.endswith("_stub"):
                            deps.add(build_dep)
                    for dep in get_deps_from_outputs_lut(
                        deps,
                        outputs_lut,  # type: ignore[arg-type]
                    ):
                        graph2.add_edge(dep, node)

            total_graph = graph2

            # Excluded dependencies need to be removed before non target_packages are
            # filtered out, so that if a target_package ends up being removed through this,
            # its ancestors resp. dependencies do not spuriously remain in the graph
            _prune_incl_ancestors(total_graph, self.nodes_to_prune_incl_ancestors)
            _prune_incl_descendants(total_graph, self.nodes_to_prune_incl_descendants)

            target_packages = set(target_packages)

            # filter the graph down to the target packages
            if target_packages:
                target_packages.add("python")  # hack that is ~harmless?
                total_graph = cut_graph_to_target_packages(total_graph, target_packages)

            # filter out stub packages and ignored packages
            _filter_stubby_and_ignored_nodes(
                total_graph, outputs_lut, self.ignored_packages
            )

        if not hasattr(self, "_init_args"):
            self._init_args = []

        if not hasattr(self, "_init_kwargs"):
            self._init_kwargs = {
                "graph": graph,
                "name": name,
                "pr_limit": pr_limit,
                "piggy_back_migrations": piggy_back_migrations,
                "target_packages": target_packages,
                "effective_graph": effective_graph,
                "total_graph": total_graph,
            }

        self.target_packages = target_packages

        super().__init__(
            graph=graph,
            pr_limit=pr_limit,
            check_solvable=False,
            piggy_back_migrations=piggy_back_migrations,
            effective_graph=effective_graph,
            total_graph=total_graph,
            name=name,
            top_level=top_level,
        )
        assert not self.check_solvable, "We don't want to check solvability!"

    def migrate(
        self, recipe_dir: str, attrs: "AttrsTypedDict", **kwargs: Any
    ) -> MigrationUidTypedDict | Literal[False]:
        with pushd(recipe_dir + "/.."):
            recipe_file = next(
                filter(os.path.exists, ("recipe/recipe.yaml", "recipe/meta.yaml"))
            )
            self.set_build_number(recipe_file)

            with open("conda-forge.yml") as f:
                y = yaml_safe_load(f)

            y_orig = copy.deepcopy(y)

            # we should do this recursively but the cf yaml is usually
            # one key deep so this is fine
            for k, v in self.additional_keys.items():
                if isinstance(v, dict):
                    if k not in y:
                        y[k] = {}
                    for _k, _v in v.items():
                        y[k][_k] = _v
                else:
                    y[k] = v

            with open("conda-forge.yml", "w") as f:
                yaml_safe_dump(y, f)

        muid = super().migrate(recipe_dir, attrs, **kwargs)
        if muid is False:
            return muid
        if y_orig == y:
            muid["already_done"] = True

        return muid


class OSXArm(ArchRebuild):
    """A Migrator that adds osx-arm64 builds to feedstocks."""

    allowed_schema_versions = {0, 1}
    ignored_packages: set[str] = set()
    migrator_version = 1
    pkg_list_filename = "osx_arm64.txt"
    arches = {"osx_arm64": "default"}

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("name", "arm osx addition")
        super().__init__(*args, **kwargs)

    def pr_title(self, feedstock_ctx: FeedstockContext) -> str:
        title = "ARM OSX Migrator"
        branch = feedstock_ctx.attrs.get("branch", "main")
        if branch not in ["main", "master"]:
            return f"[{branch}] " + title
        else:
            return title

    @property
    def additional_keys(self):
        return {
            "provider": self.arches,
        }

    def pr_body(
        self, feedstock_ctx: ClonedFeedstockContext, add_label_text: bool = True
    ) -> str:
        body = super().pr_body(feedstock_ctx)
        body = body.format(
            dedent(
                """\
        This feedstock is being rebuilt as part of the ARM OSX migration.

        **Feel free to merge the PR if CI is all green, but please don't close it
        without reaching out the the ARM OSX team first at <code>@</code>conda-forge/help-osx-arm64.**
        """,  # noqa
            ),
        )
        return body

    def remote_branch(self, feedstock_ctx: FeedstockContext) -> str:
        return super().remote_branch(feedstock_ctx) + "_arm_osx"


class WinArm64(ArchRebuild):
    """A Migrator that adds win-arm64 builds to feedstocks."""

    allowed_schema_versions = {0, 1}
    migrator_version = 1
    pkg_list_filename = "win_arm64.txt"
    arches = {"win_arm64": "default"}
    ignored_packages = {
        # irrelevant for windows
        "gfortran_impl_osx-64",
        "gfortran_osx-64",
    }

    @property
    def additional_keys(self):
        return {
            "provider": self.arches,
        }

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("name", "support windows arm64 platform")
        super().__init__(*args, **kwargs)

    def pr_title(self, feedstock_ctx: FeedstockContext) -> str:
        title = "Support Windows ARM64 platform"
        branch = feedstock_ctx.attrs.get("branch", "main")
        if branch not in ["main", "master"]:
            return f"[{branch}] " + title
        else:
            return title

    def pr_body(
        self, feedstock_ctx: ClonedFeedstockContext, add_label_text: bool = True
    ) -> str:
        body = super().pr_body(feedstock_ctx)
        body = body.format(
            dedent(
                """\
        This feedstock is being rebuilt as part of the windows arm migration.

        **Feel free to merge the PR if CI is all green, but please don't close it
        without reaching out the the ARM Windows team first at <code>@</code>conda-forge/help-win-arm64.**
        """,
            ),
        )
        return body

    def remote_branch(self, feedstock_ctx: FeedstockContext) -> str:
        return super().remote_branch(feedstock_ctx) + "_arm64_win"


class LinuxRISCV64(_CrossCompileRebuild):
    """A Migrator that adds linux-riscv64 builds to feedstocks."""

    allowed_schema_versions = {0, 1}
    migrator_version = 1
    build_platform = {"linux_riscv64": "linux_64"}
    # We bump here as most feedstocks need a rerender and updates
    # the compiler versions
    bump_number = 1
    pkg_list_filename = "linux_riscv64.txt"
    arches = {"linux_riscv64": "linux_64"}
    ignored_packages = {
        # already built compiler packages that get caught in a cycle
        "_openmp_mutex",
        "ctng-compiler-activation",
        "ctng-compilers",
        "gfortran_impl_osx-64",
        "gfortran_osx-64",
        # intel packages will not be built for riscv
        "intel-compiler-repack",
        "intel_repack",
    }
    nodes_to_prune_incl_ancestors = {
        # Not needed on riscv64; these only enter the graph through x86_64-only
        # selectors in linux_64 requirements, or through optional JAX extras
        "jaxlib",  # mujoco-mjx (noarch, linux_64 only) and gymnasium-jax
        "libvpl",  # ffmpeg `libvpl  # [linux64]` -> intel-media-driver, intel-gmmlib
        "tensorstore",  # orbax/flax via gymnasium-jax
        "xbyak",  # openvino `xbyak  # [x86_64]`
        # CUDA is not available on riscv64; these only enter the graph through the
        # linux_64 requirements of feedstocks that also have CUDA variants
        "cuda-cudart",
        "cuda-cuobjdump",
        "cuda-cupti",
        "cuda-nvcc",
        "cuda-nvcc-impl",
        "cuda-nvml-dev",
        "cuda-nvrtc",
        "cuda-nvtx",
        "cuda-profiler-api",
        "cudnn",
        "cusparselt",
        "libcublas",
        "libcudss",
        "libcufft",
        "libcufile",
        "libcurand",
        "libcusolver",
        "libcusparse",
        "libmagma",
        "libnvjpeg",
        "nccl",
        "nvtx-c",
        "tensorrt",
        # R only enters the graph through the noarch jupyter-lsp-r output of
        # jupyter-lsp-feedstock (see #7414). Pruning r-base incl. descendants
        # would also remove jupyter-lsp and everything downstream of it,
        # including targets like conda-forge-ci-setup.
        "r-languageserver",
    }

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("name", "support linux riscv64 platform")
        super().__init__(*args, **kwargs)

    def migrate(
        self, recipe_dir: str, attrs: "AttrsTypedDict", **kwargs: Any
    ) -> MigrationUidTypedDict | Literal[False]:
        cbc_path = os.path.join(recipe_dir, "conda_build_config.yaml")
        if os.path.exists(cbc_path):
            with open(cbc_path) as f:
                cbc_text = f.read()
            new_cbc_text = _exclude_riscv64_from_linux_stdlib_pin(cbc_text)
            if new_cbc_text != cbc_text:
                with open(cbc_path, "w") as f:
                    f.write(new_cbc_text)

        return super().migrate(recipe_dir, attrs, **kwargs)

    def pr_title(self, feedstock_ctx: FeedstockContext) -> str:
        title = "Support linux-riscv64 platform"
        branch = feedstock_ctx.attrs.get("branch", "main")
        if branch not in ["main", "master"]:
            return f"[{branch}] " + title
        else:
            return title

    def pr_body(
        self, feedstock_ctx: ClonedFeedstockContext, add_label_text: bool = True
    ) -> str:
        body = super().pr_body(feedstock_ctx)
        body = body.format(
            dedent(
                """\
                This feedstock is being rebuilt as part of the linux riscv64 migration.

                **Feel free to merge the PR if CI is all green, but please don't close it
                without reaching out the the linux-riscv64 team first at <code>@</code>conda-forge/help-riscv64.**
                """,
            ),
        )
        return body

    def remote_branch(self, feedstock_ctx: FeedstockContext) -> str:
        return super().remote_branch(feedstock_ctx) + "_riscv64"
