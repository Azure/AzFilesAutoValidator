# Extending the pipeline to new packages (Azure Files Authenticator, AOD)

The pipeline validates more than one Linux client package. Everything that
differs between packages is one entry in **`scripts/products.yaml`**; the
marketplace scan, PMC repo lookup, gates, database, e-mail and VM provisioning
are shared.

| Package | Status |
|---|---|
| **AzNFS** (`aznfs`) | Phase 2 and Phase 3 |
| **Azure Files Authenticator** (`azfilesauth`) | Phase 2 reporting; Phase 3 suite written, switched off until it is brought up on VMs. See [AZFILESAUTH-ONBOARDING-PLAN.md](AZFILESAUTH-ONBOARDING-PLAN.md) |
| **Always-on Diagnostics (AOD)** | Not started: PMC package name, series and support matrix to be confirmed with the AOD team |

## What is per package (and where it lives)

| What | `products.yaml` field | Used by |
|---|---|---|
| PMC package name (directory + filenames) | `pmc_package` | `src/phase2/pmc_packages.py` |
| Tracked lineage and version format | `version_series`, `version_scheme` | `pmc_packages.py` (`in_series`, `version_from_filename`) |
| Azure Linux sub-repos | `nested_subrepos` | `pmc_packages.package_dir_urls()` |
| RHEL pocket per minor or per major | `rhel_pocket` | `pmc_packages.version_candidates()`, Gate 1 |
| Supported distros (exact, `min_minor`, `min_sp`) | `support` | `scripts/aznfs_support.py`: Phase 1 hand-off, Phase 2 re-feeds, reports |
| Support CSV (wording of "package missing") | `support_matrix_url` | `orchestrator._packages_csv_mentions_distro()` |
| Flag a build missing for one architecture | `flag_missing_arch` | Gate 2 |
| Phase 3 on/off, runbook, its variable names | `phase3_enabled`, `runbook`, `runbook_vars` | `phase3/run_phase3.py` |
| Tag on Azure resources Phase 3 creates | `resource_tag` | runbook, `scripts/vm_janitor.py` |

Verdicts are per (image, package): AzNFS in the `images` row, every other
package in `image_validation` (`docs/SCHEMA.md`). A distro can be supported for
one package and unsupported for another.

## Onboarding a package

Follow `docs/MODIFYING-THE-CODE.md` -> "How to add a package". In short: collect
the package name, series, version format and support matrix from the owning
team; add the entry with `phase3_enabled: false` and check Phase 2's report;
add the team's LISA suite and runbook; bring it up with a manual Phase 3 run
(`products` input); then switch Phase 3 on.

For AOD the unknowns are its PMC package name, whether its versions are
`dotted` or `version_release`, its tracked series, which distros it publishes
for (and on Azure Linux, which sub-repo), and its test suite.
