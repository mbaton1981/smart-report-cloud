"""SQLite and TCP boundaries for the synthetic QA run and its child interpreters."""
import ipaddress
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit


active_root = None


def _check(event, args):
    if active_root is None:
        return
    if event == "sqlite3.connect":
        name = os.fsdecode(args[0])
        if name == ":memory:":
            return
        if name.startswith("file:"):
            uri = urlsplit(name)
            name = unquote(uri.path)
            if uri.netloc:
                raise PermissionError("QA: SQLite outside isolated root")
            if os.name == "nt" and name.startswith("/") and name[2:3] == ":":
                name = name[1:]
        if not Path(name).resolve().is_relative_to(active_root):
            raise PermissionError("QA: SQLite outside isolated root")
    elif event == "socket.connect":
        address = args[1]
        if isinstance(address, tuple):
            host = address[0]
            if host == "localhost":
                return
            try:
                if ipaddress.ip_address(host).is_loopback:
                    return
            except ValueError:
                pass
        raise PermissionError("QA: connections must use loopback")


sys.addaudithook(_check)
if __name__ == "sitecustomize":
    active_root = Path(os.environ["SMARTREPORT_QA_ROOT"]).resolve()
