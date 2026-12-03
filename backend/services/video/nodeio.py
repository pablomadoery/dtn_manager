"""How the video service talks to a node.

:class:`NodeIO` is the narrow interface the service needs: run a command,
spawn a detached one, read a file's bytes, write a file. Production uses
:class:`DockerNodeIO` (docker exec / put_archive through DockerManager's single
argv-only exec chokepoint). Tests substitute other implementations — e.g. one
that runs real ION nodes in Linux namespaces — so the full service logic is
exercised against real ION without Docker.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import time
from abc import ABC, abstractmethod
from pathlib import PurePosixPath


class NodeIO(ABC):
    #: Directory under which per-stream directories live on the node.
    video_root: str = "/ion-runtime/video"
    #: Where the dtnvideo agent lives on the node.
    agent_path: str = "/opt/dtnvideo/dtnvideo.py"
    #: The node's ion.log (ION writes it in its working directory).
    ion_log: str = "/ion-runtime/ion.log"
    python: str = "python3"

    @abstractmethod
    def run(self, argv: list[str], stdin: str | None = None,
            timeout: int = 20) -> subprocess.CompletedProcess:
        """Run a command to completion (text mode, never raises on rc != 0)."""

    @abstractmethod
    def spawn(self, argv: list[str]) -> None:
        """Start a long-running command detached from this call."""

    @abstractmethod
    def read_bytes(self, path: str, timeout: int = 60) -> bytes | None:
        """Return a file's content, or None if it cannot be read."""

    @abstractmethod
    def put_file(self, path: str, data: bytes, mode: int = 0o644) -> None:
        """Create/replace a file (parent directories are created)."""

    @abstractmethod
    def put_local_file(self, path: str, local_path: str, mode: int = 0o644) -> None:
        """Copy a (possibly large) local file onto the node."""

    # ── Helpers built on the primitives ───────────────────────────

    def agent_argv(self, *args: str) -> list[str]:
        return [self.python, self.agent_path, *args]

    def agent_json(self, *args: str, timeout: int = 30):
        res = self.run(self.agent_argv(*args), timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(
                f"dtnvideo {args[0] if args else ''} failed "
                f"(rc {res.returncode}): {(res.stderr or res.stdout).strip()[-300:]}")
        return json.loads(res.stdout)

    def ion_admin(self, tool: str, command: str) -> subprocess.CompletedProcess:
        return self.run([tool], stdin=command + "\n", timeout=20)

    def stream_dir(self, stream_id: int) -> str:
        return str(PurePosixPath(self.video_root) / str(int(stream_id)))


def _tar_single(path: str, data: bytes, mode: int) -> bytes:
    """A tar archive holding ``path`` (relative to /) plus its parent dirs."""
    buf = io.BytesIO()
    rel = PurePosixPath(path.lstrip("/"))
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for parent in reversed(list(rel.parents)[:-1]):
            info = tarfile.TarInfo(str(parent))
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = int(time.time())
            tar.addfile(info)
        info = tarfile.TarInfo(str(rel))
        info.size = len(data)
        info.mode = mode
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class DockerNodeIO(NodeIO):
    """NodeIO for an ION node container, via DockerManager's exec chokepoint."""

    def __init__(self, manager, container_name: str):
        self.manager = manager
        self.container_name = container_name

    def run(self, argv, stdin=None, timeout=20):
        return self.manager._exec(self.container_name, argv, stdin=stdin,
                                  timeout=timeout, ignore_errors=True)

    def spawn(self, argv):
        self.manager._exec_detached(self.container_name, argv)

    def read_bytes(self, path, timeout=60):
        res = self.manager._exec(self.container_name, ["cat", path],
                                 timeout=timeout, ignore_errors=True, binary=True)
        return res.stdout if res.returncode == 0 else None

    def _container(self):
        return self.manager.client.containers.get(self.container_name)

    def put_file(self, path, data, mode=0o644):
        if not self._container().put_archive("/", _tar_single(path, data, mode)):
            raise RuntimeError(f"could not write {path} on {self.container_name}")

    def put_local_file(self, path, local_path, mode=0o644):
        rel = path.lstrip("/")
        # Spool the archive to disk so large uploads never sit in memory.
        with tempfile.TemporaryFile() as spool:
            with tarfile.open(fileobj=spool, mode="w") as tar:
                for parent in reversed(list(PurePosixPath(rel).parents)[:-1]):
                    info = tarfile.TarInfo(str(parent))
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    tar.addfile(info)
                with open(local_path, "rb") as src:
                    info = tar.gettarinfo(fileobj=src, arcname=rel)
                    info.mode = mode
                    info.uid = info.gid = 0
                    info.uname = info.gname = "root"
                    tar.addfile(info, src)
            spool.seek(0)
            if not self._container().put_archive("/", spool):
                raise RuntimeError(f"could not copy {local_path} to {self.container_name}")


class LocalNodeIO(NodeIO):
    """NodeIO that runs commands on this host, optionally wrapped by a prefix
    (e.g. ``["nsenter", "--ipc=...", "--"]``). Used by the end-to-end tests."""

    def __init__(self, video_root: str, ion_log: str, agent_path: str,
                 prefix: list[str] | None = None, env: dict | None = None,
                 python: str = "python3"):
        self.video_root = video_root
        self.ion_log = ion_log
        self.agent_path = agent_path
        self.prefix = list(prefix or [])
        self.env = env
        self.python = python

    def run(self, argv, stdin=None, timeout=20):
        try:
            return subprocess.run(self.prefix + list(argv), input=stdin,
                                  capture_output=True, text=True,
                                  timeout=timeout, env=self.env)
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(argv, 124, "", f"timeout: {e}")

    def spawn(self, argv):
        subprocess.Popen(self.prefix + list(argv), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=self.env)

    def read_bytes(self, path, timeout=60):
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def put_file(self, path, data, mode=0o644):
        import os
        os.makedirs(str(PurePosixPath(path).parent), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        os.chmod(path, mode)

    def put_local_file(self, path, local_path, mode=0o644):
        import os
        os.makedirs(str(PurePosixPath(path).parent), exist_ok=True)
        shutil.copyfile(local_path, path)
        os.chmod(path, mode)
