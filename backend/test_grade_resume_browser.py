# -*- coding: utf-8 -*-
"""真机验证：批改「保存点」+ 作业存档里的「继续批改」（迁移 0042，2026-12-02）。

用户原话：
  「批改文档要支持手动保存和自动保存两种；存下来的文档可能是没批改完的半成品，
    这是允许的；之后重新打开这个半成品，要能接着上次的进度继续批改。自动保存每半小时
    一次。半成品就存在作业存档里，作为正式作业 —— 所以在作业存档处直接加「继续批改」
    入口，而不是另设草稿区。」

## 为什么必须真浏览器

  · **学生页那一行是 SPA 模板拼出来的**：`archiveCount()`、`unfinishedByLesson`、
    `resumeHref()` 全在模板里调用。静态断言只能证明「源码里有这几个词」，
    证明不了「挂起来之后那一行真的在、href 真的拼对」——
    这个项目反复吃过「模板自闭合 / 反引号 → 整页白屏而静态检查全绿」的亏。
  · **workbench.html 是零构建页**，模板是运行时编译的。`💾 保存` 按钮点下去
    到底有没有发那个 POST，只有真挂载 + 真服务端能回答。

## 规矩（记忆里的教训，一条都不能省）

  · **同一条里必须再查一次服务端**：只看「界面上写着已保存」会把
    「界面变了、服务端没变」当成通过。这里的判据是
    `GET /api/homework-grades/<gid>` 的 `progress_at` **真的变了**。
  · **不读 `app._instance`**（生产构建里是 null）→ 只走 DOM + HTTP。
  · 自带临时库/临时 data 目录 + 自带服务进程，**不碰真库**；结束 kill 掉。
  · 本机常挂代理 → 探 127.0.0.1 会被送进代理返 502，必须自带 ProxyHandler({})。
  · 端口按检出目录名：`question-bank-ai` → 8126，否则 8125 —— 写死一个就会撞上
    另一台机器/另一个检出在跑的服务。

跑法（不需要事先启动拾课，这个脚本自己起一个临时服务）：
    backend/.venv/Scripts/python.exe backend/test_grade_resume_browser.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path

TMP = Path(tempfile.gettempdir()) / "shike_resume_browser"
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True, exist_ok=True)
os.environ["SHIKE_DB_PATH"] = str(TMP / "b.db")
os.environ["SHIKE_DATA_DIR"] = str(TMP / "data")
os.environ["SHIKE_VAULT"] = str(TMP / "vault")
os.environ["SHIKE_VAULT_INBOX"] = "0"
os.environ["SHIKE_AUTO_BACKUP"] = "0"
os.environ["SHIKE_AUTO_MIGRATE"] = "1"

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# 端口按检出目录名分（记忆里的判据）：另一个检出在跑时不至于连到别人的库上
PORT = 8126 if ROOT.name == "question-bank-ai" else 8125
BASE = "http://127.0.0.1:%d" % PORT
EDGE_PORT = 9337
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

sys.path.insert(0, str(HERE))

from app import config                                   # noqa: E402
from app.db import SessionLocal                          # noqa: E402
from app.models import HomeworkGradeItem, Lesson, LessonFile, Student   # noqa: E402
from app.schemas import GradeIn                          # noqa: E402
from app.services import grade_store as G                # noqa: E402
from app.services import storage                         # noqa: E402

assert str(config.DB_PATH) == str(TMP / "b.db"), "临时库没生效"
assert str(config.UPLOAD_DIR).startswith(str(TMP)), "data 目录没落到临时区"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
fails: list[str] = []


def check(name: str, ok: bool, detail="") -> None:
    print("  [%s] %s%s" % ("OK " if ok else "FAIL", name,
                           ("  " + str(detail)) if detail else ""))
    if not ok:
        fails.append(name)


def http_json(path: str):
    with _OPENER.open(BASE + path, timeout=30) as r:
        return json.load(r)


# ---------------------------------------------------------------- 种子数据
def make_png(path: Path, w: int = 480, h: int = 640) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes([250, 250, 250]) * w for _ in range(h))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


SAVED_AT_SEED = "2026-11-30T20:30:00"


def seed() -> tuple[int, int]:
    """一个学生 / 一节课 / 一份「批完了还没核对」的批改（带 1 题）。
    返回 (gid, sid) —— URL 里一律用它俩，别写死 1（换个库跑就错人了）。"""
    db = SessionLocal()
    try:
        stu = Student(name="续改真机学生")
        db.add(stu)
        db.flush()
        ls = Lesson(student_id=stu.id, start_at="2026-11-30T19:00",
                    duration_min=60, topic="二次函数")
        db.add(ls)
        db.flush()
        p = config.UPLOAD_DIR / "students" / ("u%d_x" % stu.id) / "hw" / "作业.png"
        make_png(p)
        lf = LessonFile(lesson_id=ls.id, name="作业.png", stored=storage.rel(p),
                        role="homework", kind="image", size_bytes=p.stat().st_size)
        db.add(lf)
        db.flush()
        g = G.create_grade(db, GradeIn(lesson_id=ls.id, file_ids=[lf.id]))
        g.status = "reviewing"
        g.progress_at = SAVED_AT_SEED          # 上次存到 11-30 20:30（要能在顶栏回显）
        db.add(HomeworkGradeItem(id="seed-1", grade_id=g.id, seq=1, page_no=1, q_no="1",
                                 stem="求 $y=x^2-2x+3$ 的顶点", verdict="correct",
                                 status="pending", run_no=0))
        db.commit()
        print("  种好：student=%d lesson=%d gid=%d（progress_at=%s）"
              % (stu.id, ls.id, g.id, SAVED_AT_SEED))
        return int(g.id), int(stu.id)
    finally:
        db.close()


# ---------------------------------------------------------------- CDP
async def send(ws, mid, method, **params):
    await ws.send(json.dumps({"id": mid, "method": method, "params": params}))
    while True:
        msg = json.loads(await ws.recv())
        if msg.get("id") == mid:
            if "error" in msg:
                raise RuntimeError("%s: %s" % (method, msg["error"]))
            return msg.get("result", {})


async def ev(ws, expr, mid):
    r = await send(ws, mid, "Runtime.evaluate", expression=expr,
                   returnByValue=True, awaitPromise=True)
    res = r.get("result", {})
    if res.get("subtype") == "error":
        raise RuntimeError("页面里报错: %s" % res.get("description"))
    return res.get("value")


async def wait_for(ws, nid, expr, want, timeout=30.0):
    t0, last = time.time(), None
    while time.time() - t0 < timeout:
        last = await ev(ws, expr, nid())
        if last == want:
            return True, last
        await asyncio.sleep(0.35)
    return False, last


# 每次新文档都挂上：整页白屏 / 模板炸掉时 window.__errs 里会有货
JS_ERR_HOOK = """
window.__errs = [];
window.addEventListener('error', (e) => window.__errs.push(String(e.message || e)));
window.addEventListener('unhandledrejection',
  (e) => window.__errs.push('rej: ' + String((e.reason && e.reason.message) || e.reason)));
