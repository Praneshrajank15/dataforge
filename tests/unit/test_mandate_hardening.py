"""Runnable proof and regression guards from the Mandate project review (Stages 1-4).

Each test pins a concrete vulnerability, soundness bug, silent data-corruption path, or
operational defect verified during the Mandate review so the entire problem class cannot
regress.
"""

from __future__ import annotations

from pathlib import Path

from dataforge import (
    ReferenceGazetteer,
    RepairPipelineRequest,
    Schema,
    run_repair_pipeline,
)
from dataforge.attestation import verify_attestation
from dataforge.cli.common import schema_from_mapping, schema_to_mapping
from dataforge.cli.emit import attest_result
from dataforge.verifier.schema import FunctionalDependency


class TestStage1BaselineAndWireIntegrity:
    """Stage 1: reference_mapping schema round-trip and --schema + --gazetteer attestation."""

    def test_schema_from_mapping_roundtrips_reference_mapping(self) -> None:
        original = Schema(
            columns={"id": "int"},
            functional_dependencies=(
                FunctionalDependency(
                    determinant=("zip",),
                    dependent="city",
                    reference_mapping=((("10001",), "NYC"), (("30303",), "ATLANTA")),
                ),
            ),
        )
        roundtripped = schema_from_mapping(schema_to_mapping(original))
        assert roundtripped == original
        assert roundtripped.functional_dependencies[0].reference_mapping == (
            (("10001",), "NYC"),
            (("30303",), "ATLANTA"),
        )

    def test_attest_result_succeeds_with_both_schema_and_gazetteer(self, tmp_path: Path) -> None:
        csv_path = tmp_path / "orders.csv"
        csv_path.write_text("id,zip,city\n1,10001,NYX\n", encoding="utf-8")
        schema_path = tmp_path / "orders.yaml"
        schema_path.write_text("columns:\n  id: int\n", encoding="utf-8")
        gazetteer = ReferenceGazetteer.from_records(
            [{"zip": "10001", "city": "NYC"}],
            key_columns=["zip"],
            value_columns=["city"],
            name="usps",
        )
        result = run_repair_pipeline(
            RepairPipelineRequest(
                source_path=csv_path,
                mode="apply",
                schema=Schema(columns={"id": "int"}),
                gazetteer=gazetteer,
            )
        )
        assert result.receipt.applied is True
        emission = attest_result(result, source_path=csv_path, schema_path=schema_path)
        assert "attestation" in emission, emission
        verified = verify_attestation(emission["attestation"], data_bytes=csv_path.read_bytes())
        assert verified.ok, [f.as_dict() for f in verified.failures]
