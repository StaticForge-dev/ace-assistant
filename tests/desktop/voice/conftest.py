"""Voice tests drive pipecat pipelines through ``pipecat.tests.utils.run_test``.

Its default ``start_timeout`` of 1 s is too tight for the first, cold pipeline start of a run
(fresh venv, busy CPU) and made single tests flaky (``test_a_mhm_is_never_measured_as_an_answer``,
``test_elevenlabs_speaks_first_when_configured``). Only the wait for the pipeline to *start* grows;
nothing a test asserts about timing changes."""

from __future__ import annotations

import os
from pathlib import Path

from pipecat.tests.utils import run_test

_LOCAL = os.environ.get("LOCALAPPDATA")
if _LOCAL:
    _redirected = [
        str(p) for p in Path(_LOCAL, "Packages").glob("*/LocalCache/Roaming/nltk_data") if p.is_dir()
    ]
    if _redirected:
        os.environ["NLTK_DATA"] = os.pathsep.join(
            [*filter(None, [os.environ.get("NLTK_DATA", "")]), *_redirected]
        )

START_TIMEOUT_S = 10.0

# Set on the function itself, so module-level and in-test imports both see it.
_defaults = run_test.__kwdefaults__ or {}
if "start_timeout" not in _defaults:
    raise RuntimeError(
        "pipecat run_test has no start_timeout keyword any more — update tests/desktop/voice/conftest.py"
    )
_defaults["start_timeout"] = START_TIMEOUT_S
