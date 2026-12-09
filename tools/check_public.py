#!/usr/bin/env python3
"""Validate/export only the explicit public file set; never open local runtime data."""
import argparse
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import shutil

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_FILES = (
    '.gitignore', '.env.example', '.github/workflows/tests.yml',
    'README.md', 'requirements.txt', 'welcome_sender.py',
    'welcome/__init__.py', 'welcome/api.py', 'welcome/config.py',
    'welcome/mail.py', 'welcome/runner.py', 'welcome/state.py',
    'templates/welcome.eml', 'tests/test_welcome.py', 'tests/test_scale.py',
    'tools/load_test.py', 'tools/check_public.py',
)


def check(root=ROOT):
    problems = []
    hashes = {}
    patterns = [r'gov\d+\.ru', r'y[01]_[A-Za-z0-9_-]{20,}',
                r'gh[pousr]_[A-Za-z0-9]{20,}', r'github_pat_[A-Za-z0-9_]{20,}',
                re.escape('/' + 'Users/'), re.escape('ГК' + 'У КО'),
                re.escape('Калинин' + 'град'), re.escape('Правитель' + 'ств'), re.escape('Ц' + 'ЦТ')]
    for name in PUBLIC_FILES:
        path = root / name
        if path.is_symlink() or not path.is_file():
            problems.append(name + ': missing or symlink')
            continue
        data = path.read_bytes()
        text = data.decode('utf-8')
        if name.endswith('.eml'):
            message = BytesParser(policy=policy.default).parsebytes(data)
            text += '\n'.join(part.get_content() for part in message.walk() if part.get_content_type() in ('text/plain','text/html'))
        if any(re.search(pattern, text) for pattern in patterns):
            problems.append(name + ': private content or credential pattern')
        if name == '.env.example':
            for line in text.splitlines():
                if line.startswith(('OAUTH_TOKEN=', 'SMTP_PASSWORD=', 'ORG_IDS=', 'SMTP_USER=')) and line.split('=',1)[1].strip():
                    problems.append(name + ': nonempty private setting')
        hashes[name] = hashlib.sha256(data).hexdigest()
    if problems:
        raise ValueError('\n'.join(problems))
    return hashes


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', type=Path, help='Create a new clean directory containing only public files')
    args=parser.parse_args()
    hashes=check()
    if args.export:
        args.export.mkdir(parents=True, exist_ok=False)
        for name in PUBLIC_FILES:
            target=args.export/name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT/name, target)
        if check(args.export) != hashes:
            raise RuntimeError('Export verification failed')
    print(json.dumps({'public_files':len(hashes), 'check':'passed', 'exported':bool(args.export)},indent=2))


if __name__ == '__main__':
    main()
