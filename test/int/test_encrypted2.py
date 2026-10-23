import base64
import contextlib
import hashlib
import io
import os
from binascii import hexlify
from types import SimpleNamespace

import pytest

from bup import git
from bup.cmd import genkey
from bup.config import ConfigError
from bup.repo import encrypted2
from bup.repo.encrypted2 import Encrypted2Repo, RefsEntry
from bup.storage import Kind
from bup.vint import encode_tree, read_tree


def _generate():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        genkey.main([b'genkey'])
    return out.getvalue()


def _writer_config(config):
    keep = [line for line in config.splitlines(keepends=True)
            if not line.strip().startswith(('readkey = ', 'config-sign = '))]
    return ''.join(keep)


def _write_cfg(tmpdir, config, name=b'enc.conf'):
    path = os.path.join(tmpdir, name)
    repo = os.path.join(tmpdir, b'repo')
    config = config.encode('utf-8')
    config = config.replace(b'[bup]\n', b'[bup]\n  storage = File\n  path = %s\n' % repo, 1)
    with open(path, 'wb') as f:
        f.write(config)
    return path


@pytest.fixture(name='config')
def config_fixture():
    return _generate()


def test_create_then_reopen(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    with Encrypted2Repo(cfg):
        pass


def test_objects_round_trip_across_reopen(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        sha = repo.write_data(b'hello world')

    with Encrypted2Repo(cfg) as repo:
        _, objtype, size, chunks = repo.cat(hexlify(sha))
        assert objtype == b'blob'
        assert size == len(b'hello world')
        assert b''.join(chunks) == b'hello world'


def test_missing_config_is_an_error(tmpdir, config):
    os.mkdir(os.path.join(tmpdir, b'repo'))
    with pytest.raises(ConfigError):
        Encrypted2Repo(_write_cfg(tmpdir, config))


def test_create_refuses_an_existing_config(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    with pytest.raises(ConfigError):
        with Encrypted2Repo(cfg, create={}):
            pass


def test_wrong_repokey_is_refused(tmpdir, config):
    with Encrypted2Repo(_write_cfg(tmpdir, config), create={}):
        pass
    other = _write_cfg(tmpdir, _generate(), name=b'other.conf')
    with pytest.raises(ConfigError):
        Encrypted2Repo(other)


def test_writer_cannot_write_config(tmpdir, config):
    with Encrypted2Repo(_write_cfg(tmpdir, config), create={}):
        pass
    with Encrypted2Repo(_write_cfg(tmpdir, _writer_config(config),
                                   name=b'w.conf')) as writer:
        with pytest.raises(ConfigError):
            writer.config_write(b'pack.compression', b'3')


def test_writer_can_write_but_not_read(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    writer_cfg = _write_cfg(tmpdir, _writer_config(config), name=b'w.conf')
    with Encrypted2Repo(writer_cfg) as repo:
        sha = repo.write_data(b'from a writer')
        repo.finish_writing()
        with pytest.raises(ConfigError):
            repo.cat(hexlify(sha))


def test_encrypted_config_names_are_reserved(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        with pytest.raises(ConfigError):
            repo.config_write(b'bup._encrypted.salt', b'00')


def test_config_rollback_is_refused(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    config_file = os.path.join(tmpdir, b'repo', b'config')
    with open(config_file, 'rb') as f:
        old = f.read()

    with Encrypted2Repo(cfg) as repo:
        repo.config_write(b'pack.compression', b'3')

    with open(config_file, 'wb') as f:
        f.write(old)
    with pytest.raises(ConfigError):
        with Encrypted2Repo(cfg):
            pass


def _reader_config(config, prefix, refname, key):
    """Add a read-only refs entry for refname under prefix."""
    return config.replace('[bup]\n', '[bup]\n', 1) + \
        f'  refkey = {prefix}:{refname}:{key}\n'


def _refkey_of(config):
    """Return (refname, key) of the writer refkey line in config."""
    for line in config.splitlines():
        stripped = line.strip()
        if stripped.startswith('refkey = '):
            refname, key = stripped[len('refkey = '):].split(':', 1)
            return refname, key
    raise AssertionError('no refkey line')


def test_commit_tree_blob_round_trip(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        blob = repo.write_data(b'some data')
        tree = repo.write_tree([(0o100644, b'f', blob)])
        commit = repo.write_commit(tree, None,
                                   b'A <a@example.com>', 1700000000, 0,
                                   b'A <a@example.com>', 1700000000, 0,
                                   b'message\n')
        repo.finish_writing()

    with Encrypted2Repo(cfg) as repo:
        for sha, objtype in ((blob, b'blob'), (tree, b'tree'), (commit, b'commit')):
            assert repo.exists(sha)
            _, got, _, _ = repo.cat(hexlify(sha))
            assert got == objtype


def test_pack_walks_without_idx(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        shas = {repo.write_data(b'one'), repo.write_data(b'two')}
        repo.finish_writing()

    with Encrypted2Repo(cfg) as repo:
        found = set()
        for name, _ in repo.storage.list(Kind.DATA, b'*.encpack'):
            for _, pack_type, content in repo._pack_reader(name).objects():
                found.add(git.calc_hash(git._typermap[pack_type], content,
                                        repo.hashsize))
        assert shas <= found


def test_idx_is_refetched_when_cache_is_empty(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        sha = repo.write_data(b'cached elsewhere')
        repo.finish_writing()

    with Encrypted2Repo(cfg) as repo:
        cachedir = repo.cachedir
    for name in os.listdir(cachedir):
        os.unlink(os.path.join(cachedir, name))

    with Encrypted2Repo(cfg) as repo:
        assert repo.exists(sha)


def test_writer_data_is_readable_by_reader(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    with Encrypted2Repo(_write_cfg(tmpdir, _writer_config(config),
                                   name=b'w.conf')) as writer:
        sha = writer.write_data(b'from a writer')
        writer.finish_writing()

    with Encrypted2Repo(cfg) as reader:
        _, _, _, chunks = reader.cat(hexlify(sha))
        assert b''.join(chunks) == b'from a writer'


def test_ref_create_read_delete(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        sha = repo.write_data(b'x')
        repo.update_ref(b'refs/heads/main', sha, None)
        assert repo.read_ref(b'refs/heads/main') == sha
        assert dict(repo.refs()) == {b'refs/heads/main': sha}

        repo.delete_ref(b'refs/heads/main', sha)
        assert repo.read_ref(b'refs/heads/main') is None
        assert dict(repo.refs()) == {}


def test_ref_update_checks_old_value(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}) as repo:
        first = repo.write_data(b'first')
        second = repo.write_data(b'second')
        repo.update_ref(b'refs/heads/main', first, None)
        with pytest.raises(git.GitError):
            repo.update_ref(b'refs/heads/main', second, second)
        assert repo.read_ref(b'refs/heads/main') == first


def test_writer_refs_are_visible_to_reader(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    with Encrypted2Repo(_write_cfg(tmpdir, _writer_config(config),
                                   name=b'w.conf')) as writer:
        sha = writer.write_data(b'tip')
        writer.finish_writing()
        writer.update_ref(b'refs/heads/from-writer', sha, None)

    with Encrypted2Repo(cfg) as reader:
        assert reader.read_ref(b'refs/heads/from-writer') == sha


def test_writer_reads_only_its_own_refs(tmpdir, config):
    cfg = _write_cfg(tmpdir, config)
    with Encrypted2Repo(cfg, create={}):
        pass
    with Encrypted2Repo(_write_cfg(tmpdir, _writer_config(config),
                                   name=b'w.conf')) as writer:
        sha = writer.write_data(b'tip')
        writer.finish_writing()
        writer.update_ref(b'refs/heads/main', sha, None)
        assert writer.read_ref(b'refs/heads/main') == sha


def test_prefixed_read_entry_shows_under_prefix(tmpdir, config):
    refname, key = _refkey_of(config)
    alt = config.replace('[bup]\n', '[bup]\n', 1)
    alt += f'  refkey = alice:{refname}:{key}\n'
    cfg = _write_cfg(tmpdir, alt)
    with Encrypted2Repo(cfg, create={}) as repo:
        sha = repo.write_data(b'alice tip')
        repo.update_ref(b'refs/heads/alice/topic', sha, None)
        assert repo.read_ref(b'refs/heads/alice/topic') == sha
        assert dict(repo.refs()) == {b'refs/heads/alice/topic': sha}


def test_nonce_layout_is_little_endian_offset_padded():
    assert encrypted2.offset_nonce(0) == b'\0' * 12
    assert encrypted2.offset_nonce(1) == b'\x01' + b'\0' * 11
    assert encrypted2.offset_nonce(0x0102030405060708) \
        == bytes(range(8, 0, -1)) + b'\0' * 4


def test_key_and_signature_sizes_are_pinned():
    readkey_priv, writekey = encrypted2.kem_generate()
    assert len(readkey_priv) == 112
    assert len(writekey) == 1665
    mldsa_priv, mldsa_pub = encrypted2.mldsa_generate()
    assert len(mldsa_priv) == 32
    assert len(mldsa_pub) == 2592
    assert len(encrypted2.mldsa_sign(mldsa_priv, b'message')) == 4627


def test_hybrid_kem_public_from_readkey_and_round_trip():
    readkey, writekey = encrypted2.kem_generate()
    assert encrypted2.kem_public_from_private(readkey) == writekey
    sealed = encrypted2.hpke_seal(writekey, b'wrapped', b'info')
    assert encrypted2.hpke_open(readkey, sealed, b'info') == b'wrapped'


CONFIG = b'[bup "_encrypted"]\n\tsalt = 00\n'


@pytest.fixture(name='config_keys')
def config_keys_fixture():
    ed_seed = encrypted2.random_key()
    mldsa_seed = encrypted2.random_key()
    ed_pub = encrypted2.ed25519_public_from_private(ed_seed)
    mldsa_pub = encrypted2.mldsa_public_from_seed(mldsa_seed)
    return (ed_seed, mldsa_seed), (ed_pub, mldsa_pub)


def test_config_wrong_key_rejected(config_keys):
    sign_keys, _ = config_keys
    other_verify = (
        encrypted2.ed25519_public_from_private(encrypted2.random_key()),
        encrypted2.mldsa_public_from_seed(encrypted2.random_key()))
    body = encrypted2.encode_config(CONFIG, sign_keys)
    with pytest.raises(ConfigError, match='does not verify'):
        encrypted2.decode_config(body, other_verify)


def test_config_both_signatures_required(config_keys):
    sign_keys, verify_keys = config_keys
    body = encrypted2.encode_config(CONFIG, sign_keys)
    ed_pub, mldsa_pub = verify_keys
    other_ed = encrypted2.ed25519_public_from_private(encrypted2.random_key())
    other_mldsa = encrypted2.mldsa_public_from_seed(encrypted2.random_key())
    # check separately
    with pytest.raises(ConfigError, match='does not verify'):
        encrypted2.decode_config(body, (other_ed, mldsa_pub))
    with pytest.raises(ConfigError, match='does not verify'):
        encrypted2.decode_config(body, (ed_pub, other_mldsa))


def test_config_tampered_body_rejected(config_keys):
    sign_keys, verify_keys = config_keys
    tree = read_tree(io.BytesIO(encrypted2.encode_config(CONFIG, sign_keys)))
    tree['config'] = CONFIG.replace(b'00', b'11')
    with pytest.raises(ConfigError, match='does not verify'):
        encrypted2.decode_config(encode_tree(tree), verify_keys)


def test_config_malformed_body_rejected(config_keys):
    _, verify_keys = config_keys
    with pytest.raises(ConfigError, match='malformed'):
        encrypted2.decode_config(encode_tree({'config': CONFIG}), verify_keys)
    with pytest.raises(ConfigError, match='malformed'):
        encrypted2.decode_config(b'\x00\x00\x00\x00', verify_keys)


SALT = b'salt' * 4
FILENAME = b'pack-0123abcd.pack'
TYPE_NAMES = {1: b'commit', 2: b'tree', 3: b'blob', 4: b'tag'}
OBJECTS = [(3, b'hello'), (3, b'world!'), (2, b'tree-ish' * 10)]


@pytest.fixture(name='pack_keys')
def pack_keys_fixture():
    readkey_priv, readkey_pub = encrypted2.kem_generate()
    return encrypted2.random_key(), readkey_priv, readkey_pub


def write_pack(stream, pack_keys, *, alg,
               compression=encrypted2.COMPRESS_ZLIB, objects=OBJECTS):
    repo_key, _, readkey_pub = pack_keys
    args = {'salt': SALT, 'filename': FILENAME, 'compression': compression}
    if alg == encrypted2.ALG_HPKE:
        writer = encrypted2.ContainerWriter(stream, encrypted2.FILE_PACK,
                                            public_key=readkey_pub, **args)
    else:
        writer = encrypted2.ContainerWriter(stream, encrypted2.FILE_PACK,
                                            wrap_key=repo_key, **args)
    objs = [writer.write_object(t, c) for t, c in objects]
    writer.write_footer()
    return objs


def open_pack(stream, pack_keys, *, alg, salt=SALT, filename=FILENAME):
    repo_key, readkey_priv, _ = pack_keys
    if alg == encrypted2.ALG_HPKE:
        return encrypted2.ContainerReader(stream, encrypted2.FILE_PACK, salt=salt,
                                          filename=filename,
                                          private_key=readkey_priv)
    return encrypted2.ContainerReader(stream, encrypted2.FILE_PACK, salt=salt,
                                      filename=filename, wrap_key=repo_key)


@pytest.mark.parametrize('alg', [encrypted2.ALG_AES_GCM, encrypted2.ALG_HPKE])
@pytest.mark.parametrize('compression', [encrypted2.COMPRESS_NONE,
                                         encrypted2.COMPRESS_ZLIB])
def test_pack_roundtrip(pack_keys, alg, compression):
    stream = io.BytesIO()
    offsets = write_pack(stream, pack_keys, alg=alg, compression=compression)
    stream.seek(0)
    reader = open_pack(stream, pack_keys, alg=alg)

    assert [reader.read_object(o) for o in offsets] == OBJECTS
    walked = list(reader.objects())
    assert [(o, t, c) for o, (t, c) in zip(offsets, OBJECTS)] == walked
    for _, pack_type, content in walked:
        git_object = TYPE_NAMES[pack_type] + b' %d\0' % len(content) + content
        assert git.calc_hash(TYPE_NAMES[pack_type], content, 20) \
            == hashlib.sha1(git_object).digest()


def test_pack_zstd_roundtrip(pack_keys):
    pytest.importorskip('zstandard')
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM,
               compression=encrypted2.COMPRESS_ZSTD)
    stream.seek(0)
    walked = open_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM).objects()
    assert [c for _, _, c in walked] == [c for _, c in OBJECTS]


def test_pack_header_aad_binds_salt_and_filename(pack_keys):
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM)
    stream.seek(0)
    with pytest.raises(encrypted2.DecryptError):
        open_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM,
                  salt=b'other' * 4)
    stream.seek(0)
    with pytest.raises(encrypted2.DecryptError):
        open_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM,
                  filename=b'pack-other.pack')


def test_pack_hpke_header_aad_binds_filename(pack_keys):
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_HPKE)
    stream.seek(0)
    with pytest.raises(encrypted2.DecryptError):
        open_pack(stream, pack_keys, alg=encrypted2.ALG_HPKE,
                  filename=b'pack-other.pack')


def test_pack_wrong_repo_key_rejected(pack_keys):
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM)
    stream.seek(0)
    wrong = (encrypted2.random_key(), pack_keys[1], pack_keys[2])
    with pytest.raises(encrypted2.DecryptError):
        open_pack(stream, wrong, alg=encrypted2.ALG_AES_GCM)


def test_pack_wrong_readkey_rejected(pack_keys):
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_HPKE)
    stream.seek(0)
    other_priv, _ = encrypted2.kem_generate()
    wrong = (pack_keys[0], other_priv, pack_keys[2])
    with pytest.raises(encrypted2.DecryptError):
        open_pack(stream, wrong, alg=encrypted2.ALG_HPKE)


def test_file_type_mismatch_rejected(pack_keys):
    repo_key, _, _ = pack_keys
    stream = io.BytesIO()
    writer = encrypted2.ContainerWriter(stream, encrypted2.FILE_IDX, salt=SALT,
                                        filename=FILENAME, wrap_key=repo_key)
    writer.write_body(b'idx')
    stream.seek(0)
    with pytest.raises(ValueError):
        encrypted2.ContainerReader(stream, encrypted2.FILE_PACK, salt=SALT,
                                   filename=FILENAME, wrap_key=repo_key)


def test_object_body_tamper_detected(pack_keys):
    stream = io.BytesIO()
    offsets = write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM)
    data = bytearray(stream.getvalue())
    data[offsets[0] + encrypted2.OBJECT_HEADER_LEN] ^= 1
    reader = open_pack(io.BytesIO(bytes(data)), pack_keys,
                       alg=encrypted2.ALG_AES_GCM)
    with pytest.raises(encrypted2.DecryptError):
        reader.read_object(offsets[0])


def test_object_moved_to_other_offset_rejected(pack_keys):
    stream = io.BytesIO()
    offsets = write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM,
                         compression=encrypted2.COMPRESS_NONE,
                         objects=[(3, b'aaaaa'), (3, b'bbbbb')])
    data = bytearray(stream.getvalue())
    first, second = offsets
    record_len = second - first
    data[first:first + record_len] = data[second:second + record_len]
    reader = open_pack(io.BytesIO(bytes(data)), pack_keys,
                       alg=encrypted2.ALG_AES_GCM)
    with pytest.raises(encrypted2.DecryptError):
        reader.read_object(first)


def test_truncated_pack_rejected(pack_keys):
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM)
    with pytest.raises(encrypted2.DecryptError):
        open_pack(io.BytesIO(stream.getvalue()[:-3]), pack_keys,
                  alg=encrypted2.ALG_AES_GCM)


