variable "subscription_id" {
  type        = string
  description = "Azure subscription ID."
}

variable "location" {
  type        = string
  default     = "centralindia"
  description = "Azure region."
}

variable "image" {
  type        = string
  description = "Container image URI from GHCR (e.g. ghcr.io/vivektmore/policydesk-rag:sha-abcdef1)."
}

variable "bootstrap_api_key" {
  type        = string
  sensitive   = true
  description = "Initial API key registered for write endpoints."
}

variable "provider_kind" {
  type        = string
  default     = "azure"
  description = "LLM/embedding provider: azure or fake."

  validation {
    condition     = contains(["azure", "fake"], var.provider_kind)
    error_message = "provider_kind must be \"azure\" or \"fake\"."
  }
}

variable "azure_openai_endpoint" {
  type        = string
  default     = ""
  description = "Azure OpenAI endpoint URL (required when provider_kind = azure)."
}

variable "azure_openai_api_key" {
  type        = string
  sensitive   = true
  default     = "unused"
  description = "Azure OpenAI API key."
}

variable "github_repo" {
  type        = string
  default     = "vivektmore/policydesk-rag"
  description = "GitHub repository allowed to deploy via OIDC."
}

variable "tags" {
  type = map(string)
  default = {
    project = "policydesk-rag"
    env     = "prod"
    owner   = "vivek"
  }
}

variable "monthly_budget_amount" {
  description = "Monthly budget for this resource group, in the subscription's billing currency (USD, EUR, INR, ...); alerts fire at 50% and 100%. No default, because the same number means a different amount in each currency."
  type        = number
}

variable "budget_contact_emails" {
  description = "Email addresses that receive budget and failure alerts (set in terraform.tfvars, not committed)."
  type        = list(string)

  validation {
    condition     = length(var.budget_contact_emails) > 0
    error_message = "Provide at least one budget alert email."
  }
}

variable "chat_allowed_sites" {
  description = "Websites that may show the chat window, as exact addresses such as https://www.example.com. Empty turns the chat off."
  type        = list(string)
  default     = []
}

variable "daily_question_limit" {
  description = "Questions a day from everyone together, the chat and /ask."
  type        = number
  default     = 500
}

variable "llm_max_output_tokens" {
  description = "Longest answer the model may write. Reasoning models count hidden thinking too and need far more than 800."
  type        = number
  default     = 800
}

variable "automation_paused" {
  description = "Kill switch: true pauses automated actions (see docs/operations.md)."
  type        = bool
  default     = false
}
