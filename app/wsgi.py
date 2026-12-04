"""WSGI entrypoint: ``python -m app.wsgi`` or gunicorn ``app.wsgi:app``."""

import os

from . import create_app

app = create_app(os.environ.get("DATA_DIR", "/data"))

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
