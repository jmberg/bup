% bup-encrypted(5) Bup %BUP_VERSION%
% Johannes Berg <johannes@sipsolutions.net>
% %BUP_DATE%

# NAME

bup-encrypted - overview of encrypted bup repositories

# DESCRIPTION

Encrypted repositories are intended to protect the data at rest.
An attacker who can access the data should neither be able to
read it without the keys, nor be able to prove that any content
(even content that is a priori known to the attacker) exists in
a given repository.

(NOTE: in order to prevent an attacker from proving object
existance, we also encrypt object lengths in the stored data,
otherwise an attacker could do fingerprinting attacks based on
hashsplit blob size sequences.)

Additionally, it should be possible to configure a repository to
be write-only, so that even the person/system adding new backups
into the repository is not able to read the data of old backups.
In this case, such a person can prove existence of objects, this
is clearly needed for deduplication to work.

To achieve this, encrypted repositories are protected by several
keys:

 * repokey: a symmetric key that encrypts the repository config and
   the index files. It is needed for any access, and can list the
   objects and check object existence (via the index files) and
   write new index files into the repository (but not valid data).
 * writekey: the public part of the data key pair, used to encrypt
   the actual data content (pack files). It can write data into the
   repository, but not read it.
 * readkey: the private part of the data key pair, used to decrypt
   the pack files. It can read the data stored in the repository.
 * refkey: a symmetric key for one refs file (which holds the
   branches). It can read and update the refs in that file. A
   repository can have several refs files, each with its own key.
 * config-sign and config-verify: the private and public parts of a
   signature key pair for the repository config. Every client
   verifies the config, only holders of the config-sign key can
   change it. This further protects the configuration in a repo.

The only useful and supported levels of access this allows are:

 * no keys: no access at all

   For example, with the file storage backend this means that anyone
   with access to the storage location can see only encrypted
   files (and thus how much data is stored, perhaps guessing the
   number of objects based on idx sizes), but not the contents of
   the repository.

 * writer (repokey, writekey, config-verify and the refkey of the
   refs file it uses): can make new backups, but not read old ones

   This might be a server that is making backups, but should not be able
   to read old backups, so that in case it's compromised, only current
   data is compromised, and not all backed up data as well.

 * reader (the writer keys plus readkey, config-sign and the refkeys
   of the refs files to show): can make new backups, read old ones
   and change the repository config.

   This is full access to the repository, needed to list and restore
   data from it, and to change the config.

This is potentially a bit counter-intuitive, as writers have less
access to the repository than readers, but that's intentional.

# CONFIGURATION

In order to create an encrypted repository, first create a new file
template using `bup-genkey`(1) and store it. This file holds keys,
so it must be readable only to the user (mode 0400 or 0600).

Then modify this file to configure the storage, see `bup-storage`(5)
for the available backends and their settings.

In order to use such a repository, pass it as a "remote" repository
to any bup command, e.g.

    bup save -r config:///path/to/your/file.conf -n branch ...
    bup ls -r config:///path/to/your/file.conf branch/latest/

The following configuration settings are supported:

\[bup]
: 

type = Encrypted [required]
: This indicates the repository type. `Encrypted` is the current
  encrypted repository format (with post-quantum crypto) described
  in the ENCRYPTED section below.

storage = ... [required]
: This indicates the type of storage to use. See `bup-storage`(5).

repokey = ... [required]
: The (symmetric) repository key, this must be present for bup to
  be able to access the repository at all. This key is used to
  encrypt idx files (that indicate which objects exist in a pack)
  and the repository config.

writekey = ... [required]
: The public part of the asymmetric data key pair, used to write to
  the repository. A backup system can be configured with only this
  (and not `bup.readkey`) in which case it can make backups but not
  read them back.

readkey = ... [optional]
: The private part of the asymmetric data key pair, used to decrypt
  pack files. This is only needed to restore from the repository.

config-verify = ... [required]
: The public part of the config key pair, used to verify the repository
  config's signature to detect/prevent tampering by writers.

