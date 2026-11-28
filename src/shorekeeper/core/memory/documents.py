import sys

from shorekeeper.core.rag.document import _main
from shorekeeper.core.rag.pipeline import import_document as import_document

if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1]))
