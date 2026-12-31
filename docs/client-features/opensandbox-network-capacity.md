# OpenSandbox development network capacity

From this checkout on the nonroot Auto-Coder controller, run the
standalone standard-library client. Isolated execution avoids package
startup, configuration, and log files.

```sh
python -I -S -B src/auto_coder/opensandbox_capacity.py
```

The command prints one JSON line. Python callers can use
`auto_coder.opensandbox_capacity.additional_assignments()` directly.

| Observation | CLI output | Exit | Python |
| --- | --- | --- | --- |
| One more network assignment fits | `{"status":"known","additional_assignments":1}` | 0 | `1` |
| All slots consumed | `{"status":"known","additional_assignments":0}` | 0 | `0` |
| Evidence unavailable | `{"status":"unknown","additional_assignments":null}` | 1 | `None` |

Test explicitly for `None`. The count can change immediately after the read.
It grants no reservation, dispatch, retry or cleanup authority. It says
nothing about CPU, memory, ports, the allocator's liveness, broker readiness
or a particular job. The separate four-field job status interface is unchanged.
No dashboard event, admission gate or processing path consumes this observation.

## What counts

Each row of `allocations` in `allocations.sqlite` spends one /29,
regardless of lifecycle stage. The initial IPv4 block is the top-level
`pool` in the same directory's `plan.json`. The nested resource pool
serves a different purpose. A /28 has two slots. One reserved and one
live assignment leave zero even on an idle host. A row at stage `deleted`
still uses its slot. Never delete history to make space.

Even before the first append, allocations must have consecutive row IDs
from one, the expected /29s in order and matching labels in the ordered
`allocating` transitions. A lost allocation makes capacity unknown.
The original #3523 ledger supports these checks without a paired module.
When installed, the reviewed #3554 allocator's standard-library
`network_capacity(db, initial)` runs on every read, including pinning.
It becomes mandatory once `network_blocks` exists. It also validates append
history, plan references and checksums in the reader's transaction.
The reader checks the ordered, disjoint private blocks, remaining count
and next /29 against that snapshot. A missing required module, invalid
history or inconsistent projection makes pinning fail and reads return unknown.
There is no single-block fallback for an extended ledger.

For example, appending a /28 and a /29 to an exhausted block makes three
additional assignments available. The new blocks remain part of the same
fixed pool. A normal append leaves the pin valid. Across 10/8, 172.16/12
and 192.168/16 the maximum is 2,236,416 assignments. Only the count is
exposed. The controller cannot select a block or request an extension.

The reader checks the allocator's private IPv4 range, a single current
ledger plan identity and a contiguous prefix of distinct /29s. Both pin
and serve check for sidecars and inspect the SQLite header before connecting.
This rejects checkpointed WAL databases before SQLite can create sidecars.
The reader opens the existing local database with `mode=ro`, query-only and a single
read transaction. It refuses sidecars, recovery, non-DELETE journaling,
busy or malformed stores, changed files and binding mismatches. It never
starts the allocator, touches a lifecycle key or opens a Docker connection.
An idle ledger need not have a recent modification time.

Each connection carries a fixed version and a fresh 32-byte challenge.
Only the same challenge and one unsigned count return in a single packet.
The client rejects mismatched, oversized, impossible and late replies.
A missing endpoint, denied access or no valid response within three seconds
means unknown. There is no cached fallback. The normal client checks the
root-owned socket and listener UID. A trusted local supervisor that already
connected to this endpoint may instead pass that connected Unix
`SOCK_SEQPACKET` on stdin and invoke the same command with `--connected`.
This consumes the descriptor. In this mode the supervisor owns peer
verification. Never take that descriptor from a job.

## Select and install one pool

This example uses an x86-64 or arm64 Linux development host with systemd,
Landlock ABI 1 or later enabled, Python 3.12 and the paired allocator
already enrolled. Use the trusted host deployment, never a job checkout.
The following setup belongs to the host administrator, once per enrolled
pool generation. No per-assignment setup or new persistent process is needed.

1. Identify the current directory from the verified allocator launch and
   its successful enrollment. The example uses `/var/lib/ac-allocator`.
   Verify that its plan, ordered plan history and active ledger belong
   together on this boot. For a trial using `/var/lib/ac-allocator-g2`,
   substitute that exact path after checking the active launch.
   Use canonical root-owned paths with protected ancestors, a 0700 pool
   and 0600 single-link regular files. For another installation change
   the exact pool path in both `ExecStart` and `BindReadOnlyPaths`, the
   key mask in `InaccessiblePaths` and the pin command together. Never
   discover a pool by searching for the newest files or using client input.
