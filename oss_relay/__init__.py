"""oss-relay - contribute to GitHub from locked-down corporate networks.

Everything goes through the GitHub REST API by shelling out to the `gh` CLI,
so the git protocol is never used and no token ever enters this process.
"""

__version__ = "0.1.0"
