"""
FIXME
"""

import base64
import binascii
import fnmatch
import heapq
import os
import re
import tempfile
import zlib
from binascii import hexlify, unhexlify
from dataclasses import dataclass
from io import BytesIO
from itertools import count, islice
from struct import pack, unpack

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hpke, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, mldsa, mlkem
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bup import git, vfs
from bup.config import ConfigError
from bup.helpers import format_filesize, mkdirp
from bup.io import ProgressBar
from bup.path import index_cache
from bup.repo import ConfigRepo
from bup.repo.base import _make_base
from bup.storage import FileNotFound, Kind, get_storage
from bup.vint import encode_tree, read_tree

try:
    import zstandard as zstd
except ImportError:
    zstd = None


MAGIC = b'BUPe'
VERSION = 2

ALG_AES_GCM = 3
ALG_HPKE = 4

HEADER_FORMAT = 1
DATA_AEAD_AES_GCM = 1
KEY_SIZE = 32
HEADER_PLAIN_LEN = 4 + KEY_SIZE

FILE_PACK = 1
FILE_IDX = 2
FILE_CONFIG = 3
FILE_REFS = 4

COMPRESS_NONE = 0
COMPRESS_ZLIB = 1
COMPRESS_ZSTD = 2

PACK_TYPES = (1, 2, 3, 4)  # commit, tree, blob, tag

OUTER_LEN = 8
OBJECT_HEADER_LEN = 4 + 16
TAG_LEN = 16

SALT_LEN = 32
OPEN_PACK_LIMIT = 200
CONFIG_NAME = b'config'

MLKEM1024_PUBLIC_LEN = 1568
MLKEM1024_SEED_LEN = 64
P384_SCALAR_LEN = 48
P384_PUBLIC_LEN = 97  # uncompressed point
WRITEKEY_LEN = MLKEM1024_PUBLIC_LEN + P384_PUBLIC_LEN
READKEY_LEN = MLKEM1024_SEED_LEN + P384_SCALAR_LEN
ED25519_LEN = 32
MLDSA87_PUBLIC_LEN = 2592
MLDSA87_SEED_LEN = 32
CONTEXT = b'bup repo config'

# biggest object this can store
MAX_OBJECT_SIZE = 1 << 30
# must be bigger than object size
_EOF_TAG_VALUE = 0xfedcba98
assert _EOF_TAG_VALUE > MAX_OBJECT_SIZE
EOF_TAG = pack('<I', _EOF_TAG_VALUE)


_P384 = ec.SECP384R1()
_HPKE_SUITE = hpke.Suite(hpke.KEM.MLKEM1024_P384,
                         hpke.KDF.HKDF_SHA256,
                         hpke.AEAD.AES_256_GCM)


def random_key():
    return os.urandom(KEY_SIZE)


def offset_nonce(offset):
    return pack('<Q', offset) + b'\0' * 4


def aead_seal(key, nonce, aad, plaintext):
    return AESGCM(key).encrypt(nonce, plaintext, aad)


def aead_open(key, nonce, aad, ciphertext):
    return AESGCM(key).decrypt(nonce, ciphertext, aad)


def _kem_components(readkey):
    """Return the (ML-KEM-1024, P-384) private keys for readkey."""
    mlkem_priv = mlkem.MLKEM1024PrivateKey.from_seed_bytes(
        readkey[:MLKEM1024_SEED_LEN])
    ec_priv = ec.derive_private_key(
        int.from_bytes(readkey[MLKEM1024_SEED_LEN:], 'big'), _P384)
    return mlkem_priv, ec_priv


def kem_generate():
    """Return (readkey, writekey) for the hybrid KEM."""
    mlkem_priv = mlkem.MLKEM1024PrivateKey.generate()
    ec_priv = ec.generate_private_key(_P384)
    readkey = (mlkem_priv.private_bytes_raw() +
               ec_priv.private_numbers().private_value.to_bytes(P384_SCALAR_LEN, 'big'))
    return readkey, kem_public_from_private(readkey)


def kem_public_from_private(readkey):
    mlkem_priv, ec_priv = _kem_components(readkey)
    return (mlkem_priv.public_key().public_bytes_raw() +
            ec_priv.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint))


def hpke_seal(public_raw, plaintext, info):
    mlkem_pub = mlkem.MLKEM1024PublicKey.from_public_bytes(
        public_raw[:MLKEM1024_PUBLIC_LEN])
    ec_pub = ec.EllipticCurvePublicKey.from_encoded_point(
        _P384, public_raw[MLKEM1024_PUBLIC_LEN:])
    return _HPKE_SUITE.encrypt(plaintext,
                               hpke.MLKEM1024P384PublicKey(mlkem_pub, ec_pub),
                               info=info)


def hpke_open(private_raw, ciphertext, info):
    priv = hpke.MLKEM1024P384PrivateKey(*_kem_components(private_raw))
    return _HPKE_SUITE.decrypt(ciphertext, priv, info=info)


def ed25519_generate():
    priv = ed25519.Ed25519PrivateKey.generate()
    return (priv.private_bytes_raw(),
            priv.public_key().public_bytes_raw())


def ed25519_public_from_private(private_raw):
    priv = ed25519.Ed25519PrivateKey.from_private_bytes(private_raw)
    return priv.public_key().public_bytes_raw()


def ed25519_sign(private_raw, message):
    return ed25519.Ed25519PrivateKey.from_private_bytes(private_raw).sign(message)


def ed25519_verify(public_raw, signature, message):
    try:
        ed25519.Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, message)
    except InvalidSignature:
        return False
    return True


