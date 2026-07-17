"""Put the .pipeline package dir on sys.path so tests can `import refdoc` / `import store`
regardless of pytest's rootdir."""

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
