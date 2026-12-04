"""Platform provider for Linux: target mounts, fstab, live-only files, unmount.

System settings (hostname, locale, keymap, timezone) live in the sysconfig
providers, because their files differ between Linux families.
"""

from pathlib import Path
from typing import List, Optional
import os
import shutil

from mocinha.core.errors import ExecutionError, VerificationError
from mocinha.core.events import EventPhase, EventStream
from mocinha.core.provider import ExecutionContext, ProviderContract
from mocinha.providers import base
from mocinha.providers.base import (
    CommandRunner,
    read_blkid_uuid,
    remove_target_paths,
    verify_target_files,
    verify_target_paths_absent,
    write_target_files,
)


def mounts_beneath(path: str, mounts_file: str = "/proc/self/mounts") -> List[str]:
    """Mount points strictly below `path` (octal escapes in /proc/self/mounts decoded)."""
    base = os.path.normpath(path).rstrip("/") + "/"
    try:
        lines = Path(mounts_file).read_text().splitlines()
    except OSError:
        return []
    points = [l.split()[1].encode().decode("unicode_escape") for l in lines if len(l.split()) > 1]
    return [p for p in points if p.startswith(base)]


class LinuxPlatformProvider(ProviderContract):
    """Linux platform lifecycle manager."""

    def __init__(self, name: str = "linux", event_stream: Optional[EventStream] = None) -> None:
        super().__init__(name=name, event_stream=event_stream)
        self.runner = CommandRunner(event_stream=self.events)

    def capabilities(self) -> List[str]:
        return ["platform", "linux"]

    def validate(self, context: ExecutionContext) -> None:
        if not shutil.which("mount"):
            raise ExecutionError(
                message="mount utility not found.",
                cause="mount binary is required for platform operations.",
                failed_operation="Validate mount utility",
            )
        if not shutil.which("umount"):
            raise ExecutionError(
                message="umount utility not found.",
                cause="umount binary is required for platform operations.",
                failed_operation="Validate umount utility",
            )
        # Regression (pine-d77): BusyBox's umount has no -R, which unmounting the
        # target needs; found only at cleanup, after the disk was written.
        if os.path.basename(os.path.realpath(shutil.which("umount"))) == "busybox":
            raise ExecutionError(
                message="umount is BusyBox's applet, which cannot unmount the target recursively (umount -R).",
                cause="The Linux platform provider unmounts the target tree with util-linux's umount -R.",
                failed_operation="Validate umount utility",
                current_state="No disk has been modified.",
                possible_recovery="Install util-linux's mount/umount in the live (Alpine: the mount and umount packages).",
            )
        if not shutil.which("blkid"):
            raise ExecutionError(
                message="blkid utility not found.",
                cause="blkid is required to write durable UUID entries into /etc/fstab.",
                failed_operation="Validate blkid utility",
                possible_recovery="Install util-linux in the live image.",
            )
        # Nothing may already be mounted on the staging directory
        if os.path.ismount(context.target_mount):
            raise ExecutionError(
                message=f"Target staging path '{context.target_mount}' is already a mount point.",
                cause="Mounting the target there would hide or mix with another filesystem.",
                failed_operation="Validate target mount safety",
                current_state=f"{context.target_mount} is mounted",
                possible_recovery="Unmount it or choose another staging directory.",
            )
        # ... nor below it: mounting the target would hide those filesystems (regression: the
        # liveslak live mounts its modules at /mnt/live and its copy source at /mnt/liveslakfs)
        beneath = mounts_beneath(context.target_mount)
        if beneath:
            raise ExecutionError(
                message=f"Filesystems are mounted below the target staging path '{context.target_mount}'.",
                cause="Mounting the target there would hide them (e.g. the live's own copy source).",
                failed_operation="Validate target mount safety",
                current_state=f"Mounted below it: {beneath[:8]}",
                possible_recovery="Choose another staging directory ([install].target_mount in the manifest, or --mount).",
            )

    def prepare(self, context: ExecutionContext) -> None:
        Path(context.target_mount).mkdir(parents=True, exist_ok=True)


    def mount_target(self, context: ExecutionContext) -> None:
        target_root = Path(context.target_mount)
        target_root.mkdir(parents=True, exist_ok=True)

        root_dev = context.target_partitions.get("root")
        if not root_dev:
            raise ExecutionError(
                message="Cannot mount target: Root partition device is unknown.",
                cause="Partition step did not set target root partition in context.",
                failed_operation="Mount target root",
                possible_recovery="Verify storage partitioning step.",
            )

        self.events.action(EventPhase.PREPARE, f"Mounting root {root_dev} -> {target_root}")
        self.runner.run(["mount", root_dev, str(target_root)], phase=EventPhase.PREPARE, check=True)

        # Mount the ESP where the manifest places it
        if "esp" in context.target_partitions:
            esp_dev = context.target_partitions["esp"]
            esp_mount = target_root / context.metadata["esp_mountpoint"].lstrip("/")
            esp_mount.mkdir(parents=True, exist_ok=True)
            self.events.action(EventPhase.PREPARE, f"Mounting ESP {esp_dev} -> {esp_mount}")
            self.runner.run(["mount", esp_dev, str(esp_mount)], phase=EventPhase.PREPARE, check=True)

    def generate_fstab(self, context: ExecutionContext) -> None:
        target_root = Path(context.target_mount)
        fstab_file = target_root / "etc" / "fstab"
        fstab_file.parent.mkdir(parents=True, exist_ok=True)

        self.events.action(EventPhase.CONFIGURE, f"Generating {fstab_file}")

        entries = ["# /etc/fstab generated by Mocinha Installer\n"]
        for role, dev in context.target_partitions.items():
            dev_id = f"UUID={read_blkid_uuid(self.runner, dev)}"
            if role == "root":
                fs, opts = context.metadata["root_filesystem"], context.metadata["root_mount_options"]
                entries.append(f"{dev_id:<42} /         {fs:<7} {opts}    0 1\n")
            elif role == "esp":
                mp, opts = context.metadata["esp_mountpoint"], context.metadata["esp_mount_options"]
                entries.append(f"{dev_id:<42} {mp:<9} vfat    {opts} 0 2\n")
            elif role == "swap":
                entries.append(f"{dev_id:<42} none      swap    defaults 0 0\n")

        entries += [f"{line}\n" for line in context.metadata.get("fstab_extra", [])]
        fstab_file.write_text("".join(entries))

    def verify_mounted(self, context: ExecutionContext) -> None:
        mounts = {"root": Path(context.target_mount)}
        if "esp" in context.target_partitions:
            mounts["esp"] = Path(context.target_mount) / context.metadata["esp_mountpoint"].lstrip("/")
        for role, path in mounts.items():
            if not os.path.ismount(path):
                raise VerificationError(
                    message=f"Target {role} filesystem is not mounted at {path}.",
                    cause="The mount command did not leave an active mount point.",
                    failed_operation=f"Verify {role} mount",
                    current_state=f"{path} is not a mount point",
                    possible_recovery="Check the mount output in the event log.",
                )
        self.events.info(EventPhase.VERIFY, f"Target mounts verified: {[str(p) for p in mounts.values()]}")

    def verify_fstab(self, context: ExecutionContext) -> None:
        fstab_file = Path(context.target_mount) / "etc" / "fstab"
        if not fstab_file.is_file():
            raise VerificationError(
                message=f"Target fstab file missing at {fstab_file}.",
                cause="fstab generation did not write the file.",
                failed_operation="Verify target fstab",
                current_state="Missing /etc/fstab",
                possible_recovery="Re-run fstab generation step.",
            )
        entries = [line.split() for line in fstab_file.read_text().splitlines() if line.strip() and not line.startswith("#")]
        if not any(len(e) >= 2 and e[1] == "/" and e[0].startswith("UUID=") for e in entries):
            raise VerificationError(
                message="Target fstab has no UUID-based root (/) entry.",
                cause="The generated fstab does not mount the root filesystem durably.",
                failed_operation="Verify target fstab root entry",
                current_state=fstab_file.read_text().strip(),
                possible_recovery="Re-run fstab generation step.",
            )
        self.events.info(EventPhase.VERIFY, f"Target fstab verified ({len(entries)} entries).")

    def unmount_target(self, context: ExecutionContext) -> None:
        target_root = context.target_mount
        self.events.action(EventPhase.CLEANUP, f"Unmounting target hierarchy at {target_root}")
        self.runner.run(["sync"], phase=EventPhase.CLEANUP, check=True)
        self.runner.run(["umount", "-R", target_root], phase=EventPhase.CLEANUP, check=True)

    def verify_unmounted(self, context: ExecutionContext) -> None:
        if os.path.ismount(context.target_mount):
            raise VerificationError(
                message=f"Target is still mounted at {context.target_mount}.",
                cause="umount did not release the target filesystem.",
                failed_operation="Verify target unmount",
                current_state=f"{context.target_mount} is still a mount point",
                possible_recovery="Check for processes holding files on the target (fuser -m).",
            )
        self.events.info(EventPhase.VERIFY, f"Target unmounted from {context.target_mount}.")

    def remove_live_only_files(self, context: ExecutionContext) -> None:
        remove_target_paths(context.target_mount, context.metadata["live_only_files"], self.events)

    def verify_live_only_files_removed(self, context: ExecutionContext) -> None:
        verify_target_paths_absent(context.target_mount, context.metadata["live_only_files"], self.events)

    def copy_live_files(self, context: ExecutionContext) -> None:
        base.copy_live_files(context.target_mount, context.metadata.get("live_files", []), self.events)

    def verify_live_files(self, context: ExecutionContext) -> None:
        base.verify_live_files(context.target_mount, context.metadata.get("live_files", []), self.events)

    def write_target_files(self, context: ExecutionContext) -> None:
        write_target_files(context.target_mount, context.metadata["target_files"], self.events)

    def verify_target_files(self, context: ExecutionContext) -> None:
        verify_target_files(context.target_mount, context.metadata["target_files"], self.events)

    def apply(self, context: ExecutionContext) -> None:
        pass

    def verify(self, context: ExecutionContext) -> None:
        target_root = Path(context.target_mount)
        fstab_file = target_root / "etc" / "fstab"
        if not fstab_file.is_file():
            raise VerificationError(
                message=f"Target fstab file missing at {fstab_file}.",
                cause="Platform configuration did not generate /etc/fstab.",
                failed_operation="Verify target fstab",
                current_state="Missing /etc/fstab",
                possible_recovery="Re-run fstab generation step.",
            )
        passwd_file = target_root / "etc" / "passwd"
        if not passwd_file.is_file():
            raise VerificationError(
                message=f"Target passwd file missing at {passwd_file}.",
                cause="Essential user database not found on target root filesystem.",
                failed_operation="Verify target user accounts",
                current_state="Missing /etc/passwd",
                possible_recovery="Re-run deployment step.",
            )
        self.events.info(EventPhase.VERIFY, "Target platform configuration verified (/etc/fstab, /etc/passwd).")

    def cleanup(self, context: ExecutionContext) -> None:
        # Best-effort on the failure path; the unmount step itself is strict.
        if os.path.ismount(context.target_mount):
            self.runner.run(["sync"], phase=EventPhase.CLEANUP, check=False)
            self.runner.run(["umount", "-R", context.target_mount], phase=EventPhase.CLEANUP, check=False)

