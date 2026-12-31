"""Read-only client for the PUBLIC PMC prod content server.

Phase 2 runs against ``packages.microsoft.com`` only (no PMC API, no tux-dev,
no corp proxy). PMC prod is *version-indexed*::

    https://packages.microsoft.com/<distro>/<version>/prod/

so the image's ``distro_label`` ("Ubuntu 22.04", "RHEL 9.0") maps straight to a
URL with no codename (jammy/noble) lookup. An ``x`` / ``x.0`` release is served
at both ``<major>`` and ``<major>.0``; every other release resolves only to
itself, so rhel/8.1 never falls back to rhel/8.

Package directory layout (anonymous HTTP, autoindex pages), per package <pkg>
(see scripts/products.yaml):
  apt: {base}/<distro>/<version>/prod/pool/main/<p>/<pkg>/  -> <pkg>_<ver>_<arch>.deb
  yum: {base}/<distro>/<version>/prod/Packages/<p>/         -> <pkg>-<ver>-<rel>[.<dist>].<arch>.rpm
where <p> is the package name's first letter. Every helper takes an optional
``product`` (a ``products.Product``); ``None`` means AzNFS, the package the
pipeline was built for.

Deliberately dumb: no gate logic lives here (tests inject a fake exposing the
same ``resolve_repo`` / ``list_packages`` surface).
"""
from __future__ import annotations

import functools
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yaml

import products

logger = logging.getLogger(__name__)

# ``or`` (not the get-default) so an env var that is SET BUT EMPTY -- which is
# how an unset GitHub Actions repo variable arrives, e.g. PROD_REPO_BASE: '' --
# falls back to the default instead of yielding an empty base URL.
PROD_BASE = (os.environ.get("PROD_REPO_BASE") or "https://packages.microsoft.com").rstrip("/")

_MAP_PATH = Path(__file__).with_name("distro_map.yaml")

# Hyperlinks in a directory autoindex page, e.g. href="aznfs_0.3.2_amd64.deb".
_HREF_RE = re.compile(r"""href=["']([^"'?]+)["']""", re.IGNORECASE)
# Same anchor plus the autoindex's date column: `</a>   03-Sep-2026 17:58  9.0 MB`.
_INDEX_ENTRY_RE = re.compile(
    r"""href=["']([^"'?]+)["'][^>]*>.*?</a>\s+"""
    r"(\d{2}-[A-Za-z]{3}-\d{4}\s+\d{2}:\d{2})",
    re.IGNORECASE,
)
_VER_RE = re.compile(r"(\d+)(?:\.(\d+))?")

_INDEX_TIME_RE = re.compile(r"(\d{2})-([A-Za-z]{3})-(\d{4})\s+(\d{2}):(\d{2})$")
_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


def _parse_index_time(stamp: str) -> datetime | None:
    """Parse an autoindex date like ``03-Sep-2026 17:58`` as UTC.

    Month names are matched against an explicit table rather than ``%b``, which
    is locale-dependent: under a non-English LC_TIME every PMC timestamp would
    silently fail to parse and ordering would quietly fall back to version order.
    """
    m = _INDEX_TIME_RE.match((stamp or "").strip())
    if not m:
        return None
    month = _MONTHS.get(m.group(2).lower())
    if month is None:
        return None
    try:
        return datetime(int(m.group(3)), month, int(m.group(1)),
                        int(m.group(4)), int(m.group(5)), tzinfo=timezone.utc)
    except ValueError:  # e.g. 31-Feb
        return None


def _is_yum(family: str) -> bool:
    return (family or "").strip().lower() in {"yum", "rpm", "dnf"}


def _product(product) -> "products.Product":
    return product if isinstance(product, products.Product) else products.get(product)


@functools.lru_cache(maxsize=None)
def _name_res(pkg: str, scheme: str) -> tuple[re.Pattern, re.Pattern, re.Pattern, re.Pattern]:
    """(file-name filter, version, deb arch, rpm arch) regexes for one package.

    The filter wants the package name followed by a version, so ``aznfs`` and
    ``azfilesauth`` sharing yum's ``Packages/a/`` never pick up each other's
    files, nor a ``<pkg>-debuginfo``.
    """
    p = re.escape(pkg)
    if scheme == "version_release":
        # azfilesauth_1.0-12_amd64.deb / azfilesauth-1.0-12.el9.x86_64.rpm -> 1.0-12
        version = re.compile(rf"{p}[_-]v?([0-9]+(?:\.[0-9]+)*-[0-9]+)(?=[._])")
    else:
        # aznfs_0.3.2_amd64.deb / aznfs-0.3.458-1.x86_64.rpm -> 0.3.2 / 0.3.458
        version = re.compile(rf"{p}[_-]v?([0-9]+(?:\.[0-9]+)*)")
    return (re.compile(rf"{p}[_-]v?[0-9]", re.IGNORECASE), version,
            re.compile(rf"{p}_[^_]+_([a-z0-9]+)\.deb$"),
            re.compile(rf"{p}-.+\.([a-z0-9_]+)\.rpm$"))


