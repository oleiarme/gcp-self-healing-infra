# Runbook: n8n Self-Healing Infrastructure

Incident playbook for n8n on GCP (Regional MIG + Stateful Disk). Each scenario covers: symptoms, diagnosis, resolution, and post-mortem trigger.

**SLO:** 99.5% availability / 28d rolling. Error budget: ~3.36h downtime per 28d window.
If downtime exceeds budget → start post-mortem within 48h.

**Architecture context:** n8n runs in Docker on a single `e2-micro` VM managed by a Regional MIG (`n8n-mig`). Postgres data lives on a persistent disk (`google-n8n-data`, `pd-standard`, `us-central1-a`) that **survives VM recreation**. The VM is replaced, not the disk.

---

## Table of Contents

1. [MIG Recreated VM (Health Check Failed)](#1-mig-recreated-vm-health-check-failed)
2. [Persistent Disk Not Attached (Startup Failed)](#2-persistent-disk-not-attached-startup-failed)
3. [Startup Timeout / Boot Loop](#3-startup-timeout--boot-loop)
4. [Application Update (In-Place Deploy)](#4-application-update-in-place-deploy)
5. [Secret Rotation](#5-secret-rotation)
6. [Infrastructure Redeploy (Terraform)](#6-infrastructure-redeploy-terraform)
7. [Backup & DR](#7-backup--dr)
8. [Billing Budget Alert](#8-billing-budget-alert)
9. [Escalation & On-Call](#9-escalation--on-call)
10. [SRE Agent (Auto-Diagnostics)](#10-sre-agent-auto-diagnostics)
11. [Quick Reference](#11-quick-reference)

---

## 1. MIG Recreated VM (Health Check Failed)

### Symptoms
- MIG shows instance recreation in GCP Console → Instance Groups → n8n-mig → Events
- Health check status: `UNHEALTHY`
- Startup logs show `❌  CRITICAL` messages
- n8n URL is unreachable for > 5 minutes

### Diagnosis
```bash
PROJECT_ID="<YOUR_PROJECT_ID>"
REGION="us-central1"

# 1. Check MIG status and current instance
gcloud compute instance-groups managed list-instances n8n-mig \
  --region=$REGION \
  --project=$PROJECT_ID \
  --format="table(instance.basename(), status, instanceStatus, lastAttempt.errors.errors[0].message)"

# 2. Was it a one-off or recurring? (check MIG errors + recent instance-insert audit logs)
gcloud compute instance-groups managed list-errors n8n-mig \
  --region=$REGION \
  --project=$PROJECT_ID

# 3. Check logs from the crashed VM (gce_instance uses instance_id, not instance_name)
gcloud logging read \
  'resource.type="gce_instance" AND (logName:"logs/startup_log" OR logName:"logs/cos_system")' \
  --project=$PROJECT_ID \
  --format="table(timestamp,textPayload,jsonPayload.message)" \
  --order=desc \
  --limit=50

# 4. Check serial port (if VM is completely unresponsive)
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=$REGION --project=$PROJECT_ID --format="value(instance.basename())" | head -1)
gcloud compute instances get-serial-port-output $INSTANCE \
  --zone=us-central1-a --project=$PROJECT_ID | tail -50
```

### Common Causes

| Cause | Signs | Fix |
|---|---|---|
| Disk not attached (startup.sh exited) | `❌ CRITICAL: Persistent disk not attached` in logs | See §2 |
| n8n OOM on e2-micro | `OOMKilled` in docker logs | Check `docker stats`; reduce n8n workflow concurrency |
| Docker pull timeout (Docker Hub) | Startup took > 20 min | AR mirror picks up next run; check §3 |
| Database unreachable | `ECONNREFUSED` in n8n logs | Check Postgres container: `docker compose ps postgres` |
| Secrets not accessible | `Failed to fetch` in startup log | Check SA IAM binding for Secret Manager |

### Resolution
**Self-healed automatically.** MIG replaced the VM. Verify the new VM is healthy:
```bash
# Check new instance status
gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID

# SSH and verify containers (once VM is RUNNING)
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID --format="value(instance.basename())" | head -1)

gcloud compute ssh $INSTANCE --zone=us-central1-a --tunnel-through-iap \
  --command="docker ps --filter name=n8n --filter name=postgres --filter name=cloudflared"
```

### Post-Mortem Trigger
If MIG recreates VM more than **3 times/month** → mandatory post-mortem.

---

## 2. Persistent Disk Not Attached (Startup Failed)

### Symptoms
- Startup logs show: `⏳ Waiting for disk attachment (X/30)...` then `❌ CRITICAL: Persistent disk not attached`
- VM exits startup script immediately after the disk wait loop
- MIG tries to recreate VM repeatedly

### Why This Happens
The `startup.sh` script looks for `/dev/disk/by-id/google-n8n-data`. GCP automatically prepends `google-` to the `device_name` set in Terraform. If Terraform has `device_name = "google-n8n-data"`, Linux sees `google-google-n8n-data` (double prefix) and the disk is not found.

**Current config (correct):** `device_name = "n8n-data"` → Linux: `google-n8n-data` ✅

### Diagnosis
```bash
# SSH into the problematic VM
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID --format="value(instance.basename())" | head -1)
gcloud compute ssh $INSTANCE --zone=us-central1-a --tunnel-through-iap \
  --command="ls -l /dev/disk/by-id/"

# What you should see:
# google-n8n-data -> ../../sdb   ← correct (one google- prefix)
# If you see google-google-n8n-data → Terraform device_name misconfigured
```

### Check Disk Is Attached to VM
```bash
gcloud compute instances describe $INSTANCE \
  --zone=us-central1-a --project=$PROJECT_ID \
  --format="json(disks)" | jq '.disks[].deviceName'
```

### Resolution

**If device_name is misconfigured (double prefix):**
1. Fix `main.tf`: set `device_name = "n8n-data"` in both `disk {}` block and `stateful_disk {}` block
2. Push to GitHub → `deploy.yml` recreates the VM with the correct config

**If disk genuinely not attached (e.g., MIG placed VM in wrong zone):**
```bash
# Manually attach the disk
gcloud compute instances attach-disk $INSTANCE \
  --disk=google-n8n-data \
  --zone=us-central1-a \
  --device-name=n8n-data \
  --project=$PROJECT_ID

# Then restart the startup script or just restart the VM
gcloud compute instances reset $INSTANCE --zone=us-central1-a --project=$PROJECT_ID
```

> ⚠️ **Note:** The disk `google-n8n-data` is zonal (`us-central1-a`). If the MIG places the VM in zone `b` or `f` due to a zonal incident, the disk cannot be attached. The VM will fail until zone `a` recovers. This is an accepted limitation of the Free Tier topology.

---

## 3. Startup Timeout / Boot Loop

### Symptoms
- Startup logs show the VM getting far (past disk mount) but n8n never becomes healthy
- Log: `failed to extract layer ... no space left on device`
- Or: `docker pull` hangs for > 15 minutes

### Diagnosis
```bash
# Check disk space on the VM
gcloud compute ssh $INSTANCE --zone=us-central1-a --tunnel-through-iap \
  --command="df -h && docker system df"

# Check if docker images are cached
gcloud compute ssh $INSTANCE --zone=us-central1-a --tunnel-through-iap \
  --command="docker images"
```

### Common Causes & Fixes

| Cause | Diagnosis | Fix |
|---|---|---|
| `no space left on device` during image extraction | `df -h` shows `/dev/root` > 85% full | Boot disk too small; increase to 25 GB in `main.tf` (see below) |
| Docker Hub rate limit | Pull error: `429 Too Many Requests` | Next run will use Artifact Registry mirror (populated after first successful push) |
| AR image not yet mirrored | `⚠️ AR miss` in logs, pulling from Docker Hub | Normal on first deploy; AR populated on next CI run |
| n8n crashes on startup | `docker compose logs n8n` shows panic | Check DB connectivity, encryption key, schema migration |
| Boot disk broken: kernel never reaches cloud-init (VM RUNNING, MIG `VERIFYING`, Cloudflare 530) | `gcloud compute instances get-serial-port-output $INSTANCE --zone=$ZONE \| grep -E "verity\|Waiting for root"` shows `verity: Data device lookup failed (-ENODEV)` and `Waiting for root device /dev/dm-0` | `reset` does not help. Recreate: `gcloud compute instance-groups managed recreate-instances n8n-mig --instances=$INSTANCE --region=us-central1` (cold start ~16 min; data on the stateful disk is safe). Known cause: a stopped VM stopped again mid COS first boot after a template change — see [post-mortem 2026-11-26](docs/postmortems/2026-11-26-standby-vm-boot-hang.md) |

### Fix: Boot Disk Too Small

If you see `no space left on device`:

```
# In terraform/main.tf — disk block:
disk {
  source_image = data.google_compute_image.cos.self_link  # pinned COS version
  disk_size_gb = 25   # Free Tier: 25 GB boot + 5 GB data = 30 GB total
  auto_delete  = true
  boot         = true
}
```

**Free Tier:** 20 GB boot + 10 GB data disk = **30 GB total** (within Free Tier limit).

Push to GitHub → deploy.yml applies the change.

### Fix: Boot Loop (Extend Grace Window)

If the VM keeps getting killed by MIG before startup completes:
```bash
# Check current vm_boot_grace_seconds / initial_delay_sec
grep -E "vm_boot_grace_seconds|initial_delay_sec" terraform/main.tf
# Should be 2400 (40 min).
```

---

## 4. Application Update (In-Place Deploy)

Use this to update n8n or cloudflared **without recreating the VM** (2-5 seconds downtime instead of 15-30 minutes).

### When to Use `app-deploy.yml`
- n8n version bump
- cloudflared version update
- Config changes that don't require infrastructure changes

### Step-by-Step

1. Go to **GitHub → Actions → App Deploy (In-Place) → Run workflow**
2. Fill in the inputs:
   - **n8n_image**: new image ref (e.g. `docker.io/n8nio/n8n:1.1.0@sha256:...`). Leave empty to use the current `variables.tf` default.
   - **cloudflared_image**: leave empty if not updating
   - **skip_mirror**: check only if the image is already in Artifact Registry
3. Click **Run workflow** and monitor progress

### What Happens Under the Hood
1. GitHub mirrors the new image to Artifact Registry (`us-central1-docker.pkg.dev/PROJECT_ID/n8n-docker/`)
2. SSH into the running VM via IAP tunnel (no public port opened)
3. Pull the new image (from AR if available, Docker Hub as fallback)
4. `sed` updates `/var/lib/docker/compose/n8n/.env` with the new image refs
5. `docker-compose up -d --force-recreate n8n cloudflared` — recreates only `n8n` and `cloudflared`
6. Waits for `http://127.0.0.1:5678/healthz` (200 OK) and fails the workflow if unhealthy

### After Testing: Persist the Version in Code
The in-place deploy changes the **running** container. If the VM is recreated (health check failure, zone incident), it boots with the version from `variables.tf`.

Update `terraform/variables.tf` to match the running version:
```hcl
variable "n8n_image" {
  default = "docker.io/n8nio/n8n:1.1.0@sha256:<new-digest>"
}

variable "n8n_image_tag" {
  default = "1.1.0"
}
```

Then push:
```bash
git add terraform/variables.tf
git commit -m "feat: upgrade n8n to 1.1.0"
git push
```

This triggers `deploy.yml`, which recreates the VM with the new image permanently.

---

## 5. Secret Rotation

### When to Rotate

| Secret | Secret Manager ID | Trigger |
|---|---|---|
| DB password | `n8n-db-secret` | Security incident, on-demand |
| n8n encryption key | `n8n-encryption-key` | Security incident (⚠️ data loss risk if not done carefully) |
| Cloudflare Tunnel token | `n8n-cf-token` | Cloudflare account change, token compromised |

> **Note:** After secret rotation, the **running VM still uses the old secret** from memory. You must recreate the VM to pick up the new value. For `n8n-db-secret`, the startup script syncs the Postgres role password from Secret Manager on every boot, so rotating it only needs the VM recreate.

### How to Rotate

```bash
PROJECT_ID="<YOUR_PROJECT_ID>"
REGION="us-central1"
SECRET_NAME="n8n-db-secret"  # or n8n-encryption-key / n8n-cf-token
NEW_VALUE="your-new-secret-value"

# 1. Add new version to Secret Manager
echo -n "$NEW_VALUE" | gcloud secrets versions add $SECRET_NAME \
  --data-file=- \
  --project=$PROJECT_ID

# 2. Also update the GitHub Secret for future deploys
# Go to: Settings → Secrets → Actions → TF_VAR_db_password (or equivalent)
# Update the value there as well.

# 3. Recreate VM to pick up new secret
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=$REGION --project=$PROJECT_ID --format="value(instance.basename())" | head -1)

gcloud compute instance-groups managed recreate-instances n8n-mig \
  --region=$REGION \
  --instances=$INSTANCE \
  --project=$PROJECT_ID

# 4. Wait and verify
sleep 300  # ~5 min for startup
gcloud compute instance-groups managed list-instances n8n-mig \
  --region=$REGION --project=$PROJECT_ID
```

### ⚠️ Encryption Key Special Case

Changing the n8n encryption key means **all existing encrypted credentials in n8n become unreadable**. Only rotate if:
- The current key is compromised
- You have no encrypted credentials in n8n OR you can re-enter them all

If n8n fails after rotation with `encryption key mismatch`:
```bash
# Roll back to previous key version (startup_cos.sh reads versions/latest, so
# disable the bad newer version first!)
gcloud secrets versions list n8n-encryption-key --project=$PROJECT_ID

gcloud secrets versions disable <bad_version> \
  --secret=n8n-encryption-key --project=$PROJECT_ID

gcloud secrets versions enable <previous_version> \
  --secret=n8n-encryption-key --project=$PROJECT_ID

# Recreate VM to pick up the restored key
```

---

## 6. Infrastructure Redeploy (Terraform)

### When This Happens
- Push to `main` triggers `deploy.yml`
- Changes to `main.tf` (disk size, MIG config, network) require VM recreation
- `update_policy { replacement_method = "RECREATE" }` means old VM is **terminated then new VM created**

### Expected Timeline
| Phase | Duration |
|---|---|
| `terraform plan` review | 2-3 min |
| `terraform apply` (infra changes) | 5-15 min |
| New VM boot + startup.sh | 15-30 min (cold start) |
| Start of a stopped VM (standby pool, daily morning start) | ~4 min (no image pull) |
| n8n becomes healthy | Total: **20-45 min** |

### How to Monitor
```bash
# Watch MIG errors during deploy
gcloud compute instance-groups managed list-errors n8n-mig \
  --region=us-central1 --project=$PROJECT_ID

# Check VM status
gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID

# Watch startup logs (once VM is RUNNING)
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID --format="value(instance.basename())" | head -1)

gcloud compute ssh $INSTANCE --zone=us-central1-a --tunnel-through-iap \
  --command="tail -f /var/log/startup.log"
```

### Disk Resize Procedure

> **Warning:** Google Cloud does not allow shrinking a disk. You can only grow it.

To shrink a disk (e.g., from 20 GB to 10 GB):
1. Temporarily set `prevent_destroy = false` in the disk lifecycle block
2. Push, let Terraform attempt the plan
3. Terraform will show `forces replacement` for the disk
4. Manually delete the disk via gcloud **before** pushing again:
   ```bash
   # Delete the VM (detach disk). Not `resize --size=0`: with the standby
   # pool a stopped VM is not deleted by resize and keeps the disk attached.
   INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
     --region=us-central1 --format="value(instance.basename())" | head -1)
   gcloud compute instance-groups managed delete-instances n8n-mig \
     --instances="$INSTANCE" --region=us-central1

   # Wait for VM to stop (check it's gone)
   gcloud compute instances list --filter="name ~ n8n"

   # Delete the disk
   gcloud compute disks delete google-n8n-data --zone=us-central1-a --quiet
   ```
5. Push your changes → Terraform creates the new smaller disk
6. Restore `prevent_destroy = true` in a follow-up commit

---

## 7. Backup & DR

### 7.1 Daily Backup (Postgres + workflows)

The `n8n-backup.timer` on the VM runs daily at 19:30 Europe/Lisbon (before the
20:00 nightly stop; a missed day is caught up after the next start). It uploads
two objects to the backup bucket (`$BACKUP_BUCKET`; kept 30 days, then 30 more
days as a noncurrent version — list those with `gcloud storage ls -a`).
The bucket is named `<project_id>-backup-<random>`, not the `BACKUP_BUCKET_NAME`
variable (that one only names the `-logs` buckets). Get it from Terraform:
`BACKUP_BUCKET=$(terraform -chdir=terraform output -raw backup_bucket)`.

- `backup-<stamp>.sql.gz` — `pg_dumpall` (workflows, encrypted credentials, history);
- `workflows-<stamp>.tar.gz` — one JSON per workflow, in the
  `n8n export:workflow --all --separate` format. It is read with SQL; after a schema change
  (n8n upgrade), a SQL error or with no workflows, the n8n command runs instead. The log
  entry ends with `(workflows via SQL)` or `(workflows via n8n CLI)`.

Each run writes one entry to the `n8n_backup` log; a failed run writes
`CRITICAL: n8n backup failed - <step>` and fires the alert "n8n daily backup failed".
Containers are named `n8n-<service>-1` (`n8n-postgres-1`, `n8n-n8n-1`), not `postgres`.
Before 2026-11-27 the script ran `docker exec postgres` and never wrote a backup.

```bash
# Check latest backups on GCS, and the last run results
gcloud storage ls -l gs://$BACKUP_BUCKET/ | sort -k2 | tail -4
gcloud logging read 'logName:"logs/n8n_backup"' --freshness=3d --limit=5   --format="value(timestamp,severity,textPayload)"

# Trigger a backup now, and see its result
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID --format="value(instance.basename())" | head -1)
gcloud compute ssh $INSTANCE --zone=us-central1-a --project=$PROJECT_ID --tunnel-through-iap   --command="sudo systemctl start n8n-backup.service; RC=\$?; sudo journalctl -u n8n-backup.service -n 30 --no-pager; exit \$RC"
echo "backup exit code: $?"   # 0 = both files uploaded; anything else = no complete backup
```

### 7.2 Restore from GCS Backup

`scripts/restore_n8n_db.sh` restores in two steps. `load` puts the backup into a
separate database: n8n keeps running, and any SQL error stops it with the live
data untouched. `swap` then puts it in place of the live database, which is kept
under another name. Only the n8n database is restored, not the Postgres roles and
passwords.

Do it between 08:45 and 18:30 Lisbon: the backup runs at 19:30 and the VM stops
at 20:00. Run the commands from a workstation, in the repository folder (COS has
no `gcloud`), all in one terminal: the steps share variables.

**1. Turn autohealing off.** n8n needs about 4 minutes to start, and the MIG
recreates the VM after 8 minutes without n8n.

```bash
gcloud compute instance-groups managed update n8n-mig --region=us-central1 \
  --project=$PROJECT_ID --action-on-vm-failed-health-check=do-nothing
# Must show onFailedHealthCheck: DO_NOTHING. If not, stop here.
gcloud compute instance-groups managed describe n8n-mig --region=us-central1 \
  --project=$PROJECT_ID --format="yaml(instanceLifecyclePolicy)"
```

**2. Load the backup.** Check the list of workflows and the number of credentials
that it prints. The file holds the whole database: keep it out of the repository.

```bash
INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=us-central1 --project=$PROJECT_ID --format="value(instance.basename())" | head -1)
BACKUP_FILE="backup-<stamp>.sql.gz"
# After 30 days the file is an old version: find its number with
# "gcloud storage ls -a gs://$BACKUP_BUCKET/$BACKUP_FILE" and set GENERATION="#<number>".
GENERATION=""
RESTORE_DIR=${RESTORE_DIR:-$(mktemp -d)}   # the same folder if you repeat this step
vm() { gcloud compute ssh $INSTANCE --zone=us-central1-a --project=$PROJECT_ID \
  --tunnel-through-iap --command="$1"; }

gcloud storage cp "gs://$BACKUP_BUCKET/$BACKUP_FILE$GENERATION" "$RESTORE_DIR/$BACKUP_FILE" &&
gcloud compute scp "$RESTORE_DIR/$BACKUP_FILE" scripts/restore_n8n_db.sh $INSTANCE: \
  --zone=us-central1-a --project=$PROJECT_ID --tunnel-through-iap &&
vm "sudo bash restore_n8n_db.sh load $BACKUP_FILE"
```

To give up here, delete the loaded copy, then do step 4 and the last block of
step 5:

```bash
vm "sudo bash restore_n8n_db.sh cancel"
```

**3. Swap.** Give the n8n version that made the backup: the script refuses if the
VM runs another one, because n8n 2 would upgrade an n8n 1 database at once.

```bash
vm "sudo bash restore_n8n_db.sh swap <version, for example 2.50.21>"
```

If a step fails, fix the reason and run the same step again. After a failed
`swap` n8n can be stopped: it starts when `swap` succeeds.

**4. Turn autohealing on again**, but not too early, or the MIG recreates the VM.
First wait until n8n answers (`docker ps` shows `healthy` up to 2 minutes later):

```bash
vm "curl -sf http://127.0.0.1:5678/healthz"
```

Then wait until the MIG shows `HEALTHY` and `NONE`, about 2 minutes later. This
alone is not enough: the MIG shows `HEALTHY` without checking n8n in the first 30
minutes after a boot, and for up to 8 minutes after n8n stops.

```bash
gcloud compute instance-groups managed list-instances n8n-mig --region=us-central1 \
  --project=$PROJECT_ID \
  --format="table(instance.basename(),currentAction,instanceHealth[0].detailedHealthState)"
```

Only then:

```bash
gcloud compute instance-groups managed update n8n-mig --region=us-central1 \
  --project=$PROJECT_ID --action-on-vm-failed-health-check=default-action
```

**5. Clean up** when the workflows run. Delete the previous database (the daily
backup does not contain it):

```bash
vm "sudo bash restore_n8n_db.sh clean"
```

Then delete the copies of the backup file:

```bash
vm "rm -f $BACKUP_FILE restore_n8n_db.sh"
rm -r "$RESTORE_DIR" && unset RESTORE_DIR
```

Credentials in the dump stay encrypted with `N8N_ENCRYPTION_KEY`; a restore
on a new n8n needs the same key.

Only workflows (no Postgres restore): copy `workflows-<stamp>.tar.gz` to the VM, then

```bash
mkdir /tmp/wf && tar xzf workflows-<stamp>.tar.gz -C /tmp/wf
sudo docker cp /tmp/wf n8n-n8n-1:/tmp/wf
sudo docker exec -u node n8n-n8n-1 n8n import:workflow --separate --input=/tmp/wf
```

Restore test 2026-11-27: the dump restored into a throwaway postgres container
on the VM gave all 3 workflows and 8 credentials.

### 7.3 Persistent Disk Recovery

The `google-n8n-data` disk has `prevent_destroy = true` and `delete_rule = "NEVER"`. It is **never deleted during VM recreation**.

To verify the disk exists and is intact after a VM recreation:
```bash
gcloud compute disks describe google-n8n-data \
  --zone=us-central1-a --project=$PROJECT_ID \
  --format="json(name, sizeGb, status, lastAttachTimestamp)"

# Expected output:
# "status": "READY"
# "sizeGb": "10"
```

To check data is intact after VM restart:
```bash
gcloud compute ssh $INSTANCE --zone=us-central1-a --tunnel-through-iap \
  --command="df -h /mnt/disks/n8n-data && ls -la /mnt/disks/n8n-data/postgres17/"
```

### 7.4 Terraform State Rollback

Every `terraform apply` writes a new GCS object version. To roll back:
```bash
BUCKET="<your-tfstate-bucket>"
PREFIX="terraform/state"

# List state versions (newest first)
gcloud storage ls --versions "gs://$BUCKET/$PREFIX/default.tfstate"

# Restore a previous version
gcloud storage cp "gs://$BUCKET/$PREFIX/default.tfstate#<generation>" \
  "gs://$BUCKET/$PREFIX/default.tfstate"

# Verify the rollback
terraform plan  # should show no changes if code matches state
```

### 7.5 Secret Version Restore

Each Secret Manager secret keeps all versions. To roll back after a bad rotation:
```bash
# List versions
gcloud secrets versions list n8n-encryption-key --project=$PROJECT_ID

# Disable bad version, enable previous one
gcloud secrets versions disable <bad_version> \
  --secret=n8n-encryption-key --project=$PROJECT_ID

gcloud secrets versions enable <previous_version> \
  --secret=n8n-encryption-key --project=$PROJECT_ID

# Recreate VM to pick up the restored secret
gcloud compute instance-groups managed recreate-instances n8n-mig \
  --region=us-central1 \
  --instances=$INSTANCE \
  --project=$PROJECT_ID
```

### 7.6 Zonal Failover Limitations

The Regional MIG can relocate the VM to `us-central1-b` or `us-central1-f` if zone `a` is unavailable. **However**, the persistent disk `google-n8n-data` is zonal (`us-central1-a`). If zone `a` is unavailable:

- VM will relocate to a surviving zone ✅
- But the disk **cannot be attached** to the new VM in a different zone ❌
- n8n will **not start** until zone `a` recovers

**Mitigation options:**
1. Accept the risk (current approach, for Free Tier)
2. Restore from GCS backup to a temporary in-memory Postgres until zone `a` recovers

### 7.7 Postgres 15 to 17: Move and Rollback

The first boot with the Postgres 17 image copies the n8n database from
`/mnt/disks/n8n-data/postgres` (15) to `postgres17` before n8n starts
(`scripts/startup_cos.sh` step 9.6). It compares every table and only then
gives the copy its final name. The old directory stays in place.

Only the n8n database is copied. The unused old n8n copy in the `postgres`
database stays in the old directory and in bucket backups made before the move.

**The move failed** (`CRITICAL: startup failed`, "15 to 17 move failed"): the
data is intact in `postgres/`, n8n is down. The reason is in
`/var/log/startup.log`. The next boot tries again from the original. Each failed
try leaves a `postgres17.try-<time>` directory: remove it by hand later.

**Roll back:** revert the pull request that set `postgres_image` to 17, and deploy.
The old directory does not have changes made in n8n after the move: save the
workflows first (§7.1). Before a second move to 17, rename the first copy,
or n8n starts with that older data:

```bash
sudo mv /mnt/disks/n8n-data/postgres17 /mnt/disks/n8n-data/postgres17.old
```

### 7.8 n8n 1 to 2: Upgrade and Rollback

n8n 2 changes the database on its first start. Run a backup (§7.1) right before
the deploy: its exit code must be 0. Write down the name of its
`backup-<stamp>.sql.gz`, the rollback needs it. Do not use App Deploy (§4) for
this step: it changes only the image, and n8n 2 also needs the `N8N_RUNNERS_*`
settings from the compose file.

**Check after the deploy:** `sudo docker logs n8n-n8n-1 2>&1 | grep -i runner` must
not show `Failed to connect to n8n task broker`. If it does, raise
`N8N_RUNNERS_GRANT_TOKEN_TTL`. Then check that a workflow with a Code node runs.

**Roll back:** the old image alone is not enough. n8n 1.123.113 starts on the
upgraded database, but it did not run workflows there (test 2026-12-30). Do all
steps between 08:45 and 18:30 Lisbon: after a deploy in the evening or at night
the VM is stopped again, also in the middle of a restore.

1. Turn autohealing off (§7.2 step 1).
2. Do not use the Revert button of the upgrade pull request: later changes touch
   the same lines. Open a pull request that changes only these two defaults in
   `terraform/variables.tf`, and deploy it:

   ```text
   n8n_image      docker.io/n8nio/n8n:1.123.113@sha256:6370393e83a36ea1c2221ced79170fa3954412d7b1bc1160eb9100ff478a2a8b
   n8n_image_tag  1.123.113
   ```

   `gh variable list` and `gh variable list --env production` must not show
   `TF_VAR_n8n_image` or `TF_VAR_n8n_image_tag`: they would override these
   defaults. The other settings can stay, n8n 1 works with them.
3. Wait for the new VM. A green deploy does not mean that it is ready, and its
   name does not change:

   ```bash
   gcloud compute instance-groups managed wait-until n8n-mig --version-target-reached \
     --timeout=1800 --region=us-central1 --project=$PROJECT_ID
   gcloud compute instance-groups managed wait-until n8n-mig --stable \
     --timeout=1800 --region=us-central1 --project=$PROJECT_ID
   ```

   If the startup reports a failure because n8n 1 cannot use the upgraded
   database, go on: the restore only needs Postgres.
4. Restore the backup made before the upgrade (§7.2 steps 2 and 3, with version
   `1.123.113`). Use the name you wrote down, not the latest backup: a later one
   holds the n8n 2 database. Changes made after the upgrade are lost. If the
   script says that the VM startup is still running, wait and try again.
5. Check that a workflow runs, then turn autohealing on again and clean up (§7.2
   steps 4 and 5).

For the upgrade of 2026-12-30 the last backup before n8n 2 is
`backup-20261230T121854.sql.gz` (kept 30 days, then 30 more as an old version).

### 7.9 n8n 2 to 3: Upgrade and Rollback

n8n 3 changes the database on its first start. Merge between 08:45 and 14:00
Lisbon, so that a rollback also fits before 18:30. Do not use App Deploy (§4): if
n8n is not healthy in time, it puts back only the old image, on a database that
n8n 3 has already changed.

**Before the merge**

1. In n8n open **Settings > Migration Report**, refresh it and check both tabs.
   Findings in a workflow that is switched on must be fixed first. n8n 3.7.8 does
   not have this report any more.
2. Set `INSTANCE` and `vm` as in §7.2 step 2 and write down the version, the
   number of migrations, the workflows and the number of credentials:

   ```bash
   check_n8n() {
     vm "sudo docker exec n8n-n8n-1 n8n --version"
     vm "sudo docker exec n8n-postgres-1 psql -X -U n8n -d n8n -Atc 'SELECT count(*) FROM migrations' \
       -c 'SELECT name, active FROM workflow_entity ORDER BY name' -c 'SELECT count(*) FROM credentials_entity'"
   }
   check_n8n
   ```

3. Run a backup (§7.1): its exit code must be 0. Write down the name of its
   `backup-<stamp>.sql.gz`, the rollback needs it.
4. `gh variable list` and `gh variable list --env production` must not show
   `TF_VAR_n8n_image` or `TF_VAR_n8n_image_tag`: they would override the version
   in the pull request.

**After the deploy**

1. A green deploy does not mean that the new VM is ready. Run the two `wait-until`
   commands from §7.8 step 3.
2. `/healthz` answers before the migrations end. Wait until this prints
   `{"status":"ok"}`, at most 40 minutes after the VM start:

   ```bash
   vm "sudo docker exec n8n-n8n-1 wget -qO- http://127.0.0.1:5678/healthz/readiness"
   ```

3. Run `check_n8n` again. The version must be 3.7.8 and there must be 36 more
   migrations; the workflows, their `active` state and the number of credentials
   must be the same.
4. The first command must print 0 (restarts), the second must show no failed
   migration, activation or runner:

   ```bash
   vm "sudo docker inspect -f '{{.RestartCount}}' n8n-n8n-1"
   vm "sudo docker logs --tail 50 n8n-n8n-1"
   ```

5. Open the editor in a browser: n8n 3 blocks scripts that a proxy such as
   Cloudflare adds to the page.
6. Check that a workflow with a Code node and one that uses a credential run, and
   that a new backup ends with exit code 0.

**Roll back** if n8n restarts in a loop, if step 2 does not finish in time, or if
migrations, credentials or Code nodes fail. If only the backup fails, n8n can stay
on: fix the backup before 19:30.

Follow the rollback steps in §7.8, with three differences:

- After step 1 (autohealing off), stop n8n and switch off all workflows. n8n
  2.50.21 does run workflows on the n8n 3 database, and would process mail before
  the restore. The backup brings the workflows back switched on. Go on only if
  this prints `UPDATE` and then 0; if not, fix the reason and repeat it. In a new
  terminal first set `INSTANCE` and `vm` (§7.2 step 2).

  ```bash
  vm "sudo docker stop n8n-n8n-1" &&
  vm "sudo docker exec n8n-postgres-1 psql -X -v ON_ERROR_STOP=1 -U n8n -d n8n \
    -c 'UPDATE workflow_entity SET active = false, \"activeVersionId\" = NULL' \
    -Atc 'SELECT count(*) FROM workflow_entity WHERE active OR \"activeVersionId\" IS NOT NULL'"
  ```

- The image defaults in step 2 are:

  ```text
  n8n_image      docker.io/n8nio/n8n:2.50.21@sha256:6883eff5bdbad2c821ee7be3bde9098a5f54e9b37cfd75548e4391a5d0d428dc
  n8n_image_tag  2.50.21
  ```

- In step 4 the version for `swap` is `2.50.21`, and the backup is the one from
  "Before the merge".

Changes made after that backup are lost, and mail processed since then can be
processed again.

---

## 8. Billing Budget Alert

The optional `google_billing_budget` sends alerts at 50/90/100% of `var.monthly_budget_usd` (default $5).

| Threshold | Action |
|---|---|
| **50%** | Acknowledge; investigate if spend jumped outside normal pattern. Check for accidental egress or a forgotten resource. |
| **90%** | Page on-call. Identify root cause. Decide: raise budget or revert the change causing the spike. |
| **100%** | Incident. Something is actively consuming more than the Free-Tier envelope. Treat as cost-incident with post-mortem. |

**Common causes of unexpected spend:**
- Static IP not attached to a running VM (small hourly charge)
- Artifact Registry storage > 0.5 GB (old image versions accumulate)
- Egress traffic spike

**Check Artifact Registry storage:**
```bash
gcloud artifacts docker images list \
  us-central1-docker.pkg.dev/<YOUR_PROJECT_ID>/n8n-docker \
  --format="table(IMAGE, DIGEST, TAGS, CREATE_TIME, UPDATE_TIME)"
```

**Clean up old AR images (keep last 2 versions):**
```bash
# List and delete old digests manually via the GCP Console:
# Artifact Registry → n8n-docker → n8n → select old digests → Delete
```

---

## 9. Escalation & On-Call

> The **roster** (who gets paged this week) lives in [`docs/oncall.md`](docs/oncall.md). This section covers paging rules and severity levels.

### 9.1 Severity Matrix

| Severity | Signal | Ack SLA | Resolve SLA | Channels |
|---|---|---|---|---|
| **P1** | `slo_fast_burn` (14.4×), `log_ingestion_absent`, disk not attached | 15 min | 2 h | Email + Slack + Telegram |
| **P2** | `slo_slow_burn` (6×), > 3 VM recreations/month, budget 90% | 1 h | 8 h | Slack #n8n-ops + Telegram |
| **P3** | Single startup failure, one-off uptime blip, budget 50% | Next business day | 72 h | GitHub issue |

Escalation on ack-SLA miss: 1× → backup on-call; 2× → engineering manager.

### 9.2 Triage Checklist (P1)

Run in order. Stop at the first signal that resolves the incident:

1. **Ack** the page. Note the alert policy name and the exact fire time.
2. **Confirm scope**: is n8n reachable externally? Check the Cloud Monitoring dashboard (`terraform output dashboard_id`).
3. **Triage by signal:**
   - `slo_fast_burn` or `slo_slow_burn` → §1 (MIG recreation) or §3 (startup timeout)
   - `startup_critical` → §3 (startup timeout); the log filter identifies the exact VM
   - `log_ingestion_absent` → COS logging broken; SSH and check `google-logging-enabled=true` metadata and `sudo journalctl -u fluent-bit` / `google-fluentd`
   - Disk not attached → §2
   - Budget alert → §8
4. If no procedure resolves within the SLA → escalate and begin a post-mortem draft.

### 9.3 Post-Mortem Trigger Matrix

A post-mortem (using [`docs/postmortems/TEMPLATE.md`](docs/postmortems/TEMPLATE.md)) is **required** when:

| Trigger | Deadline |
|---|---|
| Any P1 incident, regardless of duration | Draft within 48h; FINAL within 7 days |
| Error budget ≥ 50% consumed in 28d | Weekly review until month-end |
| Error budget 100% consumed | Immediate — release freeze per `docs/error-budget-policy.md` |
| MIG recreates VM > 3× in one calendar month | FINAL within 7 days |
| Same root cause recurs within 30 days | FINAL within 7 days; link to prior post-mortem |

## 10. SRE Agent (Auto-Diagnostics)

Incident playbook for the SRE auto-diagnostics Cloud Function (`sre-agent`).

**Architecture context:** The SRE Agent runs as a Cloud Function Gen2 triggered by Pub/Sub message publishing on `sre-incidents`. It queries Cloud Logging/Monitoring, calls the Gemini LLM for diagnosis, and posts reports to Telegram. It uses Firestore (Native mode, `(default)` database, `terraform/firestore.tf`) for idempotency dedup, cross-incident correlation, and cost tracking.

---

### Symptoms
- Alert policy `SRE agent health degraded (failed deliveries)` is triggered in Cloud Monitoring
- Telegram alerts are missing or silent when Cloud Monitoring alert policies fire
- Telegram alerts show prefix `[budget exhausted]` or `[llm down: <reason>]`

### Diagnosis
```bash
PROJECT_ID="<YOUR_PROJECT_ID>"
REGION="us-central1"

# 1. Check Cloud Function Gen2 status
gcloud functions describe sre-agent \
  --gen2 \
  --region=$REGION \
  --project=$PROJECT_ID \
  --format="table(name, state, serviceConfig.serviceAccountEmail, eventTrigger.pubsubTopic)"

# 2. View Cloud Function error logs
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="sre-agent" severity>=ERROR' \
  --project=$PROJECT_ID \
  --format="table(timestamp, resource.labels.service_name, severity, textPayload, jsonPayload.message)" \
  --order=desc \
  --limit=50

# 3. Check for specific LLM call failure events in logs
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="sre-agent" AND (jsonPayload.event="llm_failed" OR jsonPayload.event="processing_error" OR jsonPayload.event="processing_timeout" OR jsonPayload.event="budget_exhausted")' \
  --project=$PROJECT_ID \
  --format="json(timestamp, jsonPayload)" \
  --order=desc \
  --limit=10
```

### Common Causes

| Cause | Signs | Fix |
|---|---|---|
| Gemini API key expired / bad | `llm_failed` with `API key not valid` or `400` in logs | Rotate LLM API key. See `docs/sre-agent-runbook.md` §Step 2 |
| Telegram Bot token or Chat ID wrong | `Telegram API error` or timeouts in logs | Check secrets and environment variables in Terraform config |
| Firestore permission issues | `google.api_core.exceptions.PermissionDenied` in logs | Verify SRE Agent service account has `roles/datastore.user` role |
| LLM daily budget exceeded | Telegram message prefixed with `[budget exhausted]` | Wait for daily budget reset or increase `LLM_BUDGET_USD_PER_DAY` in Terraform variables |
| Kill-switch active | Cloud Function logs show status `disabled` on invocation | Verify if `SRE_AGENT_ENABLED` env variable is set to `false`. Set to `true` to enable. |
| Daily LLM limit reached | Telegram message prefixed with `[daily LLM limit]`; log `event=llm_daily_limit` | Expected: only the first incident of the UTC day gets an LLM diagnosis (`LLM_MAX_DIAGNOSES_PER_DAY`). |
| Agent returns HTTP 500, Pub/Sub keeps redelivering | `sre-agent` request log full of `500`; traceback in stdout | Read the traceback (`severity>=ERROR`). Payload-format bugs: compare with the [notification schema](https://cloud.google.com/monitoring/support/notification-options) and `tests/fixtures_cloud_monitoring.py`. See post-mortem 2026-11-30. |
| Agent returns HTTP 403 on every delivery | `sre-agent` request log full of `403`, no `event=invocation` | The trigger account `sre-agent-invoker` lacks `roles/run.invoker` on the service; usually a deploy stopped half-applied. Check: `gcloud run services get-iam-policy sre-agent --region=$REGION --project=$PROJECT_ID`. Fix the deploy error, re-run the deploy, then send a test alert (below). See post-mortem 2026-12-08. |
| Every alert logged as `bad_payload` | log `event=bad_payload` for real alerts | The alert policy has no `user_labels.sre_kind`, or its value is not a `KIND_HANDLERS` key (`alerts.py`). |
| `/healthz/deep` 404 `Cannot GET` from outside | uptime check "n8n /healthz/deep" at 0 % | Cloudflare tunnel `n8n` → Routes must match [`cloudflare/tunnel-n8n-routes.yaml`](cloudflare/tunnel-n8n-routes.yaml): `^/healthz/deep$` → `http://healthz-sidecar:8080` **above** the catch-all `http://n8n:5678`. Routes are edited by hand in the dashboard; keep the file in sync. Check from outside: `python scripts/check-tunnel-routes.py --live`. |

### Send a Test Alert

Run this after any change to the agent, its trigger or its IAM. It sends a real Telegram message and can use the one LLM diagnosis of the UTC day. Ignore the diagnosis text: the incident is not real.

```bash
ID="TEST-manual-$(date +%s)"
gcloud pubsub topics publish sre-incidents --project=$PROJECT_ID --message="{\"incident\":{\"incident_id\":\"$ID\",\"policy_name\":\"TEST manual check\",\"policy_user_labels\":{\"sre_kind\":\"vm_cpu_high\"},\"severity\":\"Warning\",\"state\":\"open\",\"started_at\":$(date +%s),\"summary\":\"TEST: not a real incident\"}}"

# After about 1 minute: expect status 200, and the message with this ID in Telegram
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="sre-agent" AND httpRequest.status>0' \
  --project=$PROJECT_ID --freshness=10m --limit=3 --format="value(timestamp,httpRequest.status)"
```

### Resolution

See step-by-step procedures in [docs/sre-agent-runbook.md](docs/sre-agent-runbook.md):
- **Step 1: Disable SRE Agent (Kill-Switch)**
- **Step 2: Rotate LLM API Key**
- **Step 3: Troubleshoot Diagnosis Failures**

### Post-Mortem Trigger
- If SRE Agent fails to function correctly (e.g. `sre_agent_health_degraded` fires) during a P1 incident.
- If SRE Agent daily cost exceeds 5.00 USD.

---

## 11. Quick Reference

### Most Used Commands

```bash
# Set these once in your shell session:
export PROJECT_ID="<YOUR_PROJECT_ID>"
export REGION="us-central1"
export ZONE="us-central1-a"
export INSTANCE=$(gcloud compute instance-groups managed list-instances n8n-mig \
  --region=$REGION --project=$PROJECT_ID --format="value(instance.basename())" | head -1)
```

| Command | When |
|---|---|
| `gcloud compute instance-groups managed list-instances n8n-mig --region=$REGION --project=$PROJECT_ID` | Check MIG and VM status |
| `gcloud compute instance-groups managed list-errors n8n-mig --region=$REGION --project=$PROJECT_ID` | MIG errors (recreations, failures) |
| `gcloud compute ssh $INSTANCE --zone=$ZONE --tunnel-through-iap` | SSH into VM (no open ports) |
| `gcloud compute ssh $INSTANCE --zone=$ZONE --tunnel-through-iap --command="..."` | Run single command on VM |
| `tail -f /var/log/startup.log` | Full startup trace (run on VM) |
| `sudo docker ps` | Container status (run on VM) |
| `sudo docker logs --tail=50 n8n-n8n-1` | n8n errors (run on VM; compose names containers `n8n-<service>-1`) |
| `df -h && ls -la /mnt/disks/n8n-data/postgres17/` | Check disk mounted and data present (run on VM) |
| `ls -l /dev/disk/by-id/` | Verify disk symlinks (run on VM) |
| `gcloud compute instances get-serial-port-output $INSTANCE --zone=$ZONE` | Serial console (when SSH fails) |
| `gcloud logging read 'resource.type="gce_instance" AND logName:"logs/startup_log"' --project=$PROJECT_ID --limit=50` | Startup CRITICAL logs from Cloud Logging |
| `gcloud secrets versions list n8n-db-secret --project=$PROJECT_ID` | List secret versions |
| `gcloud compute disks describe google-n8n-data --zone=$ZONE --project=$PROJECT_ID` | Verify data disk exists |
| `gcloud storage ls --versions "gs://<bucket>/terraform/state/default.tfstate"` | List Terraform state versions |
| `gcloud compute instance-groups managed stop-instances n8n-mig --instances=$INSTANCE --region=$REGION` | Stop VM (save costs; VM kept in standby pool, docker images stay cached) |
| `gcloud compute instance-groups managed start-instances n8n-mig --instances=$INSTANCE --region=$REGION` | Start stopped VM (fast start) |
| `gcloud compute instance-groups managed resize n8n-mig --size=1 --region=$REGION` | Create VM when MIG has none (cold start, full image pull) |

### SSH "host key changed" warning

On COS, sshd uses the host keys in `/mnt/stateful_partition/etc/ssh/` (see
`sudo sshd -T | grep ^hostkey`). They live on the boot disk, so they survive
the nightly stop/start and change only when the VM is recreated (deploy with
a new template, auto-healing). A warning right after a recreate is expected.

The fingerprints that cloud-init prints to the serial console belong to the
keys it writes to `/etc/ssh/`, which sshd does not use: they never match and
cannot be used to check the warning (found 2026-11-27; the sshd restart from
PR #134 did not help and was reverted). To compare, scan the live key through
an IAP tunnel and read the key file sshd uses:

```bash
gcloud compute start-iap-tunnel $INSTANCE 22 --zone=$ZONE --local-host-port=localhost:22022 &
ssh-keyscan -p 22022 -t ed25519 localhost | ssh-keygen -lf -
kill %1   # stop the tunnel
gcloud compute ssh $INSTANCE --zone=$ZONE --tunnel-through-iap \
  --command="sudo ssh-keygen -lf /mnt/stateful_partition/etc/ssh/ssh_host_ed25519_key.pub"
```

### n8n log "Last session crashed" after the morning start

Expected after the nightly stop; no action needed. n8n creates the file
`crash.journal` at start and deletes it only at the end of a clean shutdown.
At the 20:00 stop the VM powers off before n8n finishes: Docker kills a
container 10 s after SIGTERM, and dockerd stops all containers at once, so
postgres can close before n8n. At the next start n8n finds the file, logs
"Last session crashed" and waits 10 s. Cost: the start is 10 s slower.

Postgres shuts down cleanly in the same stop (no crash recovery at the next
start): check for `database system was shut down at <time>` in the postgres
log. Investigate only if postgres logs `was interrupted` or
`automatic recovery in progress` instead (found 2026-11-27; a shutdown script
that stops n8n first was considered and rejected: it may lose the race with
dockerd, and it needs a VM recreate).

### Health Check URLs

```bash
# From inside the VM:
curl -sf http://localhost:8080/healthz && echo "Health server OK"
curl -sf http://localhost:5678/healthz && echo "n8n OK"

# External check:
curl -sf https://<your-n8n-host>/healthz && echo "External OK"
```

### Disk Status Summary

```bash
# All-in-one disk status check (run from local terminal):
gcloud compute disks describe google-n8n-data \
  --zone=us-central1-a --project=$PROJECT_ID \
  --format="table(name, sizeGb, status, users[].basename())"
```