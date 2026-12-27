"""Stand-in for `copilot login --device-code`: behaviour chosen by the first argument."""

import json
import os
import sys
import time


def main():
    mode = sys.argv[1]
    url = "https://example.net/device" if mode == "evil-url" else "https://github.com/login/device"
    if mode == "silent-fail":
        sys.exit(1)
    print(f"To authenticate, visit {url} and enter code ABCD-1234", flush=True)
    print("Waiting for authorization...", flush=True)
    if mode in ("wait", "evil-url"):
        time.sleep(60)
    if mode == "fail":
        sys.exit(1)
    if mode == "approve-later":
        gate = sys.argv[2]
        while not os.path.exists(gate):
            time.sleep(0.02)
    config = {"lastLoggedInUser": {"host": "https://github.com", "login": "octo-user"}}
    with open(os.path.join(os.environ["COPILOT_HOME"], "config.json"), "w", encoding="utf-8") as handle:
        handle.write("// managed by the CLI\n" + json.dumps(config))


if __name__ == "__main__":
    main()
