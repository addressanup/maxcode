"""Finite diagnostic child: deterministic ASCII output, no files or descendants."""

import argparse
import os
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--steps", type=int, required=True)
    parser.add_argument("--interval-ms", type=int, required=True)
    args = parser.parse_args()
    for step in range(args.steps):
        os.write(1, ("tick %04d\n" % (step + 1)).encode("ascii"))
        time.sleep(args.interval_ms / 1000)


if __name__ == "__main__":
    main()
