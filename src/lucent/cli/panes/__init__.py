"""Panes for the ``lucent-cli browse`` container.

A pane is a self-contained view: it knows how to fetch its data, how to draw
itself at a given width, and how to summarise itself in one footer line. The
container — :mod:`lucent.cli.browse` — owns the tab bar, scrolling, keys and
the terminal; a pane never exits the application and never draws outside the
body region.

The contract is deliberately small so a pane can be added by a later task with
no change to the container:

* :meth:`Pane.load` fetches what the pane displays. It may raise; the
  container turns a failure into an inline error line and keeps running.
* :meth:`Pane.render` returns plain lines for the current width. It may also
  raise, with the same containment.
* :meth:`Pane.status` returns one plain line for the footer.
* ``refresh_seconds`` is the auto-refresh interval for the *active* pane, or
  ``None`` for manual refresh only.

Importing this package must stay cheap and dependency-free: it is imported
while ``lucent-cli --help`` is being built. A pane module that needs a
third-party library therefore belongs behind :func:`lazy_pane`, whose factory
imports it only when the container is actually built, and whose failure
:func:`build_panes` contains instead of propagating.
"""

from __future__ import annotations

import importlib
import inspect
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol, runtime_checkable

#: A callable that constructs one pane. The registry holds factories, not
#: instances, so a pane's module is imported only when the container opens.
PaneFactory = Callable[[], "Pane"]


@runtime_checkable
class Pane(Protocol):
    """One view in the browse container."""

    #: Stable short identifier, used by later tasks to address a pane.
    key: str
    #: The tab label, and the word the container uses in messages.
    title: str
    #: Seconds between automatic refreshes while this pane is active, or
    #: ``None`` when it refreshes only on demand.
    refresh_seconds: float | None

    def load(self) -> None:
        """Fetch the pane's data. May raise; the container contains it."""

    def render(self, width: int) -> list[str]:
        """Return the pane's body as plain lines for *width* columns."""

    def status(self) -> str:
        """Return one plain line describing the pane for the footer."""


class PlaceholderPane:
    """A scaffold pane, kept for tests but no longer part of the tab set.

    It was the first tab while the container had no real data. The real
    :class:`~lucent.cli.panes.activity.ActivityPane` now owns the ``activity``
    key, so registering this one again would put two ``Activity`` tabs in the
    bar — :data:`REGISTRY` no longer contains it, and a test asserts that no
    two registered panes share a key or a title.
    """

    key = "activity"
    title = "Activity"
    refresh_seconds: float | None = None

    def __init__(self) -> None:
        self._loaded_at: str | None = None

    def load(self) -> None:
        self._loaded_at = time.strftime("%H:%M:%S")

    def render(self, width: int) -> list[str]:
        loaded = self._loaded_at or "(pending)"
        return [
            "",
            "  Activity",
            "",
            "  The browse container is running.",
            "  This placeholder pane proves the tab bar, keys and terminal",
            "  restoration; real panes arrive in later tasks.",
            "",
            f"  Loaded: {loaded}",
            "",
        ]

    def status(self) -> str:
        return "placeholder · no data source"


class UnavailablePane:
    """Stands in for a pane whose factory could not be constructed.

    A factory that raises is a bug in that pane, not a reason for the whole
    container — or ``lucent-cli --help`` — to fail. The container shows this
    pane's one error line and keeps every other pane usable.
    """

    refresh_seconds: float | None = None

    def __init__(self, *, title: str, reason: str) -> None:
        self.title = title
        self.key = title.lower().replace(" ", "-") or "unavailable"
        self._reason = reason

    def load(self) -> None:
        # The failure already happened at construction time; keep it stable.
        pass

    def render(self, width: int) -> list[str]:
        return [f"{self.title} is unavailable: {self._reason}"]

    def status(self) -> str:
        return "unavailable"


#: Attribute a lazy factory carries, naming the ``module:attribute`` it wraps.
#: :func:`build_panes` resolves it to inspect the real constructor, because the
#: closure itself takes no arguments by design.
_LAZY_TARGET = "__lucent_lazy_target__"


