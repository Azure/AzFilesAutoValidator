from __future__ import annotations

from datetime import timezone

import pytest
import requests

import products
from src.phase2.pmc_packages import (
    _parse_index_time,
    aznfs_dir_urls,
    package_dir_urls,
    uses_major_pocket,
    AZNFS_SERIES,
    ProbeError,
    ProdPackageIndex,
    aznfs_dir_url,
    distro_segment,
    file_arch,
    in_series,
    index_kind,
    normalize_arch,
    repo_base_url,
    version_candidates,
    version_from_filename,
    version_tuple,
)

BASE = "https://packages.microsoft.com"


# ---------------------------------------------------------------------------
# Fake HTTP session
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, text: str = "", status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.ok = 200 <= status_code < 300

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"status {self.status_code}")


class _FakeSession:
    """Returns a canned page per URL; ``status`` (default 404) for anything else."""

    def __init__(self, pages: dict[str, _Resp], status: int = 404) -> None:
        self.pages = pages
        self.status = status
        self.requested: list[str] = []

    def get(self, url: str, timeout: int | None = None) -> _Resp:
        self.requested.append(url)
        return self.pages.get(url, _Resp(status_code=self.status))


# Real-shaped yum autoindex page (rhel/9 Packages/a/) with aznfs builds.
YUM_HTML_WITH_AZNFS = """
<a href="../">../</a>
<a href="acl-debuginfo-2.2.53-5.el9.x86_64.rpm">acl-debuginfo-...</a>
<a href="aznfs-0.3.2-1.x86_64.rpm">aznfs-0.3.2-1.x86_64.rpm</a>
<a href="aznfs-0.3.2-1.aarch64.rpm">aznfs-0.3.2-1.aarch64.rpm</a>
"""

# The real autoindex carries a date column, which is the only publication
# time PMC exposes. Note 0.3.49 was published AFTER 0.3.459.
YUM_HTML_DATED = """
<a href="../">../</a>
<a href="./aznfs-0.3.459-1.x86_64.rpm">aznfs-0.3.459-1.x86_64.rpm</a>   02-Sep-2026 07:06  9.0 MB
<a href="./aznfs-0.3.49-1.x86_64.rpm">aznfs-0.3.49-1.x86_64.rpm</a>     02-Sep-2026 14:09  9.0 MB
<a href="./aznfs-0.0.676-1.x86_64.rpm">aznfs-0.0.676-1.x86_64.rpm</a>   06-Feb-2026 11:10  9.0 MB
"""

YUM_HTML_NO_AZNFS = """
<a href="../">../</a>
<a href="acl-debuginfo-2.2.53-5.el9.x86_64.rpm">acl-debuginfo-...</a>
<a href="alsa-lib-1.2.2-2.el9.x86_64.rpm">alsa-lib-...</a>
"""

APT_HTML_WITH_AZNFS = """
<a href="../">../</a>
<a href="aznfs_0.3.2_amd64.deb">aznfs_0.3.2_amd64.deb</a>
<a href="aznfs_0.3.2_arm64.deb">aznfs_0.3.2_arm64.deb</a>
"""


# ---------------------------------------------------------------------------
# distro_label / publisher -> PMC segment + index kind
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("label,publisher,expected", [
    ("Ubuntu 22.04", "Canonical", "ubuntu"),
    ("RHEL 9.8", "RedHat", "rhel"),
    ("openSUSE 15.5", "SUSE", "opensuse"),   # keyword beats the SUSE->sles publisher map
    ("SLES 15", "SUSE", "sles"),
    ("Debian 11", "Debian", "debian"),
    ("", "Canonical", "ubuntu"),             # publisher fallback when label has no keyword
])
def test_distro_segment(label, publisher, expected):
    assert distro_segment(label, publisher) == expected


def test_distro_segment_unmapped_returns_none():
    assert distro_segment("Plan9 4", "BellLabs") is None


@pytest.mark.parametrize("label,publisher,family,expected", [
    ("Ubuntu 22.04", "Canonical", "apt", "apt"),   # family wins
    ("RHEL 9", "RedHat", "", "yum"),               # label keyword
    ("Ubuntu 22.04", "", "", "apt"),
    ("RHEL 9", "RedHat", "apt", "apt"),            # explicit family overrides label
])
def test_index_kind(label, publisher, family, expected):
    assert index_kind(label, publisher, family) == expected


