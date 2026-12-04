"""Tests for PyPI publication evidence generation."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from scripts.ci import pypi_publish_report


def _hash(index: str, package: str, kind: str) -> str:
    return hashlib.sha256(f"{index}:{package}:{kind}".encode()).hexdigest()


def _download_url(index: str, filename: str) -> str:
    return f"https://files.example/{index}/{filename}"


def _provenance_url(index: str, package: str, filename: str, version: str) -> str:
    return f"https://{index}.example/integrity/{package}/{version}/{filename}/provenance"


def _project_payload(package: str, index: str, version: str) -> dict[str, Any]:
    wheel = f"{package}-{version}-py3-none-any.whl"
    sdist = f"{package}-{version}.tar.gz"
    return {
        "info": {"version": version},
        "releases": {
            version: [
                {
                    "filename": wheel,
                    "packagetype": "bdist_wheel",
                    "url": _download_url(index, wheel),
                    "upload_time_iso_8601": "2026-06-03T00:00:00.000000Z",
                    "digests": {"sha256": _hash(index, package, "wheel")},
                },
                {
                    "filename": sdist,
                    "packagetype": "sdist",
                    "url": _download_url(index, sdist),
                    "upload_time_iso_8601": "2026-06-03T00:01:00.000000Z",
                    "digests": {"sha256": _hash(index, package, "sdist")},
                },
            ]
        },
    }


def _simple_payload(package: str, index: str, version: str) -> dict[str, Any]:
    wheel = f"{package}-{version}-py3-none-any.whl"
    sdist = f"{package}-{version}.tar.gz"
    return {
        "files": [
            {"filename": wheel, "provenance": _provenance_url(index, package, wheel, version)},
            {"filename": sdist, "provenance": _provenance_url(index, package, sdist, version)},
        ]
    }


def _statement(filename: str, sha256: str) -> str:
    payload = {
        "predicateType": pypi_publish_report.PUBLISH_ATTESTATION_PREDICATE,
        "subject": [{"name": filename, "digest": {"sha256": sha256}}],
    }
    return base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _provenance_payload(package: str, index: str, filename: str, version: str) -> dict[str, Any]:
    kind = "wheel" if filename.endswith(".whl") else "sdist"
    workflow = (
        pypi_publish_report.PYPI_WORKFLOWS[package]
        if index == "pypi"
        else pypi_publish_report.TESTPYPI_WORKFLOWS[package]
    )
    source = pypi_publish_report.trusted_publish_source(package, version, index=index)
    assert source is not None
    repository, ref = source
    sha256 = _hash(index, package, kind)
    return {
        "trusted_publisher": {
            "repository": repository,
            "workflow": workflow,
            "ref": ref,
            "identity": f"https://github.com/{repository}/.github/workflows/{workflow}@{ref}",
            "oidc_issuer": pypi_publish_report.EXPECTED_OIDC_ISSUER,
        },
        "attestation_bundles": [
            {"attestations": [{"envelope": {"statement": _statement(filename, sha256)}}]}
        ],
    }


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch, *, versions: dict[str, str] | None = None
) -> None:
    published_versions = versions or dict.fromkeys(pypi_publish_report.PACKAGES, "0.1.0")

    def fake_fetch_json(url: str) -> dict[str, Any]:
        for package, version in published_versions.items():
            for index in ("pypi", "testpypi"):
                wheel = f"{package}-{version}-py3-none-any.whl"
                sdist = f"{package}-{version}.tar.gz"
                if url == _provenance_url(index, package, wheel, version):
                    return _provenance_payload(package, index, wheel, version)
                if url == _provenance_url(index, package, sdist, version):
                    return _provenance_payload(package, index, sdist, version)
            if f"/pypi/{package}/json" in url:
                found_index = "testpypi" if "test.pypi.org" in url else "pypi"
                return _project_payload(package, found_index, version)
            if f"/simple/{package.replace('_', '-')}/" in url:
                found_index = "testpypi" if "test.pypi.org" in url else "pypi"
                return _simple_payload(package, found_index, version)
        raise AssertionError(url)

    def fake_fetch_bytes(url: str) -> bytes:
        for package, version in published_versions.items():
            for index in ("pypi", "testpypi"):
                for kind, filename in (
                    ("wheel", f"{package}-{version}-py3-none-any.whl"),
                    ("sdist", f"{package}-{version}.tar.gz"),
                ):
                    if url == _download_url(index, filename):
                        return f"{index}:{package}:{kind}".encode()
        raise AssertionError(url)

    monkeypatch.setattr(pypi_publish_report, "_fetch_json", fake_fetch_json)
    monkeypatch.setattr(pypi_publish_report, "_fetch_bytes", fake_fetch_bytes)


def test_generate_publish_report_uses_public_metadata_and_smoke_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report is generated only from public metadata plus stored smoke logs."""
    evidence_root = tmp_path / "evidence"
    smoke_dir = evidence_root / "pypi"
    smoke_dir.mkdir(parents=True)
    for package in pypi_publish_report.PACKAGES:
        (smoke_dir / f"{package}-testpypi-smoke.json").write_text('{"ok": true}', encoding="utf-8")
        (smoke_dir / f"{package}-pypi-smoke.json").write_text('{"ok": true}', encoding="utf-8")

    _install_fakes(monkeypatch)
    report = pypi_publish_report.generate_report(
        version="0.1.0",
        workflow_run_url="https://github.com/Aegis15/dataforge/actions/runs/1",
        evidence_root=evidence_root,
        smoke_log_dir="pypi",
    )

    assert report.schema_version == "dataforge_pypi_publish_report_v2"
    assert {item.name for item in report.packages} == set(pypi_publish_report.PACKAGES)
    assert all(item.trusted_publishing for item in report.packages)
    assert all(item.attestations for item in report.packages)
    for item in report.packages:
        normalized = item.name.replace("_", "-")
        assert item.pypi.project_url == f"https://pypi.org/project/{normalized}/"
        assert item.testpypi.project_url == f"https://test.pypi.org/project/{normalized}/"
        assert item.pypi.wheel.sha256 == _hash("pypi", item.name, "wheel")
        assert item.pypi.sdist.sha256 == _hash("pypi", item.name, "sdist")
        assert (
            item.testpypi.wheel.trusted_publisher.workflow
            == (pypi_publish_report.TESTPYPI_WORKFLOWS[item.name])
        )
        assert (
            item.pypi.sdist.trusted_publisher.workflow
            == (pypi_publish_report.PYPI_WORKFLOWS[item.name])
        )


