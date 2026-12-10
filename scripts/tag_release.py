from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

ARG_VERSION_LINE = re.compile(r"^ARG VERSION=(\d+\.\d+\.\d+)$", re.MULTILINE)
# tools' template currently writes space syntax while master uses '='; accept both.
CITUS_VERSION_LINE = re.compile(
    r"^ENV CITUS_VERSION[= ]\$\{VERSION\}\.citus-(\d+)$", re.MULTILINE
)
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def run_git(
    repo_dir: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=check,
        capture_output=True,
        text=True,
    )


def parse_dockerfile_release(
    dockerfile_content: str, source: str = "Dockerfile"
) -> tuple[str, int]:
    """Return (version, package_revision) from tools-generated Dockerfile lines."""
    version_match = ARG_VERSION_LINE.search(dockerfile_content)
    if not version_match:
        raise ValueError(f"Expected 'ARG VERSION=X.Y.Z' in {source}")
    revision_match = CITUS_VERSION_LINE.search(dockerfile_content)
    if not revision_match:
        raise ValueError(
            f"Expected 'ENV CITUS_VERSION=${{VERSION}}.citus-N' in {source}"
        )
    return version_match.group(1), int(revision_match.group(1))


def resolve_commit(repo_dir: Path, commit_ref: str) -> str:
    return run_git(repo_dir, "rev-parse", "--verify", f"{commit_ref}^{{commit}}").stdout.strip()


def read_parent_dockerfile(repo_dir: Path, commit_sha: str) -> Optional[str]:
    result = run_git(repo_dir, "show", f"{commit_sha}^1:Dockerfile", check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def resolve_remote_tag_commit(tag_name: str, repo_dir: Path) -> Optional[str]:
    """Return the commit SHA a remote tag points to, peeling annotated tags."""
    direct_ref = f"refs/tags/{tag_name}"
    peeled_ref = f"{direct_ref}^{{}}"
    output = run_git(
        repo_dir, "ls-remote", "--tags", "origin", direct_ref, peeled_ref
    ).stdout
    direct_sha: Optional[str] = None
    for line in output.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        sha, ref = parts
        if ref == peeled_ref:
            return sha
        if ref == direct_ref:
            direct_sha = sha
    return direct_sha


def create_and_push_tag(tag_name: str, commit_sha: str, repo_dir: Path) -> None:
    run_git(
        repo_dir,
        "-c",
        f"user.name={BOT_NAME}",
        "-c",
        f"user.email={BOT_EMAIL}",
        "tag",
        "-a",
        tag_name,
        commit_sha,
        "-m",
        f"Release {tag_name}",
    )
    run_git(repo_dir, "push", "origin", f"refs/tags/{tag_name}")


def ensure_release_tag(repo_dir: Path, commit_sha: str) -> tuple[bool, str]:
    """Tag and publish when Dockerfile version or package revision changed vs HEAD^1."""
    commit_sha = resolve_commit(repo_dir, commit_sha)
    dockerfile_ref = f"{commit_sha}:Dockerfile"
    current_content = run_git(repo_dir, "show", dockerfile_ref).stdout
    version, revision = parse_dockerfile_release(current_content, source=dockerfile_ref)

    parent_content = read_parent_dockerfile(repo_dir, commit_sha)
    if parent_content is not None:
        parent_release = parse_dockerfile_release(
            parent_content, source=f"{commit_sha}^1:Dockerfile"
        )
        if (version, revision) == parent_release:
            print(
                f"Dockerfile version {version} (citus-{revision}) is unchanged "
                f"from {commit_sha}^1; skipping."
            )
            return False, ""

    tag_name = f"v{version}"
    existing_commit = resolve_remote_tag_commit(tag_name, repo_dir)
    if existing_commit is None:
        create_and_push_tag(tag_name, commit_sha, repo_dir)
        print(f"Created and pushed tag {tag_name} at {commit_sha}.")
        return True, tag_name

    if existing_commit == commit_sha:
        # Same commit: allow a rerun after a failed image push to publish versioned tags.
        print(
            f"Tag {tag_name} already points to {commit_sha}; "
            "continuing to versioned publish."
        )
        return True, tag_name

    # Never move or force-push an existing git tag; republish from this commit.
    print(
        f"Release changed to {version} (citus-{revision}) while {tag_name} "
        f"already points to {existing_commit}; republishing from {commit_sha} "
        "without moving the tag."
    )
    return True, tag_name


def write_github_output(output_path: Path, should_publish: bool, tag_name: str) -> None:
    publish_value = "true" if should_publish else "false"
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"should_publish={publish_value}\n")
        handle.write(f"tag_name={tag_name}\n")


def parse_arguments(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create a vX.Y.Z git tag from Dockerfile ARG VERSION if missing."
    )
    parser.add_argument(
        "--repo-dir",
        default=".",
        help="Path to the docker repository checkout (default: current directory)",
    )
    parser.add_argument(
        "--commit-sha",
        default=os.environ.get("GITHUB_SHA", ""),
        help="Commit SHA to tag (default: GITHUB_SHA)",
    )
    parser.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
        help="Path to GITHUB_OUTPUT file (default: GITHUB_OUTPUT)",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_arguments(argv)
    commit_sha = args.commit_sha.strip()
    if not commit_sha:
        print("Error: --commit-sha or GITHUB_SHA is required.", file=sys.stderr)
        return 1
    try:
        should_publish, tag_name = ensure_release_tag(Path(args.repo_dir), commit_sha)
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or "").strip()
        message = f"{exc}: {details}" if details else str(exc)
        print(f"Error: {message}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.github_output:
        write_github_output(Path(args.github_output), should_publish, tag_name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
