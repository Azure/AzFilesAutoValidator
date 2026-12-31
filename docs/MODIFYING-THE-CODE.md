# Modifying the code - a developer how-to

A task-oriented map of "I want to change X -> edit Y". Every entry names the
exact file and symbol so you can make the change without reading the whole
codebase. Paths are relative to the repo root.

## Quick reference

| I want to... | Edit | Symbol |
|---|---|---|
| Add / remove a marketplace publisher | `scripts/config.py` (+ `src/phase2/distro_map.yaml`) | `PUBLISHERS` |
| Change the regions scanned | `scripts/config.py` | `REGIONS` |
| Change the prod content server (base URL) | repo variable `PROD_REPO_BASE` (or `pmc_packages.py`) | `PROD_BASE` |
| **Add a package to validate** | `scripts/products.yaml` (+ a LISA suite) | see [#0](#0-how-to-add-a-package) |
| Change a package's name / version series / scheme | `scripts/products.yaml` | `pmc_package`, `version_series`, `version_scheme` |
| Change a package's supported distros | `scripts/products.yaml` | `support` |
| Change a package's support-matrix (CSV) source | `scripts/products.yaml` | `support_matrix_url` |
| Turn Phase 3 on/off for a package | `scripts/products.yaml` (or `PHASE3_PRODUCTS`) | `phase3_enabled` |
| Change a package's Phase 3 suite | `scripts/products.yaml` + `phase3/testsuites/`, `phase3/runbooks/` | `runbook`, `runbook_vars` |
| Change what Phase 2 hands to Phase 3 | `src/phase2/orchestrator.py` | `_make_lisa_job()` |
| Exclude some offers / distros | `scripts/config.py` | `EXCLUDED_OFFER_SUBSTRINGS`, `EXCLUDED_DISTRO_PREFIXES` |
| Change e-mail recipients | repo variable `NOTIFY_RECIPIENTS` (fallback in `config.py`) | - |
| Change the daily schedule | `.github/workflows/scan-marketplace.yml` | `cron` |
| Change the DB schema / states | `db/schema.sql`, `scripts/db_manager.py` | - |

---

## 0. How to add a package

Everything that differs between packages is one entry in
**`scripts/products.yaml`** (loaded by `scripts/products.py`); the scan, PMC
lookup, gates, DB, e-mail and VM provisioning are shared. The file's header
documents every field. To add a package:

1. **Collect from the owning team:** the PMC package name, the version series
   and format (`0.3.458` = `dotted`, `1.0-12` = `version_release`), which
   distros/versions it publishes for, where on PMC (Azure Linux sub-repos; RHEL
   per minor or per major), and a LISA suite.
2. **Add the entry** with `phase3_enabled: false`. Phase 1 starts handing its
   distros to Phase 2, and Phase 2 reports it (to-Phase-3 / publish needed /
   unsupported) without creating VMs. Check a manual run first:
   `python -m src.phase2.run --from-db --products <name> --dry-run`.
3. **Make sure every supported distro's publisher is scanned** (#1).
4. **Add the suite and runbook** (#4) and point `runbook` / `runbook_vars` at
   them. Bring it up with a manual Phase 3 run (`products` input, which sets
   `PHASE3_PRODUCTS`), then set `phase3_enabled: true`.
5. **Tag its Azure resources** with `created_by: <resource_tag>` so
   `scripts/vm_janitor.py` sweeps what a crashed run leaves behind.

Verdicts are stored per package: AzNFS in the `images` row's own columns, every
other package in `image_validation` (see `docs/SCHEMA.md`). `db_manager`'s
verdict functions take `product=` and hide the difference.

## 1. How to add more publishers

Phase 1 scans `region x publisher` from the Marketplace API. Two (sometimes
three) edits:

1. **`scripts/config.py` -> `PUBLISHERS`** - add the publisher's *Marketplace API
   name* (e.g. `Canonical`, `resf`, `AlmaLinux`):

   ```python
   PUBLISHERS = [
       "Canonical", "RedHat", "SUSE", "Debian", "resf", "MicrosoftCBLMariner",
       "MicrosoftAzureLinux",
       "AlmaLinux",          # <-- new
   ]
   ```

2. **`src/phase2/distro_map.yaml`** - so the new publisher's images resolve to a
   PMC `<distro>` path segment. Add under `publishers:` (fallback) and/or
   `labels:` (keyword match, checked first):

   ```yaml
   labels:
     - [almalinux, alma, yum]     # distro_label keyword -> [segment, index]
   ```

3. **(If the distro label comes out wrong)** - `scripts/scan_marketplace.py` ->
   `derive_family_and_distro_label()` builds the human label (e.g. `RHEL 9`) from
   the publisher/offer/sku. Add a branch if a new publisher needs custom parsing.

> Publishers are **shared by every package** - one crawl feeds all of Phase 2.
> Adding a publisher does not require any Phase 2/3 change by itself.

## 2. How to change the query URL on prod

The prod URL is built in layers in `src/phase2/pmc_packages.py`:

- **Base server:** `PROD_BASE = os.environ.get("PROD_REPO_BASE") or "https://packages.microsoft.com"`.
  Override with the **`PROD_REPO_BASE`** repo variable to point at a different
  content server (e.g. a staging PMC) - no code change needed.
- **Repo path:** `repo_base_url(distro, version)` -> `{base}/<distro>/<version>/prod/`.
- **Package directory:** `package_dir_url(distro, version, family, product=...)`
  -> `pool/main/<p>/<pkg>/` (apt) or `Packages/<p>/` (yum), from the package's
  `pmc_package`; `package_dir_urls()` adds the Azure Linux `<sub-repo>/<arch>/`
  grid for the package's `nested_subrepos`. The `<distro>` segment comes from
  `distro_map.yaml` (see #1); the `<version>` segment from `version_candidates()`,
  which a package with `rhel_pocket: major` resolves to the RHEL major.

## 3. How to change the version format for "latest"

PMC prod lists many lineages of a package side by side (e.g. aznfs `0.3.9` and
`3.0.18`). "Latest" = the newest-published build **within the package's tracked
series** (`version_series` in `scripts/products.yaml`: AzNFS `0.3`, azfilesauth
`1.0`; empty = every version).

- `version_scheme` says how a filename carries the version:
  `dotted` (`aznfs-0.3.458-1.x86_64.rpm` -> `0.3.458`) or `version_release`
  (`azfilesauth-1.0-12.el9.x86_64.rpm` -> `1.0-12`, where only the release moves).
- `version_from_filename()`, `file_arch()` and `is_package_file()` in
  `src/phase2/pmc_packages.py` build their regexes from the package name and
  scheme; `version_tuple()` compares numerically, release included.

## 4. How to add more test suites (Phase 3)

A LISA suite is three pieces:

1. **The suite** - `phase3/testsuites/<name>_validation.py` (a LISA `TestSuite`
   subclass). Model it on `aznfs_validation.py`; keep the `[Tier N: step]`
   assertion tags so the driver can attribute failures.
2. **The runbook** - `phase3/runbooks/<name>_validation.yml`, referencing the new
   suite.
3. **Wire it to the package** - set `runbook` (path from the repo root) and
   `runbook_vars` (the runbook's variable names for the package URL and expected
   version) in `scripts/products.yaml`. `phase3/run_phase3.py` picks the runbook
   per job (`runbook_for()`) and passes those variables (`_overrides()`).
4. **Signal "could not test" correctly** - a failure whose message contains
   `[Setup: infra]` (or another `_INFRA_RE` pattern in `run_phase3.py`) is
   retried next run instead of recorded as a verdict.

The verdict recording (`phase3/orchestrator/record_result.py`) and the one
summary e-mail are suite-agnostic and need no change.


### 5. Change which distro versions are "supported"
`scripts/products.yaml` -> the package's `support`, evaluated by
`scripts/aznfs_support.py` (`is_supported_distro()`, `row_supported()`). A list
is exact releases; `{min_minor: N}` / `{min_sp: N}` set minimums (the SLES
service pack is read from the offer/SKU). Phase 1 hands Phase 2 only images some
package supports, and each package is checked only on the images it supports.

### 6. Change the support-matrix (packages.csv) source
`scripts/products.yaml` -> `support_matrix_url`, read by
`_packages_csv_mentions_distro()` in `src/phase2/orchestrator.py` to word the
"package missing" e-mail. A package without one reports a missing build as
"publish needed".

### 7. Exclude offers or distros from tracking
`scripts/config.py`:
- `EXCLUDED_OFFER_SUBSTRINGS` (default `advanced-sla`) - skip marketplace offers
  whose name matches (comma-separated, env-overridable).
- `EXCLUDED_DISTRO_PREFIXES` (default `centos`) - drop rows whose `distro_label`
  starts with these, in both the hand-off and the cached DB.

### 8. Change what Phase 2 emits to Phase 3
`src/phase2/orchestrator.py` -> `_make_lisa_job()` builds each job dict
(`publisher, image, sku, version, region, arch, distro_label, product,
package_url, package_version`, plus `aznfs_package_url, aznfs_version` on AzNFS
jobs for older readers). Phase 3 reads them through `LisaJob` in
`phase3/orchestrator/record_result.py`.

### 9. Change the schedule / trigger
`.github/workflows/scan-marketplace.yml` -> `on.schedule.cron` (kept off the hour
and off midnight on purpose - GitHub's scheduler is best-effort). Phase 2/3 chain
off Phase 1 via `workflow_run`; each also has a manual `workflow_dispatch`.

### 10. Change e-mail recipients / content
Recipients: the `NOTIFY_RECIPIENTS` repo variable (Phase 2/3); Phase 1 falls back
to the default list in `scripts/config.py`. Formatting/tables live in
`scripts/notifier.py` (`send_phase1_summary`, `send_monthly_reminder`,
`send_phase2_summary`) and `phase3/orchestrator/record_result.py`.

### 11. Change the DB schema or validation states
`db/schema.sql` (authoritative, lazy-migrated at runtime) and
`scripts/db_manager.py`. In practice three states are written: `unknown`,
`known_supported`, `known_unsupported`. `pending_publish` is a summary-e-mail
label that no code currently writes, but the schema permits it and Phase 2
re-queues any row found in that state.

### 12. Run a phase manually
```bash
gh workflow run scan-marketplace.yml      # Phase 1 (accepts emit_backlog input)
gh workflow run phase2-publish.yml        # Phase 2 (uses latest Phase 1 artifact)
gh workflow run phase2-publish.yml -f products=azfilesauth   # one package only
gh workflow run phase3-validate.yml       # Phase 3 (uses latest Phase 2 artifact)
gh workflow run phase3-validate.yml -f products=azfilesauth  # bring up a package's suite
```

---

## Where each phase lives (orientation)

```
scripts/                     Phase 1 + shared helpers
  products.yaml / products.py  the packages validated (one entry each)
  aznfs_support.py           evaluates each package's support rules
  config.py                  publishers, regions, exclusions, paths
  scan_marketplace.py        Phase 1 entry point + distro_label deriver
  db_manager.py              SQLite ops + validation states
  notifier.py                ACS e-mail (all phases)
src/phase2/                  Phase 2 (PMC prod validation)
  pmc_packages.py            prod URL builder + version series + filename parsing
  orchestrator.py            the 3 gates + support policy + _make_lisa_job
  distro_map.yaml            distro_label/publisher -> PMC <distro> segment
  run.py                     Phase 2 entry point
phase3/                      Phase 3 (LISA validation)
  run_phase3.py              driver (_BASE_RUNBOOK, per-distro lisa run)
  testsuites/                the LISA suites
  runbooks/                  the LISA runbooks
  orchestrator/record_result.py   DB verdict + summary e-mail
```

To extend the pipeline to a **new package** (Azure Files Authenticator, AOD)
rather than tweak an existing behaviour, see
[`EXTENDING-TO-AZFILESAUTH-AOD.md`](EXTENDING-TO-AZFILESAUTH-AOD.md).
