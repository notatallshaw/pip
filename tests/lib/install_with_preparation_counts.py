"""Run pip install and record wheel preparation."""

import sys
from unittest.mock import patch

from pip._internal.cli.main import main
from pip._internal.metadata import BaseDistribution
from pip._internal.resolution.nab.candidates import LinkCandidate

prepare_file = LinkCandidate._prepare


def prepare(candidate: LinkCandidate) -> BaseDistribution:
    print("PREPARE " + candidate.source_link.filename, flush=True)
    return prepare_file(candidate)


if __name__ == "__main__":
    with patch.object(LinkCandidate, "_prepare", prepare):
        sys.exit(main())
