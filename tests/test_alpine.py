"""Alpine Linux / pine-d77: apk-medium, OpenRC runlevels, alpine sysconfig, mkinitfs."""

from pathlib import Path
from unittest import mock
import contextlib
import copy
import subprocess
import tempfile
import tomllib
import unittest

from mocinha.core.errors import ExecutionError, ManifestError, ResolutionError, VerificationError
from mocinha.core.events import EventStream
from mocinha.core.manifest import Manifest
from mocinha.core.probe import DiskDevice, FirmwareType, SystemFacts
from mocinha.core.provider import ExecutionContext
from mocinha.core.resolver import InstallationResolver, UserChoices
from mocinha.providers import create_default_registry, wire_plan_providers
from mocinha.providers.deployment.apk_medium import ApkMediumDeploymentProvider, installed_names
from mocinha.providers.initramfs.mkinitfs import MkinitfsProvider, boot_entries
from mocinha.providers.services.openrc import OpenRCServiceProvider
from mocinha.providers.sysconfig.alpine import AlpineSysconfigProvider, bkeymap_names
from mocinha.providers.base import CommandRunner, target_api_mounts
from mocinha.providers.platform.linux import LinuxPlatformProvider

MANIFESTS = Path(__file__).parent.parent / "examples" / "manifests"
PINE = MANIFESTS / "pine-d77.toml"
HYBRID = MANIFESTS / "hybrid-d77.toml"


