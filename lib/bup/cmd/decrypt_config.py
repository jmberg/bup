import sys

from bup.helpers import EXIT_FAILURE, EXIT_SUCCESS
from bup import options
try:
    from bup import enc
except ImportError:
    enc = None


optspec = """
bup decrypt-config <input> <output>
--
"""

def main(argv):
    o = options.Options(optspec)
    _, _, extra = o.parse_bytes(argv[1:])

    if len(extra) != 2:
        print("Invalid arguments", file=sys.stderr)
        return EXIT_FAILURE

    if enc is None:
        print("ERROR: Couldn't import required crypto packages!",
              file=sys.stderr)
        return EXIT_FAILURE

    with open(extra[0], 'rb') as input_file:
        plain = enc.decrypt_config(input_file.read())

        with open(extra[1], 'wb') as output_file:
            output_file.write(plain)

    return EXIT_SUCCESS
