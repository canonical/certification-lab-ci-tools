"""Helper for working with Checkbox versions from the GitHub repository."""

import logging
import os
from collections.abc import Iterable

from github import Auth, Github
from packaging.version import Version

GH_TOKEN_ENV_VAR = "GITHUB_TOKEN"

logger = logging.getLogger(__name__)


class CheckboxVersionHelper:
    """Helper for resolving Checkbox versions to specific GitHub commits.
    Authentication:
        Set GITHUB_TOKEN environment variable to authenticate with GitHub API
        and avoid rate limits (60 requests/hour without auth, 5000 with auth).
    """

    def __init__(self):
        gh_token = os.environ.get(GH_TOKEN_ENV_VAR)

        if gh_token:
            auth = Auth.Token(gh_token)
            self.repo = Github(auth=auth).get_repo("canonical/checkbox")
        else:
            logger.warning(
                f"{GH_TOKEN_ENV_VAR} not set. This may result in rate limit exhaustion."
            )
            self.repo = Github().get_repo("canonical/checkbox")

    @staticmethod
    def get_release_and_offset(version: str) -> tuple[Version, int]:
        """Extract release version and dev offset from a version string."""
        version = Version(version)
        return Version(".".join(map(str, version.release))), version.dev or 0

    def get_tags(self) -> Iterable[Version]:
        """Get all version tags from the repository, sorted newest first."""
        return sorted(
            (
                Version(tag.name)
                for tag in self.repo.get_tags()
                if tag.name.startswith("v")
            ),
            reverse=True,
        )

    @staticmethod
    def get_previous_tag(tags: Iterable[str], version: Version) -> Version | None:
        """Find the most recent tag before the given version."""
        return next((tag for tag in tags if tag < version), None)

    def get_release_branch(self, checkbox_major: str) -> str:
        """Get the release/XX branch for the current checkbox major if any

        Some versions of Checkbox are isolated to their own branch, this
        returns the name of the appropriate branch or `main` if none.
        """
        isolated = {"16"}
        if checkbox_major in isolated:
            logger.info(f"Using release branch release/{checkbox_major}")
            return f"release/{checkbox_major}"
        return "main"

    def get_commit_for_version(self, version: str, os_version: str):
        """Resolve a Checkbox version to its corresponding commit SHA."""
        release, offset = self.get_release_and_offset(version)
        tags = list(self.get_tags())
        if Version(version) == release and release in tags:
            return self.repo.get_commit(f"v{release}").sha
        previous = self.get_previous_tag(tags, release)
        if not previous:
            raise ValueError(
                f"Unable to locate a previous tag for the version: {release}"
            )
        if offset == 0:
            return self.repo.get_commit(f"v{previous}").sha
        release_branch = self.get_release_branch(os_version)
        comparison = self.repo.compare(f"v{previous}", release_branch)
        return self.find_commit_with_count(comparison.commits, offset)

    @staticmethod
    def find_commit_with_count(commits: Iterable, count: int) -> str:
        """Find the branch commit X for which `git rev-list --count tag..X`
        equals `count`, given the commits of a tag...branch comparison.

        devN is that count (see Checkbox's tools/release/get_version.py),
        not a position in the comparison: the tag is always taken from main,
        so it may not be an ancestor of a release branch, and merged branches
        interleave their commits by date. Walk the first-parent chain from
        the branch head and count each candidate's ancestors instead.
        """
        parents = {c.sha: [p.sha for p in c.parents] for c in commits}
        merged = {p for ps in parents.values() for p in ps}
        heads = [sha for sha in parents if sha not in merged]
        if len(heads) != 1:
            raise ValueError(f"Expected a single branch head, found: {heads}")

        def ancestor_count(sha: str) -> int:
            seen, stack = set(), [sha]
            while stack:
                current = stack.pop()
                if current in parents and current not in seen:
                    seen.add(current)
                    stack.extend(parents[current])
            return len(seen)

        candidate = heads[0]
        while candidate in parents:
            found = ancestor_count(candidate)
            if found == count:
                return candidate
            if found < count:
                break
            candidate = parents[candidate][0] if parents[candidate] else None
        raise ValueError(f"No commit found {count} commits after the tag")