def mldsa_generate():
    priv = mldsa.MLDSA87PrivateKey.generate()
    return (priv.private_bytes_raw(),
            priv.public_key().public_bytes_raw())


def mldsa_public_from_seed(private_raw):
    priv = mldsa.MLDSA87PrivateKey.from_seed_bytes(private_raw)
    return priv.public_key().public_bytes_raw()


def mldsa_sign(private_raw, message):
    return mldsa.MLDSA87PrivateKey.from_seed_bytes(private_raw).sign(message)


def mldsa_verify(public_raw, signature, message):
    try:
        mldsa.MLDSA87PublicKey.from_public_bytes(public_raw).verify(signature, message)
    except InvalidSignature:
        return False
    return True


def encode_config(config, sign_keys):
    ed_seed, mldsa_seed = sign_keys
    message = CONTEXT + config
    sig = [ed25519_sign(ed_seed, message),
           mldsa_sign(mldsa_seed, message)]
    return encode_tree({'config': config, 'sig': sig})


def decode_config(body, verify_keys):
    try:
        tree = read_tree(BytesIO(body))
    except (EOFError, ValueError) as err:
        raise ConfigError('malformed repo config') from err
    if not isinstance(tree, dict) or set(tree) != {'config', 'sig'}:
        raise ConfigError('malformed repo config')
    config, sig = tree['config'], tree['sig']
    if not isinstance(config, bytes) or not isinstance(sig, list) \
       or len(sig) != 2 or not all(isinstance(s, bytes) for s in sig):
        raise ConfigError('malformed repo config')
    message = CONTEXT + config
    ed_pub, mldsa_pub = verify_keys
    if not (ed25519_verify(ed_pub, sig[0], message)
            and mldsa_verify(mldsa_pub, sig[1], message)):
        raise ConfigError('repo config signature does not verify')
    return config


def ref_kind(name):
    for kind in (b'refs/heads/', b'refs/tags/'):
        if name.startswith(kind) and len(name) > len(kind):
            return kind
    return None


def shown_name(prefix, stored):
    if not prefix:
        return stored
    kind = ref_kind(stored)
    return kind + prefix + b'/' + stored[len(kind):]


def stored_name(prefix, shown):
    kind = ref_kind(shown)
    if kind is None:
        return None
    if not prefix:
        return shown
    lead = kind + prefix + b'/'
    if not shown.startswith(lead) or len(shown) == len(lead):
        return None
    return kind + shown[len(lead):]


def route_ref_write(entries, shown):
    """Multiple ref keys may be available, find where to put 'shown'"""
    ordered = [e for e in entries if e.prefix] + [e for e in entries if not e.prefix]
    for entry in ordered:
        stored = stored_name(entry.prefix, shown)
        if stored is not None:
            return entry, stored
    return None


def shown_refs(prefix, refs):
    return {shown_name(prefix, stored): sha
            for stored, sha in refs.items() if ref_kind(stored)}


@dataclass(frozen=True)
class RefsEntry:
    prefix: bytes
    refname: bytes
    refkey: bytes


@dataclass(frozen=True)
class AccessConfig:
    writekey: bytes
    repokey: bytes
    config_verify: tuple  # (Ed25519 public, ML-DSA-87 public)
    write_ref: RefsEntry  # None for a read-only config
    readkey: bytes  # None for a writer config
    config_sign: tuple  # (Ed25519 seed, ML-DSA-87 seed); None for a writer
    read_refs: tuple  # RefsEntry values with prefixes, reader only


def _name(option):
    return option.decode('ascii')


def _b64(option, value, length):
    try:
        raw = base64.b64decode(value, validate=True)
    except binascii.Error as err:
        raise ConfigError(f'{_name(option)}: invalid base64') from err
    if len(raw) != length:
        raise ConfigError(f'{_name(option)}: expected {length} bytes, got {len(raw)}')
    return raw


def _single(values, option):
    if len(values) > 1:
        raise ConfigError(f'{_name(option)}: only one value is allowed')
    return values[0] if values else None


def _pair(option, value, lengths):
    fields = value.split(b':')
    if len(fields) != 2:
        raise ConfigError(f'{_name(option)}: expected two base64 keys separated by ":"')
    return tuple(_b64(option, field, length) for field, length in zip(fields, lengths))


def _check_refname(refname):
    if not refname or refname in (b'.', b'..') or b'/' in refname:
        raise ConfigError(f'invalid refs filename {refname!r}')


def _check_prefix(prefix):
    if prefix == b'':
        return
    for part in prefix.split(b'/'):
        if part in (b'', b'.', b'..'):
            raise ConfigError(f'invalid refs prefix {prefix!r}')


def _is_path_prefix(outer, inner):
    """True if outer is inner or a leading path of it; b'' covers all."""
    return outer == b'' or inner == outer or inner.startswith(outer + b'/')


def _refs(values):
    """Return (write_ref, read_refs) from bup.refkey values."""
    write_ref = None
    read_refs = []
    option = b'bup.refkey'
    for value in values:
        fields = value.split(b':')
        if len(fields) == 2:
            if write_ref is not None:
                raise ConfigError('only one bup.refkey = refname:refkey is allowed')
            refname, key = fields
            _check_refname(refname)
            write_ref = RefsEntry(b'', refname, _b64(option, key, KEY_SIZE))
        elif len(fields) == 3:
            prefix, refname, key = fields
            _check_prefix(prefix)
            _check_refname(refname)
            read_refs.append(RefsEntry(prefix, refname,
                                       _b64(option, key, KEY_SIZE)))
        else:
            raise ConfigError('bup.refkey needs refname:refkey or prefix:refname:refkey')

    read_names = [entry.refname for entry in read_refs]
    if len(set(read_names)) != len(read_names):
        raise ConfigError('refs filenames must be unique')
    if write_ref is not None:
        for entry in read_refs:
            if entry.refname == write_ref.refname and entry.refkey != write_ref.refkey:
                raise ConfigError(f'refs file {entry.refname!r} has two keys')
    prefixes = [entry.prefix for entry in read_refs]
    for i, first in enumerate(prefixes):
        for second in prefixes[i + 1:]:
            if _is_path_prefix(first, second) or _is_path_prefix(second, first):
                raise ConfigError(f'refs prefixes {first!r} and {second!r} overlap')
    return write_ref, tuple(read_refs)


