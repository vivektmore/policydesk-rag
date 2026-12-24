# Operating the service

What the owner of a running deployment checks and does. Setting it up is in the
[README](../README.md#deploy-to-azure). Commands use the names fixed in
`infra/main.tf`.

## Who does what

The owner approves each release, holds the bootstrap API key, `infra/terraform.tfvars` and the
Terraform state, and receives the
budget emails. Whoever keeps the policies up to date uploads new documents and checks the answers.

## Health

`GET /health` answers 200 when the app is up and its database responds, and 503 when the database
doesn't. The startup probe, Docker and the deploy workflow use it.

## What to look at

- **Logs:** one JSON object per line. Every question writes a `rag query` line with its request ID,
  latency, tokens, cost and whether it was refused, but not the question itself.
- **The `query_log` table:** one row per question, append-only for the app.
- **Tracing:** Langfuse is optional and runs locally only.

Follow the app's logs live:

```sh
az containerapp logs show --name ca-policydesk-rag --resource-group rg-policydesk-rag \
  --container app --follow
```

Or list the last day's warnings and errors, in the Log Analytics workspace `log-policydesk-rag` (30 days are
kept):

```kusto
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(1d) and ContainerAppName_s == "ca-policydesk-rag"
| extend entry = parse_json(Log_s)
| where tostring(entry.level) in ("WARNING", "ERROR")
| project TimeGenerated, level = tostring(entry.level), message = tostring(entry.message)
```

## Alerts

Both go to `budget_contact_emails`:

- **Failures:** every 15 minutes, Azure searches the last 30 minutes of logs for an AI provider failure or an error.
  It sends one email when it finds any, then another when they stop. Failures in between send no
  further emails.
- **Budget:** at 50% and 100% of the monthly amount.

To see what set off the failure alert, run its search:

```kusto
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(1d) and ContainerAppName_s == "ca-policydesk-rag"
| where Log_s contains '"level": "ERROR"'
    or Log_s contains '"message": "provider error'
| project TimeGenerated, Log_s
```

The alert reads the app's own log. It can't see an app that doesn't start, or requests that never
reach it.

## When something is wrong

| Sign | Likely cause | What to do |
|---|---|---|
| `/health` answers 503 | The database container is down or still starting | Read its log: the command above with `--container postgres` |
| The first request takes long | The app was asleep and is starting | Wait; it sleeps when idle to save cost |
| Data has disappeared | The app restarted or went to sleep | Expected, see "Limits to know" |
| Many answers are refused | The model or the documents changed, so the thresholds no longer fit | Run `policydesk eval` and tune them (README, "Numbers") |
| "provider error" in the log | The model is down, over its limit, or the key is wrong | Check the detail in the log line, then the key (below) |
| Callers get 429 | They passed `RATE_LIMIT_PER_MINUTE` (in the chat, `CHAT_RATE_LIMIT_PER_MINUTE`) | Raise it only if the traffic is genuine |
| Everyone gets 429 with `daily_limit` | The day's questions are used up; the log says "daily question limit reached" | It starts again at 00:00 UTC. Look at the traffic in the log before raising `DAILY_QUESTION_LIMIT` |
| Many "answer cut off by LLM_MAX_OUTPUT_TOKENS" lines | The model writes or thinks longer than the cap allows, so these answers count as refusals | Raise the cap. Reasoning models need far more than 800 |
| The chat opens on a website but only says it takes long | That address is missing from `CHAT_ALLOWED_SITES`, or the app is asleep or down | Check `/health`, then the exact address, with or without `www` ([more](chat-window.md)) |

## Pause automation (kill switch)

Set `AUTOMATION_PAUSED=true` to stop automated actions within about a minute, without building or deploying a new image.

- **What stops:** `/ask` and the website chat stop retrieving and calling the model and return HTTP 503 with a message to contact the office; nothing is spent on the model.
- **What keeps working:** the web page, the chat window (it shows the office phone number), listing documents, admin uploads and deletes, and the health check.

In Azure, change the setting on the running app (this starts a new revision of the same image):

```bash
az containerapp update --name <app-name> --resource-group <resource-group> \
  --set-env-vars AUTOMATION_PAUSED=true
```

Also set `automation_paused = true` in your `terraform.tfvars`, so the next `terraform apply` keeps it paused. Set both back to `false` to resume. `GET /health` reports `"automation": "paused"` while the switch is on.

## Rolling back

Every release has an image tagged with its commit. Point the app at the last good one:

```sh
az containerapp update --name ca-policydesk-rag --resource-group rg-policydesk-rag \
  --container-name app --image ghcr.io/<github-owner>/policydesk-rag:sha-<first 7 characters of the commit>
```

This starts a new replica with an empty database, which the older image sets up itself, so there
are no migrations to undo. Save any data you need first.

## Changing keys

A running app keeps its old secrets until it is restarted. After any change below:

```sh
az containerapp revision list --name ca-policydesk-rag --resource-group rg-policydesk-rag \
  --query "[].name" --output tsv
az containerapp revision restart --name ca-policydesk-rag --resource-group rg-policydesk-rag \
  --revision <name>
```

A restart also empties the database.

| Key | How |
|---|---|
| Bootstrap API key | Set a new `bootstrap_api_key`, apply, restart. The old one stops working, because the new database only knows the new key. |
| Azure OpenAI | Regenerate the key on the Azure OpenAI resource, set `azure_openai_api_key` in `terraform.tfvars`, apply, restart. |
| Database passwords | `terraform -chdir=infra apply -replace=random_password.db_admin` `-replace=random_password.db_read` `-replace=random_password.db_write`, then restart: the new, empty database is created with the new password. |

GitHub signs in to Azure without a stored password, so there is no deployment key to change.

## Limits to know

- **The database is temporary.** Postgres runs beside the app, and its data is lost at every
  restart, release and idle spell. Move to Azure Database for PostgreSQL before keeping data that
  matters: it also brings automatic backups, which this setup doesn't have.
- **One replica.** A second one would have its own, separate database. How much load one replica
  takes has not been tested.
- **The limits are per replica** and kept in memory, so they start again whenever the app
  restarts or sleeps after an idle spell. That includes the daily one, so also set a token quota
  on the Azure OpenAI deployment: it is the hard ceiling on cost.
