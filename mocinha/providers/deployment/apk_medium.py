"""Deployment by installing packages from the apk repository on the boot medium (Alpine; pine-d77).

Why this is not a copy of the live: an Alpine live runs "diskless". Its root
is a tmpfs that the initramfs fills at boot by installing /etc/apk/world from
the medium's own repository (<medium>/apks, marked .boot_repository); the
kernel stays on the medium and the modules come from a loop-mounted modloop.
A copy of that root has no kernel, a /lib/modules pointing into the modloop
and the live session's own state. Alpine's installer (setup-disk -m sys)
therefore installs packages: `apk add --root <target> --initdb <world>
linux-<flavor> alpine-base <bootloader>`, with the live's apk keys copied to
the target first and the API filesystems mounted for the package scripts
(init_chroot_mounts). This provider does the same, offline, from the medium's
repository only (--no-network), with the package set the manifest declares:

- [packages].repositories: repository directories relative to [install].source
  (the mounted medium), e.g. ["apks"];
- [packages].install (+ install_bios / install_uefi for this firmware): the
  target's world; apk resolves the dependencies from those repositories.
  Packages declared in [live_only].packages are never installed.

Unlike setup-disk it does not copy the live's /etc (lbu package): on pine-d77
that is the live session's configuration (autologin, the passwordless live
user); what the installed system needs is declared in [[target_files]],
[[live_files]] and [services].

validate() (before confirmation) resolves the whole transaction with
`apk --simulate` in a throwaway root against the same repositories: a package
missing from the medium fails there, before any disk is touched.

apk exits non-zero when any package script or trigger fails, even though the
packages are installed; that is an error here too (the event log has apk's
output), never ignored.
"""

from pathlib import Path
from typing import List, Optional, Set, Tuple
import re
import shutil
import tempfile

from mocinha.core.errors import ExecutionError, VerificationError
from mocinha.core.events import EventPhase, EventStream
from mocinha.core.provider import ExecutionContext, ProviderContract
from mocinha.providers.base import CommandRunner, target_api_mounts

# Where apk keeps its trusted keys (Alpine: /etc/apk/keys; Chimera ships them in /usr/lib/apk/keys)
KEY_DIRS = ("etc/apk/keys", "usr/lib/apk/keys")
UNSUPPORTED = ("collections", "exclude", "local", "dependencies")
OK_LINE = re.compile(r"OK:\s+(\d+)\s*MiB in (\d+) packages")


def installed_names(root: Path) -> Set[str]:
    """Package names in the apk database of <root> (lib/apk/db/installed, 'P:' lines)."""
    db = root / "lib/apk/db/installed"
    if not db.is_file():
        return set()
    return {line[2:].strip() for line in db.read_text(errors="replace").splitlines() if line.startswith("P:")}