def test_generate_report_uses_each_packages_checkout_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_versions = dict.fromkeys(pypi_publish_report.PACKAGES, "0.1.0")
    for package in ("dataforge_07", "dataforge_07_mcp", "dataforge_07_dbt"):
        expected_versions[package] = "0.1.1"
    evidence_root = tmp_path / "evidence"
    smoke_dir = evidence_root / "pypi"
    smoke_dir.mkdir(parents=True)
    for package, relative in pypi_publish_report.PACKAGE_PROJECT_FILES.items():
        project_file = tmp_path / relative
        project_file.parent.mkdir(parents=True, exist_ok=True)
        project_file.write_text(
            f'[project]\nname = "{package}"\nversion = "{expected_versions[package]}"\n',
            encoding="utf-8",
        )
        for index in ("pypi", "testpypi"):
            relative_log = pypi_publish_report._smoke_path(
                "pypi", package, index, expected_versions[package]
            )
            (evidence_root / relative_log).write_text(
                json.dumps(
                    {
                        "ok": True,
                        "registry_release": {
                            "index": index,
                            "package": package,
                            "version": expected_versions[package],
                            "wheel_sha256": hashlib.sha256(
                                f"{index}:{package}:wheel".encode()
                            ).hexdigest(),
                            "approved_batch_smoke": True,
                        },
                    }
                ),
                encoding="utf-8",
            )
    _install_fakes(monkeypatch, versions=expected_versions)

    versions = pypi_publish_report._checkout_versions(tmp_path)
    report = pypi_publish_report.generate_report(
        package_versions=versions,
        workflow_run_url="https://github.com/Aegis15/dataforge/actions/runs/1",
        evidence_root=evidence_root,
        smoke_log_dir="pypi",
    )

    assert versions == expected_versions
    assert {entry.name: entry.version for entry in report.packages} == expected_versions
    for entry in report.packages:
        expected_version = expected_versions[entry.name]
        for index_state in (entry.pypi, entry.testpypi):
            assert index_state.wheel.filename == f"{entry.name}-{expected_version}-py3-none-any.whl"
            assert index_state.sdist.filename == f"{entry.name}-{expected_version}.tar.gz"

    package, version = "dataforge_07", "0.1.3"
    landing = {"pypi": "codex/release-0.1.3", "testpypi": "codex/dataforge-0.1.3-testpypi"}
    for index, branch in landing.items():
        assert pypi_publish_report.trusted_publish_source(package, version, index=index) == (
            "praneshrajan15/dataforge",
            f"refs/heads/{branch}",
        )
    source = pypi_publish_report.PublisherEvidence(
        repository="praneshrajan15/dataforge",
        workflow=pypi_publish_report.PYPI_WORKFLOWS[package],
        ref=f"refs/heads/{landing['testpypi']}",
        identity=(
            "https://github.com/praneshrajan15/dataforge/.github/workflows/"
            f"{pypi_publish_report.PYPI_WORKFLOWS[package]}@refs/heads/{landing['testpypi']}"
        ),
        oidc_issuer=pypi_publish_report.EXPECTED_OIDC_ISSUER,
    )
    with pytest.raises(RuntimeError, match="Trusted Publisher identity"):
        pypi_publish_report._validate_publisher(
            source,
            index="pypi",
            package=package,
            version=version,
            expected_workflow=source.workflow,
        )


