# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
"""
AzFilesAuth Package Validation Test Suite (Phase 3)
===================================================

Validates the azfilesauth package (Azure Files Authenticator: Kerberos tickets
for Azure Files SMB obtained with a managed identity) on a freshly provisioned
distro VM, following the same tiered plan as the AzNFS suite:

  Tier 1 - Artifact integrity    : signature (rpm) and name/version metadata of
                                   the downloaded package, before install.
  Tier 2 - Install lifecycle     : clean install, reinstall, clean uninstall.
  Tier 3 - Post-install footprint: registered at the expected version, CLI,
                                   refresh daemon, library, config, systemd unit
                                   and Python dependencies all in place.
  Tier 4 - Functional            : get a Kerberos ticket with the VM's system-
                                   assigned managed identity, mount an Azure
                                   Files SMB share with sec=krb5 and do a simple
                                   write/read/delete.
  Tier 5 - Refresh daemon        : run azfilesrefresh under systemd, restart it,
                                   and verify the mount and credential survive.

Grouped into three cases (one VM each):
  * verify_azfilesauth_install_lifecycle -> Tiers 1-3 (no share needed)
  * verify_azfilesauth_smb_mi_mount      -> Tier 4
  * verify_azfilesauth_refresh           -> Tier 5

LISA can neither give its VMs a managed identity nor create an SMB share with
OAuth enabled, so Tiers 4-5 do that Azure setup themselves with the ``az`` CLI
(the runner is already logged in). Any failure of that setup, or a timeout
waiting for the role assignment to take effect, is reported with a
``[Setup: infra]`` message so the driver retries the distro instead of
recording a verdict against it. Teardown failures are only logged: they say
nothing about the package, and scripts/vm_janitor.py sweeps what is left (every
storage account is tagged ``created_by=azfilesauth-phase3``).
"""
import json
import re
import secrets
import shlex
import shutil
import string
import subprocess
import time
from dataclasses import dataclass
from typing import Any, List, Tuple, cast

from assertpy import assert_that, fail

from lisa import (
    Logger,
    RemoteNode,
    SkippedException,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    UnsupportedDistroException,
    simple_requirement,
)
from lisa.environment import Environment
from lisa.operating_system import BSD, SLES, CBLMariner, Redhat, Ubuntu, Windows
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import get_node_context
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.testsuite import TestResult
from lisa.tools import Wget
from lisa.util import LisaException

# =============================================================================
# Module-level configuration
# =============================================================================
PACKAGE_NAME = "azfilesauth"
CLI = "azfilesauthmanager"
REFRESH_BINARY = "/usr/bin/azfilesrefresh"
REFRESH_SERVICE = "azfilesrefresh.service"
CONFIG_FILE = "/etc/azfilesauth/config.yaml"
# The CLI creates this user and stores its uid as USER_UID in CONFIG_FILE; the
# Kerberos ticket lands in that uid's credential cache, so it is the mount cruid.
CREDENTIAL_USER = "azfilesuser"

_MOUNT_POINT = "/mnt/azfilesauth"
_PROBE_FILE = f"{_MOUNT_POINT}/azfilesauth_probe.txt"
_PROBE_CONTENT = "azfilesauth-validation-probe"
# Scratch directory on the test VM for repo-config downloads.
_VM_WORK_DIR = "/var/lib/azfilesauth-validation"

# RHEL and SLES default to KCM/persistent ccaches; azfilesauth needs FILE.
_KRB5_CCACHE_CONF = "/etc/krb5.conf.d/00-azfilesauth.conf"
_KRB5_CCACHE_LINE = "    default_ccache_name = FILE:/tmp/krb5cc_%{uid}"

_ROLE_NAME = "Storage File Data SMB MI Admin"
_RESOURCE_TAG = "created_by=azfilesauth-phase3"
_SHARE_NAME = "azfilesauthshare"
_SHARE_QUOTA_GB = 100

_PMC = "https://packages.microsoft.com"
# PMC signs el10 packages with the 2025 key and everything else with the legacy
# key; Azure Linux packages carry the distro key from /etc/pki/rpm-gpg.
_PMC_KEYS = [f"{_PMC}/keys/microsoft.asc", f"{_PMC}/keys/microsoft-2025.asc"]

_TIME_OUT = 3600
_INSTALL_TIMEOUT = 1800
_REPO_RETRIES = 5
_REPO_RETRY_DELAY = 20
_APT_LOCK_WAIT = "-o DPkg::Lock::Timeout=300"
_AZ_TIMEOUT = 900
_DEFAULT_ROLE_WAIT_SECONDS = 600
_SET_RETRY_DELAY = 30
_ROLE_ASSIGN_RETRIES = 6
_ROLE_ASSIGN_RETRY_DELAY = 20
_MOUNT_RETRIES = 3
_MOUNT_RETRY_DELAY = 20
_SERVICE_SETTLE_SECONDS = 15

_INFRA_TAG = "[Setup: infra]"

# `azfilesauthmanager set` output that means the package itself is broken, so
# retrying while the role assignment propagates would only hide the defect.
_SET_NOT_RETRYABLE_RE = re.compile(
    r"Missing Python dependenc|Dependency import error"
    r"|Library libazfilesauth\.so not found|Usage:"
    r"|Error (?:reading|writing) the config file|Failed to create new user"
    r"|Failed to add user|Traceback \(most recent call last\)",
    re.IGNORECASE,
)


