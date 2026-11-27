# VPS Lease

[Русская версия](README.ru.md)

VPS Lease is a multi-project service for renting individual or grouped Spot and
on-demand VMs on Google Compute Engine. The HTTP API and CLI let clients compare
costs, order a VPS, check its status, and confirm that its resources were
released. The dashboard shows lease purpose, history, estimated cost, and
measured internet traffic.

## How it works

Each client has its own bearer token, approved catalog, image templates,
quotas, and lease history. Spotbridge 2.0 uses the same API to obtain VMs for
MVPN exits. A local simulator runs the full lifecycle using synthetic resources.

```mermaid
flowchart LR
    Clients["Projects, CLI and Spotbridge 2.0"] --> API["HTTP API v1"]
    API --> Ledger[("SQLite lease ledger")]
    Ledger <--> Worker["Lease worker"]
    Worker --> Simulator["Local simulator"]
    Worker --> GCE["Google Compute Engine"]
    Billing["Cloud Billing Catalog"] --> Rates["Tariff snapshot"]
    Rates --> API
    Rates --> Dashboard["Read-only dashboard"]
    Ledger --> Dashboard
    Tests[("Test ledgers")] --> Dashboard
    Ledger --> Collector["Traffic collector"]
    Monitoring["Cloud Monitoring"] --> Collector
    Collector --> Dashboard
```

1. Choose a region, zone, image, machine type, and network from the catalog.
   A plan estimates CPU, RAM, disk, addresses, and the requested outbound
   traffic. The `lowest_cost` strategy ranks comparable complete estimates.
2. Submit a `PUT` with a stable UUID and an optional comment describing the
   lease. The API checks policy and records the request in SQLite. Retrying
   the same body with the same UUID is safe after a lost response.
3. The worker records operation IDs before calling the provider and reconciles
   the outcome. `resource_ready` confirms the VM and requested public
   addresses. The client can then configure the guest. Spot preemption
   appears as `preempted`.
4. A `DELETE` or lease expiry starts cleanup. `deleted` with
   `cleanup_pending=false` confirms release of the tracked resources. The
   request and operations remain in the lease history.

## Run the simulator

Use Python 3.10 or later and install the dependencies in
[`requirements.txt`](requirements.txt). Start the service from the repository
root.

```bash
export LEASE_LAB_TOKEN="$(openssl rand -hex 32)"
export LEASE_SPOTBRIDGE_TOKEN="$(openssl rand -hex 32)"
export VPS_LEASE_TOKEN="$LEASE_LAB_TOKEN"
python3 -m vpslease.server --config examples/simulator.json --state state --port 8710 &
server_pid=$!
```

The service listens on `127.0.0.1:8710`. The CLI reads `VPS_LEASE_TOKEN`
and optionally `VPS_LEASE_URL`. Keep the SQLite ledger and simulator inventory
in the private `state/` directory across restarts.

```bash
lease() { python3 -m vpslease.cli "$@"; }
lease images --purpose test
lease catalog --country DE --architecture x86_64 --template-id ubuntu-ci-v1
lease plan examples/plan.json
id=$(python3 -c 'import uuid; print(uuid.uuid4())')
lease create "$id" examples/lease.json
lease wait "$id"
lease show "$id"
lease list --limit 10
lease release "$id"
lease wait "$id" --until deleted
kill "$server_pid"
```

For a group, use `lease create --group "$id" examples/group.json` and add
`--group` to the subsequent status and release commands. Generate fresh UUIDs
for the group and each member. Keep them for retries of the same request.

## Use the HTTP API

Pass the project token in the `Authorization: Bearer <token>` header. Use
`Content-Type: application/json` for request bodies. Configure a protected
connection for clients running on another host.

| Action | Endpoint |
| --- | --- |
| List approved operating systems and image templates | `GET /v1/lease-images` |
| Filter available configurations | `GET /v1/lease-catalog` |
| Compare estimated costs | `POST /v1/lease-plans` |
| Order, inspect, or release a VM | `PUT`, `GET`, or `DELETE /v1/leases/<uuid>` |
| Order, inspect, or release a group | `PUT`, `GET`, or `DELETE /v1/lease-groups/<uuid>` |
| List active and historical records | `GET /v1/leases` or `GET /v1/lease-groups` |