@pytest.mark.parametrize("label,fallback,expected", [
    # Only an x / x.0 release is served at two paths, so only it probes both.
    ("RHEL 10", "", ["10", "10.0"]),
    ("RHEL 9.0", "", ["9", "9.0"]),
    ("Debian 11", "", ["11", "11.0"]),
    # Everything else is its own release and probes itself alone.
    ("Ubuntu 22.04", "", ["22.04"]),
    ("RHEL 9.8", "", ["9.8"]),
    ("RHEL 8.1", "", ["8.1"]),
    ("", "24.04.202506", ["24.04"]),   # fall back to the marketplace version
    ("no-numbers", "also-none", []),
])
def test_version_candidates(label, fallback, expected):
    assert version_candidates(label, fallback) == expected


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------
def test_repo_base_url():
    assert repo_base_url("ubuntu", "22.04", BASE) == f"{BASE}/ubuntu/22.04/prod/"


def test_apt_aznfs_dir_url_uses_pool_main_a_aznfs():
    assert aznfs_dir_url("ubuntu", "22.04", "apt", BASE) == \
        f"{BASE}/ubuntu/22.04/prod/pool/main/a/aznfs/"


def test_yum_aznfs_dir_url_uses_packages_a():
    assert aznfs_dir_url("rhel", "9", "yum", BASE) == \
        f"{BASE}/rhel/9/prod/Packages/a/"


# ---------------------------------------------------------------------------
# Filename parsing
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name,expected", [
    ("aznfs_0.3.2_amd64.deb", "0.3.2"),
    ("aznfs-0.3.2-1.x86_64.rpm", "0.3.2"),
    ("aznfs-3.0.18-1.aarch64.rpm", "3.0.18"),
])
def test_version_from_filename(name, expected):
    assert version_from_filename(name) == expected


@pytest.mark.parametrize("name,family,expected", [
    ("aznfs_0.3.2_amd64.deb", "apt", "amd64"),
    ("aznfs_0.3.2_arm64.deb", "apt", "arm64"),
    ("aznfs-0.3.2-1.x86_64.rpm", "yum", "x86_64"),
    ("aznfs-0.3.2-1.aarch64.rpm", "yum", "aarch64"),
    ("aznfs-0.3.2-1.cm2.x86_64.rpm", "yum", "x86_64"),   # mariner-style extra token
])
def test_file_arch(name, family, expected):
    assert file_arch(name, family) == expected


@pytest.mark.parametrize("arch,family,expected", [
    ("x86_64", "apt", "amd64"),
    ("arm64", "apt", "arm64"),
    ("x86_64", "yum", "x86_64"),
    ("arm64", "yum", "aarch64"),
    ("aarch64", "yum", "aarch64"),
])
def test_normalize_arch(arch, family, expected):
    assert normalize_arch(arch, family) == expected


def test_version_tuple_is_numeric_not_lexical():
    # The whole reason version_tuple exists: 0.3.18 > 0.3.9 numerically, but
    # string compare would rank "0.3.9" higher.
    assert version_tuple("0.3.18") > version_tuple("0.3.9")
    assert version_tuple("3.0.18") > version_tuple("0.3.9")
    assert max(["aznfs_0.3.9_amd64.deb", "aznfs_0.3.18_amd64.deb"],
               key=lambda f: version_tuple(version_from_filename(f))) == "aznfs_0.3.18_amd64.deb"


@pytest.mark.parametrize("version,expected", [
    ("0.3.0", True),
    ("0.3.9", True),
    ("0.3.46", True),
    ("0.3.458", True),     # high patch numbers stay in series
    ("0.2.3", False),
    ("0.0.676", False),
    ("1.0.4", False),
    ("2.1.3", False),
    ("3.0.18", False),     # the lineage that must never be picked
    ("0.30.1", False),     # numeric guard: 0.30 != 0.3
])
def test_in_series_matches_only_0_3_x(version, expected):
    assert in_series(version) is expected
    assert AZNFS_SERIES == "0.3"


