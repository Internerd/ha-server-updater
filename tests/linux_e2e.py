"""End-to-end check of ServerConnection on a real system in a container.

Usage: python -m tests.linux_e2e <image>, e.g. alpine:3.23.0. Needs Docker and
internet access; use an older image, so that updates are pending. Logs in over
SSH as a user who may run exactly what the README's sudoers rule allows, and
installs all updates with the connection cut in between.
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import asyncssh

from custom_components.server_updater import ssh_client
from custom_components.server_updater.errors import (
    ServerCommandError,
    ServerConnectionError,
    ServerUpdaterError,
    ServerUpgradeRunningError,
)
from custom_components.server_updater.ssh_client import ServerConnection

README = Path(__file__).parent.parent / "README.md"
NAME = "server-updater-e2e"
USER = "ha_updater"
PASSWORD = "sudo password with $pecial 'characters'"

APT = """
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    openssh-server sudo systemd systemd-sysv dbus needrestart >/dev/null
# Otherwise every "apt-get update" deletes the packages an upgrade just downloaded.
RUN rm -f /etc/apt/apt.conf.d/docker-clean
RUN useradd -m -s /bin/bash ha_updater
CMD ["/sbin/init"]
"""
# Fedora's sshd and sudo come from the release itself, without updates.
DNF = """
RUN dnf -y -q install --disablerepo='*updates*' openssh-server sudo systemd dbus \
    procps-ng shadow-utils {plugins} >/dev/null
