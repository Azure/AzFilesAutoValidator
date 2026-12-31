"""Which distro releases each validated package targets - the scope rules.

The rules live in ``products.yaml`` (``support``); this module evaluates them.
Phase 1 applies them to its Phase 2 hand-off, so anything outside every
package's matrix is still discovered, stored and reported -- just never
validated, because a missing package there is expected rather than a finding.
Phase 2 then only checks a package against the images that package supports.

The AzNFS-specific names below (``PUBLISH_TARGETS``, ``SUPPORTED_*``) are kept
for the AzNFS matrix, which mirrors the publish targets in AZNFS-mount/packages.csv
minus the EOL CentOS entries.
"""

import re

import products

# Family names used as keys in products.yaml ``support``.
FAMILIES = ("Ubuntu", "Debian", "Azure Linux", "RHEL", "Rocky", "SUSE")


def _targets(rules: dict) -> dict[str, set[str]]:
    return {fam: {str(v) for v in rule}
            for fam, rule in rules.items() if isinstance(rule, list)}


# packages.csv column 1, verbatim, so this can be diffed against the source.
PUBLISH_TARGETS = _targets(products.get(products.LEGACY).support)


def _accepted(targets) -> set[str]:
    """Publish targets plus their bare-major spelling.

    The marketplace labels the same release either way ("RHEL 8" and "RHEL 8.0"
    are both the 8.0 target), so both forms are accepted. A different minor is
    NOT: 8.1 is its own release and AzNFS publishes nothing for it.
    """
    accepted = set()
    for target in targets:
        target = str(target)
        accepted.add(target)
        major, _, minor = target.partition(".")
        if minor == "0":
            accepted.add(major)
    return accepted


def _accepted_versions(family: str) -> set[str]:
    return _accepted(PUBLISH_TARGETS.get(family, ()))


SUPPORTED_UBUNTU = _accepted_versions("Ubuntu")   # {"18.04", ... } exact releases
SUPPORTED_RHEL = _accepted_versions("RHEL")       # {"7", "7.0", "7.3", "8", "8.0", ...}
SUPPORTED_ROCKY = _accepted_versions("Rocky")     # {"8", "8.0", "9", "9.0"}
SUPPORTED_SLES = _accepted_versions("SUSE")       # {"15", "16"}
SUPPORTED_DEBIAN = _accepted_versions("Debian")   # {"13"}
SUPPORTED_AZURELINUX = _accepted_versions("Azure Linux")  # {"3", "3.0", "4", "4.0"}

OUT_OF_MATRIX_REASON = "outside the support matrix of every validated package"


def _label_version(label: str) -> str:
    major, minor = major_minor(label)
    if not major:
        return ""
    return f"{major}.{minor}" if minor else major


def major_minor(label: str) -> tuple[str, str]:
    m = re.search(r"(10|\d+)(?:\.(\d+))?", label or "")
    if not m:
        return "", ""
    return m.group(1), m.group(2) or ""


def family_of(label: str) -> str | None:
    """The products.yaml family a distro label belongs to, or None."""
    s = (label or "").strip().lower()
    if "ubuntu" in s:
        return "Ubuntu"
    if "debian" in s:
        return "Debian"
    if "azure linux" in s or "azurelinux" in s:
        return "Azure Linux"
    if "rhel" in s or "redhat" in s or "red hat" in s:
        return "RHEL"
    if "rocky" in s:
        return "Rocky"
    if "sles" in s or "suse" in s:
        return "SUSE"
    return None


_SP_RE = re.compile(r"(?:^|[^a-z0-9])sp(\d+)(?![0-9])")


def sles_service_pack(image: str = "", sku: str = "") -> int | None:
    """The SLES service pack an offer/SKU names (``sles-15-sp6`` -> 6), else None.

    The distro label drops it ("SLES 15"), so a rule that needs a minimum SP
    reads it from the marketplace names instead.
    """
    m = _SP_RE.search(f"{image} {sku}".lower())
    return int(m.group(1)) if m else None


def _as_product(product) -> "products.Product":
    if isinstance(product, products.Product):
        return product
    return products.get(product)


