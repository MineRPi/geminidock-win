"""gd_web.py — Gemini 网页版（gemini.google.com）页面驱动层。

通过 CDP 在页面内执行一组自愈式 JS（多选择器回退），完成：
  · 登录态 / 页面就绪检测
  · 新建对话、打开指定对话（conv_id）
  · 写入提示词并发送（Input.insertText 为主，execCommand / paste 为备）
  · 附件上传（input[type=file] + DOM.setFileInputFiles）
  · 等待回答生成结束（stop 按钮 + 文本稳定双判据）
  · 提取回答 Markdown（保留代码块围栏）

页面脚本通过 Page.addScriptToEvaluateOnNewDocument 注入，每次导航自动生效。
"""

from __future__ import annotations

import time
from typing import Callable

from gd_cdp import CDPError, CDPSession, WebSocketError

# --------------------------------------------------------------------------- #
# 注入页面的 JS 库（ES2017，无外部依赖）
# --------------------------------------------------------------------------- #

_JS_LIB = r"""
(() => {
  if (window.__gd && window.__gd.version === 10) return true;
  const GD = {};
  GD.version = 10;

  // 可见性判定：注意不能只看 getClientRects().length——Quill 的隐藏 ql-clipboard 也有 1px 盒子且位于屏幕外很左侧
  GD.vis = (el) => {
    if (!el) return false;
    let rects;
    try { rects = el.getClientRects(); } catch (e) { return false; }
    if (!rects.length) return false;
    const r = rects[0];
    if (r.right < -5000 || r.bottom < -5000) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  GD.txt = (el) => ((el && (el.innerText || el.textContent)) || '').trim();
  GD.isHiddenHelper = (el) => !!el && !!el.closest && !!el.closest('.ql-clipboard, .cdk-visually-hidden, .assistive-tech-only');

  GD.composer = () => {
    const sels = [
      '[data-test-id="prompt-input"]',
      'rich-textarea .ql-editor[contenteditable="true"]',
      '.ql-editor[contenteditable="true"]',
      'rich-textarea div[contenteditable="true"]',
      'div[contenteditable="true"][role="textbox"]',
      'div[contenteditable="true"]',
      'textarea',
    ];
    for (const s of sels) {
      const els = [...document.querySelectorAll(s)].filter((el) => GD.vis(el) && !GD.isHiddenHelper(el));
      if (els.length) return els[els.length - 1];
    }
    return null;
  };

  GD.sendButton = () => {
    const sels = [
      'button.send-button',
      'button[aria-label*="发送"]',
      '[role="button"][aria-label*="发送"]',
      'button[aria-label*="Send"]',
      '[role="button"][aria-label*="Send"]',
      '[data-test-id*="send-button"]',
      '[data-test-id*="send_button"]',
      'button[aria-label*="提交"]',
      'button[aria-label*="Submit"]',
    ];
    for (const s of sels) {
      const els = [...document.querySelectorAll(s)].filter(GD.vis);
      if (els.length) return els[els.length - 1];
    }
    return null;
  };

  GD.stopVisible = () => {
    const sels = [
      'button[aria-label*="停止"]',
      '[role="button"][aria-label*="停止"]',
      'button[aria-label*="Stop"]',
      '[role="button"][aria-label*="Stop"]',
      '[data-test-id*="stop"]',
      'button.stop-button',
    ];
    for (const s of sels) {
      if ([...document.querySelectorAll(s)].some(GD.vis)) return true;
    }
    const b = GD.sendButton();
    if (b) {
      const al = (b.getAttribute('aria-label') || '') + ' ' + (b.textContent || '');
      if (/stop|停止/i.test(al)) return true;
      if (b.querySelector('[fonticon="stop"], .stop-icon')) return true;
    }
    return false;
  };

  // 把一条回答容器转成 Markdown 文本：保留 <pre> 代码块围栏，剔除按钮/思考过程等噪声
  GD.toMd = (el) => {
    let clone;
    try { clone = el.cloneNode(true); } catch (e) { return GD.txt(el); }
    const drop = [
      'button', '[role="button"]', 'svg', 'message-actions', 'sources-carousel', 'response-footer', '.response-footer',
      '.cdk-visually-hidden', 'mat-icon', 'model-thoughts', '.thoughts', '.thoughts-container',
      '.loading-indicator', '.avatar', 'extensions-bottom-sheet', 'citation-info',
      '[aria-label="引用"]', '.sources-list',
    ];
    clone.querySelectorAll(drop.join(',')).forEach((n) => n.remove());

    const makeFence = (lang, codeText) => {
      const el = document.createElement('div');
      el.style.whiteSpace = 'pre-wrap';   // 防止 innerText 把围栏里的换行折叠成空格
      el.textContent = '\n```' + (lang || '') + '\n' + codeText.replace(/\n+$/, '') + '\n```\n';
      return el;
    };

    // 新版 React 前端：div[data-testid="code-block"] 包着语言标签/复制按钮 + <pre><code>
    clone.querySelectorAll('[data-testid="code-block"]').forEach((block) => {
      const pre = block.querySelector('pre');
      if (!pre) return;
      const code = pre.querySelector('code');
      let lang = pre.getAttribute('data-lang') || '';
      if (!lang && code) {
        const m = (code.className || '').match(/language-([\w+#.-]+)/);
        if (m) lang = m[1];
      }
      if (!lang) {
        const headTxt = ((block.firstElementChild && block.firstElementChild.innerText) || '').trim();
        const m = headTxt.match(/^([A-Za-z+#]{2,20})\b/);
        if (m) lang = m[1].toLowerCase();
      }
      const t = ((code || pre).innerText || (code || pre).textContent || '');
      block.replaceWith(makeFence(lang, t));
    });

    // 经典 Angular 前端（以及未被 code-block 包裹的零散 pre）
    clone.querySelectorAll('pre').forEach((pre) => {
      const code = pre.querySelector('code');
      let t = ((code || pre).innerText || (code || pre).textContent || '');
      let lang = pre.getAttribute('data-lang') || '';
      if (!lang && code) {
        const m = (code.className || '').match(/language-([\w+#.-]+)/);
        if (m) lang = m[1];
      }
      pre.replaceWith(makeFence(lang, t));
    });
    clone.querySelectorAll('br').forEach((br) => br.replaceWith('\n'));

    // 挂到屏幕外读取 innerText，才能拿到块级换行
    const host = document.createElement('div');
    host.style.cssText = 'position:fixed;left:-99999px;top:0;width:900px;opacity:0;pointer-events:none;white-space:normal;';
    host.setAttribute('aria-hidden', 'true');
    host.appendChild(clone);
    document.body.appendChild(host);
    let out = '';
    try { out = host.innerText || host.textContent || ''; } finally { host.remove(); }
    return out.replace(/\u00a0/g, ' ').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  };

  GD.responseEls = () => {
    const sels = [
      '[data-test-id="model-response"]',   // 新版 React 前端
      'model-response',                    // 经典 Angular 前端
      'message-content',
      '[data-model-response-turn-id]',
      '[data-response-index]',
    ];
    for (const s of sels) {
      const els = [...document.querySelectorAll(s)].filter(GD.vis);
      if (els.length) return els;
    }
    return [];
  };

  // 新版 React 前端每轮回答带 data-turn-status（streaming / settled 等）
  // 是否访客（未登录）：页面上能看到"登录 / Sign in"入口即视为访客
  GD.guest = () => {
    const sels = ['[data-test-id="sign-in-button"]', '[data-test-id="mavatar-sign-in-button"]', 'a[href*="ServiceLogin"]', 'a[href*="accounts.google.com"]'];
    for (const s of sels) {
      if ([...document.querySelectorAll(s)].some(GD.vis)) return true;
    }
    const btns = [...document.querySelectorAll('button, [role="button"]')].filter(GD.vis);
    return btns.some((b) => /^(登录|Sign in)$/i.test((b.innerText || '').trim()));
  };

  // 当前页面用的是哪套前端：新版 React（data-test-id 原子类）还是经典 Angular（自定义元素）
  GD.ui = () => {
    if (document.querySelector('[data-test-id="chat-container"], [data-test-id="prompt-input"], [data-test-id="model-response"]')) return 'react';
    if (document.querySelector('rich-textarea, model-response, message-content, chat-window')) return 'angular';
    return 'unknown';
  };

  GD.turnStatus = () => {
    const els = [...document.querySelectorAll('[data-test-id="model-response"][data-turn-status], [data-turn-status]')];
    if (!els.length) return '';
    return els[els.length - 1].getAttribute('data-turn-status') || '';
  };
  GD.responses = () => GD.responseEls().map(GD.toMd);

  GD.hash = (s) => {
    let h = 5381;
    for (let i = 0; i < s.length; i++) { h = ((h << 5) + h + s.charCodeAt(i)) | 0; }
    return (h >>> 0).toString(16) + ':' + s.length;
  };

  GD.account = () => {
    const host = location.hostname || '';
    if (host.includes('accounts.google.com') || /\/ServiceLogin/i.test(location.href)) return 'login_required';
    if (GD.composer()) return 'ok';
    const signIn = [...document.querySelectorAll('a[href*="accounts.google.com"], a[href*="ServiceLogin"], a[href*="signin"]')].find(GD.vis);
    if (signIn) return 'login_required';
    return 'loading';
  };

  GD.state = () => {
    const comp = GD.composer();
    const els = GD.responseEls();
    let last = '';
    if (els.length) {
      try { last = GD.toMd(els[els.length - 1]); } catch (e) { last = ''; }
    }
    const b = GD.sendButton();
    return {
      url: location.href,
      title: document.title || '',
      account: GD.account(),
      composer: !!comp,
      composerLen: comp ? ((comp.isContentEditable ? (comp.innerText || comp.textContent || '') : (comp.value || '')) || '').replace(/\u200b/g, '').trim().length : 0,
      sendButton: !!b,
      sendDisabled: !b || !!b.disabled || b.getAttribute('aria-disabled') === 'true',
      stop: GD.stopVisible(),
      turn: GD.turnStatus(),
      ui: GD.ui(),
      guest: GD.guest(),
      count: els.length,
      lastLen: last.length,
      lastHash: GD.hash(last),
      convId: (location.pathname.match(/\/app\/([A-Za-z0-9_-]+)/) || [])[1] || '',
    };
  };

  GD.lastText = () => {
    const els = GD.responseEls();
    if (!els.length) return '';
    return GD.toMd(els[els.length - 1]);
  };

  // 聚焦输入框并全选已有内容（随后由 Input.insertText 覆盖写入）
  GD.focusComposer = () => {
    const ed = GD.composer();
    if (!ed) return false;
    try { ed.focus(); } catch (e) {}
    try {
      if (ed.isContentEditable) {
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(ed);
        sel.removeAllRanges();
        sel.addRange(range);
      } else if (typeof ed.select === 'function') {
        ed.select();
      }
    } catch (e) {}
    return true;
  };

  GD.execInsert = (text) => {
    const ed = GD.composer();
    if (!ed) return { ok: false, reason: 'no_composer' };
    GD.focusComposer();
    let ok = false;
    try { ok = document.execCommand('insertText', false, text); } catch (e) { ok = false; }
    const len = ((ed.isContentEditable ? (ed.innerText || ed.textContent || '') : (ed.value || '')) || '').replace(/\u200b/g, '').trim().length;
    return { ok: !!ok, len: len };
  };

  GD.pasteText = (text) => {
    const ed = GD.composer();
    if (!ed) return { ok: false, reason: 'no_composer' };
    GD.focusComposer();
    try {
      const dt = new DataTransfer();
      dt.setData('text/plain', text);
      const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
      ed.dispatchEvent(ev);
    } catch (e) { return { ok: false, reason: String(e) }; }
    const len = ((ed.isContentEditable ? (ed.innerText || ed.textContent || '') : (ed.value || '')) || '').replace(/\u200b/g, '').trim().length;
    return { ok: len > 0, len: len };
  };

  GD.send = () => {
    const b = GD.sendButton();
    if (!b) return { ok: false, reason: 'no_send_button' };
    if (b.disabled || b.getAttribute('aria-disabled') === 'true') return { ok: false, reason: 'send_disabled' };
    try { b.click(); } catch (e) { return { ok: false, reason: String(e) }; }
    return { ok: true };
  };

  GD.fileInput = () => document.querySelector('input[type="file"]');
  GD.clickUpload = () => {
    const sels = [
      'button[aria-label*="上传"]', 'button[aria-label*="添加文件"]', 'button[aria-label*="附加"]',
      'button[aria-label*="Upload"]', 'button[aria-label*="Add files"]', 'button[aria-label*="Attach"]',
      'button[aria-label*="添加图片"]',
    ];
    for (const s of sels) {
      const b = [...document.querySelectorAll(s)].find(GD.vis);
      if (b) { b.click(); return true; }
    }
    return false;
  };

  // 模型切换（实验性）：点开模型选择器，在菜单项里按名称匹配
  GD.modelButton = () => {
    const sels = [
      '[data-test-id="model-picker"]', 'button[data-test-id="model-picker"]',
      'button[aria-label*="模型"]', 'button[aria-label*="Model"]', 'button[aria-label*="切换模型"]',
    ];
    for (const s of sels) {
      const b = [...document.querySelectorAll(s)].find(GD.vis);
      if (b) return b;
    }
    return null;
  };
  GD.openModelMenu = () => {
    const b = GD.modelButton();
    if (!b) return { ok: false, reason: 'no_model_button' };
    b.click();
    return { ok: true };
  };
  GD.pickModel = (label) => {
    const low = String(label || '').toLowerCase();
    const items = [...document.querySelectorAll('[role="menuitem"], [role="option"], [role="menuitemradio"], [role="button"], button')].filter(GD.vis);
    const hit = items.find((el) => {
      const t = (GD.txt(el) + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
      return low && t.includes(low);
    });
    if (!hit) {
      return { ok: false, reason: 'no_match', options: items.map((i) => GD.txt(i).slice(0, 40)).filter(Boolean).slice(0, 24) };
    }
    hit.click();
    return { ok: true, picked: GD.txt(hit).slice(0, 80) };
  };

  window.__gd = GD;
  return true;
})();
"""


