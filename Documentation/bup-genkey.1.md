% bup-genkey(1) Bup %BUP_VERSION%
% Johannes Berg <johannes@sipsolutions.net>
% %BUP_DATE%

# NAME

bup-genkey - generate keys for an encrypted repo

# SYNOPSIS

bup genkey

# DESCRIPTION

`bup genkey` generates keys for creating an encrypted repository.

The generated configuration is printed to standard output, and
should be saved to a file, which is then used with `config://` URLs
(see `bup-encrypted`(5)). It is a single file for the owner of the
repository, with comments marking which lines to give to writers
and which to keep to readers only. It sets `type = Encrypted2`
and contains the `writekey`, `repokey`, `refkey` (the writer's own
refs file and key), `config-verify` and, for readers only, `readkey`
and `config-sign`. It ends with a commented `refkey` template for
adding read entries (see `bup-encrypted`(5)).

Writers need the configuration without the `readkey` and
`config-sign` lines.

Keys are generated randomly and there's no way to influence this.

Encrypted2 repositories require the python `cryptography` module
(tested with version 50.0.2); `bup genkey` fails without it.

# SEE ALSO

See `bup-encrypted`(5) for how to configure encrypted repositories.

# BUP

Part of the `bup`(1) suite.
