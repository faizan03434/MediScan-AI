import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "faizan03434/MediScan-AI"

RELEASE_SPECS: dict[str, dict] = {
    "4class": {
        "tag": "skin-4class-v0.4-champion",
        "assets": [
            (
                "skin_4class_convnext_small_384_weights.pt",
                "models/research/skin-4class-convnext-small-384/weights.pt",
            ),
            (
                "skin_4class_dinov2_280_weights.pt",
                "models/research/skin-4class-dinov2-280/weights.pt",
            ),
        ],
    },
    "6class": {
        "tag": "skin-6class-v0.3-champion",
        "assets": [
            (
                "weights.pt",
                "models/research/skindisnet-v4-v2-goldilocks/weights.pt",
            ),
        ],
    },
}


def get_release_plan(version: str, root: Path = ROOT) -> tuple[str, list[tuple[str, Path]]]:
    if version not in RELEASE_SPECS:
        raise ValueError(f"Unsupported version {version!r}; expected one of {tuple(RELEASE_SPECS)}")
    spec = RELEASE_SPECS[version]
    return spec["tag"], [(asset, root / rel_dest) for asset, rel_dest in spec["assets"]]


def print_fallback_instructions(repo: str, tag: str, assets: list[tuple[str, Path]]) -> None:
    print(f"\nFallback manual download instructions for release {tag}:", file=sys.stderr)
    print("1. Authenticate GitHub CLI: gh auth login", file=sys.stderr)
    print(f"2. Or download assets manually from: https://github.com/{repo}/releases/tag/{tag}", file=sys.stderr)
    for asset_name, dest_path in assets:
        print(f"   - Save {asset_name} -> {dest_path}", file=sys.stderr)


def fetch_models(
    version: str = "4class",
    repo: str = DEFAULT_REPO,
    root: Path = ROOT,
    force: bool = False,
) -> list[Path]:
    tag, plan = get_release_plan(version, root=root)
    gh_bin = shutil.which("gh")
    if not gh_bin:
        print("ERROR: GitHub CLI ('gh') is not installed or not on PATH.", file=sys.stderr)
        print_fallback_instructions(repo, tag, plan)
        raise RuntimeError("gh CLI not found")

    downloaded: list[Path] = []
    for asset_name, dest_path in plan:
        if dest_path.is_file() and dest_path.stat().st_size > 0 and not force:
            print(f"[skip] Already present: {dest_path}", flush=True)
            downloaded.append(dest_path)
            continue

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(".pt.tmp")
        if tmp_path.exists():
            tmp_path.unlink()

        cmd = [
            gh_bin,
            "release",
            "download",
            tag,
            "--repo",
            repo,
            "--pattern",
            asset_name,
            "--output",
            str(tmp_path),
            "--clobber",
        ]
        print(f"[download] {tag}/{asset_name} -> {dest_path}", flush=True)
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            if tmp_path.exists():
                tmp_path.unlink()
            err_msg = (result.stderr or result.stdout or "").strip()
            print(f"ERROR: Failed to download {asset_name} from {repo}@{tag}: {err_msg}", file=sys.stderr)
            print_fallback_instructions(repo, tag, plan)
            raise RuntimeError(f"Failed to download {asset_name}: {err_msg}")

        tmp_path.replace(dest_path)
        size_mb = dest_path.stat().st_size / (1024 * 1024)
        print(f"[ok] Saved {dest_path} ({size_mb:.1f} MiB)", flush=True)
        downloaded.append(dest_path)

    return downloaded


def main() -> None:
    parser = argparse.ArgumentParser(description="Download MediScan AI research skin model checkpoints from GitHub Releases")
    parser.add_argument("--version", choices=("4class", "6class"), default="4class")
    parser.add_argument("--repo", type=str, default=DEFAULT_REPO)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    fetch_models(version=args.version, repo=args.repo, force=args.force)


if __name__ == "__main__":
    main()
