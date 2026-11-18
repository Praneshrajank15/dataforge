// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import type { AnalyzeResponse } from "../types";
import { ClaimDetail } from "./ClaimDetail";
import { EvidenceOverview, type OverviewSelection } from "./EvidenceOverview";

function minimalAnalysis(): AnalyzeResponse {
  const hash = "a".repeat(64);
  return {
    source: {
      name: "hospital_10rows.csv",
      size_bytes: 512,
      sha256: hash,
      rows: 10,
      columns: 2,
      column_names: ["provider_number", "rating"],
    },
    schema_inference: {
      schema_version: "constraint_review_v1",
      source_sha256: hash,
      row_count: 10,
      candidates: [],
    },
    risk_summary: {
      dataset_level: "medium",
      repair_readiness: "partial",
      severity_counts: { safe: 0, review: 1, unsafe: 0 },
      pending_repair_supported_constraints: 0,
      reasons: ["1 flagged cell"],
    },
    issues: [
      {
        column: "rating",
        issue_type: "decimal_shift",
        severity: "review",
        row_indices: [5],
        count: 1,
      },
    ],
    flagged_cells: {
      index: {
        column_indices: [1],
        rows: [5],
      },
      confidence_histogram: [],
      note: "Complete",
      total: 1,
      truncated: false,
      cells: [
        {
          row: 5,
          column: "rating",
          issue_type: "decimal_shift",
          severity: "review",
          confidence: 0.92,
          actual: "45.0",
          expected: "4.5",
          reason: "Decimal shift anomaly",
        },
      ],
    },
    repairs: [],
    verification: {
      safety_verdict: "allow",
      verifier_verdict: "not_run",
      accepted_constraint_ids: [],
      failures: [],
      abstentions: [],
      failure_reasons: [],
    },
    certificate: {
      ok: true,
      checks: [],
    },
    txn_journal: {
      txn_id: "txn-1",
      created_at: "2026-11-14T00:00:00Z",
      source_name: "hospital_10rows.csv",
      source_sha256: hash,
      fixes_count: 0,
      applied: false,
      events: [],
      note: "",
    },
    receipt: {
      schema_version: "1",
      receipt_version: "repair_receipt_v1",
      contract_version: "repair_contract_v2",
      mode: "dry_run",
      applied: false,
      reversible: true,
      source_sha256: hash,
      safety_verdict: "allow",
      verifier_verdict: "not_run",
      issues_count: 1,
      fixes_count: 0,
      candidate_provenance: [],
      root_causes: [],
      candidate_repairs: [],
      proof_obligations: [],
      accepted_constraint_ids: [],
      limitations: [],
      reason: "Held for review",
    },
    apply_handoff: {
      source_name: "hospital_10rows.csv",
      dry_run_command: "dataforge repair hospital_10rows.csv --dry-run",
      apply_command: "dataforge repair hospital_10rows.csv --apply",
      audit_command: "dataforge audit txn-1",
      revert_command: "dataforge revert txn-1",
      note: "",
    },
    limitations: [],
    meta: {
      api_version: "0.1.0",
      contract_version: "repair_contract_v2",
    },
  };
}

function Harness({ analysis }: { analysis: AnalyzeResponse }) {
  const [selection, setSelection] = useState<OverviewSelection | null>(null);
  return (
    <div>
      <EvidenceOverview analysis={analysis} onZoom={setSelection} textOnly />
      <ClaimDetail analysis={analysis} selection={selection} onClear={() => setSelection(null)} />
    </div>
  );
}

describe("ClaimDetail focus restoration", () => {
  it("restores focus to the triggering Inspect button when Clear selection is clicked", () => {
    render(<Harness analysis={minimalAnalysis()} />);

    const inspectButton = screen.getByRole("button", { name: "Inspect rating" });
    inspectButton.focus();
    fireEvent.click(inspectButton);

    expect(screen.getByRole("heading", { name: "Claims in rating" })).toBeInTheDocument();

    const clearButton = screen.getByRole("button", { name: "Clear selection" });
    clearButton.focus();
    fireEvent.click(clearButton);

    expect(screen.queryByRole("heading", { name: "Claims in rating" })).toBeNull();
    expect(document.activeElement).toBe(inspectButton);
  });

  it("dismisses ClaimDetail and restores focus when Escape is pressed", () => {
    render(<Harness analysis={minimalAnalysis()} />);

    const inspectButton = screen.getByRole("button", { name: "Inspect rating" });
    fireEvent.click(inspectButton);

    const claimSection = screen.getByRole("region", { name: "Individual claims" });
    fireEvent.keyDown(claimSection, { key: "Escape" });

    expect(screen.queryByRole("heading", { name: "Claims in rating" })).toBeNull();
    expect(document.activeElement).toBe(inspectButton);
  });
});
