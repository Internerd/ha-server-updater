"""The package managers of the supported Linux distributions.

Everything that depends on the package manager is here: how to find pending
updates, how to install them, and how to tell whether a reboot or restarting
services is needed. Connecting, sudo and following an upgrade are up to
ServerConnection in ssh_client.py.
"""
from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .const import COMMAND_TIMEOUT, DNF_CHECK_TIMEOUT, NEEDRESTART_TIMEOUT, UPGRADE_UNIT
from .errors import ServerCommandError

if TYPE_CHECKING:
    import asyncssh

_LOGGER = logging.getLogger(__name__)

# RemainAfterExit keeps the result until it was read, and KillMode leaves
# daemons alone that package scripts started within the unit.
_UNIT_PREFIX = (
    f"systemd-run --quiet --unit={UPGRADE_UNIT} --property=RemainAfterExit=yes "
    "--property=KillMode=process "
)


@dataclass
class UpgradablePackage:
    """One package with a pending upgrade, or one Windows update."""

    name: str
    new_version: str | None = None
    current_version: str | None = None
    # Windows only: number of the update's support article, e.g. KB5066782.
    kb: str | None = None


class PackageManager(ABC):
    """What ServerConnection needs to know about a package manager.

    The commands are fixed strings, so that sudoers rules can allow exactly
    these.
    """

    # Harmless command to check whether sudo works, allowed by the README's rule.
    sudo_check: str
    # Refreshes the package lists before an upgrade; None if that is part of it.
    refresh: str | None = None
    # The same after a failed download, bypassing caches where possible.
    refresh_again: str | None = None
    # Installs all updates without asking, within the SSH session.
    upgrade: str
    upgrade_env: dict[str, str] = {}
    # How the upgrade is called in error messages.
    upgrade_label: str
    # What to run if an upgrade was interrupted.
    repair: str
    # Installs all updates independently of the SSH connection, as a systemd
    # unit; None on distributions without systemd.
    upgrade_unit: str | None = None
    # Whether nothing is installed if a download fails.
    downloads_first = True
    # Whether checks wait for a running upgrade instead of answering.
    blocks_during_upgrade = False
    # Lists the installed kernels, each path ending in its release.
    kernels = "ls -1 /boot/vmlinuz-* 2>/dev/null"
    kernel_path_prefix = "/boot/vmlinuz-"

    def __init__(self, run: Callable[..., Awaitable[asyncssh.SSHCompletedProcess]], host: str):
        self._run = run
        self._host = host

    @abstractmethod
    async def async_pending(self, refresh: bool) -> list[UpgradablePackage]:
        """Return the pending updates; refresh loads the package lists first."""

    async def async_reboot_required(self) -> tuple[bool, list[str]]:
        """Whether the distribution asks for a reboot, and for which packages."""
        return False, []

    async def async_services_to_restart(self) -> list[str] | None:
        """Services running outdated code; None if that can't be found out."""
        return None

    @abstractmethod
    def is_fetch_failure(self, error: str) -> bool:
        """Whether an upgrade failed because packages couldn't be downloaded."""

    async def _async_refresh(self, command: str) -> None:
        """Refresh the package lists for a check, which goes on if that fails."""
        result = await self._run(command, use_sudo=True, timeout=COMMAND_TIMEOUT)
        if result.exit_status != 0:
            self._log_failure(command, result)

    def _log_failure(self, command: str, result: asyncssh.SSHCompletedProcess) -> None:
        _LOGGER.warning(
            "%s on %s failed (exit %s): %s",
            command,
            self._host,
            result.exit_status,
            str(result.stderr or "").strip(),
        )


