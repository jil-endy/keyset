"""Run by the Render cron job: asks the web service to send today's reminders.

Render cron jobs can't open the web service's disk (where the database lives), so instead of running
app.reminders directly, this calls the secret-protected URL on the web service. Exits non-zero on failure
so the run shows as failed in Render.

    python -m app.cron_ping
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    app_url = os.environ.get("APP_URL", "").rstrip("/")
    secret = os.environ.get("CRON_SECRET", "")
    if not app_url or not secret:
        print("APP_URL and CRON_SECRET must both be set.", file=sys.stderr)
        return 2
    request = urllib.request.Request(f"{app_url}/internal/cron/daily", method="POST", data=b"",
                                     headers={"Authorization": f"Bearer {secret}", "User-Agent": "keyset-cron"})
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            print(response.read().decode())
            return 0
    except urllib.error.HTTPError as exc:
        print(f"Daily job answered {exc.code}: {exc.read().decode()[:500]}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"Couldn't reach {app_url}: {exc.reason}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
