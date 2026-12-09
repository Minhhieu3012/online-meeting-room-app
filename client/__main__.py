"""Entry point allowing `python -m client` (and PyInstaller builds) to launch HPH Meet."""
import multiprocessing

from client.app import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
