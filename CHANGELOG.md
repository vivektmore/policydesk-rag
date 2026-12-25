# Changelog

All notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Documentation

- Say in the deploy steps that a tag reaches Azure only when `AZURE_DEPLOY` is on

## [0.3.0] - 2026-12-25

### Changed

- Roll a version tag out to Azure only when the repository variable `AZURE_DEPLOY` is `true`

### Added

- Add a chat window that any website can show with one line
- Understand a follow-up question in the chat
- Limit questions per day and the length of an answer
- Show how a faulty assistant was repaired, with scores for each fix
- Email the owner when the app fails (#42)
- Add kill switch, CodeQL, SBOM, Terraform updates and security policy (#35)
- Add PII/secret log redaction, sync uv 0.14.0, and prepare SCA/Trivy workflow parity (#22)

### Fixed

- Escape `<source>` tags typed in a question
- Support Azure models that refuse a temperature
- Refuse local default secrets in production; add budget alerts (#28)
- Keep the vulnerable diskcache package out of the eval extra (#20)

### Documentation

- Add jump links under the README video
- Order README sections by build lifecycle (#45)
- Merge the two production sections into one (#44)
- Show code scanning, SBOM, security policy and kill switch in the readiness table (#43)
- Add production readiness table and operations guide (#33)
- Add Upwork link to the hire section (#34)
- Compress the README GIF so the page loads faster (#32)
- Add Production & Engineering Standards and team customization sections (#27)
- Link the walkthrough video in the README (#19)
- Re-record the README GIF with the Swanvik Policy Desk name (#18)

### Build and CI

- Add pip-audit, Trivy, Terraform and banned-word checks; uv 0.14.0 (#29)
- Bump fastapi from 0.168.0 to 0.168.1 (#26)
- Bump pypdf from 7.3.1 to 7.4.0 (#25)
- Bump uvicorn from 0.56.0 to 0.57.0 (#24)
- Bump openai from 3.68.0 to 3.71.0 (#23)

### Maintenance

- Set the monthly budget in the billing currency (#31)
- Standardize copyright holder name to Vivek More (#30)

## [0.2.0] - 2026-12-14

### Changed

- Rename AskDocs to Swanvik Policy Desk (#16)

### Maintenance

- Use policydesk-rag as the repo and resource slug (#17)

## [0.1.0] - 2026-12-14

### Added

- Tune refusal thresholds on Azure OpenAI embeddings (#14)
- Initial askdocs-rag implementation

### Fixed

- Bump virtualenv to 21.17.5 for security advisories (#10)
- Address whole-repository code review
- Address code review on the review fixes
- Address review findings across tracing, ingestion, /ask, rate limiting and evals

### Documentation

- Add sample GIF of a cited answer and a refusal to the README (#15)
- Drop working plan/spec files and fix contact links (#13)
- Link the Upwork profile instead of a personal email

### Build and CI

- Bump docker/build-push-action from 6.19.2 to 7.4.0 (#12)
- Bump actions/checkout from 4.4.0 to 7.0.1 (#11)
- Bump astral-sh/setup-uv from 6.8.0 to 10.4.2 (#5)
- Bump docker/login-action from 3.7.0 to 4.8.0 (#4)
- Bump azure/login from 2.3.1 to 3.1.0 (#3)
- Bump docker/setup-buildx-action from 3.12.0 to 4.4.1 (#2)
- Bump gitleaks/gitleaks-action from 2.3.9 to 3.0.0 (#1)

### Maintenance

- Stop Dependabot proposing langfuse major upgrades (#9)
- Ignore media-src working files (#8)
