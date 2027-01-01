#!/usr/bin/env python3
"""Leave no password anyone could know in advance on an installed Xodus disk.

Both install routes finish with the temporary `default` account, which signs in
by itself on the first boot and runs the setup screen where the owner picks a
name and password. Until then nobody has chosen a password, so every account on
the new disk must be locked, and `default` may run one root program: the setup
backend that creates the owner's account.

`harden` puts an offline target root into that state. `verify` proves it and is
read-only. Neither one touches the running system.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import stat
import tempfile

SETUP_USER = 'default'
SETUP_PROGRAM = 'usr/local/bin/post_setup'
SETUP_RULE_FILE = 'etc/sudoers.d/xodus-setup-user'
SETUP_RULE = (
    '# First-boot setup only. post_setup and pearos-remove-default-user.service delete this file.\n'
    f'{SETUP_USER} ALL=(root) NOPASSWD: /{SETUP_PROGRAM}\n'
)
# Live-session conveniences that the offline installer copies to the disk.
LIVE_RULE_FILE = 'etc/sudoers.d/g_wheel'
SSH_LINKS = tuple(f'etc/systemd/system/{wants}/{unit}' for wants, unit in (
    ('multi-user.target.wants', 'sshd.service'), ('sockets.target.wants', 'sshd.socket')))
# Nobody knows a password for `default`, so a locked screen would strand setup.
LOCK_SCREEN_FILE = '.config/kscreenlockerrc'
LOCK_SCREEN = '[Daemon]\nAutolock=false\nLockOnResume=false\n'


def fail(message):
    raise ValueError('Xodus account policy: ' + message)


def safe(root, relative, required=False):
    path = root / relative
    for parent in path.parents:
        if parent == root:
            break
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            fail('unsafe directory in target path: ' + relative)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        fail('not a regular file: ' + relative)
    if required and not path.exists():
        fail('missing file: ' + relative)
    return path


def write(path, data, mode, owner):
    """Replace one file atomically so a failure never leaves half a shadow file."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fchown(stream.fileno(), *owner)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def records(root, relative, minimum):
    rows = [line.split(':') for line in safe(root, relative, True).read_text().splitlines() if line.strip()]
    if any(len(row) < minimum for row in rows):
        fail('malformed record in ' + relative)
    names = [row[0] for row in rows]
    if len(names) != len(set(names)):
        fail('duplicate account in ' + relative)
    for name in ('root', SETUP_USER):
        if name not in names:
            fail(f'account {name} is missing from {relative}')
    return rows


def locked(password):
    return password.startswith(('!', '*'))


def sudo_rules(text):
    """Yield active logical lines. `#1000 ...` names a user id, not a comment."""
    for line in re.sub(r'\\\n', ' ', text).splitlines():
        line = line.strip()
        if line and (not line.startswith('#') or re.match(r'#\d', line)):
            yield line


def passwordless(rule):
    return re.search(r'\bNOPASSWD\b|!\s*authenticate\b', rule) is not None


def sudo_files(root):
    safe(root, 'etc/sudoers', True)
    yield 'etc/sudoers'
    directory = root / 'etc/sudoers.d'
    if directory.is_symlink():
        fail('etc/sudoers.d is a symlink')
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            yield 'etc/sudoers.d/' + path.name


def console_autologins(root):
    units = root / 'etc/systemd/system'
    for path in sorted(units.glob('*getty@*.service.d/*.conf')) if units.is_dir() else ():
        relative = path.relative_to(root).as_posix()
        if re.search(r'^\s*ExecStart=.*--autologin\b', safe(root, relative).read_text(), re.M):
            yield relative


def harden(root, setup_program):
    if setup_program.is_symlink() or not setup_program.is_file():
        fail('setup program is missing or unsafe: ' + str(setup_program))
    account = next(row for row in records(root, 'etc/passwd', 7) if row[0] == SETUP_USER)
    shadow_rows = records(root, 'etc/shadow', 9)
    for relative in (SETUP_RULE_FILE, SETUP_PROGRAM, LIVE_RULE_FILE):
        safe(root, relative)
    home = root / account[5].lstrip('/')
    lock_screen = safe(root, account[5].lstrip('/') + '/' + LOCK_SCREEN_FILE)
    if account[5] != '/home/' + SETUP_USER or home.is_symlink() or not home.is_dir():
        fail('setup account has no real home directory')
    autologins = list(console_autologins(root))

    shadow = root / 'etc/shadow'
    status = shadow.stat()
    owner = (status.st_uid, status.st_gid)
    for row in shadow_rows:
        if not locked(row[1]):
            row[1] = '!*'
    write(shadow, ('\n'.join(':'.join(row) for row in shadow_rows) + '\n').encode(),
          stat.S_IMODE(status.st_mode), owner)

    for relative in (LIVE_RULE_FILE, *autologins):
        (root / relative).unlink(missing_ok=True)
    for relative in SSH_LINKS:
        link = root / relative
        if link.is_symlink() or link.exists():
            link.unlink()

    system = (root / 'etc').stat()
    system = (system.st_uid, system.st_gid)
    for relative, data, mode in ((SETUP_PROGRAM, setup_program.read_bytes(), 0o755),
                                 (SETUP_RULE_FILE, SETUP_RULE.encode(), 0o440)):
        (root / relative).parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        write(root / relative, data, mode, system)

    user = (int(account[2]), int(account[3]))
    if not lock_screen.parent.exists():
        lock_screen.parent.mkdir(mode=0o700)
        os.chown(lock_screen.parent, *user)
    write(lock_screen, LOCK_SCREEN.encode(), 0o600, user)
    verify(root)


def verify(root):
    problems = []
    for row in records(root, 'etc/passwd', 7):
        if row[1] != 'x':
            problems.append(f'account {row[0]} keeps its password outside /etc/shadow')
    for row in records(root, 'etc/shadow', 9):
        if not locked(row[1]):
            kind = 'a preset' if row[1] else 'an empty'
            problems.append(f'account {row[0]} has {kind} password')

    rule_path = safe(root, SETUP_RULE_FILE, True)
    if rule_path.read_text() != SETUP_RULE or stat.S_IMODE(rule_path.stat().st_mode) != 0o440:
        problems.append('the setup rule differs from the reviewed one')
    for relative in sudo_files(root):
        if relative == SETUP_RULE_FILE:
            continue
        for rule in sudo_rules(safe(root, relative).read_text()):
            if passwordless(rule):
                problems.append(f'{relative} allows sudo with no password: {rule}')

    program = safe(root, SETUP_PROGRAM, True).stat()
    if stat.S_IMODE(program.st_mode) != 0o755 or program.st_uid != (root / 'etc').stat().st_uid:
        problems.append('the setup program could be changed by another account')
    problems += [f'{relative} signs in on a console with no password' for relative in console_autologins(root)]
    problems += [f'{relative} turns on remote login before setup' for relative in SSH_LINKS
                 if (root / relative).is_symlink() or (root / relative).exists()]
    if problems:
        fail('; '.join(problems))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('harden', 'verify'):
        command = commands.add_parser(name)
        command.add_argument('--target-root', type=Path, required=True)
        if name == 'harden':
            command.add_argument('--setup-program', type=Path, required=True)
    args = parser.parse_args()
    try:
        target = args.target_root.resolve(strict=True)
        if target == Path('/') or args.target_root.is_symlink() or not target.is_dir():
            fail('target must be an offline root directory')
        if args.command == 'harden':
            harden(target, args.setup_program)
        else:
            verify(target)
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc))
    print(f'xodus_account_policy={args.command}-pass')
