"""Entry point of the agcm.exe build: same as `python -m agcm`."""
import sys

from agcm.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
