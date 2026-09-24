"""Console entry point (used for the agcm.exe build): same as `python -m agcm`."""
import sys

from agcm.cli import main

if __name__ == "__main__":
    sys.exit(main())
