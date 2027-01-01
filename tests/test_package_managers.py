"""dnf (Fedora, RHEL) and apk (Alpine): detection, parsing, updates."""
from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError

from custom_components.server_updater.const import DOMAIN
from custom_components.server_updater.package_managers import (
    Apk,
    Apt,
    Dnf,
    _parse_apk_simulation,
    _parse_dnf_updates,
    _parse_rpm_versions,
    detect_package_manager,
)
from custom_components.server_updater.ssh_client import _kernel_flavor, _newest_kernel

from .conftest import setup_server
from .fake_server import FakeServer

SYSTEMS = {
    "dnf": 'ID="rocky"\nID_LIKE="rhel centos fedora"\nVERSION_ID="9.5"\n'
    'PRETTY_NAME="Rocky Linux 9.5 (Blue Onyx)"\n',
    "apk": 'ID=alpine\nVERSION_ID=3.23.0\nPRETTY_NAME="Alpine Linux v3.23"\n',
}
UPGRADES = {"dnf": "^(systemd-run .*dnf|dnf -y)", "apk": "(?s)^sh -c .*setsid"}


@pytest.fixture(params=["dnf", "apk"])
def fake(request) -> FakeServer:
    server = FakeServer(manager=request.param)
    server.os_release = SYSTEMS[request.param]
    server.add_upgrade("openssl", "3.5.1-1", "3.5.4-2")
    return server


def _coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["apt"]


@pytest.mark.parametrize(
    ("commands", "os_release", "expected"),
    [
        ("/usr/bin/apt-get", {"ID": "debian"}, Apt),
        ("/usr/bin/apt-get", {"ID": "raspbian", "ID_LIKE": "debian"}, Apt),
        ("/usr/bin/apt-get\n/usr/bin/dnf\n/sbin/apk", {"ID": "ubuntu", "ID_LIKE": "debian"}, Apt),
        ("/usr/sbin/dnf", {"ID": "fedora"}, Dnf),
        # apt is packaged for Fedora, too.
        ("/usr/bin/apt-get\n/usr/bin/dnf", {"ID": "fedora"}, Dnf),
        ("/usr/bin/dnf", {"ID": "almalinux", "ID_LIKE": "rhel centos fedora"}, Dnf),
        ("/usr/bin/dnf\n/run/ostree-booted", {"ID": "fedora"}, None),
        ("", {"ID": "centos", "ID_LIKE": "rhel fedora"}, None),
        ("/sbin/apk", {"ID": "alpine"}, Apk),
        ("/usr/bin/apt-get\n/usr/bin/dnf", {"ID": "arch"}, None),
        ("/usr/bin/apt-get", {"ID": "opensuse-leap", "ID_LIKE": "suse opensuse"}, None),
        ("", {}, None),
        ("/usr/bin/apt-get", {}, Apt),
    ],
)
def test_detection(commands, os_release, expected) -> None:
    assert detect_package_manager(commands, os_release) is expected


def test_dnf_output() -> None:
    dnf4 = """
alternatives.x86_64              1.24-2.el9              baseos
openssl-libs.x86_64              1:3.5.5-4.el9_8         baseos
a-package-with-a-really-long-name-indeed.noarch
                                 2.0-1.el9               appstream
Obsoleting Packages
new-tool.noarch                  3.0-1.el9               appstream
    old-tool.noarch              1.0-1.el9               @System
"""
    packages = _parse_dnf_updates(dnf4)
    assert [(p.name, p.new_version) for p in packages] == [
        ("alternatives.x86_64", "1.24-2.el9"),
        ("openssl-libs.x86_64", "1:3.5.5-4.el9_8"),
        ("a-package-with-a-really-long-name-indeed.noarch", "2.0-1.el9"),
        ("new-tool.noarch", "3.0-1.el9"),
    ]
    dnf5 = "Upgrades\ncurl.x86_64  8.18.0-17.fc44  updates\nglibc.i686 2.43-7.fc44 updates\n"
    assert [p.name for p in _parse_dnf_updates(dnf5)] == ["curl.x86_64", "glibc.i686"]
    assert _parse_dnf_updates("") == []


def test_rpm_versions() -> None:
    assert _parse_rpm_versions(
        "curl.x86_64 0:8.18.0-14.fc44\n"
        "openssl.x86_64 1:3.5.1-1.fc44\n"
        "kernel.x86_64 0:6.9.10-200.fc44\n"
        "kernel.x86_64 0:6.10.2-200.fc44\n"
        "kernel.x86_64 0:6.9.9-200.fc44\n"
    ) == {
        "curl.x86_64": "8.18.0-14.fc44",
        "openssl.x86_64": "1:3.5.1-1.fc44",
        "kernel.x86_64": "6.10.2-200.fc44",
    }


def test_apk_output() -> None:
    packages = _parse_apk_simulation(
        "( 1/14) Upgrading musl (1.2.5-r8 -> 1.2.5-r12)\n"
        "( 2/14) Installing libfoo (1.0-r0)\n"
        "( 3/14) Purging libbar (0.9-r1)\n"
        "(14/14) Upgrading apk-tools (2.14.6-r2 -> 2.14.6-r3)\n"
        "OK: 9 MiB in 19 packages\n"
    )
    assert [(p.name, p.current_version, p.new_version) for p in packages] == [
        ("musl", "1.2.5-r8", "1.2.5-r12"),
        ("libfoo", None, "1.0-r0"),
        ("apk-tools", "2.14.6-r2", "2.14.6-r3"),
    ]


