"""Assemble and smoke-test a relocatable Windows x64 CLI with no system install."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = "https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg"
RUNTIME_HASH = "dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5"
SAMPLE = "snowflake_medallion.sql"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def download(url: str, expected_hash: str) -> ZipFile:
    with urllib.request.urlopen(url, timeout=90) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != expected_hash:
        raise ValueError(f"Unexpected SHA-256 for {url}")
    return ZipFile(io.BytesIO(data))


def build(wheel: Path, dest: Path) -> str:
    files: dict[str, bytes] = {}
    # Keep the PSF runtime, standard library and licenses. Omit pip and build tools.
    with download(RUNTIME, RUNTIME_HASH) as python:
        for name in python.namelist():
            path = name.removeprefix("tools/")
            if (
                name == path
                or name.endswith("/")
                or path.startswith(("Lib/site-packages/", "Lib/ensurepip/"))
            ):
                continue
            if path.startswith(("Lib/", "DLLs/")) or path.endswith(
                (".dll", "LICENSE.txt", "python.exe")
            ):
                files["runtime/" + path] = python.read(name)
    files["runtime/python313._pth"] = b"Lib\r\nDLLs\r\npackages\r\n"

    def include(package: ZipFile) -> None:
        for name in package.namelist():
            if not name.endswith("/"):
                files["runtime/packages/" + name] = package.read(name)

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    for package_name, suffix in (
        ("pyyaml", "cp313-cp313-win_amd64.whl"),
        ("sqlglot", "py3-none-any.whl"),
    ):
        package = next(p for p in lock["package"] if p["name"] == package_name)
        (item,) = (w for w in package["wheels"] if w["url"].endswith(suffix))
        with download(item["url"], item["hash"].removeprefix("sha256:")) as dependency:
            include(dependency)
    with ZipFile(wheel) as distribution:
        include(distribution)
    files[SAMPLE] = (ROOT / "examples" / SAMPLE).read_bytes()
    files["revenue_union.sql"] = (ROOT / "examples/revenue_union.sql").read_bytes()
    project = ROOT / "examples/dbt_orders"
    for path in project.rglob("*"):
        if path.suffix in {".sql", ".yml"} and path.is_file() and not path.is_symlink():
            files[path.relative_to(project.parent).as_posix()] = path.read_bytes()
    files["DataFlow-LICENSE.txt"] = (ROOT / "LICENSE").read_bytes()
    files["dataflow.cmd"] = (
        b'@echo off\r\n"%~dp0runtime\\python.exe" -I -B -X utf8 -m data_flow_generator.cli %*\r\n'
        b"exit /b %errorlevel%\r\n"
    )
    files["Check sample.cmd"] = (
        '@echo off\r\nsetlocal\r\npushd "%~dp0" || exit /b 1\r\n'
        "call dataflow.cmd --version || goto failed\r\n"
        f"call dataflow.cmd inspect {SAMPLE} || goto failed\r\n"
        f"call dataflow.cmd columns {SAMPLE} gold.mv_daily_gmv gmv_usd || goto failed\r\n"
        "call dataflow.cmd columns revenue_union.sql daily_revenue revenue || goto failed\r\n"
        f"call dataflow.cmd build {SAMPLE} -o sample-report.html || goto failed\r\n"
        "echo Open sample-report.html in this folder to explore the graph.\r\n"
        "set result=0\r\ngoto done\r\n:failed\r\nset result=1\r\n:done\r\npopd\r\n"
        'if not "%~1"=="--ci" pause\r\nexit /b %result%\r\n'
    ).encode()
    files["Read me.txt"] = (
        f"DataFlow Generator {VERSION} for Windows x64\r\n\r\n".encode()
        + b"Keep the runtime and the command files together. "
        b"Extract the entire folder. Double-click Check sample.cmd to create or replace "
        b"sample-report.html here. Expect 19 objects and 20 links.\r\n"
        b"Open sample-report.html and trace gmv_usd. Expect six steps. Expand Aggregation to see the SQL.\r\n\r\n"
        b"To check a UNION and a filter, run this in PowerShell.\r\n"
        b".\\dataflow.cmd columns revenue_union.sql daily_revenue revenue\r\n"
        b"Expect four steps to gross_amount, discount and subtotal. Refunds only filter rows.\r\n\r\n"
        b"To trace a metric through a local dbt project, run this in PowerShell.\r\n"
        b".\\dataflow.cmd columns dbt_orders metric.shop.weekly_sales weekly_sales\r\n"
        b"Expect 13 steps reaching the amount and discount columns on sales.orders.\r\n\r\n"
        b"For your own file, run the following in PowerShell from this folder.\r\n"
        b'.\\dataflow.cmd build "C:\\path to\\your.sql" -o review.html\r\n'
        b".\\dataflow.cmd --help\r\n\r\n"
        b"Save SQL Server scripts as UTF-8 or UTF-16 with a byte order mark.\r\n\r\n"
        b"The kit uses its own Python 3.13.17 interpreter, the locked PyYAML and SQLGlot wheels "
        b"and the tested DataFlow wheel. No system installation or internet access is needed. "
        b"Full reports contain SQL and metadata. Use --structure-only to omit them. "
        b"Names and relationships remain visible.\r\n"
    )
    manifest = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    )
    files["SHA256SUMS.txt"] = manifest.encode()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(dest, "w") as archive:
        for name, data in sorted(files.items()):
            if (
                ".." in PurePosixPath(name).parts
                or name.startswith("/")
                or "\\" in name
                or ":" in name
            ):
                raise ValueError(f"Invalid package path {name!r}")
            info = ZipInfo(f"DataFlow-Generator/{name}")
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    return hashlib.sha256(manifest.encode()).hexdigest()


def check(dest: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="DataFlow Å ") as temp:
        with ZipFile(dest) as archive:
            archive.extractall(temp)
        cwd = Path(temp) / "DataFlow-Generator"
        for line in (cwd / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
            checksum, name = line.split("  ", 1)
            assert hashlib.sha256((cwd / name).read_bytes()).hexdigest() == checksum, name
        result = subprocess.check_output(
            ["cmd.exe", "/d", "/c", "call", "Check sample.cmd", "--ci"],
            cwd=cwd,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        assert f"dataflow {VERSION}" in result and "gold.mv_daily_gmv.gmv_usd" in result
        assert "archived_orders.subtotal --[direct]--> all_sales.net_amount" in result
        assert "all_sales.net_amount --[aggregation]--> daily_revenue.revenue" in result
        html = (cwd / "sample-report.html").read_text(encoding="utf-8")
        graph = json.loads(
            html.split('id="dataflow-payload" type="application/json">')[1].split("</script>")[0]
        )["graph"]
        assert len(graph["nodes"]) == 19 and len(graph["edges"]) == 20
        script = cwd / "Årsrapport.sql"
        script.write_text(
            "-- Microsoft SQL Server\nCREATE TABLE orders([beløp] INT);\n"
            "CREATE VIEW totals AS SELECT [beløp] FROM orders;",
            encoding="utf-16",
        )
        report = subprocess.check_output(
            [
                "cmd.exe",
                "/d",
                "/c",
                "call",
                "dataflow.cmd",
                "build",
                script.name,
                "--format",
                "json",
                "-o",
                "-",
            ],
            cwd=cwd,
            encoding="utf-8",
            timeout=90,
        )
        assert json.loads(report)["edges"][0]["column_lineage"][0]["source_column"] == "beløp"
        trace = subprocess.check_output(
            [
                "cmd.exe",
                "/d",
                "/c",
                "call",
                "dataflow.cmd",
                "columns",
                "dbt_orders",
                "metric.shop.weekly_sales",
                "weekly_sales",
            ],
            cwd=cwd,
            encoding="utf-8",
            timeout=90,
        )
        assert trace.count("-->") == 13
        for column in ("amount", "discount"):
            assert f"source.shop.sales.orders.{column} --[direct]-->" in trace
        print("::notice title=dbt metric::13 mappings from weekly_sales to amount and discount.")
        print(
            "::notice title=Windows CLI::Extracted hashes, UTF-16 import and Unicode column passed."
        )
        print("Extracted Windows CLI passed the Snowflake trace and report checks.")


if __name__ == "__main__":
    wheel = ROOT / f"dist/data_flow_generator-{VERSION}-py3-none-any.whl"
    dest = ROOT / "dist/DataFlow-Generator-Windows-x64.zip"
    digest = build(wheel, dest)
    if sys.platform == "win32":
        check(dest)
    print(f"::notice title=Windows CLI manifest SHA-256::{digest}")
