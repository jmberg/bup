import base64
import os

from bup.repo import encrypted2 as crypto


SHARED = '# writers and readers: give to writers'
READER_ONLY = '# reader only: never give to writers'


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')


def _pair(first, second):
    return _b64(first) + ':' + _b64(second)


def main(argv):
    assert len(argv) == 1, "no arguments supported"

    readkey, writekey = crypto.kem_generate()
    sign_ed, verify_ed = crypto.ed25519_generate()
    sign_mldsa, verify_mldsa = crypto.mldsa_generate()
    repokey = crypto.random_key()
    refname = os.urandom(8).hex()
    refkey = crypto.random_key()

    shared = [
        ('type', 'Encrypted2'),
        ('writekey', _b64(writekey)),
        ('repokey', _b64(repokey)),
        ('refkey', refname + ':' + _b64(refkey)),
        ('config-verify', _pair(verify_ed, verify_mldsa)),
    ]
    reader = [
        ('readkey', _b64(readkey)),
        ('config-sign', _pair(sign_ed, sign_mldsa)),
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