def test_writer_rejects_oversized_object(pack_keys, monkeypatch):
    monkeypatch.setattr(encrypted2, 'MAX_OBJECT_SIZE', 8)
    writer = encrypted2.ContainerWriter(io.BytesIO(), encrypted2.FILE_PACK,
                                        salt=SALT, filename=FILENAME,
                                        wrap_key=pack_keys[0],
                                        compression=encrypted2.COMPRESS_NONE)
    with pytest.raises(ValueError):
        writer.write_object(3, b'more than eight bytes')


def test_reader_rejects_oversized_object(pack_keys, monkeypatch):
    stream = io.BytesIO()
    write_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM,
               compression=encrypted2.COMPRESS_NONE)
    stream.seek(0)
    reader = open_pack(stream, pack_keys, alg=encrypted2.ALG_AES_GCM)
    monkeypatch.setattr(encrypted2, 'MAX_OBJECT_SIZE', 2)
    with pytest.raises(encrypted2.DecryptError):
        list(reader.objects())


def test_writer_requires_exactly_one_key(pack_keys):
    with pytest.raises(ValueError):
        encrypted2.ContainerWriter(io.BytesIO(), encrypted2.FILE_PACK,
                                   salt=SALT, filename=FILENAME)
    with pytest.raises(ValueError):
        encrypted2.ContainerWriter(io.BytesIO(), encrypted2.FILE_PACK,
                                   salt=SALT, filename=FILENAME,
                                   wrap_key=pack_keys[0],
                                   public_key=pack_keys[2])


