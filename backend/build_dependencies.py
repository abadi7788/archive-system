"""Install only pinned, hash-verified wheels; never weaken verification on retry.

The network phase is isolated from installation. A failed download is discarded,
so a transient truncated/proxy-corrupted response cannot poison the next attempt.
Persistent integrity failures stop the image build and preserve running services.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

INDEX = 'https://pypi.org/simple'


def install_dependencies(lock: Path, *, attempts: int = 3, runner=None, pause=None) -> int:
    runner = runner or subprocess.run
    pause = pause or time.sleep
    if attempts < 1 or not lock.is_file():
        raise ValueError('A lock file and at least one attempt are required')
    lock = lock.resolve()
    # Avoid hidden mirror/find-links/target/disable-check settings. Normal system
    # CA/proxy settings remain usable; TLS and package hash checks stay enabled.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('PIP_')}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK='1')
    pip = [sys.executable, '-m', 'pip']
    verified = ['--no-cache-dir', '--require-hashes', '--only-binary=:all:']
    for attempt in range(1, attempts + 1):
        # A fresh directory on every attempt; nothing from a rejected download is installed.
        with tempfile.TemporaryDirectory(prefix='archive-wheels-') as directory:
            print(f'Verified dependency download attempt {attempt}/{attempts}', flush=True)
            command = pip + ['download', *verified, '--index-url', INDEX,
                             '--retries', '2', '--timeout', '60', '--dest', directory, '-r', str(lock)]
            try:
                code = runner(command, env=env, check=False, timeout=420).returncode
            except subprocess.TimeoutExpired:
                code = 124
            if code:
                if attempt == attempts:
                    print('Dependency verification/download failed. Build stopped; no unverified installation was attempted.', file=sys.stderr, flush=True)
                    return code
                print('Discarding failed download and retrying with the SAME pinned hashes and TLS checks.', flush=True)
            else:
                command = pip + ['install', *verified, '--no-index', '--find-links', directory, '-r', str(lock)]
                result = runner(command, env=env, check=False, timeout=420)
                if result.returncode:
                    return result.returncode
                return runner(pip + ['check'], env=env, check=False, timeout=60).returncode
        pause(min(2 ** attempt, 8))
    return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('lock', type=Path)
    args = parser.parse_args()
    raise SystemExit(install_dependencies(args.lock))
