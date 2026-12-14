#!/usr/bin/env python3
"""orc: керування зовнішніми агентами (Antigravity, Codex, DeepSeek Harness) із Claude Code.

Claude — старший. Цей скрипт дає йому руки: створити дзеркальний проєкт і чат у
зовнішньому агенті, передати задачу, дочекатися, забрати результат, схвалити
запит на дозвіл. ID чатів зберігаються в <проєкт>/.orchestra/sessions.json.

Лише стандартна бібліотека Python 3. Windows. Увесь вивід — JSON у stdout.
Токени й ключі живуть тільки в пам'яті процесу, у файли не пишуться.
"""
import argparse
import ctypes
import datetime as dt
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HOME = os.path.expanduser("~")
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local"))
ORCH_DIR = ".orchestra"
NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200

ANTIGRAVITY_APP = os.path.join(LOCALAPPDATA, "Programs", "antigravity", "Antigravity.exe")
DSH_ROOT = os.path.join(LOCALAPPDATA, "Programs", "DeepSeek Harness")
DSH_EXE = os.path.join(DSH_ROOT, "DeepSeek Harness.exe")
DSH_CLI_JS = os.path.join(DSH_ROOT, "resources", "app.asar", "dsh", "node_modules",
                          "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js")
AUTORESUME = os.path.join(HOME, ".claude", "skills", "autoresume", "scripts", "autoresume.py")

WORKER_CONTRACT = """You are a worker agent. An external orchestrator (Claude Code, the senior engineer on this project) assigned you the task below and will review your work.

Rules:
- Work only inside the workspace folder: {project}
- Do exactly the task. Do not expand scope, do not refactor unrelated code.
- Never push, deploy, publish, send messages to people, delete files outside the workspace, or touch credentials.
- If something blocks you or the task is ambiguous, stop and say so in the report instead of guessing.
- Verify your work (run it / run the tests) before reporting. Say honestly what you did not verify.

Finish with a final message in exactly this shape:
RESULT: done | partial | blocked
SUMMARY: what you did, 2-6 lines
FILES: every file you created or changed, one per line
VERIFIED: what you ran and what it showed
OPEN: anything the orchestrator must decide or check (or "none")

TASK:
{task}
"""


class OrcError(Exception):
    pass


def now_iso():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def slugify(text):
    s = re.sub(r"[^\w\-]+", "-", text.strip().lower(), flags=re.UNICODE).strip("-")
    return s[:60] or "task"


def tail(text, n):
    text = text or ""
    return text if len(text) <= n else "…" + text[-n:]


def uri_to_path(uri):
    if not uri or not uri.startswith("file:///"):
        return uri
    return urllib.parse.unquote(uri[8:]).replace("/", "\\")


def folder_uri(path):
    p = os.path.abspath(path).replace("\\", "/")
    return "file:///" + p[0].lower() + "%3A" + urllib.parse.quote(p[2:], safe="/")


def same_folder(uri_a, uri_b):
    norm = lambda u: urllib.parse.unquote(u or "").rstrip("/").lower()
    return norm(uri_a) == norm(uri_b)


def pid_alive(pid):
    if not pid:
        return False
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return bool(ok) and code.value == 259


# ---------------------------------------------------------------- реєстр

class Registry:
    """<проєкт>/.orchestra/sessions.json — відповідність «задача → чати в агентах»."""

    def __init__(self, project):
        self.project = os.path.abspath(project)
        self.dir = os.path.join(self.project, ORCH_DIR)
        self.path = os.path.join(self.dir, "sessions.json")
        self.data = {"version": 1, "project": {"path": self.project}, "tasks": {}}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as fh:
                self.data = json.load(fh)
        self.data.setdefault("tasks", {})
        self.data.setdefault("project", {"path": self.project})

    def ensure_dir(self, *sub):
        d = os.path.join(self.dir, *sub)
        os.makedirs(d, exist_ok=True)
        ignore = os.path.join(self.dir, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="utf-8") as fh:
                fh.write("*\n")
        return d

    def save(self):
        self.ensure_dir()
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def task(self, name, create=False, title=None):
        t = self.data["tasks"].get(name)
        if t is None and create:
            t = {"title": title or name, "created": now_iso(), "chats": {}}
            self.data["tasks"][name] = t
        return t

    def resolve(self, ref, backend=None):
        """ref — назва задачі або сам ID чату. Повертає (task_name, backend, chat)."""
        t = self.data["tasks"].get(ref)
        if t:
            chats = t.get("chats", {})
            if backend:
                if backend not in chats:
                    raise OrcError(f"у задачі «{ref}» немає чату в {backend}")
                return ref, backend, chats[backend]
            if not chats:
                raise OrcError(f"у задачі «{ref}» ще немає чатів")
            b = max(chats, key=lambda k: chats[k].get("updated", ""))
            return ref, b, chats[b]
        for name, t in self.data["tasks"].items():
            for b, chat in t.get("chats", {}).items():
                if chat.get("id") == ref:
                    return name, b, chat
        if backend:
            return None, backend, {"id": ref}
        if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", ref):
            return None, "antigravity", {"id": ref}
        raise OrcError(f"не знаю задачі чи чату «{ref}»; дивись `orc.py list`")


