import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from web import for_route  # noqa: E402

handler = for_route("template")
