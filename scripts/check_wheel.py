"""Exercise the installed CLI with independently resolved dependencies."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples" / "snowflake_medallion.sql"
# The embedded viewer follows the paired app's version, independent of CLI releases.
VIEWER_VERSION = "1.2.0-rc.1"


def check(folder: Path, *, fast: bool, dist: Path | None, tag: str | None) -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    label = version.replace("rc", "-rc.")
    if tag is not None and tag != f"v{label}":
        raise SystemExit(f"Tag {tag} does not match v{label}")
    if dist is None:
        subprocess.run(
            [
                "uv",
                "build",
                "--no-sources",
                "--build-constraints",
                "scripts/build-constraints.txt",
                "--require-build-hashes",
                "--out-dir",
                folder,
            ],
            cwd=ROOT,
            check=True,
        )
        dist = folder
    (wheel,) = dist.glob("*.whl")
    (sdist,) = dist.glob("*.tar.gz")
    stem = f"data_flow_generator-{version}"
    assert wheel.name == f"{stem}-py3-none-any.whl"
    assert sdist.name == f"{stem}.tar.gz"
    viewer = "data_flow_generator/templates/viewer.html"
    template = (ROOT / "src" / viewer).read_bytes()
    assert f'content="DataFlow {VIEWER_VERSION}"'.encode() in template
    with ZipFile(wheel) as package:
        assert package.testzip() is None
        assert package.read(viewer) == template
        assert "data_flow_generator/py.typed" in package.namelist()
    with tarfile.open(sdist, "r:gz") as source:
        member = source.extractfile(f"{stem}/src/{viewer}")
        assert member is not None and member.read() == template

    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    venv = folder / "venv"
    subprocess.run(
        ["uv", "venv", "--python", sys.executable, venv], cwd=folder, env=env, check=True
    )
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    cli = scripts / ("dataflow.exe" if os.name == "nt" else "dataflow")
    extra = "[fast]" if fast else ""
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            python,
            f"data-flow-generator{extra} @ {wheel.as_uri()}",
        ],
        cwd=folder,
        env=env,
        check=True,
    )

    installed = subprocess.check_output(
        [cli, "--version"], cwd=folder, env=env, encoding="utf-8"
    ).strip()
    assert installed == f"dataflow {version}"
    subprocess.run(["uv", "pip", "check", "--python", python], cwd=folder, env=env, check=True)
    if fast:
        subprocess.run(
            [
                python,
                "-c",
                "from importlib.metadata import version; print('sqlglotc', version('sqlglotc'))",
            ],
            cwd=folder,
            env=env,
            check=True,
        )

    def run(command: str, *options: str) -> str:
        return subprocess.run(
            [cli, command, SAMPLE, *options],
            cwd=folder,
            env=env,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        ).stdout

    graph = json.loads(run("build", "--format", "json", "-o", "-"))
    assert graph["dialect"] == "snowflake"
    assert (len(graph["nodes"]), len(graph["edges"])) == (19, 20)
    assert all(edge["column_lineage"] for edge in graph["edges"])
    sql = folder / "Årsrapport.sql"
    sql.write_text(
        "-- Microsoft SQL Server\nCREATE TABLE orders([beløp] INT);\n"
        "CREATE VIEW totals AS SELECT [beløp] FROM orders;",
        encoding="utf-16",
    )
    decoded = json.loads(
        subprocess.check_output(
            [cli, "build", sql, "--format", "json", "-o", "-"],
            cwd=folder,
            env=env,
            encoding="utf-8",
        )
    )
    assert decoded["dialect"] == "tsql"
    assert decoded["edges"][0]["column_lineage"][0]["source_column"] == "beløp"
    anonymous = folder / "calculations.sql"
    anonymous.write_text(
        "SELECT COUNT(*), SUM(amount), MAX(amount), 'private example' FROM sales;",
        encoding="utf-8",
    )

    def calculations(*options: str) -> str:
        return subprocess.check_output(
            [
                cli,
                "build",
                anonymous,
                "--dialect",
                "duckdb",
                "--format",
                "json",
                "-o",
                "-",
                *options,
            ],
            cwd=folder,
            env=env,
            encoding="utf-8",
        )

    raw_calculations = json.loads(calculations())
    query = next(n for n in raw_calculations["nodes"] if n["id"] == "query::1")
    assert [c["name"] for c in query["columns"]] == [
        "count_star()",
        "sum(amount)",
        "max(amount)",
        "expression_4",
    ]
    assert len(raw_calculations["edges"][0]["column_lineage"]) == 2
    shared = calculations("--structure-only")
    assert all(term not in shared for term in ("private example", "sum(amount)", "max(amount)"))
    assert len(json.loads(shared)["edges"][0]["column_lineage"]) == 2
    target = "gold.mv_daily_gmv"
    trace = run("columns", target, "gmv_usd")
    assert "gold.fct_orders.amount_usd --[aggregation]--> gold.mv_daily_gmv.gmv_usd" in trace
    assert trace.count("-->") == 6

    revenue = subprocess.check_output(
        [cli, "columns", ROOT / "examples/revenue_union.sql", "daily_revenue", "revenue"],
        cwd=folder,
        env=env,
        encoding="utf-8",
    )
    assert "archived_orders.subtotal --[direct]--> all_sales.net_amount" in revenue
    assert "current_orders.gross_amount --[expression]--> all_sales.net_amount" in revenue
    assert "current_orders.discount --[expression]--> all_sales.net_amount" in revenue
    assert "all_sales.net_amount --[aggregation]--> daily_revenue.revenue" in revenue
    assert revenue.count("-->") == 4 and "refunds" not in revenue

    metric = subprocess.check_output(
        [cli, "columns", ROOT / "examples/dbt_orders", "metric.shop.weekly_sales", "weekly_sales"],
        cwd=folder,
        env=env,
        encoding="utf-8",
    )
    for column in ("amount", "discount"):
        assert f"source.shop.sales.orders.{column} --[direct]-->" in metric
    assert metric.count("-->") == 13

    run("build", "--focus", target, "--depth", "2", "--structure-only", "-o", "review.html")
    html = (folder / "review.html").read_text(encoding="utf-8")
    raw = html.split('id="dataflow-payload" type="application/json">', 1)[1].split("</script>", 1)[
        0
    ]
    payload = json.loads(raw)
    assert payload["focus"] == [target]
    # fct_orders joins dim_customers for region as well as reading the FX model.
    assert {node["id"] for node in payload["graph"]["nodes"]} == {
        target,
        "gold.fct_orders",
        "gold.dim_customers",
        "silver.int_fx_normalized",
        "gold.rpt_executive_kpis",
    }
    assert len(payload["graph"]["edges"]) == 4
    assert all(node["definition"] is None for node in payload["graph"]["nodes"])
    assert SAMPLE.name not in html and "SUM(f.amount_usd)" not in html

    run("drop-script", target, "-o", "selected.sql")
    run("drop-script", target, "--include-dependents", "-o", "broader.sql")
    selected = (folder / "selected.sql").read_text(encoding="utf-8")
    assert "DROP MATERIALIZED VIEW IF EXISTS gold.mv_daily_gmv;" in selected
    assert "rpt_executive_kpis" not in selected
    assert "rpt_executive_kpis" in (folder / "broader.sql").read_text(encoding="utf-8")
    print(f"Installed {wheel.name}{extra} passed the Snowflake checks.")
    print(
        f"::notice title=Installed wheel::Python {sys.version.split()[0]} on {sys.platform}, "
        f"fast={fast}. UTF-16, Snowflake trace, structure-only report and DROP scopes passed."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fast", action="store_true", help="Install the compiled SQLGlot extra.")
    parser.add_argument("--dist", type=Path, help="Verify an existing distribution directory.")
    parser.add_argument("--tag", help="Require this release tag to match the package version.")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="dataflow-wheel-") as tmp:
        check(Path(tmp), fast=args.fast, dist=args.dist and args.dist.resolve(), tag=args.tag)
