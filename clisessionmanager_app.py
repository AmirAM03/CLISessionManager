"""Entry point of the clisessionmanager.exe build: same as `python -m clisessionmanager`."""
import sys

from clisessionmanager.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