def parse_access_config(get_all):
    writekey = _single(get_all(b'bup.writekey'), b'bup.writekey')
    repokey = _single(get_all(b'bup.repokey'), b'bup.repokey')
    verify = _single(get_all(b'bup.config-verify'), b'bup.config-verify')
    readkey = _single(get_all(b'bup.readkey'), b'bup.readkey')
    sign = _single(get_all(b'bup.config-sign'), b'bup.config-sign')
    if writekey is None or repokey is None or verify is None:
        raise ConfigError('access config needs bup.writekey, bup.repokey '
                          'and bup.config-verify')

    write_ref, read_refs = _refs(get_all(b'bup.refkey'))

    writekey = _b64(b'bup.writekey', writekey, WRITEKEY_LEN)
    repokey = _b64(b'bup.repokey', repokey, KEY_SIZE)
    config_verify = _pair(b'bup.config-verify', verify,
                          (ED25519_LEN, MLDSA87_PUBLIC_LEN))

    if readkey is None:
        if sign is not None or read_refs:
            raise ConfigError('bup.config-sign and read refs need bup.readkey')
        return AccessConfig(writekey, repokey, config_verify, write_ref,
                            None, None, ())

    if sign is None:
        raise ConfigError('a reader config needs bup.config-sign')
    readkey = _b64(b'bup.readkey', readkey, READKEY_LEN)
    config_sign = _pair(b'bup.config-sign', sign,
                        (KEY_SIZE, MLDSA87_SEED_LEN))

    if kem_public_from_private(readkey) != writekey:
        raise ConfigError('bup.writekey does not match bup.readkey')
    if ed25519_public_from_private(config_sign[0]) != config_verify[0] \
       or mldsa_public_from_seed(config_sign[1]) != config_verify[1]:
        raise ConfigError('bup.config-verify does not match bup.config-sign')
    return AccessConfig(writekey, repokey, config_verify, write_ref,
                        readkey, config_sign, read_refs)


def load_access_config(path):
    return parse_access_config(lambda option: git.git_config_get_all(path, option))


class DecryptError(Exception):
    """Authentication failure"""


def _check_compression(compression):
    if compression not in (COMPRESS_NONE, COMPRESS_ZLIB, COMPRESS_ZSTD):
        raise ValueError('unknown compression %d' % compression)
    if compression == COMPRESS_ZSTD and zstd is None:
        raise ValueError('zstd compression requires the zstandard module')


def _compress(data, compression):
    if compression == COMPRESS_NONE:
        return data
    if compression == COMPRESS_ZLIB:
        return zlib.compress(data)
    return zstd.ZstdCompressor().compress(data)


def _decompress(data, compression):
    if compression == COMPRESS_NONE:
        return data
    if compression == COMPRESS_ZLIB:
        return zlib.decompress(data)
    return zstd.ZstdDecompressor().decompress(data)


def _header_aad(salt, filename):
    return pack('<I', len(salt)) + salt + pack('<I', len(filename)) + filename


def _wrap_header(plain, aad, wrap_key, public_key):
    if wrap_key is not None:
        nonce = os.urandom(12)
        return ALG_AES_GCM, nonce + aead_seal(wrap_key, nonce, aad, plain)
    return ALG_HPKE, hpke_seal(public_key, plain, aad)


def _unwrap_header(alg, wrapped, aad, wrap_key, private_key):
    try:
        if alg == ALG_AES_GCM:
            if wrap_key is None:
                raise ValueError('file header needs the repo key')
            return aead_open(wrap_key, wrapped[:12], aad, wrapped[12:])
        if alg == ALG_HPKE:
            if private_key is None:
                raise ValueError('file header needs the readkey')
            return hpke_open(private_key, wrapped, aad)
    except InvalidTag as err:
        raise DecryptError('file header authentication failed') from err
    raise ValueError('unknown wrap algorithm %d' % alg)


def _read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError('truncated encrypted file')
    return data


class ContainerWriter:
    def __init__(self, stream, file_type, *, salt, filename,
                 compression=COMPRESS_ZLIB, wrap_key=None, public_key=None):
        if (wrap_key is None) == (public_key is None):
            raise ValueError('need wrap_key or public_key but not both')
        _check_compression(compression)
        self._stream = stream
        self._compression = compression
        self._key = random_key()
        self._completed = None

        plain = bytes([HEADER_FORMAT, DATA_AEAD_AES_GCM, file_type, compression]) + self._key
        alg, wrapped = _wrap_header(plain, _header_aad(salt, filename),
                                    wrap_key, public_key)
        stream.write(MAGIC + bytes([alg, VERSION]) + pack('<H', len(wrapped)) + wrapped)
        self._offset = OUTER_LEN + len(wrapped)
        self._header_len = self._offset

    @property
    def offset(self):
        return self._offset

    def write_object(self, pack_type, content):
        """Append a record and return its file offset."""
        if self._completed:
            raise ValueError(f'cannot add objects after {self._completed}')
        if pack_type not in PACK_TYPES:
            raise ValueError('invalid pack type %d' % pack_type)
        plain = _compress(bytes([pack_type]) + content, self._compression)
        if len(plain) > MAX_OBJECT_SIZE:
            raise ValueError('object too large for one record')
        offset = self._offset
        size_ct = aead_seal(self._key, offset_nonce(self._offset), b'',
                            pack('<I', len(plain)))
        self._stream.write(size_ct)
        self._offset += len(size_ct)
        body_ct = aead_seal(self._key, offset_nonce(self._offset),
                            b'', plain)
        self._stream.write(body_ct)
        self._offset += len(body_ct)
        return offset

    def write_footer(self):
        offset = self._offset
        footer_ct = aead_seal(self._key, offset_nonce(offset), b'', EOF_TAG)
        self._stream.write(footer_ct)
        self._completed = 'footer'

    def write_body(self, content):
        if self._completed or self._offset != self._header_len:
            raise ValueError('body must be the only content of the file')
        plain = _compress(content, self._compression)
        body_ct = aead_seal(self._key, offset_nonce(self._offset), b'', plain)
        self._stream.write(body_ct)
        self._offset += len(body_ct)
        self._completed = 'body'


