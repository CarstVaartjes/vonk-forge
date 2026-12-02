from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / "scripts/release/reconcile-github-release"
SHA = "a" * 40
REPOSITORY = "CarstVaartjes/vonk-forge"


def _write_tool(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _github_tool(tmp_path: Path) -> tuple[Path, Path]:
    tools = tmp_path / "bin"
    tools.mkdir()
    state = tmp_path / "release.json"
    state.write_text("{}\n", encoding="utf-8")
    _write_tool(
        tools / "gh",
        "#!/usr/bin/env python3\n"
        "import base64, json, os, sys\n"
        "from pathlib import Path\n"
        "state_path=Path(os.environ['VONK_RELEASE_STATE'])\n"
        "state=json.loads(state_path.read_text())\n"
        "args=sys.argv[1:]\n"
        "if args[:2] != ['release', args[1] if len(args)>1 else '']: raise SystemExit(97)\n"
        "command=args[1]\n"
        "if command == 'view':\n"
        " if os.environ.get('VONK_RELEASE_VIEW_ERROR'):\n"
        "  print(os.environ['VONK_RELEASE_VIEW_ERROR'], file=sys.stderr); raise SystemExit(1)\n"
        " if not state: print('release not found', file=sys.stderr); raise SystemExit(1)\n"
        " print(json.dumps({**{k:v for k,v in state.items() if k != 'assets'}, 'assets':[{'name':n} for n in state['assets']]})); raise SystemExit(0)\n"
        "if command == 'list':\n"
        " print(os.environ.get('VONK_PUBLISHED_TAGS', '')); raise SystemExit(0)\n"
        "if command == 'create':\n"
        " Path(os.environ['VONK_RELEASE_CREATE_ARGS']).write_text(json.dumps(args))\n"
        " target=args[args.index('--target')+1]; title=args[args.index('--title')+1]\n"
        " state={'tagName':args[2],'targetCommitish':target,'name':title,'isDraft':True,'isImmutable':False,'isPrerelease':False,'assets':{}}\n"
        "if command == 'upload':\n"
        " for value in args[3:]:\n"
        "  path=Path(value)\n"
        "  if path.is_file(): state['assets'][path.name]=base64.b64encode(path.read_bytes()).decode()\n"
        "if command == 'download':\n"
        " name=args[args.index('-p')+1]; destination=Path(args[args.index('-D')+1]); destination.mkdir(exist_ok=True)\n"
        " (destination/name).write_bytes(base64.b64decode(state['assets'][name]))\n"
        "if command == 'edit':\n"
        " if not state['isDraft'] and os.environ.get('VONK_REJECT_PUBLISHED_EDIT'):\n"
        "  print('published release is immutable', file=sys.stderr); raise SystemExit(91)\n"
        " state['isDraft']=False\n"
        " state['isImmutable']=os.environ.get('VONK_RELEASE_IMMUTABLE_AFTER_EDIT','1') == '1'\n"
        "state_path.write_text(json.dumps(state)+'\\n')\n",
    )
    return tools, state


def _run_release(
    tools: Path,
    state: Path,
    assets: tuple[Path, ...],
    *,
    view_error: str = "",
    reject_published_edit: bool = False,
    immutable_after_edit: bool = True,
    published_tags: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (
            str(RELEASE),
            REPOSITORY,
            "v1.2.3",
            SHA,
            "Vonk Forge 1.2.3",
            *map(str, assets),
        ),
        cwd=ROOT,
        env={
            "PATH": f"{tools}:{os.environ['PATH']}",
            "VONK_RELEASE_STATE": str(state),
            "VONK_RELEASE_VIEW_ERROR": view_error,
            "VONK_REJECT_PUBLISHED_EDIT": "1" if reject_published_edit else "",
            "VONK_RELEASE_IMMUTABLE_AFTER_EDIT": "1" if immutable_after_edit else "0",
            "VONK_PUBLISHED_TAGS": published_tags,
            "VONK_RELEASE_CREATE_ARGS": str(state.parent / "create-args.json"),
        },
        check=False,
        capture_output=True,
        text=True,
    )


def test_github_release_reconciler_creates_then_replays_the_exact_asset_set(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    first = tmp_path / "one.txt"
    second = tmp_path / "two.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")

    created = _run_release(tools, state, (first, second))
    replayed = _run_release(tools, state, (first, second))

    assert created.returncode == 0, created.stderr
    assert replayed.returncode == 0, replayed.stderr
    release = json.loads(state.read_text(encoding="utf-8"))
    assert release["tagName"] == "v1.2.3"
    assert release["targetCommitish"] == SHA
    assert release["name"] == "Vonk Forge 1.2.3"
    assert release["isDraft"] is False
    assert release["isImmutable"] is True
    assert {
        name: base64.b64decode(content) for name, content in release["assets"].items()
    } == {"one.txt": b"first\n", "two.txt": b"second\n"}


def _create_notes(tmp_path: Path, published_tags: str) -> list[str]:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"one\n")
    result = _run_release(tools, state, (asset,), published_tags=published_tags)
    assert result.returncode == 0, result.stderr
    args = json.loads((tmp_path / "create-args.json").read_text(encoding="utf-8"))
    return args[args.index("--draft") + 1 :]


