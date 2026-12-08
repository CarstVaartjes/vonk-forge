"""A test double on the CLI's dispatch binding changes what the CLI renders."""

import pytest

from cluster_profiles.cli_render import dispatch
from cluster_profiles.cli_render.dispatch import render_payload


def test_exported_renderer_uses_the_dispatch_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test double on the real dispatch binding changes the public renderer."""

    calls = []

    def present(payload, *, wide):
        calls.append((payload, wide))

    monkeypatch.setattr(dispatch, "_fleet_overview", present)
    render_payload({}, "fleet", wide=True)
    assert calls == [({}, True)]