class ContainerReader:
    def __init__(self, stream, file_type, *, salt, filename,
                 wrap_key=None, private_key=None):
        self._stream = stream
        self._key, self._compression, self._header_end = \
            self._read_header(file_type, salt, filename, wrap_key, private_key)
        if file_type == FILE_PACK:
            self._validate_footer()

    def _read_header(self, file_type, salt, filename, wrap_key, private_key):
        self._stream.seek(0)
        prefix = _read_exact(self._stream, OUTER_LEN)
        if prefix[:4] != MAGIC:
            raise ValueError('not an encrypted file')
        alg, version = prefix[4], prefix[5]
        if version != VERSION:
            raise ValueError('unsupported encrypted file version %d' % version)
        wrapped = _read_exact(self._stream, unpack('<H', prefix[6:8])[0])
        header_end = OUTER_LEN + len(wrapped)

        plain = _unwrap_header(alg, wrapped, _header_aad(salt, filename),
                               wrap_key, private_key)
        if len(plain) != HEADER_PLAIN_LEN \
           or plain[0] != HEADER_FORMAT or plain[1] != DATA_AEAD_AES_GCM:
            raise ValueError('unsupported encrypted file header')
        if plain[2] != file_type:
            raise ValueError('encrypted file has type %d, expected %d'
                             % (plain[2], file_type))
        compression = plain[3]
        _check_compression(compression)
        return plain[4:], compression, header_end

    def _validate_footer(self):
        self._stream.seek(-OBJECT_HEADER_LEN, os.SEEK_END)
        offset = self._stream.tell()
        size_ct = _read_exact(self._stream, OBJECT_HEADER_LEN)
        try:
            eof_tag = aead_open(self._key, offset_nonce(offset), b'', size_ct)
            if eof_tag != EOF_TAG:
                raise ValueError('encrypted file footer is malformed')
        except InvalidTag as err:
            raise DecryptError('file footer authentication failed') from err

    def read_body(self):
        self._stream.seek(self._header_end)
        body_ct = self._stream.read()
        try:
            plain = aead_open(self._key, offset_nonce(self._header_end), b'',
                              body_ct)
        except InvalidTag as err:
            raise DecryptError('body authentication failed') from err
        return _decompress(plain, self._compression)

    def read_object(self, offset):
        pack_type, content, _ = self._read_record(offset)
        return pack_type, content

    def objects(self):
        self._stream.seek(0, os.SEEK_END)
        end = self._stream.tell() - OBJECT_HEADER_LEN
        offset = self._header_end
        while offset < end:
            pack_type, content, next_offset = self._read_record(offset)
            yield offset, pack_type, content
            offset = next_offset

    def _read_record(self, offset):
        self._stream.seek(offset)
        size_ct = _read_exact(self._stream, OBJECT_HEADER_LEN)
        try:
            size_plain = aead_open(self._key, offset_nonce(offset), b'', size_ct)
        except InvalidTag as err:
            raise DecryptError('object header authentication failed') from err
        size = unpack('<I', size_plain)[0]
        if size > MAX_OBJECT_SIZE:
            raise DecryptError('object size %d exceeds limit' % size)
        body_ct = _read_exact(self._stream, size + TAG_LEN)
        try:
            plain = aead_open(self._key, offset_nonce(offset + OBJECT_HEADER_LEN),
                              b'', body_ct)
        except InvalidTag as err:
            raise DecryptError('object body authentication failed') from err
        data = _decompress(plain, self._compression)
        if not data or data[0] not in PACK_TYPES:
            raise ValueError('invalid object at offset %d' % offset)
        next_offset = offset + OBJECT_HEADER_LEN + size + TAG_LEN
        return data[0], data[1:], next_offset


class _PackWriter:
    """Writes one pack file and its index entries."""

    def __init__(self, fakesha, storage_writer, container, idxwriter):
        self.fakesha = fakesha
        self.storage_writer = storage_writer
        self.container = container
        self.idxwriter = idxwriter

    @property
    def size(self):
        return self.container.offset

    def write(self, objtype, sha, content):
        offs = self.container.write_object(objtype, content)
        # object type in CRC field
        self.idxwriter.add(sha, objtype, offs)

    def finish(self):
        self.container.write_footer()
        self.storage_writer.close()

    def abort(self):
        self.storage_writer.abort()


