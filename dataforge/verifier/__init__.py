"""Verifier exports for DataForge."""

from __future__ import annotations

from typing import Any

__all__ = [
    "AggregateDependency",
    "AcceptedValues",
    "ConstraintIR",
    "DirectVerifier",
    "DomainBound",
    "FunctionalDependency",
    "RegexConstraint",
    "RelationshipConstraint",
    "SMTVerifier",
    "Schema",
    "SchemaToSMT",
    "VerificationResult",
    "VerificationVerdict",
    "constraint_ir_from_schema",
    "explain_unsat_core",
    "resolve_schema_relationships",
]


def __getattr__(name: str) -> Any:
    """Lazily expose verifier symbols without import-time cycles."""
    if name in {
        "AcceptedValues",
        "AggregateDependency",
        "DomainBound",
        "FunctionalDependency",
        "RegexConstraint",
        "RelationshipConstraint",
        "Schema",
        "resolve_schema_relationships",
    }:
        from dataforge.verifier import schema as schema_module

        return getattr(schema_module, name)
    if name in {"ConstraintIR", "constraint_ir_from_schema"}:
        from dataforge.verifier import constraint_ir as constraint_ir_module

        return getattr(constraint_ir_module, name)
    if name in {"SchemaToSMT"}:
        from dataforge.verifier import smt as smt_module

        return getattr(smt_module, name)
    if name == "DirectVerifier":
        from dataforge.verifier import direct as direct_module

        return direct_module.DirectVerifier
    if name in {"VerificationResult", "VerificationVerdict"}:
        from dataforge.verifier import result as result_module

        return getattr(result_module, name)
    if name == "SMTVerifier":
        from dataforge.verifier import gate as gate_module

        return gate_module.SMTVerifier
    if name == "explain_unsat_core":
        from dataforge.verifier import explain as explain_module

        return explain_module.explain_unsat_core
    raise AttributeError(name)
