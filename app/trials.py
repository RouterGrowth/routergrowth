"""Trials handed out by the hosted operator are not part of the open-source router:
no workspace mints them, so the MCP trial tools never show."""


PRESETS: dict[str, dict] = {}


def is_minter(auth) -> bool:
    return False
