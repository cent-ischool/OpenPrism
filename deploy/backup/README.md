# Backup and restore (#127)

## What is backed up

| | In the backup | Why |
|---|---|---|
| Postgres | yes, a full `pg_dump` every run | accounts, projects, text files, history, comments |
| Object store (the app's bucket) | yes, every object; each content is stored once | images, PDFs, versions, templates |
| Redis | no | work in progress only: queued jobs, and live edits of the last second or so |
| **Settings and keys** | **no** | GitHub repository secrets are their source. Keep `CREDENTIAL_ENCRYPTION_KEY` in a password manager as well: **without it the stored Zotero and AI keys in a backup cannot be read**. The Sealed Secrets key: `deploy/argocd/README.md` |

A backup is `manage.py backup`, run by the CronJob `backup` in the `api` image. It copies the objects the store does not
have yet, dumps the database, then copies what arrived meanwhile, so every file the dump names is in the backup. It writes
`runs/<name>/manifest.json` last: a run without one is unfinished and is never offered for a restore. Then it removes runs
older than `keepDays` (never the newest three) and the objects no remaining run needs.

## Switching it on

Backups are **off** until there is a place to put them. It has to be an S3-compatible bucket **on another host** than
the hosted Postgres and MinIO (the job refuses the app's own bucket, but cannot know that two addresses are one machine).
Make it private, encrypted at rest and, if the provider offers it, versioned: it holds every document and password hash.

1. Create the bucket and a key pair that can list, read, write and delete in that bucket only.
2. Add the repository secrets `BACKUP_S3_ACCESS_KEY_ID` and `BACKUP_S3_SECRET_ACCESS_KEY`, run the **Seal secrets** workflow
   and merge its pull request (Secret `openprism-backup`; only the backup job reads it).
   **Without these two secrets** the workflow uses the hosted MinIO's login (`MINIO_ROOT_*`) and creates the bucket
   `openprism-backup` there. That is a proof of concept: the backup is then on the same server as the data, with a login that
   can delete both. Setting both secrets and `backup.s3` moves it.
3. In `deploy/argocd/apps/openprism.yaml`, under `valuesObject`, and merge:

   ```yaml
   backup:
     enabled: true
     s3: {endpoint: "https://s3.example.edu", bucket: openprism-backup, region: us-east-1}
   ```
4. Make the first one now: `kubectl -n openprism create job --from=cronjob/backup backup-first`, then
   `kubectl -n openprism logs -f job/backup-first`. It ends with `Backup 2026…Z: database … bytes, … files`.

`pg_dump` in the image is version 17: it reads any server up to 17 and refuses a newer one (the run then fails and says so).

## Knowing that it works

- `worker-ai` checks every hour. If the last run failed, or the last good one is older than `backup.maxAgeHours` (30), every
  superadmin gets a mail, at most one a day. A CronJob that never starts is caught too. This needs working mail
  (`manage.py send_test_email`); the mail was seen to arrive from production on 2026-12-28.
- Admin > **Backup runs** lists every run with sizes and errors.
- A failed run keeps its pod: `kubectl -n openprism logs -l app.kubernetes.io/name=backup --prefix`.

**Rehearse a restore after switching backups on and then every few months.** A backup nobody has restored is a hope.

## Rehearse a restore

On a machine with `kubectl` access to the cluster, `python3` and `openssl`, from a checkout of this repository:

```bash
deploy/backup/rehearse.sh            # the newest backup; or a name from Admin > Backup runs
```

It takes about a minute with today's data and asks for nothing. It

1. creates the namespace `openprism-rehearsal` with an empty Postgres, S3 store (Garage) and Redis of its own, so no
   administrator login for the hosted services is needed and nothing is created on them;
2. runs `restore-job.yaml`, the same job a real restore uses, with the image production runs. It checks the dump's checksum,
   loads it in one transaction, and compares every file reference and every stored key;
3. migrates the result to the running release, then opens every project through the API and downloads every file and PDF
   (`rehearse.py`; it prints counts, never names or contents);
4. prints the row counts next to production's. They differ by what happened since the backup;
5. deletes the namespace, also after a failure (`KEEP=1` keeps it: it then holds production's data, so delete it yourself).

The last line is `The rehearsal succeeded.` Production is only read. Its pull secret, the backup store's login and
`CREDENTIAL_ENCRYPTION_KEY` are copied into the namespace and go with it. The rehearsal never uses production's
`openprism-core` as a whole: its `REDIS_URL` is production's, and anything started with it would take production's jobs.
Add a line to *Rehearsals* below.

## Restore production

Everything after the backup is lost, so first be sure the data cannot be saved another way.

1. **Stop the app and keep it stopped.** Argo CD undoes manual changes, so turn off automatic sync first:
   `argocd app set openprism --sync-policy none` (and `root`, which would turn it on again), then
   `kubectl -n openprism scale deploy --all --replicas=0` and
   `kubectl -n openprism patch cronjob backup -p '{"spec":{"suspend":true}}'`.
2. **Keep the damaged data.** As Postgres root: `ALTER DATABASE openprism RENAME TO openprism_damaged;` then
   `CREATE DATABASE openprism OWNER openprism; REVOKE ALL ON DATABASE openprism FROM PUBLIC;`. If the bucket is damaged or
   holds files newer than the backup, create a new one (e.g. `openprism-2`) and set `s3.bucket` to it in
   `deploy/argocd/apps/openprism.yaml`; the restore refuses a bucket with other files in it. If the server itself is gone,
   run the bootstrap against the new one instead (delete `openprism-app-creds` first).
3. **Restore** with the job in namespace `openprism`, database and user `openprism`, and that bucket. The namespace has the
   Secrets the job reads. Fill in the backup store as in `deploy/argocd/apps/openprism.yaml`:

   ```bash
   api=$(kubectl -n openprism get deploy api -o jsonpath='{.spec.template.spec.containers[0].image}')
   sed -e "s|__API_IMAGE__|$api|" -e "s|__BACKUP__|latest|" \
       -e "s|__DB_HOST__|storage.cent-su.org|" -e "s|__DB_USER__|openprism|" -e "s|__DB_NAME__|openprism|g" \
       -e "s|__S3_ENDPOINT__|http://storage.cent-su.org:9000|" -e "s|__S3_BUCKET__|openprism-2|" \
       -e "s|__BACKUP_ENDPOINT__|http://storage.cent-su.org:9000|" -e "s|__BACKUP_BUCKET__|openprism-backup|" \
       -e "s|__BACKUP_REGION__|us-east-1|" -e "s|__BACKUP_PREFIX__||" \
       deploy/backup/restore-job.yaml | kubectl -n openprism apply -f -
   kubectl -n openprism logs -f job/openprism-restore
   ```
4. **Empty the app's Redis database** (index 3 only: `redis-cli -n 3 FLUSHDB`). It holds jobs and live-edit logs that
   belong to the lost state.
5. **Start:** turn automatic sync on again and sync. The migrate job brings an older backup up to the running release.
   Check `/api/status`, sign in, open a project and compile it. Unsuspend the backup job.

## Trying it in the devcontainer

```bash
deploy/garage-init.sh                                     # also makes the buckets openprism-backup and openprism-scratch
docker compose exec api python manage.py backup
docker compose exec postgres createdb -U openprism restored
docker compose exec -e S3_BUCKET=openprism-scratch -e DATABASE_URL=postgres://openprism:openprism@postgres:5432/restored \
  api python manage.py restore_backup latest --into restored
```

`backups/tests.py` does the same with every table compared, plus damaged dumps, missing files, a wrong key and pruning.

## Rehearsals

| Date | Where | Backup | Result |
|---|---|---|---|
| 2026-12-26 | devcontainer, copy of the dev stack's data | 456,603 bytes of dump, 245 files (109 MB) | complete; projects, users, files and versions counted the same; no missing file or unreadable key |
| 2026-12-27 | cent cluster, `rehearse.sh` | `20261227T073003Z` (the first scheduled one): 6,534,696 bytes of dump, 118 files (18 MB) | complete, restored in about 9 s; 5 projects opened, 69 files and 15 PDFs downloaded; all row counts equal to production's |