def proc(code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def resolve(manifest=None, **kw):
    manifest = manifest or Manifest.load_from_file(PINE)
    facts = SystemFacts(platform_name="linux", arch="x86_64", firmware=kw.pop("firmware", FirmwareType.UEFI),
                        disks=[DiskDevice(path="/dev/vda", size_bytes=40 * 2**30, model="QEMU")], running_services=[])
    registry = create_default_registry(EventStream())
    choices = dict(target_disk="/dev/vda", bootloader="grub", username="dani", password="pw", hostname="pine",
                   selected_services=set(manifest.services.default_enabled))
    choices.update(kw)
    plan = InstallationResolver(facts, manifest, registry, EventStream()).resolve(UserChoices(**choices))
    wire_plan_providers(plan, registry, manifest)
    return plan


def pine_data() -> dict:
    return tomllib.loads(PINE.read_text())


class TestRunlevelsManifest(unittest.TestCase):
    def test_runlevels_parse(self) -> None:
        m = Manifest.load_from_file(PINE)
        self.assertEqual(m.services.runlevel_of()["udev"], "sysinit")
        self.assertEqual(m.services.runlevel_of()["savecache"], "shutdown")
        self.assertNotIn("greetd", m.services.runlevel_of())  # default runlevel

    def test_runlevels_rejected_when_wrong(self) -> None:
        cases = [
            {"sysinit": ["udev"], "boot": ["udev"]},           # in two runlevels
            {"boot": ["not-declared"]},                        # not enabled by the manifest
            {"Boot Level": ["udev"]},                          # invalid runlevel name
            {"boot": "udev"},                                  # not a list
        ]
        for runlevels in cases:
            data = pine_data()
            data["services"]["runlevels"] = runlevels
            with self.assertRaises(ManifestError, msg=runlevels):
                Manifest.from_dict(data)

    def test_runlevels_refused_by_a_services_provider_without_them(self) -> None:
        data = tomllib.loads(HYBRID.read_text())
        data["services"]["runlevels"] = {"boot": ["polkitd"]}
        with self.assertRaises(ResolutionError):  # dinit has no runlevels: refused, not ignored
            resolve(Manifest.from_dict(data))

    def test_other_manifests_unchanged(self) -> None:
        for path in MANIFESTS.glob("*.toml"):
            if path.name != "pine-d77.toml":
                self.assertEqual(Manifest.load_from_file(path).services.runlevels, {}, path.name)


class TestPinePlan(unittest.TestCase):
    def test_plan_wires_alpine_providers(self) -> None:
        for firmware in (FirmwareType.UEFI, FirmwareType.BIOS):
            plan = resolve(firmware=firmware)
            names = {s.step_id: s.provider.name for s in plan.steps if s.provider is not None}
            self.assertEqual(names["deployment_copy"], "apk-medium")
            self.assertEqual(names["configure_services"], "openrc")
            self.assertEqual(names["configure_initramfs"], "mkinitfs")
            self.assertEqual(names["configure_hostname"], "alpine")
            self.assertEqual(plan.metadata["service_runlevels"]["udev"], "sysinit")
            self.assertIn("greetd", plan.metadata["enabled_services"])
            self.assertIn("runlevels", next(s for s in plan.steps if s.step_id == "configure_services").description)


class TestOpenRC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for level in ("sysinit", "boot", "default", "shutdown", "nonetwork"):
            (self.root / "etc/runlevels" / level).mkdir(parents=True)
        (self.root / "etc/init.d").mkdir(parents=True)
        for srv in ("udev", "hostname", "greetd", "sshd", "networkmanager", "mdev"):
            (self.root / "etc/init.d" / srv).write_text("#!/sbin/openrc-run\n")
        self.ctx = ExecutionContext(target_disk="/dev/vda", target_mount=str(self.root), target_partitions={}, metadata={})
        self.provider = OpenRCServiceProvider("openrc", EventStream())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def link(self, level: str, srv: str) -> Path:
        return self.root / "etc/runlevels" / level / srv

    def test_enables_in_planned_runlevels(self) -> None:
        self.link("boot", "udev").symlink_to("/etc/init.d/udev")      # in the wrong runlevel: moved
        self.link("default", "sshd").symlink_to("/etc/init.d/sshd")   # deselected: removed
        self.link("sysinit", "mdev").symlink_to("/etc/init.d/mdev")   # live-only: removed
        self.ctx.metadata.update(enabled_services=["udev", "hostname", "greetd", "networkmanager"],
                                 service_runlevels={"udev": "sysinit", "hostname": "boot"},
                                 deselected_services=["sshd"], live_only_to_clean=["mdev"])
        self.provider.validate(self.ctx)
        self.provider.apply(self.ctx)
        self.provider.verify(self.ctx)
        self.assertEqual(str(self.link("sysinit", "udev").readlink()), "/etc/init.d/udev")
        self.assertEqual(str(self.link("boot", "hostname").readlink()), "/etc/init.d/hostname")
        self.assertTrue(self.link("default", "greetd").is_symlink())
        self.assertFalse(self.link("boot", "udev").is_symlink())
        self.assertFalse(self.link("default", "sshd").is_symlink())
        self.assertFalse(self.link("sysinit", "mdev").is_symlink())
        self.provider.apply(self.ctx)  # idempotent
        self.provider.verify(self.ctx)

    def test_refusals(self) -> None:
        self.ctx.metadata.update(enabled_services=["not-installed"])
        with self.assertRaises(ExecutionError):
            self.provider.apply(self.ctx)
        self.ctx.metadata.update(enabled_services=["greetd"], service_runlevels={"greetd": "graphical"})
        with self.assertRaises(ExecutionError):  # runlevels are not created
            self.provider.apply(self.ctx)
        self.assertFalse(any((self.root / "etc/runlevels").glob("*/greetd")))
        self.ctx.metadata.update(default_target="graphical.target")
        with self.assertRaises(ExecutionError):
            self.provider.validate(self.ctx)

    def test_verify_catches_drift(self) -> None:
        self.ctx.metadata.update(enabled_services=["greetd"], service_runlevels={})
        with self.assertRaises(VerificationError):
            self.provider.verify(self.ctx)
        self.provider.apply(self.ctx)
        self.link("boot", "greetd").symlink_to("/etc/init.d/greetd")
        with self.assertRaises(VerificationError):  # also in another runlevel
            self.provider.verify(self.ctx)


class TestAlpineSysconfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "usr/share/zoneinfo/Europe").mkdir(parents=True)
        (self.root / "usr/share/zoneinfo/Europe/Lisbon").write_bytes(b"TZif2")
        (self.root / "usr/share/bkeymaps/pt").mkdir(parents=True)
        (self.root / "usr/share/bkeymaps/pt/pt-nodeadkeys.bmap.gz").write_bytes(b"bkeymap")
        (self.root / "etc/init.d").mkdir(parents=True)
        (self.root / "etc/init.d/loadkmap").write_text("#!/sbin/openrc-run\n")
        self.ctx = ExecutionContext(target_disk="/dev/vda", target_mount=str(self.root), target_partitions={}, metadata={})
        self.provider = AlpineSysconfigProvider("alpine", EventStream(), live_root=self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_like_setup_scripts(self) -> None:
        self.assertEqual(bkeymap_names(self.root), ["pt-nodeadkeys"])
        self.assertEqual(self.provider.setting_choices()["keymap"], ["pt-nodeadkeys"])
        self.assertNotIn("locale", self.provider.setting_choices())
        self.ctx.metadata.update(hostname="pine", timezone="Europe/Lisbon", keymap="pt-nodeadkeys", locale=None)
        self.provider.validate(self.ctx)
        self.provider.apply(self.ctx)
        self.provider.verify(self.ctx)
        self.assertEqual((self.root / "etc/hostname").read_text(), "pine\n")
        self.assertEqual(str((self.root / "etc/localtime").readlink()), "/usr/share/zoneinfo/Europe/Lisbon")
        self.assertEqual((self.root / "etc/keymap/pt-nodeadkeys.bmap.gz").read_bytes(), b"bkeymap")
        self.assertEqual((self.root / "etc/conf.d/loadkmap").read_text(), "KEYMAP=/etc/keymap/pt-nodeadkeys.bmap.gz\n")
        self.assertEqual(str((self.root / "etc/runlevels/boot/loadkmap").readlink()), "/etc/init.d/loadkmap")

    def test_no_choice_writes_nothing(self) -> None:
        self.ctx.metadata.update(hostname="pine", timezone=None, keymap=None, locale=None)
        self.provider.apply(self.ctx)
        self.provider.verify(self.ctx)
        self.assertFalse((self.root / "etc/conf.d/loadkmap").exists())
        self.assertFalse((self.root / "etc/runlevels/boot/loadkmap").is_symlink())

    def test_refusals(self) -> None:
        self.ctx.metadata.update(hostname="pine", locale="pt_PT.UTF-8")
        with self.assertRaises(ExecutionError):  # musl: refused, not ignored
            self.provider.validate(self.ctx)
        self.ctx.metadata.update(locale=None, keymap="dvorak")
        with self.assertRaises(ExecutionError):
            self.provider.validate(self.ctx)
        self.ctx.metadata.update(keymap="pt-nodeadkeys")
        (self.root / "etc/init.d/loadkmap").unlink()
        with self.assertRaises(ExecutionError):  # nothing to load it on the target
            self.provider.configure_locale(self.ctx)


class TestMkinitfs(unittest.TestCase):
    def test_flavor_named_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lib/modules/7.3.7-1-lts").mkdir(parents=True)
            (root / "boot").mkdir()
            (root / "boot/vmlinuz-lts").write_bytes(b"k")
            (root / "sbin").mkdir()
            (root / "sbin/mkinitfs").write_text("")
            entries = boot_entries(root)
            self.assertEqual([(e["kernel"], e["initrd"], e["version"]) for e in entries],
                             [("/boot/vmlinuz-lts", "/boot/initramfs-lts", "7.3.7-1-lts")])
            ctx = ExecutionContext(target_disk="/dev/vda", target_mount=tmp, target_partitions={},
                                   metadata={"initramfs_args": []})
            provider = MkinitfsProvider("mkinitfs", EventStream())
            with mock.patch("mocinha.providers.initramfs.mkinitfs.run_in_target") as run:
                provider.apply(ctx)
            self.assertEqual(run.call_args.args[2], ["mkinitfs", "7.3.7-1-lts"])
            self.assertEqual(ctx.metadata["boot_entries"][0]["kernel"], "/boot/vmlinuz-lts")
            with self.assertRaises(VerificationError):
                provider.verify(ctx)
            (root / "boot/initramfs-lts").write_bytes(b"i")
            provider.verify(ctx)

    def test_no_kernel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "sbin").mkdir()
            (Path(tmp) / "sbin/mkinitfs").write_text("")
            ctx = ExecutionContext(target_disk="/dev/vda", target_mount=tmp, target_partitions={}, metadata={})
            with self.assertRaises(ExecutionError):
                MkinitfsProvider("mkinitfs", EventStream()).apply(ctx)


