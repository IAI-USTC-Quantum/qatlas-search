"""qatlas client CLI plugin: mounts ``qatlas search``.

Registered via the ``qatlas.plugins`` entry-point group (see pyproject.toml).
The qatlas package is imported lazily inside :func:`plugin` so that importing
this module never requires the qatlas client to be installed — the entry point
is only ever loaded by the qatlas CLI itself.

Protocol v2: the handler receives ``(ctx, argv)`` where ``ctx`` is a
``qatlas.client.plugins.base.CliContext`` carrying the resolved server URL /
token, so server-mode requests no longer re-implement config + auth resolution
(the CLI dispatch picks the signature shape; v1 ``(argv)`` handlers also
still work).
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
                    handler=lambda ctx, argv: cli.main(argv, ctx=ctx),
                    summary="Multi-source paper search (qatlas-search plugin)",
                    usage=(
                        "search QUERY [--direct] | survey GOAL [--author …] "
                        "| multi QUERY [--sources a,b]"
                    ),
                )
            }

    return SearchPlugin()