def _git_config_value(text, option, opttype=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(os.fsencode(tmp), b'repo.conf')
        with open(path, 'wb') as f:
            f.write(text)
        return git.git_config_get(path, option, opttype=opttype)


def _write_file(storage, name, kind, file_type, salt, body, **keys):
    writer = storage.get_writer(name, kind)
    try:
        cw = ContainerWriter(writer, file_type, salt=salt, filename=name, **keys)
        cw.write_body(body)
    except BaseException:
        writer.abort()
        raise
    writer.close()


class Encrypted2Repo(ConfigRepo):
    def __init__(self, cfg_file, create=None):
        super().__init__(cfg_file)
        self.storage = None
        self.data_writer = None
        self.meta_writer = None
        self.idxlist = None
        self.cachedir = None
        self.cfgfile = None
        self.salt = None
        self.compression = COMPRESS_ZLIB
        self._pack_readers = {}
        self.closed = True

        self.access = load_access_config(cfg_file)
        for entry in self._entries():
            if entry.refname == CONFIG_NAME or \
               entry.refname.startswith((b'pack-', b'_tmp_')):
                raise ConfigError(f'refname {entry.refname!r} clashes with storage names')

        self.storage = get_storage(self, create=create is not None)
        try:
            if create is not None:
                self._create(create)
            else:
                self._open()
            self._setup_settings()
        except BaseException:
            self.storage.close()
            self.storage = None
            raise
        self.closed = False

    def _create(self, create):
        if self.access.config_sign is None:
            raise ConfigError('creating an encrypted2 repository needs bup.config-sign')
        format = create.get('objectformat', 'sha1')
        if format not in ('sha1', 'sha256'):
            raise ConfigError(f'invalid repository format {format}')
        try:
            self.storage.get_reader(CONFIG_NAME, Kind.CONFIG).close()
        except FileNotFound:
            pass
        else:
            raise ConfigError('encrypted2 repository config already exists')

        salt = os.urandom(SALT_LEN)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(os.fsencode(tmp), b'repo.conf')
            git.git_config_write(path, b'bup._encrypted.salt', hexlify(salt))
            git.git_config_write(path, b'bup._encrypted.minversion', b'%d' % VERSION)
            git.git_config_write(path, b'bup._encrypted.generation', b'1')
            if format != 'sha1':
                git.git_config_write(path, b'extensions.objectformat',
                                     format.encode('ascii'))
            with open(path, 'rb') as f:
                text = f.read()
        self._adopt_config(text)
        self._write_config(text)

    def _open(self):
        try:
            reader = self.storage.get_reader(CONFIG_NAME, Kind.CONFIG)
        except FileNotFound as err:
            raise ConfigError('encrypted2 repository has no config') from err
        try:
            text = self._read_config(reader)
        finally:
            reader.close()
        self._adopt_config(text)

    def _read_config(self, reader):
        try:
            body = ContainerReader(reader, FILE_CONFIG, salt=b'',
                                   filename=CONFIG_NAME,
                                   wrap_key=self.access.repokey).read_body()
        except (DecryptError, ValueError) as err:
            raise ConfigError('repo config cannot be read with this key') from err
        return decode_config(body, self.access.config_verify)

    def _write_config(self, text, overwrite=None):
        body = encode_config(text, self.access.config_sign)
        writer = self.storage.get_writer(CONFIG_NAME, Kind.CONFIG,
                                         overwrite=overwrite)
        try:
            ContainerWriter(writer, FILE_CONFIG, salt=b'', filename=CONFIG_NAME,
                            wrap_key=self.access.repokey).write_body(body)
        except BaseException:
            writer.abort()
            raise
        writer.close()

    def _adopt_config(self, text):
        salt = _git_config_value(text, b'bup._encrypted.salt')
        if salt is None:
            raise ConfigError('repo config has no bup._encrypted.salt')
        try:
            self.salt = unhexlify(salt)
        except ValueError as err:
            raise ConfigError('repo config salt is not hex') from err
        if len(self.salt) != SALT_LEN:
            raise ConfigError('repo config salt has the wrong length')
        minversion = _git_config_value(text, b'bup._encrypted.minversion', opttype='int')
        if minversion is None or minversion > VERSION:
            raise ConfigError('repo config needs a newer bup (minversion)')
        generation = _git_config_value(text, b'bup._encrypted.generation', opttype='int')
        if generation is None:
            raise ConfigError('repo config has no bup._encrypted.generation')
        oformat = _git_config_value(text, b'extensions.objectformat')
        if oformat not in (b'sha1', b'sha256', None):
            raise ConfigError('unsupported objectformat')
        self.hashsize = 32 if oformat == b'sha256' else 20
        self.cachedir = os.path.join(index_cache(), b'encrypted2--' + hexlify(self.salt))
        mkdirp(self.cachedir)
        self._check_generation(CONFIG_NAME, generation)
        self.cfgfile = os.path.join(self.cachedir, b'repo.conf')
        with open(self.cfgfile, 'wb') as f:
            f.write(text)

    def _check_generation(self, key, generation):
        path = os.path.join(self.cachedir, b'gen-' + key)
        cached = None
        if os.path.exists(path):
            with open(path, 'rb') as f:
                cached = int(f.read())
        if cached is not None and generation < cached:
            raise ConfigError(f'{key!r} is older than one already seen; '
                              'refusing a rollback')
        if cached != generation:
            with open(path, 'wb') as f:
                f.write(b'%d' % generation)

    def _setup_settings(self):
        algo = self.config_get(b'bup.compressalgo')
        if algo in (None, b'zlib'):
            self.compression = COMPRESS_ZLIB
        elif algo == b'zstd':
            self.compression = COMPRESS_ZSTD
        else:
            raise ConfigError(f'unsupported bup.compressalgo {algo!r} for encrypted2')
        base = _make_base(self.config_get, None, None, None)
        self.max_pack_size = base.max_pack_size or 1000 * 1000 * 1000
        self.separatemeta = self.config_get(b'bup.separatemeta', opttype='bool')
        self.data_written_objs = set()
        if self.separatemeta:
            self.meta_written_objs = set()
        else:
            self.meta_written_objs = self.data_written_objs

    def _entries(self):
        """Return every ref this access config can read or write."""
        entries = list(self.access.read_refs)
        write_ref = self.access.write_ref
        if write_ref is not None \
           and all(e.refname != write_ref.refname for e in entries):
            entries.append(write_ref)
        return entries

    def _synchronize_idxes(self):
        if self.idxlist is not None:
            return
        changes = False
        local_idxes = set(fnmatch.filter(os.listdir(self.cachedir), b'*.idx'))
        to_fetch = []
        encidx_re = re.compile(br'^pack-[0-9a-f]{%d}\.encidx$' % (2 * self.hashsize))
        for remote_idx, size in self.storage.list(Kind.IDX, b'*.encidx'):
            if not encidx_re.fullmatch(remote_idx):
                raise Exception(f'bad remote IDX "{remote_idx!r}" returned')
            local_idx = remote_idx.replace(b'.encidx', b'.idx')
            if local_idx in local_idxes:
                local_idxes.remove(local_idx)
            else:
                to_fetch.append((remote_idx, local_idx, size))

        if to_fetch:
            total = sum(size for _, _, size in to_fetch)
            done = 0
            with ProgressBar(total) as pb:
                for remote_idx, local_idx, size in to_fetch:
                    body = self._read_file(remote_idx, Kind.IDX, FILE_IDX,
                                           wrap_key=self.access.repokey)
                    with open(os.path.join(self.cachedir, local_idx), 'wb') as f:
                        f.write(body)
                    changes = True
                    done += size
                    pb.update(done, 'Downloading indexes: %s/%s' % (
                                        format_filesize(done),
                                        format_filesize(total)))
        for local_idx in local_idxes:
            changes = True
            os.unlink(os.path.join(self.cachedir, local_idx))

        if changes:
            git.auto_midx(self.cachedir, self.hashsize, offsets=True)

        self.idxlist = git.PackIdxList(self.cachedir, self.hashsize)

    def _read_file(self, name, kind, file_type, *, wrap_key=None):
        reader = self.storage.get_reader(name, kind)
        try:
            return ContainerReader(reader, file_type, salt=self.salt,
                                   filename=name, wrap_key=wrap_key).read_body()
        finally:
            reader.close()

    def _create_new_pack(self, kind):
        fakesha = os.urandom(self.hashsize)
        name = b'pack-%s.encpack' % hexlify(fakesha)
        storage_writer = self.storage.get_writer(name, kind)
        try:
            container = ContainerWriter(storage_writer, FILE_PACK, salt=self.salt,
                                        filename=name, compression=self.compression,
                                        public_key=self.access.writekey)
        except BaseException:
            storage_writer.abort()
            raise
        return fakesha, _PackWriter(fakesha, storage_writer, container,
                                    git.PackIdxV2Writer(self.hashsize))

    def _ensure_data_writer(self):
        self._synchronize_idxes()

        if self.data_writer is not None and self.data_writer.size > self.max_pack_size:
            self._finish(self.data_writer)
            if self.meta_writer == self.data_writer:
                self.meta_writer = None
            self.data_writer = None
        if self.data_writer is None:
            _, self.data_writer = self._create_new_pack(Kind.DATA)

    def _ensure_meta_writer(self):
        self._synchronize_idxes()

        if self.meta_writer is not None and self.meta_writer.size > self.max_pack_size:
            self._finish(self.meta_writer, meta=(self.meta_writer != self.data_writer))
            if self.data_writer == self.meta_writer:
                self.data_writer = None
            self.meta_writer = None
        if self.meta_writer is None:
            if self.separatemeta:
                _, self.meta_writer = self._create_new_pack(Kind.METADATA)
            else:
                self._ensure_data_writer()
                self.meta_writer = self.data_writer

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.finish_writing()
        self._close_pack_readers()
        if self.storage is not None:
            self.storage.close()
            self.storage = None
        if self.idxlist is not None:
            self.idxlist.close()
            self.idxlist = None

    def __enter__(self):
        return self

    def __exit__(self, type, value, traceback):
        self.close()

    def _decode_refs(self, body):
        try:
            tree = read_tree(BytesIO(body))
        except (EOFError, ValueError) as err:
            raise ConfigError('malformed refs file') from err
        if not isinstance(tree, dict) or set(tree) != {'gen', 'refs'}:
            raise ConfigError('malformed refs file')
        gen, refs = tree['gen'], tree['refs']
        if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0 \
           or not isinstance(refs, dict):
            raise ConfigError('malformed refs file')
        decoded = {}
        for key, sha in refs.items():
            try:
                stored = binascii.unhexlify(key)
            except (binascii.Error, TypeError) as err:
                raise ConfigError('malformed refs file') from err
            if not isinstance(sha, bytes) or len(sha) != self.hashsize:
                raise ConfigError('malformed refs file')
            decoded[stored] = sha
        return gen, decoded

    def _read_refs(self, entry):
        """Return (reader, generation, refs) for the entry, the reader
        must be closed by the caller."""
        try:
            reader = self.storage.get_reader(entry.refname, Kind.REFS)
        except FileNotFound:
            return None, 0, {}
        try:
            body = ContainerReader(reader, FILE_REFS, salt=self.salt,
                                   filename=entry.refname,
                                   wrap_key=entry.refkey).read_body()
            generation, refs = self._decode_refs(body)
            self._check_generation(b'refs-' + entry.refname, generation)
        except BaseException:
            reader.close()
            raise
        return reader, generation, refs

    def _encode_refs(self, gen, refs):
        for stored, sha in refs.items():
            if not ref_kind(stored) or len(sha) != self.hashsize:
                raise ValueError('invalid ref %r' % stored)
        return encode_tree({'gen': gen,
                            'refs': {stored.hex(): sha for stored, sha in refs.items()}})

    def _change_ref(self, refname, newval, oldval):
        self.finish_writing()
        routed = route_ref_write(self._entries(), refname)
        if routed is None:
            raise ConfigError(f'ref {refname!r} is not writable with this key')
        entry, stored = routed
        reader, generation, refs = self._read_refs(entry)
        try:
            if oldval and refs.get(stored) != oldval:
                raise git.GitError(f'ref {refname!r} is not at the expected value')
            if newval is None:
                if stored not in refs:
                    raise git.GitError(f'ref {refname!r} does not exist')
                del refs[stored]
            else:
                refs[stored] = newval
            body = self._encode_refs(generation + 1, refs)
            writer = self.storage.get_writer(entry.refname, Kind.REFS,
                                             overwrite=reader)
            try:
                ContainerWriter(writer, FILE_REFS, salt=self.salt,
                                filename=entry.refname, compression=self.compression,
                                wrap_key=entry.refkey).write_body(body)
            except BaseException:
                writer.abort()
                raise
            writer.close()
        finally:
            if reader is not None:
                reader.close()
        self._check_generation(b'refs-' + entry.refname, generation + 1)

    def update_ref(self, refname, newval, oldval):
        self._change_ref(refname, newval, oldval)

    def delete_ref(self, refname, oldval=None):
        self._change_ref(refname, None, oldval)

    def refs(self, patterns=None, limit_to_heads=False, limit_to_tags=False):
        shown = {}
        for entry in self._entries():
            reader, _, refs = self._read_refs(entry)
            if reader is not None:
                reader.close()
            shown.update(shown_refs(entry.prefix, refs))
        # git pattern matching (in show-ref) matches only full components
        # of the /-split ref, so split the patterns by / and then later ...
        if patterns:
            patterns = [p.split(b'/') for p in patterns]
        for ref, refval in sorted(shown.items()):
            # we check if the found ref ends with any of the patterns
            # (after splitting by / as well, to match only full components)
            refpath = ref.split(b'/')
            if patterns:
                found = False
                for pattern in patterns:
                    if refpath[-len(pattern):] == pattern:
                        found = True
                        break
                if not found:
                    continue
            if limit_to_heads and not ref.startswith(b'refs/heads/'):
                continue
            if limit_to_tags and not ref.startswith(b'refs/tags/'):
                continue
            yield ref, refval

    def read_ref(self, refname):
        refs = self.refs(patterns=[refname], limit_to_heads=True)
        # TODO: copied from git.read_ref()
        l = tuple(islice(refs, 2))
        if l:
            assert len(l) == 1
            return l[0][1]
        return None

    def config_get(self, name, *, opttype=None):
        return git.git_config_get(self.cfgfile, name, opttype=opttype)

    def config_list(self, *, values=False):
        return git.git_config_list(self.cfgfile, values=values)

    def _config_write(self, name, value):
        lname = name.lower()
        if lname.startswith(b'bup._encrypted.'):
            raise ConfigError(f'{name.decode("ascii")} is managed by bup')
        if self.access.config_sign is None:
            raise ConfigError('this config cannot write the repo config')
        if value is not None and lname == b'bup.compressalgo' \
           and value not in (b'zlib', b'zstd'):
            raise ConfigError(f'unsupported bup.compressalgo {value!r} for encrypted2')
        reader = self.storage.get_reader(CONFIG_NAME, Kind.CONFIG)
        try:
            text = self._read_config(reader)
            generation = _git_config_value(text, b'bup._encrypted.generation',
                                           opttype='int')
            with open(self.cfgfile, 'wb') as f:
                f.write(text)
            git.git_config_write(self.cfgfile, name, value)
            git.git_config_write(self.cfgfile, b'bup._encrypted.generation',
                                 b'%d' % (generation + 1))
            with open(self.cfgfile, 'rb') as f:
                new_text = f.read()
            self._write_config(new_text, overwrite=reader)
        finally:
            reader.close()
        self._check_generation(CONFIG_NAME, generation + 1)

    def _pack_reader(self, name):
        try:
            return self._pack_readers[name][1]
        except KeyError:
            pass
        if self.access.readkey is None:
            raise ConfigError('this key cannot read repo data')
        if len(self._pack_readers) >= OPEN_PACK_LIMIT:
            self._close_pack_readers()
        stream = self.storage.get_reader(name, Kind.DATA)
        try:
            reader = ContainerReader(stream, FILE_PACK, salt=self.salt,
                                     filename=name, private_key=self.access.readkey)
        except BaseException:
            stream.close()
            raise
        self._pack_readers[name] = (stream, reader)
        return reader

    def _close_pack_readers(self):
        for stream, _ in self._pack_readers.values():
            stream.close()
        self._pack_readers = {}

    def rev_list(self, ref_or_refs, parse=None, format=None):
        assert bool(parse) == bool(format)
        assert format in (b'%T %at', None)
        if isinstance(ref_or_refs, bytes):
            refs = (ref_or_refs,)
        else:
            refs = ref_or_refs

        def load(ref):
            oidx, objtype, _, data_iter = self.cat(ref)
            if oidx is None:
                raise git.GitError(f'unknown ref {ref!r}')
            if objtype != b'commit':
                raise git.GitError(f'{ref!r} is not a commit')
            return oidx, git.parse_commit(b''.join(data_iter))

        heap = []
        seen = set()
        order = count()

        def add(oidx, commit):
            seen.add(oidx)
            heapq.heappush(heap, (-commit.committer_sec, next(order),
                                  oidx, commit))

        for ref in refs:
            oidx, commit = load(ref)
            if oidx not in seen:
                add(oidx, commit)
        while heap:
            _, _, oidx, commit = heapq.heappop(heap)
            if format is None:
                yield oidx
            else:
                data = BytesIO(b'%s %d\n' % (commit.tree, commit.author_sec))
                yield (oidx, parse(data))
            for parent in commit.parents:
                if parent not in seen:
                    add(*load(parent))

    def is_remote(self):
        # return False so we don't have to implement resolve()
        return False

    def cat(self, ref):
        self._synchronize_idxes()

        if len(ref) == 2 * self.hashsize and all(x in b'0123456789abcdefABCDEF' for x in ref):
            oid = unhexlify(ref)
        else:
            oid = self.read_ref(ref)
            if oid is None:
                return None, None, None, None
        oidx = hexlify(oid)
        res = self.idxlist.exists(oid,
                                  want_source=True,
                                  want_offset=True,
                                  want_crc=True)
        if res is None:
            return None, None, None, None
        objtype = git._typermap[res.crc]
        assert res.pack.startswith(b'pack-') and res.pack.endswith(b'.idx')
        where = res.pack.replace(b'.idx', b'.encpack')
        reader = self._pack_reader(where)
        pack_type, data = reader.read_object(res.offset)
        if pack_type != res.crc:
            raise git.GitError(f'corrupt idx/pack for {oidx!r}')

        if (read_obj_hash := git.calc_hash(objtype, data, self.hashsize)) != oid:
            raise git.GitError(f'read object mismatched oid {oidx!r} != '
                               f'{hexlify(read_obj_hash)!r}')

        def _data_iter(d):
            yield d
        return oidx, objtype, len(data), _data_iter(data)

    def join(self, ref):
        return vfs.join(self, ref)

    def resolve(self, path, parent=None, want_meta=True, follow=True):
        return vfs.resolve(self, path, parent=parent,
                           want_meta=want_meta, follow=follow)

    def _data_write(self, objtype, content):
        sha = git.calc_hash(git._typermap[objtype], content, self.hashsize)
        if not self.exists(sha):
            self._ensure_data_writer()
            self.data_writer.write(objtype, sha, content)
            self.data_written_objs.add(sha)
        return sha

    def _meta_write(self, objtype, content):
        sha = git.calc_hash(git._typermap[objtype], content, self.hashsize)
        if not self.exists(sha):
            self._ensure_meta_writer()
            self.meta_writer.write(objtype, sha, content)
            self.meta_written_objs.add(sha)
        return sha

    def write_commit(self, tree, parent,
                     author, adate_sec, adate_tz,
                     committer, cdate_sec, cdate_tz,
                     msg):
        content = git.create_commit_blob(tree, parent,
                                         author, adate_sec, adate_tz,
                                         committer, cdate_sec, cdate_tz,
                                         msg)
        return self._meta_write(1, content)

    def write_tree(self, shalist):
        content = git.tree_encode(shalist)
        return self._meta_write(2, content)

    def write_data(self, data):
        return self._data_write(3, data)

    def write_symlink(self, target):
        return self._meta_write(3, target)

    def write_bupm(self, data):
        return self._meta_write(3, data)

    def just_write(self, oid, type, content, metadata=False):
        if metadata:
            return self._meta_write(git._typemap[type], content)
        return self._data_write(git._typemap[type], content)

    def exists(self, oid, want_source=False):
        self._synchronize_idxes()

        if oid in self.data_written_objs:
            return True
        if self.separatemeta and oid in self.meta_written_objs:
            return True
        return self.idxlist.exists(oid, want_source=want_source)

    def _finish(self, writer, meta=False):
        hexsha = hexlify(writer.fakesha)
        idxname = os.path.join(self.cachedir, b'pack-%s.idx' % hexsha)
        writer.finish()
        writer.idxwriter.write(idxname, writer.fakesha)
        with open(idxname, 'rb') as idxfile:
            body = idxfile.read()
        encname = b'pack-%s.encidx' % hexsha
        _write_file(self.storage, encname, Kind.IDX, FILE_IDX, self.salt, body,
                    compression=self.compression, wrap_key=self.access.repokey)

        # recreate bloom/midx if needed
        self.idxlist.close_temps()
        git.auto_midx(self.cachedir, self.hashsize, offsets=True)
        self.idxlist.refresh()

        # and clear all the object lists in memory,
        # they're now in the (new) idxlist
        if meta:
            for obj in self.meta_written_objs:
                assert self.idxlist.exists(obj), "Object lost!"
            self.meta_written_objs.clear()
        else:
            for obj in self.data_written_objs:
                assert self.idxlist.exists(obj), "Object lost!"
            self.data_written_objs.clear()

    def finish_writing(self):
        if self.meta_writer != self.data_writer and self.meta_writer is not None:
            self._finish(self.meta_writer, meta=True)
            self.meta_writer = None
        if self.data_writer is not None:
            self._finish(self.data_writer)
            if self.meta_writer == self.data_writer:
                self.meta_writer = None
            self.data_writer = None

    def abort_writing(self):
        if self.meta_writer != self.data_writer and self.meta_writer is not None:
            self.meta_writer.abort()
            self.meta_writer = None
        if self.data_writer is not None:
            self.data_writer.abort()
            if self.meta_writer == self.data_writer:
                self.meta_writer = None
            self.data_writer = None