def test_body_must_be_whole_file(pack_keys):
    writer = encrypted2.ContainerWriter(io.BytesIO(), encrypted2.FILE_REFS,
                                        salt=SALT, filename=FILENAME,
                                        wrap_key=pack_keys[0])
    writer.write_body(b'refs')
    with pytest.raises(ValueError):
        writer.write_body(b'again')
    with pytest.raises(ValueError):
        writer.write_object(3, b'nope')


_enc_base64 = base64.b64encode


def getter(values):
    return lambda option: list(values.get(option, []))


@pytest.fixture(name='keys', scope='module')
def keys_fixture():
    readkey, writekey = encrypted2.kem_generate()
    sign_ed, verify_ed = encrypted2.ed25519_generate()
    sign_mldsa, verify_mldsa = encrypted2.mldsa_generate()
    return {
        'readkey': readkey,
        'writekey': writekey,
        'repokey': encrypted2.random_key(),
        'sign': sign_ed + sign_mldsa,
        'verify': verify_ed + verify_mldsa,
        'verify_ed': verify_ed,
        'verify_mldsa': verify_mldsa,
    }


def writer_values(keys):
    return {
        b'bup.writekey': [_enc_base64(keys['writekey'])],
        b'bup.repokey': [_enc_base64(keys['repokey'])],
        b'bup.config-verify': [_enc_base64(keys['verify_ed']) + b':'
                               + _enc_base64(keys['verify_mldsa'])],
        b'bup.refkey': [b'w1:' + _enc_base64(encrypted2.random_key())],
    }


