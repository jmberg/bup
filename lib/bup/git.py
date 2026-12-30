"""Git interaction library.
bup repositories are in Git format. This library allows us to
interact with the Git data structures.
"""

import os, sys, zlib, subprocess, struct, stat, re, glob
from array import array
from binascii import hexlify, unhexlify
from contextlib import ExitStack
from dataclasses import replace
from itertools import islice
from os import fsdecode
from shutil import rmtree
from subprocess import DEVNULL, PIPE, Popen, run
from sys import stderr
from typing import Literal, Optional, Union

from bup import _helpers, hashsplit, midx, xstat
from bup.bloom import BloomInvalid, BloomNotFound, BloomReader
from bup.commit import create_commit_blob, parse_commit
from bup.compat import dataclass_frozen_for_testing, environ
from bup.config import ConfigError
from bup.helpers import (EXIT_FAILURE,
                         OBJECT_EXISTS,
                         ObjectLocation,
                         Sha1, Sha256,
                         add_error, chunkyreader, debug1, debug2,
                         finalized,
                         fsync,
                         log,
                         make_repo_id,
                         merge_iter,
                         mmap_read, mmap_readwrite,
                         notimplemented,
                         nullcontext_if_not,
                         progress, qprogress,
                         stopped,
                         suspend_progress,
                         temp_dir,
                         unlink)
from bup.io import cmd_msg, enc_shs, path_msg
from bup.midx import open_midx
import bup.path


verbose = 0

_typemap =  {b'blob': 3, b'tree': 2, b'commit': 1, b'tag': 4}
_typermap = {v: k for k, v in _typemap.items()}


_total_searches = 0
_total_steps = 0


class GitError(Exception):
    pass


def _gitenv(repo_dir):
    # This is not always used, i.e. sometimes we just use --git-dir
    return {**environ, **{b'GIT_DIR': os.path.abspath(repo_dir)}}

def _raise_git_cmd_error(cmd, status):
    qcmd = ' '.join(enc_shs(fsdecode(x)) for x in cmd)
    raise GitError(f'nonzero exit {status} for "{qcmd}"')

def repo_config_file(path):
    return os.path.join(path, b'config')


def parse_git_int(v):
    """Parse v exactly as git config --type int would."""
    mag, suffix_i = _helpers.strtoimax(v)
    if mag == float('+inf'):
        raise ConfigError(f'--type int value {path_msg(v)} too large')
    if mag == float('-inf'):
        raise ConfigError(f'--type int value {path_msg(v)} too small')
    if mag is None:
        raise ConfigError(f'unrecognized --type int value {path_msg(v)}')
    unit = v[suffix_i:]
    if not unit: return mag
    if unit in (b'k', b'K'): return mag * 1024
    if unit in (b'm', b'M'): return mag * 1024 * 1024
    if unit in (b'g', b'G'): return mag * 1024 * 1024 * 1024
    raise ConfigError(f'unrecognized --type int value {path_msg(v)}')


def git_config_get(path, option, *, opttype=None, input=None):
    """Return the git config value for path or input (bytes)
    when path is b'-'. Return None if the path does not exist.
    Return an integer for int, boolean for bool, and bytes
    otherwise.  This is stricter than git in that any
    opttype='bool' values must be 0, 1, true or false.

    """
    assert opttype in ('bool', 'int', None)
    assert (path == b'-') != (input is None), "path XOR input required"
    # We don't use --type int/bool because git doesn't currently
    # provide a way to distinguish a bad value from other errors, and
    # for bool, we're stricter than git.
    cmd = [b'git', b'config', b'--file', path, b'--null']
    cmd.extend([b'--get', option])
    cp = subprocess.run(cmd, input=input, stdout=PIPE)
    # with --null, git writes out a trailing \0 after the value
    r = cp.stdout[:-1]
    rc = cp.returncode
    if rc == 0:
        if not r:
            raise ConfigError(f'no output from {cmd_msg(cmd)}')
        if opttype == 'int':
            val = parse_git_int(r)
            if val is not None:
                return val
            raise ConfigError(f'got invalid int value {path_msg(r)} from {cmd_msg(cmd)}')
        if opttype == 'bool': # any positive int is true for git --bool
            if r in (b'0', b'false'):
                return False
            if r in (b'1', b'true'):
                return True
            raise ConfigError(f'got invalid bool value {path_msg(r)} from {cmd_msg(cmd)}')
        return r
    if rc == 1:
        return None
    raise GitError(f'unexpected exit {rc} for {cmd_msg(cmd)}')


def git_config_get_all(path, option, *, input=None):
    """Return a list of all the values for option in the git config
    file at path (or from input, if that's b'-'), in file order.
    Return an empty list if the option or the file does not exist.

    Currently only strings are supported.
    """
    cmd = [b'git', b'config', b'--file', path, b'--null',
           b'--get-all', option]
    cp = subprocess.run(cmd, input=input, stdout=PIPE)
    rc = cp.returncode
    if rc == 0:
        return cp.stdout.split(b'\0')[:-1]
    if rc == 1:
        return []
    raise GitError(f'unexpected exit {rc} for {cmd_msg(cmd)}')


def git_config_write(path, option, value):
    """Set option to value in the git config file at path,
    unset the option if value is None.

    """
    cmd = [b'git', b'config', b'--file', path]
    if value is None:
        cmd.append(b'--unset')
    cmd.append(option)
    if value is not None:
        cmd.append(value)
    rc = subprocess.run(cmd, stderr=PIPE).returncode
    if rc != 0:
        raise GitError(f'unexpected exit {rc} for {cmd_msg(cmd)}')


def git_config_list(path, *, values=False):
    """Yield the keys (or (key, value) tuples if values is true)
    of the git config file at path, as bytes.

    """
    cmd = [b'git', b'config', b'--file', path, b'--list', b'--null']
    cp = subprocess.run(cmd, stdout=PIPE)
    if cp.returncode != 0:
        raise GitError(f'unexpected exit {cp.returncode} for {cmd_msg(cmd)}')
    # with --null, each entry is terminated by \0 and the key and value
    # are separated by \n (a key without a value has no \n)
    for item in cp.stdout.split(b'\0')[:-1]:
        key, _, value = item.partition(b'\n')
        yield (key, value) if values else key


def git_config_check(option, value, opttype):
    """Return true if value would be accepted by git and bup
    as an option of opttype, false otherwise.

    """
    assert opttype in ('bool', 'int', None)
    with temp_dir(prefix=b'conftest-') as tmpdir:
        scratch = os.path.join(tmpdir, b'test.conf')
        try:
            git_config_write(scratch, option, value)
            git_config_get(scratch, option, opttype=opttype)
            return True
        except (ConfigError, GitError):
            return False


def get_commit_items(ref, get_ref):
    _, kind, _, it = get_ref(ref)
    if kind != b'commit':
        raise Exception(f'{path_msg(ref)} is {kind}, not commit')
    return parse_commit(b''.join(it))


def repo(sub=b'', repo_dir=None):
    """Get the path to the git repository or one of its subdirectories."""
    assert repo_dir

    # If there's a .git subdirectory, then the actual repo is in there.
    gd = os.path.join(repo_dir, b'.git')
    if os.path.exists(gd):
        repo_dir = gd

    return os.path.join(repo_dir, sub)


_shorten_hash_rx = \
    re.compile(br'([^0-9a-z]|\b)([0-9a-z]{7})[0-9a-z]{33}([^0-9a-z]|\b)')

def shorten_hash(s):
    return _shorten_hash_rx.sub(br'\1\2*\3', s)


