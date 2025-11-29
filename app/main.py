# app/main.py
import os
import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from typing import Optional, List

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

# Optional POSIX resource module (not available on Windows)
try:
    import resource
except Exception:
    resource = None

# --- App setup ---
app = FastAPI(title="codeastras-python-runtime")

# Workspace inside container where backend will mount per-session folder
WORKSPACE_DIR = Path(os.environ.get("WORKSPACE_DIR", "/workspace"))
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

# Default execution limits (can be overridden via env vars)
DEFAULT_CPU_SECONDS = int(os.environ.get("CPU_SECONDS", "5"))           # RLIMIT_CPU seconds
DEFAULT_WALL_SECONDS = int(os.environ.get("WALL_SECONDS", "10"))        # asyncio wall timeout for runs
DEFAULT_MEMORY_BYTES = int(os.environ.get("MEMORY_BYTES", str(256 * 1024 * 1024)))  # 256MB

# --- Helper functions ---

def _resolve_path(rel_path: str, session: Optional[str]) -> Path:
    """
    Resolve a relative path inside the workspace. Prevent escapes with .. checks.
    """
    base = WORKSPACE_DIR
    if session:
        base = base / session
    base.mkdir(parents=True, exist_ok=True)
    candidate = (base / rel_path).resolve()
    # security: ensure candidate is inside base
    if not str(candidate).startswith(str(base.resolve())):
        raise HTTPException(status_code=400, detail="Invalid path")
    return candidate

def _preexec_set_limits():
    """
    preexec_fn for subprocesses: set resource limits (POSIX only).
    """
    if resource is None:
        return
    try:
        # CPU time (seconds)
        resource.setrlimit(resource.RLIMIT_CPU, (DEFAULT_CPU_SECONDS, DEFAULT_CPU_SECONDS))
        # Address space (virtual memory) limit
        resource.setrlimit(resource.RLIMIT_AS, (DEFAULT_MEMORY_BYTES, DEFAULT_MEMORY_BYTES))
        # File size limit (optional) - set to 100MB
        resource.setrlimit(resource.RLIMIT_FSIZE, (100 * 1024 * 1024, 100 * 1024 * 1024))
    except Exception:
        # If setting limits fails, proceed without crashing (container may not allow)
        pass

# --- Virtualenv helpers for per-session venvs ---

def _session_venv_path(session: Optional[str]) -> Path:
    """Return the path where the per-session venv lives."""
    if session:
        return WORKSPACE_DIR / session / ".venv"
    return WORKSPACE_DIR / ".venv"

def _venv_pip_bin(venv_path: Path) -> Path:
    """Return path to pip executable inside venv (posix)."""
    return venv_path / "bin" / "pip"

def _ensure_venv(session: Optional[str]) -> Path:
    """Create a venv in the session workspace if missing, return its path."""
    venv_path = _session_venv_path(session)
    if venv_path.exists():
        return venv_path
    # create venv using the system python in the container
    import venv as pyvenv
    builder = pyvenv.EnvBuilder(with_pip=True)
    builder.create(str(venv_path))
    # pip should now exist, but try to fallback if not
    pip_path = _venv_pip_bin(venv_path)
    if not pip_path.exists():
        try:
            import ensurepip
            ensurepip.bootstrap()
        except Exception:
            pass
    return venv_path

# --- Request/Response models ---

class ExecuteRequest(BaseModel):
    code: str
    filename: Optional[str] = "main.py"
    timeout_seconds: Optional[int] = None
    session: Optional[str] = None

class FilePayload(BaseModel):
    path: str
    content: str
    session: Optional[str] = None

class InstallRequest(BaseModel):
    packages: Optional[List[str]] = None
    use_requirements_file: Optional[bool] = False
    timeout_seconds: Optional[int] = None
    session: Optional[str] = None
    extra_pip_args: Optional[List[str]] = None

class InstallResponse(BaseModel):
    success: bool
    stdout: str
    stderr: str
    timed_out: bool
    venv_path: Optional[str] = None

