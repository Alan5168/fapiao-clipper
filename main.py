#!/usr/bin/env python3
"""仓库入口，默认使用本项目的配置文件。"""

from pathlib import Path

from invoice_clipper.cli import main as run_cli


def main():
    run_cli(Path(__file__).resolve().parent / "config" / "config.yaml")


if __name__ == "__main__":
    main()
