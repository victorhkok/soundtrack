'''
Wrapper around pip that shortens its User-Agent.

pip >= 25.3 sends a long JSON-style UA ("pip/26.1.2 {\"ci\":null,...}") which the
local network gateway rejects with 403. Overriding it with the short form makes
index access work again. Any extra CLI args are passed straight to pip.
'''
import sys

from pip._internal.network import session

session.user_agent = lambda: "pip/26.1.2"

from pip._internal.cli.main import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
