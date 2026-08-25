"""qatlas client CLI plugin: mounts ``qatlas search``.

Registered via the ``qatlas.plugins`` entry-point group (see pyproject.toml).
The qatlas package is imported lazily inside :func:`plugin` so that importing
this module never requires the qatlas client to be installed — the entry point
is only ever loaded by the qatlas CLI itself.
"""

from __future__ import annotations


def plugin():
    """Entry-point factory: return the plugin instance the qatlas CLI mounts."""
    from qatlas.client.plugins.base import CommandSpec, QatlasPlugin

    from qatlas_search import cli

    class SearchPlugin(QatlasPlugin):
        name = "search"

        def available(self) -> bool:
            return True

        def top_level_commands(self) -> dict[str, CommandSpec]:
            return {
                "search": CommandSpec(
                    handler=lambda argv: cli.main(argv),
                    summary="Multi-source paper search (qatlas-search plugin)",
                )
            }

    return SearchPlugin()
