"""Model and recipe library command handling."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from cluster_profiles.cli_artifact_jobs.client import ArtifactJobClient
from cluster_profiles.cli_artifact_jobs.run import run_artifact_job
from cluster_profiles.cli_render.library import LibraryNoun
from cluster_profiles.cli_render.vocabulary import use_vocabulary
from cluster_profiles.control_client.errors import (
    ControlClientError,
    ControlHTTPError,
    ControlNotFound,
    TransferUnavailable,
)
from cluster_profiles.controller_cli.cache_removal import _remove_model, _remove_recipe
from cluster_profiles.controller_cli.cache_submission import (
    _submit_cache_request,
    _submit_model_access_resume,
    _submit_model_cancellation,
    _submit_recipe_cancellation,
    _submit_recipe_retry,
)
from cluster_profiles.controller_cli.common import (
    ControllerClient,
    _query,
    _quoted,
    _request_key,
)
from cluster_profiles.controller_cli.fleet import _overview
from cluster_profiles.controller_cli.installation import _recipe_installation_reconcile
from cluster_profiles.controller_cli.observation import (
    _cache_progress,
    _follow_mutation,
    _poll_path,
    _watch_resource,
)
from cluster_profiles.controller_cli.unused_removal import _remove_unused
from cluster_profiles.generated_control.models.catalog_vocabulary import (
    CatalogVocabulary,
)
from cluster_profiles.generated_control.models.model_detail_response import (
    ModelDetailResponse,
)
from cluster_profiles.generated_control.models.model_library_response import (
    ModelLibraryResponse,
)
from cluster_profiles.generated_control.models.recipe_detail_response import (
    RecipeDetailResponse,
)
from cluster_profiles.generated_control.models.recipe_library_response import (
    RecipeLibraryResponse,
)


def _library_query(args: argparse.Namespace, *, recipe: bool) -> dict[str, object]:
    values: dict[str, object] = {
        name: getattr(args, name)
        for name in (
            "search",
            "usage",
            "family",
            "version",
            "quantization",
            "publisher",
            "alignment",
            "updated_since",
            "sort",
            "limit",
            "cursor",
        )
    }
    values["cached"] = args.cached or None
    if recipe:
        values.update(
            model=getattr(args, "model", []),
            ready=getattr(args, "ready", None),
            fits_fleet=getattr(args, "fits_fleet", None),
            sparks=getattr(args, "sparks", []),
            engine=getattr(args, "engine", []),
            creator=getattr(args, "creator", []),
        )
    return _query(**values)


def _release_words(client: ControllerClient, args: argparse.Namespace) -> None:
    """Fetch the release's words once, for the detailed terminal view of a command.

    They are informative: a Controller without them (none published, or older)
    leaves the names as they are, and ``--json`` output never needs them.
    """
    use_vocabulary(None)
    if getattr(args, "global_json", False) or getattr(args, "json", False):
        return
    try:
        document = client.request(
            "GET",
            "/api/library/vocabulary",
            retry=False,
            parse=CatalogVocabulary.from_dict,
        )
        use_vocabulary(CatalogVocabulary.from_dict(document))
    except ControlClientError:
        pass


def _model(
    args: argparse.Namespace,
    client: ControllerClient,
    factory: Callable[[], str],
) -> dict[str, object]:
    action = getattr(args, "model_action", None)
    if action == "detail" or (
        action in {None, "library"} and getattr(args, "wide", False)
    ):
        _release_words(client, args)
    if action == "progress":
        return _cache_progress(client, "model", args, factory)
    if action == "resume-access":
        result = _submit_model_access_resume(client, args, factory)
        return _follow_mutation(client, "model", result, args)
    if action == "cancel":
        result = _submit_model_cancellation(client, args, factory)
        return _follow_mutation(client, "model", result, args)
    if action is None:
        return _overview(client, "model", args)
    if action == "library":
        return client.request(
            "GET",
            "/api/model/library",
            query=_library_query(args, recipe=False) or None,
            parse=ModelLibraryResponse.from_dict,
        )
    if action == "detail":
        result = client.request(
            "GET",
            f"/api/model/{_quoted(args.selector)}",
            query=_query(technical=args.technical) or None,
            parse=ModelDetailResponse.from_dict,
        )
        return _watch_resource(
            client,
            f"/api/model/{_quoted(args.selector)}",
            result,
            args,
            query=_query(technical=args.technical) or None,
            parse=ModelDetailResponse.from_dict,
        )
    if action == "download":
        result = _submit_cache_request(client, "model", args, factory)
        return _follow_mutation(client, "model", result, args)
    if action == "remove":
        if args.unused:
            return dict(_remove_unused(client, args, factory))
        result = _remove_model(client, args, factory)
        if args.review:
            return result
        return _follow_mutation(client, "model", result, args)
    raise ValueError(f"unsupported model action: {action}")


def _fleet_job_progress_hint(
    client: ControllerClient, args: argparse.Namespace, error: ControlNotFound
) -> ControlNotFound:
    """The recipe operation was not found; a fleet operation under that id names its view.

    ``recipe progress`` follows recipe preparation. A recipe job's run is a
    fleet operation (for a job's own result, ``vonkctl job detail``), so when
    the id resolves as one, the not-found carries ``vonkctl fleet progress`` as
    its recovery action.
    """

    operation_id = getattr(args, "operation_id", None)
    if not isinstance(operation_id, str):
        return error
    try:
        job = client.request(
            "GET",
            f"/api/jobs/{_quoted(operation_id)}",
            timeout_seconds=client.request_timeout_seconds,
            retry=False,
        )
    except ControlClientError:
        return error
    if job.get("id") != operation_id:
        return error
    return ControlNotFound(
        404,
        f"operation {operation_id} is a fleet operation, not a recipe operation",
        code=error.code,
        recovery=(f"vonkctl fleet progress {operation_id}",),
        operation=error.operation,
        endpoint=error.endpoint,
    )


def _job(
    args: argparse.Namespace,
    client: ControllerClient,
    factory: Callable[[], str],
):
    if not isinstance(client, ArtifactJobClient):
        raise TransferUnavailable
    return run_artifact_job(
        args,
        client,
        factory,
        request_key=_request_key,
        quote=_quoted,
        poll=_poll_path,
    )


def _recipe(
    args: argparse.Namespace,
    client: ControllerClient,
    factory: Callable[[], str],
) -> dict[str, object]:
    action = getattr(args, "recipe_action", None)
    if action == "detail" or (action == "library" and getattr(args, "wide", False)):
        _release_words(client, args)
    if action == "progress":
        try:
            return _cache_progress(client, "recipe", args, factory)
        except ControlNotFound as error:
            raise _fleet_job_progress_hint(client, args, error) from error
    if action is None:
        # The bare listing ranks by the release's verified statuses: its words
        # load beside the listing, not after it.
        with ThreadPoolExecutor(max_workers=1) as pool:
            words = pool.submit(_release_words, client, args)
            overview = _overview(client, LibraryNoun.RECIPE, args)
            words.result()
        return overview
    if action == "library":
        return client.request(
            "GET",
            "/api/recipe/library",
            query=_library_query(args, recipe=True) or None,
            parse=RecipeLibraryResponse.from_dict,
        )
    if action == "sync-status":
        try:
            return client.request("GET", "/api/catalog/managed-recipes/sync-status")
        except ControlHTTPError as error:
            if error.status_code != 404:
                raise
            return {"state": "never-run"}
    if action == "detail":
        result = client.request(
            "GET",
            f"/api/recipe/{_quoted(args.selector)}",
            query=_query(technical=args.technical) or None,
            parse=RecipeDetailResponse.from_dict,
        )
        return _watch_resource(
            client,
            f"/api/recipe/{_quoted(args.selector)}",
            result,
            args,
            query=_query(technical=args.technical) or None,
            parse=RecipeDetailResponse.from_dict,
        )
    if action == "download":
        result = _submit_cache_request(client, "recipe", args, factory)
        return _follow_mutation(client, "recipe", result, args)
    if action == "update":
        if args.all == bool(args.selector):
            raise ValueError("recipe update requires a selector or --all, but not both")
        result = _submit_cache_request(client, "recipe", args, factory)
        return _follow_mutation(client, "recipe", result, args)
    if action == "remove":
        result = _remove_recipe(client, args, factory)
        if args.review:
            return result
        return _follow_mutation(client, "recipe", result, args)
    if action == "retry":
        result = _submit_recipe_retry(client, args, factory)
        return _follow_mutation(client, "recipe", result, args)
    if action == "cancel":
        if not args.yes:
            raise ValueError("recipe cancel requires --yes in noninteractive mode")
        result = _submit_recipe_cancellation(client, args, factory)
        return _follow_mutation(client, "recipe", result, args)
    if action == "installation":
        if getattr(args, "installation_action", None) != "reconcile":
            raise ValueError("unsupported recipe installation action")
        return _recipe_installation_reconcile(client, args, factory)
    raise ValueError(f"unsupported recipe action: {action}")