def lazy_pane(dotted: str) -> PaneFactory:
    """Build a factory that imports ``module:attribute`` when called.

    ``dotted`` is ``"package.module:ClassOrFactory"``. The import happens
    inside the factory, so a pane whose expensive dependency is missing
    cannot affect import of this package or of ``lucent-cli``.
    """
    module_name, separator, attribute = dotted.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError(f"a lazy pane must be 'module:attribute', not {dotted!r}")

    def _load(**kwargs: Any) -> Pane:
        module = importlib.import_module(module_name)
        factory = getattr(module, attribute)
        return factory(**kwargs) if callable(factory) else factory

    _load.__name__ = attribute
    setattr(_load, _LAZY_TARGET, dotted)
    return _load


def _wrapped_factory(factory: PaneFactory) -> Callable[..., object]:
    """The callable *factory* will actually invoke.

    A lazy factory is a no-argument closure, so its own signature says
    nothing about the pane constructor behind it; the recorded target is
    imported and returned instead.
    """
    dotted = getattr(factory, _LAZY_TARGET, None)
    if not dotted:
        return factory
    module_name, _separator, attribute = str(dotted).partition(":")
    module = importlib.import_module(module_name)
    return getattr(module, attribute)


#: Panes the container offers, in tab order. A later pane appends its own
#: factory here (directly, or through :func:`lazy_pane`); the real panes are
#: the whole tab set, so no scaffold entry stands in front of them.
REGISTRY: list[PaneFactory] = [
    lazy_pane("lucent.cli.panes.activity:ActivityPane"),
    lazy_pane("lucent.cli.panes.requests:RequestsPane"),
    lazy_pane("lucent.cli.panes.memories:MemoriesPane"),
    lazy_pane("lucent.cli.panes.handoffs:HandoffsPane"),
    lazy_pane("lucent.cli.panes.definitions:DefinitionsPane"),
]


def _factory_name(factory: PaneFactory) -> str:
    name = getattr(factory, "__name__", "") or type(factory).__name__
    return name.replace("_", " ").strip() or "pane"


def _accepts_keyword(factory: PaneFactory, name: str) -> bool:
    """Whether *factory* can be called with ``<name>=...``.

    A pane written against the older no-argument contract declares neither
    keyword, so inspection — not a guess — decides what a factory is given. A
    lazy factory is resolved first: its closure hides the constructor.
    """
    try:
        parameters = inspect.signature(_wrapped_factory(factory)).parameters
    except Exception:  # noqa: BLE001 — an unimportable factory fails at call
        return False
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _shared_client(config: Any) -> Any:
    """One :class:`~lucent.cli.client.ApiClient` bound to *config*.

    Imported here, not at module scope: ``lucent-cli --help`` imports this
    package and must not pull in httpx.
    """
    from lucent.cli.client import ApiClient

    return ApiClient(config)


def build_panes(
    registry: Sequence[PaneFactory] | None = None,
    *,
    config: Any = None,
) -> list[Pane]:
    """Construct every pane, containing a broken factory as one error pane.

    ``config`` is the :class:`~lucent.cli.config.CliConfig` the command line
    resolved, ``--host`` and ``--profile`` included. A factory that declares a
    ``config`` keyword receives it directly; one that declares ``client``
    instead receives a single client built from that same config, which is the
    injection seam every pane already exposes. A factory that declares neither
    is called with no arguments exactly as before, so a pane that resolves its
    own configuration keeps working — it just cannot see ``--host``.
    """
    panes: list[Pane] = []
    client: Any = None
    for factory in REGISTRY if registry is None else registry:
        kwargs: dict[str, Any] = {}
        try:
            if config is not None:
                if _accepts_keyword(factory, "config"):
                    kwargs["config"] = config
                elif _accepts_keyword(factory, "client"):
                    if client is None:
                        client = _shared_client(config)
                    kwargs["client"] = client
            panes.append(factory(**kwargs))
        except Exception as exc:  # noqa: BLE001 — one pane must not end the app
            reason = str(exc).strip() or type(exc).__name__
            panes.append(UnavailablePane(title=_factory_name(factory), reason=reason))
    return panes


__all__ = [
    "Pane",
    "PaneFactory",
    "PlaceholderPane",
    "REGISTRY",
    "UnavailablePane",
    "build_panes",
    "lazy_pane",
]