def repo_rel(path):
    full = os.path.abspath(path)
    # this is only used for printing, so we don't mind if there's
    # no real repo and we might be guessing wrong...
    fullrepo = os.path.abspath(repo(b'', repo_dir=guess_repo()))
    if not fullrepo.endswith(b'/'):
        fullrepo += b'/'
    if full.startswith(fullrepo):
        path = full[len(fullrepo):]
    if path.startswith(b'index-cache/'):
        path = path[len(b'index-cache/'):]
    return shorten_hash(path)


def auto_midx(objdir, hashsize, *, offsets=False):
    with suspend_progress():
        sha256_args = [b'--sha256'] if hashsize == 32 else []
        args = [bup.path.exe(), b'midx', b'--auto', b'--dir', objdir]
        if offsets:
            args += [b'--offsets']
        args += sha256_args
        try:
            rv = subprocess.call(args, stdout=DEVNULL)
        except OSError as e:
            # make sure 'args' gets printed to help with debugging
            add_error('%r: exception: %s' % (args, e))
            raise
        if rv:
            add_error('%r: returned %d' % (args, rv))

        args = [bup.path.exe(), b'bloom', b'--dir', objdir] + sha256_args
        try:
            rv = subprocess.call(args, stdout=DEVNULL)
        except OSError as e:
            # make sure 'args' gets printed to help with debugging
            add_error('%r: exception: %s' % (args, e))
            raise
        if rv:
            add_error('%r: returned %d' % (args, rv))


def mangle_name(name, mode, gitmode):
    """Mangle a file name to present an abstract name for segmented files.
    Mangled file names will have the ".bup" extension added to them. If a
    file's name already ends with ".bup", a ".bupl" extension is added to
    disambiguate normal files from segmented ones.
    """
    if stat.S_ISREG(mode) and not stat.S_ISREG(gitmode):
        assert(stat.S_ISDIR(gitmode))
        return name + b'.bup'
    if name.endswith(b'.bup') or name[:-1].endswith(b'.bup'):
        return name + b'.bupl'
    return name


(BUP_NORMAL, BUP_CHUNKED) = (0,1)
def demangle_name(name, mode):
    """Remove name mangling from a file name, if necessary.

    The return value is a tuple (demangled_filename,mode), where mode is one of
    the following:

    * BUP_NORMAL  : files that should be read as-is from the repository
    * BUP_CHUNKED : files that were chunked and need to be reassembled

    For more information on the name mangling algorithm, see mangle_name()
    """
    if name.endswith(b'.bupl'):
        return (name[:-5], BUP_NORMAL)
    if name.endswith(b'.bup'):
        return (name[:-4], BUP_CHUNKED)
    if name.endswith(b'.bupm'):
        return (name[:-5],
                BUP_CHUNKED if stat.S_ISDIR(mode) else BUP_NORMAL)
    if name.endswith(b'.bupd'): # should be unreachable
        raise ValueError(f'Cannot unmangle *.bupd files: {path_msg(name)}')
    return (name, BUP_NORMAL)


def start_sha1(kind, size):
    assert kind in (b'tree', b'commit', b'blob', b'tag'), kind
    return Sha1(b'%s %d\0' % (kind, size))

def start_sha256(kind, size):
    assert kind in (b'tree', b'commit', b'blob', b'tag'), kind
    return Sha256(b'%s %d\0' % (kind, size))

def start_hash(kind, size, hashsize):
    if hashsize == 32:
        return start_sha256(kind, size)
    assert hashsize == 20
    return start_sha1(kind, size)

def calc_hash(type, content, hashsize):
    """Calculate some content's hash in the Git fashion."""
    if hashsize == 32:
        sum = start_sha256(type, len(content))
    else:
        assert hashsize == 20
        sum = start_sha1(type, len(content))
    sum.update(content)
    return sum.digest()


def shalist_item_sort_key(ent):
    mode = ent[0] # mode, name, oid
    assert isinstance(mode, int), oct(mode)
    if stat.S_ISDIR(mode):
        return ent[1] + b'/'
    return ent[1]


def tree_encode(shalist):
    """Generate a git tree object from (mode,name,hash) tuples."""
    shalist = sorted(shalist, key = shalist_item_sort_key)
    l = []
    for (mode,name,bin) in shalist:
        assert(mode)
        assert(mode+0 == mode)
        assert(name)
        # accept both, we don't know what the repo is
        assert(len(bin) in (20, 32))
        s = b'%o %s\0%s' % (mode,name,bin)
        assert not s.startswith(b'0'), 'git trees do not allow 0-padded octal'
        l.append(s)
    return b''.join(l)


def tree_iter(tree_data, hashsize):
    """Yield (mode, name, hash) for each entry in the git tree_data."""
    ofs = 0
    while ofs < len(tree_data):
        z = tree_data.find(b'\0', ofs)
        assert z > ofs
        mode_end = tree_data.find(b' ', ofs)
        name = tree_data[mode_end+1:z]
        mode = tree_data[ofs:mode_end]
        ofs = z + hashsize + 1
        yield int(mode, 8), name, tree_data[z+1:z+1+hashsize]


def tree_entries(tree_data, hashsize):
    """Return a (mode, name, hash) list for the entries in the git
    tree_data.

    """
    result = []
    ofs = 0
    while ofs < len(tree_data):
        z = tree_data.find(b'\0', ofs)
        assert z > ofs
        mode_end = tree_data.find(b' ', ofs)
        name = tree_data[mode_end+1:z]
        mode = tree_data[ofs:mode_end]
        ent = int(mode, 8), name, tree_data[z+1:z+1+hashsize]
        result.append(ent)
        ofs = z + hashsize + 1
    return result


def find_tree_entry(named, tree_data, hashsize):
    """Return mode, named, hash for the named entry in the git
    tree_data if it exists, or None.

    """
    assert not named.endswith(b'/')
    dirname = named + b'/'
    ofs = 0
    while ofs < len(tree_data):
        z = tree_data.find(b'\0', ofs)
        assert z > ofs
        mode_end = tree_data.find(b' ', ofs)
        name = tree_data[mode_end+1:z]
        # Both until min pylint is new enough
        # pylint: disable=consider-using-in
        # pylint: disable-next=consider-using-in
        if name == named or name == dirname:
            mode = tree_data[ofs:mode_end]
            ent = int(mode, 8), name, tree_data[z+1:z+1+hashsize]
            return ent
        if name > dirname:
            break
        ofs = z + hashsize + 1
    return None


def last_tree_entry(tree_data, hashsize):
    oid_start = len(tree_data) - hashsize
    oid = tree_data[oid_start:]
    last_ent = 0
    z = 0
    while True:
        z = tree_data.find(b'\0', z)
        if z == -1:
            break
        z += hashsize + 1
        if z < len(tree_data):
            last_ent = z
    mode_end = tree_data.find(b' ', last_ent)
    assert mode_end > 0
    mode = tree_data[last_ent:mode_end]
    name = tree_data[mode_end+1:oid_start-1]
    return int(mode, 8), name, oid


def _encode_packobj(type, content, compression_level=1):
    if compression_level not in range(-1, 10):
        raise ValueError('invalid compression level %s' % compression_level)
    szout = b''
    sz = len(content)
    szbits = (sz & 0x0f) | (_typemap[type]<<4)
    sz >>= 4
    while 1:
        if sz: szbits |= 0x80
        szout += szbits.to_bytes(1, 'big')
        if not sz:
            break
        szbits = sz & 0x7f
        sz >>= 7
    z = zlib.compressobj(compression_level)
    return szout, z.compress(content), z.flush()


