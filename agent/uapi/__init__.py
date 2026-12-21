"""Universal API Agent (uapi)."""

__version__ = "0.1.0"

# On-disk registry format. Bump with a migration when the shape changes.
FORMAT_VERSION = 1
# Bump whenever an adapter or resolver changes what it extracts. A mismatch
# with the saved registry forces a full rescan (cached facts are discarded).
PARSER_VERSION = 2  # 2: Express reads res.type()/res.set('Content-Type') in response chains
