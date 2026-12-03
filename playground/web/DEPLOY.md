# Deploy the DataForge Playground

Azure Container Apps serves the browser and API at the same origin. GitHub-hosted
Actions builds the image from `playground/api/Dockerfile`, starts it, and checks the
browser download with the published CLI. On `main`, the workflow publishes that same
image to Azure Container Registry by commit SHA and records its immutable digest.

## Release an image

The `Playground container` workflow on `main` uses an Azure federated identity with
push access to the dedicated registry. The app uses its own managed identity for
pull access. The service runs on Consumption with a scale range of zero to one
replica. The rollout uses the digest from the `verified-playground-image` artifact.

```powershell
$appGroup = 'rg-dataforge-playground'
$appName = 'dataforge-playground'
$origin = 'https://dataforge-playground.kindsand-04870c41.eastus2.azurecontainerapps.io'
$revision = 'commit-sha-recorded-by-the-workflow'
$image = 'dataforgeplayground04870c41.azurecr.io/playground@sha256:verified-digest'

az containerapp show -g $appGroup -n $appName --query properties.latestReadyRevisionName -o tsv
az containerapp update -g $appGroup -n $appName --image $image `
  --set-env-vars "DATAFORGE_BUILD_SHA=$revision" "DATAFORGE_PLAYGROUND_ORIGINS=$origin"
```

For the first deployment only, enable external HTTPS ingress and set the target
port to `7860` after the verified image is installed. Keep the displayed previous
revision and digest when updating an existing deployment.

## Verify and roll back

Dispatch `Playground container` on `main` with `public_origin` set to the HTTPS
origin. The workflow checks the health response against the source commit and
tests the two-edit handoff through the public browser and the published CLI. It
also verifies that one changed cell holds the whole batch and that undo restores
the original local fixture. Only the bundled synthetic dataset is used.

Dispatch `Playground monitor` for an independent endpoint and origin check. The
scheduled monitor checks the public route periodically. The canonical
[Playground](https://dataforge-playground.kindsand-04870c41.eastus2.azurecontainerapps.io/playground/)
uses a same-origin runtime configuration and no cross-origin browser backend.

If the smoke fails after a revision switch, restore the preceding verified digest
and its `DATAFORGE_BUILD_SHA` with the same update command, then repeat the smoke.
The historical [Workers Playground](https://dataforge.praneshrajan15.workers.dev/playground/)
uses the Hugging Face Space and remains an independent fallback.

## Restore the Workers fallback

The Worker deploy is separate from the Azure release. Before rebuilding it from
`wrangler.toml`, set `BACKEND_URL` to the active Hugging Face origin and allow that
exact origin in the Worker's `connect-src` policy. Use `scripts/playground/render_web_config.py`
to render `config.js` and verify the fallback with explicit endpoints:

```powershell
python scripts/playground/verify_frontend_deploy.py `
  --frontend-url https://dataforge.praneshrajan15.workers.dev/playground `
  --backend-url https://Praneshrajan15-dataforge-playground.hf.space
```
