"""pytest config — offline by default, no optional deps.

Live-network backend calls are marked ``network`` and excluded by default via
``addopts = "-m 'not network'"`` in pyproject.toml.
"""

from __future__ import annotations

collect_ignore: list[str] = []
