---
type: is
id: is-01m9vcpkzt75w2905xw695zh7d
title: Handle multi-VM Spot preemption recovery for claimed_items.py via confirmed-terminal-host clearing or per-item create-only claim files
kind: task
status: open
priority: 2
version: 3
labels: []
dependencies: []
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
created_at: 2026-12-14T23:02:45.487Z
updated_at: 2026-12-28T15:47:55.153Z
---
Follow-up from PR #138 Review A (A4). PR #138 intentionally shifted claimed_items.py to fail-closed dead-local-only reclaim (removing CLAIM_LOCK_STALE_S=60.0) so mkdir_lock remains a strict mutex without unfenced timed eviction. If a Spot worker VM is preempted mid-claim_item on Filestore, surviving VMs see a remote host and time out after CLAIM_LOCK_TIMEOUT_S=90s. Follow-up options: (1) clear .claim.lock in worker_dispatch.py when its recorded host matches a GCP-Batch-confirmed terminal worker, or (2) replace .claim.lock with per-item create-only (O_CREAT|O_EXCL) claim files.

## Notes

Update 2026-12-28: Provenance moved from abandoned PR #138 / mkdir_lock to merged PR #147 (2c90186), where claimed_items.py uses xflock fail-closed dead-local-only reclamation on .claim.lock (timeout 90s). With xflock>=0.2.0 in PR #151 (ad23a27), Option (1) can use public xflock.inspect_xflock(lock_path) (reading info.owner.host and info.token) + xflock.release_xflock(lock_path, token=info.token) cleanly with no owner-*.json parsing.
