# Security Architecture & Threat Model

This document outlines the security boundaries, data flows, and incident response procedures for the n8n self-healing infrastructure.

## Data Flow Diagram

```text
[User] <--HTTPS--> [Cloudflare Edge] <--Cloudflare Tunnel (outbound)--> [VM e2-micro (COS)]
                                                                           ├─> [n8n :5678] ──> [PostgreSQL container :5432 (Mode A)]
                                                                           │                    (or Cloud SQL Private IP in Mode B)
                                                                           ├─> [cloudflared]
                                                                           └─> [healthz-sidecar :8080 (GCP HC ranges + /healthz/deep)]
```

## Trust Boundaries

1. **Internet ↔ Cloudflare:** Encrypted (HTTPS). Cloudflare handles TLS termination. The VM has an outbound-only ephemeral external IP (`STANDARD` tier, Free-Tier constraint instead of Cloud NAT) with no public ingress for n8n; GCP firewall allows port `8080` strictly from GCP health-check ranges (`130.211.0.0/22`, `35.191.0.0/16`). Operator SSH uses IAP (`--tunnel-through-iap`); delete or restrict `default-allow-ssh` on the `default` VPC to `35.235.240.0/20` (IAP) so TCP 22 is never exposed to `0.0.0.0/0`.
2. **Cloudflare Tunnel ↔ VM:** Encrypted outbound tunnel via `cloudflared`, authenticated by `TF_VAR_CF_TUNNEL_TOKEN` (passed via `TUNNEL_TOKEN` environment variable, not CLI args).
3. **n8n ↔ PostgreSQL:** In default Mode A (`cloud_sql_managed = false`), PostgreSQL runs in a local container on `127.0.0.1:5432` backed by stateful persistent disk `google-n8n-data`. In opt-in Mode B (`cloud_sql_managed = true`), traffic uses Cloud SQL Private IP inside the VPC (`ssl_mode = "ENCRYPTED_ONLY"`).
4. **GitHub Actions ↔ GCP:** Keyless authentication via Workload Identity Federation (OIDC token exchange) restricted to `refs/heads/main`.

## Threat Model

| Threat | Impact | Mitigation |
| --- | --- | --- |
| Cloudflare Tunnel Token compromised | Attacker can route traffic to their own instance or inspect tunnel traffic | Stored in GCP Secret Manager + GitHub Secrets. Rotate immediately via `Runbook.md` §5. `prevent_destroy` on secret resource. |
| n8n vulnerability (CVE) | RCE or data exfiltration via n8n workflows | Pinned by SHA256 digest (`terraform/variables.tf`). Weekly digest and version refresh via `digest-refresh.yml` (n8n: newest patch of the pinned `major.minor`). VM SA has minimal IAM (`logWriter`, `metricWriter`, `artifactregistry.reader`, per-secret `secretAccessor`, backup `objectCreator` only — cannot read or delete backups). |
| Database credentials leaked | Full database access | Credentials in Secret Manager with per-secret `secretAccessor` binding. Rotate via `Runbook.md` §5 (`startup_cos.sh` syncs the Postgres password via `psql \getenv` on boot). |
| GitHub Actions OIDC token stolen | Unauthorized `terraform apply` | WIF attribute condition pins `assertion.repository == "<owner>/gcp-self-healing-infra" && assertion.ref == "refs/heads/main"`; `production` GitHub Environment requires human reviewer approval. |
| e2-micro instance compromised | Attacker gains VM context | Docker socket not exposed to containers; Shielded VM (Secure Boot + vTPM + Integrity Monitoring); `block-project-ssh-keys = true`; VM SA cannot delete backups (`objectCreator` only). |

## Security Incident Response

Unlike availability incidents (see `Runbook.md`), security incidents require isolation and credential rotation first.

### 1. Compromised Cloudflare Tunnel Token
1. **Rotate:** Cloudflare Zero Trust Dashboard → Networks → Tunnels → Edit → Reset Token.
2. **Update Secret:**
   ```bash
   echo -n "NEW_TOKEN" | gcloud secrets versions add n8n-cf-token --data-file=- --project="$PROJECT_ID"
   ```
   Also update GitHub Secret `TF_VAR_CF_TUNNEL_TOKEN`.
3. **Redeploy:** Force MIG recreation (`Runbook.md` §6). Old token becomes invalid immediately.

### 2. Suspected n8n Compromise (RCE)
1. **Isolate:** `gcloud compute instance-groups managed abandon-instances n8n-mig --instances=<name> --region=us-central1 --project="$PROJECT_ID"` (removes from MIG so it stops auto-healing while staying available for forensics).
2. **Snapshot:** Create a snapshot of `google-n8n-data` and the boot disk for forensic analysis.
3. **Terminate:** Delete the isolated instance after snapshotting.
4. **Review:** Inspect Cloud Logging entries for unauthorized workflow executions or secret access.
5. **Patch & Rotate:** Update `var.n8n_image` in `terraform/variables.tf`, rotate `n8n-db-secret` and `n8n-cf-token` (`Runbook.md` §5), and deploy.

### 3. Database Credentials Leaked
1. **Rotate:** Follow `Runbook.md` §5 (`n8n-db-secret`).
2. **Audit:** Check PostgreSQL logs (`n8n-postgres-1`) or Cloud SQL logs (Mode B) for unexpected connections.
3. **Revoke:** Disable the compromised Secret Manager version (`gcloud secrets versions disable <old_version> --secret=n8n-db-secret --project="$PROJECT_ID"`).

### 4. Security Contact
- Report vulnerabilities: `comf@ukr.net`
- Response SLA:
  - Critical (RCE, Data Leak): 48h initial response
  - High: 7 days
