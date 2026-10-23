import base64
import sys
import os

from bup.helpers import EXIT_FAILURE, EXIT_SUCCESS
try:
    from bup.repo import encrypted
except ImportError:
    encrypted = None


SHARED = '# writers and readers'
READER_ONLY = '# reader only (not for writers)'


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')


def _pair(first, second):
    return _b64(first) + ':' + _b64(second)


def main(argv):
    assert len(argv) == 1, "no arguments supported"

    if encrypted is None:
        print("ERROR: Couldn't import required crypto packages!",
              file=sys.stderr)
        return EXIT_FAILURE

    readkey, writekey = encrypted.kem_generate()
    sign_p384, verify_p384 = encrypted.p384_generate()
    sign_mldsa, verify_mldsa = encrypted.mldsa_generate()
    repokey = encrypted.random_key()
    refname = 'ref-' + os.urandom(4).hex()
    refkey = encrypted.random_key()

    shared = [
        ('type', 'Encrypted'),
        ('writekey', _b64(writekey)),
        ('repokey', _b64(repokey)),
        ('refkey', refname + ':' + _b64(refkey)),
        ('config-verify', _pair(verify_p384, verify_mldsa)),
    ]
    reader = [
        ('readkey', _b64(readkey)),
        ('config-sign', _pair(sign_p384, sign_mldsa)),
    ]

    print('[bup]')
    for name, value in shared:
        print(f'  {SHARED}')
        print(f'  {name} = {value}')
    for name, value in reader:
        print(f'  {READER_ONLY}')
        print(f'  {name} = {value}')
    print(f'  {READER_ONLY}')
    print(f'  # refkey = PREFIX:{refname}:{_b64(refkey)}')
    # local S3 cache key only; not part of the repo config
    print('[bup "repo"]')
    print(f'  {SHARED}')
    print(f'  id = {os.urandom(16).hex()}')
    return EXIT_SUCCESS
