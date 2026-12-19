"""Start the CLISessionManager web interface:  python -m clisessionmanager [--port N] [--no-browser] [--backup-root DIR]"""

import argparse
import sys

from . import __version__
from .web.server import DEFAULT_PORT, run


def main(argv=None):
    ap = argparse.ArgumentParser(prog="clisessionmanager", description="CLISessionManager: opens its web interface "
                                                          "in your browser (served on 127.0.0.1 only).")
    ap.add_argument("--version", action="version", version=f"CLISessionManager {__version__}")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port to use (default {DEFAULT_PORT})")
    ap.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    ap.add_argument("--backup-root", help="where backups go (default: %%USERPROFILE%%\\CLISessionManager_Backups)")
    args = ap.parse_args(argv)
    return run(port=args.port, open_browser=not args.no_browser, backup_root=args.backup_root)


if __name__ == "__main__":
    sys.exit(main())
