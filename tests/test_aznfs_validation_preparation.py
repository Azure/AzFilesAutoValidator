"""Exercise the actual suite helpers without provisioning VMs or installing LISA."""
from __future__ import annotations

import importlib.util
import re
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import pytest


@dataclass
class Result:
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""

    def assert_exit_code(self, expected_exit_code=0, message="", include_output=False):
        codes = expected_exit_code if isinstance(expected_exit_code, list) else [expected_exit_code]
        if self.exit_code not in codes:
            output = f"\nstdout:\n{self.stdout}\nstderr:\n{self.stderr}" if include_output else ""
            raise AssertionError(f"{message}: exit code {self.exit_code}{output}")


@pytest.fixture
def suite_module(monkeypatch):
    def module(name, **members):
        stub = types.ModuleType(name)
        stub.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, stub)
        return stub

    class LisaException(Exception):
        pass

    def metadata(**kwargs):
        return lambda decorated: decorated

    module("assertpy", assert_that=Mock())
    module(
        "lisa", Logger=Mock, RemoteNode=Mock, SkippedException=Exception,
        TestCaseMetadata=metadata, TestSuite=object, TestSuiteMetadata=metadata,
        UnsupportedDistroException=Exception, simple_requirement=lambda **kwargs: None,
    )
    module("lisa.environment", Environment=Mock)
    module(
        "lisa.operating_system",
        **{name: type(name, (), {}) for name in
           ("BSD", "CBLMariner", "Debian", "Redhat", "Suse", "Windows")},
    )
    module("lisa.sut_orchestrator", AZURE="azure")
    module("lisa.sut_orchestrator.azure")
    module("lisa.sut_orchestrator.azure.features", Nfs=Mock)
    module("lisa.sut_orchestrator.azure.platform_", AzurePlatform=type("AzurePlatform", (), {}))
    module("lisa.testsuite", TestResult=Mock)
    module("lisa.tools", Service=Mock, Wget=Mock)
    module("lisa.util", LisaException=LisaException, constants=types.SimpleNamespace())
    path = Path(__file__).resolve().parents[1] / "phase3/testsuites/aznfs_validation.py"
    spec = importlib.util.spec_from_file_location("preparation_suite_under_test", path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    monkeypatch.setattr(loaded.time, "sleep", Mock())
    return loaded


def node_for(module, family, results):
    node = Mock()
    node.os = getattr(module, family)()
    node.os.handle_rhui_issue = Mock()
    node.os.add_repository = Mock()
    node.execute.side_effect = results
    return node


def commands(node):
    return [call.args[0] for call in node.execute.call_args_list]


@pytest.mark.parametrize("family", ["Debian", "Suse", "Redhat", "CBLMariner"])
def test_prepares_each_family_in_order(suite_module, family):
    m = suite_module
    results = [Result()]  # cloud-init
    if family in ("Debian", "Suse"):
        results.append(Result(1))  # no active package processes
    if family != "CBLMariner":
        results.append(Result())  # refresh/clean
    if family != "Debian":
        results.append(Result())  # key import
    node = node_for(m, family, results)

    m.AzNfsValidation()._prepare_package_manager(node)

    calls = commands(node)
    assert "cloud-init status --wait" in calls[0]
    assert "command -v cloud-init" in calls[0]
    assert node.execute.call_args_list[0].kwargs["timeout"] == 900
    if family == "Debian":
        assert calls[-1] == "apt-get update -y"
        assert not any("rpm --import" in command for command in calls)
    else:
        assert calls[-1] == "rpm --import https://packages.microsoft.com/keys/microsoft.asc"
    if family == "Suse":
        assert calls[-2] == "zypper --non-interactive refresh"
    if family == "Redhat":
        node.os.handle_rhui_issue.assert_called_once()
        assert calls[-2] == "yum clean all"
    assert all(call.kwargs["sudo"] and call.kwargs["shell"]
               for call in node.execute.call_args_list)


@pytest.mark.parametrize("family,process", [
    ("Debian", "/usr/bin/apt-get update"),
    ("Debian", "/usr/lib/apt/apt.systemd.daily update"),
    ("Debian", "/usr/bin/unattended-upgrade"),
    ("Suse", "/usr/bin/python3 /usr/sbin/registercloudguest"),
    ("Suse", "/usr/bin/zypper refresh"),
])
def test_process_wait_rechecks_until_idle_and_does_not_match_itself(suite_module, family, process):
    m = suite_module
    node = node_for(m, family, [Result(stdout=f"123 {process}"), Result(1)])

    m.AzNfsValidation()._wait_package_manager(node)

    assert node.execute.call_count == 2
    m.time.sleep.assert_called_once_with(10)
    command = commands(node)[0]
    pattern = command.split("'")[1].replace("[[:space:]]", r"\s")
    assert re.search(pattern, process)
    assert not re.search(pattern, command)
    assert not re.search(pattern, "/usr/bin/unattended-upgrade-shutdown --wait-for-signal")


def test_busy_package_manager_has_bounded_wait_and_retains_process_details(suite_module):
    m = suite_module
    node = node_for(m, "Suse", [Result()] + [
        Result(stdout="123 /usr/sbin/registercloudguest")
        for _ in range(m._PACKAGE_WAIT_RETRIES)
    ])

    with pytest.raises(m.LisaException, match=r"\[Environment preparation\].*environment failed") as error:
        m.AzNfsValidation()._prepare_package_manager(node)

    assert "123 /usr/sbin/registercloudguest" in str(error.value)
    assert node.execute.call_count == 1 + m._PACKAGE_WAIT_RETRIES
    assert m.time.sleep.call_count == m._PACKAGE_WAIT_RETRIES - 1
    assert not any("refresh" in command or "rpm --import" in command for command in commands(node))


@pytest.mark.parametrize("boot_result", [
    Result(1, "status: error", "cloud-init failed"),
    Result(2, "status: done", "recoverable errors"),
])
def test_cloud_init_failure_stops_preparation(suite_module, boot_result):
    m = suite_module
    node = node_for(m, "Debian", [boot_result])
    with pytest.raises(m.LisaException, match="environment failed") as error:
        m.AzNfsValidation()._prepare_package_manager(node)
    assert boot_result.stderr in str(error.value)
    assert node.execute.call_count == 1


def test_cloud_init_timeout_is_an_environment_error(suite_module):
    m = suite_module
    node = node_for(m, "Debian", [m.LisaException("command timeout after 900 seconds")])
    with pytest.raises(m.LisaException, match="environment failed: command timeout after 900 seconds"):
        m.AzNfsValidation()._prepare_package_manager(node)


def test_process_probe_error_is_not_treated_as_idle(suite_module):
    m = suite_module
    node = node_for(m, "Suse", [Result(), Result(2, stderr="pgrep failed")])
    with pytest.raises(m.LisaException, match="environment failed") as error:
        m.AzNfsValidation()._prepare_package_manager(node)
    assert "pgrep failed" in str(error.value)


def test_apt_refresh_retries_then_succeeds(suite_module):
    m = suite_module
    node = node_for(m, "Debian", [Result(), Result(1), Result(100), Result()])
    m.AzNfsValidation()._prepare_package_manager(node)
    assert commands(node).count("apt-get update -y") == 2
    m.time.sleep.assert_called_once_with(m._APT_RETRY_DELAY)


def test_apt_refresh_exhaustion_stops_before_install(suite_module):
    m = suite_module
    node = node_for(m, "Debian", [Result(), Result(1)] + [
        Result(100, "Reading package lists", "repository unavailable")
        for _ in range(m._APT_UPDATE_RETRIES)
    ])
    with pytest.raises(m.LisaException, match="environment failed") as error:
        m.AzNfsValidation()._prepare_package_manager(node)
    assert "apt-get update failed after retries" in str(error.value)
    assert "Reading package lists" in str(error.value)
    assert "repository unavailable" in str(error.value)
    assert commands(node).count("apt-get update -y") == m._APT_UPDATE_RETRIES
    assert m.time.sleep.call_count == m._APT_UPDATE_RETRIES - 1
    assert not any("install" in command for command in commands(node)[1:])


@pytest.mark.parametrize("family,results,detail", [
    ("Suse", [Result(), Result(1), Result(4, stderr="repo refresh failed")], "repo refresh failed"),
    ("Redhat", [Result(), Result(1, stderr="yum clean failed")], "yum clean failed"),
    ("Suse", [Result(), Result(1), Result(), Result(1, stderr="key download failed")], "key download failed"),
])
def test_repository_and_key_failures_are_environment_errors(suite_module, family, results, detail):
    m = suite_module
    node = node_for(m, family, results)
    with pytest.raises(m.LisaException, match="environment failed") as error:
        m.AzNfsValidation()._prepare_package_manager(node)
    assert detail in str(error.value)


def test_fallback_repository_setup_failure_is_an_environment_error(suite_module):
    m = suite_module
    suite = m.AzNfsValidation()
    suite._pmc_repo = "https://packages.microsoft.com/sles/15/prod/"
    node = node_for(m, "Suse", [Result(), Result(1)])
    node.os.add_repository.side_effect = m.LisaException("repository setup failed")
    with pytest.raises(m.LisaException, match="environment failed: repository setup failed"):
        suite._prepare_package_manager(node)
    node.os.add_repository.assert_called_once_with(repo=suite._pmc_repo)


@pytest.mark.parametrize("case", [
    "verify_aznfs_install_lifecycle",
    "verify_aznfs_nfs_functional",
    "verify_aznfs_resilience",
])
def test_each_test_vm_imports_key_before_package_work(suite_module, case):
    m = suite_module
    suite = m.AzNfsValidation()
    suite._package_url = "https://packages.microsoft.com/aznfs.rpm"
    node = node_for(m, "Suse", [Result(), Result(1), Result(), Result()])
    environment = types.SimpleNamespace(platform=m.AzurePlatform())
    suite._get_node = Mock(return_value=(environment, node))

    class ReachedPackageTest(Exception):
        pass

    def package_work(*args):
        assert commands(node)[-1].startswith("rpm --import ")
        raise ReachedPackageTest

    suite._download_package = Mock(return_value="/tmp/aznfs.rpm")
    suite._verify_artifact = package_work
    suite._install_aznfs = package_work

    with pytest.raises(ReachedPackageTest):
        getattr(suite, case)(Mock(), Mock())


@pytest.mark.parametrize("family,normal,reinstall", [
    ("Debian", "apt-get install -y /tmp/aznfs", "apt-get install -y --reinstall /tmp/aznfs"),
    ("Suse", "zypper --non-interactive install /tmp/aznfs",
     "zypper --non-interactive install --force /tmp/aznfs"),
    ("Redhat", "yum install -y /tmp/aznfs", "yum reinstall -y /tmp/aznfs"),
    ("CBLMariner", "yum install -y /tmp/aznfs", "yum reinstall -y /tmp/aznfs"),
])
def test_install_and_reinstall_keep_signatures_and_noninteractive_flags(
    suite_module, family, normal, reinstall
):
    m = suite_module
    suite = m.AzNfsValidation()
    node = node_for(m, family, [Result(), Result()])
    suite._install_package_file(node, "/tmp/aznfs", Mock())
    suite._install_package_file(node, "/tmp/aznfs", Mock(), reinstall=True)
    assert commands(node) == [normal, reinstall]
    for call in node.execute.call_args_list:
        assert call.kwargs["update_envs"] == {
            "AZNFS_NONINTERACTIVE_INSTALL": "1", "DEBIAN_FRONTEND": "noninteractive",
        }


def test_bad_rpm_signature_is_still_a_package_failure(suite_module):
    m = suite_module
    node = node_for(m, "Suse", [Result(1, "digests SIGNATURES NOT OK")])
    with pytest.raises(AssertionError, match=r"\[Tier 1: artifact\]") as error:
        m.AzNfsValidation()._verify_artifact(node, "/tmp/aznfs.rpm", Mock())
    assert "Environment preparation" not in str(error.value)


def test_install_failure_is_still_a_package_failure(suite_module):
    m = suite_module
    node = node_for(m, "Debian", [Result(100, stderr="dependency conflict")])
    with pytest.raises(AssertionError, match=r"\[Tier 2: install\]") as error:
        m.AzNfsValidation()._install_target(node, "/tmp/aznfs.deb")
    assert "Environment preparation" not in str(error.value)
    assert node.execute.call_count == 1
    m.time.sleep.assert_not_called()


@pytest.mark.parametrize("family,failure", [
    ("Suse", Result(7, stderr="System management is locked by another application")),
    ("Debian", Result(100, stderr="E: Could not get lock /var/lib/dpkg/lock-frontend")),
    ("Debian", Result(100, stderr="E: Unable to acquire the dpkg frontend lock")),
])
def test_install_retries_only_lock_races(suite_module, family, failure):
    m = suite_module
    node = node_for(m, family, [failure, Result()])
    m.AzNfsValidation()._install_target(node, "/tmp/aznfs")
    assert node.execute.call_count == 2
    m.time.sleep.assert_called_once_with(m._PACKAGE_RETRY_DELAY)


@pytest.mark.parametrize("family,failure", [
    ("Suse", Result(7, stderr="System management is locked")),
    ("Debian", Result(100, stderr="E: Could not get lock /var/lib/dpkg/lock-frontend")),
])
def test_exhausted_install_lock_retries_are_environment_failures(suite_module, family, failure):
    m = suite_module
    node = node_for(m, family, [failure] * m._PACKAGE_WAIT_RETRIES)
    with pytest.raises(AssertionError, match="environment failed: package manager remained locked") as error:
        m.AzNfsValidation()._install_target(node, "/tmp/aznfs")
    assert failure.stderr in str(error.value)
    assert node.execute.call_count == m._PACKAGE_WAIT_RETRIES
    assert m.time.sleep.call_count == m._PACKAGE_WAIT_RETRIES - 1


def test_signature_install_failure_is_not_retried(suite_module):
    m = suite_module
    node = node_for(m, "Suse", [Result(8, stderr="Signature verification failed: NOKEY")])
    with pytest.raises(AssertionError, match=r"\[Tier 2: install\]"):
        m.AzNfsValidation()._install_target(node, "/tmp/aznfs.rpm")
    assert node.execute.call_count == 1
    m.time.sleep.assert_not_called()
