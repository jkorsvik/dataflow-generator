# /// script
# requires-python = ">=3.12"
# dependencies = ["pypi-attestations==0.0.32", "sigstore==4.6.0"]
# ///
"""Verify PyPI's signed publish attestations against the two tested local files."""

from __future__ import annotations

import argparse
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from pypi_attestations import (
    AttestationType,
    Distribution,
    GitHubPublisher,
    Provenance,
    VerificationError,
)
from sigstore.verify import policy

PROJECT = "data-flow-generator"
PUBLISHER = GitHubPublisher(
    kind="GitHub",
    repository="jkorsvik/dataflow-generator",
    workflow="publish.yml",
    environment="production",
)


def download(version: str, filename: str, project: str = PROJECT) -> bytes:
    url = f"https://pypi.org/integrity/{project}/{version}/{filename}/provenance"
    # Publication may finish before the Integrity API cache refreshes. Only
    # retry transport/availability errors, never a bad signature or identity.
    for delay in (2, 4, 8, 16, 32, 0):
        try:
            with urlopen(url, timeout=20) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code not in (404, 429) and exc.code < 500:
                raise
        except (URLError, TimeoutError):
            pass
        if delay:
            time.sleep(delay)
    raise RuntimeError(f"No provenance available at {url}")


def verify(
    path: Path, raw: bytes, tag: str, commit: str, *, publisher: GitHubPublisher = PUBLISHER
) -> None:
    dist = Distribution.from_file(path)
    provenance = Provenance.model_validate_json(raw)
    repository = f"https://github.com/{publisher.repository}"
    ref = f"refs/tags/{tag}"
    expected = policy.AllOf(
        [
            policy.OIDCIssuerV2("https://token.actions.githubusercontent.com"),
            policy.Identity(identity=f"{repository}/.github/workflows/{publisher.workflow}@{ref}"),
            policy.OIDCSourceRepositoryURI(repository),
            policy.OIDCSourceRepositoryRef(ref),
            policy.OIDCSourceRepositoryDigest(commit),
        ]
    )
    # PyPI reports the environment. The certificate binds the GitHub workflow,
    # repository, tag and commit. The signed statement binds the artifact hash.
    for bundle in provenance.attestation_bundles:
        if bundle.publisher != publisher:
            continue
        for attestation in bundle.attestations:
            kind, _ = attestation.verify(expected, dist)
            if kind == AttestationType.PYPI_PUBLISH_V1:
                print(f"Verified {dist.name}  sha256:{dist.digest}  {tag}@{commit}")
                return
    raise ValueError(f"Missing expected PyPI publish attestation for {dist.name}")


def self_test() -> None:
    """Check a public PyPI reference signature and reject a changed copy before releasing."""
    publisher = GitHubPublisher(
        kind="GitHub",
        repository="pypi/pypi-attestations",
        workflow="release.yml",
        environment="pypi",
    )
    commit = "7951517b72588dd75973cf33d526bb0c620a81bd"
    tag = "v0.0.32"
    name = "pypi_attestations-0.0.32-py3-none-any.whl"
    url = (
        "https://files.pythonhosted.org/packages/f8/93/"
        f"39572a59bf30eab2d4b1d9e998fb6e446427580559ce8d7c2fc3ab1a7efb/{name}"
    )
    with TemporaryDirectory() as folder:
        path = Path(folder) / name
        with urlopen(url, timeout=20) as response:
            path.write_bytes(response.read())
        raw = download(tag[1:], name, "pypi-attestations")
        verify(path, raw, tag, commit, publisher=publisher)
        path.write_bytes(path.read_bytes() + b"changed")
        try:
            verify(path, raw, tag, commit, publisher=publisher)
        except VerificationError:
            print("Rejected an altered copy of the signed reference wheel")
        else:
            raise RuntimeError("Verifier accepted an altered wheel")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--self-test", action="store_true", help="Check a public reference package only"
    )
    mode.add_argument("--tag")
    parser.add_argument("--commit", default="")
    args = parser.parse_args()
    if args.self_test:
        if args.commit:
            parser.error("Use --commit with --tag")
        self_test()
        return
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", args.tag):
        parser.error("Expected a stable tag, e.g. v1.2.0")
    if not re.fullmatch(r"[a-f0-9]{40}", args.commit):
        parser.error("Expected a full GitHub release commit SHA")
    version = args.tag[1:]
    stem = f"data_flow_generator-{version}"
    for filename in (f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"):
        path = args.dist / filename
        if not path.is_file():
            parser.error(f"Missing distribution {path}")
        verify(path, download(version, filename), args.tag, args.commit)


if __name__ == "__main__":
    main()
