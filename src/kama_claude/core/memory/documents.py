import sys

from kama_claude.core.rag.document import _main
from kama_claude.core.rag.pipeline import import_document as import_document

if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1]))
