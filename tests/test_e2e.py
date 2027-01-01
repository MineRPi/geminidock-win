#!/usr/bin/env python3
"""端到端测试：用 mock Gemini 页面 + 无头 Chrome 验证 GeminiDock-Win 全链路。

覆盖：dispatch 派发、Markdown 代码块提取、附件上传、续聊追问、超时部分落盘、
未登录报错、check 自检、MCP stdio 协议（initialize / tools/list / status / dispatch）。
运行：python tests/test_e2e.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
MOCK_HTML = (ROOT / "tests" / "mock_gemini.html").read_text(encoding="utf-8")
LOGIN_HTML = "<!doctype html><meta charset='utf-8'><h1>Sign in</h1><a href='https://accounts.google.com/ServiceLogin'>登录</a>"

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 静音
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/noauth"):
            body = LOGIN_HTML
        elif path == "/" or path == "/app" or path.startswith("/app/"):
            body = MOCK_HTML
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_server() -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def make_env(tmp: Path, base_url: str, port: int) -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GEMINIDOCK_BASE_URL": base_url,
            "GEMINIDOCK_PORT": str(port),
            "GEMINIDOCK_STATE_DIR": str(tmp / "state"),
            "GEMINIDOCK_PROFILE_DIR": str(tmp / "profile"),
            "GEMINIDOCK_HEADFUL": "0",
            "GEMINIDOCK_BACKEND": "web",  # mock 套件只测网页后端，避免本机装了 Gemini 桌面应用后 auto 走 native
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def run_cli(env: dict, args: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "geminidock.py"), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def main() -> int:
    srv, port = start_server()
    base = f"http://127.0.0.1:{port}"
    tmp = Path(tempfile.mkdtemp(prefix="gd-e2e-"))
    env = make_env(tmp, base, 19555)
    project = tmp / "proj"
    project.mkdir()
    print(f"mock server: {base}  tmp: {tmp}")

    try:
        # ---------- 1. check ----------
        print("\n[1] check 自检")
        r = run_cli(env, ["check"])
        check("check 退出码 0", r.returncode == 0, r.stdout + r.stderr)
        check("check 报告已登录", "已登录" in r.stdout, r.stdout)

        # ---------- 2. dispatch ----------
        print("\n[2] dispatch 派发")
        brief = project / "brief.md"
        brief.write_text("请写一个 hello world 的 Python 函数。\n包含注释。\n", encoding="utf-8")
        t0 = time.monotonic()
        r = run_cli(env, ["--dir", str(project), "--brief", str(brief), "--timeout", "1", "--poll", "0.3"])
        dur = time.monotonic() - t0
        check("dispatch 退出码 0", r.returncode == 0, r.stderr[-800:])
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        result_path = Path(lines[-1]) if lines else Path("")
        check("stdout 末行为 result.md 路径", result_path.is_file() and result_path.name == "result.md", r.stdout)
        text = result_path.read_text(encoding="utf-8") if result_path.is_file() else ""
        check("result.md 末行 DONE", text.strip().splitlines()[-1].strip() == "DONE" if text.strip() else False, text[-200:])
        check("包含代码块围栏 ```python", "```python" in text, text)
        check("代码内容完整", 'print(hello())' in text, text)
        check("提取到回答正文", "好的，已完成" in text, text)
        check("剔除了'复制'按钮噪声", "复制" not in text, text)
        task_dir = result_path.parent
        task_id = task_dir.name
        check("任务 ID 为 YYYYMMDD-HHMMSS-<UUID> 格式", bool(re.match(r"^\d{8}-\d{6}-[0-9a-f]{32}$", task_id)), task_id)
        check("brief/prompt 已归档", (task_dir / "brief.md").is_file() and (task_dir / "prompt.md").is_file())
        prompt_sent = (task_dir / "prompt.md").read_text(encoding="utf-8")
        check("提示词内联了任务书", "请写一个 hello world 的 Python 函数" in prompt_sent)
        meta = json.loads((tmp / "state" / "tasks" / f"{task_id}.json").read_text(encoding="utf-8"))
        check("任务元数据完成", meta.get("status") == "completed" and meta.get("conv_id") == "mockconv777", str(meta))
        print(f"     dispatch 用时 {dur:.1f}s")

        # ---------- 3. 状态与 MCP status ----------
        print("\n[3] status 命令")
        r = run_cli(env, ["status"])
        check("status 退出码 0 且列出任务", r.returncode == 0 and task_id in r.stdout, r.stdout + r.stderr)
        r = run_cli(env, ["status", "--json"])
        try:
            data = json.loads(r.stdout)
            check("status --json 可解析", any(x.get("task_id") == task_id for x in data.get("recent", [])), r.stdout[:300])
        except Exception as exc:
            check("status --json 可解析", False, str(exc))

        # ---------- 4. followup ----------
        print("\n[4] followup 续聊追问")
        fbrief = project / "followup.md"
        fbrief.write_text("请再补充一个单元测试示例。\n", encoding="utf-8")
        r = run_cli(env, ["--dir", str(project), "--conv-id", "mockconv777", "--brief", str(fbrief), "--timeout", "1", "--poll", "0.3"])
        check("followup 退出码 0", r.returncode == 0, r.stderr[-800:])
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        fpath = Path(lines[-1]) if lines else Path("")
        ftext = fpath.read_text(encoding="utf-8") if fpath.is_file() else ""
        check("followup 得到的是新回答而非历史回答", "好的，已完成" in ftext and "历史回答二" not in ftext, ftext[:300])
        check("followup result.md 末行 DONE", ftext.strip().endswith("DONE"), ftext[-120:])
        check("followup 写到了新任务目录", fpath.parent != task_dir and fpath.is_file())

        # ---------- 5. 附件 ----------
        print("\n[5] 附件上传")
        att = tmp / "spec.txt"
        att.write_text("附件正文", encoding="utf-8")
        abrief = project / "brief-attach.md"
        abrief.write_text("结合附件回答。\n", encoding="utf-8")
        r = run_cli(env, ["--dir", str(project), "--brief", str(abrief), "--attach", str(att), "--timeout", "1", "--poll", "0.3"])
        check("带附件派发退出码 0", r.returncode == 0, r.stderr[-800:])
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        apath = Path(lines[-1]) if lines else Path("")
        atext = apath.read_text(encoding="utf-8") if apath.is_file() else ""
        check("页面收到了 1 个附件", "含附件 1 个" in atext, atext[:300])

        # ---------- 6. 超时 ----------
        print("\n[6] 超时路径")
        sbrief = project / "brief-slow.md"
        sbrief.write_text("SLOW 这个任务故意很慢。\n", encoding="utf-8")
        r = run_cli(env, ["--dir", str(project), "--brief", str(sbrief), "--timeout", "0.08", "--poll", "0.3"])
        check("超时退出码 124", r.returncode == 124, f"rc={r.returncode} {r.stderr[-500:]}")
        timeout_dirs = [d for d in (project / ".gemini-task").iterdir() if d.name.startswith("20") and (d / "brief.md").read_text(encoding="utf-8").startswith("SLOW")]
        check("超时任务目录存在部分 result.md 且无 DONE", bool(timeout_dirs) and (timeout_dirs[0] / "result.md").is_file() and "DONE" not in (timeout_dirs[0] / "result.md").read_text(encoding="utf-8"))
        tmeta = json.loads((tmp / "state" / "tasks" / f"{timeout_dirs[0].name}.json").read_text(encoding="utf-8"))
        check("超时元数据 status=timeout exit_code=124", tmeta.get("status") == "timeout" and tmeta.get("exit_code") == 124, str(tmeta))

        # ---------- 7. 未登录 ----------
        print("\n[7] 未登录路径")
        env2 = make_env(tmp / "noauth", f"{base}/noauth", 19556)
        r = run_cli(env2, ["--dir", str(project), "--brief", str(brief), "--timeout", "0.5"])
        check("未登录退出码 11", r.returncode == 11, f"rc={r.returncode} {r.stderr[-400:]}")
        check("提示 geminidock login", "geminidock login" in (r.stderr + r.stdout), r.stderr[-300:])
        run_cli(env2, ["close"])
        shutil.rmtree(tmp / "noauth", ignore_errors=True)

        # ---------- 8. 参数错误 ----------
        print("\n[8] 参数错误")
        r = run_cli(env, ["--dir", str(tmp / "not-exist"), "--brief", str(brief)])
        check("目录不存在退出码 2", r.returncode == 2, f"rc={r.returncode}")
        r = run_cli(env, [])
        check("缺参数退出码 2", r.returncode == 2, f"rc={r.returncode}")
        r = run_cli(env, ["--dir", str(project), "--brief", str(brief), "--timeout", "nan"])
        check("--timeout NaN 退出码 2", r.returncode == 2 and "有限数字" in (r.stderr or ""), f"rc={r.returncode} {r.stderr[:120]}")
        r = run_cli(env, ["--dir", str(project), "--brief", str(brief), "--poll", "inf"])
        check("--poll inf 退出码 2", r.returncode == 2 and "有限数字" in (r.stderr or ""), f"rc={r.returncode} {r.stderr[:120]}")

        # ---------- 9. MCP stdio ----------
        print("\n[9] MCP stdio 协议")
        mcp_env = dict(env)
        mcp_env["GEMINIDOCK_BIN"] = str(ROOT / "geminidock.py")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "mcp_server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=mcp_env,
        )

        def send(obj: dict) -> None:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def recv() -> dict:
            line = proc.stdout.readline()
            return json.loads(line) if line.strip() else {}

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        r1 = recv()
        check("initialize 返回协议版本", r1.get("result", {}).get("protocolVersion") == "2024-11-05", str(r1))
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        r2 = recv()
        names = [t["name"] for t in r2.get("result", {}).get("tools", [])]
        check("tools/list 含 dispatch/followup/status", names == ["dispatch", "followup", "status"], str(names))
        send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        check("ping 立即返回", recv().get("id") == 3)

        # dispatch：同步等待直至完成
        mbrief = "MCP 派发测试：给出三点建议。"
        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": str(project), "brief_text": mbrief, "timeout_min": 1, "wait_seconds": 40}}})
        r4 = recv()
        payload_text = r4.get("result", {}).get("content", [{}])[0].get("text", "{}")
        try:
            payload = json.loads(payload_text)
        except Exception:
            payload = {}
        check("MCP dispatch 返回 done", payload.get("status") == "done", payload_text[:400])
        check("MCP dispatch 带 conv_id 与 result", payload.get("conv_id") == "mockconv777" and "好的，已完成" in payload.get("result", ""), payload_text[:400])
        mcp_task = payload.get("task_id", "")

        # status(task_id=...)
        send({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "status", "arguments": {"task_id": mcp_task}}})
        r5 = recv()
        st = json.loads(r5.get("result", {}).get("content", [{}])[0].get("text", "{}"))
        check("MCP status(task_id) 查到任务", st.get("task_id") == mcp_task and st.get("status") == "completed", str(st)[:300])

        # background dispatch → running → status 可查
        send({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": str(project), "brief_text": "后台任务测试", "timeout_min": 1, "background": True}}})
        r6 = recv()
        bg = json.loads(r6.get("result", {}).get("content", [{}])[0].get("text", "{}"))
        check("MCP background 返回 running 或 done", bg.get("status") in ("running", "done"), str(bg)[:300])
        if bg.get("status") == "running":
            check("running 返回 pid/task_id", bool(bg.get("pid")) and bg.get("task_id", "") != "", str(bg)[:300])
            # status(all=true) 仍能立即响应
            send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "status", "arguments": {"all": True}}})
            r7 = recv()
            st7 = r7.get("result", {}).get("content", [{}])[0].get("text", "")
            check("后台运行期间 status 立即响应", ("正在运行的任务" in st7 or "最近任务记录" in st7) and "任务记录" in st7, str(r7)[:200])
        # MCP 参数校验 / 路径边界 / 重复任务标识拒绝盲猜
        send({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": str(project), "brief_text": "x", "timeout_min": 0}}})
        r8 = recv()
        check("MCP 拒绝 timeout_min=0（-32602）", r8.get("error", {}).get("code") == -32602 and "有限数字" in r8.get("error", {}).get("message", ""), str(r8)[:200])
        send({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": "-evil", "brief_text": "x"}}})
        r9 = recv()
        check("MCP 拦截以 '-' 开头的选项注入", r9.get("error", {}).get("code") == -32602 and "不能以 '-' 开头" in r9.get("error", {}).get("message", ""), str(r9)[:200])
        send({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "status", "arguments": {"task_id": "../secret"}}})
        r10 = recv()
        s10 = r10.get("result", {}).get("content", [{}])[0].get("text", "")
        check("MCP status 拦截路径遍历 task_id", r10.get("result", {}).get("isError") is True and "未找到任务记录" in s10, str(r10)[:200])
        tasks_dir_mcp = tmp / "state" / "tasks"
        for n in (1, 2):
            (tasks_dir_mcp / f"dup-{n}.json").write_text(json.dumps({"task_id": "DUP-TID", "pid": 9000 + n, "dir": str(project)}), encoding="utf-8")
        send({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "status", "arguments": {"task_id": "DUP-TID"}}})
        r11 = recv()
        s11 = r11.get("result", {}).get("content", [{}])[0].get("text", "")
        check("MCP 重复 task_id 拒绝盲猜并提示", r11.get("result", {}).get("isError") is True and "无法安全选取" in s11, str(r11)[:200])
        proc.stdin.write("[1, 2]\n")
        proc.stdin.flush()
        r12 = recv()
        check("MCP 非对象 JSON 请求返回 -32600", r12.get("error", {}).get("code") == -32600, str(r12)[:200])
        proc.stdin.close()
        proc.wait(timeout=20)

        # ---------- 10. 原生后端文本解析单元测试（不需要 Gemini 应用） ----------
        print("\n[10] 原生后端文本解析")
        sys.path.insert(0, str(ROOT))
        try:
            import gd_native as gn
            sample = (
                "与 Gemini 对话\n你说 请只回复：PONG\n复制提示\n修改\nGemini 说\nPONG\nPython\n下载代码\n复制代码\n"
                "print(\"ok\")\n\ufffc\n答得好\n答得不好\n重做\n复制\n显示更多选项\n\ufffc\n上传和工具\n共享屏幕\n问问 Gemini\n"
            )
            ans = gn.extract_last_answer(sample)
            check("提取到回答正文", ans.startswith("PONG"), ans)
            check("去掉了代码块工具栏噪声", "下载代码" not in ans and "复制代码" not in ans and "Python" not in ans, ans)
            check("去掉了页脚噪声", "答得好" not in ans and "上传和工具" not in ans and "\ufffc" not in ans, ans)
            # followup 场景：取最后一条回答而不是上一条
            sample2 = sample + "\n你说 再问一次\nGemini 说\nSECOND_ANSWER\n\ufffc\n答得好\n答得不好\n复制\n"
            check("多轮对话取最后一条回答", gn.extract_last_answer(sample2) == "SECOND_ANSWER", gn.extract_last_answer(sample2))
            check("无回答时返回空串", gn.extract_last_answer("Google Gemini\n需要我为你做些什么？") == "")
            check("已连接文件夹解析函数可调用", isinstance(gn.connected_folders_info(), dict))
            import geminidock as gd
            proj = r"D://Code//DMES//sub"
            mount = r"D://Code//DMES"
            tp = gd.build_task_prompt(Path(proj), mount, "T1")
            check("任务模式提示词用相对路径指向 brief.md", "sub/.gemini-task/T1/brief.md" in tp and "sub/.gemini-task/T1/result.md" in tp and "DONE" in tp, tp)
            tp_same = gd.build_task_prompt(Path(mount), mount, "T1")
            check("项目目录=挂载根时提示词用 .gemini-task 相对路径", tp_same.startswith("读 .gemini-task/T1/brief.md"), tp_same)
            fp = gd.build_task_followup_prompt(Path(proj), mount, "T2", "T1")
            check("任务模式追问指向上一轮 result.md", "任务 ID：T1" in fp and "sub/.gemini-task/T1/result.md" in fp and "sub/.gemini-task/T2/result.md" in fp, fp)
            fp_in = gd.build_task_followup_prompt(Path(proj), mount, "T2", "T1", inplace=True)
            check("原地续聊追问：沿用对话上下文（不忽略历史）", "沿用本对话上下文" in fp_in and "忽略本对话此前所有历史消息" not in fp_in and "sub/.gemini-task/T1/result.md" in fp_in, fp_in)
            check("新开对话追问保持独立新任务措辞", "独立新任务" in fp and "沿用本对话上下文" not in fp, fp)
            check("native 提供原地续聊与自动连接文件夹入口", hasattr(gn.NativeGemini, "resume_task_conversation") and hasattr(gn.NativeGemini, "connect_folder_ui"))
            _old_proxy = {k: os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy")}
            try:
                os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
                os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9"
                os.environ["http_proxy"] = "http://127.0.0.1:9"
                _le = gn.launch_env()
                check("冷启动环境剥离 HTTP(S)_PROXY", "HTTP_PROXY" not in _le and "HTTPS_PROXY" not in _le and "http_proxy" not in _le and "PATH" in _le)
            finally:
                for _k, _v in _old_proxy.items():
                    if _v is None:
                        os.environ.pop(_k, None)
                    else:
                        os.environ[_k] = _v
            check("冷启动宽限期/主窗口尺寸常量有效", gn.LAUNCH_GRACE_SEC >= 3.0 and gn._MAIN_MIN_H >= 200)
            check("模型别名归一化 auto/自动", gn.normalize_model("auto") == "自动" and gn.normalize_model("自动") == "自动" and gn.normalize_model("默认") == "自动")
            check("模型别名归一化 neon/深入", gn.normalize_model("neon") == "Neon" and gn.normalize_model("深入") == "Neon")
            check("模型别名归一化 carbon/代码", gn.normalize_model("carbon") == "Carbon" and gn.normalize_model("代码") == "Carbon")
            check("模型别名归一化 helium/日常", gn.normalize_model("helium") == "Helium" and gn.normalize_model("日常") == "Helium")
            check("单选名字解析：已选中/自动/英文模型", gn._parse_model_from_radio("已选中 日常帮助 Helium") == "Helium"
                  and gn._parse_model_from_radio("自动 根据需求调整回答") == "自动"
                  and gn._parse_model_from_radio("更深入的分析 Neon") == "Neon"
                  and gn._parse_model_from_radio("代码和复杂工作 Carbon") == "Carbon")

            # ---------- 11. 覆盖补齐：账号隔离 / 挂载解析 / 草稿备份 / 新子命令 ----------
            print("\n[11] 账号隔离、resolve-mount 与新增子命令")
            import shutil as _sh
            import tempfile as _tf
            old_env = {k: os.environ.get(k) for k in ("LOCALAPPDATA", "GEMINI_APP_RUN_USER_ALIAS", "GEMINIDOCK_USER_ALIAS", "GEMINIDOCK_STATE_DIR")}
            tmp_home = Path(_tf.mkdtemp(prefix="gd-unit-"))
            try:
                (tmp_home / "Google" / "Gemini" / "Config").mkdir(parents=True)
                (tmp_home / "Google" / "Gemini" / "Config" / "account_config").write_text("user1\x10\x02", encoding="utf-8")
                (tmp_home / "Gemini").mkdir(parents=True)
                root_a = tmp_home / "work" / "a"
                root_b = tmp_home / "work" / "b"
                (root_a / "sub").mkdir(parents=True)
                (root_b / "x").mkdir(parents=True)
                (tmp_home / "Gemini" / "connected_folders.json").write_text(json.dumps({
                    "accounts": {
                        "h1": {"userAlias": "user1", "mounted": [str(root_a)]},
                        "h2": {"userAlias": "user2", "mounted": [str(root_b)]},
                    }
                }), encoding="utf-8")
                os.environ["LOCALAPPDATA"] = str(tmp_home)
                for k in ("GEMINI_APP_RUN_USER_ALIAS", "GEMINIDOCK_USER_ALIAS"):
                    os.environ.pop(k, None)
                check("account_alias 清理控制字符", gn.account_alias() == "user1", repr(gn.account_alias()))
                r1 = gn.resolve_mount(str(root_a / "sub"))
                check("resolve_mount 当前账号 parent 匹配", r1["folder_mode"] == "parent" and os.path.normcase(r1["mount_dir"]) == os.path.normcase(str(root_a)), r1)
                r_other = gn.resolve_mount(str(root_b / "x"))
                check("多账号严格隔离：user1 看不到 user2 的目录", r_other["folder_mode"] == "unconnected", r_other)
                os.environ["GEMINI_APP_RUN_USER_ALIAS"] = "user2"
                r2 = gn.resolve_mount(str(root_b / "x"))
                check("GEMINI_APP_RUN_USER_ALIAS 覆盖生效", r2["folder_mode"] == "parent" and r2["active_user_alias"] == "user2", r2)
                os.environ.pop("GEMINI_APP_RUN_USER_ALIAS", None)
                os.environ["GEMINIDOCK_STATE_DIR"] = str(tmp_home / "state")
                bp = gn.backup_draft("draft-text-测试")
                check("草稿备份落盘可读", Path(bp).is_file() and Path(bp).read_text(encoding="utf-8") == "draft-text-测试", bp)
                env2 = os.environ.copy()
                env2["LOCALAPPDATA"] = str(tmp_home)
                env2["GEMINI_APP_RUN_USER_ALIAS"] = "user2"
                r = subprocess.run([sys.executable, str(ROOT / "geminidock.py"), "resolve-mount", "--dir", str(root_b / "x"), "--json"],
                                   capture_output=True, text=True, encoding="utf-8", env=env2, timeout=30)
                j = json.loads(r.stdout.strip())
                check("CLI resolve-mount --json 输出契约", r.returncode == 0 and j.get("folder_mode") == "parent" and j.get("active_user_alias") == "user2", r.stdout[:160])
                r = subprocess.run([sys.executable, str(ROOT / "geminidock.py"), "dismiss-backup-prompt"], capture_output=True, text=True, encoding="utf-8", env=env2, timeout=20)
                check("CLI dismiss-backup-prompt 返回 JSON ok", r.returncode == 0 and json.loads(r.stdout.strip()).get("ok") is True, r.stdout[:120])
                r = subprocess.run([sys.executable, str(ROOT / "geminidock.py"), "pool-status"], capture_output=True, text=True, encoding="utf-8", env=env2, timeout=20)
                check("CLI pool-status 可调用", r.returncode == 0 and "复用池" in r.stdout, r.stdout[:80])
                r = subprocess.run([sys.executable, str(ROOT / "geminidock.py"), "read-model", "--backend", "web"], capture_output=True, text=True, encoding="utf-8", env=env2, timeout=20)
                check("CLI read-model(web) 输出 JSON 且标记不可读", json.loads(r.stdout.strip()).get("model_readable") is False, r.stdout[:120])
                # 中途插话信号文件消费 + 新参数解析 + rename-conv 缺参
                sf = tmp_home / "steer.txt"
                sf.write_text("插话内容", encoding="utf-8")
                got = gn.NativeGemini._consume_steer_file(str(sf))
                check("steer-file 被读取并删除", got == "插话内容" and not sf.exists() and gn.NativeGemini._consume_steer_file(str(sf)) == "", got)
                parsed = gd.build_parser().parse_args(["--dir", "x", "--brief", "y", "--steer-file", "s.txt", "--conv-title", "T1"])
                check("CLI 接受 --steer-file 与 --conv-title", parsed.steer_file == "s.txt" and parsed.conv_title == "T1")
                r = subprocess.run([sys.executable, str(ROOT / "geminidock.py"), "rename-conv"], capture_output=True, text=True, encoding="utf-8", env=env2, timeout=20)
                check("rename-conv 缺参数返回 2", r.returncode == 2, f"rc={r.returncode}")
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                _sh.rmtree(tmp_home, ignore_errors=True)

            # ---------- 12. 长任务自愈 / 质量门 / MAYBE_SENT 跨调用防重派 / 新退出码 ----------
            print("\n[12] 长任务自愈、质量门、MAYBE_SENT 防重派与退出码细分")
            import gd_heal
            import gd_quality
            from gd_web import ConvLost, NeedsAttention, TaskStalled, WebError

            check(
                "退出码细分：停滞 16 / 等确认 17 / 会话失联 19",
                TaskStalled.exit_code == 16 and NeedsAttention.exit_code == 17 and ConvLost.exit_code == 19
                and isinstance(TaskStalled("x"), WebError) and isinstance(NeedsAttention("x"), WebError) and isinstance(ConvLost("x"), WebError),
            )
            parsed_qg = gd.build_parser().parse_args(["--dir", "x", "--brief", "y", "--quality-gate"])
            check("CLI 接受 --quality-gate 参数", parsed_qg.quality_gate is True)

            # --- 质量门机检 ---
            tmp_q = Path(_tf.mkdtemp(prefix="gd-qg-"))
            try:
                qproj = tmp_q / "proj"
                qtask = qproj / ".gemini-task" / "TQ1"
                qtask.mkdir(parents=True)
                qbrief = qtask / "brief.md"
                qresult = qtask / "result.md"
                qbrief.write_text("写 out.txt\n\n## 怎么算过\n- `out.txt` 存在\n- 运行 pytest 通过\n", encoding="utf-8")
                good = (
                    "状态: ok\n\n## 结果\n写好了 out.txt\n\n## 改动\n新增 out.txt\n\n"
                    "## 验证\n运行 pytest，12 个用例通过\n\n## 没做完\n无\n\n## 要我接手\n无\n\nDONE\n"
                )
                qresult.write_text(good, encoding="utf-8")
                ok0, issues0 = gd_quality.check_result_quality(qresult, qbrief, qproj)
                check("质量门：缺验收文件时判不通过", (not ok0) and any("out.txt" in i for i in issues0), str(issues0))
                (qproj / "out.txt").write_text("x", encoding="utf-8")
                ok1, issues1 = gd_quality.check_result_quality(qresult, qbrief, qproj)
                check("质量门：规范五段式+状态+验收文件齐备时通过", ok1 and not issues1, str(issues1))
                qresult.write_text(
                    "状态: ok\n\n## 结果\n写好了 123 行\n\n## 改动\n新增 out.txt\n\n"
                    "## 验证\n无\n\n## 没做完\n无\n\n## 要我接手\n无\n\nDONE\n",
                    encoding="utf-8",
                )
                ok_num, issues_num = gd_quality.check_result_quality(qresult, qbrief, qproj)
                check("质量门：验证段缺数字不被其它章节数字误满足", (not ok_num) and any("验证" in i for i in issues_num), str(issues_num))
                qresult.write_text(
                    "状态: ok\n\n## 结果\n写好了 out.txt\n\n## 改动\n新增 out.txt\n\n"
                    "## 验证\n- 验证: pytest 12 个用例通过\n\n## 没做完\n无\n\n## 要我接手\n无\n\nDONE\n",
                    encoding="utf-8",
                )
                ok_list, issues_list = gd_quality.check_result_quality(qresult, qbrief, qproj)
                check("质量门：支持列表式验证段", ok_list and not issues_list, str(issues_list))
                qresult.write_text(good, encoding="utf-8")
                qresult.write_text("只有一段普通回答\n\nDONE\n", encoding="utf-8")
                ok2, issues2 = gd_quality.check_result_quality(qresult, qbrief, qproj)
                check("质量门：缺首行状态与五段式章节时判不通过", (not ok2) and any("状态" in i for i in issues2) and any("五段式" in i for i in issues2), str(issues2))
                gd_quality.strip_trailing_done(qresult)
                check("质量门：strip_trailing_done 去掉末行 DONE", not qresult.read_text(encoding="utf-8").rstrip().endswith("DONE"))
                gd_quality.downgrade_result_to_partial(qresult, issues2)
                txt = qresult.read_text(encoding="utf-8")
                check("质量门：追问到上限降级为 状态: partial 并保留 DONE", txt.startswith("状态: partial") and "[自动自检降级]" in txt and txt.rstrip().endswith("DONE"), txt[:80])
                p1 = gd_quality.build_quality_followup_prompt(qproj, str(qproj), "TQ1", ["缺少章节"], 1)
                check("质量门：任务模式追问词指向 result.md 且要求 DONE", ".gemini-task/TQ1/result.md" in p1 and "DONE" in p1 and "第 1/2 轮" in p1)
                p2 = gd_quality.build_quality_followup_chat_prompt(qproj, "TQ1", ["缺少章节"], 2)
                check("质量门：对话模式追问词要求五段式与状态行", "状态: ok|partial|blocked" in p2 and "要我接手" in p2 and "第 2/2 轮" in p2)
                # 启用规则：flag / env / 任务书约定
                plain_brief = tmp_q / "plain.md"
                plain_brief.write_text("普通任务书\n", encoding="utf-8")
                marker_brief = tmp_q / "marker.md"
                marker_brief.write_text("写完后首行写 状态: ok|partial|blocked\n", encoding="utf-8")
                import argparse as _ap

                no_qg = _ap.Namespace(quality_gate=False)
                yes_qg = _ap.Namespace(quality_gate=True)
                old_qenv = os.environ.pop("GEMINI_APP_QUALITY_GATE", None)
                old_qenv2 = os.environ.pop("GEMINIDOCK_QUALITY_GATE", None)
                try:
                    check("质量门：默认关闭，任务书含 状态约定 时自动启用",
                          (not gd_quality.should_enable_quality_gate(no_qg, plain_brief)) and gd_quality.should_enable_quality_gate(no_qg, marker_brief))
                    check("质量门：--quality-gate 强制启用", gd_quality.should_enable_quality_gate(yes_qg, plain_brief))
                    os.environ["GEMINI_APP_QUALITY_GATE"] = "1"
                    check("质量门：环境变量 GEMINI_APP_QUALITY_GATE=1 启用", gd_quality.should_enable_quality_gate(no_qg, plain_brief))
                    os.environ["GEMINI_APP_QUALITY_GATE"] = "0"
                    check("质量门：环境变量 =0 强制关闭（覆盖任务书约定）", not gd_quality.should_enable_quality_gate(no_qg, marker_brief))
                finally:
                    os.environ.pop("GEMINI_APP_QUALITY_GATE", None)
                    if old_qenv is not None:
                        os.environ["GEMINI_APP_QUALITY_GATE"] = old_qenv
                    if old_qenv2 is not None:
                        os.environ["GEMINIDOCK_QUALITY_GATE"] = old_qenv2
            finally:
                shutil.rmtree(tmp_q, ignore_errors=True)

            # --- 长任务自愈：指标/慢判定/阈值/开关 ---
            tmp_h = Path(_tf.mkdtemp(prefix="gd-heal-"))
            old_st = os.environ.get("GEMINIDOCK_STATE_DIR")
            old_hvars = {k: os.environ.get(k) for k in ("GEMINI_APP_RUN_DISABLE_AUTO_RESTART", "GEMINI_APP_SLOW_PROBE_MEDIAN_SEC")}
            try:
                os.environ["GEMINIDOCK_STATE_DIR"] = str(tmp_h / "state")
                for i, d in enumerate((22.0, 18.0, 25.0, 19.0, 21.0)):
                    gd_heal.record_metric("probe", d, ok=True)
                slow, reason, details = gd_heal.evaluate_app_slow(since_ts=0.0)
                check("自愈：最近 5 次 probe 中位数 > 15s 判慢", slow and details.get("reason_type") == "probe_slow", f"{slow} {reason}")
                os.environ["GEMINI_APP_SLOW_PROBE_MEDIAN_SEC"] = "100"
                slow2, _r2, _d2 = gd_heal.evaluate_app_slow(since_ts=0.0)
                check("自愈：慢阈值可用环境变量覆盖", not slow2)
                os.environ.pop("GEMINI_APP_SLOW_PROBE_MEDIAN_SEC", None)
                (tmp_h / "state" / "native_metrics.jsonl").unlink()
                gd_heal.record_metric("dispatch", 30.0, ok=False, timeout=True)
                gd_heal.record_metric("dispatch", 28.0, ok=False, timeout=True)
                slow3, reason3, details3 = gd_heal.evaluate_app_slow(since_ts=0.0)
                check("自愈：连续 2 次 dispatch 超时判卡", slow3 and details3.get("reason_type") == "dispatch_timeout_streak", reason3)
                gd_heal.record_metric("probe", 1.0, ok=True)
                metrics = gd_heal.load_metrics(since_ts=0.0)
                check("自愈：指标滚动文件可读且含 probe/dispatch", len(metrics) == 3 and {m.get("op") for m in metrics} == {"probe", "dispatch"}, str(len(metrics)))
                gd_heal.save_health({"last_restart_ok": True})
                hp = tmp_h / "state" / "app_health.json"
                check("自愈：save_health 原子落盘且无 .tmp 残留", hp.is_file() and json.loads(hp.read_text(encoding="utf-8")).get("last_restart_ok") is True and not list((tmp_h / "state").glob("*.tmp")) and not list((tmp_h / "state").glob(".*.tmp")))
                gd.save_json(tmp_h / "state" / "state_test.json", {"k": "值"})
                sp = tmp_h / "state" / "state_test.json"
                check("状态文件原子写：可读且无临时文件残留", json.loads(sp.read_text(encoding="utf-8")).get("k") == "值" and not list((tmp_h / "state").glob("*.tmp")) and not list((tmp_h / "state").glob(".*.tmp")))
                id_proj = tmp_h / "id_proj"
                id_proj.mkdir()
                id1, _p1 = gd.create_task_dir(id_proj)
                id2, _p2 = gd.create_task_dir(id_proj)
                check("同秒连续创建任务目录 ID 唯一", id1 != id2 and bool(re.match(r"^\d{8}-\d{6}-[0-9a-f]{32}$", id1)) and bool(re.match(r"^\d{8}-\d{6}-[0-9a-f]{32}$", id2)), f"{id1} {id2}")
                os.environ["GEMINI_APP_RUN_DISABLE_AUTO_RESTART"] = "1"
                r_dis = gd_heal.maybe_auto_restart(trigger="test")
                check("自愈：GEMINI_APP_RUN_DISABLE_AUTO_RESTART=1 关闭自动重启", r_dis.get("restarted") is False and r_dis.get("skipped") == "disabled", str(r_dis))
                with gd_heal.keep_awake():
                    pass
                check("自愈：keep_awake 上下文可进入退出", True)
            finally:
                if old_st is None:
                    os.environ.pop("GEMINIDOCK_STATE_DIR", None)
                else:
                    os.environ["GEMINIDOCK_STATE_DIR"] = old_st
                for k, v in old_hvars.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                shutil.rmtree(tmp_h, ignore_errors=True)

            # --- MAYBE_SENT 跨调用防重派 ---
            tmp_ms = Path(_tf.mkdtemp(prefix="gd-ms-"))
            try:
                ms_dir = tmp_ms / "proj"
                ms_dir.mkdir()
                ms_brief = ms_dir / "brief.md"
                ms_brief.write_text("说 OK\n", encoding="utf-8")
                ms_env = os.environ.copy()
                ms_env.update({"GEMINIDOCK_STATE_DIR": str(tmp_ms / "state"), "GEMINIDOCK_BACKEND": "web", "PYTHONIOENCODING": "utf-8"})
                mark_py = (
                    "import sys; sys.path.insert(0, r'%s'); import geminidock as g; from pathlib import Path; "
                    "g.ensure_state_dirs(); g.mark_maybe_sent(Path(r'%s'), 'T-MAYBE1', 'dispatch', 'app-T-MAYBE1', '已点击发送按钮但未确认...MAYBE_SENT'); "
                    "print(g.load_maybe_sent(Path(r'%s')).get('task_id'))" % (str(ROOT), str(ms_dir), str(ms_dir))
                )
                mk = subprocess.run([sys.executable, "-c", mark_py], env=ms_env, capture_output=True, text=True, encoding="utf-8", timeout=30)
                check("MAYBE_SENT：标记写入并可按目录读回", mk.returncode == 0 and mk.stdout.strip() == "T-MAYBE1", mk.stdout + mk.stderr[:200])
                r_blk = run_cli(ms_env, ["run", "--dir", str(ms_dir), "--brief", str(ms_brief)], timeout=30)
                check("MAYBE_SENT：同目录再次派发被拦截（退出码 14）", r_blk.returncode == 14 and "MAYBE_SENT" in (r_blk.stderr or "") and "dismiss-maybe-sent" in (r_blk.stderr or ""), f"rc={r_blk.returncode} {r_blk.stderr[:120]}")
                check("MAYBE_SENT：被拦截时不会创建新任务目录", not (ms_dir / ".gemini-task").exists())
                r_ds = run_cli(ms_env, ["dismiss-maybe-sent", "--dir", str(ms_dir), "--json"], timeout=30)
                check("MAYBE_SENT：dismiss-maybe-sent 清除拦截", r_ds.returncode == 0 and json.loads(r_ds.stdout.strip()).get("cleared") == 1, r_ds.stdout[:120])
                r_ds2 = run_cli(ms_env, ["dismiss-maybe-sent", "--json"], timeout=30)
                check("MAYBE_SENT：无标记时 dismiss 返回 cleared=0", r_ds2.returncode == 0 and json.loads(r_ds2.stdout.strip()).get("cleared") == 0, r_ds2.stdout[:80])
            finally:
                shutil.rmtree(tmp_ms, ignore_errors=True)
        except Exception as exc:
            check("原生后端模块可导入", False, f"{type(exc).__name__}: {exc}")

        print("\n================ 汇总 ================")
        if FAILURES:
            print(f"失败 {len(FAILURES)} 项：")
            for f in FAILURES:
                print("  -", f)
            return 1
        print("全部通过 ✔")
        return 0
    finally:
        for p in (19555, 19556):
            with subprocess.Popen([sys.executable, str(ROOT / "geminidock.py"), "close"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as _:
                pass
        srv.shutdown()
        time.sleep(0.5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