def reader_values(keys):
    values = writer_values(keys)
    values[b'bup.readkey'] = [_enc_base64(keys['readkey'])]
    values[b'bup.config-sign'] = [
        _enc_base64(keys['sign'][:32]) + b':' + _enc_base64(keys['sign'][32:])]
    values[b'bup.refkey'] = [
        b'team/a:r1:' + _enc_base64(encrypted2.random_key()),
        b'team/b:r2:' + _enc_base64(encrypted2.random_key()),
    ]
    return values


def parse(values):
    return encrypted2.parse_access_config(getter(values))


def test_access_writer_config_parses(keys):
    cfg = parse(writer_values(keys))
    assert cfg.writekey == keys['writekey']
    assert cfg.repokey == keys['repokey']
    assert cfg.write_ref.refname == b'w1'
    assert cfg.readkey is None
    assert cfg.config_sign is None
    assert cfg.read_refs == ()


def test_access_reader_config_parses(keys):
    cfg = parse(reader_values(keys))
    assert cfg.readkey == keys['readkey']
    assert cfg.config_sign == (keys['sign'][:32], keys['sign'][32:])
    assert [(e.prefix, e.refname) for e in cfg.read_refs] == \
        [(b'team/a', b'r1'), (b'team/b', b'r2')]


def test_access_reader_without_write_refkey_is_read_only_for_refs(keys):
    values = reader_values(keys)
    values[b'bup.refkey'] = values[b'bup.refkey'][1:]
    cfg = parse(values)
    assert cfg.write_ref is None
    assert len(cfg.read_refs) == 1