# ---------------------------------------------------------------------------
# ProdPackageIndex.resolve_repo  (repo-exists probe with minor->major fallback)
# ---------------------------------------------------------------------------
def test_resolve_repo_returns_first_existing_candidate():
    # rhel/9.8 is 404, rhel/9 is 200 -> resolves to "9" (the real PMC fallback).
    url9 = repo_base_url("rhel", "9", BASE)
    sess = _FakeSession({url9: _Resp("ok")})
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    assert idx.resolve_repo("rhel", ["9.8", "9"], "yum") == "9"
    # The 404 on the minor is corroborated against /rhel/ before it is believed.
    assert sess.requested == [repo_base_url("rhel", "9.8", BASE),
                              f"{BASE}/rhel/", url9]


def test_resolve_repo_none_when_no_candidate_exists():
    sess = _FakeSession({})  # everything 404s
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.resolve_repo("ubuntu", ["27.04", "27"], "apt") is None


# ---------------------------------------------------------------------------
# ProdPackageIndex.list_packages  (package-exists listing)
# ---------------------------------------------------------------------------
def test_list_packages_yum_returns_aznfs_only():
    url = aznfs_dir_url("rhel", "9", "yum", BASE)
    sess = _FakeSession({url: _Resp(YUM_HTML_WITH_AZNFS)})
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.list_packages("rhel", "9", "yum") == [
        "aznfs-0.3.2-1.x86_64.rpm",
        "aznfs-0.3.2-1.aarch64.rpm",
    ]


def test_list_packages_yum_without_aznfs_returns_empty():
    url = aznfs_dir_url("rhel", "9", "yum", BASE)
    sess = _FakeSession({url: _Resp(YUM_HTML_NO_AZNFS)})
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.list_packages("rhel", "9", "yum") == []


def test_list_packages_apt_returns_debs():
    url = aznfs_dir_url("ubuntu", "22.04", "apt", BASE)
    sess = _FakeSession({url: _Resp(APT_HTML_WITH_AZNFS)})
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.list_packages("ubuntu", "22.04", "apt") == [
        "aznfs_0.3.2_amd64.deb",
        "aznfs_0.3.2_arm64.deb",
    ]


def test_list_packages_404_returns_empty():
    # Debian real case: repo exists but pool/main/a/aznfs/ is absent (404).
    sess = _FakeSession({})
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.list_packages("debian", "11", "apt") == []


def test_list_packages_records_publication_times():
    url = aznfs_dir_url("rhel", "9", "yum", BASE)
    idx = ProdPackageIndex(base_url=BASE, session=_FakeSession({url: _Resp(YUM_HTML_DATED)}))
    idx.list_packages("rhel", "9", "yum")

    assert idx.published_at("rhel", "9", "yum", "aznfs-0.3.49-1.x86_64.rpm") > \
           idx.published_at("rhel", "9", "yum", "aznfs-0.3.459-1.x86_64.rpm")


def test_published_at_is_none_when_the_index_has_no_dates():
    url = aznfs_dir_url("rhel", "9", "yum", BASE)
    idx = ProdPackageIndex(base_url=BASE, session=_FakeSession({url: _Resp(YUM_HTML_WITH_AZNFS)}))
    idx.list_packages("rhel", "9", "yum")

    assert idx.published_at("rhel", "9", "yum", "aznfs-0.3.2-1.x86_64.rpm") is None


