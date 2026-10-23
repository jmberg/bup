% bup-genkey(1) Bup %BUP_VERSION%
% Johannes Berg <johannes@sipsolutions.net>
% %BUP_DATE%

# NAME

bup-genkey - generate keys for an encrypted repo

# SYNOPSIS

bup genkey

# DESCRIPTION

`bup genkey` generates keys for an encrypted repository.

The generated configuration is printed to standard output, and
should be saved to a file, edited for the storage options (see
`bup-storage`(5) and then used with `config://` URLs.

The original generated file is used for the owner/admin of the
repository, and it contains comments indicating which entries
to e.g. give to systems that can only write. See `bup-encrypted`(5)
for an in-depth discussion of these different keys and access
levels. In short: writers get the configuration without the
`readkey` and `config-sign` lines.

Since the file always holds secret keys, bup refuses to use it
if the group or others can access it. For example, use

    (umask 077; bup genkey > repo.conf)

to generate and store it. Keys are generated randomly.

# SEE ALSO

See `bup-encrypted`(5) for how to configure encrypted repositories.

# BUP

Part of the `bup`(1) suite.
