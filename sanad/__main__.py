"""`python -m sanad` starts the server.

The web app keeps connections to this server open and uses them again. If the server closed one in the
moment a request is sent, that request would be lost. So idle connections live longer here than there,
and the Keep-Alive header says how long.
"""

import os

import uvicorn

KEEP_ALIVE_SECONDS = 75


def main() -> None:
    uvicorn.run(
        "sanad.main:create_app",
        factory=True,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "4021")),
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
        timeout_graceful_shutdown=5,
        headers=[("Keep-Alive", f"timeout={KEEP_ALIVE_SECONDS}")],
        log_config=None,
    )


if __name__ == "__main__":
    main()
