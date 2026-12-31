"""Phase 2 orchestration: validate package coverage against PMC **prod**.

Each entry is checked for one package (``entry["_product"]``, default AzNFS;
see scripts/products.yaml). The gates below are written for AzNFS's names, but
every series, filename and support rule comes from that package's config.

Prod-only design (no PMC API, no tux-dev, no ADO build). For each image handed
over by Phase 1 the orchestrator walks three checks built straight on the public
``packages.microsoft.com`` version-indexed layout:

    Gate 1  repo exists?      GET /<distro>/<version>/prod/ returns 200
              no  -> DB known_unsupported  (reason: "repo is missing")
    Gate 2  package exists?   the aznfs dir lists a 0.3.x build for this arch
              no  -> DB known_unsupported  (email flags pending_publish: publish manually)
    Gate 3  validation needed?  numeric-latest 0.3.x prod version p  vs  DB last_validated_version
              no  (p == v_last) -> DB known_supported  (trusted)
              yes (first time, or p > v_last) -> emit LISA job; DB state UNCHANGED (Phase 3 sets it)

Phase 2 sends EXACTLY ONE e-mail per run: the end-of-run summary, which lists
every distro and -- for the failing ones -- the reason. No per-distro mail is
sent. External effects (prod client, DB, notifier) stay injectable so the flow
is easy to unit-test and to wire into the CLI/workflow layer (see ``run.py``).
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from typing import Protocol

from . import pmc_packages
import aznfs_support
import products
import requests

logger = logging.getLogger(__name__)

# Validation states written back to the DB ``validated`` column (mirror db_manager).
KNOWN_SUPPORTED = "known_supported"
KNOWN_UNSUPPORTED = "known_unsupported"
# Phase 2 owns cheap repo/package verdicts; Phase 3 owns VM-tested ones.
GATE_VERDICT = "gate"
PENDING_PUBLISH = "pending_publish"


class ProdLike(Protocol):
    """The PMC-prod read surface the gates need (see pmc_packages.ProdPackageIndex).

    ``product`` is a ``products.Product``; ``published_at`` and ``package_url``
    are optional extras (publication order, and the sub-repo a file lives in).
    """
    def resolve_repo(self, distro: str, candidates: list[str], family: str = "") -> str | None: ...
    def list_packages(self, distro: str, version: str, family: str, product=None) -> list[str]: ...


class DbLike(Protocol):
    """Verdict writes; ``product`` is the package name the verdict is for."""
    def set_validation_state(
        self,
        identity: tuple[str, str, str, str, str],
        state: str,
        reason: str | None = None,
        verdict_source: str | None = None,
        product: str = products.LEGACY,
    ) -> None: ...

    def mark_probe_failed(self, identity: tuple[str, str, str, str, str],
                          product: str = products.LEGACY) -> None: ...


class NotifierLike(Protocol):
    """Phase 2 emits a single end-of-run summary; there are no per-distro mails.

    Each bucket is a list of small dicts so the summary e-mail renders one table
    per outcome, one column per field (every dict also carries ``product``, the
    package's display name):
      * to_phase3       -> {"label", "arch", "url"}
      * trusted         -> {"label", "arch"}
      * pending_publish -> {"label", "arch", "reason"}
      * unsupported     -> {"label", "arch", "reason"}
    ``errors`` stays a list of ``(label, reason)`` tuples. One call per package;
    a package other than AzNFS is named with an extra ``package=`` keyword.
    """
    def notify_summary(
        self,
        processed: int,
        to_phase3: list[dict],
        trusted: list[dict],
        pending_publish: list[dict],
        unsupported: list[dict],
        errors: list[tuple[str, str]],
    ) -> None: ...


@dataclass
class Phase2Result:
    outcome: str  # known_unsupported | pending_publish | trusted | to_phase3
    reason: str = ""
    lisa_job: dict | None = None
    # A newer build exists for another architecture: publish it for this one.
    # Reported alongside the outcome; it does not change it.
    missing_build: str = ""


@dataclass
class GateResult:
    passed: bool
    reason: str = ""
    details: str = ""
    segment: str | None = None
    resolved_version: str | None = None


def _identity(entry: dict) -> tuple[str, str, str, str, str]:
    return (
        entry.get("publisher", ""),
        entry.get("image") or entry.get("offer") or "",
        entry.get("sku", ""),
        entry.get("region", ""),
        entry.get("architecture") or entry.get("arch") or "",
    )


_AZNFS_PACKAGES_CSV_URL = (
    "https://raw.githubusercontent.com/Azure/AZNFS-mount/main/packages.csv"
)


def _major_minor(label: str) -> tuple[str, str]:
    return aznfs_support.major_minor(label)


def _is_aznfs_supported_distro(label: str) -> bool:
    return aznfs_support.is_supported_distro(label)


def _product_of(entry: dict) -> "products.Product":
    return products.get(entry.get("_product"))


def _supported_for(entry: dict, product: "products.Product") -> bool:
    if product.is_legacy:
        return _is_aznfs_supported_distro(entry.get("distro_label", ""))
    return aznfs_support.row_supported(entry, product)


def _packages_csv_mentions_distro(label: str, url: str = _AZNFS_PACKAGES_CSV_URL) -> bool:
    """Best-effort check whether a package's support CSV (default AZNFS-mount's
    packages.csv) has this distro family."""
    tokens = []
    s = (label or "").strip().lower()
    major, minor = _major_minor(s)

    if "ubuntu" in s and major and minor:
        tokens.extend([f"ubuntu {major}.{minor}", f"ubuntu-{major}.{minor}"])
    elif "rhel" in s and major:
        tokens.extend([f"rhel {major}", f"rhel-{major}", f"redhat {major}"])
    elif "rocky" in s and major:
        tokens.extend([f"rocky {major}", f"rocky-{major}"])
    elif "sles" in s and major:
        tokens.extend([f"sles {major}", f"sles-{major}"])
    elif "debian" in s and major:
        tokens.extend([f"debian {major}", f"debian-{major}"])
    elif "azure linux" in s:
        tokens.extend(["azure linux", "azurelinux"])
    elif "mariner" in s:
        tokens.extend(["cbl-mariner", "mariner"])

    if not tokens:
        return False

    try:
        resp = requests.get(url, timeout=20)
        resp.raise_for_status()
    except requests.RequestException:
        return False

    text = resp.text.lower()
    if any(tok in text for tok in tokens):
        return True

    # Fallback to CSV cell scan in case formatting changes.
    reader = csv.reader(io.StringIO(resp.text))
    for row in reader:
        row_txt = " ".join(c.strip().lower() for c in row)
        if any(tok in row_txt for tok in tokens):
            return True
    return False


# ---------------------------------------------------------------------------
# Gate 1: does a prod repo exist for this distro release?
# ---------------------------------------------------------------------------
_UNKNOWN_PUBLISH_TIME = datetime.min.replace(tzinfo=timezone.utc)


def _publish_key(prod: ProdLike, segment: str, version: str, family: str,
                 name: str, product=None) -> tuple:
    """Sort key for "which package is latest": publication time, then version.

    PMC version numbers are NOT publication-sequential -- 0.3.49 shipped after
    0.3.459 -- so the autoindex timestamp is authoritative and the version only
    breaks ties. Clients without timestamps (test fakes, an index that omits the
    date column) fall back to version order, which is the previous behaviour.
    """
    product = product or products.get()
    published_at = getattr(prod, "published_at", None)
    when = None
    if callable(published_at):
        when = (published_at(segment, version, family, name) if product.is_legacy
                else published_at(segment, version, family, name, product=product))
    return (when or _UNKNOWN_PUBLISH_TIME,
            pmc_packages.version_tuple(pmc_packages.version_from_filename(name, product)))


def _list_packages(prod: ProdLike, segment: str, version: str, family: str,
                   product: "products.Product") -> list[str]:
    # AzNFS keeps the original three-argument call, so a client written before
    # packages existed still works for it.
    if product.is_legacy:
        return prod.list_packages(segment, version, family)
    return prod.list_packages(segment, version, family, product=product)


def _in_series_files(files: list[str], family: str, product: "products.Product",
                     want_arch: str | None = None) -> list[str]:
    return [f for f in files
            if (want_arch is None or pmc_packages.file_arch(f, family, product) == want_arch)
            and pmc_packages.in_series(pmc_packages.version_from_filename(f, product),
                                       product.version_series)]


def _newest_package(prod: ProdLike, segment: str, version: str, family: str,
                    want_arch: str, product=None) -> tuple:
    """Sort key of the latest-published in-series package in one pocket.

    Best-effort: a listing failure here scores the pocket as empty rather than
    failing the image, so a broken /rhel/8.0/ cannot take down an image whose
    /rhel/8/ is healthy. Gate 2 lists the pocket that wins and does surface a
    failure there, so a verdict is never recorded off a listing that errored.
    """
    product = product or products.get()
    try:
        files = _list_packages(prod, segment, version, family, product)
    except Exception as exc:  # noqa: BLE001 - any listing failure means "unknown"
        logger.warning("Could not list /%s/%s/ while choosing a pocket: %s",
                       segment, version, exc)
        return ()

    keys = [_publish_key(prod, segment, version, family, name, product)
            for name in _in_series_files(files, family, product, want_arch)]
    return max(keys, default=())


def gate1_repo_exists(entry: dict, prod: ProdLike, product=None) -> GateResult:
    """A PMC prod pocket exists for this image's distro release.

    Resolves the ``<distro>`` segment + ``<version>`` candidates from the image's
    ``distro_label`` (no codename map) and probes ``/<distro>/<version>/prod/``.

    PMC serves an x.0 release at two paths (rhel/8 and rhel/8.0), and they are
    not guaranteed to be in step, so when both exist the one carrying the newer
    package wins -- that pocket is what Gate 2 counts and what Phase 3 installs
    from. Ties keep candidate order. A package published once per RHEL major
    (``rhel_pocket: major``) resolves every minor to that major's pair.
    """
    product = product or _product_of(entry)
    label = entry.get("distro_label", "")
    family = entry.get("family") or ""
    segment = pmc_packages.distro_segment(label, entry.get("publisher", ""))
    if not segment:
        return GateResult(False, "unmapped distro", details=label or entry.get("publisher", ""))

    candidates = pmc_packages.version_candidates(
        label, entry.get("version", ""),
        major_only=pmc_packages.uses_major_pocket(segment, product))
    if not candidates:
        return GateResult(False, "unparseable version", details=f"{label!r}")

    # Two candidates are always the x / x.0 pair: one release served at two
    # paths that can drift, so both are probed and the newer one wins.
    existing = [v for v in candidates if prod.resolve_repo(segment, [v], family)]
    if not existing:
        return GateResult(False, "prod repo missing", details=f"{segment} {candidates}")

    resolved = existing[0]
    if len(existing) > 1:
        arch = entry.get("architecture") or entry.get("arch") or ""
        want_arch = pmc_packages.normalize_arch(arch, family)
        resolved = max(existing,
                       key=lambda v: _newest_package(prod, segment, v, family, want_arch, product))
        logger.info("[%s] %s pockets %s both exist -> using /%s/%s/ (newest package)",
                    label or "?", segment, existing, segment, resolved)
    return GateResult(True, segment=segment, resolved_version=resolved)


# ---------------------------------------------------------------------------
# LISA job (Phase 3 hand-off)
# ---------------------------------------------------------------------------
def _make_lisa_job(entry: dict, distro: str, version: str, family: str,
                   package_filename: str, package_version: str,
                   product=None, download_url: str | None = None) -> dict:
    """Assemble the Phase 3 LISA job for a prod-published package needing validation.

    The field names match Phase 3's ``LisaJob`` dataclass EXACTLY so Phase 3's
    ``load_jobs`` consumes this artifact directly (it keeps only known fields):
    ``publisher / image / sku / version / region / arch`` identify the
    marketplace image + DB row, and ``aznfs_package_url / aznfs_version`` are the
    published package Phase 3 installs and asserts. ``distro_label`` is carried
    through for human-readable reporting.

    ``product`` / ``package_url`` / ``package_version`` name the package for
    any product; the ``aznfs_*`` pair is kept on AzNFS jobs so a Phase 3 that
    predates packages still reads them.
    """
    product = product or products.get()
    if not download_url:
        download_url = pmc_packages.package_dir_url(
            distro, version, family, product=product) + package_filename
    job = {
        "publisher": entry.get("publisher"),
        "image": entry.get("image") or entry.get("offer"),
        "sku": entry.get("sku"),
        "version": entry.get("version"),
        "region": entry.get("region"),
        "arch": entry.get("architecture") or entry.get("arch"),
        "distro_label": entry.get("distro_label"),
        "product": product.name,
        "package_url": download_url,
        "package_version": package_version,
    }
    if product.is_legacy:
        job["aznfs_package_url"] = download_url
        job["aznfs_version"] = package_version
    return job


def write_lisa_jobs(jobs: list[dict], path: str) -> None:
    """Persist the run's LISA jobs as the Phase 3 hand-off artifact."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(jobs, fh, indent=2)
    logger.info("Wrote %d LISA job(s) -> %s", len(jobs), path)


