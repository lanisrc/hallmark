import atexit
from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread


class _DemoHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class DemoArchive:
    def __init__(self):
        self.workspace = TemporaryDirectory(prefix="hallmark-demo-archive-")
        folder = Path(self.workspace.name)
        names = ("a0_i30.txt", "a0_i60.txt", "a1_i30.txt", "a1_i60.txt")
        checksums = []
        for name in names:
            path = folder / name
            path.write_text(f"Synthetic data for {name}\n", encoding="utf-8")
            checksums.append(f"{sha256(path.read_bytes()).hexdigest()}  {name}\n")
        (folder / "sha256sums").write_text("".join(checksums), encoding="utf-8")
        handler = partial(_DemoHandler, directory=str(folder))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        self.closed = False
        atexit.register(self.close)

    def close(self):
        if self.closed:
            return
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.workspace.cleanup()
        self.closed = True
        atexit.unregister(self.close)
