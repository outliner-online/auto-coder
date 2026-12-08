# Retained Release maintenance

Release no longer starts the former Issue-guidance maintenance worker. The old opt-in, an unexpired historical authorization, a verified staged interpreter, and a previous successful launch receipt do not authorize a new start. After upgrading, inspect an existing maintenance process and stop it with its current lifetime fences. Historical supervisor state keeps ordinary automation suspended.

## Inspect and stop

Use the private supervisor socket in the configured Release runtime under its owning account. Inspect the supervisor to find the current incarnation, deployment generation, process run ID, and selected runtime. To stop a live historical process, submit those exact values and a fresh operation ID.

```sh
python -m auto_coder.release_maintenance inspect --operation-id inspect-retained
python -m auto_coder.release_maintenance stop \
  --operation-id stop-retained --expected-incarnation "$supervisor_incarnation" \
  --expected-generation "$deployment_generation" --expected-process-run-id "$process_run_id" \
  --expected-runtime-id "$selected_runtime_id"
python -m auto_coder.release_maintenance get \
  --operation-id stop-retained --expected-incarnation "$supervisor_incarnation"
```

The supervisor verifies the process lifetime before signaling it. It accepts a maintenance closure only when the OS process has exited and the durable terminal receipt matches that generation. A missing receipt leaves the outcome unresolved. The predecessor's original operation journal and any UNKNOWN outcomes keep their recorded values.

The separate preparation command preserves the original journal bytes and records local observations for investigation. See [offline legacy Release recovery preparation](legacy-release-worker-recovery.md).