# ---------------------------------------------------------------------------
# Image-drift re-validation (rate-limited): re-check a supported distro when its
# marketplace image has changed AND enough time has passed, so OS rebuilds get
# re-validated without re-running on every (often daily) image bump.
# ---------------------------------------------------------------------------
def _image_revalidate_days() -> int:
    """Days before a changed marketplace image triggers re-validation (env-tunable, 0 = off)."""
    try:
        return int((os.environ.get("PHASE3_IMAGE_REVALIDATE_DAYS", "") or "15").strip())
    except ValueError:
        return 15


def _image_needs_revalidation(entry: dict) -> bool:
    """True when the distro's marketplace image changed since its last validation
    AND at least PHASE3_IMAGE_REVALIDATE_DAYS have elapsed since then."""
    days = _image_revalidate_days()
    if days <= 0:
        return False
    v_img_last = (entry.get("last_validated_image_version") or "").strip()
    if not v_img_last:
        return False  # never validated an image yet -> the first-time path handles it
    cur_img = (entry.get("version") or "").strip()
    if not cur_img or cur_img == v_img_last:
        return False  # image unchanged
    last = (entry.get("last_validated") or "").strip()
    if not last:
        return True  # image changed and no timestamp -> allow
    try:
        dt = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True  # unparseable timestamp -> allow
    return datetime.now(timezone.utc) - dt >= timedelta(days=days)