class Apt(PackageManager):
    """Debian, Ubuntu, Proxmox VE and derivatives such as Raspberry Pi OS."""

    sudo_check = "apt-get --version"
    refresh = "apt-get update -qq"
    refresh_again = "apt-get update -qq -o Acquire::http::No-Cache=true"
    upgrade = 'apt-get -y -o Dpkg::Options::="--force-confold" dist-upgrade'
    upgrade_env = {"DEBIAN_FRONTEND": "noninteractive"}
    upgrade_label = "apt-get dist-upgrade"
    repair = "dpkg --configure -a"
    # The language is fixed because apt's messages are evaluated.
    upgrade_unit = (
        f"{_UNIT_PREFIX}--setenv=DEBIAN_FRONTEND=noninteractive "
        "--setenv=LC_ALL=C.UTF-8 "
        "/usr/bin/apt-get -y -o Dpkg::Options::=--force-confold dist-upgrade"
    )

    async def async_pending(self, refresh: bool) -> list[UpgradablePackage]:
        if refresh:
            await self._async_refresh(self.refresh)
        command = "apt list --upgradable"
        result = await self._run(command)
        if result.exit_status != 0:
            raise _command_failed(command, result)
        return _parse_upgradable(str(result.stdout or ""))

    async def async_reboot_required(self) -> tuple[bool, list[str]]:
        result = await self._run("test -f /var/run/reboot-required && echo yes || echo no")
        if str(result.stdout or "").strip() != "yes":
            return False, []
        result = await self._run("cat /var/run/reboot-required.pkgs 2>/dev/null || true")
        return True, [
            line.strip() for line in str(result.stdout or "").splitlines() if line.strip()
        ]

    async def async_services_to_restart(self) -> list[str] | None:
        """Services running outdated binaries/libraries, as listed by needrestart.

        Returns None if needrestart isn't installed. Needs root to see all
        processes, hence sudo.
        """
        check = await self._run("test -x /usr/sbin/needrestart && echo yes || echo no")
        if str(check.stdout or "").strip() != "yes":
            return None
        result = await self._run("needrestart -b", use_sudo=True, timeout=NEEDRESTART_TIMEOUT)
        if result.exit_status != 0:
            self._log_failure("needrestart", result)
            return []
        return _parse_needrestart(str(result.stdout or ""))

    def is_fetch_failure(self, error: str) -> bool:
        return "Unable to fetch some archives" in error or "Failed to fetch" in error


class Dnf(PackageManager):
    """Fedora, RHEL and its rebuilds, with DNF 4 or 5."""

    sudo_check = "dnf --version"
    upgrade = "dnf -y --refresh upgrade"
    upgrade_label = "dnf upgrade"
    repair = "dnf check"
    # Only DNF 5.
    blocks_during_upgrade = True
    upgrade_unit = f"{_UNIT_PREFIX}--setenv=LC_ALL=C.UTF-8 /usr/bin/dnf -y --refresh upgrade"

    async def async_pending(self, refresh: bool) -> list[UpgradablePackage]:
        # As root, because only root can read the credentials of subscribed
        # RHEL repositories, and to share the package lists with the upgrade.
        # Without --refresh, dnf decides itself whether they are outdated.
        command = f"dnf -q {'--refresh ' if refresh else ''}check-update"
        result = await self._run(command, use_sudo=True, timeout=DNF_CHECK_TIMEOUT)
        # 100: updates are available.
        if result.exit_status not in (0, 100):
            raise _command_failed(command, result)
        packages = _parse_dnf_updates(str(result.stdout or ""))
        if packages:
            installed = await self._run(
                r"rpm -qa --qf '%{NAME}.%{ARCH} %{EPOCHNUM}:%{VERSION}-%{RELEASE}\n'"
            )
            versions = _parse_rpm_versions(str(installed.stdout or ""))
            for package in packages:
                package.current_version = versions.get(package.name)
        return packages

    async def async_reboot_required(self) -> tuple[bool, list[str]]:
        if not await self._async_has_needs_restarting():
            return False, []
        command = "dnf -q needs-restarting -r"
        result = await self._run(command, use_sudo=True, timeout=NEEDRESTART_TIMEOUT)
        # 1 means both "reboot required" and "failed"; only the former names
        # the packages.
        packages = re.findall(r"^\s+\* (\S+)", str(result.stdout or ""), re.M)
        if result.exit_status != 0 and not packages:
            self._log_failure(command, result)
        return result.exit_status == 1 and bool(packages), packages

    async def async_services_to_restart(self) -> list[str] | None:
        if not await self._async_has_needs_restarting():
            return None
        command = "dnf -q needs-restarting -s"
        result = await self._run(command, use_sudo=True, timeout=NEEDRESTART_TIMEOUT)
        services = re.findall(r"^\s*(\S+\.service)\s*$", str(result.stdout or ""), re.M)
        # DNF 5 exits with 1 if it lists any.
        if result.exit_status != 0 and not services:
            self._log_failure(command, result)
        # Neither says anything about the server: user@ ends with the user's
        # last session, and auditd refuses to be restarted by hand.
        return sorted(
            {s for s in services if not s.startswith("user@") and s != "auditd.service"}
        )

    async def _async_has_needs_restarting(self) -> bool:
        """Whether the plugin is installed, which isn't part of a minimal system."""
        result = await self._run(
            "dnf needs-restarting --help >/dev/null 2>&1 && echo yes || echo no"
        )
        return str(result.stdout or "").strip() == "yes"

    def is_fetch_failure(self, error: str) -> bool:
        # Not for package lists: then a whole source can't be reached.
        return "Error downloading packages" in error or "Failed to download packages" in error


