"""What decides an IDE-layer failure: the sandbox IDE's threads, its log and what it shows (issue 21).

Called when the IDE does not start (robot-server never answers) and when the UI test's
``signInAgain`` entry point fails. Each capture writes into one directory and never raises:

* ``threads.txt``: a thread dump of this run's IDE JVM. ``jstack`` (from ``PATH`` or
  ``JAVA_HOME``) when it attaches; otherwise ``SIGQUIT``, which makes the JVM print the dump
  to its own stdout, the gate's ``ui-ide.log`` (the lines added after the signal are copied).
* ``idea-log-tail.txt``: the last lines of the sandbox's ``idea.log``.
* ``ui-dump.txt`` and ``window-<n>.png``: every visible window's component tree (class,
  name, visible text of labels and buttons, enabled state) and a painting of it, made by
  the robot-server's own ``POST /js/execute`` with a script that writes the files itself
  (its answers are Java-serialised). Skipped when robot-server does not answer; a blocked
  EDT shows in ``threads.txt`` instead.

Only this run's IDE is touched: its process is found by its unique ``-Duser.home`` and robot
port (``ide_steps.ide_pids``). Nothing here types, clicks or closes a dialog.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

#: How many ``idea.log`` lines are kept.
LOG_TAIL_LINES = 400
#: How long robot-server may take to paint and dump (a blocked EDT never answers).
ROBOT_TIMEOUT_SECONDS = 20.0

#: Rhino script run inside the IDE by robot-server: dump every visible window's component tree to
#: ``ui-dump.txt`` and paint it to ``window-<n>.png`` under ``OUT``. ``var`` only (Rhino binds a loop
#: ``const`` once); ``isVisible`` because ``isShowing`` is false in the sandbox.
DUMP_SCRIPT = r"""
var out = new java.io.File(OUT);
out.mkdirs();
var lines = new java.util.ArrayList();
function text(component) {
    try { if (component.getText) { var t = component.getText(); if (t != null) return String(t).substring(0, 200); } } catch (e) {}
    return "";
}
function walk(component, depth) {
    if (!component.isVisible()) return;
    var pad = ""; for (var i = 0; i < depth; i++) pad += "  ";
    lines.add(pad + component.getClass().getName() + " name=" + component.getName() + " enabled="
              + component.isEnabled() + " text=" + JSON.stringify(text(component)));
    if (component.getComponents) {
        var children = component.getComponents();
        for (var c = 0; c < children.length; c++) walk(children[c], depth + 1);
    }
}
var windows = java.awt.Window.getWindows();
var shown = 0;
for (var w = 0; w < windows.length; w++) {
    var window = windows[w];
    if (!window.isVisible()) continue;
    shown++;
    lines.add("WINDOW " + shown + " " + window.getClass().getName() + " title="
              + JSON.stringify(window.getTitle ? String(window.getTitle()) : "") + " size="
              + window.getWidth() + "x" + window.getHeight() + " focused=" + window.isFocused());
    walk(window, 1);
    try {
        var image = new java.awt.image.BufferedImage(Math.max(1, window.getWidth()), Math.max(1, window.getHeight()),
                                                     java.awt.image.BufferedImage.TYPE_INT_RGB);
        var graphics = image.createGraphics();
        window.paint(graphics);
        graphics.dispose();
        javax.imageio.ImageIO.write(image, "png", new java.io.File(out, "window-" + shown + ".png"));
    } catch (e) { lines.add("  (painting failed: " + e + ")"); }
}
java.nio.file.Files.write(new java.io.File(out, "ui-dump.txt").toPath(), lines);
"""


#: Rhino script: the visible texts and tooltips of every project frame's status bar into ``OUT`` (one JSON list).
STATUS_BAR_SCRIPT = r"""
var texts = [];
function walk(component) {
    if (!component.isVisible()) return;
    try { if (component.getText) { var t = component.getText(); if (t != null && String(t).trim() != "") texts.push(String(t).substring(0, 200)); } } catch (e) {}
    try { if (component.getToolTipText) { var tip = component.getToolTipText(); if (tip != null && String(tip).trim() != "") texts.push("tooltip: " + String(tip).substring(0, 200)); } } catch (e) {}
    if (component.getComponents) {
        var children = component.getComponents();
        for (var c = 0; c < children.length; c++) walk(children[c]);
    }
}
var frames = com.intellij.openapi.wm.WindowManager.getInstance().getAllProjectFrames();
for (var f = 0; f < frames.length; f++) {
    var bar = frames[f].getStatusBar();
    if (bar != null && bar.getComponent() != null) walk(bar.getComponent());
}
java.nio.file.Files.writeString(java.nio.file.Path.of(OUT), JSON.stringify(texts));
"""


#: Rhino script: open FILE of the project at PROJECT in an editor and close it again (an IDE activity the plugin records
#: as ``ide.file.opened`` / ``ide.file.closed``); nothing is written. Answers ``{"opened": true}`` or an error.
OPEN_CLOSE_SCRIPT = r"""
var holder = {};
var app = com.intellij.openapi.application.ApplicationManager.getApplication();
function onEdt(body) {
    app.invokeAndWait(new java.lang.Runnable({ run: function() {
        com.intellij.openapi.application.WriteIntentReadAction.run(new java.lang.Runnable({ run: function() {
            try { body(); } catch (e) { holder.error = String(e); }
        }}));
    }}));
}
var want = String(new java.io.File(PROJECT).getCanonicalPath());
var project = null;
var ps = com.intellij.openapi.project.ProjectManager.getInstance().getOpenProjects();
for (var i = 0; i < ps.length; i++) {
    var base = ps[i].getBasePath();
    try { if (base != null && String(new java.io.File(base).getCanonicalPath()) == want) project = ps[i]; } catch (e) {}
}
if (project == null) { holder.error = "the project is not open"; }
else {
    var vf = null;
    onEdt(function() {
        vf = com.intellij.openapi.vfs.LocalFileSystem.getInstance().refreshAndFindFileByPath(FILE);
        if (vf == null) { holder.error = "no such file"; return; }
        com.intellij.openapi.fileEditor.FileEditorManager.getInstance(project).openFile(vf, false);
    });
    java.lang.Thread.sleep(1500);
    if (!holder.error) onEdt(function() { com.intellij.openapi.fileEditor.FileEditorManager.getInstance(project).closeFile(vf); });
    if (!holder.error) holder.opened = true;
}
java.nio.file.Files.writeString(java.nio.file.Path.of(OUT), JSON.stringify(holder));
"""


def run_script(robot_url: str, script: str, target: Path, *, opener: Callable[..., Any] = urllib.request.urlopen,
               timeout: float = ROBOT_TIMEOUT_SECONDS, **values: str) -> Optional[Dict[str, Any]]:
    """Run ``script`` (which writes JSON to ``OUT``) with ``values`` as string variables; its answer, or None."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    head = f"var OUT = {json.dumps(str(target))};\n" + "".join(
        f"var {name} = {json.dumps(str(value))};\n" for name, value in values.items())
    request = urllib.request.Request(robot_url.rstrip("/") + "/js/execute", method="POST",
                                     data=json.dumps({"script": head + script, "runInEdt": False}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    try:
        with opener(request, timeout=timeout) as response:
            response.read()
        answer = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unanswered robot or no file: unknown
        return None
    return answer if isinstance(answer, dict) else None


def status_bar_texts(robot_url: str, target: Path, *, opener: Callable[..., Any] = urllib.request.urlopen,
                     timeout: float = ROBOT_TIMEOUT_SECONDS) -> Optional[List[str]]:
    """What the participant sees in the status bars right now (None when robot-server does not answer)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    script = f"var OUT = {json.dumps(str(target))};\n" + STATUS_BAR_SCRIPT
    request = urllib.request.Request(robot_url.rstrip("/") + "/js/execute", method="POST",
                                     data=json.dumps({"script": script, "runInEdt": True}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    try:
        with opener(request, timeout=timeout) as response:
            response.read()
        texts = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unanswered robot or no file: unknown, never an empty bar
        return None
    return [str(item) for item in texts] if isinstance(texts, list) else None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", errors="replace")


def jstack_command() -> Optional[str]:
    """``jstack`` from ``PATH``, else from ``JAVA_HOME``."""
    found = shutil.which("jstack")
    if found:
        return found
    home = os.environ.get("JAVA_HOME")
    candidate = Path(home) / "bin" / "jstack" if home else None
    return str(candidate) if candidate is not None and candidate.is_file() else None


def thread_dump(pids: List[int], target: Path, ide_log: Optional[Path], *,
                run: Callable[..., Any] = subprocess.run, kill: Callable[[int, int], None] = os.kill,
                settle_seconds: float = 3.0) -> Dict[str, Any]:
    """Dump the threads of ``pids`` to ``target``: jstack, else SIGQUIT and the log lines it produced."""
    if not pids:
        _write(target, "no IDE process of this run was found\n")
        return {"method": None, "pids": []}
    tool = jstack_command()
    if tool:
        parts, ok = [], True
        for pid in pids:
            try:
                completed = run([tool, "-l", str(pid)], capture_output=True, text=True, timeout=60)
                ok = ok and completed.returncode == 0 and "Full thread dump" in (completed.stdout or "")
                parts.append(f"=== jstack -l {pid} (exit {completed.returncode})\n{completed.stdout}{completed.stderr}")
            except (OSError, subprocess.SubprocessError) as error:
                ok = False
                parts.append(f"=== jstack -l {pid} failed: {type(error).__name__}: {error}")
        if ok:
            _write(target, "\n".join(parts))
            return {"method": "jstack", "pids": pids, "tool": tool}
    before = ide_log.stat().st_size if ide_log is not None and ide_log.is_file() else 0
    sent = []
    for pid in pids:
        try:
            kill(pid, signal.SIGQUIT)  # the JVM prints its thread dump to stdout and keeps running
            sent.append(pid)
        except OSError:
            continue
    time.sleep(settle_seconds)
    dump = ""
    if ide_log is not None and ide_log.is_file():
        with ide_log.open("rb") as handle:
            handle.seek(before)
            dump = handle.read().decode("utf-8", "replace")
    _write(target, f"=== SIGQUIT to {sent} (jstack {'unavailable' if not tool else 'failed'}); "
                   f"output the IDE printed to {ide_log}:\n{dump}")
    return {"method": "sigquit", "pids": sent, "captured_bytes": len(dump)}


def log_tail(log: Path, target: Path, lines: int = LOG_TAIL_LINES) -> Dict[str, Any]:
    if not log.is_file():
        _write(target, f"no log at {log}\n")
        return {"log": str(log), "lines": 0}
    text = log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    _write(target, "\n".join(text) + "\n")
    return {"log": str(log), "lines": len(text)}


def robot_dump(robot_url: str, target_dir: Path, *, opener: Callable[..., Any] = urllib.request.urlopen,
               timeout: float = ROBOT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Ask robot-server to dump and paint every visible window into ``target_dir`` (its own files)."""
    script = f"var OUT = {json.dumps(str(target_dir))};\n" + DUMP_SCRIPT
    request = urllib.request.Request(robot_url.rstrip("/") + "/js/execute", method="POST",
                                     data=json.dumps({"script": script, "runInEdt": True}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    try:
        with opener(request, timeout=timeout) as response:
            response.read()
            status = getattr(response, "status", 200)
    except Exception as error:  # noqa: BLE001 - a blocked EDT or a gone IDE: the thread dump says why
        return {"robot": "unanswered", "error": f"{type(error).__name__}: {error}"}
    files = sorted(path.name for path in target_dir.glob("*")) if target_dir.is_dir() else []
    return {"robot": "answered", "http_status": status, "files": files}


def capture(reason: str, target_dir: Path, *, pids: List[int], ide_log: Optional[Path], stdout_log: Optional[Path],
            robot_url: Optional[str]) -> Dict[str, Any]:
    """Everything above into ``target_dir``; returns a metadata summary for the step's details."""
    target_dir.mkdir(parents=True, exist_ok=True)
    summary: Dict[str, Any] = {"reason": reason, "directory": str(target_dir)}
    try:
        summary["threads"] = thread_dump(pids, target_dir / "threads.txt", stdout_log)
    except Exception as error:  # noqa: BLE001 - diagnostics never raise
        summary["threads"] = {"error": f"{type(error).__name__}: {error}"}
    if ide_log is not None:
        try:
            summary["idea_log"] = log_tail(ide_log, target_dir / "idea-log-tail.txt")
        except Exception as error:  # noqa: BLE001
            summary["idea_log"] = {"error": f"{type(error).__name__}: {error}"}
    if robot_url:
        summary["ui"] = robot_dump(robot_url, target_dir)
    return summary
