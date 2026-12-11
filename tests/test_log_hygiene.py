import logging


def test_http_client_request_lines_are_not_logged(client):
    for name in ("httpx", "httpcore"):
        assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
    assert logging.getLogger("httpx").level == logging.WARNING
