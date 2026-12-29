"""vonkctl recipe detail shows the published quick probe in human output."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO

from controller_cli_support import FakeClient
from library_route_fixtures import _recipe, _recipe_projection

from cluster_profiles import cli
from cluster_profiles.generated_control.models.recipe_definition import RecipeDefinition
from cluster_profiles.generated_control.models.recipe_detail_response import (
    RecipeDetailResponse,
)


def _quick_probe() -> dict[str, object]:
    digest = "a" * 64
    standard_lanes = [
        {
            "lane": "decode-code",
            "measure": {
                "kind": "decode",
                "output_tokens": 512,
                "reasoning_tokens": 0,
                "ttft_ms": 204.0,
                "tokens_per_second": 98.32,
                "last_token_ms": 5401.1,
                "temperature": 0.0,
            },
        },
        {"lane": "needle-32k", "gap": "no-output"},
    ]
    variant_lanes = [
        {
            "lane": "decode-code",
            "measure": {
                "kind": "decode",
                "output_tokens": 512,
                "ttft_ms": 228.8,
                "tokens_per_second": 49.16,
                "last_token_ms": 10490.5,
            },
        }
    ]
    return {
        "standard": {
            "content_sha256": digest,
            "suite": "quick-1",
            "option_choices": {"drafter": "dflash2"},
            "measured_at": "2026-12-11T21:28:36.174553Z",
            "cold_first_request_ms": 1099.1,
            "lanes": standard_lanes,
        },
        "variants": [
            {
                "non_default_choices": {"drafter": "none"},
                "probe": {
                    "content_sha256": digest,
                    "suite": "quick-1",
                    "option_choices": {"drafter": "none"},
                    "measured_at": "2026-12-12T09:00:00Z",
                    "lanes": variant_lanes,
                },
            }
        ],
    }


def _detail(quick_probe: dict[str, object] | None) -> dict[str, object]:
    payload = _recipe_projection("vonk/tiny", "Tiny Recipe") | {
        "document": RecipeDefinition.from_dict(_recipe("tiny")).to_dict(),
        "model_documents": [],
        "alternatives": [],
    }
    if quick_probe is not None:
        payload["quick_probe"] = quick_probe
    # Validate the fixture through the same generated detail contract the CLI reads.
    return RecipeDetailResponse.from_dict(payload).to_dict()


def _detail_output(detail: dict[str, object]) -> str:
    client = FakeClient({("GET", "/api/recipe/vonk%2Ftiny"): detail})
    output = StringIO()
    with redirect_stdout(output):
        assert cli.main(("recipe", "detail", "vonk/tiny"), control_client=client) == 0
    return output.getvalue()


def test_recipe_detail_prints_the_quick_probe_with_standard_first_and_variants_below() -> (
    None
):
    output = _detail_output(_detail(_quick_probe()))
    assert "Measured by Vonk Forge" in output
    assert "Probe suite: quick-1" in output
    assert "Standard choices" in output
    assert "Variant: drafter=none" in output
    assert "decode-code: 512 tokens, 0 reasoning tokens, 98.32 tokens/s" in output
    assert "first token 204.0 ms" in output
    assert "last token 5401.1 ms" in output
    assert "temperature 0.0" in output
    assert "needle-32k: not measured (no-output)" in output
    assert "49.16 tokens/s" in output
    assert output.index("Standard choices") < output.index("Variant: drafter=none")
    assert output.index("98.32 tokens/s") < output.index("49.16 tokens/s")


def test_recipe_detail_omits_the_quick_probe_section_when_none_is_published() -> None:
    output = _detail_output(_detail(None))
    assert "Measured by Vonk Forge" not in output
    assert "Probe suite: quick-1" not in output
    assert "Standard choices" not in output
