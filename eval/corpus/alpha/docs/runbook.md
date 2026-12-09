# Operations runbook

What the on-call engineer of the shop does when something breaks. Every
command runs on the bastion, `bastion.example.com`, as the `ops` user.

## Recovery

The shop keeps one database, and it is the part that takes longest to bring
back. Stop the API and the worker before touching it, so nothing writes to a
database that is about to be replaced.

### Before you start

Open an incident in the tracker and say in the channel that a restore is
under way. Check that the replica is not lagging behind: a restore taken from
a lagging replica loses the last minutes of orders.

### Bringing the data back

The nightly snapshot of the payments database lands in the bucket
`backups-alpha` at 03:00. Restore the newest one with:

```bash
ops-restore --snapshot latest --target db.internal.example.com
```

Restoring takes about twenty minutes for a full day of orders. Replay the
write-ahead log from the snapshot time onwards, then compare the row count of
the `charges` table with the count in the last report.

### Afterwards

Start the worker first and the API after it, then watch the error rate for a
quarter of an hour. Close the incident with the time the shop was down.

## Credentials

- Rotate the JWT signing key every ninety days; sessions signed with the old
  key stay valid until they expire, so no user is logged out.
- The mail relay password lives in the vault under `shop/mail`.
- Database users are created by the migration job, never by hand.
- A leaked key is rotated at once and the incident is opened afterwards.

## Observability

Dashboards live on `grafana.example.com`, one folder per service.

### Logs

Every service writes JSON lines to standard output. The collector ships them
to the log store, where they are kept for fourteen days. Search by the
`request_id` field to follow one request across the API and the worker.

### Alerts

An alert pages the on-call engineer only when a customer can notice it:

- checkout errors above one percent for five minutes;
- the payment provider answering slower than two seconds;
- the nightly report missing at 06:00;
- disk usage of the database host above eighty percent.

Every other alert goes to the channel and waits for working hours.

### Exporters

The database host runs the postgres exporter, which listens on port 9187 and
is scraped every thirty seconds. The API exposes its own metrics on the
`/metrics` path of the internal listener.

The worker exposes nothing on its own: it pushes a heartbeat to the
pushgateway at the end of every job, and the alert on the nightly report
reads that heartbeat. A job that dies before the end pushes nothing, which is
what makes the alert fire.

### Dashboards

The overview dashboard shows orders per minute, checkout latency and the
error rate. The database dashboard shows connections, replication lag and
the size of the largest tables. Both are provisioned from the repository, so
a panel added by hand is lost on the next deploy.

### Retention

Metrics are kept for thirty days at full resolution and for a year at one
point per hour. A longer history is in the monthly report, not in the
metrics store.

## Deploys

A deploy is a merge to the main branch. The pipeline builds the images, runs
the migrations with the job named `migrate`, and rolls the API out one
instance at a time. A failed health check stops the rollout and leaves the
old instances serving.

### Rolling back

Revert the merge and let the pipeline run again. A migration is never rolled
back: write a new one that undoes it.

### Freezes

No deploy goes out on Friday afternoons, during the sale weeks, or while an
incident is open.

## Contacts

| Who              | For                        |
| ---------------- | -------------------------- |
| Payments team    | refunds, provider outages  |
| Platform team    | the cluster, the database  |
| Security officer | leaked keys, access issues |
