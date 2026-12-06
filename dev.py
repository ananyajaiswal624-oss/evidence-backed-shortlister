"""Run the app on your own computer: python dev.py  (reads .env.local if present)."""
import os

if os.path.exists(".env.local"):
    for line in open(".env.local"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

from api.index import app, DB  # noqa: E402

if __name__ == "__main__":
    DB.__init__()  # pick up env vars loaded above
    app.run(host="127.0.0.1", port=5057, debug=False)