def test_access_empty_prefix_alone_is_allowed(keys):
    values = reader_values(keys)
    values[b'bup.refkey'] = [b':r1:' + _enc_base64(encrypted2.random_key())]
    cfg = parse(values)
    assert cfg.read_refs[0].prefix == b''


def test_access_empty_prefix_with_others_is_rejected(keys):
    values = reader_values(keys)
    values[b'bup.refkey'].append(b':r3:' + _enc_base64(encrypted2.random_key()))
    with pytest.raises(ConfigError):
        parse(values)


def test_access_nested_prefixes_are_rejected(keys):
    values = reader_values(keys)
    values[b'bup.refkey'] = [
        b'team/a:r1:' + _enc_base64(encrypted2.random_key()),
        b'team/a/b:r2:' + _enc_base64(encrypted2.random_key()),
    ]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_sibling_prefixes_with_common_config_are_allowed(keys):
    values = reader_values(keys)
    values[b'bup.refkey'] = [
        b'team/a:r1:' + _enc_base64(encrypted2.random_key()),
        b'team/ab:r2:' + _enc_base64(encrypted2.random_key()),
    ]
    assert len(parse(values).read_refs) == 2


@pytest.mark.parametrize('prefix', [b'team//a', b'/a', b'a/', b'a/..', b'./a'])
def test_access_bad_prefix_is_rejected(keys, prefix):
    values = reader_values(keys)
    values[b'bup.refkey'] = [prefix + b':r1:' + _enc_base64(encrypted2.random_key())]
    with pytest.raises(ConfigError):
        parse(values)


