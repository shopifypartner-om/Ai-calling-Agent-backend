# Make the project root importable so `import app`, `import prompts`, etc. work
# regardless of pytest's rootdir handling.
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
