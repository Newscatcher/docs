#!/usr/bin/env python3
"""Generate llms-full.txt: the index of the Latest and the Enterprise docs.

Same as `python scripts/generate_llms_txt.py --full`: the llms.txt index plus
the Enterprise APIs, with key facts and a link to every page. Kept as its own
entry point for npm, CI and the release workflow.

Usage:
    python scripts/generate_llms_full_txt.py
    python scripts/generate_llms_full_txt.py --check   # exit 1 if file would change

Requirements:
    pip install pyyaml
"""

import sys

import generate_llms_txt

if __name__ == "__main__":
    sys.argv.insert(1, "--full")
    generate_llms_txt.main()
