"""Manifest parsing and validation for Mocinha Installer.

Reads mocinha.toml using standard library tomllib. The manifest is the
remaster's policy: required keys must be present, unknown keys and sections
are rejected, and nothing is silently filled in.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
import re
import tomllib

from mocinha.core.errors import ManifestError


@dataclass
class SystemConfig:
    id: str
    name: str
    platform: str  # "linux" | "freebsd"
    version: Optional[str] = None
    arch: Optional[str] = None


@dataclass
class InstallConfig:
    method: str                      # deployment provider family (squashfs, tree-copy, ...)
    source: str                      # what the deployment copies (image file or tree)
    min_disk_size_bytes: int
    root_filesystem: str             # e.g. "ext4", "ufs"
    root_mount_options: str          # fstab options of the root filesystem
    esp_size: str                    # size of the EFI system partition, e.g. "512m"
    esp_mountpoint: str              # where the ESP is mounted, e.g. "/boot" or "/boot/efi"
    esp_mount_options: str
    partition_table: Optional[str] = None  # "gpt" | "dos" | "mbr"; None: GPT on UEFI, DOS on BIOS
    # Partition tables offered on BIOS, the first one the default (au-d77: MBR, or GPT);
    # empty: partition_table (or the firmware default) without a choice
    bios_partition_tables: List[str] = field(default_factory=list)
    # Swap size by disk size: [{below = "16000m", size = "1g"}, ..., {size = "4g"}]; the
    # first entry whose "below" the disk is smaller than wins. Replaces swap_size.
    swap_by_disk_size: List[Dict[str, str]] = field(default_factory=list)
    root_label: Optional[str] = None
    esp_label: Optional[str] = None
    swap_size: Optional[str] = None        # None: no swap partition
    exclude: List[str] = field(default_factory=list)
    fstab_extra: List[str] = field(default_factory=list)
    # Where the target is mounted while installing; the frontends' default (they may override it).
    # A live that mounts its own filesystems under /mnt (liveslak) needs another directory.
    target_mount: str = "/mnt"


@dataclass
class ProvidersConfig:
    platform: str
    storage: str
    filesystem: str
    deployment: str
    users: str
    services: str
    sysconfig: str  # hostname/locale/keymap/timezone files
    initramfs: str  # "none" when the platform needs no initramfs step
    online: Optional[str] = None  # online components provider (e.g. "pacman"); required with [online]
    packages: Optional[str] = None  # package manager on the target (e.g. "pacman"); required with [live_only].packages


@dataclass
class BootConfig:
    available: List[str]
    default: str
    timeout: Optional[int] = None    # None: bootloader/remaster default
    kernel_args: List[str] = field(default_factory=list)  # appended to the kernel command line
    efi_id: Optional[str] = None     # EFI/<efi_id> directory and NVRAM entry name; None: [system].id
    grub_removable: bool = False     # UEFI: GRUB at the removable-media path EFI/BOOT/BOOTX64.EFI, no NVRAM entry
    default_bios: Optional[str] = None  # remaster default on BIOS when it differs per firmware (e.g. LILO)
    default_uefi: Optional[str] = None  # remaster default on UEFI (e.g. ELILO)

    def default_for(self, firmware: str) -> str:
        """The remaster's default bootloader for this firmware ("BIOS"/"UEFI"); a default, not a substitution."""
        per_firmware = self.default_uefi if firmware.upper() == "UEFI" else self.default_bios
        return per_firmware or self.default


@dataclass
class ServiceMetadata:
    requires: List[str] = field(default_factory=list)
    wants: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    before: List[str] = field(default_factory=list)
    after: List[str] = field(default_factory=list)


@dataclass
class ServicesConfig:
    required: List[str] = field(default_factory=list)
    default_enabled: List[str] = field(default_factory=list)
    optional: List[str] = field(default_factory=list)
    live_only: List[str] = field(default_factory=list)
    metadata: Dict[str, ServiceMetadata] = field(default_factory=dict)
    # Boot target/runlevel for init systems that have one (systemd: "graphical.target").
    # Providers without the concept reject it instead of ignoring it.
    default_target: Optional[str] = None
    # Runlevel of each service, for init systems that enable a service in a named
    # runlevel (OpenRC: sysinit, boot, default, shutdown): runlevel -> services.
    # Services not listed go to the provider's default runlevel. Only services
    # providers with the "runlevels" capability accept it.
    runlevels: Dict[str, List[str]] = field(default_factory=dict)

    def runlevel_of(self) -> Dict[str, str]:
        """service -> runlevel, for the services [services].runlevels names."""
        return {srv: level for level, names in self.runlevels.items() for srv in names}