def test_generate_report_requires_exact_package_version_keys(tmp_path: Path) -> None:
    versions = dict.fromkeys(pypi_publish_report.PACKAGES, "0.1.0")
    versions["unknown_package"] = versions.pop("dataforge_07")

    with pytest.raises(RuntimeError, match="missing.*dataforge_07.*unexpected.*unknown_package"):
        pypi_publish_report.generate_report(
            package_versions=versions,
            workflow_run_url="https://github.com/Aegis15/dataforge/actions/runs/1",
            evidence_root=tmp_path,
            smoke_log_dir="pypi",
        )


def test_current_registry_smoke_must_match_its_wheel() -> None:
    evidence = {
        "ok": True,
        "registry_release": {
            "index": "pypi",
            "package": "dataforge_07",
            "version": "0.1.1",
            "wheel_sha256": "a" * 64,
            "approved_batch_smoke": True,
        },
    }
    matches = pypi_publish_report.registry_smoke_matches
    expected = {"index": "pypi", "package": "dataforge_07", "version": "0.1.1"}
    assert matches(evidence, **expected, wheel_sha256="a" * 64)
    assert not matches(evidence, **expected, wheel_sha256="b" * 64)
    assert not matches({"ok": True}, **expected, wheel_sha256="a" * 64)


def test_dbt_012_evidence_requires_main_and_relation_binding() -> None:
    package, version = "dataforge_07_dbt", "0.1.2"
    assert pypi_publish_report.trusted_publish_source(package, version, index="pypi") == (
        "praneshrajan15/dataforge",
        "refs/heads/main",
    )
    expected = {"index": "pypi", "package": package, "version": version, "wheel_sha256": "a" * 64}
    release = {**expected, "approved_batch_smoke": True}
    evidence = {"ok": True, "registry_release": release}
    assert not pypi_publish_report.registry_smoke_matches(evidence, **expected)
    release["relation_binding_and_revert_smoke"] = True
    assert pypi_publish_report.registry_smoke_matches(evidence, **expected)


def test_generate_publish_report_refuses_missing_smoke_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing smoke logs keep publication evidence from being generated."""
    _install_fakes(monkeypatch)

    with pytest.raises(RuntimeError, match="Smoke log does not exist"):
        pypi_publish_report.generate_report(
            version="0.1.0",
            workflow_run_url="https://github.com/Aegis15/dataforge/actions/runs/1",
            evidence_root=tmp_path / "evidence",
            smoke_log_dir="pypi",
        )


def test_generate_publish_report_refuses_wrong_publisher_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provenance must identify the configured workflow for the package and index."""
    evidence_root = tmp_path / "evidence"
    smoke_dir = evidence_root / "pypi"
    smoke_dir.mkdir(parents=True)
    for package in pypi_publish_report.PACKAGES:
        (smoke_dir / f"{package}-testpypi-smoke.json").write_text('{"ok": true}', encoding="utf-8")
        (smoke_dir / f"{package}-pypi-smoke.json").write_text('{"ok": true}', encoding="utf-8")

    _install_fakes(monkeypatch)
    original_fetch_json = pypi_publish_report._fetch_json

    def fake_fetch_json(url: str) -> dict[str, Any]:
        payload = original_fetch_json(url)
        if "/integrity/dataforge_07/0.1.0/" in url:
            payload["trusted_publisher"]["workflow"] = "wrong.yml"
        return payload

    monkeypatch.setattr(pypi_publish_report, "_fetch_json", fake_fetch_json)
    with pytest.raises(RuntimeError, match="Trusted Publisher workflow"):
        pypi_publish_report.generate_report(
            version="0.1.0",
            workflow_run_url="https://github.com/Aegis15/dataforge/actions/runs/1",
            evidence_root=evidence_root,
            smoke_log_dir="pypi",
        )
