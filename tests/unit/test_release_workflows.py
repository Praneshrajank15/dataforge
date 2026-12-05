"""Release workflow guard tests for PyPI and TestPyPI publishing."""

from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("unpinned", "resolved_version", "bad_digest", "accepted"),
    [
        (True, "0.1.2", False, True),
        (True, "0.1.2", True, False),
        (False, "0.1.3", False, True),
        (False, "0.1.2", False, False),
        (False, "0.1.3", True, False),
    ],
)
def test_registry_smoke_keeps_checkout_and_resolver_versions_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unpinned: bool,
    resolved_version: str,
    bad_digest: bool,
    accepted: bool,
) -> None:
    scripts = tmp_path / "scripts" / "ci"
    scripts.mkdir(parents=True)
    core = "dataforge-07"
    package = "dataforge-07-mcp"
    checkout_version = "0.1.3"
    for relative in ("pyproject.toml", "dataforge-mcp/pyproject.toml"):
        project = tmp_path / relative
        project.parent.mkdir(parents=True, exist_ok=True)
        project.write_text(f'[project]\nversion = "{checkout_version}"\n', encoding="utf-8")

    script = runpy.run_path(str(PROJECT_ROOT / "scripts/ci/registry_approval_smoke.py"))
    verify = script["_verify"]
    monkeypatch.setitem(verify.__globals__, "__file__", str(scripts / "registry_approval_smoke.py"))
    installed = False
    receiver_args: list[str] = []
    lookups: list[tuple[str, str]] = []
    output = tmp_path / "evidence"
    # A compatible dependency can resolve to a different release than the ordinary input package.
    core_version = "0.1.1" if unpinned else checkout_version
    versions = {core: core_version, package: resolved_version}
    reported_version = resolved_version

    def artifact_url(name: str, version: str) -> str:
        return f"https://files.pythonhosted.org/{name}-{version}-py3-none-any.whl"

    def lookup(index: str, name: str, version: str, attempts: int) -> tuple[str, str]:
        lookups.append((name, version))
        assert index == "pypi"
        assert attempts == 1
        if unpinned and not installed:
            raise HTTPError(artifact_url(name, version), 404, "Candidate absent", {}, None)
        return artifact_url(name, version), "a" * 64

    def run(command: list[str], **kwargs: Any) -> None:
        nonlocal installed
        assert kwargs["check"] is True
        if "--report" in command:
            assert command[-1] == (package if unpinned else f"{package}=={checkout_version}")
            installed = True
            entries = [
                {
                    "metadata": {"name": name, "version": version},
                    "download_info": {
                        "url": artifact_url(name, version),
                        "archive_info": {
                            "hashes": {"sha256": "b" * 64 if bad_digest else "a" * 64}
                        },
                    },
                }
                for name, version in versions.items()
            ]
            report = Path(command[command.index("--report") + 1])
            report.write_text(json.dumps({"install": entries}), encoding="utf-8")
        elif "--output" in command:
            Path(command[-1]).write_text('{"ok":true}', encoding="utf-8")
        elif command[1] == "-I":
            receiver_args.extend(command[2:])
            receiver = runpy.run_path(str(PROJECT_ROOT / "scripts/ci/installed_approved_batch.py"))
            main = receiver["main"]

            async def check_mcp(directory: Path) -> None:
                assert directory.is_dir()

            monkeypatch.setitem(main.__globals__, "check_mcp", check_mcp)
            modules = {
                "dataforge": SimpleNamespace(__version__=core_version),
                "dataforge_mcp": SimpleNamespace(__version__=reported_version),
            }
            monkeypatch.setitem(
                main.__globals__,
                "importlib",
                SimpleNamespace(
                    import_module=modules.__getitem__,
                    metadata=SimpleNamespace(version=versions.__getitem__),
                ),
            )
            monkeypatch.setattr(sys, "argv", command[2:])
            main()

    monkeypatch.setitem(verify.__globals__, "_await_wheel", lookup)
    monkeypatch.setattr(script["subprocess"], "run", run)

    if not accepted:
        with pytest.raises(ValueError, match="does not match the requested registry artifact"):
            verify("pypi", package, output, by_name=not unpinned, unpinned=unpinned)
        assert not receiver_args
        return

    verify("pypi", package, output, by_name=not unpinned, unpinned=unpinned)
    assert dict(lookups) == versions
    assert receiver_args[1:3] == ["registry", package]
    runtime_path = output / f"{package}-writer-versions.json"
    assert receiver_args[-3:] == [core_version, resolved_version, str(runtime_path)]
    assert json.loads(runtime_path.read_text(encoding="utf-8")) == versions
    smoke = output / f"dataforge_07_mcp-pypi-{resolved_version}-smoke.json"
    release = json.loads(smoke.read_text(encoding="utf-8"))["registry_release"]
    assert release["version"] == resolved_version
    assert release["core_version"] == core_version
    if not unpinned:
        reported_version = "0.1.0"
        with pytest.raises(ValueError, match="Writer runtime versions"):
            verify("pypi", package, output, by_name=True)
        assert json.loads(smoke.read_text(encoding="utf-8"))["ok"] is False


