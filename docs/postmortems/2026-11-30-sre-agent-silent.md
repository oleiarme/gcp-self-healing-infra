# Post-Mortem: SRE agent never diagnosed an alert; /healthz/deep never reached the sidecar

## Metadata

| Field | Value |
|---|---|
| Incident ID | 2026-11-30-sre-agent-silent |
| Severity | P3 (monitoring and auto-diagnosis broken; n8n itself served normally, no data impact) |
| Status | FINAL |
| Author | @oleiarme (drafted with Claude Code) |
| Incident commander | @oleiarme |
| Started (UTC) | 2026-10-31T11:08:41Z (first `sre-agent` request, HTTP 500) |
| Detected (UTC) | 2026-11-29T22:30Z (log review: every `sre-agent` request is 500) |
| Mitigated (UTC) | 2026-11-29T23:32:55Z (first HTTP 200 from `sre-agent`) |
| Resolved (UTC) | 2026-11-30T11:01:01Z (real alert parsed end to end: `invocation` → `closed_skipped`, HTTP 200) |
| MTTD | ~29 days |
| MTTM | ~01:03 from detection |
| MTTR | ~12:31 from detection |
| SLO budget consumed | none (n8n availability not affected) |

## 1. Summary

The SRE agent (Cloud Function Gen2 `sre-agent`, triggered by Pub/Sub topic `sre-incidents`) was supposed to diagnose Cloud Monitoring alerts and send a diagnosis to Telegram. From its first deploy on 2026-10-31 it never processed one message: every delivery failed with HTTP 500, ~13 000 failures in 30 days. Pub/Sub redelivered each message for its 24 h retention, which hid the problem as background noise. Fixing the first fault exposed three more, each hidden behind the previous one: alerts were not recognized, then crashed on a timestamp type. In parallel, the deep healthcheck `/healthz/deep` returned 404 from n8n for the whole observed period because the Cloudflare tunnel had no route to the sidecar, so the "n8n unreachable from internet" alert fired every morning. n8n itself worked normally throughout.

## 2. Impact

- **User-facing impact:** none on n8n. Operators got no diagnosis for any alert for 30 days.
- **Error budget:** not consumed.
- **Data impact:** no data impact.
- **Cost impact:** Cloud Run invocations for ~13 000 failed calls; no LLM spend (the LLM was never reached, and its model `gemini-1.5-flash-002` had been retired by Google on 2025-09-24 anyway).

## 3. Timeline (UTC)

- `2026-10-31 10:58` — `sre-agent` deployed (revision 00005). `11:08:41` first request: 500. From then 350–420 failed requests per day.
- `2026-11-26 – 29` — 1659 / 368 / 609 / 364 failed requests per day.
- `2026-11-29 22:30` — log review: `TypeError: sre_agent() takes 1 positional argument but 2 were given` on every request. Detected.
- `23:13:36` — #138 merged (`@functions_framework.cloud_event`). Its approved deploy is cancelled at `23:20:34` by the merge of #139 (`cancel-in-progress: true`), before `terraform plan`.
- `23:27:47` — #139 deploy updates the function (revision 00006); unused `sre-incidents-dlq` topic removed. `23:32:55` first HTTP 200. Mitigated.
- `23:36` — #140 (`cancel-in-progress: false`), `23:45` #141 (docs) deployed, 0 changes.
- `2026-11-30 00:02` — #142 merged: structured JSON logs (before, every `logger.info` was dropped). `00:05:50` test message logs `event=bad_payload`.
- `09:05:01` — alert "n8n unreachable from internet (deep healthcheck)" opens. `09:05:08` agent logs `bad_payload`: `policy_name` holds the display name, not a registry key.
- `09:09` — `/healthz/deep` from outside: `404 Cannot GET /healthz/deep` (n8n). Uptime check pass rate 0 % for every hour since at least 2026-11-27 10:09.
- `10:22:59` — #143 merged (`user_labels.sre_kind` on 5 policies, agent reads `policy_user_labels.sre_kind`). Deployed `10:25:46` (revision 00008).
- `~10:30` — Cloudflare route `^/healthz/deep$` → `http://healthz-sidecar:8080` added to tunnel `n8n`, but at order 2, below the catch-all `http://n8n:5678`: still 404.
- `~10:35` — route moved to order 1. `10:36:47` `/healthz/deep` → `200 {"status": "healthy"}`.
- `10:37:15` — alert closes. `10:37:16` agent crashes on the close notification: `AttributeError: 'int' object has no attribute 'replace'` (`started_at` is Unix epoch seconds). HTTP 500, redelivery.
- `10:46:45` — #144 deployed: `gemini-2.5-flash-lite`, $0.10/day, 1 LLM diagnosis per day.
- `10:55:34` — #145 merged (epoch timestamps, `"<project> <instance>"` resource name). Deployed `11:00:12` (revision 00010).
- `11:01:01` — redelivered close notification: `invocation` (`kind=external_unreachable`) → `closed_skipped`, HTTP 200. Resolved.

## 4. Root cause

Five independent faults; each of 1–4 was hidden behind the one before it.

