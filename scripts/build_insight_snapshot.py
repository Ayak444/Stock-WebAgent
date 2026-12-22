"""Optional Render build step. An upstream outage must not fail deployment."""
from datetime import datetime, timezone
import json

from insight_bootstrap import BUILD_FILE, MAX_BYTES, valid_snapshot
from market_insights import market_insights


def main():
    try:
        BUILD_FILE.parent.mkdir(parents=True, exist_ok=True)
        BUILD_FILE.unlink(missing_ok=True)
        payload = market_insights.overview()
        now = datetime.now(timezone.utc)
        payload["cache"] = {"generated_at": now.isoformat()}
        if valid_snapshot(payload, "build", now):
            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(raw) <= MAX_BYTES:
                tmp = BUILD_FILE.with_suffix(".tmp")
                tmp.write_bytes(raw)
                tmp.replace(BUILD_FILE)
                print("Complete public market snapshot prepared.")
                return
    except Exception:
        pass
    print("No complete build snapshot available. Runtime refresh will continue.")


if __name__ == "__main__":
    main()
