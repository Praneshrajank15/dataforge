"""Authorized GitHub publication source for each released DataForge edition."""

_ORIGINAL_PACKAGES = {
    "dataforge_07",
    "dataforge_07_mcp",
    "dataforge_07_dbt",
    "dataforge_07_evals",
    "dataforge_07_agent_patterns",
}
_WRITE_SAFETY_PACKAGES = {"dataforge_07", "dataforge_07_mcp", "dataforge_07_dbt"}


def trusted_publish_source(package_name: str, version: str) -> tuple[str, str] | None:
    """Return the authorized repository and Git ref for a recorded package edition."""
    if version == "0.1.0" and package_name in _ORIGINAL_PACKAGES:
        return "Aegis15/dataforge", "refs/heads/main"
    if version == "0.1.1" and package_name in _WRITE_SAFETY_PACKAGES:
        return "praneshrajan15/dataforge", "refs/heads/codex/dataforge-write-safety"
    if version == "0.1.2" and package_name in {"dataforge_07", "dataforge_07_mcp"}:
        return "praneshrajan15/dataforge", "refs/heads/codex/release-0.1.2"
    if version == "0.1.2" and package_name == "dataforge_07_dbt":
        return "praneshrajan15/dataforge", "refs/heads/main"
    return None


def github_repository_path(url: object, repository: str) -> str | None:
    """Return the suffix on the expected repository, preserving case in paths and refs."""
    if not isinstance(url, str) or not url.startswith("https://github.com/"):
        return None
    parts = url.removeprefix("https://github.com/").split("/", 2)
    if len(parts) == 3 and "/".join(parts[:2]).lower() == repository.lower():
        return parts[2]
    return None


def registry_smoke_matches(
    log: object, *, index: str, package: str, version: str, wheel_sha256: str
) -> bool:
    """Bind current smoke evidence to the installed artifact and retain the archived format."""
    if not isinstance(log, dict) or log.get("ok") is not True:
        return False
    if version == "0.1.0":
        return True
    release = log.get("registry_release")
    return (
        isinstance(release, dict)
        and release.get("index") == index
        and release.get("package") == package
        and release.get("version") == version
        and release.get("wheel_sha256") == wheel_sha256
        and release.get("approved_batch_smoke") is True
        and (
            (package, version) != ("dataforge_07_dbt", "0.1.2")
            or release.get("relation_binding_and_revert_smoke") is True
        )
    )
