terraform {
  required_version = ">= 1.6"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 3.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.0"
    }
  }
}

provider "azurerm" {
  subscription_id = var.subscription_id
  features {}
}

provider "azuread" {}

data "azuread_client_config" "current" {}

resource "azurerm_resource_group" "main" {
  name     = "rg-policydesk-rag"
  location = var.location
  tags     = var.tags
}

resource "azurerm_log_analytics_workspace" "main" {
  name                = "log-policydesk-rag"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  daily_quota_gb      = 0.5
  tags                = var.tags
}

resource "azurerm_container_app_environment" "main" {
  name                       = "cae-policydesk-rag"
  location                   = azurerm_resource_group.main.location
  resource_group_name        = azurerm_resource_group.main.name
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main.id
  tags                       = var.tags

  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

resource "random_password" "db_admin" {
  length  = 32
  special = false
}

resource "random_password" "db_read" {
  length  = 32
  special = false
}

resource "random_password" "db_write" {
  length  = 32
  special = false
}

# Postgres + pgvector runs as a sidecar on EmptyDir to keep idle cost near zero.
# On cold start, the app container runs `policydesk bootstrap` before serving traffic.
resource "azurerm_container_app" "app" {
  name                         = "ca-policydesk-rag"
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  secret {
    name  = "database-url-admin"
    value = "postgresql+psycopg://policydesk:${random_password.db_admin.result}@localhost:5432/policydesk"
  }

  secret {
    name  = "database-url-read"
    value = "postgresql+psycopg://policydesk_app_read:${random_password.db_read.result}@localhost:5432/policydesk"
  }

  secret {
    name  = "database-url-write"
    value = "postgresql+psycopg://policydesk_app_write:${random_password.db_write.result}@localhost:5432/policydesk"
  }

  secret {
    name  = "postgres-password"
    value = random_password.db_admin.result
  }

  secret {
    name  = "bootstrap-api-key"
    value = var.bootstrap_api_key
  }

  secret {
    name  = "azure-openai-api-key"
    value = var.azure_openai_api_key
  }

  ingress {
    external_enabled = true
    target_port      = 8000
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = 0
    max_replicas = 1

    volume {
      name         = "pgdata"
      storage_type = "EmptyDir"
    }

    container {
      name   = "postgres"
      image  = "pgvector/pgvector:0.8.0-pg16"
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        name  = "POSTGRES_USER"
        value = "policydesk"
      }
      env {
        name  = "POSTGRES_DB"
        value = "policydesk"
      }
      env {
        name        = "POSTGRES_PASSWORD"
        secret_name = "postgres-password"
      }
      env {
        name  = "PGDATA"
        value = "/var/lib/postgresql/data/pgdata"
      }

      volume_mounts {
        name = "pgdata"
        path = "/var/lib/postgresql/data"
      }
    }

    container {
      name    = "app"
      image   = var.image
      cpu     = 0.5
      memory  = "1Gi"
      command = ["sh", "-c", "policydesk bootstrap && exec policydesk serve"]

      env {
        name  = "APP_ENV"
        value = "production"
      }
      env {
        name  = "AUTOMATION_PAUSED"
        value = tostring(var.automation_paused)
      }
      env {
        name  = "HOST"
        value = "0.0.0.0"
      }
      env {
        name  = "PORT"
        value = "8000"
      }
      env {
        name  = "PROVIDER"
        value = var.provider_kind
      }
      env {
        # Container Apps ingress appends the caller's IP to X-Forwarded-For.
        name  = "TRUSTED_PROXY_HOPS"
        value = "1"
      }
      env {
        name  = "AZURE_OPENAI_ENDPOINT"
        value = var.azure_openai_endpoint
      }
      env {
        name        = "AZURE_OPENAI_API_KEY"
        secret_name = "azure-openai-api-key"
      }
      env {
        name        = "DATABASE_URL_ADMIN"
        secret_name = "database-url-admin"
      }
      env {
        name        = "DATABASE_URL_READ"
        secret_name = "database-url-read"
      }
      env {
        name        = "DATABASE_URL_WRITE"
        secret_name = "database-url-write"
      }
      env {
        name        = "BOOTSTRAP_API_KEY"
        secret_name = "bootstrap-api-key"
      }

      startup_probe {
        transport               = "HTTP"
        port                    = 8000
        path                    = "/health"
        initial_delay           = 5
        interval_seconds        = 10
        failure_count_threshold = 12
      }
    }

    http_scale_rule {
      name                = "http-concurrency"
      concurrent_requests = "10"
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[1].image]

    # Fail at plan time instead of deploying an app that crash-loops on settings validation.
    precondition {
      condition     = var.provider_kind != "azure" || length(trimspace(var.azure_openai_endpoint)) > 0
      error_message = "azure_openai_endpoint is required when provider_kind = \"azure\"."
    }

    precondition {
      condition     = var.provider_kind != "azure" || !contains(["", "unused"], trimspace(var.azure_openai_api_key))
      error_message = "azure_openai_api_key is required when provider_kind = \"azure\"."
    }
  }
}

resource "azuread_application" "deploy" {
  display_name = "sp-policydesk-rag-deploy"
  owners       = [data.azuread_client_config.current.object_id]
  tags         = [for k, v in var.tags : "${k}:${v}"]
}

resource "azuread_service_principal" "deploy" {
  client_id = azuread_application.deploy.client_id
  owners    = [data.azuread_client_config.current.object_id]
  tags      = [for k, v in var.tags : "${k}:${v}"]
}

resource "azuread_application_federated_identity_credential" "github" {
  application_id = azuread_application.deploy.id
  display_name   = "github-production"
  description    = "Deploy workflow, GitHub environment production"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://token.actions.githubusercontent.com"
  subject        = "repo:${var.github_repo}:environment:production"
}

resource "azurerm_role_assignment" "deploy" {
  scope                = azurerm_resource_group.main.id
  role_definition_name = "Contributor"
  principal_id         = azuread_service_principal.deploy.object_id

  skip_service_principal_aad_check = true
}

# Budget alerts on this project's resource group, set before the first deploy.
resource "azurerm_consumption_budget_resource_group" "monthly" {
  name              = "budget-${azurerm_resource_group.main.name}"
  resource_group_id = azurerm_resource_group.main.id
  amount            = var.monthly_budget_amount
  time_grain        = "Monthly"

  time_period {
    start_date = formatdate("YYYY-MM-01'T'00:00:00Z", timestamp())
  }

  notification {
    enabled        = true
    operator       = "GreaterThanOrEqualTo"
    threshold      = 50
    threshold_type = "Actual"
    contact_emails = var.budget_contact_emails
  }

  notification {
    enabled        = true
    operator       = "GreaterThanOrEqualTo"
    threshold      = 100
    threshold_type = "Actual"
    contact_emails = var.budget_contact_emails
  }

  lifecycle {
    ignore_changes = [time_period]
  }
}
