import pytest

try:
    from bup import enc
    from cryptography.exceptions import InvalidTag
except ImportError:
    pytest.skip("crypto not supported", allow_module_level=True)

_DATA = b'\x00' * 12345
_PASSWORD = 'asdfasdf'


@pytest.fixture(name='enc_data')
def enc_data_fixture(monkeypatch):
    monkeypatch.setenv('BUP_CONFIG_PASSWORD', _PASSWORD)
    return enc.encrypt_config(_DATA)


def test_enc_roundtrip(enc_data):
    plain = enc.decrypt_config(enc_data)
    assert plain == _DATA


def test_enc_bad_magic_detected(enc_data):
    enc_data = b'C' + enc_data[1:]
    with pytest.raises(ValueError):
        enc.decrypt_config(enc_data)


def test_enc_short_file_detected(enc_data):
    enc_data = enc_data[:32]
    with pytest.raises(ValueError):
        enc.decrypt_config(enc_data)


@pytest.mark.parametrize('offs',
                         ( 30,   # salt
                           50,   # content
                          -16,   # content
                           -1))  # tag
def test_enc_tampering_detected(enc_data, offs):
    if offs < 0:
        offs += len(enc_data)
    enc_data = b''.join([enc_data[:offs],
                         (enc_data[offs] ^ 1).to_bytes(),
                         enc_data[offs + 1:]])
    with pytest.raises(InvalidTag):
        enc.decrypt_config(enc_data)


def test_enc_extension_detected(enc_data):
    enc_data += b'\x00'
    with pytest.raises(InvalidTag):
        enc.decrypt_config(enc_data)


def test_enc_random_salt(enc_data):
    enc_data2 = enc.encrypt_config(_DATA)
    assert enc_data != enc_data2