class AzFilesAuthInfraError(LisaException):
    """Azure-side setup/teardown failure: the distro could not be tested."""

    def __init__(self, message: str, details: str = "") -> None:
        text = f"{_INFRA_TAG} {message}"
        if details.strip():
            text = f"{text}\n{details.strip()}"
        super().__init__(text)


@dataclass
class _Distro:
    id: str
    version: str
    family: str  # apt | dnf | zypper | tdnf


@dataclass
class _AzureResources:
    subscription_id: str = ""
    resource_group: str = ""
    vm_name: str = ""
    location: str = ""
    principal_id: str = ""
    account_name: str = ""
    account_id: str = ""
    share_name: str = ""
    role_assignment_id: str = ""

    @property
    def host(self) -> str:
        return f"{self.account_name}.file.core.windows.net"

    @property
    def endpoint(self) -> str:
        return f"https://{self.host}"


def _first_error_line(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    for line in lines:
        if line.upper().startswith("ERROR"):
            return line
    return lines[0] if lines else "(no stderr)"


def _az(args: List[str], log: Logger, timeout: int = _AZ_TIMEOUT) -> Any:
    """Run ``az <args> -o json`` on the runner and return the parsed output.

    Raises AzFilesAuthInfraError (with az's stderr) on any failure.
    """
    cmd = ["az", *args, "-o", "json"]
    printable = " ".join(shlex.quote(a) for a in cmd)
    log.info(f"running: {printable}")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AzFilesAuthInfraError(f"'{printable}' could not run: {e}") from e
    if proc.returncode != 0:
        raise AzFilesAuthInfraError(
            f"'az {' '.join(args[:3])}' failed (exit {proc.returncode}): "
            f"{_first_error_line(proc.stderr)}",
            details=proc.stderr,
        )
    out = proc.stdout.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise AzFilesAuthInfraError(
            f"'az {' '.join(args[:3])}' returned non-JSON output: {e}", details=out
        ) from e


def _version_matches(installed: str, expected: str) -> bool:
    """``1.0-12`` matches ``1.0-12`` and ``1.0-12.el9`` but not ``1.0-120``."""
    return bool(re.match(re.escape(expected) + r"(?!\d|\.\d)", installed.strip()))


def _parse_json_list(text: str) -> List[Any]:
    text = text.strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end < start:
            raise
        payload = json.loads(text[start : end + 1])
    return payload if isinstance(payload, list) else []


@TestSuiteMetadata(
    area="storage",
    category="functional",
    description="""
    Validates the azfilesauth package (Azure Files Authenticator) on a new Linux
    distro: artifact integrity, install lifecycle, post-install footprint, an
    SMB mount authenticated with the VM's managed identity, and the
    azfilesrefresh daemon. This is package validation - not a stress workload.
    """,
)
class AzFilesAuthValidation(TestSuite):
    _package_url: str = ""
    _expected_version: str = ""
    _role_wait_seconds: int = _DEFAULT_ROLE_WAIT_SECONDS
    _location_override: str = ""
    # Per-case state (LISA creates a suite instance per case).
    _artifact_verified: bool = False
    _repos_prepared: bool = False

    def before_case(self, log: Logger, **kwargs: Any) -> None:
        variables: dict = kwargs["variables"]
        self._package_url = str(variables.get("package_url", "") or "")
        self._expected_version = str(variables.get("expected_version", "") or "")
        wait = variables.get("azfilesauth_role_wait_seconds", "")
        self._role_wait_seconds = (
            int(wait) if str(wait).strip() else _DEFAULT_ROLE_WAIT_SECONDS
        )
        self._location_override = str(
            variables.get("azfilesauth_location_override", "") or ""
        ).strip()
        self._artifact_verified = False
        self._repos_prepared = False

    # -------------------------------------------------------------------------
    # Test cases
    # -------------------------------------------------------------------------
    @TestCaseMetadata(
        description="""
        Tiers 1-3: artifact integrity, install lifecycle (install, reinstall,
        uninstall) and post-install footprint. No Azure file share is needed.
        """,
        requirement=simple_requirement(
            min_core_count=2,
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
        ),
        timeout=_TIME_OUT,
        use_new_environment=True,
        priority=2,
    )
    def verify_azfilesauth_install_lifecycle(
        self, log: Logger, result: TestResult
    ) -> None:
        _, node = self._get_node(result)
        distro = self._check_supported_distro(node)

        self._install_azfilesauth(node, distro, log)
        self._verify_footprint(node, distro, log)

        log.info("Re-installing azfilesauth to verify idempotency.")
        self._install_azfilesauth(node, distro, log, reinstall=True)
        self._verify_footprint(node, distro, log)

        log.info("Uninstalling azfilesauth.")
        self._uninstall(node, distro)
        assert_that(self._is_installed(node, distro)).described_as(
            "[Tier 2: install] azfilesauth should not be registered after uninstall"
        ).is_false()
        assert_that(
            node.execute(f"test -e /usr/bin/{CLI}", sudo=True, shell=True).exit_code
        ).described_as(
            f"[Tier 2: install] /usr/bin/{CLI} should be gone after uninstall"
        ).is_not_equal_to(0)

    @TestCaseMetadata(
        description="""
        Tier 4: give the VM a system-assigned managed identity with the
        "Storage File Data SMB MI Admin" role on a new SMB-OAuth storage
        account, get a Kerberos ticket with `azfilesauthmanager set --system`,
        mount the share with sec=krb5 and do a simple write/read/delete.
        """,
        requirement=simple_requirement(
            min_core_count=2,
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
        ),
        timeout=_TIME_OUT,
        use_new_environment=True,
        priority=2,
    )
    def verify_azfilesauth_smb_mi_mount(
        self, log: Logger, result: TestResult
    ) -> None:
        environment, node = self._get_node(result)
        distro = self._check_supported_distro(node)

        res = _AzureResources()
        test_failed = False
        try:
            self._provision_azure(node, environment, res, log)
            self._prepare_for_mount(node, distro, log)
            self._set_credential(node, res, log)
            self._assert_credential_listed(node, res, "[Tier 4: auth]")
            self._mount(node, res, log)
            self._simple_io(node, log, "[Tier 4: io]")
            self._unmount(node, "[Tier 4: mount]")
            self._clear_credential(node, res, log)
        except Exception:
            test_failed = True
            raise
        finally:
            self._teardown(node, res, log, test_failed)

    @TestCaseMetadata(
        description="""
        Tier 5: with an SMB share mounted via azfilesauth, run the
        azfilesrefresh daemon under systemd, restart it, and verify it stays
        active, the mount still serves I/O and the credential is still listed.
        """,
        requirement=simple_requirement(
            min_core_count=2,
            supported_platform_type=[AZURE],
            unsupported_os=[BSD, Windows],
        ),
        timeout=_TIME_OUT,
        use_new_environment=True,
        priority=3,
    )
    def verify_azfilesauth_refresh(self, log: Logger, result: TestResult) -> None:
        environment, node = self._get_node(result)
        distro = self._check_supported_distro(node)

        res = _AzureResources()
        test_failed = False
        try:
            self._provision_azure(node, environment, res, log)
            self._prepare_for_mount(node, distro, log)
            self._set_credential(node, res, log)
            self._assert_credential_listed(node, res, "[Tier 4: auth]")
            self._mount(node, res, log)
            self._simple_io(node, log, "[Tier 4: io]")

            tag = "[Tier 5: refresh]"
            enable = node.execute(
                f"systemctl enable --now {REFRESH_SERVICE}", sudo=True, shell=True
            )
            enable.assert_exit_code(
                0, f"{tag} failed to enable/start {REFRESH_SERVICE}", True
            )
            self._assert_service_active(node, tag, "after enable --now")

            log.info(f"Restarting {REFRESH_SERVICE}.")
            restart = node.execute(
                f"systemctl restart {REFRESH_SERVICE}", sudo=True, shell=True
            )
            restart.assert_exit_code(
                0, f"{tag} failed to restart {REFRESH_SERVICE}", True
            )
            self._assert_service_active(node, tag, "after restart")

            self._simple_io(node, log, tag)
            self._assert_credential_listed(node, res, tag)
            self._unmount(node, tag)
        except Exception:
            test_failed = True
            raise
        finally:
            self._teardown(node, res, log, test_failed, stop_refresh=True)

    # -------------------------------------------------------------------------
    # Helpers - environment / distro
    # -------------------------------------------------------------------------
    def _get_node(self, result: TestResult) -> Tuple[Environment, RemoteNode]:
        environment = result.environment
        assert environment, "fail to get environment from test result"
        node = cast(RemoteNode, environment.nodes[0])
        return environment, node

    def _check_supported_distro(self, node: RemoteNode) -> _Distro:
        """Skip (not fail) anything outside azfilesauth's support matrix."""
        info = node.execute(
            '. /etc/os-release && echo "$ID|$VERSION_ID"', shell=True
        ).stdout.strip()
        os_id, _, version = info.partition("|")
        parts = (version.split(".") + ["0", "0"])[:2]
        major = int(parts[0]) if parts[0].isdigit() else -1
        minor = int(parts[1]) if parts[1].isdigit() else -1

        family = ""
        if isinstance(node.os, Ubuntu) and os_id == "ubuntu":
            if version in ("22.04", "24.04"):
                family = "apt"
        elif isinstance(node.os, Redhat) and os_id == "rhel":
            if (major == 9 and minor >= 6) or (major == 10 and minor >= 1):
                family = "dnf"
        elif isinstance(node.os, SLES) and os_id in ("sles", "sles_sap"):
            if major == 15 and minor >= 6:
                family = "zypper"
        elif isinstance(node.os, CBLMariner) and os_id == "azurelinux":
            if major == 3:
                family = "tdnf"
        if not family:
            raise SkippedException(
                UnsupportedDistroException(
                    node.os,
                    "azfilesauth supports Ubuntu 22.04/24.04, RHEL 9.6+/10.1+, "
                    f"SLES 15 SP6+ and Azure Linux 3 (found '{info}')",
                )
            )
        return _Distro(id=os_id, version=version, family=family)

    # -------------------------------------------------------------------------
    # Helpers - Tier 1 (artifact) and Tier 2 (install)
    # -------------------------------------------------------------------------
    def _download_package(self, node: RemoteNode) -> str:
        if not self._package_url:
            fail("[Tier 1: artifact] runbook variable 'package_url' is empty")
        # Wget caches by URL, so repeated calls return the same local path.
        return node.tools[Wget].get(url=self._package_url, sudo=True)

    def _verify_artifact(
        self, node: RemoteNode, distro: _Distro, package_path: str, log: Logger
    ) -> None:
        tag = "[Tier 1: artifact]"
        if distro.family == "apt":
            meta = node.execute(
                f"dpkg-deb -f {package_path} Package Version", sudo=True, shell=True
            )
            meta.assert_exit_code(0, f"{tag} failed to read .deb metadata", True)
            fields = dict(
                (k.strip(), v.strip())
                for k, _, v in (
                    line.partition(":") for line in meta.stdout.splitlines()
                )
            )
            name, version = fields.get("Package", ""), fields.get("Version", "")
            deps = node.execute(
                f"dpkg-deb -f {package_path} Depends", sudo=True, shell=True
            )
            log.info(f"azfilesauth declared dependencies: {deps.stdout.strip()}")
        else:
            for key in _PMC_KEYS:
                node.execute(
                    f"rpm --import {key}", sudo=True, shell=True, timeout=120
                )
            if distro.family == "tdnf":
                node.execute(
                    "for k in /etc/pki/rpm-gpg/*; do "
                    '[ -f "$k" ] && rpm --import "$k"; done; true',
                    sudo=True,
                    shell=True,
                    timeout=120,
                )
            sig = node.execute(f"rpm -K {package_path}", sudo=True, shell=True)
            log.info(f"rpm -K output: {sig.stdout.strip()}")
            sig.assert_exit_code(
                0, f"{tag} rpm signature/digest check failed", True
            )
            meta = node.execute(
                f"rpm -qp --qf '%{{NAME}} %{{VERSION}}-%{{RELEASE}}' {package_path}",
                sudo=True,
                shell=True,
            )
            meta.assert_exit_code(0, f"{tag} failed to read .rpm metadata", True)
            last = (meta.stdout.strip().splitlines() or [""])[-1]
            name, _, version = last.partition(" ")
            deps = node.execute(f"rpm -qpR {package_path}", sudo=True, shell=True)
            log.info(f"azfilesauth declared dependencies:\n{deps.stdout}")

        log.info(f"artifact metadata: name='{name}' version='{version}'")
        assert_that(name).described_as(
            f"{tag} package name in the artifact metadata"
        ).is_equal_to(PACKAGE_NAME)
        if self._expected_version:
            assert_that(_version_matches(version, self._expected_version)).described_as(
                f"{tag} artifact version '{version}' should match expected "
                f"'{self._expected_version}'"
            ).is_true()
        self._artifact_verified = True

    def _install_azfilesauth(
        self, node: RemoteNode, distro: _Distro, log: Logger, reinstall: bool = False
    ) -> None:
        package_path = self._download_package(node)
        if not self._artifact_verified:
            self._verify_artifact(node, distro, package_path, log)
        if not self._repos_prepared:
            self._prepare_repos(node, distro, log)
            self._repos_prepared = True

        # Package signatures were verified in Tier 1 (rpm -K) before these
        # flags relax the package manager's own check of the local file.
        if distro.family == "apt":
            flag = "--reinstall " if reinstall else ""
            command = f"apt-get install -y {_APT_LOCK_WAIT} {flag}{package_path}"
        elif distro.family == "zypper":
            force = "--force " if reinstall else ""
            command = (
                "zypper --non-interactive --gpg-auto-import-keys install "
                f"{force}--allow-unsigned-rpm {package_path}"
            )
        else:
            verb = "reinstall" if reinstall else "install"
            command = f"{distro.family} {verb} -y --nogpgcheck {package_path}"
        result = node.execute(
            command,
            sudo=True,
            shell=True,
            update_envs={"DEBIAN_FRONTEND": "noninteractive"},
            timeout=_INSTALL_TIMEOUT,
        )
        result.assert_exit_code(
            0,
            f"[Tier 2: install] azfilesauth {'re' if reinstall else ''}install "
            f"failed:\n{result.stdout[-2000:]}",
        )
        log.info(f"{'Re-installed' if reinstall else 'Installed'} {package_path}")

    def _prepare_repos(self, node: RemoteNode, distro: _Distro, log: Logger) -> None:
        """Register the Microsoft repo so azfilesauth's dependencies resolve."""
        tag = "[Tier 2: install]"
        if distro.family == "tdnf":
            log.info("Azure Linux: dependencies come from the distro repos.")
            return
        node.execute(f"mkdir -p {_VM_WORK_DIR}", sudo=True, shell=True)
        if distro.family == "apt":
            # A fresh VM may still hold the dpkg/apt locks for cloud-init's
            # first refresh, so both steps are retried.
            url = f"{_PMC}/config/ubuntu/{distro.version}/packages-microsoft-prod.deb"
            self._run_with_retries(
                node,
                f"cd {_VM_WORK_DIR} && curl -sSL -O {url} && "
                f"dpkg -i {_VM_WORK_DIR}/packages-microsoft-prod.deb",
                f"{tag} failed to register the PMC repo",
            )
            self._run_with_retries(
                node,
                f"apt-get update -y {_APT_LOCK_WAIT}",
                f"{tag} apt-get update failed",
            )
            return

        if distro.family == "dnf":
            cast(Redhat, node.os).handle_rhui_issue()
            node.execute("dnf clean all", sudo=True, shell=True, timeout=120)
            major = distro.version.split(".")[0]
            url = f"{_PMC}/config/rhel/{major}/packages-microsoft-prod.rpm"
        else:
            url = f"{_PMC}/config/sles/15/packages-microsoft-prod.rpm"
        reg = node.execute(
            f"cd {_VM_WORK_DIR} && curl -sSL -O {url} && "
            "{ rpm -q packages-microsoft-prod >/dev/null 2>&1 || "
            f"rpm -i {_VM_WORK_DIR}/packages-microsoft-prod.rpm; }}",
            sudo=True,
            shell=True,
            timeout=300,
        )
        reg.assert_exit_code(0, f"{tag} failed to register the PMC repo", True)
        if distro.family == "zypper":
            refresh = node.execute(
                "zypper --non-interactive --gpg-auto-import-keys refresh",
                sudo=True,
                shell=True,
                timeout=600,
            )
            refresh.assert_exit_code(0, f"{tag} zypper refresh failed", True)

    def _run_with_retries(self, node: RemoteNode, command: str, message: str) -> None:
        for attempt in range(1, _REPO_RETRIES + 1):
            result = node.execute(
                command,
                sudo=True,
                shell=True,
                update_envs={"DEBIAN_FRONTEND": "noninteractive"},
                timeout=600,
            )
            if result.exit_code == 0:
                return
            if attempt == _REPO_RETRIES:
                result.assert_exit_code(0, message, True)
            time.sleep(_REPO_RETRY_DELAY)

    def _uninstall(self, node: RemoteNode, distro: _Distro) -> None:
        commands = {
            "apt": f"apt-get remove -y {_APT_LOCK_WAIT} {PACKAGE_NAME}",
            "dnf": f"dnf remove -y {PACKAGE_NAME}",
            "zypper": f"zypper --non-interactive remove {PACKAGE_NAME}",
            "tdnf": f"tdnf remove -y {PACKAGE_NAME}",
        }
        result = node.execute(
            commands[distro.family],
            sudo=True,
            shell=True,
            update_envs={"DEBIAN_FRONTEND": "noninteractive"},
            timeout=_INSTALL_TIMEOUT,
        )
        result.assert_exit_code(
            0, f"[Tier 2: install] azfilesauth uninstall failed", True
        )

    def _is_installed(self, node: RemoteNode, distro: _Distro) -> bool:
        if distro.family == "apt":
            status = node.execute(
                f"dpkg-query -W -f='${{Status}}' {PACKAGE_NAME}", sudo=True, shell=True
            ).stdout
            return "install ok installed" in status
        rpm_query = node.execute(f"rpm -q {PACKAGE_NAME}", sudo=True, shell=True)
        return rpm_query.exit_code == 0

    # -------------------------------------------------------------------------
    # Helpers - Tier 3 (footprint)
    # -------------------------------------------------------------------------
    def _verify_footprint(self, node: RemoteNode, distro: _Distro, log: Logger) -> None:
        tag = "[Tier 3: footprint]"
        assert_that(self._is_installed(node, distro)).described_as(
            f"{tag} azfilesauth should be registered after install"
        ).is_true()

        if distro.family == "apt":
            query = f"dpkg-query -W -f='${{Version}}' {PACKAGE_NAME}"
        else:
            query = f"rpm -q --qf '%{{VERSION}}-%{{RELEASE}}' {PACKAGE_NAME}"
        installed = node.execute(query, sudo=True, shell=True).stdout.strip()
        log.info(f"installed azfilesauth version: {installed}")
        if self._expected_version:
            assert_that(
                _version_matches(installed, self._expected_version)
            ).described_as(
                f"{tag} installed version '{installed}' should match expected "
                f"'{self._expected_version}'"
            ).is_true()

        version = node.execute(f"{CLI} --version", sudo=True, shell=True)
        version.assert_exit_code(0, f"{tag} '{CLI} --version' failed", True)
        upstream_version = self._expected_version.split("-")[0]
        if upstream_version:
            assert_that(version.stdout).described_as(
                f"{tag} '{CLI} --version' output should contain {upstream_version}"
            ).contains(upstream_version)

        node.execute(
            f"test -x {REFRESH_BINARY}",
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=f"{tag} {REFRESH_BINARY} is missing",
        )

        libs = node.execute(
            "ls -1 /usr/lib/libazfilesauth.* /usr/lib64/libazfilesauth.* "
            "/usr/lib/*-linux-gnu/libazfilesauth.* /usr/local/lib/libazfilesauth.* "
            "2>/dev/null",
            sudo=True,
            shell=True,
        ).stdout.strip()
        log.info(f"libazfilesauth files:\n{libs}")
        assert_that(libs).described_as(
            f"{tag} libazfilesauth.* should be installed in a lib directory"
        ).is_not_empty()

        mode = node.execute(
            f"stat -c '%a' {CONFIG_FILE}", sudo=True, shell=True
        )
        mode.assert_exit_code(0, f"{tag} {CONFIG_FILE} is missing", True)
        assert_that(mode.stdout.strip()).described_as(
            f"{tag} {CONFIG_FILE} mode"
        ).is_equal_to("600")

        node.execute(
            f"systemctl cat {REFRESH_SERVICE}",
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                f"{tag} systemd does not know {REFRESH_SERVICE}"
            ),
        )

        python = self._cli_python(node)
        deps = node.execute(
            f'{python} -c "import azure.identity, azure.core, yaml"',
            sudo=True,
            shell=True,
        )
        deps.assert_exit_code(
            0,
            f"{tag} azfilesauth Python dependencies not importable by {python}",
            True,
        )
        module = node.execute(
            f'{python} -c "import azfilesauth"', sudo=True, shell=True
        )
        log.info(f"'import azfilesauth' with {python}: exit {module.exit_code}")

    def _cli_python(self, node: RemoteNode) -> str:
        """The interpreter in the CLI's shebang (SLES builds use python3.11)."""
        shebang = node.execute(
            f'head -n 1 "$(command -v {CLI})"', sudo=True, shell=True
        ).stdout.strip()
        if not shebang.startswith("#!"):
            return "python3"
        parts = shebang[2:].split()
        if not parts:
            return "python3"
        if parts[0].endswith("/env") and len(parts) > 1:
            return parts[1]
        return parts[0]

    # -------------------------------------------------------------------------
    # Helpers - Azure setup / teardown (runs on the runner via the az CLI)
    # -------------------------------------------------------------------------
    def _provision_azure(
        self,
        node: RemoteNode,
        environment: Environment,
        res: _AzureResources,
        log: Logger,
    ) -> None:
        """Fill ``res`` as resources are created so teardown sees partial work."""
        if not shutil.which("az"):
            raise AzFilesAuthInfraError("the 'az' CLI is not installed on the runner")

        context = get_node_context(node)
        res.resource_group = context.resource_group_name
        res.vm_name = context.vm_name
        res.subscription_id = context.subscription_id
        if not res.subscription_id and isinstance(environment.platform, AzurePlatform):
            res.subscription_id = environment.platform.subscription_id
        if not (res.resource_group and res.vm_name and res.subscription_id):
            raise AzFilesAuthInfraError(
                "could not resolve the VM from the LISA node context "
                f"(rg='{res.resource_group}', vm='{res.vm_name}', "
                f"subscription='{res.subscription_id}')"
            )
        sub = ["--subscription", res.subscription_id]
        vm = ["-g", res.resource_group, "-n", res.vm_name]

        identity = _az(["vm", "identity", "assign", *vm, *sub], log) or {}
        res.principal_id = str(identity.get("systemAssignedIdentity") or "")
        res.location = self._location_override or context.location
        if not res.principal_id or not res.location:
            shown = _az(["vm", "show", *vm, *sub], log) or {}
            res.principal_id = res.principal_id or str(
                (shown.get("identity") or {}).get("principalId") or ""
            )
            res.location = res.location or str(shown.get("location") or "")
        if not res.principal_id:
            raise AzFilesAuthInfraError(
                f"VM '{res.vm_name}' has no system-assigned identity principalId"
            )
        log.info(
            f"VM {res.resource_group}/{res.vm_name} system-assigned principal: "
            f"{res.principal_id}"
        )

        alphabet = string.ascii_lowercase + string.digits
        res.account_name = "azfa" + "".join(secrets.choice(alphabet) for _ in range(16))
        res.share_name = _SHARE_NAME
        create = [
            "storage", "account", "create",
            "-n", res.account_name, "-g", res.resource_group, "-l", res.location,
            "--sku", "Standard_LRS", "--kind", "StorageV2",
            "--min-tls-version", "TLS1_2",
            "--tags", _RESOURCE_TAG,
            *sub,
        ]
        try:
            account = _az([*create, "--enable-smb-oauth", "true"], log)
        except AzFilesAuthInfraError as e:
            if not re.search(r"enable-smb-oauth|unrecognized arguments", str(e)):
                raise
            log.info("'--enable-smb-oauth' rejected at create; enabling via update.")
            _az(create, log)
            account = _az(
                [
                    "storage", "account", "update",
                    "-n", res.account_name, "-g", res.resource_group,
                    "--enable-smb-oauth", "true", *sub,
                ],
                log,
            )
        res.account_id = str((account or {}).get("id") or "")
        if not res.account_id:
            raise AzFilesAuthInfraError(
                f"storage account '{res.account_name}' returned no resource id"
            )
        smb_oauth = (
            ((account or {}).get("azureFilesIdentityBasedAuthentication") or {})
            .get("smbOAuthSettings")
        )
        log.info(f"storage account {res.account_id}; smbOAuthSettings={smb_oauth}")

        _az(
            [
                "storage", "share-rm", "create",
                "--storage-account", res.account_name, "-g", res.resource_group,
                "-n", res.share_name, "--quota", str(_SHARE_QUOTA_GB), *sub,
            ],
            log,
        )

        # A brand-new principal can briefly be unknown to ARM (PrincipalNotFound).
        for attempt in range(1, _ROLE_ASSIGN_RETRIES + 1):
            try:
                assignment = _az(
                    [
                        "role", "assignment", "create",
                        "--role", _ROLE_NAME,
                        "--assignee-object-id", res.principal_id,
                        "--assignee-principal-type", "ServicePrincipal",
                        "--scope", res.account_id,
                        *sub,
                    ],
                    log,
                )
                res.role_assignment_id = str((assignment or {}).get("id") or "")
                break
            except AzFilesAuthInfraError as e:
                if attempt == _ROLE_ASSIGN_RETRIES:
                    raise
                log.info(
                    f"role assignment attempt {attempt} failed "
                    f"({str(e).splitlines()[0]}); retrying in "
                    f"{_ROLE_ASSIGN_RETRY_DELAY}s"
                )
                time.sleep(_ROLE_ASSIGN_RETRY_DELAY)
        log.info(f"assigned '{_ROLE_NAME}': {res.role_assignment_id}")

    def _deprovision_azure(self, res: _AzureResources, log: Logger) -> None:
        """Always attempt both deletions; failures are logged, never raised."""
        errors: List[str] = []
        sub = ["--subscription", res.subscription_id] if res.subscription_id else []
        if res.role_assignment_id:
            try:
                _az(["role", "assignment", "delete", "--ids", res.role_assignment_id,
                     *sub], log)
            except Exception as e:
                errors.append(str(e).splitlines()[0])
        if res.account_name and res.resource_group:
            try:
                _az(["storage", "account", "delete", "-n", res.account_name,
                     "-g", res.resource_group, "--yes", *sub], log)
            except Exception as e:
                errors.append(str(e).splitlines()[0])
        for error in errors:
            log.error(f"azure teardown (left for vm_janitor): {error}")

    # -------------------------------------------------------------------------
    # Helpers - Tier 4 (auth + mount + I/O)
    # -------------------------------------------------------------------------
    def _prepare_for_mount(
        self, node: RemoteNode, distro: _Distro, log: Logger
    ) -> None:
        self._install_azfilesauth(node, distro, log)
        try:
            node.os.install_packages(["cifs-utils", "keyutils"])  # type: ignore
        except Exception as e:
            fail(f"[Tier 4: mount] failed to install cifs-utils/keyutils: {e}")
        if distro.family in ("dnf", "zypper"):
            node.execute(
                "mkdir -p /etc/krb5.conf.d && "
                f"echo '[libdefaults]' > {_KRB5_CCACHE_CONF} && "
                f"echo '{_KRB5_CCACHE_LINE}' >> {_KRB5_CCACHE_CONF}",
                sudo=True,
                shell=True,
                expected_exit_code=0,
                expected_exit_code_failure_message=(
                    f"[Tier 4: auth] failed to write {_KRB5_CCACHE_CONF}"
                ),
            )
            log.info(f"Switched Kerberos to a FILE ccache via {_KRB5_CCACHE_CONF}")

    def _set_credential(
        self, node: RemoteNode, res: _AzureResources, log: Logger
    ) -> None:
        """``set --system``, retried while the role assignment propagates."""
        command = f"{CLI} set {res.endpoint} --system"
        deadline = time.monotonic() + self._role_wait_seconds
        attempt = 0
        while True:
            attempt += 1
            result = node.execute(command, sudo=True, shell=True, timeout=300)
            if result.exit_code == 0:
                log.info(f"'{command}' succeeded on attempt {attempt}")
                return
            output = f"{result.stdout}\n{result.stderr}".strip()
            if _SET_NOT_RETRYABLE_RE.search(output):
                fail(f"[Tier 4: auth] '{command}' failed:\n{output}")
            if time.monotonic() >= deadline:
                raise AzFilesAuthInfraError(
                    f"'{command}' still failing after {self._role_wait_seconds}s "
                    "(managed identity / role assignment not effective yet?)",
                    details=output,
                )
            log.info(
                f"'{command}' attempt {attempt} failed (exit {result.exit_code}): "
                f"{output.splitlines()[-1] if output else ''}; retrying in "
                f"{_SET_RETRY_DELAY}s while the role assignment propagates"
            )
            time.sleep(_SET_RETRY_DELAY)

    def _list_servers(self, node: RemoteNode, tag: str) -> List[str]:
        result = node.execute(f"{CLI} list --json", sudo=True, shell=True)
        result.assert_exit_code(0, f"{tag} '{CLI} list --json' failed", True)
        payload: List[Any] = []
        try:
            payload = _parse_json_list(result.stdout)
        except json.JSONDecodeError:
            fail(f"{tag} '{CLI} list --json' did not print JSON:\n{result.stdout}")
        return [
            str(c.get("server", "")) for c in payload if isinstance(c, dict)
        ]

    def _assert_credential_listed(
        self, node: RemoteNode, res: _AzureResources, tag: str
    ) -> None:
        prefix = f"cifs/{res.host}@".lower()
        servers = self._list_servers(node, tag)
        assert_that(
            any(s.lower().startswith(prefix) for s in servers)
        ).described_as(
            f"{tag} '{CLI} list --json' should contain a server starting with "
            f"'{prefix}' (got {servers})"
        ).is_true()

    def _credential_uid(self, node: RemoteNode) -> str:
        """Same lookup as upstream's e2e test: config USER_UID, then the user."""
        uid = node.execute(
            f"sed -n 's/^USER_UID:[[:space:]]*//p' {CONFIG_FILE}",
            sudo=True,
            shell=True,
        ).stdout.strip().strip("'\"")
        if uid.isdigit():
            return uid
        uid = node.execute(
            f"id -u {CREDENTIAL_USER}", sudo=True, shell=True
        ).stdout.strip()
        return uid if uid.isdigit() else "0"

    def _mount(self, node: RemoteNode, res: _AzureResources, log: Logger) -> None:
        tag = "[Tier 4: mount]"
        cruid = self._credential_uid(node)
        source = f"//{res.host}/{res.share_name}"
        node.execute(f"mkdir -p {_MOUNT_POINT}", sudo=True, shell=True)
        command = (
            f"mount -t cifs {source} {_MOUNT_POINT} "
            f"-o sec=krb5,cruid={cruid},username=root"
        )
        for attempt in range(1, _MOUNT_RETRIES + 1):
            result = node.execute(command, sudo=True, shell=True, timeout=300)
            if result.exit_code == 0:
                break
            log.info(
                f"mount attempt {attempt}/{_MOUNT_RETRIES} failed "
                f"(exit {result.exit_code}): {result.stdout.strip()}"
            )
            if attempt < _MOUNT_RETRIES:
                time.sleep(_MOUNT_RETRY_DELAY)
        if result.exit_code != 0:
            dmesg = node.execute("dmesg | tail -n 40", sudo=True, shell=True).stdout
            fail(
                f"{tag} failed to mount {source} with sec=krb5,cruid={cruid}:\n"
                f"{result.stdout}\n{result.stderr}\n--- dmesg ---\n{dmesg}"
            )
        mounted = node.execute(
            f"findmnt -n -o FSTYPE,OPTIONS {_MOUNT_POINT}", sudo=True, shell=True
        ).stdout
        log.info(f"Mounted {source} at {_MOUNT_POINT}: {mounted.strip()}")
        assert_that(mounted).described_as(
            f"{tag} {_MOUNT_POINT} should be a cifs mount using sec=krb5"
        ).contains("cifs").contains("sec=krb5")

    def _simple_io(self, node: RemoteNode, log: Logger, tag: str) -> None:
        node.execute(
            f"echo '{_PROBE_CONTENT}' > {_PROBE_FILE}",
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=f"{tag} failed to write probe file",
        )
        read_back = node.execute(f"cat {_PROBE_FILE}", sudo=True, shell=True)
        assert_that(read_back.stdout).described_as(
            f"{tag} probe file content read back from the share"
        ).contains(_PROBE_CONTENT)
        node.execute(
            f"rm -f {_PROBE_FILE}",
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=f"{tag} failed to delete probe file",
        )
        log.info("Simple write/read/delete succeeded on the share.")

    def _unmount(self, node: RemoteNode, tag: str) -> None:
        node.execute(
            f"umount {_MOUNT_POINT}",
            sudo=True,
            shell=True,
            expected_exit_code=0,
            expected_exit_code_failure_message=(
                f"{tag} failed to unmount {_MOUNT_POINT}"
            ),
        )

    def _clear_credential(
        self, node: RemoteNode, res: _AzureResources, log: Logger
    ) -> None:
        result = node.execute(f"{CLI} clear {res.endpoint}", sudo=True, shell=True)
        if result.exit_code != 0:
            log.info(
                f"'{CLI} clear' exited {result.exit_code} (best effort): "
                f"{result.stdout.strip()}"
            )
            return
        prefix = f"cifs/{res.host}@".lower()
        servers = self._list_servers(node, "[Tier 4: auth]")
        assert_that(
            any(s.lower().startswith(prefix) for s in servers)
        ).described_as(
            f"[Tier 4: auth] credential for {res.host} should be gone after clear "
            f"(got {servers})"
        ).is_false()

    def _assert_service_active(self, node: RemoteNode, tag: str, when: str) -> None:
        # Settle first so a crash loop (Restart=on-failure) is not seen as active.
        time.sleep(_SERVICE_SETTLE_SECONDS)
        state = node.execute(
            f"systemctl is-active {REFRESH_SERVICE}", sudo=True, shell=True
        ).stdout.strip()
        if state != "active":
            status = node.execute(
                f"systemctl status --no-pager -l {REFRESH_SERVICE}; "
                f"journalctl -u {REFRESH_SERVICE} --no-pager -n 30",
                sudo=True,
                shell=True,
            ).stdout
            fail(f"{tag} {REFRESH_SERVICE} is '{state}' {when}:\n{status}")

    # -------------------------------------------------------------------------
    # Helpers - cleanup
    # -------------------------------------------------------------------------
    def _teardown(
        self,
        node: RemoteNode,
        res: _AzureResources,
        log: Logger,
        test_failed: bool,  # noqa: ARG002 - kept for symmetry with the AzNFS suite
        stop_refresh: bool = False,
    ) -> None:
        try:
            node.execute(
                (f"systemctl disable --now {REFRESH_SERVICE}; " if stop_refresh else "")
                + f"mountpoint -q {_MOUNT_POINT} && umount -l {_MOUNT_POINT}; "
                + (f"{CLI} clear {res.endpoint}; " if res.account_name else "")
                + "true",
                sudo=True,
                shell=True,
            )
        except Exception as e:
            log.info(f"VM-side cleanup failed (best effort): {e}")
        self._deprovision_azure(res, log)