def _decode_packobj(buf):
    assert(buf)
    c = buf[0]
    type = _typermap[(c & 0x70) >> 4]
    sz = c & 0x0f
    shift = 4
    i = 0
    while c & 0x80:
        i += 1
        c = buf[i]
        sz |= (c & 0x7f) << shift
        shift += 7
        if not (c & 0x80):
            break
    return (type, zlib.decompress(buf[i+1:]))


class PackIdx:

    def __init__(self):
        self.name = None
        self.fanout = b''
        self.hashsize = 20

    @notimplemented
    def _ofs_from_idx(self, idx): pass

    @notimplemented
    def _idx_to_hash(self, idx): pass

    def find_offset(self, hash):
        """Get the offset of an object inside the index file."""
        idx = self._idx_from_hash(hash)
        if idx is not None:
            return self._ofs_from_idx(idx)
        return None

    def exists(self, hash, want_source=False, want_offset=False,
               want_crc=False):
        """Return an ObjectLocation if the object exists in this
           index, otherwise None."""
        if not hash:
            return None
        idx = self._idx_from_hash(hash)
        if idx is not None:
            if want_source or want_offset or want_crc:
                ret = ObjectLocation(None, None, None)
                if want_source:
                    ret.pack = os.path.basename(self.name)
                if want_offset:
                    ret.offset = self._ofs_from_idx(idx)
                if want_crc:
                    ret.crc = self._crc_from_idx(idx)
                return ret
            return OBJECT_EXISTS
        return None

    def _idx_from_hash(self, hash):
        global _total_searches, _total_steps
        _total_searches += 1
        assert len(hash) == self.hashsize
        b1 = hash[0]
        start = self.fanout[b1-1] # range -1..254
        end = self.fanout[b1] # range 0..255
        want = hash
        _total_steps += 1  # lookup table is a step
        while start < end:
            _total_steps += 1
            mid = start + (end - start) // 2
            v = self._idx_to_hash(mid)
            if v < want:
                start = mid+1
            elif v > want:
                end = mid
            else: # got it!
                return mid
        return None

    @notimplemented
    # pylint: disable-next=unused-argument
    def _crc_from_idx(self, idx):
        # should return the raw CRC value (as integer)
        return None


class PackIdxV1(PackIdx):
    """Object representation of a Git pack index (version 1) file."""
    def __init__(self, filename, f):
        super().__init__()
        self.closed = False
        self.name = filename
        self.idxnames = [self.name]
        self.map = mmap_read(f)
        # Min size for 'L' is 4, which is sufficient for struct's '!I'
        self.fanout = array('L', struct.unpack('!256I', self.map))
        self.fanout.append(0)  # entry "-1"
        self.nsha = self.fanout[255]
        self.sha_ofs = 256 * 4
        # Avoid slicing shatable for individual hashes (very high overhead)
        assert self.nsha
        self.shatable = \
            memoryview(self.map)[self.sha_ofs:self.sha_ofs + self.nsha * 24]

    def __enter__(self): return self
    def __exit__(self, type, value, traceback): self.close()

    def __len__(self):
        return self.nsha

    def _ofs_from_idx(self, idx):
        if idx >= self.nsha or idx < 0:
            raise IndexError('invalid pack index index %d' % idx)
        ofs = self.sha_ofs + idx * 24
        return struct.unpack_from('!I', self.map, offset=ofs)[0]

    def _idx_to_hash(self, idx):
        if idx >= self.nsha or idx < 0:
            raise IndexError('invalid pack index index %d' % idx)
        ofs = self.sha_ofs + idx * 24 + 4
        return self.map[ofs : ofs + 20]

    def __iter__(self):
        start = self.sha_ofs + 4
        for ofs in range(start, start + 24 * self.nsha, 24):
            yield self.map[ofs : ofs + 20]

    def oid_offsets_and_idxs(self):
        end = self.sha_ofs + self.nsha * 24
        for i, ofs in enumerate(range(self.sha_ofs, end, 24)):
            yield struct.unpack_from('!I', self.map, offset=ofs)[0], i

    def close(self):
        self.closed = True
        if self.map is not None:
            self.shatable = None
            self.map.close()
            self.map = None

    def __del__(self):
        assert self.closed


class PackIdxV2(PackIdx):
    """Object representation of a Git pack index (version 2) file."""
    def __init__(self, filename, f, hashsize):
        super().__init__()
        self.closed = False
        self.name = filename
        self.idxnames = [self.name]
        self.map = mmap_read(f)
        assert self.map[0:8] == b'\377tOc\0\0\0\2'
        # Min size for 'L' is 4, which is sufficient for struct's '!I'
        self.fanout = array('L', struct.unpack_from('!256I', self.map, offset=8))
        self.fanout.append(0)
        self.nsha = self.fanout[255]
        assert hashsize in (20, 32)
        self.hashsize = hashsize
        self.sha_ofs = 8 + 256*4
        self.crctable_ofs = self.sha_ofs + self.nsha * self.hashsize
        self.ofstable_ofs = self.crctable_ofs + self.nsha * 4
        self.ofs64table_ofs = self.ofstable_ofs + self.nsha * 4
        # Avoid slicing this for individual hashes (very high overhead)
        assert self.nsha
        self.shatable = \
            memoryview(self.map)[self.sha_ofs:self.sha_ofs + self.nsha * self.hashsize]


    def __enter__(self): return self
    def __exit__(self, type, value, traceback): self.close()

    def __len__(self):
        return int(self.nsha)  # int() from long for python 2

    def _oid_ofs_from_ofs32_ofs(self, ofs32_ofs):
        ofs32 = struct.unpack_from('!I', self.map, offset=ofs32_ofs)[0]
        if ofs32 & 0x80000000:
            ofs64_i = ofs32 & 0x7fffffff
            ofs64_ofs = self.ofs64table_ofs + ofs64_i * 8
            return struct.unpack_from('!Q', self.map, offset=ofs64_ofs)[0]
        return ofs32

    def _ofs_from_idx(self, idx):
        if idx >= self.nsha or idx < 0:
            raise IndexError('invalid pack index index %d' % idx)
        ofs32_ofs = self.ofstable_ofs + idx * 4
        return self._oid_ofs_from_ofs32_ofs(ofs32_ofs)

    def _crc_from_idx(self, idx):
        if idx >= self.nsha or idx < 0:
            raise IndexError('invalid pack index index %d' % idx)
        crc_ofs = self.crctable_ofs + idx * 4
        return struct.unpack_from('!I', self.map, offset=crc_ofs)[0]

    def _idx_to_hash(self, idx):
        if idx >= self.nsha or idx < 0:
            raise IndexError('invalid pack index index %d' % idx)
        ofs = self.sha_ofs + idx * self.hashsize
        val = self.map[ofs : ofs + self.hashsize]
        return val

    def __iter__(self):
        start = self.sha_ofs
        for ofs in range(start, start + self.hashsize * self.nsha, self.hashsize):
            yield self.map[ofs : ofs + self.hashsize]

    def close(self):
        self.closed = True
        if self.map is not None:
            self.shatable = None
            self.map.close()
            self.map = None

    def oid_offsets_and_idxs(self):
        end = self.ofstable_ofs + self.nsha * 4
        for i, ofs32_ofs in enumerate(range(self.ofstable_ofs, end, 4)):
            yield self._oid_ofs_from_ofs32_ofs(ofs32_ofs), i

    def __del__(self):
        assert self.closed


