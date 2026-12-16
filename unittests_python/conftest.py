"""Make the scripts in python/ importable from the unit tests.

The scripts are shipped into the image as standalone executables on $PATH
rather than as an installed package, so there is no package to import. The
tests import them by putting python/ on sys.path.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "python"))
