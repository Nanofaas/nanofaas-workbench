# Changelog

## 0.4.1

- Config copies move from `/tmp/wb-<instance>` to
  `${XDG_STATE_HOME:-$HOME/.local/state}/nanofaas-workbench/<instance>` (mode 0700):
  a reboot no longer leaves restarted containers on empty directories, and no other
  user can replace them. Undeploy also removes a 0.4.0 copy left in `/tmp`.
- `config.journal` refuses a missing journal directory or machine ID file instead
  of letting Docker create them; the pod-form refusal has its own message.
- loadgen: `config.script` must be a plain bundled file name, and a reused
  created-but-unstarted container has its exit checked like a new one. A pod that
  never starts fails with a message naming `output_dir` and `node_name`.
- cAdvisor takes `config.docker_root`, as the log collector does.
- Releases refuse a version whose GitHub release or supervisor image already exists.

## 0.4.0

- Add `config.journal` to the container-form log collector: it mounts the host's
  `/var/log/journal` and `/etc/machine-id` read-only, so receipts a producer wrote
  to the journal survive its removal and a collector outage. Supply a Fluent Bit
  systemd input; provision persistent journald storage and its limits first. The
  role never changes Docker or journald settings.

## 0.3.0

- Add metrics-only and final collector collection. Final collection stops owned
  writers and retrieves buffers even when the metrics endpoint fails.
- Verify archive SHA-256 at both ends and emit a fresh collection receipt.
- Collect container diagnostics through shared Ansible tasks without deleting sources.

## 0.2.0

- Collect artifacts now use `<collect_dir>/<inventory_hostname>/<instance>/...`.
  Update readers together with the collection; historical archives stay in place.
- Prometheus and supervisor pods use pod networking and reachable ClusterIP
  Services. Their default bind is `0.0.0.0`; explicit loopback binds are refused.
  Prometheus pod admin API stays disabled; container snapshots remain supported.
- Loadgen pods require `config.node_name` and pre-existing input/output directories
  on that node. Deploy waits for Running or successful completion, and rejects
  Failed or Pending timeout; an active Job counter alone no longer passes.
- Malformed non-string supervisor target kinds return HTTP 400 without changing
  targets or breaking the status endpoint.

## 0.1.1

- cAdvisor runs with `--allow_dynamic_housekeeping=false`, so `housekeeping_interval` holds for idle containers too.
- Docs: `community.docker` needs `requests` on the target, not the Docker SDK.

## 0.1.0

- Collection skeleton and the host vars format.
- Pod form: the Helm chart in `chart/` and the pod branch of every role.
- Components as roles in container form: node-exporter, cadvisor, loki, log-collector, prometheus, loadgen, supervisor.
- Supervisor service and image (`ghcr.io/nanofaas/workbench-supervisor`).
- Playbooks `deploy`, `collect`, `undeploy`.
- Release workflow: tag `v*` pushes the supervisor image and a GitHub Release with the collection tarball.
