"""System settings on Alpine Linux (pine-d77), the way alpine-conf's setup-* scripts write them.

- hostname: /etc/hostname (setup-hostname), read at boot by OpenRC's hostname service;
- timezone: /etc/localtime -> /usr/share/zoneinfo/<zone> (setup-timezone -i: the
  link form, with tzdata installed on the target);
- console keymap: the BusyBox binary keymap /usr/share/bkeymaps/<layout>/<name>.bmap.gz
  (kbd-bkeymaps) copied to /etc/keymap/<name>.bmap.gz, KEYMAP= in
  /etc/conf.d/loadkmap, and the loadkmap service in the boot runlevel
  (setup-keymap). Enabling loadkmap belongs to setting the keymap on Alpine
  (it is how setup-keymap persists it), so it is done and verified here, not
  through [services]; without a chosen keymap nothing is written and loadkmap
  is left as it is.

Locale changes are refused: Alpine uses musl (no localedef/locale-gen) and
alpine-conf sets no locale.

Choices and checks read the live system (where the frontends list them) and,
when configuring, the target: with a package deployment the target is not a
copy of the live, so both need tzdata/kbd-bkeymaps.
"""

from pathlib import Path
from typing import Dict, List, Optional
import re
import shutil

from mocinha.core.errors import ExecutionError, VerificationError
from mocinha.core.events import EventPhase, EventStream
from mocinha.core.provider import ExecutionContext, ProviderContract
from mocinha.providers.sysconfig import zone_names

BKEYMAPS = "usr/share/bkeymaps"
KEYMAP_DIR = "etc/keymap"
LOADKMAP_CONF = "etc/conf.d/loadkmap"
LOADKMAP_LINK = "etc/runlevels/boot/loadkmap"


def bkeymap_names(root: Path) -> List[str]:
    """Keymap names (<name>.bmap.gz) under <root>/usr/share/bkeymaps/<layout>/."""
    base = root / BKEYMAPS
    return sorted({f.name[: -len(".bmap.gz")] for f in base.glob("*/*.bmap.gz")}) if base.is_dir() else []


def bkeymap_file(root: Path, name: str) -> Optional[Path]:
    found = sorted((root / BKEYMAPS).glob(f"*/{name}.bmap.gz")) if (root / BKEYMAPS).is_dir() else []
    return found[0] if found else None