_mpi_count = 0
class PackIdxList:
    def __init__(self, dir, hashsize, ignore_midx=False):
        global _mpi_count
        self.open = False # for __del__
        # Q: was this also intended to prevent opening multiple repos?
        assert(_mpi_count == 0) # these things suck tons of VM; don't waste it
        _mpi_count += 1
        self.open = True
        assert hashsize in (20, 32)
        self.dir = dir
        self.hashsize = hashsize
        self.packs = []
        self.do_bloom = False
        self.bloom = None
        self.ignore_midx = ignore_midx
        try:
            self.refresh()
        except BaseException as ex:
            self.close()
            raise ex

    def close(self):
        global _mpi_count
        if not self.open:
            assert _mpi_count == 0
            return
        _mpi_count -= 1
        assert _mpi_count == 0
        self.bloom, tmp_bloom = None, self.bloom
        self.packs, tmp_packs = None, self.packs
        self.open = False
        with ExitStack() as stack:
            for pack in tmp_packs:
                stack.enter_context(pack)
            if tmp_bloom:
                tmp_bloom.close()

    def __enter__(self): return self
    def __exit__(self, type, value, traceback): self.close()
    def __del__(self): assert not self.open

    def __iter__(self):
        return iter(idxmerge(self.packs))

    def __len__(self):
        return sum(len(pack) for pack in self.packs)

    def exists(self, hash, want_source=False, want_offset=False,
               want_crc=False):
        """Return an ObjectLocation if the object exists in this
           index, otherwise None."""
        global _total_searches
        _total_searches += 1
        if self.do_bloom and self.bloom:
            if self.bloom.exists(hash):
                self.do_bloom = False
            else:
                _total_searches -= 1  # was counted by bloom
                return None
        for i, p in enumerate(self.packs):
            get_src = want_source
            get_ofs = want_offset
            get_crc = want_crc
            if isinstance(p, midx.PackMidx) and (want_offset or want_crc):
                # midx reports unknown offsets and CRC bytes as
                # None, so get the source pack and look them up in
                # its idx instead when needed
                get_src = True
                get_ofs = want_offset
                get_crc = want_crc
            _total_searches -= 1  # will be incremented by sub-pack
            ret = p.exists(hash, want_source=get_src, want_offset=get_ofs,
                           want_crc=get_crc)
            if ret:
                # reorder so most recently used packs are searched first
                self.packs = [p] + self.packs[:i] + self.packs[i+1:]
                if (want_offset and ret.offset is None) or \
                   (want_crc and ret.crc is None):
                    with open_idx(os.path.join(self.dir, ret.pack),
                                  self.hashsize) as np:
                        ret = np.exists(hash, want_source=want_source,
                                        want_offset=want_offset,
                                        want_crc=want_crc)
                    assert ret
                return ret
        self.do_bloom = True
        return None

    def close_temps(self):
        '''
        Close all the temporary files (bloom/midx) so that you can safely call
        auto_midx() without potentially deleting files that are open/mapped.
        Note that you should call refresh() again afterwards to reload any new
        ones, otherwise performance will suffer.
        '''
        if self.bloom is not None:
            self.bloom.close()
            self.bloom = None
        for ix in list(self.packs):
            if not isinstance(ix, midx.PackMidx):
                continue
            ix.close()
            self.packs.remove(ix)

    def refresh(self, skip_midx = False):
        """Refresh the index list.
        This method verifies if .midx files were superseded (e.g. all of its
        contents are in another, bigger .midx file) and removes the superseded
        files.

        If skip_midx is True, all work on .midx files will be skipped and .midx
        files will be removed from the list.

        The instance variable 'ignore_midx' can force this function to
        always act as if skip_midx was True.
        """
        if self.bloom is not None:
            self.bloom.close()
        self.bloom = None # Always reopen the bloom as it may have been relaced
        self.do_bloom = False
        skip_midx = skip_midx or self.ignore_midx
        d = dict((p.name, p) for p in self.packs
                 if not skip_midx or not isinstance(p, midx.PackMidx))
        if os.path.exists(self.dir):
            if not skip_midx:
                midxl = []
                midxes = set(glob.glob(os.path.join(self.dir, b'*.midx')))
                # remove any *.midx files from our list that no longer exist
                for ix in list(d.values()):
                    if not isinstance(ix, midx.PackMidx):
                        continue
                    if ix.name in midxes:
                        continue
                    # remove the midx
                    del d[ix.name]
                    ix.close()
                    self.packs.remove(ix)
                for ix in self.packs:
                    if isinstance(ix, midx.PackMidx):
                        for name in ix.idxnames:
                            d[os.path.join(self.dir, name)] = ix
                for full in midxes:
                    if not d.get(full):
                        mx, missing = None, None
                        try:
                            mx = open_midx(full, ignore_missing=False)
                        except midx.MissingIdxs as ex:
                            missing = ex.paths
                        if not missing:
                            if mx: midxl.append(mx)
                        else:
                            mxf = os.path.split(full)[1]
                            for n in missing:
                                log(('warning: index %s missing\n'
                                     '  used by %s\n')
                                    % (path_msg(n), path_msg(mxf)))
                            unlink(full)
                midxl.sort(key=lambda ix:
                           (-len(ix), -xstat.stat(ix.name).st_mtime_ns))
                for ix in midxl:
                    any_needed = False
                    for sub in ix.idxnames:
                        found = d.get(os.path.join(self.dir, sub))
                        if not found or isinstance(found, PackIdx):
                            # doesn't exist, or exists but not in a midx
                            any_needed = True
                            break
                    if any_needed:
                        d[ix.name] = ix
                        for name in ix.idxnames:
                            d[os.path.join(self.dir, name)] = ix
                    else:
                        debug1('midx: removing redundant: %s\n'
                               % path_msg(os.path.basename(ix.name)))
                        ix.close()
                        unlink(ix.name)
            for full in glob.glob(os.path.join(self.dir, b'*.idx')):
                if not d.get(full):
                    try:
                        ix = open_idx(full, self.hashsize)
                    except GitError as e:
                        add_error(e)
                        continue
                    d[full] = ix
            bfull = os.path.join(self.dir, b'bup.bloom')
            new_packs = set(d.values())
            for p in self.packs:
                if not p in new_packs:
                    p.close()
            new_packs = list(new_packs)
            new_packs.sort(reverse=True, key=len)
            self.packs = new_packs
            if self.bloom is None:
                try:
                    self.bloom = BloomReader(bfull)
                except BloomNotFound:
                    pass
                except BloomInvalid as ex:
                    log(f'warning: {str(ex)}\n')
            try:
                if self.bloom and len(self.bloom) >= len(self):
                    self.do_bloom = True
                else:
                    if self.bloom:
                        self.bloom, bloom_tmp = None, self.bloom
                        bloom_tmp.close()
            except BaseException:
                if self.bloom:
                    self.bloom.close()
                raise

        debug1('PackIdxList: using %d index%s.\n'
            % (len(self.packs), len(self.packs)!=1 and 'es' or ''))


_pack_idx_name_rx = re.compile(br'pack-([0-9a-f]+)\.idx$')