# --- Endpoints ---

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/execute")
async def execute(req: ExecuteRequest):
    """
    Execute Python code by writing it into a file inside the session workspace,
    then invoking `python <file>`.
    Returns stdout, stderr, exit_code, timed_out.
    """
    session = req.session
    filename = req.filename or "main.py"
    rel_path = filename

    if session:
        (WORKSPACE_DIR / session).mkdir(parents=True, exist_ok=True)

    target_file = _resolve_path(rel_path, session)

    # write the code to file
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(req.code, encoding="utf-8")

    cmd = ["python", str(target_file)]
    wall_timeout = req.timeout_seconds or DEFAULT_WALL_SECONDS

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            preexec_fn=_preexec_set_limits if resource is not None else None,
            cwd=str(target_file.parent)
        )

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=wall_timeout)
            timed_out = False
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            stdout = b""
            stderr = b"Execution timed out"
            timed_out = True

        return JSONResponse(
            {
                "stdout": stdout.decode(errors="replace"),
                "stderr": stderr.decode(errors="replace"),
                "exit_code": proc.returncode,
                "timed_out": timed_out,
                "file": str(target_file.relative_to(WORKSPACE_DIR / session)) if session else str(target_file.name),
            }
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/files")
async def save_file(payload: FilePayload):
    """
    Save a file in the workspace.
    payload.path: relative path like 'src/main.py'
    payload.session: optional session id to isolate workspaces
    """
    target = _resolve_path(payload.path, payload.session)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(payload.content, encoding="utf-8")
    return {"saved": True, "path": str(target)}

@app.get("/files")
async def read_file(path: str, session: Optional[str] = None):
    target = _resolve_path(path, session)
    if not target.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return PlainTextResponse(target.read_text(encoding="utf-8"))

@app.get("/list")
async def list_dir(dir: Optional[str] = None, session: Optional[str] = None):
    base = WORKSPACE_DIR if session is None else (WORKSPACE_DIR / session)
    if dir:
        base = base / dir
    if not base.exists():
        return {"files": []}
    files = []
    for p in sorted(base.rglob("*")):
        files.append({
            "path": str(p.relative_to(WORKSPACE_DIR if session is None else (WORKSPACE_DIR / session))),
            "is_dir": p.is_dir(),
            "size": p.stat().st_size if p.is_file() else None,
        })
    return {"files": files}

# --- /install endpoint for per-session venv installs ---

@app.post("/install", response_model=InstallResponse)
async def install_packages(req: InstallRequest):
    """
    Install Python packages into a per-session virtualenv located at:
      $WORKSPACE_DIR/<session>/.venv

    Request body options:
      - packages: ["numpy==1.26.0", "requests"]
      - use_requirements_file: true to install from workspace/<session>/requirements.txt
      - session: session id string
      - timeout_seconds: wall-time for pip install
      - extra_pip_args: list of extra pip args (server should whitelist allowed flags)
    """
    session = req.session
    if session:
        (WORKSPACE_DIR / session).mkdir(parents=True, exist_ok=True)

    # Create venv if missing
    try:
        venv_path = _ensure_venv(session)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create venv: {e}")

    pip_bin = str(_venv_pip_bin(venv_path))
    if not Path(pip_bin).exists():
        raise HTTPException(status_code=500, detail="pip binary not found in venv")

    # Upgrade pip/setuptools/wheel first (best-effort)
    upgrade_cmd = [pip_bin, "install", "--upgrade", "pip", "setuptools", "wheel"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *upgrade_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            preexec_fn=_preexec_set_limits if resource is not None else None,
        )
        await proc.communicate()
    except Exception:
        # ignore upgrade failure and continue to install (we'll surface install output later)
        pass

    # Build actual install command
    install_cmd = [pip_bin, "install"]

    # Whitelist safe extra pip args (server-side)
    if req.extra_pip_args:
        allowed_flags = {"--no-cache-dir", "--prefer-binary", "--no-deps", "--upgrade", "--only-binary"}
        filtered = []
        for a in req.extra_pip_args:
            if a.split("=")[0] in allowed_flags:
                filtered.append(a)
        install_cmd.extend(filtered)

    if req.use_requirements_file:
        req_file = _resolve_path("requirements.txt", session)
        if not req_file.exists():
            raise HTTPException(status_code=404, detail="requirements.txt not found in session workspace")
        install_cmd.extend(["-r", str(req_file)])
    elif req.packages:
        install_cmd.extend(req.packages)
    else:
        raise HTTPException(status_code=400, detail="No packages provided and use_requirements_file is false")

    wall_timeout = req.timeout_seconds or 300  # default 5 minutes
    timed_out = False
    try:
        proc = await asyncio.create_subprocess_exec(
            *install_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            preexec_fn=_preexec_set_limits if resource is not None else None,
            cwd=str(venv_path),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=wall_timeout)
            timed_out = False
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            stdout = b""
            stderr = b"Installation timed out"
            timed_out = True
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Installation failed: {e}")

    success = (proc.returncode == 0) and (not timed_out)

    return InstallResponse(
        success=success,
        stdout=stdout.decode(errors="replace"),
        stderr=stderr.decode(errors="replace"),
        timed_out=timed_out,
        venv_path=str(venv_path),
    )

# --- WebSocket interactive terminal (simple python -i proxy) ---

@app.websocket("/ws/term")
async def websocket_term(ws: WebSocket):
    """
    WebSocket protocol (simple):
    - Client connects
    - Server spawns `python -i` subprocess
    - Client sends text messages: they are forwarded to stdin
    - Server sends stdout/stderr back as text messages
    - Client can send JSON control messages: {"cmd":"exit"} or {"cmd":"run","code":"..."}
    """
    await ws.accept()
    session_dir = Path(tempfile.mkdtemp(prefix="pyterm_"))
    proc = await asyncio.create_subprocess_exec(
        "python", "-i",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(session_dir)
    )

    async def read_output():
        try:
            while True:
                data = await proc.stdout.readline()
                if not data:
                    break
                try:
                    await ws.send_text(data.decode(errors="replace"))
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    reader_task = asyncio.create_task(read_output())

    try:
        while True:
            msg = await ws.receive_text()
            # allow JSON control messages
            try:
                j = json.loads(msg)
                if isinstance(j, dict) and j.get("cmd") == "exit":
                    proc.terminate()
                    break
                elif isinstance(j, dict) and j.get("cmd") == "run":
                    code = j.get("code", "")
                    if code and proc.stdin:
                        proc.stdin.write(code.encode() + b"\n")
                        await proc.stdin.drain()
                    continue
            except Exception:
                # not JSON — treat as raw input line
                pass

            if proc.stdin:
                proc.stdin.write(msg.encode() + b"\n")
                await proc.stdin.drain()
    except WebSocketDisconnect:
        pass
    finally:
        try:
            reader_task.cancel()
        except Exception:
            pass
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            shutil.rmtree(session_dir)
        except Exception:
            pass
        try:
            await ws.close()
        except Exception:
            pass