class ApkMediumDeploymentProvider(ProviderContract):
    def __init__(self, name: str = "apk-medium", event_stream: Optional[EventStream] = None,
                 live_root: Path = Path("/")) -> None:
        super().__init__(name=name, event_stream=event_stream)
        self.runner = CommandRunner(event_stream=self.events)
        self.live_root = live_root

    def capabilities(self) -> List[str]:
        return ["deployment", "packages"]

    def _package_set(self, context: ExecutionContext) -> Tuple[List[Path], List[str]]:
        """(repository directories, packages to install); raises ExecutionError on a manifest/medium gap."""
        config = context.metadata.get("packages")
        if config is None:
            raise ExecutionError(
                message="The apk-medium deployment needs a [packages] section in the manifest.",
                cause="The package set is remaster policy; it is not guessed.",
                failed_operation="Validate package deployment",
            )
        unsupported = [k for k in UNSUPPORTED if getattr(config, k)]
        if unsupported:
            raise ExecutionError(
                message=f"[packages] keys not supported by apk-medium: {unsupported}",
                cause="apk resolves dependencies from the repositories; collections, local archives and "
                      "dependency lists are crux-pkgadd's model.",
                failed_operation="Validate package deployment",
                possible_recovery="List the target's packages in [packages].install (and install_bios/install_uefi).",
            )
        medium = Path(context.metadata["install_source"])
        repos = [medium / r for r in config.repositories]
        missing = [str(r) for r in repos if not any(r.glob("*/APKINDEX.tar.gz"))]
        if missing:
            raise ExecutionError(
                message="apk repositories are missing from the install medium.",
                cause=f"No <arch>/APKINDEX.tar.gz under: {missing}",
                failed_operation="Locate the medium's apk repositories",
                possible_recovery="Check that the boot medium is mounted at [install].source.",
            )
        uefi = context.metadata["firmware"].upper() == "UEFI"
        wanted = list(config.install) + list(config.install_uefi if uefi else config.install_bios)
        live_only = set(context.metadata.get("live_only_packages", []))
        skipped = [p for p in wanted if p in live_only]
        if skipped:
            self.events.info(EventPhase.PLAN, f"Not installing live-only packages: {skipped}")
        packages = list(dict.fromkeys(p for p in wanted if p not in live_only))
        if not packages:
            raise ExecutionError(message="The package set is empty.",
                                 cause="[packages].install lists no package for the target.",
                                 failed_operation="Validate package deployment")
        return repos, packages

    def _live_keys(self) -> List[Path]:
        return [k for d in KEY_DIRS for k in sorted((self.live_root / d).glob("*")) if k.is_file()]

    def _apk(self, root: Path, repos_file: Path) -> List[str]:
        return ["apk", "--root", str(root), "--no-interactive", "--no-network", "--no-cache",
                "--repositories-file", str(repos_file)]

    def _copy_keys(self, root: Path) -> None:
        for key in self._live_keys():
            rel = key.relative_to(self.live_root)
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(key, dest)

    def validate(self, context: ExecutionContext) -> None:
        if not shutil.which("apk"):
            raise ExecutionError(message="apk not found in the live system.",
                                 cause="Packages are installed onto the target with the live's apk --root.",
                                 failed_operation="Validate apk presence")
        if not self._live_keys():
            raise ExecutionError(message="The live system has no trusted apk keys.",
                                 cause=f"Nothing in {['/' + d for d in KEY_DIRS]}.",
                                 failed_operation="Validate apk keys",
                                 possible_recovery="The medium's repository can only be verified with the live's keys.")
        repos, packages = self._package_set(context)
        with tempfile.TemporaryDirectory(prefix="mocinha-apk-") as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            repos_file = Path(tmp) / "repositories"
            repos_file.write_text("".join(f"{r}\n" for r in repos))
            self._copy_keys(root)
            apk = self._apk(root, repos_file)
            proc = self.runner.run(apk + ["--initdb", "add"], phase=EventPhase.PLAN, check=False)
            if proc.returncode == 0:
                proc = self.runner.run(apk + ["--simulate", "add"] + packages, phase=EventPhase.PLAN, check=False)
        if proc.returncode != 0:
            raise ExecutionError(
                message="The package set cannot be resolved from the install medium.",
                cause=(proc.stderr or proc.stdout).strip()[-800:],
                failed_operation="Resolve the package set (apk --simulate)",
                current_state="No disk has been modified.",
                possible_recovery="Fix [packages] in the manifest, or add the missing packages to the medium.",
            )
        m = OK_LINE.search(proc.stdout)
        size = f", {m.group(1)} MiB in {m.group(2)} packages" if m else ""
        self.events.info(EventPhase.PLAN, f"Package set resolved from {[str(r) for r in repos]}: "
                                          f"{len(packages)} requested{size}")

    def apply(self, context: ExecutionContext) -> None:
        target = Path(context.target_mount)
        repos, packages = self._package_set(context)
        self.events.action(EventPhase.DEPLOY, f"Copying the live's apk keys to the target")
        self._copy_keys(target)
        with tempfile.TemporaryDirectory(prefix="mocinha-apk-") as tmp:
            repos_file = Path(tmp) / "repositories"
            repos_file.write_text("".join(f"{r}\n" for r in repos))
            cmd = self._apk(target, repos_file) + ["--initdb", "--clean-protected", "add"] + packages
            self.events.action(EventPhase.DEPLOY, f"Installing {len(packages)} packages (and their dependencies) "
                                                  f"onto {target} from {[str(r) for r in repos]}")
            with target_api_mounts(self.runner, str(target), phase=EventPhase.DEPLOY):
                proc = self.runner.run(cmd, phase=EventPhase.DEPLOY, check=False)
        if proc.returncode != 0:
            raise ExecutionError(
                message="apk could not install the package set onto the target.",
                cause=(proc.stderr or proc.stdout).strip()[-1200:],
                failed_operation="Install packages from the medium (apk add --root)",
                command=" ".join(cmd),
                current_state=f"apk exit code {proc.returncode}; packages may be partially installed on the target.",
                possible_recovery="Inspect apk's output in the event log (a failing package script or trigger "
                                  "also makes apk fail).",
            )

    def verify(self, context: ExecutionContext) -> None:
        target = Path(context.target_mount)
        _, packages = self._package_set(context)
        installed = installed_names(target)
        missing = [p for p in packages if p not in installed]
        world = target / "etc/apk/world"
        world_names = {re.split(r"[<>=~]", w, maxsplit=1)[0] for w in (world.read_text().split() if world.is_file() else [])}
        not_in_world = [p for p in packages if p not in world_names]
        if missing or not_in_world:
            raise VerificationError(
                message="The target's apk database does not match the planned package set.",
                cause=f"not installed: {missing[:20]}; not in /etc/apk/world: {not_in_world[:20]}",
                failed_operation="Verify installed packages",
                current_state=f"{len(installed)} packages installed on the target",
                possible_recovery="Inspect apk's output in the event log.",
            )
        self.events.info(EventPhase.VERIFY, f"{len(packages)} requested packages installed on the target "
                                            f"({len(installed)} with dependencies).")
