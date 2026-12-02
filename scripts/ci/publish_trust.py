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
    return None


def github_repository_path(url: object, repository: str) -> str | None:
    """Return the suffix on the expected repository, preserving case in paths and refs."""
    if not isinstance(url, str) or not url.startswith("https://github.com/"):
        return None
    parts = url.removeprefix("https://github.com/").split("/", 2)
    if len(parts) == 3 and "/".join(parts[:2]).lower() == repository.lower():
        return parts[2]
    return None
