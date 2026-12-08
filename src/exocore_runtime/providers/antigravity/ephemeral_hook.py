"""AGY PreInvocation hook entry point over provider-neutral EphemeralMailbox."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from exocore_runtime.providers.ephemeral_mailbox import (
    _CLAIMED_FILE,
    _IDENTITY_FILE,
    _PENDING_FILE,
    _RECEIPT_FILE,
    EphemeralMailbox,
    _atomic_write,
    _canonical_bytes,
    _payload_hash,
    _read_object,
    _unlink_if_present,
    consume_for_hook,
)

__all__ = [
    "EphemeralMailbox",
    "consume_for_hook",
    "main",
]

def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--mailbox-root", required=True)
    arguments = parser.parse_args()
    try:
        result = consume_for_hook(Path(arguments.mailbox_root))
    except Exception:
        result = {}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