def open_idx(filename, hashsize):
    if not filename.endswith(b'.idx'): # why is this enforced *here*?
        raise GitError('pack idx filenames must end with .idx')
    m = _pack_idx_name_rx.search(os.path.basename(filename))
    if m and len(m.group(1)) != 2 * hashsize:
        raise GitError(f"pack filename {path_msg(filename)} doesn't match hashsize {hashsize}")
    f = open(filename, 'rb') # pylint: disable=consider-using-with
    with ExitStack() as contexts:
        contexts.enter_context(f)
        header = f.read(8)
        if header[0:4] == b'\377tOc':
            version = struct.unpack('!I', header[4:8])[0]
            if version == 2:
                contexts.pop_all()
                return PackIdxV2(filename, f, hashsize)
            raise GitError('%s: expected idx file version 2, got %d'
                           % (path_msg(filename), version))
        if len(header) == 8 and header[0:4] < b'\377tOc':
            if hashsize != 20:
                raise GitError(f'{path_msg(filename)}: idx v1 cannot be sha256')
            contexts.pop_all()
            return PackIdxV1(filename, f)
        raise GitError('%s: unrecognized idx file header'
                       % path_msg(filename))


def open_object_idx(filename, hashsize):
    if filename.endswith(b'.idx'):
        return open_idx(filename, hashsize)
    if filename.endswith(b'.midx'):
        ix = open_midx(filename)
        if ix and ix.hashsize != hashsize:
            ix.close()
            raise GitError(f'{path_msg(filename)} hashsize mismatch: {ix.hashsize} != {hashsize}')
        return ix
    raise GitError('pack index filenames must end with .idx or .midx')


def idxmerge(idxlist, final_progress=True):
    """Generate a list of all the objects reachable in a PackIdxList."""
    def pfunc(count, total):
        qprogress('Reading indexes: %.2f%% (%d/%d)\r'
                  % (count*100.0/total, count, total))
    def pfinal(count, total):
        if final_progress:
            progress('Reading indexes: %.2f%% (%d/%d), done.\n'
                     % (100, count, total))
    return merge_iter(idxlist, 10024, pfunc, pfinal)


# del/exit/close/etc. wrt parent/child?

class LocalPackStore():

    def __init__(self, *, repo_dir, allow_duplicates=False,
                 on_pack_finish=None, run_midx=True, hashsize):
        """When allow_duplicates is false, (at some cost) avoid
        writing duplicates of objects that already in the repository.

        """
        self._closed = False
        self._file = None
        self._idx = None
        self._deduplicate_writes = not allow_duplicates
        self._obj_count = 0
        self._objcache = None
        self._on_pack_finish = on_pack_finish
        self._parentfd = None
        self._repo_dir = repo_dir
        self._run_midx=run_midx
        self._tmpdir = None
        assert hashsize in (20, 32)
        self.hashsize = hashsize

    def __del__(self): assert self._closed

    def exists(self, oid, want_source=False):
        """Return a true value if the oid is found in the object
        cache. When want_source is true, return the source if
        available.

        """
        if self._objcache is None:
            self._objcache = \
                PackIdxList(repo(b'objects/pack', repo_dir=self._repo_dir),
                            self.hashsize)
        return self._objcache.exists(oid, want_source=want_source)

    def _open(self):
        if not self._file:
            with ExitStack() as err_stack:
                objdir = os.path.join(self._repo_dir, b'objects')
                self._tmpdir = err_stack.enter_context(temp_dir(dir=objdir, prefix=b'pack-tmp-'))
                self._file = err_stack.enter_context(open(self._tmpdir + b'/pack', 'w+b'))
                self._parentfd = err_stack.enter_context(finalized(os.open(objdir, os.O_RDONLY),
                                                                   os.close))
                self._file.write(b'PACK\0\0\0\2\0\0\0\0')
                self._idx = PackIdxV2Writer(hashsize=self.hashsize)
                err_stack.pop_all()

    def _update_idx(self, sha, crc, size):
        assert(sha)
        if self._idx:
            self._idx.add(sha, crc, self._file.tell() - size)

    def write(self, datalist, sha):
        self._open()
        f = self._file
        # in case we get interrupted (eg. KeyboardInterrupt), it's best if
        # the file never has a *partial* blob.  So let's make sure it's
        # all-or-nothing.  (The blob shouldn't be very big anyway, thanks
        # to our hashsplit algorithm.)  f.write() does its own buffering,
        # but that's okay because we'll flush it in _end().
        oneblob = b''.join(datalist)
        try:
            f.write(oneblob)
        except IOError as e:
            raise GitError(e) from e
        nw = len(oneblob)
        crc = zlib.crc32(oneblob) & 0xffffffff
        self._update_idx(sha, crc, nw)
        self._obj_count += 1
        return nw, crc

    def finish_pack(self, *, abort=False):
        # Ignores run_midx during abort
        self._tmpdir, tmpdir = None, self._tmpdir
        self._parentfd, pfd, = None, self._parentfd
        self._file, f = None, self._file
        self._idx, idx = None, self._idx
        try:
            with nullcontext_if_not(self._objcache), \
                 finalized(pfd, lambda x: x is not None and os.close(x)), \
                 nullcontext_if_not(f):
                if abort or not f:
                    return None

                # update object count
                f.seek(8)
                cp = struct.pack('!i', self._obj_count)
                assert len(cp) == 4
                f.write(cp)

                # calculate the pack sha1sum
                f.seek(0)
                if self.hashsize == 32:
                    sum = Sha256()
                else:
                    sum = Sha1()
                for b in chunkyreader(f):
                    sum.update(b)
                packbin = sum.digest()
                f.write(packbin)
                f.flush()
                fsync(f.fileno())
                f.close()

                idx.write(tmpdir + b'/idx', packbin)
                nameprefix = os.path.join(self._repo_dir,
                                          b'objects/pack/pack-' +  hexlify(packbin))
                os.rename(tmpdir + b'/pack', nameprefix + b'.pack')
                os.rename(tmpdir + b'/idx', nameprefix + b'.idx')
                fsync(pfd)
                if self._on_pack_finish:
                    self._on_pack_finish(nameprefix)
                if self._run_midx:
                    auto_midx(os.path.join(self._repo_dir, b'objects/pack'),
                              self.hashsize)
                return nameprefix
        finally:
            self._obj_count = 0
            self._objcache = None # last -- some code above depends on it
            if tmpdir:
                rmtree(tmpdir)

    def abort(self):
        self._closed = True
        self.finish_pack(abort=True)

    def close(self):
        self._closed = True
        return self.finish_pack()


# bup-gc assumes that it can disable all PackWriter activities
# (bloom/midx/cache) via the constructor and close() arguments.


