"""revx-emulator: a local, self-contained test double for the Revolut X REST API.

Nothing in this package ever contacts the real venue. Market data is served
from recorded fixtures; authenticated routes verify Ed25519 request signatures
exactly the way the venue does; order endpoints are pending the matching
engine ticket and answer 501 with a clear body.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
