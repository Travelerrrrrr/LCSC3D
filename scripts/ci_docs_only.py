"""Classify the changes in a GitHub Actions pull request merge commit."""

import argparse
from collections.abc import Iterable
import os
from pathlib import Path
import subprocess
import sys


REPOSITORY = Path(__file__).resolve().parents[1]


def is_docs_only(paths: Iterable[str]) -> bool:
    paths = tuple(paths)
    return bool(paths) and all(
        not path.startswith(('/', 'docs/images/'))
        and '..' not in path
        and path.endswith('.md')
        and (path.startswith('docs/') or '/' not in path)
        for path in paths
    )


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ['git', '-C', str(REPOSITORY), *args],
        env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(REPOSITORY.parent)),
    )


def classify(event: str) -> bool:
    if event != 'pull_request':
        print(f'Event {event!r} is not pull_request. Running full checks.')
        return False

    try:
        if len(git('rev-list', '--parents', '-n', '1', 'HEAD').split()) != 3:
            print('HEAD does not have exactly two parents. Running full checks.')
            return False

        changed = git('diff', '--name-only', '--no-renames', '-z', 'HEAD^1', 'HEAD')
        paths = changed.decode('utf-8').removesuffix('\0').split('\0') if changed else []
    except (OSError, subprocess.CalledProcessError, UnicodeError) as error:
        print(f'Could not list changed files ({error!r}). Running full checks.')
        return False

    if not paths:
        print('No changed files. Running full checks.')
        return False

    print('Changed files:')
    for path in paths:
        print(f'  {ascii(path)}')
    return is_docs_only(paths)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--event', required=True)
    parser.add_argument('--github-output', type=Path)
    args = parser.parse_args()

    result = 'docs_only=true' if classify(args.event) else 'docs_only=false'
    print(result, flush=True)
    if args.github_output is not None:
        try:
            with args.github_output.open('a', encoding='utf-8', newline='\n') as output:
                output.write(result + '\n')
        except OSError as error:
            print(f'Could not write GitHub output ({error!r}). Running full checks.', file=sys.stderr)


if __name__ == '__main__':
    main()