# ---------------------------------------------------------------------------
# Per-image flow
# ---------------------------------------------------------------------------
def _set_state(db: DbLike, ident, state: str, product: "products.Product",
               reason: str | None = None, verdict_source: str | None = None) -> None:
    # AzNFS keeps the original call shape (see _list_packages).
    if product.is_legacy:
        db.set_validation_state(ident, state, reason=reason, verdict_source=verdict_source)
    else:
        db.set_validation_state(ident, state, reason=reason, verdict_source=verdict_source,
                                product=product.name)


def _missing_build(files: list[str], arch_files: list[str], family: str, want_arch: str,
                   product: "products.Product") -> str:
    """Name a newer build that exists for another architecture but not this one."""
    if not product.flag_missing_arch or not arch_files:
        return ""
    newest_any = max((pmc_packages.version_from_filename(f, product)
                      for f in _in_series_files(files, family, product)),
                     key=pmc_packages.version_tuple, default="")
    newest_here = max((pmc_packages.version_from_filename(f, product) for f in arch_files),
                      key=pmc_packages.version_tuple, default="")
    if pmc_packages.version_tuple(newest_any) > pmc_packages.version_tuple(newest_here):
        return (f"{product.pmc_package} {newest_any} is published for another "
                f"architecture but not for {want_arch} (newest here: {newest_here}); "
                f"publish it for {want_arch}")
    return ""


