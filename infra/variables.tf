variable "subscription_id" {
  description = "Azure subscription to deploy into."
  type        = string
}

variable "prefix" {
  description = "Short name used in all resource names (lowercase letters/numbers, max 10)."
  type        = string
  default     = "hca2a"
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{1,9}$", var.prefix))
    error_message = "prefix must be 2-10 lowercase letters/numbers, starting with a letter."
  }
}

variable "location" {
  description = "Region for all resources except Azure OpenAI."
  type        = string
  default     = "eastus2"
}

variable "openai_location" {
  description = "Region for Azure OpenAI (must offer the chosen model)."
  type        = string
  default     = "eastus2"
}

variable "openai_model" {
  description = "Azure OpenAI model. gpt-5-nano is the cheapest current GA model with tool calling."
  type        = string
  default     = "gpt-5-nano"
}

variable "openai_model_version" {
  type    = string
  default = "2025-08-07"
}

variable "openai_capacity_k_tpm" {
  description = "Deployment capacity in thousands of tokens per minute (pay-per-token; this is a rate limit, not a cost)."
  type        = number
  default     = 50
}

variable "image_tag" {
  description = "Container image tag for both apps (scripts/deploy.sh sets this to the git SHA)."
  type        = string
}

variable "demo_mode" {
  description = "true = keep 1 replica warm (no cold starts, ~$1-2/day). false = scale to zero."
  type        = bool
  default     = false
}

variable "census_api_key" {
  description = "Optional Census API key (stored in Key Vault). Empty = keyless Census Reporter fallback."
  type        = string
  default     = ""
  sensitive   = true
}

variable "demo_user_object_ids" {
  description = "Entra object ids of users allowed to sign in (the deployer is always added)."
  type        = list(string)
  default     = []
}

variable "tags" {
  type = map(string)
  default = {
    workload    = "healthcare-a2a-demo"
    environment = "demo"
    data        = "synthetic-only"
  }
}