# ---------------------------------------------------------------- Antigravity

class Antigravity:
    name = "antigravity"
    SVC = "exa.language_server_pb.LanguageServerService"
    MODELS = ("flash_lite", "flash", "pro")
    CONFIRM_KINDS = ("openBrowserUrl", "runExtensionCode", "executeBrowserJavascript",
                     "captureBrowserScreenshot", "clickBrowserPixel", "browserAction",
                     "confirmBrowserSetup", "openBrowserSetup", "sendCommandInput",
                     "readUrlContent", "mcp", "approvalInteraction")
    BUSY = ("GENERATING", "PENDING", "RUNNING", "QUEUED")

    def __init__(self):
        self._conn = None

    # --- підключення до запущеного Language Server

    def _processes(self):
        ps = (
            "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'language_server*' } | "
            "ForEach-Object { $ports = (Get-NetTCPConnection -OwningProcess $_.ProcessId -State Listen "
            "-ErrorAction SilentlyContinue | Select-Object -ExpandProperty LocalPort) -join ','; "
            "\"$($_.ProcessId)`t$ports`t$($_.ExecutablePath)`t$($_.CommandLine)\" }"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, creationflags=NO_WINDOW)
        procs = []
        for line in r.stdout.splitlines():
            parts = line.split("\t", 3)
            if len(parts) != 4:
                continue
            pid, ports, exe, cmd = parts
            m = re.search(r"--csrf_token[= ]+(\S+)", cmd)
            if not m:
                continue
            ver = re.search(r"--override_ide_version[= ]+(\S+)", cmd)
            procs.append({
                "pid": int(pid), "exe": exe, "token": m.group(1),
                "ports": [int(p) for p in ports.split(",") if p],
                "version": ver.group(1) if ver else None,
                "hub": "--standalone" in cmd or "subclient_type hub" in cmd,
            })
        procs.sort(key=lambda p: not p["hub"])
        return procs

    def connect(self, launch=False):
        if self._conn:
            return self._conn
        for attempt in range(2):
            for p in self._processes():
                for port in p["ports"]:
                    try:
                        self._post(port, p["token"], "GetDefaultProjectDir", {}, 4)
                    except Exception:
                        continue
                    self._conn = dict(p, port=port)
                    return self._conn
            if attempt == 0 and launch and os.path.exists(ANTIGRAVITY_APP):
                subprocess.Popen([ANTIGRAVITY_APP], creationflags=NEW_GROUP, close_fds=True)
                deadline = time.time() + 90
                while time.time() < deadline and not self._processes():
                    time.sleep(3)
                time.sleep(8)
            else:
                break
        raise OrcError("Antigravity не запущений (не знайдено language_server з токеном). "
                       "Запусти застосунок або додай --launch.")

    def _post(self, port, token, method, body, timeout):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/{self.SVC}/{method}",
            data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                     "x-codeium-csrf-token": token})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")

    def rpc(self, method, body=None, timeout=30):
        c = self.connect()
        try:
            return self._post(c["port"], c["token"], method, body or {}, timeout)
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:500]
            except Exception:
                detail = ""
            raise OrcError(f"Antigravity {method}: HTTP {e.code} {detail}")

    def agentapi(self, args, project_id=None):
        c = self.connect()
        env = dict(os.environ, ANTIGRAVITY_LS_ADDRESS=f"127.0.0.1:{c['port']}",
                   ANTIGRAVITY_CSRF_TOKEN=c["token"])
        if project_id:
            env["ANTIGRAVITY_PROJECT_ID"] = project_id
        r = subprocess.run([c["exe"], "agentapi"] + args, capture_output=True, env=env,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        try:
            data = json.loads(r.stdout)
        except Exception:
            raise OrcError(f"agentapi {args[0]}: {tail(r.stdout + r.stderr, 400)}")
        if data.get("error"):
            raise OrcError(f"agentapi {args[0]}: {data['error']}")
        return data.get("response", {})

    # --- стан і ліміти

    def status(self, refresh=False):
        try:
            c = self.connect()
        except OrcError as e:
            return {"available": False, "reason": str(e)}
        res = {"available": True, "version": c["version"], "port": c["port"]}
        try:
            q = self.rpc("RetrieveUserQuotaSummary", {"forceRefresh": True} if refresh else {})
            buckets = []
            for g in q.get("response", {}).get("groups", []):
                for b in g.get("buckets", []):
                    buckets.append({"group": g.get("displayName"), "window": b.get("window"),
                                    # protojson не друкує нулі: відсутнє поле означає 0
                                    "remaining": b.get("remainingFraction", 0),
                                    "resets": b.get("resetTime")})
            res["quota"] = buckets
            res["remaining_min"] = min((b["remaining"] for b in buckets), default=None)
        except Exception as e:
            res["quota_error"] = str(e)
        return res

    # --- проєкти

    def ensure_project(self, path, name=None):
        uri = folder_uri(path)
        for pid in self.rpc("ListProjects").get("projectIds", []):
            if pid == "outside-of-project":
                continue
            pr = self.rpc("ReadProject", {"id": pid}).get("project", {})
            for r in pr.get("projectResources", {}).get("resources", []):
                u = r.get("folderUri") or r.get("gitFolder", {}).get("folderUri")
                if same_folder(u, uri):
                    return {"project_id": pid, "name": pr.get("name"), "created": False}
        pid = str(uuid.uuid4())
        name = name or os.path.basename(os.path.abspath(path))
        self.rpc("CreateProject", {
            "project": {"id": pid, "name": name,
                        "projectResources": {"resources": [{"folderUri": uri}]}},
            "backend": "BACKEND_TYPE_LOCAL"})
        return {"project_id": pid, "name": name, "created": True}

    # --- чати

    def start(self, project_id, title, model, prompt):
        args = ["new-conversation", f"--model={model}", f"--title={title}", prompt]
        r = self.agentapi(args, project_id)
        return r["newConversation"]["conversationId"]

    def send(self, chat_id, text):
        self.agentapi(["send-message", chat_id, text])

    def steps(self, chat_id):
        return self.rpc("GetCascadeTrajectorySteps", {"cascadeId": chat_id}, 60).get("steps", [])

    def run_status(self, chat_id):
        s = self.rpc("GetAllCascadeTrajectories", {"excludeSubtrajectories": True}, 30)
        return s.get("trajectorySummaries", {}).get(chat_id)

    @staticmethod
    def pending(steps):
        res = []
        for i, s in enumerate(steps):
            if s.get("status") != "CORTEX_STEP_STATUS_WAITING":
                continue
            req = s.get("requestedInteraction") or {}
            if not req:
                continue
            kind = next(iter(req))
            info = s.get("metadata", {}).get("sourceTrajectoryStepInfo", {})
            spec = req[kind] or {}
            detail = spec.get("resource") or spec.get("proposedCommandLine") or spec.get("questions") or spec
            res.append({"step": info.get("stepIndex", i), "trajectory_id": info.get("trajectoryId"),
                        "kind": kind, "detail": detail,
                        "description": spec.get("actionDescription"), "spec": spec})
        return res

    def approve(self, chat_id, allow=True, reason=None, answer=None):
        done = []
        for p in self.pending(self.steps(chat_id)):
            kind, spec = p["kind"], p["spec"]
            if kind == "permission":
                body = {"allow": allow, "scope": "PERMISSION_SCOPE_ONCE"}
                if not allow and reason:
                    body["userDenyInstruction"] = reason
            elif kind == "filePermission":
                body = {"allow": allow, "scope": "PERMISSION_SCOPE_ONCE"}
                if spec.get("absolutePathUri"):
                    body["absolutePathUri"] = spec["absolutePathUri"]
            elif kind == "runCommand":
                cmd = spec.get("proposedCommandLine", "")
                body = {"confirm": allow, "proposedCommandLine": cmd, "submittedCommandLine": cmd}
            elif kind in self.CONFIRM_KINDS:
                body = {"confirm": allow}
            elif kind == "askQuestion":
                if answer is None:
                    done.append({"step": p["step"], "kind": kind, "skipped": "потрібен --answer"})
                    continue
                qs = [dict(q, writeInResponse=answer) for q in spec.get("questions", [])]
                body = {"responses": qs}
            else:
                done.append({"step": p["step"], "kind": kind,
                             "skipped": "цей тип запиту скрипт не схвалює автоматично"})
                continue
            self.rpc("HandleCascadeUserInteraction", {
                "cascadeId": chat_id,
                "interaction": {"trajectoryId": p["trajectory_id"], "stepIndex": p["step"], kind: body}})
            done.append({"step": p["step"], "kind": kind, "allowed": allow, "detail": p["detail"]})
        return done

    def wait(self, chat_id, timeout):
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            chunk = int(max(5, min(30, left)))
            timed_out = True
            try:
                r = self.rpc("WaitForConversationFullyIdle", {
                    "conversationId": chat_id, "inactivityTimeoutSeconds": chunk,
                    "stabilizationDurationSeconds": 3}, chunk + 20)
                timed_out = bool(r.get("timedOut"))
            except (socket.timeout, TimeoutError, urllib.error.URLError):
                pass
            summ = self.run_status(chat_id) or {}
            if summ.get("waitingSteps") or self.pending(self.steps(chat_id)):
                return "needs_approval"
            idle = summ.get("status", "CASCADE_RUN_STATUS_IDLE") == "CASCADE_RUN_STATUS_IDLE"
            if not timed_out and idle and not summ.get("notFullyIdle"):
                return "idle"
            if time.time() >= deadline:
                return "running"

    def result(self, chat_id, full=False):
        steps = self.steps(chat_id)
        actions, errors, final = [], [], ""
        tok_in = tok_out = 0
        busy = False
        for i, s in enumerate(steps):
            kind = s.get("type", "").replace("CORTEX_STEP_TYPE_", "")
            st = s.get("status", "").replace("CORTEX_STEP_STATUS_", "")
            busy = busy or st in self.BUSY
            mu = s.get("metadata", {}).get("modelUsage", {})
            tok_in += int(mu.get("inputTokens", 0) or 0)
            tok_out += int(mu.get("outputTokens", 0) or 0)
            if "plannerResponse" in s:
                text = s["plannerResponse"].get("response") or ""
                if text.strip():
                    final = text
                    if full:
                        actions.append({"i": i, "say": text})
            elif "runCommand" in s:
                rc = s["runCommand"]
                o = (rc.get("combinedOutput") or {}).get("full", "")
                actions.append({"i": i, "cmd": rc.get("commandLine"), "exit": rc.get("exitCode", 0),
                                "out": o if full else tail(o, 300)})
            elif "codeAction" in s:
                ca = s["codeAction"]
                edit = (ca.get("actionResult") or {}).get("edit") or {}
                actions.append({"i": i, "file": uri_to_path(edit.get("absoluteUri")),
                                "new": bool(edit.get("createFile")), "stats": ca.get("diffStats")})
            elif kind not in ("USER_INPUT", "SYSTEM_MESSAGE", "CHECKPOINT", "EPHEMERAL_MESSAGE"):
                actions.append({"i": i, "step": kind, "status": st})
            if st == "ERROR":
                errors.append({"i": i, "step": kind,
                               "error": tail(json.dumps(s.get("errorDetails") or s.get("error") or {},
                                                        ensure_ascii=False), 500)})
        pend = self.pending(steps)
        state = "needs_approval" if pend else ("running" if busy else "idle")
        res = {"state": state, "steps": len(steps), "final": final, "actions": actions,
               "tokens": {"input": tok_in, "output": tok_out}}
        if errors:
            res["errors"] = errors
        if pend:
            res["pending"] = [{k: v for k, v in p.items() if k != "spec"} for p in pend]
        return res

    def cancel(self, chat_id):
        self.rpc("CancelCascadeInvocation", {"cascadeId": chat_id, "killBackgroundTasks": True})

    def delete(self, chat_id):
        self.rpc("DeleteCascadeTrajectory", {"cascadeId": chat_id})


# ---------------------------------------------------------------- агенти-процеси (DeepSeek Harness, Codex)

class ProcBackend:
    """Агент, який запускається як окремий процес і пише події NDJSON у файл."""
    name = ""

    def available(self):
        raise NotImplementedError

    def command(self, project, session_id):
        raise NotImplementedError

    def env(self):
        return dict(os.environ)

    def parse(self, events):
        raise NotImplementedError

    def start(self, reg, task, text, session_id=None):
        ok, why = self.available()
        if not ok:
            raise OrcError(f"{self.name}: {why}")
        runs = reg.ensure_dir("runs")
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        base = os.path.join(runs, f"{task}.{self.name}.{stamp}")
        with open(base + ".prompt.md", "w", encoding="utf-8") as fh:
            fh.write(text)
        stdin = open(base + ".prompt.md", "rb")
        stdout = open(base + ".ndjson", "wb")
        stderr = open(base + ".err", "wb")
        p = subprocess.Popen(self.command(reg.project, session_id), cwd=reg.project, env=self.env(),
                             stdin=stdin, stdout=stdout, stderr=stderr,
                             creationflags=NO_WINDOW | NEW_GROUP, close_fds=True)
        sid = session_id
        deadline = time.time() + 45
        while not sid and time.time() < deadline:
            time.sleep(1)
            sid = self.parse(self.read(base + ".ndjson")).get("session_id")
            if p.poll() is not None and not sid:
                break
        return {"id": sid, "pid": p.pid, "log": base + ".ndjson"}

    @staticmethod
    def read(path):
        events = []
        if path and os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            events.append(json.loads(line))
                        except Exception:
                            pass
        return events

    def result(self, chat, full=False):
        info = self.parse(self.read(chat.get("log")))
        alive = pid_alive(chat.get("pid"))
        if info.get("finished"):
            state = "idle"
        elif alive:
            state = "running"
        else:
            state = "failed"
        res = {"state": state, "final": info.get("final", ""), "session_id": info.get("session_id")}
        if info.get("error"):
            res["errors"] = [info["error"]]
        if state == "failed" and not info.get("error"):
            err = chat.get("log", "")[:-7] + ".err"
            if os.path.exists(err):
                with open(err, encoding="utf-8", errors="replace") as fh:
                    res["errors"] = [tail(fh.read(), 600)]
        if full:
            res["events"] = self.read(chat.get("log"))
        return res

    def wait(self, chat, timeout):
        deadline = time.time() + timeout
        while True:
            st = self.result(chat)["state"]
            if st != "running" or time.time() >= deadline:
                return st
            time.sleep(3)

    def cancel(self, chat):
        if pid_alive(chat.get("pid")):
            subprocess.run(["taskkill", "/PID", str(chat["pid"]), "/T", "/F"],
                           capture_output=True, creationflags=NO_WINDOW)


class DeepSeek(ProcBackend):
    """DeepSeek Harness, штатний режим `dsh --profile headless`. Потрібен DEEPSEEK_API_KEY:
    вхід через акаунт виробник у headless вимкнув навмисно, обходити це не можна."""
    name = "deepseek"

    def available(self):
        # cli.js лежить усередині архіву app.asar, тому перевіряємо сам архів
        if not (os.path.exists(DSH_EXE) and os.path.exists(os.path.join(DSH_ROOT, "resources", "app.asar"))):
            return False, "DeepSeek Harness не встановлений"
        if not os.environ.get("DEEPSEEK_API_KEY"):
            return False, ("немає DEEPSEEK_API_KEY у середовищі. Headless-режим приймає лише API-ключ; "
                           "вхід акаунтом працює тільки в десктопному застосунку")
        return True, ""

    def env(self):
        return dict(os.environ, ELECTRON_RUN_AS_NODE="1")

    def command(self, project, session_id):
        cmd = [DSH_EXE, "--expose-internals", DSH_CLI_JS, "--profile", "headless", "--json",
               "--permission-mode", "workspace-write", "--approval-policy", "never"]
        if session_id:
            cmd += ["--session-id", session_id]
        return cmd + ["-"]

    def parse(self, events):
        info = {}
        for e in events:
            if e.get("type") == "session":
                info["session_id"] = e.get("sessionId")
            elif e.get("type") == "final":
                info["finished"] = True
                info["final"] = e.get("text", "")
                reason = e.get("reason") or {}
                if reason.get("kind") == "error":
                    info["error"] = (reason.get("error") or {}).get("message") or json.dumps(reason)
        return info


class Codex(ProcBackend):
    """OpenAI Codex CLI (`codex exec --json`), перевірено на 0.177.4. Робоча тека = cwd процесу.
    Пісочниця workspace-write: пише лише в проєкті. У `exec resume` прапорця --sandbox немає,
    тому режим передається через -c."""
    name = "codex"

    @staticmethod
    def _base():
        exe = shutil.which("codex")
        if not exe:
            return None
        return ["cmd", "/c", exe] if exe.lower().endswith((".cmd", ".bat")) else [exe]

    def available(self):
        base = self._base()
        if not base:
            return False, "codex CLI не встановлений (npm i -g @openai/codex)"
        if os.environ.get("CODEX_API_KEY"):
            return True, ""
        try:
            r = subprocess.run(base + ["login", "status"], capture_output=True, encoding="utf-8",
                               errors="replace", timeout=30, creationflags=NO_WINDOW)
        except Exception as e:
            return False, f"codex login status не відповів: {e}"
        if r.returncode != 0:
            return False, "codex не залогінений: виконай `codex login` (вхід акаунтом ChatGPT у браузері)"
        return True, ""

    def command(self, project, session_id):
        base = self._base()
        # `codex exec` не має кому показати запит на дозвіл і відхиляє його сам, тож без
        # автоматичного рецензента не виконується жодна команда (перевірено на 0.177.4:
        # ні `-s workspace-write`, ні `approval_policy=never` запису не дають). Штатний шлях:
        # --approve-for-me, тобто авто-рецензент у пісочниці workspace-write. У `exec resume`
        # цього прапорця немає, там те саме задається через -c approvals_reviewer.
        # Значення -c без лапок: codex бере їх як рядок, а лапки ламаються на шляху через cmd /c.
        opts = ["--json", "--skip-git-repo-check"]
        if session_id:
            return base + ["exec", "resume", session_id] + opts + ["-c", "approvals_reviewer=auto_review", "-"]
        return base + ["exec"] + opts + ["--approve-for-me", "-"]

    def quota(self, timeout=25):
        """Ліміти акаунта через штатний `codex app-server` (JSON-RPC рядками по stdio, метод
        account/rateLimits/read). Вивід іде у файл, а не в pipe: за cmd /c стоять node і
        codex.exe, і після зупинки вони тримали б pipe відкритим. Процес знімається деревом."""
        tmp = tempfile.mkdtemp(prefix="orc-codex-")
        out_path = os.path.join(tmp, "out")
        p = None
        try:
            with open(out_path, "wb") as fo:
                p = subprocess.Popen(self._base() + ["app-server"], stdin=subprocess.PIPE, stdout=fo,
                                     stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
            for msg in ({"id": 1, "method": "initialize",
                         "params": {"clientInfo": {"name": "orc", "title": "orc", "version": "1"}}},
                        {"method": "initialized"},
                        {"id": 2, "method": "account/rateLimits/read"}):
                p.stdin.write((json.dumps(msg) + "\n").encode())
            p.stdin.flush()
            deadline = time.time() + timeout
            while time.time() < deadline:
                for e in self.read(out_path):
                    if e.get("id") == 2:
                        if "error" in e:
                            raise OrcError(json.dumps(e["error"], ensure_ascii=False)[:300])
                        return e.get("result") or {}
                if p.poll() is not None:
                    break
                time.sleep(0.3)
            raise OrcError("codex app-server не відповів на запит лімітів")
        finally:
            if p is not None:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                               capture_output=True, creationflags=NO_WINDOW)
            shutil.rmtree(tmp, ignore_errors=True)

    @staticmethod
    def _window(mins):
        names = {300: "5h", 1440: "daily", 10080: "weekly", 43200: "30d"}
        return names.get(mins) or (f"{mins}min" if mins else None)

    def status(self):
        ok, why = self.available()
        if not ok:
            return {"available": False, "reason": why}
        res = {"available": True}
        try:
            q = self.quota()
            rl = q.get("rateLimits") or {}
            res["plan"] = rl.get("planType")
            buckets = []
            for key in ("primary", "secondary"):
                b = rl.get(key)
                if b:
                    resets = b.get("resetsAt")
                    buckets.append({
                        "group": rl.get("limitName") or rl.get("limitId") or "codex",
                        "window": self._window(b.get("windowDurationMins")),
                        "remaining": round(1 - (b.get("usedPercent") or 0) / 100, 4),
                        "resets": dt.datetime.fromtimestamp(resets, dt.timezone.utc)
                                  .strftime("%Y-%m-%dT%H:%M:%SZ") if resets else None})
            res["quota"] = buckets
            res["remaining_min"] = min((b["remaining"] for b in buckets), default=None)
            # сервер сам каже, чи пускає далі: вичерпаний ліміт або ліміт витрат
            if q.get("ordinaryUsageAllowed") is False or rl.get("rateLimitReachedType"):
                res["remaining_min"] = 0.0
                res["blocked"] = rl.get("rateLimitReachedType") or "usage not allowed"
        except Exception as e:
            res["quota_error"] = str(e)
        return res

    def delete(self, session_id):
        # без --force codex чекає підтвердження в терміналі й у фоні відмовляє
        subprocess.run(self._base() + ["delete", "--force", session_id], capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=60, creationflags=NO_WINDOW)

    def parse(self, events):
        info = {}
        for e in events:
            t = e.get("type", "")
            if t == "thread.started":
                info["session_id"] = e.get("thread_id")
            elif t == "item.completed" and (e.get("item") or {}).get("type") == "agent_message":
                info["final"] = e["item"].get("text", "")
            elif t == "turn.completed":
                info["finished"] = True
            elif t in ("turn.failed", "error"):
                info["finished"] = True
                info["error"] = json.dumps(e.get("error") or e.get("message") or e, ensure_ascii=False)[:500]
        return info


AG = Antigravity()
PROC = {"deepseek": DeepSeek(), "codex": Codex()}


# ---------------------------------------------------------------- логіка вибору

def claude_limits():
    if not os.path.exists(AUTORESUME):
        return None
    try:
        r = subprocess.run([sys.executable, AUTORESUME, "status"], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=40, creationflags=NO_WINDOW)
        rows = json.loads(r.stdout).get("limits", {}).get("rows", [])
        return [{"name": x.get("name"), "used_pct": x.get("pct"), "resets_in": x.get("resets_in")}
                for x in rows]
    except Exception as e:
        return {"error": str(e)}


def pick_backend(min_quota, allow_deepseek, launch=False, codex_status=None):
    """Порядок: Antigravity → Codex → (лише з дозволу) DeepSeek."""
    why = []
    try:
        AG.connect(launch)
        st = AG.status()
        rem = st.get("remaining_min")
        if rem is None or rem >= min_quota:
            return "antigravity", why
        why.append(f"antigravity: лишилось {rem:.0%} тижневого ліміту (поріг {min_quota:.0%})")
    except OrcError as e:
        why.append(f"antigravity: {e}")
    st = codex_status if codex_status is not None else PROC["codex"].status()
    if st.get("available"):
        rem = st.get("remaining_min")
        # ліміт не прочитався: пробуємо, як і раніше; вичерпання тоді видно в result
        if rem is None or rem >= min_quota:
            return "codex", why
        why.append(f"codex: лишилось {rem:.0%} ліміту (поріг {min_quota:.0%})")
    else:
        why.append(f"codex: {st.get('reason')}")
    if allow_deepseek:
        ok, reason = PROC["deepseek"].available()
        if ok:
            return "deepseek", why
        why.append(f"deepseek: {reason}")
    else:
        why.append("deepseek: лише з --allow-deepseek (коли вичерпані і ліміти Claude, і Antigravity)")
    raise OrcError("немає доступного зовнішнього агента: " + "; ".join(why))


def read_prompt(args):
    if getattr(args, "prompt_file", None):
        with open(args.prompt_file, encoding="utf-8") as fh:
            return fh.read()
    if getattr(args, "prompt", None):
        return args.prompt if args.prompt != "-" else sys.stdin.read()
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise OrcError("немає тексту задачі: дай --prompt, --prompt-file або stdin")


def inline_or_pointer(reg, task, text):
    """Короткі задачі йдуть аргументом, довгі — файлом, на який агент отримує посилання."""
    if len(text) <= 6000:
        return text
    d = reg.ensure_dir("tasks")
    path = os.path.join(d, f"{task}.{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return (f"Your full task brief is in the file {path} . Read that file completely first, "
            f"then carry out the task exactly as it says and finish with the report it asks for.")


# ---------------------------------------------------------------- команди

def cmd_status(args):
    res = {"time": now_iso(), "claude": {"session": os.environ.get("CLAUDE_CODE_SESSION_ID"),
                                         "limits": claude_limits()}}
    res["antigravity"] = AG.status(args.refresh)
    ok, why = PROC["deepseek"].available()
    res["deepseek"] = {"available": ok} if ok else {"available": False, "reason": why}
    res["codex"] = PROC["codex"].status()
    try:
        res["recommended"], _ = pick_backend(args.min_quota, False, codex_status=res["codex"])
    except OrcError as e:
        res["recommended"] = None
        res["note"] = str(e)
    out(res)


def cmd_mirror(args):
    reg = Registry(args.project)
    info = AG.ensure_project(reg.project, args.name)
    reg.data["project"].update({"antigravity_project_id": info["project_id"],
                                "antigravity_project_name": info["name"]})
    sess = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sess:
        s = reg.data["project"].setdefault("claude_sessions", [])
        if sess not in s:
            s.append(sess)
    reg.save()
    out(dict(info, registry=reg.path))


def cmd_dispatch(args):
    reg = Registry(args.project)
    text = read_prompt(args)
    task = args.task or slugify(args.title)
    backend = args.backend
    notes = []
    if backend == "auto":
        backend, notes = pick_backend(args.min_quota, args.allow_deepseek, args.launch)
    brief = text if args.raw else WORKER_CONTRACT.format(project=reg.project, task=text)
    t = reg.task(task, create=True, title=args.title)
    sess = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sess:
        t["claude_session"] = sess
    if backend == "antigravity":
        AG.connect(args.launch)
        pid = reg.data["project"].get("antigravity_project_id")
        if not pid:
            info = AG.ensure_project(reg.project)
            pid = info["project_id"]
            reg.data["project"].update({"antigravity_project_id": pid,
                                        "antigravity_project_name": info["name"]})
        cid = AG.start(pid, args.title, args.model, inline_or_pointer(reg, task, brief))
        chat = {"id": cid, "model": args.model, "project_id": pid}
    else:
        chat = PROC[backend].start(reg, task, brief)
        if not chat.get("id"):
            notes.append("ID сесії ще не отримано; дивись `result`")
    chat.update({"created": now_iso(), "updated": now_iso(), "turns": 1})
    t["chats"][backend] = chat
    reg.save()
    res = {"task": task, "backend": backend, "chat_id": chat.get("id"), "registry": reg.path}
    if notes:
        res["notes"] = notes
    if args.wait:
        res.update(_wait_and_collect(reg, task, backend, chat, args.timeout))
    out(res)


def _wait_and_collect(reg, task, backend, chat, timeout, full=False):
    if backend == "antigravity":
        state = AG.wait(chat["id"], timeout)
        res = AG.result(chat["id"], full)
        if state == "running":
            res["state"] = "running"
    else:
        PROC[backend].wait(chat, timeout)
        res = PROC[backend].result(chat, full)
        if res.get("session_id") and not chat.get("id"):
            chat["id"] = res["session_id"]
    chat["last_state"] = res["state"]
    chat["updated"] = now_iso()
    reg.save()
    return res


def cmd_send(args):
    reg = Registry(args.project)
    task, backend, chat = reg.resolve(args.ref, args.backend)
    text = read_prompt(args)
    if backend == "antigravity":
        name = task or "adhoc"
        AG.send(chat["id"], inline_or_pointer(reg, name, text))
    else:
        if not chat.get("id"):
            raise OrcError("у цього чату немає ID сесії, продовжити нема чого")
        new = PROC[backend].start(reg, task or "adhoc", text, chat["id"])
        chat.update({"pid": new["pid"], "log": new["log"]})
    chat["turns"] = chat.get("turns", 1) + 1
    chat["updated"] = now_iso()
    if task:
        reg.save()
    res = {"task": task, "backend": backend, "chat_id": chat.get("id"), "sent": True}
    if args.wait:
        res.update(_wait_and_collect(reg, task, backend, chat, args.timeout))
    out(res)


def cmd_wait(args):
    reg = Registry(args.project)
    task, backend, chat = reg.resolve(args.ref, args.backend)
    res = {"task": task, "backend": backend, "chat_id": chat.get("id")}
    res.update(_wait_and_collect(reg, task, backend, chat, args.timeout, args.full))
    out(res)


def cmd_result(args):
    reg = Registry(args.project)
    task, backend, chat = reg.resolve(args.ref, args.backend)
    res = {"task": task, "backend": backend, "chat_id": chat.get("id")}
    res.update(AG.result(chat["id"], args.full) if backend == "antigravity"
               else PROC[backend].result(chat, args.full))
    out(res)


def cmd_approve(args):
    reg = Registry(args.project)
    task, backend, chat = reg.resolve(args.ref, args.backend)
    if backend != "antigravity":
        raise OrcError(f"{backend} запускається з вимкненими запитами, схвалювати нема чого")
    handled = AG.approve(chat["id"], allow=not args.deny, reason=args.reason, answer=args.answer)
    out({"task": task, "chat_id": chat["id"], "handled": handled})


def cmd_cancel(args):
    reg = Registry(args.project)
    task, backend, chat = reg.resolve(args.ref, args.backend)
    AG.cancel(chat["id"]) if backend == "antigravity" else PROC[backend].cancel(chat)
    out({"task": task, "backend": backend, "chat_id": chat.get("id"), "cancelled": True})


def cmd_delete(args):
    reg = Registry(args.project)
    task, backend, chat = reg.resolve(args.ref, args.backend)
    if backend == "antigravity":
        AG.delete(chat["id"])
    elif backend == "codex" and chat.get("id"):
        PROC["codex"].delete(chat["id"])
    if task:
        reg.data["tasks"][task]["chats"].pop(backend, None)
        if not reg.data["tasks"][task]["chats"]:
            reg.data["tasks"].pop(task)
        reg.save()
    out({"task": task, "backend": backend, "chat_id": chat.get("id"), "deleted": True})


def cmd_list(args):
    reg = Registry(args.project)
    rows = []
    for name, t in reg.data["tasks"].items():
        for backend, chat in t.get("chats", {}).items():
            rows.append({"task": name, "title": t.get("title"), "backend": backend,
                         "chat_id": chat.get("id"), "model": chat.get("model"),
                         "turns": chat.get("turns"), "last_state": chat.get("last_state"),
                         "updated": chat.get("updated"), "claude_session": t.get("claude_session")})
    out({"project": reg.data.get("project"), "tasks": rows})


def main():
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="orc.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, ref=True):
        p.add_argument("--project", default=os.getcwd(), help="папка проєкту (типово — поточна)")
        if ref:
            p.add_argument("ref", help="назва задачі або ID чату")
            p.add_argument("--backend", choices=["antigravity", "deepseek", "codex"])

    p = sub.add_parser("status", help="доступність агентів і ліміти (Claude, Antigravity)")
    p.add_argument("--refresh", action="store_true", help="примусово оновити квоту Antigravity")
    p.add_argument("--min-quota", type=float, default=0.10)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("mirror", help="створити в Antigravity проєкт для цієї папки")
    common(p, ref=False)
    p.add_argument("--name")
    p.set_defaults(fn=cmd_mirror)

    p = sub.add_parser("dispatch", help="створити чат із задачею")
    common(p, ref=False)
    p.add_argument("--title", required=True, help="назва чату (та сама, що й у твого чату)")
    p.add_argument("--task", help="коротке ім'я задачі в реєстрі (типово — з назви)")
    p.add_argument("--backend", default="auto", choices=["auto", "antigravity", "deepseek", "codex"])
    p.add_argument("--model", default="pro", choices=Antigravity.MODELS, help="лише для Antigravity")
    p.add_argument("--prompt")
    p.add_argument("--prompt-file")
    p.add_argument("--raw", action="store_true", help="не додавати контракт виконавця")
    p.add_argument("--allow-deepseek", action="store_true")
    p.add_argument("--min-quota", type=float, default=0.10)
    p.add_argument("--launch", action="store_true", help="запустити Antigravity, якщо він закритий")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--timeout", type=int, default=540)
    p.set_defaults(fn=cmd_dispatch)

    p = sub.add_parser("send", help="дописати в наявний чат")
    common(p)
    p.add_argument("--prompt")
    p.add_argument("--prompt-file")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--timeout", type=int, default=540)
    p.set_defaults(fn=cmd_send)

    p = sub.add_parser("wait", help="чекати, доки агент закінчить або попросить дозволу")
    common(p)
    p.add_argument("--timeout", type=int, default=540)
    p.add_argument("--full", action="store_true")
    p.set_defaults(fn=cmd_wait)

    p = sub.add_parser("result", help="стан, підсумкова відповідь, виконані команди й змінені файли")
    common(p)
    p.add_argument("--full", action="store_true")
    p.set_defaults(fn=cmd_result)

    p = sub.add_parser("approve", help="схвалити (або відхилити) запити агента, що чекають")
    common(p)
    p.add_argument("--deny", action="store_true")
    p.add_argument("--reason", help="пояснення для агента при відмові")
    p.add_argument("--answer", help="відповідь на запитання агента")
    p.set_defaults(fn=cmd_approve)

    p = sub.add_parser("cancel", help="зупинити роботу агента")
    common(p)
    p.set_defaults(fn=cmd_cancel)

    p = sub.add_parser("delete", help="видалити чат в агенті та запис у реєстрі")
    common(p)
    p.set_defaults(fn=cmd_delete)

    p = sub.add_parser("list", help="задачі й чати з реєстру проєкту")
    common(p, ref=False)
    p.set_defaults(fn=cmd_list)

    args = ap.parse_args()
    try:
        args.fn(args)
    except OrcError as e:
        out({"error": str(e)})
        sys.exit(2)


if __name__ == "__main__":
    main()