# ---------------------------------------------------------------------------
# distro_label / publisher -> PMC <distro> path segment + index kind
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def _load_map(path: str = str(_MAP_PATH)) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except FileNotFoundError:  # pragma: no cover - config is shipped with the repo
        return {}


def distro_segment(distro_label: str, publisher: str = "") -> str | None:
    """PMC ``<distro>`` path segment for an image (e.g. "Ubuntu 22.04" -> "ubuntu").

    A ``distro_label`` keyword match wins first (so openSUSE/Alma/Rocky resolve
    regardless of the marketplace publisher); otherwise fall back to the
    publisher map. Returns ``None`` when nothing matches (unmapped distro).
    """
    cfg = _load_map()
    s = (distro_label or "").strip().lower()
    for entry in cfg.get("labels", []):
        if len(entry) >= 2 and entry[0] and str(entry[0]).lower() in s:
            return str(entry[1])
    pub = (publisher or "").strip().lower()
    rule = cfg.get("publishers", {}).get(pub)
    if rule:
        return rule.get("distro")
    return None


def index_kind(distro_label: str, publisher: str = "", family: str = "") -> str:
    """Package index kind ('apt'|'yum'). The image's ``family`` wins when set."""
    if family:
        return "yum" if _is_yum(family) else "apt"
    cfg = _load_map()
    s = (distro_label or "").strip().lower()
    for entry in cfg.get("labels", []):
        if len(entry) >= 3 and entry[0] and str(entry[0]).lower() in s:
            return str(entry[2])
    rule = cfg.get("publishers", {}).get((publisher or "").strip().lower())
    return (rule or {}).get("index", "apt")


def version_candidates(distro_label: str, fallback_version: str = "",
                       major_only: bool = False) -> list[str]:
    """Ordered PMC version segments to try for a distro_label.

    An ``x`` / ``x.0`` release is served at both paths -- rhel/8 and rhel/8.0 are
    the same pocket -- so both are tried. Every other release is tried only as
    itself: rhel/8.1 must never resolve to rhel/8, and ubuntu/22.04 must never
    resolve to ubuntu/22, because those are different releases.

    ``major_only`` is for a package published once per major and installed on
    every minor from it (azfilesauth on RHEL 9.6 installs from rhel/9): every
    minor then tries the ``x`` / ``x.0`` pair.

    Falls back to the marketplace ``version`` when the label has no number.
    """
    m = _VER_RE.search(distro_label or "") or _VER_RE.search(fallback_version or "")
    if not m:
        return []
    major, minor = m.group(1), m.group(2)
    if major_only or minor is None or minor == "0":
        return [major, f"{major}.0"]
    return [f"{major}.{minor}"]


def uses_major_pocket(segment: str, product=None) -> bool:
    """True when ``product`` installs every RHEL minor from the major's pocket."""
    return segment == "rhel" and _product(product).rhel_pocket == "major"


# ---------------------------------------------------------------------------
# PMC prod URL builders
# ---------------------------------------------------------------------------
def repo_base_url(distro: str, version: str, base: str = PROD_BASE) -> str:
    """The prod pocket root, e.g. .../ubuntu/22.04/prod/ . A 200 here == repo exists."""
    return f"{base.rstrip('/')}/{distro}/{version}/prod/"


def package_dir_url(distro: str, version: str, family: str, base: str = PROD_BASE,
                    product=None) -> str:
    """The flat-layout directory whose autoindex lists ``product``'s packages."""
    pkg = _product(product).pmc_package
    root = repo_base_url(distro, version, base)
    if _is_yum(family):
        return root + f"Packages/{pkg[0]}/"
    return root + f"pool/main/{pkg[0]}/{pkg}/"


def aznfs_dir_url(distro: str, version: str, family: str, base: str = PROD_BASE) -> str:
    """The directory whose autoindex lists the published aznfs packages."""
    return package_dir_url(distro, version, family, base)