def process_entry(entry: dict, prod: ProdLike, db: DbLike, product=None) -> Phase2Result:
    """Run the three prod checks for one image and apply the DB side-effect.

    ``product`` is the package being checked (default: ``entry["_product"]``,
    else AzNFS). Returns the per-image outcome + reason; the caller
    (:func:`run_phase2`) rolls every result into the single end-of-run summary
    e-mail. No per-distro notification is sent here.
    """
    product = product or _product_of(entry)
    name = product.display_name
    series = product.version_series
    ident = _identity(entry)
    family = entry.get("family") or ""
    arch = (entry.get("architecture") or entry.get("arch") or "").lower()
    label = entry.get("distro_label", "")
    logger.info("[%s] Phase 2 start for %s (family=%s, arch=%s)",
                label or "?", name, family or "?", arch or "?")

    # A re-check of an already-validated distro must never DOWNGRADE it: a
    # transient prod hiccup (repo momentarily unlistable, package index blip)
    # would otherwise flip a good distro to known_unsupported -- and, being
    # terminal, it would then be skipped forever. So when the row is
    # known_supported, Gate 1/2 failures keep it as-is; only Gate 3 finding a
    # NEWER package re-validates it. The supported state arrives under different
    # keys per input path: ``_db_state`` (enrich re-feed), ``validated``
    # (--from-db rows), ``validation_status`` (Phase 1 artifact) -- honour all.
    protect_supported = KNOWN_SUPPORTED in (
        entry.get("_db_state"), entry.get("validated"), entry.get("validation_status")
    )

    # Gate 1: prod repo exists?
    g1 = gate1_repo_exists(entry, prod, product)
    if not g1.passed:
        if protect_supported:
            logger.info("[%s] re-check: prod repo not resolvable now -> keeping known_supported (no downgrade)",
                        label or "?")
            return Phase2Result("trusted", reason="re-check skipped (prod repo not resolvable); kept known_supported")
        reason = "prod repo is missing"
        logger.info("[%s] Gate 1 FAIL (%s: %s) -> known_unsupported",
                    label or "?", g1.reason, g1.details)
        _set_state(db, ident, KNOWN_UNSUPPORTED, product, reason=reason, verdict_source=GATE_VERDICT)
        return Phase2Result("known_unsupported", reason=reason)

    distro, version = g1.segment, g1.resolved_version
    logger.info("[%s] Gate 1 PASS -> prod repo /%s/%s/prod/", label or "?", distro, version)

    # Gate 2: is a package for this arch published in the tracked series?
    want_arch = pmc_packages.normalize_arch(arch, family)
    files = _list_packages(prod, distro, version, family, product)
    arch_files = _in_series_files(files, family, product, want_arch)
    logger.info("[%s] Gate 2: %d %s file(s) listed, %d match arch=%s in %s.x series",
                label or "?", len(files), product.pmc_package, len(arch_files), want_arch, series)
    if not arch_files:
        label = entry.get("distro_label", "")
        if protect_supported:
            logger.info("[%s] re-check: no newer %s.x package on prod (arch=%s) -> keeping known_supported",
                        label or "?", series, want_arch)
            return Phase2Result("trusted", reason="re-check: no newer package on prod; kept known_supported")
        # (a) the distro is outside the package's support matrix -> terminal.
        if not _supported_for(entry, product):
            reason = f"repo is found but packages are not found because distro is not supported by {name}"
            logger.info("[%s] Gate 2 FAIL: no %s.x package (arch=%s) + distro NOT in support set -> known_unsupported",
                        label or "?", series, want_arch)
            _set_state(db, ident, KNOWN_UNSUPPORTED, product, reason=reason, verdict_source=GATE_VERDICT)
            return Phase2Result("known_unsupported", reason=reason)
        # A package with no support CSV: the distro is in its matrix, so the
        # build is simply not published yet.
        if not product.support_matrix_url:
            reason = (
                f"no {product.pmc_package} {series}.x package for {want_arch} on prod "
                f"/{distro}/{version}/; publish it and re-invoke Phase 2"
            )
            logger.info("[%s] Gate 2 FAIL: no package but distro IS in the %s matrix -> pending_publish (e-mail flag; DB known_unsupported)",
                        label or "?", name)
            _set_state(db, ident, KNOWN_UNSUPPORTED, product, reason=reason, verdict_source=GATE_VERDICT)
            return Phase2Result("pending_publish", reason=reason)
        # (b) supported distro already listed in the package's CSV (AzNFS:
        # AZNFS-mount/packages.csv) -> the csv does not need a change; a human
        # just needs to publish the package. validation_state stays
        # known_unsupported (only 3 states are used: known_supported /
        # known_unsupported / unknown); the email still flags it as
        # pending_publish so a human knows to publish + re-invoke.
        if _csv_mentions(label, product):
            reason = (
                "no AzNFS packages found on prod and packages.csv does not "
                "require modification; publish packages manually and re-invoke Phase 2"
            )
            logger.info("[%s] Gate 2 FAIL: no package but distro IS in packages.csv -> pending_publish (e-mail flag; DB known_unsupported)",
                        label or "?")
            _set_state(db, ident, KNOWN_UNSUPPORTED, product, reason=reason, verdict_source=GATE_VERDICT)
            return Phase2Result("pending_publish", reason=reason)
        # (c) supported distro MISSING from packages.csv -> needs a csv/code
        # change first; mark known_unsupported until that branch is built.
        reason = "team must update packages.csv + push branch + re-invoke Phase 2 with the new branch"
        logger.info("[%s] Gate 2 FAIL: no package + distro MISSING from packages.csv -> known_unsupported",
                    label or "?")
        _set_state(db, ident, KNOWN_UNSUPPORTED, product, reason=reason, verdict_source=GATE_VERDICT)
        return Phase2Result("known_unsupported", reason=reason)

    logger.info("[%s] Gate 2 PASS -> %d %s.x package(s) published for arch=%s",
                label or "?", len(arch_files), series, want_arch)
    missing = _missing_build(files, arch_files, family, want_arch, product)
    if missing:
        logger.info("[%s] Gate 2: %s", label or "?", missing)

    # Gate 3: validation needed? Latest-PUBLISHED 0.3.x package vs what Phase 3
    # last validated. Publication order, not version order: 0.3.49 shipped after
    # 0.3.459, so a numeric max would keep validating a superseded build.
    best = max(arch_files,
               key=lambda f: _publish_key(prod, distro, version, family, f, product))
    p = pmc_packages.version_from_filename(best, product)
    v_last = (entry.get("last_validated_version") or "").strip()
    v_regressed = (entry.get("last_regressed_version") or "").strip()

    # A CHANGED package needs validating, not just a numerically greater one --
    # the newest publication can carry a lower version than the last validated.
    is_newer = (not v_last) or p != v_last
    # A version already known to regress on THIS supported distro is NOT re-tested
    # (it would just fail + re-alert every run); a strictly newer package supersedes
    # the marker and IS validated -> auto-recovery. Gate this on the supported state
    # so a RESET row that still carries a stale marker is NOT trusted into
    # known_supported without a LISA run.
    known_bad = protect_supported and bool(v_regressed) and (
        pmc_packages.version_tuple(p) == pmc_packages.version_tuple(v_regressed)
    )
    # Even when the package is unchanged, re-validate a supported distro whose
    # marketplace IMAGE has drifted (rate-limited) so OS rebuilds get re-checked.
    image_drift = _image_needs_revalidation(entry)
    if known_bad or (not is_newer and not image_drift):
        cur_img = (entry.get("version") or "").strip()
        v_img_last = (entry.get("last_validated_image_version") or "").strip()
        if known_bad:
            why = f"known regression v{p}, awaiting a newer fix"
        elif v_img_last and cur_img and cur_img != v_img_last:
            why = (f"prod v{p} == last-validated v{v_last}; image changed "
                   f"({v_img_last} -> {cur_img}) but re-validation not due yet")
        else:
            why = f"prod v{p} == last-validated v{v_last}, image unchanged"
        logger.info("[%s] Gate 3: %s -> known_supported (trusted, no LISA run)", label or "?", why)
        _set_state(db, ident, KNOWN_SUPPORTED, product, reason="", verdict_source=GATE_VERDICT)
        return Phase2Result("trusted", reason=f"no re-validation needed (v{p})",
                            missing_build=missing)

    package_url = getattr(prod, "package_url", None)
    download_url = None
    if callable(package_url):
        download_url = (package_url(distro, version, family, best) if product.is_legacy
                        else package_url(distro, version, family, best, product=product))
    lisa_job = _make_lisa_job(entry, distro, version, family, best, p, product, download_url)
    # Emit the LISA job WITHOUT changing validation_state: it stays whatever it
    # was (unknown for a fresh distro). Phase 3 sets known_supported/-unsupported
    # on its verdict. Only 3 states ever persist.
    if not v_last:
        detail = "first validation"
    elif is_newer:
        detail = f"newer than last-validated v{v_last}"
    else:
        detail = f"image drift (pkg v{p} unchanged, new image {entry.get('version')})"
    logger.info("[%s] Gate 3: %s -> emit LISA job (hand off to Phase 3)", label or "?", detail)
    reason = f"validate v{p} ({detail})"
    return Phase2Result("to_phase3", reason=reason, lisa_job=lisa_job, missing_build=missing)