2. Provision a dedicated `ac-capacity-reader` system group for the controller.
   From the reviewed source tree use the following host setup. The example
   assumes this group and the controller account `auto-coder` already exist.

   ```sh
   install -d -o root -g root -m 0755 /opt/auto-coder-capacity
   install -o root -g root -m 0644 scripts/opensandbox_capacity/host.py /opt/auto-coder-capacity/
   ```

   For #3554, install the following **before pinning or the first
   extension**. Run these commands from the exact reviewed allocator
   release used by the monitored host. Its `scripts/opensandbox_allocator.py`
   is supplied separately from this reader. Omit this step for #3523.

   ```sh
   install -o root -g root -m 0644 scripts/opensandbox_allocator.py /opt/auto-coder-capacity/opensandbox_allocator.py
   cmp scripts/opensandbox_allocator.py /opt/auto-coder-capacity/opensandbox_allocator.py
   ```

   Keep this copy byte-identical to the deployed allocator on upgrades.
   The deployment establishes that match. The isolated host process loads
   only this regular, single-link sibling of `host.py` by its resolved
   script location. Keep the files and directory tree root-owned and
   protected against group or other writes. No caller, environment variable
   or pool file selects code. Return to the reader source tree for the units
   and pin.

   ```sh
   install -o root -g root -m 0644 scripts/opensandbox_capacity/auto-coder-capacity.socket \
     scripts/opensandbox_capacity/auto-coder-capacity@.service /etc/systemd/system/
   install -d -o root -g root -m 0700 /run/auto-coder-capacity
   /usr/bin/python3 -I -S -B /opt/auto-coder-capacity/host.py pin \
     /var/lib/ac-allocator /run/auto-coder-capacity/pin
   usermod -aG ac-capacity-reader auto-coder
   systemctl daemon-reload
   systemctl start auto-coder-capacity.socket
   ```

   Check each command succeeds. The private, create-only runtime pin binds
   the selected path, ledger device and inode, plan bytes, ordered
   `plan_history` identities and current ledger identity. The allocator
   verifies the key-dependent identities at enrollment. Pinning records
   that pairing without independently authenticating it. The reader cannot detect an in-place
   rollback to another consistent snapshot of that same generation. Keep
   the pool and pin under trusted host control.
3. Restart the controller with its new group membership or set
   `SupplementaryGroups=ac-capacity-reader` in its systemd unit. Keep
   `/run/auto-coder-capacity.sock` visible at that exact path. If the
   controller has a separate mount namespace, expose only that socket
   with a read-only bind at the same path and map its numeric reader
   GID and host UID 0 correctly. Refresh a file bind after socket
   recreation. Do not add groups or mounts to the trial worker or jobs.
   For the sealed development trial, copy just the reviewed
   `src/auto_coder/opensandbox_capacity.py` to the external controller
   as `/opt/auto-coder-capacity/client.py` and run
   `python -I -S -B /opt/auto-coder-capacity/client.py`. This leaves the
   pinned worker and broker intact. Keep the pool, pin, Docker socket,
   host credentials and privileged capabilities inaccessible to both
   controller and jobs. Jobs must also have no access to the reader socket.
4. Run the command as the controller. Confirm a known answer agrees with
   host evidence and a user outside the reader group gets unknown. The
   socket activates one isolated read-only process per connection. The
   host service keeps the pool directory mounted read-only to see live
   sidecar names and database replacement. A file bind could hide both.

The trusted host launcher applies Landlock before reading pool data,
loading the paired module or handling requests. It allows file reads of
the plan and ledger in the pool, the runtime pin during service, the
installed allocator source when present and interpreter libraries. It
denies reading the pool's lifecycle key and all job copies, including
new jobs. File metadata remains visible for stability checks. Pin creation
allows writes in the separate private runtime directory. Keep the pool
outside that directory and interpreter library trees. If confinement
fails, pinning fails and the controller receives unknown. The root-owned
launcher and interpreter startup remain trusted, as does host enrollment.

Stop the socket before changing the selected pool, restoring a database,
or rotating the host plan. Retire the old runtime pin (including any pin
from a reader that did not bind plan history) and repeat selection
against the verified new enrollment. A reboot clears the runtime pin and
the paired allocator's identity includes the boot. Start the socket again
only after fresh host enrollment and pinning. To disable the projection,
stop the socket and withdraw the controller's access. Leave allocator
state and the job-status service alone.
