# Metrics, logs and alerts (#126)

## Decision

The api serves metrics in the **Prometheus text format**, and logs go to stdout as JSON. Prometheus is what Kubernetes
clusters commonly run, its format is read by the others too (Grafana Agent, Datadog, OpenTelemetry), and serving it needs
nothing in the cluster: until something scrapes it, it costs nothing. **The cent cluster runs no monitoring** (looked at on
2026-12-26 and 27: no Prometheus, no operator CRDs), so the chart can bring its own: `monitoring.stack`, one pod in the
app's namespace with a Prometheus and an Alertmanager that sends mail. Whoever switches it on records here what scrapes
OpenPrism and where alerts go:

| Date | Scraped by | Alerts go to |
|---|---|---|
| – | nothing yet | nobody yet |

Rejected: a separate exporter (one more thing to deploy for numbers the api already has), metrics ports on the workers
(Celery's processes would each need one; they add to counters in Redis instead), kube-prometheus-stack for the cluster (CRDs,
cluster roles and a dozen workloads for one app; Argo CD may not create cluster-wide objects for OpenPrism, on purpose), and
alerts mailed by the api itself (it cannot report that it is down).

## Switching it on

- **No Prometheus in the cluster** (the cent cluster): `monitoring.stack`.
  1. Add the repository secret `ALERT_EMAIL_TO` (one address, or several separated by commas), run the **Seal secrets**
     workflow and merge its pull request (Secret `openprism-alerts`; the repository is public, so the address is not in the
     values). Without the Secret the pod does not start, so this comes first.
  2. In `deploy/argocd/apps/openprism.yaml`, under `valuesObject`: `monitoring: {stack: {enabled: true}}`, and merge.
  3. See a mail arrive, then fill in the table above:

     ```bash
     kubectl -n openprism exec deploy/monitoring -c alertmanager -- amtool --alertmanager.url=http://127.0.0.1:9093 \
       alert add OpenPrismTest severity=warning --annotation=summary="Only a test"
     ```
     It comes within a minute, and a second one says it is resolved about five minutes later.
     If none comes, read `kubectl -n openprism logs deploy/monitoring -c alertmanager`. *certificate signed by unknown
     authority* means the image is older than the relay's CA: use a newer `monitoring.stack.alertmanagerImage`.

  Prometheus and Alertmanager listen inside the pod only: `kubectl -n openprism port-forward deploy/monitoring 9090 9093`.
  An alert that stays is mailed again every 12 hours. History (15 days) goes when the pod is replaced.
  **It cannot tell you that it is down itself**, or the node or the mail relay. For that, have something outside the
  cluster request `https://openprism.cent-su.org/api/status` (200 when all is well, 503 when not).
- **Prometheus Operator** (kube-prometheus-stack): in `deploy/argocd/apps/openprism.yaml`, under `valuesObject`:

  ```yaml
  monitoring: {serviceMonitor: true, rules: true, dashboard: true, labels: {release: kube-prometheus-stack}}
  ```
  `labels` must match what the operator selects (`kubectl get prometheus -A -o yaml | grep -A3 Selector`). Check the CRDs exist
  first (`kubectl get crd servicemonitors.monitoring.coreos.com`): without them the Argo CD sync fails.
- **A Prometheus without the operator:** the api pods carry the usual `prometheus.io/scrape` annotations. Add
  `deploy/helm/openprism/files/alerts.yaml` to its `rule_files` and import `files/dashboard.json` in Grafana.
- **Neither:** the backup mail (`deploy/backup/README.md`) and `GET /api/status`, for an outside uptime check, work without it.

`/metrics` answers on port 8000 of the api pods only. The web server does not proxy it, so it is not public. It names no
user, project or address.

## What there is

| Metric | |
|---|---|
| `openprism_http_requests_total{method,route,status}`, `openprism_http_request_duration_seconds{route}` | per api pod: `sum()`. Time until the response begins, so streamed downloads do not distort it |
| `openprism_websockets_open` | per api pod: `sum()` |
| `openprism_queue_messages{queue}`, `openprism_job_oldest_queued_seconds{type}` | waiting work |
| `openprism_jobs{type,status}`, `openprism_jobs_finished_last_hour{type,outcome}` | `failed` includes documents that do not compile |
| `openprism_job_crashes_total{type}` | our fault only: exceptions, lost workers, jobs never started |
| `openprism_tasks_total{task,state}`, `openprism_task_duration_seconds{task}` | compile durations: `task="jobs.tasks.compile_project"` |
| `openprism_service_up{service}` | the same as `/api/status`; `postgres`, `redis`, `s3` are what `/readyz` checks |
| `openprism_backup_last_success_timestamp_seconds`, `openprism_backup_max_age_seconds` | |
| `openprism_metrics_part_ok{part}`, `openprism_build_info{version}` | |

Except for the first two rows every api pod reports the same numbers: use `max()`, never `sum()`.

## When an alert fires

| Alert | First look |
|---|---|
| `OpenPrismDown` | `kubectl -n openprism get pods`; or the scrape itself broke |
| `OpenPrismServiceDown` | `/api/status`. postgres, redis, s3: the hosted service. `worker-…`: that Deployment's pods and logs |
| `OpenPrismJobsCrashing` | the workers' logs at level ERROR (`… job <id> crashed`, with the traceback) |
| `OpenPrismJobsFailing` | Admin > Jobs, the error column. AI types: usually the provider or its key |
| `OpenPrismQueueStuck` | is the queue's worker up, and busy? More replicas: `workers.<name>.replicas` |
| `OpenPrismErrors`, `OpenPrismSlow` | the dashboard's slowest routes; `"status": 5` lines in the api log |
| `OpenPrismBackupOverdue` | `deploy/backup/README.md` |
| `OpenPrismMetricsIncomplete` | the api log, logger `common.metrics` |

Rules are tested: `promtool test rules deploy/monitoring/alerts.test.yaml` (CI does).

## Logs

One JSON object per line (`LOG_FORMAT=json`, set by the chart; `text` in development): `time`, `level`, `logger`, `message`,
`request_id`, in workers `task_id`, `exception`, and for requests `method`, `path`, `status`, `duration_ms`. Celery's start-up
banner is the exception. Probes and scrapes are not logged.

Every response carries `X-Request-ID`, and the tasks a request starts log the same id:

```bash
kubectl -n openprism logs -l app.kubernetes.io/part-of=openprism --prefix --tail=-1 --since=1h | grep <id>
```

Query strings are not logged, and every line, tracebacks included, has tokens, keys and passwords replaced by `***`. **Pod logs
from before v0.2.1 do hold `?token=` values** (uvicorn's own access log wrote whole URLs). Those tokens opened one project
for at most an hour, so old ones are worthless.
