# Production k3s Infrastructure on Self-Managed VPS

Design specification for deploying and operating a single-node production Kubernetes cluster using k3s on a self-managed VPS, with local prototyping in WSL2.

## Goal

Provide a robust, GitOps-driven infrastructure setup for hosting real workloads (FastAPI LLM router, ai-sre.dev portfolio site, and a health-check metrics service) with TLS via cert-manager, observability via Prometheus + Grafana, and secret management via Bitnami Sealed Secrets.

## Proposed Repository Structure

The infrastructure and custom workloads will be organized in a new repository `C:\Users\oleia\Documents\2026\antigravity\kubernetes`:

```text
kubernetes/
├── .github/
│   └── workflows/
│       └── deploy.yml          # CI/CD to VPS via GitHub Actions
├── bootstrap/
│   ├── install-k3s.sh          # k3s installation script
│   └── install-deps.sh         # Installs helm, kubectl, kubeseal
├── charts/                     # Custom Helm charts
│   ├── ai-sre-website/         # ai-sre.dev website chart
│   ├── sre-agent/              # LLM SRE Agent (functions-framework wrapper)
│   └── healthcheck/            # Python healthcheck + metrics service
├── apps/                       # Workload source code & Dockerfiles
│   ├── sre-agent/
│   │   └── Dockerfile          # Wraps Cloud Function in HTTP server
│   └── healthcheck/
│       ├── main.py             # FastAPI app with prometheus-client
│       └── Dockerfile
├── infrastructure/             # Helm values for system apps
│   ├── traefik/
│   │   └── values.yaml
│   ├── cert-manager/
│   │   ├── values.yaml
│   │   └── cluster-issuer.yaml # Let's Encrypt issuer
│   ├── kube-prometheus-stack/
│   │   └── values.yaml         # Grafana dashboard & PVC configs
│   └── sealed-secrets/
│       └── values.yaml
├── environments/
│   ├── local-wsl/
│   │   └── values-override.yaml # Overrides for WSL2 (HTTP, local hostnames)
│   └── production-vps/
│       └── values-override.yaml # Overrides for VPS (real domains, HTTPS)
└── secrets/
    └── *.sealed.yaml           # Encrypted secrets committed to git
```

## System Components

### 1. Ingress (Traefik)
- Utilizes the Traefik Ingress controller bundled with k3s.
- Redirects all HTTP (port 80) traffic to HTTPS (port 443).
- Uses simple Ingress routing rules mapped to custom domains.

### 2. TLS (cert-manager)
- In production, cert-manager issues certificates from Let's Encrypt.
- Standard HTTP-01 challenge is used for the VPS.
- Locally, cert-manager is configured to issue self-signed certificates or is bypassed for plain HTTP.

### 3. Secret Management (Sealed Secrets)
- Bitnami Sealed Secrets is deployed in the cluster to decrypt secrets.
- Secrets are encrypted locally using the `kubeseal` CLI and the public key of the cluster.
- Only encrypted `SealedSecret` files are committed to Git.

### 4. Observability (Prometheus & Grafana)
- Installed via `kube-prometheus-stack` Helm chart.
- A PersistentVolumeClaim (PVC) ensures Grafana dashboard changes are saved.
- Prometheus monitors system metrics and scrapes metrics from custom apps via `ServiceMonitor` resources.

---

## Custom Workloads

### 1. `sre-agent` (LLM Router)
- Wraps the existing Python code using GCP libraries into a standard Python container.
- Entrypoint runs `functions-framework --target=sre_agent --port=8080`.
- Environment variables (`TELEGRAM_BOT_TOKEN`, `OPENAI_API_KEY`) are injected via K8s Secrets.

### 2. `ai-sre-website` (FastAPI Website)
- Dockerfile copies `api/` and `static/` files from the `ai-sre.dev` repository.
- Exposes port 8000 using `uvicorn api.main:app`.
- Ingress routes traffic from `ai-sre.dev` to the service.

### 3. `healthcheck` (Metrics Service)
- A simple Python FastAPI service running in the cluster.
- Exposes `/healthz` (always returns `200 OK`).
- Exposes `/metrics` in Prometheus format tracking uptime, memory usage, and HTTP request count.

---

## Local WSL2 Setup Workflow

1. Enable `systemd` inside WSL2 by editing `/etc/wsl.conf`:
   ```ini
   [boot]
   systemd=true
   ```
2. Restart WSL: `wsl --shutdown`.
3. Install k3s inside WSL2:
   ```bash
   curl -sfL https://get.k3s.io | sh -
   ```
4. Verify cluster: `sudo kubectl get nodes`.
5. Point local domains to WSL2 IP in Windows `C:\Windows\System32\drivers\etc\hosts`.

---

## SSH Key Authorization Setup (Local WSL2 to VPS)

To authorize your local WSL2 machine to SSH into the remote VPS via WireGuard:

1. **Generate SSH Key on WSL2**:
   Run inside WSL2:
   ```bash
   ssh-keygen -t ed25519 -C "oleiarme-vps"
   ```
   Press Enter to save to default location `~/.ssh/id_ed25519`.

2. **Copy Public Key to VPS**:
   Run from WSL2:
   ```bash
   ssh-copy-id -i ~/.ssh/id_ed25519.pub user@vps-wireguard-ip
   ```
   *(Replace `user` with the VPS username and `vps-wireguard-ip` with the VPS IP address inside the WireGuard tunnel)*.

3. **Verify Passwordless Access**:
   Ensure you can log in without typing a password:
   ```bash
   ssh user@vps-wireguard-ip
   ```

4. **SSH Config for Simplicity**:
   Add to `~/.ssh/config` in WSL2:
   ```text
   Host vps
       HostName vps-wireguard-ip
       User user
       IdentityFile ~/.ssh/id_ed25519
   ```
   Now you can connect simply with `ssh vps`.