def test_kernels() -> None:
    fedora = "6.9.10-200.fc44.x86_64"
    assert _newest_kernel(
        fedora, ["6.10.2-200.fc44.x86_64", "6.11.0-1.fc44.x86_64+debug", "0-rescue-0123456789abcdef"]
    ) == "6.10.2-200.fc44.x86_64"
    el9 = "5.14.0-503.14.1.el9_5.x86_64"
    assert _newest_kernel(
        el9, ["5.14.0-570.12.1.el9_6.x86_64", "6.12.0-1.el9_6.x86_64+rt", "6.12.0-100.1.el9uek.x86_64"]
    ) == "5.14.0-570.12.1.el9_6.x86_64"
    assert _newest_kernel("6.12.10-0-lts", ["6.12.20-0-lts", "6.18.1-0-virt"]) == "6.12.20-0-lts"
    assert _kernel_flavor("6.12.10-0-lts") == "lts"


async def test_check_and_update(hass, servers, fake) -> None:
    fake.upgrade_checks = 2
    entry, _ = await setup_server(hass, servers, fake=fake)
    data = _coordinator(hass, entry).data
    suffix = ".x86_64" if fake.managers == ["dnf"] else ""
    assert [(p.name, p.current_version, p.new_version) for p in data.packages] == [
        (f"openssl{suffix}", "3.5.1-1", "3.5.4-2")
    ]
    for _ in range(2):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert _coordinator(hass, entry).data.update_count == 0
    assert fake.unit is None
    assert len(fake.commands_matching(UPGRADES[fake.managers[0]])) == 2
    assert not fake.commands_matching("^apt")
    assert "pending_upgrade" not in entry.data


async def test_failed_update(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.upgrade_error = "the disk is full"
    with pytest.raises(HomeAssistantError, match="(?s)(dnf|apk) upgrade.*disk is full"):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.unit is None
    assert "pending_upgrade" not in entry.data


async def test_running_upgrade_is_left_alone(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.unit = "running"
    fake.upgrade_checks = 50
    with pytest.raises(HomeAssistantError, match="already"):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.unit == "running"


async def test_kernel_requires_reboot(hass, servers, fake) -> None:
    fake.running_kernel = "6.12.10-0-lts"
    fake.kernels = ["6.12.10-0-lts"]
    entry, _ = await setup_server(hass, servers, fake=fake)
    assert not _coordinator(hass, entry).data.kernel_reboot_required
    fake.kernels = ["6.12.10-0-lts", "6.12.20-0-lts"]
    await _coordinator(hass, entry).async_refresh()
    assert _coordinator(hass, entry).data.kernel_reboot_required
    assert _coordinator(hass, entry).data.newest_kernel == "6.12.20-0-lts"


@pytest.mark.parametrize("fake", ["dnf"], indirect=True)
async def test_check_does_not_wait_for_running_upgrade(hass, servers, fake) -> None:
    """DNF 5 only answers once the upgrade is finished."""
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.unit = "running"
    fake.upgrade_checks = 1
    checks = len(fake.commands_matching("check-update"))
    await _coordinator(hass, entry).async_refresh()
    assert _coordinator(hass, entry).last_update_success
    assert _coordinator(hass, entry).data.update_count == 1
    assert len(fake.commands_matching("check-update")) == checks

    # Nothing is known after a restart of Home Assistant, so it tries again later.
    fake.upgrade_checks = 1
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "upgrade is running" in entry.reason
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert _coordinator(hass, entry).data.update_count == 0


@pytest.mark.parametrize("fake", ["dnf"], indirect=True)
async def test_needs_restarting(hass, servers, fake) -> None:
    fake.reboot_required_file = True
    fake.reboot_required_pkgs = ["glibc", "systemd"]
    fake.needs_restarting = ["sshd.service", "crond.service", "user@1000.service", "auditd.service"]
    entry, _ = await setup_server(hass, servers, fake=fake)
    data = _coordinator(hass, entry).data
    assert data.reboot_required
    assert data.reboot_required_packages == ["glibc", "systemd"]
    assert data.services_to_restart == ["crond.service", "sshd.service"]

    # Fails with the same exit status as "reboot required".
    fake.failures["^dnf -q needs-restarting"] = (1, "Error: no metadata")
    await _coordinator(hass, entry).async_refresh()
    assert not _coordinator(hass, entry).data.reboot_required
    assert _coordinator(hass, entry).data.services_to_restart == []

    # Without the plugin.
    fake.failures.clear()
    fake.needs_restarting = None
    await _coordinator(hass, entry).async_refresh()
    assert not _coordinator(hass, entry).data.reboot_required
    assert _coordinator(hass, entry).data.services_to_restart is None


@pytest.mark.parametrize("fake", ["apk"], indirect=True)
async def test_detached_upgrade_gets_the_sudo_password(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake, sudo_password="pa$$ 'word'")
    await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.upgrade_stdin == "pa$$ 'word'\n"
    # It must not show up in the server's list of processes.
    assert not fake.commands_matching("pa..\\ ")
