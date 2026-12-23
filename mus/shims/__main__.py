"""Started by the wrap script as `python -I -S __main__.py <command> <args>`."""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from mus.shims import main  # noqa: E402  kept in the package so its compiled form is cached

sys.exit(main(sys.argv[1], sys.argv[2:]))