1. **Wrong function signature.** `main.py` had no `@functions_framework.cloud_event`, so the runtime called the legacy form `sre_agent(data, context)` → `TypeError`, HTTP 500 on every delivery (#138).
2. **No logs.** No logging configuration: Python kept only WARNING+, so `logger.info(...)` and all `extra={...}` fields were dropped. A 200 response left no trace of what the agent decided (#142).
3. **Alert kind looked up by display name.** `parse_alert` used `incident.policy_name` as the `KIND_HANDLERS` key; Cloud Monitoring puts the policy *display name* there ("VM CPU > 85% for 3m"). Every real alert → `bad_payload` (#143).
4. **Payload types assumed, not checked.** `started_at` / `ended_at` are Unix epoch seconds (numbers), `resource_name` is `"<project> <instance>"`. The parser expected an ISO string and a resource path → crash (#145).
5. **Cloudflare route missing.** The tunnel `n8n` had one route, everything → `http://n8n:5678`. `/healthz/deep` never reached `healthz-sidecar:8080`. Routes live in the Cloudflare dashboard, not in this repo, so nothing in code review could see it.

**Common cause of 1–4:** every test called `sre_agent(mock_event)` directly with hand-written payloads in the shape the code expected. No test went through `functions-framework` or used the payload shape documented by Google, so the tests confirmed the code's assumptions instead of the real contract.

## 5. What went well

- Once the 500s were noticed, each fault was found from one log line or one probe.
- Red/green tests for every fix: each new test fails on the old code.
- Structured logs (#142) found fault 3 within minutes of the first real alert.
- Pub/Sub redelivery meant the first real close notification was processed once the parser was fixed — a free end-to-end test.

## 6. What went wrong

- 30 days of 100 % failure, unnoticed. The "SRE agent health degraded" alert counts log entries with `jsonPayload.event="diagnosis_failed"` (`terraform/sre_agent.tf`, metric `sre_agent/diagnosis_failed_total`), but no code in `sre_agent/` ever writes that event. The meta-alert could never fire.
- Tests mocked the boundary they should have tested (runtime call, payload format).
- `deploy.yml` with `cancel-in-progress: true` cancelled an approved deploy one minute in.
- The Cloudflare route order was not obvious: the new route was added at the bottom, below the catch-all.

## 7. Where we got lucky

- The LLM was never reached: its model was retired, and the budget was $2/day. A working agent with a broken model would have failed quietly in a different place.
- The deploy cancelled by #139 was still in the sidecar build step, before `terraform plan` / `apply` and before the start/stop-VM guard steps.

## 8. Action items

| # | Description | Owner | Severity | Issue | Due |
|---|---|---|---|---|---|
| 1 | CloudEvent decorator + framework-level test | @oleiarme | P1 | #138 (done) | 2026-11-29 |
| 2 | Structured JSON logs to stdout | @oleiarme | P2 | #142 (done) | 2026-11-30 |
| 3 | `sre_kind` policy labels; test that terraform labels == `KIND_HANDLERS` keys | @oleiarme | P1 | #143 (done) | 2026-11-30 |
| 4 | Parse documented payload types; fixture in the documented shape | @oleiarme | P1 | #145 (done) | 2026-11-30 |
| 5 | Cloudflare route `^/healthz/deep$` → `http://healthz-sidecar:8080` at order 1 | @oleiarme | P2 | — (done, Cloudflare dashboard) | 2026-11-30 |
| 6 | Never cancel a running deploy | @oleiarme | P2 | #140 (done) | 2026-11-29 |
| 7 | Live LLM model, $0.10/day, 1 LLM diagnosis per day | @oleiarme | P3 | #144 (done) | 2026-11-30 |
| 8 | Make the meta-alert work: alert on `sre-agent` HTTP 5xx rate (Cloud Run request metrics); `diagnosis_failed` is never logged by the code, so the current metric is always 0 | @oleiarme | P2 | #147, #189 (done) | 2026-12-12 |
| 9 | Confirm `sre-agent-llm-key` holds a real Gemini key (first LLM diagnosis must not say `[llm down: ...]`) | @oleiarme | P3 | — (done, first successful `llm_call` in the agent log) | 2026-12-12 |
| 10 | Put Cloudflare tunnel routes under version control (Terraform `cloudflare` provider or at least an exported list in this repo) | @oleiarme | P3 | #148 (done) | 2026-11-30 |
| 11 | Decide what to do with the policy "SRE agent health degraded": it notifies the agent itself and is dropped as `bad_payload` | @oleiarme | P3 | #147 (done: notifies humans only) | 2026-11-30 |

## 9. Lessons

- Test at the boundary you do not control: call the function the way the runtime calls it, with the payload the provider documents.
- A component that has never been seen to succeed is not "working": check for one real success after the first deploy.
- Fixing one silent failure often uncovers the next one. Keep checking after each fix until the real path succeeds end to end.
- Infrastructure configured outside the repo (Cloudflare routes) fails outside code review; write it down where reviewers can see it.

## Appendix

- **Related PRs:** #138, #139, #140, #142, #143, #144, #145.
- **Runbook:** §10 SRE Agent — Common Causes (rows added with this post-mortem).
- **Queries used:**
  ```
  gcloud logging read 'resource.labels.service_name="sre-agent" AND logName:"requests"' --format="value(timestamp.date('%Y-%m-%d'),httpRequest.status)" | sort | uniq -c
  gcloud logging read 'resource.labels.service_name="sre-agent" AND jsonPayload.event:*'
  curl -s -o /dev/null -w "%{http_code}" https://<host>/healthz/deep
  curl -H "Authorization: Bearer $(gcloud auth print-access-token)" "https://monitoring.googleapis.com/v3/projects/<project>/alerts?orderBy=open_time%20desc"
  ```
