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


class TestStage2ACryptographicAttestationHardening:
    """Stage 2A: signature-stripping refusal, malformed key safety, and witness arithmetic."""

    def test_signature_stripping_rejected_when_pubkey_supplied(self, tmp_path: Path) -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        csv_path = tmp_path / "sig.csv"
        csv_path.write_text(
            "id,zip,city\n1,10001,NYC\n2,10001,NYC\n3,10001,NYX\n", encoding="utf-8"
        )
        schema = Schema(functional_dependencies=(FunctionalDependency(("zip",), "city"),))
        result = run_repair_pipeline(
            RepairPipelineRequest(source_path=csv_path, mode="apply", schema=schema)
        )
        emission = attest_result(result, source_path=csv_path, schema_path=None)
        bare_statement = emission["attestation"]
        pub_raw = Ed25519PrivateKey.generate().public_key().public_bytes_raw()

        ver = verify_attestation(
            bare_statement,
            data_bytes=csv_path.read_bytes(),
            public_key_raw=pub_raw,
        )
        assert not ver.ok
        assert [c.name for c in ver.failures] == ["signature"]
        assert [c.name for c in ver.checks] == ["signature"]

    def test_malformed_pubkey_length_fails_closed_without_crashing(self, tmp_path: Path) -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from dataforge.attestation import sign_attestation

        csv_path = tmp_path / "sig2.csv"
        csv_path.write_text(
            "id,zip,city\n1,10001,NYC\n2,10001,NYC\n3,10001,NYX\n", encoding="utf-8"
        )
        schema = Schema(functional_dependencies=(FunctionalDependency(("zip",), "city"),))
        result = run_repair_pipeline(
            RepairPipelineRequest(source_path=csv_path, mode="apply", schema=schema)
        )
        statement = attest_result(result, source_path=csv_path, schema_path=None)["attestation"]
        envelope = sign_attestation(statement, private_key=Ed25519PrivateKey.generate())

        ver = verify_attestation(envelope, public_key_raw=b"too-short")
        assert not ver.ok
        assert [c.name for c in ver.failures] == ["signature"]

    def test_witness_rejects_bool_negative_and_duplicate_counts(self) -> None:
        from dataforge.attestation import _check_witness

        def _pred(witness: dict[str, object]) -> dict[str, object]:
            return {"fixes": [{"row": 0, "column": "city", "witness": witness}]}

        base = {
            "group_size": 3,
            "support": 2,
            "value_digests": [["a" * 16, 2], ["b" * 16, 1]],
            "truncated": False,
            "new_value_digest": "a" * 16,
            "old_value_digest": "b" * 16,
        }
        assert all(c.ok for c in _check_witness(_pred(base)))

        # Boolean masquerading as int (True == 1 in Python)
        bool_w = {**base, "group_size": True, "support": True}
        assert not all(c.ok for c in _check_witness(_pred(bool_w)))

        # Negative count forging sum == group_size
        neg_w = {
            **base,
            "value_digests": [["a" * 16, 2], ["b" * 16, 2], ["c" * 16, -1]],
        }
        assert not all(c.ok for c in _check_witness(_pred(neg_w)))

        # Duplicate digest keys
        dup_w = {
            **base,
            "value_digests": [["a" * 16, 1], ["a" * 16, 2], ["b" * 16, 1]],
        }
        assert not all(c.ok for c in _check_witness(_pred(dup_w)))