def test_github_release_notes_start_at_the_previous_stable_release(
    tmp_path: Path,
) -> None:
    notes = _create_notes(tmp_path, "v2.0.0\nv1.2.10\nv1.2.2\nv1.1.0\nnightly")

    assert notes[:3] == ["--generate-notes", "--notes-start-tag", "v1.2.2"]


def test_first_github_release_does_not_generate_notes_over_all_history(
    tmp_path: Path,
) -> None:
    notes = _create_notes(tmp_path, "")

    assert "--generate-notes" not in notes
    assert notes[0] == "--notes"


def test_github_release_reconciler_rejects_a_conflicting_existing_asset(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"expected\n")
    state.write_text(
        json.dumps(
            {
                "tagName": "v1.2.3",
                "targetCommitish": SHA,
                "name": "Vonk Forge 1.2.3",
                "isDraft": True,
                "isImmutable": False,
                "isPrerelease": False,
                "assets": {"one.txt": base64.b64encode(b"conflict\n").decode()},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_release(tools, state, (asset,))

    assert result.returncode != 0
    assert "conflicting release asset" in result.stderr


def test_github_release_reconciler_replays_a_published_release_without_editing_it(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"expected\n")
    state.write_text(
        json.dumps(
            {
                "tagName": "v1.2.3",
                "targetCommitish": SHA,
                "name": "Vonk Forge 1.2.3",
                "isDraft": False,
                "isImmutable": True,
                "isPrerelease": False,
                "assets": {"one.txt": base64.b64encode(b"expected\n").decode()},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_release(tools, state, (asset,), reject_published_edit=True)

    assert result.returncode == 0, result.stderr


def test_github_release_reconciler_rejects_a_published_mutable_release(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"expected\n")
    state.write_text(
        json.dumps(
            {
                "tagName": "v1.2.3",
                "targetCommitish": SHA,
                "name": "Vonk Forge 1.2.3",
                "isDraft": False,
                "isImmutable": False,
                "isPrerelease": False,
                "assets": {"one.txt": base64.b64encode(b"expected\n").decode()},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_release(tools, state, (asset,))

    assert result.returncode != 0
    assert "immutable" in result.stderr


def test_github_release_reconciler_requires_immutability_after_publication(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"expected\n")

    result = _run_release(tools, state, (asset,), immutable_after_edit=False)

    assert result.returncode != 0
    assert "immutable" in result.stderr


def test_github_release_reconciler_fails_closed_on_an_unknown_lookup_error(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"expected\n")

    result = _run_release(tools, state, (asset,), view_error="release API returned 503")

    assert result.returncode != 0
    assert json.loads(state.read_text(encoding="utf-8")) == {}


def test_github_release_reconciler_fails_closed_on_a_mixed_lookup_error(
    tmp_path: Path,
) -> None:
    tools, state = _github_tool(tmp_path)
    asset = tmp_path / "one.txt"
    asset.write_bytes(b"expected\n")

    result = _run_release(
        tools,
        state,
        (asset,),
        view_error="release not found\\nrelease API returned 503",
    )

    assert result.returncode != 0
    assert json.loads(state.read_text(encoding="utf-8")) == {}
