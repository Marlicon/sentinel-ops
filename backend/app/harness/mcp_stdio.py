"""MCP stdio 入口：python -m app.harness.mcp_stdio。"""

from app.harness.mcp_tools import build_server


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