class AlpineSysconfigProvider(ProviderContract):
    def __init__(self, name: str = "alpine", event_stream: Optional[EventStream] = None,
                 live_root: Path = Path("/")) -> None:
        super().__init__(name=name, event_stream=event_stream)
        self.live_root = live_root

    def capabilities(self) -> List[str]:
        return ["sysconfig"]

    def setting_choices(self) -> Dict[str, List[str]]:
        """Values the frontends can offer (no locale: musl has no locale compilation)."""
        choices = {"keymap": bkeymap_names(self.live_root), "timezone": zone_names(self.live_root)}
        return {k: v for k, v in choices.items() if v}

    @staticmethod
    def _problems(root: Path, context: ExecutionContext, where: str) -> List[str]:
        problems = []
        tz, km = context.metadata.get("timezone"), context.metadata.get("keymap")
        if tz and not (root / "usr/share/zoneinfo" / tz).is_file():
            problems.append(f"timezone {tz!r} not found under /usr/share/zoneinfo on the {where} (tzdata)")
        if km and bkeymap_file(root, km) is None:
            problems.append(f"console keymap {km!r} not found under /{BKEYMAPS} on the {where} (kbd-bkeymaps)")
        if km and where == "target" and not (root / "etc/init.d/loadkmap").is_file():
            problems.append("no /etc/init.d/loadkmap on the target (busybox-openrc)")
        return problems

    def validate(self, context: ExecutionContext) -> None:
        if context.metadata.get("locale"):
            raise ExecutionError(
                message="Changing the locale is not implemented on Alpine Linux.",
                cause="Alpine uses musl (no localedef/locale-gen) and alpine-conf sets no locale.",
                failed_operation="Validate locale",
                current_state="No disk has been modified.",
                possible_recovery="Install without --locale.",
            )
        problems = self._problems(self.live_root, context, "live system")
        if problems:
            raise ExecutionError(message="Settings are not available in this live system.", cause="; ".join(problems),
                                 failed_operation="Validate timezone and keymap", current_state="No disk has been modified.")

    def configure_hostname(self, context: ExecutionContext) -> None:
        etc = Path(context.target_mount) / "etc"
        etc.mkdir(parents=True, exist_ok=True)
        self.events.action(EventPhase.CONFIGURE, f"Writing /etc/hostname ({context.metadata['hostname']})")
        (etc / "hostname").write_text(context.metadata["hostname"] + "\n")

    def verify_hostname(self, context: ExecutionContext) -> None:
        f = Path(context.target_mount) / "etc" / "hostname"
        actual = f.read_text().strip() if f.is_file() else None
        if actual != context.metadata["hostname"]:
            raise VerificationError(message=f"Target hostname is {actual!r}, expected {context.metadata['hostname']!r}.",
                                    cause="/etc/hostname does not contain the chosen hostname.",
                                    failed_operation="Verify target hostname")
        self.events.info(EventPhase.VERIFY, f"Target hostname verified: {actual}")

    def configure_locale(self, context: ExecutionContext) -> None:
        root = Path(context.target_mount)
        tz, km = context.metadata.get("timezone"), context.metadata.get("keymap")
        if not (tz or km):
            self.events.info(EventPhase.CONFIGURE, "Keymap and timezone left at the target's defaults")
            return
        problems = self._problems(root, context, "target")
        if problems:
            raise ExecutionError(message="Settings are not available on the target.", cause="; ".join(problems),
                                 failed_operation="Configure timezone and keymap",
                                 possible_recovery="Install tzdata, kbd-bkeymaps and busybox-openrc on the target.")
        if tz:
            localtime = root / "etc" / "localtime"
            if localtime.is_symlink() or localtime.exists():
                localtime.unlink()
            self.events.action(EventPhase.CONFIGURE, f"Linking /etc/localtime -> /usr/share/zoneinfo/{tz}")
            localtime.symlink_to(f"/usr/share/zoneinfo/{tz}")
        if km:
            source = bkeymap_file(root, km)
            keymap = root / KEYMAP_DIR / source.name
            keymap.parent.mkdir(parents=True, exist_ok=True)
            self.events.action(EventPhase.CONFIGURE, f"Copying /{source.relative_to(root)} to /{KEYMAP_DIR}/{source.name}")
            shutil.copyfile(source, keymap)
            conf = root / LOADKMAP_CONF
            conf.parent.mkdir(parents=True, exist_ok=True)
            text = conf.read_text() if conf.is_file() else ""
            text = re.sub(r"^KEYMAP=.*\n?", "", text, flags=re.M)
            self.events.action(EventPhase.CONFIGURE, f"Setting KEYMAP=/{KEYMAP_DIR}/{source.name} in /{LOADKMAP_CONF}")
            conf.write_text(text + f"KEYMAP=/{KEYMAP_DIR}/{source.name}\n")
            link = root / LOADKMAP_LINK
            if not link.is_symlink():
                link.parent.mkdir(parents=True, exist_ok=True)
                self.events.action(EventPhase.CONFIGURE, "Enabling loadkmap in the boot runlevel (rc-update add loadkmap boot)")
                link.symlink_to("/etc/init.d/loadkmap")

    def verify_locale(self, context: ExecutionContext) -> None:
        root = Path(context.target_mount)
        problems = []
        tz, km = context.metadata.get("timezone"), context.metadata.get("keymap")
        if tz:
            link = root / "etc" / "localtime"
            if not link.is_symlink() or str(link.readlink()) != f"/usr/share/zoneinfo/{tz}" \
                    or not (root / "usr/share/zoneinfo" / tz).is_file():
                problems.append(f"/etc/localtime does not point at an installed /usr/share/zoneinfo/{tz}")
        if km:
            name = f"{km}.bmap.gz"
            conf = root / LOADKMAP_CONF
            if not (root / KEYMAP_DIR / name).is_file():
                problems.append(f"/{KEYMAP_DIR}/{name} missing")
            if not conf.is_file() or not re.search(rf"^KEYMAP=/{KEYMAP_DIR}/{re.escape(name)}$", conf.read_text(), re.M):
                problems.append(f"/{LOADKMAP_CONF} has no KEYMAP=/{KEYMAP_DIR}/{name}")
            if not (root / LOADKMAP_LINK).is_symlink():
                problems.append("loadkmap is not in the boot runlevel")
        if problems:
            raise VerificationError(message="Timezone/keymap do not match the plan.", cause="; ".join(problems),
                                    failed_operation="Verify timezone and keymap")
        self.events.info(EventPhase.VERIFY, "Target timezone and keymap verified.")

    def apply(self, context: ExecutionContext) -> None:
        self.configure_hostname(context)
        self.configure_locale(context)

    def verify(self, context: ExecutionContext) -> None:
        self.verify_hostname(context)
        self.verify_locale(context)
