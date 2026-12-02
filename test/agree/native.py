"""Isolated native MillenniumDB execution; never replace errors with empty rows."""
from __future__ import annotations

import csv
import http.client
import io
import socket
import subprocess
import time
from pathlib import Path


class ExecutionError(RuntimeError):
    pass


class Millennium:
    def __init__(self, binary: Path, graph: Path, directory: Path, timeout: float = 30):
        self.binary = Path(binary).resolve()
        self.graph = Path(graph).resolve()
        self.directory = Path(directory)
        self.timeout = timeout
        self.process = None
        self.log = None

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        database = self.directory / "db"
        if database.exists():
            raise ExecutionError(f"Refusing to reuse potentially stale database: {database}")
        imported = subprocess.run(
            [str(self.binary), "import", str(self.graph), str(database)],
            capture_output=True, text=True, timeout=max(60, self.timeout),
        )
        (self.directory / "import.log").write_text(imported.stdout + imported.stderr)
        if imported.returncode:
            raise ExecutionError(f"MDB import failed ({imported.returncode}): {imported.stderr[-2000:]}")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.log = (self.directory / "server.log").open("w")
        self.process = subprocess.Popen(
            [str(self.binary), "server", str(database), "--port", str(self.port),
             "--threads", "1", "--browser", "false", "--timeout", str(int(self.timeout))],
            stdout=self.log, stderr=self.log,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise ExecutionError(f"MDB exited during startup: {self.process.returncode}")
                try:
                    with socket.create_connection(("127.0.0.1", self.port), timeout=.2):
                        return self
                except OSError:
                    time.sleep(.05)
            raise ExecutionError("MDB startup timed out")
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def query(self, text: str) -> dict:
        if self.process.poll() is not None:
            raise ExecutionError(f"MDB process exited: {self.process.returncode}")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout + 2)
        try:
            connection.request("POST", "/", body=text.encode("utf-8"),
                               headers={"Accept": "text/csv", "Content-Type": "text/plain; charset=utf-8"})
            response = connection.getresponse()
            body = response.read().decode("utf-8")
            if response.status != 200:
                raise ExecutionError(f"MDB HTTP {response.status}: {body[:2000]}")
            records = list(csv.reader(io.StringIO(body)))
            if not records:
                raise ExecutionError("MDB returned no CSV header")
            if any(len(row) != len(records[0]) for row in records[1:] if row):
                raise ExecutionError(f"Malformed MDB CSV: {body[:2000]}")
            return {"columns": records[0], "rows": [r for r in records[1:] if r], "raw": body}
        finally:
            connection.close()

    def __exit__(self, *args):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if self.log is not None:
            self.log.close()


def read_csv(path: Path) -> dict:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        rows = [r for r in csv.reader(handle) if r]
    if not rows:
        raise ExecutionError(f"Missing CSV header: {path}")
    return {"columns": rows[0], "rows": rows[1:]}
