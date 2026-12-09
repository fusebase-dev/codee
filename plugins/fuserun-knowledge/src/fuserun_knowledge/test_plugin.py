import json
import unittest
from unittest.mock import patch

from fuserun_knowledge.plugin import (
    DEFAULT_URL, KnowledgePlugin, _rpc_payload, probe)


class ServersTest(unittest.TestCase):
    def test_no_token_means_no_server(self) -> None:
        self.assertEqual(KnowledgePlugin().mcp_servers({"url": DEFAULT_URL}), [])

    def test_a_token_registers_the_knowledge_server(self) -> None:
        servers = KnowledgePlugin().mcp_servers({
            "url": "https://kb.example/mcp",
            "token": " secret ",
        })
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0].name, "knowledge")
        self.assertEqual(servers[0].url, "https://kb.example/mcp")
        self.assertEqual(servers[0].headers["Authorization"], "Bearer secret")


class ProbeTest(unittest.TestCase):
    def test_initialize_json_names_the_server(self) -> None:
        response = _response(200, json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"serverInfo": {"name": "knowledge-base"}},
        }))
        with patch("fuserun_knowledge.plugin.requests.post", return_value=response):
            self.assertEqual(probe(DEFAULT_URL, "t"), "Connected to knowledge-base.")

    def test_a_refused_token_is_reported(self) -> None:
        response = _response(401, "")
        with patch("fuserun_knowledge.plugin.requests.post", return_value=response):
            with self.assertRaises(RuntimeError) as raised:
                probe(DEFAULT_URL, "t")
        self.assertIn("refused", str(raised.exception))

    def test_an_sse_payload_counts_as_connected(self) -> None:
        body = "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}\n"
        self.assertEqual(_rpc_payload(_response(200, body))["result"], {})


class _Response:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text


def _response(status_code: int, text: str) -> _Response:
    return _Response(status_code, text)


if __name__ == "__main__":
    unittest.main()