@pytest.mark.parametrize('refname', [b'', b'.', b'..', b'a/b'])
def test_access_bad_refname_is_rejected(keys, refname):
    values = writer_values(keys)
    values[b'bup.refkey'] = [refname + b':' + _enc_base64(encrypted2.random_key())]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_writer_file_may_also_be_read_under_a_prefix(keys):
    key = _enc_base64(encrypted2.random_key())
    values = reader_values(keys)
    values[b'bup.refkey'] = [b'w1:' + key, b'team/a:w1:' + key]
    cfg = parse(values)
    assert cfg.write_ref.refname == b'w1'
    assert cfg.read_refs[0].refname == b'w1'


def test_access_same_refname_with_two_keys_is_rejected(keys):
    values = reader_values(keys)
    values[b'bup.refkey'] = [b'r1:' + _enc_base64(encrypted2.random_key()),
                             b'team/a:r1:' + _enc_base64(encrypted2.random_key())]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_duplicate_refname_is_rejected(keys):
    values = reader_values(keys)
    values[b'bup.refkey'] = [
        b'team/a:r1:' + _enc_base64(encrypted2.random_key()),
        b'team/b:r1:' + _enc_base64(encrypted2.random_key()),
    ]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_second_write_refkey_is_rejected(keys):
    values = writer_values(keys)
    values[b'bup.refkey'].append(b'w2:' + _enc_base64(encrypted2.random_key()))
    with pytest.raises(ConfigError):
        parse(values)