def _rule_allows(rule, major: str, minor: str, image: str, sku: str) -> bool:
    if isinstance(rule, list):
        ver = f"{major}.{minor}" if minor else major
        return ver in _accepted(rule)
    if not isinstance(rule, dict):
        return False
    spec = rule.get(major, rule.get(str(major)))
    if spec is None:
        return False
    spec = spec or {}
    if "min_minor" in spec and minor and int(minor) < int(spec["min_minor"]):
        return False
    if "min_sp" in spec:
        sp = sles_service_pack(image, sku)
        if sp is None or sp < int(spec["min_sp"]):
            return False
    return True


def is_supported_distro(label: str, product=None, image: str = "", sku: str = "") -> bool:
    """True when ``product`` (default AzNFS) publishes for this distro release.

    A list rule is exact: AzNFS publishes to rhel/8.0, and rhel/8.1 is a
    separate release carrying no AzNFS. A ``min_minor`` rule accepts the bare
    major (the rolling image) and any minor at or above the minimum. A
    ``min_sp`` rule needs the SLES service pack from ``image`` / ``sku``.
    """
    major, minor = major_minor((label or "").strip().lower())
    family = family_of(label)
    if not major or family is None:
        return False
    rule = _as_product(product).support.get(family)
    return rule is not None and _rule_allows(rule, major, minor, image, sku)


def row_supported(row: dict, product=None) -> bool:
    """:func:`is_supported_distro` for an image row (label + offer + SKU)."""
    return is_supported_distro(row.get("distro_label", ""), product,
                               row.get("image") or row.get("offer") or "",
                               row.get("sku", ""))


def supporting_products(row: dict, candidates=None) -> list:
    """The enabled packages (or ``candidates``) whose matrix covers this row."""
    pool = products.enabled() if candidates is None else candidates
    return [p for p in pool if row_supported(row, p)]


def is_supported_by_any(row: dict, candidates=None) -> bool:
    return bool(supporting_products(row, candidates))


# SKU/offer name fragments that make an image harder or impossible to deploy.
# `pro`, `cvm` and friends carry a marketplace PLAN, so the subscription must
# accept terms first -- which this pipeline's identity cannot do. The rest are
# special-purpose builds nobody means to certify against.
DISPREFERRED_SKU_TOKENS: tuple[str, ...] = (
    "pro", "cvm", "confidential", "minimal", "cis", "fips", "byos", "raw", "daily",
)


def deployability_penalty(image: str, sku: str) -> int:
    """How many awkward markers an image carries -- lower is more deployable.

    Token-aware, so `pro` matches `ubuntu-pro` and `pro-server` but not a name
    that merely contains those letters.
    """
    tokens = set(re.split(r"[^a-z0-9]+", f"{image} {sku}".lower()))
    return sum(1 for t in DISPREFERRED_SKU_TOKENS if t in tokens)


def is_preferred_image(row: dict, cur: dict, version_tuple) -> bool:
    """True when ``row`` is a better representative for a (distro, arch) than ``cur``.

    Deployability outranks recency, deliberately: an image whose plan we cannot
    accept produces no result at all, so a slightly older image we can actually
    boot is worth more than the newest one we cannot. Across the tracked fleet
    26 distro/arch pairs have a `pro`/`raw`/`daily` SKU strictly newer than the
    best plain one, so ordering by version first would keep selecting images
    that fail on marketplace terms.

    Then newest version, numerically -- '9.10.2026...' is newer than '9.8.2026...'
    but sorts BELOW it as a string. Then name, because ties are the norm (a
    distro's SKUs are rebuilt together) and without a final tie-break the winner
    came down to DB row order, so the image under test drifted between runs and
    the results looked like regressions.

    ``version_tuple`` is injected because Phase 1 and Phase 2 each have their own
    copy and neither can import the other's.
    """
    row_penalty = deployability_penalty(row.get("image", ""), row.get("sku", ""))
    cur_penalty = deployability_penalty(cur.get("image", ""), cur.get("sku", ""))
    if row_penalty != cur_penalty:
        return row_penalty < cur_penalty

    newer = version_tuple(row.get("version", ""))
    current = version_tuple(cur.get("version", ""))
    if newer != current:
        return newer > current

    return (row.get("image", ""), row.get("sku", "")) < (cur.get("image", ""), cur.get("sku", ""))
