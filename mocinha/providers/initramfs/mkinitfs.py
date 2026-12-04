"""Initramfs provider using mkinitfs (Alpine Linux; pine-d77).

Runs the target's own `mkinitfs [args] <kernel version>` in a chroot of the
target, once per installed kernel, with the target's /etc/mkinitfs/mkinitfs.conf
(its features= line is remaster policy: the package default, or a
[[target_files]] entry). The kernel package's own trigger already ran mkinitfs
during deployment; running it again after the target is configured is what
setup-disk does too (it writes mkinitfs.conf first), and it makes the image
match the final configuration.

Alpine names kernels and images by flavor, not by version:
/lib/modules/<version>-<flavor> (e.g. 6.12.10-0-lts) boots /boot/vmlinuz-<flavor>
with /boot/initramfs-<flavor> (mkinitfs's default output). The entries are
published in context.metadata["boot_entries"] for the bootloader provider.
"""

from pathlib import Path
from typing import Dict, List, Optional
import shutil

from mocinha.core.errors import ExecutionError, VerificationError
from mocinha.core.events import EventPhase, EventStream
from mocinha.core.provider import ExecutionContext, ProviderContract
from mocinha.providers.base import CommandRunner, run_in_target


def boot_entries(root: Path) -> List[Dict[str, object]]:
    entries: List[Dict[str, object]] = []
    for modules in ("lib/modules", "usr/lib/modules"):
        base = root / modules
        if not base.is_dir() or base.is_symlink():
            continue
        for kdir in sorted(p for p in base.iterdir() if p.is_dir()):
            flavor = kdir.name.rsplit("-", 1)[-1]
            if "-" in kdir.name and (root / "boot" / f"vmlinuz-{flavor}").is_file() \
                    and kdir.name not in {e["version"] for e in entries}:
                entries.append({"name": f"Linux {flavor} ({kdir.name})", "version": kdir.name, "flavor": flavor,
                                "kernel": f"/boot/vmlinuz-{flavor}", "initrd": f"/boot/initramfs-{flavor}"})
    return entries


class MkinitfsProvider(ProviderContract):
    def __init__(self, name: str = "mkinitfs", event_stream: Optional[EventStream] = None) -> None:
        super().__init__(name=name, event_stream=event_stream)
        self.runner = CommandRunner(event_stream=self.events)

    def capabilities(self) -> List[str]:
        return ["initramfs", "mkinitfs"]

    def validate(self, context: ExecutionContext) -> None:
        if not (shutil.which("arch-chroot") or shutil.which("chroot")):
            raise ExecutionError(message="No chroot tool found to run mkinitfs on the target.",
                                 cause="Neither arch-chroot nor chroot is in PATH.",
                                 failed_operation="Validate chroot availability")

    def apply(self, context: ExecutionContext) -> None:
        root = Path(context.target_mount)
        if not any((root / d / "mkinitfs").exists() for d in ("sbin", "usr/sbin", "bin", "usr/bin")):
            raise ExecutionError(message="mkinitfs not found on the target.",
                                 cause="The initramfs is generated with the installed system's own mkinitfs.",
                                 failed_operation="Locate mkinitfs on the target",
                                 possible_recovery="Install the mkinitfs package on the target.")
        entries = boot_entries(root)
        if not entries:
            raise ExecutionError(message="No kernel found on the target.",
                                 cause="No /lib/modules/<version>-<flavor> has a matching /boot/vmlinuz-<flavor>.",
                                 failed_operation="Discover target kernels",
                                 possible_recovery="Install a kernel package (e.g. linux-lts) on the target.")
        args = list(context.metadata.get("initramfs_args", []))
        for e in entries:
            self.events.action(EventPhase.CONFIGURE, f"Generating {e['initrd']} for {e['version']} with mkinitfs")
            run_in_target(self.runner, str(root), ["mkinitfs"] + args + [str(e["version"])])
        context.metadata["boot_entries"] = entries

    def verify(self, context: ExecutionContext) -> None:
        root = Path(context.target_mount)
        entries = boot_entries(root)
        problems = [] if entries else ["no kernel with modules found on the target"]
        for e in entries:
            for key in ("kernel", "initrd"):
                p = root / str(e[key]).lstrip("/")
                if not p.is_file() or p.stat().st_size == 0:
                    problems.append(f"{e['name']}: {key} {e[key]} missing or empty")
        if problems:
            raise VerificationError(message="Kernel/initramfs images are incomplete on the target.", cause="; ".join(problems),
                                    failed_operation="Verify kernel and initramfs images",
                                    possible_recovery="Inspect the mkinitfs output in the event log.")
        context.metadata["boot_entries"] = entries
        self.events.info(EventPhase.VERIFY, f"Boot images verified: {[e['name'] for e in entries]}")
