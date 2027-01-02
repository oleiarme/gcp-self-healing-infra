"""Executable architecture, security, Free-Tier, and COS compose contracts.

Replaces prose-only invariants previously duplicated across design/spec/runbook
docs with fast deterministic checks against Terraform, scripts, and Python code.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[4]
TF = ROOT / "terraform"
SCRIPTS = ROOT / "scripts"
FUNCTIONS = TF / "functions"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _extract_hcl_block(text: str, header_regex: str) -> str:
    m = re.search(header_regex, text, re.M)
    assert m is not None, f"HCL block not found: {header_regex}"
    start = text.index("{", m.start())
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise AssertionError(f"Unclosed HCL block for {header_regex}")


def _parse_compose_services(yaml_text: str) -> dict[str, dict[str, str | list[str]]]:
    """Minimal stdlib parser for services/restart/container_name/logging/ports."""
    services: dict[str, dict[str, str | list[str]]] = {}
    in_services = False
    cur_svc: str | None = None
    in_ports = False
    for raw in yaml_text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_services = stripped == "services:"
            cur_svc = None
            in_ports = False
            continue
        if not in_services:
            continue
        if indent == 2 and stripped.endswith(":"):
            cur_svc = stripped[:-1]
            services[cur_svc] = {"ports": []}
            in_ports = False
            continue
        if cur_svc is None:
            continue
        if indent == 4 and stripped == "ports:":
            in_ports = True
            continue
        if indent <= 4:
            in_ports = False
        if in_ports and stripped.startswith("- "):
            val = stripped[2:].strip().strip('"\'')
            ports = services[cur_svc]["ports"]
            assert isinstance(ports, list)
            ports.append(val)
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip().strip('"\'')
            if k in {"restart", "container_name", "driver", "max-size", "max-file", "image"}:
                services[cur_svc][k] = v
    return services


# --- 1. SRE Agent IAM & Security Contracts ---


def test_sre_agent_sa_has_only_read_only_project_roles():
    tf = _read(TF / "sre_agent.tf")
    blocks = re.findall(
        r'resource\s+"google_project_iam_member"\s+"[^"]+"\s*\{([^}]*)\}',
        tf,
        re.S,
    )
    agent_roles: set[str] = set()
    invoker_roles: set[str] = set()
    for block in blocks:
        m = re.search(r'role\s*=\s*"([^"]+)"', block)
        assert m is not None
        if "google_service_account.sre_agent.email" in block:
            agent_roles.add(m.group(1))
        if "google_service_account.sre_agent_invoker.email" in block:
            invoker_roles.add(m.group(1))

    assert agent_roles == {
        "roles/logging.viewer",
        "roles/monitoring.viewer",
        "roles/datastore.user",
        "roles/compute.viewer",
    }, f"Unexpected sre-agent project IAM roles: {agent_roles}"
    assert invoker_roles == {"roles/eventarc.eventReceiver"}


def test_sre_agent_cloud_function_free_tier_and_security():
    tf = _read(TF / "sre_agent.tf")
    fn = _extract_hcl_block(tf, r'resource\s+"google_cloudfunctions2_function"\s+"sre_agent"')

    assert re.search(r'runtime\s*=\s*"python312"', fn)
    assert re.search(r'ingress_settings\s*=\s*"ALLOW_INTERNAL_ONLY"', fn)
    assert int(re.search(r"min_instance_count\s*=\s*(\d+)", fn).group(1)) == 0
    assert 1 <= int(re.search(r"max_instance_count\s*=\s*(\d+)", fn).group(1)) <= 5

    # Secrets must come from Secret Manager, never plaintext environment_variables.
    env_block = _extract_hcl_block(fn, r"environment_variables\s*=")
    assert "LLM_API_KEY" not in env_block
    assert "TG_BOT_TOKEN" not in env_block
    assert 'key        = "LLM_API_KEY"' in fn
    assert 'key        = "TG_BOT_TOKEN"' in fn

    topic = _extract_hcl_block(tf, r'resource\s+"google_pubsub_topic"\s+"sre_incidents"')
    assert re.search(r'message_retention_duration\s*=\s*"86400s"', topic)

    health_alert = _extract_hcl_block(
        tf, r'resource\s+"google_monitoring_alert_policy"\s+"sre_agent_health_degraded"'
    )
    assert "sre_agent_pubsub" not in health_alert


def test_sre_agent_health_alert_counts_every_failed_delivery():
    """The alert must see rejected deliveries, not only agent crashes.

    Why: it counted HTTP 5xx only, so it stayed silent in December 2026 while
    every delivery was rejected with HTTP 403 (missing roles/run.invoker).
    Cloud Run documents request_count as excluding unauthorized requests, so
    the signal must come from the sender (Pub/Sub), for any non-ack result.
    """
    tf = _read(TF / "sre_agent.tf")
    alert = _extract_hcl_block(
        tf, r'resource\s+"google_monitoring_alert_policy"\s+"sre_agent_health_degraded"'
    )
    m = re.search(r'^\s*filter\s*=\s*"(.*)"\s*$', alert, re.M)
    assert m is not None
    flt = m.group(1).replace('\\"', '"')
    assert 'metric.type="pubsub.googleapis.com/subscription/push_request_count"' in flt
    assert 'metric.labels.response_class!="ack"' in flt
    # Only the agent's own subscription: telegram_alert has one too.
    assert "google_cloudfunctions2_function.sre_agent.name" in flt


# --- 2. Free Tier, Stateful Disk & COS Image Pinning ---


def test_free_tier_mig_and_stateful_disk_invariants():
    main_tf = _read(TF / "main.tf")
    vars_tf = _read(TF / "variables.tf")
    sre_tf = _read(TF / "sre_agent.tf")
    startup = _read(SCRIPTS / "startup_cos.sh")

    mig = _extract_hcl_block(main_tf, r'resource\s+"google_compute_region_instance_group_manager"\s+"mig"')
    assert re.search(r"target_size\s*=\s*1\b", mig)
    assert re.search(r"max_surge_fixed\s*=\s*0\b", mig)
    assert re.search(r'replacement_method\s*=\s*"RECREATE"', mig)
    assert re.search(r'delete_rule\s*=\s*"NEVER"', mig)
    assert re.search(r'device_name\s*=\s*"n8n-data"', mig)
    assert "/dev/disk/by-id/google-n8n-data" in startup

    tpl = _extract_hcl_block(main_tf, r'resource\s+"google_compute_instance_template"\s+"tpl"')
    boot_gb = int(re.search(r"disk_size_gb\s*=\s*(\d+)", tpl).group(1))
    data_var = _extract_hcl_block(vars_tf, r'variable\s+"disk_size_gb"')
    data_gb = int(re.search(r"default\s*=\s*(\d+)", data_var).group(1))
    assert boot_gb + data_gb <= 30, f"Free Tier 30 GB exceeded: {boot_gb} + {data_gb}"

    assert re.search(r'google-logging-enabled\s*=\s*"true"', tpl)
    assert re.search(r'google-monitoring-enabled\s*=\s*"true"', tpl)

    cos_data = _extract_hcl_block(main_tf, r'data\s+"google_compute_image"\s+"cos"')
    assert "var.cos_image" in cos_data
    assert "cos-stable" not in cos_data

    for tf_text, res_header in [
        (main_tf, r'resource\s+"google_service_account"\s+"vm_sa"'),
        (main_tf, r'resource\s+"google_compute_disk"\s+"data"'),
        (main_tf, r'resource\s+"google_secret_manager_secret"\s+"db_password"'),
        (main_tf, r'resource\s+"google_secret_manager_secret"\s+"n8n_key"'),
        (main_tf, r'resource\s+"google_secret_manager_secret"\s+"cf_token"'),
        (sre_tf, r'resource\s+"google_secret_manager_secret"\s+"sre_llm_key"'),
    ]:
        blk = _extract_hcl_block(tf_text, res_header)
        assert re.search(r"prevent_destroy\s*=\s*true", blk), f"Missing prevent_destroy on {res_header}"


def test_pinned_container_images_have_sha256():
    vars_tf = _read(TF / "variables.tf")
    for var_name in ("n8n_image", "cloudflared_image", "postgres_image"):
        blk = _extract_hcl_block(vars_tf, rf'variable\s+"{var_name}"')
        assert re.search(r'@sha256:[0-9a-f]{64}"', blk), f"{var_name} not pinned by sha256 digest"


def test_image_tag_vars_match_pinned_refs():
    # deploy.yml mirrors <name>_image into Artifact Registry under
    # <name>_image_tag; a stale tag would label the wrong version there.
    vars_tf = _read(TF / "variables.tf")
    for name in ("n8n", "cloudflared", "postgres"):
        image = _extract_hcl_block(vars_tf, rf'variable\s+"{name}_image"')
        tag = _extract_hcl_block(vars_tf, rf'variable\s+"{name}_image_tag"')
        pinned = re.search(r'default\s*=\s*"[^"@]+:([^"@:]+)@sha256:', image)
        default = re.search(r'default\s*=\s*"([^"]+)"', tag)
        assert pinned and default and pinned.group(1) == default.group(1), name


# --- 3. COS Docker Compose, Startup Parity & Tunnel Routes ---


def test_cos_compose_and_startup_heredoc_invariants():
    compose_text = _read(SCRIPTS / "docker-compose.cos.yml")
    startup_text = _read(SCRIPTS / "startup_cos.sh")
    m = re.search(r"<<'COMPOSEFILE'[^\n]*\n(.*?)\n\s*COMPOSEFILE\s*$", startup_text, re.S | re.M)
    assert m is not None, "COMPOSEFILE heredoc missing in startup_cos.sh"
    heredoc_text = m.group(1).replace("$${", "${")

    for label, text in [("docker-compose.cos.yml", compose_text), ("startup_cos.sh", heredoc_text)]:
        svcs = _parse_compose_services(text)
        assert set(svcs) == {"postgres", "n8n", "cloudflared", "healthz-sidecar"}, f"{label}: {set(svcs)}"
        for name, cfg in svcs.items():
            assert cfg.get("container_name") == name, f"{label} {name} container_name={cfg.get('container_name')}"
            assert cfg.get("driver") == "json-file", f"{label} {name} driver={cfg.get('driver')}"
            assert cfg.get("max-size") == "10m", f"{label} {name} max-size={cfg.get('max-size')}"
            assert cfg.get("max-file") == "3", f"{label} {name} max-file={cfg.get('max-file')}"
        assert svcs["postgres"].get("restart") == "no", f"{label} postgres restart={svcs['postgres'].get('restart')}"
        assert svcs["cloudflared"].get("restart") == "on-failure", f"{label} cloudflared restart={svcs['cloudflared'].get('restart')}"


def _parse_tunnel_routes_stdlib(yaml_text: str) -> list[dict[str, str | int | None]]:
    routes: list[dict[str, str | int | None]] = []
    cur: dict[str, str | int | None] | None = None
    in_routes = False
    in_probe = False
    for raw in yaml_text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        s = line.strip()
        if indent == 0:
            in_routes = s == "routes:"
            continue
        if not in_routes:
            continue
        if indent == 2 and s.startswith("- "):
            cur = {}
            routes.append(cur)
            in_probe = False
            s = s[2:].strip()
        if cur is None:
            continue
        if indent == 4 and s == "probe:":
            in_probe = True
            continue
        if indent <= 4:
            in_probe = False
        if ":" in s:
            k, v = [p.strip() for p in s.split(":", 1)]
            v_clean = v.strip('"\'')
            key = f"probe_{k}" if in_probe else k
            if k == "order" and not in_probe:
                cur[key] = int(v_clean)
            elif v_clean == "null":
                cur[key] = None
            else:
                cur[key] = v_clean
    return routes


def test_tunnel_routes_static_parity():
    routes = _parse_tunnel_routes_stdlib(_read(ROOT / "cloudflare" / "tunnel-n8n-routes.yaml"))
    assert [r["order"] for r in routes] == list(range(1, len(routes) + 1))

    startup_text = _read(SCRIPTS / "startup_cos.sh")
    m = re.search(r"<<'COMPOSEFILE'[^\n]*\n(.*?)\n\s*COMPOSEFILE\s*$", startup_text, re.S | re.M)
    assert m is not None
    composes = {
        "docker-compose.cos.yml": _parse_compose_services(_read(SCRIPTS / "docker-compose.cos.yml")),
        "startup_cos.sh": _parse_compose_services(m.group(1).replace("$${", "${")),
    }

    for i, r in enumerate(routes):
        probe_path = str(r["probe_path"])
        path_pat = r.get("path")
        assert path_pat is None or re.search(str(path_pat), probe_path)
        for above in routes[:i]:
            if above["hostname"] == r["hostname"]:
                ap = above.get("path")
                assert ap is not None and not re.search(str(ap), probe_path), (
                    f"route {r['order']} shadowed by route {above['order']}"
                )
        url = urlparse(str(r["service"]))
        assert url.scheme in ("http", "https") and url.hostname and url.port
        for label, svcs in composes.items():
            assert url.hostname in svcs, f"{url.hostname} missing in {label}"
            ports = {int(str(p).split(":")[-1].split("/")[0]) for p in svcs[url.hostname]["ports"]}
            assert url.port in ports, f"{url.hostname}:{url.port} not exposed in {label}: {ports}"


# --- 4. Code Hygiene & Signal-Producer Contracts ---


def test_python_files_syntax_and_no_bare_except():
    py_files = list(FUNCTIONS.rglob("*.py")) + list(SCRIPTS.rglob("*.py"))
    py_files = [p for p in py_files if ".venv" not in p.parts and "__pycache__" not in p.parts]
    assert py_files
    for path in py_files:
        tree = ast.parse(_read(path), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                pytest.fail(f"Bare except: in {path.relative_to(ROOT)}:{node.lineno}")


def test_rules_signal_names_match_context_producers():
    """Guard against speculative log/probe signal names (e.g. cf_logs vs cloudflared_logs)."""
    context_src = _read(FUNCTIONS / "sre_agent" / "context.py")
    produced = set(re.findall(r'Signal\(\s*kind="([^"]+)"\s*,\s*source="([^"]+)"', context_src))
    produced_kinds = {k for k, _ in produced}
    produced_sources = {s for _, s in produced}
    assert produced_kinds == produced_sources

    rules_src = _read(FUNCTIONS / "sre_agent" / "rules.py")
    tree = ast.parse(rules_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_extract_log_texts":
            referenced = {
                elt.value
                for sub in ast.walk(node)
                if isinstance(sub, ast.Tuple)
                for elt in sub.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            assert referenced, "Expected tuple of log kinds in _extract_log_texts"
            assert referenced <= produced_kinds, f"Unknown log signal kinds in rules.py: {referenced - produced_kinds}"


def test_log_metric_container_names_exist_in_compose():
    """Every container filter in sre_agent.tf must match a compose service."""
    sre_tf = _read(TF / "sre_agent.tf")
    compose_svcs = set(_parse_compose_services(_read(SCRIPTS / "docker-compose.cos.yml")))

    direct_names = set(re.findall(r'jsonPayload\.container\.name\s*=\s*"([^"]+)"', sre_tf))
    assert direct_names
    assert direct_names <= compose_svcs, f"Unknown container names in sre_agent.tf: {direct_names - compose_svcs}"

    cos_names = set(re.findall(r'jsonPayload\."cos\.googleapis\.com/container_name"\s*=\s*"n8n-([^"]+)-1"', sre_tf))
    assert cos_names
    assert cos_names <= compose_svcs, f"Unknown COS container names in sre_agent.tf: {cos_names - compose_svcs}"


# --- 5. Deploy failure notification ---


def test_failed_deploy_notifies_telegram_as_last_step():
    """A failed apply can leave production half-changed, so a human must know.

    Why: the deploy of 2026-12-08 failed unnoticed and the agent rejected every
    alert for 4 days. Last step: an earlier position misses later failures.
    """
    deploy = _read(ROOT / ".github" / "workflows" / "deploy.yml").replace("\r\n", "\n")
    last_step = re.split(r"^      - ", deploy, flags=re.M)[-1]
    assert "uses: ./.github/actions/telegram-notify" in last_step
    condition = re.search(r"^\s*if:\s*(.+)$", last_step, re.M)
    assert condition is not None
    assert "failure()" in condition.group(1) and "cancelled()" in condition.group(1)
    assert re.search(r"^\s*action:\s*deploy$", last_step, re.M)


# --- 6. Backup dead-man's switch, deep uptime matcher & prompt paths ---


def test_backup_absent_alert_and_deep_uptime_matcher():
    mon_tf = _read(TF / "monitoring.tf")
    sre_tf = _read(TF / "sre_agent.tf")
    startup = _read(SCRIPTS / "startup_cos.sh")

    # backup_ok log metric must match what n8n-backup.sh actually writes.
    assert 'log_result INFO "n8n backup ok:' in startup
    metric = _extract_hcl_block(mon_tf, r'resource\s+"google_logging_metric"\s+"n8n_backup_ok"')
    assert 'textPayload:\\"n8n backup ok:\\"' in metric

    absent = _extract_hcl_block(mon_tf, r'resource\s+"google_monitoring_alert_policy"\s+"backup_absent"')
    assert "condition_prometheus_query_language" in absent
    assert "logging_googleapis_com:user_n8n_backup_ok" in absent
    assert 'duration                  = "14400s"' in absent

    deep_check = _extract_hcl_block(sre_tf, r'resource\s+"google_monitoring_uptime_check_config"\s+"n8n_deep"')
    assert "content_matchers" in deep_check
    assert '\\"checks\\"' in deep_check


def test_prompts_reference_cos_mount_path():
    prompts = _read(FUNCTIONS / "sre_agent" / "prompts.py")
    assert "/mnt/disks/n8n-data" in prompts
    assert "/mnt/data" not in prompts


def test_app_deploy_hardening_invariants():
    """In-place deploys must fail on AR mirror error, wait 420s, roll back .env, and notify on failure."""
    wf = _read(ROOT / ".github" / "workflows" / "app-deploy.yml").replace("\r\n", "\n")
    assert "continue-on-error: true" not in wf
    assert "for i in {1..84}; do" in wf
    assert "sleep 5" in wf
    assert "http://127.0.0.1:2000/ready" in wf
    assert 'cp -p "$ENV_BACKUP" "$ENV_FILE"' in wf
    assert "rollback" in wf

    last_step = re.split(r"^      - ", wf, flags=re.M)[-1]
    assert "uses: ./.github/actions/telegram-notify" in last_step
    condition = re.search(r"^\s*if:\s*(.+)$", last_step, re.M)
    assert condition is not None
    assert "failure()" in condition.group(1) and "cancelled()" in condition.group(1)
    assert re.search(r"^\s*action:\s*app-deploy$", last_step, re.M)

    action = _read(ROOT / ".github" / "actions" / "telegram-notify" / "action.yml")
    assert '"$ACTION" = "app-deploy"' in action


def test_telegram_health_alert_email_only_cf_lifecycle_and_ram_alert():
    tg_tf = _read(TF / "telegram.tf")
    sre_tf = _read(TF / "sre_agent.tf")
    mon_tf = _read(TF / "monitoring.tf")

    topic = _extract_hcl_block(tg_tf, r'resource\s+"google_pubsub_topic"\s+"alerts"')
    assert re.search(r'message_retention_duration\s*=\s*"86400s"', topic)

    tg_health = _extract_hcl_block(
        tg_tf, r'resource\s+"google_monitoring_alert_policy"\s+"telegram_alert_health_degraded"'
    )
    assert "google_monitoring_notification_channel.email.id" in tg_health
    assert "all_notification_channels" not in tg_health
    assert "status!=\\\"ok\\\"" in tg_health

    cf_bucket = _extract_hcl_block(sre_tf, r'resource\s+"google_storage_bucket"\s+"cloudflare_logs"')
    assert 'with_state                 = "ARCHIVED"' in cf_bucket
    assert "days_since_noncurrent_time = 30" in cf_bucket

    ram_alert = _extract_hcl_block(mon_tf, r'resource\s+"google_monitoring_alert_policy"\s+"vm_ram_high"')
    assert "custom.googleapis.com/vm/memory/ram_utilization" in ram_alert
    assert "threshold_value = 90" in ram_alert
    assert 'nightly_snooze = "fast"' in ram_alert




def _compose_heredoc() -> str:
    """The compose copy inside startup_cos.sh, as Terraform gets it."""
    m = re.search(
        r"<<'COMPOSEFILE'[^\n]*\n(.*?\n)COMPOSEFILE$", _read(SCRIPTS / "startup_cos.sh"), re.S | re.M
    )
    assert m is not None, "COMPOSEFILE heredoc missing in startup_cos.sh"
    return m.group(1)


# docker-compose.cos.yml has defaults, so it also works without an .env file.
COMPOSE_DEFAULTS = {
    "DB_NAME": "n8n",
    "DB_USER": "n8n",
    "DB_HOST": "postgres",
    "DB_PORT": "5432",
    "N8N_PUBLIC_HOST": "n8n.example.com",
}


def _compose_lines(text: str) -> list[str]:
    """Compose text without comments, blank lines and the intended differences:
    COMPOSE_DEFAULTS and quotes around a lone variable."""
    for name, default in COMPOSE_DEFAULTS.items():
        text = text.replace(f"${{{name}:-{default}}}", f"${{{name}}}")
    text = re.sub(r'"(\$\{\w+\})"', r"\1", text)
    lines = (re.sub(r"(^|\s)#.*", "", line).rstrip() for line in text.splitlines())
    return [line for line in lines if line]


def test_the_two_compose_copies_are_the_same():
    """Production runs the copy inside startup_cos.sh. A setting changed only in
    docker-compose.cos.yml would never reach the VM."""
    heredoc = _compose_heredoc()
    # Terraform fills in a single "${...}"; Compose variables need "$${...}".
    assert set(re.findall(r"(?<!\$)\$\{([^}]*)\}", heredoc)) == {"db_host", "db_port"}
    # First the Terraform values: a wrongly escaped "$${db_host}" must stay different.
    heredoc = re.sub(r"(?<!\$)\$\{(db_host|db_port)\}", lambda m: f"${{{m[1].upper()}}}", heredoc)
    heredoc = heredoc.replace("$${", "${")
    assert _compose_lines(heredoc) == _compose_lines(_read(SCRIPTS / "docker-compose.cos.yml"))


def _n8n_env() -> dict[str, str]:
    """The `environment:` map of the n8n service on the VM."""
    text = "\n".join(_compose_lines(_compose_heredoc())) + "\n"
    service = re.search(r"^  n8n:\n((?:    .*\n)+)", text, re.M)
    assert service is not None, "n8n service not found"
    env = re.search(r"^    environment:\n((?:      .*\n)+)", service.group(1), re.M)
    assert env is not None, "n8n environment not found"
    pairs = re.findall(r"^      (\w+): *(.+)$", env.group(1), re.M)
    assert len(pairs) == len(dict(pairs)), "a setting is listed twice"
    return {key: value.strip("\"'") for key, value in pairs}


def test_n8n_attachments_survive_a_vm_recreate():
    """The n8n container has no volume, and n8n 2 keeps attachments in files by
    default: a recreated VM loses them. In the database they are also in the
    backup. n8n 1 needs the second setting, or a rollback breaks attachments."""
    env = _n8n_env()
    assert env["N8N_DEFAULT_BINARY_DATA_MODE"] == "database"
    assert "database" in env["N8N_AVAILABLE_BINARY_DATA_MODES"].split(",")


def test_execution_history_is_kept_for_one_day():
    """Attachments are part of the execution data. The old name with _HISTORY is
    not an n8n setting: n8n ignored it and kept the data for 14 days."""
    env = _n8n_env()
    assert env["EXECUTIONS_DATA_MAX_AGE"] == "24"
    assert "EXECUTIONS_DATA_MAX_AGE_HISTORY" not in env


def test_backup_skips_the_databases_of_a_restore():
    """restore_n8n_db.sh works in n8n_* databases. In a dump they would double the
    size, and the dump could not be restored (reproduced 2026-12-30)."""
    startup = _read(SCRIPTS / "startup_cos.sh")
    assert 'pg_dumpall -U "${db_user}" --exclude-database="${db_name}_*"' in startup
    # The same lock: a rename during the dump could slip past the pattern.
    assert startup.index("exec 9>/run/n8n-db.lock") < startup.index("! flock -w") < startup.index("pg_dumpall -U")
    # A restore stops n8n while it holds the lock: an earlier lookup finds nothing.
    assert startup.index("! flock -w") < startup.index("N8N_CONTAINER=$(container n8n)")
    assert "/run/n8n-db.lock" in _read(SCRIPTS / "restore_n8n_db.sh")
    names = re.findall(r"^(?:LOADING|RESTORED|PREVIOUS)=(\w+)$", _read(SCRIPTS / "restore_n8n_db.sh"), re.M)
    assert len(names) == 3 and all(name.startswith("n8n_") for name in names)


def test_autohealing_waits_longer_than_an_n8n_restart():
    """n8n 2 takes about 4 minutes to start on the VM. With the old limit of 70 s
    the MIG recreated the VM while Docker was already restarting n8n."""
    hc = _extract_hcl_block(_read(TF / "main.tf"), r'resource\s+"google_compute_health_check"\s+"hc"')
    interval, failures = (
        int(re.search(rf"^\s*{key}\s*=\s*(\d+)", hc, re.M).group(1))
        for key in ("check_interval_sec", "unhealthy_threshold")
    )
    start_period = int(re.search(r"start_period: (\d+)s", _compose_heredoc()).group(1))
    # The first failure can come right after the stop.
    assert interval * (failures - 1) >= start_period


@pytest.mark.parametrize("path", ["heredoc", "file"])
def test_docker_healthchecks_are_cheap_and_do_not_delay_boot(path):
    """Each check is a docker exec (about 70 ms of CPU) on a 0.25 vCPU VM: at 5 s
    and 10 s they used about 7% of the CPU baseline. Docker runs the first check
    one interval after the start, so nothing may wait for "healthy"."""
    text = _compose_heredoc() if path == "heredoc" else _read(SCRIPTS / "docker-compose.cos.yml")
    assert not re.search(r"^\s+condition: service_healthy", text, re.M)
    intervals = re.findall(r"^\s+interval: (\d+)s$", text, re.M)
    assert len(intervals) == 2
    # start_interval needs Docker Engine 25; the COS image may have an older one.
    assert "start_interval:" not in text
    checks_per_day = sum(86400 / int(seconds) for seconds in intervals)
    assert checks_per_day <= 2200


def test_backup_export_has_its_own_small_heap():
    """The daily export is a second n8n process next to the running one. Without
    its own limit it inherits the 448 MB of the server. It crashes with 128 MB."""
    m = re.search(
        r"docker exec -u node -e NODE_OPTIONS=--max-old-space-size=(\d+) .*\\\n.*n8n export:workflow",
        _read(SCRIPTS / "startup_cos.sh"),
    )
    assert m is not None, "n8n export:workflow has no heap limit"
    assert 192 <= int(m.group(1)) <= 320


def test_n8n_runner_settings_fit_a_slow_small_vm():
    """n8n 2 gives its Code-node runner a 30 s login token by default. With a
    slow CPU the runner starts later, is refused and restarts in a loop, so
    Code nodes never run (reproduced 2026-12-30; likely the 2026-05-08 outage)."""
    env = _n8n_env()
    assert "N8N_RUNNERS_ENABLED" not in env, "n8n 2 ignores this switch"

    ttl = int(env["N8N_RUNNERS_GRANT_TOKEN_TTL"])
    assert ttl >= 600
    # A Code node must not give up while the runner can still log in.
    assert int(env["N8N_RUNNERS_TASK_REQUEST_TIMEOUT"]) >= ttl
    # The defaults (2 s, 30 s) kill a runner that is only slow from swapping.
    assert int(env["N8N_RUNNERS_TASK_ACCEPT_TIMEOUT"]) >= 10
    assert int(env["N8N_RUNNERS_HEARTBEAT_INTERVAL"]) >= 60
    # n8n 3 stops a Code node after 60 s by default (300 s in n8n 2).
    assert int(env["N8N_RUNNERS_TASK_TIMEOUT"]) >= 300
    # 966 MB of RAM for all containers: both heaps need a limit. n8n alone used
    # 323 MB of heap with a trivial workflow, so a low limit crashes it.
    assert env["N8N_RUNNERS_MAX_CONCURRENCY"] == "1"
    heap = re.fullmatch(r"--max-old-space-size=(\d+)", env["NODE_OPTIONS"])
    assert heap is not None, "n8n heap has no limit"
    assert 384 <= int(heap.group(1)) <= 512
    # 0 would mean "no limit" for Node.
    assert 128 <= int(env["N8N_RUNNERS_MAX_OLD_SPACE_SIZE"]) <= 256
