"""Installation plan resolver.

Reconciles machine facts, manifest intent, user choices, and provider constraints.
Produces a validated, staged, non-destructive InstallationPlan.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import re

from mocinha.core.errors import ResolutionError
from mocinha.core.events import EventPhase, EventStream
from mocinha.core.manifest import PACKAGE_NAME, Manifest
from mocinha.core.plan import InstallationPlan, PlanStep, TargetSummary
from mocinha.core.probe import DiskDevice, FirmwareType, SystemFacts, SystemProbe
from mocinha.core.provider import ProviderRegistry
from mocinha.core.services import ServiceCategory, ServiceGraph, ServiceItem


@dataclass
class UserChoices:
    """User selections from GUI or CLI before planning."""

    target_disk: str
    bootloader: str
    username: str
    password: str
    hostname: Optional[str] = None  # required; no invented default
    # None: lock the root account on the target (administration through the primary user)
    root_password: Optional[str] = None
    # Extra kernel command-line arguments chosen by the user (e.g. a serial console)
    kernel_args: List[str] = field(default_factory=list)
    # None: keep the live system's setting
    locale: Optional[str] = None
    keymap: Optional[str] = None
    timezone: Optional[str] = None
    selected_services: Set[str] = field(default_factory=set)
    # Online components (AGENTS.md "Online rules"): None = as the manifest declares;
    # False = decline optional ones; extra packages/AUR packages chosen by the user
    online: Optional[bool] = None
    online_packages: List[str] = field(default_factory=list)
    aur_packages: List[str] = field(default_factory=list)
    # Bootstrap installs (level B): kernel package among [bootstrap].kernels; None = the first one
    kernel: Optional[str] = None
    # Package mirror chosen from [online].mirror_list; None = the distribution's default
    mirror: Optional[str] = None
    # Primary user's full name (passwd GECOS field); None = none
    full_name: Optional[str] = None
    # Automatic login of the primary user, when [users].autologin offers it; None = its default
    autologin: Optional[bool] = None
    # Partition table among [install].bios_partition_tables on BIOS; None = the first one
    partition_table: Optional[str] = None


# Firmware each bootloader can boot from (a fact about the bootloader, not a policy);
# bootloaders not listed are assumed to support both and are checked by their provider.
BOOTLOADER_FIRMWARE: Dict[str, Set[str]] = {
    "lilo": {"BIOS"},
    "syslinux": {"BIOS"},
    "elilo": {"UEFI"},
    "systemd-boot": {"UEFI"},
}

HOSTNAME_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")
# Shape checks only; providers check that the values exist on the system
LOCALE_RE = re.compile(r"^[A-Za-z0-9_.@-]+$")
KEYMAP_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$")


class InstallationResolver:
    """Reconciles facts, manifest, user choices and constraints into a Plan."""

    def __init__(
        self,
        facts: SystemFacts,
        manifest: Manifest,
        registry: ProviderRegistry,
        event_stream: Optional[EventStream] = None,
        reprobe: Optional[Callable[[], SystemFacts]] = None,
    ) -> None:
        self.facts = facts
        self.manifest = manifest
        self.registry = registry
        self.events = event_stream or EventStream()
        # Fresh probe used to re-check the target right before execution
        self.reprobe = reprobe or (lambda: SystemProbe(self.events).probe_facts())

    def resolve(self, choices: UserChoices) -> InstallationPlan:
        self.events.info(EventPhase.RESOLVE, "Starting resolution of installation plan...")

        # 0. Validate Platform Compatibility (Offline-first: BOOTED LIVE -> TARGET DISK)
        if self.manifest.system.platform != self.facts.platform_name:
            raise ResolutionError(
                message=f"Platform mismatch: Manifest specifies '{self.manifest.system.platform}', but running host is '{self.facts.platform_name}'.",
                cause=f"Mocinha is offline-first ('BOOTED LIVE -> TARGET DISK'). It cannot install a {self.manifest.system.platform} system from a {self.facts.platform_name} host environment.",
                failed_operation="Validate host platform against manifest",
                current_state=f"Host platform: {self.facts.platform_name}; Manifest: {self.manifest.system.platform}",
                possible_recovery=f"Boot a native {self.manifest.system.platform} live system or use a manifest matching this platform.",
            )

        # 1. Validate Target Disk
        disk = self._check_target_disk(self.facts, choices.target_disk)

        # 2. Validate Bootloader Compatibility
        # Rule in plano.md: "UEFI/BIOS does not choose the bootloader.
        # Never silently replace an impossible requested bootloader with GRUB."
        req_boot = choices.bootloader.lower()
        if req_boot not in [b.lower() for b in self.manifest.boot.available]:
            raise ResolutionError(
                message=f"Bootloader '{choices.bootloader}' is not supported by this live remaster.",
                cause=f"The manifest declares supported bootloaders: {self.manifest.boot.available}",
                failed_operation="Check bootloader availability",
                current_state=f"Requested: {choices.bootloader}",
                possible_recovery=f"Choose one of: {', '.join(self.manifest.boot.available)}",
            )

        firmware = "UEFI" if self.facts.firmware == FirmwareType.UEFI else "BIOS"
        supported = BOOTLOADER_FIRMWARE.get(req_boot, {"BIOS", "UEFI"})
        if firmware not in supported:
            compatible = [b for b in self.manifest.boot.available
                          if firmware in BOOTLOADER_FIRMWARE.get(b.lower(), {"BIOS", "UEFI"})]
            raise ResolutionError(
                message=f"Bootloader '{choices.bootloader}' cannot boot in {firmware} mode.",
                cause=f"Machine firmware is {firmware}, but {choices.bootloader} only supports "
                      f"{' and '.join(sorted(supported))}.",
                failed_operation="Validate bootloader firmware compatibility",
                current_state=f"Firmware: {firmware}, Bootloader: {choices.bootloader}",
                possible_recovery=(f"Choose a bootloader for {firmware} among the remaster's: {', '.join(compatible)}"
                                   if compatible else f"This remaster declares no bootloader for {firmware}."),
            )
        partition_table = self._partition_table(firmware, choices.partition_table)
        swap_size = self._swap_size(disk.size_bytes)

        # 3. Resolve Service Graph
        service_graph = self._build_service_graph()
        service_res = service_graph.resolve_service_graph(choices.selected_services)
        for expl in service_res.explanations:
            self.events.info(EventPhase.RESOLVE, f"Service resolution: {expl}")

        # 4. User and credentials
        if not choices.username:
            raise ResolutionError(
                message="Primary username cannot be empty.",
                cause="A persistent system requires at least one primary user account.",
                failed_operation="Validate user configuration",
                current_state="username=''",
                possible_recovery="Provide a valid username (e.g. 'user', 'admin').",
            )

        if not HOSTNAME_RE.match(choices.hostname or ""):
            raise ResolutionError(
                message=f"Invalid hostname: {choices.hostname!r}",
                cause="A hostname must be 1-63 letters, digits or hyphens, not starting or ending with a hyphen.",
                failed_operation="Validate hostname",
                current_state=f"hostname={choices.hostname!r}",
                possible_recovery="Choose a hostname such as 'my-laptop'.",
            )
        for label, value, pattern in (
            ("locale", choices.locale, LOCALE_RE),
            ("keymap", choices.keymap, KEYMAP_RE),
            ("timezone", choices.timezone, TIMEZONE_RE),
        ):
            if value is not None and not pattern.match(value):
                raise ResolutionError(
                    message=f"Invalid {label}: {value!r}",
                    cause=f"The {label} contains characters that cannot name a {label}.",
                    failed_operation=f"Validate {label}",
                    current_state=f"{label}={value!r}",
                    possible_recovery=f"Use a {label} such as 'pt_PT.UTF-8', 'pt-latin1' or 'Europe/Lisbon'.",
                )
        if self.manifest.users.root_password == "required" and not choices.root_password:
            raise ResolutionError(
                message="This system needs a root password.",
                cause="[users].root_password = \"required\" in the manifest (e.g. single-user mode asks for it).",
                failed_operation="Validate the root account",
                current_state="No root password was given.",
                possible_recovery="Choose a root password.",
            )
        if choices.full_name is not None and (":" in choices.full_name or "\n" in choices.full_name):
            raise ResolutionError(
                message="The full name cannot contain ':' or line breaks.",
                cause="It is stored in a ':'-separated field of the password database.",
                failed_operation="Validate the full name",
                current_state=f"full_name={choices.full_name!r}",
                possible_recovery="Remove the ':' from the full name.",
            )
        autologin = self._autologin(choices.autologin)
        root_account = "password set" if choices.root_password else "locked"

        live_only = self.manifest.live_only
        target_files = self.manifest.target_files
        live_files = self.manifest.live_files
        packages = self.manifest.packages
        bootstrap = self._resolve_bootstrap(choices, service_res.enabled_services)

        # 5. Build Staged Steps
        steps: List[PlanStep] = [
            PlanStep(
                step_id="storage_partition",
                title=f"Partition disk {choices.target_disk} ({partition_table.upper()})",
                description=f"Initialize {partition_table.upper()} partition table on {choices.target_disk}",
                is_destructive=True,
                provider_name=self.manifest.providers.storage or "storage",
            ),
            PlanStep(
                step_id="storage_format",
                title="Format target partitions",
                description="Create filesystems (EFI system partition if UEFI, root filesystem)",
                is_destructive=True,
                provider_name=self.manifest.providers.filesystem or "filesystem",
            ),
            PlanStep(
                step_id="target_mount",
                title="Mount target filesystem hierarchy",
                description="Mount target root and ESP at the staging directory",
                is_destructive=False,
                provider_name="platform",
            ),
            PlanStep(
                step_id="deployment_copy",
                title=(f"Bootstrap the system from the repositories via {self.manifest.providers.deployment} (requires network)"
                       if bootstrap else f"Deploy the system via {self.manifest.install.method}"),
                description=(
                    f"Install {len(bootstrap['packages'])} packages (and their dependencies) from the live's mirrors: "
                    f"{bootstrap['packages']}"
                    if bootstrap else
                    f"Install packages from {self.manifest.install.source}: collections {packages.collections}, "
                    f"extra {packages.install}, local {packages.local}"
                    if packages else
                    f"Transfer live root contents to target mount using {self.manifest.install.method}"
                ),
                is_destructive=True,
                provider_name=self.manifest.providers.deployment or "deployment",
            ),
        ] + ([
            PlanStep(
                step_id="remove_live_only_packages",
                title="Remove live-only packages from target",
                description=f"Uninstall {live_only.packages} with the target's package manager "
                            f"({self.manifest.providers.packages}), with their configuration and unneeded dependencies",
                is_destructive=False,
                provider_name=self.manifest.providers.packages,
            ),
        ] if live_only.packages else []) + [
            PlanStep(
                step_id="remove_live_only_files",
                title="Remove live-only files from target",
                description=f"Delete {len(live_only.files)} live-session file(s) declared in the manifest: {live_only.files}",
                is_destructive=False,
                provider_name="platform",
            ),
        ] + ([
            PlanStep(
                step_id="copy_live_files",
                title="Copy live files to the target",
                description=f"Copy {len(live_files)} file(s)/directories from the running live system: "
                            f"{[(f.source, f.path) for f in live_files]}",
                is_destructive=False,
                provider_name="platform",
            ),
        ] if live_files else []) + [
            PlanStep(
                step_id="write_target_files",
                title="Write installed-system configuration files",
                description=f"Write {len(target_files)} file(s) whose installed content differs from the live: {[f.path for f in target_files]}",
                is_destructive=False,
                provider_name="platform",
            ),
            PlanStep(
                step_id="configure_hostname",
                title=f"Set hostname '{choices.hostname}'",
                description="Write the target hostname configuration",
                is_destructive=False,
                provider_name="sysconfig",
            ),
            PlanStep(
                step_id="configure_locale",
                title=(
                    f"Set locale {choices.locale or '(live)'}, keymap {choices.keymap or '(live)'}, "
                    f"timezone {choices.timezone or '(live)'}"
                ),
                description="Generate the locale and write locale, console keymap and timezone configuration",
                is_destructive=False,
                provider_name="sysconfig",
            ),
            PlanStep(
                step_id="configure_fstab",
                title="Generate filesystem table (/etc/fstab)",
                description="Write persistent partition mounts using durable UUIDs/labels",
                is_destructive=False,
                provider_name="platform",
            ),
        ]

        if self.manifest.providers.initramfs and self.manifest.providers.initramfs.lower() != "none":
            steps.append(
                PlanStep(
                    step_id="configure_initramfs",
                    title="Generate kernel ramdisk (initramfs)",
                    description=f"Generate initial ramdisk on target using {self.manifest.providers.initramfs}",
                    is_destructive=False,
                    provider_name=self.manifest.providers.initramfs,
                )
            )

        online = self._resolve_online(choices)
        online_work = online and online["enabled"] and any(
            online.get(k) for k in ("packages", "aur", "repositories", "upgrade", "mirror", "grub_defaults"))
        if online_work:
            steps.append(PlanStep(
                step_id="install_online_components",
                title="Install online components (requires network)",
                description=self._describe_online(online),
                is_destructive=False,
                provider_name=self.manifest.providers.online,
            ))

        # Accounts after the online components, so skel files they ship reach the primary user
        steps.extend([
            PlanStep(
                step_id="configure_user",
                title=f"Create primary user '{choices.username}' and grant admin capability",
                description=(
                    f"Remove live-only users {live_only.users}; create user account in groups "
                    f"{self.manifest.users.groups}; root account: {root_account}"
                ),
                is_destructive=False,
                provider_name=self.manifest.providers.users,
            ),
            PlanStep(
                step_id="configure_services",
                title="Configure persistent services",
                description=(
                    f"Enable services on target: {service_res.enabled_services}; "
                    f"disable live-only services: {service_res.live_only_to_clean}; "
                    f"disable not-selected services: {service_res.deselected}; "
                    f"default boot target: {self.manifest.services.default_target or 'unchanged'}"
                    + (f"; runlevels: {self.manifest.services.runlevels} (others: the provider's default)"
                       if self.manifest.services.runlevels else "")
                ),
                is_destructive=False,
                provider_name=self.manifest.providers.services,
            ),
            PlanStep(
                step_id="install_bootloader",
                title=f"Install bootloader ({choices.bootloader})",
                description=f"Install and configure {choices.bootloader} on {choices.target_disk}",
                is_destructive=True,
                provider_name=choices.bootloader,
            ),
            PlanStep(
                step_id="target_verify",
                title="Verify target configuration and consistency",
                description="Inspect target filesystem, kernel, boot files, and service configs",
                is_destructive=False,
                provider_name="validation",
                verify_only=True,
            ),
            PlanStep(
                step_id="target_unmount",
                title="Unmount target and clean up",
                description="Cleanly unmount all target filesystems and sync caches",
                is_destructive=False,
                provider_name="platform",
            ),
        ])

        if autologin:
            at = next(i for i, step in enumerate(steps) if step.step_id == "configure_locale") + 1
            steps.insert(at, PlanStep(
                step_id="configure_autologin",
                title=f"Log '{choices.username}' in automatically",
                description="Configure automatic login of the primary user on the console that starts the desktop",
                is_destructive=False,
                provider_name="sysconfig",
            ))
        wireless, wireless_note = self._wireless_interface()
        if wireless:
            at = next(i for i, step in enumerate(steps) if step.step_id == "configure_locale") + 1
            steps.insert(at, PlanStep(
                step_id="configure_wireless",
                title=f"Set wireless interface {wireless}",
                description="Write this machine's wireless interface into the target's wireless network configuration",
                is_destructive=False,
                provider_name="sysconfig",
            ))

        summary = TargetSummary(
            disk=choices.target_disk,
            firmware=self.facts.firmware.value,
            partition_table=partition_table.upper(),
            filesystem=self.manifest.install.root_filesystem,
            bootloader=choices.bootloader,
            init=self.manifest.providers.services,
            services=service_res.enabled_services,
            live_only_removed=service_res.live_only_to_clean,
            username=choices.username,
            hostname=choices.hostname,
            root_account=root_account,
            live_only_users=list(live_only.users),
            locale=choices.locale,
            keymap=choices.keymap,
            timezone=choices.timezone,
            wireless=wireless_note,
            swap=swap_size,
            autologin=autologin if self.manifest.users.autologin else None,
        )

        # Everything providers need at execution time, except secrets
        metadata = {
            "system_id": self.manifest.system.id,
            "system_name": self.manifest.system.name,
            "username": choices.username,
            "hostname": choices.hostname,
            "firmware": self.facts.firmware.value,
            "enabled_services": service_res.enabled_services,
            "live_only_to_clean": service_res.live_only_to_clean,
            "deselected_services": service_res.deselected,
            "install_source": self.manifest.install.source,
            "live_only_users": list(live_only.users),
            "live_only_files": list(live_only.files),
            "live_only_packages": list(live_only.packages),
            "target_files": list(target_files),
            "live_files": list(live_files),
            "packages": packages,
            "initramfs_args": list(self.manifest.initramfs.args),
            "efi_id": self.manifest.boot.efi_id or self.manifest.system.id,
            "grub_removable": self.manifest.boot.grub_removable,
            "online": online,
            "bootstrap": bootstrap,
            "lock_root": not choices.root_password,
            "locale": choices.locale,
            "keymap": choices.keymap,
            "timezone": choices.timezone,
            "wireless_interface": wireless,
            "full_name": choices.full_name,
            "autologin": autologin,
            "user_groups": list(self.manifest.users.groups),
            "user_shell": self.manifest.users.shell,
            "user_primary_group": self.manifest.users.primary_group,
            "password_hash": self.manifest.users.password_hash,
            "root_filesystem": self.manifest.install.root_filesystem,
            "root_mount_options": self.manifest.install.root_mount_options,
            "esp_size": self.manifest.install.esp_size,
            "esp_label": self.manifest.install.esp_label,
            "esp_mountpoint": self.manifest.install.esp_mountpoint,
            "esp_mount_options": self.manifest.install.esp_mount_options,
            "boot_timeout": self.manifest.boot.timeout,
            "kernel_args": list(self.manifest.boot.kernel_args) + list(choices.kernel_args),
            "default_target": self.manifest.services.default_target,
            "service_runlevels": self.manifest.services.runlevel_of(),
            "partition_table": partition_table,
            "root_label": self.manifest.install.root_label,
            "swap_size": swap_size,
            "install_exclude": list(self.manifest.install.exclude),
            "fstab_extra": list(self.manifest.install.fstab_extra),
        }

        metadata["disk_identity"] = disk.identity()
        metadata["release_mounts"] = self._releasable_mounts(disk)
        summary.release_mounts = [mp for _, mp in metadata["release_mounts"]]

        if bootstrap:
            summary.online = (f"bootstrap: kernel {bootstrap['kernel']}, {len(bootstrap['packages'])} packages from the "
                              f"repositories (mirrors and dependencies in the preflight report)")
            if online_work:
                summary.online += "; " + self._describe_online(online)
        elif online_work:
            summary.online = self._describe_online(online)
        elif online and online["skipped"]:
            summary.online_skipped = f"packages {online['skipped']['packages']}, AUR {online['skipped']['aur']}"
        plan = InstallationPlan(summary=summary, steps=steps, metadata=metadata)
        plan.revalidate = lambda: self.revalidate(plan)
        self.events.info(EventPhase.RESOLVE, "Installation plan resolved successfully.")
        return plan

    # Mount points (and everything below them) that belong to the running system
    CRITICAL_TREES = ("/usr", "/var", "/etc", "/boot", "/home", "/opt", "/srv", "/root")
    # Critical only as such: below /run live removable-media mounts (/run/media/...)
    CRITICAL_EXACT = ("/", "/run")

    def _critical(self, mountpoint: str) -> bool:
        return mountpoint in self.CRITICAL_EXACT or any(
            mountpoint == c or mountpoint.startswith(c + "/") for c in self.CRITICAL_TREES)

    def _releasable_mounts(self, disk: DiskDevice) -> List[List[str]]:
        """Non-critical filesystems mounted from the target disk; the plan lists them
        and the storage provider unmounts exactly these before partitioning."""
        return [[p.path, p.mountpoint] for p in disk.partitions if p.mountpoint and not self._critical(p.mountpoint)]

    def _check_target_disk(self, facts: SystemFacts, path: str) -> DiskDevice:
        """Safety checks on the target disk; used for planning and again right before execution."""
        disk = facts.find_disk(path)
        if not disk:
            raise ResolutionError(
                message=f"Selected target disk '{path}' was not detected on this system.",
                cause="The target device does not exist or was disconnected.",
                failed_operation=f"Verify disk {path}",
                current_state=f"Available disks: {[d.path for d in facts.disks]}",
                possible_recovery="Select a valid existing disk.",
            )
        if disk.is_live_medium or disk.path in self._live_disks(facts):
            raise ResolutionError(
                message=f"Target disk '{path}' is the active booted live media.",
                cause="The running live environment is booted from this physical storage device.",
                failed_operation=f"Validate safety of target disk {path}",
                current_state=f"Disk {disk.path} holds the running root or the install source {self.manifest.install.source}",
                possible_recovery="Select a different destination disk to install to.",
            )
        active_critical = [p.mountpoint for p in disk.partitions if p.mountpoint and self._critical(p.mountpoint)]
        if active_critical:
            raise ResolutionError(
                message=f"Target disk '{path}' contains active critical host mounts: {active_critical}",
                cause="Partitions on this storage device are in active use by the host operating system.",
                failed_operation=f"Verify disk mount safety for {path}",
                current_state=f"Active mounts: {active_critical}",
                possible_recovery="Select a dedicated, non-active installation disk.",
            )
        if disk.in_use:
            raise ResolutionError(
                message=f"Target disk '{path}' is in use and Mocinha will not tear that down.",
                cause="; ".join(disk.in_use),
                failed_operation=f"Verify disk usage of {path}",
                current_state=f"{len(disk.in_use)} active use(s)",
                possible_recovery="Deactivate swap / close LUKS / deactivate LVM or RAID / export ZFS pools on this disk, then plan again.",
            )
        if disk.read_only:
            raise ResolutionError(
                message=f"Selected target disk '{path}' is read-only.",
                cause="Device hardware switch or mount status reports read-only.",
                failed_operation="Check disk write permission",
                current_state=f"{disk.path} read_only=True",
                possible_recovery="Select a writable storage device.",
            )
        if disk.size_bytes < self.manifest.install.min_disk_size_bytes:
            min_gib = round(self.manifest.install.min_disk_size_bytes / (1024**3), 2)
            raise ResolutionError(
                message=f"Target disk '{path}' is too small ({disk.size_gib} GiB).",
                cause=f"The live remaster requires at least {min_gib} GiB for persistent installation.",
                failed_operation="Validate disk capacity",
                current_state=f"Disk size: {disk.size_gib} GiB; Required: {min_gib} GiB",
                possible_recovery="Select a disk with sufficient capacity.",
            )
        return disk

    def _partition_table(self, firmware: str, chosen: Optional[str]) -> str:
        """The partition table: a choice among [install].bios_partition_tables on BIOS, else the manifest's."""
        offered = self.manifest.install.bios_partition_tables if firmware == "BIOS" else []
        if chosen is not None and chosen not in offered:
            raise ResolutionError(
                message=f"Partition table {chosen!r} is not offered on {firmware}.",
                cause=f"[install].bios_partition_tables = {self.manifest.install.bios_partition_tables} (BIOS only).",
                failed_operation="Validate the partition table",
                current_state=f"firmware={firmware}",
                possible_recovery=f"Choose one of {offered}" if offered else "Leave the partition table to the manifest.",
            )
        if chosen:
            return chosen
        if offered:
            return offered[0]
        # Remaster policy overrides the firmware-derived default; the storage
        # provider rejects layouts it cannot make bootable on this firmware.
        return self.manifest.install.partition_table or ("gpt" if firmware == "UEFI" else "dos")

    def _swap_size(self, disk_bytes: int) -> Optional[str]:
        """[install].swap_size, or the swap_by_disk_size entry for this disk."""
        rules = self.manifest.install.swap_by_disk_size
        if not rules:
            return self.manifest.install.swap_size
        units = {"m": 2**20, "g": 2**30}
        for rule in rules:
            below = rule.get("below")
            if below is None or disk_bytes < int(below[:-1]) * units[below[-1].lower()]:
                return rule["size"]
        return rules[-1]["size"]

    def _autologin(self, chosen: Optional[bool]) -> bool:
        offered = self.manifest.users.autologin
        if chosen and offered is None:
            raise ResolutionError(
                message="Automatic login is not offered by this remaster.",
                cause="[users].autologin is not set in the manifest.",
                failed_operation="Validate automatic login",
                possible_recovery="Leave automatic login off.",
            )
        return (offered == "on") if chosen is None else bool(chosen)

    def _wireless_interface(self) -> Tuple[Optional[str], Optional[str]]:
        """(interface to configure, plan note) for [network].configure_wireless.

        Only an unambiguous fact is written: with no wireless interface, or
        with several, the target's wireless configuration stays as installed
        and the plan says why.
        """
        if not self.manifest.network.configure_wireless:
            return None, None
        found = self.facts.wireless_interfaces
        if len(found) == 1:
            return found[0], found[0]
        note = (f"not set: several wireless interfaces ({', '.join(found)})" if found
                else "not set: no wireless interface found on this machine")
        self.events.warning(EventPhase.PLAN, f"Wireless interface {note}; the target keeps its installed configuration")
        return None, note

    def _resolve_bootstrap(self, choices: UserChoices, enabled_services: List[str]) -> Optional[Dict[str, Any]]:
        """Package set of a bootstrap install (level B), or None for live/medium deployments."""
        cfg = self.manifest.bootstrap
        if cfg is None:
            if choices.kernel:
                raise ResolutionError(message="A kernel can only be chosen for bootstrap installs.",
                                      cause="This manifest installs the live system, with its own kernel.",
                                      failed_operation="Resolve bootstrap choices")
            return None
        if choices.online is False:
            raise ResolutionError(
                message="A bootstrap install cannot be offline.",
                cause="The whole system is downloaded from the repositories.",
                failed_operation="Resolve bootstrap choices",
                possible_recovery="Connect to a network, or use a remaster manifest that installs the live system.",
            )
        kernel = choices.kernel or cfg.kernels[0]
        if kernel not in cfg.kernels:
            raise ResolutionError(message=f"Kernel {kernel!r} is not offered by this profile.",
                                  cause=f"Offered kernels: {cfg.kernels}", failed_operation="Resolve bootstrap choices")
        firmware = "uefi" if self.facts.firmware == FirmwareType.UEFI else "bios"
        loader = cfg.bootloader_packages.get(choices.bootloader)
        if loader is None:
            raise ResolutionError(
                message=f"The profile does not say which packages provide bootloader {choices.bootloader!r}.",
                cause=f"[bootstrap.bootloader_packages] covers {sorted(cfg.bootloader_packages)}.",
                failed_operation="Resolve bootstrap choices",
            )
        bad = [p for p in choices.online_packages if not PACKAGE_NAME.match(p)]
        if bad:
            raise ResolutionError(message=f"Invalid package names: {bad}", cause="Package names are checked before use.",
                                  failed_operation="Resolve bootstrap choices")
        packages: List[str] = []
        for p in cfg.packages + [kernel] + loader[firmware] + \
                [p for srv in enabled_services for p in cfg.service_packages.get(srv, [])] + list(choices.online_packages):
            if p not in packages:
                packages.append(p)
        return {"kernel": kernel, "packages": packages, "firmware": firmware}

    def _resolve_online(self, choices: UserChoices) -> Optional[Dict[str, Any]]:
        """The online components of this install, or None when there are none at all."""
        cfg = self.manifest.online
        if self.manifest.bootstrap is not None:
            # Extra repository packages are part of the bootstrap transaction; only AUR builds remain here
            choices = UserChoices(**{**vars(choices), "online_packages": []})
        extra = list(choices.online_packages) + list(choices.aur_packages)
        if choices.mirror and not (cfg and cfg.mirror_list):
            raise ResolutionError(
                message="A mirror was chosen, but this remaster declares no mirror list.",
                cause="[online].mirror_list is not set in the manifest.",
                failed_operation="Resolve the package mirror",
                possible_recovery="Install without --mirror (the distribution's default is used).",
            )
        if cfg is None and not extra:
            return None
        if not self.manifest.providers.online:
            raise ResolutionError(
                message="Online packages were requested, but this remaster declares no online provider.",
                cause="[providers].online is not set in the manifest.",
                failed_operation="Resolve online components",
                current_state=f"Requested: {extra}",
                possible_recovery="Use a manifest with an online provider, or install without extra packages.",
            )
        bad = [n for n in extra if not PACKAGE_NAME.match(n)]
        if bad:
            raise ResolutionError(message=f"Invalid package names: {bad}", cause="Package names are checked before use.",
                                  failed_operation="Resolve online components")
        declined = choices.online is False
        if declined and cfg is not None and not cfg.optional:
            raise ResolutionError(
                message="This remaster's online components are required and cannot be declined.",
                cause="[online].optional = false in the manifest.",
                failed_operation="Resolve online components",
                current_state=f"Declared: packages {cfg.packages}, AUR {cfg.aur}",
                possible_recovery="Connect to a network and install with the online components.",
            )
        if declined and (extra or choices.mirror):
            raise ResolutionError(message="Extra online packages were requested together with an offline install.",
                                  cause="The two choices contradict each other.", failed_operation="Resolve online components")
        declared = {"repositories": [vars(r) for r in cfg.repositories] if cfg else [],
                    "packages": list(cfg.packages) if cfg else [], "aur": list(cfg.aur) if cfg else []}
        return {
            "enabled": not declined,
            "skipped": declared if declined else None,
            "repositories": declared["repositories"],
            "packages": declared["packages"] + [p for p in choices.online_packages if p not in declared["packages"]],
            "aur": declared["aur"] + [p for p in choices.aur_packages if p not in declared["aur"]],
            # A freshly bootstrapped target is current: -Syu there only re-syncs, never a partial upgrade
            "upgrade": cfg.upgrade if cfg else self.manifest.bootstrap is not None,
            "grub_defaults": dict(cfg.grub_defaults) if cfg else {},
            "overwrite": list(cfg.overwrite) if cfg else [],
            "mirror": choices.mirror,
        }

    @staticmethod
    def _describe_online(online: Dict[str, Any]) -> str:
        if not (online["packages"] or online["aur"] or online["repositories"] or online["upgrade"]):
            return f"package mirror: {online.get('mirror') or 'distribution default'}"
        repos = "; ".join(f"[{r['name']}] SigLevel={r['siglevel']} {r['servers']}" for r in online["repositories"])
        parts = [f"repositories added to the target: {repos or 'none'}",
                 f"packages: {online['packages']}",
                 f"AUR builds (unsigned PKGBUILDs, revisions checked before confirmation): {online['aur']}",
                 "full upgrade (-Syu) with them" if online["upgrade"] else "no full upgrade (partial upgrade risk)"]
        parts.append(f"package mirror: {online.get('mirror') or 'distribution default'}")
        if online["overwrite"]:
            parts.append(f"packages may take over these deployed files: {online['overwrite']}")
        if online["grub_defaults"]:
            parts.append(f"/etc/default/grub: {online['grub_defaults']}")
        return "; ".join(parts)

    def revalidate(self, plan: InstallationPlan) -> None:
        """Re-probes the machine right before execution and refuses if the target changed.

        Catches a disk swapped, resized or removed after the plan was shown, a new
        mount or swap on it, or the disk becoming the live medium.
        """
        planned = plan.metadata["disk_identity"]
        self.events.info(EventPhase.PREPARE, f"Re-checking target disk {planned['path']} before any write...")
        facts = self.reprobe()
        disk = self._check_target_disk(facts, planned["path"])
        current = disk.identity()
        if current != planned:
            raise ResolutionError(
                message=f"Target disk {planned['path']} is not the disk shown in the plan.",
                cause=f"Planned {planned}, found {current}.",
                failed_operation="Re-check target disk identity",
                current_state="No disk has been modified.",
                possible_recovery="Review the disks and create a new plan.",
            )
        planned_mounts = sorted(tuple(m) for m in plan.metadata["release_mounts"])
        current_mounts = sorted(tuple(m) for m in self._releasable_mounts(disk))
        if current_mounts != planned_mounts:
            raise ResolutionError(
                message=f"Mounts on {planned['path']} changed since the plan was shown.",
                cause=f"Planned to release {planned_mounts}, now mounted: {current_mounts}.",
                failed_operation="Re-check target disk mounts",
                current_state="No disk has been modified.",
                possible_recovery="Create a new plan.",
            )
        self.events.info(EventPhase.PREPARE, f"Target disk {planned['path']} unchanged since planning.")

    def _live_disks(self, facts: Optional[SystemFacts] = None) -> Set[str]:
        """Disks holding the running root filesystem or the deployment source.

        Derived from observed mounts, not from distribution-specific mount
        point names: the source (e.g. a squashfs image) lives on the boot
        medium, so the disk mounted at the longest prefix of the source path
        is the live medium.
        """
        live: Set[str] = set()
        source = self.manifest.install.source
        best_len = -1
        best: Optional[str] = None
        for d in (facts or self.facts).disks:
            for p in d.partitions:
                mp = p.mountpoint
                if not mp:
                    continue
                if mp == "/":
                    live.add(d.path)
                prefix = mp.rstrip("/") + "/"
                if mp != "/" and (source == mp or source.startswith(prefix)) and len(mp) > best_len:
                    best, best_len = d.path, len(mp)
        if best:
            live.add(best)
        return live

    def _build_service_graph(self) -> ServiceGraph:
        graph = ServiceGraph()
        # Add required services
        for s in self.manifest.services.required:
            meta = self.manifest.services.metadata.get(s)
            graph.register_service(
                ServiceItem(
                    id=s,
                    category=ServiceCategory.REQUIRED,
                    requires=meta.requires if meta else [],
                    conflicts=meta.conflicts if meta else [],
                    after=meta.after if meta else [],
                )
            )
        # Add default-enabled services
        for s in self.manifest.services.default_enabled:
            meta = self.manifest.services.metadata.get(s)
            graph.register_service(
                ServiceItem(
                    id=s,
                    category=ServiceCategory.DEFAULT_ENABLED,
                    requires=meta.requires if meta else [],
                    conflicts=meta.conflicts if meta else [],
                    after=meta.after if meta else [],
                )
            )
        # Add optional services
        for s in self.manifest.services.optional:
            meta = self.manifest.services.metadata.get(s)
            graph.register_service(
                ServiceItem(
                    id=s,
                    category=ServiceCategory.OPTIONAL,
                    requires=meta.requires if meta else [],
                    conflicts=meta.conflicts if meta else [],
                    after=meta.after if meta else [],
                )
            )
        # Add live-only services
        for s in self.manifest.services.live_only:
            graph.register_service(
                ServiceItem(
                    id=s,
                    category=ServiceCategory.LIVE_ONLY,
                )
            )
        return graph
