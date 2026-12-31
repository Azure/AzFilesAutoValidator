# Onboarding Azure Files Authenticator (`azfilesauth`) — change plan and effort

**Goal.** Validate the [Azure/AzFilesAuthenticator](https://github.com/Azure/AzFilesAuthenticator)
package (`azfilesauth`) with the same pipeline that validates AzNFS today: find
marketplace images, check that the package is published on PMC prod, install and
test it on a real VM, and record a per-distro verdict.

**Estimate.** About **24–34 engineer-days** (5–7 weeks for one engineer who knows
this repo), or **6–8 calendar weeks** once approvals and other-team answers are
included. See [Effort summary](#effort-summary).

**Early value.** Workstreams 1–4 (about 2.5 weeks) give daily azfilesauth publish
coverage per distro and architecture, with no VMs. Phase 3 testing follows.

> This plan replaces the AzNFS-specific table in
> [EXTENDING-TO-AZFILESAUTH-AOD.md](EXTENDING-TO-AZFILESAUTH-AOD.md), which is out
> of date: the support matrix moved from `orchestrator.py` to
> `scripts/aznfs_support.py`, and Phase 1 now uses it too.

---

## Implementation status (2026-12-31)

The code for WS1–WS8 is in place on branch `feat/onboard-azfilesauth`;
azfilesauth runs in **Phase 2 (report-only)**. Phase 3 for azfilesauth is
written but **switched off** (`phase3_enabled: false`) until WS0 approvals and
the per-distro bring-up (WS6.5, WS9) are done.

| Workstream | Status |
|---|---|
| WS0 Decisions and approvals | **Open** — needs the role-assignment right and the team's answers (section 9) |
| WS1 Config + PMC client | Done (`scripts/products.yaml`, `products.py`, `pmc_packages.py`) |
| WS2 Phase 2 gates | Done (RHEL major pocket, missing-arch check, per-minor jobs) |
| WS3 Per-package verdicts | Done, with one change from the plan (below) |
| WS4 Support rules, Phase 1 | Done (`min_minor`, `min_sp`, per-support-signature representatives) |
| WS5 Phase 3 runner | Done (runbook per package, `PHASE3_PRODUCTS`, `[Setup: infra]` retries) |
| WS6 LISA suite | Written and discovered by `lisa list`; **not yet run on a VM** |
| WS7 Operations | Code done (janitor tags, workflow `products` inputs, subjects); the permission itself is WS0 |
| WS8 Documentation | Done |
| WS9 End-to-end hardening | **Open** (needs WS0 + WS6 bring-up) |

**Change from the plan (WS3):** AzNFS verdicts **stay in the `images`
columns**; only other packages use `image_validation`. That removes the
migration/backfill and its rollback risk entirely: an existing database only
gains an empty table. `db_manager`'s functions take `product=` and return the
same column names either way.

**Live check (2026-12-31):** a Phase 2 run against `packages.microsoft.com`
emitted jobs for Ubuntu 22.04 (x86_64/arm64), Ubuntu 24.04, RHEL 9, RHEL 9.6,
RHEL 10.1, SLES 15 SP6 (x86_64/arm64) and Azure Linux 3 (x86_64/arm64), all on
`1.0-14` and every URL returning 200; Ubuntu 20.04, RHEL 9.5, RHEL 10.0, SLES 15
SP5 and Azure Linux 4 were correctly left out. `1.0-13` and `1.0-14` shipped for
both SLES architectures, so the `1.0-12` aarch64 gap in section 4 is now only
history.

---

## Contents

1. [Facts about azfilesauth](#1-facts-about-azfilesauth)
2. [What does not change](#2-what-does-not-change)
3. [Workstreams](#3-workstreams)
   - [WS0 Decisions and approvals](#ws0--decisions-and-approvals)
   - [WS1 Per-package config and PMC client](#ws1--per-package-config-and-pmc-client)
   - [WS2 Phase 2 gates](#ws2--phase-2-gates)
   - [WS3 Per-package verdicts in the database](#ws3--per-package-verdicts-in-the-database)
   - [WS4 Support rules, Phase 1, and turning on azfilesauth in Phase 2](#ws4--support-rules-phase-1-and-turning-on-azfilesauth-in-phase-2)
   - [WS5 Phase 3 runner](#ws5--phase-3-runner)
   - [WS6 The azfilesauth LISA test suite](#ws6--the-azfilesauth-lisa-test-suite)
   - [WS7 Operations: permissions, cleanup, e-mail, workflows](#ws7--operations-permissions-cleanup-e-mail-workflows)
   - [WS8 Documentation](#ws8--documentation)
   - [WS9 End-to-end hardening](#ws9--end-to-end-hardening)
4. [Expected first-run results](#4-expected-first-run-results)
5. [Test plan](#5-test-plan)
6. [Effort summary](#effort-summary)
7. [Milestones](#7-milestones)
8. [Risks](#8-risks)
9. [Open questions for the AzFilesAuthenticator team](#9-open-questions-for-the-azfilesauthenticator-team)

---

## 1. Facts about azfilesauth

Checked on 2026-11-03 against live `packages.microsoft.com` and the
AzFilesAuthenticator repo (`deploy/EV2_PMC/.../start.sh`, `rpm.spec`, `README.md`).

### Where it is published

| Distro | PMC prod folder | Builds on prod | Notes |
|---|---|---|---|
| Ubuntu 22.04 | `ubuntu/22.04/prod/pool/main/a/azfilesauth/` | `1.0-1` … `1.0-12`, amd64 + arm64 | |
| Ubuntu 24.04 | `ubuntu/24.04/prod/pool/main/a/azfilesauth/` | `1.0-7` … `1.0-12`, amd64 + arm64 | |
| RHEL 9 | `rhel/9/prod/Packages/a/` **and** `rhel/9.0/prod/Packages/a/` | `1.0-8` … `1.0-12`, x86_64 + aarch64 | `rhel/9.6`, `rhel/9.4` → 404 |
| RHEL 10 | `rhel/10/prod/Packages/a/` | `1.0-9` … `1.0-12`, x86_64 + aarch64 | `rhel/10.0`, `rhel/10.1` → 404 |
| SLES 15 | `sles/15/prod/Packages/a/` | `1.0-8` … `1.0-12` | **`1.0-12` has no aarch64 build** |
| Azure Linux 3 | `azurelinux/3.0/prod/ms-oss/{x86_64,aarch64}/Packages/a/` | `1.0-7` … `1.0-12` | only the `ms-oss` sub-repo |
| Ubuntu 20.04 / 26.04, Debian 13, Rocky, SLES 16, Azure Linux 4 | — | not published | 20.04 publishing is commented out in `start.sh` |

### How it differs from AzNFS

| Topic | AzNFS | azfilesauth | Effect on this repo |
|---|---|---|---|
| Version format | `0.3.458` | `1.0-12`: version is always `1.0`, only the release number moves | Version parsing and comparison must keep the `-N` part |
| File names on PMC | `aznfs_<v>_<arch>.deb`, `aznfs-<v>-1.<arch>.rpm` | `azfilesauth_1.0-12_amd64.deb`, `azfilesauth-1.0-12.el9.x86_64.rpm`, `…azl3.aarch64.rpm`, `…1.0-12.x86_64.rpm` (SLES) | PMC drops the Ubuntu codename, so the arch can still be parsed |
| RHEL folder | exact release (`rhel/9.0`); `rhel/8.1` must never fall back to `rhel/8` | major folder (`rhel/9`, `rhel/10`); customers on 9.6+ use `rhel/${VERSION_ID%%.*}` | Gate 1 needs a per-package "use the major folder" option |
| Support rule | exact list of releases | minimum versions: RHEL 9.6+ / 10.1+, SLES 15 SP6+ | Rules need "minimum minor" and "minimum service pack" |
| Support source | `AZNFS-mount/packages.csv` | none; `start.sh` is the only list | The `packages.csv` branch must be optional |
| What it does | NFS mount helper and a watchdog daemon | Gets Kerberos tickets for SMB using a managed identity; refresh daemon `azfilesrefresh` | A completely different test suite |
| Installed files | `mount.aznfs`, `aznfswatchdog` | `azfilesauthmanager`, `azfilesrefresh`, `libazfilesauth.*`, Python module, `/etc/azfilesauth/config.yaml` (0600), `azfilesrefresh.service` | Footprint checks differ |
| Post-install | — | pip-installs `azure-identity` / `azure-core` / `PyYAML` if missing (needs internet) | Test VMs need outbound internet; failures here are real findings |

---

## 2. What does not change

These parts already handle any package and need no change:

- Marketplace discovery and the publisher list. The authenticator's distros come
  from Canonical, RedHat, SUSE and MicrosoftCBLMariner, all scanned already.
- Picking a marketplace image ([`is_preferred_image`](../scripts/aznfs_support.py)).
- Building the PMC repo URL from the distro label ([`distro_map.yaml`](../src/phase2/distro_map.yaml)).
- Reading PMC folder listings, retries, and treating outages as "unknown", not "missing".
- Choosing the newest build by publish time.
- The Azure Linux sub-repo × architecture layout.
- Phase 3 VM provisioning, junit parsing, `[Tier N: step]` failure tags, infra-error retries.
- The e-mail sender, the database cache in the workflows, and the shared `marketplace-db` concurrency group.

---

## 3. Workstreams

Each workstream lists: **files**, **today**, **change**, **done when**, **effort**.
Effort is engineer-days for someone who knows the repo; ranges cover expected
unknowns.

### WS0 — Decisions and approvals

**Effort: 0.5–1 day of work (plus waiting time, start on day 1).**

| # | Item | Owner | Why it blocks |
|---|---|---|---|
| 0.1 | Confirm the support list (section 9) | AzFilesAuthenticator team | WS4 rules |
| 0.2 | Request the role-assignment permission for the runner's identity (WS7.1) | Subscription owner / security | WS6 cannot run without it |
| 0.3 | Confirm SMB OAuth works in the test region (`centralindia` today) | Azure Files team | WS6 storage setup |
| 0.4 | Check arm64 vCPU quota in the test region | Subscription owner | Half of the azfilesauth jobs are arm64 |
| 0.5 | Agree who reviews the test suite and who gets the e-mails | Both teams | WS6, WS7 |

---

### WS1 — Per-package config and PMC client

**Effort: 2–3 days.** Do this first, with **only `aznfs`** in the config; every
existing test must still pass.

#### 1.1 New config file and loader

- **Files:** new `scripts/products.yaml`, new `scripts/products.py`.
- **Today:** AzNFS details are constants spread over about 15 files.
- **Change:** one entry per package. The loader must not import `config.py`,
  because `config.py` requires `AZURE_SUBSCRIPTION_ID` at import time (the same
  reason [`run.py`](../src/phase2/run.py) reads env vars directly).

```yaml
products:
  aznfs:
    display_name: AzNFS
    pmc_package: aznfs
    version_series: "0.3"
    version_scheme: dotted              # "0.3.458"; the rpm "-1" release is ignored, as today
    nested_subrepos: [base, ms-oss, extended, cloud-native, ms-non-oss]
    rhel_pocket: exact                  # rhel/8.1 never falls back to rhel/8
    support_matrix_url: https://raw.githubusercontent.com/Azure/AZNFS-mount/main/packages.csv
    runbook: phase3/runbooks/aznfs_validation.yml
    phase3_enabled: true
    resource_tag: aznfs-phase3
    support:
      Ubuntu: [18.04, 20.04, 22.04, 24.04, 26.04]
      RHEL: [7.0, 7.3, 8.0, 9.0, 10.0]
      Rocky: [8.0, 9.0]
      SUSE: [15, 16]
      Debian: [13]
      Azure Linux: [3.0, 4.0]
  azfilesauth:                          # added in WS4, not in WS1
    display_name: Azure Files Authenticator
    pmc_package: azfilesauth
    version_series: "1.0"
    version_scheme: version_release     # "1.0-12"
    nested_subrepos: [ms-oss]
    rhel_pocket: major                  # RHEL 9.6 -> rhel/9
    support_matrix_url: null
    runbook: phase3/runbooks/azfilesauth_validation.yml
    phase3_enabled: false               # report-only until WS6 is done
    resource_tag: azfilesauth-phase3
    support:
      Ubuntu: [22.04, 24.04]
      RHEL: {"9": {min_minor: 6}, "10": {min_minor: 1}}
      SUSE: {"15": {min_sp: 6}}
      Azure Linux: [3.0]
```

`products.py` provides `get(name)`, `enabled()`, `phase3_enabled()` and a small
`Product` dataclass.

#### 1.2 PMC client — [`src/phase2/pmc_packages.py`](../src/phase2/pmc_packages.py)

| Today | Change | Why |
|---|---|---|
| `aznfs_dir_url()` returns `pool/main/a/aznfs/` or `Packages/a/` | `package_dir_url(product, …)`: `pool/main/{p[0]}/{p}/` and `Packages/{p[0]}/` | Different package name |
| `aznfs_dir_urls()` searches all 5 Azure Linux sub-repos | use `product.nested_subrepos` | azfilesauth is only in `ms-oss`: 2 requests instead of 10 |
| `_read_index` keeps names that `startswith("aznfs")` | regex `^{re.escape(pkg)}[_-]\d` | `Packages/a/` is shared by both packages; also skips a future `azfilesauth-debuginfo` |
| `_AZNFS_VERSION_RE` / `version_from_filename()` returns `0.3.458` | add `version_release`: `azfilesauth_1.0-12_amd64.deb` → `1.0-12`, `azfilesauth-1.0-12.el9.x86_64.rpm` → `1.0-12` | **Without this every build reads as `1.0` and new builds are never detected** |
| `version_tuple("1.0-12")` → `(1, 0)` | split on `.` and `-` → `(1, 0, 12)` | Comparing builds and regressions. Safe for marketplace versions, which have only dots |
| `file_arch()` matches the `aznfs` prefix | take the prefix as a parameter | PMC strips the codename, so `_amd64.deb` still parses |
| `AZNFS_SERIES`, `in_series()` default | `in_series(version, product.version_series)` | `in_series("1.0-12", "1.0")` is already true once the tuple is fixed |
| `_published_at` keyed by `(distro, version, family)` | add the package to the key | Otherwise listing azfilesauth overwrites aznfs publish times |
| `resolve_repo()` probes every time | cache results per `(distro, version)` | Two packages share one probe |

Suggested regexes for `version_release`:

```python
deb = rf"^{pkg}_(\d+(?:\.\d+)*)-(\d+)_"     # azfilesauth_1.0-12_amd64.deb
rpm = rf"^{pkg}-(\d+(?:\.\d+)*)-(\d+)\."    # azfilesauth-1.0-12.el9.x86_64.rpm
```

**Done when:** all existing tests pass with `aznfs` from the config, and new unit
tests parse real azfilesauth file names (section 5).

---

### WS2 — Phase 2 gates

**Effort: 1.5–2.5 days.**
**File:** [`src/phase2/orchestrator.py`](../src/phase2/orchestrator.py).

| # | Where | Today | Change |
|---|---|---|---|
| 2.1 | `gate1_repo_exists()`, `_newest_package()` | AzNFS only | take `product` |
| 2.2 | `version_candidates()` in `pmc_packages.py` | `RHEL 9.6` → `["9.6"]` (404) | when `rhel_pocket: major`: `RHEL 9.x` → `["9", "9.0"]`, `RHEL 10.x` → `["10", "10.0"]`. The existing "both folders exist → pick the newer package" logic stays |
| 2.3 | `process_entry()` | uses `AZNFS_SERIES` and AzNFS helpers | take `product`; use the product's series, prefix and version scheme everywhere |
| 2.4 | Missing-package branch | calls `_packages_csv_mentions_distro()` (AZNFS-mount `packages.csv`) | call it only when `support_matrix_url` is set. For azfilesauth: supported but missing → "publish needed (publish via the EV2 release, then re-run Phase 2)" |
| 2.5 | **New check:** missing build for one architecture | Gate 2 passes if *any* 1.0.x build exists for the arch | if the newest version across all archs is newer than the newest for this arch, add a "build missing for `<arch>`" row to the e-mail (still validate the newest available build). Catches SLES 15 aarch64 today |
| 2.6 | Reason strings and log lines | say "AzNFS" | use `product.display_name` |
| 2.7 | "Don't downgrade a supported distro" and Gate 3 inputs | read the image row | read **this package's** verdict (WS3) |
| 2.8 | `_make_lisa_job()` | `aznfs_package_url`, `aznfs_version` | add `product`, `package_url`, `package_version`; keep `aznfs_*` on aznfs jobs for one release |
| 2.9 | `_dedup_jobs_by_url()` | one job per package URL | key on `(product, distro_label, arch)` for `rhel_pocket: major`, otherwise RHEL 9.6/9.7/9.8 (all on `rhel/9`) are tested one per day |
| 2.10 | `run_phase2()` | one loop over images | loop over images × enabled packages that support the image; summary tables get a **Package** column; `_dedup_label_arch` keys on `(product, label, arch)` |

**Done when:** gate tests pass for both packages, including the RHEL major-folder
fallback and the missing-architecture check.

---

### WS3 — Per-package verdicts in the database

**Effort: 4–6 days. Highest-risk refactor**: it changes where every verdict lives.

#### 3.1 Schema — [`db/schema.sql`](../db/schema.sql)

**Today:** the `images` table stores one verdict per image: `validated`,
`last_validated`, `last_validated_version`, `last_validated_image_version`,
`last_regressed_version`, `reason`, `verdict_source`.

**Change:** add a child table.

```sql
CREATE TABLE IF NOT EXISTS image_validation (
    image_id                     INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    product                      TEXT    NOT NULL,          -- 'aznfs' | 'azfilesauth'
    validated                    TEXT    NOT NULL DEFAULT 'unknown',
    last_validated               TEXT,
    last_checked                 TEXT    NOT NULL DEFAULT '',
    last_validated_version       TEXT    NOT NULL DEFAULT '',
    last_validated_image_version TEXT    NOT NULL DEFAULT '',
    last_regressed_version       TEXT    NOT NULL DEFAULT '',
    reason                       TEXT    NOT NULL DEFAULT '',
    verdict_source               TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (image_id, product)
);
CREATE INDEX IF NOT EXISTS idx_iv_state  ON image_validation(product, validated);
CREATE INDEX IF NOT EXISTS idx_iv_source ON image_validation(product, verdict_source);
```

#### 3.2 Migration — `_lazy_migrate()` in [`scripts/db_manager.py`](../scripts/db_manager.py)

> **As implemented:** no backfill. AzNFS keeps its verdict in the `images`
> columns; `image_validation` holds every other package. The steps below were
> the original plan.

- Create the table if it's missing.
- Copy the existing verdicts in **once** as `product='aznfs'`
  (`INSERT OR IGNORE … SELECT id, 'aznfs', validated, … FROM images`), guarded by a
  `meta` key such as `image_validation_backfilled`.
- Keep the old `images` columns for one or two releases (optionally still written
  for aznfs) so a rollback is possible. Drop them in a later change.
- Move the `pending_validation` → `unknown` clean-up to the new table.
- The cache key `marketplace-db-v2-` can stay: the change only adds a table and
  migrates on first use.

#### 3.3 A missing row means "unknown"

Phase 1 inserts images without verdict rows. Every read uses
`LEFT JOIN image_validation … AND product = ?` with
`COALESCE(validated, 'unknown')`. Every write uses
`INSERT … ON CONFLICT(image_id, product) DO UPDATE`.

#### 3.4 `db_manager` functions gain a `product` argument

| Function | Change |
|---|---|
| `get_image_record()` | return image columns plus that package's verdict |
| `set_validation_state()` | write `image_validation` |
| `get_rows_by_state()` | filter by package |
| `get_rows_by_verdict_source()` | filter by package |
| `mark_probe_failed()` | write `image_validation` |
| `reset_validation_to_unknown()` | `product=None` resets all packages |
| `get_all_records()` | add `get_all_records_with_verdicts(product)` for the rollups |

#### 3.5 Phase 3 writes — [`phase3/orchestrator/record_result.py`](../phase3/orchestrator/record_result.py)

`_record_validation()`, `_current_validation()`, `_mark_infra_error()` and
`_ensure_phase3_columns()` write `images` with raw SQL. Move them onto
`db_manager`'s per-package functions so there is one place that writes verdicts.

#### 3.6 Phase 2 work queue — `enrich_and_merge()` in [`src/phase2/run.py`](../src/phase2/run.py)

Build work items per `(image, product)`:

- read that package's verdict;
- skip only that package's failures from a VM run (`verdict_source='lisa'`);
- run each re-feed per package: publish-pending, supported, unsupported-from-Phase-2,
  and the "could not reach PMC" / "could not test" retries;
- filter each re-feed by that package's support rules.

Also: `Phase1DbAdapter` passes `product` through; `entries_from_db()` respects a
new `--products` option.

#### 3.7 Reports

| File | Change |
|---|---|
| [`scripts/status_rollup.py`](../scripts/status_rollup.py) `buckets_by_state()` | take `product`; use that package's verdict and support rules |
| [`scripts/query_status.py`](../scripts/query_status.py) | add `--product` (default: all, one section per package) |
| [`.github/scripts/report_status.sh`](../.github/scripts/report_status.sh) | render one table per package in the run summary |
| `record_result._coverage_rows()` | per package |

**Done when:** a copy of the production DB migrates cleanly; AzNFS buckets
before and after migration are identical; one image can hold different verdicts
for the two packages.

---

### WS4 — Support rules, Phase 1, and turning on azfilesauth in Phase 2

**Effort: 2–3 days.**

#### 4.1 Support rules — [`scripts/aznfs_support.py`](../scripts/aznfs_support.py)

- Change to `is_supported_distro(label, product, image="", sku="")`, driven by
  `products.yaml`. AzNFS keeps exact matching.
- azfilesauth rules:
  - `RHEL 9.6`, `RHEL 9.7`, … and the bare `RHEL 9` (the rolling-latest SKU) are
    supported; `RHEL 9.0`–`9.5` are not.
  - `RHEL 10.1+` and the bare `RHEL 10` are supported; `RHEL 10.0` is not.
  - `SLES 15` with SP6 or later is supported; the SP is read from the offer/SKU
    (WS4.2).
  - `Ubuntu 22.04`, `Ubuntu 24.04`, `Azure Linux 3`.
- Optionally rename the module to `scripts/support_matrix.py`. Keep
  `is_preferred_image` / `deployability_penalty` shared.

#### 4.2 SLES service pack

- **Today:** [`scan_marketplace.py`](../scripts/scan_marketplace.py) turns offer
  `sles-15-sp5` into the label `SLES 15`, so the SP is lost.
- **Change:** a helper `sles_service_pack(image, sku)` that reads `sp(\d+)`. Use it
  only in azfilesauth's rule. No SP found → unsupported (confirm with the team,
  section 9).
- **Don't** change the label to `SLES 15 SP6`: that splits the AzNFS rollup by SP
  and changes existing rows' labels on their next version bump.

#### 4.3 Phase 1 — [`scripts/scan_marketplace.py`](../scripts/scan_marketplace.py)

| Where | Change |
|---|---|
| `format_phase2_input()` | pass a row if **any** enabled package supports it; `validation_status` becomes a map `{"aznfs": …, "azfilesauth": …}` |
| "distros to validate" count (around line 558) | unknown for any package that supports the distro |
| `EMIT_BACKLOG` / `dedup_backlog()` | same rule as above |
| `RESET_VALIDATION` | resets all packages; optional `RESET_VALIDATION_PRODUCTS` to limit it |
| New-release e-mail and monthly digest ([`notifier.py`](../scripts/notifier.py) `send_phase1_summary`, `send_monthly_reminder`) | list which packages apply; one bucket table per package |

#### 4.4 Turn it on

Add `azfilesauth` to `products.yaml` with `phase3_enabled: false`. Run Phase 2
manually with `--products azfilesauth --from-db` and compare against
[section 4](#4-expected-first-run-results).

**Done when:** the daily Phase 2 e-mail shows azfilesauth rows matching
section 4, and AzNFS rows are unchanged.

---

### WS5 — Phase 3 runner

**Effort: 1–1.5 days.**

| # | File / symbol | Today | Change |
|---|---|---|---|
| 5.1 | `LisaJob` in [`record_result.py`](../phase3/orchestrator/record_result.py) | `aznfs_package_url`, `aznfs_version` | add `product`, `package_url`, `package_version` |
| 5.2 | `load_jobs()` | only known fields | treat old jobs without `product` as `aznfs` and copy `aznfs_*` into the new fields (a manual Phase 3 run can pick up an older Phase 2 artifact) |
| 5.3 | `_BASE_RUNBOOK`, `_run_lisa()` in [`run_phase3.py`](../phase3/run_phase3.py) | always the AzNFS runbook | `products.get(job.product).runbook` |
| 5.4 | `_overrides()` | `aznfs_package_url`, `aznfs_expected_version` | pass `package_url` / `expected_version`; map to the old names for the AzNFS runbook (or rename its variables) |
| 5.5 | `main()` | runs every job | drop and log jobs whose package has `phase3_enabled: false` |
| 5.6 | `_INFRA_RE` | Azure deploy/quota/SSH errors | add role-assignment and identity errors (`RoleAssignment`, `PrincipalNotFound`, `does not have authorization to perform action 'Microsoft.Authorization/roleAssignments/write'`), so permission problems are retried, not treated as "unsupported" |
| 5.7 | `process_job()`, `_send_summary()` | AzNFS wording, one package | per package; subject `[<display_name> Phase 3] …`; regression text uses `package_version` |

**Done when:** a mixed jobs file (aznfs and azfilesauth) runs each job with the
right runbook and records each verdict under the right package.

---

### WS6 — The azfilesauth LISA test suite

**Effort: 7–10 days. Largest and least predictable workstream.**
**New files:** `phase3/testsuites/azfilesauth_validation.py`,
`phase3/runbooks/azfilesauth_validation.yml`.

#### 6.1 What LISA does and doesn't provide

Checked against LISA `main`, which [`setup_lisa.sh`](../phase3/setup_lisa.sh) installs by default:

| Need | In LISA? | Plan |
|---|---|---|
| Deploy a VM from a marketplace image | yes | same as AzNFS |
| SMB file share | yes: `AzureFileShare.create_share(protocol=SMB)` | use it, or create the share directly |
| Managed identity on the test VM | **no**: the VM template has no identity setting | suite enables a system-assigned identity after deploy (`az vm identity assign`, or `azure-mgmt-compute` VM update) |
| Storage account with SMB OAuth | **no**: LISA pins `azure-mgmt-storage ~= 21.2.1`, which likely predates the setting; LISA's managed-identity mode is marked "future" | suite runs `az storage account update --enable-smb-oauth true` |
| Role assignment | **no**: `azure-mgmt-authorization` isn't a LISA dependency | suite runs `az role assignment create --role "Storage File Data SMB MI Admin" --assignee-object-id <vm principal> --scope <storage account id>` |

The suite runs inside the LISA process on the runner, where the workflow has
already run `az login --identity` as the user-assigned identity. So the suite can
call `az` with `subprocess` and doesn't need new Python packages in the LISA
environment.

#### 6.2 Setup and teardown per test environment

1. Deploy the VM (LISA).
2. Enable a system-assigned identity on the VM and read its principal ID.
3. Create a StorageV2 / Standard_LRS account in the same resource group, turn on
   SMB OAuth, and create an SMB share.
4. Assign *Storage File Data SMB MI Admin* to the VM identity on the storage
   account.
5. Wait until it takes effect: retry `azfilesauthmanager set …` for up to about
   10 minutes before failing. A timeout is an infra error, not a verdict.
6. Teardown, always: delete the role assignment, then the storage account. In
   pinned-resource-group mode nothing else cleans these up.

Tag every resource with `created_by: azfilesauth-phase3` for the cleanup script (WS7.2).

#### 6.3 Test cases

Every failure message starts with `[Tier N: step]` so
[`run_phase3._parse_junit`](../phase3/run_phase3.py) names the failing tier.

**`verify_azfilesauth_install_lifecycle`** (no share needed)

| Tier | Checks |
|---|---|
| 1 — package file | Download `package_url`. deb: `dpkg-deb -f <file> Package Version` gives `azfilesauth` / expected version. rpm: import `https://packages.microsoft.com/keys/microsoft.asc`, then `rpm -K` and `rpm -qp --qf '%{NAME} %{VERSION}-%{RELEASE}'`; the release starts with the expected `1.0-N` (rpm returns `1.0-12.el9`) |
| 2 — install | Register the PMC repo (`packages-microsoft-prod`) so dependencies resolve, then install the **downloaded file** with `apt-get install ./file.deb`, `dnf install ./file.rpm`, `zypper --non-interactive install ./file.rpm`, or `tdnf install ./file.rpm`. Reinstall works. Remove works and the package is gone |
| 3 — what got installed | Package registered at the expected version; `azfilesauthmanager --version` exits 0 and prints it; `/usr/bin/azfilesrefresh` exists; `libazfilesauth.*` in the lib folder; `/etc/azfilesauth/config.yaml` exists with mode `0600`; `systemctl cat azfilesrefresh.service` works; the package's Python can `import azure.identity, yaml` (the post-install pip step worked) |

**`verify_azfilesauth_smb_mi_mount`** (needs share and identity)

| Tier | Checks |
|---|---|
| 4 — functional | Install `cifs-utils` and `keyutils`. On RHEL/SLES write `/etc/krb5.conf.d/00-azfilesauth.conf` with `default_ccache_name = FILE:/tmp/krb5cc_%{uid}` (from the authenticator's README). `azfilesauthmanager set https://<acct>.file.core.windows.net --system`. `azfilesauthmanager list --json` contains a credential whose `server` starts with `cifs/<acct>.file.core.windows.net@`. `mount -t cifs //<acct>.file.core.windows.net/<share> /mnt/azfilesauth -o sec=krb5,cruid=0,username=…` (same options as the authenticator's `test/test_mi_lifecycle.py`). Write, read back and delete a test file. `azfilesauthmanager clear` removes the credential. Unmount |

**`verify_azfilesauth_refresh`** (needs share and identity)

| Tier | Checks |
|---|---|
| 5 — refresh | Mount as in Tier 4. `systemctl enable --now azfilesrefresh` and it's active. Restart it; still active; the mount still reads and writes; the credential is still listed. Port the expiry and daemon-refresh scenarios from the authenticator's `test/test_mi_lifecycle.py` once its team confirms how to force a short ticket |

#### 6.4 Runbook

Copy [`aznfs_validation.yml`](../phase3/runbooks/aznfs_validation.yml) and change:
the name, `case_name` default `verify_azfilesauth.*`, the variables
(`package_url`, `expected_version`), and
`resource_group_tags.created_by: azfilesauth-phase3`. Keep `extension:
../testsuites`, so the existing LISA patch in
[`_lisa_fixes.py`](../phase3/testsuites/_lisa_fixes.py) still loads.

#### 6.5 Per-distro bring-up

Expect a round of fixes per distro family. Each round is a real VM run of about
20–40 minutes:

| Distro | Likely issues |
|---|---|
| Ubuntu 22.04 / 24.04 | pip `--break-system-packages` path on 24.04 |
| RHEL 9 / 10 | Kerberos cache file config; SELinux blocking kernel access to the cache (README warns about this); `/var/log/messages` |
| SLES 15 SP6+ | Kerberos cache config; zypper repo trust (accepting the repo signing key) |
| Azure Linux 3 | `tdnf`; package also comes from the distro's own repos (check which source wins) |
| arm64 (all) | VM size and quota; slower installs |

**Done when:** every supported distro/arch passes all three cases twice in a row,
and a deliberately broken input (wrong expected version) fails with the correct
`[Tier N]` tag.

---

### WS7 — Operations: permissions, cleanup, e-mail, workflows

**Effort: 1.5–2 days** (plus approval wait from WS0).

| # | Item | Change |
|---|---|---|
| 7.1 | **Runner identity permissions** | Add **Role Based Access Control Administrator**, restricted with a condition to assigning only *Storage File Data SMB MI Admin*. If Phase 3 uses one pinned resource group (`PHASE3_RESOURCE_GROUP`, as the workflow supports today), scope it to **that group only**; with one resource group per environment it must be subscription-wide. Existing roles stay. Document in the README's permissions section |
| 7.2 | [`scripts/vm_janitor.py`](../scripts/vm_janitor.py) | `OWNER_VALUE = "aznfs-phase3"` becomes a set read from `products.yaml` (`resource_tag`); also sweep tagged storage accounts and the role assignments on them |
| 7.3 | [`scripts/notifier.py`](../scripts/notifier.py) | subjects `[AzNFS Phase 2] …` use the package name; `send_phase2_summary` adds a **Package** column and the "build missing for arch" table |
| 7.4 | Recipients | optional per-package list, e.g. `NOTIFY_RECIPIENTS_AZFILESAUTH`, falling back to `NOTIFY_RECIPIENTS` |
| 7.5 | [`phase2-publish.yml`](../.github/workflows/phase2-publish.yml) | new `products` input → `--products` |
| 7.6 | [`phase3-validate.yml`](../.github/workflows/phase3-validate.yml) | `timeout-minutes` for the larger job count; optional `products` filter |
| 7.7 | Workflow names | **Keep them.** [`chain_watchdog.py`](../scripts/chain_watchdog.py) and the `workflow_run` triggers match names exactly; if renamed, change all of them in one PR |
| 7.8 | [`vm_janitor`](../scripts/vm_janitor.py) / [`chain_watchdog`](../scripts/chain_watchdog.py) e-mail subjects | `[AzNFS pipeline]` → `[AzFiles validation pipeline]` |

---

### WS8 — Documentation

**Effort: 1 day.**

- [`README.md`](../README.md): describe both packages; support lists; new options and variables; permissions.
- [`docs/PHASE3.md`](PHASE3.md): the azfilesauth suite, its setup and tiers.
- [`docs/SCHEMA.md`](SCHEMA.md) and [`db/schema.sql`](../db/schema.sql) comments: the `image_validation` table.
- [`docs/MODIFYING-THE-CODE.md`](MODIFYING-THE-CODE.md): "How to add a package" using `products.yaml`.
- [`EXTENDING-TO-AZFILESAUTH-AOD.md`](EXTENDING-TO-AZFILESAUTH-AOD.md): point it to this plan, or rewrite it as the general "add a package" guide.

---

### WS9 — End-to-end hardening

**Effort: 3–4 days.**

- Run the full chain (scan → Phase 2 → Phase 3) on the runner with both packages.
- Dry-run the migration on a **copy** of the production `marketplace.db` before
  the first real run; compare AzNFS buckets before and after.
- Watch three scheduled daily runs: no duplicate e-mails, no leftover VMs,
  storage accounts or role assignments, and verdicts stable.
- Tune `PHASE3_MAX_PARALLEL_DISTROS` and timeouts against quota.

---

## 4. Expected first-run results

What Phase 2 should report for azfilesauth on day 1. Use this to check WS4.

| Distro / arch | Folder used | Latest build | Expected Phase 2 result |
|---|---|---|---|
| Ubuntu 22.04 x86_64 / arm64 | `ubuntu/22.04` | `1.0-12` | to Phase 3 |
| Ubuntu 24.04 x86_64 / arm64 | `ubuntu/24.04` | `1.0-12` | to Phase 3 |
| RHEL 9 (rolling) and RHEL 9.6+ x86_64 / arm64 | `rhel/9` or `rhel/9.0`, whichever has the newer build | `1.0-12` | to Phase 3 (one job per RHEL minor) |
| RHEL 9.0–9.5 | — | — | not handed over (outside the support list) |
| RHEL 10 (rolling) and RHEL 10.1+ | `rhel/10` | `1.0-12` | to Phase 3 |
| SLES 15 SP6+ x86_64 | `sles/15` | `1.0-12` | to Phase 3 |
| SLES 15 SP6+ arm64 | `sles/15` | `1.0-11` | to Phase 3 with `1.0-11` **and** a "build `1.0-12` missing for aarch64" row |
| Azure Linux 3 x86_64 / arm64 | `azurelinux/3.0/prod/ms-oss/<arch>` | `1.0-12` | to Phase 3 |
| Ubuntu 20.04 / 26.04, Debian, Rocky, SLES 16, Azure Linux 4 | — | — | not handed over (outside the support list) |

While `phase3_enabled: false`, the "to Phase 3" rows are reported and logged but
no VM is created.

---

## 5. Test plan

### Existing tests to update

Counted by references to AzNFS-specific code or the single-verdict columns:

| Test file | References | Main change |
|---|---|---|
| `tests/test_phase2_orchestrator.py` | 111 | pass `product`; per-package verdicts |
| `tests/test_phase3_record_result.py` | 75 | `LisaJob` fields; per-package writes |
| `tests/test_pmc_packages.py` | 72 | package-aware helpers |
| `tests/test_run.py` | 54 | `enrich_and_merge` per package |
| `tests/test_db_manager.py` | 25 | new table, migration, `product` argument |
| `tests/test_gate1.py` | 11 | `product`; RHEL major folder |
| `tests/test_aznfs_support.py` | 10 | product-aware rules |
| `tests/test_sku_reporting.py`, `test_query_status.py`, `test_vm_janitor.py`, `test_derivation.py`, `test_delta_selection.py`, `test_step_summary.py` | 1–7 each | small signature changes |

### New tests

- File-name parsing with real PMC names: `azfilesauth_1.0-12_amd64.deb`,
  `azfilesauth-1.0-12.el9.x86_64.rpm`, `azfilesauth-1.0-12.azl3.aarch64.rpm`,
  `azfilesauth-1.0-12.x86_64.rpm` → version `1.0-12`, correct arch.
- Ordering: `1.0-12` > `1.0-9` > `1.0-1`; `in_series("1.0-12", "1.0")`.
- The shared `Packages/a/` listing with both aznfs and azfilesauth files: each
  package sees only its own.
- RHEL major folder: `RHEL 9.6` → `rhel/9`; AzNFS `RHEL 8.1` still never → `rhel/8`.
- Support rules: RHEL 9.5 no / 9.6 yes / bare 9 yes; RHEL 10.0 no / 10.1 yes;
  SLES `sles-15-sp5` no / `sles-15-sp6` yes.
- Missing-architecture check using today's `sles/15` listing as a fixture.
- DB migration: legacy DB → table created, AzNFS verdicts copied exactly once,
  `images` columns untouched.
- Two packages on one image with independent verdicts, re-feeds and resets.
- Old Phase 2 job file (only `aznfs_*` fields) loads as `aznfs`.
- Runner chooses the runbook per job; disabled packages are skipped.

### Manual checks

- Phase 2 dry run with `--products azfilesauth --from-db` matches [section 4](#4-expected-first-run-results).
- Phase 3 run with `PHASE3_DISTRO_FILTER` per distro during WS6 bring-up.

---

## Effort summary

| Workstream | Days (low–high) | Risk |
|---|---|---|
| WS0 Decisions and approvals | 0.5–1 (+ waiting) | Calendar: approvals |
| WS1 Per-package config and PMC client | 2–3 | Low |
| WS2 Phase 2 gates | 1.5–2.5 | Low |
| WS3 Per-package verdicts in the database | 4–6 | **Medium–high** |
| WS4 Support rules, Phase 1, turn on Phase 2 | 2–3 | Low (needs team answers) |
| WS5 Phase 3 runner | 1–1.5 | Low |
| WS6 azfilesauth LISA suite | 7–10 | **High** |
| WS7 Operations | 1.5–2 | Medium (permissions) |
| WS8 Documentation | 1 | Low |
| WS9 End-to-end hardening | 3–4 | Medium |
| **Total** | **24–34 days** | |

Rough breakdown of WS6:

| Part | Days |
|---|---|
| Azure setup and teardown (identity, SMB OAuth, role assignment, waits, cleanup) | 2–3 |
| Tiers 1–3 (install lifecycle and installed files) | 1.5–2 |
| Tier 4 (Kerberos ticket, CIFS mount, I/O) | 1.5–2 |
| Tier 5 (refresh daemon) | 1–1.5 |
| Per-distro bring-up and fixes | 1–1.5 (overlaps the above) |

**Calendar: 6–8 weeks** for one engineer. The gap over the engineer-days comes
from the permission approval (often 1–2 weeks), other-team answers, test-suite
review, and the 20–40 minute VM runs during WS6.

**Ways to shorten it:**
- Start WS0 approvals on day 1.
- Run WS6 in parallel with WS3 if a second person is available: WS6 only needs
  WS5's job fields, not the database change. About 4–5 weeks with two people.
- Ship WS1–WS4 first for publish coverage without VMs.

---

## 7. Milestones

| Milestone | Contents | Target (1 engineer) | What you get |
|---|---|---|---|
| **M1** — AzNFS on the new config | WS1, WS2 with only `aznfs` | end of week 1 | No behaviour change; groundwork |
| **M2** — Per-package verdicts | WS3, migration dry-run on a prod DB copy | end of week 2–3 | Two packages can be tracked |
| **M3** — azfilesauth report-only | WS4, WS7.3–7.5, WS8 (partial) | week 3 | Daily azfilesauth publish coverage per distro/arch; missing builds flagged |
| **M4** — azfilesauth Phase 3 on | WS5, WS6, WS7.1–7.2, WS9 | week 5–7 | VM-tested verdicts for every supported distro/arch |

Each milestone is a separate PR (or small set of PRs) and can be released on its own.

---

## 8. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Role-assignment permission is not approved, or slow | WS6 blocked | Request on day 1; ask for the narrowest scope (pinned resource group + condition limited to one role) |
| Role assignment takes minutes to work | Flaky Tier 4 | Retry for up to ~10 minutes; a timeout is an infra error (retried), not a verdict |
| SMB OAuth not available or behaves differently in the test region | Tier 4 cannot run | Confirm in WS0; make `location` a runbook variable |
| LISA `main` changes underneath us | Suite breaks | Pin `LISA_REF` to a commit once WS6 is stable |
| DB migration bug | Wrong or lost AzNFS verdicts | Dry run on a prod DB copy; keep old columns for rollback; compare buckets before/after |
| RHEL minors multiply VM runs | More quota and time | Dedup key per WS2.9 is deliberate; use `PHASE3_MAX_PARALLEL_DISTROS` and quota checks |
| The pip step in post-install needs internet | Install fails on locked-down images | Treat as a real finding; report it to the AzFilesAuthenticator team |
| Azure Linux 3 may install azfilesauth from the distro repo instead of PMC | Wrong build tested | Install the downloaded file explicitly; Tier 3 checks the version |

---

## 9. Open questions for the AzFilesAuthenticator team

1. Are **RHEL 9.6+**, **RHEL 10.1+** and **SLES 15 SP6+** the exact minimums? Is
   RHEL 10.0 unsupported?
2. Should a SLES image whose name has **no SP** count as supported?
3. Is **Ubuntu 20.04** dropped for good (publishing is commented out in `start.sh`)?
4. Are **Azure Linux 4**, **Debian**, **Rocky** or **SLES 16** planned?
5. Is the missing **SLES 15 aarch64 `1.0-12`** build known?
6. Should validation test the build from **PMC prod** only, or also the Azure
   Linux distro repo?
7. How can a test force a short-lived ticket to exercise `azfilesrefresh`?
8. Who should review the test suite, and who should get the e-mails?