def _csv_mentions(label: str, product: "products.Product") -> bool:
    # AzNFS keeps the original one-argument call (tests replace this function).
    if product.is_legacy:
        return _packages_csv_mentions_distro(label)
    return _packages_csv_mentions_distro(label, product.support_matrix_url)


def _job_key(job: dict) -> tuple:
    """What makes two LISA jobs the same test.

    Normally the package URL. A package installed on every RHEL minor from the
    major's pocket (``rhel_pocket: major``) shares one URL across 9.6, 9.7, ...,
    so the distro label is part of the key -- otherwise only one minor would ever
    be tested.
    """
    name = job.get("product") or products.LEGACY
    url = job.get("package_url") or job.get("aznfs_package_url", "")
    try:
        per_label = products.get(name).rhel_pocket == "major"
    except KeyError:
        per_label = False
    return (name, url, job.get("distro_label") or "") if per_label else (name, url)


def _dedup_jobs_by_url(jobs: list[dict]) -> list[dict]:
    """One LISA job per distinct package URL (see ``_job_key``), keeping the newest image.

    Many marketplace SKUs of the same OS release (e.g. RHEL 9.0 .. 9.8, or
    Rocky 8.x) all resolve to the SAME prod package URL (rhel/9, rocky/8,
    ...). Phase 3 only needs to validate that package once per architecture, so
    collapse them to the entry with the latest marketplace ``version`` -- a
    deterministic pick that also validates the freshest image. The result is a
    list whose keys are all distinct.
    """
    best: dict[tuple, dict] = {}
    for j in jobs:
        key = _job_key(j)
        cur = best.get(key)
        if cur is None or pmc_packages.version_tuple(j.get("version", "")) > pmc_packages.version_tuple(cur.get("version", "")):
            best[key] = j
    return sorted(best.values(), key=lambda j: (j.get("product") or products.LEGACY,
                                               j.get("distro_label") or "", j.get("arch") or ""))