class WebError(RuntimeError):
    """网页驱动通用错误。exit_code 与 CLI 退出码对应。"""

    exit_code = 11


class NotLoggedIn(WebError):
    exit_code = 11


class PageNotReady(WebError):
    exit_code = 11


class ConvNotFound(WebError):
    exit_code = 13


class SendFailed(WebError):
    exit_code = 14


class SessionSetupError(WebError):
    """会话或任务模式准备失败（无法新建对话 / 切换任务模式 / 附加文件夹）。对齐原版退出码 12。"""
    exit_code = 12


class ReplyTimeout(WebError):
    exit_code = 124

    def __init__(self, message: str, partial: str = ""):
        super().__init__(message)
        self.partial = partial


class TaskStalled(WebError):
    """对话提前停顿（已不在生成状态），result.md 长时间没有进展 / 续跑达到上限仍未出现 DONE。对齐原版退出码 16。"""
    exit_code = 16


class NeedsAttention(WebError):
    """对话停在「需要注意」（等待人工确认）超过阈值仍未继续。对齐原版退出码 17。"""
    exit_code = 17


class ConvLost(WebError):
    """续聊目标会话持续找不到（标记消失/侧栏无此对话，应用重启或会话被删）。对齐原版退出码 19。"""
    exit_code = 19