# The current systemd doesn't run with the OpenSSL of older images.
RUN dnf -y -q upgrade --disablerepo='*updates*' openssl-libs >/dev/null
RUN systemctl enable sshd && useradd -m -s /bin/bash ha_updater
CMD ["/sbin/init"]
"""
APK = """
RUN apk add -q --no-cache openssh sudo && ssh-keygen -A
RUN adduser -D ha_updater && echo "ha_updater:*" | chpasswd -e
CMD ["/usr/sbin/sshd", "-D", "-e"]
"""


def docker(*args: str, check: bool = True, **kwargs) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, **kwargs)
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]}: {result.stdout[-3000:]}{result.stderr[-3000:]}")
    return result.stdout


def sh(command: str) -> str:
    """Run a command in the container as root."""
    return docker("exec", NAME, "sh", "-c", command)


def put(path: str, content: str, mode: str = "600") -> None:
    docker(
        "exec", "-i", NAME, "sh", "-c", f"mkdir -p $(dirname {path}); cat >{path}; chmod {mode} {path}",
        input=content,
    )


def sudoers(family: str) -> str:
    blocks = re.findall(r"^```\w*\n(.*?)^```$", README.read_text(encoding="utf-8"), re.S | re.M)
    return next(b for b in blocks if "NOPASSWD:" in b and family in b)


class E2E:
    def __init__(self, image: str) -> None:
        self.image = image
        self.family = (
            "apt-get" if image.startswith(("debian", "ubuntu"))
            else "apk" if image.startswith("alpine")
            else "dnf"
        )
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.pending: list[bool] = []
        self.host_key: str | None = None
        self.port = 0
        self.host_uptime = 0.0

    def connect(self, username: str = USER, **kwargs) -> ServerConnection:
        return ServerConnection(
            host="127.0.0.1",
            port=self.port,
            username=username,
            private_key=self.key.export_private_key().decode(),
            host_key=self.host_key,
            on_host_key_learned=lambda key: setattr(self, "host_key", key),
            on_upgrade_pending=self.pending.append,
            **kwargs,
        )

    def start(self) -> None:
        dockerfile = {"apt-get": APT, "dnf": DNF, "apk": APK}[self.family].replace(
            "{plugins}", "dnf5-plugins" if "fedora" in self.image else "dnf-plugins-core"
        )
        with tempfile.TemporaryDirectory() as context:
            docker("build", "-t", NAME, "-f", "-", context, input=f"FROM {self.image}{dockerfile}")
        docker("rm", "-f", NAME, check=False)
        options = (
            ["--init"] if self.family == "apk"
            else ["--privileged", "--cgroupns=private", "--tmpfs", "/run", "--tmpfs", "/tmp"]
        )
        docker("run", "-d", "--name", NAME, "-p", "127.0.0.1::22", *options, NAME)
        self.host_uptime = float(Path("/proc/uptime").read_text().split()[0])
        self._read_port()
        home = f"/home/{USER}"
        put(f"{home}/.ssh/authorized_keys", self.key.export_public_key().decode())
        sh(f"chown -R {USER} {home}/.ssh; chmod 700 {home}/.ssh")
        put("/etc/sudoers.d/ha-server-updater", sudoers(self.family), "440")
        sh("visudo -c")
        # Alpine's usual login, without sudo.
        sh(f"mkdir -p /root/.ssh && cp {home}/.ssh/authorized_keys /root/.ssh/ && chown -R root /root/.ssh")

    def install_library_later(self) -> None:
        """Reinstall glibc in a way that needs-restarting notices.

        It takes the processes of a container for younger than they are, by the
        uptime of the host. So the time of the installation has to be shifted, too.
        """
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "time.c")
            source.write_text(
                "long time(long *t) {\n"
                "  long r;\n"
                '  __asm__ volatile("syscall" : "=a"(r) : "0"(201L), "D"(0L) : "rcx", "r11", "memory");\n'
                f"  r += {int(self.host_uptime) + 1};\n"
                "  if (t) *t = r;\n"
                "  return r;\n}\n"
            )
            library = Path(directory, "time.so")
            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-nostdlib", "-ffreestanding", "-o", library, source],
                check=True,
            )
            docker("cp", str(library), f"{NAME}:/usr/lib64/time.so")
        sh("LD_PRELOAD=/usr/lib64/time.so dnf -y -q reinstall glibc")

    def _read_port(self) -> None:
        self.port = int(docker("port", NAME, "22").splitlines()[0].rsplit(":", 1)[1])

    async def wait(self) -> None:
        for _ in range(60):
            try:
                async with self.connect():
                    return
            except ServerConnectionError as err:
                error = err
                await asyncio.sleep(1)
        raise RuntimeError(f"No login: {error!r} {error.__cause__!r}")

    async def check(self, **kwargs):
        async with self.connect(**kwargs) as conn:
            result = await conn.async_check_updates()
        print(
            f"   {result.os_version}: {result.update_count} updates, reboot "
            f"{result.reboot_required} {result.reboot_required_packages}, kernel "
            f"{result.running_kernel} / {result.newest_kernel}, services "
            f"{result.services_to_restart}"
        )
        for package in result.packages[:4]:
            print(f"     {package.name}: {package.current_version} -> {package.new_version}")
        return result

    async def run(self) -> None:
        self.start()
        await self.wait()

        print("== Login and sudo")
        async with self.connect() as conn:
            print("  ", await conn.async_test_connection())

        print("== Pending updates")
        before = await self.check()
        assert before.update_count, "Choose an older image"
        assert all(p.new_version and p.name for p in before.packages)
        # New dependencies have no installed version.
        known = [p for p in before.packages if p.current_version]
        assert known and all(p.current_version != p.new_version for p in known)
        assert not before.kernel_reboot_required
        cached = await self.check(refresh_apt_cache=False)
        assert cached.update_count == before.update_count

        print("== Upgrade, with Home Assistant stopped in between")
        conn = self.connect()

        async def stop(manager):
            conn._conn.abort()
            raise asyncio.CancelledError

        conn._async_follow_upgrade = stop
        async with conn:
            try:
                await conn.async_apply_updates()
            except asyncio.CancelledError:
                pass
        assert self.pending == [True]
        async with self.connect() as conn:
            manager = await conn._async_get_package_manager()
            state = await conn._async_upgrade_state(manager)
            print("   state after reconnecting:", state)
            assert state == "running", "The upgrade doesn't run independently"
            try:
                await conn.async_apply_updates()
            except ServerCommandError as err:
                assert err.translation_key == "upgrade_already_running"
            else:
                raise AssertionError("Started a second upgrade")
            # Home Assistant checks the server before it follows the upgrade.
            start = time.time()
            try:
                await self.check()
            except ServerUpgradeRunningError:
                assert self.family == "dnf"
            assert time.time() - start < 20
            await conn.async_finish_upgrade()
            assert self.pending == [True, False]
            assert await conn._async_upgrade_state(manager) == "none"

        after = await self.check()
        assert after.update_count == 0, [p.name for p in after.packages]
        if self.family == "dnf":
            assert after.services_to_restart is not None
            # Updated in any older image, so this must be noticed.
            updated = {p.name.rsplit(".", 1)[0] for p in before.packages}
            if updated & {"glibc", "systemd"}:
                assert after.reboot_required and after.reboot_required_packages

        print("== Nothing to do")
        async with self.connect() as conn:
            await conn.async_apply_updates()

        if self.family == "dnf":
            self.install_library_later()
            print(sh("dnf -q needs-restarting -s; echo rc=$?; dnf -q needs-restarting -r; echo rc=$?"))
            after = await self.check()
            assert "sshd.service" in after.services_to_restart

        print("== Restarting services")
        safe, excluded = ssh_client.split_restartable_services(after.services_to_restart or [])
        print("  ", safe, excluded)
        if safe:
            async with self.connect() as conn:
                await conn.async_restart_services(safe)
            await self.wait()
            again = await self.check()
            assert not set(safe) & set(again.services_to_restart)

        print("== Failing upgrade")
        broken = {
            "apt-get": "echo broken >/etc/apt/apt.conf.d/99broken",
            "dnf": "printf '[broken]\\nname=b\\nbaseurl=http://127.0.0.1:9/\\nskip_if_unavailable=0\\n'"
            " >/etc/yum.repos.d/broken.repo",
            "apk": "cp /etc/apk/world /root/world; echo 'no-such-package' >>/etc/apk/world",
        }[self.family]
        repaired = {
            "apt-get": "rm /etc/apt/apt.conf.d/99broken",
            "dnf": "rm /etc/yum.repos.d/broken.repo",
            "apk": "mv /root/world /etc/apk/world",
        }[self.family]
        sh(broken)
        ssh_client.APT_FETCH_RETRY_DELAY = 1
        for action in ("async_apply_updates", "async_check_updates"):
            try:
                async with self.connect() as conn:
                    await getattr(conn, action)()
            except ServerUpdaterError as err:
                print("  ", err.translation_key, err.translation_placeholders)
                assert err.translation_key == "command_failed"
            else:
                raise AssertionError(f"{action} didn't fail")
        sh(repaired)
        async with self.connect() as conn:
            await conn.async_apply_updates()

        print("== As root, without sudo")
        async with self.connect("root", use_sudo=False) as conn:
            await conn.async_test_connection()
            assert (await conn.async_check_updates()).update_count == 0
            await conn.async_apply_updates()

        print("== Sudo with a password")
        put("/etc/sudoers.d/ha-server-updater", f"{USER} ALL=(ALL) ALL\n", "440")
        docker("exec", "-i", NAME, "chpasswd", input=f"{USER}:{PASSWORD}\n")
        async with self.connect(sudo_password=PASSWORD) as conn:
            await conn.async_test_connection()
            await conn.async_apply_updates()
        try:
            async with self.connect() as conn:
                await conn.async_test_connection()
        except ServerConnectionError as err:
            assert err.translation_key == "sudo_check_failed"
        else:
            raise AssertionError("Worked without the password")

        print("== Reboot")
        put("/etc/sudoers.d/ha-server-updater", sudoers(self.family), "440")
        async with self.connect() as conn:
            await conn.async_reboot()
        for _ in range(60):
            if docker("inspect", "-f", "{{.State.Running}}", NAME).strip() == "false":
                break
            await asyncio.sleep(1)
        else:
            raise AssertionError("Didn't shut down")
        docker("start", NAME)
        self._read_port()
        await self.wait()
        assert (await self.check()).update_count == 0


async def main() -> None:
    e2e = E2E(sys.argv[1])
    try:
        await e2e.run()
    except BaseException:
        for command in (
            "echo DIAG; dnf -q needs-restarting; rpm -q --qf '%{INSTALLTIME} %{NAME}\n' glibc; date +%s;"
            "cat /proc/uptime; stat -c %Y /proc/1; cut -d' ' -f22 /proc/$(pgrep -o sshd)/stat;"
            "grep libc /proc/$(pgrep -o sshd)/smaps; ps -ef | head -40;"
            "cat $(rpm -ql python3-dnf-plugins-core | grep needs_restarting.py$); echo ENDDIAG",
            "cat /etc/os-release | head -3",
            "journalctl --no-pager --lines=60 2>/dev/null",
            f"ls -la /home/{USER}/.server-updater-upgrade; cat /home/{USER}/.server-updater-upgrade/*",
        ):
            print(docker("exec", NAME, "sh", "-c", command, check=False))
        print(docker("logs", "--tail", "30", NAME, check=False))
        raise
    print("All checks passed")


logging.basicConfig()
logging.getLogger("custom_components.server_updater").setLevel(logging.DEBUG)
asyncio.run(main())
