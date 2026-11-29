"""Expose the bridge to a configured native Antigravity session over MCP stdio."""

import argparse
import sys
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harnessroom.__main__ import read_config
from harnessroom.mcp import serve


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--session", type=UUID, required=True)
    args = parser.parse_args()
    config = read_config(args.config)
    if not config.get("allow_project"):
        parser.error("Set allow_project in the HarnessRoom configuration.")
    sender = f"antigravity:{args.session}"
    serve(config, sender)


if __name__ == "__main__":
    main()
