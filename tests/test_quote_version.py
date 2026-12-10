import networkx as nx
import pytest
from test_migrators import run_test_migration

from conda_forge_tick.migrators import QuoteVersion, Version
from conda_forge_tick.migrators.quote_version import _quote_version_line

TOTAL_GRAPH = nx.DiGraph()
TOTAL_GRAPH.graph["outputs_lut"] = {}
VERSION_RVQ = Version(
    set(),
    piggy_back_migrations=[QuoteVersion()],
    total_graph=TOTAL_GRAPH,
)

RECIPE = """\
{{% set version = "{version}" %}}

package:
  name: {name}
  version: {version_line}

source:
  url:
    - {{{{ cran_mirror }}}}/src/contrib/magrittr_{{{{ version }}}}.tar.gz
    - {{{{ cran_mirror }}}}/src/contrib/Archive/magrittr/magrittr_{{{{ version }}}}.tar.gz
  sha256: {sha}

build:
  number: 0
  rpaths:
    - lib/R/lib/
    - lib/

requirements:
  host:
    - r-base
  run:
    - r-base

test:
  commands:
    - $R -e "library('magrittr')"           # [not win]
"""

UNQUOTED = '{{ version|replace("-", "_") }}'
QUOTED = '\'{{ version|replace("-", "_") }}\''
OLD_SHA = "05c45943ada9443134caa0ab24db4a962b629f00b755ccf039a2a2a7b2c92ae8"
NEW_SHA = "75c265d51cc2b34beb27040edb09823c7b954d3990a7a931e40690b75d4aad5f"


@pytest.mark.parametrize(
    "line,expected",
    [
        (f"  version: {UNQUOTED}", f"  version: {QUOTED}"),
        (
            "  version: {{version | replace('-', '_')}}",
            f"  version: {QUOTED}",
        ),
        (f"  version: {UNQUOTED}  # comment", f"  version: {QUOTED}  # comment"),
        (f"  version: {QUOTED}", f"  version: {QUOTED}"),
        ("  version: {{ version }}", "  version: {{ version }}"),
        (f"  # version: {UNQUOTED}", f"  # version: {UNQUOTED}"),
    ],
)
def test_quote_version_line(line, expected):
    assert _quote_version_line(line) == expected


def test_quote_version(tmp_path):
    run_test_migration(
        m=VERSION_RVQ,
        inp=RECIPE.format(
            version="2.0.0", name="r-magrittr", version_line=UNQUOTED, sha=OLD_SHA
        ),
        output=RECIPE.format(
            version="2.0.1", name="r-magrittr", version_line=QUOTED, sha=NEW_SHA
        ),
        prb="Dependencies have been updated if changed",
        kwargs={"new_version": "2.0.1"},
        mr_out={
            "migrator_name": Version.name,
            "migrator_version": Version.migrator_version,
            "version": "2.0.1",
        },
        tmp_path=tmp_path,
    )


def test_quote_version_filter():
    m = QuoteVersion()
    base = {"meta_yaml": {"schema_version": 0}}
    r_recipe = RECIPE.format(
        version="2.0.0", name="r-magrittr", version_line=UNQUOTED, sha=OLD_SHA
    )

    assert not m.filter(
        {**base, "feedstock_name": "r-magrittr", "raw_meta_yaml": r_recipe}
    )
    # non-R feedstocks are not skipped
    assert not m.filter(
        {**base, "feedstock_name": "magrittr", "raw_meta_yaml": r_recipe}
    )
    # already quoted recipes are skipped
    assert m.filter(
        {
            **base,
            "feedstock_name": "r-magrittr",
            "raw_meta_yaml": r_recipe.replace(UNQUOTED, QUOTED),
        }
    )
