"""The package registry: which Linux client packages the pipeline validates.

Data lives in ``products.yaml`` next to this file; this module only loads it.
It deliberately does not import ``config`` -- that module requires
``AZURE_SUBSCRIPTION_ID`` at import time, and Phase 2 / Phase 3 / the reports
must work without it.
"""
from __future__ import annotations

import functools
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# The package the pipeline was built for. Its verdicts stay in the ``images``
# table's own columns; every other package's live in ``image_validation``.
LEGACY = "aznfs"

_PATH = Path(__file__).with_name("products.yaml")

VERSION_SCHEMES = ("dotted", "version_release")
RHEL_POCKETS = ("exact", "major")


@dataclass(frozen=True)
class Product:
    name: str
    display_name: str
    pmc_package: str
    version_series: str = ""
    version_scheme: str = "dotted"
    nested_subrepos: tuple[str, ...] = ()
    rhel_pocket: str = "exact"
    support_matrix_url: str | None = None
    flag_missing_arch: bool = False
    phase3_enabled: bool = False
    runbook: str = ""
    runbook_vars: dict = field(default_factory=dict, hash=False, compare=False)
    resource_tag: str = ""
    support: dict = field(default_factory=dict, hash=False, compare=False)
    enabled: bool = True

    @property
    def is_legacy(self) -> bool:
        return self.name == LEGACY


def _build(name: str, raw: dict) -> Product:
    scheme = raw.get("version_scheme", "dotted")
    if scheme not in VERSION_SCHEMES:
        raise ValueError(f"{name}: version_scheme {scheme!r} not in {VERSION_SCHEMES}")
    pocket = raw.get("rhel_pocket", "exact")
    if pocket not in RHEL_POCKETS:
        raise ValueError(f"{name}: rhel_pocket {pocket!r} not in {RHEL_POCKETS}")
    if not raw.get("pmc_package"):
        raise ValueError(f"{name}: pmc_package is required")
    return Product(
        name=name,
        display_name=raw.get("display_name") or name,
        pmc_package=str(raw["pmc_package"]),
        version_series=str(raw.get("version_series") or ""),
        version_scheme=scheme,
        nested_subrepos=tuple(raw.get("nested_subrepos") or ()),
        rhel_pocket=pocket,
        support_matrix_url=raw.get("support_matrix_url") or None,
        flag_missing_arch=bool(raw.get("flag_missing_arch", False)),
        phase3_enabled=bool(raw.get("phase3_enabled", False)),
        runbook=str(raw.get("runbook") or ""),
        runbook_vars=dict(raw.get("runbook_vars") or {}),
        resource_tag=str(raw.get("resource_tag") or ""),
        support=dict(raw.get("support") or {}),
        enabled=bool(raw.get("enabled", True)),
    )


@functools.lru_cache(maxsize=None)
def load(path: str = str(_PATH)) -> dict[str, Product]:
    """Every product in the registry, enabled or not, keyed by name."""
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return {name: _build(name, raw or {}) for name, raw in (data.get("products") or {}).items()}


def get(name: str | None = None) -> Product:
    """The named product; ``None`` / empty means the legacy package (AzNFS)."""
    registry = load()
    key = name or LEGACY
    if key not in registry:
        raise KeyError(f"unknown product {key!r}; known: {sorted(registry)}")
    return registry[key]


def enabled() -> list[Product]:
    """Enabled products, legacy first, then by name -- a stable processing order."""
    return sorted((p for p in load().values() if p.enabled),
                  key=lambda p: (not p.is_legacy, p.name))


def select(names: str | None) -> list[Product]:
    """Enabled products named in a comma-separated list; empty means all enabled.

    An unknown or disabled name raises, so a typo in a workflow input fails the
    run instead of silently validating nothing.
    """
    wanted = [n.strip() for n in (names or "").split(",") if n.strip()]
    if not wanted:
        return enabled()
    chosen = []
    for n in wanted:
        p = get(n)
        if not p.enabled:
            raise ValueError(f"product {n!r} is disabled in products.yaml")
        if p not in chosen:
            chosen.append(p)
    return chosen


def phase3_products() -> list[Product]:
    """Products Phase 3 creates VMs for.

    ``PHASE3_PRODUCTS`` (comma-separated) overrides ``phase3_enabled``, so a
    package can be brought up with a manual run before it is switched on.
    """
    override = os.environ.get("PHASE3_PRODUCTS", "").strip()
    if override:
        return select(override)
    return [p for p in enabled() if p.phase3_enabled]