@dataclass
class UsersConfig:
    # Groups of the primary user (including the administrator group, e.g. "wheel")
    groups: List[str] = field(default_factory=list)
    shell: Optional[str] = None  # None: the target's useradd/pw default
    # Primary (login) group, e.g. Slackware's setup: useradd -g users; None: the target's useradd default
    primary_group: Optional[str] = None
    # crypt method passed to chpasswd -c (e.g. "SHA512"); None: the target's default.
    # Chimera's chpasswd without -c goes through PAM and writes nothing in a chroot.
    password_hash: Optional[str] = None
    # "on"/"off": offer automatic login of the primary user, with that default; None: not offered
    autologin: Optional[str] = None
    # "required": the root account must get a password (e.g. a console marked insecure,
    # where single-user mode asks for it); "optional": no root password locks the account
    root_password: str = "optional"


@dataclass
class NetworkConfig:
    # True: write the machine's wireless interface (probed) into the target's
    # native wireless configuration, through the sysconfig provider
    configure_wireless: bool = False


@dataclass
class LiveOnlyConfig:
    """Live-session artifacts that must not persist on the target.

    A live system is copied to the target, so anything that exists only to run
    the live session (live user, autologin drop-ins, live helper units) has to
    be declared here to be removed. Services use [services].live_only.
    """

    users: List[str] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    # Packages installed only for the live session (e.g. Mocinha itself), removed from the
    # target with its package manager ([providers].packages) so its database stays consistent
    packages: List[str] = field(default_factory=list)


@dataclass
class TargetFile:
    """A file whose installed content differs from the live copy."""

    path: str
    content: str
    mode: int = 0o644


PROTECTED_PATHS = {
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64", "/mnt", "/opt",
    "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/tmp", "/usr", "/usr/bin",
    "/usr/lib", "/usr/local", "/usr/local/bin", "/usr/share", "/var",
}


def _validate_target_path(path: Any, where: str) -> str:
    normalized = path.rstrip("/") or "/" if isinstance(path, str) else ""
    if (
        not normalized.startswith("/")
        or any(part in ("..", ".") for part in normalized.split("/"))
        or normalized in PROTECTED_PATHS
    ):
        raise ManifestError(
            message=f"Invalid path in {where}: {path!r}",
            cause="Paths must be absolute, must not contain '..', and must not be a top-level system directory.",
            failed_operation=f"Validate {where}",
            current_state=f"path={path!r}",
            possible_recovery="Use the exact absolute path of the file inside the live system.",
        )
    return normalized