The catalog filters by location, CPU and memory, architecture, approved
image, purchase model, IP family, and network tier. Spot and on-demand
(`standard`) are purchase models. Standard Tier and Premium Tier are
separate network settings and are subject to project policy.

A plan estimates the requested duration and outbound GiB **per node**. Use
the selected `candidates[].request` to order. Plans expire after 10 minutes.
Every new request must pass the project's quota and hourly resource budget.
An optional `comment` of up to 500 characters records why the VPS was rented.

Use `expires_at` in RFC 3339 to set a deadline, or configure
`default_ttl_seconds` for a project. Groups can keep successful members
(`partial`) or release the whole group if any member fails
(`all_or_cleanup`). Poll after a `202` response until the target state is
confirmed. A transient provider error can leave cleanup pending.

See the [API schemas](vpslease/contract-v1.json) and
[example requests](examples/).

## Google Compute Engine

The [sample GCE configuration](examples/gce-stand.json) starts with paid
operations disabled. The operator sets the project ID and number, approved
subnets, images, exact `verified_options`, quotas, and tariff mappings.
Running the real API requires both `allow_paid=true` in the configuration
and `--allow-paid` on startup. The requesting project must also be allowed
to allocate paid resources. Keep the GCE ledger in a separate state directory.

Use `python3 -m vpslease.preflight --config stand.json --owner lab --request request.json`
to confirm project, subnet, machine, image, boot disk fit, and price from a
saved snapshot. It uses Google API reads and accepts configurations with paid
operations disabled. Capacity is determined at allocation time. Use
`python3 -m vpslease.dry_run` to validate the operation shapes offline.

The Google adapter uses `LEASE_GOOGLE_TOKEN_FILE` to read a refreshed,
short-lived OAuth credential. The operator maps Billing Catalog SKUs to
the components of each approved option. The pricing snapshot applies to
plans, orders, and the dashboard without restarting the API. Missing or
stale mandatory prices block new orders. Existing leases can still be
inspected and released.

The worker stores the project, zone, resource names, provider IDs, and
operation UUIDs for reconciliation. After an ambiguous response it verifies
the operation and resource ownership before proceeding. The VM's ephemeral
addresses are released with its network interface. The boot disk is
confirmed separately.

## Dashboard and traffic

The read-only dashboard shows active leases, groups, test ledgers, and
completed operations. It includes the request comment, selected image,
archive size when known, and the estimate saved at order time. The sample
systemd unit reads the working ledger and any test ledgers listed via
`--test-ledger`.

The main dashboard shows leases with outstanding work or cleanup. History
lists leases by their confirmed release month. A group enters history when
its last member is released. The monthly report shows activity, traffic,
and estimates for the selected billing month. Resource estimates use
recorded operation times and the hourly rate saved when the lease was
placed. The tariffs view shows the current approved catalog.

For GCE, the collector records measured inbound and outbound internet
bytes using Cloud Monitoring. Incoming bytes, including archive and update
downloads, are shown as statistics. Standard Tier outbound estimates apply
monthly billing tiers when the configured Google Billing pool covers the
account's relevant traffic. When coverage is incomplete, the dashboard can
show an estimate for the measured outbound volume at the upper tariff
rate before any free allowance. Missing measurements or prices stay
unknown. See the [Russian operations guide](README.ru.md#google-adapter-и-цены)
for configuration and deployment details.

## Checks

```bash
python3 -m unittest discover -q
python3 -m vpslease.dry_run
```

The repository includes simulated lifecycle tests for retries, expiry,
partial groups, preemption, and verified cleanup. The optional shared
contract and Spotbridge integration checks require the corresponding
local repositories. See [integration checks in Russian](README.ru.md#проверки)
and the [development log](STATUS.md).

## License and contact

Copyright © 2026 Kolobov Aleksei. VPS Lease is distributed under the MIT
License. [LICENSE](LICENSE)

[Telegram @kilax9276](https://t.me/kilax9276) · [kilax123@gmail.com](mailto:kilax123@gmail.com)

Keep runtime environment files, cloud credentials, private SSH keys, and
SQLite state outside the Git repository. The example configurations use
placeholders and synthetic data.