class PackWriter:
    """Write Git objects to pack files."""

    def __init__(self, *, store, compression_level=None,
                 max_pack_size=None, max_pack_objects=None):
        self._byte_count = 0
        self._obj_count = 0
        self._store = store
        self._hashsize = store.hashsize
        self._pending_oids = set()
        if compression_level is None:
            compression_level = 1
        self.compression_level = compression_level
        self.max_pack_size = max_pack_size or 1000 * 1000 * 1000
        # cache memory usage is about 83 bytes per object
        self.max_pack_objects = max_pack_objects if max_pack_objects \
                                else max(1, self.max_pack_size // 5000)

    def __enter__(self): return self
    def __exit__(self, type, value, traceback): self.close()

    def byte_count(self): return self._byte_count
    def object_count(self): return self._obj_count

    def _write(self, sha, type, content):
        if verbose:
            log('>')
        assert sha
        encoded = _encode_packobj(type, content, self.compression_level)
        size, crc_ = self._store.write(encoded, sha=sha)
        exp_size = sum(len(x) for x in encoded)
        assert exp_size == size, f'unexpected: {exp_size} != {size} {crc_}'
        self._byte_count += exp_size
        self._obj_count += 1
        if self._byte_count >= self.max_pack_size \
           or self._obj_count >= self.max_pack_objects:
            self.breakpoint()
        return sha

    def exists(self, oid, want_source=False):
        """Return non-empty if an object is found in the object cache."""
        return oid in self._pending_oids \
            or self._store.exists(oid, want_source=want_source)

    def just_write(self, sha, type, content):
        """Write an object to the pack file without deduplication."""
        self._write(sha, type, content)
        self._pending_oids.add(sha)

    def maybe_write(self, type, content):
        """Write an object to the pack file if not present and return its id."""
        sha = calc_hash(type, content, self._hashsize)
        if not self.exists(sha):
            self._write(sha, type, content)
            self._pending_oids.add(sha)
        return sha

    def new_blob(self, blob):
        """Create a blob object in the pack with the supplied content."""
        return self.maybe_write(b'blob', blob)

    def new_tree(self, shalist):
        """Create a tree object in the pack."""
        content = tree_encode(shalist)
        return self.maybe_write(b'tree', content)

    def new_commit(self, tree, parent,
                   author, adate_sec, adate_tz,
                   committer, cdate_sec, cdate_tz,
                   msg):
        """Create a commit object in the pack.  The date_sec values
        must be epoch-seconds, and if a tz is None, the local timezone
        is assumed. Return the commit oid.

        """
        content = create_commit_blob(tree, parent,
                                     author, adate_sec, adate_tz,
                                     committer, cdate_sec, cdate_tz,
                                     msg)
        return self.maybe_write(b'commit', content)

    def abort(self):
        """Remove the pack file from disk."""
        self._store.abort()

    def breakpoint(self):
        """Clear byte and object counts and return the last processed id."""
        result = self._store.finish_pack()
        self._byte_count = self._obj_count = 0
        return result

    def close(self):
        """Close the pack file and move it to its definitive path."""
        return self._store.close()


class PackIdxV2Writer:
    def __init__(self, hashsize):
        self.idx = [[] for i in range(256)]
        self.count = 0
        assert hashsize in (20, 32)
        self._hashsize = hashsize

    def add(self, sha, crc, offs):
        assert(sha)
        assert len(sha) == self._hashsize
        self.count += 1
        self.idx[sha[0]].append((sha, crc, offs))

    def write(self, filename, packbin):
        ofs64_count = 0
        for section in self.idx:
            for entry in section:
                if entry[2] >= 2**31:
                    ofs64_count += 1

        # Length: header + fan-out + shas-and-crcs + overflow-offsets
        entrysize = self._hashsize + 8
        index_len = 8 + (4 * 256) + (entrysize * self.count) + (8 * ofs64_count)
        idx_map = None
        with open(filename, 'w+b') as idx_f:
            idx_f.truncate(index_len)
            fsync(idx_f.fileno())
            idx_map = mmap_readwrite(idx_f, close=False)
            try:
                if self._hashsize == 32:
                    count = _helpers.write_idx_sha256(filename, idx_map,
                                                      self.idx, self.count)
                else:
                    count = _helpers.write_idx(filename, idx_map, self.idx,
                                               self.count)
                assert(count == self.count)
                idx_map.flush()
            finally:
                idx_map.close()

        with open(filename, 'a+b') as idx_f:
            idx_f.write(packbin)
            idx_f.seek(0)
            if self._hashsize == 32:
                idx_sum = Sha256()
            else:
                idx_sum = Sha1()
            b = idx_f.read(8 + 4*256)
            idx_sum.update(b)

            for b in chunkyreader(idx_f, self._hashsize * self.count):
                idx_sum.update(b)

            for b in chunkyreader(idx_f):
                idx_sum.update(b)
            idx_f.write(idx_sum.digest())
            fsync(idx_f.fileno())


def list_refs(patterns=None, repo_dir=None,
              limit_to_heads=False, limit_to_tags=False):
    """Yield (refname, hash) tuples for all repository refs unless
    patterns are specified.  In that case, only include tuples for
    refs matching those patterns (cf. git-show-ref(1)).  The limits
    restrict the result items to refs/heads or refs/tags.  If both
    limits are specified, items from both sources will be included.

    """
    argv = [b'git', b'show-ref']
    if limit_to_heads:
        argv.append(b'--heads')
    if limit_to_tags:
        argv.append(b'--tags')
    argv.append(b'--')
    if patterns:
        argv.extend(patterns)
    cp = subprocess.run(argv, env=_gitenv(repo_dir), stdout=subprocess.PIPE)
    if cp.returncode:
        assert not cp.stdout
    out = cp.stdout.strip()
    if out:
        for d in out.split(b'\n'):
            sha, name = d.split(b' ', 1)
            yield name, unhexlify(sha)


def read_ref(refname, repo_dir = None):
    """Get the commit id of the most recent commit made on a given ref."""
    refs = list_refs(patterns=[refname], repo_dir=repo_dir, limit_to_heads=True)
    l = tuple(islice(refs, 2))
    if l:
        assert(len(l) == 1)
        return l[0][1]
    return None


def rev_list_invocation(ref_or_refs, format=None):
    if isinstance(ref_or_refs, bytes):
        refs = (ref_or_refs,)
    else:
        refs = ref_or_refs
    argv = [b'git', b'rev-list']

    if format:
        argv.append(b'--pretty=format:' + format)
    for ref in refs:
        assert not ref.startswith(b'-')
        argv.append(ref)
    argv.append(b'--')
    return argv


def rev_list(ref_or_refs, parse=None, format=None, repo_dir=None):
    """Yield information about commits as per "git rev-list".  If a format
    is not provided, yield one hex hash at a time.  If a format is
    provided, pass it to rev-list and call parse(git_stdout) for each
    commit with the stream positioned just after the rev-list "commit
    HASH" header line.  When a format is provided yield (oidx,
    parse(git_stdout)) for each commit.

    """
    assert bool(parse) == bool(format)
    with stopped(Popen(rev_list_invocation(ref_or_refs, format=format),
                       env=_gitenv(repo_dir), stdout=subprocess.PIPE),
                 timeout=1) as p:
        if not format:
            for line in p.stdout:
                yield line.strip()
        else:
            line = p.stdout.readline()
            while line:
                s = line.strip()
                if not s.startswith(b'commit '):
                    raise Exception('unexpected line ' + repr(s))
                s = s[7:]
                # accept both, we don't know what the repo is
                assert len(s) in (40, 64)
                yield s, parse(p.stdout)
                line = p.stdout.readline()

        rv = p.wait()  # not fatal
        if rv:
            raise GitError('git rev-list returned error %d' % rv)


def rev_parse(committish, repo_dir=None):
    """Resolve the full hash for 'committish', if it exists.

    Should be roughly equivalent to 'git rev-parse'.

    Returns the hex value of the hash if it is found, None if 'committish' does
    not correspond to anything.
    """
    head = read_ref(committish, repo_dir=repo_dir)
    if head:
        debug2(f'resolved from ref: commit = {head.hex()}\n')
        return head

    if len(committish) in (40, 64):
        try:
            hash = unhexlify(committish)
        except TypeError:
            return None

        with PackIdxList(repo(b'objects/pack', repo_dir=repo_dir),
                         len(hash)) as pl:
            if pl.exists(hash):
                return hash

    return None


def update_ref(refname, newval, oldval, repo_dir=None, force=False):
    """Update a repository reference.

    With force=True, don't care about the previous ref (oldval);
    with force=False oldval must be either a sha1 or None (for an
    entirely new branch)
    """
    if force:
        assert oldval is None
        oldarg = []
    elif not oldval:
        oldarg = [b'']
    else:
        oldarg = [hexlify(oldval)]
    assert refname.startswith(b'refs/heads/') \
        or refname.startswith(b'refs/tags/')
    cmd = [b'git', b'update-ref', refname, hexlify(newval)] + oldarg
    cp = subprocess.run(cmd, env=_gitenv(repo_dir))
    if cp.returncode != 0:
        _raise_git_cmd_error(cmd, cp.returncode)


def delete_ref(refname, oldvalue=None, repo_dir=None):
    """Delete a repository reference (see git update-ref(1))."""
    assert refname.startswith(b'refs/')
    oldvalue = [] if not oldvalue else [oldvalue]
    cmd = [b'git', b'update-ref', b'-d', refname] + oldvalue
    cp = subprocess.run(cmd, env=_gitenv(repo_dir))
    if cp.returncode != 0:
        _raise_git_cmd_error(cmd, cp.returncode)


def guess_repo():
    """Return BUP_DIR when it is set, or ~/.bup.
    Usually, if you are interacting with a bup repository, you would
    not be calling this function but using check_repo_or_die().

    """
    return bup.path.defaultrepo()


def init_repo(path=None, objectformat='sha1'):
    """Create the Git bare repository for bup in a given path."""
    repodir = path or guess_repo()
    d = repo(repo_dir=repodir)  # appends a / to the path
    parent = os.path.dirname(os.path.dirname(d))
    if parent and not os.path.exists(parent):
        raise GitError('parent directory "%s" does not exist\n'
                       % path_msg(parent))
    if os.path.exists(d) and not os.path.isdir(os.path.join(d, b'.')):
        raise GitError('"%s" exists but is not a directory\n' % path_msg(d))
    # This is how git detects existing repos
    refresh = os.path.exists(os.path.join(d, b'HEAD'))
    cmd = (b'git', b'--bare',
           # arbitrary default branch name to suppress git msg.
           b'-c', b'init.defaultBranch=main', b'init')
    if objectformat != 'sha1':
        if not git_sha256_supported():
            raise GitError('must have at least git 2.29 for sha256')
        cmd += (b'--object-format', objectformat.encode())
    cp = subprocess.run(cmd, stdout=sys.stderr, env=_gitenv(repodir))
    if cp.returncode != 0:
        _raise_git_cmd_error(cmd, cp.returncode)

    cfg = os.path.join(d, b'config')
    def get_config(*arg, **kwargs):
        return git_config_get(cfg, *arg, **kwargs)
    def set_config(opt, val):
        cp = run([b'git', b'config', opt, val], stdout=stderr, env=_gitenv(repodir))
        if cp.returncode:
            raise GitError(f'git config {opt} {val} exited with {cp.returncode}')

    # Always set the indexVersion so bup works with any git version
    if refresh:
        if get_config(b'bup.repo.id') is None:
            set_config(b'bup.repo.id', make_repo_id())
        if get_config(b'pack.indexVersion', opttype='int') != 2:
            set_config(b'pack.indexVersion', b'2')
    else: # "no repo" (see above), reestablish defaults (as git does)
        set_config(b'bup.repo.id', make_repo_id())
        set_config(b'core.logAllRefUpdates', b'true') # enable the reflog
        set_config(b'pack.indexVersion', b'2')


def establish_default_repo(path=None, *, must_exist=False):
    """If path (defaults to guess_repo()) is valid, make it the
    default repository and return True.  If path isn't valid (because
    it doesn't exist or doesn't appear to be a repository), either
    exit() with an error status if must_exist is true or return False.

    """
    def maybe_exit(status, msg):
        if must_exist:
            log(f'error: {msg}')
            sys.exit(status)
        return False
    repodir = path or guess_repo()
    top = repo(repo_dir=repodir)
    try:
        if stat.S_ISDIR(os.stat(top + b'/objects/pack').st_mode):
            return True
        return maybe_exit(14, f'{path_msg(top)} is not a repository\n')
    except NotADirectoryError:
        return maybe_exit(14, f'{path_msg(top)} is not a repository\n')
    except FileNotFoundError:
        pass
    try:
        os.stat(top)
    except NotADirectoryError:
        return maybe_exit(15, f'{path_msg(top)} is not a repository\n')
    except FileNotFoundError:
        return maybe_exit(15, f'{path_msg(top)} is missing (see "bup help init")\n')
    return maybe_exit(15, f'{path_msg(top)} is not a repository\n')


def check_repo_or_die(path):
    """Equivalent to git.establish_default_repo(path, must_exist=True)."""
    establish_default_repo(path, must_exist=True)


def is_suitable_git(ver_str):
    if not ver_str.startswith(b'git version '):
        return 'unrecognized'
    ver_str = ver_str[len(b'git version '):]
    if ver_str.startswith(b'0.'):
        return 'insufficient'
    if ver_str.startswith(b'1.'):
        if re.match(br'1\.[01234567]rc', ver_str):
            return 'insufficient'
        if re.match(br'1\.[0123456]\.', ver_str):
            return 'insufficient'
        if re.match(br'1\.7\.[01]($|\.)', ver_str):
            return 'insufficient'
        if re.match(br'1\.7\.2-rc', ver_str):
            return 'insufficient'
        return 'suitable'
    if re.match(br'[0-9]+(\.|$)?', ver_str):
        return 'suitable'
    sys.exit(13)

_git_great = None

def require_suitable_git(ver_str=None):
    """Raise GitError if the version of git isn't suitable.

    Rely on ver_str when provided, rather than invoking the git in the
    path.

    """
    global _git_great
    if _git_great is not None:
        return
    if environ.get(b'BUP_GIT_VERSION_IS_FINE', b'').lower() \
       in (b'yes', b'true', b'1'):
        _git_great = True
        return
    if not ver_str:
        cp = run((b'git', b'--version'), stdout=PIPE)
        if cp.returncode != 0:
            raise GitError(f'"git --version" failed (status {cp.returncode})')
        ver_str = cp.stdout
    status = is_suitable_git(ver_str)
    if status == 'unrecognized':
        raise GitError('Unexpected git --version output: %r' % ver_str)
    if status == 'insufficient':
        log('error: git version must be at least 1.7.2\n')
        sys.exit(EXIT_FAILURE)
    if status == 'suitable':
        _git_great = True
        return
    assert False


def git_sha256_supported(ver_str=None):
    if ver_str is None:
        cp = run((b'git', b'--version'), stdout=PIPE)
        if cp.returncode != 0:
            raise GitError(f'"git --version" failed (status {cp.returncode})')
        ver_str = cp.stdout
    m = re.match(br'git version (\d+)\.(\d+)', ver_str)
    if not m:
        raise GitError('Unexpected git --version output: %r' % ver_str)
    return (int(m.group(1)), int(m.group(2))) >= (2, 29)


class _CatPipe:
    """Link to 'git cat-file' that is used to retrieve blob data."""
    def __init__(self, repo_dir):
        require_suitable_git()
        self.repo_dir = repo_dir
        self.p = self.pcheck = self.inprogress = None

        # probe for cat-file --batch-command
        cp = subprocess.run([b'git', b'cat-file', b'--batch-command'],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=_gitenv(self.repo_dir))
        self.have_batch_command = cp.returncode == 0

    def close(self, wait=False):
        self.p, p = None, self.p
        self.pcheck, pcheck = None, self.pcheck
        self.inprogress = None
        if p:
            try:
                p.stdout.close()
            finally:
                p.stdin.close()
        if pcheck and pcheck != p:
            try:
                pcheck.stdout.close()
            finally:
                pcheck.stdin.close()
        if wait:
            if p: p.wait()
            if pcheck: pcheck.wait()
            if p and p.returncode:
                return p.returncode
            if pcheck and pcheck.returncode:
                return pcheck.returncode
            return 0
        return None

    def restart(self):
        self.close()
        # pylint: disable-next=consider-using-with
        self.p = subprocess.Popen([b'git', b'cat-file',
                                  b'--batch-command' if self.have_batch_command else b'--batch'],
                                  stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,
                                  close_fds = True,
                                  bufsize = 4096,
                                  env=_gitenv(self.repo_dir))

    def _open_check(self):
        if self.pcheck is not None: return
        if self.have_batch_command:
            self.pcheck = self.p
            return
        # pylint: disable-next=consider-using-with
        self.pcheck = subprocess.Popen([b'git', b'cat-file', b'--batch-check'],
                                       stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE,
                                       close_fds = True,
                                       bufsize = 4096,
                                       env=_gitenv(self.repo_dir))

    def get(self, ref, include_data=True):
        """Return (oidx, type, size, data_iterator).  When
        include_data is true, the data_iterator will be None.  When
        the ref is missing, all elements will be None.

        """
        if not self.p or self.p.poll() is not None:
            self.restart()
        assert(self.p)
        poll_result = self.p.poll()
        assert poll_result is None
        assert not self.inprogress, \
            f'opening {ref.decode("ascii")} while {self.inprogress.decode("ascii")} is open'
        assert ref.find(b'\n') < 0
        assert ref.find(b'\r') < 0
        assert not ref.startswith(b'-')
        self.inprogress = ref
        if include_data:
            p = self.p
            if self.have_batch_command:
                p.stdin.write(b'contents ')
        else:
            self._open_check()
            p = self.pcheck
            if self.have_batch_command:
                p.stdin.write(b'info ')
        p.stdin.write(ref + b'\n')
        p.stdin.flush()
        hdr = p.stdout.readline()
        if not hdr:
            raise GitError('unexpected cat-file EOF (last request: %r, exit: %s)'
                           % (ref, p.poll() or 'none'))
        if hdr.endswith(b' missing\n'):
            self.inprogress = None
            return None, None, None, None
        info = hdr.split(b' ')
        # we don't know the repo (git does), accept both
        if len(info) != 3 or len(info[0]) not in (40, 64):
            raise GitError('expected object (id, type, size), got %r' % info)
        oidx, typ, size = info
        size = int(size)

        if not include_data:
            self.inprogress = None
            return oidx, typ, size, None

        def data_iterator():
            try:
                yield from chunkyreader(p.stdout, size)
                readline_result = p.stdout.readline()
                assert readline_result == b'\n'
                self.inprogress = None
            except Exception as ex:
                self.close()
                raise ex
        return oidx, typ, size, data_iterator()


_catpipe_for = {}

def catpipe(repo_dir):
    """Create a _CatPipe object or reuse the already existing one."""
    repo_dir = os.path.abspath(repo_dir)
    cp = _catpipe_for.get(repo_dir)
    if not cp:
        cp = _CatPipe(repo_dir)
        _catpipe_for[repo_dir] = cp
    return cp


def close_catpipes():
    # FIXME: chain exceptions
    while _catpipe_for:
        _, cp = _catpipe_for.popitem()
        cp.close(wait=True)


def tags(repo_dir = None):
    """Return a dictionary of all tags in the form {hash: [tag_names, ...]}."""
    res = {}
    for n, c in list_refs(repo_dir = repo_dir, limit_to_tags=True):
        assert n.startswith(b'refs/tags/')
        name = n[10:]
        if not c in res:
            res[c] = []
        res[c].append(name)  # more than one tag can point at 'c'
    return res


class MissingObject(KeyError):
    __slots__ = ('oid',)
    def __init__(self, oid):
        self.oid = oid
        KeyError.__init__(self, f'object {hexlify(oid)!r} is missing')


@dataclass_frozen_for_testing(slots=True)
class WalkItem:
    oid: bytes
    name: bytes
    type: Union[Literal[b'blob'], Literal[b'commit'], Literal[b'tree']]
    mode: int
    data: Optional[bytes]

def walk_object(get_ref, oidx, *, stop_at=None, include_data=None,
                oid_exists=None, result='path'):
    """Yield everything reachable from oidx via get_ref (which must
    behave like _CatPipe get) as a path, which is a list of WalkItems,
    stopping whenever stop_at(oidx) returns logically true.  Set the
    data field to False when the object is missing, or None if the
    object exists but include_data is logically false.  Missing blobs
    may not be noticed unless include_data is logically true or
    oid_exists(oid) is provided.  Yield items depth first, post-order,
    i.e. parents after children. A tree will be yielded (later) if
    stop_item(oidx) is false when it is first encountered.

    The data will be None for all path items except the last.

    """

    assert result in ('path', 'item')

    # Maintain the pending stack on the heap to avoid stack overflow
    pending = [(False, oidx, [], oidx, None, None)]
    while pending:
        completed_item = pending[-1][0]
        assert completed_item in (True, False)
        if completed_item:
            yield pending.pop()[1]
            continue

        _, oidx, parents, name, mode, exp_typ = pending.pop()
        if stop_at and stop_at(oidx):
            continue

        oid = unhexlify(oidx)

        if (not include_data) and mode and exp_typ == b'blob':
            # If the object is a "regular file", then it's a leaf in
            # the graph, so we can skip reading the data if the caller
            # hasn't requested it.
            item = WalkItem(oid=oid, type=b'blob', name=name, mode=mode,
                            data=bool(oid_exists(oid)) if oid_exists else None)
            yield [*parents, item] if result == 'path' else item
            continue

        # must have data for commits, trees, or unknown
        got_data = (exp_typ in (b'commit', b'tree', None)) or include_data
        get_oidx, typ, _, item_it = get_ref(oidx, include_data=got_data)
        if not get_oidx:
            item = WalkItem(oid=unhexlify(oidx), type=exp_typ, name=name,
                            mode=mode, data=False)
            yield [*parents, item] if result == 'path' else item
            continue
        if typ not in (b'blob', b'commit', b'tree'):
            raise Exception('unexpected repository object type %r' % typ)
        if exp_typ and typ != exp_typ:
            raise Exception(f'{oidx.decode("ascii")} object type {typ} != {exp_typ}')

        # FIXME: set the mode based on the type when the mode is None
        if typ == b'blob' and not include_data:
            if got_data: # i.e. exp_typ was None
                for _ in item_it: pass
            data = None
        else:
            data = b''.join(item_it)

        item = WalkItem(oid=oid, type=typ, mode=mode, name=name,
                        data=(data if include_data else None))
        res = [*parents, item] if result == 'path' else item

        if typ == b'blob':
            yield res
        elif typ == b'commit':
            pending.append((True, res))
            commit = parse_commit(data)
            commit_path = [*parents, replace(item, data=None)]
            for pid in commit.parents:
                pending.append((False, pid, commit_path, pid, mode, b'commit'))
            pending.append((False, commit.tree, parents, commit.tree,
                            hashsplit.GIT_MODE_TREE, b'tree'))
        elif typ == b'tree':
            pending.append((True, res))
            tree_path = [*parents, replace(item, data=None)]
            for mode, name, ent_id in tree_iter(data, len(oid)):
                pending.append((False, hexlify(ent_id), tree_path, name, mode,
                                b'tree' if stat.S_ISDIR(mode) else b'blob'))