_EMPTY_STATE = {
    "account": "loading", "composer": False, "composerLen": 0, "sendButton": False, "sendDisabled": True,
    "stop": False, "turn": "", "ui": "", "guest": False, "count": 0, "lastLen": 0, "lastHash": "", "url": "", "convId": "",
}


class GeminiWeb:
    def __init__(self, cdp: CDPSession, port: int | None = None, prefix: str | None = None):
        self.cdp = cdp
        self.port = port
        self.prefix = prefix
        self.last_error = ""
        self._prepare(cdp)

    def _prepare(self, cdp: CDPSession) -> None:
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _JS_LIB})

    def _revive(self) -> bool:
        """调试连接被关（页面重载/渲染进程重启/前端换壳）后重新附着到该标签页。"""
        if not self.port or not self.prefix:
            return False
        import gd_cdp

        try:
            new_cdp = gd_cdp.attach_page(self.port, self.prefix)
            self._prepare(new_cdp)
        except Exception:
            return False
        try:
            self.cdp.close()
        except Exception:
            pass
        self.cdp = new_cdp
        return True

    # ------------------------------------------------------------------ #
    # 基础操作
    # ------------------------------------------------------------------ #

    def state(self) -> dict:
        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                st = self.cdp.eval("window.__gd ? window.__gd.state() : null")
                self.last_error = ""
                return st or dict(_EMPTY_STATE)
            except (CDPError, WebSocketError, OSError) as exc:
                last_exc = exc
                self.last_error = f"{type(exc).__name__}: {exc}"
                # 连接断了或上下文不可用：重新附着一次（不重放任何发送动作，只恢复观测）
                if attempt < 3:
                    time.sleep(0.4)
                    if isinstance(exc, (WebSocketError, OSError)) or "closed" in str(exc).lower() or "Cannot find context" in str(exc):
                        self._revive()
                    continue
        _ = last_exc
        return dict(_EMPTY_STATE)

    def _wait_document(self, timeout: float, ready_states: tuple[str, ...], what: str, settle_sec: float = 1.2) -> dict:
        """轮询直到文档加载完成、到达期望状态，并稳定保持 settle_sec（避开 SPA 水合未完成就发消息）。"""
        deadline = time.monotonic() + timeout
        last_url = ""
        first_ok_at: float | None = None
        while time.monotonic() < deadline:
            try:
                ready = self.cdp.eval("document.readyState")
            except CDPError:
                first_ok_at = None
                time.sleep(0.3)
                continue
            if ready in ("interactive", "complete"):
                st = self.state()
                last_url = st.get("url") or last_url
                if st.get("account") == "login_required":
                    raise NotLoggedIn(f"Gemini 网页处于未登录状态（{last_url or 'accounts.google.com'}），请先运行：geminidock login")
                if st.get("account") in ready_states and ready == "complete":
                    now = time.monotonic()
                    if first_ok_at is None:
                        first_ok_at = now
                    elif now - first_ok_at >= settle_sec:
                        return st
                else:
                    first_ok_at = None
            time.sleep(0.4)
        raise PageNotReady(f"等待页面就绪超时（{what}，当前地址：{last_url or '未知'}）")

    def navigate(self, url: str, timeout: float = 45.0) -> None:
        try:
            self.cdp.call("Page.navigate", {"url": url}, timeout=20)
        except CDPError:
            pass
        # 给导航后的文档留出初始化时间
        time.sleep(0.5)

    # ------------------------------------------------------------------ #
    # 会话
    # ------------------------------------------------------------------ #

    def open_new_chat(self, base_url: str, timeout: float = 45.0) -> dict:
        self.navigate(base_url.rstrip("/") + "/app")
        return self._wait_document(timeout, ("ok",), "新建对话")

    def open_conversation(self, base_url: str, conv_id: str, timeout: float = 45.0) -> dict:
        self.navigate(f"{base_url.rstrip('/')}/app/{conv_id}")
        st = self._wait_document(timeout, ("ok",), f"打开对话 {conv_id}")
        # 等历史消息加载稳定（连续两次计数一致）并等生成态结束
        deadline = time.monotonic() + 25.0
        prev = -1
        stable = 0
        while time.monotonic() < deadline:
            st = self.state()
            if st.get("stop"):
                prev = -1
                stable = 0
            elif st.get("count") == prev and st.get("count", 0) >= 0 and not st.get("stop"):
                stable += 1
                if stable >= 3:
                    break
            else:
                prev = st.get("count", 0)
                stable = 0
            time.sleep(0.4)
        if st.get("count", 0) == 0:
            # 对话不存在 / 无权限时 Gemini 通常会重定向回 /app 或显示错误页
            url = st.get("url") or ""
            if f"/app/{conv_id}" not in url:
                raise ConvNotFound(f"对话 {conv_id} 打不开（页面已跳转到 {url or '新对话'}），可能已删除或不属于当前账号")
        return st

    def open_existing_conversation(self, fingerprint: str, timeout: float = 20.0) -> dict:
        """不导航，直接沿用当前标签页上的已有对话（新版 React 前端没有 /app/<id> 路由）。"""
        st = self._wait_document(timeout, ("ok",), "校验当前对话", settle_sec=0.8)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.state()
            try:
                body = self.cdp.eval("(document.body ? (document.body.innerText || '') : '').slice(0, 300000)") or ""
            except CDPError:
                body = ""
            if fingerprint and fingerprint in body and int(st.get("count") or 0) >= 1:
                return st
            time.sleep(0.5)
        raise ConvNotFound(f"当前标签页里不是目标对话（未找到标记「{fingerprint}」），可能已被新任务顶替或页面已刷新；请重新 dispatch 派发。")

    # ------------------------------------------------------------------ #
    # 输入与发送
    # ------------------------------------------------------------------ #

    def _composer_len(self) -> int:
        return int(self.state().get("composerLen") or 0)

    def fill_prompt(self, text: str) -> None:
        focused = self.cdp.eval("window.__gd.focusComposer()")
        if not focused:
            raise SendFailed("找不到 Gemini 输入框（页面结构可能已变化）")
        # 主路径：浏览器级输入事件（最贴近真实键入）
        self.cdp.call("Input.insertText", {"text": text}, timeout=60)
        time.sleep(0.15)
        got = self._composer_len()
        expected = len("".join(text.split()))
        if got >= max(1, min(expected, 20)) or (expected == 0 and got == 0):
            return
        # 备选 1：execCommand
        res = self.cdp.eval("window.__gd.execInsert(%s)" % _js_str(text))
        if res and res.get("len"):
            return
        # 备选 2：paste 事件
        res = self.cdp.eval("window.__gd.pasteText(%s)" % _js_str(text))
        if res and res.get("len"):
            return
        raise SendFailed("无法把提示词写入 Gemini 输入框（insertText / execCommand / paste 均失败）")

    def _press_enter(self) -> None:
        for typ in ("keyDown", "keyUp"):
            params = {
                "type": typ,
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            }
            if typ == "keyDown":
                params["text"] = "\r"
            try:
                self.cdp.call("Input.dispatchKeyEvent", params, timeout=10)
            except CDPError:
                pass

    def upload_files(self, paths: list[str], wait_sec: float = 1.5) -> tuple[bool, str]:
        if not paths:
            return True, ""
        if not self.cdp.eval("!!window.__gd.fileInput()"):
            self.cdp.eval("window.__gd.clickUpload()")
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and not self.cdp.eval("!!window.__gd.fileInput()"):
                time.sleep(0.15)
        obj_id = None
        try:
            obj_id = self.cdp.eval("window.__gd.fileInput()", return_by_value=False)
        except CDPError:
            obj_id = None
        if not obj_id:
            return False, "页面未提供文件上传入口"
        try:
            self.cdp.call("DOM.setFileInputFiles", {"files": paths, "objectId": obj_id}, timeout=15)
        except CDPError as exc:
            return False, f"上传附件失败：{exc}"
        time.sleep(wait_sec)
        return True, ""

    def _try_select_model(self, model: str) -> tuple[bool, str]:
        model = (model or "").strip()
        if not model:
            return True, ""
        try:
            opened = self.cdp.eval("window.__gd.openModelMenu()")
            if not (opened and opened.get("ok")):
                return False, "未找到模型选择按钮"
            time.sleep(0.5)
            picked = self.cdp.eval("window.__gd.pickModel(%s)" % _js_str(model))
            if picked and picked.get("ok"):
                time.sleep(0.3)
                return True, str(picked.get("picked") or model)
            opts = (picked or {}).get("options") or []
            # 关掉菜单
            try:
                self.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            except CDPError:
                pass
            return False, "模型菜单里没有匹配项，可选：" + " / ".join(map(str, opts[:10]))
        except CDPError as exc:
            return False, f"切换模型异常：{exc}"

    # ------------------------------------------------------------------ #
    # 主流程：发送并等待完整回答
    # ------------------------------------------------------------------ #

    def ask(
        self,
        prompt: str,
        *,
        attach: list[str] | None = None,
        model: str = "",
        timeout_sec: float = 900.0,
        stable_sec: float = 1.6,
        poll_sec: float = 0.7,
        on_sent: Callable[[dict], None] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> dict:
        """在当前已就绪的对话页发送 prompt 并等待回答完毕。

        返回 {text, conv_id, url, model_note}；超时抛 ReplyTimeout（带 partial）。
        """
        say = log or (lambda *_: None)
        st = self.state()
        if st.get("account") == "login_required":
            raise NotLoggedIn("Gemini 网页未登录，请先运行：geminidock login")
        if not st.get("composer"):
            st = self._wait_document(20.0, ("ok",), "等待输入框就绪")

        model_note = ""
        if model:
            ok, note = self._try_select_model(model)
            if ok:
                say(f"已切换模型：{note}")
            else:
                say(f"[警告] 模型切换未生效（{note}），继续使用当前界面模型")
                model_note = note

        if attach:
            missing = [p for p in attach if not _exists(p)]
            if missing:
                raise SendFailed("附件不存在：" + "，".join(missing))
            ok, why = self.upload_files(attach)
            if not ok:
                say(f"[警告] {why}，继续不带附件发送")
            else:
                say(f"已上传附件 {len(attach)} 个")

        baseline = self.state()
        n0 = int(baseline.get("count") or 0)
        url0 = baseline.get("url") or ""
        say(f"写入提示词（{len(prompt)} 字符）…")
        self.fill_prompt(prompt)
        time.sleep(0.35)  # 留一点时间让前端把发送按钮切到可用态

        sent = False
        for attempt in range(3):
            if attempt > 0:
                time.sleep(0.6)
            if attempt < 2:
                res = self.cdp.eval("window.__gd.send()")
                if not (res and res.get("ok")):
                    why = (res or {}).get("reason", "unknown")
                    if why == "no_send_button" and attempt == 0:
                        self._press_enter()
                    else:
                        if attempt == 0:
                            time.sleep(1.5)
                        continue
            else:
                self._press_enter()
            # 验证已发出：出现停止按钮 / 回答数增加 / 地址切到 /app/<id>
            probe_deadline = time.monotonic() + 6.0
            while time.monotonic() < probe_deadline:
                cur = self.state()
                if cur.get("stop") or int(cur.get("count") or 0) > n0 or (cur.get("convId") and cur.get("url") != url0) or int(cur.get("composerLen") or 0) == 0:
                    sent = True
                    break
                time.sleep(0.2)
            if sent:
                break
            say(f"发送确认第 {attempt + 1} 次未通过，重试…")
        if not sent:
            raise SendFailed("点击发送后页面没有进入生成状态（可能是网络问题或界面已变化）")

        if on_sent is not None:
            try:
                on_sent(self.state())
            except Exception:
                pass
        say("已发送，等待回答生成…")

        deadline = time.monotonic() + timeout_sec
        last_sig = ""
        last_change = time.monotonic()
        sent_at = time.monotonic()
        streamed_bytes = 0
        text = ""
        conv_id = ""
        while time.monotonic() < deadline:
            st = self.state()
            if st.get("account") == "login_required":
                raise NotLoggedIn("生成过程中 Gemini 会话掉线（需要重新登录），请运行 geminidock login")
            conv_id = st.get("convId") or conv_id
            cnt = int(st.get("count") or 0)
            tlen = int(st.get("lastLen") or 0)
            sig = f"{st.get('lastHash')}:{cnt}"
            turn = str(st.get("turn") or "")
            still_turning = bool(turn) and turn != "settled"
            if st.get("stop") or still_turning:
                last_sig = sig
                last_change = time.monotonic()
                time.sleep(poll_sec)
                continue
            if cnt <= n0:
                # 新回答尚未挂载（旧回答仍在 DOM 里，不能把上一条误当成本次结果）
                last_sig = ""
                time.sleep(0.3)
                continue
            if sig != last_sig:
                last_sig = sig
                last_change = time.monotonic()
                if tlen > streamed_bytes:
                    streamed_bytes = tlen
                    say(f"  生成中… 已输出 {tlen} 字符")
                time.sleep(poll_sec)
                continue
            if tlen > 0 and (time.monotonic() - last_change) >= stable_sec and st.get("composer"):
                try:
                    text = self.cdp.eval("window.__gd.lastText()") or ""
                except CDPError:
                    time.sleep(poll_sec)
                    continue
                if text.strip():
                    break
            time.sleep(poll_sec)
        else:
            try:
                partial = self.cdp.eval("window.__gd.lastText()") or ""
            except CDPError:
                partial = ""
            raise ReplyTimeout(f"等待 Gemini 回答超时（{timeout_sec:.0f}s），已有 {len(partial)} 字符输出", partial=partial)

        st = self.state()
        return {
            "text": text.strip() + "\n",
            "conv_id": conv_id or st.get("convId") or "",
            "url": st.get("url") or "",
            "ui": st.get("ui") or "",
            "model_note": model_note,
        }


def _exists(path: str) -> bool:
    import os

    return os.path.isfile(path)


def _js_str(text: str) -> str:
    import json

    return json.dumps(text, ensure_ascii=False)
