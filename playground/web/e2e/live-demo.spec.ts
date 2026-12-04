import { expect, test, type Page } from "@playwright/test";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { sampleCsv } from "./fixtures";

const liveDemo = process.env.DATAFORGE_LIVE_DEMO;

async function assertGradioOutput(page: Page, status: string) {
  const output = page.getByRole("grid").filter({
    has: page.getByRole("columnheader", { name: "new_value" }),
  }).first();
  const cellsWithStatus = (label: string) =>
    output.getByRole("gridcell", { name: label, exact: true })
      .or(output.getByRole("button", { name: label, exact: true }));
  const proposals = /returned (\d+) proposed fix row/.exec(status);
  if (proposals) {
    await expect(cellsWithStatus("proposed")).toHaveCount(Number(proposals[1]));
  } else {
    const label = status.includes("unstructured") ? "raw" : "ok";
    await expect(cellsWithStatus(label).first()).toBeVisible();
    await expect(cellsWithStatus("proposed")).toHaveCount(0);
  }
  return output;
}

test("Gradio grid readback handles both recorded accessibility roles", async ({ page }) => {
  for (const rawRow of ["<button>raw</button>", '<span role="gridcell">raw</span>']) {
    await page.setContent(`
      <div role="grid" aria-label="Model output">
        <div role="row"><span role="columnheader">new_value</span></div>
        <div role="row">${rawRow}</div>
      </div>
    `);
    await assertGradioOutput(page, "The checkpoint returned unstructured or incomplete output.");
  }
});

test("Workers ships a dry-run receipt for the uploaded sample", async ({ page }, testInfo) => {
  test.skip(liveDemo !== "workers", "Requires an approved Workers dispatch");
  test.setTimeout(180_000);
  const config = await page.request.get("/playground/config.js", { timeout: 25_000 });
  expect(config.ok()).toBe(true);
  const backend = /BACKEND_URL:\s*"([^"]+)"/.exec(await config.text())?.[1];
  expect(backend).toBe("https://Praneshrajan15-dataforge-playground.hf.space");
  const health = await page.request.get(`${backend}/api/health`, { timeout: 45_000 });
  expect(health.ok(), `Workers backend health returned ${health.status()}`).toBe(true);
  const identity = await health.json();
  console.log("Workers backend identity", {
    backend, build_sha: identity.build_sha, api_version: identity.api_version,
    contract_version: identity.contract_version,
  });
  expect(identity.status).toBe("ok");

  const filename = "synthetic-demo.csv";
  const buffer = Buffer.from(sampleCsv);
  await page.goto("/playground/run");
  await page.locator("#csv-upload").setInputFiles({ name: filename, mimeType: "text/csv", buffer });
  const response = page.waitForResponse((value) =>
    new URL(value.url()).origin.toLowerCase() === backend?.toLowerCase() &&
    new URL(value.url()).pathname.startsWith("/api/analyze") &&
    value.request().method() === "POST",
    { timeout: 55_000 },
  );
  await page.getByRole("button", { name: "Analyze", exact: true }).click();
  const analysis = await response;
  expect(analysis.ok(), `Workers analysis returned ${analysis.status()}`).toBe(true);
  await page.locator('.product-nav a[href="/playground/receipt"]').click();
  const exportButton = page.locator(".receipt-toolbar").getByRole("button", { name: "Export" });
  await expect(exportButton).toBeEnabled({ timeout: 45_000 });
  const download = page.waitForEvent("download");
  await exportButton.click();
  const destination = testInfo.outputPath("workers-receipt.json");
  await (await download).saveAs(destination);
  const receipt = JSON.parse(await readFile(destination, "utf8"));
  expect(receipt.dry_run).toBe(true);
  expect(receipt.source.rows).toBe(10);
  expect(receipt.source.sha256).toBe(createHash("sha256").update(buffer).digest("hex"));
  expect(receipt.repair_receipt.applied).toBe(false);
  console.log("Workers exported dry-run receipt", { source: receipt.source, dry_run: receipt.dry_run });
});

test("Gradio displays the live checkpoint's result for a small synthetic table", async ({ page }) => {
  test.skip(liveDemo !== "gradio", "Requires an approved Gradio dispatch");
  test.setTimeout(240_000);
  const deployment = await page.request.get(
    "https://huggingface.co/api/spaces/Praneshrajan15/dataforge-model",
    { timeout: 20_000 },
  );
  expect(deployment.ok()).toBe(true);
  const { sha, runtime } = await deployment.json();
  console.log("Gradio deployment", { sha, running: runtime?.sha, stage: runtime?.stage });
  const revision = process.env.DATAFORGE_GRADIO_REVISION;
  if (revision) {
    expect(sha).toBe(revision);
    expect(runtime?.sha).toBe(revision);
    expect(runtime?.stage).toBe("RUNNING");
  }
  const response = await page.goto("/", { timeout: 100_000 });
  expect(response?.ok(), `Gradio front door returned ${response?.status()}`).toBe(true);
  const healthStarted = await page.request.post("/gradio_api/call/health", {
    data: { data: [] }, timeout: 25_000,
  });
  expect(healthStarted.ok(), `Gradio health returned ${healthStarted.status()}`).toBe(true);
  const { event_id: eventId } = await healthStarted.json();
  expect(eventId).toMatch(/^[\w-]+$/);
  const health = await page.request.get(`/gradio_api/call/health/${eventId}`, { timeout: 30_000 });
  const event = /event: complete\r?\ndata: ([^\r\n]+)/.exec(await health.text());
  expect(event, "Gradio health did not complete").toBeTruthy();
  const [descriptor] = JSON.parse(event![1]);
  const identity = JSON.parse(descriptor);
  expect(identity.status).toBe("ok");
  expect(identity.model_id).toBeTruthy();
  console.log("Gradio model identity", identity.model_id);

  await page.getByRole("textbox", { name: "CSV snippet" }).fill("id,amount\n1,100\n2,105\n3,1020");
  await page.getByRole("button", { name: "Detect + propose fixes" }).click();
  const result = page.getByText(
    /Input rejected or inference failed|checkpoint returned unstructured|checkpoint proposed no fixes|checkpoint returned \d+ proposed fix row/,
  ).last();
  await expect(result).toBeVisible({ timeout: 125_000 });
  const status = await result.innerText();
  expect(status, "Gradio reported an input or inference failure").not.toMatch(
    /Input rejected or inference failed/,
  );
  const output = await assertGradioOutput(page, status);
  console.log("Gradio rendered result", { status });
  console.log((await output.ariaSnapshot()).slice(0, 3_500));
});