class TestApkMedium(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.live = base / "live"
        (self.live / "etc/apk/keys").mkdir(parents=True)
        (self.live / "etc/apk/keys/d77.rsa.pub").write_text("KEY")
        self.medium = base / "medium"
        (self.medium / "apks/x86_64").mkdir(parents=True)
        (self.medium / "apks/x86_64/APKINDEX.tar.gz").write_bytes(b"")
        self.target = base / "target"
        self.target.mkdir()
        self.manifest = Manifest.load_from_file(PINE)
        self.ctx = ExecutionContext(target_disk="/dev/vda", target_mount=str(self.target), target_partitions={},
                                    metadata={"packages": copy.deepcopy(self.manifest.packages), "firmware": "UEFI",
                                              "install_source": str(self.medium),
                                              "live_only_packages": ["mocinha", "pine-d77-mocinha"]})
        self.provider = ApkMediumDeploymentProvider("apk-medium", EventStream(), live_root=self.live)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_package_set_per_firmware(self) -> None:
        self.ctx.metadata["packages"].install.append("mocinha")  # live-only: never installed
        _, packages = self.provider._package_set(self.ctx)
        self.assertIn("grub-efi", packages)
        self.assertNotIn("grub-bios", packages)
        self.assertNotIn("mocinha", packages)
        self.ctx.metadata["firmware"] = "BIOS"
        _, packages = self.provider._package_set(self.ctx)
        self.assertIn("grub-bios", packages)
        self.assertNotIn("grub-efi", packages)

    def test_refusals(self) -> None:
        self.ctx.metadata["packages"].collections = ["core"]
        with self.assertRaises(ExecutionError):  # crux-pkgadd's model, not apk's
            self.provider._package_set(self.ctx)
        self.ctx.metadata["packages"].collections = []
        self.ctx.metadata["install_source"] = str(self.medium / "nowhere")
        with self.assertRaises(ExecutionError):  # medium not mounted where the manifest says
            self.provider._package_set(self.ctx)

    def test_validate_resolves_offline_before_confirmation(self) -> None:
        calls = []
        def run(cmd, **kw):
            calls.append(cmd)
            return proc(0, "(1/724) Installing musl\nOK: 3339 MiB in 724 packages\n")
        with mock.patch("shutil.which", return_value="/sbin/apk"), \
                mock.patch.object(self.provider.runner, "run", side_effect=run):
            self.provider.validate(self.ctx)
        simulate = calls[-1]
        self.assertIn("--simulate", simulate)
        self.assertIn("--no-network", simulate)
        self.assertNotIn(str(self.target), simulate)  # a throwaway root, never the target or the live
        with mock.patch("shutil.which", return_value="/sbin/apk"), \
                mock.patch.object(self.provider.runner, "run",
                                  return_value=proc(1, "", "ERROR: unable to select packages:\n  geary (no such package)")):
            with self.assertRaises(ExecutionError) as err:
                self.provider.validate(self.ctx)
        self.assertIn("geary", err.exception.cause)

    def test_apply_installs_from_the_medium_with_api_mounts(self) -> None:
        calls = []
        mounted = []

        @contextlib.contextmanager
        def api_mounts(runner, root, **kw):
            mounted.append(root)
            yield

        def run(cmd, **kw):
            calls.append(cmd)
            repos = Path(cmd[cmd.index("--repositories-file") + 1]).read_text()
            self.assertEqual(repos, f"{self.medium / 'apks'}\n")
            return proc(0)
        with mock.patch("mocinha.providers.deployment.apk_medium.target_api_mounts", api_mounts), \
                mock.patch.object(self.provider.runner, "run", side_effect=run):
            self.provider.apply(self.ctx)
        cmd = calls[0]
        self.assertEqual(cmd[:3], ["apk", "--root", str(self.target)])
        for flag in ("--initdb", "--no-network", "--clean-protected"):
            self.assertIn(flag, cmd)
        self.assertIn("d77-sway-skel", cmd)
        self.assertEqual(mounted, [str(self.target)])
        self.assertEqual((self.target / "etc/apk/keys/d77.rsa.pub").read_text(), "KEY")  # setup-disk copies them too

        with mock.patch("mocinha.providers.deployment.apk_medium.target_api_mounts", api_mounts), \
                mock.patch.object(self.provider.runner, "run",
                                  return_value=proc(1, "", "ERROR: lib/apk/exec/grub-2.16-r4.trigger: exited with error 1")):
            with self.assertRaises(ExecutionError):  # a failing trigger is not ignored
                self.provider.apply(self.ctx)

    def test_verify_reads_the_target_database(self) -> None:
        _, packages = self.provider._package_set(self.ctx)
        db = self.target / "lib/apk/db/installed"
        db.parent.mkdir(parents=True)
        (self.target / "etc/apk").mkdir(parents=True, exist_ok=True)
        db.write_text("".join(f"C:Q1x=\nP:{p}\nV:1.0-r0\n\n" for p in packages[:-1]))
        (self.target / "etc/apk/world").write_text("\n".join(packages) + "\n")
        with self.assertRaises(VerificationError):
            self.provider.verify(self.ctx)
        db.write_text(db.read_text() + f"P:{packages[-1]}\nV:1\n\n")
        self.assertEqual(installed_names(self.target), set(packages))
        self.provider.verify(self.ctx)


class TestBusyBoxLive(unittest.TestCase):
    """Regressions from the first real run on an Alpine (BusyBox) userland."""

    def test_busybox_umount_refused_before_confirmation(self) -> None:
        ctx = ExecutionContext(target_disk="/dev/vda", target_mount="/mnt", target_partitions={}, metadata={})
        with mock.patch("shutil.which", side_effect=lambda t: f"/bin/{t}"), \
                mock.patch("os.path.realpath", side_effect=lambda p: "/bin/busybox" if p == "/bin/umount" else p):
            with self.assertRaises(ExecutionError) as err:
                LinuxPlatformProvider("linux", EventStream()).validate(ctx)
        self.assertIn("umount -R", err.exception.message)

    def test_devpts_gets_a_numeric_gid(self) -> None:
        runner = CommandRunner(event_stream=EventStream())
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(runner, "run", return_value=proc(0)) as run, \
                mock.patch("os.path.ismount", return_value=False):
            with target_api_mounts(runner, tmp):
                pass
        devpts = next(c.args[0] for c in run.call_args_list if "devpts" in c.args[0])
        options = devpts[devpts.index("-o") + 1]
        self.assertRegex(options, r"gid=\d+")  # BusyBox mount does not translate gid=tty


if __name__ == "__main__":
    unittest.main()