def _reject_unknown_keys(table: Dict[str, Any], allowed: set, where: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ManifestError(
            message=f"Unknown keys in {where}: {unknown}",
            cause=f"{where} only accepts {sorted(allowed)}.",
            failed_operation=f"Validate {where}",
            current_state=f"keys={sorted(table)}",
            possible_recovery="Fix the key names (typos are rejected rather than ignored).",
        )


def _parse_live_only(data: Dict[str, Any]) -> LiveOnlyConfig:
    _reject_unknown_keys(data, {"users", "files", "packages"}, "[live_only]")
    users = data.get("users", [])
    if not isinstance(users, list) or not all(isinstance(u, str) and u and u != "root" for u in users):
        raise ManifestError(
            message="Invalid [live_only].users",
            cause="users must be a list of non-empty account names other than 'root'.",
            failed_operation="Validate [live_only].users",
            current_state=f"users={users!r}",
            possible_recovery="List only accounts that exist solely for the live session.",
        )
    files = data.get("files", [])
    if not isinstance(files, list):
        raise ManifestError(
            message="Invalid [live_only].files",
            cause="files must be a list of absolute paths.",
            failed_operation="Validate [live_only].files",
            current_state=f"files={files!r}",
        )
    packages = data.get("packages", [])
    if not isinstance(packages, list) or not all(isinstance(p, str) and PACKAGE_NAME.match(p) for p in packages):
        raise ManifestError(
            message="Invalid [live_only].packages",
            cause="packages must be a list of package names.",
            failed_operation="Validate [live_only].packages",
            current_state=f"packages={packages!r}",
        )
    return LiveOnlyConfig(users=users, files=[_validate_target_path(f, "[live_only].files") for f in files],
                          packages=list(packages))


def _parse_target_files(entries: Any) -> List["TargetFile"]:
    if not isinstance(entries, list):
        raise ManifestError(
            message="Invalid [[target_files]]",
            cause="target_files must be an array of tables.",
            failed_operation="Validate [[target_files]]",
            current_state=f"target_files={entries!r}",
        )
    result = []
    for entry in entries:
        _reject_unknown_keys(entry, {"path", "content", "mode"}, "[[target_files]]")
        if not isinstance(entry.get("content"), str):
            raise ManifestError(
                message=f"[[target_files]] entry {entry.get('path')!r} has no string 'content'.",
                cause="Each target file needs its full content (an empty string is allowed).",
                failed_operation="Validate [[target_files]]",
            )
        mode_raw = entry.get("mode", "0644")
        try:
            mode = int(mode_raw, 8) if isinstance(mode_raw, str) else -1
        except ValueError:
            mode = -1
        if not 0 <= mode <= 0o7777:
            raise ManifestError(
                message=f"[[target_files]] entry {entry.get('path')!r} has an invalid mode {mode_raw!r}.",
                cause="mode must be an octal string such as \"0644\" or \"0440\".",
                failed_operation="Validate [[target_files]]",
            )
        result.append(TargetFile(path=_validate_target_path(entry.get("path"), "[[target_files]]"),
                                 content=entry["content"], mode=mode))
    return result


def _parse_live_files(entries: Any) -> List["LiveFile"]:
    if not isinstance(entries, list):
        raise ManifestError(
            message="Invalid [[live_files]]",
            cause="live_files must be an array of tables.",
            failed_operation="Validate [[live_files]]",
            current_state=f"live_files={entries!r}",
        )
    result = []
    for entry in entries:
        t = _Table(entry, "[[live_files]]", {"source": str}, {"path": str, "optional": bool, "mode": str})
        mode = None
        if t.get("mode") is not None:
            try:
                mode = int(t.get("mode"), 8)
            except ValueError:
                mode = -1
            if not 0 <= mode <= 0o7777:
                raise ManifestError(
                    message=f"[[live_files]] entry {t.get('source')!r} has an invalid mode {t.get('mode')!r}.",
                    cause="mode must be an octal string such as \"0644\".",
                    failed_operation="Validate [[live_files]]",
                )
        source = t.get("source")
        if not source.startswith("/") or ".." in Path(source).parts:
            raise ManifestError(
                message=f"Invalid source in [[live_files]]: {source!r}",
                cause="source must be an absolute live path without '..'.",
                failed_operation="Validate [[live_files]]",
            )
        result.append(LiveFile(source=source,
                               path=_validate_target_path(t.get("path", source), "[[live_files]]"),
                               optional=t.get("optional", False), mode=mode))
    return result


def _parse_packages(data: Any) -> "PackagesConfig":
    lists = ("collections", "exclude", "install", "install_bios", "install_uefi", "local")
    t = _Table(data, "[packages]", {"repositories": list}, {**{k: list for k in lists}, "dependencies": str})
    config = PackagesConfig(repositories=t.get("repositories"), dependencies=t.get("dependencies"),
                            **{k: t.get(k, []) for k in lists})
    for key in ("repositories", "collections", "local") + (("dependencies",) if config.dependencies else ()):
        values = getattr(config, key)
        for rel in values if isinstance(values, list) else [values]:
            if not isinstance(rel, str) or not rel or rel.startswith("/") or ".." in Path(rel).parts:
                raise ManifestError(
                    message=f"Invalid [packages].{key} entry {rel!r}",
                    cause="Paths are relative to [install].source and may not contain '..'.",
                    failed_operation="Validate [packages]",
                )
    if not config.repositories:
        raise ManifestError(
            message="[packages].repositories is empty",
            cause="At least one package directory is needed.",
            failed_operation="Validate [packages]",
        )
    return config


def _parse_runlevels(data: Dict[str, Any], services: "_Table") -> Dict[str, List[str]]:
    """[services].runlevels: runlevel -> services; each service declared once, and enabled by the manifest."""
    enableable = set(services.get("required", []) + services.get("default_enabled", []) + services.get("optional", []))
    problems, seen = [], {}
    for level, names in data.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", level):
            problems.append(f"invalid runlevel name {level!r}")
        if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            problems.append(f"runlevels.{level} must be a list of service names")
            continue
        for name in names:
            if name in seen:
                problems.append(f"{name!r} is in more than one runlevel ({seen[name]}, {level})")
            seen[name] = level
            if name not in enableable:
                problems.append(f"{name!r} (runlevel {level}) is not in required, default_enabled or optional")
    if problems:
        raise ManifestError(
            message="Invalid [services].runlevels",
            cause="; ".join(problems),
            failed_operation="Validate [services].runlevels",
            possible_recovery="List each enabled service in at most one runlevel.",
        )
    return {level: list(names) for level, names in data.items()}


def _parse_initramfs(data: Any) -> "InitramfsConfig":
    t = _Table(data, "[initramfs]", {}, {"args": list})
    args = t.get("args", [])
    if not all(isinstance(a, str) and a for a in args):
        raise ManifestError(
            message="Invalid [initramfs].args",
            cause="args must be a list of non-empty strings.",
            failed_operation="Validate [initramfs]",
        )
    return InitramfsConfig(args=args)


PACKAGE_NAME = re.compile(r"^[a-z0-9@._+][a-z0-9@._+-]*$")


def _parse_online(data: Any) -> "OnlineConfig":
    if not isinstance(data, dict) or not isinstance(data.get("repositories", []), list):
        raise ManifestError(message="Invalid [online]", cause="[online] must be a table and repositories an array of tables.",
                            failed_operation="Validate [online]")
    t = _Table({k: v for k, v in data.items() if k != "repositories"}, "[online]", {"optional": bool, "upgrade": bool},
               {"packages": list, "aur": list, "grub_defaults": dict, "overwrite": list, "mirror_list": str})
    repos = []
    for entry in data.get("repositories", []):
        r = _Table(entry, "[[online.repositories]]", {"name": str, "servers": list, "siglevel": str}, {})
        if not re.fullmatch(r"[A-Za-z0-9_-]+", r.get("name")) or not r.get("servers") or \
                not all(s.startswith("https://") for s in r.get("servers")):
            raise ManifestError(
                message=f"Invalid [[online.repositories]] entry {r.get('name')!r}",
                cause="name must be a pacman section name and servers a non-empty list of https:// URLs.",
                failed_operation="Validate [[online.repositories]]",
            )
        repos.append(OnlineRepository(name=r.get("name"), servers=r.get("servers"), siglevel=r.get("siglevel")))
    names = [n for k in ("packages", "aur") for n in t.get(k, [])]
    bad = [n for n in names if not PACKAGE_NAME.match(n)]
    grub = t.get("grub_defaults", {})
    if bad or not all(re.fullmatch(r"GRUB_[A-Z_]+", k) and isinstance(v, str) for k, v in grub.items()):
        raise ManifestError(
            message="Invalid [online] package names or grub_defaults",
            cause=f"Invalid package names: {bad}; grub_defaults keys must be GRUB_* with string values.",
            failed_operation="Validate [online]",
        )
    overwrite = t.get("overwrite", [])
    if not all(o.startswith("/") and ".." not in o and o not in ("/", "/*", "*") for o in overwrite):
        raise ManifestError(message="Invalid [online].overwrite",
                            cause="Entries are absolute path globs (e.g. \"/etc/skel/*\"), never the whole tree.",
                            failed_operation="Validate [online]")
    config = OnlineConfig(optional=t.get("optional"), upgrade=t.get("upgrade"), repositories=repos,
                        packages=t.get("packages", []), aur=t.get("aur", []), grub_defaults=dict(grub),
                        overwrite=list(overwrite), mirror_list=t.get("mirror_list"))
    if config.mirror_list and not config.mirror_list.startswith("https://"):
        raise ManifestError(message="Invalid [online].mirror_list", cause="The mirror list must be an https:// URL.",
                            failed_operation="Validate [online]")
    return config


def _parse_bootstrap(data: Any) -> "BootstrapConfig":
    if not isinstance(data, dict):
        raise ManifestError(message="Invalid [bootstrap]", cause="[bootstrap] must be a table.",
                            failed_operation="Validate [bootstrap]")
    tables = {k: data.get(k, {}) for k in ("bootloader_packages", "service_packages")}
    t = _Table({k: v for k, v in data.items() if k not in tables}, "[bootstrap]",
               {"packages": list, "kernels": list}, {})
    problems = []
    names = list(t.get("packages")) + list(t.get("kernels"))
    boot = {}
    for loader, by_fw in (tables["bootloader_packages"] or {}).items():
        b = _Table(by_fw, f"[bootstrap.bootloader_packages.{loader}]", {"bios": list, "uefi": list}, {})
        boot[loader] = {"bios": b.get("bios"), "uefi": b.get("uefi")}
        names += b.get("bios") + b.get("uefi")
    services = {}
    for srv, pkgs in (tables["service_packages"] or {}).items():
        if not isinstance(pkgs, list) or not all(isinstance(p, str) for p in pkgs):
            problems.append(f"service_packages.{srv} must be a list of package names")
            continue
        services[srv] = list(pkgs)
        names += pkgs
    if not t.get("kernels"):
        problems.append("kernels must offer at least one kernel package")
    bad = [n for n in names if not PACKAGE_NAME.match(n)]
    if bad:
        problems.append(f"invalid package names: {bad}")
    if problems:
        raise ManifestError(message="Invalid [bootstrap]", cause="; ".join(problems), failed_operation="Validate [bootstrap]")
    return BootstrapConfig(packages=list(t.get("packages")), kernels=list(t.get("kernels")),
                           bootloader_packages=boot, service_packages=services)


class _Table:
    """Typed, strict access to one manifest table."""

    def __init__(self, data: Any, where: str, required: Dict[str, type], optional: Dict[str, type]) -> None:
        if not isinstance(data, dict):
            raise ManifestError(
                message=f"{where} must be a table",
                cause=f"Got {type(data).__name__}.",
                failed_operation=f"Validate {where}",
            )
        _reject_unknown_keys(data, set(required) | set(optional), where)
        missing = [k for k in required if k not in data]
        if missing:
            raise ManifestError(
                message=f"Missing required keys in {where}: {missing}",
                cause="The manifest states the remaster's policy; Mocinha does not invent it.",
                failed_operation=f"Validate {where}",
                current_state=f"keys={sorted(data)}",
                possible_recovery=f"Add {missing} to {where}.",
            )
        for key, value in data.items():
            want = {**required, **optional}[key]
            if want == "rules":  # list of tables, checked by the section's own validation
                if not isinstance(value, list):
                    raise ManifestError(message=f"Invalid value for {where}.{key}: {value!r}",
                                        cause="Expected an array of tables.", failed_operation=f"Validate {where}.{key}")
                continue
            ok = all(isinstance(v, str) for v in value) if want is list and isinstance(value, list) else (
                isinstance(value, want) and not (want is int and isinstance(value, bool))
            )
            if not ok or (want is str and not value.strip()):
                raise ManifestError(
                    message=f"Invalid value for {where}.{key}: {value!r}",
                    cause=f"Expected {'a list of strings' if want is list else 'a non-empty ' + want.__name__}.",
                    failed_operation=f"Validate {where}.{key}",
                )
        self.data = data

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)


