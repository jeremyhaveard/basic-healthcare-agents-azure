#!/usr/bin/env bash
# One-time: create the storage account that holds Terraform state (~cents/month).
set -euo pipefail
LOCATION="${LOCATION:-eastus2}"
SUB="${SUBSCRIPTION_ID:?set SUBSCRIPTION_ID to the target subscription id}"
RG="${RG:-rg-hca2a-tfstate}"
SA="${SA:-sthca2atfstate$RANDOM}"

az account set --subscription "$SUB"
az group create -n "$RG" -l "$LOCATION" -o none
az storage account create -n "$SA" -g "$RG" -l "$LOCATION" --sku Standard_LRS \
  --min-tls-version TLS1_2 --allow-blob-public-access false --allow-shared-key-access false -o none
az storage container create -n tfstate --account-name "$SA" --auth-mode login -o none
# Let the signed-in user read/write state with Entra ID (no storage keys).
az role assignment create --assignee "$(az ad signed-in-user show --query id -o tsv)" \
  --role "Storage Blob Data Contributor" --scope "$(az storage account show -n "$SA" -g "$RG" --query id -o tsv)" -o none

cat > "$(dirname "$0")/../backend.hcl" <<HCL
resource_group_name  = "$RG"
storage_account_name = "$SA"
container_name       = "tfstate"
key                  = "healthcare-a2a-demo.tfstate"
subscription_id      = "$SUB"
use_azuread_auth     = true
HCL
echo "Wrote infra/backend.hcl. Next: cd infra && terraform init -backend-config=backend.hcl"
