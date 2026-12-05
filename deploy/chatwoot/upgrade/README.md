# Chatwoot upgrade scripts (v4.15.1 → v4.19.1)

Run only through `.github/workflows/chatwoot-upgrade.yml` (workflow_dispatch). Runbook:
kept outside the repo by DevOps (`runbook-v4.19.1.md`).

| Phase | Touches live Chatwoot | Confirm phrase |
|---|---|---|
| preflight | no (read-only) | none |
| rehearsal | no (read-only dump + a throwaway clone on an internal network, removed at the end) | none |
| backup | read-only (writes backup files) | `BACKUP chatwoot v4.15.1` |
| cutover | yes, 5–10 min downtime, auto-rollback on failure | `CUTOVER v4.19.1 a0d571a3` |
| rollback | yes (restores the chatwoot DB, repins v4.15.1) | `ROLLBACK chatwoot to v4.15.1` |

Each production-changing phase needs Nick's explicit approval in addition to the phrase.
Scripts never print `.env` values, tokens or customer identifiers (this repository is public).
