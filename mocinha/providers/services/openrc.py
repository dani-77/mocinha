"""OpenRC services (Alpine Linux; pine-d77).

A service is available when its init script /etc/init.d/<name> exists on the
target. It is enabled by a link in a runlevel directory:
/etc/runlevels/<runlevel>/<name> -> /etc/init.d/<name>, which is what
`rc-update add <name> <runlevel>` creates.

OpenRC enables every service in a named runlevel (sysinit, boot, default,
shutdown, ...). The runlevel is remaster policy: [services].runlevels places
services in runlevels, and the services it does not name go to "default"
(rc-update's own default). An enabled service ends up linked in its planned
runlevel only; links in other runlevels are removed, so the target matches the
plan. Runlevels are not created: a runlevel the target does not have is an
error (rc-update refuses it too).

Alpine packages do not enable their services (not even under apk add --root),
so on a system installed from packages the runlevels hold exactly what the
manifest declares. The links are written directly: rc-update needs no running
OpenRC, but writing them is the same native state, and it does not depend on a
chroot.
"""

from pathlib import Path
from typing import Dict, List, Optional

from mocinha.core.errors import ExecutionError, VerificationError
from mocinha.core.events import EventPhase, EventStream
from mocinha.core.provider import ExecutionContext, ProviderContract

INIT_D = "etc/init.d"
RUNLEVELS = "etc/runlevels"
DEFAULT_RUNLEVEL = "default"


def service_exists(root: Path, name: str) -> bool:
    return (root / INIT_D / name).is_file()


def _present(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def runlevels_of(root: Path, name: str) -> List[str]:
    """Runlevels whose directory has an entry for the service."""
    base = root / RUNLEVELS
    if not base.is_dir():
        return []
    return sorted(level.name for level in base.iterdir() if level.is_dir() and _present(level / name))


class OpenRCServiceProvider(ProviderContract):
    def __init__(self, name: str = "openrc", event_stream: Optional[EventStream] = None) -> None:
        super().__init__(name=name, event_stream=event_stream)

    def capabilities(self) -> List[str]:
        return ["services", "service-management", "runlevels"]

    @staticmethod
    def _planned(context: ExecutionContext) -> Dict[str, str]:
        """enabled service -> runlevel."""
        levels = context.metadata.get("service_runlevels") or {}
        return {s: levels.get(s, DEFAULT_RUNLEVEL) for s in context.metadata.get("enabled_services", [])}

    @staticmethod
    def _to_disable(context: ExecutionContext) -> List[str]:
        return context.metadata.get("live_only_to_clean", []) + context.metadata.get("deselected_services", [])

    def validate(self, context: ExecutionContext) -> None:
        if context.metadata.get("default_target"):
            raise ExecutionError(
                message="[services].default_target is not supported by the OpenRC provider.",
                cause="OpenRC boots the 'default' runlevel; services are placed with [services].runlevels.",
                failed_operation="Validate OpenRC services",
                current_state=f"default_target={context.metadata['default_target']!r}",
                possible_recovery="Remove default_target from the manifest.",
            )

    def apply(self, context: ExecutionContext) -> None:
        root = Path(context.target_mount)
        planned = self._planned(context)
        missing = [s for s in planned if not service_exists(root, s)]
        if missing:
            raise ExecutionError(
                message=f"OpenRC services not installed on the target: {missing}",
                cause=f"No init script /{INIT_D}/<name> for {missing}.",
                failed_operation="Enable OpenRC services",
                possible_recovery="Install the packages that ship them (often the -openrc subpackage) "
                                  "or drop them from the manifest.",
            )
        absent_levels = sorted({lvl for lvl in planned.values() if not (root / RUNLEVELS / lvl).is_dir()})
        if absent_levels:
            raise ExecutionError(
                message=f"Runlevels not present on the target: {absent_levels}",
                cause=f"There is no /{RUNLEVELS}/<runlevel> directory for them; Mocinha does not create runlevels.",
                failed_operation="Enable OpenRC services",
                current_state=f"Runlevels: {sorted(p.name for p in (root / RUNLEVELS).iterdir() if p.is_dir())}"
                if (root / RUNLEVELS).is_dir() else f"/{RUNLEVELS} does not exist",
                possible_recovery="Fix [services].runlevels (OpenRC's own are sysinit, boot, default, shutdown).",
            )
        for srv in self._to_disable(context):
            for level in runlevels_of(root, srv):
                self.events.action(EventPhase.CONFIGURE, f"Disabling OpenRC service {srv} (rc-update del {srv} {level})")
                (root / RUNLEVELS / level / srv).unlink()
        for srv, level in planned.items():
            for other in runlevels_of(root, srv):
                if other != level:
                    self.events.action(EventPhase.CONFIGURE,
                                       f"Moving OpenRC service {srv} out of runlevel {other} (planned: {level})")
                    (root / RUNLEVELS / other / srv).unlink()
            link = root / RUNLEVELS / level / srv
            if link.is_symlink() and str(link.readlink()) == f"/{INIT_D}/{srv}":
                self.events.info(EventPhase.CONFIGURE, f"OpenRC service {srv} already in runlevel {level}")
                continue
            if _present(link):
                link.unlink()
            self.events.action(EventPhase.CONFIGURE, f"Enabling OpenRC service {srv} (rc-update add {srv} {level})")
            link.symlink_to(f"/{INIT_D}/{srv}")

    def verify(self, context: ExecutionContext) -> None:
        root = Path(context.target_mount)
        planned = self._planned(context)
        problems = [f"{s} has no init script" for s in planned if not service_exists(root, s)]
        for srv, level in planned.items():
            link = root / RUNLEVELS / level / srv
            if not (link.is_symlink() and str(link.readlink()) == f"/{INIT_D}/{srv}"):
                problems.append(f"{srv} not enabled in runlevel {level}")
            extra = [lvl for lvl in runlevels_of(root, srv) if lvl != level]
            if extra:
                problems.append(f"{srv} also in runlevels {extra}")
        problems += [f"{s} still enabled in {runlevels_of(root, s)}" for s in self._to_disable(context)
                     if runlevels_of(root, s)]
        if problems:
            raise VerificationError(message="OpenRC services do not match the plan.", cause="; ".join(problems),
                                    failed_operation="Verify OpenRC services")
        by_level: Dict[str, List[str]] = {}
        for srv, level in planned.items():
            by_level.setdefault(level, []).append(srv)
        self.events.info(EventPhase.VERIFY, f"OpenRC services verified: {by_level}, disabled {self._to_disable(context)}")