"""


async def main() -> int:
    if not Path(EDGE).is_file():
        print("SKIP: 没找到 Edge（%s）" % EDGE)
        return 0
    from app import migrate
    migrate.run_migrations(verbose=False)     # 临时库是空的：建表到 head（0042）
    gid, sid = seed()

    env = dict(os.environ)
    env.update({"SHIKE_DB_PATH": str(TMP / "b.db"), "SHIKE_DATA_DIR": str(TMP / "data"),
                "SHIKE_VAULT": str(TMP / "vault"), "SHIKE_VAULT_INBOX": "0",
                "SHIKE_AUTO_BACKUP": "0"})
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app",
                            "--host", "127.0.0.1", "--port", str(PORT)],
                           cwd=str(HERE), env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    prof = tempfile.mkdtemp(prefix="edge_resume_")
    edge = None
    try:
        ok = False
        for _ in range(80):
            try:
                http_json("/api/system/info")
                ok = True
                break
            except Exception:                                # noqa: BLE001
                time.sleep(0.4)
        if not ok:
            print("  [FAIL] 临时服务没起来")
            return 1
        print("  临时服务在 %s（库：%s）" % (BASE, TMP / "b.db"))

        edge = subprocess.Popen([EDGE, "--headless=new",
                                 "--remote-debugging-port=%d" % EDGE_PORT,
                                 "--user-data-dir=" + prof, "--no-first-run",
                                 "--disable-gpu", "--window-size=1400,1600",
                                 "--no-proxy-server", "about:blank"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(60):
            try:
                with _OPENER.open("http://127.0.0.1:%d/json/list" % EDGE_PORT, timeout=1) as r:
                    tabs = json.load(r)
                pages = [t for t in tabs if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:                                # noqa: BLE001
                pass
            time.sleep(0.5)
        if not ws_url:
            print("  [FAIL] 连不上 Edge 调试端口")
            return 1

        import websockets
        mid = [0]

        def nid():
            mid[0] += 1
            return mid[0]

        async with websockets.connect(ws_url, max_size=96 << 20) as ws:
            await send(ws, nid(), "Runtime.enable")
            await send(ws, nid(), "Page.enable")
            await send(ws, nid(), "Network.enable")
            await send(ws, nid(), "Network.setCacheDisabled", cacheDisabled=True)
            await send(ws, nid(), "Page.addScriptToEvaluateOnNewDocument", source=JS_ERR_HOOK)

            # ============ 1. 学生页：作业存档里那一行「未完成 · 继续批改」 ============
            print("\n==== 1 学生页 → 作业存档 ====")
            await send(ws, nid(), "Page.navigate", url="%s/#/students/%d" % (BASE, sid))
            hit, _ = await wait_for(
                ws, nid,
                "document.body.innerText.includes('继续批改')", True, 40)
            check("学生页出现了「继续批改」", hit)

            row = await ev(ws, """(() => {
              const a = [...document.querySelectorAll('a')]
                .find((x) => String(x.textContent).includes('继续批改'));
              if (!a) return null;
              const line = a.closest('.archive-line');
              return {href: a.getAttribute('href'),
                      text: line ? line.innerText.replace(/\\s+/g, ' ').trim() : '',
                      box: line ? line.closest('div[style]') ? line.parentElement.innerText : '' : ''};
            })()""", nid())
            check("那一行在（不是别处的一个链接）", bool(row), row)
            href = (row or {}).get("href") or ""
            check("★ 点它去的是 workbench.html（老师实际在用的那版）+ 带 gid",
                  href.startswith("/workbench.html?gid=%d" % gid), href)
            check("带上 from=student（返回时才回得到这个学生）", "from=student" in href, href)
            check("带上 sid=%d" % sid, "sid=%d" % sid in href, href)
            line_text = (row or {}).get("text") or ""
            check("这一行说明了它没批完（状态标识，不是和「已存档」混在一起）",
                  "未完成" in line_text, line_text)
            check("这一行给出进度（1 题 / 还没核对）",
                  "1 题" in line_text, line_text)
            check("这一行给出上次保存点（11-30 20:30）",
                  "11-30 20:30" in line_text, line_text)
            block = await ev(ws, """(() => {
              const m = document.body.innerText.match(/作业存档（(\\d+)）/);
              return m ? Number(m[1]) : -1;
            })()""", nid())
            check("★ 「作业存档（N）」把未完成的也算进去了（这条是 1）", block == 1, block)

            # ============ 2. 工作台：保存点回显 + 点保存真的写到服务端 ============
            print("\n==== 2 工作台：保存点回显 / 手动保存 ====")
            before = http_json("/api/homework-grades/%d" % gid).get("progress_at")
            check("（准备）服务端保存点还是种下的那个", before == SAVED_AT_SEED, before)

            await send(ws, nid(), "Page.navigate",
                       url="%s/workbench.html?gid=%d&from=student&sid=%d" % (BASE, gid, sid))
            hit, _ = await wait_for(
                ws, nid,
                "!!document.querySelector('button[title^=\"保存这份批改\"]')", True, 60)
            check("★ 工作台挂起来了，且「💾 保存」按钮在", hit)
            errs = await ev(ws, "window.__errs || []", nid())
            check("整页没有 JS 报错（模板炸了这里会有货）", errs == [], errs)

            label = await ev(ws, """(() => {
              const e = document.querySelector('.save-state');
              return e ? e.innerText.replace(/\\s+/g, ' ').trim() : '';
            })()""", nid())
            check("★ 顶栏把「已保存」恢复成服务端的保存点（11-30 20:30，跨天带日期）",
                  "11-30 20:30" in label, label)

            clicked = await ev(ws, """(() => {
              const b = document.querySelector('button[title^="保存这份批改"]');
              if (!b) return 'no-button';
              b.click();
              return 'clicked';
            })()""", nid())
            check("点得到保存按钮", clicked == "clicked", clicked)

            time.sleep(1.5)   # 等 POST 落地（判据是服务端那个值，不是界面）
            now = http_json("/api/homework-grades/%d" % gid).get("progress_at")
            check("★★ 服务端 progress_at 真的变了（不是只改了界面）",
                  bool(now) and now != SAVED_AT_SEED, "%s → %s" % (before, now))

            label2 = await ev(ws, """(() => {
              const e = document.querySelector('.save-state');
              return e ? e.innerText.replace(/\\s+/g, ' ').trim() : '';
            })()""", nid())
            check("★ 顶栏跟着变成今天的时刻（不再是 11-30 20:30）",
                  "11-30 20:30" not in label2 and "已保存" in label2, label2)
            errs2 = await ev(ws, "window.__errs || []", nid())
            check("点完保存也没有 JS 报错", errs2 == [], errs2)

            # ============ 3. 回到学生页：这一份现在算「存过」 ============
            print("\n==== 3 回学生页：保存点已经反映到列表上 ====")
            await send(ws, nid(), "Page.navigate", url="%s/#/students/%d" % (BASE, sid))
            hit, _ = await wait_for(
                ws, nid, "document.body.innerText.includes('继续批改')", True, 40)
            line2 = await ev(ws, """(() => {
              const a = [...document.querySelectorAll('a')]
                .find((x) => String(x.textContent).includes('继续批改'));
              const line = a && a.closest('.archive-line');
              return line ? line.innerText.replace(/\\s+/g, ' ').trim() : '';
            })()""", nid())
            check("★ 列表里的「上次保存」换成了刚才那一下（不再是 11-30 20:30）",
                  "11-30 20:30" not in (line2 or ""), line2)
    finally:
        if edge is not None:
            edge.terminate()
            try:
                edge.wait(timeout=10)
            except Exception:                                # noqa: BLE001
                edge.kill()
        srv.terminate()
        try:
            srv.wait(timeout=15)
        except Exception:                                    # noqa: BLE001
            srv.kill()
        shutil.rmtree(prof, ignore_errors=True)

    print("\n共 %d 项失败" % len(fails))
    if fails:
        for f in fails:
            print("  - " + f)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
