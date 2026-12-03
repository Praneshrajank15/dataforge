import { useState } from "react";
import type { ExactCsvBatch } from "../types";
import { CommandRow } from "./primitives";

export function ExactBatchHandoff({ batch }: { batch: ExactCsvBatch }) {
  const [path, setPath] = useState("");
  const [downloadName, setDownloadName] = useState<string | null>(null);
  const target = path.trim();
  const absoluteCsv = /^(?:\/|[A-Za-z]:[\\/]|\\\\).+\.csv$/i.test(target);

  function downloadPlan() {
    const filename = `dataforge-batch-${crypto.randomUUID()}.json`;
    const payload = JSON.stringify({ ...batch, target }, null, 2);
    const url = URL.createObjectURL(new Blob([payload], { type: "application/json" }));
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
    setDownloadName(filename);
  }

  return (
    <section className="handoff-panel" aria-labelledby="exact-handoff-title">
      <h2 id="exact-handoff-title">Approve the exact batch locally</h2>
      <p>
        This plan binds {batch.edits.length} reviewed edits to the CSV bytes you verified.
        The local CLI holds the entire batch if the file has changed.
      </p>
      <label className="guardrail-field">
        <span>Resolved absolute CSV path</span>
        <input
          type="text"
          value={path}
          onChange={(event) => {
            setPath(event.target.value);
            setDownloadName(null);
          }}
          placeholder="/path/to/data.csv"
          autoComplete="off"
          spellCheck={false}
          aria-describedby="batch-path-help"
        />
      </label>
      <p id="batch-path-help">This path stays in your browser and downloaded plan.</p>
      <button
        type="button"
        className="primary-button"
        disabled={!absoluteCsv}
        onClick={downloadPlan}
      >
        Download batch plan
      </button>
      {downloadName ? (
        <>
          <p>Open the download directory in a terminal. If the file was renamed, use its saved name.</p>
          <div className="command-list">
            <CommandRow label="Review and approve" command={`dataforge approve-batch ${downloadName}`} />
            <CommandRow label="Apply approved batch" command="dataforge apply-batch APPROVED_DIGEST" />
            <CommandRow label="Undo approved batch" command="dataforge undo-batch APPROVED_DIGEST" />
          </div>
          <p>Use the digest printed by the approval command. Keep other writers off this CSV during apply and undo.</p>
        </>
      ) : null}
    </section>
  );
}