def _validate_install(install: "InstallConfig") -> None:
    problems = []
    tables = ("gpt", "dos", "mbr")
    if install.partition_table not in (None,) + tables:
        problems.append(f"partition_table must be one of {list(tables)}, not {install.partition_table!r}")
    if any(t not in tables for t in install.bios_partition_tables) or \
            len(set(install.bios_partition_tables)) != len(install.bios_partition_tables):
        problems.append(f"bios_partition_tables must list distinct values among {list(tables)}")
    size_re = r"[1-9][0-9]*[mMgG]"
    if install.swap_by_disk_size:
        if install.swap_size:
            problems.append("swap_size and swap_by_disk_size exclude each other")
        rules = install.swap_by_disk_size
        if not all(isinstance(r, dict) and set(r) <= {"below", "size"} and "size" in r for r in rules):
            problems.append("swap_by_disk_size entries are tables with 'size' and optionally 'below'")
        elif not all(re.fullmatch(size_re, str(r["size"])) and re.fullmatch(size_re, str(r.get("below", "1m")))
                     for r in rules):
            problems.append("swap_by_disk_size sizes must look like '512m' or '2g'")
        elif "below" in rules[-1] or any("below" not in r for r in rules[:-1]):
            problems.append("every swap_by_disk_size entry but the last needs 'below'; the last has none")
    for key in ("root_label", "esp_label"):
        value = getattr(install, key)
        if value is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", value):
            problems.append(f"{key} must be 1-16 letters, digits, '_' or '-', not {value!r}")
    for key in ("swap_size", "esp_size"):
        value = getattr(install, key)
        if value is not None and not re.fullmatch(r"[1-9][0-9]*[mMgG]", value):
            problems.append(f"{key} must look like '512m' or '2g', not {value!r}")
    if not install.esp_mountpoint.startswith("/") or install.esp_mountpoint == "/":
        problems.append(f"esp_mountpoint must be an absolute directory below /, not {install.esp_mountpoint!r}")
    if install.min_disk_size_bytes <= 0:
        problems.append("min_disk_size_bytes must be positive")
    if any("\n" in v for v in install.exclude + install.fstab_extra):
        problems.append("exclude and fstab_extra entries must be single lines")
    if any(e.lstrip("./").split("/")[0] in ("", "*") for e in install.exclude):
        problems.append("exclude entries must name a path below the root, not the root itself")
    if problems:
        raise ManifestError(
            message="Invalid [install] section",
            cause="; ".join(problems),
            failed_operation="Validate [install]",
        )


