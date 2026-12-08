#!/usr/bin/env bash
# Build both images in ACR (no local Docker needed) and deploy everything with Terraform.
# Usage: infra/scripts/deploy.sh            (run from the repo root, after terraform init)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT/infra"
TAG="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"
# Always build into the subscription named in terraform.tfvars, never the CLI's current default.
SUB="$(grep -E '^subscription_id' terraform.tfvars | cut -d'"' -f2)"

# 1. Make sure the registry exists (first run only creates the RG + ACR; asks for confirmation).
if ! terraform output -raw acr_name >/dev/null 2>&1; then
  terraform apply -var "image_tag=$TAG" -target=azurerm_container_registry.main
fi
ACR="$(terraform output -raw acr_name)"

# 2. Build images in the cloud with ACR Tasks.
# The EHR database is uploaded to Blob Storage by Terraform (it's no longer baked into the image).
if [ ! -f "$ROOT/runtime/data/synthea.db" ]; then
  (cd "$ROOT/runtime" && uv run python scripts/load_synthea.py)
fi
az acr build --subscription "$SUB" -r "$ACR" -t "healthcare-runtime:$TAG" "$ROOT/runtime"
az acr build --subscription "$SUB" -r "$ACR" -t "healthcare-ui:$TAG" "$ROOT/ui"

# 3. Deploy / update everything.
terraform apply -var "image_tag=$TAG"
echo "UI: $(terraform output -raw ui_url)"
