"""PyInstaller entry point for the bundled local service."""

import sys


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--inbox-extract-worker":
        from server.inbox_extract import worker_main

        worker_main(sys.argv[2:])
    else:
        from server.desktop import main

        main()
