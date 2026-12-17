"""In-process capture of outbound Chatwoot and WhatsApp sends.

The staging simulator sets the context vars. Production leaves them unset,
so the send functions behave as before.
"""

import contextvars
from typing import Any, Dict, Optional

capture_events: contextvars.ContextVar = contextvars.ContextVar("ihc_capture_events", default=None)
sim_images: contextvars.ContextVar = contextvars.ContextVar("ihc_sim_images", default=None)


def record(kind: str, **fields) -> Optional[Dict[str, Any]]:
    bucket = capture_events.get()
    if bucket is None:
        return None
    event = {"kind": kind}
    event.update(fields)
    bucket.append(event)
    return {"captured": True, "id": f"sim-{len(bucket)}"}


def simulated_image(url: str):
    images = sim_images.get()
    if not isinstance(images, dict):
        return None
    payload = images.get(str(url))
    if payload is None:
        return None

    class _Body:
        content = payload

    return _Body()
