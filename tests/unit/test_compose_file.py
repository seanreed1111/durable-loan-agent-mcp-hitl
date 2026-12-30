import re

from tests.support import ROOT


def test_only_this_computer_can_connect_to_a_published_port() -> None:
    ports = re.findall(r'^\s+- "(\S+:\d+)"', (ROOT / "compose.yaml").read_text(), re.MULTILINE)
    assert len(ports) == 2  # Postgres and the job API. The MCP servers have none.
    assert all(port.startswith("127.0.0.1:") for port in ports)
