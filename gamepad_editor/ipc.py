"""JSON-lines protocol between the daemon (server) and the editor (client).

Transport
---------
A Unix stream socket at :func:`gamepad_editor.config.socket_path`
(``$XDG_RUNTIME_DIR/gamepad-editor.sock``, mode 0600).  Each message is one
UTF-8 JSON object followed by ``\\n``.  Messages carry a ``"type"`` key;
receivers ignore types and keys they do not know, so either side can be
extended without breaking the other.

Editor -> daemon
----------------
``{"type": "set_profile", "profile": {...}, "saved": bool}``
    Apply this profile immediately (live preview).  ``profile`` has the
    :meth:`Profile.to_dict` shape.  ``saved`` tells the daemon whether the
    editor has written the same profile to disk:

    * ``false``: unsaved preview.  If this client disconnects while still
      unsaved, the daemon reloads the on-disk profile, so closing the editor
      without saving leaves the controller as it was.
    * ``true``: the file on disk matches; nothing is restored on disconnect.

Daemon -> editor
----------------
``{"type": "state", "profile": {...}, "controllers": [{"name": str, "path": str}]}``
    Sent when a client connects, and whenever the active profile or the set
    of grabbed controllers changes (except to the client whose
    ``set_profile`` caused the change).
``{"type": "telemetry", "data": {group: {"in": ..., "out": ...}}}``
    At most 60 times per second while the stick or trigger moves.  For
    sticks, ``in``/``out`` are ``[x, y]`` in [-1, 1] (before and after the
    curve); for triggers they are floats in [0, 1].  Only groups that have
    produced input so far are present.  Telemetry is dropped for a client
    that is not reading its socket.
"""

from __future__ import annotations

import json
from typing import Iterator

#: Upper bound for one buffered, unterminated line.  Real messages are a few
#: kilobytes; this only protects the daemon against a misbehaving client.
MAX_LINE = 1 << 20


def encode(msg: dict) -> bytes:
    """Serialise one message, including its terminating newline."""
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode()


class LineDecoder:
    """Turn a byte stream into decoded messages.

    Socket reads can split a message anywhere or contain several messages;
    :meth:`feed` buffers partial lines across calls.  Lines that are not
    valid JSON objects are skipped silently.
    """

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, data: bytes) -> Iterator[dict]:
        """Add received bytes and yield every complete message.

        Raises ValueError if an unterminated line exceeds MAX_LINE; the caller
        should then drop the connection.
        """
        self._buf += data
        if len(self._buf) > MAX_LINE and b"\n" not in self._buf:
            self._buf = b""
            raise ValueError("message too long")
        while True:
            line, sep, rest = self._buf.partition(b"\n")
            if not sep:
                return
            self._buf = rest
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                yield msg
