# Database Schema Reference

Schema source: `db/schema.sql` (authoritative; `scripts/db_manager.py` migrates
an older database in place).

## Table: `images`

One row per `(publisher, image, sku, region, architecture)`; `version` is the
latest marketplace version seen.

- `id` - autoincrement primary key
- `publisher`, `image` (Azure offer), `sku`, `region`, `architecture` - identity
- `version` - latest marketplace image version
- `family` (`apt` / `yum`), `distro_label` (e.g. `RHEL 9.6`) - derived by Phase 1
- `date_added`, `last_modified`, `last_checked` - UTC ISO8601 timestamps
- **AzNFS verdict** (these columns predate other packages and stay AzNFS's):
  - `validated` - `unknown` / `known_supported` / `known_unsupported`
    (`pending_publish` is permitted and re-queued, but not written)
  - `last_validated`, `last_validated_version`, `last_validated_image_version`,
    `last_regressed_version`, `reason`, `verdict_source` (`gate` / `lisa`, or the
    retry markers `probe_error` / `lisa_infra_error`)

## Table: `image_validation`

The verdict of every package **other than AzNFS** (`scripts/products.yaml`), one
row per `(image_id, product)`. Same columns and meanings as the AzNFS verdict
above, plus `last_checked`. No row means `unknown` with every marker empty.
Written by Phase 2/3 through `db_manager` (upsert); Phase 1 never writes it.

`db_manager`'s verdict functions (`get_image_record`, `set_validation_state`,
`get_rows_by_state`, `get_rows_by_verdict_source`, `mark_probe_failed`,
`get_all_records`, `reset_validation_to_unknown`) take `product=` (default
AzNFS) and return image rows with that package's verdict in the verdict
columns, so callers never see where it is stored.

## Table: `meta`

Key/value pairs for cross-run state (monthly-digest month, `EMIT_BACKLOG` and
`RESET_VALIDATION` one-shot tokens).

## Indexes

- `images`: `idx_validated`, `idx_region`, `idx_publisher`, `idx_architecture`, `idx_family`
- `image_validation`: `idx_iv_state (product, validated)`, `idx_iv_source (product, verdict_source)`

## Data Semantics

- A newly discovered marketplace image is `unknown` for every package.
- Phase 2 records repo/package verdicts (`verdict_source='gate'`); Phase 3
  records VM-tested ones (`'lisa'`). See the README for the state machine.
- Only the latest marketplace version of each SKU is kept.
