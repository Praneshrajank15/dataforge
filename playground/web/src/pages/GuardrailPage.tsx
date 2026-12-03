import { DataForgeClient } from "../api";
import { GuardrailVerdictPanel, WouldApplyList } from "../components/agent";
import { ExactBatchHandoff } from "../components/ExactBatchHandoff";
import { BackendStatus } from "../components/mission";
import { CommandRow, EvidenceNote, LoadingState, ProblemBanner } from "../components/primitives";
import { AttestationPanel, CertificatePanel, FailureList, HeldForReviewList, TriageClusterList } from "../components/trust";
import { parseCsvPreview, validateCsvFile } from "../csv";
import { buildGuardrailVerdict } from "../observatory";
import type { ProductRouteId } from "../routes";
import type { AnalyzeResponse, BackendCapability, CsvPreview, DatasetInput, ExternalFix, ProblemDetail, VerifyFixesResponse } from "../types";
import { SAMPLE_OPTIONS, downloadAttestation, downloadCertificate, localProblem, problemFromUnknown } from "../ui/helpers";
import type { WorkState } from "../ui/helpers";
import { ShieldCheck } from "lucide-react";
import { useRef, useState } from "react";
import type { ChangeEvent } from "react";

export function GuardrailPage({
  client,
  capability,
  backendState,
  maxUploadBytes,
  initialDataset = null,
  latestAnalysis = null,
  onBackendRetry,
  onNavigate,
}: {
  client: DataForgeClient;
  capability: BackendCapability | null;
  backendState: WorkState;
  maxUploadBytes: number;
  initialDataset?: DatasetInput | null;
  latestAnalysis?: AnalyzeResponse | null;
  onBackendRetry: () => void;
  onNavigate: (routeId: ProductRouteId) => void;
}) {
  const [file, setFile] = useState<File | null>(() => initialDataset?.file ?? null);
  const [sampleName, setSampleName] = useState<string | null>(() =>
    initialDataset?.source === "sample" ? (initialDataset.sampleName ?? null) : null,
  );
  const [preview, setPreview] = useState<CsvPreview | null>(() => initialDataset?.preview ?? null);
  const [fixes, setFixes] = useState<ExternalFix[]>([]);
  const [proposer, setProposer] = useState("external-agent");
  const [acceptedConstraintIds, setAcceptedConstraintIds] = useState<string[]>([]);
  // Only a DECLARED premise confers write authority since C4; an accepted mined constraint does
  // not. Carried separately so the surface can prove something instead of only ever refusing.
  const [declaredSchema, setDeclaredSchema] = useState<string | null>(null);
  const [confirmEscalations, setConfirmEscalations] = useState(false);
  const [allowUnproven, setAllowUnproven] = useState(false);
  const [scenarioNote, setScenarioNote] = useState<string | null>(null);
  const [result, setResult] = useState<VerifyFixesResponse | null>(null);
  const [state, setState] = useState<WorkState>("idle");
  const [loadingInputs, setLoadingInputs] = useState(false);
  const [problem, setProblem] = useState<ProblemDetail | null>(null);
  const guardrailFileInput = useRef<HTMLInputElement | null>(null);

  const busy = loadingInputs || state === "loading";
  const backendReady = backendState === "ready";
  const canVerify = backendReady && !busy && file !== null && fixes.length > 0;

  function resetOutput() {
    setResult(null);
    setProblem(null);
  }

  async function chooseSample(value: string) {
    if (busy) {
      return;
    }
    resetOutput();
    setScenarioNote(null);
    setFixes([]);
    setAcceptedConstraintIds([]);
    setDeclaredSchema(null);
    setLoadingInputs(true);
    try {
      const sampleFile = await client.sample(value);
      const samplePreview = parseCsvPreview(await sampleFile.text());
      setFile(sampleFile);
      setSampleName(value);
      setPreview(samplePreview);
    } catch (error) {
      setProblem(problemFromUnknown(error));
    } finally {
      setLoadingInputs(false);
    }
  }

  async function onFileChange(event: ChangeEvent<HTMLInputElement>) {
    const chosen = event.target.files?.[0];
    if (!chosen || busy) {
      return;
    }
    resetOutput();
    setScenarioNote(null);
    setFixes([]);
    setAcceptedConstraintIds([]);
    setDeclaredSchema(null);
    const validation = validateCsvFile(chosen, maxUploadBytes);
    if (!validation.ok) {
      setProblem(localProblem(validation.message ?? "The CSV file could not be accepted."));
      return;
    }
    setLoadingInputs(true);
    try {
      const uploadPreview = parseCsvPreview(await chosen.text());
      setFile(chosen);
      setSampleName(null);
      setPreview(uploadPreview);
    } catch (error) {
      setProblem(problemFromUnknown(error));
    } finally {
      setLoadingInputs(false);
    }
  }

  async function loadScenario() {
    if (!sampleName || busy) {
      return;
    }
    resetOutput();
    setLoadingInputs(true);
    try {
      const scenario = await client.verifyScenario(sampleName);
      setFixes(scenario.fixes);
      setAcceptedConstraintIds(scenario.accepted_constraint_ids);
      setDeclaredSchema(scenario.declared_schema);
      setProposer(scenario.proposer);
      setScenarioNote(scenario.note);
    } catch (error) {
      setProblem(problemFromUnknown(error));
    } finally {
      setLoadingInputs(false);
    }
  }

  const heldFromRun = latestAnalysis?.receipt.suggested_fixes ?? [];

  function loadHeldFromRun() {
    if (heldFromRun.length === 0 || busy) {
      return;
    }
    resetOutput();
    setFixes(
      heldFromRun.map((item) => ({
        row: item.row,
        column: item.column,
        new_value: item.new_value,
        expected_old_value: item.old_value ?? null,
      })),
    );
    setAcceptedConstraintIds(latestAnalysis?.receipt.accepted_constraint_ids ?? []);
    if (sampleName === "hospital_10rows") {
      setDeclaredSchema("hospital_10rows");
    }
    setProposer("held-review-promotion");
    setScenarioNote(
      `Loaded ${heldFromRun.length} held suggestion(s) from the active analysis run for guardrail verification.`,
    );
  }

  function updateFix(index: number, patch: Partial<ExternalFix>) {
    resetOutput();
    setFixes((current) => current.map((fix, i) => (i === index ? { ...fix, ...patch } : fix)));
  }

  function addFix() {
    resetOutput();
    setFixes((current) => [...current, { row: 0, column: "", new_value: "" }]);
  }

  function addKeyAddressedFix() {
    resetOutput();
    const defaultKey = preview?.columns[0] ?? "provider_number";
    setFixes((current) => [
      ...current,
      { where: { [defaultKey]: "" }, column: "", new_value: "" },
    ]);
  }

  function removeFix(index: number) {
    resetOutput();
    setFixes((current) => current.filter((_, i) => i !== index));
  }

  async function verify() {
    if (!file || !canVerify) {
      return;
    }
    setState("loading");
    resetOutput();
    try {
      const response = await client.verifyFixes(file, fixes, {
        acceptedConstraintIds,
        proposer,
        confirmEscalations,
        allowUnproven,
        declaredSchema,
      });
      setResult(response);
      setState("ready");
    } catch (error) {
      setResult(null);
      setState("error");
      setProblem(problemFromUnknown(error));
    }
  }

  const verdict = buildGuardrailVerdict(result);

  return (
    <main className="route-page guardrail-page">
      <header className="guardrail-hero">
        <p className="eyebrow">Agent guardrail</p>
        <h1>Verify an untrusted actor&apos;s proposed fixes</h1>
        <p>
          Check proposed cell edits against the declared schema and safety rules. Review the
          result and download its verification certificate. The operator decides which values
          belong in the record. The playground runs every check without writing to your CSV.
        </p>
      </header>

      {!backendReady ? (
        <BackendStatus state={backendState} capability={capability} onRetry={onBackendRetry} />
      ) : null}
      {problem ? <ProblemBanner problem={problem} /> : null}

      <section className="guardrail-setup" aria-label="Guardrail inputs">
        <div className="guardrail-intake">
          <p className="eyebrow">1. Choose a dataset</p>
          <div className="sample-chip-row" role="group" aria-label="Sample datasets">
            {SAMPLE_OPTIONS.map((sample) => (
              <button
                type="button"
                key={sample.value}
                className={
                  sampleName === sample.value ? "sample-chip sample-chip--active" : "sample-chip"
                }
                onClick={() => void chooseSample(sample.value)}
                disabled={busy}
              >
                <strong>{sample.label}</strong>
                <small>{sample.detail}</small>
              </button>
            ))}
          </div>
          <label className="guardrail-upload">
            <span>or upload a CSV</span>
            <input
              ref={guardrailFileInput}
              id="guardrail-csv-upload"
              type="file"
              accept=".csv,text/csv"
              onChange={(event) => void onFileChange(event)}
              disabled={busy}
            />
          </label>
          {preview ? (
            <p className="guardrail-dataset-note" role="status">
              Verifying against <code>{file?.name}</code> &mdash; {preview.columns.length} columns.
            </p>
          ) : (
            <EvidenceNote
              title="No dataset selected"
              body="Pick a sample or upload a CSV to verify proposed fixes against."
            />
          )}
        </div>

        <div className="guardrail-proposals">
          <div className="panel-heading">
            <div>
              <p className="eyebrow">2. Propose fixes</p>
              <h2>Untrusted proposals</h2>
            </div>
            <div className="guardrail-preset-actions">
              {sampleName ? (
                <button
                  type="button"
                  className="ghost-button"
                  onClick={() => void loadScenario()}
                  disabled={busy}
                >
                  Load scripted agent batch
                </button>
              ) : null}
              {heldFromRun.length > 0 ? (
                <button
                  type="button"
                  className="ghost-button"
                  onClick={loadHeldFromRun}
                  disabled={busy}
                >
                  Load held suggestions from run ({heldFromRun.length})
                </button>
              ) : null}
            </div>
          </div>
          {scenarioNote ? <p className="guardrail-scenario-note">{scenarioNote}</p> : null}
          {declaredSchema ? (
            <p className="guardrail-schema-chip" role="status">
              <ShieldCheck aria-hidden="true" /> Declared schema &mdash; correctly-typed edits can be
              proven. This verifies fixes someone else proposed; it is not DataForge finding
              repairs.
            </p>
          ) : (
            <p className="guardrail-schema-chip guardrail-schema-chip--none">
              No declared schema &mdash; proposals can only be held, never proven.{" "}
              {acceptedConstraintIds.length > 0
                ? `${acceptedConstraintIds.length} mined constraint${
                    acceptedConstraintIds.length === 1 ? "" : "s"
                  } accepted in review, which is not evidence enough to authorise a write.`
                : null}
            </p>
          )}

          {fixes.length > 0 ? (
            <fieldset className="fix-editor-lock" disabled={busy} aria-label="Proposed fixes">
              <ul className="fix-editor">
              {fixes.map((fix, index) => {
                const whereEntries = fix.where ? Object.entries(fix.where) : null;
                const whereKey = whereEntries?.[0]?.[0] ?? "";
                const whereVal = whereEntries?.[0]?.[1] ?? "";
                return (
                  <li className="fix-editor__row" key={index}>
                    {whereEntries ? (
                      <>
                        <label>
                          <span>Where key</span>
                          <input
                            type="text"
                            value={whereKey}
                            onChange={(event) =>
                              updateFix(index, {
                                where: { [event.target.value]: whereVal },
                              })
                            }
                          />
                        </label>
                        <label>
                          <span>Where value</span>
                          <input
                            type="text"
                            value={whereVal}
                            onChange={(event) =>
                              updateFix(index, {
                                where: { [whereKey || "id"]: event.target.value },
                              })
                            }
                          />
                        </label>
                      </>
                    ) : (
                      <label>
                        <span>Row</span>
                        <input
                          type="number"
                          min={0}
                          value={fix.row ?? 0}
                          onChange={(event) =>
                            updateFix(index, { row: Number(event.target.value) || 0 })
                          }
                        />
                      </label>
                    )}
                    <label>
                      <span>Column</span>
                      <input
                        type="text"
                        value={fix.column}
                        onChange={(event) => updateFix(index, { column: event.target.value })}
                      />
                    </label>
                    <label>
                      <span>New value</span>
                      <input
                        type="text"
                        value={fix.new_value}
                        onChange={(event) => updateFix(index, { new_value: event.target.value })}
                      />
                    </label>
                    <div className="fix-editor__expected">
                      <label className="fix-editor__match">
                        <input
                          type="checkbox"
                          checked={fix.expected_old_value != null}
                          onChange={(event) =>
                            updateFix(index, { expected_old_value: event.target.checked ? "" : null })
                          }
                        />
                        <span>Match old value</span>
                      </label>
                      <label>
                        <span>Expected old value</span>
                        <input
                          type="text"
                          value={fix.expected_old_value ?? ""}
                          disabled={fix.expected_old_value == null}
                          onChange={(event) =>
                            updateFix(index, { expected_old_value: event.target.value })
                          }
                        />
                      </label>
                    </div>
                    <button
                      type="button"
                      className="fix-editor__remove"
                      aria-label={`Remove fix ${index + 1}`}
                      onClick={() => removeFix(index)}
                    >
                      Remove
                    </button>
                  </li>
                );
              })}
              </ul>
            </fieldset>
          ) : (
            <EvidenceNote
              title="No proposals yet"
              body="Add a fix or load the scripted agent batch to see the guardrail in action."
            />
          )}

          <div className="guardrail-controls">
            <button type="button" className="ghost-button" onClick={addFix} disabled={busy}>
              Add fix
            </button>
            <button
              type="button"
              className="ghost-button"
              onClick={addKeyAddressedFix}
              disabled={busy}
            >
              Add key-addressed fix (where)
            </button>
            <label className="guardrail-field">
              <span>Proposer</span>
              <input
                type="text"
                value={proposer}
                disabled={busy}
                onChange={(event) => {
                  resetOutput();
                  setProposer(event.target.value);
                }}
              />
            </label>
            <label className="guardrail-toggle">
              <input
                type="checkbox"
                checked={confirmEscalations}
                disabled={busy}
                onChange={(event) => {
                  resetOutput();
                  setConfirmEscalations(event.target.checked);
                }}
              />
              <span>Evaluate escalated proposals in this dry run</span>
            </label>
            <label className="guardrail-toggle">
              <input
                type="checkbox"
                checked={allowUnproven}
                disabled={busy}
                onChange={(event) => {
                  resetOutput();
                  setAllowUnproven(event.target.checked);
                }}
              />
              <span>Allow unproven</span>
            </label>
          </div>

          <button
            type="button"
            className="primary-button guardrail-verify"
            onClick={() => void verify()}
            disabled={!canVerify}
          >
            <ShieldCheck aria-hidden="true" /> Verify proposed fixes
          </button>
        </div>
      </section>

      {loadingInputs ? <LoadingState label="Loading guardrail inputs" /> : null}
      {state === "loading" ? <LoadingState label="Verifying proposed fixes" /> : null}

      {result ? (
        <>
          <GuardrailVerdictPanel verdict={verdict} />
          <WouldApplyList fixes={result.would_apply} />
          <TriageClusterList clusters={result.receipt.triage_clusters ?? []} />
          <HeldForReviewList items={result.receipt.suggested_fixes ?? []} />
          {result.verification.failures.length > 0 ? (
            <FailureList
              failures={result.verification.failures}
              onSelect={() => {}}
              titleId="guardrail-failures-title"
            />
          ) : null}
          <CertificatePanel
            certificate={result.certificate}
            independentVerification={result.receipt.independent_verification ?? "not_run"}
            auditCommand={result.apply_handoff.audit_command}
            onDownload={() => downloadCertificate(result)}
          />
          {result.attestation ? (
            <AttestationPanel
              attestation={result.attestation}
              sourceSha256={result.source.sha256}
              sourceName={result.source.name}
              onDownloadAttestation={() =>
                downloadAttestation(result.attestation!.statement, result.source.sha256)
              }
            />
          ) : null}
          {result.exact_batch ? (
            <ExactBatchHandoff batch={result.exact_batch} />
          ) : (
            <EvidenceNote
              title="Exact batch unavailable"
              body="Verify a complete batch of positional edits before downloading a plan."
            />
          )}
          <details className="handoff-panel">
            <summary>CLI commands for independent proposals</summary>
            <p>These commands can apply a subset of the submitted edits.</p>
            <div className="command-list">
              <CommandRow label="Dry run" command={result.apply_handoff.dry_run_command} delay={0.04} />
              <CommandRow label="Apply eligible proposals" command={result.apply_handoff.apply_command} delay={0.08} />
              <CommandRow label="Audit" command={result.apply_handoff.audit_command} delay={0.12} />
              <CommandRow label="Revert" command={result.apply_handoff.revert_command} delay={0.16} />
            </div>
            <p>{result.apply_handoff.note}</p>
          </details>
          <section className="route-actions" aria-label="Next pages">
            <button type="button" onClick={() => onNavigate("run")}>
              Back to the repair loop
            </button>
          </section>
        </>
      ) : null}
    </main>
  );
}
