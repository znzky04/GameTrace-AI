"""An optional, disposable MySQL 8.4 instance for the local reward lab."""

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def _mysql_paths(binary, workspace):
    """Windows mysqld may truncate non-ASCII arguments. Alias only our own workspace."""
    if os.name != "nt" or (str(workspace).isascii() and str(binary).isascii()):
        yield binary, workspace
        return
    subst = str(Path(os.environ["SystemRoot"]) / "System32" / "subst.exe")
    opts = dict(creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=10)
    for letter in "ZYXWVUTSRQPONMLKJIHGF":
        drive = letter + ":"
        if subprocess.run([subst, drive, str(workspace)], **opts).returncode:
            continue
        alias = Path(drive + "/")
        try:
            if not alias.samefile(workspace):
                raise RuntimeError("Cannot verify temporary MySQL drive")
            exe = (
                alias / binary.relative_to(workspace)
                if binary.is_relative_to(workspace)
                else binary
            )
            if not str(exe).isascii():
                raise ValueError(
                    "Place MySQL binaries in an ASCII-named subfolder of the lab workspace"
                )
            yield exe, alias
        finally:
            if alias.exists() and alias.samefile(workspace):
                subprocess.run([subst, drive, "/D"], check=True, **opts)
        return
    raise RuntimeError("No temporary drive letter available for MySQL")


@contextmanager
def ephemeral_mysql(binary: Path, workspace: Path):
    """Only the directory allocated here is temporary. Never open an existing data dir."""
    import pymysql

    binary = binary.resolve(strict=True)
    workspace = workspace.resolve(strict=True)
    if binary.stem != "mysqld":
        raise ValueError("Provide the path to mysqld")
    if shutil.disk_usage(workspace).free < 20 * 1024**3:
        raise RuntimeError("Insufficient free space for this lab")
    with (
        _mysql_paths(binary, workspace) as (exe, base),
        tempfile.TemporaryDirectory(prefix="innodb-", dir=base) as name,
    ):
        binary = exe
        tmp = Path(name)
        if not tmp.parent.samefile(workspace):
            raise RuntimeError("Unexpected MySQL directory")
        port = _port()
        database = "gametrace_lab"
        root_key, user_key = secrets.token_hex(24), secrets.token_hex(24)
        opts = [
            str(binary),
            "--no-defaults",
            f"--basedir={binary.parent.parent}",
            f"--datadir={tmp / 'data'}",
            f"--tmpdir={tmp}",
            "--skip-log-bin",
            "--innodb-buffer-pool-size=64M",
            "--innodb-redo-log-capacity=32M",
            "--mysqlx=OFF",
            "--max-connections=50",
            "--performance-schema=OFF",
            "--secure-file-priv=NULL",
            "--log-error-verbosity=1",
            *(["--console"] if os.name == "nt" else []),
        ]
        kw = dict(
            cwd=tmp,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        init = subprocess.run([*opts, "--initialize-insecure"], timeout=90, **kw)
        if init.returncode:
            raise RuntimeError(
                "MySQL initialization failed: " + init.stderr.decode(errors="replace")[-900:]
            )
        bootstrap = tmp / "init.sql"
        with bootstrap.open("x", encoding="utf8") as file:
            os.chmod(bootstrap, 0o600)
            file.write(
                f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{root_key}';\n"
                f"CREATE DATABASE {database};\n"
                f"CREATE USER 'gt'@'127.0.0.1' IDENTIFIED BY '{user_key}';\n"
                f"GRANT SELECT, INSERT, UPDATE, CREATE, REFERENCES ON {database}.* "
                "TO 'gt'@'127.0.0.1';\n"
            )
        proc = subprocess.Popen(
            [
                *opts,
                "--bind-address=127.0.0.1",
                f"--port={port}",
                f"--init-file={bootstrap}",
            ],
            **kw,
        )

        def connect():
            return pymysql.connect(
                host="127.0.0.1",
                port=port,
                user="root",
                password=root_key,
                connect_timeout=1,
                read_timeout=3,
                write_timeout=3,
            )

        try:
            for _ in range(160):
                if proc.poll() is not None:
                    tail = proc.stderr.read().decode(errors="replace")[-700:]
                    raise RuntimeError(
                        "MySQL failed to start: "
                        + tail.replace(root_key, "***").replace(user_key, "***")
                    )
                try:
                    with connect() as db, db.cursor() as cur:
                        cur.execute("SELECT @@datadir")
                        if not Path(cur.fetchone()[0]).samefile(tmp / "data"):
                            raise RuntimeError("Unexpected MySQL instance")
                    break
                except pymysql.MySQLError:
                    time.sleep(0.25)
            else:
                raise RuntimeError("Isolated MySQL startup timed out")
            bootstrap.unlink()
            yield f"mysql+pymysql://gt:{user_key}@127.0.0.1:{port}/{database}"
        finally:
            if proc.poll() is None:
                try:
                    with connect() as db, db.cursor() as cur:
                        cur.execute("SELECT @@datadir")
                        if Path(cur.fetchone()[0]).samefile(tmp / "data"):
                            cur.execute("SHUTDOWN")
                except (pymysql.MySQLError, OSError):
                    pass
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
            proc.stderr.close()
