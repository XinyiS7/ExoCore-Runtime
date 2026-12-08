"""Re-export of provider-neutral AttachmentStore for AGY callers."""

from __future__ import annotations

import sys

from exocore_runtime.providers import attachments as _attachments

sys.modules[__name__] = _attachments