config-sign = ... [required with readkey, otherwise not allowed]
: The private part of the config signature key pair, needed to
  initialize the repository or to change its config.

refkey = ... [optional, may be repeated]
: The name and key of a refs file. For a writer, just `refname:key`
  indicating which refs file (`refname`) it writes to and the key;
  a reader can have multiple as `prefix:refname:key` and will be
  able to access all the refs with an extra `prefix/` "folder".
  Thus a reader will see e.g. `prefix/foo/latest/etc/passwd' in
  `bup ls` or similar when writer stored it in the `foo` branch.
  Prefixes given in the reader config must be unique.

\[bup "repo"]
: 

id = ... [required]
: Identifies the repository, generated by `bup-genkey`(1). Will be
  used by storage backends for a cache name, for example.

The local cache for the repository is kept below the XDG cache
directory (`$XDG_CACHE_HOME/bup/remote`, or `~/.cache/bup/remote` if
that is not set), in a directory named after the repository salt
(which is only stored in the inner repo config). Some files, e.g.
idx files, are cached there.

Settings for the repository itself, such as compression or the blob
size, are stored in the repository and are set with `bup config`,
using the `config://` URL of the configuration file:

    bup config -r config:///path/to/your/file.conf core.compression 5
    bup config -r config:///path/to/your/file.conf bup.split.files legacy:16

You should set these first, before saving any data into the repository,
and then keep them unchanged, see also `bup-config(5)`.

# ENCRYPTED

`type = Encrypted` implementation uses the python `cryptography`
module with hybrid classical/post-quantum algorithms:

 * ML-KEM-1024 with P-384 to encrypt the ephemeral pack key for data,
 * ML-DSA-87 with P-384 ECDSA to sign the repo config,
 * AES-256-GCM as the symmetrical algorithm for content, and
 * AES-256-CTR to encrypt the object sizes.

The repository config is stored in the repository, signed, and
verified, if it cannot be verified bup refuses to use the repo.

The local cache also holds a generation counter for the config and
refs files, so that roll-back by a rogue writer can be detected.

Each index (which is readable by writers) records the size of the
corresponding pack file, and it's an error if that file is missing
or a different size; otherwise new backups would dedup against an
index where the data doesn't exist. A more in-depth check cannot
be done given the constraints (since writers cannot read data).

Known limitations:

 * Writers using a common repository share the key and can forge
   objects or object existence. Use separate repositories for writers
   that cannot trust each other.

 * Anyone with a refkey can read and update that refs file, and
   anyone with `config-sign` can change the repo config.

 * A writer without the `readkey` can't read old backups, but can
   still damage them or future ones to some extent: it can rewrite
   (or empty) the refs file, and add index files for objects that
   don't actually exist. Refs files are replaced in place, so they
   can't be kept in immutable storage (e.g. by S3 policy), using a
   form of object versioning can help mitigate this.

 * A writer sees the IDs of all objects in the index files. It can
   thus not only tell if some known content is in the repository, but
   also try to guess for content with few possibilities, e.g. a short
   password in an otherwise known file.

 * File sizes are visible, so the number of objects can be estimated,
   as well as the rate of growth/dedup if an attacker can look at the
   repository over time.

 * The storage sees which parts of a pack file are read, and thus
   where objects start and end. The S3 storage hides that by reading
   whole blocks, see `downloadBlockSize` in `bup-s3`(5).

 * A client without a cache can't detect a rolled-back refs or config
   file.

# REQUIREMENTS

Encrypted repositories require the python `cryptography` module.
The `zstandard` module is optional, for zstd compression.

# BUGS

There's currently no way to encrypt the configuration file or the
keys contained therein with a password.

# SEE ALSO

See `bup-genkey`(1) for the key generation subcommand.

See `bup-storage`(5) for the different storage drivers.

See `bup-config`(5) for configuration options for repositories.

# BUP

Part of the `bup`(1) suite.