class Apk(PackageManager):
    """Alpine Linux, which has no systemd."""

    sudo_check = "apk --version"
    refresh = refresh_again = "apk update -q"
    upgrade = "apk upgrade"
    upgrade_label = "apk upgrade"
    repair = "apk fix"
    downloads_first = False
    # /boot only has the newest kernel, without its version in the name.
    kernels = "ls -1d /lib/modules/* 2>/dev/null"
    kernel_path_prefix = "/lib/modules/"

    async def async_pending(self, refresh: bool) -> list[UpgradablePackage]:
        if refresh:
            await self._async_refresh(self.refresh)
        # Unlike "apk list -u", this fails if the package lists are missing.
        command = "apk upgrade --simulate"
        result = await self._run(command)
        if result.exit_status != 0:
            raise _command_failed(command, result)
        return _parse_apk_simulation(str(result.stdout or ""))

    def is_fetch_failure(self, error: str) -> bool:
        return bool(
            re.search(
                r"package mentioned in index not found|temporary error|network error"
                r"|DNS|remote server returned error|[Cc]onnection|timed out",
                error,
            )
        )


# The command that shows that a package manager is there, in this order.
_COMMANDS: dict[str, type[PackageManager]] = {"apt-get": Apt, "dnf": Dnf, "apk": Apk}

DETECT_COMMAND = (
    "; ".join(f"command -v {command}" for command in _COMMANDS)
    + "; ls -d /run/ostree-booted 2>/dev/null || true"
)


def detect_package_manager(
    output: str, os_release: dict[str, str]
) -> type[PackageManager] | None:
    """Return the system's package manager from the output of DETECT_COMMAND.

    Goes by the installed command instead of the distribution's name, so that
    derivatives work. The name only matters where that would be misleading:
    distributions also package other ones' package managers, which then have
    no package sources and would always report a system that's up to date.
    """
    found = {line.strip().rsplit("/", 1)[-1] for line in output.splitlines()}
    ids = {os_release.get("ID", ""), *os_release.get("ID_LIKE", "").split()}
    if ids & {"arch", "suse", "opensuse", "gentoo"}:
        return None
    if ids & {"fedora", "rhel", "centos"}:
        # Image-based variants (CoreOS, Silverblue, bootc) can't be updated by dnf.
        return Dnf if "dnf" in found and "ostree-booted" not in found else None
    if "alpine" in ids:
        return Apk if "apk" in found else None
    return next((manager for command, manager in _COMMANDS.items() if command in found), None)