@dataclass
class LiveFile:
    """A file or directory copied from the running live system to the target.

    Needed when the deployment does not copy the live tree itself (e.g. a
    package-based deployment) but the remaster's installer carries over some
    live files, such as its desktop configuration.
    """

    source: str                      # absolute path on the live system
    path: str                        # absolute path on the target
    optional: bool = False           # True: skipped when the live has no such path
    mode: Optional[int] = None       # files only; None: keep the live file's mode


@dataclass
class PackagesConfig:
    """Package set for package-based deployment providers (e.g. crux-pkgadd).

    All directories are relative to [install].source (the mounted install medium).
    """

    repositories: List[str]          # directories searched for package archives, in order
    collections: List[str] = field(default_factory=list)   # every package in these is installed
    exclude: List[str] = field(default_factory=list)       # names dropped from the collections
    install: List[str] = field(default_factory=list)       # extra packages (plus their dependencies)
    install_bios: List[str] = field(default_factory=list)  # extra packages on BIOS firmware only
    install_uefi: List[str] = field(default_factory=list)  # extra packages on UEFI firmware only
    local: List[str] = field(default_factory=list)         # every archive here is installed or upgraded
    dependencies: Optional[str] = None                     # file: "name: dep dep ... name" per line


@dataclass
class InitramfsConfig:
    args: List[str] = field(default_factory=list)  # options passed to the initramfs generator


