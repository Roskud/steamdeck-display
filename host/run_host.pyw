"""Starts DeckDisplay from a source checkout (double-click, or: pythonw run_host.pyw)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from deckdisplay_host.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