def _command_failed(
    command: str, result: asyncssh.SSHCompletedProcess
) -> ServerCommandError:
    return ServerCommandError(
        "command_failed",
        command=command,
        error=str(result.stderr or "").strip() or f"exit {result.exit_status}",
    )


_UPGRADABLE_RE = re.compile(
    r"^(?P<name>[^/\s]+)/\S+\s+(?P<new>\S+)\s+\S+"
    r"(?:\s+\[upgradable from: (?P<current>[^\]]+)\])?"
)


def _parse_upgradable(output: str) -> list[UpgradablePackage]:
    """Parse `apt list --upgradable` output.

    Lines look like:
    openssl/stable-security 3.0.15-1~deb12u1 amd64 [upgradable from: 3.0.14-1~deb12u2]
    """
    packages: list[UpgradablePackage] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("Listing...") or "/" not in line:
            continue
        match = _UPGRADABLE_RE.match(line)
        if match:
            packages.append(
                UpgradablePackage(
                    name=match.group("name"),
                    new_version=match.group("new"),
                    current_version=match.group("current"),
                )
            )
        else:
            packages.append(UpgradablePackage(name=line.split("/", 1)[0].strip()))
    return packages


def _parse_needrestart(output: str) -> list[str]:
    """Parse `needrestart -b` output (lines like `NEEDRESTART-SVC: ssh.service`)."""
    services = []
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "NEEDRESTART-SVC" and value.strip():
            services.append(value.strip())
    return sorted(set(services))


def _parse_dnf_updates(output: str) -> list[UpgradablePackage]:
    """Parse `dnf check-update` output.

    Lines look like "openssl.x86_64  1:3.2.2-6.el9_5  baseos". Long ones may
    continue in the next line. DNF 4 also lists new packages that replace
    others, with the indented replaced package below.
    """
    packages: dict[str, UpgradablePackage] = {}
    name = None
    for line in output.splitlines():
        fields = line.split()
        if line[:1].isspace():
            if name is None or len(fields) != 2:
                name = None
                continue
            fields.insert(0, name)
        name = None
        if len(fields) == 1 and "." in fields[0]:
            name = fields[0]
        elif len(fields) == 3 and "." in fields[0] and re.match(r"(\d+:)?\w[^:]*-", fields[1]):
            packages[fields[0]] = UpgradablePackage(name=fields[0], new_version=fields[1])
    return list(packages.values())


def _parse_rpm_versions(output: str) -> dict[str, str]:
    """Return the installed version by package; of several (kernels), the newest one."""
    versions: dict[str, str] = {}
    for line in output.splitlines():
        name, _, version = line.strip().partition(" ")
        if version:
            # dnf leaves out the epoch if there is none.
            version = version.removeprefix("0:")
            versions[name] = max(versions.get(name, ""), version, key=version_key)
    return versions


def _parse_apk_simulation(output: str) -> list[UpgradablePackage]:
    """Parse `apk upgrade --simulate` output.

    Lines look like "(1/3) Upgrading musl (1.2.5-r8 -> 1.2.5-r9)" or
    "(2/3) Installing foo (1.0-r0)".
    """
    packages: dict[str, UpgradablePackage] = {}
    for action, name, versions in re.findall(
        r"^\(\s*\d+/\d+\) (\w+) (\S+) \(([^)]*)\)", output, re.M
    ):
        if action == "Purging":
            continue
        current, _, new = versions.rpartition(" -> ")
        packages[name] = UpgradablePackage(
            name=name, new_version=new, current_version=current or None
        )
    return list(packages.values())


def version_key(version: str) -> list[tuple[int, int, str]]:
    """Natural sort key, comparable to `sort -V` for kernel release strings."""
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in re.findall(r"\d+|\D+", version)
    ]