@dataclass
class OnlineRepository:
    name: str
    servers: List[str]
    siglevel: str                    # the native signature policy, shown in the plan


@dataclass
class OnlineConfig:
    """Online components installed on top of the deployed system (AGENTS.md "Online rules", level A)."""

    optional: bool                   # True: the user may decline them (offline install, listed as skipped)
    upgrade: bool                    # True: full upgrade with the online packages (pacman -Syu)
    repositories: List[OnlineRepository] = field(default_factory=list)  # added to the target
    packages: List[str] = field(default_factory=list)
    aur: List[str] = field(default_factory=list)     # built from the AUR at the revision shown in the plan
    grub_defaults: Dict[str, str] = field(default_factory=dict)  # /etc/default/grub settings needing them
    overwrite: List[str] = field(default_factory=list)  # deployed files the packages may take over (pacman --overwrite)
    mirror_list: Optional[str] = None  # URL of the distribution's mirror list; the user may pick a mirror from it


@dataclass
class BootstrapConfig:
    """A system composed at install time from remote repositories (AGENTS.md "Online rules", level B).

    Shipped as a Mocinha bootstrap profile instead of a remaster manifest; the
    user chooses the kernel, extra packages and services on top of it.
    """

    packages: List[str]                          # always installed (the distribution's documented minimum + profile)
    kernels: List[str]                           # offered; the first one is the default
    bootloader_packages: Dict[str, Dict[str, List[str]]] = field(default_factory=dict)  # bootloader -> {bios, uefi}
    service_packages: Dict[str, List[str]] = field(default_factory=dict)  # service -> packages it needs


SECTIONS = {"system", "install", "providers", "boot", "services", "users", "network", "live_only", "target_files",
            "live_files", "packages", "initramfs", "online", "bootstrap"}