def test_access_refkey_with_wrong_field_count_is_rejected(keys):
    values = writer_values(keys)
    values[b'bup.refkey'] = [b'a:b:c:d:' + _enc_base64(encrypted2.random_key())]
    with pytest.raises(ConfigError):
        parse(values)


@pytest.mark.parametrize('option', [b'bup.writekey', b'bup.repokey',
                                    b'bup.config-verify'])
def test_access_missing_required_key_is_rejected(keys, option):
    values = writer_values(keys)
    del values[option]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_repokey_wrong_length_is_rejected(keys):
    values = writer_values(keys)
    values[b'bup.repokey'] = [_enc_base64(b'\0' * 31)]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_invalid_base64_is_rejected(keys):
    values = writer_values(keys)
    values[b'bup.repokey'] = [b'not*base64!']
    with pytest.raises(ConfigError):
        parse(values)


def test_access_duplicate_single_key_is_rejected(keys):
    values = writer_values(keys)
    values[b'bup.repokey'].append(_enc_base64(encrypted2.random_key()))
    with pytest.raises(ConfigError):
        parse(values)


def test_access_read_refs_without_readkey_are_rejected(keys):
    values = writer_values(keys)
    values[b'bup.refkey'].append(b'team/a:r1:' + _enc_base64(encrypted2.random_key()))
    with pytest.raises(ConfigError):
        parse(values)


def test_access_readkey_without_config_sign_is_rejected(keys):
    values = reader_values(keys)
    del values[b'bup.config-sign']
    with pytest.raises(ConfigError):
        parse(values)


def test_access_readkey_not_matching_writekey_is_rejected(keys):
    other_readkey, _ = encrypted2.kem_generate()
    values = reader_values(keys)
    values[b'bup.readkey'] = [_enc_base64(other_readkey)]
    with pytest.raises(ConfigError):
        parse(values)


def test_access_config_sign_not_matching_verify_is_rejected(keys):
    values = reader_values(keys)
    other_sign, _ = encrypted2.ed25519_generate()
    values[b'bup.config-sign'] = [
        _enc_base64(other_sign) + b':' + _enc_base64(keys['sign'][32:])]
    with pytest.raises(ConfigError):
        parse(values)


TARGET = b'\x11' * 32
REFS_REPO = SimpleNamespace(hashsize=32)


def refs_entry(prefix, refname=b'writer'):
    return RefsEntry(prefix, refname, b'k' * 32)