class _SwitchingSession:
    """Serves a different page for the same URL on each call."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.requested = []

    def get(self, url, timeout=None):
        self.requested.append(url)
        return self.pages.pop(0) if self.pages else _Resp("", 404)


class _ExplodingSession:
    """Every request dies the way a timeout / DNS blip does."""

    def __init__(self):
        self.requested = []

    def get(self, url, timeout=None):
        self.requested.append(url)
        raise requests.ConnectionError("read timed out")


def test_a_relisting_without_dates_clears_the_old_timestamps():
    # If the index stops publishing the date column, the previous run's
    # timestamps must not linger -- ordering has to fall back to version order.
    url = aznfs_dir_url("rhel", "9", "yum", BASE)
    sess = _SwitchingSession([_Resp(YUM_HTML_DATED), _Resp(YUM_HTML_WITH_AZNFS)])
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    idx.list_packages("rhel", "9", "yum")
    assert idx.published_at("rhel", "9", "yum", "aznfs-0.3.49-1.x86_64.rpm") is not None

    idx.list_packages("rhel", "9", "yum")
    assert idx.published_at("rhel", "9", "yum", "aznfs-0.3.49-1.x86_64.rpm") is None


def test_a_vanished_directory_clears_its_timestamps():
    sess = _SwitchingSession([_Resp(YUM_HTML_DATED), _Resp("", 404)])
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    idx.list_packages("rhel", "9", "yum")
    idx.list_packages("rhel", "9", "yum")

    assert idx.published_at("rhel", "9", "yum", "aznfs-0.3.49-1.x86_64.rpm") is None


@pytest.mark.parametrize("stamp,expected", [
    ("03-Sep-2026 17:58", (2026, 9, 3, 17, 58)),
    ("06-Feb-2026 11:10", (2026, 2, 6, 11, 10)),
    ("23-Mar-2025 19:05", (2025, 3, 23, 19, 5)),
    ("31-Dec-2026 00:00", (2026, 12, 31, 0, 0)),
])
def test_index_time_parses_every_month_name(stamp, expected):
    got = _parse_index_time(stamp)
    assert (got.year, got.month, got.day, got.hour, got.minute) == expected
    assert got.tzinfo is timezone.utc


@pytest.mark.parametrize("stamp", ["", "   ", "not-a-date", "3-Sep-2026 17:58",
                                   "31-Feb-2026 10:00", "03-Xxx-2026 17:58",
                                   "03-Sep-2026", "03-Sep-2026 17:58:22"])
def test_index_time_rejects_anything_else(stamp):
    assert _parse_index_time(stamp) is None


def test_all_twelve_month_abbreviations_are_recognised():
    # %b is locale-dependent; the explicit table must cover the whole year.
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    for i, mon in enumerate(months, start=1):
        assert _parse_index_time(f"01-{mon}-2026 00:00").month == i
        assert _parse_index_time(f"01-{mon.upper()}-2026 00:00").month == i


def test_a_failed_listing_clears_the_old_timestamps():
    # A 5xx must not leave the previous run's times behind.
    sess = _SwitchingSession([_Resp(YUM_HTML_DATED), _Resp("", 500)])
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    idx.list_packages("rhel", "9", "yum")
    with pytest.raises(ProbeError):
        idx.list_packages("rhel", "9", "yum")

    assert idx.published_at("rhel", "9", "yum", "aznfs-0.3.49-1.x86_64.rpm") is None


def test_unreachable_pmc_raises_instead_of_reporting_a_missing_repo():
    # Returning "missing" here is what recorded permanent known_unsupported
    # verdicts for distros whose repo existed all along.
    prod = ProdPackageIndex(session=_ExplodingSession())

    with pytest.raises(ProbeError):
        prod.resolve_repo("ubuntu", ["24.04"], "apt")


def test_unreachable_pmc_raises_instead_of_reporting_no_packages():
    prod = ProdPackageIndex(session=_ExplodingSession())

    with pytest.raises(ProbeError):
        prod.list_packages("ubuntu", "24.04", "apt")


def test_http_404_still_means_genuinely_absent():
    prod = ProdPackageIndex(session=_FakeSession({}))

    assert prod.resolve_repo("ubuntu", ["24.04"], "apt") is None
    assert prod.list_packages("ubuntu", "24.04", "apt") == []


def test_default_session_retries_transient_failures():
    retry = ProdPackageIndex()._session.get_adapter("https://").max_retries

    assert retry.total == 3
    assert 503 in retry.status_forcelist


@pytest.mark.parametrize("code", [401, 403, 429, 500, 502, 503])
def test_only_404_is_read_as_absent(code):
    # A WAF block or an un-retried 5xx says nothing about whether the repo
    # exists; reporting "absent" is what wrote permanent verdicts from outages.
    prod = ProdPackageIndex(base_url=BASE, session=_FakeSession({}, status=code))

    with pytest.raises(ProbeError):
        prod.resolve_repo("rhel", ["9"], "yum")
    with pytest.raises(ProbeError):
        prod.list_packages("rhel", "9", "yum")


def test_404_still_means_absent_not_a_probe_failure():
    prod = ProdPackageIndex(base_url=BASE, session=_FakeSession({}))

    assert prod.resolve_repo("rhel", ["9"], "yum") is None
    assert prod.list_packages("rhel", "9", "yum") == []


RHEL_PARENT_INDEX = """
<a href="../">../</a>
<a href="8/">8/</a>
<a href="9/">9/</a>
<a href="10/">10/</a>
"""


def test_a_404_is_believed_when_the_parent_index_is_healthy():
    sess = _FakeSession({f"{BASE}/rhel/": _Resp(RHEL_PARENT_INDEX)})
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    assert idx.resolve_repo("rhel", ["9.6"], "yum") is None


def test_a_404_is_not_believed_when_the_parent_cannot_be_read():
    # An edge serving synthetic 404s during an outage is the one way a network
    # fault can still look like "the repo does not exist".
    class _ParentDown(_FakeSession):
        def get(self, url, timeout=None):
            if url.endswith("/rhel/"):
                raise requests.ConnectionError("read timed out")
            return super().get(url, timeout)

    idx = ProdPackageIndex(base_url=BASE, session=_ParentDown({}))

    with pytest.raises(ProbeError):
        idx.resolve_repo("rhel", ["9.6"], "yum")


def test_a_404_is_not_believed_when_the_parent_index_is_empty():
    sess = _FakeSession({f"{BASE}/rhel/": _Resp("<html>nothing here</html>")})
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    with pytest.raises(ProbeError):
        idx.resolve_repo("rhel", ["9.6"], "yum")


def test_a_404_is_believed_when_the_whole_distro_is_absent():
    # /nosuch/ itself 404s -> PMC genuinely publishes nothing for it.
    idx = ProdPackageIndex(base_url=BASE, session=_FakeSession({}))

    assert idx.resolve_repo("nosuch", ["9"], "yum") is None


def test_the_parent_index_is_read_once_per_distro():
    sess = _FakeSession({f"{BASE}/rhel/": _Resp(RHEL_PARENT_INDEX)})
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    idx.resolve_repo("rhel", ["9.6", "9.7"], "yum")
    idx.resolve_repo("rhel", ["9.8"], "yum")

    assert sess.requested.count(f"{BASE}/rhel/") == 1


AZL_HTML = """
<a href="./aznfs-0.3.460-1.x86_64.rpm">aznfs-0.3.460-1.x86_64.rpm</a>   03-Sep-2026 17:58  9.0 MB
"""
AZL_HTML_ARM = """
<a href="./aznfs-0.3.460-1.aarch64.rpm">aznfs-0.3.460-1.aarch64.rpm</a> 03-Sep-2026 17:59  9.0 MB
"""


def test_azure_linux_expands_to_the_subrepo_and_arch_grid():
    # Azure Linux nests by sub-repo AND arch instead of one flat Packages/ dir.
    urls = aznfs_dir_urls("azurelinux", "3.0", "yum", BASE)

    assert len(urls) == 10
    assert f"{BASE}/azurelinux/3.0/prod/base/x86_64/Packages/a/" in urls
    assert f"{BASE}/azurelinux/3.0/prod/ms-oss/aarch64/Packages/a/" in urls
    # Every other distro keeps the single flat path.
    assert aznfs_dir_urls("rhel", "9", "yum", BASE) == [aznfs_dir_url("rhel", "9", "yum", BASE)]


def test_azure_linux_merges_packages_found_across_subrepos():
    # AzNFS may land in any sub-repo; the arch is recoverable from the filename,
    # so merging the listings loses nothing.
    pages = {
        f"{BASE}/azurelinux/3.0/prod/ms-oss/x86_64/Packages/a/": _Resp(AZL_HTML),
        f"{BASE}/azurelinux/3.0/prod/extended/aarch64/Packages/a/": _Resp(AZL_HTML_ARM),
    }
    idx = ProdPackageIndex(base_url=BASE, session=_FakeSession(pages))

    found = idx.list_packages("azurelinux", "3.0", "yum")

    assert sorted(found) == ["aznfs-0.3.460-1.aarch64.rpm", "aznfs-0.3.460-1.x86_64.rpm"]
    assert idx.published_at("azurelinux", "3.0", "yum", "aznfs-0.3.460-1.x86_64.rpm") is not None


def test_azure_linux_with_no_packages_anywhere_is_empty_not_an_error():
    # Today's real state: every sub-repo resolves but carries no aznfs.
    idx = ProdPackageIndex(base_url=BASE, session=_FakeSession({}))

    assert idx.list_packages("azurelinux", "3.0", "yum") == []


# ---------------------------------------------------------------------------
# azfilesauth: a second package with a version-release scheme
# ---------------------------------------------------------------------------
AFA = products.get("azfilesauth")


@pytest.mark.parametrize("name, family, version, arch", [
    ("azfilesauth_1.0-12_amd64.deb", "apt", "1.0-12", "amd64"),
    ("azfilesauth_1.0-9_arm64.deb", "apt", "1.0-9", "arm64"),
    ("azfilesauth-1.0-12.el9.x86_64.rpm", "yum", "1.0-12", "x86_64"),
    ("azfilesauth-1.0-12.azl3.aarch64.rpm", "yum", "1.0-12", "aarch64"),
    ("azfilesauth-1.0-12.x86_64.rpm", "yum", "1.0-12", "x86_64"),  # SLES: no dist tag
])
def test_azfilesauth_filenames_keep_the_release(name, family, version, arch):
    # Every build is version 1.0; only the release moves. Dropping it would make
    # every build look identical and no new one would ever be validated.
    assert version_from_filename(name, AFA) == version
    assert file_arch(name, family, AFA) == arch


def test_release_numbers_compare_numerically():
    assert version_tuple("1.0-12") > version_tuple("1.0-9") > version_tuple("1.0-1")
    assert in_series("1.0-12", AFA.version_series)
    assert not in_series("1.1-1", AFA.version_series)


def test_packages_sharing_a_yum_dir_only_see_their_own_files():
    page = """
