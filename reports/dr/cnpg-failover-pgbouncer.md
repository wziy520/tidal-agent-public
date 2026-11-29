# CNPG-style failover drill (primary/replica + pgBouncer)

- Started: 2026-11-22T13:41:55Z
- Finished: 2026-11-22T13:42:31Z
- Postgres image: `postgres:16-alpine` ｜ pgBouncer image: `tidal/pgbouncer:1.22-alpine`
- Replication mode: **async** (sync_state before kill: `async`)

| Metric | Measured | Budget |
|---|---:|---:|
| RTO (SIGKILL -> write through pgBouncer) | 15.444260s | 1800s |
| Failover RTO (SIGKILL -> replica promoted) | 2.214716s | - |
| pgBouncer reconnect (SIGKILL -> reloaded to replica) | 15.444260s | - |
| RPO (lost committed transactions) | 0 txns | - |
| RPO (time window of lost txns) | 0s | 300s |
| Client-acknowledged transactions | 773 | - |
| Replicated transactions after promote | 773 | - |

Verification: after promotion, the pgBouncer config was rewritten and reloaded with
SIGHUP; a new client connection through the same endpoint wrote
`id=774` and read it back.  The pre-failover client connection was killed
with the primary (no transparent session migration), which is the documented
pgBouncer limitation.

Result: **PASS**

Reproduce:

```bash
scripts/dr/cnpg_drill.sh --async --writer-seconds 5
```