def _dedup_label_arch(rows: list[dict]) -> list[dict]:
    """Collapse rows to one per (package, distro_label, arch), keeping the first reason.

    A distro that shows up under many SKUs of the same release+architecture
    should appear ONCE in the summary; different architectures stay separate
    rows (that is why the tables carry an ``arch`` column).
    """
    seen: dict[tuple[str, str, str], dict] = {}
    for r in rows:
        key = (r.get("product") or "", r.get("label") or "", r.get("arch") or "")
        if key not in seen:
            seen[key] = r
    return sorted(seen.values(), key=lambda r: (r.get("product") or "", r.get("label") or "",
                                                r.get("arch") or ""))


def _send_summaries(notifier: NotifierLike, processed: dict[str, int],
                    to_phase3: list[dict], trusted: list[dict],
                    pending_publish: list[dict], unsupported: list[dict],
                    errors: list[tuple[str, str, str]]) -> None:
    """One summary e-mail per package, each with only that package's rows.

    Like Phase 1 (which stays silent when no new distro is found), a package's
    summary is only sent when it has something ACTIONABLE to report. The daily
    known_supported re-check produces a big ``trusted`` bucket every run, so
    trusted-only (nothing newer shipped) is NOT worth an e-mail -- it would be
    daily noise. Mail only on to_phase3 / pending_publish / unsupported / errors.
    """
    legacy = products.get().display_name
    names = list(dict.fromkeys(
        [p.display_name for p in products.enabled()] + list(processed)))

    def mine(rows: list[dict], name: str) -> list[dict]:
        return [r for r in rows if (r.get("product") or legacy) == name]

    for name in names:
        bucket = {
            "to_phase3": mine(to_phase3, name),
            "trusted": mine(trusted, name),
            "pending_publish": mine(pending_publish, name),
            "unsupported": mine(unsupported, name),
            "errors": [(label, reason) for pkg, label, reason in errors if pkg == name],
        }
        if not (bucket["to_phase3"] or bucket["pending_publish"]
                or bucket["unsupported"] or bucket["errors"]):
            if processed.get(name):
                logger.info("Phase 2 (%s): nothing actionable (only trusted / nothing "
                            "newer); skipping summary e-mail.", name)
            continue
        # AzNFS keeps the original call shape (see _list_packages).
        extra = {} if name == legacy else {"package": name}
        notifier.notify_summary(processed=processed.get(name, 0), **bucket, **extra)


