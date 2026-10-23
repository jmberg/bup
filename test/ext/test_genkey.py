
import os

import pytest

from buptest import exo
try:
    from bup.repo import encrypted
except ImportError:
    pytest.skip("crypto not supported", allow_module_level=True)
import bup


def _generate():
    bup_cmd = bup.path.exe()
    return exo((bup_cmd, b'genkey')).out


def _writer_copy(config):
    drop = (b'reader only', b'readkey =', b'config-sign =', b'PREFIX:')
    return b''.join(line + b'\n' for line in config.splitlines()
                    if not any(word in line for word in drop))


def _load(tmpdir, config):
    path = os.path.join(tmpdir, b'access.conf')
    with open(path, 'wb') as f:
        f.write(config)
    os.chmod(path, 0o600)
    return encrypted.load_access_config(path)


def test_genkey_output_loads_as_reader_config(tmpdir):
    cfg = _load(tmpdir, _generate())
    assert cfg.readkey is not None
    assert cfg.config_sign is not None
    assert cfg.write_ref is not None
    assert cfg.read_refs == ()


def test_writer_copy_loads_as_writer_config(tmpdir):
    config = _generate()
    cfg = _load(tmpdir, _writer_copy(config))
    assert cfg.readkey is None
    assert cfg.config_sign is None
    assert cfg.read_refs == ()
    assert cfg.write_ref.refname == _writer_refname(config)


def test_placeholder_filled_in_adds_read_entry(tmpdir):
    config = _generate()
    filled = config.replace(b'# refkey = PREFIX:', b'refkey = team/a:')
    cfg = _load(tmpdir, filled)
    assert [entry.prefix for entry in cfg.read_refs] == [b'team/a']
    assert cfg.read_refs[0].refname == cfg.write_ref.refname
    assert cfg.read_refs[0].refkey == cfg.write_ref.refkey


def test_genkey_sets_repo_type_for_writers_and_readers():
    config = _generate()
    assert b'  type = Encrypted' in config.splitlines()
    assert b'  type = Encrypted' in _writer_copy(config).splitlines()


def _writer_refname(config):
    for line in config.splitlines():
        stripped = line.strip()
        if stripped.startswith(b'refkey = '):
            return stripped[len(b'refkey = '):].split(b':')[0]
    raise AssertionError('no writer refkey line')