<a href="aznfs-0.3.2-1.x86_64.rpm">aznfs-0.3.2-1.x86_64.rpm</a>
<a href="azfilesauth-1.0-12.el9.x86_64.rpm">azfilesauth-1.0-12.el9.x86_64.rpm</a>
<a href="azfilesauth-debuginfo-1.0-12.el9.x86_64.rpm">debuginfo</a>
"""
    sess = _FakeSession({f"{BASE}/rhel/9/prod/Packages/a/": _Resp(page)})
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.list_packages("rhel", "9", "yum") == ["aznfs-0.3.2-1.x86_64.rpm"]
    assert idx.list_packages("rhel", "9", "yum", AFA) == ["azfilesauth-1.0-12.el9.x86_64.rpm"]


def test_deb_pool_dir_is_named_after_the_package():
    assert package_dir_urls("ubuntu", "22.04", "apt", BASE, AFA) == [
        f"{BASE}/ubuntu/22.04/prod/pool/main/a/azfilesauth/"]


def test_azure_linux_download_url_points_at_the_sub_repo_it_was_listed_in():
    # A flat Packages/a/ URL does not exist on Azure Linux; the job must carry
    # the ms-oss/<arch> directory the file was actually found in.
    x86 = f"{BASE}/azurelinux/3.0/prod/ms-oss/x86_64/Packages/a/"
    sess = _FakeSession({x86: _Resp(
        '<a href="azfilesauth-1.0-12.azl3.x86_64.rpm">x</a>')})
    idx = ProdPackageIndex(base_url=BASE, session=sess)

    files = idx.list_packages("azurelinux", "3.0", "yum", AFA)

    assert files == ["azfilesauth-1.0-12.azl3.x86_64.rpm"]
    assert idx.package_url("azurelinux", "3.0", "yum", files[0], AFA) == x86 + files[0]
    # Only the sub-repo azfilesauth publishes to is searched.
    assert all("/ms-oss/" in u for u in sess.requested)


def test_rhel_minor_uses_the_major_pocket_only_for_packages_that_ask_for_it():
    assert uses_major_pocket("rhel", AFA)
    assert not uses_major_pocket("rhel", products.get("aznfs"))
    assert not uses_major_pocket("ubuntu", AFA)
    assert version_candidates("RHEL 9.6", major_only=True) == ["9", "9.0"]
    assert version_candidates("RHEL 9.6") == ["9.6"]


def test_one_pocket_probe_serves_every_package():
    sess = _FakeSession({f"{BASE}/rhel/9/prod/": _Resp("ok")})
    idx = ProdPackageIndex(base_url=BASE, session=sess)
    assert idx.resolve_repo("rhel", ["9"]) == "9"
    assert idx.resolve_repo("rhel", ["9"]) == "9"
    assert sess.requested.count(f"{BASE}/rhel/9/prod/") == 1