# Azure Linux nests by sub-repo AND architecture instead of serving one flat
# Packages/ dir, so its packages live under several paths. Each product lists
# the sub-repos it publishes to (AzNFS: all of them, as which one it will use is
# not yet known); this is the default for a product that names none.
NESTED_SUBREPOS = ("base", "ms-oss", "extended", "cloud-native", "ms-non-oss")
NESTED_ARCHES = ("x86_64", "aarch64")
_NESTED_LAYOUT_DISTROS = frozenset({"azurelinux"})


def package_dir_urls(distro: str, version: str, family: str,
                     base: str = PROD_BASE, product=None) -> list[str]:
    """Every directory that could list ``product``'s packages for this repo.

    One entry for the usual flat layout; for Azure Linux, the sub-repo x arch
    grid. Callers concatenate the listings -- the architecture is recoverable
    from each rpm filename, so nothing is lost by merging them.
    """
    prod = _product(product)
    if distro in _NESTED_LAYOUT_DISTROS:
        root = repo_base_url(distro, version, base)
        letter = prod.pmc_package[0]
        return [f"{root}{sub}/{arch}/Packages/{letter}/"
                for sub in (prod.nested_subrepos or NESTED_SUBREPOS)
                for arch in NESTED_ARCHES]
    return [package_dir_url(distro, version, family, base, prod)]


def aznfs_dir_urls(distro: str, version: str, family: str,
                   base: str = PROD_BASE) -> list[str]:
    """Every directory that could list aznfs packages for this repo."""
    return package_dir_urls(distro, version, family, base)


# ---------------------------------------------------------------------------
# Package filename parsing
# ---------------------------------------------------------------------------
def is_package_file(filename: str, ext: str, product=None) -> bool:
    """True for a ``product`` package file with extension ``ext`` ('.deb'/'.rpm')."""
    prod = _product(product)
    name = filename or ""
    return (bool(_name_res(prod.pmc_package, prod.version_scheme)[0].match(name))
            and name.lower().endswith(ext))


def version_from_filename(filename: str, product=None) -> str:
    """The package version a published filename carries.

    dotted:          'aznfs_0.3.2_amd64.deb' / 'aznfs-0.3.2-1.x86_64.rpm' -> '0.3.2'
    version_release: 'azfilesauth_1.0-12_amd64.deb' /
                     'azfilesauth-1.0-12.el9.x86_64.rpm'                -> '1.0-12'
    """
    prod = _product(product)
    m = _name_res(prod.pmc_package, prod.version_scheme)[1].match(filename or "")
    return m.group(1) if m else ""


def file_arch(filename: str, family: str, product=None) -> str:
    """Architecture token embedded in a published package filename.

    apt: '<pkg>_<ver>_<arch>.deb'                -> amd64|arm64
    yum: '<pkg>-<ver>-<rel>[.<dist>].<arch>.rpm' -> x86_64|aarch64
    """
    prod = _product(product)
    _, _, deb, rpm = _name_res(prod.pmc_package, prod.version_scheme)
    m = (rpm if _is_yum(family) else deb).match(filename or "")
    return m.group(1) if m else ""


