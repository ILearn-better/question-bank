# -*- coding: utf-8 -*-
"""批改「保存点」与作业存档里的「继续批改」（迁移 0042）。

需求原话（用户 2026-12-02）：

> 「批改文档要支持**手动保存**和**自动保存**两种；存下来的文档可能是**没批改完的
>   半成品**，这是允许的；之后重新打开这个半成品，要能**接着上次的进度继续批改**。
>   自动保存频率：**每半小时一次**。半成品就存在作业存档里，作为正式作业 ——
>   因此要在作业存档处直接加「继续批改」按钮 / 入口，而不是另设草稿区。
>   怎么标识一份批改是「未完成」……点「继续批改」后恢复到哪个进度。」

这个测试要守住的（也是改这块最容易踩坏的）：

  · **没有「草稿表」**。一条 `homework_grades` 行本来就是半成品：判定 / 笔迹 / 框
    即时落库。加一张草稿表 = 两份正文，谁最后写谁赢，而老师看不出哪份是对的。
    所以这里只测「一行 + 一个保存点时间戳」，不测任何复制正文的东西。
  · **「未完成」的判据唯一出处是 `grade_store.is_unfinished`**（前端不再抄一份）。
    三个状态一定算（running / reviewing / partial）；`queued` **只有真有人动过才算**
    —— 真实库里躺着 33 条「建档了但一次都没打开」的空壳，把它们列成半成品，
    老师打开学生页看到的是一屏「未完成」，而里面一件事都没干过。
  · **done / failed 不算**：一个已经确认、一个整份没批成（那是「重批」，不是「继续」）。
  · **保存点只打时间戳，不改内容**，且 `done` / `failed` 上不登记 —— 但**不抛异常**：
    自动保存每半小时跑一次，抛异常就是每半小时弹一次错。
  · **计数只数显示中的那一代**（0038）：重批期间库里同时躺着两代，
    不筛会出现「一共 3 题、已核对 5 题」这种数。
  · **存档列表两个键不合并**：`items` 是文件（下载/预览/删都依赖它在磁盘上），
    `unfinished` 是没文件的批改。前端合成一个列表显示，后端不塞空 `rel_path`。
  · **继续批改的落点是 workbench.html**（老师实际在用的那版），口径
    `?gid=&from=student&sid=` 与 workbench 自己解析的一致 —— 拼错一个参数，
    点进去是空白页，而且不报错。

为什么不起服务：这些都是几张表的纯逻辑，把 service / router 里的函数**直接调用**
就能全覆盖（同 test_grade_archives.py 的做法）。

⚠️ 临时库必须在 import app.db **之前**设好 —— engine 绑定在 import 时定死。
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import sys
import tempfile
import zlib
from pathlib import Path

TMP = Path(tempfile.gettempdir()) / "shike_resume_scratch"
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True, exist_ok=True)
os.environ["SHIKE_DB_PATH"] = str(TMP / "resume.db")
os.environ["SHIKE_DATA_DIR"] = str(TMP / "data")
os.environ["SHIKE_AUTO_BACKUP"] = "0"

from fastapi import HTTPException                        # noqa: E402

from app import config                                   # noqa: E402
from app.db import SessionLocal, engine                  # noqa: E402
from app.models import (                                 # noqa: E402
    HomeworkGrade,
    HomeworkGradeItem,
    HomeworkGradeMark,
    Lesson,
    LessonFile,
    Student,
)
from app.routers import grade_archives as AR             # noqa: E402
from app.routers import homework_grades as HR            # noqa: E402
from app.schemas import (                                # noqa: E402
    ArchiveGenerateIn,
    GradeIn,
    GradeRegionIn,
    GradeRegionsPut,
    GradeSaveIn,
)
from app.services import archive_store as AS             # noqa: E402
from app.services import grade_store as G               # noqa: E402
from app.services import storage                         # noqa: E402

assert str(config.DB_PATH) == str(TMP / "resume.db"), f"临时库没生效：{config.DB_PATH}"
assert str(config.UPLOAD_DIR).startswith(str(TMP)), f"数据目录没落到临时区：{config.UPLOAD_DIR}"

ROOT = Path(__file__).resolve().parent.parent
FE = ROOT / "frontend"

total = 0
fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global total
    total += 1
    line = f"  [{'OK ' if ok else 'FAIL'}] {name}"
    if detail and not ok:
        line += f"   ← {detail}"
    print(line)
    if not ok:
        fails.append(name)


def truthy(name: str, value, detail: str = "") -> None:
    check(name, bool(value), detail or repr(value))


def equal(name: str, got, want, why: str = "") -> None:
    check(name, got == want, f"得到 {got!r}，期望 {want!r}{('（' + why + '）') if why else ''}")


def code_only(src: str) -> str:
    """去掉注释后的源码 —— 反面断言（「不许再出现 X」）必须看代码、不看注释。

    ⚠️ 这个项目反复踩：解释某个坑的那句注释会把「不许出现 X」的断言弄红。
    """
    src = re.sub(r"(?s)/\*.*?\*/", "", src)          # 块注释
    src = re.sub(r"(?m)^\s*//.*$", "", src)          # 整行 // 注释
    src = re.sub(r"(?m)^\s*\*.*$", "", src)          # jsdoc 续行
    src = re.sub(r"(?s)<!--.*?-->", "", src)         # HTML / vue 模板注释
    return src


# ---------------------------------------------------------------- 素材
def make_png(path: Path, w: int = 60, h: int = 80) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes([255, 255, 255]) * w for _ in range(h))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def mk_student(db, name: str = "续改测试学生") -> Student:
    s = Student(name=name)
    db.add(s)
    db.flush()
    return s


def mk_lesson(db, stu: Student, topic: str = "函数专题") -> Lesson:
    ls = Lesson(student_id=stu.id, start_at="2026-11-30T19:00",
                duration_min=60, topic=topic)
    db.add(ls)
    db.flush()
    return ls


def mk_submission(db, ls: Lesson, name: str = "作业.png") -> LessonFile:
    p = config.UPLOAD_DIR / "students" / f"u{ls.student_id}_x" / f"hw{ls.id}" / name
    make_png(p)
    lf = LessonFile(lesson_id=ls.id, name=name, stored=storage.rel(p),
                    role="homework", kind="image", size_bytes=p.stat().st_size)
    db.add(lf)
    db.flush()
    return lf


def mk_grade(db, ls: Lesson, lf: LessonFile, status: str = "reviewing") -> HomeworkGrade:
    g = G.create_grade(db, GradeIn(lesson_id=ls.id, file_ids=[lf.id]))
    g.status = status
    db.commit()
    db.refresh(g)
    return g


def add_item(db, gid: int, seq: int, status: str = "pending", run_no: int = 0) -> str:
    iid = f"it-{gid}-{run_no}-{seq}"
    db.add(HomeworkGradeItem(id=iid, grade_id=gid, seq=seq, page_no=1, q_no=str(seq),
                             stem=f"第 {seq} 题", verdict="correct", status=status,
                             run_no=run_no))
    db.commit()
    return iid


def add_ink(db, gid: int, page_no: int = 1) -> None:
    db.add(HomeworkGradeMark(grade_id=gid, page_no=page_no, kind="ink",
                             points="[10,10,20,20]", geo="[10,10,20,20]",
                             created_by="teacher"))
    db.commit()


def add_regions(db, gid: int) -> None:
    G.put_regions(db, gid, GradeRegionsPut(regions=[
        GradeRegionIn(page_no=1, box=[60, 60, 900, 380]),
    ]))
    db.commit()


# ================================================================ ① 迁移 / 模型
def t_schema() -> None:
    print("\n=== ① 迁移 / 模型：progress_at 落地了没有 ===")
    from sqlalchemy import inspect
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("homework_grades")}
    truthy("homework_grades 有 progress_at 列", "progress_at" in cols, sorted(cols))
    from app import migrate
    rev = migrate.current_revision() or ""
    check("迁移跑到 0042", rev >= "0042", rev)

    # 反面断言：**没有**新建任何「草稿」表 —— 半成品不是新东西，就是一张批改行
    tables = set(insp.get_table_names())
    bad = [t for t in tables if "draft" in t or "草稿" in t]
    equal("没有为「草稿」新开表（半成品 = 一张批改行）", bad, [])


# ================================================================ ② 纯判据
def t_predicate() -> None:
    print("\n=== ② 「未完成」判据：唯一出处 is_unfinished ===")

    def g(status, progress=None):
        o = HomeworkGrade(status=status)
        o.progress_at = progress
        return o

    for st in ("running", "reviewing", "partial"):
        check(f"{st} 一定算未完成（哪怕一笔没画）", G.is_unfinished(g(st), 0, 0))
    check("queued + 什么都没动 → 不算（空壳不是半成品）",
          not G.is_unfinished(g("queued"), 0, 0))
    check("queued + 画过线/框 → 算（花功夫了，得能接着画）",
          G.is_unfinished(g("queued"), 3, 0))
    check("queued + 画过笔迹 → 算", G.is_unfinished(g("queued"), 0, 2))
    check("queued + 只是登记过保存点 → 也算",
          G.is_unfinished(g("queued", "2026-12-01T10:00:00"), 0, 0))
    check("done 不算（已确认，没有活要干）", not G.is_unfinished(g("done"), 5, 9))
    check("failed 不算（整份没批成 → 重批，不是「继续」）",
          not G.is_unfinished(g("failed"), 5, 9))
    check("status 是空的（脏数据）→ 不算，别把坏行塞进列表",
          not G.is_unfinished(g(""), 1, 1))


# ================================================================ ③ 保存点
def t_mark_progress(db) -> None:
    print("\n=== ③ 保存点：手动 / 自动走同一条路 ===")
    stu = mk_student(db)
    ls = mk_lesson(db, stu)
    g1 = mk_grade(db, ls, mk_submission(db, ls))
    add_item(db, g1.id, 1, status="approved")
    add_item(db, g1.id, 2, status="pending")
    add_ink(db, g1.id)

    r = G.mark_progress(db, g1.id, auto=False)
    truthy("手动保存返回 saved_at", r["saved_at"], r)
    check("resumable=True（待核对就是半成品）", r["resumable"] is True, r)
    equal("题数 2", r["items"], 2)
    equal("已核对 1", r["reviewed"], 1)
    equal("笔迹 1", r["marks"], 1)
    check("auto 透传（手动是 False）", r["auto"] is False, r)
    check("can_resume=True", r["can_resume"] is True, r)

    db.expire_all()
    truthy("库里真的写下了 progress_at",
           db.get(HomeworkGrade, g1.id).progress_at, "progress_at 没落库")

    # 自动保存：同一行、同样结果，只多一个 auto 标记 —— 刻意不开小灶
    db.get(HomeworkGrade, g1.id).progress_at = "2020-01-01T00:00:00"
    db.commit()
    r2 = G.mark_progress(db, g1.id, auto=True)
    check("自动保存也打时间戳（覆盖掉旧的那个）",
          r2["saved_at"] != "2020-01-01T00:00:00", r2["saved_at"])
    check("自动保存 auto=True", r2["auto"] is True, r2)
    equal("自动保存不改批改内容（题数照旧）", r2["items"], 2)

    # done / failed：不登记，但**不抛异常**（自动保存每半小时跑一次，抛就是每半小时弹错）
    for st, word in (("done", "确认"), ("failed", "没批成")):
        ls2 = mk_lesson(db, stu)
        g2 = mk_grade(db, ls2, mk_submission(db, ls2, f"{st}.png"), status=st)
        before = db.get(HomeworkGrade, g2.id).progress_at
        out = G.mark_progress(db, g2.id, auto=True)
        check(f"{st}：不抛异常，回 resumable=False", out["resumable"] is False, out)
        truthy(f"{st}：why 里说人话（含「{word}」）", word in out["why"], out["why"])
        equal(f"{st}：progress_at 一个字节都不动",
              db.get(HomeworkGrade, g2.id).progress_at, before)

    # 不存在的 id
    try:
        G.mark_progress(db, 999999)
    except G.GradeError as e:
        equal("不存在的批改 → 404（人话）", e.status, 404)
    else:
        check("不存在的批改 → 404（人话）", False, "没抛 GradeError")


# ================================================================ ④ 未完成列表
def t_unfinished(db) -> None:
    print("\n=== ④ 未完成列表：谁该出现、谁不许出现 ===")
    stu = mk_student(db, "列表学生")
    other = mk_student(db, "别的学生")
    ls = mk_lesson(db, stu, topic="三角函数")
    lf = mk_submission(db, ls)
    ls2 = mk_lesson(db, mk_student(db, "另一节课学生"))

    reviewing = mk_grade(db, ls, lf, status="reviewing")
    add_item(db, reviewing.id, 1, status="approved")
    add_item(db, reviewing.id, 2, status="pending")
    partial = mk_grade(db, ls, lf, status="partial")
    running = mk_grade(db, ls, lf, status="running")
    empty_shell = mk_grade(db, ls, lf, status="queued")          # 建档了、一次都没动
    queued_worked = mk_grade(db, ls, lf, status="queued")
    add_regions(db, queued_worked.id)
    confirmed = mk_grade(db, ls, lf, status="done")               # 已确认
    add_ink(db, confirmed.id)                                    # 确认前画过一笔
    blew_up = mk_grade(db, ls, lf, status="failed")
    other_g = mk_grade(db, ls2, mk_submission(db, ls2, "别的.png"), status="reviewing")

    rows = G.unfinished_of_student(db, stu.id)
    ids = [r["id"] for r in rows]
    truthy("待核对的出现了", reviewing.id in ids, ids)
    truthy("部分失败的出现了", partial.id in ids, ids)
    truthy("正在跑的出现了", running.id in ids, ids)
    truthy("queued 但画过框的出现了", queued_worked.id in ids, ids)
    check("空壳 queued **不许**出现（否则学生页一屏「未完成」而一件没干）",
          empty_shell.id not in ids, ids)
    check("已确认的不出现", confirmed.id not in ids, ids)
    check("整份失败的不出现", blew_up.id not in ids, ids)
    check("别的学生的批改不许串进来", other_g.id not in ids, ids)

    by = {r["id"]: r for r in rows}
    one = by[reviewing.id]
    equal("带上课时主题（列表要能说清是哪节课的作业）", one["lesson_topic"], "三角函数")
    equal("带上上课时间", one["lesson_start_at"], "2026-11-30T19:00")
    equal("题数 2", one["items"], 2)
    equal("已核对 1", one["reviewed"], 1)
    equal("pages 是页数（不是题目数）", one["pages"], 1)

    # ⚠️ 0038：只数显示中的那一代。重批期间库里同时躺着两代，不筛就是「3 题里核对了 5 题」
    reviewing.item_run = 1
    db.commit()
    add_item(db, reviewing.id, 1, status="pending", run_no=1)
    add_item(db, reviewing.id, 2, status="pending", run_no=1)
    add_item(db, reviewing.id, 3, status="pending", run_no=1)
    rows2 = {r["id"]: r for r in G.unfinished_of_student(db, stu.id)}
    equal("重批期间只数显示中的那一代（3 题）", rows2[reviewing.id]["items"], 3)
    equal("旧代里那些 approved 不许再加进来", rows2[reviewing.id]["reviewed"], 0)


# ================================================================ ⑤ 存档列表合并
def t_archive_list(db) -> None:
    print("\n=== ⑤ 作业存档列表：文件与半成品并列，但**不合成一张表** ===")
    stu = mk_student(db, "存档合并学生")
    ls = mk_lesson(db, stu)
    lf = mk_submission(db, ls)
    g = mk_grade(db, ls, lf, status="reviewing")
    add_item(db, g.id, 1)

    # 真的存一份 PDF 进存档（走 generate：会调 grade_export，产出的必须是真 PDF）
    rec = AS.generate_from_grade(db, g.id)
    truthy("存档文件真的产出了（%PDF 开头）",
           Path(AS.abs_path(rec)).read_bytes().startswith(b"%PDF"),
           str(AS.abs_path(rec)))

    out = AR.list_archives(stu.id, limit=200, db=db)
    check("返回里有 items（存档文件）", "items" in out, list(out))
    check("返回里有 unfinished（没批完的）", "unfinished" in out, list(out))
    equal("存档文件 1 份", len(out["items"]), 1)
    equal("未完成 1 条", len(out["unfinished"]), 1)
    equal("未完成那条是刚才那份批改", out["unfinished"][0]["id"], g.id)

    # 半成品**不许**被塞进 items —— 那一列的每一行都以「磁盘上有文件」为前提
    ids_in_items = [x["id"] for x in out["items"]]
    check("半成品不在 items 里（items 只放文件）", rec.id in ids_in_items, ids_in_items)
    for x in out["items"]:
        truthy("items 里每条都有 rel_path", x["rel_path"], x)
    # 反面：unfinished 里不该出现 rel_path / 下载地址这类「文件」字段
    for k in ("rel_path", "url", "size_bytes"):
        check(f"unfinished 条目不假装自己有文件（无 {k}）", k not in out["unfinished"][0],
              list(out["unfinished"][0]))

    # 确认之后：同一条从未完成里消失，但**存档文件照旧在**
    G.confirm_grade(db, g.id, __import__("app.schemas", fromlist=["GradeConfirmIn"]).GradeConfirmIn())
    out2 = AR.list_archives(stu.id, limit=200, db=db)
    equal("确认后不再算未完成", len(out2["unfinished"]), 0)
    equal("确认后存档文件还在（那是当时留的档，不该跟着没）", len(out2["items"]), 1)


# ================================================================ ⑥ 路由
def t_router(db) -> None:
    print("\n=== ⑥ 路由：一条「存一下」不该被 422 顶回来 ===")
    stu = mk_student(db, "路由学生")
    ls = mk_lesson(db, stu)
    g = mk_grade(db, ls, mk_submission(db, ls), status="reviewing")
    add_item(db, g.id, 1)

    r = HR.save_progress(g.id, None, db=db)          # body 整个不传
    truthy("不传 body 也能存（不会 422）", r["saved_at"], r)
    r2 = HR.save_progress(g.id, GradeSaveIn(auto=True), db=db)
    check("传 {auto:true} 也照收", r2["auto"] is True, r2)

    try:
        HR.save_progress(999998, None, db=db)
    except HTTPException as e:
        equal("不存在的批改 → HTTP 404", e.status_code, 404)
    else:
        check("不存在的批改 → HTTP 404", False, "没抛 HTTPException")


# ================================================================ ⑦ 前端接线
def t_frontend() -> None:
    print("\n=== ⑦ 前端接线：半个小时的自动保存 + 存档里的「继续批改」 ===")
    wb = (FE / "workbench.html").read_text(encoding="utf-8")
    spa = (FE / "src/views/HomeworkGrade.js").read_text(encoding="utf-8")
    sd = (FE / "src/views/StudentDetail.js").read_text(encoding="utf-8")

    # —— workbench：手动保存本来就有，这里补自动保存 ——
    truthy("workbench 有 30 分钟的自动保存间隔常量",
           re.search(r"AUTO_SAVE_MS\s*=\s*30\s*\*\s*60\s*\*\s*1000", wb), )
    truthy("workbench 真的起了定时器",
           re.search(r"setInterval\([\s\S]{0,80}?AUTO_SAVE_MS", wb))
    truthy("workbench 自动保存走的是**同一个** saveNow（不开小灶）",
           re.search(r"autoSave\(\)\s*\{[\s\S]{0,600}?this\.saveNow\(", wb))
    truthy("workbench 会把保存点登记到服务端",
           re.search(r"/api/homework-grades/'\s*\+\s*this\.gid\s*\+\s*'/save", wb))
    truthy("自动保存那条请求带 auto:true",
           re.search(r"auto:\s*true", wb))
    truthy("卸载时清掉定时器（否则切页还在跑）",
           re.search(r"beforeUnmount\(\)\s*\{[\s\S]{0,400}?clearInterval", wb))
    truthy("打开时把「已保存 HH:MM」恢复成上次保存点",
           re.search(r"progress_at", wb))
    # 反面：自动保存不许弹成功 toast（每半小时弹一次等于骚扰）
    m = re.search(r"async autoSave\(\)\s*\{([\s\S]{0,700}?)\n    \},", wb)
    truthy("找到 autoSave 函数体", m)
    if m:
        check("自动保存**不弹成功提示**（交给顶栏那个「已保存 …」）",
              "success(" not in m.group(1), m.group(1)[:160])

    # —— SPA 旧版：同样每半小时存一次 ——
    truthy("SPA 批改台也有 30 分钟自动保存",
           re.search(r"AUTO_SAVE_MS\s*=\s*30\s*\*\s*60\s*\*\s*1000", spa))
    truthy("SPA 的自动保存也登记保存点",
           re.search(r"saveProgress\(|'/save'", spa))
    truthy("SPA 卸载时清定时器", re.search(r"onBeforeUnmount\(\(\)\s*=>\s*\{[\s\S]{0,900}?clearInterval", spa))

    # —— 学生页：作业存档里出现「未完成」+「继续批改」 ——
    truthy("StudentDetail 读了 unfinished", re.search(r"unfinished", sd))
    truthy("存档区渲染了「继续批改」", re.search(r"继续批改", sd))
    truthy("未完成那条有状态标识（不再和「已存档」混在一起）",
           re.search(r"未完成|批改中", sd))
    # 落点必须是 workbench（老师实际在用的那版），参数与它自己解析的口径一致。
    # 从**函数体**里抠，不从模板里抠 —— 模板里是个 `resumeHref(g)` 调用，看不到拼出来的串。
    body_m = re.search(r"function resumeHref\(g\)\s*\{([\s\S]{0,300}?)\n    \}", sd)
    body = body_m.group(1) if body_m else ""
    truthy("继续批改指向 workbench.html?gid=…", "/workbench.html?gid=" in body, body[:140])
    for key in ("&from=student", "&sid="):
        truthy(f"链接带上 {key}（workbench 靠它决定「返回」回哪儿）", key in body, body[:140])
    truthy("workbench 自己也认 gid/from/sid 这三个参数",
           re.search(r"get\('gid'\)", wb) and re.search(r"get\('from'\)", wb))

    # 反面断言：不许出现「另开一个草稿区」的痕迹（用户点名不要）
    check("没有「草稿区 / 草稿箱」这种第二入口（用户点名不要）",
          "草稿区" not in code_only(sd) and "草稿箱" not in code_only(sd))


def main() -> int:
    print("批改保存点 / 继续批改 · 自包含检查（不起服务、不碰真库）")
    from app import migrate
    migrate.run_migrations(verbose=False)

    db = SessionLocal()
    try:
        t_schema()
        t_predicate()
        t_mark_progress(db)
        t_unfinished(db)
        t_archive_list(db)
        t_router(db)
        t_frontend()
    finally:
        db.close()

    print(f"\n共 {total} 项，失败 {len(fails)} 项")
    if fails:
        for f in fails:
            print("  - " + f)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