def test_pypi_workflow_refuses_prerelease_versions() -> None:
    """The real PyPI workflow must not publish RC metadata by accident."""
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "publish-dataforge.yml").read_text(
        encoding="utf-8"
    )

    assert "Refuse prerelease versions on PyPI" in workflow
    assert '("a", "b", "rc", ".dev")' in workflow
    assert "pypa/gh-action-pypi-publish@release/v1" in workflow
    assert "repository-url: https://test.pypi.org/legacy/" not in workflow


def test_testpypi_workflow_uses_trusted_publishing_and_installed_smoke() -> None:
    """The TestPyPI workflow publishes only to TestPyPI and smokes the artifact."""
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "publish-testpypi.yml").read_text(
        encoding="utf-8"
    )

    assert "workflow_dispatch:" in workflow
    assert "environment: testpypi" in workflow
    assert "id-token: write" in workflow
    assert "repository-url: https://test.pypi.org/legacy/" in workflow
    assert "--extra-index-url https://pypi.org/simple/" in workflow
    assert 'Path("pyproject.toml")' in workflow
    assert '"dataforge_07[bench]==${PACKAGE_VERSION}"' in workflow
    assert "dataforge_07==0.1.0" not in workflow
    assert "scripts/ci/installed_cli_smoke.py" in workflow
    assert "dataforge-testpypi-installed-cli-smoke" in workflow


def test_all_dataforge07_publish_workflows_exist_and_use_oidc() -> None:
    """Every public distribution must have TestPyPI and PyPI Trusted Publishing workflows."""
    workflows = {
        "dataforge_07": ("publish-testpypi.yml", "publish-dataforge.yml", "v*"),
        "dataforge_07_mcp": (
            "publish-dataforge-mcp-testpypi.yml",
            "publish-dataforge-mcp.yml",
            "dataforge-mcp-v*",
        ),
        "dataforge_07_evals": (
            "publish-dataforge-evals-testpypi.yml",
            "publish-dataforge-evals.yml",
            "dataforge-evals-v*",
        ),
        "dataforge_07_dbt": (
            "publish-dataforge-dbt-testpypi.yml",
            "publish-dataforge-dbt.yml",
            "dataforge-dbt-v*",
        ),
        "dataforge_07_agent_patterns": (
            "publish-dataforge-agent-patterns-testpypi.yml",
            "publish-dataforge-agent-patterns.yml",
            "dataforge-agent-patterns-v*",
        ),
    }
    for package, (testpypi_name, pypi_name, tag_glob) in workflows.items():
        testpypi = (PROJECT_ROOT / ".github" / "workflows" / testpypi_name).read_text(
            encoding="utf-8"
        )
        pypi = (PROJECT_ROOT / ".github" / "workflows" / pypi_name).read_text(encoding="utf-8")

        assert "environment: testpypi" in testpypi
        assert "id-token: write" in testpypi
        assert "repository-url: https://test.pypi.org/legacy/" in testpypi
        assert package in testpypi
        assert "workflow_dispatch:" in testpypi

        assert "environment: pypi" in pypi
        assert "id-token: write" in pypi
        assert "repository-url: https://test.pypi.org/legacy/" not in pypi
        assert package in pypi
        assert tag_glob in pypi
        assert "==0.1.0" not in pypi
        if package == "dataforge_07_dbt":
            for workflow in (testpypi, pypi):
                assert "python -m venv .registry-dbt" in workflow
                assert (
                    ".registry-dbt/bin/python -I scripts/ci/registry_approval_smoke.py" in workflow
                )
            assert "testpypi dataforge-07-dbt --wait-for-index" in testpypi
            assert "pypi dataforge-07-dbt --by-name --wait-for-index" in pypi
        else:
            assert "PACKAGE_VERSION" in testpypi
            assert "PACKAGE_VERSION" in pypi