def normalize_arch(arch: str, family: str) -> str:
    """Map Phase 1's arch (x86_64|arm64) to the package-format naming."""
    a = (arch or "").strip().lower()
    if _is_yum(family):
        return {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(a, a)
    return {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(a, a)


def version_tuple(version: str) -> tuple[int, ...]:
    """Parse a version into ints for NUMERIC comparison ('0.3.10'->(0,3,10)).

    Prod lists e.g. aznfs-0.3.9 and aznfs-3.0.18 side by side, where a string
    compare would wrongly rank 0.3.9 above 0.3.18 -- always compare with this.
    A release suffix counts too: '1.0-12' -> (1, 0, 12), above '1.0-9'.
    """
    parts: list[int] = []
    for token in re.split(r"[.-]", str(version or "")):
        m = re.match(r"\d+", token.strip())
        parts.append(int(m.group()) if m else 0)
    return tuple(parts)


# AzNFS line under test. PMC prod also carries unrelated 0.0.x/0.1.x/0.2.x/1.x/
# 2.x/3.x aznfs lineages; Phase 2 only ever tracks the 0.3.x series, so every
# published version is filtered through ``in_series`` before the numeric-max
# patch is taken (otherwise the latest would jump to e.g. 3.0.18).
AZNFS_SERIES = "0.3"


def in_series(version: str, series: str = AZNFS_SERIES) -> bool:
    """True when ``version`` is in the tracked series (matches major.minor).

    '0.3.458' and '0.3.9' are in series '0.3'; '3.0.18', '0.2.3' and '1.0.0'
    are not; '1.0-12' is in '1.0'. Comparison is numeric so '0.30.x' never
    masquerades as '0.3'. An empty series accepts every version.
    """
    if not series:
        return bool(version)
    want = version_tuple(series)
    got = version_tuple(version)
    return len(got) >= len(want) and got[: len(want)] == want


class ProbeError(RuntimeError):
    """PMC could not be reached, so absence of a repo/package is NOT proven.

    Raised instead of reporting "missing", which the gates would otherwise
    record as a permanent known_unsupported verdict.
    """


class ProdPackageIndex:
    """Lists a package's filenames published under a PMC prod version path."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: int | None = None,
        session: requests.Session | None = None,
        max_retries: int | None = None,
    ) -> None:
        self.base_url = (base_url or PROD_BASE).rstrip("/")
        # ``or "30"`` guards against HTTP_TIMEOUT being set-but-empty in CI
        # (an unset repo variable arrives as ''), which int('') would reject.
        self.timeout = timeout if timeout is not None else int(os.environ.get("HTTP_TIMEOUT") or "30")
        retries = max_retries if max_retries is not None else int(os.environ.get("HTTP_MAX_RETRIES") or "3")
        self._session = session or self._retrying_session(retries)
        # (distro, version, family, package) -> {filename: autoindex timestamp}.
        # Replaced wholesale on every listing so a repo's cache never outlives
        # what it now serves. Keyed by repo, not URL, because Azure Linux spans
        # several dirs; and by package, because packages share yum's Packages/a/.
        self._published_at: dict[tuple[str, str, str, str], dict[str, datetime]] = {}
        # Same key -> {filename: directory URL it was listed in}, so a download
        # URL points at the sub-repo the file actually lives in.
        self._found_in: dict[tuple[str, str, str, str], dict[str, str]] = {}
        # distro segment -> release dirs PMC lists, used to corroborate a 404.
        self._releases: dict[str, frozenset[str] | None] = {}
        # (distro, version) -> pocket exists. Every package probes the same
        # pockets, so the answer is reused rather than fetched once per package.
        self._pockets: dict[tuple[str, str], bool] = {}

    @staticmethod
    def _retrying_session(max_retries: int) -> requests.Session:
        retry = Retry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        session = requests.Session()
        session.mount("https://", HTTPAdapter(max_retries=retry))
        session.mount("http://", HTTPAdapter(max_retries=retry))
        return session

    def _distro_index(self, distro: str) -> frozenset[str] | None:
        """Release directories PMC lists under ``/<distro>/``, or None if unreadable.

        Cached per distro segment, so this costs one request per distro per run
        and only on the 404 path.
        """
        if distro in self._releases:
            return self._releases[distro]
        url = f"{self.base_url}/{distro}/"
        result: frozenset[str] | None = None
        try:
            resp = self._session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            logger.warning("Could not read %s to confirm a 404: %s", url, exc)
        else:
            if resp.status_code == 404:
                result = frozenset()  # PMC serves nothing at all for this distro
            elif 200 <= resp.status_code < 300:
                names = {h.strip("/").split("/")[-1] for h in _HREF_RE.findall(resp.text)}
                names -= {"", ".", ".."}
                # A 200 with no entries is not a healthy index, so treat it as unread.
                result = frozenset(names) or None
            else:
                logger.warning("GET %s -> HTTP %s while confirming a 404", url, resp.status_code)
        self._releases[distro] = result
        return result

    def _ok(self, url: str, distro: str | None = None) -> bool:
        """True when the pocket exists, False only when PMC says 404.

        Any other non-2xx (403 from a WAF, 401, an un-retried 5xx) proves nothing
        about whether the repo exists, so it raises rather than reporting absence
        -- reporting absence is what recorded permanent verdicts from outages.

        A 404 is corroborated against ``/<distro>/``: a healthy parent index means
        PMC really is serving content and the 404 is a true absence. If the parent
        cannot be read, the 404 could be an edge returning a synthetic one during
        an outage, so it is not trusted either.
        """
        try:
            resp = self._session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProbeError(f"GET {url} failed: {exc}") from exc
        logger.debug("Gate 1 probe: GET %s -> HTTP %s", url, resp.status_code)
        if 200 <= resp.status_code < 300:
            return True
        if resp.status_code == 404:
            if distro is not None and self._distro_index(distro) is None:
                raise ProbeError(
                    f"GET {url} -> HTTP 404, but /{distro}/ could not be read to "
                    f"confirm it; treating the absence as unproven")
            return False
        raise ProbeError(f"GET {url} -> HTTP {resp.status_code}")

    def resolve_repo(self, distro: str, candidates: list[str], family: str = "") -> str | None:
        """Return the first ``candidates`` version whose prod pocket exists (200).

        This is the "does a prod repo exist for this distro release?" check;
        ``family`` is unused for the existence probe but accepted for symmetry.
        Returns the resolved version string, or ``None`` when none exist.
        """
        for version in candidates:
            key = (distro, version)
            if key not in self._pockets:
                self._pockets[key] = self._ok(repo_base_url(distro, version, self.base_url), distro)
            if self._pockets[key]:
                logger.debug("resolve_repo(%s): matched version %s of candidates %s",
                             distro, version, candidates)
                return version
        logger.debug("resolve_repo(%s): no prod pocket for any of %s", distro, candidates)
        return None

    def list_packages(self, distro: str, version: str, family: str,
                      product=None) -> list[str]:
        """``product``'s filenames published under this prod path (may be empty)."""
        prod = _product(product)
        key = (distro, version, family, prod.name)
        # Drop the previous listing's timestamps up front so NO exit path -- 404,
        # network error, a 5xx -- can leave stale ones behind.
        self._published_at.pop(key, None)
        self._found_in.pop(key, None)
        ext = ".rpm" if _is_yum(family) else ".deb"
        names: list[str] = []
        stamps: dict[str, datetime] = {}
        found_in: dict[str, str] = {}
        for url in package_dir_urls(distro, version, family, self.base_url, prod):
            listed = self._read_index(url, ext, stamps, prod)
            names.extend(listed)
            for name in listed:
                found_in.setdefault(name, url)
        self._published_at[key] = stamps
        self._found_in[key] = found_in
        return names

    def package_url(self, distro: str, version: str, family: str, filename: str,
                    product=None) -> str:
        """Download URL of a file ``list_packages`` returned for this repo."""
        prod = _product(product)
        directory = self._found_in.get((distro, version, family, prod.name), {}).get(filename)
        return (directory or package_dir_url(distro, version, family, self.base_url, prod)) + filename

    def _read_index(self, url: str, ext: str, stamps: dict[str, datetime],
                    product=None) -> list[str]:
        """Package filenames in one autoindex, recording their publication times."""
        try:
            resp = self._session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProbeError(f"GET {url} failed: {exc}") from exc
        if resp.status_code == 404:
            logger.debug("Gate 2 listing: GET %s -> HTTP 404 (no package dir)", url)
            return []
        if not (200 <= resp.status_code < 300):
            raise ProbeError(f"GET {url} -> HTTP {resp.status_code}")
        for href, stamp in _INDEX_ENTRY_RE.findall(resp.text):
            name = href.split("/")[-1].split("?")[0]
            published = _parse_index_time(stamp)
            if published is None:
                logger.debug("Unparseable PMC timestamp %r for %s", stamp, name)
            else:
                stamps[name] = published
        names = []
        for href in _HREF_RE.findall(resp.text):
            name = href.split("/")[-1].split("?")[0]
            if is_package_file(name, ext, product):
                names.append(name)
        logger.debug("Gate 2 listing: GET %s -> HTTP %s, %d %s%s file(s)",
                     url, resp.status_code, len(names), _product(product).pmc_package, ext)
        return names

    def published_at(self, distro: str, version: str, family: str,
                     filename: str, product=None) -> datetime | None:
        """When PMC published ``filename``, or None if the index gave no date.

        Only meaningful after ``list_packages`` has read that repo; the autoindex
        is the only place PMC exposes a publication time.
        """
        key = (distro, version, family, _product(product).name)
        return self._published_at.get(key, {}).get(filename)

    def ping(self) -> bool:
        """Lightweight reachability probe (used by pre-flight if wired)."""
        try:
            resp = self._session.get(f"{self.base_url}/", timeout=self.timeout)
            return resp.ok or resp.status_code in (401, 403)
        except requests.RequestException as exc:
            logger.error("PMC prod server unreachable: %s", exc)
            return False


def from_env() -> ProdPackageIndex:
    return ProdPackageIndex()
