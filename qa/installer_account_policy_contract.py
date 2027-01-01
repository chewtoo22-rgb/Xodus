#!/usr/bin/env python3
"""Reject installer scripts that preset a password or hand out broad sudo.

Checks the scripts as they will run: the derived online installer, first-boot
backend and offline installer module, from a checkout or from a built image.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re

SETUP = 'usr/share/pearOS-installer/system_install/setup'
POST_SETUP = 'usr/share/pearOS-installer/post-install/post_setup'
MAKEFILE = 'usr/share/pearOS-installer/post-install/Makefile'
OFFLINE = 'etc/calamares/modules/shellprocess-pear-autouser.conf'
STALE_BACKEND = 'usr/local/bin/post_setup'
LIVE_RULE = 'etc/sudoers.d/g_wheel'
HARDEN = 'python3 /usr/lib/xodus/xodus-account-policy harden --target-root '
VERIFY = 'python3 /usr/lib/xodus/xodus-account-policy verify --target-root /mnt'
# The only password Xodus ever sets is the one typed on the setup screen.
OWNER_PASSWORD = 'if ! chpasswd <<<"$USER_NAME:$user_passwd"; then'
PRESETS = (
    (re.compile(r'\bNOPASSWD\b|!\s*authenticate\b'), 'grants sudo with no password'),
    (re.compile(r'''\b\w*(?:passwd|password)=(?!["']?\$|\(hidden\))["']?[^\s"']''', re.I), 'presets a password'),
    (re.compile(r'\b(?:useradd|usermod)\b.*\s(?:-p|--password)\b'), 'presets a password hash'),
    (re.compile(r'\bpasswd\b.*\s(?:-d|--delete|-s|--stdin)\b'), 'empties or presets a password'),
)


def active(text):
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip() and not line.lstrip().startswith('#'):
            yield number, line.strip()


def presets(name, text, owner_password=False):
    """Return every line that gives an account access its owner did not choose."""
    found = []
    for number, line in active(text):
        if owner_password and line == OWNER_PASSWORD:
            continue
        if re.search(r'\bchpasswd\b', line):
            found.append(f'{name}:{number} sets a password')
        found += [f'{name}:{number} {reason}' for pattern, reason in PRESETS if pattern.search(line)]
    return found


def check(setup, post_setup, makefile, offline):
    problems = presets('setup', setup) + presets('offline installer', offline) + presets('setup Makefile', makefile)
    problems += presets('post_setup', post_setup, owner_password=True)
    if post_setup.count(OWNER_PASSWORD) != 1:
        problems.append('post_setup no longer sets the password its owner typed')
    if re.search(r'\bsudo\b', makefile):
        problems.append('setup Makefile needs sudo that the setup account does not have')
    if post_setup.count('rm -f /etc/sudoers.d/xodus-setup-user') != 2:
        problems.append('post_setup does not remove the setup rule both at the end and on the next boot')
    end = setup.find('  # Sends the install finished messages to the frontend\n')
    account = setup.find('arch-chroot /mnt useradd ')
    if not 0 <= account < setup.find(HARDEN + '/mnt') < setup.find(VERIFY) < end:
        problems.append('setup does not lock the accounts and check them before it finishes')
    account = offline.find('useradd ')
    if not 0 <= account < offline.find(HARDEN + '${ROOT}') or offline.rstrip().splitlines()[-1].find(HARDEN) < 0:
        problems.append('offline installer does not finish its account step with the account policy')
    return problems


def check_image(root):
    """Check the scripts and sudo rules inside an extracted live image."""
    def read(relative):
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError('missing or unsafe image file: ' + relative)
        return path.read_text()
    problems = check(read(SETUP), read(POST_SETUP), read(MAKEFILE), read(OFFLINE))
    if (root / STALE_BACKEND).exists():
        problems.append('image still ships the outdated ' + STALE_BACKEND)
    rules = [root / 'etc/sudoers', *sorted((root / 'etc/sudoers.d').iterdir())]
    for path in rules:
        relative = path.relative_to(root).as_posix()
        # The live session has no password by design; installers drop this rule.
        if relative != LIVE_RULE:
            problems += presets(relative, read(relative))
    return problems


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image_root', type=Path, help='extracted live image root')
    args = parser.parse_args()
    try:
        issues = check_image(args.image_root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise SystemExit(f'Installer account policy: {exc}')
    if issues:
        raise SystemExit('Installer account policy:\n' + '\n'.join(issues))
    print('installer_account_policy=pass')
