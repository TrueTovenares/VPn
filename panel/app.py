"""Точка входа веб-панели AWG Router.

Gunicorn запускает ``app:app``; код приложения живёт в пакете ``awgweb``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PANEL_DIR = Path(__file__).resolve().parent
if str(PANEL_DIR) not in sys.path:
    sys.path.insert(0, str(PANEL_DIR))

from awgweb.core.config import get_config  # noqa: E402
from awgweb.core.logging import setup_logging  # noqa: E402
from awgweb.web.app import QuietHandler, create_app  # noqa: E402

os.umask(0o077)

app = create_app()

if __name__ == "__main__":
    config = get_config()
    logger = setup_logging()
    ssl_ctx = None
    if config.tls_cert and config.tls_key:
        ssl_ctx = (config.tls_cert, config.tls_key)
        scheme = "https"
    else:
        scheme = "http"
        logger.warning("TLS is not configured — serving plain HTTP")
    logger.info(
        "Serving on %s://%s:%s (auth user: %s)",
        scheme,
        config.web_bind,
        config.web_port,
        config.web_user,
    )
    app.run(
        host=config.web_bind,
        port=config.web_port,
        threaded=True,
        debug=False,
        ssl_context=ssl_ctx,
        request_handler=QuietHandler,
    )
