"""Start the app: python -m app [--port 8765] [--profile NAME] [--no-browser]"""
import argparse
import threading
import webbrowser

import uvicorn

from .aws import Aws
from .server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(description="AWS Cleanup: review the weekly AWS report and clean up resources.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--profile", help="AWS profile to start with (default: your normal AWS credential chain)")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    aws = Aws()
    if args.profile:
        aws.set_profile(args.profile)
    url = f"http://127.0.0.1:{args.port}"
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"AWS Cleanup running at {url}  (Ctrl+C to stop)")
    # Bound to 127.0.0.1 only: never reachable from other machines.
    uvicorn.run(create_app(aws=aws), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