@dataclass
class Manifest:
    system: SystemConfig
    install: InstallConfig
    providers: ProvidersConfig
    boot: BootConfig
    services: ServicesConfig
    users: UsersConfig = field(default_factory=UsersConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    live_only: LiveOnlyConfig = field(default_factory=LiveOnlyConfig)
    target_files: List[TargetFile] = field(default_factory=list)
    live_files: List[LiveFile] = field(default_factory=list)
    packages: Optional[PackagesConfig] = None
    initramfs: InitramfsConfig = field(default_factory=InitramfsConfig)
    online: Optional[OnlineConfig] = None
    bootstrap: Optional[BootstrapConfig] = None
    raw_path: Optional[Path] = None

    @classmethod
    def load_from_file(cls, path: Path) -> "Manifest":
        if not path.is_file():
            raise ManifestError(
                message=f"Manifest file not found: {path}",
                cause="The specified configuration file does not exist on disk.",
                failed_operation=f"Read file at {path}",
                current_state="Cannot proceed without live manifest.",
                possible_recovery="Verify the manifest file path or provide /etc/mocinha.toml.",
            )
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except Exception as e:
            raise ManifestError(
                message=f"Failed to parse manifest TOML: {e}",
                cause=str(e),
                failed_operation=f"Parse TOML syntax of {path}",
                current_state="Corrupted or malformed TOML file.",
                possible_recovery="Ensure valid TOML formatting in mocinha.toml.",
            )
        return cls.from_dict(data, raw_path=path)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], raw_path: Optional[Path] = None) -> "Manifest":
        unknown = sorted(set(data) - SECTIONS)
        missing = [s for s in ("system", "install", "providers", "boot") if s not in data]
        if unknown or missing:
            raise ManifestError(
                message=f"Manifest sections: missing {missing}, unknown {unknown}",
                cause="Required sections must be present; unknown sections are rejected, not ignored.",
                failed_operation="Validate manifest schema",
                current_state=f"Manifest has sections: {sorted(data)}",
                possible_recovery="See docs/manifest-schema.md.",
            )

        t = _Table(data["system"], "[system]", {"id": str, "name": str, "platform": str}, {"version": str, "arch": str})
        system = SystemConfig(id=t.get("id"), name=t.get("name"), platform=t.get("platform"),
                              version=t.get("version"), arch=t.get("arch"))
        if system.platform not in ("linux", "freebsd"):
            raise ManifestError(
                message=f"Unsupported platform {system.platform!r}",
                cause="Known platforms: linux, freebsd.",
                failed_operation="Validate [system].platform",
            )

        t = _Table(
            data["install"], "[install]",
            {"method": str, "source": str, "min_disk_size_bytes": int, "root_filesystem": str,
             "root_mount_options": str, "esp_size": str, "esp_mountpoint": str, "esp_mount_options": str},
            {"partition_table": str, "root_label": str, "esp_label": str, "swap_size": str,
             "exclude": list, "fstab_extra": list, "target_mount": str, "bios_partition_tables": list,
             "swap_by_disk_size": "rules"},
        )
        install = InstallConfig(**{k: t.get(k) for k in (
            "method", "source", "min_disk_size_bytes", "root_filesystem", "root_mount_options",
            "esp_size", "esp_mountpoint", "esp_mount_options", "partition_table", "root_label",
            "esp_label", "swap_size")}, exclude=t.get("exclude", []), fstab_extra=t.get("fstab_extra", []),
            target_mount=t.get("target_mount", "/mnt"),
            bios_partition_tables=t.get("bios_partition_tables", []),
            swap_by_disk_size=t.get("swap_by_disk_size", []))
        install.esp_mountpoint = install.esp_mountpoint.rstrip("/") or "/"
        _validate_install(install)

        t = _Table(data["providers"], "[providers]",
                   {k: str for k in ("platform", "storage", "filesystem", "deployment", "users", "services", "sysconfig", "initramfs")},
                   {"online": str, "packages": str})
        providers = ProvidersConfig(**t.data)
        if "online" in data and not providers.online:
            raise ManifestError(
                message="[online] needs [providers].online",
                cause="Online components are installed by an online provider (e.g. \"pacman\").",
                failed_operation="Validate [providers]",
            )

        t = _Table(data["boot"], "[boot]", {"available": list, "default": str},
                   {"timeout": int, "kernel_args": list, "efi_id": str, "grub_removable": bool,
                    "default_bios": str, "default_uefi": str})
        boot = BootConfig(available=t.get("available"), default=t.get("default"),
                          timeout=t.get("timeout"), kernel_args=t.get("kernel_args", []), efi_id=t.get("efi_id"),
                          grub_removable=t.get("grub_removable", False),
                          default_bios=t.get("default_bios"), default_uefi=t.get("default_uefi"))
        if boot.efi_id is not None and not re.fullmatch(r"[A-Za-z0-9._-]+", boot.efi_id):
            raise ManifestError(
                message=f"Invalid [boot].efi_id {boot.efi_id!r}",
                cause="efi_id names a directory under EFI/ and may only contain letters, digits, '.', '_' and '-'.",
                failed_operation="Validate [boot].efi_id",
            )
        if (not boot.available or boot.default not in boot.available or (boot.timeout is not None and boot.timeout < 0)
                or any(d is not None and d not in boot.available for d in (boot.default_bios, boot.default_uefi))):
            raise ManifestError(
                message="Invalid [boot] section",
                cause="available must be non-empty, default (and default_bios/default_uefi) must be one of them, "
                      "timeout must be >= 0.",
                failed_operation="Validate [boot]",
                current_state=f"available={boot.available}, default={boot.default!r}, timeout={boot.timeout!r}",
            )

        t = _Table(data.get("services", {}), "[services]", {},
                   {"required": list, "default_enabled": list, "optional": list, "live_only": list,
                    "metadata": dict, "default_target": str, "runlevels": dict})
        metadata_map: Dict[str, ServiceMetadata] = {}
        for srv_name, meta in t.get("metadata", {}).items():
            m = _Table(meta, f"[services.metadata.{srv_name}]", {},
                       {k: list for k in ("requires", "wants", "conflicts", "before", "after")})
            metadata_map[srv_name] = ServiceMetadata(**{k: m.get(k, []) for k in ("requires", "wants", "conflicts", "before", "after")})
        services = ServicesConfig(
            required=t.get("required", []), default_enabled=t.get("default_enabled", []),
            optional=t.get("optional", []), live_only=t.get("live_only", []),
            metadata=metadata_map, default_target=t.get("default_target"),
            runlevels=_parse_runlevels(t.get("runlevels", {}), t),
        )

        t = _Table(data.get("users", {}), "[users]", {}, {"groups": list, "shell": str, "password_hash": str,
                                                           "primary_group": str, "autologin": str,
                                                           "root_password": str})
        groups = t.get("groups", [])
        if not all(re.fullmatch(r"[a-z_][a-z0-9_-]*", g) for g in groups + [t.get("primary_group") or "users"]):
            raise ManifestError(
                message="Invalid [users].groups",
                cause="groups must be a list of valid group names.",
                failed_operation="Validate [users].groups",
                current_state=f"groups={groups!r}",
            )
        if t.get("password_hash") not in (None, "DES", "MD5", "SHA256", "SHA512", "BCRYPT", "YESCRYPT"):
            raise ManifestError(message="Invalid [users].password_hash",
                                cause="Known chpasswd -c methods: DES, MD5, SHA256, SHA512, BCRYPT, YESCRYPT.",
                                failed_operation="Validate [users]")
        if t.get("autologin") not in (None, "on", "off") or t.get("root_password", "optional") not in ("required", "optional"):
            raise ManifestError(message="Invalid [users] section",
                                cause='autologin is "on" or "off"; root_password is "required" or "optional".',
                                failed_operation="Validate [users]",
                                current_state=f"autologin={t.get('autologin')!r}, root_password={t.get('root_password')!r}")
        users = UsersConfig(groups=groups, shell=t.get("shell"), password_hash=t.get("password_hash"),
                            primary_group=t.get("primary_group"), autologin=t.get("autologin"),
                            root_password=t.get("root_password", "optional"))

        t = _Table(data.get("network", {}), "[network]", {}, {"configure_wireless": bool})
        network = NetworkConfig(configure_wireless=t.get("configure_wireless", False))

        live_only = _parse_live_only(data.get("live_only", {}))
        if live_only.packages and not providers.packages:
            raise ManifestError(
                message="[live_only].packages needs [providers].packages",
                cause="Live-only packages are removed with the target's package manager (e.g. \"pacman\").",
                failed_operation="Validate [providers]",
            )
        return cls(
            system=system,
            install=install,
            providers=providers,
            boot=boot,
            services=services,
            users=users,
            network=network,
            live_only=live_only,
            target_files=_parse_target_files(data.get("target_files", [])),
            live_files=_parse_live_files(data.get("live_files", [])),
            packages=_parse_packages(data["packages"]) if "packages" in data else None,
            initramfs=_parse_initramfs(data.get("initramfs", {})),
            online=_parse_online(data["online"]) if "online" in data else None,
            bootstrap=_parse_bootstrap(data["bootstrap"]) if "bootstrap" in data else None,
            raw_path=raw_path,
        )