def test_ref_kind_is_heads_or_tags_only():
    assert encrypted2.ref_kind(b'refs/heads/main') == b'refs/heads/'
    assert encrypted2.ref_kind(b'refs/tags/v1') == b'refs/tags/'
    assert encrypted2.ref_kind(b'refs/heads/') is None
    assert encrypted2.ref_kind(b'refs/notes/commits') is None
    assert encrypted2.ref_kind(b'HEAD') is None


def test_shown_name_inserts_prefix_after_kind():
    assert encrypted2.shown_name(b'team/X', b'refs/heads/main') \
        == b'refs/heads/team/X/main'
    assert encrypted2.shown_name(b'team/X', b'refs/tags/v1') \
        == b'refs/tags/team/X/v1'
    assert encrypted2.shown_name(b'', b'refs/heads/main') == b'refs/heads/main'


def test_stored_name_inverts_shown_name():
    assert encrypted2.stored_name(b'team/X', b'refs/heads/team/X/main') \
        == b'refs/heads/main'
    assert encrypted2.stored_name(b'team/X', b'refs/tags/team/X/v1') \
        == b'refs/tags/v1'
    assert encrypted2.stored_name(b'', b'refs/heads/main') == b'refs/heads/main'


def test_stored_name_rejects_other_prefixes_and_namespaces():
    assert encrypted2.stored_name(b'team/X', b'refs/heads/team/Y/main') is None
    assert encrypted2.stored_name(b'team/X', b'refs/heads/main') is None
    assert encrypted2.stored_name(b'team/X', b'refs/heads/team/X/') is None
    assert encrypted2.stored_name(b'team/X', b'refs/remotes/team/X/main') is None
    assert encrypted2.stored_name(b'team', b'refs/heads/team/X/main') \
        == b'refs/heads/X/main'


def test_route_prefers_prefixed_entry_over_empty_prefix():
    entries = [refs_entry(b'', b'own'), refs_entry(b'team/X', b'other')]
    routed, stored = encrypted2.route_ref_write(entries, b'refs/heads/team/X/main')
    assert routed.refname == b'other'
    assert stored == b'refs/heads/main'


def test_route_falls_back_to_empty_prefix():
    entries = [refs_entry(b'', b'own'), refs_entry(b'team/X', b'other')]
    routed, stored = encrypted2.route_ref_write(entries, b'refs/heads/main')
    assert routed.refname == b'own'
    assert stored == b'refs/heads/main'


def test_route_without_match_is_none():
    assert encrypted2.route_ref_write([refs_entry(b'team/X')], b'refs/heads/main') is None


def test_shown_refs_skips_names_bup_does_not_show():
    refs = {b'refs/heads/main': TARGET, b'refs/notes/x': TARGET}
    assert encrypted2.shown_refs(b'team/X', refs) \
        == {b'refs/heads/team/X/main': TARGET}
    assert encrypted2.shown_refs(b'', refs) == {b'refs/heads/main': TARGET}


def test_refs_encode_rejects_bad_names_and_shas():
    with pytest.raises(ValueError):
        Encrypted2Repo._encode_refs(REFS_REPO, 1, {b'HEAD': TARGET})
    with pytest.raises(ValueError):
        Encrypted2Repo._encode_refs(REFS_REPO, 1, {b'refs/heads/main': b'short'})


@pytest.mark.parametrize('body', [b'', b'\x00\x00\x00\x00'])
def test_refs_decode_rejects_non_tree(body):
    with pytest.raises(ConfigError, match='malformed'):
        Encrypted2Repo._decode_refs(REFS_REPO, body)


def test_refs_decode_rejects_bad_shape():
    bad = [
        {'gen': 1},
        {'gen': -1, 'refs': {}},
        {'gen': True, 'refs': {}},
        {'gen': 1, 'refs': {'zz': TARGET}},
        {'gen': 1, 'refs': {b'refs/heads/main'.hex(): b'short'}},
    ]
    for tree in bad:
        with pytest.raises(ConfigError, match='malformed'):
            Encrypted2Repo._decode_refs(REFS_REPO, encode_tree(tree))