def run_phase2(
    entries: list[dict],
    prod: ProdLike,
    db: DbLike,
    notifier: NotifierLike,
    lisa_jobs_path: str | None = None,
) -> list[dict]:
    """Process every image, write the Phase 3 hand-off, and send the summaries.

    The DB side-effect runs once per input image (each SKU row gets its state),
    but the LISA hand-off and the summary tables are de-duplicated: the jobs to
    one entry per distinct prod package URL (latest image wins) and the report
    buckets to one row per (distro_label, architecture).

    One summary e-mail per package, so each package's owners read only theirs.
    """
    raw_jobs: list[dict] = []
    unsupported: list[dict] = []
    pending_publish: list[dict] = []
    trusted: list[dict] = []
    # (package display name, label, reason)
    errors: list[tuple[str, str, str]] = []
    processed: dict[str, int] = {}

    for e in entries:
        label = e.get("distro_label", "?")
        arch = e.get("architecture") or e.get("arch") or ""
        try:
            product = _product_of(e)
        except KeyError as exc:
            errors.append((products.get().display_name, label,
                           f"unknown package {e.get('_product')!r}: {exc}"))
            continue
        shown = product.display_name
        processed[shown] = processed.get(shown, 0) + 1
        try:
            result = process_entry(e, prod, db, product)
        except pmc_packages.ProbeError as exc:
            # PMC unreachable proves nothing: leave the stored verdict alone and
            # only flag the row, so exactly these are retried on the next run.
            logger.warning("PMC unreachable while checking %s for %s: %s", label, shown, exc)
            try:
                if product.is_legacy:
                    db.mark_probe_failed(_identity(e))
                else:
                    db.mark_probe_failed(_identity(e), product=product.name)
            except Exception:  # pragma: no cover - marking is best-effort
                logger.exception("Could not flag %s for retry", label)
            errors.append((shown, label, f"PMC unreachable, verdict left unchanged: {exc}"))
            continue
        except Exception as exc:  # one image's failure never aborts the run
            logger.exception("Unexpected error processing %s for %s", label, shown)
            errors.append((shown, label, f"orchestrator error (will retry next run): {exc}"))
            continue

        row = {"label": label, "arch": arch, "product": shown}
        if result.outcome == "known_unsupported":
            unsupported.append({**row, "reason": result.reason})
        elif result.outcome == "pending_publish":
            pending_publish.append({**row, "reason": result.reason})
        elif result.outcome == "trusted":
            trusted.append(row)
        elif result.lisa_job:  # to_phase3
            raw_jobs.append(result.lisa_job)
        if result.missing_build:
            pending_publish.append({**row, "reason": result.missing_build})

    lisa_jobs = _dedup_jobs_by_url(raw_jobs)
    to_phase3 = [
        {"label": j.get("distro_label"), "arch": j.get("arch"),
         "url": j.get("package_url") or j.get("aznfs_package_url"),
         "product": products.get(j.get("product")).display_name}
        for j in lisa_jobs
    ]
    trusted = _dedup_label_arch(trusted)
    pending_publish = _dedup_label_arch(pending_publish)
    unsupported = _dedup_label_arch(unsupported)

    if lisa_jobs_path:
        write_lisa_jobs(lisa_jobs, lisa_jobs_path)
    _send_summaries(notifier, processed, to_phase3, trusted, pending_publish,
                    unsupported, errors)
    logger.info(
        "Phase 2: %d processed | %d to-phase3 | %d trusted | %d pending-publish | %d known_unsupported | %d errors",
        len(entries), len(to_phase3), len(trusted), len(pending_publish), len(unsupported), len(errors),
    )
    return lisa_jobs

