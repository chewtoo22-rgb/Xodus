#!/usr/bin/env python3
"""Account policy tests on disposable roots. No account on the host is touched."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'overlay/identity/installed/account-policy.py'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


policy = load('account_policy', HELPER)
contract = load('installer_account_policy_contract', ROOT / 'qa/installer_account_policy_contract.py')
calamares = load('calamares_identity', ROOT / 'overlay/identity/installer/apply-calamares-identity.py')

OFFLINE = '''script:
    # Password: pearos  (you can change this later with `passwd default`)
    - command: "arch-chroot ${ROOT} useradd -m -g users -G wheel,autologin -s /bin/bash default"
    - command: "arch-chroot ${ROOT} bash -c \\"echo 'default:pearos' | chpasswd\\""
    - command: "bash -c \\"printf 'default ALL=(ALL) NOPASSWD:ALL\\n' >> ${ROOT}/etc/sudoers\\""'''
SETUP = '''  arch-chroot /mnt useradd -m -g users -G wheel -s /bin/bash "default"
  if ! python3 /usr/lib/xodus/xodus-account-policy harden --target-root /mnt; then
  if ! python3 /usr/lib/xodus/xodus-account-policy verify --target-root /mnt; then
  # Sends the install finished messages to the frontend
'''
POST_SETUP = '''if ! chpasswd <<<"$USER_NAME:$user_passwd"; then
ExecStartPre=/bin/rm -f /etc/sudoers.d/xodus-setup-user
rm -f /etc/sudoers.d/xodus-setup-user
'''


class AccountPolicy(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='xodus-account-policy-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'target'
        self.program = Path(temporary.name) / 'post_setup'
        self.program.write_text('#!/bin/bash\nreviewed backend\n')
        uid, gid = os.getuid(), os.getgid()
        self.put('etc/passwd', 'root:x:0:0:root:/root:/usr/bin/bash\nbin:x:1:1::/:/usr/bin/nologin\n'
                               f'default:x:{uid}:{gid}::/home/default:/bin/bash\n')
        # What the two installers leave behind without the policy: a known root
        # password (online) is a hash, a copied live root (offline) is empty.
        self.put('etc/shadow', 'root::14871::::::\nbin:!*:20814::::::\ndefault:$6$known$hash:20814:0:99999:7:::\n', 0o600)
        self.put('etc/sudoers', '# %wheel ALL=(ALL) NOPASSWD: ALL\nroot ALL=(ALL:ALL) ALL\n@includedir /etc/sudoers.d\n', 0o440)
        self.put('etc/sudoers.d/g_wheel', '%wheel ALL=(ALL) NOPASSWD: ALL\n', 0o440)
        self.put('etc/systemd/system/getty@tty1.service.d/autologin.conf',
                 '[Service]\nExecStart=\nExecStart=-/sbin/agetty --autologin root --noclear %I 38400 linux\n')
        self.put('usr/local/bin/post_setup', 'outdated backend\n')
        (self.root / 'home/default').mkdir(parents=True)
        wants = self.root / 'etc/systemd/system/multi-user.target.wants'
        wants.mkdir()
        (wants / 'sshd.service').symlink_to('/usr/lib/systemd/system/sshd.service')
        (wants / 'NetworkManager.service').symlink_to('/usr/lib/systemd/system/NetworkManager.service')

    def put(self, relative, text, mode=0o644):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.chmod(0o600)
        path.write_text(text)
        path.chmod(mode)
        return path

    def snapshot(self):
        # Never follow a link: one case points at the host's own shadow file.
        return {path: os.readlink(path) if path.is_symlink() else path.is_file() and path.read_bytes()
                for path in self.root.rglob('*')}

    def harden(self):
        policy.harden(self.root, self.program)

    def test_hardened_root_has_no_usable_password_and_one_setup_rule(self):
        self.harden()
        shadow = dict(line.split(':')[:2] for line in (self.root / 'etc/shadow').read_text().splitlines())
        self.assertEqual(shadow, {'root': '!*', 'bin': '!*', 'default': '!*'})
        self.assertEqual(stat.S_IMODE((self.root / 'etc/shadow').stat().st_mode), 0o600)
        rule = self.root / 'etc/sudoers.d/xodus-setup-user'
        self.assertEqual(stat.S_IMODE(rule.stat().st_mode), 0o440)
        self.assertEqual([line for line in rule.read_text().splitlines() if not line.startswith('#')],
                         ['default ALL=(root) NOPASSWD: /usr/local/bin/post_setup'])
        program = self.root / 'usr/local/bin/post_setup'
        self.assertEqual(program.read_bytes(), self.program.read_bytes())
        self.assertEqual(stat.S_IMODE(program.stat().st_mode), 0o755)
        self.assertEqual((self.root / 'home/default/.config/kscreenlockerrc').read_text(),
                         '[Daemon]\nAutolock=false\nLockOnResume=false\n')
        for gone in ('etc/sudoers.d/g_wheel', 'etc/systemd/system/getty@tty1.service.d/autologin.conf',
                     'etc/systemd/system/multi-user.target.wants/sshd.service'):
            self.assertFalse(os.path.lexists(self.root / gone), gone)
        self.assertTrue((self.root / 'etc/systemd/system/multi-user.target.wants/NetworkManager.service').is_symlink())
        before = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        policy.verify(self.root)
        self.harden()
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()})

    def test_verify_names_every_way_back_in(self):
        cases = {
            'preset password': (('etc/shadow', 'root:$6$a$b:1::::::\nbin:!*:1::::::\ndefault:!*:1::::::\n'), 'root has a preset'),
            'empty password': (('etc/shadow', 'root:!*:1::::::\nbin:!*:1::::::\ndefault::1::::::\n'), 'default has an empty'),
            'password in passwd': (('etc/passwd', 'root::0:0::/root:/bin/bash\ndefault:x:1000:985::/home/default:/bin/bash\n'), 'outside /etc/shadow'),
            'blanket rule': (('etc/sudoers', 'default ALL=(ALL) NOPASSWD:ALL\n'), 'etc/sudoers allows'),
            'continued rule': (('etc/sudoers', 'default ALL=(ALL) \\\n  NOPASSWD: ALL\n'), 'etc/sudoers allows'),
            'rule by user id': (('etc/sudoers', '#1000 ALL=(ALL) NOPASSWD: ALL\n'), 'etc/sudoers allows'),
            'no authentication': (('etc/sudoers', 'Defaults:default !authenticate\n'), 'etc/sudoers allows'),
            'app rule': (('etc/sudoers.d/pearos-apps', 'sam ALL=(ALL) NOPASSWD: /usr/bin/pearos-appstore\n'), 'pearos-apps allows'),
            'widened setup rule': (('etc/sudoers.d/xodus-setup-user', 'default ALL=(ALL) NOPASSWD: ALL\n'), 'setup rule differs'),
            'console': (('etc/systemd/system/getty@tty1.service.d/x.conf', 'ExecStart=-/sbin/agetty --autologin root %I\n'), 'signs in on a console'),
            'remote login': (('etc/systemd/system/multi-user.target.wants/sshd.service', ''), 'remote login'),
            'writable program': (('usr/local/bin/post_setup', 'x', 0o777), 'could be changed'),
        }
        for name, (change, message) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.harden()
                self.put(*change)
                with self.assertRaisesRegex(ValueError, message):
                    policy.verify(self.root)

    def test_unsafe_target_fails_before_any_change(self):
        def link(relative, target):
            (self.root / relative).unlink()
            (self.root / relative).symlink_to(target)
        cases = {
            'shadow link': lambda: link('etc/shadow', '/etc/shadow'),
            'setup program link': lambda: link('usr/local/bin/post_setup', '/etc/passwd'),
            'no setup account': lambda: self.put('etc/passwd', 'root:x:0:0::/root:/bin/bash\n'),
            'no setup home': lambda: (self.root / 'home/default').rmdir(),
            'no reviewed backend': lambda: self.program.unlink(),
            'malformed shadow': lambda: self.put('etc/shadow', 'root::\ndefault:!\n'),
        }
        for name, break_it in cases.items():
            with self.subTest(name):
                self.setUp()
                break_it()
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.harden()
                self.assertEqual(before, self.snapshot())

    def test_command_line_refuses_the_running_system(self):
        for command in (['verify', '--target-root', '/'], ['harden', '--target-root', '/', '--setup-program', str(self.program)]):
            result = subprocess.run([sys.executable, str(HELPER), *command], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('offline root', result.stderr)
        result = subprocess.run([sys.executable, str(HELPER), 'harden', '--target-root', str(self.root),
                                 '--setup-program', str(self.program)], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, 'xodus_account_policy=harden-pass\n'), result.stderr)


class InstallerContract(unittest.TestCase):
    def setUp(self):
        self.offline = calamares.derive_accounts(OFFLINE)

    def problems(self, **change):
        parts = dict(setup=SETUP, post_setup=POST_SETUP, makefile='build:\n\tnpm start\n', offline=self.offline)
        parts.update(change)
        return contract.check(**parts)

    def test_reviewed_scripts_pass_and_pinned_offline_module_fails(self):
        self.assertEqual(self.problems(), [])
        found = '\n'.join(self.problems(offline=OFFLINE))
        for reason in ('sets a password', 'grants sudo with no password', 'does not finish its account step'):
            self.assertIn(reason, found)

    def test_changed_offline_module_is_rejected(self):
        for old in ("default:pearos", 'NOPASSWD:ALL'):
            with self.assertRaises(ValueError):
                calamares.derive_accounts(OFFLINE.replace(old, 'changed'))

    def test_presets_cannot_come_back(self):
        for line in ('user_passwd="pear"', 'root_passwd=pear', 'chpasswd <<<"root:$root_passwd"',
                     "echo 'root:x' | arch-chroot /mnt chpasswd", 'usermod -p "$hash" root', 'passwd -d root',
                     'echo "default ALL=(ALL) NOPASSWD:ALL" >> /mnt/etc/sudoers', 'Defaults !authenticate'):
            with self.subTest(line):
                self.assertTrue(self.problems(setup=line + '\n' + SETUP))
                self.assertTrue(self.problems(post_setup=line + '\n' + POST_SETUP))
        self.assertTrue(self.problems(makefile='build:\n\tsudo cp post_setup /usr/local/bin/post_setup\n'))
        self.assertTrue(self.problems(post_setup=POST_SETUP.replace('ExecStartPre=/bin/rm', 'true')))
        self.assertTrue(self.problems(setup=SETUP.replace('verify', 'skip')))
        self.assertEqual(self.problems(setup='# user_passwd="pear"\n' + SETUP), [])

    def test_image_allows_only_the_live_session_rule(self):
        with tempfile.TemporaryDirectory(prefix='xodus-account-image-') as temporary:
            root = Path(temporary)
            for relative, text in ((contract.SETUP, SETUP), (contract.POST_SETUP, POST_SETUP),
                                   (contract.MAKEFILE, 'build:\n\tnpm start\n'), (contract.OFFLINE, self.offline),
                                   ('etc/sudoers', 'root ALL=(ALL:ALL) ALL\n'),
                                   ('etc/sudoers.d/g_wheel', '%wheel ALL=(ALL) NOPASSWD: ALL\n')):
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text(text)
            self.assertEqual(contract.check_image(root), [])
            (root / 'etc/sudoers.d/extra').write_text('sam ALL=(ALL) NOPASSWD: ALL\n')
            self.assertIn('etc/sudoers.d/extra:1 grants', contract.check_image(root)[0])
            (root / 'etc/sudoers.d/extra').unlink()
            (root / contract.STALE_BACKEND).parent.mkdir(parents=True)
            (root / contract.STALE_BACKEND).write_text('old')
            self.assertIn('outdated', contract.check_image(root)[0])


if __name__ == '__main__':
    unittest.main()
